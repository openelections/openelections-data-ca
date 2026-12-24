# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repository is

Pre-processed, standardized CSV election results for California elections (part of the [OpenElections](https://github.com/openelections) project). Source material (PDFs, XLS, DBF files from county/state election offices) lives in the sibling repository `~/code/openelections-sources-ca`, organized by year and election type. This repository holds the *output*: cleaned CSVs plus the Python parsing code used to produce them from those sources.

## Environment and dependencies

This repo uses **uv** for Python dependency management. Python 3.12+ is required (see `.python-version`).

- `uv sync` — install project dependencies into `.venv`.
- `uv add <package>` — add a new dependency (updates `pyproject.toml` and `uv.lock`).
- `uv run python <script>` — run a Python script using the managed environment.
- `uv run pytest ...` — run tests through the managed environment.

Do not use `pip install` directly. All dependency additions go through `uv add`.

## Commands

Run the unit test suite (compares statewide CSVs against the sum of their per-county CSVs for a fixed set of year/date/election_type combinations defined in `tests/test_data.py`):
```bash
uv run pytest --tb=short --color=yes
```

Run a single parametrized case (year/date/election_type), e.g. 2016 general:
```bash
uv run pytest tests/test_data.py -k "2016 and 1108"
```

Data-quality tests (duplicate entries, file format, missing values, vote breakdown totals) are NOT in this repo — they're run in CI from the external `openelections/openelections-data-tests` repo against this repo's CSVs (see `.github/workflows/data_tests.yml`). There's no local equivalent command; check that workflow if you need to reproduce those checks.

## OCR

Use **PaddleOCR** for all image and OCR work. It is the project's designated OCR library. Do not introduce other OCR libraries such as Tesseract, pytesseract, or EasyOCR unless explicitly approved.

Add PaddleOCR via uv when needed:
```bash
uv add paddleocr
```

Run PaddleOCR through `uv run`:
```bash
uv run python3 -c "from paddleocr import PaddleOCR; ocr = PaddleOCR(use_angle_cls=True, lang='en'); result = ocr.ocr('path/to/image.png')"
```

For PDF-to-text extraction, use the PaddleOCR AI Studio endpoint (PaddleOCR-VL model) with a caching pattern: submit the PDF, poll for results, and store per-page markdown under `.paddleocr_cache/<county>/p*.md`. See `~/code/openelections-data-or/src/parsers/paddleocr_extract.py` for the reference implementation of this workflow. Auth is via `$PADDLEOCR_TOKEN` env var or a `.paddleocr_token` file in the repo root or home directory.

When adding new OCR-based conversion scripts, import from `paddleocr` and keep language/model settings consistent across scripts.

## Data verification

Precinct-level CSVs must have their vote totals verified. There are two acceptable approaches:

1. **Against a statewide file**: group the county-level precinct file by `(candidate, county, district, office)` and sum `votes`; this must equal the same grouping/sum on the statewide consolidated CSV restricted to that county. This is the invariant enforced by `tests/test_data.py`.

2. **Against county summary figures**: when a statewide file is not available, compare the precinct-level vote sums against summary/total rows from the same county's source data (e.g. a "Total" row in the source PDF or a separate county-level results file). See `~/code/openelections-data-or/src/verify_precinct_totals.py` for a reference implementation that compares precinct sums against a county-level CSV.

When writing a new parser, include a verification step that performs one of these checks and report any mismatches with context (which contest, which candidate, expected vs actual totals).

## Repository layout

- **Year directories** (`2002/`, `2004/`, ..., `2020/`, etc.) hold the actual data output, one directory per election year. Inside a year directory:
  - A statewide consolidated CSV per election, e.g. `20201103__ca__general__precinct.csv` or `20140603__ca__primary.csv`.
  - A `counties/` subdirectory (in more recent years) with one CSV per county per election, e.g. `counties/20201103__ca__general__alameda__precinct.csv`. Older years sometimes place per-county precinct files directly in the year directory instead of a `counties/` subfolder — check both when working with a given year.
  - File naming follows the OpenElections convention: `{YYYYMMDD}__ca__{election_type}__[county__]{precinct|county}.csv`, where `election_type` is `primary`, `general`, `special__primary`, or `special__general`.
  - Standard CSV columns: `county, precinct, office, district, candidate, party, votes`, with optional vote-breakdown columns (`early_voting`, `election_day`, `provisional`, `absentee`, `federal`, `mail`) appended when the source distinguishes vote types.
  - `tests/test_data.py` encodes the invariant that these files must satisfy: for each covered election, grouping the county-level files by `(candidate, county, district, office)` and summing `votes` must equal the same grouping/sum on the statewide file, restricted to that county.

- **`src/`** contains the parsing code, which is not a single unified pipeline but a collection of scripts written over time for different source formats and years:
  - `src/parse_general_YYYY.py` / `src/parse_primary_YYYY.py` / `src/parse_special_*_YYYY.py` — per-year, per-election-type entry-point scripts.
  - `src/clarity_parser.py` — parses Clarity Elections XML/ZIP result feeds (used for some states/counties that publish results via the Clarity platform) using the `clarify` and `requests` libraries.
  - `src/swdb/` — a separate pipeline for pulling and normalizing data from the [Statewide Database (SWDB)](http://statewidedatabase.org/), which publishes DBF/CSV precinct-level files by county. `swdb.py` builds source URLs and downloads/normalizes files per county; `parse.py` drives this across elections and counties; `codes.py` and `writeins.py` hold office/party code mappings and write-in candidate handling; `candidates/*.json` hold per-election candidate lists.
  - `src/table/` and `src/utils/` — shared helper packages used by the PDF-based parsers: `table.Table`/`table.Row` model the OpenElections row schema and handle CSV emission; `utils` has string-cleaning, office-name standardization, and PDF-rotation helpers.
  - There is no single "run everything" command — each script targets a specific year/election/source format and is typically run via `uv run python src/<script>.py`.

- **`utils.py`** (repo root) — ad hoc helper functions (`generate_headers`, `generate_offices`, `generate_consolidated_file`) for building a statewide consolidated CSV out of per-county precinct CSVs for a given year. Distinct from `src/utils/`.

## CSV schema

Required columns for precinct-level files:

```
county,precinct,office,district,candidate,party,votes
```

Optional vote-breakdown columns after `votes`: `early_voting`, `election_day`, `provisional`, `absentee`, `federal`, `mail`.

## CI / GitHub Actions

Four workflows run automatically:

- `.github/workflows/data_tests.yml` — runs all four data tests (`duplicate_entries`, `file_format`, `missing_values`, `vote_breakdown_totals`) on every push and pull request.
- `.github/workflows/data_tests_changed_files.yml` — runs the four data tests only on CSV files added in a pull request.
- `.github/workflows/pull_request_comment.yml` — posts a comment to a PR when the changed-files tests fail.
- `.github/workflows/tests.yml` — runs the unit test suite (`tests/test_data.py`).

The CI checkout uses `openelections/openelections-data-tests` at tag `v2.2.0` and runs `data_tests/run_tests.py` from that checkout.

## Working with new data

When adding results for a new election:

1. Cross-reference the corresponding source files in `~/code/openelections-sources-ca/{year}/` to confirm format (PDF, XLS, DBF, Clarity feed) before choosing which existing parser to adapt.
2. Follow the existing file-naming and column conventions so the file lands correctly relative to `tests/test_data.py` and the external data tests.
3. For PDF sources requiring OCR, use PaddleOCR (see OCR section above).
4. Verify precinct totals against either a statewide file or county summary figures (see Data verification section above).
5. Run `uv run pytest` to confirm existing tests still pass before committing.
