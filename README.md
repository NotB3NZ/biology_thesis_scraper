# Bio Datascraper

A Python toolkit for enriching plant trade data with botanical distribution information. The CDFP scraper fills column H, `Distribution (CO's Digital)`, using [Co's Digital Flora of the Philippines](https://www.philippineplants.org/index.html).

It preserves the input CSV, headers, row order and every other cell. Taxon lookups are deduplicated, source pages are cached, and interrupted runs can be resumed using SQLite checkpoints.

## Project structure

```text
Bio_datascraper/
├── bio_datascraper/
│   ├── __init__.py
│   ├── __main__.py
│   ├── cdfp.py          # CDFP lookup, HTML parsing and classification
│   ├── cli.py           # Command-line options and default paths
│   ├── dataset.py       # Checkpoints, resume and audit logging
│   └── files.py         # CSV input/output and atomic file writes
├── data/
│   ├── input/          # Original plant trade CSV
│   ├── output/         # Enriched and validation CSVs
│   ├── logs/           # Lookup logs
│   ├── checkpoints/    # SQLite state and run locks
│   └── cache/          # Downloaded source HTML
├── tests/
│   └── test_distribution.py
├── scrape_distribution.py
├── requirements.txt
├── pyproject.toml
├── .gitignore
└── README.md
```

The local data, lookup logs, checkpoints and downloaded pages are excluded from Git. Keep the original dataset in `data/input/` and retain the checkpoints and cache for recovery.

## Getting started

Run these commands from the project root with Python 3.9 or newer.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

The default input filename is `Copy of [WORKING DOC] EXPORT-DEC. 2026 - PROCESSED DATA.csv`. For a different dataset, pass its path with `--input`.

### Run and resume

Start a fresh full-dataset run.

```sh
python scrape_distribution.py
```

Continue an existing run or retry pending requests.

```sh
python scrape_distribution.py --resume
```

The package also supports `python -m bio_datascraper` with the same arguments. Use `--help` to see the available options.

### Generated files

| File | Contents |
| --- | --- |
| `data/output/distribution_filled.csv` | Dataset with column H populated |
| `data/logs/distribution_filled.lookup.csv` | One audit row per processed spreadsheet row, including match names, source URLs, status labels and failure history |
| `data/checkpoints/distribution_filled.state.sqlite3` | Durable lookup results and progress |
| `data/cache/cdfp/` | Validated HTML pages reused across taxa and runs |

A bare filename passed to `--output` is placed in `data/output/`. Its audit log and checkpoint default to the corresponding managed directories. For an output in another directory, the sidecars default to that directory. Explicit `--log`, `--state` and `--cache-dir` paths override these defaults.

## Classification and recovery

The scraper checks for standalone `sp`, `spp` and `hybrid` terms before making requests. Other taxa are matched through the CDFP family/genus index, with a family-page fallback for an unindexed genus. Explicit scientific-name headings and listed synonyms determine which record supplies the distribution classification, including infraspecific ranks.

The scraper preserves explicit distribution status labels in lowercase and records the original wording. Missing or ambiguous classifications remain blank for manual review. When the name occurs only inside a checklist entry, column H receives `mentioned — status unresolved` and the log records the containing entry, source URL, relationship inferred from nearby wording, and verbatim excerpt (whitespace normalized) in `mention_evidence`. The entry’s status applies only to its accepted taxon and confirmed synonyms. A successful search without a matching name or mention returns `not found`.

To apply this rule to the saved not-found results in an existing checkpoint, run `python3 scrape_distribution.py --recheck-not-found`. This mode skips all other saved results, including pending network failures. Use the usual `--resume` for those failures.

Successful and manual-review results are reused on resume. Pending lookups are retried even if their rows precede the latest checkpoint. Results are committed immediately, and CSV and log snapshots are written every 5,000 original rows, on request failures, on Ctrl-C and upon completion. A failed URL receives up to three attempts per run by default.

Exit code 2 indicates pending requests. Exit code 0 indicates that no requests remain pending, though manual-review rows may remain blank.

## Tests and validation

Run the automated tests.

```sh
python -m unittest discover -s tests -v
```

Resume the saved six-row validation.

```sh
python scrape_distribution.py --output validation_distribution.csv --rows 2,3,4,5,104,146 --resume
```

For a fresh clone, omit `--resume` when creating the validation files for the first time.

The original validation used 21,836 data rows and confirmed the following results against live CDFP HTML and the automatic rule.

| Cell | Taxon | Value |
| --- | --- | --- |
| H2, H3 | Paphiopedilum spp. | N/A |
| H4, H5 | Paphiopedilum adductum | native |
| H104 | Dendrochilum anfractum (synonym of Coelogyne anfracta) | native |
| H146 | Orchidaceae hybrid | N/A |

A separate live-source check resolved Paphiopedilum anitum to Paphiopedilum adductum var. anitum (`native`). Automated simulations also verify missing and ambiguous statuses, multiple relevant pages, rank-aware synonyms, disk caching, record isolation, and failure recovery across a 5,000-row checkpoint. Normal network access is required for uncached CDFP pages.

## Source attribution

Pelser, P.B., J.F. Barcelona & D.L. Nickrent (eds.). 2011 onwards. *Co's Digital Flora of the Philippines*. [philippineplants.org](https://www.philippineplants.org/index.html)
