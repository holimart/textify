from __future__ import annotations

import argparse
import sys
from pathlib import Path

from textify.txtify import TxtifyError, TxtifyOptions, txtify_tree


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Txtify a directory tree")
    p.add_argument("src", type=Path, help="Source directory")
    p.add_argument("dst", type=Path, help="Destination directory")
    p.add_argument("--overwrite", action="store_true", help="Overwrite existing outputs")
    p.add_argument("--jobs", type=int, default=1, help="Parallel jobs for non-container files")
    p.add_argument("--max-depth", type=int, default=None, help="Limit recursion depth")
    p.add_argument("--include", action="append", default=[], help="Glob to include (repeatable)")
    p.add_argument("--exclude", action="append", default=[], help="Glob to exclude (repeatable)")
    p.add_argument("--no-hidden", action="store_true", help="Do not skip hidden files")
    p.add_argument("--follow-symlinks", action="store_true", help="Follow symlinks")
    p.add_argument("--no-cache", action="store_true", help="Disable cache")
    p.add_argument("--pdf-password", default=None, help="PDF password (if needed)")
    p.add_argument("--ocr-lang", default="ces+eng", help="Tesseract languages (e.g. ces+eng)")
    p.add_argument(
        "--no-ocr-preprocess",
        action="store_true",
        help="Disable OCR preprocessing",
    )
    args = p.parse_args(argv)

    try:
        opts = TxtifyOptions(
            overwrite=bool(args.overwrite),
            jobs=max(1, int(args.jobs)),
            max_depth=args.max_depth,
            include=tuple(args.include),
            exclude=tuple(args.exclude),
            skip_hidden=not bool(args.no_hidden),
            follow_symlinks=bool(args.follow_symlinks),
            cache=not bool(args.no_cache),
            pdf_password=args.pdf_password,
            ocr_lang=args.ocr_lang,
            ocr_preprocess=not bool(args.no_ocr_preprocess),
        )
        stats = txtify_tree(args.src, args.dst, opts=opts)
    except TxtifyError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    print("Txtify complete")
    print(f"Scanned:   {stats.scanned_files}")
    print(f"Copied:    {stats.copied_text_files}")
    print(f"Extracted (text):  {stats.extracted_text_files}")
    print(f"Extracted (table): {stats.extracted_table_files}")
    print(f"Containers: {stats.containers_processed}")
    print(f"Cached:    {stats.skipped_cached}")
    print(f"Failed:    {stats.failed_files}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
