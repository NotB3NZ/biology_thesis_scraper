"""Command-line entry point for the distribution scraper."""

import argparse
import sqlite3
import sys
from pathlib import Path

from .cdfp import PageCache, Scraper
from .dataset import run_dataset, validate_paths

DATA_DIR = Path("data")
INPUT_DIR = DATA_DIR / "input"
OUTPUT_DIR = DATA_DIR / "output"
LOG_DIR = DATA_DIR / "logs"
CHECKPOINT_DIR = DATA_DIR / "checkpoints"
DEFAULT_INPUT = INPUT_DIR / "Copy of [WORKING DOC] EXPORT-DEC. 2026 - PROCESSED DATA.csv"
DEFAULT_OUTPUT = OUTPUT_DIR / "distribution_filled.csv"
DEFAULT_CACHE = DATA_DIR / "cache" / "cdfp"


def output_paths(output, log=None, state=None):
    """Resolve bare output names and keep their sidecars in the managed data folders."""
    if output.parent == Path("."):
        output = OUTPUT_DIR / output.name
    if output.parent.resolve() == OUTPUT_DIR.resolve():
        default_log = LOG_DIR / output.with_suffix(".lookup.csv").name
        default_state = CHECKPOINT_DIR / output.with_suffix(".state.sqlite3").name
    else:
        default_log = output.with_suffix(".lookup.csv")
        default_state = output.with_suffix(".state.sqlite3")
    return output, log or default_log, state or default_state


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT, help="Source CSV")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Output CSV (bare filenames go in data/output)")
    parser.add_argument("--log", type=Path, help="Audit log (managed outputs use data/logs)")
    parser.add_argument("--state", type=Path, help="SQLite checkpoint (managed outputs use data/checkpoints)")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE, help="CDFP HTML cache directory")
    parser.add_argument("--resume", action="store_true", help="Reuse saved results and retry pending lookups")
    parser.add_argument("--recheck-not-found", action="store_true",
                        help="Open an existing checkpoint and revisit only saved not-found taxa")
    parser.add_argument("--rows", help="Comma-separated spreadsheet row numbers for validation only")
    parser.add_argument("--delay", type=float, default=1.0, help="Minimum delay between requests in seconds")
    parser.add_argument("--timeout", type=float, default=25.0, help="Request timeout in seconds")
    parser.add_argument("--retries", type=int, default=3, help="Maximum attempts per failed URL per run")
    args = parser.parse_args()
    output, log, state_path = output_paths(args.output, args.log, args.state)
    input_path = args.input
    if input_path.parent == Path(".") and not input_path.exists():
        input_path = INPUT_DIR / input_path.name
    try:
        validate_paths(input_path, output, log, state_path)
        if args.delay < 0 or args.timeout <= 0 or args.retries < 1:
            raise ValueError("Delay must be nonnegative and timeout/retries must be positive")
        row_numbers = None if args.rows is None else [int(n) for n in args.rows.split(",")]
        # The lock prevents two runs from updating the same output/checkpoint concurrently.
        import fcntl
        state_path.parent.mkdir(parents=True, exist_ok=True)
        with state_path.with_suffix(state_path.suffix + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            cache = PageCache(args.cache_dir, args.delay, args.timeout, args.retries)
            counts = run_dataset(input_path, output, log, state_path, Scraper(cache),
                                 args.resume or args.recheck_not_found, row_numbers,
                                 recheck_not_found=args.recheck_not_found)
        return 2 if counts.get("pending") else 0
    except KeyboardInterrupt:
        print("Interrupted; rerun with --resume.", file=sys.stderr)
        return 130
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
