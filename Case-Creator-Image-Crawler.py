#!/usr/bin/env python3
"""
Case-Creator-Image-Crawler.py

Downloads product images for a parts-catalog CSV via a Bing image
search, saving up to IMAGES_PER_ROW numbered files per row (e.g.
"M3-Locknut-1.png" ... "M3-Locknut-5.png"). Only images with a
genuinely white, opaque, neutral background are accepted, and are
saved exactly as downloaded — no cropping or background processing.

EXPECTED CSV STRUCTURE (see ReplaceWithYour.csv for a working example):

    #case,<name>,<cols>,<rows>
    #levels,<optional level names>
    #hindex,letter,A,false
    #vindex,number,1,false
    id,label,row,col,rowSpan,colSpan,levels,notes,image
    M3-Locknut,M3 Locknut,1,1,1,1,0,,M3-Locknut.png

    Lines starting with '#' are metadata and are skipped. Of the
    columns, only `label` is required:
      - `image`  blank?  falls back to `id`, then a sanitized `label`.
      - `notes`  optional, comma-separated terms (e.g. model/serial
                 numbers) — see SEARCH_FIELDS in CONFIG below.

SETUP
    pip install requests pillow icrawler tqdm
    (tqdm is optional — gives a live progress bar; runs fine without it)

RUN
    Edit the CONFIG block below to match your setup, then:
        python Case-Creator-Image-Crawler.py
    Any CONFIG value can be overridden for a single run via a CLI flag:
        python Case-Creator-Image-Crawler.py --help

Run this on your own machine with normal internet access, not in a
sandboxed environment — it needs to reach Bing directly.
"""

from pathlib import Path

# =======================================================================
# CONFIG — edit these to match your setup. Every value here can be
# overridden for a single run with a matching CLI flag (see --help).
# =======================================================================

SCRIPT_DIR = Path(__file__).resolve().parent

CSV_PATH = SCRIPT_DIR / "ReplaceWithYour.csv"   # CSV to read
OUTPUT_BASE_DIR = SCRIPT_DIR / "images"         # images saved to OUTPUT_BASE_DIR/<csv name>/

LIMIT = None                          # only process first N rows (None = all)
DRY_RUN = False                       # True = print planned queries only, no downloads
SLEEP_SECONDS = 1.0                   # pause between rows

IMAGES_PER_ROW = 5                    # numbered images to save per item
CANDIDATES_PER_ROW = 15               # images fetched per item before giving up

MIN_SIZE_PX = 200                     # reject images smaller than this (w or h)

REQUIRE_WHITE_BG = True               # only accept images with a white background
WHITE_BG_TOLERANCE = 25               # 0-255; lower = stricter brightness requirement
WHITE_BG_MAX_CHANNEL_DIFF = 12        # 0-255; lower = stricter about color tints (e.g. blue hue)

# What to build search queries from:
#   {"label"}            search ALL rows, using the `label` column
#   {"notes"}             search ONLY rows that have notes; others are skipped
#   {"label", "notes"}   search ALL rows; label + notes combined where notes exist
SEARCH_FIELDS = {"label", "notes"}

# Hand-written queries for specific labels that don't search well as-is,
# e.g. {"Misc Washers": "assorted washers hardware"}. Leave empty if not needed.
MANUAL_QUERY_OVERRIDES = {}

# =======================================================================

import argparse
import csv
import io
import random
import re
import sys
import time
import traceback

import requests
from PIL import Image

try:
    from tqdm import tqdm
    HAVE_TQDM = True
except ImportError:
    HAVE_TQDM = False

SCREW_PATTERN = re.compile(r"^M\d+\s+\d+\s*mm\b", re.IGNORECASE)  # e.g. "M4 10mm"
VALID_SEARCH_FIELDS = {"label", "notes"}


# ---------------------------------------------------------------------
# Query construction
# ---------------------------------------------------------------------

def clean_label(label: str) -> str:
    """Strip trailing row-continuation markers like ' >' from labels."""
    return label.replace(" >", "").strip()


def build_query(label: str) -> str:
    label = clean_label(label)
    if label in MANUAL_QUERY_OVERRIDES:
        return MANUAL_QUERY_OVERRIDES[label]
    if SCREW_PATTERN.match(label):
        return f"{label} machine screw"
    return f"{label} hardware component"


def normalize_search_fields(fields) -> set:
    """Validate a SEARCH_FIELDS value (set/list/string), falling back
    to {"label"} if empty or unrecognized."""
    if isinstance(fields, str):
        fields = fields.split(",")
    fields = {str(f).strip().lower() for f in fields if str(f).strip()}
    return (fields & VALID_SEARCH_FIELDS) or {"label"}


def parse_notes(notes: str) -> list:
    """'this, is, a, note' -> ['this', 'is', 'a', 'note']"""
    if not notes:
        return []
    return [term.strip() for term in notes.split(",") if term.strip()]


def has_notes(row: dict) -> bool:
    return bool(parse_notes(row.get("notes", "")))


def row_is_searchable(row: dict, fields: set) -> bool:
    """A row needs a label; under {"notes"}-only mode it also needs notes."""
    if not row.get("label", "").strip():
        return False
    if fields == {"notes"}:
        return has_notes(row)
    return True


def assemble_query(row: dict, fields: set) -> str:
    """Combine label/notes into one query per SEARCH_FIELDS. Returns ""
    only if fields == {"notes"} and the row has no notes (callers should
    have already filtered such rows via row_is_searchable)."""
    label = row.get("label", "").strip()
    notes_terms = parse_notes(row.get("notes", "")) if "notes" in fields else []

    parts = []
    if "label" in fields:
        parts.append(build_query(label))
    if notes_terms:
        parts.append(" ".join(notes_terms))

    return " ".join(parts).strip()


def build_term_query(label: str, term: str, fields: set) -> str:
    """Query for a single note-term target: label context + the term
    if 'label' is in SEARCH_FIELDS, otherwise just the term."""
    if "label" in fields:
        return f"{build_query(label)} {term}".strip()
    return term


def get_row_targets(row: dict, fields: set) -> list:
    """
    Returns a list of (image_name, query) pairs for a row.

    If "notes" is in SEARCH_FIELDS and the row has MULTIPLE comma-
    separated note terms, each term becomes its own target — its own
    filename and its own search query — rather than one blended query.
    Otherwise the row produces a single target as usual.
    """
    label = row.get("label", "").strip()

    if "notes" in fields and has_notes(row):
        terms = parse_notes(row.get("notes", ""))
        return [
            (f"{sanitize_filename(term)}.png", build_term_query(label, term, fields))
            for term in terms
        ]

    return [(derive_image_name(row), assemble_query(row, fields))]


def sanitize_filename(text: str) -> str:
    """Spaces -> '-'; strip anything else that isn't filesystem-safe."""
    text = re.sub(r"\s+", "-", text.strip())
    text = re.sub(r"[^\w\-]+", "-", text)
    return re.sub(r"-{2,}", "-", text).strip("-")


def derive_image_name(row: dict) -> str:
    """image column, else id (usually already sanitized), else a
    sanitized label. Always returns a '.png' filename."""
    image = row.get("image", "").strip()
    if image:
        return image
    base = row.get("id", "").strip() or sanitize_filename(clean_label(row.get("label", "")))
    return f"{base}.png"


def numbered_path(out_dir: Path, image_name: str, index: int) -> Path:
    """'M3-Locknut.png', 3 -> out_dir/'M3-Locknut-3.png'"""
    p = Path(image_name)
    return out_dir / f"{p.stem}-{index}{p.suffix}"


def log(msg: str):
    """Print without corrupting an active tqdm progress bar."""
    if HAVE_TQDM:
        tqdm.write(msg)
    else:
        print(msg)


# ---------------------------------------------------------------------
# Image search
# ---------------------------------------------------------------------

def search_icrawler(query: str, n: int) -> list:
    """Bing image search via icrawler. Biases toward medium+ size,
    Bing's own "white" color tag, and "photo" type — excluding Bing's
    "transparent"/"clipart" categories, which are cutout/icon PNGs
    often mistagged as white despite having no real background. This
    is a rough heuristic on Bing's end, paired with a local check in
    fill_slots() as a second line of defense."""
    from icrawler.builtin import BingImageCrawler

    tmp_dir = Path("./_icrawler_tmp") / re.sub(r"[^a-zA-Z0-9]+", "_", query)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    crawler = BingImageCrawler(storage={"root_dir": str(tmp_dir)}, log_level=50)
    crawler.crawl(
        keyword=query,
        max_num=n,
        file_idx_offset=0,
        filters={"size": "medium", "color": "white", "type": "photo"},
    )
    return sorted(tmp_dir.glob("*"))


# ---------------------------------------------------------------------
# Download + validation
# ---------------------------------------------------------------------

def fetch_bytes(url: str) -> bytes:
    headers = {"User-Agent": "Mozilla/5.0 (compatible; ImageFetcher/1.0)"}
    resp = requests.get(url, headers=headers, timeout=15)
    resp.raise_for_status()
    return resp.content


def load_image(source) -> Image.Image:
    """source can be a URL (str) or a local Path."""
    if isinstance(source, str) and source.startswith("http"):
        return Image.open(io.BytesIO(fetch_bytes(source))).convert("RGBA")
    return Image.open(source).convert("RGBA")


def prepare_for_save(img: Image.Image) -> Image.Image:
    """By this point has_white_background() already verified the
    image — just flatten to RGB and save as-is."""
    return img.convert("RGB")


def has_white_background(img: Image.Image, tolerance: int = 25, alpha_threshold: int = 250,
                          max_channel_diff: int = 12) -> bool:
    """
    Samples a patch at each of the 4 corners; a corner counts as
    "white" only if it's bright enough, fully opaque, AND color-
    neutral (not tinted). At least 3 of 4 corners must qualify.

    - Opacity matters: many transparent cutout PNGs have white RGB
      data underneath a fully transparent background (a common export
      artifact) that an RGB-only check would wrongly accept.
    - Neutrality matters: a corner like (235, 235, 250) is bright
      enough on every channel but reads as a "slight blue hue" to the
      eye — max_channel_diff catches that even when brightness alone
      would pass it.

    tolerance: how far below 255 a channel can be and still read as white.
    alpha_threshold: minimum average alpha (0-255) to count as opaque.
    max_channel_diff: max gap between the brightest/dimmest of R/G/B;
    lower = stricter about color casts.
    """
    rgba = img.convert("RGBA")
    w, h = rgba.size
    patch = max(1, min(w, h) // 20)

    corners = [
        rgba.crop((0, 0, patch, patch)),
        rgba.crop((w - patch, 0, w, patch)),
        rgba.crop((0, h - patch, patch, h)),
        rgba.crop((w - patch, h - patch, w, h)),
    ]

    white_corners = 0
    for corner in corners:
        pixels = list(corner.getdata())
        if not pixels:
            continue
        r, g, b, a = (sum(channel) / len(pixels) for channel in zip(*pixels))
        is_opaque = a >= alpha_threshold
        is_bright = all(v >= 255 - tolerance for v in (r, g, b))
        is_neutral = (max(r, g, b) - min(r, g, b)) <= max_channel_diff
        if is_opaque and is_bright and is_neutral:
            white_corners += 1

    return white_corners >= 3


def fill_slots(candidates, slot_paths, min_size: int = 200, randomize: bool = False,
               require_white_bg: bool = True, white_tolerance: int = 25, white_max_diff: int = 12):
    """
    Processes candidates in order, saving each qualifying one into the
    next empty slot until slots or candidates run out.

    Returns (saved_count, saw_too_small, saw_failure, saw_not_white).

    Candidates are tried in Bing's own ranked order by default, so a
    normal run is deterministic. Pass randomize=True to shuffle instead
    (used by --reroll, so re-rolling doesn't just refetch the same image).
    """
    candidates = list(candidates)
    if randomize:
        random.shuffle(candidates)

    saved_count = 0
    saw_too_small = False
    saw_failure = False
    saw_not_white = False
    slot_idx = 0

    for cand in candidates:
        if slot_idx >= len(slot_paths):
            break
        try:
            img = load_image(cand)
            if img.width < min_size or img.height < min_size:
                saw_too_small = True
                continue
            if require_white_bg and not has_white_background(
                img, tolerance=white_tolerance, max_channel_diff=white_max_diff
            ):
                saw_not_white = True
                continue
            prepare_for_save(img).save(slot_paths[slot_idx])
            slot_idx += 1
            saved_count += 1
        except Exception:
            saw_failure = True
            continue

    return saved_count, saw_too_small, saw_failure, saw_not_white


# ---------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("csv_path", nargs="?", default=None,
                     help=f"Path to the parts-catalog CSV (default: {CSV_PATH})")
    ap.add_argument("--outdir", default=None,
                     help=f"Base output dir; images go in <outdir>/<csv name>/ "
                          f"(default: {OUTPUT_BASE_DIR})")
    ap.add_argument("--limit", type=int, default=None, help="Only process first N rows")
    ap.add_argument("--dry-run", action="store_true", default=None, help="Print queries only, no downloads")
    ap.add_argument("--sleep", type=float, default=None, help="Seconds to sleep between rows")
    ap.add_argument("--images-per-row", type=int, default=None,
                     help="How many numbered images to save per label")
    ap.add_argument("--candidates", type=int, default=None, help="Images to fetch per row before giving up")
    ap.add_argument("--min-size", type=int, default=None, help="Minimum width/height in pixels")
    ap.add_argument("--no-white-bg", action="store_true", default=None,
                     help="Disable the white-background requirement")
    ap.add_argument("--white-tolerance", type=int, default=None,
                     help="How far below 255 a channel can be and still count as white (0-255)")
    ap.add_argument("--white-max-diff", type=int, default=None,
                     help="Max gap between brightest/dimmest of R,G,B (0-255); "
                          "lower = stricter about color tints like a blue hue")
    ap.add_argument("--search-fields", default=None,
                     help="Comma-separated: 'label', 'notes', or 'label,notes'")
    ap.add_argument("--reroll", metavar="LABEL", default=None,
                     help="Delete existing image(s) for this exact label and fetch fresh, "
                          "randomly-picked replacement(s), leaving other rows untouched")
    ap.add_argument("--reroll-index", type=int, default=None,
                     help="With --reroll, only replace this one numbered image (e.g. 2 for "
                          "'-2.png'). Omit to reroll all numbered images for that label.")
    ap.add_argument("--reroll-term", default=None,
                     help="With --reroll on a row whose notes split into multiple targets, "
                          "only reroll the target matching this note term")
    args = ap.parse_args()

    # CLI values override CONFIG defaults where provided.
    csv_path = Path(args.csv_path) if args.csv_path else CSV_PATH
    out_base = Path(args.outdir) if args.outdir else Path(OUTPUT_BASE_DIR)
    limit = args.limit if args.limit is not None else LIMIT
    dry_run = args.dry_run if args.dry_run is not None else DRY_RUN
    sleep_seconds = args.sleep if args.sleep is not None else SLEEP_SECONDS
    images_per_row = args.images_per_row if args.images_per_row is not None else IMAGES_PER_ROW
    candidates_per_row = args.candidates if args.candidates is not None else CANDIDATES_PER_ROW
    min_size = args.min_size if args.min_size is not None else MIN_SIZE_PX
    require_white_bg = (not args.no_white_bg) if args.no_white_bg is not None else REQUIRE_WHITE_BG
    white_tolerance = args.white_tolerance if args.white_tolerance is not None else WHITE_BG_TOLERANCE
    white_max_diff = args.white_max_diff if args.white_max_diff is not None else WHITE_BG_MAX_CHANNEL_DIFF
    search_fields = normalize_search_fields(args.search_fields or SEARCH_FIELDS)

    if not csv_path.exists():
        print(f"ERROR: CSV file not found: {csv_path}")
        print("Edit CSV_PATH in the CONFIG block at the top of this script, "
              "or pass a path as the first argument.")
        return

    out_dir = out_base / csv_path.stem
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"Saving images to: {out_dir}")
    print(f"Searching using: {'+'.join(sorted(search_fields))}")
    if not HAVE_TQDM:
        print("(tip: `pip install tqdm` for a progress bar — running without one for now)")

    with open(csv_path, newline="", encoding="utf-8") as f:
        lines = [line for line in f if not line.startswith("#")]
    rows = list(csv.DictReader(lines))

    # -------------------------------------------------------------
    # --reroll: handle one label and exit
    # -------------------------------------------------------------
    if args.reroll:
        target = clean_label(args.reroll)
        match = next((r for r in rows if clean_label(r.get("label", "")) == target), None)
        if not match:
            print(f"ERROR: no row with label {args.reroll!r} found in {csv_path.name}")
            return

        if not row_is_searchable(match, search_fields):
            print(f"ERROR: {args.reroll!r} has no notes, and SEARCH_FIELDS is {{'notes'}} only "
                  f"— nothing to search on. Use --search-fields label (or label,notes), "
                  f"or add notes to the CSV.")
            return

        label = match["label"].strip()
        row_targets = get_row_targets(match, search_fields)

        if args.reroll_term:
            wanted = sanitize_filename(args.reroll_term).lower()
            filtered = [t for t in row_targets if Path(t[0]).stem.lower() == wanted]
            if not filtered:
                available = [Path(t[0]).stem for t in row_targets]
                print(f"ERROR: no note term matching {args.reroll_term!r} found for {label!r}. "
                      f"Available terms: {available}")
                return
            row_targets = filtered

        index_targets = [args.reroll_index] if args.reroll_index is not None else list(range(1, images_per_row + 1))

        for image_name, query in row_targets:
            base_name = Path(image_name).stem
            slot_paths = [numbered_path(out_dir, image_name, i) for i in index_targets]
            display_label = f"{label} [{base_name}]" if len(row_targets) > 1 else label

            print(f"Rerolling {display_label!r} slots {index_targets} -> query: {query!r}")
            for p in slot_paths:
                if p.exists():
                    p.unlink()
                    print(f"    removed {p.name}")

            candidates = search_icrawler(query, n=max(candidates_per_row, len(slot_paths) * 3))
            if not candidates:
                print("    no results found")
                continue

            saved, too_small, failure, not_white = fill_slots(
                candidates, slot_paths, min_size=min_size, randomize=True,
                require_white_bg=require_white_bg, white_tolerance=white_tolerance,
                white_max_diff=white_max_diff,
            )
            print(f"    saved {saved}/{len(slot_paths)} image(s)")
            if saved < len(slot_paths):
                if too_small:
                    print(f"    some candidates were under {min_size}x{min_size}px")
                if not_white:
                    print("    some candidates didn't have a white background")
                if failure:
                    print("    some candidates failed to load/process")
        return

    # -------------------------------------------------------------
    # Normal bulk run
    # -------------------------------------------------------------
    if limit:
        rows = rows[:limit]

    all_labeled_rows = [r for r in rows if r.get("label", "").strip()]
    valid_rows = [r for r in all_labeled_rows if row_is_searchable(r, search_fields)]
    skipped_no_notes = len(all_labeled_rows) - len(valid_rows)
    if skipped_no_notes:
        print(f"Skipping {skipped_no_notes} row(s) with no notes "
              f"(SEARCH_FIELDS={{'notes'}} only searches rows that have notes)")

    results = []
    bar = tqdm(valid_rows, desc="Fetching", unit="row", file=sys.stdout) if HAVE_TQDM else valid_rows

    for i, row in enumerate(bar, 1):
        row_label = row["label"].strip()
        targets = get_row_targets(row, search_fields)
        multi = len(targets) > 1

        if HAVE_TQDM:
            bar.set_postfix_str(row_label[:30])

        for image_name, query in targets:
            slot_paths = [numbered_path(out_dir, image_name, n) for n in range(1, images_per_row + 1)]
            base_name = Path(image_name).stem
            display_label = f"{row_label} [{base_name}]" if multi else row_label

            if dry_run:
                log(f"[{i}/{len(valid_rows)}] {display_label!r} -> query: {query!r} "
                    f"-> {base_name}-1..{images_per_row}")
                continue

            if not HAVE_TQDM:
                print(f"[{i}/{len(valid_rows)}] {display_label!r} -> query: {query!r} "
                      f"-> {base_name}-1..{images_per_row}")

            missing_slots = [p for p in slot_paths if not p.exists()]
            if not missing_slots:
                results.append((display_label, "skipped-exists"))
                continue

            try:
                candidates = search_icrawler(query, n=candidates_per_row)
                if not candidates:
                    log(f"  {display_label!r}: no results found")
                    results.append((display_label, "no-results"))
                    continue

                saved, too_small, failure, not_white = fill_slots(
                    candidates, missing_slots, min_size=min_size,
                    require_white_bg=require_white_bg, white_tolerance=white_tolerance,
                    white_max_diff=white_max_diff,
                )
                got_all = saved >= len(missing_slots)

                if got_all:
                    status = "ok"
                elif saved > 0:
                    status = "partial"
                elif too_small:
                    status = "too-small"
                elif not_white:
                    status = "not-white-bg"
                else:
                    status = "failed-processing"
                results.append((display_label, status))

                if not got_all:
                    detail = []
                    if too_small:
                        detail.append(f"some under {min_size}x{min_size}px")
                    if not_white:
                        detail.append("some lacked a white background")
                    if failure:
                        detail.append("some failed to load/process")
                    log(f"  {display_label!r}: saved {saved}/{len(missing_slots)} — "
                        f"{', '.join(detail) or 'incomplete'}")

            except Exception as e:
                log(f"  {display_label!r}: ERROR — {e}")
                traceback.print_exc(limit=1)
                results.append((display_label, f"error: {e}"))

            time.sleep(sleep_seconds)

    if HAVE_TQDM:
        bar.close()

    print("\n--- Summary ---")
    failed = [r for r in results if r[1] not in ("ok", "skipped-exists")]
    print(f"Total rows processed: {len(results)}")
    print(f"Fully complete:       {len(results) - len(failed)}")
    print(f"Needs manual review:  {len(failed)}")
    if failed:
        print("\nRows needing manual attention:")
        for label, status in failed:
            print(f"  - {label}: {status}")


if __name__ == "__main__":
    main()
