# Paper-Code Sync

[![CI](https://github.com/pasha-cse2026/paper-code-sync/actions/workflows/ci.yml/badge.svg?branch=main&v=2)](https://github.com/pasha-cse2026/paper-code-sync/actions/workflows/ci.yml)
[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/pasha-cse2026/paper-code-sync/blob/main/examples/colab_demo.ipynb)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

**Click a figure, table, equation, reference, or numeric result in a compiled PDF and jump to the exact Python AST block that generated it — without rewriting your paper in Quarto or MyST.**

*For researchers and reviewers who already have a compiled PDF alongside an existing Python/Jupyter codebase and want post-hoc provenance auditing.*

<a href="recording_demo.gif"><img src="recording_demo.gif" alt="Paper-Code Sync Demo" width="720"></a>

### Inline `.py` / `.ipynb` Editing & Complete `artifacts_map.json` Export (`v0.2.1`)

<a href="edit-vid.gif"><img src="edit-vid.gif" alt="Paper-Code Sync Inline Editing and Export Demo" width="720"></a>

---

## Why Paper-Code Sync?

Most reproducibility tools require authoring your paper and code together from scratch. *Paper-Code Sync* is built for **post-hoc provenance auditing**: take an already-compiled LaTeX/camera-ready PDF alongside an existing multi-file `.py`/`.ipynb` codebase and inspect or bind which function, class, or notebook cell produced every claim, table, or plot.

| Tool | Workflow | Input Format | Target Navigation |
| :--- | :--- | :--- | :--- |
| **Paper-Code Sync** | **Post-hoc audit** | **Compiled `.pdf` + existing `.py`/`.ipynb`** | **PDF bounding box -> Python AST lines** |
| [SyncTeX](https://github.com/jlaurens/synctex) / [Sioyek](https://sioyek.info/) | Typesetting sync | `.tex` + compiled `.pdf` | PDF position -> LaTeX `.tex` line |
| [MyST Markdown](https://mystmd.org/) | Authoring-time | Markdown + notebooks | Web article / LaTeX export |
| [Quarto](https://quarto.org/) | Authoring-time | `.qmd` literate source | Inline code foldouts |
| [SourceBook](https://sourcebook.ai/) | RAG verification | PDFs + documents | Passage / claim ledger |
| [Open Paper](https://openpaper.ai/) | AI reading | PDFs | PDF -> AI chat & notes |

---

## Quickstart

```bash
git clone https://github.com/pasha-cse2026/paper-code-sync.git
cd paper-code-sync
pip install -e ".[dev]"
python paper_code_sync.py
```

Audit your own paper and codebase (optionally locking local file access with `--root`):

```bash
python paper_code_sync.py --pdf path/to/paper.pdf --code src/ experiments/analysis.ipynb --map examples/artifacts_map.json --root .
```

Run the test suite:

```bash
pytest -q
```

---

## Usage & Manual Artifact Binding

1. **Load Files:** Click **Load PDF** and **Load Code (.py/.ipynb)** in the top toolbar (or launch with `--pdf` and `--code`).
2. **Automatic Jump:** Click any detected overlay badge (`Figure 1`, `Table 1`, `Eq. (1)`, `[1]`, or numeric values like `94.2%`) in the left PDF pane to jump directly to the matching Python AST block on the right.
3. **Manual Click-to-Bind & Export:** Click any unlinked badge or word in the PDF pane to populate the **Manual Bind** bar, click the start and end lines in the code pane, and click **Bind & Save**. The viewer writes the link to `artifacts_map.json` and opens a live bottom JSON drawer containing the **complete resolved artifact map** with a one-click **Download JSON** button.
4. **Inline Code Editing (`.py` & `.ipynb`):** Click **Edit Code** in the right-hand code bar to edit Python scripts or Jupyter notebook code cells (`# %% [Cell N - code]`) inline with `Tab` indentation support, then click **Save & Re-index** to write changes back to disk (preserving `.ipynb` markdown cells and outputs) and refresh PDF links live.

---

## Mapping Format (`# @artifact:` & `artifacts_map.json`)

You can link artifacts without editing your code via `artifacts_map.json`, or optionally add deterministic comment tags in your Python source:

```python
# @artifact: Figure 1, Fig. 1
def plot_training_curve():
    ...
```

Manual bindings and external mappings follow the `artifacts_map.json` schema:

```json
{
  "artifacts": {
    "Method": {
      "file_path": "/path/to/experiment.py",
      "start_line": 8,
      "end_line": 10,
      "symbol": "manual_link"
    }
  }
}
```

---

## Limitations

- **Heuristic matching:** Untrimmed numeric or keyword matching can produce false positives when identical numbers appear across multiple functions; use `artifacts_map.json` or `# @artifact:` tags to disambiguate.
- **PDF text layout:** Complex multi-column layouts or scanned PDFs without embedded text layers may yield noisy word bounding boxes.
- **Single-file architecture:** Kept intentionally in a single `paper_code_sync.py` module so it runs in Google Colab or local environments with zero build steps.

---

## Security & Local-Only Notice

**WARNING — Local-Only Tool:** `paper_code_sync.py` has **no authentication** and exposes `/api/load_local`, `/api/upload`, `/api/manual_bind`, and `/api/save_code`, which read and write files on the host filesystem by design.

- Keep the default `--host 127.0.0.1` binding (or Colab's authenticated kernel port proxy).
- Pass `--root /path/to/workspace` to restrict `/api/load_local` to files inside that directory.
- Do not expose this server to the public internet without an authenticated reverse proxy.

---

## Citation & License

If you use *Paper-Code Sync* in your research or artifact-evaluation workflow, please cite [`CITATION.cff`](CITATION.cff). Released under the [MIT License](LICENSE).
