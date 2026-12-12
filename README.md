# Paper-Code Sync
[![CI](https://github.com/pasha-cse2026/paper-code-sync/actions/workflows/ci.yml/badge.svg)](https://github.com/pasha-cse2026/paper-code-sync/actions/workflows/ci.yml)
[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/pasha-cse2026/paper-code-sync/blob/v0.1.0/examples/colab_demo.ipynb)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/)

**Click a figure, table, equation, reference, or numeric result in a compiled PDF and jump to the exact Python AST block that generated it — without rewriting your paper in Quarto or MyST.**

## Why Paper-Code Sync?

![Paper-Code Sync Demo](recording_demo.gif)


Most reproducibility tools require authoring your paper and code together from scratch. **Paper-Code Sync** is built for **post-hoc provenance auditing**: take an already-compiled LaTeX/camera-ready PDF alongside an existing multi-file Python/Jupyter codebase and inspect which function, class, or notebook cell produced every claim, table, or plot.

| Tool | Workflow | Input Format | Target Navigation |
| :--- | :--- | :--- | :--- |
| **Paper-Code Sync** | **Post-hoc audit** | **Compiled `.pdf` + existing `.py` / `.ipynb`** | **PDF bounding box -> Python AST lines** |
| [SyncTeX](https://github.com/jlaurens/synctex) / [Sioyek](https://github.com/ahrm/sioyek) | Typesetting sync | `.tex` + compiled `.pdf` | PDF position -> LaTeX `.tex` line |
| [MyST Markdown](https://github.com/jupyter-book/mystmd) | Authoring-time | Markdown + notebooks | Web article / LaTeX export |
| [Quarto](https://github.com/quarto-dev/quarto-cli) | Authoring-time | `.qmd` literate source | Inline code foldouts |
| [SourceBook](https://github.com/abundantbeing/sourcebook) | RAG verification | PDFs + documents | Passage / claim ledger |
| [Open Paper](https://github.com/khoj-ai/openpaper) | AI reading | PDFs | PDF -> AI chat & notes |

## Quickstart

```bash
git clone https://github.com/pasha-cse2026/paper-code-sync.git
cd paper-code-sync
pip install -r requirements.txt
python paper_code_sync.py
```

Audit your own paper and codebase (optionally locking local file access with `--root`):
```bash
python paper_code_sync.py --pdf path/to/paper.pdf --code src/ experiments/analysis.ipynb --map examples/artifacts_map.json --root .
```

## Security & Local-Only Notice

> **WARNING — Local-Only Tool:**
> `paper_code_sync.py` has **no authentication** and exposes `/api/load_local` and `/api/upload`, which read and write files on the host filesystem by design.
> - Keep the default `--host 127.0.0.1` binding (or Colab's authenticated kernel port proxy).
> - Pass `--root /path/to/workspace` to restrict `/api/load_local` to files inside that directory.
> - Do not expose this server to the public internet without an authenticated reverse proxy.

## License

[MIT](LICENSE)
