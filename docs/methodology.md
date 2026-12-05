# Methodology & Glossary

This is a one-page explanation of every metric, badge, and term you'll see on the page. The project derives builds from public match data; nothing is hand-curated, every number is computed from the same inputs everyone has access to.

## Data sources

- **`api.deadlock-api.com`** — community-run public Deadlock API. The pipeline pulls per-hero analytics (item win rates, ability orders, top community builds, pairwise item synergies, matchup-specific item win rates) from this single source.
- **`api.deadlock-api.com/v1/assets/heroes` and `/v1/assets/items`** — asset metadata (names, tiers, costs, images, upgrade-component graph, cost-bonus tables).
- **No human curation.** Every recommendation is a function of the API responses + the algorithms below.

The pipeline is patch-aware: each patch's data lives under `cache/<patch_id>/` and `heroes/<patch_id>/`. The page lets you toggle between patches.

## MMR slices

Four skill cohorts, each a button on the page's MMR toggle:

- **All MMR** — no rank filter. Lots of data, but mixes Initiate-tier players with top-ranked players. Win-rate signals are biased by skill confounds.
- **Phantom+** (default) — `min_average_badge=91`, Phantom 1 and above. About 2% of matches and 4% of players in Nov 2026 (not the "top 15–20%" this page used to say). Sharper signal at the cost of a much smaller sample. Most metrics on the page (signature stars, recommended build, archetype optimization) use this slice.
- **Ascendant+** (`min_average_badge=101`) and **Eternus+** (`111`) — thinner still, with lower sample floors (below).

## Wilson lower bound (the "Wilson LB" tag in the data)

For every item, we have `wins` and `matches`. Naive win rate is `wins / matches`, but small samples make this misleading — a 60% win rate over 5 matches is noise.

Wilson's score interval at 95% confidence gives a **lower bound** on the true win rate that accounts for sample size. The item's score in the optimizer is this lower bound minus the win rate *expected for an item bought at the same point of the game* (next section). Under the classic 16-item build system the score is the lower bound minus the hero's baseline win rate, as it always was.

```
Wilson_LB(wins, matches) = ((p + z²/2n) - z√(p(1-p)/n + z²/4n²)) / (1 + z²/n)
where p = wins/matches, n = matches, z = 1.96 (95% CI)
```

Items with thousands of matches sit very close to their naive win rate; items with hundreds of matches get penalized more aggressively.

## Survivorship: scoring items against items bought at the same time

An item's win rate counts the matches in which it was bought. Late, expensive items are only bought in matches that last, and by players who are ahead, so their raw win rates are high whatever the items do. On patch 11-04, hero item win rates rise a median 1.4pp (All MMR) to 2.2pp (Phantom+) per 10 minutes of average buy time. Before spec 1.4, scoring against the hero baseline turned that into builds of almost nothing but T4 items: a median 10.8 T4s and 75,200 souls per All-MMR build, more than a full inventory costs.

Since spec 1.4 (12-item builds only):

- **Buy-time reference.** For each hero and slice, a straight line is fitted to item win rate against average buy time, over all the hero's upgrades, weighted by matches (`bias_correction.buy_time_trend`). An item's score is `Wilson_LB − line(avg_buy_time)`. A minute-30 item is compared with what minute-30 items win, not with the whole hero. Phase buckets (early / mid / late) were too coarse, because "late" runs from minute 25 to the end.
- **Soul budget.** A build may cost no more than 12 × the mean cost of the upgrades this hero's players still hold at match end, in that slice (`inventory.soul_budget_from_item_stats`; per hero, about 37–45k souls). The greedy picks skip an item unless the build can still be finished inside both the bands and the budget with the cheapest items left (`inventory.min_build_cost`: each unmet category floor at its cheapest, then the cheapest items with room); the ILP gets it as a total-cost constraint. A budget below the cheapest build the bands allow is raised to that cost, in both methods, so a build always comes out full and inside its bands. Each slice's budget is in the hero JSON as `items.<slice>.soul_budget`.
- **Tags** (CORE PROVEN, TRAP POPULAR, ...) use the same time-adjusted lift, `adj_delta_pp`, instead of the raw `wr_delta_pp`. Under raw lift, 609 T4 items were "core proven" against 21 T1s, and "trap popular" fell almost only on T1–T2.

On patch 11-04 (All MMR, local cache) this takes the median build from 75,200 to 40,000 souls and from 10.8 to 5.1 T4 items. The line is a correction, not a cure: an item whose real value rises with game time is under-credited, and the line can't separate "bought late because it's good late" from "bought late because the game was already won". This is a judgement call, made because the uncorrected rule recommended builds the hero's players can't afford.
## Sample-size floors

Every analysis stage requires a minimum match count for an item to be considered:

- Item candidates: **500** matches (All MMR), **300** (Phantom+), **100** (Ascendant+), **30** (Eternus+)
- Pair-synergy data: 500 / 200 / 100 / 30
- Community builds: 200 / 100 / 50 / 15 matches; ability orders: the same
- Per-cluster optimization: items must appear in **≥30%** of cluster builds, relaxing step-wise to 20%, 15% and 10% if needed for build feasibility
- Matchup counter data: ≥25 matches in the matchup-specific slice and ≥50 in the baseline, then a confidence weight (below)

## Three build methods

The recommended build is produced by one of three methods, each surfacing different signals:

1. **Wilson Greedy** — Rank items by score (above), take the best 12 that fit the hero's category bands and soul budget. Simple, defensible.

2. **Synergy-aware ILP** *(the default "Recommended" build)* — Integer program that maximizes the sum of item scores PLUS a pairwise-synergy term from `/v1/analytics/item-permutation-stats`, subject to 12 items, each category inside the hero's band, and the soul budget. The pair term is the **interaction**: `WR(a and b) − WR(a) − WR(b) + baseline`, i.e. how much better the pair does than its two items' separate lifts add up to, shrunk to zero unless it clears 1.96 standard errors. Until spec 1.4 it was `WR(a and b) − mean(WR(a), WR(b))`, which credited every pair with the extra wealth of owning two items. That bonus grew with the pair's cost (+0.16pp for two T1s, +1.77pp for two T4s, Phantom+), 80% of pairs were positive, and in a typical top-12 the synergy sum was as large as the item scores. On patch 11-04 no Phantom+ pair clears the new threshold, so the Phantom+ recommended build is in practice the best-scoring 12 under the bands and budget. The All-MMR pairs that do clear it are mostly two expensive items that win less together than apart. If CBC stops at its 4-second limit with a build it hasn't proved optimal, the solve is retried at 60 s, and an unproven build is kept with a warning in the log.

3. **Build Replication** — Aggregate items across the cached community builds, weighted by each build's matches. A listed item counts toward the candidate of its upgrade chain. Until spec 1.4 builds were weighted by `matches × max(0, win_rate − baseline + 0.02)`, which selected on the outcome a second time and so stopped replication from being an independent check on the scores. Surfaces utility/defense items the win-rate-driven methods miss (Counter Spell, Dispel Magic, Metal Skin etc.).

The page shows the synergy-ILP build by default. The full per-hero JSON in `heroes/<patch_id>/` carries all three for inspection.

## Inventory slots and category bands

A hero holds at most **12 items**, and any slot takes any category. That has been the rule since the [May 8, 2025 update](https://deadlock.wiki/Update:May_8,_2025), which replaced 16 category-specific slots. Since the [November 21, 2025 update](https://forums.playdeadlock.com/threads/11-21-2025-update.90383/), that's 9 slots from the start plus 1 for each enemy Walker destroyed. Match data agrees: over 3,500 players per sampled window, nobody ended on more than 16 before the change and more than 12 after, and on recent patches peak held items step through 9, 10, 11 and 12 as Walkers fall. A build on the page is the 12 items to end on.

The game has no per-category limit, but real inventories have strong shapes. Of 3,651 full inventories from long matches in Sep–Nov 2026, 2.7% were 4/4/4, and mean weapon count ran from 0.1 (Kelvin) to 7.0 (Venator). Win rate alone doesn't capture that: left unconstrained, the optimizer leaves some heroes with no vitality at all. So each build stays inside a per-hero **category band**:

- `band = ceil(mean − 1.5) .. floor(mean + 1.5)`, the whole counts within 1.5 of `mean`, the hero's mean holding in that category scaled to 12 items. A mean of 4.1 allows 3–5. (Before spec 1.4 the band rounded outward, allowing 2–6.)
- `mean` comes from `/v1/analytics/item-stats` over matches of at least 35 minutes, counting `matches − sold` for each item: how often it was still held at match end. An item absorbed into an upgrade counts as sold.
- Bands are per hero, not per rank slice. A hero with fewer than about 30 full inventories of data gets a wide default band.
- Thin slices can have too few candidates in a category. Floors then drop to what exists and ceilings widen, so a build only comes up short when there are fewer than 12 candidates overall.

This is a judgement call. Bands keep builds recognisable at a small cost in summed score, and they limit how far a build can correct the community if the community is wrong about a category. The rules live in [scripts/inventory.py](../scripts/inventory.py), and each hero's bands are in its JSON as `category_bands`.

Early 2026 match data needs care if you recount this: from about January 27 to April 5, 2026, roughly 8% of players have duplicate open rows for an item they already hold, which looks like 13–15 held items.

## Item tags (CORE / FLEX / SIT. / STAT)

Each pick on the page is colored by how often it appears across the community's top builds for this hero:

- **CORE** — used in >70% of top community builds for this hero
- **FLEX** — 30–70%; situational pick
- **SIT.** (situational) — used in <30% but appears in builds; counter / utility role
- **STAT** — purely stat-derived: the optimizer found this win rate, no community build uses it (proceed with skepticism — it could be a hidden gem or sample noise)

## Signature items (⭐ stars)

The hero affinity score: `affinity = this_hero_pick_rate ÷ cross_hero_avg_pick_rate`. Items with affinity ≥ 2× AND pick rate ≥ 30% get tagged signature.

In plain language: "this hero uses this item at least twice as often as the average hero". Star-tagged items are the hero's *distinct fingerprint* — picks that wouldn't show up on a generic hero.

## Investment-spike progression

Deadlock has cumulative gold-spent thresholds per category (weapon / vitality / spirit). At each threshold, your damage / health / spirit-power gets a percentage bonus. The bonuses are mostly small until **4,800 souls** in a category — there the bonus more than doubles. The page calls this the *major spike*.

The thresholds are universal across heroes, with the major spike at **4,800**. Both the thresholds and the bonus values change between patches, so the page reads them from the game's `cost_bonuses` asset data for the patch on screen.

The phase-summary line at the bottom of each Early/Mid/Late column shows running totals plus a ⚡ flag when the major spike has been crossed.

## Lineage chains (pre-buy progression)

Some items in Deadlock have an upgrade-component relationship — buying the higher tier *consumes* the lower-tier component. They share an inventory slot. Examples:

```
Extra Spirit (T1, $800) → Improved Spirit (T2, $1,600) → Boundless Spirit (T4, $6,400)
Compress Cooldown (T2) → Superior Cooldown (T3) → Transcendent Cooldown (T4)
Sprint Boots (T1) → Enduring Speed (T2) → Juggernaut (T4)
```

The optimizer uses **lineage dedup**: an item is dropped when a better-scored candidate is built from it or into it. This used to be a big problem: previous builds showed both Extra Spirit and Boundless Spirit in two separate slots, double-counting cost and slot economy. After dedup, each slot represents a distinct lineage.

Siblings built from the same component are not one lineage: Burst Fire and Swift Striker are both built from Rapid Rounds, and a player can hold both. Until spec 1.4 the dedup merged every item connected through a shared component into one family, so Grit's family held seven items (Weapon Shielding, Spirit Shielding, Guardian Ward, Reactive Barrier and their upgrades) and only one of them could ever be recommended. In the community-build methods (build replication and the joint archetypes), a build that lists an item with no candidate of its own credits the candidates in its chain instead; a component that feeds several candidates (Rapid Rounds, when Burst Fire and Swift Striker are both candidates) splits that build's weight between them. The classic 16-item system keeps the old rule.

The page renders chain ancestors as their own *stage rows* in the phase column matching their actual buy time, with a "↑ upgrades into X in late game" footer. So you see when to buy Extra Spirit (~10 min) AND when it becomes Boundless Spirit (~30 min).

## No sell rows

The page used to show a "sell" event for items with an early `avg_sell_time_s`. That average includes items absorbed into an upgrade, so most builds were told to sell around half their items, ending well short of a full inventory. A build is now the end state, and each chain's cheaper components still appear as stage rows. The Classic 16 flip at the top of the page shows the old system as it was, sell rows included.

## Cooldown + imbue badges

- **⚡ CD <seconds>** — on active items; the press-to-use cooldown.
- **🔮 Imbue: <type>** — on items that imbue an ability:
  - *stats* — passive imbues stat modifiers (Compress Cooldown, Mystic Expansion, Duration Extender)
  - *any active* — imbues onto any active ability incl. ultimate (Mystic Reverb, Surge of Power, Quicksilver Reload, Mercurial Magnum, Ballistic Enchantment)
  - *non-ult active* — imbues onto a non-ultimate active ability only (Echo Shard, Omnicharge Signet)

## Archetype clustering

For each hero, the cached community top builds are clustered by Jaccard distance on item sets (1 − |A ∩ B| / |A ∪ B|). Average-linkage agglomerative clustering merges the closest pairs until we hit a target k (k = 1 / 2 / 3 depending on build count).

Each cluster gets:
- **Label** — derived from the most-distinguishing item (high in this cluster, low in others)
- **Distinguishing items** — top 4 items by `(in_cluster_rate − outside_rate)`
- **Sample build names** — the top 2-3 highest-WR community builds in the cluster
- **Composite build** — 12-item build either:
  - **synergy_ilp** (the good kind) — re-runs the synergy ILP scoped to items appearing in ≥30% of cluster builds. Stat-optimized for that archetype.
  - **frequency** (fallback) — tiny clusters where the optimizer can't find 12 viable picks; aggregated by community pick rate.

The build_method label appears in the "Viewing X build" banner so you know which kind you're looking at.

Most heroes have a single dominant archetype. About 7 heroes (Seven, Bebop, Dynamo, Ivy, Pocket, Mirage, Pocket-second) have meaningful 2-cluster splits where each archetype produces a genuinely different optimized build.

## Counter-pick (matchup) panel

For every (hero, enemy_hero) pair, we pull `/v1/analytics/item-stats?hero_id=X&enemy_hero_ids=Y` and compute per-item delta:

```
matchup_pp = pooled WR vs enemy − pooled WR overall
delta_pp   = (item WR vs enemy − pooled WR vs enemy) − (item WR overall − pooled WR overall)
```

Both pools are taken over the upgrades present in both files, each weighted by its own matches. `matchup_pp` (in the page data as `matchups[hero][enemy].delta_pp`) is how the matchup itself goes. `delta_pp` is how much better or worse the item does against this enemy than it usually does, *net of* the matchup. Positive = buy it into this enemy; negative = it underperforms here.

Until spec 1.4 `delta_pp` was `item WR vs enemy − item WR overall`, which carried the whole matchup into every item: on patch 11-04, 637 of 1,184 pairs had every kept item with the same sign (1 of 1,184 now; both counts are of pairs with at least six kept items, and 4 pairs qualify now when lists of two or more are counted), and a pair's mean item delta correlated 0.97 with the matchup effect. Centring each file on its own pool also cancels a difference in overall WR between the time windows the counter file and the baseline were fetched over, though not a change in which items were bought.

The panel:
- **Easiest / Hardest matchups** — enemies ranked by `matchup_pp`.
- **Enemy multi-select** — click up to 6 enemy hero portraits.
- **Buy / Avoid columns** — the panel aggregates per-enemy item deltas across the selected enemies and ranks the top 7 positive (buy these) and top 7 negative (avoid) items.

Filters: ≥25 matches in the matchup slice and ≥50 in the baseline, then `score = delta_pp × min(1, n_vs/300) × min(1, n_base/500)`, dropping |score| < 0.05. Top 12 by |score| stored per pair.

## Per-patch item overrides

The asset CDN can lag a Deadlock patch by hours-to-days. When a patch ships, items like Shadow Weave can show their pre-patch tier/cost/cooldown values in our cache.

`ITEM_OVERRIDES_BY_PATCH` in `scripts/build_page_data.py` is a small per-patch dict that hand-codes corrections from the patch notes. Applied at compact-hero time so patch_125825 shows old values and patch_129989 shows new ones.

Once the asset CDN refreshes, the override entries should be deleted and the cache refetched — at that point the items.json will carry the correct values natively.

## Ability priority

Per hero, we have `/v1/analytics/ability-order-stats` records: each one is an ordered sequence of ability point spends with `wins`, `losses`, `matches`. From these we compute:

- **Winner-weighted AP investment** — for each ability, the average AP spent on it weighted by `wins` only. We surface this AND the population-average value, plus the *winner premium* (`winner_avg − population_avg`). Items with positive winner premium are the abilities winners invest in more than the average player.
- **Best opener (first 4 points)** — the first-4-points pattern with the highest Wilson lower bound, with at least twice the slice's ability-order floor in matches (≥400 All MMR / ≥200 Phantom+).
- **Best order (first N points)** — every match's ladder is cut to its first N points, where N is the longest length that 90% of the slice's matches reach (14 on patch 11-04). Ladders sharing those N points are pooled, and the pooling with the highest Wilson lower bound wins, with sample ≥ 200 / ≥ 100. Its `reference_win_rate` is the WR of all ladders that reached N points.

  Before spec 1.4 this was the highest-WR *complete* ladder. A match only reaches 15 or 16 points if it runs long, which the winners' matches do (Phantom+, patch 11-04: 16-point ladders win 69%, 14-point ones 33%), so the "best" ladder was always the longest one and showed WRs of 67–80%.
- **Max-order archetypes** — the match-only archetypes on the page. Every ladder that maxes three abilities is grouped by the order they max in; the five most-played groups are kept, and each one's lift is measured against all such ladders, not the hero baseline. Until spec 1.4 they came from the five best-WR ladders, so every archetype inherited their survivorship (median lift +11pp, 96% positive; now about 0, half positive).

## Page structure

Top to bottom:

1. **Header** — patch toggle, MMR toggle, freshness warning when data is thin.
2. **Hero grid sidebar** — sortable A–Z or by WR. Click to select.
3. **Hero header** — portrait, baseline WR, sample size, build cost, signature-pick count.
4. **Ability priority** — winner-weighted AP, best opener, best full sequence.
5. **Build Archetypes** — clusters with category mix, distinguishing items, "View this build" toggle.
6. **Investment Spike Progression** — three category bars with thresholds and the ⚡ major-spike marker.
7. **Item Build by Phase** — the 12-item recommended build (or active archetype build) split into Early / Mid / Late columns. Stage rows for chain pre-buys.
8. **Matchup Counter Picks** — easiest/hardest rankings + enemy multi-select + aggregated buy/avoid recommendations.

## Pipeline reproducibility

Every script is patch-aware via the `PATCH_ID` env var, idempotent (skips already-cached files), and self-contained.

```bash
PATCH_ID=patch_129989 python3 scripts/batch_fetch.py        # ~1 min for fresh fetch
PATCH_ID=patch_129989 python3 scripts/batch_fetch_builds.py # community build details
PATCH_ID=patch_125825 python3 scripts/batch_fetch_counters.py # matchup data (older patch only — counters need lots of matches)
PATCH_ID=patch_129989 python3 scripts/run_all_heroes.py     # generate per-hero JSONs
python3 scripts/build_page_data.py                           # multi-patch payload
python3 scripts/download_images.py                           # localize image refs
python3 scripts/build_page.py                                # assemble HTML
```

## What this project does NOT do

- Live MMR-stratification within High MMR (Phantom-1 vs Eternus would be a follow-up)
- Hero-level matchup matrix view (data is there, only per-hero rankings render today)
- Solver-quality CD progression (CBC's 4-second timeout, retried at 60 s, can still leave an unproven build)
- Bayesian hierarchical pooling as the default: it exists (`scripts/hierarchical.py`, opt-in with `DEADLOCK_SCORING=hierarchical`), but its reported held-out gain compared its posterior *mean* with Wilson's lower bound. It now scores by its posterior lower bound, and that comparison hasn't been re-run held-out. See validation_harness.md.
- Real-time push of patch updates (refresh is a manual `batch_fetch` re-run for now)
