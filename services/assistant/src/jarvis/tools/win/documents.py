"""Documents as text: read, compare and quote what the user actually has.

Word, Excel and PowerPoint files are ZIP containers full of XML, so the whole
module runs on the standard library. PDF is the one format the stdlib cannot
decode; it uses ``pypdf`` when that package happens to be installed and says so
plainly when it is not, because returning an empty string would be a lie the
assistant then repeats to the user.

Every extraction ends in exactly one place (``_load_document``), so
``read_document``, ``compare_documents`` and ``find_in_document`` all see the
same text for the same file, and an empty extraction is always a failure.
"""

from __future__ import annotations

import difflib
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import (
    Tool,
    ToolDefinition,
    ToolRegistry,
    ToolResult,
    ToolVerdict,
    _validate_path,
)

# Reading is bounded twice: the file on disk, then the text handed to the model.
MAX_FILE_BYTES = 20 * 1024 * 1024
DEFAULT_LIMIT = 8000
MIN_LIMIT = 500
MAX_LIMIT = 20000
DEFAULT_MAX_CHANGES = 20
MAX_CHANGES = 100
DEFAULT_MATCH_LIMIT = 10
MAX_MATCHES = 50

TEXT_EXTENSIONS = frozenset(
    {
        ".txt",
        ".md",
        ".log",
        ".json",
        ".csv",
        ".py",
        ".ts",
        ".js",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".html",
        ".xml",
    }
)
BINARY_EXTENSIONS = frozenset({".docx", ".xlsx", ".pptx", ".pdf"})
SUPPORTED_EXTENSIONS = TEXT_EXTENSIONS | BINARY_EXTENSIONS

# Office Open XML parts share one shape: a namespace plus a tag name.
_WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_SHEET = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_DRAWING = "{http://schemas.openxmlformats.org/drawingml/2006/main}"

_SHEET_MEMBER = re.compile(r"xl/worksheets/sheet[0-9]+\.xml")
_SLIDE_MEMBER = re.compile(r"ppt/slides/slide[0-9]+\.xml")
_TRAILING_NUMBER = re.compile(r"([0-9]+)\.xml$")
_CELL_REFERENCE = re.compile(r"^([A-Z]+)([0-9]+)$")


class DocumentError(Exception):
    """A document parsed far enough to know it is unusable."""


@dataclass(frozen=True)
class _Loaded:
    """One document reduced to plain text, or the reason it could not be."""

    text: str = ""
    format: str = ""
    path: str = ""
    error_code: str | None = None
    message: str | None = None
    verdict: ToolVerdict = "failed"

    @property
    def ok(self) -> bool:
        return self.error_code is None


def _loaded(text: str, format_name: str, path: str) -> _Loaded:
    return _Loaded(text=text, format=format_name, path=path)


def _failed(error_code: str, message: str, verdict: ToolVerdict = "failed") -> _Loaded:
    return _Loaded(error_code=error_code, message=message, verdict=verdict)


def _failure(tool_id: str, loaded: _Loaded) -> ToolResult:
    """Render a load failure as a tool result without losing its verdict."""
    return ToolResult(
        tool_id=tool_id,
        ok=False,
        error_code=loaded.error_code,
        message=loaded.message,
        verdict=loaded.verdict,
    )


def _labelled(loaded: _Loaded, side: str) -> _Loaded:
    """Name which side of a comparison failed, so the message is actionable."""
    return _Loaded(
        error_code=loaded.error_code,
        message=f"The {side} document could not be read: {loaded.message}",
        verdict=loaded.verdict,
    )


def _clamp_int(raw: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(raw)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


# ── extraction ───────────────────────────────────────────────────────────


def _read_text_document(path: str) -> _Loaded:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return _loaded(handle.read(), "text", path)
    except OSError as exc:
        return _failed("read_failed", f"Could not open the file: {exc}")


def _parse_xml(raw: bytes) -> ET.Element:
    """Parse a document part; the file came from a granted workspace folder."""
    return ET.fromstring(raw)  # noqa: S314 - local Office part, no external entity resolver


def _extract_docx(path: str) -> str:
    """Join every ``w:t`` run, one line per ``w:p`` paragraph."""
    with zipfile.ZipFile(path) as archive:
        raw = archive.read("word/document.xml")
    root = _parse_xml(raw)
    return "\n".join(
        "".join(node.text or "" for node in paragraph.iter(f"{_WORD}t"))
        for paragraph in root.iter(f"{_WORD}p")
    )


def _trailing_number(name: str) -> int:
    match = _TRAILING_NUMBER.search(name)
    return int(match.group(1)) if match else 0


def _int_or(raw: str | None, fallback: int) -> int:
    try:
        return int(raw) if raw else fallback
    except ValueError:
        return fallback


def _column_index(reference: str) -> int | None:
    """Turn ``C2`` into column 2 (zero-based); None when the reference is junk."""
    match = _CELL_REFERENCE.match(reference.upper())
    if match is None:
        return None
    index = 0
    for letter in match.group(1):
        index = index * 26 + (ord(letter) - ord("A") + 1)
    return index - 1


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    try:
        raw = archive.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    root = _parse_xml(raw)
    return [
        "".join(node.text or "" for node in item.iter(f"{_SHEET}t"))
        for item in root.iter(f"{_SHEET}si")
    ]


def _worksheet_member(archive: zipfile.ZipFile) -> str:
    names = [name for name in archive.namelist() if _SHEET_MEMBER.fullmatch(name)]
    if not names:
        message = "the workbook contains no worksheet"
        raise DocumentError(message)
    return min(names, key=_trailing_number)


def _cell_text(cell: ET.Element, shared: list[str]) -> str:
    kind = cell.get("t")
    if kind == "inlineStr":
        return "".join(node.text or "" for node in cell.iter(f"{_SHEET}t"))
    value = cell.find(f"{_SHEET}v")
    raw = value.text if value is not None else None
    if not raw:
        return ""
    if kind != "s":
        return raw
    try:
        return shared[int(raw)]
    except (ValueError, IndexError):
        return ""


def _row_line(cells: dict[int, str]) -> str:
    width = max(cells) + 1 if cells else 0
    return "\t".join(cells.get(index, "") for index in range(width))


def _sheet_lines(root: ET.Element, shared: list[str]) -> list[str]:
    """Render rows as TSV, placing each cell by its ``r`` reference."""
    rows: dict[int, dict[int, str]] = {}
    for position, row in enumerate(root.iter(f"{_SHEET}row"), start=1):
        row_number = _int_or(row.get("r"), position)
        cells: dict[int, str] = {}
        for cell_position, cell in enumerate(row.findall(f"{_SHEET}c")):
            column = _column_index(cell.get("r") or "")
            cells[cell_position if column is None else column] = _cell_text(cell, shared)
        rows[row_number] = cells
    return [_row_line(rows[row_number]) for row_number in sorted(rows)]


def _extract_xlsx(path: str) -> str:
    with zipfile.ZipFile(path) as archive:
        shared = _shared_strings(archive)
        member = _worksheet_member(archive)
        raw = archive.read(member)
    return "\n".join(_sheet_lines(_parse_xml(raw), shared))


def _slide_block(number: int, root: ET.Element) -> str:
    texts = [node.text or "" for node in root.iter(f"{_DRAWING}t")]
    body = "\n".join(texts)
    if not body.strip():
        return ""
    return f"[Slide {number}]\n{body}"


def _extract_pptx(path: str) -> str:
    with zipfile.ZipFile(path) as archive:
        members = sorted(
            (name for name in archive.namelist() if _SLIDE_MEMBER.fullmatch(name)),
            key=_trailing_number,
        )
        blocks = [
            _slide_block(_trailing_number(name), _parse_xml(archive.read(name)))
            for name in members
        ]
    return "\n\n".join(block for block in blocks if block)


def _load_pypdf() -> Any:
    try:
        import pypdf  # type: ignore[import-not-found]  # noqa: PLC0415 - optional dependency, imported on demand
    except ImportError:
        return None
    return pypdf


def _pdf_document(path: str) -> _Loaded:
    module = _load_pypdf()
    if module is None:
        return _failed("pdf_unsupported", "PDF reading needs the pypdf package.")
    try:
        reader = module.PdfReader(path)
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception as exc:  # noqa: BLE001 - a PDF parser can fail in many ways
        return _failed("unreadable_document", f"Could not read the PDF: {exc}")
    return _loaded(text, "pdf", path)


_EXTRACTORS: dict[str, tuple[Callable[[str], str], str]] = {
    ".docx": (_extract_docx, "docx"),
    ".xlsx": (_extract_xlsx, "xlsx"),
    ".pptx": (_extract_pptx, "pptx"),
}

_DOCUMENT_ERRORS = (
    OSError,
    RuntimeError,
    zipfile.BadZipFile,
    ET.ParseError,
    KeyError,
    ValueError,
    DocumentError,
)


def _resolve(raw_path: Any) -> tuple[str, _Loaded | None]:
    """Validate the path and size before a single byte is read."""
    value = str(raw_path or "").strip()
    if not value:
        return "", _failed("invalid_arguments", "A document path is required.", "ask")
    try:
        canonical = _validate_path(value)
    except ValueError as exc:
        return "", _failed("path_outside_workspace", str(exc))
    if not os.path.isfile(canonical):
        return "", _failed("not_a_file", f"not a file: {value}")
    try:
        size = os.path.getsize(canonical)
    except OSError as exc:
        return "", _failed("read_failed", f"Could not measure the file: {exc}")
    limit_mb = MAX_FILE_BYTES // (1024 * 1024)
    if size > MAX_FILE_BYTES:
        return "", _failed(
            "file_too_large",
            f"{os.path.basename(canonical)} is larger than {limit_mb} MB.",
        )
    return canonical, None


def _extract(canonical: str, suffix: str) -> _Loaded:
    if suffix in TEXT_EXTENSIONS:
        return _read_text_document(canonical)
    if suffix == ".pdf":
        return _pdf_document(canonical)
    extractor = _EXTRACTORS.get(suffix)
    if extractor is None:
        supported = ", ".join(sorted(SUPPORTED_EXTENSIONS))
        message = f"Cannot read {suffix or 'this file'}. Supported types: {supported}."
        return _failed("unsupported_format", message, "ask")
    build, format_name = extractor
    try:
        text = build(canonical)
    except _DOCUMENT_ERRORS as exc:
        return _failed("unreadable_document", f"Could not read the {format_name} file: {exc}")
    return _loaded(text, format_name, canonical)


def _load_document(raw_path: Any) -> _Loaded:
    """One door for every tool: validated path in, plain text out."""
    canonical, failure = _resolve(raw_path)
    if failure is not None:
        return failure
    loaded = _extract(canonical, os.path.splitext(canonical)[1].lower())
    if not loaded.ok:
        return loaded
    if not loaded.text.strip():
        return _failed("empty_document", f"No text found in {os.path.basename(canonical)}.")
    return loaded


# ── comparison ───────────────────────────────────────────────────────────


def _document_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _pairs(kind: str, left: list[str], right: list[str]) -> list[dict[str, str]]:
    return [
        {"kind": kind, "left": left_text, "right": right_text}
        for left_text, right_text in zip(left, right, strict=True)
    ]


def _diff_summary(added: int, removed: int, changed: int) -> str:
    if added == 0 and removed == 0 and changed == 0:
        return "The two documents are identical."
    parts: list[str] = []
    if added:
        noun = "line" if added == 1 else "lines"
        parts.append(f"{added} {noun} added")
    if removed:
        noun = "line" if removed == 1 else "lines"
        parts.append(f"{removed} {noun} removed")
    if changed:
        noun = "line" if changed == 1 else "lines"
        parts.append(f"{changed} {noun} changed")
    total = added + removed + changed
    place = "place" if total == 1 else "places"
    return f"The two documents differ in {total} {place}: " + ", ".join(parts) + "."


def _diff_lines(
    left_lines: list[str], right_lines: list[str], max_changes: int
) -> dict[str, Any]:
    matcher = difflib.SequenceMatcher(a=left_lines, b=right_lines, autojunk=False)
    added = 0
    removed = 0
    changed = 0
    sample: list[dict[str, str]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "insert":
            added += j2 - j1
            pairs = _pairs("added", [""] * (j2 - j1), right_lines[j1:j2])
        elif tag == "delete":
            removed += i2 - i1
            pairs = _pairs("removed", left_lines[i1:i2], [""] * (i2 - i1))
        else:
            width = max(i2 - i1, j2 - j1)
            changed += width
            pairs = _pairs(
                "changed",
                left_lines[i1:i2] + [""] * (width - (i2 - i1)),
                right_lines[j1:j2] + [""] * (width - (j2 - j1)),
            )
        room = max_changes - len(sample)
        if room > 0:
            sample.extend(pairs[:room])
    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "identical": added == 0 and removed == 0 and changed == 0,
        "sample": sample,
        "summary": _diff_summary(added, removed, changed),
    }


def _find_lines(text: str, query: str, limit: int) -> tuple[list[dict[str, Any]], int]:
    lines = text.splitlines()
    needle = query.casefold()
    hits = [index for index, line in enumerate(lines) if needle in line.casefold()]
    matches: list[dict[str, Any]] = [
        {
            "line": index + 1,
            "text": lines[index].strip(),
            "before": lines[index - 1].strip() if index > 0 else "",
            "after": lines[index + 1].strip() if index + 1 < len(lines) else "",
        }
        for index in hits[:limit]
    ]
    return matches, len(hits)


# ── tools ────────────────────────────────────────────────────────────────


class ReadDocument(Tool):
    """Level 1: turn one document into plain text."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        loaded = _load_document(args.get("path", ""))
        if not loaded.ok:
            return _failure(self.definition.id, loaded)
        limit = _clamp_int(args.get("limit"), DEFAULT_LIMIT, MIN_LIMIT, MAX_LIMIT)
        text = loaded.text[:limit]
        truncated = len(loaded.text) > limit
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "path": loaded.path,
                "format": loaded.format,
                "text": text,
                "chars": len(loaded.text),
                "returned_chars": len(text),
                "truncated": truncated,
            },
            message=(
                f"Returned the first {len(text)} of {len(loaded.text)} characters."
                if truncated
                else None
            ),
        )


class CompareDocuments(Tool):
    """Level 1: line-level differences between two documents."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        left = _load_document(args.get("left", ""))
        if not left.ok:
            return _failure(self.definition.id, _labelled(left, "left"))
        right = _load_document(args.get("right", ""))
        if not right.ok:
            return _failure(self.definition.id, _labelled(right, "right"))
        max_changes = _clamp_int(
            args.get("max_changes"), DEFAULT_MAX_CHANGES, 1, MAX_CHANGES
        )
        diff = _diff_lines(
            _document_lines(left.text), _document_lines(right.text), max_changes
        )
        summary = str(diff["summary"])
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"left": left.path, "right": right.path, **diff},
            message=summary,
        )


class FindInDocument(Tool):
    """Level 1: case-insensitive line search with one line of context."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        query = str(args.get("query", "")).strip()
        if not query:
            return ToolResult(
                tool_id=self.definition.id,
                ok=False,
                error_code="invalid_arguments",
                message="A search query is required.",
                verdict="ask",
            )
        loaded = _load_document(args.get("path", ""))
        if not loaded.ok:
            return _failure(self.definition.id, loaded)
        limit = _clamp_int(args.get("limit"), DEFAULT_MATCH_LIMIT, 1, MAX_MATCHES)
        matches, total = _find_lines(loaded.text, query, limit)
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={
                "path": loaded.path,
                "query": query,
                "matches": matches,
                "count": len(matches),
                "total_count": total,
            },
            message=None
            if matches
            else f"No matches for {query!r} in {os.path.basename(loaded.path)}.",
        )


def register(registry: ToolRegistry) -> None:
    """Register the document tools on the shared registry."""
    registry.register(
        ReadDocument(
            ToolDefinition(
                id="read_document",
                description=(
                    "Read a document as plain text: text formats, Word (.docx), "
                    "Excel (.xlsx), PowerPoint (.pptx) or PDF."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Document inside an approved workspace folder.",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": MIN_LIMIT,
                            "maximum": MAX_LIMIT,
                            "default": DEFAULT_LIMIT,
                            "description": "Maximum characters of text to return.",
                        },
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                result_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "format": {"type": "string"},
                        "text": {"type": "string"},
                        "chars": {"type": "integer"},
                        "returned_chars": {"type": "integer"},
                        "truncated": {"type": "boolean"},
                    },
                },
                risk_level=RiskLevel.LEVEL_1,
                permission_category="files:read",
                timeout_s=30.0,
            )
        )
    )
    registry.register(
        CompareDocuments(
            ToolDefinition(
                id="compare_documents",
                description="Compare two documents line by line and summarise the changes.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "left": {
                            "type": "string",
                            "description": "First document inside an approved workspace folder.",
                        },
                        "right": {
                            "type": "string",
                            "description": "Second document inside an approved workspace folder.",
                        },
                        "max_changes": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_CHANGES,
                            "default": DEFAULT_MAX_CHANGES,
                            "description": "Maximum number of sample changes to return.",
                        },
                    },
                    "required": ["left", "right"],
                    "additionalProperties": False,
                },
                result_schema={
                    "type": "object",
                    "properties": {
                        "left": {"type": "string"},
                        "right": {"type": "string"},
                        "added": {"type": "integer"},
                        "removed": {"type": "integer"},
                        "changed": {"type": "integer"},
                        "identical": {"type": "boolean"},
                        "sample": {"type": "array"},
                        "summary": {"type": "string"},
                    },
                },
                risk_level=RiskLevel.LEVEL_1,
                permission_category="files:read",
                timeout_s=40.0,
            )
        )
    )
    registry.register(
        FindInDocument(
            ToolDefinition(
                id="find_in_document",
                description="Find a phrase in a document and return matching lines with context.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Document inside an approved workspace folder.",
                        },
                        "query": {
                            "type": "string",
                            "description": "Text to find, matched case-insensitively.",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_MATCHES,
                            "default": DEFAULT_MATCH_LIMIT,
                            "description": "Maximum number of matches to return.",
                        },
                    },
                    "required": ["path", "query"],
                    "additionalProperties": False,
                },
                result_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "query": {"type": "string"},
                        "matches": {"type": "array"},
                        "count": {"type": "integer"},
                        "total_count": {"type": "integer"},
                    },
                },
                risk_level=RiskLevel.LEVEL_1,
                permission_category="files:read",
                timeout_s=30.0,
            )
        )
    )
