"""Persistent lookup results, CSV audit logging and resumable row processing."""

import json
import sqlite3
import sys
from collections import defaultdict
from dataclasses import asdict

from .cdfp import Result, taxon_key
from .files import read_input, write_csv


class Checkpoint:
    """SQLite is the authoritative state; output and log are regenerated from it."""
    def __init__(self, path, input_hash, selection, resume):
        if path.exists() and not resume:
            raise ValueError(f"Checkpoint already exists: {path}. Use --resume or choose a new output.")
        if resume and not path.exists():
            raise ValueError(f"No checkpoint to resume: {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS results(taxon TEXT PRIMARY KEY, result TEXT NOT NULL)")
        metadata = dict(self.db.execute("SELECT key, value FROM metadata"))
        expected = {"input_sha256": input_hash, "selection": selection, "version": "1"}
        if metadata and any(metadata.get(k) != v for k, v in expected.items()):
            self.db.close()
            raise ValueError("Checkpoint belongs to a different input, row selection or format")
        with self.db:
            self.db.executemany("INSERT OR IGNORE INTO metadata VALUES (?, ?)", expected.items())
        self.results = {key: Result(**json.loads(value)) for key, value in self.db.execute("SELECT taxon, result FROM results")}

    def save(self, key, result):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO results VALUES (?, ?)", (key, json.dumps(asdict(result))))
        self.results[key] = result

    def progress(self, scanned):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('rows_scanned', ?)", (str(scanned),))

    def close(self):
        self.db.close()


LOG_COLUMNS = [
    "spreadsheet_row", "taxon", "genus", "family", "lookup_field", "lookup_term",
    "source_url", "matched_scientific_name", "match_type", "listed_synonym",
    "original_status_wording", "final_H", "lookup_status", "reason", "first_lookup_row",
    "lookup_attempts", "failure_history", "mention_evidence",
]


def export_progress(header, rows, encoding, state, selected, output, log):
    first_rows = {}

    def output_rows():
        yield header
        for number, row in enumerate(rows, 2):
            copy = row.copy()
            if number in selected:
                key = taxon_key(row[2])
                result = state.results.get(key)
                if result is not None:
                    copy[7] = result.value
            yield copy

    def log_rows():
        yield LOG_COLUMNS
        for number, row in enumerate(rows, 2):
            if number not in selected:
                continue
            key = taxon_key(row[2])
            result = state.results.get(key)
            if result is None:
                continue
            first = first_rows.setdefault(key, number)
            yield [
                number, row[2], row[6], row[5], result.query_field, result.query,
                result.source_url, result.matched_name, result.match_type, result.synonym_name,
                result.original_status, result.value, result.status, result.reason, first,
                result.attempts, result.failure_history,
                json.dumps(result.mention_evidence, ensure_ascii=False) if result.mention_evidence else "",
            ]

    write_csv(output, output_rows(), encoding)
    write_csv(log, log_rows())


def run_dataset(input_path, output, log, state_path, scraper, resume=False,
                row_numbers=None, checkpoint_every=5000, recheck_not_found=False):
    if not resume and not state_path.exists() and (output.exists() or log.exists()):
        raise ValueError("Output or log already exists; choose a new output path")
    header, rows, encoding, digest = read_input(input_path)
    selected = set(range(2, len(rows) + 2)) if row_numbers is None else set(row_numbers)
    if not selected or min(selected) < 2 or max(selected) > len(rows) + 1:
        raise ValueError("Validation row selection is outside the input dataset")
    selection = "all" if row_numbers is None else ",".join(map(str, sorted(selected)))
    checkpoint = Checkpoint(state_path, digest, selection, resume)
    attempted = set()
    scanned = 0

    def save_progress():
        checkpoint.progress(scanned)
        export_progress(header, rows, encoding, checkpoint, selected, output, log)
        print(f"Checkpoint: {scanned:,}/{len(selected):,} original rows scanned", flush=True)

    try:
        for row_number, row in enumerate(rows, 2):
            if row_number not in selected:
                continue
            scanned += 1
            key = taxon_key(row[2])
            previous = checkpoint.results.get(key)
            needs_lookup = previous is None or previous.status == "pending"
            if recheck_not_found:
                needs_lookup = previous is not None and previous.value == "not found"
            if key not in attempted and needs_lookup:
                attempted.add(key)
                result = scraper.lookup(row[2], row[6], row[5])
                if previous is not None:
                    result.attempts = previous.attempts + 1
                    result.failure_history = previous.failure_history or (previous.reason if previous.status == "pending" else "")
                if result.status == "pending":
                    result.failure_history = " | ".join(filter(None, (result.failure_history, result.reason)))
                checkpoint.save(key, result)
                if result.status == "pending":
                    print(f"Pending at spreadsheet row {row_number}: {row[2]}: {result.reason}", file=sys.stderr)
                    save_progress()
            if scanned % checkpoint_every == 0:
                save_progress()
        save_progress()
    except KeyboardInterrupt:
        save_progress()
        raise
    finally:
        checkpoint.close()

    counts = defaultdict(int)
    for row_number in selected:
        result = checkpoint.results.get(taxon_key(rows[row_number - 2][2]))
        counts[result.status if result else "unprocessed"] += 1
    print(f"Rows: {dict(counts)}; distinct lookups this run: {scraper.lookups}; "
          f"HTTP attempts: {scraper.cache.requests}; disk cache hits: {scraper.cache.cache_hits}")
    return dict(counts)


def validate_paths(input_path, output, log, state_path):
    paths = [input_path, output, log, state_path]
    if len({path.resolve() for path in paths}) != len(paths):
        raise ValueError("Input, output, log and checkpoint must be distinct paths")
    for i, path in enumerate(paths):
        for other in paths[:i]:
            if path.exists() and other.exists() and path.samefile(other):
                raise ValueError("Input, output, log and checkpoint must be distinct files")
