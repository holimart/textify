"""Public API for textify."""

from textify.txtify import (
    TxtifyError,
    TxtifyOptions,
    TxtifyStats,
    extract_text_best_effort,
    is_textual_bytes,
    is_textual_file,
    txtify_tree,
)

__all__ = [
    "TxtifyError",
    "TxtifyOptions",
    "TxtifyStats",
    "extract_text_best_effort",
    "is_textual_file",
    "is_textual_bytes",
    "txtify_tree",
]
