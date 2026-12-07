"""Read an input file and describe what kind of document it is."""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from pathlib import Path

import pymupdf as fitz

IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
MAX_BYTES = 30 * 1024 * 1024  # API request limit is 32 MB, leave room for base64 overhead


@dataclass
class Document:
    path: Path
    data: bytes
    media_type: str
    text: str  # text layer; empty for scans and images
    pages: int

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    @property
    def b64(self) -> str:
        return base64.standard_b64encode(self.data).decode()

    @property
    def is_scanned(self) -> bool:
        """No usable text layer: a rule-based parser has nothing to read."""
        return len(self.text.strip()) < 20


class UnsupportedFile(ValueError):
    pass


def _page_lines(page) -> str:
    """Rebuild visual lines from word positions. PDF generators often write each
    table cell as its own text object, so plain extraction puts "Qty", "Rate"
    and "Amount" on separate lines. Grouping words by vertical position puts a
    table row back on one line, left to right."""
    rows: dict[int, list] = {}
    for x0, y0, x1, y1, word, *_ in page.get_text("words"):
        key = round((y0 + y1) / 2 / 3)  # words within ~3pt vertically share a line
        rows.setdefault(key, []).append((x0, word))
    return "\n".join(" ".join(w for _, w in sorted(rows[k])) for k in sorted(rows))


def load(path: str | Path) -> Document:
    path = Path(path)
    data = path.read_bytes()
    if len(data) > MAX_BYTES:
        raise UnsupportedFile(f"{path.name}: {len(data)} bytes is over the {MAX_BYTES} byte limit")
    ext = path.suffix.lower()
    if ext == ".pdf":
        with fitz.open(stream=data, filetype="pdf") as pdf:
            text = "\n".join(_page_lines(page) for page in pdf)
            return Document(path, data, "application/pdf", text, pdf.page_count)
    if ext in IMAGE_TYPES:
        return Document(path, data, IMAGE_TYPES[ext], "", 1)
    raise UnsupportedFile(f"{path.name}: only PDF, PNG, JPEG and WEBP are supported")
