"""Shared path configuration. All scripts import from here.

Patch-aware: the active patch is set via the PATCH_ID env var (defaults to
the newest patch in PATCH_REGISTRY). All patch-specific cache and output data
lives under that patch's namespace, so multiple patches can coexist on disk
side-by-side.

Layout:
  cache/
    heroes.json, items.json, playable_heroes.json   ← shared assets
    build_files/                                     ← shared build details
    <patch_id>/
      hero_stats_all.json, hero_stats_hmmr.json     ← patch-specific
      hero_data/                                     ← patch-specific
  heroes/
    <patch_id>/                                      ← patch-specific outputs
      *_build.json
"""
import json
import os
from pathlib import Path

# scripts/ lives one level under the repo root.
ROOT = Path(__file__).resolve().parent.parent
# The patch registry lives in data, not code: scripts/detect_patches.py
# refreshes it from the changelog feed on every pipeline run, so a new
# Valve patch is picked up without a source edit. This module never hits
# the network — it just reads whatever detect_patches last committed.
REGISTRY_PATH = ROOT / "patches.json"

# Fallback seed, used only when patches.json is missing or unreadable
# (fresh clone before the first detect run). Kept deliberately small —
# patches.json is the source of truth.
#
# Conventions (enforced by detect_patches.py):
#   - The numeric id is the forums.playdeadlock.com changelog thread id
#     (e.g. threads/06-30-2026-update.146261/ → patch_146261). The thread
#     links are served by https://api.deadlock-api.com/v2/patches.
#   - min_ts is the patch's go-live moment: the Steam announcement epoch
#     from ISteamNews GetNewsForApp (appid 1422450), NOT the forum RSS
#     pub_date (XenForo bumps that on every hotfix edit).
#   - max_ts closes a patch at the next one's min_ts. The newest patch has
#     no max_ts (open-ended). Closed patches are fetched with
#     max_unix_timestamp so their aggregates never blend in later matches.
_SEED_REGISTRY = {
    "patch_125825": {"title": "04-10-2026 Update", "min_ts": 1775880233, "max_ts": 1777592780},
    "patch_129989": {"title": "04-30-2026 Update", "min_ts": 1777592780, "max_ts": 1779486662},
    "patch_135477": {"title": "05-22-2026 Update", "min_ts": 1779486662, "max_ts": 1782840134},
    "patch_146261": {"title": "06-30-2026 Update", "min_ts": 1782840134},
}


def _load_registry() -> dict:
    try:
        with open(REGISTRY_PATH, encoding="utf-8") as f:
            loaded = json.load(f)
        # Guard against a truncated/garbage file silently emptying the
        # pipeline's idea of what patches exist.
        if isinstance(loaded, dict) and loaded and all(
                isinstance(v, dict) and "min_ts" in v for v in loaded.values()):
            return loaded
    except FileNotFoundError:
        pass
    except Exception as e:  # malformed JSON, permissions, ...
        print(f"[_paths] WARNING: {REGISTRY_PATH} unreadable ({e}); using seed registry")
    return _SEED_REGISTRY


PATCH_REGISTRY = _load_registry()
# Patch ids are forum thread ids, so they grow monotonically — but they
# are strings of varying length, and lexicographic order breaks the day
# thread ids gain a digit. Always order by min_ts.
PATCH_IDS_BY_AGE = sorted(PATCH_REGISTRY, key=lambda p: PATCH_REGISTRY[p].get("min_ts", 0))
# The live patch: the one with no upper bound on its match window.
ACTIVE_PATCH_ID = PATCH_IDS_BY_AGE[-1] if PATCH_IDS_BY_AGE else ""


# --- fetch windows --------------------------------------------------------
# A cached analytics file is only as good as the match window it was fetched
# for. While a patch is live its files carry a lower bound only; once it
# closes they must be fetched again with its upper bound, or the closed patch
# keeps whatever its last live run saw (cut short, or blended with the next
# patch's matches if detection lagged). batch_fetch.fetch() records each
# file's window in a `_windows.json` next to it, and a closed patch's files
# count as final only when their recorded window is the patch's full one.
WINDOWS_FILE = "_windows.json"


def window_key(min_ts, max_ts) -> str:
    """The canonical text of a match window, as recorded per file."""
    return f"{min_ts if min_ts is not None else ''}..{max_ts if max_ts else ''}"


def patch_window(patch_id: str) -> str:
    meta = PATCH_REGISTRY.get(patch_id, {})
    return window_key(meta.get("min_ts", 0), meta.get("max_ts"))


def read_windows(directory: Path) -> dict:
    """{filename: window} recorded for the files in `directory` ({} if none)."""
    try:
        with open(directory / WINDOWS_FILE, encoding="utf-8") as f:
            loaded = json.load(f)
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


def windows_complete(directory: Path, expected: str, pattern: str = "*.json") -> bool:
    """Every analytics file in `directory` matching `pattern` was fetched for
    exactly the window `expected`."""
    recorded = read_windows(directory)
    return all(recorded.get(p.name) == expected
               for p in directory.glob(pattern) if p.name != WINDOWS_FILE)


def _page_inputs_complete(patch_id: str) -> bool:
    """Does this patch have what the page build reads for it?

    Hero JSONs alone aren't enough. They're committed, but the tab's matchups
    and build clusters come from cache/, which isn't, so a checkout can have
    the former without the latter. Matchups are the last thing a pass fetches,
    so a full set of them stands in for the whole cache. Hero JSONs from an
    older spec count as missing too: the reference tab would otherwise keep
    showing the old model next to the current one.
    """
    try:
        # The page's flip needs the classic builds of this patch as well.
        for hero_dir in (ROOT / "heroes" / patch_id, CACHE / "classic_heroes" / patch_id):
            hero_file = next(hero_dir.glob("*_build.json"), None)
            if hero_file is None:
                return False
            with open(hero_file, encoding="utf-8") as f:
                if json.load(f).get("spec_version") != SPEC_VERSION:
                    return False
        with open(CACHE / patch_id / "playable_heroes.json", encoding="utf-8") as f:
            n = len(json.load(f))
    except (OSError, ValueError):
        return False
    counters = CACHE / patch_id / "counters"
    n_counters = sum(1 for p in counters.glob("*.json") if p.name != WINDOWS_FILE)
    if n_counters < n * (n - 1):
        return False
    return cache_on_final_window(patch_id)


def cache_on_final_window(patch_id: str) -> bool:
    """Was every analytics file of a closed patch re-fetched for its full,
    bounded window? (Files from its live runs stop early.) An empty folder
    doesn't count as done. Always true for the live patch, whose window is
    open. The refresh only rebuilds a closed patch's hero JSONs once this
    holds, so one hero can't mix windows (C2).
    """
    if not PATCH_REGISTRY.get(patch_id, {}).get("max_ts"):
        return True
    expected = patch_window(patch_id)
    pc = CACHE / patch_id
    return all(any(p.name != WINDOWS_FILE for p in d.glob(pattern))
               and windows_complete(d, expected, pattern)
               for d, pattern in ((pc, "hero_stats_*.json"), (pc / "hero_data", "*.json"),
                                  (pc / "counters", "*.json")))


# The page opens on Phantom+ (`mmrSlice = 'high'` in build_page.py), so a patch
# is only worth a tab if that slice has a build for most of the roster. Gating
# on all-MMR match counts instead shipped tabs where all 44 heroes read
# "No build available": all-MMR crosses any threshold long before Phantom+
# (≈2% of matches) clears the optimizer's per-item sample floor.
SHIP_SLICE = "high_mmr"
SHIP_MIN_COVERAGE = 0.8


def ship_coverage(patch_id: str) -> float:
    """Share of the patch's committed hero JSONs whose Phantom+ recommended
    (synergy ILP) build has any items. 0.0 when the patch has no hero JSONs."""
    files = list((ROOT / "heroes" / patch_id).glob("*_build.json"))
    if not files:
        return 0.0
    built = 0
    for hero_file in files:
        try:
            with open(hero_file, encoding="utf-8") as f:
                items = json.load(f).get("items", {})
        except (OSError, ValueError):
            continue
        if ((items.get(SHIP_SLICE) or {}).get("synergy_ilp") or {}).get("picks"):
            built += 1
    return built / len(files)


def is_shippable(patch_id: str) -> bool:
    return ship_coverage(patch_id) >= SHIP_MIN_COVERAGE


def page_patches(ordered_newest_first: list[str]) -> tuple[str | None, str | None]:
    """(current, reference): the two patches the page ships.

    The current tab is the newest shippable patch, and the reference tab the
    next older shippable one. A short-lived patch (a hotfix split off by
    detect_patches, live for a few hours) is skipped rather than shipped
    empty. When nothing qualifies, current is None and the caller falls back.
    build_page_data.py and patches_to_refresh() both call this, so the
    refresh backfills exactly the patches the page is going to show.
    """
    shippable = [pid for pid in ordered_newest_first if is_shippable(pid)]
    return (shippable[0] if shippable else None,
            shippable[1] if len(shippable) > 1 else None)


def patches_to_refresh() -> list[str]:
    """Patches the scheduled refresh should process, the live one FIRST.

    The live patch goes first so a failing backfill (the hourly API cap, a
    hero that errors only on a short closed patch) can never block it; the
    workflow treats backfill failures as warnings and then re-stamps the
    cache/ root mirrors on the live patch (`batch_fetch.py --mirror-only`).

    Normally that's just the live patch. The page also ships older patches
    (see page_patches), which already have their data from their time as the
    live patch, unless they opened and closed while the pipeline was down or
    between two runs, or closed before their matchups had all been fetched.
    Backfill those so no shipped tab is left with missing data. Closed patches
    are cached forever, so this is a one-off cost. The patch just before the
    live one is also backfilled when it has never been processed at all, since
    without hero JSONs page_patches can't judge it.
    """
    out = [ACTIVE_PATCH_ID]
    newest_first = list(reversed(PATCH_IDS_BY_AGE))
    wanted = [pid for pid in page_patches(newest_first) if pid]
    if len(PATCH_IDS_BY_AGE) > 1:
        previous = PATCH_IDS_BY_AGE[-2]
        if not any((ROOT / "heroes" / previous).glob("*_build.json")):
            wanted.append(previous)
    for pid in dict.fromkeys(wanted):  # newest first, deduped
        if pid != ACTIVE_PATCH_ID and not _page_inputs_complete(pid):
            out.append(pid)
    return out


# Match data from about 2026-01-27 to 2026-04-05 has duplicate open item rows
# for ~8% of players (13-15 "held" items). Every aggregate here is computed
# server-side, so it can't be deduped locally: refuse windows that reach into it.
DUPLICATE_ROW_WINDOW_END = 1775433600  # 2026-04-06 00:00 UTC

PATCH_ID = os.environ.get("PATCH_ID") or ACTIVE_PATCH_ID
if PATCH_ID not in PATCH_REGISTRY and not os.environ.get("ALLOW_UNKNOWN_PATCH"):
    # An unknown id has no window: every fetch would cover all matches since
    # launch, and the run would commit a stray heroes/<id>/ folder.
    raise SystemExit(f"PATCH_ID={PATCH_ID!r} is not in patches.json (newest: "
                     f"{', '.join(PATCH_IDS_BY_AGE[-3:])}). "
                     f"Set ALLOW_UNKNOWN_PATCH=1 to run it anyway.")
_meta = PATCH_REGISTRY.get(PATCH_ID, {})
if _meta.get("min_ts", 0) < DUPLICATE_ROW_WINDOW_END and not os.environ.get("ALLOW_DUPLICATE_ROW_WINDOW"):
    raise SystemExit(f"{PATCH_ID} starts before 2026-04-06, inside the duplicate-row "
                     f"artefact window, which nothing here can dedupe. Set "
                     f"ALLOW_DUPLICATE_ROW_WINDOW=1 to run it anyway.")
PATCH_TITLE = _meta.get("title", PATCH_ID)
PATCH_MIN_TS = _meta.get("min_ts", 0)
PATCH_MAX_TS = _meta.get("max_ts")  # None → open-ended (the live patch)
# Query-string fragment shared by every analytics fetch. Closed patches get
# an upper bound so re-fetches stay pure even after the game moves on.
TIME_BOUNDS_QS = f"min_unix_timestamp={PATCH_MIN_TS}" + (
    f"&max_unix_timestamp={PATCH_MAX_TS}" if PATCH_MAX_TS else "")
# Deadlock badge_level encoding: tier * 10 + sub-tier (1..6).
# Phantom 1 = 91, Ascendant 1 = 101, Eternus 1 = 111. What share of players
# these select changes with every ranked season: rank_distribution.html
# measures it.
HMMR_BADGE = 91       # Phantom 1+
ASCENDANT_BADGE = 101  # Ascendant 1+
ETERNUS_BADGE = 111    # Eternus 1+
SPEC_VERSION = "1.4.0"  # bumped — time-adjusted item scores + soul budget, sibling items, ability orders on a common prefix, max_order_archetypes, matchup-net counters

CACHE = ROOT / "cache"
ASSETS = ROOT / "assets"

# Which build system this run produces. The default is the current 12-item
# one. BUILD_SYSTEM=classic re-runs the build steps under the old 16-item rules
# on the same fetched data, for the page's flip. Its hero JSONs stay in cache/
# because they are derived data that only the page's overlay reads.
CLASSIC = os.environ.get("BUILD_SYSTEM") == "classic"
HERO_ROOT = CACHE / "classic_heroes" if CLASSIC else ROOT / "heroes"
PAGE_DATA = CACHE / ("page_data_classic.json" if CLASSIC else "page_data.json")
BUILD_FILES = CACHE / "build_files"  # shared (build details by ID)

# Patch-specific directories
PATCH_CACHE = CACHE / PATCH_ID
HERO_DATA = PATCH_CACHE / "hero_data"
HERO_OUT = HERO_ROOT / PATCH_ID

for d in (CACHE, BUILD_FILES, ASSETS, ASSETS / "heroes", ASSETS / "items", ASSETS / "abilities",
          PATCH_CACHE, HERO_DATA, HERO_OUT):
    d.mkdir(parents=True, exist_ok=True)
