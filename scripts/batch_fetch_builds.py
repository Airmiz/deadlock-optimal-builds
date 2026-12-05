"""
Collect every build_id the build steps can use across all heroes' build-stats
files, then fetch /v1/builds details for the ones missing or out of date.

Which builds: every one that clears the lowest floor any consumer applies to
its slice (build_hero_output's per-slice build floors and its 30-match
imbue-target pre-pass; build_page_data's 50-match cluster floor), not the
top few by raw win rate. Picking on win rate fetched a different set than
the consumers read, so Ascendant+/Eternus+ replication and pick-rate tags only
saw builds that happened to overlap, and the set depended on what an earlier
run had cached (M6).
"""
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from _paths import CACHE, HERO_DATA, BUILD_FILES
from batch_fetch import fetch

# Lowest match floor any consumer applies per slice (see module docstring).
SLICE_FLOORS = {"all": 30, "hmmr": 30, "asc": 30, "eter": 15}
# Published builds can be edited by their authors: re-pull weekly.
TTL_BUILDS = 7 * 24 * 3600
# Builds share the analytics host's hourly cap with everything else in a
# refresh, so a cold or expiring set is spread over runs, missing first.
MAX_BUILD_FETCHES_PER_RUN = 400

# Control characters (except tab/newline/CR) and angle brackets have no
# business in build names or notes; strip them at ingest so a hostile
# annotation can't reach the page even where it forgets to escape.
_UNSAFE = re.compile(r"[<>\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize(value):
    """Recursively strip _UNSAFE characters from every string in a payload."""
    if isinstance(value, str):
        return _UNSAFE.sub("", value)
    if isinstance(value, list):
        return [sanitize(v) for v in value]
    if isinstance(value, dict):
        return {k: sanitize(v) for k, v in value.items()}
    return value


def collect_build_ids() -> set[int]:
    with open(CACHE / "playable_heroes.json", encoding="utf-8") as f:
        heroes = json.load(f)
    ids: set[int] = set()
    for h in heroes:
        hid = h["id"]
        for slice_label, floor in SLICE_FLOORS.items():
            f = HERO_DATA / f"buildstats_{slice_label}_{hid}.json"
            if not f.exists():
                continue
            try:
                with open(f, encoding="utf-8") as fh:
                    d = json.load(fh)
            except (OSError, ValueError):
                continue
            ids.update(b["hero_build_id"] for b in d
                       if isinstance(b, dict) and b.get("matches", 0) >= floor)
    return ids


def due_builds(ids: set[int], now: float | None = None) -> list[int]:
    """Missing build files first, then expired ones oldest first, capped."""
    now = time.time() if now is None else now
    due = []
    for bid in ids:
        dest = BUILD_FILES / f"build_{bid}.json"
        if not dest.exists() or dest.stat().st_size < 2:
            due.append((0.0, bid))
        elif now - dest.stat().st_mtime >= TTL_BUILDS:
            due.append((dest.stat().st_mtime, bid))
    due.sort()
    return [bid for _, bid in due[:MAX_BUILD_FETCHES_PER_RUN]]


def fetch_build(bid: int) -> tuple[int, str]:
    # Through the shared fetch(): global pacer, retries, the browser UA
    # Cloudflare accepts, JSON validation and atomic writes (M8, M7).
    url = f"https://api.deadlock-api.com/v1/builds?build_id={bid}&limit=1&only_latest=true"
    _, status = fetch(url, BUILD_FILES / f"build_{bid}.json", timeout=15,
                      ttl=TTL_BUILDS, transform=sanitize)
    return bid, status


def main() -> None:
    ids = collect_build_ids()
    due = due_builds(ids)
    print(f"Build IDs any consumer can use: {len(ids)}; {len(due)} missing or "
          f"expired, fetched this run (at most {MAX_BUILD_FETCHES_PER_RUN})")
    t0 = time.time()
    results: dict[str, int] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(fetch_build, bid): bid for bid in due}
        for i, fut in enumerate(as_completed(futs), 1):
            _, status = fut.result()
            key = "error" if status.startswith("error") else status
            results[key] = results.get(key, 0) + 1
            if i % 25 == 0 or i == len(due):
                print(f"  {i}/{len(due)}  {results}  {time.time()-t0:.1f}s")
    print(f"\nDone in {time.time()-t0:.1f}s. {results}")


if __name__ == "__main__":
    main()
