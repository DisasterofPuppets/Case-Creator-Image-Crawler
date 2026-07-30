# Case Creator Image Crawler

Downloads product images for a parts-catalog CSV (hardware, electronics,
or any category laid out the same way). For each row it searches Bing,
keeps only images with a genuinely white, opaque, neutral background,
and saves up to `IMAGES_PER_ROW` numbered files per row — e.g.
`M3-Locknut-1.png` ... `M3-Locknut-5.png` — into a subfolder named after
the CSV, so different catalogs never mix.

Runs entirely on your own machine (needs normal internet access to
reach Bing — this can't run inside a sandboxed/restricted environment).

## CSV format

```
#case,MyCatalog,9,6
#levels,Top;Bottom
#hindex,letter,A,false
#vindex,number,1,false
id,label,row,col,rowSpan,colSpan,levels,notes,image
M3-Locknut,M3 Locknut,1,1,1,1,0,,M3-Locknut.png
```

Lines starting with `#` are metadata and are skipped. Only `label` is
required:
- **`image`** — blank? falls back to `id`, then a sanitized `label`.
- **`notes`** — optional, comma-separated terms (e.g. model/serial
  numbers) — see [Searching by notes](#searching-by-notes) below.

## Setup

```powershell
python -m pip install requests pillow icrawler tqdm
```
Use `python -m pip` rather than bare `pip` if you have multiple
Pythons installed, so the install lands on the one your editor/terminal
actually runs. `tqdm` is optional — gives a live progress bar; the
script runs fine without it.

## Run

1. Put your CSV next to `Case-Creator-Image-Crawler.py`.
2. Open the script and edit the `CONFIG` block near the top — at minimum, set `CSV_PATH` to your CSV's filename.
3. Run it:
   ```powershell
   python Case-Creator-Image-Crawler.py
   ```
   No arguments needed — everything comes from `CONFIG`. (Or press F5 in VS Code.)

Any `CONFIG` value can be overridden for a single run with a matching
CLI flag — run `python Case-Creator-Image-Crawler.py --help` for the full list.
Useful ones to try first:
```powershell
python Case-Creator-Image-Crawler.py --dry-run          # preview queries, no downloads
python Case-Creator-Image-Crawler.py --limit 5          # only process first 5 rows
```

## Key CONFIG options

| Variable | Default | Purpose |
|---|---|---|
| `CSV_PATH` | `ReplaceWithYour.csv` | Which CSV to read |
| `OUTPUT_BASE_DIR` | `./images` | Images save to `OUTPUT_BASE_DIR/<csv name>/` |
| `IMAGES_PER_ROW` | `5` | Numbered images to save per item |
| `CANDIDATES_PER_ROW` | `15` | Images fetched per item before giving up |
| `MIN_SIZE_PX` | `200` | Minimum width/height accepted |
| `REQUIRE_WHITE_BG` | `True` | Only accept white-background images |
| `WHITE_BG_TOLERANCE` | `25` | Brightness strictness (0–255, lower = stricter) |
| `WHITE_BG_MAX_CHANNEL_DIFF` | `12` | Color-tint strictness (catches e.g. a blue hue) |
| `SEARCH_FIELDS` | `{"label", "notes"}` | What to build search queries from |
| `MANUAL_QUERY_OVERRIDES` | `{}` | Hand-written queries for specific labels that search poorly |

## Searching by notes

`SEARCH_FIELDS` controls what the search query is built from:

```python
SEARCH_FIELDS = {"label"}            # search ALL rows, using label only
SEARCH_FIELDS = {"notes"}            # search ONLY rows that have notes;
                                      # rows without notes are skipped entirely
SEARCH_FIELDS = {"label", "notes"}   # search ALL rows; combine label + notes
                                      # where notes exist, label alone otherwise
```
Or override per run: `python Case-Creator-Image-Crawler.py --search-fields label,notes`

If a row's `notes` contain **more than one** comma-separated term (e.g.
`"PAM8403 Amplifier, KA2284 Indicator"`), each term is searched and
saved separately instead of blended into one query:
```
PAM8403-Amplifier-1.png ... PAM8403-Amplifier-5.png
KA2284-Indicator-1.png  ... KA2284-Indicator-5.png
```

With `{"notes"}`-only mode, rows lacking notes are reported once at
startup and don't count as failures — they simply weren't in scope.

## Re-running, resuming, and rerolling

- Each numbered file is tracked independently — re-running only fills
  in what's missing; existing files are left untouched.
- Results are deterministic for a given query, so clearing the output
  folder and re-running produces the same images. To swap out one you
  don't like instead:
  ```powershell
  python Case-Creator-Image-Crawler.py --reroll "M3 Locknut" --reroll-index 2
  ```
  Deletes only `M3-Locknut-2.png` and refills it with a **random**
  qualifying candidate, leaving the others untouched. Omit
  `--reroll-index` to reroll all of a label's images at once, or add
  `--reroll-term "..."` to target one note-term's images specifically.

## Interpreting results

The end-of-run summary lists any row that didn't fully complete:

| Status | Meaning |
|---|---|
| `partial` | Found some but not all `IMAGES_PER_ROW` qualifying images |
| `too-small` | Every candidate was under `MIN_SIZE_PX` |
| `not-white-bg` | Every candidate failed the white-background check |
| `no-results` | Bing returned nothing for that query |
| `failed-processing` | Every candidate failed to load |

Rows using vague or ambiguous labels are the most likely to need a
manual look — add an entry to `MANUAL_QUERY_OVERRIDES` for any that
consistently search poorly.

## Notes

- Bing image results are third-party content — check licensing before
  using downloaded images beyond personal/reference use, since most are
  copyrighted.
