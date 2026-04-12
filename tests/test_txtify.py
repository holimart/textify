from __future__ import annotations

from pathlib import Path

import pytest

from textify.txtify import TxtifyOptions, extract_text_best_effort, is_textual_bytes, txtify_tree


def test_is_textual_bytes_basic() -> None:
    assert is_textual_bytes(b"")
    assert is_textual_bytes(b"hello\nworld\n")
    assert not is_textual_bytes(b"\x00\x01\x02\x03")


def test_txtify_tree_copies_text_regardless_of_extension(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    (src / "nested").mkdir(parents=True)
    (src / "nested" / "notes.bin").write_text("ahoj svete\n", encoding="utf-8")

    stats = txtify_tree(src, dst)

    assert stats.scanned_files == 1
    assert stats.copied_text_files == 1
    assert (dst / "nested" / "notes.bin").read_text(encoding="utf-8") == "ahoj svete\n"


def test_txtify_tree_extracts_binary_to_dot_txt(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    (src / "blob.dat").write_bytes(b"\x00\x01HELLO\x00WORLD\x02")

    stats = txtify_tree(src, dst)

    assert stats.scanned_files == 1
    assert stats.extracted_text_files == 1
    out = (dst / "blob.dat.txt").read_text(encoding="utf-8")
    assert "HELLO" in out
    assert "WORLD" in out


def test_txtify_tree_archives_are_treated_as_directories(tmp_path: Path) -> None:
    import zipfile

    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    z = src / "a.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("folder/hello.txt", "hi")
        zf.writestr("bin.dat", b"\x00HELLO\x00")

    stats = txtify_tree(src, dst, opts=TxtifyOptions(overwrite=True, cache=False))

    assert stats.containers_processed == 1
    # Archive is treated as directory named "a.zip".
    # Inner traversal writes outputs under that directory.
    assert (dst / "a.zip" / "folder" / "hello.txt").exists()
    assert (dst / "a.zip" / "folder" / "hello.txt").read_text(encoding="utf-8") == "hi"
    assert "HELLO" in (dst / "a.zip" / "bin.dat.txt").read_text(encoding="utf-8")


def test_txtify_tree_tsv_becomes_csv(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    (src / "t.tsv").write_text("a\tb\n1\t2\n", encoding="utf-8")

    stats = txtify_tree(src, dst, opts=TxtifyOptions(overwrite=True, cache=False))

    assert stats.extracted_table_files == 1
    assert (dst / "t.tsv.csv").read_text(encoding="utf-8") == "a,b\n1,2\n"


def test_dst_for_extracted_text_keeps_original_name(tmp_path: Path) -> None:
    # Behavior covered indirectly via binary extraction output naming.
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    (src / "c.dat").write_bytes(b"\x00HELLO\x00")
    txtify_tree(src, dst, opts=TxtifyOptions(overwrite=True, cache=False))
    assert (dst / "c.dat.txt").exists()


def test_extract_text_best_effort_pdf_text_layer_optional(tmp_path: Path) -> None:
    pytest.importorskip("reportlab")
    pytest.importorskip("pypdf")

    from reportlab.pdfgen import canvas  # type: ignore

    pdf = tmp_path / "t.pdf"
    c = canvas.Canvas(str(pdf))
    c.drawString(72, 720, "Hello PDF")
    c.save()

    text, method = extract_text_best_effort(pdf, opts=TxtifyOptions(cache=False))
    assert "Hello PDF" in text
    assert method.startswith("pdf:")


def test_extract_docx_optional(tmp_path: Path) -> None:
    docx = pytest.importorskip("docx")

    p = tmp_path / "t.docx"
    d = docx.Document()  # type: ignore
    d.add_paragraph("Hello DOCX")
    d.save(str(p))

    text, method = extract_text_best_effort(p, opts=TxtifyOptions(cache=False))
    assert "Hello DOCX" in text
    assert method in {"docx:python-docx", "office:soffice"}


def test_extract_xlsx_optional(tmp_path: Path) -> None:
    openpyxl = pytest.importorskip("openpyxl")

    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    p = src / "t.xlsx"
    wb = openpyxl.Workbook()  # type: ignore
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = "Hello"
    ws["B1"] = "XLSX"
    wb.save(str(p))

    stats = txtify_tree(src, dst, opts=TxtifyOptions(overwrite=True, cache=False))
    assert stats.extracted_table_files >= 1

    # openpyxl path emits one CSV per sheet (or ssconvert/soffice if present).
    out = dst / "t.xlsx--Sheet1.csv"
    if not out.exists():
        out = dst / "t.xlsx.csv"
    assert out.exists()
    csv_text = out.read_text(encoding="utf-8", errors="replace")
    assert "Hello" in csv_text
    assert "XLSX" in csv_text
