"""
Batch-fetch counter-pick data: per (hero, enemy_hero) pair, fetch
item-stats with the enemy_hero_ids filter applied. The downstream pipeline
diffs each item's WR against the no-enemy-filter baseline to surface
matchup-specific item swaps.

Scope:
  - One patch per run (PATCH_ID env var, defaults to the newest patch in
    the registry). Closed patches carry a max_unix_timestamp bound so
    their counter data stays pure after the game moves on.
  - High-MMR slice only (min_average_badge=91). Counter-picks are
    high-skill plays — averaging across all skill levels muddies the
    signal.
  - One enemy at a time. Multi-enemy queries (enemy_hero_ids=A,B,C)
    fragment sample sizes too aggressively. The page aggregates per-enemy
    deltas at render time.

Output: cache/<patch_id>/counters/<hero_id>_vs_<enemy_id>.json
"""
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import (
    CACHE, PATCH_CACHE, PATCH_ID, PATCH_TITLE, TIME_BOUNDS_QS, HMMR_BADGE,
)
from batch_fetch import (  # reuse the same fetch helper
    fetch, is_active_patch, DEFAULT_TTL, _url_window, _recorded_window,
)


COUNTERS_DIR = PATCH_CACHE / "counters"
COUNTERS_DIR.mkdir(parents=True, exist_ok=True)

# Analytics are capped at 2,500 requests/hour, and matchups grow with the
# square of the roster: at 44 heroes one refresh would be 704 per-hero requests
# plus 1,892 of these, over the cap on its own. So each run only re-pulls this
# many, oldest first, and the matrix turns over every couple of runs. A closed
# patch is capped too: its one-off pass over its final window (see fetch())
# would otherwise land on top of the live patch's requests in the same hour.
# The window manifest makes that pass resumable, so it finishes a run later.
MAX_FETCHES_PER_RUN = 1200


def _due_jobs(jobs: list[tuple[str, Path]], ttl: int | None) -> list[tuple[str, Path]]:
    """The jobs this run should fetch: missing files first, then files fetched
    for another match window, then (live patch only) the stalest."""
    now = time.time()
    due = []
    for url, dest in jobs:
        have = dest.exists() and dest.stat().st_size >= 2
        recorded = _recorded_window(dest) if have else None
        window = _url_window(url)
        bounded = window is not None and not window.endswith("..")
        if not have:
            rank = 0.0
        elif recorded != window and (bounded or recorded is not None):
            rank = 1.0  # wrong window: refetch before merely old files
        elif ttl is not None and now - dest.stat().st_mtime >= ttl:
            rank = dest.stat().st_mtime  # epoch seconds: always > 1
        else:
            continue
        due.append((rank, url, dest))
    due.sort(key=lambda j: j[0])
    return [(url, dest) for _, url, dest in due[:MAX_FETCHES_PER_RUN]]


def hero_vs_enemy_url(hero_id: int, enemy_id: int) -> str:
    return (
        "https://api.deadlock-api.com/v1/analytics/item-stats"
        f"?hero_id={hero_id}"
        f"&enemy_hero_ids={enemy_id}"
        f"&{TIME_BOUNDS_QS}"
        f"&min_average_badge={HMMR_BADGE}"
        "&min_matches=20"
    )


def main() -> None:
    with open(CACHE / "playable_heroes.json", encoding="utf-8") as _f:
        heroes = json.load(_f)
    active = is_active_patch()
    ttl = None if not active else DEFAULT_TTL
    print(f"[1/2] Patch {PATCH_ID} ({PATCH_TITLE}) "
          f"[{'ACTIVE — 2h TTL' if active else 'CLOSED — final window, then cached forever'}]")
    print(f"      {len(heroes)} heroes × {len(heroes)} enemies = {len(heroes)**2} matchups")

    jobs = []
    for h in heroes:
        for e in heroes:
            if h["id"] == e["id"]:
                continue  # mirror matches don't get an enemy filter
            dest = COUNTERS_DIR / f"{h['id']}_vs_{e['id']}.json"
            jobs.append((hero_vs_enemy_url(h["id"], e["id"]), dest))

    print(f"      {len(jobs)} jobs (excluding self-mirror)")
    total = len(jobs)
    jobs = _due_jobs(jobs, ttl)
    print(f"      {len(jobs)} due this run (at most {MAX_FETCHES_PER_RUN}); "
          f"{total - len(jobs)} still current or left for the next run")

    print(f"[2/2] Fetching with 6 workers (paced under the 200/min IP cap) …")
    t0 = time.time()
    cached = ok = stale = err = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(fetch, u, d, 25, ttl): (u, d) for u, d in jobs}
        for i, fut in enumerate(as_completed(futs), 1):
            _, status = fut.result()
            if status == "cached":       cached += 1
            elif status == "ok":         ok += 1
            # The API answered (empty) and the earlier file was kept: not a
            # failed fetch, so it doesn't count toward the guard below (L8).
            elif status == "stale-keep": stale += 1
            else:                        err += 1
            if i % 100 == 0 or i == len(jobs):
                elapsed = time.time() - t0
                rate = (cached + ok + stale) / max(elapsed, 0.1)
                print(f"  {i}/{len(jobs)}  cached={cached} ok={ok} stale-kept={stale} err={err}  {elapsed:.1f}s  ({rate:.0f}/s)")
    print(f"\nDone in {time.time()-t0:.1f}s. cached={cached}, fetched={ok}, stale-kept={stale}, errors={err}")

    # A few scattered errors are tolerable (stale files are kept and the
    # matchup matrix degrades gracefully), but a majority-error run means
    # something systemic — rate-limit ban, endpoint change, network — and
    # must fail the workflow instead of silently shipping stale counters.
    if err > len(jobs) / 2:
        print(f"FATAL: {err}/{len(jobs)} counter fetches failed — systemic API failure")
        sys.exit(1)


if __name__ == "__main__":
    main()
