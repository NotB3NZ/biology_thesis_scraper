"""Atomic file writes and string-preserving CSV input/output."""

import csv
import hashlib
import os
import tempfile


def atomic_write(path, write):
    """Replace a file only after a complete, flushed write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            write(handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(filename, path)
    finally:
        if os.path.exists(filename):
            os.unlink(filename)


def read_input(path):
    data = path.read_bytes()
    encoding = "utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8"
    with path.open(encoding=encoding, newline="") as handle:
        rows = list(csv.reader(handle))
    if not rows:
        raise ValueError("Input CSV is empty")
    header, body = rows[0], rows[1:]
    expected = {2: "Taxon", 5: "Family", 6: "Genus", 7: "Distribution (CO's Digital)"}
    if any(index >= len(header) or header[index] != name for index, name in expected.items()):
        raise ValueError("Expected columns C, F, G and H do not match the input headers")
    if any(len(row) != len(header) for row in body):
        raise ValueError("Input contains a row with a different number of fields than its header")
    return header, body, encoding, hashlib.sha256(data).hexdigest()


def write_csv(path, rows, encoding="utf-8"):
    def write(handle):
        import io
        wrapper = io.TextIOWrapper(handle, encoding=encoding, newline="", write_through=True)
        try:
            csv.writer(wrapper).writerows(rows)
            wrapper.flush()
        finally:
            wrapper.detach()
    atomic_write(path, write)
