"""Best-effort text extraction and directory tree "txtification".

Key behaviors:
- Walk a source directory recursively and mirror structure in target.
- If a file is already textual (content sniff), copy as-is.
- Otherwise extract text and write `<original-name>.<ext>.txt`.
- Archives (.zip/.tar.* etc) are treated like subdirectories: extracted and traversed.
- Email (.eml) is treated like a subdirectory: body + attachments are traversed.
- Table sources (csv/tsv/xls/xlsx/ods/...) always produce table outputs (CSV).

Extraction is best-effort. Missing optional dependencies should degrade gracefully.
"""

from __future__ import annotations

import csv
import email
import fnmatch
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import threading
import time
import zipfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from email.message import Message
from email.policy import default
from pathlib import Path
from typing import cast

TEXT_SNIFF_BYTES = 64 * 1024
MIN_USEFUL_TEXT_CHARS = 40


@dataclass(frozen=True)
class TxtifyOptions:
    overwrite: bool = False
    keep_failed_marker: bool = True
    jobs: int = 1
    max_depth: int | None = None
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    skip_hidden: bool = True
    follow_symlinks: bool = False

    cache: bool = True
    cache_db_name: str = ".textify-cache.sqlite"

    # OCR
    ocr_lang: str = "ces+eng"
    ocr_preprocess: bool = True

    # PDF
    pdf_password: str | None = None

    # Reporting
    write_report: bool = True
    report_name: str = "textify-report.json"


@dataclass(frozen=True)
class TxtifyStats:
    scanned_files: int = 0
    copied_text_files: int = 0
    extracted_text_files: int = 0
    extracted_table_files: int = 0
    containers_processed: int = 0
    skipped_cached: int = 0
    failed_files: int = 0


class TxtifyError(RuntimeError):
    pass


def _has_command(cmd: str) -> bool:
    return shutil.which(cmd) is not None


def _run(
    cmd: list[str],
    *,
    input_bytes: bytes | None = None,
    timeout_s: float = 120.0,
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            cmd,
            check=False,
            input=input_bytes,
            capture_output=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as e:
        raise TxtifyError(f"Command timed out after {timeout_s}s: {' '.join(cmd)}") from e


def _read_prefix(path: Path, n: int = TEXT_SNIFF_BYTES) -> bytes:
    with path.open("rb") as f:
        return f.read(n)


def is_textual_bytes(data: bytes) -> bool:
    if not data:
        return True
    if b"\x00" in data:
        return False

    ctrl = 0
    printable = 0
    for b in data:
        if b in (9, 10, 13):
            printable += 1
            continue
        if 32 <= b <= 126 or b >= 128:
            printable += 1
        else:
            ctrl += 1

    total = len(data)
    if ctrl / total > 0.02:
        return False
    return printable / total > 0.8


def is_textual_file(path: Path) -> bool:
    try:
        prefix = _read_prefix(path)
    except OSError:
        return False
    return is_textual_bytes(prefix)


def _normalize_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _safe_relpath(path: Path, root: Path) -> Path:
    rel = path.relative_to(root)
    return Path(*[p for p in rel.parts if p not in ("", os.sep)])


def _is_hidden_path(rel: Path) -> bool:
    return any(part.startswith(".") for part in rel.parts)


def _match_globs(rel_posix: str, globs: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatch(rel_posix, g) for g in globs)


def _atomic_write_bytes(dst: Path, data: bytes) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=str(dst.parent), delete=False) as tf:
        tmp = Path(tf.name)
        tf.write(data)
        tf.flush()
        os.fsync(tf.fileno())
    tmp.replace(dst)


def _atomic_write_text(dst: Path, text: str) -> None:
    _atomic_write_bytes(dst, text.encode("utf-8", errors="replace"))


def _atomic_copy2(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=str(dst.parent), delete=False) as tf:
        tmp = Path(tf.name)
    try:
        shutil.copy2(src, tmp)
        tmp.replace(dst)
    finally:
        if tmp.exists():
            with suppress(OSError):
                tmp.unlink()


def _detect_mime_type(path: Path) -> str | None:
    if not _has_command("file"):
        return None
    cp = _run(["file", "--mime-type", "-b", str(path)], timeout_s=10.0)
    if cp.returncode != 0:
        return None
    return cp.stdout.decode("utf-8", errors="replace").strip() or None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class _Cache:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._lock = threading.Lock()
        # Used from worker threads when `jobs > 1`.
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cache (
              key TEXT PRIMARY KEY,
              size INTEGER NOT NULL,
              mtime_ns INTEGER NOT NULL,
              sha256 TEXT,
              kind TEXT,
              outputs_json TEXT,
              status TEXT
            )
            """
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get(self, key: str) -> tuple[int, int, str | None, str | None, str | None] | None:
        with self._lock:
            cur = self._conn.execute(
                "SELECT size, mtime_ns, sha256, status, outputs_json FROM cache WHERE key=?",
                (key,),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return int(row[0]), int(row[1]), row[2], row[3], row[4]

    def put(
        self,
        key: str,
        *,
        size: int,
        mtime_ns: int,
        sha256: str | None,
        kind: str,
        outputs: list[str],
        status: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cache(key,size,mtime_ns,sha256,kind,outputs_json,status)
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(key) DO UPDATE SET
                  size=excluded.size,
                  mtime_ns=excluded.mtime_ns,
                  sha256=excluded.sha256,
                  kind=excluded.kind,
                  outputs_json=excluded.outputs_json,
                  status=excluded.status
                """,
                (key, size, mtime_ns, sha256, kind, json.dumps(outputs), status),
            )
            self._conn.commit()


def _outputs_exist(dst_root: Path, outputs: list[str]) -> bool:
    return all((dst_root / Path(p)).exists() for p in outputs)


def _dst_for_extracted_text(dst_root: Path, rel_path: Path) -> Path:
    return dst_root / rel_path.parent / f"{rel_path.name}.txt"


def _dst_for_failed_marker(dst_root: Path, rel_path: Path) -> Path:
    return _dst_for_extracted_text(dst_root, rel_path).with_suffix(".txt.failed")


def _sanitize_filename(name: str) -> str:
    # Keep it simple and filesystem-safe.
    bad = {"/", "\\", "\x00"}
    out = "".join("_" if ch in bad else ch for ch in name)
    return out.strip() or "attachment"


def _html_to_text(html: str) -> str:
    # Prefer BeautifulSoup if available, else dumb-strip.
    try:
        from bs4 import BeautifulSoup  # type: ignore

        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        text = soup.get_text("\n")
        return _normalize_text(text)
    except Exception:
        # Fallback: very rough tag removal.
        import re

        text = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.IGNORECASE)
        text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text)
        return _normalize_text(text)


def _tesseract_ocr_file(
    path: Path,
    *,
    lang: str,
    psm: int | None = None,
    timeout_s: float = 60.0,
) -> str:
    cmd = ["tesseract", str(path), "stdout", "--dpi", "300"]
    if lang:
        cmd += ["-l", lang]
    if psm is not None:
        cmd += ["--psm", str(psm)]
    cp = _run(cmd, timeout_s=timeout_s)
    if cp.returncode != 0:
        # Retry with defaults (helps when lang packs are missing).
        cmd2 = ["tesseract", str(path), "stdout", "--dpi", "300"]
        if psm is not None:
            cmd2 += ["--psm", str(psm)]
        cp = _run(cmd2, timeout_s=timeout_s)
    if cp.returncode != 0:
        raise TxtifyError(cp.stderr.decode("utf-8", errors="replace").strip() or "tesseract failed")
    return cp.stdout.decode("utf-8", errors="replace")


def _score_ocr_text(text: str) -> int:
    t = text.strip()
    if not t:
        return 0

    alnum = sum(ch.isalnum() for ch in t)
    spaces = t.count(" ")
    base = alnum * 2 + spaces + len(t) // 2

    # Penalize highly repetitive "word salad".
    import re

    words = re.findall(r"[A-Za-z\u00C0-\u017F]{2,}", t)
    wc = len(words)
    if wc >= 40:
        uniq = len({w.lower() for w in words})
        uniq_ratio = uniq / wc
        short_ratio = sum(1 for w in words if len(w) <= 2) / wc
        if uniq_ratio < 0.45:
            base -= int((0.45 - uniq_ratio) * 5000)
        if short_ratio > 0.35:
            base -= int((short_ratio - 0.35) * 4000)

    # Boost for Czech diacritics presence.
    diacritics = sum(ch in "áčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ" for ch in t)
    base += min(800, diacritics * 20)

    return int(base)


def _ocr_quality(text: str) -> tuple[int, float]:
    """Return (score, letter_ratio)."""
    t = text.strip()
    if not t:
        return 0, 0.0
    total = len(t)
    letters = sum(ch.isalpha() for ch in t)
    return _score_ocr_text(t), letters / total


def _make_ocr_variants(src: Path, *, td: Path) -> list[tuple[Path, str]]:
    """Create a set of OCR-friendly variants.

    Returns list of (path, label). Always includes an "orig" variant.
    """
    variants: list[tuple[Path, str]] = []
    orig = td / "orig.png"
    if _has_command("convert"):
        # Normalize orientation if EXIF is present.
        # Avoid -trim here (can crop forms incorrectly).
        try:
            cp = _run(
                [
                    "convert",
                    str(src),
                    "-auto-orient",
                    # Downscale large images to keep OCR time bounded.
                    "-resize",
                    "3000x3000>",
                    str(orig),
                ],
                timeout_s=90.0,
            )
            if cp.returncode != 0 or not orig.exists():
                shutil.copy2(src, orig)
        except TxtifyError:
            shutil.copy2(src, orig)
    else:
        shutil.copy2(src, orig)
    variants.append((orig, "orig"))

    # For photographed documents, keeping color information sometimes helps.
    if _has_command("convert"):
        photo = td / "photo.png"
        try:
            cp = _run(
                [
                    "convert",
                    str(orig),
                    "-sharpen",
                    "0x1",
                    str(photo),
                ],
                timeout_s=30.0,
            )
            if cp.returncode == 0 and photo.exists():
                variants.append((photo, "photo"))
        except TxtifyError:
            pass

    if not _has_command("convert"):
        return variants

    def add(label: str, args: list[str]) -> None:
        out = td / f"{label}.png"
        try:
            cp = _run(["convert", str(orig)] + args + [str(out)], timeout_s=60.0)
            if cp.returncode == 0 and out.exists():
                variants.append((out, label))
        except TxtifyError:
            return

    # Low-contrast grayscale docs: keep a small, high-value set.
    # Works well for photographed/grayscaled statements.
    add(
        "scan_enh",
        [
            "-colorspace",
            "Gray",
            "-normalize",
            "-despeckle",
            "-sharpen",
            "0x2",
            "-contrast-stretch",
            "0x20%",
        ],
    )

    add("gray_autolevel", ["-colorspace", "Gray", "-auto-level", "-sigmoidal-contrast", "8x50%"])
    add(
        "thresh_adapt",
        [
            "-colorspace",
            "Gray",
            "-auto-level",
            "-sigmoidal-contrast",
            "8x50%",
            "-lat",
            "35x35+15%",
        ],
    )
    add(
        "up2x_adapt",
        [
            "-resize",
            "200%",
            "-colorspace",
            "Gray",
            "-auto-level",
            "-lat",
            "25x25+10%",
        ],
    )

    return variants


def _extract_image_text(path: Path, *, lang: str, preprocess: bool) -> tuple[str, str]:
    if not _has_command("tesseract"):
        raise TxtifyError("OCR requires the tesseract binary")

    best = ("", "img:ocr")
    best_score = -1

    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        variants = [(path, "orig")]
        if preprocess:
            variants = _make_ocr_variants(path, td=td_p)

        # Keep attempts bounded; OCR is expensive.
        # Include psm 4/11 because some scanned forms produce empty output otherwise.
        psms = [6, 4, 11, 3]
        angles = [0, 90, 270, 180]
        budget_s = 240.0
        start = time.monotonic()
        saw_any_success = False
        last_err: Exception | None = None

        # First try to detect large skew/rotation quickly.
        if preprocess and _has_command("convert"):
            try:
                quick = td_p / "quick.png"
                _run(
                    [
                        "convert",
                        str(path),
                        "-auto-orient",
                        "-resize",
                        "1200x1200>",
                        "-colorspace",
                        "Gray",
                        "-normalize",
                        "-deskew",
                        "40%",
                        str(quick),
                    ],
                    timeout_s=45.0,
                )
                variants = [(quick, "quick")] + variants
            except Exception:
                pass

        for vpath, vlabel in variants:
            for angle in angles:
                if time.monotonic() - start > budget_s:
                    break
                rot_path = vpath
                if angle != 0:
                    if not _has_command("convert"):
                        continue
                    rot_path = td_p / f"rot-{vlabel}-{angle}.png"
                    try:
                        cp = _run(
                            ["convert", str(vpath), "-rotate", str(angle), str(rot_path)],
                            timeout_s=60.0,
                        )
                        if cp.returncode != 0 or not rot_path.exists():
                            continue
                    except TxtifyError:
                        continue

                for psm in psms:
                    if time.monotonic() - start > budget_s:
                        break
                    try:
                        t = _tesseract_ocr_file(rot_path, lang=lang, psm=psm, timeout_s=60.0)
                    except Exception as e:
                        last_err = e
                        continue
                    saw_any_success = True
                    t = _normalize_text(t).strip()
                    score, lr = _ocr_quality(t)
                    if score > best_score:
                        best = (t, f"img:ocr:{vlabel}:rot:{angle}:psm:{psm}")
                        best_score = score

                    # Early exit only for clearly good OCR.
                    _s, _lr = _ocr_quality(best[0])
                    if len(best[0]) >= 800 and _lr >= 0.22 and _s >= 4500:
                        return best

        # If OCR "succeeded" but looks like garbage, try one heavier pass.
        score, lr = _ocr_quality(best[0])
        if preprocess and _has_command("convert") and (score < 400 or lr < 0.15):
            heavy = td_p / "heavy.png"
            try:
                _run(
                    [
                        "convert",
                        str(path),
                        "-auto-orient",
                        "-resize",
                        "2500x2500>",
                        "-colorspace",
                        "Gray",
                        "-auto-level",
                        "-sigmoidal-contrast",
                        "10x50%",
                        "-lat",
                        "45x45+15%",
                        "-unsharp",
                        "0x1",
                        str(heavy),
                    ],
                    timeout_s=90.0,
                )
                for angle in angles:
                    rot = heavy
                    if angle != 0:
                        rot2 = td_p / f"heavy-rot-{angle}.png"
                        try:
                            cp = _run(
                                ["convert", str(heavy), "-rotate", str(angle), str(rot2)],
                                timeout_s=60.0,
                            )
                            if cp.returncode != 0 or not rot2.exists():
                                continue
                        except TxtifyError:
                            continue
                        rot = rot2
                    try:
                        t2 = _tesseract_ocr_file(rot, lang=lang, psm=6, timeout_s=60.0)
                    except Exception:
                        continue
                    t2 = _normalize_text(t2).strip()
                    score2, _lr2 = _ocr_quality(t2)
                    if score2 > best_score:
                        best = (t2, f"img:ocr:heavy:rot:{angle}:psm:6")
                        best_score = score2
            except Exception:
                pass

        if not saw_any_success and last_err is not None:
            raise last_err

    return best


def _extract_pdf_text(path: Path, *, password: str | None) -> tuple[str | None, str]:
    if _has_command("pdftotext"):
        base = ["pdftotext", "-layout", "-nopgbrk"]
        if password:
            # Try both user and owner password flags.
            for flag in ("-upw", "-opw"):
                cp = _run(base + [flag, password, str(path), "-"], timeout_s=60.0)
                if cp.returncode == 0:
                    text = _normalize_text(cp.stdout.decode("utf-8", errors="replace")).strip()
                    if len(text) >= MIN_USEFUL_TEXT_CHARS:
                        return text, f"pdf:pdftotext:{flag}"
        cp = _run(base + [str(path), "-"], timeout_s=60.0)
        if cp.returncode == 0:
            text = _normalize_text(cp.stdout.decode("utf-8", errors="replace")).strip()
            if len(text) >= MIN_USEFUL_TEXT_CHARS:
                return text, "pdf:pdftotext"

    # Optional python libs.
    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(str(path))
        if password and getattr(reader, "is_encrypted", False):
            with suppress(Exception):
                reader.decrypt(password)
        parts: list[str] = []
        for page in reader.pages:
            t = page.extract_text() or ""
            if t:
                parts.append(t)
        text = _normalize_text("\n\n".join(parts)).strip()
        if len(text) >= MIN_USEFUL_TEXT_CHARS:
            return text, "pdf:pypdf"
    except Exception:
        pass

    try:
        import fitz  # type: ignore

        doc = fitz.open(str(path))
        parts = []
        for page in doc:
            parts.append(page.get_text("text"))
        text = _normalize_text("\n\n".join(parts)).strip()
        if len(text) >= MIN_USEFUL_TEXT_CHARS:
            return text, "pdf:pymupdf"
        return None, "pdf:need_ocr:pymupdf"
    except Exception:
        pass

    return None, "pdf:need_ocr"


def _extract_pdf_ocr(
    path: Path, *, lang: str, preprocess: bool, password: str | None
) -> tuple[str, str]:
    # Prefer poppler utilities.
    if _has_command("pdftoppm") and _has_command("tesseract"):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            out_prefix = str(td_p / "page")
            base = ["pdftoppm", "-r", "300", "-png"]
            if password:
                # Some poppler builds support -upw/-opw.
                tried = False
                for flag in ("-upw", "-opw"):
                    cp = _run(base + [flag, password, str(path), out_prefix], timeout_s=180.0)
                    tried = True
                    if cp.returncode == 0:
                        break
                else:
                    if tried:
                        cp = None
            else:
                cp = None

            if cp is None or cp.returncode != 0:
                cp2 = _run(base + [str(path), out_prefix], timeout_s=180.0)
                if cp2.returncode != 0:
                    raise TxtifyError(
                        cp2.stderr.decode("utf-8", errors="replace").strip() or "pdftoppm failed"
                    )

            parts: list[str] = []
            for img_path in sorted(td_p.glob("page-*.png")):
                t, _m = _extract_image_text(img_path, lang=lang, preprocess=preprocess)
                if t:
                    parts.append(t)
            return _normalize_text("\n\n".join(parts)).strip(), "pdf:ocr:pdftoppm+tesseract"

    # Python fallbacks, if present.
    try:
        import fitz
        from PIL import Image

        doc = fitz.open(str(path))
        parts2: list[str] = []
        for page in doc:
            pix = page.get_pixmap(dpi=250)
            img = Image.open(io.BytesIO(pix.tobytes("png")))
            # Save to tmp and reuse file-based OCR path.
            with tempfile.TemporaryDirectory() as td:
                p = Path(td) / "p.png"
                img.save(p, format="PNG")
                t, _m = _extract_image_text(p, lang=lang, preprocess=preprocess)
                if t:
                    parts2.append(t)
        return _normalize_text("\n\n".join(parts2)).strip(), "pdf:ocr:pymupdf"
    except Exception as e:
        raise TxtifyError("PDF appears scanned; OCR not available") from e


def _tsv_to_csv(text: str) -> str:
    # Minimal delimiter conversion.
    return _normalize_text(text).replace("\t", ",")


def _extract_table_csvs(
    path: Path,
    *,
    dst_dir: Path,
    base_name: str,
) -> tuple[list[Path], str]:
    """Return (written_paths, method). Always writes CSV(s)."""
    suffix = path.suffix.lower()

    if suffix == ".csv":
        # Already a table and already CSV.
        out = dst_dir / base_name
        _atomic_copy2(path, out)
        return [out], "table:csv:copy"

    if suffix == ".tsv":
        out = dst_dir / f"{base_name}.csv"
        txt = path.read_text(encoding="utf-8", errors="replace")
        _atomic_write_text(out, _tsv_to_csv(txt))
        return [out], "table:tsv:to_csv"

    # Prefer ssconvert for xls/xlsx/ods and multi-sheet export.
    if suffix in {".xls", ".xlsx", ".xlsm", ".ods"} and _has_command("ssconvert"):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            out_pat = td_p / "out.csv"
            cp = _run(
                [
                    "ssconvert",
                    "-S",
                    "-T",
                    "Gnumeric_stf:stf_csv",
                    str(path),
                    str(out_pat),
                ],
                timeout_s=120.0,
            )
            if cp.returncode == 0:
                produced = sorted(td_p.glob("out*.csv"))
                if produced:
                    outs: list[Path] = []
                    if len(produced) == 1:
                        out = dst_dir / f"{base_name}.csv"
                        _atomic_copy2(produced[0], out)
                        outs.append(out)
                    else:
                        for i, p in enumerate(produced, start=1):
                            out = dst_dir / f"{base_name}--sheet{i}.csv"
                            _atomic_copy2(p, out)
                            outs.append(out)
                    return outs, "table:ssconvert"

    # Fallbacks (xlsx/xlsm) via openpyxl: emit per sheet.
    if suffix in {".xlsx", ".xlsm"}:
        try:
            import openpyxl  # type: ignore[import-untyped]

            wb = openpyxl.load_workbook(str(path), data_only=True)
            outs2: list[Path] = []
            sheets = wb.worksheets
            for sheet in sheets:
                safe_sheet = _sanitize_filename(sheet.title)
                name = f"{base_name}.csv" if len(sheets) == 1 else f"{base_name}--{safe_sheet}.csv"
                out = dst_dir / name
                out.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    dir=str(out.parent), delete=False, mode="w", encoding="utf-8", newline=""
                ) as tf:
                    tmp = Path(tf.name)
                    w = csv.writer(tf)
                    for row in sheet.iter_rows(values_only=True):
                        w.writerow(["" if v is None else str(v) for v in row])
                tmp.replace(out)
                outs2.append(out)
            return outs2, "table:openpyxl"
        except Exception:
            pass

    # Last resort: LibreOffice -> csv (may be single sheet or weird).
    if suffix in {".xls", ".xlsx", ".xlsm", ".ods"} and _has_command("soffice"):
        with tempfile.TemporaryDirectory() as td:
            outdir = Path(td)
            cp = _run(
                [
                    "soffice",
                    "--headless",
                    "--convert-to",
                    "csv",
                    "--outdir",
                    str(outdir),
                    str(path),
                ],
                timeout_s=180.0,
            )
            if cp.returncode == 0:
                # LO uses stem.csv
                p = outdir / (path.stem + ".csv")
                if p.exists():
                    out = dst_dir / f"{base_name}.csv"
                    _atomic_copy2(p, out)
                    return [out], "table:soffice"

    raise TxtifyError(f"No table extractor available for {path.suffix}")


def _extract_docx_embedded_images(
    path: Path,
    *,
    lang: str,
    preprocess: bool,
) -> str:
    """OCR images embedded in a .docx (or .doc) file.

    .docx files are ZIP archives; images are stored under ``word/media/``.
    Each image is extracted to a temporary file, OCR'd, and the results
    concatenated.  Returns an empty string when no usable images are found
    or when tesseract is unavailable.
    """
    if not _has_command("tesseract"):
        return ""
    if not zipfile.is_zipfile(path):
        return ""

    IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif"}
    parts: list[str] = []

    try:
        with zipfile.ZipFile(path) as zf:
            media_entries = [
                info
                for info in zf.infolist()
                if info.filename.lower().startswith("word/media/")
                and not info.filename.endswith("/")
                and Path(info.filename).suffix.lower() in IMAGE_SUFFIXES
            ]
            if not media_entries:
                return ""

            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                for info in media_entries:
                    img_name = Path(info.filename).name
                    img_path = td_p / img_name
                    img_path.write_bytes(zf.read(info.filename))
                    try:
                        t, _ = _extract_image_text(img_path, lang=lang, preprocess=preprocess)
                        t = t.strip()
                        if len(t) >= MIN_USEFUL_TEXT_CHARS:
                            parts.append(t)
                    except Exception:
                        pass
    except Exception:
        return ""

    return _normalize_text("\n\n".join(parts))


def _extract_office_text(path: Path, *, opts: TxtifyOptions) -> tuple[str, str]:
    suffix = path.suffix.lower()

    if suffix in {".doc", ".docx", ".ppt", ".pptx", ".rtf", ".odt"} and _has_command("soffice"):
        with tempfile.TemporaryDirectory() as td:
            outdir = Path(td)
            cp = _run(
                [
                    "soffice",
                    "--headless",
                    "--convert-to",
                    "txt:Text",
                    "--outdir",
                    str(outdir),
                    str(path),
                ],
                timeout_s=180.0,
            )
            if cp.returncode == 0:
                out_txt = outdir / (path.stem + ".txt")
                if out_txt.exists():
                    text = _normalize_text(
                        out_txt.read_text(encoding="utf-8", errors="replace")
                    ).strip()
                    if suffix == ".docx":
                        img_text = _extract_docx_embedded_images(
                            path, lang=opts.ocr_lang, preprocess=opts.ocr_preprocess
                        )
                        if img_text:
                            text = (text + "\n\n[embedded images]\n" + img_text).strip()
                    if len(text) >= 1:
                        return text, "office:soffice"

    if suffix == ".doc" and _has_command("antiword"):
        cp = _run(["antiword", str(path)], timeout_s=60.0)
        text = _normalize_text(cp.stdout.decode("utf-8", errors="replace")).strip()
        if len(text) >= 1:
            return text, "doc:antiword"

    if suffix == ".docx":
        try:
            import docx  # type: ignore

            doc = docx.Document(str(path))
            parts: list[str] = []
            for p in doc.paragraphs:
                if p.text:
                    parts.append(p.text)
            text = _normalize_text("\n".join(parts)).strip()
            img_text = _extract_docx_embedded_images(
                path, lang=opts.ocr_lang, preprocess=opts.ocr_preprocess
            )
            if img_text:
                text = (text + "\n\n[embedded images]\n" + img_text).strip()
            return text, "docx:python-docx"
        except Exception:
            pass

    raise TxtifyError(f"No office extractor available for {path.suffix}")


def _extract_printable_strings(path: Path, min_len: int = 4) -> tuple[str, str]:
    data = path.read_bytes()
    out: list[str] = []
    buf = bytearray()

    def flush() -> None:
        nonlocal buf
        if len(buf) >= min_len:
            out.append(buf.decode("latin-1", errors="replace"))
        buf = bytearray()

    for b in data:
        if b in (9, 10, 13) or 32 <= b <= 126:
            buf.append(b)
        else:
            flush()
    flush()
    return _normalize_text("\n".join(out)).strip(), "bin:strings"


def extract_text_best_effort(path: Path, *, opts: TxtifyOptions) -> tuple[str, str]:
    suffix = path.suffix.lower()
    mime = _detect_mime_type(path)

    if suffix in {".html", ".htm"} or (mime == "text/html"):
        html = path.read_text(encoding="utf-8", errors="replace")
        return _html_to_text(html).strip(), "html"

    if suffix == ".pdf" or mime == "application/pdf":
        text, method = _extract_pdf_text(path, password=opts.pdf_password)
        if text is not None:
            return text, method
        return _extract_pdf_ocr(
            path, lang=opts.ocr_lang, preprocess=opts.ocr_preprocess, password=opts.pdf_password
        )

    if suffix in {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp"} or (mime or "").startswith(
        "image/"
    ):
        return _extract_image_text(path, lang=opts.ocr_lang, preprocess=opts.ocr_preprocess)

    if suffix in {".doc", ".docx", ".ppt", ".pptx", ".rtf", ".odt"}:
        return _extract_office_text(path, opts=opts)

    return _extract_printable_strings(path)


def _is_archive(path: Path, mime: str | None) -> bool:
    s = path.suffix.lower()
    if s in {".zip", ".7z"}:
        return True
    if s in {".tar", ".tgz", ".tbz", ".tbz2", ".txz"}:
        return True
    if s == ".gz" and path.name.lower().endswith(".tar.gz"):
        return True
    if s == ".bz2" and path.name.lower().endswith(".tar.bz2"):
        return True
    if s == ".xz" and path.name.lower().endswith(".tar.xz"):
        return True
    return mime in {"application/zip", "application/x-7z-compressed", "application/x-tar"}


def _safe_extract_zip(zf: zipfile.ZipFile, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for info in zf.infolist():
        name = info.filename
        if name.endswith("/"):
            continue
        # Prevent zip-slip.
        out = (dst / name).resolve()
        if not str(out).startswith(str(dst.resolve()) + os.sep):
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src:
            _atomic_write_bytes(out, src.read())


def _safe_extract_tar(tf: tarfile.TarFile, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    root = dst.resolve()
    for m in tf.getmembers():
        if not m.isfile():
            continue
        name = m.name
        out = (dst / name).resolve()
        if not str(out).startswith(str(root) + os.sep):
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        f = tf.extractfile(m)
        if f is None:
            continue
        _atomic_write_bytes(out, f.read())


@contextmanager
def _extract_archive_to_temp(path: Path) -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as td:
        tmp_root = Path(td)

        s = path.suffix.lower()
        if s == ".zip" or zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                _safe_extract_zip(zf, tmp_root)
            yield tmp_root
            return

        if tarfile.is_tarfile(path):
            with tarfile.open(path) as tf:
                _safe_extract_tar(tf, tmp_root)
            yield tmp_root
            return

        if s == ".7z" and _has_command("7z"):
            cp = _run(["7z", "x", "-y", f"-o{tmp_root}", str(path)], timeout_s=300.0)
            if cp.returncode != 0:
                raise TxtifyError(
                    cp.stderr.decode("utf-8", errors="replace").strip() or "7z failed"
                )
            yield tmp_root
            return

        raise TxtifyError(f"Unsupported archive format: {path.name}")


def _parse_eml(path: Path) -> Message:
    data = path.read_bytes()
    return email.message_from_bytes(data, policy=default)


def _eml_body_text(msg: Message) -> tuple[str, str]:
    # Prefer text/plain; else convert html.
    parts = list(msg.walk()) if msg.is_multipart() else [msg]

    def decode_text_part(p: Message) -> str | None:
        if p.get_content_maintype() != "text":
            return None
        payload = p.get_payload(decode=True)
        if not isinstance(payload, (bytes, bytearray)):
            return None
        charset = p.get_content_charset() or "utf-8"
        return bytes(payload).decode(charset, errors="replace")

    for p in parts:
        if p.get_content_maintype() == "text" and p.get_content_subtype() == "plain":
            t = decode_text_part(p)
            if t is not None:
                return t, "eml:text/plain"

    for p in parts:
        if p.get_content_maintype() == "text" and p.get_content_subtype() == "html":
            t = decode_text_part(p)
            if t is not None:
                return _html_to_text(t), "eml:text/html"

    return "", "eml:empty"


def _eml_attachments(msg: Message) -> Iterator[tuple[str, bytes]]:
    for part in msg.walk():
        if part.get_content_disposition() != "attachment":
            continue
        filename = part.get_filename() or "attachment"
        payload_any = part.get_payload(decode=True)
        payload = cast(bytes | None, payload_any)
        if payload:
            yield filename, payload


def _is_table_source(path: Path, mime: str | None) -> bool:
    s = path.suffix.lower()
    if s in {".csv", ".tsv", ".xls", ".xlsx", ".xlsm", ".ods"}:
        return True
    return mime in {
        "text/csv",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.oasis.opendocument.spreadsheet",
    }


def iter_files(root: Path, *, follow_symlinks: bool) -> Iterable[Path]:
    for p in root.rglob("*"):
        try:
            if p.is_symlink() and not follow_symlinks:
                continue
            if p.is_file():
                yield p
        except OSError:
            continue


def _process_one_file(
    *,
    src: Path,
    src_root: Path,
    dst_root: Path,
    rel: Path,
    opts: TxtifyOptions,
    cache: _Cache | None,
    failures: list[dict[str, str]],
    failures_lock: threading.Lock,
) -> tuple[int, int, int, int, int, int]:
    """Return deltas: scanned,copied,ex_text,ex_table,skipped_cached,failed"""
    scanned = 1
    copied = ex_text = ex_table = skipped = failed = 0

    rel_posix = rel.as_posix()
    if opts.skip_hidden and _is_hidden_path(rel):
        return 0, 0, 0, 0, 0, 0
    if opts.include and not _match_globs(rel_posix, opts.include):
        return 0, 0, 0, 0, 0, 0
    if opts.exclude and _match_globs(rel_posix, opts.exclude):
        return 0, 0, 0, 0, 0, 0

    try:
        st = src.stat()
    except OSError as e:
        with failures_lock:
            failures.append({"path": rel_posix, "error": f"stat: {e}"})
        return scanned, 0, 0, 0, 0, 1

    mime = _detect_mime_type(src)
    kind = "file"
    outputs: list[Path] = []

    cache_key = rel_posix
    if cache is not None and opts.cache and not opts.overwrite:
        row = cache.get(cache_key)
        if row is not None:
            size0, mtime0, _sha, status, outputs_json = row
            if size0 == st.st_size and mtime0 == st.st_mtime_ns and status == "ok" and outputs_json:
                try:
                    outs = json.loads(outputs_json)
                except Exception:
                    outs = None
                if (
                    isinstance(outs, list)
                    and all(isinstance(x, str) for x in outs)
                    and _outputs_exist(dst_root, outs)
                ):
                    skipped += 1
                    return scanned, 0, 0, 0, skipped, 0

    # Containers handled by caller (archives/eml).
    if _is_archive(src, mime) or src.suffix.lower() == ".eml":
        return scanned, 0, 0, 0, 0, 0

    try:
        dst_dir = dst_root / rel.parent
        base_name = rel.name

        if _is_table_source(src, mime):
            written, method = _extract_table_csvs(src, dst_dir=dst_dir, base_name=base_name)
            outputs.extend(written)
            kind = method
            ex_table += len(written)
        else:
            # Trust text/* mime even when sniffing is pessimistic.
            if (mime or "").startswith("text/") or is_textual_file(src):
                dst = dst_root / rel
                if dst.exists() and not opts.overwrite:
                    pass
                else:
                    _atomic_copy2(src, dst)
                outputs.append(dst)
                copied += 1
                kind = "text:copy"
            else:
                text, method = extract_text_best_effort(src, opts=opts)
                dst_txt = _dst_for_extracted_text(dst_root, rel)
                if dst_txt.exists() and not opts.overwrite:
                    pass
                else:
                    _atomic_write_text(dst_txt, text)
                outputs.append(dst_txt)
                ex_text += 1
                kind = method

        # Clear failed marker if success.
        marker = _dst_for_failed_marker(dst_root, rel)
        if marker.exists():
            with suppress(OSError):
                marker.unlink()

        if cache is not None and opts.cache:
            cache.put(
                cache_key,
                size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                sha256=None,
                kind=kind,
                outputs=[str(p.relative_to(dst_root)) for p in outputs],
                status="ok",
            )

    except Exception as e:
        failed += 1
        if opts.keep_failed_marker:
            marker = _dst_for_failed_marker(dst_root, rel)
            marker.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(marker, f"FAILED: {src}\n{type(e).__name__}: {e}\n")
        with failures_lock:
            failures.append({"path": rel_posix, "error": f"{type(e).__name__}: {e}"})
        if cache is not None and opts.cache:
            cache.put(
                cache_key,
                size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                sha256=None,
                kind="error",
                outputs=[],
                status="failed",
            )

    return scanned, copied, ex_text, ex_table, skipped, failed


def txtify_tree(
    src_root: Path,
    dst_root: Path,
    *,
    opts: TxtifyOptions | None = None,
) -> TxtifyStats:
    if opts is None:
        opts = TxtifyOptions()
    if not src_root.exists() or not src_root.is_dir():
        raise TxtifyError(f"Source directory not found: {src_root}")

    dst_root.mkdir(parents=True, exist_ok=True)
    cache = _Cache(dst_root / opts.cache_db_name) if opts.cache else None
    failures: list[dict[str, str]] = []
    failures_lock = threading.Lock()

    scanned = copied = ex_text = ex_table = containers = skipped = failed = 0

    # First pass: handle containers (archives + eml) deterministically.
    # We still include them in scan count.
    for src in iter_files(src_root, follow_symlinks=opts.follow_symlinks):
        rel = _safe_relpath(src, src_root)
        if opts.max_depth is not None and len(rel.parts) > opts.max_depth:
            continue
        if opts.skip_hidden and _is_hidden_path(rel):
            continue
        rel_posix = rel.as_posix()
        if opts.include and not _match_globs(rel_posix, opts.include):
            continue
        if opts.exclude and _match_globs(rel_posix, opts.exclude):
            continue

        mime = _detect_mime_type(src)
        if _is_archive(src, mime):
            scanned += 1
            containers += 1
            # Treat archive like a directory named `<archive-file>`.
            dst_as_dir = dst_root / rel
            try:
                with _extract_archive_to_temp(src) as tmp:
                    txtify_tree(tmp, dst_as_dir, opts=opts)
            except Exception as e:
                failed += 1
                failures.append({"path": rel_posix, "error": f"archive: {type(e).__name__}: {e}"})
            continue

        if src.suffix.lower() == ".eml":
            scanned += 1
            containers += 1
            dst_as_dir = dst_root / rel
            try:
                msg = _parse_eml(src)
                body, _m = _eml_body_text(msg)
                _atomic_write_text(dst_as_dir / "body.txt", _normalize_text(body).strip())
                att_dir = dst_as_dir / "attachments"
                for filename, payload in _eml_attachments(msg):
                    name = _sanitize_filename(filename)
                    (att_dir / name).parent.mkdir(parents=True, exist_ok=True)
                    _atomic_write_bytes(att_dir / name, payload)
                # Now txtify attachments as if directory.
                if att_dir.exists():
                    txtify_tree(att_dir, att_dir, opts=opts)
            except Exception as e:
                failed += 1
                failures.append({"path": rel_posix, "error": f"eml: {type(e).__name__}: {e}"})
            continue

    # Second pass: regular files, optionally parallel.
    files: list[tuple[Path, Path]] = []
    for src in iter_files(src_root, follow_symlinks=opts.follow_symlinks):
        rel = _safe_relpath(src, src_root)
        if opts.max_depth is not None and len(rel.parts) > opts.max_depth:
            continue
        mime = _detect_mime_type(src)
        if _is_archive(src, mime) or src.suffix.lower() == ".eml":
            continue
        files.append((src, rel))

    if opts.jobs <= 1:
        for src, rel in files:
            d = _process_one_file(
                src=src,
                src_root=src_root,
                dst_root=dst_root,
                rel=rel,
                opts=opts,
                cache=cache,
                failures=failures,
                failures_lock=failures_lock,
            )
            scanned += d[0]
            copied += d[1]
            ex_text += d[2]
            ex_table += d[3]
            skipped += d[4]
            failed += d[5]
    else:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        with ThreadPoolExecutor(max_workers=opts.jobs) as ex:
            futs = [
                ex.submit(
                    _process_one_file,
                    src=src,
                    src_root=src_root,
                    dst_root=dst_root,
                    rel=rel,
                    opts=opts,
                    cache=cache,
                    failures=failures,
                    failures_lock=failures_lock,
                )
                for src, rel in files
            ]
            for fut in as_completed(futs):
                d = fut.result()
                scanned += d[0]
                copied += d[1]
                ex_text += d[2]
                ex_table += d[3]
                skipped += d[4]
                failed += d[5]

    if cache is not None:
        cache.close()

    if opts.write_report:
        report = {
            "src_root": str(src_root),
            "dst_root": str(dst_root),
            "stats": {
                "scanned_files": scanned,
                "copied_text_files": copied,
                "extracted_text_files": ex_text,
                "extracted_table_files": ex_table,
                "containers_processed": containers,
                "skipped_cached": skipped,
                "failed_files": failed,
            },
            "failures": failures,
        }
        with suppress(Exception):
            _atomic_write_text(
                dst_root / opts.report_name, json.dumps(report, ensure_ascii=True, indent=2)
            )

    return TxtifyStats(
        scanned_files=scanned,
        copied_text_files=copied,
        extracted_text_files=ex_text,
        extracted_table_files=ex_table,
        containers_processed=containers,
        skipped_cached=skipped,
        failed_files=failed,
    )
