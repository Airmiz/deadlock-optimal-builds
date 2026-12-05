"""
Compile all hero output files + asset metadata into one compact JS object
for the static HTML page. Output is roughly 250–400 KB embedded inline.

Adds two cross-cutting enrichments at this stage:
  - hero affinity scores per pick (a "signature" item is one this hero uses
    much more than the average hero)
  - archetype clusters per hero (community top builds grouped into 1–3
    playstyles via Jaccard-distance hierarchical clustering)
"""
import json
import re
from collections import defaultdict, Counter
from pathlib import Path
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import (
    ROOT, CACHE, HERO_OUT, HERO_DATA, BUILD_FILES, ASSETS,
    PATCH_ID, PATCH_TITLE, PATCH_MIN_TS, HMMR_BADGE, SPEC_VERSION,
    CLASSIC, HERO_ROOT, PAGE_DATA,
)
from inventory import (
    CATEGORIES, INVENTORY_SLOTS, RESOLUTION_SCHEMA, default_bands,
    one_per_lineage, select_picks,
)



def slug(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "_", name).strip("_").lower()


# Page-side slice short codes ↔ JSON slice keys produced by build_hero_output.
# Ordered the way they appear in the MMR toggle on the page.
SLICE_KEYS = (
    ("all",  "all_mmr"),
    ("high", "high_mmr"),
    ("asc",  "ascendant_plus"),
    ("eter", "eternus_plus"),
)


def _compact_mmr(mmr_slices: dict) -> dict:
    """Compact mmr block keyed by short-code. Slices not present in the
    per-hero JSON (e.g. zero matches at Eternus+ for a niche hero) become
    {wr:None, matches:0, players:0} so the page JS can show 'insufficient
    data' without null-checking each access."""
    def _row(s: dict | None) -> dict:
        if not s:
            return {"wr": None, "matches": 0, "players": 0}
        return {"wr": s.get("baseline_win_rate"),
                "matches": s.get("matches", 0),
                # `or 0` (not a .get default): since the 2026-06-07 API
                # revision the slice can carry players=None explicitly.
                "players": s.get("players") or 0}
    return {
        "all":  _row(mmr_slices.get("all_mmr")),
        "high": _row(mmr_slices.get("high_mmr")),
        "asc":  _row(mmr_slices.get("ascendant_plus")),
        "eter": _row(mmr_slices.get("eternus_plus")),
    }


# Asset look-ups (LEGACY/global — patch-aware code below loads per-patch
# snapshots from cache/<patch_id>/ when available, falling back to these).
with open(CACHE / "heroes.json", encoding="utf-8") as _f:
    heroes_assets = {h["id"]: h for h in json.load(_f)}
with open(CACHE / "items.json", encoding="utf-8") as _f:
    items_assets = {i["id"]: i for i in json.load(_f)}


# Per-item icon overrides produced by scripts/scrape_wiki_icons.py.
# Maps item_id -> relative path under assets/items_wiki/. Why this exists:
# items.json reuses asset filenames across unrelated items (Mercurial
# Magnum + Ballistic Enchantment + Swift Striker all share
# fire_rate_plus.png), so the assets/items/ namespace can't tell them
# apart. assets/items_wiki/ has one file per item id, no collisions.
# If the manifest is missing (scraper hasn't run yet), this is just an
# empty dict and every item falls through to its items.json image.
_WIKI_OVERRIDES_PATH = CACHE / "wiki_icon_overrides.json"
if _WIKI_OVERRIDES_PATH.exists():
    with open(_WIKI_OVERRIDES_PATH, encoding="utf-8") as _f:
        _wiki_overrides_raw = json.load(_f)
    # Manifest stores str-keyed ids because JSON has no int keys.
    # Cast back so lookups by int item_id work directly.
    _WIKI_OVERRIDES = {int(k): v for k, v in _wiki_overrides_raw.items()}
else:
    _WIKI_OVERRIDES = {}


def _apply_wiki_overrides(items_dict: dict) -> dict:
    """Replace items_dict[id].image with the wiki override (relative
    asset path) when one exists. Idempotent — safe to call on already-
    overridden dicts; just no-ops if the override == current value.

    Called immediately after every items.json load (global + per-patch)
    so every downstream image lookup gets the right per-item icon
    regardless of the api's filename-collision quirks."""
    if not _WIKI_OVERRIDES:
        return items_dict
    for iid, rel in _WIKI_OVERRIDES.items():
        if iid in items_dict:
            items_dict[iid]["image"] = rel
    return items_dict


items_assets = _apply_wiki_overrides(items_assets)


def load_patch_assets(patch_id: str) -> tuple[dict, dict]:
    """Load per-patch snapshots of heroes.json + items.json. Falls back to
    the global cache/ versions if the patch-specific snapshot doesn't exist
    (legacy patches fetched before snapshotting was added)."""
    patch_dir = CACHE / patch_id
    h_path = patch_dir / "heroes.json"
    i_path = patch_dir / "items.json"
    h_global = CACHE / "heroes.json"
    i_global = CACHE / "items.json"

    heroes_src = h_path if h_path.exists() else h_global
    items_src  = i_path if i_path.exists() else i_global

    with open(heroes_src, encoding="utf-8") as _f:
        h = {x["id"]: x for x in json.load(_f)}
    with open(items_src, encoding="utf-8") as _f:
        i = {x["id"]: x for x in json.load(_f)}
    return h, _apply_wiki_overrides(i)

# Build per-item lookup with name + tier + cost + category + image
def item_info(iid: int) -> dict:
    it = items_assets.get(iid, {})
    return {
        "name": it.get("name", "?"),
        "tier": it.get("item_tier"),
        "cost": it.get("cost"),
        "category": it.get("item_slot_type"),
        "image": it.get("image"),
    }


def _hydrate_chain_images(chain: list) -> list:
    """Force every lineage_chain entry's `image` to whatever items_assets
    currently says for that item_id. Two reasons we OVERRIDE rather than
    just backfill:
      1. Older per-hero JSONs on disk were written before the lineage
         chain had an image field — those need backfill or stage rows
         render T1/T2 placeholder badges.
      2. EVEN OLDER per-hero JSONs were written with the api URL's
         basename baked into the chain image (e.g. Extra Spirit ->
         assets/items/tech_damage.png — colliding with Golden Goose Egg).
         When the wiki override manifest changes the right path to
         assets/items_wiki/extra_spirit.png, we must replace the stale
         path, not preserve it. Just backfilling would leave the
         cross-wired icon visible until a full hero-JSON regen.
    Idempotent: if items_assets has no entry for the item, the existing
    image (if any) is preserved as a fallback."""
    out = []
    for c in (chain or []):
        iid = c.get("item_id")
        fresh_img = items_assets.get(iid, {}).get("image") if iid is not None else None
        if fresh_img:
            out.append({**c, "image": fresh_img})
        else:
            # No items_assets entry — keep whatever the per-hero JSON had
            # (could be None, in which case the page falls back to the
            # T1/T2 placeholder badge for this stage row).
            out.append(c)
    return out


# ============================================================
# Per-patch item overrides
# ----------------------------------------------------------------------------
# When a Deadlock patch ships, the asset data at api.deadlock-api.com/v1/assets
# can take several days to catch up — meanwhile, items like Shadow Weave can
# show with their PRE-patch tier/cost/cooldown values in our cache. To keep
# the page accurate as soon as the patch drops, we maintain a small
# per-patch override map keyed by item_id. Each entry is sourced from the
# patch notes; remove it once the asset CDN refreshes and a fresh
# batch_fetch picks up the new values.
# ============================================================
ITEM_OVERRIDES_BY_PATCH: dict[str, dict[int, dict]] = {
    "patch_129989": {
        # 1798666702 Shadow Weave: T4 → T3, cooldown 32s → 45s
        1798666702: {"tier": 3, "cost": 3200, "cooldown_s": 45},
        # 3074274290 Trophy Collector: T3 → T2
        3074274290: {"tier": 2, "cost": 1600},
        # 1644605047 Reactive Barrier: cooldown 40s → 55s
        1644605047: {"cooldown_s": 55},
        # 2108215830 Heroic Aura: cooldown 25s → 22s
        2108215830: {"cooldown_s": 22},
        # 1414025773 Counterspell: cooldown 20s → 23s
        1414025773: {"cooldown_s": 23},
        # 3647584222 Split Shot: cooldown 24s → 27s
        3647584222: {"cooldown_s": 27},
    },
}


def spike_bonuses() -> dict | None:
    """{category: {soul threshold: bonus}} from the current hero assets, or
    None when the snapshot lacks them. The table is the same for every hero,
    so any hero that has one will do."""
    for h in heroes_assets.values():
        cb = h.get("cost_bonuses") or {}
        if cb and all(cat in cb for cat in ("weapon", "vitality", "spirit")):
            return {cat: {b["gold_threshold"]: b["bonus"] for b in cb[cat]}
                    for cat in ("weapon", "vitality", "spirit")}
    return None


def apply_item_override(pick: dict, patch_id: str) -> dict:
    """Apply patch-specific item attribute overrides on top of a pick. Mutates a copy."""
    overrides = ITEM_OVERRIDES_BY_PATCH.get(patch_id, {}).get(pick.get("item_id"))
    if not overrides:
        return pick
    return {**pick, **overrides}


# ============================================================
# Cross-hero affinity: which items does THIS hero use more often than the
# average hero? Affinity = hero_pick_rate / cross_hero_avg_pick_rate
# ============================================================
def compute_cross_hero_baselines(hero_outputs: list[dict]) -> dict:
    """For each item id, compute the average pick rate across all heroes.
    Heroes that have zero builds containing the item count as 0.
    """
    n_heroes = len(hero_outputs)
    item_picks: dict[int, dict[int, float]] = defaultdict(dict)  # iid -> {hero_id: rate}
    for d in hero_outputs:
        hero_id = d["hero"]["id"]
        # Use high-MMR slice as the canonical signal
        meta = d.get("items", {}).get("high_mmr", {}).get("item_metadata", {})
        for iid_key, m in meta.items():
            iid = int(iid_key)
            item_picks[iid][hero_id] = m.get("pick_rate", 0.0)

    baselines: dict[int, dict] = {}
    for iid, picks in item_picks.items():
        total_rate = sum(picks.values())
        avg = total_rate / n_heroes  # implicit zero for heroes without it
        baselines[iid] = {
            "avg_pick_rate": avg,
            "hero_pick_rates": picks,
            "heroes_using": len(picks),
        }
    return baselines


def affinity_for(item_id: int, hero_id: int, baselines: dict) -> float | None:
    base = baselines.get(item_id)
    if not base or base["avg_pick_rate"] <= 0:
        return None
    hero_rate = base["hero_pick_rates"].get(hero_id, 0.0)
    return hero_rate / base["avg_pick_rate"]


# ============================================================
# Archetype clustering: group cached community builds for one hero into
# 1–3 playstyles. Distance metric = 1 - Jaccard similarity on item sets.
# ============================================================
def _jaccard_distance(a: set, b: set) -> float:
    if not a and not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return 1.0 - (inter / union) if union else 1.0


def _template_ability_order(hero_build: dict) -> list[int]:
    """The 16-step ability ladder a published build template plans.

    Deadlock stores it as `details.ability_order.currency_changes`: one
    entry per point spent, in the order the author intends them, where
    currency_type 2 is the unlock and type 1 the three upgrades (delta
    -1/-2/-5 for T1/T2/T3). Four abilities × four points = the same
    16-step sequence shape the API's ability-order-stats returns, so the
    page can render it with the existing ladder component.

    Returns [] when the template predates the field or is malformed —
    callers treat that as "this archetype has no ladder to show".
    """
    changes = ((hero_build.get("details") or {}).get("ability_order") or {}).get("currency_changes")
    if not isinstance(changes, list):
        return []
    # Take each ability's first four points and stop at sixteen. Plenty of
    # templates store the ladder more than once (a 32-entry list is the
    # same 16 steps twice — every ability appears 8×, every cost tier 8×),
    # and the extra copies are edit history, not extra levels. Capping per
    # ability yields the author's first complete pass either way.
    seen: dict[int, int] = {}
    seq: list[int] = []
    for c in changes:
        if not isinstance(c, dict):
            continue
        aid = c.get("ability_id")
        if not aid or seen.get(aid, 0) >= 4:
            continue
        seen[aid] = seen.get(aid, 0) + 1
        seq.append(aid)
        if len(seq) == 16:
            break
    # A real ladder is 16 steps across exactly 4 abilities; anything short
    # is a half-filled template and better shown as nothing than as a lie.
    return seq if len(seq) == 16 and len(seen) == 4 else []


def _cluster_ability_order(in_builds: list) -> dict:
    """Pick one ladder to represent a cluster of community templates.

    Prefers the ladder the most templates in the cluster agree on; ties
    (and the common 2-build cluster where everyone differs) fall back to
    the highest-WR template's ladder, matching how sample_build_names
    already picks its exemplars. Returns {} when no member has one.
    """
    with_order = [b for b in in_builds if b.get("ability_order")]
    if not with_order:
        return {}
    counts = Counter(tuple(b["ability_order"]) for b in with_order)
    top_seq, top_n = counts.most_common(1)[0]
    if top_n > 1:
        agreeing = [b for b in with_order if tuple(b["ability_order"]) == top_seq]
        return {
            "ability_order_ids": list(top_seq),
            "ability_order_source": "modal",
            "ability_order_n": top_n,
            "ability_order_wr": round(sum(b["wr"] for b in agreeing) / len(agreeing), 4),
        }
    best = max(with_order, key=lambda b: b["wr"])
    return {
        "ability_order_ids": list(best["ability_order"]),
        "ability_order_source": "best",
        "ability_order_n": 1,
        "ability_order_wr": round(best["wr"], 4),
        "ability_order_build_name": best["name"],
    }


def _agglomerative(builds: list, k: int) -> list[list[int]]:
    """Return k clusters as lists of build indices."""
    n = len(builds)
    clusters = [[i] for i in range(n)]
    if n <= k:
        return clusters
    item_sets = [b["items"] for b in builds]
    while len(clusters) > k:
        best = (1e9, 0, 0)
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                # Average linkage: mean pairwise distance
                ds = [_jaccard_distance(item_sets[a], item_sets[b])
                      for a in clusters[i] for b in clusters[j]]
                d = sum(ds) / max(1, len(ds))
                if d < best[0]:
                    best = (d, i, j)
        _, i, j = best
        clusters[i] = clusters[i] + clusters[j]
        clusters.pop(j)
    return clusters


def _label_cluster(builds_in_cluster: list, builds_in_other_clusters: list) -> dict:
    """Auto-label a cluster from its dominant items / category mix.
    Returns: {label, dominant_category, signature_items, sample_count}.
    """
    # Pick rate within this cluster vs other clusters
    n_in = len(builds_in_cluster)
    n_out = len(builds_in_other_clusters)
    in_pick = Counter()
    for b in builds_in_cluster:
        for iid in b["items"]:
            in_pick[iid] += 1
    out_pick = Counter()
    for b in builds_in_other_clusters:
        for iid in b["items"]:
            out_pick[iid] += 1

    # Differentiating items: high in this cluster, low in others
    diff = []
    for iid, c in in_pick.items():
        in_rate = c / n_in
        out_rate = (out_pick[iid] / n_out) if n_out else 0
        if in_rate < 0.5:
            continue
        diff.append((iid, in_rate, out_rate, in_rate - out_rate))
    diff.sort(key=lambda x: -x[3])

    # Category mix across the items in this cluster
    cat_count = Counter()
    for b in builds_in_cluster:
        for iid in b["items"]:
            it = items_assets.get(iid, {})
            cat = it.get("item_slot_type")
            if cat in ("weapon", "vitality", "spirit"):
                cat_count[cat] += 1
    total = sum(cat_count.values()) or 1
    mix = {cat: cat_count.get(cat, 0) / total for cat in ("weapon", "vitality", "spirit")}
    dominant = max(mix.items(), key=lambda kv: kv[1])

    # Heuristic label. Item-count-based "Spirit-leaning" labels are weak
    # because counting items doesn't capture playstyle (a spirit nuker
    # often has more vitality slots than spirit slots). Prefer leading with
    # the most differentiating item, then optionally append a category hint
    # only when truly dominant.
    if diff and diff[0][3] >= 0.4:
        # Strong differentiator: an item picked at least 40 percentage points
        # more in this cluster than other clusters.
        top_name = items_assets.get(diff[0][0], {}).get("name", "?")
        if dominant[1] >= 0.55:
            label = f"{dominant[0].title()}-build · {top_name} core"
        else:
            label = f"{top_name} build"
    elif dominant[1] >= 0.55:
        label = f"{dominant[0].title()}-focused"
    elif diff:
        top_name = items_assets.get(diff[0][0], {}).get("name", "?")
        label = f"{top_name} build"
    else:
        label = "Mainstream build"

    return {
        "label": label,
        "dominant_category": dominant[0],
        "category_mix": {k: round(v, 3) for k, v in mix.items()},
        "signature_items": [
            {"item_id": iid, "name": items_assets.get(iid, {}).get("name", "?"),
             "in_cluster_rate": round(ir, 3), "outside_rate": round(orr, 3)}
            for iid, ir, orr, _ in diff[:5]
        ],
        "build_count": n_in,
        "avg_wr": round(sum(b["wr"] for b in builds_in_cluster) / n_in, 4) if n_in else None,
    }


def _phase_for(buy_time_s: float) -> str:
    if buy_time_s < 750:
        return "early"
    if buy_time_s < 1500:
        return "mid"
    return "late"


def _slot(p: dict) -> dict:
    """A classic pick's slot label. The page treats a label as meaning a classic
    build, so current builds must not pass on the one in an old resolution file."""
    return {"slot": p["slot"]} if CLASSIC and "slot" in p else {}


def _aggregate_cluster_build(in_builds: list[dict], hero_item_stats: list[dict],
                             lineage_canon: dict, ancestors_of: dict,
                             metadata_by_item: dict | None = None,
                             category_bands: dict | None = None) -> list[dict]:
    """For one archetype cluster, build a full inventory by aggregating
    item picks across the cluster's builds. Returns picks shaped like
    items_by_slice entries so the page can render them with the same code path.
    """
    n_builds = len(in_builds)
    if n_builds == 0:
        return []

    counts: dict[int, int] = {}
    for b in in_builds:
        for iid in b["items"]:
            counts[iid] = counts.get(iid, 0) + 1

    stats_by_id = {s["item_id"]: s for s in hero_item_stats}
    candidates = []
    for iid, count in counts.items():
        it = items_assets.get(iid, {})
        if not (it.get("type") == "upgrade"
                and it.get("item_slot_type") in ("weapon", "vitality", "spirit")):
            continue
        s = stats_by_id.get(iid)
        if s and s.get("matches"):
            buy_min = round(s["avg_buy_time_s"] / 60, 1)
            wr = s["wins"] / s["matches"]
            phase = _phase_for(s["avg_buy_time_s"])
            sell_s = s.get("avg_sell_time_s") or 0
            sell_min = round(sell_s / 60, 1) if sell_s else None
        else:
            buy_min = 30.0  # fallback when item isn't in this hero's stats slice
            wr = 0.0
            phase = "late"
            sell_min = None
        meta = (metadata_by_item or {}).get(iid, {})
        # Cooldown lookup straight from the item asset
        cd_s = None
        props = it.get("properties") or {}
        raw_cd = props.get("AbilityCooldown")
        if raw_cd is not None:
            v = raw_cd.get("value") if isinstance(raw_cd, dict) else raw_cd
            try:
                f = float(v)
                if f > 0:
                    cd_s = f
            except (TypeError, ValueError):
                pass
        candidates.append({
            "item_id": iid,
            "name": it.get("name", "?"),
            "category": it.get("item_slot_type"),
            "tier": it.get("item_tier"),
            "cost": it.get("cost", 0),
            "buy_min": buy_min,
            "sell_min": sell_min,
            "wr": round(wr, 4),
            "phase": phase,
            "image": it.get("image"),
            "cluster_pick_rate": round(count / n_builds, 3),
            "tag": meta.get("tag", "stat"),
            "pick_rate": meta.get("pick_rate", 0.0),
            "annotation": meta.get("annotation", ""),
            "is_active": bool(it.get("is_active_item")),
            "cooldown_s": cd_s,
            "imbue": it.get("imbue"),
        })

    # Lineage dedupe — keep highest cluster pick rate per lineage
    if CLASSIC:
        by_lineage: dict[int, dict] = {}
        for c in candidates:
            canon = lineage_canon.get(c["item_id"], c["item_id"])
            existing = by_lineage.get(canon)
            if (existing is None
                    or c["cluster_pick_rate"] > existing["cluster_pick_rate"]
                    or (c["cluster_pick_rate"] == existing["cluster_pick_rate"] and c["tier"] > existing["tier"])):
                by_lineage[canon] = c
        ranked = sorted(by_lineage.values(), key=lambda x: -x["cluster_pick_rate"])
    else:
        # Per upgrade chain, so siblings built from one component can both
        # stay; see inventory.one_per_lineage (review H1).
        ranked = one_per_lineage(
            sorted(candidates, key=lambda x: (-x["cluster_pick_rate"], -x["tier"])),
            lineage_canon, ancestors_of)
    picks = [dict(c) for c in select_picks(ranked, category_bands)]

    # Decorate with lineage chains (same shape as the recommended build).
    # Ancestor entries also carry imbue metadata so the page can render
    # imbue badges on stage rows when a passive imbue component (e.g.
    # Compress Cooldown → Superior Cooldown) is the imbuable item even
    # though its non-imbuable descendant is what the optimizer picked.
    for p in picks:
        ancs = ancestors_of.get(p["item_id"], set())
        chain = []
        for anc_id in ancs:
            it = items_assets.get(anc_id)
            if not it:
                continue
            anc_stat = stats_by_id.get(anc_id)
            anc_meta = (metadata_by_item or {}).get(anc_id, {})
            chain.append({
                "item_id": anc_id,
                "name": it.get("name"),
                "tier": it.get("item_tier"),
                "cost": it.get("cost"),
                # Including image here is what lets stage rows render the
                # real item icon instead of the T1/T2 placeholder badge.
                # Source is items_assets (the items.json snapshot) — same
                # field the top-level picks already use.
                "image": it.get("image"),
                "matches": anc_stat["matches"] if anc_stat else None,
                "avg_buy_time_min": (round(anc_stat["avg_buy_time_s"] / 60, 1)
                                     if anc_stat else None),
                "imbue": it.get("imbue"),
                "imbue_target_id": anc_meta.get("imbue_target_id"),
                "imbue_target_share": anc_meta.get("imbue_target_share"),
            })
        chain.sort(key=lambda c: (c["tier"] or 0, c["cost"] or 0))
        if chain:
            p["lineage_chain"] = chain

    return picks


def _optimize_cluster_build(in_builds: list[dict], hero_item_stats: list,
                            pair_stats: list, baseline_wr: float,
                            lineage_canon: dict, ancestors_of: dict,
                            metadata_by_item: dict | None,
                            category_bands: dict | None = None) -> list[dict]:
    """
    Per-archetype synergy ILP. Restricts the candidate pool to items that
    appear in this cluster's community builds, then runs the same Wilson-LB
    + pairwise-synergy optimization the global recommended build uses.
    The result is a stat-optimized full inventory that's *coherent* with the
    archetype's playstyle, rather than the cluster's popularity aggregate.
    """
    # Lazy import to avoid circular deps
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from build_hero_output import build_candidates, method_synergy_ilp, production_scoring  # noqa

    n_builds = len(in_builds)
    if n_builds == 0:
        return []

    cluster_picks: dict[int, int] = {}
    for b in in_builds:
        for iid in b["items"]:
            cluster_picks[iid] = cluster_picks.get(iid, 0) + 1

    # Items used in ≥30% of the cluster's builds form the archetype's vocabulary.
    # If this is too restrictive (<20 candidates after filtering), relax to 15%.
    threshold = 0.30
    cluster_item_ids = {iid for iid, c in cluster_picks.items()
                        if c / n_builds >= threshold}

    # Build the standard candidate pool (Wilson scored, lineage-deduped) for
    # this hero, then intersect with the archetype's vocabulary.
    score_fn, reference_wr, budget = production_scoring(hero_item_stats, items_assets, baseline_wr)
    all_candidates = build_candidates(
        hero_item_stats, items_assets, baseline_wr,
        min_matches=300, lineage_canon=lineage_canon, score_fn=score_fn,
        ancestors_of=ancestors_of, reference_wr=reference_wr,
    )

    cluster_cands = {iid: c for iid, c in all_candidates.items()
                     if iid in cluster_item_ids}

    # Need a full inventory's worth of candidates, with enough in each category
    # to reach the hero's floors. If we don't have that, relax the threshold
    # step-wise.
    floors = (category_bands or default_bands())["bounds"]
    relaxations = [0.30, 0.20, 0.15, 0.10]
    for thr in relaxations:
        cluster_item_ids = {iid for iid, c in cluster_picks.items()
                            if c / n_builds >= thr}
        cluster_cands = {iid: c for iid, c in all_candidates.items()
                         if iid in cluster_item_ids}
        cc = {cat: sum(c["category"] == cat for c in cluster_cands.values()) for cat in CATEGORIES}
        if (len(cluster_cands) >= INVENTORY_SLOTS and
                all(cc[cat] >= floors[cat][0] for cat in CATEGORIES)):
            break
    else:
        # Couldn't get enough candidates even after relaxation — bail.
        return []

    # Run the synergy ILP on the cluster-restricted pool.
    try:
        picks = method_synergy_ilp(cluster_cands, pair_stats, pair_min_matches=200,
                                   soul_budgets={"late": budget} if budget else None,
                                   category_bands=category_bands, baseline_wr=baseline_wr)
    except Exception:
        return []

    # Annotate each pick with the same fields the cluster's frequency build has,
    # plus tag/pick_rate/annotation/cooldown/imbue from the metadata layer.
    stats_by_id = {s["item_id"]: s for s in hero_item_stats}
    for p in picks:
        # Cluster pick rate (how popular it is within this archetype)
        p["cluster_pick_rate"] = round(cluster_picks.get(p["item_id"], 0) / n_builds, 3)
        # Annotation / tag from cross-build metadata
        meta = (metadata_by_item or {}).get(p["item_id"], {})
        p["tag"] = meta.get("tag", "stat")
        p["pick_rate"] = meta.get("pick_rate", 0.0)
        if meta.get("annotation"):
            p["annotation"] = meta["annotation"]
        # Re-attach phase, sell_min, image, etc. from item-stats / asset
        s = stats_by_id.get(p["item_id"])
        if s and s.get("matches"):
            p["buy_min"] = round(s["avg_buy_time_s"] / 60, 1)
            sell_s = s.get("avg_sell_time_s") or 0
            p["sell_min"] = round(sell_s / 60, 1) if sell_s else None
            p["wr"] = round(s["wins"] / s["matches"], 4)
        else:
            p["buy_min"] = 30.0
            p["sell_min"] = None
            p["wr"] = 0.0
        # Active / cooldown / imbue
        it = items_assets.get(p["item_id"], {})
        p["image"] = it.get("image")
        p["is_active"] = bool(it.get("is_active_item"))
        p["imbue"] = it.get("imbue")
        # Cooldown lookup
        props = it.get("properties") or {}
        raw_cd = props.get("AbilityCooldown")
        cd_s = None
        if raw_cd is not None:
            v = raw_cd.get("value") if isinstance(raw_cd, dict) else raw_cd
            try:
                f = float(v)
                if f > 0:
                    cd_s = f
            except (TypeError, ValueError):
                pass
        p["cooldown_s"] = cd_s
        # Lineage chain (lower-tier ancestors with buy times). Ancestors
        # carry their own imbue metadata so stage rows can show imbue
        # badges (e.g. T2 Compress Cooldown is the imbuable component
        # even when the optimizer picks T3 Superior Cooldown).
        ancs = ancestors_of.get(p["item_id"], set())
        chain = []
        for anc_id in ancs:
            ait = items_assets.get(anc_id)
            if not ait:
                continue
            anc_stat = stats_by_id.get(anc_id)
            anc_meta = (metadata_by_item or {}).get(anc_id, {})
            chain.append({
                "item_id": anc_id,
                "name": ait.get("name"),
                "tier": ait.get("item_tier"),
                "cost": ait.get("cost"),
                # Including image here is what lets stage rows render the
                # real item icon instead of the T1/T2 placeholder badge.
                "image": ait.get("image"),
                "matches": anc_stat["matches"] if anc_stat else None,
                "avg_buy_time_min": (round(anc_stat["avg_buy_time_s"] / 60, 1)
                                     if anc_stat else None),
                "imbue": ait.get("imbue"),
                "imbue_target_id": anc_meta.get("imbue_target_id"),
                "imbue_target_share": anc_meta.get("imbue_target_share"),
            })
        chain.sort(key=lambda c: (c["tier"] or 0, c["cost"] or 0))
        if chain:
            p["lineage_chain"] = chain

    return picks


def cluster_archetypes_for_hero(hid: int, max_clusters: int = 3,
                                hero_item_stats: list | None = None,
                                pair_stats: list | None = None,
                                baseline_wr: float | None = None,
                                lineage_canon: dict | None = None,
                                ancestors_of: dict | None = None,
                                metadata_by_item: dict | None = None,
                                category_bands: dict | None = None) -> dict:
    """Pull the cached community builds for a hero, cluster them, return labelled archetypes."""
    # Stitch together both slices' build lists; dedupe by build_id
    seen_ids: set[int] = set()
    builds: list[dict] = []
    for slice_label in ("all", "hmmr"):
        f = HERO_DATA / f"buildstats_{slice_label}_{hid}.json"
        if not f.exists():
            continue
        with open(f, encoding="utf-8") as _fh:
            _rows = json.load(_fh)
        for st in _rows:
            bid = st["hero_build_id"]
            if bid in seen_ids:
                continue
            if st["matches"] < 50:
                continue
            bf = BUILD_FILES / f"build_{bid}.json"
            if not bf.exists():
                continue
            try:
                with open(bf, encoding="utf-8") as _fh:
                    d = json.load(_fh)
            except Exception:
                continue
            if not (isinstance(d, list) and d):
                continue
            b = d[0].get("hero_build")
            if not b or "details" not in b:
                continue
            items: set[int] = set()
            for cat in b["details"].get("mod_categories", []):
                for mod in cat.get("mods", []):
                    iid = mod.get("ability_id")
                    if iid:
                        items.add(iid)
            if not items:
                continue
            seen_ids.add(bid)
            builds.append({
                "id": bid,
                "name": b.get("name", "?"),
                "wr": st["wins"] / st["matches"],
                "matches": st["matches"],
                "items": items,
            })

    if not builds:
        return {"clusters": [], "total_builds": 0}

    # Decide k: more builds → more clusters, but capped at max_clusters
    if len(builds) <= 2:
        k = 1
    elif len(builds) <= 5:
        k = 2
    else:
        k = min(max_clusters, max(2, len(builds) // 4))

    clusters = _agglomerative(builds, k)
    out = []
    for cluster_indices in clusters:
        in_builds = [builds[i] for i in cluster_indices]
        out_builds = [builds[i] for i in range(len(builds)) if i not in cluster_indices]
        meta = _label_cluster(in_builds, out_builds)
        meta["share"] = round(len(in_builds) / len(builds), 3)
        meta["sample_build_names"] = [b["name"] for b in sorted(in_builds, key=lambda x: -x["wr"])[:3]]
        # Aggregate a composite build for this cluster, if we have
        # the stats / lineage maps to decorate it with buy times etc.
        if hero_item_stats is not None and lineage_canon is not None and ancestors_of is not None:
            meta["build"] = _aggregate_cluster_build(
                in_builds, hero_item_stats, lineage_canon, ancestors_of, metadata_by_item,
                category_bands,
            )
        out.append(meta)

    out.sort(key=lambda c: -c["share"])
    return {"clusters": out, "total_builds": len(builds)}


def hero_image(hid: int) -> str | None:
    h = heroes_assets.get(hid, {})
    imgs = h.get("images", {})
    return imgs.get("icon_hero_card_webp") or imgs.get("icon_hero_card") or imgs.get("icon_image_small_webp")


def compact_hero(d: dict, baselines: dict | None = None, archetypes: dict | None = None,
                 patch_id: str = "") -> dict:
    """Take a full hero output and pull just what the page needs."""
    hid = d["hero"]["id"]
    name = d["hero"]["name"]
    h = heroes_assets.get(hid, {})

    def with_affinity(item: dict) -> dict:
        """Attach affinity AND apply any patch-specific item overrides."""
        item = apply_item_override(item, patch_id)
        if not baselines:
            return item
        score = affinity_for(item["item_id"], hid, baselines)
        if score is not None:
            item = {**item, "affinity": round(score, 2)}
            # "Signature" if this hero uses the item ≥2× the average AND the
            # hero's own pick rate is non-trivial.
            pr = item.get("pick_rate", 0.0)
            if score >= 2.0 and pr >= 0.30:
                item["signature"] = True
        return item

    def _max_order_from_sequence(seq: list[int]) -> tuple[int, ...]:
        """Extract the *max order* (tier-3 commitment order) from a 16-step
        ability sequence.

        Each ability appears exactly four times in a complete ladder:
        once at unlock and three times for upgrades (tier 1, 2, 3). The
        fourth occurrence of an ability is the tier-3 max spend. Order
        abilities ascending by that fourth-occurrence position to get
        the strategic priority.

        Used to derive a max-order fingerprint from `best_full_orders`
        sequences pulled from raw ability-order-stats data (which has no
        accompanying item list — see match-only archetype rendering on
        the page).
        """
        counts: dict[int, int] = {}
        max_position: dict[int, int] = {}
        for i, aid in enumerate(seq or []):
            counts[aid] = counts.get(aid, 0) + 1
            if counts[aid] == 4:
                max_position[aid] = i
        ordered = sorted(max_position.items(), key=lambda x: x[1])
        return tuple(aid for aid, _ in ordered)[:3]

    def _compact_joint_archetype(arch: dict) -> dict:
        """Strip a joint archetype dict to the fields the page needs.

        Each archetype carries its own item picks + ability ladder
        (methodology review §3.6). The page renders a tab strip per
        (hero, MMR slice) when 2+ joint archetypes exist; clicking a tab
        swaps both the build and the ability priority shown below.
        """
        return {
            "archetype_id": arch.get("archetype_id"),
            "fingerprint_ability_names": arch.get("fingerprint_ability_names", []),
            "consensus_ladder_names": arch.get("consensus_ladder_names", []),
            "modal_full_ladder_names": arch.get("modal_full_ladder_names", []),
            "modal_full_ladder_ids": arch.get("modal_full_ladder_ids", []),
            "n_builds": arch.get("n_builds", 0),
            "total_matches": arch.get("total_matches", 0),
            "mean_win_rate": arch.get("mean_win_rate", 0),
            "win_rate_lift_pp": arch.get("win_rate_lift_pp", 0),
            "items": [with_affinity({
                **_slot(p), "name": p["name"], "category": p["category"],
                "tier": p["tier"], "cost": p["cost"],
                "buy_min": round(p["avg_buy_time_s"] / 60, 1),
                "sell_min": (round(p["avg_sell_time_s"] / 60, 1)
                             if p.get("avg_sell_time_s") else None),
                "wr": p["win_rate"], "phase": p["phase"],
                "image": items_assets.get(p["item_id"], {}).get("image"),
                "item_id": p["item_id"],
                "tag": p.get("tag", "stat"),
                "pick_rate": p.get("pick_rate", 0.0),
                "annotation": p.get("annotation", ""),
                "lineage_chain": _hydrate_chain_images(p.get("lineage_chain", [])),
                "is_active": p.get("is_active", False),
                "cooldown_s": p.get("cooldown_s"),
                "imbue": p.get("imbue"),
            }) for p in arch.get("items", [])],
        }

    out = {
        "id": hid,
        "name": name,
        "image": hero_image(hid),
        "abilities": [
            {"id": a["id"], "name": a["name"],
             "image": items_assets.get(a["id"], {}).get("image")}
            for a in d["hero"]["abilities"]
        ],
        # Per-slice baseline stats. all/high are guaranteed; asc/eter are
        # emitted as null-WR placeholders when the slice has no matches for
        # this hero so the page JS can render "insufficient data" without
        # null-checking everywhere.
        "mmr": _compact_mmr(d["mmr_slices"]),
        "recommended": {
            "items": {
                "method": d["recommended"]["items"]["method"],
                "mmr_slice": d["recommended"]["items"]["mmr_slice"],
                "total_cost": d["recommended"]["items"]["total_cost"],
                "phases": {
                    ph: [with_affinity({
                        **_slot(p),
                        "name": p["name"],
                        "category": p["category"],
                        "tier": p["tier"],
                        "cost": p["cost"],
                        "buy_min": p["avg_buy_time_min"],
                        "sell_min": p.get("avg_sell_time_min"),
                        "wr": p["win_rate"],
                        "image": items_assets.get(p["item_id"], {}).get("image"),
                        "item_id": p["item_id"],
                        "tag": p.get("tag", "stat"),
                        "pick_rate": p.get("pick_rate", 0.0),
                        "annotation": p.get("annotation", ""),
                        "lineage_chain": _hydrate_chain_images(p.get("lineage_chain", [])),
                        "is_active": p.get("is_active", False),
                        "cooldown_s": p.get("cooldown_s"),
                        "imbue": p.get("imbue"),
                        "imbue_target_id": p.get("imbue_target_id"),
                        "imbue_target_share": p.get("imbue_target_share"),
                    }) for p in d["recommended"]["items"]["phases"][ph]]
                    for ph in ("early", "mid", "late")
                },
            },
            "abilities": d["recommended"]["abilities"],
        },
        # Per-MMR-slice ability breakdown so the page can offer a toggle.
        # SLICE_KEYS keeps the four slice short-codes the page UI uses in
        # sync with the JSON keys on disk.
        "ability_orders": {
            slice_label: {
                "priority": (d["ability_orders"].get(src) or {}).get("ability_priority", []),
                "best_full": ((d["ability_orders"].get(src) or {}).get("best_full_orders") or [None])[0],
                "best_opener": ((d["ability_orders"].get(src) or {}).get("best_openers_first4") or [None])[0],
                "alternate_openers": (d["ability_orders"].get(src) or {}).get("best_openers_first4", [])[1:4],
                "alternate_fulls": (d["ability_orders"].get(src) or {}).get("best_full_orders", [])[1:4],
            }
            for slice_label, src in SLICE_KEYS
        },
        # Per-MMR-slice item breakdown using the synergy ILP picks (the recommended method)
        "items_by_slice": {
            slice_label: [with_affinity({
                **_slot(p), "name": p["name"], "category": p["category"],
                "tier": p["tier"], "cost": p["cost"],
                "buy_min": round(p["avg_buy_time_s"] / 60, 1),
                "sell_min": (round(p["avg_sell_time_s"] / 60, 1)
                             if p.get("avg_sell_time_s") else None),
                "wr": p["win_rate"], "phase": p["phase"],
                "image": items_assets.get(p["item_id"], {}).get("image"),
                "item_id": p["item_id"],
                "tag": p.get("tag", "stat"),
                "pick_rate": p.get("pick_rate", 0.0),
                "annotation": p.get("annotation", ""),
                "lineage_chain": _hydrate_chain_images(p.get("lineage_chain", [])),
                "is_active": p.get("is_active", False),
                "cooldown_s": p.get("cooldown_s"),
                "imbue": p.get("imbue"),
                "imbue_target_id": p.get("imbue_target_id"),
                "imbue_target_share": p.get("imbue_target_share"),
            }) for p in (d["items"].get(src, {}).get("synergy_ilp", {}).get("picks") or [])]
            for slice_label, src in SLICE_KEYS
        },
        # The souls the slice's recommended build was held to (spec 1.4, review
        # H2): a full inventory of the hero's held items at their mean cost.
        # None under the classic rules, on thin slices, and in older hero JSONs.
        "soul_budget_by_slice": {
            slice_label: (d["items"].get(src) or {}).get("soul_budget")
            for slice_label, src in SLICE_KEYS
        },
        # What the slice's item tags compare each item's WR with (review M4):
        # "same_timing" when they were classified on adj_delta_pp (the WR
        # expected of an item bought at the same time), "hero_baseline" under
        # the classic rules and in pre-1.4 hero JSONs (wr_delta_pp).
        "tag_reference_by_slice": {
            slice_label: ("same_timing"
                          if any("adj_delta_pp" in p for p in
                                 ((d["items"].get(src) or {}).get("synergy_ilp") or {}).get("picks") or [])
                          else "hero_baseline")
            for slice_label, src in SLICE_KEYS
        },
        "archetypes": archetypes or {"clusters": [], "total_builds": 0},
        # Joint item + ability archetypes (methodology review §3.6).
        # Per-MMR-slice list, each entry self-contained with its own
        # ability ladder and items. Empty list when no community builds
        # cluster cleanly (e.g. low-pick hero / thin slice).
        "joint_archetypes_by_slice": {
            slice_label: [
                _compact_joint_archetype(arch)
                for arch in (d["items"].get(src, {}).get("joint_archetypes") or [])
            ]
            for slice_label, src in SLICE_KEYS
        },
    }

    # Match-only ability archetypes (no template item data).
    # Derived from `ability_orders[<slice>].best_full_orders` — these are
    # max-order patterns observed in raw match-level data that have NO
    # corresponding published Steam template. We surface them as
    # additional tabs so users can see the high-WR ability priorities
    # that the template-based clusters miss; the item column falls back
    # to the recommended ILP build (the page makes this explicit when
    # the tab is active).
    abilities_meta = {a["id"]: a["name"] for a in d["hero"]["abilities"]}
    template_fingerprints_by_slice: dict[str, set[tuple]] = {
        slice_label: {tuple(arch.get("fingerprint_ability_ids") or [])
                      for arch in (d["items"].get(src, {}).get("joint_archetypes") or [])}
        for slice_label, src in SLICE_KEYS
    }
    # Lazy import to avoid a hard dep when the resolver hasn't run yet.
    import hashlib
    resolutions_dir = CACHE / "match_archetype_resolutions" / patch_id

    def _resolution_path(slice_label: str, fp: tuple):
        h = hashlib.sha1(",".join(str(a) for a in fp).encode()).hexdigest()[:10]
        return resolutions_dir / f"{hid}_{slice_label}_{h}.json"

    # Mirrors match_archetype_resolver.status_of (inlined: importing the
    # resolver pulls in the fetch stack). Files written since the resolver's
    # explicit-status contract carry `status`; older ones are derived.
    MIN_FINGERPRINT_MATCHES = 30

    def _status_of(res: dict) -> str:
        if res.get("status") in ("resolved", "thin", "no_match"):
            return res["status"]
        if not res.get("items"):
            return "no_match"
        if (res.get("total_matches_in_fingerprint") or 0) < MIN_FINGERPRINT_MATCHES:
            return "thin"
        return "resolved"

    def _read_resolution(slice_label: str, fp: tuple) -> dict | None:
        """The resolver's record for this fingerprint, or None if there is
        none yet (or it can't be read): the page calls that pending."""
        if not resolutions_dir.exists():
            return None
        path = _resolution_path(slice_label, fp)
        if not path.exists() or path.stat().st_size < 2:
            return None
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None

    def _resolution_fields(slice_label: str, fp: tuple, resolved) -> dict:
        """The page's resolution fields for one match-only bucket:
          resolution  "resolved" | "thin" | "no_match" | "pending"
          resolution_final, matches_in_fingerprint, candidates_scanned,
          matching_account_count  (the resolver's evidence, null if none)
        "thin" files keep items for inspection, but they are never a build:
        _load_resolved_items doesn't return them. A "resolved" file whose
        items didn't survive this mode's filtering (a classic run on a file
        without classic items) is reported as pending."""
        res = _read_resolution(slice_label, fp)
        if res is None:
            status = "pending"
        else:
            status = _status_of(res)
            if status == "resolved" and not resolved:
                status = "pending"
        res = res or {}
        return {"resolution": status,
                # None for files from before the explicit-status contract:
                # the page only adds its "early data" note on an explicit false.
                "resolution_final": res.get("final"),
                "matches_in_fingerprint": res.get("total_matches_in_fingerprint"),
                "candidates_scanned": res.get("candidates_scanned"),
                "matching_account_count": res.get("matching_account_count")}

    def _load_resolved_items(slice_label: str, fp: tuple) -> list | None:
        """Return decorated picks from a cached resolver run, or None.
        Only a "resolved" file is a build; "thin" ones keep their items for
        inspection and must never reach the page."""
        res = _read_resolution(slice_label, fp)
        if res is None or _status_of(res) != "resolved":
            return None
        stored = res.get("items") or []
        # Only schema-1 files hold classic 16-item picks. Every later schema's
        # items are a 12-item build, even when older than RESOLUTION_SCHEMA.
        legacy = res.get("schema", 1) < 2
        if CLASSIC:
            # A file the resolver hasn't redone still holds its classic items.
            stored = res.get("classic_items") or (stored if legacy else [])
        elif stored and legacy:
            # Not yet recomputed by the resolver: these hold 16 items and can
            # repeat an upgrade chain. Reduce to a legal build for display.
            # Their scores favour cheap components, so keep each chain's top
            # tier rather than its top score.
            from build_hero_output import build_lineage_map
            ancestors, canon = build_lineage_map(items_assets)
            by_tier = sorted(stored, key=lambda p: (-p["tier"], -p["score"]))
            kept = {p["item_id"] for p in one_per_lineage(by_tier, canon, ancestors)}
            stored = select_picks(sorted((p for p in stored if p["item_id"] in kept),
                                         key=lambda p: -p["score"]),
                                  d.get("category_bands"))
        # Adapt the resolver's pick schema to the page's expected fields.
        picks = []
        for p in stored:
            picks.append(with_affinity({
                **_slot(p), "name": p["name"], "category": p["category"],
                "tier": p["tier"], "cost": p["cost"],
                "buy_min": round(p["avg_buy_time_s"] / 60, 1) if p.get("avg_buy_time_s") else None,
                "sell_min": (round(p["avg_sell_time_s"] / 60, 1)
                             if p.get("avg_sell_time_s") else None),
                "wr": p["win_rate"], "phase": p["phase"],
                "image": items_assets.get(p["item_id"], {}).get("image"),
                "item_id": p["item_id"],
                "tag": "stat",       # resolver doesn't have community-build metadata
                "pick_rate": p.get("personal_pick_rate", 0.0),
                "annotation": "",
                "lineage_chain": [],
                "is_active": p.get("is_active", False),
                "cooldown_s": None,
                "imbue": p.get("imbue"),
            }))
        return picks if picks else None

    out["match_only_archetypes_by_slice"] = {}
    for slice_label, src in SLICE_KEYS:
        orders = d["ability_orders"].get(src) or {}
        if "max_order_archetypes" in orders:
            # Spec 1.4+: the most-played max orders, with their lift measured
            # against every ladder that maxes three abilities (review X2; see
            # build_hero_output.max_order_archetypes).
            template_fps = template_fingerprints_by_slice.get(slice_label, set())
            match_only = []
            for a in orders["max_order_archetypes"]:
                fp = tuple(a["fingerprint_ability_ids"])
                if fp in template_fps:
                    continue  # already a template cluster; skip the duplicate
                rep_ids = a.get("representative_sequence_ids") or []
                bucket = {
                    "fingerprint_ability_ids": list(fp),
                    "fingerprint_ability_names": a["fingerprint_ability_names"],
                    "n_sequences": a["n_sequences"],
                    "total_matches": a["matches"],
                    "total_wins": a["wins"],
                    "n_players": a["players"],
                    "mean_win_rate": a["win_rate"],
                    "win_rate_lift_pp": a["win_rate_lift_pp"],
                    "lift_reference_win_rate": a["reference_win_rate"],
                }
                if rep_ids:
                    # The archetype's most-played full ladder (no longer its
                    # highest-WR one), under the field names the page reads.
                    bucket["best_full_ladder_ids"] = rep_ids
                    bucket["best_full_ladder_names"] = [abilities_meta.get(x, "?") for x in rep_ids]
                    bucket["best_full_ladder_wr"] = a.get("representative_win_rate")
                    bucket["best_full_ladder_matches"] = a.get("representative_matches")
                    bucket["best_full_ladder_players"] = None
                resolved = _load_resolved_items(slice_label, fp)
                if resolved:
                    bucket["items"] = resolved
                    bucket["resolved"] = True
                bucket.update(_resolution_fields(slice_label, fp, resolved))
                match_only.append(bucket)
            # Most played first: the lift is now centred near zero, so it no
            # longer says which alternative matters most.
            match_only.sort(key=lambda b: -b["total_matches"])
            out["match_only_archetypes_by_slice"][slice_label] = match_only
            continue
        # Hero JSONs from before spec 1.4 only carry the five best-WR ladders.
        # Their lift is survivorship (review X2), so it isn't shipped.
        full_orders = orders.get("best_full_orders") or []
        # Bucket every sequence by its max-order fingerprint. The per-hero
        # JSON renames the raw API `abilities` field to `sequence_ids`.
        by_fp: dict[tuple, dict] = {}
        for r in full_orders:
            fp = _max_order_from_sequence(r.get("sequence_ids") or [])
            if not fp or len(fp) < 3:
                continue
            bucket = by_fp.setdefault(fp, {
                "fingerprint_ability_ids": list(fp),
                "fingerprint_ability_names": [abilities_meta.get(a, "?") for a in fp],
                "n_sequences": 0,
                "total_matches": 0,
                "total_wins": 0,
                "n_players": 0,
                # Track the highest-WR sequence in this cluster so the
                # page can show the actual 16-step AP order, not just
                # the 3-ability max-order fingerprint.
                "_best_rep": None,
            })
            bucket["n_sequences"] += 1
            bucket["total_matches"] += r.get("matches", 0)
            bucket["total_wins"] += r.get("wins", 0)
            bucket["n_players"] += r.get("players") or 0
            seq_wr = (r.get("wins", 0) / r.get("matches", 1)) if r.get("matches") else 0
            best_so_far = bucket["_best_rep"]
            if best_so_far is None or seq_wr > best_so_far["wr"]:
                bucket["_best_rep"] = {
                    "wr": seq_wr,
                    "matches": r.get("matches", 0),
                    "players": r.get("players") or 0,
                    "sequence_ids": r.get("sequence_ids") or [],
                }

        template_fps = template_fingerprints_by_slice.get(slice_label, set())
        match_only = []
        for fp, bucket in by_fp.items():
            if fp in template_fps:
                continue  # already a template cluster; skip the duplicate
            if bucket["total_matches"] <= 0:
                continue
            wr = bucket["total_wins"] / bucket["total_matches"]
            bucket["mean_win_rate"] = round(wr, 4)
            bucket["win_rate_lift_pp"] = None
            # Promote the representative-full-ladder tracking from
            # internal scratch field to the final emitted shape. The
            # page renders this as the archetype's 16-step AP order.
            rep = bucket.pop("_best_rep", None)
            if rep and rep["sequence_ids"]:
                bucket["best_full_ladder_ids"] = rep["sequence_ids"]
                bucket["best_full_ladder_names"] = [abilities_meta.get(a, "?") for a in rep["sequence_ids"]]
                bucket["best_full_ladder_wr"] = round(rep["wr"], 4)
                bucket["best_full_ladder_matches"] = rep["matches"]
                bucket["best_full_ladder_players"] = rep["players"]
            # Attach resolved items if the resolver has run for this
            # (hero, slice, fingerprint). Falls back to None → page
            # shows the recommended ILP build with a caveat banner.
            resolved = _load_resolved_items(slice_label, fp)
            if resolved:
                bucket["items"] = resolved
                bucket["resolved"] = True
            bucket.update(_resolution_fields(slice_label, fp, resolved))
            match_only.append(bucket)
        match_only.sort(key=lambda b: -b["total_matches"])
        out["match_only_archetypes_by_slice"][slice_label] = match_only

    # Decorate each cluster's composite build with affinity/signature using
    # the same logic as the main picks, so clicking an archetype produces
    # a fully-featured build view.
    for c in out["archetypes"].get("clusters", []):
        if c.get("build"):
            c["build"] = [with_affinity(p) for p in c["build"]]
        # Resolve the cluster's ability ladder to display names here, where
        # the hero's ability metadata is in scope (the clustering pass only
        # sees build templates, which carry raw ability ids).
        if c.get("ability_order_ids"):
            c["ability_order_names"] = [abilities_meta.get(a, "?")
                                        for a in c["ability_order_ids"]]

    return out


def compute_counters_for_patch(patch_id: str, top_k: int = 12) -> tuple[dict, dict]:
    """
    For each (hero, enemy) cached counter file, compute how much more (or
    less) each item wins against that enemy than it does in general, over
    and above how the matchup itself goes. Returns (counters, matchups):
      counters = { hero_id: { enemy_id: [ {item_id, delta_pp, confidence_weighted_score, n_vs, n_base}, ... ] } }
        each list holding the top-K items by |score|, buy-this and avoid-this mixed;
      matchups = { hero_id: { enemy_id: {delta_pp, n_item_rows} } }
        the matchup itself: the hero's item-holding WR against this enemy minus
        its item-holding WR in general, in pp.

    delta_pp = (item WR vs enemy − pooled WR vs enemy) − (item WR overall −
    pooled WR overall), both pools taken over the upgrades present in both
    files, each weighted by its own matches (review M2). The old delta,
    item WR vs enemy − item WR overall, carried the matchup's whole effect
    into every item: in 54% of pairs all 12 kept items had the same sign, and
    a pair's summed deltas were 12 × the matchup gap. Centring each file on
    its own pool also takes out a shift between the time windows the two
    files were fetched over (review X2 of the pipeline review), although not
    a change in which items were bought.
    """
    counters_dir = CACHE / patch_id / "counters"
    hero_data_dir = CACHE / patch_id / "hero_data"
    if not counters_dir.exists():
        return {}, {}

    # Per-hero baselines (high-MMR slice — counters were fetched at HMMR)
    baselines: dict[int, dict[int, dict]] = {}
    with open(CACHE / "playable_heroes.json", encoding="utf-8") as _fh:
        _playable = json.load(_fh)
    for h in _playable:
        f = hero_data_dir / f"itemstats_hmmr_{h['id']}.json"
        if not f.exists():
            continue
        try:
            with open(f, encoding="utf-8") as _fh:
                d = json.load(_fh)
        except Exception:
            continue
        baselines[h["id"]] = {s["item_id"]: s for s in d}

    out: dict[int, dict[int, list]] = {}
    matchups: dict[int, dict[int, dict]] = {}
    for cf in counters_dir.glob("*_vs_*.json"):
        try:
            stem = cf.stem  # "19_vs_31"
            hero_id, enemy_id = (int(x) for x in stem.split("_vs_"))
        except ValueError:
            continue
        try:
            with open(cf, encoding="utf-8") as _fh:
                stats = json.load(_fh)
        except Exception:
            continue
        baseline_for_hero = baselines.get(hero_id, {})
        if not baseline_for_hero:
            continue

        # Methodology review §2.8 Problem 1: replace hard thresholds
        # (n_vs >= 100, n_base >= 200, |Δ| >= 0.4) with a continuous
        # confidence-weighted score:
        #     score = Δpp × min(1, n_vs/300) × min(1, n_base/500)
        # Items with thin samples or tiny effect get attenuated rather
        # than dropped, which removes the 0.39pp-vs-0.41pp discontinuity
        # the review flagged. We keep a soft floor (n_vs >= 25, n_base
        # >= 50) only to filter pure noise from heroes with one or two
        # matchup observations — the confidence weight handles the rest.
        # Pools over the upgrades both files hold, for the main effect.
        common = []
        for s in stats:
            base = baseline_for_hero.get(s["item_id"])
            it = items_assets.get(s["item_id"])
            if (base and s.get("matches", 0) > 0 and base.get("matches", 0) > 0
                    and it and it.get("type") == "upgrade"
                    and it.get("item_slot_type") in ("weapon", "vitality", "spirit")):
                common.append((s, base))
        n_vs_pool = sum(s["matches"] for s, _ in common)
        n_base_pool = sum(b["matches"] for _, b in common)
        if not n_vs_pool or not n_base_pool:
            continue
        pool_vs = sum(s["wins"] for s, _ in common) / n_vs_pool
        pool_base = sum(b["wins"] for _, b in common) / n_base_pool
        matchups.setdefault(hero_id, {})[enemy_id] = {
            "delta_pp": round((pool_vs - pool_base) * 100, 2),
            "n_item_rows": n_vs_pool,
        }

        deltas = []
        for s in stats:
            iid = s["item_id"]
            base = baseline_for_hero.get(iid)
            if not base:
                continue
            n_vs = s.get("matches", 0)
            n_base = base.get("matches", 0)
            if n_vs < 25 or n_base < 50:
                continue  # pure-noise floor only
            it = items_assets.get(iid)
            if not (it and it.get("type") == "upgrade"
                    and it.get("item_slot_type") in ("weapon", "vitality", "spirit")):
                continue
            wr_vs = s["wins"] / n_vs
            wr_base = base["wins"] / n_base
            delta_pp = round(((wr_vs - pool_vs) - (wr_base - pool_base)) * 100, 2)
            conf = min(1.0, n_vs / 300.0) * min(1.0, n_base / 500.0)
            score = round(delta_pp * conf, 3)
            # A near-zero confidence-weighted score is below the noise
            # floor — drop it. This collapses the old |Δ|>=0.4 threshold
            # into a single continuous criterion.
            if abs(score) < 0.05:
                continue
            # Only keep id-keyed fields; UI looks up name/cat/tier/cost/image
            # from a shared items dict embedded once per patch (saves ~2 MB).
            deltas.append({
                "item_id": iid,
                "delta_pp": delta_pp,
                "confidence_weighted_score": score,
                "n_vs": n_vs,
                "n_base": n_base,
            })
        if not deltas:
            continue
        # Keep top-K by |confidence-weighted score| (§2.8 Problem 1).
        # The score already attenuates thin samples and tiny effects, so
        # ranking by it gives the cleanest signal — no separate top-3-each-side
        # logic needed because confidence weighting handles the symmetry.
        deltas.sort(key=lambda x: -abs(x["confidence_weighted_score"]))
        kept = deltas[:top_k]
        kept.sort(key=lambda x: -x["confidence_weighted_score"])
        out.setdefault(hero_id, {})[enemy_id] = kept
    return out, matchups


def build_patch_payload(patch_id: str) -> dict | None:
    """Run the full compact pipeline for one patch and return its payload.
    Returns None if the patch has no per-hero outputs on disk.

    Loads per-patch asset snapshots (heroes.json/items.json from
    cache/<patch_id>/) so item attributes that may differ between patches
    (e.g. Shadow Weave at T4 on patch_125825 → T3 on patch_129989) display
    correctly per patch.
    """
    from _paths import PATCH_REGISTRY  # local import to keep the global pure
    hero_out_dir = HERO_ROOT / patch_id
    patch_cache_dir = CACHE / patch_id
    files = sorted(hero_out_dir.glob("*_build.json"))
    if not files:
        print(f"  {patch_id}: no hero outputs on disk — skipped")
        return None

    def _load(p):
        with open(p, encoding="utf-8") as _fh:
            return json.load(_fh)
    raw_outputs = [_load(f) for f in files]
    print(f"  {patch_id}: loaded {len(raw_outputs)} hero outputs")

    # Swap module-level asset dicts to this patch's snapshot for the
    # duration of this call. Used by compact_hero, _aggregate_cluster_build,
    # _optimize_cluster_build, compute_counters_for_patch, etc.
    global heroes_assets, items_assets
    saved_h, saved_i = heroes_assets, items_assets
    heroes_assets, items_assets = load_patch_assets(patch_id)
    print(f"  {patch_id}: loaded patch-specific asset snapshot ({len(items_assets)} items)")
    try:
        return _build_patch_payload_inner(patch_id, raw_outputs, hero_out_dir, patch_cache_dir, PATCH_REGISTRY)
    finally:
        heroes_assets, items_assets = saved_h, saved_i


def _hero_picks(h: dict):
    """Every item pick the page can render for one hero: the recommended
    phases, each rank slice's build, the item-set archetype builds, and the
    joint and match-only archetype items of every slice. The imbue fallback
    and the items_dict harvest both walk this, so a pick can't get an imbue
    target on one slice and not on another (or be shown without its
    target's name)."""
    for ph in ("early", "mid", "late"):
        yield from (((h.get("recommended") or {}).get("items") or {}).get("phases") or {}).get(ph) or []
    for picks in (h.get("items_by_slice") or {}).values():
        yield from picks or []
    for c in (h.get("archetypes") or {}).get("clusters", []):
        yield from c.get("build") or []
    for key in ("joint_archetypes_by_slice", "match_only_archetypes_by_slice"):
        for archs in (h.get(key) or {}).values():
            for a in archs or []:
                yield from a.get("items") or []


def _build_patch_payload_inner(patch_id, raw_outputs, hero_out_dir, patch_cache_dir, PATCH_REGISTRY):
    baselines = compute_cross_hero_baselines(raw_outputs)

    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from build_hero_output import build_lineage_map  # noqa: E402
    ancestors_of, lineage_canon = build_lineage_map(items_assets)

    # Pre-load high-MMR baseline once (used per hero)
    try:
        with open(patch_cache_dir / "hero_stats_hmmr.json", encoding="utf-8") as _fh:
            hero_stats_hmmr = json.load(_fh)
        baseline_by_hero = {h["hero_id"]: h for h in hero_stats_hmmr}
    except Exception:
        baseline_by_hero = {}

    def cluster_one(d):
        hid = d["hero"]["id"]
        stats_path = patch_cache_dir / "hero_data" / f"itemstats_hmmr_{hid}.json"
        try:
            if stats_path.exists():
                with open(stats_path, encoding="utf-8") as _fh:
                    hero_stats = json.load(_fh)
            else:
                hero_stats = []
        except Exception:
            hero_stats = []
        pair_path = patch_cache_dir / "hero_data" / f"perm2_hmmr_{hid}.json"
        try:
            if pair_path.exists():
                with open(pair_path, encoding="utf-8") as _fh:
                    pair_stats = json.load(_fh)
            else:
                pair_stats = []
        except Exception:
            pair_stats = []
        base_h = baseline_by_hero.get(hid)
        baseline_wr_h = (base_h["wins"] / base_h["matches"]) if (base_h and base_h.get("matches")) else None
        meta_high = d.get("items", {}).get("high_mmr", {}).get("item_metadata", {})
        meta_by_int: dict[int, dict] = {}
        for k, v in meta_high.items():
            try:
                meta_by_int[int(k)] = v
            except (ValueError, TypeError):
                pass
        return hid, cluster_archetypes_for_hero_in(
            hid, patch_cache_dir,
            hero_item_stats=hero_stats,
            pair_stats=pair_stats,
            baseline_wr=baseline_wr_h,
            lineage_canon=lineage_canon,
            ancestors_of=ancestors_of,
            metadata_by_item=meta_by_int,
            category_bands=d.get("category_bands"),
        )

    # SERIAL ON PURPOSE (max_workers=1). This used to run 4 threads, which
    # made the payload non-reproducible: building twice from byte-identical
    # inputs produced different archetype cluster builds — not merely
    # reordered, but different items with different match counts (e.g. a
    # slot holding Warp Stone @13,089 matches in one run and Enchanter's
    # Emblem @22,692 in the next). So the concurrency was racing on shared
    # state and could emit wrong numbers, which is a correctness bug, not a
    # cosmetic one.
    #
    # Verified: 2 serial runs → identical sha1; 2 threaded runs → different.
    # Cost is ~110s vs ~31s for this stage, which is noise next to the
    # fetch phases, and it buys two things: trustworthy output, and a
    # reproducible payload hash — which the "Updated N ago" stamp in
    # build_page.py depends on to tell "data actually changed" from "we ran
    # the pipeline again".
    #
    # Re-enabling threads requires finding the shared mutable state first
    # (the old note claimed CBC releases the GIL; that says nothing about
    # the Python-level state these callbacks touch).
    archetypes_by_hero: dict[int, dict] = {}
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import time as _time
    t0 = _time.time()
    with ThreadPoolExecutor(max_workers=1) as pool:
        futs = {pool.submit(cluster_one, d): d for d in raw_outputs}
        done = 0
        for fut in as_completed(futs):
            hid, result = fut.result()
            archetypes_by_hero[hid] = result
            done += 1
            if done % 10 == 0 or done == len(raw_outputs):
                print(f"    clustered {done}/{len(raw_outputs)} heroes  ({_time.time()-t0:.1f}s)")

    heroes_data = []
    n_signature = 0
    for d in raw_outputs:
        hid = d["hero"]["id"]
        ch = compact_hero(d, baselines=baselines, archetypes=archetypes_by_hero.get(hid),
                          patch_id=patch_id)
        for ph in ("early", "mid", "late"):
            for p in ch["recommended"]["items"]["phases"][ph]:
                if p.get("signature"):
                    n_signature += 1
        heroes_data.append(ch)

    heroes_data.sort(key=lambda h: h["name"])
    tier = sorted(heroes_data, key=lambda h: -h["mmr"]["high"]["wr"])

    meta = PATCH_REGISTRY.get(patch_id, {})
    print(f"  {patch_id}: computing matchup counter signals …")
    counters, matchups = compute_counters_for_patch(patch_id)
    n_pairs = sum(len(v) for v in counters.values())
    print(f"  {patch_id}: {n_pairs} (hero,enemy) pairs with usable counter data")

    # Build a shared items dict for client-side lookups (counter rows and
    # imbue-target ability resolution). Only includes ids actually
    # referenced anywhere on the page to keep the dict tight.
    seen_item_ids: set[int] = set()
    for hd in counters.values():
        for lst in hd.values():
            for c in lst:
                seen_item_ids.add(c["item_id"])
    # Also include any imbue_target_id surfaced by picks — these are
    # ability ids (not upgrade-item ids) but live in the same items.json
    # under the signature1..4 slots, so the asset dict resolves them.
    # Walk both top-level picks AND their lineage_chain ancestors, since
    # passive imbue components (Compress Cooldown, Mystic Expansion,
    # Duration Extender) carry their own imbue_target_id on the chain
    # entry — that's what stage rows render.
    def _harvest_imbue_targets(p):
        if p.get("imbue_target_id"):
            seen_item_ids.add(p["imbue_target_id"])
        for c in (p.get("lineage_chain") or []):
            if c.get("imbue_target_id"):
                seen_item_ids.add(c["imbue_target_id"])
    for h in heroes_data:
        for p in _hero_picks(h):
            _harvest_imbue_targets(p)
    items_dict: dict[int, dict] = {}
    for iid in seen_item_ids:
        it = items_assets.get(iid)
        if it:
            items_dict[iid] = {
                "name": it.get("name", "?"),
                "category": it.get("item_slot_type"),
                "tier": it.get("item_tier"),
                "cost": it.get("cost"),
                "image": it.get("image"),
            }

    # Methodology review §2.8 Problem 2: enemy-team trait taxonomy.
    # The page client-side can use this map to aggregate per-enemy
    # counter deltas with max-per-trait saturation instead of summing
    # per-enemy (which double-counts shared traits like 'sustain' when
    # the team has two healers). Partial coverage by class_name — heroes
    # not in the map fall back to the old per-enemy summation, which
    # degrades gracefully.
    from hero_traits import HERO_TRAITS, TRAITS
    hero_traits_by_id: dict[int, list[str]] = {}
    for h in heroes_data:
        cn = h.get("class_name") or h.get("name", "").lower()
        traits = HERO_TRAITS.get(cn)
        if traits:
            hero_traits_by_id[h["id"]] = sorted(traits)

    return {
        "id": patch_id,
        "title": meta.get("title", patch_id),
        "min_unix_timestamp": meta.get("min_ts", 0),
        "spike_bonuses": spike_bonuses(),
        "hero_count": len(heroes_data),
        "signature_picks": n_signature,
        "heroes": heroes_data,
        "tier_order_ids": [h["id"] for h in tier],
        "counters": counters,
        # Hero-vs-enemy main effect, for ranking matchups; `counters` deltas
        # are net of it. See compute_counters_for_patch.
        "matchups": matchups,
        "hero_traits": hero_traits_by_id,
        "trait_taxonomy": list(TRAITS),
        "items_dict": items_dict,
    }


def cluster_archetypes_for_hero_in(hid: int, patch_cache_dir, max_clusters: int = 3,
                                    hero_item_stats: list | None = None,
                                    pair_stats: list | None = None,
                                    baseline_wr: float | None = None,
                                    lineage_canon: dict | None = None,
                                    ancestors_of: dict | None = None,
                                    metadata_by_item: dict | None = None,
                                    category_bands: dict | None = None) -> dict:
    """Patch-scoped variant: looks up build-stats / build files under the
    given patch_cache_dir rather than the module-level HERO_DATA constant.
    """
    seen_ids: set[int] = set()
    builds: list[dict] = []
    for slice_label in ("all", "hmmr"):
        f = patch_cache_dir / "hero_data" / f"buildstats_{slice_label}_{hid}.json"
        if not f.exists():
            continue
        with open(f, encoding="utf-8") as _fh:
            _rows = json.load(_fh)
        for st in _rows:
            bid = st["hero_build_id"]
            if bid in seen_ids:
                continue
            if st["matches"] < 50:
                continue
            bf = BUILD_FILES / f"build_{bid}.json"
            if not bf.exists():
                continue
            try:
                with open(bf, encoding="utf-8") as _fh:
                    d = json.load(_fh)
            except Exception:
                continue
            if not (isinstance(d, list) and d):
                continue
            b = d[0].get("hero_build")
            if not b or "details" not in b:
                continue
            items: set[int] = set()
            for cat in b["details"].get("mod_categories", []):
                for mod in cat.get("mods", []):
                    iid = mod.get("ability_id")
                    if iid:
                        items.add(iid)
            if not items:
                continue
            seen_ids.add(bid)
            builds.append({
                "id": bid, "name": b.get("name", "?"),
                "wr": st["wins"] / st["matches"], "matches": st["matches"], "items": items,
                "ability_order": _template_ability_order(b),
            })

    if not builds:
        return {"clusters": [], "total_builds": 0}
    if len(builds) <= 2:
        k = 1
    elif len(builds) <= 5:
        k = 2
    else:
        k = min(max_clusters, max(2, len(builds) // 4))
    clusters = _agglomerative(builds, k)
    out = []
    for ci in clusters:
        in_b = [builds[i] for i in ci]
        out_b = [builds[i] for i in range(len(builds)) if i not in ci]
        meta = _label_cluster(in_b, out_b)
        meta["share"] = round(len(in_b) / len(builds), 3)
        meta["sample_build_names"] = [b["name"] for b in sorted(in_b, key=lambda x: -x["wr"])[:3]]
        meta.update(_cluster_ability_order(in_b))
        if hero_item_stats is not None and lineage_canon is not None and ancestors_of is not None:
            # Try the synergy-ILP optimizer first (per-archetype stat optimization).
            # Fall back to frequency-based aggregation if the optimizer can't find
            # enough viable picks (rare — happens for low-data clusters).
            optimized = []
            if pair_stats is not None and baseline_wr is not None and len(in_b) >= 2:
                optimized = _optimize_cluster_build(
                    in_b, hero_item_stats, pair_stats, baseline_wr,
                    lineage_canon, ancestors_of, metadata_by_item, category_bands,
                )
            if optimized:
                meta["build"] = optimized
                meta["build_method"] = "synergy_ilp"  # the good kind
            else:
                meta["build"] = _aggregate_cluster_build(in_b, hero_item_stats,
                                                         lineage_canon, ancestors_of, metadata_by_item,
                                                         category_bands)
                meta["build_method"] = "frequency"  # fallback
        out.append(meta)
    out.sort(key=lambda c: -c["share"])
    return {"clusters": out, "total_builds": len(builds)}


def main() -> None:
    print("Building page payload …")
    from _paths import PATCH_IDS_BY_AGE  # local import to keep the global pure

    # Patch folders are never deleted — older patches stay on disk as data
    # (and still feed the cross-patch imbue fallback below) — but the PAGE
    # ships at most two: the current patch and one reference patch (see
    # below). Ordering comes from the
    # registry's min_ts, not folder-name sort, since patch ids are thread
    # ids whose string order breaks when they gain a digit.
    patches_root = ROOT / "heroes"
    on_disk = {p.name for p in patches_root.iterdir() if p.is_dir()}
    ordered = [pid for pid in reversed(PATCH_IDS_BY_AGE) if pid in on_disk]
    # Anything on disk the registry doesn't know about (hand-made folder,
    # or a patch dropped from patches.json) still counts as history for the
    # fallback, just after everything the registry can order.
    ordered += sorted(on_disk - set(PATCH_IDS_BY_AGE), reverse=True)
    print(f"Patch folders on disk: {ordered}")

    # A brand-new patch has almost no matches for its first hours: shipping
    # it would mean a page of empty builds. So ship the newest patch whose
    # Phantom+ slice (the one the page opens on) has a build for most heroes,
    # and the next older such patch as the reference; the next run switches
    # automatically once the new patch qualifies. _paths.page_patches holds
    # the rule, so the refresh backfills the same patches the page ships.
    # The all-MMR threshold below is only the fallback for when no patch
    # qualifies at all (e.g. right after a ranked reset).
    from _paths import page_patches
    ship_current, ship_reference = page_patches(ordered)
    DATA_RICH_THRESHOLD = 100_000

    def _patch_total_matches(p):
        return sum(((h.get("mmr") or {}).get("all") or {}).get("matches", 0)
                   for h in p.get("heroes", []))

    payloads = {}
    chosen = None
    # The classic overlay covers whichever patches the main page already ships,
    # so `build_page_data.py` has to have run in the default mode first.
    classic_patches = []
    if CLASSIC:
        with open(CACHE / "page_data.json", encoding="utf-8") as f:
            shipped = json.load(f)
        chosen = shipped["default_patch"]
        classic_patches = list(shipped["patches"])
    if not CLASSIC and ship_current:
        payload = build_patch_payload(ship_current)
        if payload:
            payloads[ship_current] = payload
            chosen = ship_current
    # Classic mode builds every patch the main page ships. Otherwise this is
    # the fallback walk, run only when no patch passed the Phantom+ rule.
    for pid in ((classic_patches or ordered) if CLASSIC else [] if chosen else ordered):
        payload = build_patch_payload(pid)
        if not payload:
            continue
        total = _patch_total_matches(payload)
        payloads[pid] = payload
        if CLASSIC:
            continue
        if total >= DATA_RICH_THRESHOLD:
            chosen = pid
            break
        print(f"  {pid}: {total:,} matches < {DATA_RICH_THRESHOLD:,} threshold — "
              f"too thin to ship alone, checking the previous patch")
    if chosen is None and payloads:
        chosen = next(iter(payloads))  # nothing qualified; ship the newest anyway
    if not CLASSIC and chosen and chosen != (ordered[0] if ordered else None):
        print(f"  showing {chosen} until {ordered[0]} has a Phantom+ build "
              f"for most heroes")

    # Ship the current patch PLUS the one before it, as a deeper-sample
    # reference. A patch is only days old for most of its life, and after a
    # ranked reset its high-MMR slices are thin (07-28 shipped with ~1.4K
    # Phantom+ matches/hero against the previous patch's ~36K), so the
    # newest numbers are the most relevant but the least settled. Two tabs
    # let a reader cross-check a noisy current-patch build against a
    # settled one instead of having to trust a small sample.
    # Only a patch with Phantom+ builds qualifies: an empty reference tab is
    # worse than none.
    reference = None
    if chosen and not CLASSIC:
        candidates = ([ship_reference] if chosen == ship_current and ship_reference
                      else [pid for pid in ordered[ordered.index(chosen) + 1:]
                            if pid == ship_current])
        for pid in candidates:
            payload = payloads.get(pid) or build_patch_payload(pid)
            if payload:
                payloads[pid] = payload
                reference = pid
                print(f"  reference patch: {pid} "
                      f"({_patch_total_matches(payload):,} matches)")
                break
        if reference is None:
            print("  no older patch has Phantom+ builds; shipping no reference tab")
    # Everything older stays on disk (and still feeds the imbue fallback
    # below) but is not shipped.
    if not CLASSIC:
        payloads = {pid: payloads[pid] for pid in (chosen, reference) if pid}

    # Cross-patch imbue-target fallback. A new patch (e.g. patch_129989) often
    # has zero community-build metadata for the first few days because few
    # players have published builds at high MMR yet. Imbue choices, however,
    # are tied to (hero, item) pairs — they don't change patch-over-patch
    # unless an ability gets reworked. So when a pick on a newer patch is
    # missing imbue_target_id, fall back to the same (hero, item) target
    # from a prior patch's data. This restores 🔮 → ability badges on
    # patches that haven't accumulated community builds yet.
    # Reads every patch folder on disk (`ordered`), not just the one being
    # shipped — that's the whole point of keeping old patches around.
    if len(ordered) > 1:
        # Build a (hero_id, item_id) -> (target_id, share, source_patch) map
        # from each patch's per-hero JSON metadata (not just the picks),
        # since the metadata covers far more items than what the optimizer
        # ends up choosing. Prioritize newer patches but accept any.
        cross_imbue: dict[tuple[int, int], tuple[int, float | None, str]] = {}
        for pid in ordered:
            hero_dir = ROOT / "heroes" / pid
            if not hero_dir.exists():
                continue
            for hf in hero_dir.glob("*_build.json"):
                try:
                    with open(hf, encoding="utf-8") as _fh:
                        hd = json.load(_fh)
                except Exception:
                    continue
                hid = hd.get("hero", {}).get("id")
                if hid is None:
                    continue
                for slice_label in ("high_mmr", "all_mmr"):
                    md = hd.get("items", {}).get(slice_label, {}).get("item_metadata", {})
                    for iid_str, m in md.items():
                        try:
                            iid = int(iid_str)
                        except (ValueError, TypeError):
                            continue
                        tgt = m.get("imbue_target_id")
                        if not tgt:
                            continue
                        key = (hid, iid)
                        cross_imbue.setdefault(key, (tgt,
                                                    m.get("imbue_target_share"), pid))

        # Hero-mode fallback: per-hero modal imbue target across ALL items
        # in the hero's metadata. When a hero has no community-build target
        # for a specific item but the hero consistently imbues most other
        # items onto the same ability (e.g. Lash imbues 4 items onto Ground
        # Strike), we use that ability as a reasonable default for the
        # missing item. Targets are hero-specific so this only works
        # *within* a hero, never across heroes.
        from collections import Counter
        hero_modal_target: dict[int, tuple[int, str]] = {}  # hid -> (target_id, source_pid)
        for pid in ordered:
            hero_dir = ROOT / "heroes" / pid
            if not hero_dir.exists():
                continue
            for hf in hero_dir.glob("*_build.json"):
                try:
                    with open(hf, encoding="utf-8") as _fh:
                        hd = json.load(_fh)
                except Exception:
                    continue
                hid = hd.get("hero", {}).get("id")
                if hid is None or hid in hero_modal_target:
                    continue  # newer patch already supplied a modal
                target_counter: Counter = Counter()
                for slice_label in ("high_mmr", "all_mmr"):
                    md = hd.get("items", {}).get(slice_label, {}).get("item_metadata", {})
                    for m in md.values():
                        tgt = m.get("imbue_target_id")
                        if tgt:
                            target_counter[tgt] += 1
                if target_counter:
                    top, _ = target_counter.most_common(1)[0]
                    hero_modal_target[hid] = (top, pid)

        # Apply fallback: any pick missing imbue_target_id but present in the
        # cross-patch map gets filled in. If the cross-patch map doesn't
        # have an entry, fall back to the hero's modal target.
        filled = 0
        modal_filled = 0
        for pid, payload in payloads.items():
            for h in payload["heroes"]:
                hid = h["id"]
                modal = hero_modal_target.get(hid)
                def _fill(p):
                    nonlocal filled, modal_filled
                    if p.get("imbue") and not p.get("imbue_target_id"):
                        key = (hid, p.get("item_id"))
                        hit = cross_imbue.get(key)
                        if hit:
                            p["imbue_target_id"] = hit[0]
                            p["imbue_target_share"] = hit[1]
                            if hit[2] != pid:
                                p["imbue_target_source_patch"] = hit[2]
                            filled += 1
                        elif modal:
                            p["imbue_target_id"] = modal[0]
                            p["imbue_target_inferred"] = True  # weakest signal
                            p["imbue_target_source_patch"] = modal[1]
                            modal_filled += 1
                    for c in (p.get("lineage_chain") or []):
                        if c.get("imbue") and not c.get("imbue_target_id"):
                            key = (hid, c.get("item_id"))
                            hit = cross_imbue.get(key)
                            if hit:
                                c["imbue_target_id"] = hit[0]
                                c["imbue_target_share"] = hit[1]
                                if hit[2] != pid:
                                    c["imbue_target_source_patch"] = hit[2]
                                filled += 1
                            elif modal:
                                c["imbue_target_id"] = modal[0]
                                c["imbue_target_inferred"] = True
                                c["imbue_target_source_patch"] = modal[1]
                                modal_filled += 1
                for p in _hero_picks(h):
                    _fill(p)
        # Re-harvest items_dict ids since we just added new imbue_target_ids.
        # The patch's items_dict was built before fallback ran, so any newly
        # filled target won't resolve to a name. Rebuild items_dict per patch.
        for pid, payload in payloads.items():
            seen: set[int] = set(int(k) for k in payload["items_dict"].keys())
            for h in payload["heroes"]:
                def _harvest_ids(p):
                    if p.get("imbue_target_id"):
                        seen.add(p["imbue_target_id"])
                    for c in (p.get("lineage_chain") or []):
                        if c.get("imbue_target_id"):
                            seen.add(c["imbue_target_id"])
                for p in _hero_picks(h):
                    _harvest_ids(p)
            for iid in seen:
                if str(iid) in payload["items_dict"] or iid in payload["items_dict"]:
                    continue
                it = items_assets.get(iid)
                if it:
                    payload["items_dict"][iid] = {
                        "name": it.get("name", "?"),
                        "category": it.get("item_slot_type"),
                        "tier": it.get("item_tier"),
                        "image": it.get("image"),
                    }
        if filled or modal_filled:
            print(f"  imbue-target fallback: {filled} cross-patch + {modal_filled} hero-modal-inferred")

    # The shipped patches were chosen above: `chosen` (the default tab) and,
    # when one qualifies, the older reference patch. They stay keyed by patch
    # id, which is what the page's patch toggle reads.
    default_patch = chosen

    page_data = {
        "spec_version": SPEC_VERSION,
        "data_source": "api.deadlock-api.com",
        "default_patch": default_patch,
        "patches": payloads,
    }

    target = PAGE_DATA
    with open(target, "w", encoding="utf-8") as f:
        json.dump(page_data, f, separators=(",", ":"), ensure_ascii=False)
    size = target.stat().st_size
    print(f"\n[saved] {target}  {size:,} bytes  ({size/1024:.1f} KB)")
    for pid, p in payloads.items():
        marker = "  <- default" if pid == default_patch else ""
        print(f"  {pid}: {p['hero_count']} heroes, {p['signature_picks']} signature picks{marker}")


if __name__ == "__main__":
    main()
