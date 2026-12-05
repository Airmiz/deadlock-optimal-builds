"""Deadlock's inventory rules, and the per-hero category bands builds must fit.

Since 2025-05-08 a hero holds at most 12 upgrades and any slot takes any
category. Since 2025-11-21 that is 9 slots from the start plus 1 for each enemy
Walker destroyed. There is no per-category limit in the game, but real
inventories are far from even: about 3% of full ones are 4/4/4, and the mean
weapon count runs from about 0 (Kelvin) to 7 (Venator).

Win rate alone doesn't capture that. Left unconstrained, the optimizer gives
some heroes no vitality at all, so each build is held near what that hero's
players actually carry. See docs/methodology.md for the evidence.

The old 16-item rules live on as the classic build system, behind the page's
flip: 4 weapon / 4 vitality / 4 spirit / 4 flex, with each category between 4
and 8 items. BUILD_SYSTEM=classic switches every helper here over to them.
"""
from __future__ import annotations

import math
from collections import Counter

from _paths import CLASSIC

INVENTORY_SLOTS = 16 if CLASSIC else 12
BASE_SLOTS = 9
EXTRA_SLOTS = 3
CATEGORIES = ("weapon", "vitality", "spirit")

# Bands come from matches at least this long, when inventories are full.
LONG_MATCH_S = 2100
# How far a build may stray from the hero's mean holding in each category.
BAND_HALF_WIDTH = 1.5
# Fewer full inventories than this and a hero's own mean is too noisy to use.
MIN_INVENTORIES_FOR_BAND = 30

# For heroes without enough data. Spans the per-hero means seen across the
# roster (weapon 0.1-7.0, vitality 2.8-5.7, spirit 0.7-8.0, Sep-Nov 2026) plus
# the same half width.
DEFAULT_BOUNDS = {"weapon": [0, 9], "vitality": [1, 8], "spirit": [0, 10]}
CLASSIC_BOUNDS = {"weapon": [4, 8], "vitality": [4, 8], "spirit": [4, 8]}

# Bump when the way match-only archetypes pick items changes, so committed
# resolutions get recomputed. See match_archetype_resolver.py.
RESOLUTION_SCHEMA = 3  # 3: siblings no longer share a chain; tighter bands


def default_bands() -> dict:
    bounds = CLASSIC_BOUNDS if CLASSIC else DEFAULT_BOUNDS
    return {"source": "default", "inventories": 0, "mean": None,
            "bounds": {c: list(b) for c, b in bounds.items()}}


def bands_from_item_stats(rows: list, items_by_id: dict) -> dict:
    """Per-category bands for one hero from /v1/analytics/item-stats rows.

    `matches - sold` counts matches that ended with the item still held, since
    an item absorbed into an upgrade counts as sold. Summing that per category
    gives the hero's end-of-match inventory mix.
    """
    if CLASSIC:
        return default_bands()
    held: Counter = Counter()
    for r in rows or []:
        it = items_by_id.get(r.get("item_id"))
        if not it or it.get("type") != "upgrade" or it.get("item_slot_type") not in CATEGORIES:
            continue
        held[it["item_slot_type"]] += max(0, r.get("matches", 0) - (r.get("sold") or 0))
    total = sum(held.values())
    inventories = total // INVENTORY_SLOTS
    if inventories < MIN_INVENTORIES_FOR_BAND:
        return default_bands()
    mean = {c: INVENTORY_SLOTS * held[c] / total for c in CATEGORIES}
    return {
        "source": "hero",
        "inventories": inventories,
        "mean": {c: round(m, 2) for c, m in mean.items()},
        # The whole counts within BAND_HALF_WIDTH of the mean: a mean of 4.1
        # allows 3-5. (Rounding outward used to allow 2-6.) The floors sum to
        # at most 10.5 and the ceilings to at least 13.5, so 12 always fits.
        "bounds": {c: [max(0, math.ceil(m - BAND_HALF_WIDTH)),
                       min(INVENTORY_SLOTS, math.floor(m + BAND_HALF_WIDTH))]
                   for c, m in mean.items()},
    }


def soul_budget_from_item_stats(rows: list, items_by_id: dict,
                                slots: int = INVENTORY_SLOTS) -> int | None:
    """What a full inventory of this hero's held items costs, in souls.

    `slots` times the mean cost of the upgrades players on this hero still hold
    when the match ends (`matches - sold`, as in bands_from_item_stats). A
    recommended build costing more than this asks for an inventory the hero's
    players don't reach. None under the classic rules, and when there are too
    few held items to say.
    """
    if CLASSIC:
        return None
    cost = held = 0
    for r in rows or []:
        it = items_by_id.get(r.get("item_id"))
        if not it or it.get("type") != "upgrade" or it.get("item_slot_type") not in CATEGORIES:
            continue
        k = max(0, r.get("matches", 0) - (r.get("sold") or 0))
        cost += k * (it.get("cost") or 0)
        held += k
    if held < MIN_INVENTORIES_FOR_BAND * slots:
        return None
    return int(round(slots * cost / held, -2))


def fit_bounds(bands: dict | None, available: dict,
               slots: int = INVENTORY_SLOTS) -> tuple[dict, dict, int]:
    """Make the bands satisfiable for the candidates on offer.

    Returns (floors, ceilings, target build size). Thin slices can have too few
    candidates in a category, so floors drop to what exists and ceilings widen
    until the build can fill. A build only comes up short when there are fewer
    candidates than slots overall. The classic rules are fixed, so a pool that
    can't meet them leaves the solver with no solution, as it always did.
    """
    bounds = (bands or default_bands())["bounds"]
    if CLASSIC:
        return ({c: bounds[c][0] for c in CATEGORIES},
                {c: bounds[c][1] for c in CATEGORIES}, slots)
    floors = {c: min(bounds[c][0], available.get(c, 0)) for c in CATEGORIES}
    ceilings = {c: min(bounds[c][1], available.get(c, 0)) for c in CATEGORIES}
    target = min(slots, sum(available.get(c, 0) for c in CATEGORIES))
    short = target - sum(ceilings.values())
    for c in sorted(CATEGORIES, key=lambda c: available.get(c, 0) - ceilings[c], reverse=True):
        if short <= 0:
            break
        extra = min(short, available.get(c, 0) - ceilings[c])
        ceilings[c] += extra
        short -= extra
    return floors, ceilings, target


def select_picks(ranked: list[dict], bands: dict | None = None,
                 slots: int = INVENTORY_SLOTS, budget: int | None = None) -> list[dict]:
    """Take a build from best-first candidates, staying inside the bands.

    Each category's floor is filled with its best items first, then the rest of
    the build goes to the best remaining items whose category has room. Returns
    the picks in the order they were ranked.

    With a `budget` (souls), an item is skipped when taking it would leave too
    little to fill the remaining slots with the cheapest candidates. A budget
    below the cheapest possible build is raised to it.
    """
    if CLASSIC:
        return classic_picks(ranked)
    ranked = [c for c in ranked if c.get("category") in CATEGORIES]
    floors, ceilings, target = fit_bounds(bands, Counter(c["category"] for c in ranked), slots)
    costs = sorted(c.get("cost") or 0 for c in ranked)
    if budget is not None:
        budget = max(budget, sum(costs[:target]))
    chosen: set[int] = set()
    counts: Counter = Counter()
    spent = 0

    def affordable(c: dict) -> bool:
        if budget is None:
            return True
        left = target - len(chosen) - 1
        return spent + (c.get("cost") or 0) + sum(costs[:left]) <= budget

    for i, c in enumerate(ranked):
        if counts[c["category"]] < floors[c["category"]] and affordable(c):
            chosen.add(i)
            counts[c["category"]] += 1
            spent += c.get("cost") or 0
    for i, c in enumerate(ranked):
        if len(chosen) >= target:
            break
        if (i not in chosen and counts[c["category"]] < ceilings[c["category"]]
                and affordable(c)):
            chosen.add(i)
            counts[c["category"]] += 1
            spent += c.get("cost") or 0
    if len(chosen) < target and budget is not None:
        # The cheapest items sat in full categories: finish without the budget
        # rather than ship a short build.
        for i, c in enumerate(ranked):
            if len(chosen) >= target:
                break
            if i not in chosen and counts[c["category"]] < ceilings[c["category"]]:
                chosen.add(i)
                counts[c["category"]] += 1
    return [c for i, c in enumerate(ranked) if i in chosen]


def classic_picks(ranked: list[dict]) -> list[dict]:
    """The old 16-item bundle from best-first candidates: the top 4 of each
    category, then the best 4 left over as flex, each labelled with its `slot`."""
    ranked = [c for c in ranked if c.get("category") in CATEGORIES]
    picks, used = [], set()
    for cat in CATEGORIES:
        for c in [c for c in ranked if c["category"] == cat][:4]:
            picks.append({**c, "slot": cat})
            used.add(c["item_id"])
    for c in [c for c in ranked if c["item_id"] not in used][:4]:
        picks.append({**c, "slot": "flex"})
    return picks


def label_slots(picks: list[dict]) -> list[dict]:
    """Label a best-first solved build for display, under the classic rules."""
    return classic_picks(picks) if CLASSIC else picks


def chain_conflict(a: int, b: int, ancestors_of: dict) -> bool:
    """True when one item is built from the other, so they share a slot.

    Siblings built from the same component (Burst Fire and Swift Striker, both
    from Rapid Rounds) don't conflict: a player can hold both.
    """
    return a in ancestors_of.get(b, ()) or b in ancestors_of.get(a, ())


def one_per_lineage(ranked: list[dict], lineage_canon: dict,
                    ancestors_of: dict | None = None) -> list[dict]:
    """Keep the first item of each upgrade chain, since a chain shares one slot.

    With `ancestors_of`, an item is dropped only when a better-ranked item is
    its ancestor or descendant. Without it, every item of a connected family
    shares one key, which also drops siblings (Grit's family alone holds seven
    items). The classic build system keeps that old rule, so that flipping back
    shows what the site used to.
    """
    if ancestors_of is not None and not CLASSIC:
        kept: list[dict] = []
        for c in ranked:
            if not any(chain_conflict(c["item_id"], k["item_id"], ancestors_of) for k in kept):
                kept.append(c)
        return kept
    seen: set[int] = set()
    out = []
    for c in ranked:
        canon = lineage_canon.get(c["item_id"], c["item_id"])
        if canon not in seen:
            seen.add(canon)
            out.append(c)
    return out
