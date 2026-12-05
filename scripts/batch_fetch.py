"""
Batch-fetch all required deadlock-api endpoints for every playable hero.
Idempotent — skips files already on disk. Bootstraps the asset files
(heroes.json, items.json, playable_heroes.json) on first run.

Endpoints used (all under https://api.deadlock-api.com):
  /v1/analytics/hero-stats          (population baseline)
  /v1/analytics/item-stats          (per-hero item win rates)
  /v1/analytics/item-permutation-stats   (pairwise item synergies)
  /v1/analytics/hero-build-stats/{hero_id}  (top builds + their stats)
  /v1/analytics/ability-order-stats (ability point ordering win rates)

Asset metadata (not subject to the analytics rate limit):
  /v1/assets/heroes
  /v1/assets/items
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

from _paths import (
    CACHE, HERO_DATA, PATCH_CACHE, PATCH_ID, PATCH_TITLE,
    PATCH_MAX_TS, TIME_BOUNDS_QS,
    HMMR_BADGE, ASCENDANT_BADGE, ETERNUS_BADGE,
    WINDOWS_FILE, window_key,
)
from inventory import LONG_MATCH_S


def is_active_patch() -> bool:
    """True iff PATCH_ID's match window is still open (no max_ts bound).

    Closed patches are no longer accumulating new matches — their window
    is bounded by max_unix_timestamp — so their analytics aggregates are
    immutable. Callers use this to short-circuit re-fetching for closed
    patches: once the data is on disk, it stays.

    An unknown PATCH_ID (not in the registry) has no max_ts and is
    treated as active, so a first-time run still pulls fresh data.
    """
    return PATCH_MAX_TS is None


HMMR_MIN_MATCHES_BUILD = 30
ALL_MIN_MATCHES_BUILD = 50
# Higher-rank slices have fewer matches, so we relax the build-stats floor.
# Eternus is rare enough that even floor=10 may return very thin data on some
# heroes — the page handles empty slices gracefully.
ASC_MIN_MATCHES_BUILD = 15
ETER_MIN_MATCHES_BUILD = 10


_HEADERS = {
    # Cloudflare in front of api.deadlock-api.com sometimes 403s opaque UAs;
    # mimicking a real browser avoids the challenge.
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}


# TTL (in seconds) past which a cached file is considered stale and re-fetched.
# Different endpoint families decay at different rates:
#   - Asset metadata (heroes/items.json) only changes when Valve drops a patch.
#     Re-pull weekly to catch silent CDN updates without paying every run.
#   - Analytics endpoints (hero-stats, item-stats, build-stats, ability orders,
#     pair synergies) are aggregated by deadlock-api with ~1 hour upstream
#     freshness. Re-pull every 2 hours so a scheduled run always sees fresh
#     numbers without slamming the API on every run.
#   - "Always" (TTL=0) — never cache. Used when callers want a guaranteed
#     fresh pull regardless of file age.
#   - "Never" (TTL=None) — cache forever. Used for genuinely immutable data
#     like an individual published build_{id}.json (handled in batch_fetch_builds.py).
TTL_ASSETS    = 7 * 24 * 3600   # 7 days
TTL_ANALYTICS = 2 * 3600        # 2 hours

ASSETS_BASE = "https://api.deadlock-api.com/v1/assets"

# Default TTL for fetch() when no override is given. Conservative: matches the
# refresh cadence so the system actually pulls fresh data each cron tick.
DEFAULT_TTL = TTL_ANALYTICS


# --- global request pacing ---------------------------------------------
# api.deadlock-api.com allows 200 req/min per anonymous IP. Uncapped worker
# pools burst well past that: GitHub runners get Cloudflare-banned after
# ~50 requests and every subsequent call fails instantly (observed
# fetched=52/errors=1354 in CI before this limiter existed). One shared
# pacer keeps ALL fetch() callers — analytics, builds, counters — at a
# safe aggregate rate no matter how many threads they use. Cached hits
# never touch the pacer, so warm runs stay fast.
_PACE_MIN_INTERVAL = 0.35          # ~170 req/min, headroom under the 200 cap
_pace_lock = threading.Lock()
_pace_next_slot = [0.0]            # monotonic time the next request may fire
_RETRIABLE_HTTP = {403, 429, 503}  # Cloudflare throttle/challenge responses
_BACKOFF_S = (10, 30, 60)          # per-attempt cooldown before retrying


def _pace() -> None:
    """Block until this thread may issue the next HTTP request.

    Sleeping while holding the lock is deliberate: it serializes slot
    reservation so N workers collectively never exceed the global rate.
    """
    with _pace_lock:
        now = time.monotonic()
        wait = _pace_next_slot[0] - now
        if wait > 0:
            time.sleep(wait)
            now = time.monotonic()
        _pace_next_slot[0] = now + _PACE_MIN_INTERVAL


def _pace_penalty(until: float) -> None:
    """Push the global next-request slot out to monotonic time `until` —
    called after a 429/403 so every worker backs off together instead of
    piling onto a tripped rate limit one after another.

    An absolute deadline, because this can block while another worker sleeps
    in _pace(). A relative "wait 45 min" applied after that sleep would stack
    once per worker that got the same answer."""
    with _pace_lock:
        _pace_next_slot[0] = max(_pace_next_slot[0], until)


def _retry_after_s(err: urllib.error.HTTPError) -> float:
    """Seconds the API asked us to wait (load-shed 503s send Retry-After)."""
    try:
        return float(err.headers.get("Retry-After") or 0)
    except (TypeError, ValueError):
        return 0.0


# --- per-file fetch windows (H1) ----------------------------------------
# The cache is keyed by filename, but a file's contents depend on the match
# window in its URL. Each directory keeps a `_windows.json` recording the
# window every file was last fetched for, so a file is reused only for the
# same window, and a closed patch's files are fetched once more with its final
# upper bound before they freeze. Files from before this manifest existed have
# no entry: for the live patch they are trusted (same open window), for a
# closed patch they are re-fetched once.
_windows_lock = threading.Lock()
_windows: dict[Path, dict] = {}


def _url_window(url: str) -> str | None:
    """The match window an analytics URL asks for, or None if it has none."""
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    if "min_unix_timestamp" not in qs:
        return None
    max_ts = qs.get("max_unix_timestamp", [None])[0]
    return window_key(int(qs["min_unix_timestamp"][0]), int(max_ts) if max_ts else None)


def _manifest(directory: Path) -> dict:
    """The (cached) window manifest of `directory`. Call with the lock held."""
    if directory not in _windows:
        try:
            with open(directory / WINDOWS_FILE, encoding="utf-8") as f:
                loaded = json.load(f)
            _windows[directory] = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            _windows[directory] = {}
    return _windows[directory]


def _recorded_window(dest: Path) -> str | None:
    with _windows_lock:
        return _manifest(dest.parent).get(dest.name)


# Inside a manifest: {filename: runs} for files whose closed final window
# keeps answering empty (see _hold_live_era). Never a file name itself.
_EMPTY_RUNS_KEY = "_empty_final_runs"
# After this many empty answers the live-era copy is accepted as final, so
# one file the API won't answer for can't keep a patch incomplete forever.
EMPTY_FINAL_RUNS = 3


def _write_manifest(directory: Path, manifest: dict) -> None:
    """Call with the lock held."""
    _atomic_write(directory / WINDOWS_FILE,
                  json.dumps(manifest, sort_keys=True, indent=0).encode("utf-8"))


def _record_window(dest: Path, window: str) -> None:
    with _windows_lock:
        manifest = _manifest(dest.parent)
        runs = manifest.get(_EMPTY_RUNS_KEY) or {}
        if manifest.get(dest.name) == window and dest.name not in runs:
            return
        manifest[dest.name] = window
        runs.pop(dest.name, None)
        if not runs:
            manifest.pop(_EMPTY_RUNS_KEY, None)
        _write_manifest(dest.parent, manifest)


def _bump_empty_runs(dest: Path) -> int:
    with _windows_lock:
        manifest = _manifest(dest.parent)
        runs = manifest.setdefault(_EMPTY_RUNS_KEY, {})
        runs[dest.name] = runs.get(dest.name, 0) + 1
        _write_manifest(dest.parent, manifest)
        return runs[dest.name]


def _holds_empty(dest: Path) -> bool:
    try:
        with open(dest, encoding="utf-8") as f:
            return _is_empty(json.load(f))
    except (OSError, ValueError):
        return False  # unreadable: treat as data, never overwrite it with nothing


def _hold_live_era(url: str, dest: Path, window: str) -> str:
    """An empty answer over a closed patch's final window, for a file that has
    data from the patch's live era.

    The final window contains the live-era one, so it can't really have fewer
    matches: an empty answer is an API fault or lost retention, not data, and
    taking it would show "nobody" where there were players (the H2 pattern).
    So the live-era copy is kept, with no window recorded, and asked for again
    next run. After EMPTY_FINAL_RUNS such answers it is accepted as final,
    loudly, so the patch can complete (C2 rebuilds wait for that).
    """
    runs = _bump_empty_runs(dest)
    size = dest.stat().st_size
    if runs < EMPTY_FINAL_RUNS:
        print(f"::warning::{dest.name}: empty answer over the closed window {window}, "
              f"which contains its {size}-byte live-era copy; keeping that and asking "
              f"again next run ({runs}/{EMPTY_FINAL_RUNS}). {url}")
        return "stale-keep"
    print(f"::warning::{dest.name}: still empty over the closed window {window} after "
          f"{runs} runs; accepting its {size}-byte live-era copy as final. Its numbers "
          f"stop where the live-era fetch did. {url}")
    _record_window(dest, window)
    return "stale-keep"


def _atomic_write(dest: Path, data: bytes) -> None:
    """Write via a temp file + rename, so a cancelled run (whose cache is still
    saved, `if: always()`) never leaves a half-written file behind."""
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)


def _is_empty(payload) -> bool:
    return payload in ([], {}, None, "")


# --- systemic-failure breaker (M8) -----------------------------------------
# A Cloudflare ban or an endpoint change fails every request, each only after
# ~100 s of retries. Past this many consecutive failures, the rest of the run
# fails fast instead of spending hours on requests that cannot succeed.
_BREAKER_THRESHOLD = 20
_breaker = {"consecutive": 0}
_breaker_lock = threading.Lock()


def _breaker_open() -> bool:
    with _breaker_lock:
        return _breaker["consecutive"] >= _BREAKER_THRESHOLD


def _breaker_note(ok: bool) -> None:
    with _breaker_lock:
        if ok:
            _breaker["consecutive"] = 0
        else:
            _breaker["consecutive"] += 1
            if _breaker["consecutive"] == _BREAKER_THRESHOLD:
                print(f"  CIRCUIT OPEN: {_BREAKER_THRESHOLD} fetches failed in a row; "
                      f"failing the rest of this run's fetches without sending them")


def fetch(url: str, dest: Path, timeout: int = 25,
          ttl: int | None = DEFAULT_TTL,
          transform: Callable | None = None,
          expect_json: bool = True) -> tuple[Path, str]:
    """Fetch `url` to `dest`. Returns (dest, status), status being one of
    'cached', 'ok', 'stale-keep' or 'error: ...'.

    Caching rules:
      - Missing or empty file (<2 bytes): always fetch.
      - The URL's match window differs from the one recorded for the file
        (see _url_window): fetch. For a bounded (closed-patch) window only an
        exact match counts; for an open one, a file with no record is trusted.
      - Otherwise ttl None means cached forever, else cached while fresher
        than ttl seconds.

    The body must parse as JSON (an HTML error page with a 200 is an error;
    pass expect_json=False for images),
    `transform` may rewrite the parsed payload, and the file is replaced
    atomically. An empty payload never replaces a non-empty one ('stale-keep',
    logged): not for the same or a growing window, and not for a closed
    patch's final window either, which contains the live-era one (see
    _hold_live_era).
    On failure the existing file is kept and the status is 'error: ...'.

    Live requests go through the global pacer above, and rate-limit
    responses (429/403/503) get up to three retries with escalating
    shared cooldowns before counting as an error.
    """
    window = _url_window(url)
    bounded = window is not None and not window.endswith("..")
    have = dest.exists() and dest.stat().st_size >= 2
    if have:
        recorded = _recorded_window(dest) if window else None
        window_ok = window is None or recorded == window or (not bounded and recorded is None)
        if window_ok:
            if ttl is None or time.time() - dest.stat().st_mtime < ttl:
                return dest, "cached"
        # Stale, or fetched for another window: fall through to re-fetch.
    if _breaker_open():
        return dest, "error: circuit open"
    last_err: Exception | None = None
    retry_at = 0.0
    for cooldown in (0,) + _BACKOFF_S:
        if cooldown and isinstance(last_err, urllib.error.HTTPError) \
                and last_err.code in _RETRIABLE_HTTP:
            # Tripped the rate limit: push everyone's next slot out so the
            # pool doesn't pile onto a limit that just rejected us.
            _pace_penalty(max(time.monotonic() + cooldown, retry_at))
        _pace()
        try:
            req = urllib.request.Request(url, headers=_HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
            if not expect_json:
                payload = data if len(data) >= 2 else None
            else:
                payload = json.loads(data) if data.strip() else None
            if transform is not None and payload is not None:
                payload = transform(payload)
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            _breaker_note(True)
            if _is_empty(payload) and have:
                if not (bounded and _recorded_window(dest) != window):
                    print(f"  stale-keep: {url} answered empty; keeping the "
                          f"{dest.stat().st_size}-byte {dest.name}")
                    return dest, "stale-keep"
                # Over a closed patch's final window. [] and a zero-byte body
                # (N1) are treated alike.
                if not _holds_empty(dest):
                    return dest, _hold_live_era(url, dest, window)
                # Empty then and empty now: nothing to lose, so the file
                # stands for the final window as it is.
                _record_window(dest, window)
                return dest, "ok"
            if payload is None:
                raise ValueError("empty response body")
            _atomic_write(dest, data)
            if window is not None:
                _record_window(dest, window)
            return dest, "ok"
        except urllib.error.HTTPError as e:
            last_err = e
            retry_at = time.monotonic() + _retry_after_s(e)
            if e.code not in _RETRIABLE_HTTP:
                break
        except Exception as e:
            # Network hiccup or a non-JSON body — retried via the loop.
            last_err = e
    _breaker_note(False)
    # Failure: keep the stale file (if any) rather than blowing it away.
    # Caller sees "error" so it can log + continue.
    return dest, f"error: {last_err}"


def _fetch_asset(name: str) -> None:
    """Refresh one asset snapshot, or stop with the actual reason.

    fetch() reports failures through its status so analytics jobs can carry
    on, but nothing downstream works without these files. When the old
    assets.deadlock-api.com host disappeared, that status went unread and
    the pipeline died a line later on a misleading FileNotFoundError.
    """
    dest = PATCH_CACHE / f"{name}.json"
    # A closed patch keeps the snapshot it had while it was live (M4): the
    # asset API only serves the current patch's items, so a refresh would put
    # today's names, costs and tiers on an old patch's tab. A closed patch
    # with no snapshot at all still gets one, the best there is.
    ttl = TTL_ASSETS if is_active_patch() else None
    # Large payloads (items.json is ~6 MB), so a longer timeout than analytics.
    _, status = fetch(f"{ASSETS_BASE}/{name}", dest, timeout=90, ttl=ttl)
    if status.startswith("error"):
        if not dest.exists():
            raise SystemExit(f"Could not fetch {ASSETS_BASE}/{name} ({status}) "
                             f"and there is no earlier snapshot to fall back on")
        print(f"  WARNING: {name} refresh failed ({status}); using the earlier snapshot")


def _prefer_shop_icons() -> None:
    """Make `image` each upgrade's own shop icon in the items snapshot.

    The API now serves `shop_image`, unique to each purchasable item, next
    to the old `image`, which is shared between unrelated items and missing
    altogether for some of them. Every consumer reads `image`, so it is
    normalised here. Wiki overrides still take priority at page-build time.
    """
    path = PATCH_CACHE / "items.json"
    with open(path, encoding="utf-8") as f:
        items = json.load(f)
    changed = False
    for it in items:
        if it.get("type") == "upgrade" and it.get("shop_image") \
                and it.get("image") != it["shop_image"]:
            it["image"] = it["shop_image"]
            it["image_webp"] = it.get("shop_image_webp") or it.get("image_webp")
            changed = True
    # Only rewrite after a fresh download: the file's mtime is what ages it
    # against TTL_ASSETS, so writing every run would stop it ever refreshing.
    if changed:
        _atomic_write(path, json.dumps(items, ensure_ascii=False).encode("utf-8"))


def is_playable(hero: dict) -> bool:
    """True for heroes in the live roster.

    `development_state` is the release signal. `in_development` alone isn't:
    the two newest heroes (Violet, Baba) still carry it with
    development_state "release" while appearing in tens of thousands of
    matches. Unreleased heroes have no development_state, so they keep being
    excluded. This list matches the API's own /v1/assets/heroes?only_active=true.
    """
    if not hero.get("player_selectable", False) or hero.get("disabled", False):
        return False
    return not hero.get("in_development", False) or hero.get("development_state") == "release"


def bootstrap_assets() -> None:
    """Fetch asset metadata + derive playable hero list, snapshot per-patch.

    Each patch keeps its own snapshot of heroes.json + items.json under
    cache/<patch_id>/. This way, when the asset CDN updates for a new
    patch (item rebalances, new items, etc.), the previous patch's
    display stays correct because it reads its frozen snapshot.

    A copy is also written to cache/ root for backwards compatibility
    with any scripts that still reference the old global path.
    """
    # Patch-snapshot path (canonical going forward). Assets only change
    # when Valve drops a patch, so use the longer asset TTL.
    _fetch_asset("heroes")
    _fetch_asset("items")
    _prefer_shop_icons()
    write_root_mirrors()


def write_root_mirrors() -> None:
    """Derive this patch's roster and stamp its snapshots into cache/ root.

    The refresh runs the live patch first and any backfill after it, so it
    calls this again for the live patch at the end (`--mirror-only`): the
    page build and the per-hero steps read the root copies.
    """
    # Mirror to cache/ root for legacy callers (build_page_data still
    # reads items_assets at module level; will migrate in a follow-up).
    # ALWAYS overwrite: the root mirror used to be written only when
    # missing, which froze it forever inside the persisted CI cache — a
    # hero or item added in a later patch would never become visible to
    # the root readers (batch_fetch_builds, batch_fetch_counters, and the
    # per-hero item metadata). Each patch's bootstrap now stamps its own
    # snapshot into the root, so within one patch's pipeline pass the
    # root always reflects that patch.
    _atomic_write(CACHE / "heroes.json", (PATCH_CACHE / "heroes.json").read_bytes())
    _atomic_write(CACHE / "items.json", (PATCH_CACHE / "items.json").read_bytes())

    with open(PATCH_CACHE / "heroes.json", encoding="utf-8") as f:
        heroes = json.load(f)
    playable = [h for h in heroes if is_playable(h)]
    payload = [{"id": h["id"], "name": h["name"], "class_name": h["class_name"]}
               for h in playable]
    dest = PATCH_CACHE / "playable_heroes.json"
    text = json.dumps(payload, indent=2).encode("utf-8")
    _atomic_write(dest, text)
    # Mirror to legacy global path for backwards compat — always
    # overwritten for the same staleness reason as the asset mirrors above.
    _atomic_write(CACHE / "playable_heroes.json", text)
    print(f"  playable heroes: {len(playable)} -> {dest.relative_to(PATCH_CACHE.parent.parent)}")


def hero_urls(hid: int) -> list[tuple[str, Path]]:
    base = "https://api.deadlock-api.com/v1/analytics"
    common = TIME_BOUNDS_QS
    return [
        # Long matches only, when inventories are full: the hero's category mix
        (f"{base}/item-stats?hero_id={hid}&{common}&min_duration_s={LONG_MATCH_S}",
         HERO_DATA / f"itemmix_{hid}.json"),
        # All MMR — no badge filter, full population
        (f"{base}/item-stats?hero_id={hid}&{common}&min_matches=20",
         HERO_DATA / f"itemstats_all_{hid}.json"),
        (f"{base}/item-permutation-stats?hero_id={hid}&comb_size=2&{common}",
         HERO_DATA / f"perm2_all_{hid}.json"),
        (f"{base}/hero-build-stats/{hid}?{common}&min_matches={ALL_MIN_MATCHES_BUILD}",
         HERO_DATA / f"buildstats_all_{hid}.json"),
        (f"{base}/ability-order-stats?hero_id={hid}&{common}&min_matches=50",
         HERO_DATA / f"abilityorder_all_{hid}.json"),
        # Phantom 1+ (high MMR)
        (f"{base}/item-stats?hero_id={hid}&{common}&min_matches=20&min_average_badge={HMMR_BADGE}",
         HERO_DATA / f"itemstats_hmmr_{hid}.json"),
        (f"{base}/item-permutation-stats?hero_id={hid}&comb_size=2&{common}&min_average_badge={HMMR_BADGE}",
         HERO_DATA / f"perm2_hmmr_{hid}.json"),
        (f"{base}/hero-build-stats/{hid}?{common}&min_matches={HMMR_MIN_MATCHES_BUILD}&min_average_badge={HMMR_BADGE}",
         HERO_DATA / f"buildstats_hmmr_{hid}.json"),
        (f"{base}/ability-order-stats?hero_id={hid}&{common}&min_matches=20&min_average_badge={HMMR_BADGE}",
         HERO_DATA / f"abilityorder_hmmr_{hid}.json"),
        # Ascendant 1+ — relaxed item/build floors since the slice is sparser
        (f"{base}/item-stats?hero_id={hid}&{common}&min_matches=10&min_average_badge={ASCENDANT_BADGE}",
         HERO_DATA / f"itemstats_asc_{hid}.json"),
        (f"{base}/item-permutation-stats?hero_id={hid}&comb_size=2&{common}&min_average_badge={ASCENDANT_BADGE}",
         HERO_DATA / f"perm2_asc_{hid}.json"),
        (f"{base}/hero-build-stats/{hid}?{common}&min_matches={ASC_MIN_MATCHES_BUILD}&min_average_badge={ASCENDANT_BADGE}",
         HERO_DATA / f"buildstats_asc_{hid}.json"),
        (f"{base}/ability-order-stats?hero_id={hid}&{common}&min_matches=10&min_average_badge={ASCENDANT_BADGE}",
         HERO_DATA / f"abilityorder_asc_{hid}.json"),
        # Eternus 1+ — floors relaxed further; expect empty data on niche heroes
        (f"{base}/item-stats?hero_id={hid}&{common}&min_matches=5&min_average_badge={ETERNUS_BADGE}",
         HERO_DATA / f"itemstats_eter_{hid}.json"),
        (f"{base}/item-permutation-stats?hero_id={hid}&comb_size=2&{common}&min_average_badge={ETERNUS_BADGE}",
         HERO_DATA / f"perm2_eter_{hid}.json"),
        (f"{base}/hero-build-stats/{hid}?{common}&min_matches={ETER_MIN_MATCHES_BUILD}&min_average_badge={ETERNUS_BADGE}",
         HERO_DATA / f"buildstats_eter_{hid}.json"),
        (f"{base}/ability-order-stats?hero_id={hid}&{common}&min_matches=5&min_average_badge={ETERNUS_BADGE}",
         HERO_DATA / f"abilityorder_eter_{hid}.json"),
    ]


def main() -> None:
    if "--mirror-only" in sys.argv[1:]:
        # Re-stamp the cache/ root mirrors on this patch without touching the
        # analytics; fetches the asset snapshots only if they are missing.
        print(f"Re-stamping cache/ root mirrors on {PATCH_ID} ({PATCH_TITLE})")
        if all((PATCH_CACHE / f"{n}.json").exists() for n in ("heroes", "items")):
            write_root_mirrors()
        else:
            bootstrap_assets()
        return

    # A closed patch's files are final once fetched for its bounded window
    # (fetch() re-fetches any that were fetched for another one), so they
    # never expire. The active patch uses the 2h analytics TTL so cron runs
    # pick up fresh aggregates.
    active = is_active_patch()
    ttl = None if not active else DEFAULT_TTL
    print(f"[1/3] Bootstrapping asset metadata for {PATCH_ID} ({PATCH_TITLE}) "
          f"[{'ACTIVE — using 2h TTL' if active else 'CLOSED — final window, then cached forever'}] …")
    bootstrap_assets()

    all_jobs: list[tuple[str, Path]] = [
        (f"https://api.deadlock-api.com/v1/analytics/hero-stats?{TIME_BOUNDS_QS}{badge}",
         PATCH_CACHE / f"hero_stats_{label}.json")
        for label, badge in (("all", ""), ("hmmr", f"&min_average_badge={HMMR_BADGE}"),
                             ("asc", f"&min_average_badge={ASCENDANT_BADGE}"),
                             ("eter", f"&min_average_badge={ETERNUS_BADGE}"))]

    print("[2/3] Building per-hero job list …")
    with open(CACHE / "playable_heroes.json", encoding="utf-8") as _f:
        heroes = json.load(_f)
    for h in heroes:
        all_jobs.extend(hero_urls(h["id"]))
    print(f"  {len(all_jobs)} endpoints across {len(heroes)} heroes (incl. 4 hero-stats)")

    print("[3/3] Fetching …")
    t0 = time.time()
    cached = ok = stale = err = 0
    # Worker count only sets concurrency-vs-latency; the global pacer in
    # fetch() is what enforces the 200 req/min IP cap. Cold analytics
    # queries run ~3s server-side, so 6 workers ≈ 2 req/s — still under
    # the pacer's ceiling.
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(fetch, u, d, 25, ttl): (u, d) for u, d in all_jobs}
        for i, fut in enumerate(as_completed(futures), 1):
            _, status = fut.result()
            if status == "cached":         cached += 1
            elif status == "ok":           ok += 1
            elif status == "stale-keep":   stale += 1
            else:                          err += 1
            if i % 25 == 0 or i == len(all_jobs):
                elapsed = time.time() - t0
                print(f"  {i}/{len(all_jobs)}  cached={cached} fetched={ok} stale-kept={stale} err={err}  {elapsed:.1f}s")
    print(f"\nDone in {time.time()-t0:.1f}s. cached={cached}, fetched={ok}, stale-kept={stale}, errors={err}")

    # Scattered errors are tolerable (the earlier file is kept), but when most
    # requests fail the "fresh" data is days old: fail the run rather than
    # rebuild the page over it and stamp it "updated just now" (M8).
    attempted = len(all_jobs) - cached
    missing = [d.name for _, d in all_jobs[:4] if not d.exists()]
    if missing or (attempted and err > attempted / 2):
        print(f"FATAL: {err}/{attempted} fetches failed"
              + (f"; no hero-stats file at all for {', '.join(missing)}" if missing else "")
              + " — systemic API failure")
        sys.exit(1)


if __name__ == "__main__":
    main()
