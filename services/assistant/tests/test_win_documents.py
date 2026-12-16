"""Document tools: read, compare and search real files as plain text.

The Office fixtures are built here with ``zipfile`` and hand-written XML, so the
tests exercise the real extraction code without an Office install or a new
dependency. What they pin is the part a user would notice: paragraphs stay
paragraphs, a cell in column C stays in column C, slides keep their order, and
nothing silently degrades into a successful empty answer.
"""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any

import pytest

import jarvis.tools.registry as registry_module
from jarvis.policy.engine import RiskLevel
from jarvis.tools.registry import ToolRegistry, ToolResult
from jarvis.tools.win import documents
from jarvis.tools.win.documents import MIN_LIMIT, register

_XML_DECLARATION = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
_WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_PRESENTATION_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
_DRAWING_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A granted workspace with no real roots leaking in from the host."""
    monkeypatch.setattr(registry_module, "_WORKSPACE_ROOTS", [])
    registry_module._grant_workspace(str(tmp_path))
    return tmp_path


def _run(tool_id: str, args: dict[str, Any]) -> ToolResult:
    registry = ToolRegistry()
    register(registry)
    return registry.execute(tool_id, args)


def _write_zip(path: Path, parts: dict[str, str]) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in parts.items():
            archive.writestr(name, text)


def _docx(folder: Path, paragraphs: list[list[str]]) -> Path:
    body = "".join(
        "<w:p>" + "".join(f"<w:r><w:t>{run}</w:t></w:r>" for run in runs) + "</w:p>"
        for runs in paragraphs
    )
    document = (
        f'{_XML_DECLARATION}<w:document xmlns:w="{_WORD_NS}"><w:body>{body}</w:body>'
        "</w:document>"
    )
    path = folder / "notes.docx"
    _write_zip(path, {"word/document.xml": document})
    return path


def _xlsx(folder: Path) -> Path:
    shared = (
        f'{_XML_DECLARATION}<sst xmlns="{_SHEET_NS}">'
        "<si><t>Name</t></si><si><t>Score</t></si><si><t>Alice</t></si>"
        "</sst>"
    )
    sheet = (
        f'{_XML_DECLARATION}<worksheet xmlns="{_SHEET_NS}"><sheetData>'
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="C1" t="s"><v>1</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="C2"><v>42</v></c></row>'
        "</sheetData></worksheet>"
    )
    path = folder / "scores.xlsx"
    _write_zip(
        path,
        {"xl/sharedStrings.xml": shared, "xl/worksheets/sheet1.xml": sheet},
    )
    return path


def _slide_xml(text: str) -> str:
    return (
        f'{_XML_DECLARATION}<p:sld xmlns:p="{_PRESENTATION_NS}" '
        f'xmlns:a="{_DRAWING_NS}"><p:cSld><p:spTree><p:sp><p:txBody>'
        f"<a:p><a:r><a:t>{text}</a:t></a:r></a:p>"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )


def _pptx(folder: Path, slides: dict[int, str]) -> Path:
    parts = {f"ppt/slides/slide{number}.xml": _slide_xml(text) for number, text in slides.items()}
    path = folder / "deck.pptx"
    _write_zip(path, parts)
    return path


def test_plain_text_is_returned_with_its_metadata(folder: Path) -> None:
    body = "Meeting notes\nSecond line of the agenda\n"
    path = folder / "agenda.md"
    path.write_text(body, encoding="utf-8")

    result = _run("read_document", {"path": str(path)})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["format"] == "text"
    assert result.result["text"] == body
    assert result.result["chars"] == len(body)
    assert result.result["truncated"] is False


def test_docx_paragraphs_stay_on_their_own_lines(folder: Path) -> None:
    path = _docx(folder, [["Meeting ", "notes"], ["Action items", ""]])

    result = _run("read_document", {"path": str(path)})

    assert result.ok is True
    assert result.result["format"] == "docx"
    assert result.result["text"] == "Meeting notes\nAction items"


def test_xlsx_cells_keep_the_column_their_reference_names(folder: Path) -> None:
    path = _xlsx(folder)

    result = _run("read_document", {"path": str(path)})

    assert result.ok is True
    assert result.result["format"] == "xlsx"
    lines = str(result.result["text"]).splitlines()
    assert lines[0] == "Name\t\tScore"
    assert lines[1] == "Alice\t\t42"


def test_pptx_slides_come_back_in_numeric_order(folder: Path) -> None:
    # Insertion order is 10, 2, 1: lexical sorting would put slide 10 second.
    path = _pptx(folder, {10: "Closing", 2: "Middle", 1: "Opening"})

    result = _run("read_document", {"path": str(path)})

    assert result.ok is True
    assert result.result["format"] == "pptx"
    text = str(result.result["text"])
    assert text.splitlines()[0] == "[Slide 1]"
    assert text.index("Opening") < text.index("Middle") < text.index("Closing")
    assert text.index("[Slide 2]") < text.index("[Slide 10]")


def test_an_unsupported_format_asks_instead_of_guessing(folder: Path) -> None:
    path = folder / "scan.rtf"
    path.write_text("{\\rtf1 hello}", encoding="utf-8")

    result = _run("read_document", {"path": str(path)})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "unsupported_format"
    assert ".docx" in str(result.message)
    assert ".pdf" in str(result.message)


def test_an_empty_document_is_a_failure(folder: Path) -> None:
    path = folder / "blank.txt"
    path.write_text("\n\n   \n", encoding="utf-8")

    result = _run("read_document", {"path": str(path)})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "empty_document"


def test_truncation_is_declared_not_hidden(folder: Path) -> None:
    body = "a line of the report\n" * 100
    path = folder / "long.txt"
    path.write_text(body, encoding="utf-8")

    result = _run("read_document", {"path": str(path), "limit": 100})

    assert result.ok is True
    assert result.result["truncated"] is True
    assert len(result.result["text"]) == MIN_LIMIT
    assert result.result["chars"] == len(body)


def test_a_file_over_the_size_cap_is_rejected(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(documents, "MAX_FILE_BYTES", 64)
    path = folder / "huge.txt"
    path.write_text("x" * 200, encoding="utf-8")

    result = _run("read_document", {"path": str(path)})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "file_too_large"


def test_pdf_without_pypdf_says_so(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(documents, "_load_pypdf", lambda: None)
    path = folder / "report.pdf"
    path.write_bytes(b"%PDF-1.4 not really")

    result = _run("read_document", {"path": str(path)})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "pdf_unsupported"
    assert "pypdf" in str(result.message)


def test_a_broken_docx_is_reported_not_raised(folder: Path) -> None:
    path = folder / "broken.docx"
    _write_zip(path, {"word/styles.xml": f"{_XML_DECLARATION}<styles />"})

    result = _run("read_document", {"path": str(path)})

    assert result.ok is False
    assert result.error_code == "unreadable_document"


def test_a_path_outside_the_granted_folder_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(registry_module, "_WORKSPACE_ROOTS", [])
    shared = tmp_path / "shared"
    shared.mkdir()
    registry_module._grant_workspace(str(shared))
    secret = tmp_path / "secret.txt"
    secret.write_text("not for you", encoding="utf-8")

    result = _run("read_document", {"path": str(secret)})

    assert result.ok is False
    assert result.error_code == "path_outside_workspace"


def test_a_missing_file_is_reported(folder: Path) -> None:
    result = _run("read_document", {"path": str(folder / "gone.txt")})

    assert result.ok is False
    assert result.error_code == "not_a_file"


def test_identical_documents_compare_as_identical(folder: Path) -> None:
    body = "one\ntwo\nthree\n"
    left = folder / "left.txt"
    right = folder / "right.txt"
    left.write_text(body, encoding="utf-8")
    right.write_text(body, encoding="utf-8")

    result = _run("compare_documents", {"left": str(left), "right": str(right)})

    assert result.ok is True
    assert result.result["identical"] is True
    assert result.result["added"] == 0
    assert result.result["removed"] == 0
    assert result.result["changed"] == 0
    assert result.result["sample"] == []
    assert "identical" in str(result.result["summary"])


def test_comparison_counts_and_samples_changes(folder: Path) -> None:
    left = folder / "draft_v1.txt"
    right = folder / "draft_v2.txt"
    left.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    right.write_text("alpha\ndelta\ngamma\nomega\n", encoding="utf-8")

    result = _run("compare_documents", {"left": str(left), "right": str(right)})

    expected = {"added": 1, "removed": 0, "changed": 1}
    for key, value in expected.items():
        assert result.result[key] == value
    assert result.result["identical"] is False
    sample = result.result["sample"]
    assert [item["kind"] for item in sample] == ["changed", "added"]
    assert sample[0]["left"] == "beta"
    assert sample[0]["right"] == "delta"
    summary = str(result.result["summary"])
    assert summary.startswith("The two documents differ in 2 places:")


def test_comparison_reports_removals(folder: Path) -> None:
    left = folder / "old.txt"
    right = folder / "new.txt"
    left.write_text("one\ntwo\nthree\n", encoding="utf-8")
    right.write_text("one\nthree\n", encoding="utf-8")

    result = _run("compare_documents", {"left": str(left), "right": str(right)})

    assert result.result["removed"] == 1
    assert result.result["added"] == 0
    assert result.result["changed"] == 0
    assert result.result["sample"] == [{"kind": "removed", "left": "two", "right": ""}]


def test_comparison_sample_is_capped_but_counts_are_not(folder: Path) -> None:
    left = folder / "short.txt"
    right = folder / "long.txt"
    additions = ["new one", "new two", "new three"]
    max_changes = 2
    left.write_text("start\n", encoding="utf-8")
    right.write_text("start\n" + "\n".join(additions) + "\n", encoding="utf-8")

    result = _run(
        "compare_documents",
        {"left": str(left), "right": str(right), "max_changes": max_changes},
    )

    assert result.result["added"] == len(additions)
    assert len(result.result["sample"]) == max_changes


def test_comparison_names_the_side_that_failed(folder: Path) -> None:
    good = folder / "good.txt"
    good.write_text("content\n", encoding="utf-8")

    result = _run(
        "compare_documents",
        {"left": str(good), "right": str(folder / "missing.txt")},
    )

    assert result.ok is False
    assert result.error_code == "not_a_file"
    assert "right" in str(result.message)


def test_find_returns_matches_with_one_line_of_context(folder: Path) -> None:
    text = "The quick brown fox\nsecond line\nA FOX appears again\nlast line"
    path = folder / "story.txt"
    path.write_text(text, encoding="utf-8")
    expected_lines = [1, 3]

    result = _run("find_in_document", {"path": str(path), "query": "fox"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["count"] == len(expected_lines)
    matches = result.result["matches"]
    assert [match["line"] for match in matches] == expected_lines
    assert matches[0]["text"] == "The quick brown fox"
    assert matches[0]["before"] == ""
    assert matches[0]["after"] == "second line"
    assert matches[1]["before"] == "second line"


def test_find_without_matches_is_a_clean_done(folder: Path) -> None:
    path = folder / "story.txt"
    path.write_text("The quick brown fox\n", encoding="utf-8")

    result = _run("find_in_document", {"path": str(path), "query": "zebra"})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result["count"] == 0
    assert result.result["matches"] == []


def test_find_reads_office_documents_too(folder: Path) -> None:
    path = _docx(folder, [["Quarterly budget"], ["Second paragraph"]])

    result = _run("find_in_document", {"path": str(path), "query": "BUDGET"})

    assert result.ok is True
    assert result.result["count"] == 1
    assert result.result["matches"][0]["line"] == 1


def test_an_empty_query_asks(folder: Path) -> None:
    path = folder / "story.txt"
    path.write_text("anything\n", encoding="utf-8")

    result = _run("find_in_document", {"path": str(path), "query": "  "})

    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"


def test_register_declares_the_three_document_tools() -> None:
    registry = ToolRegistry()
    register(registry)

    definitions = {definition.id: definition for definition in registry.list_tools()}

    assert set(definitions) == {"read_document", "compare_documents", "find_in_document"}
    for definition in definitions.values():
        assert definition.risk_level == RiskLevel.LEVEL_1
        assert definition.permission_category == "files:read"
