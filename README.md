# textify

Best-effort text extraction and directory tree "txtification".

## Install

```bash
pip install textify
```

With optional extractors:

```bash
pip install 'textify[full]'
```

## Usage

CLI:

```bash
textify <src_dir> <dst_dir> [--overwrite]
```

Python:

```python
from pathlib import Path
from textify import txtify_tree

txtify_tree(Path("in"), Path("out"))
```
