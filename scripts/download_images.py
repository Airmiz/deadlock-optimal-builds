"""
Collect every image URL referenced in our page output, download to a local
assets/ folder, and rewrite page_data.json to use relative paths.

Two refresh knobs:
  - FORCE_ASSETS=1 env var: re-download every icon even if a local copy
    already exists. Useful when Valve rotates icons silently (same URL,
    new bytes) or when assets/items/ has stale-looking PNGs after a
    patch.
  - Sweep collect_urls covers every place items can appear in the
    payload (recommended phases, items_by_slice, joint archetypes,
    match-only resolved archetypes, legacy item-set archetypes, and
    items_dict). A new item that only shows up under an archetype tab
    still gets its icon pulled.
"""
import hashlib
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import (
    ROOT, CACHE, HERO_OUT, HERO_DATA, BUILD_FILES, ASSETS,
    PATCH_ID, PATCH_TITLE, PATCH_MIN_TS, HMMR_BADGE, SPEC_VERSION, PAGE_DATA,
)


FORCE_ASSETS = os.environ.get("FORCE_ASSETS", "").lower() in ("1", "true", "yes")


def collect_urls(data: dict) -> set[tuple[str, str]]:
    """Walk the data and return (url, kind) tuples — kind = 'heroes'|'items'|'abilities'.
    Handles both the legacy single-patch shape and the multi-patch shape with a
    'patches' dict keyed by patch_id.

    Walks every nested location that can hold an item image: recommended
    phases, items_by_slice, joint_archetypes_by_slice items, match-only
    archetype items (when resolved), legacy item-set archetypes, plus
    the patch-level items_dict (the shared lookup table for hero ability
    items and any item referenced only by counter-pick data).
    """
    urls: set[tuple[str, str]] = set()

    def walk_hero_list(heroes: list) -> None:
        for h in heroes:
            if h.get("image"):
                urls.add((h["image"], "heroes"))
            for ab in h.get("abilities", []):
                if ab.get("image"):
                    urls.add((ab["image"], "abilities"))
            for ph in ("early", "mid", "late"):
                for it in h["recommended"]["items"]["phases"][ph]:
                    if it.get("image"):
                        urls.add((it["image"], "items"))
                    # Recommended-phase items also carry lineage chains —
                    # the page renders chain ancestors as stage rows too.
                    for c in (it.get("lineage_chain") or []):
                        if c.get("image"):
                            urls.add((c["image"], "items"))
            for slc in ("all", "high", "asc", "eter"):
                for it in (h.get("items_by_slice") or {}).get(slc, []):
                    if it.get("image"):
                        urls.add((it["image"], "items"))
                    # Lineage chain ancestors (pre-buy chips like Extra
                    # Spirit, Extended Magazine, Compress Cooldown) —
                    # without walking these, their icons never end up
                    # in assets/items/ and the page falls back to
                    # T1/T2 placeholder badges.
                    for c in (it.get("lineage_chain") or []):
                        if c.get("image"):
                            urls.add((c["image"], "items"))
            # Joint item+ability archetypes (§3.6) — each archetype has
            # its own items list that may reference icons not in the
            # default recommended view.
            for slc, archs in (h.get("joint_archetypes_by_slice") or {}).items():
                for arch in archs:
                    for it in (arch.get("items") or []):
                        if it.get("image"):
                            urls.add((it["image"], "items"))
            # Match-only archetypes — populated by the resolver workflow
            # with item picks from real player accounts.
            for slc, archs in (h.get("match_only_archetypes_by_slice") or {}).items():
                for arch in archs:
                    for it in (arch.get("items") or []):
                        if it.get("image"):
                            urls.add((it["image"], "items"))
            # Legacy item-set archetypes (kept alongside the new joint
            # ones so users can compare composition-based clustering
            # against ability-priority-based clustering).
            for c in ((h.get("archetypes") or {}).get("clusters") or []):
                for it in (c.get("build") or []):
                    if it.get("image"):
                        urls.add((it["image"], "items"))

    def walk_items_dict(items_dict: dict) -> None:
        """Patch-level items_dict has an `image` per (item_id -> info)
        entry. Hero abilities referenced from counter data, signature
        items, and items only present in matchup panels all come from
        this table — so it must be covered too."""
        for info in (items_dict or {}).values():
            img = info.get("image") if isinstance(info, dict) else None
            if img:
                urls.add((img, "items"))

    if "patches" in data:
        for p in data["patches"].values():
            walk_hero_list(p.get("heroes", []))
            walk_items_dict(p.get("items_dict") or {})
    else:
        walk_hero_list(data.get("heroes", []))
        walk_items_dict(data.get("items_dict") or {})
    # Filter out already-local relative paths (e.g. wiki-overlay paths
    # like 'assets/items_wiki/extra_spirit.png' applied by
    # build_page_data._apply_wiki_overrides). Those are already on disk;
    # trying to urllib.request them as URLs would fail and add noise.
    return {(u, k) for (u, k) in urls if u.startswith("http")}


# One URL can be collected under several kinds (an ability icon that also
# appears in an item table). Which folder it lands in used to depend on set
# iteration order, i.e. on PYTHONHASHSEED, so the payload's paths flipped
# between runs and re-stamped "updated" on unchanged data (M8). Lowest wins.
KIND_PRIORITY = {"abilities": 0, "heroes": 1, "items": 2}


def plan_paths(urls: set[tuple[str, str]]) -> dict[str, tuple[str, Path]]:
    """{url: (kind, local path)}, deterministic for a given set of URLs.

    The file keeps the URL's basename unless another URL in the same folder
    has it too (unrelated assets do share basenames upstream); later URLs, in
    sorted order, then get a short hash of the URL appended, so one icon can
    never overwrite another (L6).
    """
    kind_of: dict[str, str] = {}
    for url, kind in sorted(urls):
        if url not in kind_of or KIND_PRIORITY.get(kind, 9) < KIND_PRIORITY.get(kind_of[url], 9):
            kind_of[url] = kind
    planned: dict[str, tuple[str, Path]] = {}
    claimed: set[Path] = set()
    for url in sorted(kind_of):
        kind = kind_of[url]
        name = Path(urllib.parse.urlparse(url).path).name or "asset"
        dest = ASSETS / kind / name
        if dest in claimed:
            digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]
            dest = ASSETS / kind / f"{Path(name).stem}_{digest}{Path(name).suffix}"
        claimed.add(dest)
        planned[url] = (kind, dest)
    return planned


def relative_uri(dest: Path) -> str:
    """Path the page should use to reference a local file (relative to the HTML root)."""
    return dest.relative_to(ROOT).as_posix()


_IMAGE_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")


def is_image(data: bytes) -> bool:
    """Real image bytes, not an HTML error or challenge page served with a 200."""
    if data.startswith(_IMAGE_MAGIC):
        return True
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    head = data[:256].lstrip().lower()
    return head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in data[:1024].lower())


def _is_cached_image(dest: Path) -> bool:
    try:
        with open(dest, "rb") as f:
            return is_image(f.read(1024))
    except OSError:
        return False


def download(url: str, dest: Path) -> tuple[str, str]:
    # FORCE_ASSETS=1 bypasses the local-file shortcut so we re-pull every
    # icon even if it appears cached. Use sparingly — adds ~250 HTTP
    # requests to the run — but necessary when Valve quietly rotates
    # icons in place (the asset URL doesn't change, just the bytes).
    if not FORCE_ASSETS and _is_cached_image(dest):
        return url, "cached"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "deadlock-build-analysis/1.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = r.read()
        if not is_image(data):
            raise ValueError(f"not an image ({len(data)} bytes)")
        tmp = dest.with_name(f".{dest.name}.{threading.get_ident()}.tmp")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(data)
        os.replace(tmp, dest)
        return url, "ok"
    except Exception as e:
        return url, f"error: {e}"


def main() -> None:
    with open(PAGE_DATA, encoding="utf-8") as _fh:
        data = json.load(_fh)
    urls = collect_urls(data)
    print(f"Unique image URLs: {len(urls)}")
    by_kind: dict[str, int] = {}
    for u, k in urls:
        by_kind[k] = by_kind.get(k, 0) + 1
    print(f"  by kind: {by_kind}")

    planned = plan_paths(urls)

    # Download in parallel, one file per URL
    t0 = time.time()
    results = {"cached": 0, "ok": 0, "error": 0}
    with ThreadPoolExecutor(max_workers=10) as pool:
        futs = {pool.submit(download, u, dest): u for u, (_, dest) in planned.items()}
        for i, fut in enumerate(as_completed(futs), 1):
            u, status = fut.result()
            key = "error" if status.startswith("error") else status
            results[key] += 1
            if i % 50 == 0 or i == len(planned):
                print(f"  {i}/{len(planned)}  {results}  {time.time()-t0:.1f}s")
    print(f"\nDownloaded in {time.time()-t0:.1f}s: {results}")

    def rewrite(url: str | None) -> str | None:
        if not url:
            return url
        # Already-relative paths (wiki-overlay overrides from
        # build_page_data._apply_wiki_overrides — e.g.
        # 'assets/items_wiki/extra_spirit.png') are pass-through. They
        # point at on-disk files that scrape_wiki_icons.py wrote, so
        # we must NOT remap them to the assets/<kind>/ namespace.
        if not url.startswith("http"):
            return url
        local = planned[url][1] if url in planned else None
        if local is not None and _is_cached_image(local):
            return relative_uri(local)
        # Fall back to the remote URL if download failed
        return url

    def rewrite_hero_list(heroes: list) -> None:
        for h in heroes:
            h["image"] = rewrite(h.get("image"))
            for ab in h.get("abilities", []):
                ab["image"] = rewrite(ab.get("image"))
            for ph in ("early", "mid", "late"):
                for it in h["recommended"]["items"]["phases"][ph]:
                    it["image"] = rewrite(it.get("image"))
                    for c in (it.get("lineage_chain") or []):
                        c["image"] = rewrite(c.get("image"))
            for slc in ("all", "high", "asc", "eter"):
                for it in (h.get("items_by_slice") or {}).get(slc, []):
                    it["image"] = rewrite(it.get("image"))
                    # Mirror collect_urls: rewrite chain ancestor image
                    # paths so stage rows render the local (potentially
                    # wiki-overlaid) icon instead of hitting the CDN.
                    for c in (it.get("lineage_chain") or []):
                        c["image"] = rewrite(c.get("image"))
            for slc, archs in (h.get("joint_archetypes_by_slice") or {}).items():
                for arch in archs:
                    for it in (arch.get("items") or []):
                        it["image"] = rewrite(it.get("image"))
            for slc, archs in (h.get("match_only_archetypes_by_slice") or {}).items():
                for arch in archs:
                    for it in (arch.get("items") or []):
                        it["image"] = rewrite(it.get("image"))
            for c in ((h.get("archetypes") or {}).get("clusters") or []):
                for it in (c.get("build") or []):
                    it["image"] = rewrite(it.get("image"))

    def rewrite_items_dict(items_dict: dict) -> None:
        for info in (items_dict or {}).values():
            if isinstance(info, dict) and info.get("image"):
                info["image"] = rewrite(info["image"])

    if "patches" in data:
        for p in data["patches"].values():
            rewrite_hero_list(p.get("heroes", []))
            rewrite_items_dict(p.get("items_dict") or {})
    else:
        rewrite_hero_list(data.get("heroes", []))
        rewrite_items_dict(data.get("items_dict") or {})

    # Overwrite the payload so build_page.py picks up the local paths
    out = PAGE_DATA
    with open(out, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"), ensure_ascii=False)
    print(f"\n[saved] {out}  {out.stat().st_size:,} bytes")


if __name__ == "__main__":
    main()
