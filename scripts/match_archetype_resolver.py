"""Resolve match-only ability-priority archetypes into concrete item builds.

Match-only archetypes (introduced in §3.6) are max-order ability ladders
observed in raw `/v1/analytics/ability-order-stats` data that have no
published Steam template. The page falls back to the recommended ILP
build for these, but ideally we'd surface the items that the actual
players running this priority buy.

This module bridges the gap by:

  1. Pulling top Warden candidates from /v1/analytics/scoreboards/players
     for the hero+slice the archetype belongs to.
  2. Querying each candidate's ability-order-stats and matching the
     archetype's max-order fingerprint against their observed
     sequences. Every account whose data contains at least one
     matching sequence gets collected.
  3. Issuing a single /v1/analytics/item-stats query with
     account_ids=[all matched accounts] to get aggregated item stats
     across only those players' matches.
  4. Aggregating into a full inventory from what those players still
     hold at match end, inside the hero's category bands.

Results are cached per (patch_id, hero_id, slice, fingerprint) in
cache/match_archetype_resolutions/ and committed. Each file says what it
found and whether that can still change (see RESOLUTION FILE CONTRACT
below); _work_needed() decides what an existing file still needs:

  - final (resolved over a closed patch's bounded window): nothing, except
    re-picking items when RESOLUTION_SCHEMA moves on (one request).
  - "resolved" on the live patch: kept while the patch is live. Once it
    closes, its items are re-picked over the final window from the stored
    accounts (one request) and it becomes final.
  - "thin" / "no_match" on the live patch: swept again every
    RETRY_AFTER_S (early in a patch the scoreboards are short), and once
    more over the final window when the patch closes.

RESOLUTION FILE CONTRACT (read by build_page_data.py):
  status   "resolved"  items is a build from >= MIN_FINGERPRINT_MATCHES
                       matches of players running this order.
           "thin"      players were found, but their fingerprint matches
                       total fewer than MIN_FINGERPRINT_MATCHES; items is
                       kept for inspection but is not a build to show.
           "no_match"  no scanned player runs this order (enough), or
                       they have no item data; items is [].
  final    true once resolved over the patch's closed window: it will not
           change. false while the patch is live: it may be re-resolved.
  window   the match window it was resolved over ("min..max").
  candidates_scanned, matching_account_count,
  total_matches_in_fingerprint: the evidence behind the status.
  No file means not resolved yet. A file without `status` predates the
  contract; status_of() derives one from items and match totals.

Run as a module to resolve a single archetype:

    python scripts/match_archetype_resolver.py --hero 25 --slice eter \\
        --fingerprint 2702908623,2656490109,2751689917 --patch patch_129989

Or as a bulk pass (called from run_all_heroes.py via a new flag):

    python scripts/match_archetype_resolver.py --bulk --patch patch_129989
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import (  # noqa: E402
    ROOT, CACHE, PATCH_REGISTRY, PATCH_CACHE, ACTIVE_PATCH_ID,
    HMMR_BADGE, ASCENDANT_BADGE, ETERNUS_BADGE, patch_window,
)
from batch_fetch import (  # noqa: E402
    _HEADERS, _RETRIABLE_HTTP, _retry_after_s, _pace, _pace_penalty,
)
from build_hero_output import build_lineage_map, phase_for  # noqa: E402
from inventory import CATEGORIES, RESOLUTION_SCHEMA, classic_picks, one_per_lineage, select_picks  # noqa: E402


RESOLUTIONS_DIR = CACHE / "match_archetype_resolutions"
RESOLUTIONS_DIR.mkdir(parents=True, exist_ok=True)

SLICE_BADGE = {"all": None, "hmmr": HMMR_BADGE, "asc": ASCENDANT_BADGE, "eter": ETERNUS_BADGE}

# Per-slice scoreboard top-N to scan. Eternus+ is sparse so a deeper
# sweep is worth the API cost; all-MMR rarely needs more than the top 100.
SLICE_CANDIDATE_DEPTH = {"all": 100, "hmmr": 300, "asc": 500, "eter": 1500}

# Minimum matches in a player's sequence for it to count as a "match"
# against the archetype fingerprint. Below this we treat the player as
# an incidental visitor to the fingerprint rather than a representative.
MIN_PLAYER_SEQUENCE_MATCHES = 3
# The item query can't be limited to the matches where a player ran this
# order: it aggregates all of their matches on the hero in the window. So an
# account only counts when this order is at least this share of its matches
# there; otherwise its other builds would dominate the result.
MIN_ACCOUNT_FINGERPRINT_SHARE = 0.5
# Below this many fingerprint matches in total, the result is "thin": a few
# players' item choices are not a build.
MIN_FINGERPRINT_MATCHES = 30
# How long a thin or empty result on the live patch stands before the next sweep.
RETRY_AFTER_S = 2 * 86400
# Transient server errors. One of these on a single account check used to
# abort the whole archetype and waste the requests it had already made (C1).
# They are retried with a backoff in the calling worker only; unlike the
# rate-limit codes they don't push back every other request's pace.
_TRANSIENT_5XX = frozenset({500, 502, 504})
# Version of the account filter (_account_hits) that chose a file's
# matching_accounts; files without it predate the X3 filters.
ACCOUNT_FILTER = 1


def _api_get(url: str, retries: int = 3, backoff: float = 8.0) -> object:
    """JSON GET through the shared pacer, with backoff on Cloudflare 403/429,
    load-shed 503s and transient 500/502/504s.

    Every failure raises: a non-2xx answer, a timeout, a body that isn't JSON.
    An empty answer looks like "this player doesn't match", and the result
    would be committed as if nobody did (H2). Raising leaves the archetype
    outstanding for the next pass. With the API's 2,500 requests/hour cap, a
    deep sweep does run into throttling, so it waits as long as Retry-After says.
    """
    for attempt in range(retries):
        _pace()  # the same global pacer as every other fetch (L3)
        try:
            req = urllib.request.Request(url, headers=_HEADERS)
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if attempt == retries - 1:
                raise
            if e.code in _RETRIABLE_HTTP:
                _pace_penalty(time.monotonic() + max(backoff * (attempt + 1), _retry_after_s(e)))
            elif e.code in _TRANSIENT_5XX:
                time.sleep(backoff * (attempt + 1))
            else:
                raise
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            if attempt == retries - 1:
                raise
    raise RuntimeError("unreachable")


def _max_order_fingerprint(seq: list[int], k: int = 3) -> tuple[int, ...]:
    """Same algorithm as build_page_data._max_order_from_sequence.

    Returns the first k abilities ordered by when their tier-3 (4th
    occurrence in the 16-step ladder) lands.
    """
    counts: dict[int, int] = {}
    max_position: dict[int, int] = {}
    for i, aid in enumerate(seq or []):
        counts[aid] = counts.get(aid, 0) + 1
        if counts[aid] == 4:
            max_position[aid] = i
    ordered = sorted(max_position.items(), key=lambda x: x[1])
    return tuple(aid for aid, _ in ordered)[:k]


def _cache_path(patch_id: str, hero_id: int, slice_label: str,
                fingerprint: tuple[int, ...]) -> Path:
    h = hashlib.sha1(",".join(str(a) for a in fingerprint).encode()).hexdigest()[:10]
    return RESOLUTIONS_DIR / patch_id / f"{hero_id}_{slice_label}_{h}.json"


def _scoreboard_candidates(hero_id: int, bounds_qs: str,
                           badge: int | None, depth: int,
                           sort_by: str = "matches") -> list[int]:
    badge_q = f"&min_average_badge={badge}" if badge is not None else ""
    url = (
        "https://api.deadlock-api.com/v1/analytics/scoreboards/players"
        f"?hero_id={hero_id}"
        f"&{bounds_qs}"
        f"{badge_q}"
        f"&sort_by={sort_by}&sort_direction=desc"
        f"&limit={depth}&min_matches=5"
    )
    rows = _api_get(url)
    return [r["account_id"] for r in rows if isinstance(r, dict) and r.get("account_id")]


def _account_sequences(hero_id: int, account_id: int, bounds_qs: str,
                       badge: int | None) -> list[dict]:
    badge_q = f"&min_average_badge={badge}" if badge is not None else ""
    url = (
        "https://api.deadlock-api.com/v1/analytics/ability-order-stats"
        f"?hero_id={hero_id}"
        f"&{bounds_qs}"
        f"{badge_q}"
        f"&account_ids={account_id}"
        "&min_matches=1"
    )
    return _api_get(url) or []


def _account_hits(hero_id: int, account_id: int, bounds_qs: str,
                  badge: int | None, target_fp: tuple[int, ...]) -> list[dict]:
    """The account's ability sequences that count toward this fingerprint,
    or [] when the account doesn't count.

    Two filters (stats X3): a sequence needs MIN_PLAYER_SEQUENCE_MATCHES, and
    the account only counts when this order is at least
    MIN_ACCOUNT_FINGERPRINT_SHARE of its matches on the hero in the window,
    because the item query aggregates all of them.
    """
    seqs = _account_sequences(hero_id, account_id, bounds_qs, badge)
    hits = [s for s in seqs
            if _max_order_fingerprint(s.get("abilities") or []) == target_fp
            and s.get("matches", 0) >= MIN_PLAYER_SEQUENCE_MATCHES]
    all_matches = sum(s.get("matches", 0) for s in seqs)
    if all_matches and sum(h.get("matches", 0) for h in hits) < MIN_ACCOUNT_FINGERPRINT_SHARE * all_matches:
        return []  # mostly plays something else: its item stats would be too
    return hits


def _filter_accounts(hero_id: int, accounts: list[int], bounds_qs: str,
                     badge: int | None, target_fp: tuple[int, ...],
                     workers: int = 4, verbose: bool = False) -> tuple[list[int], int, int]:
    """(matching accounts in input order, their fingerprint matches, wins).

    One sequence request per account. Requests go through the shared pacer
    (L3), so the worker count only overlaps latency; it can't push the pool
    past the 200/min IP cap. _api_get raises on failure, and so does this.
    """
    hits_of: dict[int, list[dict]] = {}
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_account_hits, hero_id, a, bounds_qs, badge, target_fp): a
                for a in accounts}
        for i, fut in enumerate(as_completed(futs), 1):
            hits_of[futs[fut]] = fut.result()
            if verbose and (i % 100 == 0 or i == len(accounts)):
                matched = sum(1 for h in hits_of.values() if h)
                print(f"    {i}/{len(accounts)} checked  matched={matched}  "
                      f"({time.time()-t0:.1f}s)")
    matching = [a for a in accounts if hits_of.get(a)]
    total_matches = sum(h.get("matches", 0) for a in matching for h in hits_of[a])
    total_wins = sum(h.get("wins", 0) for a in matching for h in hits_of[a])
    return matching, total_matches, total_wins


def _status_for(picks: list, total_matches: int) -> str:
    if not picks:
        return "no_match"
    return "thin" if total_matches < MIN_FINGERPRINT_MATCHES else "resolved"


def _account_items(hero_id: int, account_ids: list[int], bounds_qs: str,
                   badge: int | None) -> list[dict]:
    """Single aggregated item-stats query for a population of accounts."""
    if not account_ids:
        return []
    badge_q = f"&min_average_badge={badge}" if badge is not None else ""
    ids_q = ",".join(str(a) for a in account_ids)
    url = (
        "https://api.deadlock-api.com/v1/analytics/item-stats"
        f"?hero_id={hero_id}"
        f"&{bounds_qs}"
        f"{badge_q}"
        f"&account_ids={ids_q}"
        "&min_matches=1"
    )
    return _api_get(url) or []


def _read_resolution(path: Path) -> dict | None:
    if not path.exists() or path.stat().st_size < 2:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def status_of(resolution: dict) -> str:
    """The contract status of a resolution, derived for files that predate it."""
    if resolution.get("status"):
        return resolution["status"]
    if not resolution.get("items"):
        return "no_match"
    if (resolution.get("total_matches_in_fingerprint") or 0) < MIN_FINGERPRINT_MATCHES:
        return "thin"
    return "resolved"


def _work_needed(resolution: dict | None, patch_id: str, now: float | None = None) -> str | None:
    """What a stored resolution still needs: None, "repick" (items again from
    the stored accounts: one request) or "sweep" (the full candidate scan)."""
    if resolution is None:
        return "sweep"
    now = time.time() if now is None else now
    status = status_of(resolution)
    closed = bool(PATCH_REGISTRY.get(patch_id, {}).get("max_ts"))
    stale_schema = resolution.get("schema", 1) < RESOLUTION_SCHEMA
    if resolution.get("final") and resolution.get("window") == patch_window(patch_id):
        return "repick" if stale_schema and status != "no_match" else None
    if status == "resolved":
        # Over the final window once the patch closes; until then it stands.
        return "repick" if closed or stale_schema else None
    if closed:
        return "sweep"  # one last look over the final window, then final
    if now - (resolution.get("resolved_at_unix") or 0) >= RETRY_AFTER_S:
        return "sweep"
    return None


def _is_current(resolution: dict | None, patch_id: str) -> bool:
    return _work_needed(resolution, patch_id) is None


def _load_items(patch_id: str | None = None) -> dict:
    """The patch's own item snapshot (names, costs and tiers change between
    patches), else the live one in cache/ root."""
    path = CACHE / patch_id / "items.json" if patch_id else None
    if path is None or not path.exists():
        path = CACHE / "items.json"
    with open(path, encoding="utf-8") as f:
        return {i["id"]: i for i in json.load(f)}


def _write_resolution(path: Path, result: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    os.replace(tmp, path)


def _decorate(stats: list[dict], items_by_id: dict, count) -> list[dict]:
    """Candidates from one population's item stats, best first. Score = count(s)
    relative to the highest count, weighted by raw WR. Same shape as the
    joint_archetypes "items" dict so the page can render uniformly."""
    most = max((count(s) for s in stats), default=1) or 1
    decorated = []
    for s in stats:
        it = items_by_id.get(s.get("item_id"))
        if not it or it.get("type") != "upgrade" or it.get("item_slot_type") not in CATEGORIES:
            continue
        if count(s) <= 0:
            continue
        wr = s["wins"] / s["matches"]
        pick_rate_pop = count(s) / most
        sell_s = s.get("avg_sell_time_s") or 0
        decorated.append({
            "item_id": s["item_id"],
            "name": it["name"],
            "category": it["item_slot_type"],
            "tier": it["item_tier"],
            "cost": it["cost"],
            "matches": s["matches"],
            "wins": s["wins"],
            "win_rate": round(wr, 4),
            "personal_pick_rate": round(pick_rate_pop, 4),
            "avg_buy_time_s": round(s.get("avg_buy_time_s", 0), 1),
            "phase": phase_for(s.get("avg_buy_time_s", 0)),
            "avg_sell_time_s": round(sell_s, 1) if sell_s else None,
            "is_active": bool(it.get("is_active_item")),
            "imbue": it.get("imbue"),
            "score": round(pick_rate_pop * wr, 4),
        })
    decorated.sort(key=lambda c: -c["score"])
    return decorated


def _select_items(stats: list[dict], category_bands: dict | None,
                  patch_id: str | None = None) -> list[dict]:
    """Choose a full inventory by how often these players still hold each item at
    match end. Counting held rather than bought matters: every chain's cheap
    components are bought nearly every match, then absorbed."""
    items_by_id = _load_items(patch_id)
    ancestors_of, lineage_canon = build_lineage_map(items_by_id)

    def held(s: dict) -> int:
        return max(0, s.get("matches", 0) - (s.get("sold") or 0))

    ranked = _decorate(stats, items_by_id, held)
    # RESOLUTION_SCHEMA 3: with ancestors_of, items built from the same
    # component are siblings, not one chain, so both can be kept. Passed only
    # where inventory.one_per_lineage takes it.
    if _ONE_PER_LINEAGE_TAKES_ANCESTORS:
        kept = one_per_lineage(ranked, lineage_canon, ancestors_of=ancestors_of)
    else:
        kept = one_per_lineage(ranked, lineage_canon)
    return select_picks(kept, category_bands)


_ONE_PER_LINEAGE_TAKES_ANCESTORS = "ancestors_of" in inspect.signature(one_per_lineage).parameters


def _select_classic_items(stats: list[dict], patch_id: str | None = None) -> list[dict]:
    """The same players' build under the classic rules, for the page's flip."""
    return classic_picks(_decorate(stats, _load_items(patch_id), lambda s: s.get("matches", 0)))


def resolve_archetype(
    hero_id: int,
    slice_label: str,
    fingerprint: tuple[int, ...],
    patch_id: str,
    use_cache: bool = True,
    candidate_workers: int = 4,
    verbose: bool = False,
    category_bands: dict | None = None,
) -> dict:
    """Resolve a single match-only archetype to a concrete item list.

    Returns:
      {
        "fingerprint": [...],
        "candidates_scanned": N,
        "matching_accounts": [...],
        "matching_account_count": M,
        "total_matches": T,
        "total_wins": W,
        "mean_win_rate": ...,
        "items": [item_dict, ...],  # a full inventory, best first
        "from_cache": bool,
      }
    """
    cache_path = _cache_path(patch_id, hero_id, slice_label, fingerprint)
    cached = _read_resolution(cache_path) if use_cache else None
    work = _work_needed(cached, patch_id)
    if work is None:
        cached["from_cache"] = True
        return cached

    _pmeta = PATCH_REGISTRY[patch_id]
    bounds_qs = f"min_unix_timestamp={_pmeta['min_ts']}"
    if _pmeta.get("max_ts"):
        # Closed patch — bound the window so archetypes stay era-pure.
        bounds_qs += f"&max_unix_timestamp={_pmeta['max_ts']}"
    closed = bool(_pmeta.get("max_ts"))
    window = patch_window(patch_id)
    badge = SLICE_BADGE[slice_label]

    if work == "repick":
        # No new candidate scan: the stored accounts are re-checked and the
        # items picked again. _api_get raises on any failure, so an empty
        # answer is the API's real one.
        accounts = list(cached.get("matching_accounts") or [])
        refiltered = {}
        if accounts and (cached.get("account_filter") != ACCOUNT_FILTER
                         or cached.get("window") != window):
            # Accounts chosen before the X3 filters, or over another window
            # (the patch has closed since): re-check each one, so the shown
            # build and its totals obey the same rules as a fresh sweep (C3).
            # One request per stored account, usually tens.
            accounts, total_matches, total_wins = _filter_accounts(
                hero_id, accounts, bounds_qs, badge, tuple(fingerprint),
                candidate_workers, verbose)
            refiltered = {
                "matching_accounts": accounts,
                "matching_account_count": len(accounts),
                "total_matches_in_fingerprint": total_matches,
                "total_wins_in_fingerprint": total_wins,
                "mean_win_rate_in_fingerprint": (round(total_wins / total_matches, 4)
                                                 if total_matches else None),
            }
        stats = _account_items(hero_id, accounts, bounds_qs, badge)
        items = _select_items(stats, category_bands, patch_id)
        status = (_status_for(items, refiltered["total_matches_in_fingerprint"]) if refiltered
                  else status_of(cached) if items else "no_match")
        result = {**cached, **refiltered, "account_filter": ACCOUNT_FILTER,
                  "schema": RESOLUTION_SCHEMA, "status": status,
                  "final": closed, "window": window, "items": items,
                  # Schema 1 picked items by the classic rules, so its items
                  # are the classic build; every later schema is recomputed.
                  "classic_items": (cached["items"] if cached.get("schema", 1) < 2
                                    else _select_classic_items(stats, patch_id)),
                  "resolved_at_unix": int(time.time()), "from_cache": False}
        _write_resolution(cache_path, result)
        return result

    depth = SLICE_CANDIDATE_DEPTH[slice_label]
    target_fp = tuple(fingerprint)

    if verbose:
        print(f"  resolving hero={hero_id} slice={slice_label} fp={target_fp}")
        print(f"  scoreboard depth={depth} badge={badge}")

    # Pool candidates from two sort orderings — "by matches" catches
    # high-volume players, "by winrate" catches outlier-WR specialists
    # like the 86.96%/23-match Warden case. Dedupe across both lists.
    matches_candidates = _scoreboard_candidates(hero_id, bounds_qs, badge, depth, sort_by="matches")
    winrate_candidates = _scoreboard_candidates(hero_id, bounds_qs, badge, depth, sort_by="winrate")
    candidates = list(dict.fromkeys(matches_candidates + winrate_candidates))
    if verbose:
        print(f"  {len(candidates)} unique candidates ({len(matches_candidates)} by matches, "
              f"{len(winrate_candidates)} by winrate)")

    matching_accounts, total_matches, total_wins = _filter_accounts(
        hero_id, candidates, bounds_qs, badge, target_fp, candidate_workers, verbose)

    if verbose:
        print(f"  {len(matching_accounts)} accounts contribute to this archetype")

    # Fetch aggregated item-stats for the matched accounts. account_ids
    # is a list query — the API joins them into "matches involving any
    # of these accounts" which is the right scope for the bundle.
    items = _account_items(hero_id, matching_accounts, bounds_qs, badge)
    picks = _select_items(items, category_bands, patch_id)
    status = _status_for(picks, total_matches)

    result = {
        "schema": RESOLUTION_SCHEMA,
        "status": status,
        "final": closed,
        "window": window,
        "fingerprint": list(target_fp),
        "patch_id": patch_id,
        "hero_id": hero_id,
        "slice": slice_label,
        "candidates_scanned": len(candidates),
        "matching_accounts": matching_accounts,
        "matching_account_count": len(matching_accounts),
        "account_filter": ACCOUNT_FILTER,
        "total_matches_in_fingerprint": total_matches,
        "total_wins_in_fingerprint": total_wins,
        "mean_win_rate_in_fingerprint": round(total_wins / total_matches, 4) if total_matches else None,
        "items": picks,
        "classic_items": _select_classic_items(items, patch_id),
        "resolved_at_unix": int(time.time()),
        "from_cache": False,
    }
    _write_resolution(cache_path, result)
    return result


def _parse_fingerprint(s: str) -> tuple[int, ...]:
    return tuple(int(x) for x in s.split(",") if x.strip())


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hero", type=int, required=False)
    ap.add_argument("--slice", choices=tuple(SLICE_BADGE), required=False)
    ap.add_argument("--fingerprint", help="Comma-separated ability_ids of the max-order fingerprint")
    ap.add_argument("--patch", default=ACTIVE_PATCH_ID)
    ap.add_argument("--bulk", action="store_true",
                    help="Resolve every match-only archetype for every hero in the patch")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--dry-run", action="store_true",
                    help="With --bulk: report how many archetypes are still "
                         "unresolved and exit without calling the API.")
    args = ap.parse_args()

    if args.bulk:
        _bulk(args.patch, use_cache=not args.no_cache, verbose=not args.quiet,
              dry_run=args.dry_run)
        return

    if not (args.hero and args.slice and args.fingerprint):
        ap.error("specify --hero, --slice, and --fingerprint OR --bulk")
    fp = _parse_fingerprint(args.fingerprint)
    result = resolve_archetype(
        args.hero, args.slice, fp, args.patch,
        use_cache=not args.no_cache,
        verbose=not args.quiet,
    )
    print(json.dumps({
        "matching_accounts": result["matching_account_count"],
        "total_matches": result["total_matches_in_fingerprint"],
        "mean_wr": result["mean_win_rate_in_fingerprint"],
        "top_items": [
            f"{p['name']} ({p['category']} T{p['tier']}, {p['matches']}m WR {p['win_rate']*100:.1f}%)"
            for p in result["items"][:8]
        ],
        "from_cache": result["from_cache"],
    }, indent=2))


def _bulk(patch_id: str, use_cache: bool = True, verbose: bool = True,
          dry_run: bool = False) -> int:
    """Resolve every match-only archetype across all heroes for a patch.

    Returns the number still unresolved when the call ends (0 == fully
    populated). With dry_run=True nothing is computed and no network calls
    are made — it just enumerates the work and reports what's outstanding,
    which is what the scheduled workflow uses to decide whether this run
    has anything to do.
    """
    heroes_out_dir = ROOT / "heroes" / patch_id
    files = sorted(heroes_out_dir.glob("*_build.json"))
    print(f"Bulk resolve: patch {patch_id}, {len(files)} hero JSONs")

    # Build the full list of (hero, slice, fingerprint) jobs first so we
    # can report progress.
    SLICE_MAP = {"all_mmr": "all", "high_mmr": "hmmr",
                 "ascendant_plus": "asc", "eternus_plus": "eter"}
    jobs: list[tuple[int, str, tuple[int, ...]]] = []
    template_fp_by_hs: dict[tuple[int, str], set[tuple]] = {}
    bands_by_hero: dict[int, dict | None] = {}
    for f in files:
        with open(f, encoding="utf-8") as fh:
            d = json.load(fh)
        hid = d["hero"]["id"]
        bands_by_hero[hid] = d.get("category_bands")
        for src_label, short in SLICE_MAP.items():
            tpl_archs = (d["items"].get(src_label) or {}).get("joint_archetypes") or []
            tpl_fps = {tuple(a.get("fingerprint_ability_ids") or []) for a in tpl_archs}
            template_fp_by_hs[(hid, short)] = tpl_fps
            orders = d["ability_orders"].get(src_label) or {}
            if "max_order_archetypes" in orders:
                # Spec 1.4+: the page seeds match-only archetypes from these
                # (the most-played max orders); best_full_orders became pooled
                # prefixes whose fingerprints no longer match them.
                candidate_fps = [tuple(a.get("fingerprint_ability_ids") or [])
                                 for a in orders["max_order_archetypes"]]
            else:
                candidate_fps = [_max_order_fingerprint(r.get("sequence_ids") or [])
                                 for r in orders.get("best_full_orders") or []]
            seen_fps: set[tuple] = set()
            for fp in candidate_fps:
                if not fp or len(fp) < 3 or fp in tpl_fps or fp in seen_fps:
                    continue
                seen_fps.add(fp)
                jobs.append((hid, short, fp))

    # Split resolved-vs-outstanding up front. Resolutions are cached per
    # (patch, hero, slice, fingerprint) and committed to the repo, so this
    # only reads local files — no API calls, runs in well under a second.
    outstanding = [j for j in jobs
                   if not _is_current(_read_resolution(_cache_path(patch_id, j[0], j[1], j[2])), patch_id)]
    print(f"  {len(jobs)} match-only archetypes across all heroes / slices "
          f"({len(jobs) - len(outstanding)} already resolved, "
          f"{len(outstanding)} outstanding)")
    # Machine-readable line for the scheduled workflow's early-exit check.
    print(f"OUTSTANDING={len(outstanding)}")
    if dry_run or not jobs:
        return len(outstanding)

    t0 = time.time()
    for i, (hid, slice_label, fp) in enumerate(jobs, 1):
        try:
            result = resolve_archetype(hid, slice_label, fp, patch_id,
                                        use_cache=use_cache, verbose=False,
                                        category_bands=bands_by_hero.get(hid))
            if verbose:
                cache_flag = "C" if result.get("from_cache") else "N"
                print(f"  [{i:>4}/{len(jobs)}] [{cache_flag}] hero={hid} slice={slice_label} "
                      f"{status_of(result)}{'' if result.get('final') else ' (provisional)'} "
                      f"matched={result['matching_account_count']} "
                      f"matches={result['total_matches_in_fingerprint']} "
                      f"({time.time()-t0:.1f}s)")
        except Exception as e:
            print(f"  [{i:>4}/{len(jobs)}] hero={hid} slice={slice_label} FAILED: {e}")

    # Recount from disk rather than trusting the loop: an archetype that
    # errored (or that the job ran out of time before reaching) is still
    # outstanding, and the caller uses this to decide whether another pass
    # is needed.
    still = [j for j in jobs
             if not _is_current(_read_resolution(_cache_path(patch_id, j[0], j[1], j[2])), patch_id)]
    print(f"\nDone in {time.time()-t0:.1f}s — {len(still)} still outstanding")
    print(f"OUTSTANDING={len(still)}")
    return len(still)


if __name__ == "__main__":
    main()
