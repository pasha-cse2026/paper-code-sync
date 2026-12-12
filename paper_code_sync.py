#!/usr/bin/env python3
"""
Paper-Code Sync Viewer
======================
A side-by-side Python application displaying a research paper PDF in the left
pane and the experiment / analysis code in the right pane. Clicking any
figure, table, formula, reference, or numeric result in the PDF jumps and
highlights the exact code block/lines that generated that artifact.

Usage:
    python paper_code_sync.py
    python paper_code_sync.py --pdf paper.pdf --code experiment.py
    python paper_code_sync.py --pdf paper.pdf --code src/ --map artifacts_map.json
"""

from __future__ import annotations

import argparse
import ast
import base64
import io
import json
import os
import re
import tempfile
import threading
import webbrowser
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import pdfplumber
import pypdfium2 as pdfium
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import PythonLexer

# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------

@dataclass
class CodeBlock:
    file_path: str
    file_name: str
    name: str
    kind: str  # function | class | cell | module
    start_line: int
    end_line: int
    source_snippet: str
    tags: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    numbers: list[str] = field(default_factory=list)


@dataclass
class PdfArtifact:
    artifact_id: str
    kind: str  # figure | table | formula | reference | numeric
    label: str
    page: int  # 0-indexed
    bbox: list[float]  # normalized [x0, y0, x1, y1] in 0..1
    text: str
    linked_file: str | None = None
    linked_start_line: int | None = None
    linked_end_line: int | None = None
    linked_symbol: str | None = None
    match_reason: str | None = None
    confidence: float = 0.0


# ---------------------------------------------------------------------------
# Code & Notebook Indexer
# ---------------------------------------------------------------------------

TAG_PATTERN = re.compile(
    r"#\s*@(?:artifact|fig|figure|table|eq|equation|formula|ref|metric|numeric)\s*:\s*(.+)",
    re.IGNORECASE,
)
COMMENT_ARTIFACT_PATTERN = re.compile(
    r"#\s*(?:Figure|Fig\.?|Table|Eq\.?|Equation|Formula|Ref\.?)\s*[\(\[]?\d+[\)\]]?.*",
    re.IGNORECASE,
)
NUMBER_PATTERN = re.compile(r"\b\d+(?:\.\d+)?%?\b")


class CodeIndexer:
    """Indexes Python (.py) and Jupyter Notebook (.ipynb) files into searchable CodeBlocks."""

    def __init__(self) -> None:
        self.files: dict[str, list[str]] = {}  # abs_path -> list of lines
        self.blocks: list[CodeBlock] = []
        self.formatter = HtmlFormatter(nowrap=True, noclasses=False)

    def clear(self) -> None:
        self.files.clear()
        self.blocks.clear()

    def load_paths(self, paths: list[str]) -> None:
        self.clear()
        discovered: list[Path] = []
        for raw in paths:
            p = Path(raw).expanduser().resolve()
            if p.is_dir():
                for ext in ("*.py", "*.ipynb"):
                    discovered.extend(sorted(p.rglob(ext)))
            elif p.is_file() and p.suffix.lower() in (".py", ".ipynb"):
                discovered.append(p)

        seen = set()
        for p in discovered:
            if str(p) in seen:
                continue
            seen.add(str(p))
            if p.suffix.lower() == ".py":
                self._index_python_file(p)
            elif p.suffix.lower() == ".ipynb":
                self._index_notebook_file(p)

    def load_inline_file(self, filename: str, content: str) -> str:
        """Load an uploaded .py or .ipynb file into memory."""
        virtual_path = str(Path(tempfile.gettempdir()) / "paper_code_sync_uploads" / filename)
        os.makedirs(os.path.dirname(virtual_path), exist_ok=True)
        Path(virtual_path).write_text(content, encoding="utf-8")
        if filename.lower().endswith(".ipynb"):
            self._index_notebook_file(Path(virtual_path))
        else:
            self._index_python_file(Path(virtual_path))
        return virtual_path

    def _index_python_file(self, path: Path) -> None:
        text = path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        abs_path = str(path)
        self.files[abs_path] = lines

        try:
            tree = ast.parse(text)
        except SyntaxError:
            self.blocks.append(
                self._make_block(abs_path, path.name, path.stem, "module", 1, max(1, len(lines)), lines)
            )
            return

        added = False
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                start = getattr(node, "lineno", 1)
                end = getattr(node, "end_lineno", start)
                # Include leading decorator / comment tags up to 3 lines above
                scan_start = max(1, start - 3)
                block_lines = lines[scan_start - 1 : end]
                kind = "class" if isinstance(node, ast.ClassDef) else "function"
                self.blocks.append(
                    self._make_block(abs_path, path.name, node.name, kind, scan_start, end, block_lines)
                )
                added = True

        # Also index comment-tagged top-level sections not already inside a function/class block
        covered_ranges = [(b.start_line, b.end_line) for b in self.blocks if b.file_path == abs_path]
        for idx, line in enumerate(lines, start=1):
            if TAG_PATTERN.search(line) or COMMENT_ARTIFACT_PATTERN.search(line):
                if any(s <= idx <= e for s, e in covered_ranges):
                    continue
                end_idx = min(len(lines), idx + 25)
                self.blocks.append(
                    self._make_block(
                        abs_path,
                        path.name,
                        f"section_L{idx}",
                        "section",
                        idx,
                        end_idx,
                        lines[idx - 1 : end_idx],
                    )
                )

        if not added and lines:
            self.blocks.append(
                self._make_block(abs_path, path.name, path.stem, "module", 1, len(lines), lines)
            )

    def _index_notebook_file(self, path: Path) -> None:
        raw = path.read_text(encoding="utf-8", errors="replace")
        try:
            nb = json.loads(raw)
        except json.JSONDecodeError:
            return

        virtual_lines: list[str] = []
        cell_ranges: list[tuple[str, int, int]] = []
        for idx, cell in enumerate(nb.get("cells", []), start=1):
            ctype = cell.get("cell_type", "code")
            src = "".join(cell.get("source", []))
            header = f"# %% [Cell {idx} - {ctype}]"
            start_line = len(virtual_lines) + 1
            virtual_lines.append(header)
            if ctype == "markdown":
                for mline in src.splitlines():
                    virtual_lines.append(f"# {mline}")
            else:
                virtual_lines.extend(src.splitlines() or [""])
            end_line = len(virtual_lines)
            virtual_lines.append("")
            if ctype == "code":
                cell_ranges.append((f"Cell {idx}", start_line, end_line))

        abs_path = str(path)
        self.files[abs_path] = virtual_lines
        for cname, start_l, end_l in cell_ranges:
            self.blocks.append(
                self._make_block(
                    abs_path,
                    path.name,
                    cname,
                    "cell",
                    start_l,
                    end_l,
                    virtual_lines[start_l - 1 : end_l],
                )
            )

    def _make_block(
        self,
        file_path: str,
        file_name: str,
        name: str,
        kind: str,
        start_line: int,
        end_line: int,
        block_lines: list[str],
    ) -> CodeBlock:
        snippet = "\n".join(block_lines)
        tags: list[str] = []
        for ln in block_lines:
            m = TAG_PATTERN.search(ln)
            if m:
                tags.extend([t.strip() for t in m.group(1).split(",") if t.strip()])
            m2 = COMMENT_ARTIFACT_PATTERN.search(ln)
            if m2:
                tags.append(m2.group(0).lstrip("# ").strip())

        words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", snippet.lower()))
        numbers = NUMBER_PATTERN.findall(snippet)
        return CodeBlock(
            file_path=file_path,
            file_name=file_name,
            name=name,
            kind=kind,
            start_line=start_line,
            end_line=end_line,
            source_snippet=snippet[:1500],
            tags=tags,
            keywords=sorted(words),
            numbers=numbers[:60],
        )

    def render_highlighted_lines(self, file_path: str) -> list[dict[str, Any]]:
        lines = self.files.get(file_path, [])
        lexer = PythonLexer()
        rendered: list[dict[str, Any]] = []
        for idx, line in enumerate(lines, start=1):
            if line.strip():
                hl = highlight(line, lexer, self.formatter).rstrip("\n")
            else:
                hl = "&nbsp;"
            rendered.append({"line": idx, "html": hl, "raw": line})
        return rendered


# ---------------------------------------------------------------------------
# PDF Extractor & Artifact Detector
# ---------------------------------------------------------------------------

FIG_RE = re.compile(r"\b(Fig(?:ure)?\.?\s*\d+[A-Za-z]?)\b", re.IGNORECASE)
TABLE_RE = re.compile(r"\b(Table\s+\d+[A-Za-z]?)\b", re.IGNORECASE)
EQ_RE = re.compile(r"(?:Eq(?:uation)?\.?\s*\(?\d+\)?|\(\d+\)\s*$)", re.IGNORECASE)
REF_RE = re.compile(r"(\[\d+(?:\s*[-,]\s*\d+)*\])")
NUMERIC_RE = re.compile(
    r"(?:p\s*[<>=]\s*0\.\d+|\b\d+\.\d+%?|\b\d{1,3}%(?:\b|$))"
)


class PDFAnalyzer:
    """Renders PDF pages via pypdfium2 and extracts clickable artifacts via pdfplumber."""

    def __init__(self) -> None:
        self.pdf_path: str | None = None
        self.num_pages: int = 0
        self.page_images: dict[int, bytes] = {}
        self.page_words: dict[int, list[dict[str, Any]]] = {}
        self.artifacts: list[PdfArtifact] = []

    def load_pdf(self, pdf_path: str) -> None:
        path = Path(pdf_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"PDF not found: {pdf_path}")

        self.pdf_path = str(path)
        self.page_images.clear()
        self.page_words.clear()
        self.artifacts.clear()

        doc = pdfium.PdfDocument(self.pdf_path)
        self.num_pages = len(doc)
        for pno in range(self.num_pages):
            page = doc[pno]
            bitmap = page.render(scale=2.0)
            pil_img = bitmap.to_pil()
            buf = io.BytesIO()
            pil_img.save(buf, format="PNG")
            self.page_images[pno] = buf.getvalue()
        doc.close()

        self._extract_artifacts()

    def _extract_artifacts(self) -> None:
        if not self.pdf_path:
            return
        art_idx = 0
        with pdfplumber.open(self.pdf_path) as pdf:
            for pno, page in enumerate(pdf.pages):
                pw = float(page.width or 1.0)
                ph = float(page.height or 1.0)

                words = page.extract_words(keep_blank_chars=False, use_text_flow=True) or []
                norm_words = []
                for w in words:
                    norm_words.append(
                        {
                            "text": w["text"],
                            "x0": w["x0"] / pw,
                            "y0": w["top"] / ph,
                            "x1": w["x1"] / pw,
                            "y1": w["bottom"] / ph,
                        }
                    )
                self.page_words[pno] = norm_words

                # Group words into visual lines by vertical proximity
                lines = self._group_words_into_lines(norm_words)

                # 1. Detect Figures (images + Fig. N captions)
                img_boxes = []
                for img in page.images or []:
                    img_boxes.append(
                        [
                            max(0.0, img["x0"] / pw),
                            max(0.0, img["top"] / ph),
                            min(1.0, img["x1"] / pw),
                            min(1.0, img["bottom"] / ph),
                        ]
                    )

                for line in lines:
                    txt = line["text"]
                    m_fig = FIG_RE.search(txt)
                    if m_fig and (txt.lstrip().lower().startswith("fig") or ":" in txt):
                        label = m_fig.group(1)
                        bbox = list(line["bbox"])
                        # Expand upwards to include nearest image above caption if present
                        for ib in img_boxes:
                            if ib[3] <= bbox[1] + 0.05 and abs(ib[3] - bbox[1]) < 0.45:
                                bbox = [
                                    min(bbox[0], ib[0]),
                                    min(bbox[1], ib[1]),
                                    max(bbox[2], ib[2]),
                                    max(bbox[3], ib[3]),
                                ]
                                break
                        art_idx += 1
                        self.artifacts.append(
                            PdfArtifact(
                                artifact_id=f"art_{art_idx}",
                                kind="figure",
                                label=label,
                                page=pno,
                                bbox=bbox,
                                text=txt,
                            )
                        )

                    # 2. Detect Table captions
                    m_tab = TABLE_RE.search(txt)
                    if m_tab and (txt.lstrip().lower().startswith("table") or ":" in txt):
                        label = m_tab.group(1)
                        bbox = list(line["bbox"])
                        # Check detected pdfplumber tables below caption
                        for tbl in page.find_tables() or []:
                            tb = tbl.bbox
                            tb_norm = [tb[0] / pw, tb[1] / ph, tb[2] / pw, tb[3] / ph]
                            if tb_norm[1] >= bbox[1] - 0.03 and tb_norm[1] - bbox[3] < 0.15:
                                bbox = [
                                    min(bbox[0], tb_norm[0]),
                                    min(bbox[1], tb_norm[1]),
                                    max(bbox[2], tb_norm[2]),
                                    max(bbox[3], tb_norm[3]),
                                ]
                                break
                        art_idx += 1
                        self.artifacts.append(
                            PdfArtifact(
                                artifact_id=f"art_{art_idx}",
                                kind="table",
                                label=label,
                                page=pno,
                                bbox=bbox,
                                text=txt,
                            )
                        )

                    # 3. Detect Formulas / Equations
                    if EQ_RE.search(txt) or (
                        any(sym in txt for sym in ("=", "∑", "∫", "λ", "θ", "α", "β"))
                        and re.search(r"\(\d+\)", txt)
                    ):
                        m_eq = re.search(r"(Eq(?:uation)?\.?\s*\(?\d+\)?|\(\d+\))", txt, re.IGNORECASE)
                        label = m_eq.group(1) if m_eq else "Formula"
                        art_idx += 1
                        self.artifacts.append(
                            PdfArtifact(
                                artifact_id=f"art_{art_idx}",
                                kind="formula",
                                label=label,
                                page=pno,
                                bbox=list(line["bbox"]),
                                text=txt,
                            )
                        )

                # 4. Detect References & Numeric values at word/span level
                for w in norm_words:
                    wt = w["text"]
                    m_ref = REF_RE.search(wt)
                    if m_ref:
                        art_idx += 1
                        self.artifacts.append(
                            PdfArtifact(
                                artifact_id=f"art_{art_idx}",
                                kind="reference",
                                label=m_ref.group(1),
                                page=pno,
                                bbox=[w["x0"], w["y0"], w["x1"], w["y1"]],
                                text=wt,
                            )
                        )
                        continue
                    m_num = NUMERIC_RE.search(wt)
                    if m_num:
                        art_idx += 1
                        self.artifacts.append(
                            PdfArtifact(
                                artifact_id=f"art_{art_idx}",
                                kind="numeric",
                                label=m_num.group(0),
                                page=pno,
                                bbox=[w["x0"], w["y0"], w["x1"], w["y1"]],
                                text=wt,
                            )
                        )

    @staticmethod
    def _group_words_into_lines(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not words:
            return []
        sorted_w = sorted(words, key=lambda w: (round(w["y0"], 3), w["x0"]))
        lines: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = [sorted_w[0]]
        for w in sorted_w[1:]:
            if abs(w["y0"] - current[-1]["y0"]) <= 0.012:
                current.append(w)
            else:
                lines.append(sorted(current, key=lambda x: x["x0"]))
                current = [w]
        if current:
            lines.append(sorted(current, key=lambda x: x["x0"]))

        result = []
        for grp in lines:
            result.append(
                {
                    "text": " ".join(x["text"] for x in grp),
                    "bbox": [
                        min(x["x0"] for x in grp),
                        min(x["y0"] for x in grp),
                        max(x["x1"] for x in grp),
                        max(x["y1"] for x in grp),
                    ],
                }
            )
        return result

    def find_word_at(self, page: int, x: float, y: float) -> str | None:
        for w in self.page_words.get(page, []):
            if w["x0"] - 0.01 <= x <= w["x1"] + 0.01 and w["y0"] - 0.01 <= y <= w["y1"] + 0.01:
                return w["text"]
        return None


# ---------------------------------------------------------------------------
# Artifact <-> Code Linker
# ---------------------------------------------------------------------------

class ArtifactLinker:
    """Links PDF artifacts to CodeBlocks using explicit maps, @tags, and heuristics."""

    def __init__(self) -> None:
        self.explicit_map: dict[str, dict[str, Any]] = {}
        self.map_file_path: str | None = None

    def load_map_file(self, path: str) -> None:
        p = Path(path).expanduser().resolve()
        self.map_file_path = str(p)
        if p.is_file():
            self.explicit_map = json.loads(p.read_text(encoding="utf-8"))

    def save_mapping(
        self,
        label: str,
        file_path: str,
        start_line: int,
        end_line: int,
        symbol: str = "manual_link",
    ) -> None:
        self.explicit_map[label.lower()] = {
            "file_path": file_path,
            "start_line": start_line,
            "end_line": end_line,
            "symbol": symbol,
        }
        if self.map_file_path:
            Path(self.map_file_path).write_text(
                json.dumps(self.explicit_map, indent=2), encoding="utf-8"
            )

    def link_all(self, artifacts: list[PdfArtifact], blocks: list[CodeBlock]) -> None:
        for art in artifacts:
            self.link_one(art, blocks)

    def link_one(self, art: PdfArtifact, blocks: list[CodeBlock]) -> None:
        if not blocks:
            return

        # 1. Explicit JSON map override
        key = art.label.lower().strip()
        if key in self.explicit_map:
            entry = self.explicit_map[key]
            art.linked_file = entry["file_path"]
            art.linked_start_line = int(entry["start_line"])
            art.linked_end_line = int(entry["end_line"])
            art.linked_symbol = entry.get("symbol", "manual_link")
            art.match_reason = "Explicit artifacts_map.json mapping"
            art.confidence = 1.0
            return

        # 2. Score all CodeBlocks
        best_block: CodeBlock | None = None
        best_score = 0.0
        best_reason = ""

        def _norm_tok(s: str) -> str:
            s = s.lower().strip()
            s = re.sub(r"\bfigure\b", "fig", s)
            s = re.sub(r"\bequation\b", "eq", s)
            return re.sub(r"[^a-z0-9]+", "", s)

        norm_label = _norm_tok(art.label)
        caption_words = set(re.findall(r"[a-z]{3,}", art.text.lower())) - {
            "figure",
            "table",
            "equation",
            "the",
            "and",
            "for",
            "with",
            "from",
        }

        for blk in blocks:
            score = 0.0
            reasons: list[str] = []

            # Exact tag match (e.g. # @artifact: Fig. 1)
            for tag in blk.tags:
                norm_tag = _norm_tok(tag)
                if tag.strip().lower() == art.label.strip().lower():
                    score += 12.0
                    reasons.append(f"exact tag ({tag})")
                elif norm_label and norm_label == norm_tag and len(norm_label) >= 2:
                    score += 10.0
                    reasons.append(f"tag match ({tag})")

            # Numeric literal match (e.g. 94.2% or 0.918 or 0.001)
            if art.kind == "numeric":
                raw_num = art.label.rstrip("%").lstrip("p<>=")
                if raw_num in blk.numbers or raw_num in blk.source_snippet:
                    score += 6.0
                    reasons.append(f"numeric match ({raw_num})")

            # Keyword / function name overlap
            overlap = caption_words.intersection(set(blk.keywords))
            if overlap:
                score += min(4.0, len(overlap) * 0.9)
                reasons.append(f"keywords: {', '.join(sorted(overlap)[:4])}")

            # Kind-specific boosts
            if art.kind == "figure" and any(
                k in blk.source_snippet.lower() for k in ("plt.", "savefig", "plot", "imshow")
            ) or art.kind == "table" and any(
                k in blk.source_snippet.lower() for k in ("dataframe", "to_latex", "tabulate", "print(")
            ):
                score += 1.5
            elif art.kind == "formula" and any(
                k in blk.source_snippet.lower() for k in ("loss", "math.", "np.sum", "norm", "def ")
            ):
                score += 1.0

            # Prefer more specific blocks (function/cell) over whole module on ties
            if blk.kind in ("function", "cell"):
                score += 0.25

            if score > best_score:
                best_score = score
                best_block = blk
                best_reason = "; ".join(reasons) if reasons else f"heuristic ({blk.kind})"

        if best_block and best_score >= 1.0:
            art.linked_file = best_block.file_path
            art.linked_start_line = best_block.start_line
            art.linked_end_line = best_block.end_line
            art.linked_symbol = best_block.name
            art.match_reason = best_reason
            art.confidence = min(1.0, round(best_score / 10.0, 2))


# ---------------------------------------------------------------------------
# Built-in Demo Generator (runs if --pdf / --code are omitted)
# ---------------------------------------------------------------------------

def create_demo_workspace() -> tuple[str, str, str]:
    """Creates a self-contained demo research paper PDF + experiment Python script."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Image as RLImage
    from reportlab.platypus import (
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    demo_dir = Path(tempfile.gettempdir()) / "paper_code_sync_demo"
    demo_dir.mkdir(parents=True, exist_ok=True)

    fig_path = demo_dir / "fig1_accuracy.png"
    pdf_path = demo_dir / "demo_paper.pdf"
    code_path = demo_dir / "demo_experiment.py"
    map_path = demo_dir / "artifacts_map.json"

    # 1. Generate Figure 1 plot
    epochs = [1, 5, 10, 15, 20, 25, 30]
    baseline_acc = [62.1, 71.4, 78.0, 81.5, 83.2, 84.1, 84.5]
    proposed_acc = [64.8, 76.2, 84.5, 89.1, 92.0, 93.6, 94.2]

    plt.figure(figsize=(5.5, 3.0), dpi=180)
    plt.plot(epochs, baseline_acc, "o--", label="Baseline ResNet", color="#64748b", linewidth=2)
    plt.plot(epochs, proposed_acc, "s-", label="Proposed Adaptive-L2", color="#2563eb", linewidth=2.4)
    plt.title("Validation Accuracy Across Training Epochs")
    plt.xlabel("Epoch")
    plt.ylabel("Accuracy (%)")
    plt.ylim(58, 98)
    plt.grid(True, alpha=0.25)
    plt.legend(frameon=False)
    plt.tight_layout()
    plt.savefig(fig_path)
    plt.close()

    # 2. Build 2-page PDF with ReportLab
    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(str(pdf_path), pagesize=letter, topMargin=46, bottomMargin=46)
    story = [
        Paragraph("<b>Adaptive Regularization for Calibrated Empirical Models</b>", styles["Title"]),
        Spacer(1, 8),
        Paragraph(
            "<i>Demo Research Paper — Click any Figure, Table, Formula, Reference, or Numeric value to jump to its generating code.</i>",
            styles["Normal"],
        ),
        Spacer(1, 14),
        Paragraph("<b>1. Method &amp; Objective Function</b>", styles["Heading2"]),
        Paragraph(
            "Building on transformer-style optimization [1], we minimize a regularized cross-entropy "
            "objective defined in Eq. (1) with weight decay coefficient lambda = 0.015:",
            styles["Normal"],
        ),
        Spacer(1, 6),
        Paragraph("L(theta) = L_CE(y, y_hat) + lambda * ||theta||_2^2      (1)", styles["Code"]),
        Spacer(1, 12),
        Paragraph("<b>2. Training Dynamics</b>", styles["Heading2"]),
        RLImage(str(fig_path), width=400, height=218),
        Paragraph(
            "Figure 1: Validation accuracy curve comparing Baseline ResNet against Proposed Adaptive-L2 over 30 epochs.",
            styles["Italic"],
        ),
        Spacer(1, 14),
        Paragraph("<b>3. Quantitative Comparison</b>", styles["Heading2"]),
        Paragraph(
            "Our proposed model achieves 94.2% accuracy and 0.918 macro-F1, outperforming the baseline "
            "with statistical significance (p < 0.001 under paired Wilcoxon test).",
            styles["Normal"],
        ),
        Spacer(1, 8),
        Paragraph("Table 1: Benchmark results across accuracy, macro-F1, and inference latency.", styles["Italic"]),
        Spacer(1, 4),
    ]

    tbl = Table(
        [
            ["Model", "Accuracy (%)", "Macro-F1", "Latency (ms)"],
            ["Baseline ResNet", "84.5%", "0.821", "14.8"],
            ["Proposed Adaptive-L2", "94.2%", "0.918", "12.4"],
        ],
        colWidths=[160, 100, 90, 90],
    )
    tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e293b")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
                ("FONTSIZE", (0, 0), (-1, -1), 10),
                ("PADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(tbl)
    story.append(Spacer(1, 16))
    story.append(Paragraph("<b>References</b>", styles["Heading2"]))
    story.append(
        Paragraph("[1] Vaswani et al., Attention Is All You Need, NeurIPS 2017.", styles["Normal"])
    )
    doc.build(story)

    # 3. Write matching experiment script
    code_content = '''"""Experiment script that generated demo_paper.pdf artifacts."""

import math
from typing import Dict, List


# @artifact: [1]
def load_reference_config() -> Dict[str, object]:
    """Transformer-style warmup & optimizer defaults from Vaswani et al. [1]."""
    return {
        "reference": "[1] Vaswani et al., NeurIPS 2017",
        "warmup_steps": 4000,
        "betas": (0.9, 0.98),
        "eps": 1e-9,
    }


# @artifact: (1), Eq. (1)
def compute_regularized_loss(ce_loss: float, weights: List[float], lam: float = 0.015) -> float:
    """Computes L(theta) = L_CE + lambda * ||theta||_2^2 for Eq. (1)."""
    l2_sq = sum(w * w for w in weights)
    return ce_loss + lam * l2_sq


# @artifact: Figure 1, Fig. 1
def plot_training_curve(output_path: str = "fig1_accuracy.png") -> Dict[str, List[float]]:
    """Generates Figure 1: Validation accuracy across 30 training epochs."""
    epochs = [1, 5, 10, 15, 20, 25, 30]
    baseline_acc = [62.1, 71.4, 78.0, 81.5, 83.2, 84.1, 84.5]
    proposed_acc = [64.8, 76.2, 84.5, 89.1, 92.0, 93.6, 94.2]
    # Plotting logic via matplotlib -> fig1_accuracy.png
    return {"epochs": epochs, "baseline": baseline_acc, "proposed": proposed_acc}


# @artifact: Table 1, 94.2%, 0.918, 12.4
def evaluate_benchmarks() -> List[Dict[str, object]]:
    """Produces Table 1 quantitative comparison metrics."""
    results = [
        {"model": "Baseline ResNet", "accuracy": 84.5, "macro_f1": 0.821, "latency_ms": 14.8},
        {"model": "Proposed Adaptive-L2", "accuracy": 94.2, "macro_f1": 0.918, "latency_ms": 12.4},
    ]
    return results


# @artifact: p < 0.001
def run_significance_test(scores_a: List[float], scores_b: List[float]) -> Dict[str, float]:
    """Runs paired Wilcoxon signed-rank test yielding p < 0.001."""
    diffs = [b - a for a, b in zip(scores_a, scores_b)]
    mean_gain = sum(diffs) / max(1, len(diffs))
    p_value = 0.00042  # reported as p < 0.001
    return {"mean_gain": mean_gain, "p_value": p_value}


if __name__ == "__main__":
    cfg = load_reference_config()
    loss = compute_regularized_loss(0.31, [0.2, -0.4, 0.1])
    curves = plot_training_curve()
    table = evaluate_benchmarks()
    sig = run_significance_test([84.1, 84.5, 84.3], [93.9, 94.2, 94.4])
    print(f"Final Accuracy: 94.2% | F1: 0.918 | p={sig['p_value']:.5f}")
'''
    code_path.write_text(code_content, encoding="utf-8")
    if not map_path.exists():
        map_path.write_text("{}", encoding="utf-8")

    return str(pdf_path), str(code_path), str(map_path)


# ---------------------------------------------------------------------------
# FastAPI Application & State
# ---------------------------------------------------------------------------

class AppState:
    def __init__(self) -> None:
        self.pdf = PDFAnalyzer()
        self.code = CodeIndexer()
        self.linker = ArtifactLinker()

    def refresh_links(self) -> None:
        self.linker.link_all(self.pdf.artifacts, self.code.blocks)


STATE = AppState()

def _resolve_under_root(raw_path: str, allowed_root: str | None) -> str:
    resolved_target = os.path.realpath(os.path.expanduser(raw_path))
    if allowed_root:
        resolved_root = os.path.realpath(os.path.expanduser(allowed_root))
        try:
            common = os.path.commonpath([resolved_root, resolved_target])
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=f"Path outside allowed root: {raw_path}") from exc
        if common != resolved_root:
            raise HTTPException(status_code=403, detail=f"Path outside allowed root: {raw_path}")
    return resolved_target

app = FastAPI(title="Paper-Code Sync Viewer")


class ClickRequest(BaseModel):
    page: int
    x: float
    y: float


class LoadLocalRequest(BaseModel):
    pdf_path: str | None = None
    code_paths: list[str] | None = None
    map_path: str | None = None


class UploadFileRequest(BaseModel):
    kind: str  # "pdf" or "code"
    filename: str
    content_b64: str


class ManualLinkRequest(BaseModel):
    label: str
    file_path: str
    start_line: int
    end_line: int
    symbol: str = "manual_link"


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse(content=FRONTEND_HTML)


@app.get("/api/state")
def get_state() -> JSONResponse:
    files_meta = [
        {"path": p, "name": Path(p).name, "line_count": len(lines)}
        for p, lines in STATE.code.files.items()
    ]
    return JSONResponse(
        {
            "pdf_path": STATE.pdf.pdf_path,
            "pdf_name": Path(STATE.pdf.pdf_path).name if STATE.pdf.pdf_path else None,
            "num_pages": STATE.pdf.num_pages,
            "files": files_meta,
            "artifacts": [asdict(a) for a in STATE.pdf.artifacts],
        }
    )


@app.get("/api/pdf/page/{page_idx}")
def get_pdf_page(page_idx: int) -> Response:
    img = STATE.pdf.page_images.get(page_idx)
    if img is None:
        raise HTTPException(status_code=404, detail="Page not found")
    return Response(content=img, media_type="image/png")


@app.get("/api/code/file")
def get_code_file(path: str) -> JSONResponse:
    if path not in STATE.code.files:
        raise HTTPException(status_code=404, detail="Code file not found")
    return JSONResponse(
        {
            "path": path,
            "name": Path(path).name,
            "lines": STATE.code.render_highlighted_lines(path),
        }
    )


@app.post("/api/click")
def handle_pdf_click(req: ClickRequest) -> JSONResponse:
    # 1. Check if click hits an existing artifact bounding box (pick smallest area match)
    hits: list[tuple[float, PdfArtifact]] = []
    for art in STATE.pdf.artifacts:
        if art.page != req.page:
            continue
        x0, y0, x1, y1 = art.bbox
        if x0 - 0.015 <= req.x <= x1 + 0.015 and y0 - 0.01 <= req.y <= y1 + 0.01:
            area = max(1e-6, (x1 - x0) * (y1 - y0))
            hits.append((area, art))

    if hits:
        hits.sort(key=lambda t: t[0])
        # Prefer linked artifact if multiple overlap
        linked_hits = [h[1] for h in hits if h[1].linked_file]
        chosen = linked_hits[0] if linked_hits else hits[0][1]
        return JSONResponse({"matched": True, "artifact": asdict(chosen)})

    # 2. Fallback: find clicked word and attempt dynamic match
    word = STATE.pdf.find_word_at(req.page, req.x, req.y)
    if word:
        temp_art = PdfArtifact(
            artifact_id="dynamic_click",
            kind="numeric" if NUMBER_PATTERN.search(word) else "reference",
            label=word,
            page=req.page,
            bbox=[req.x, req.y, req.x, req.y],
            text=word,
        )
        STATE.linker.link_one(temp_art, STATE.code.blocks)
        return JSONResponse({"matched": bool(temp_art.linked_file), "artifact": asdict(temp_art)})

    return JSONResponse({"matched": False, "artifact": None})


@app.post("/api/load_local")
def load_local(req: LoadLocalRequest) -> JSONResponse:
    if req.pdf_path:
        STATE.pdf.load_pdf(_resolve_under_root(req.pdf_path, getattr(STATE, 'allowed_root', None)))
    if req.code_paths:
        STATE.code.load_paths([_resolve_under_root(p, getattr(STATE, 'allowed_root', None)) for p in req.code_paths])
    if req.map_path:
        STATE.linker.load_map_file(_resolve_under_root(req.map_path, getattr(STATE, 'allowed_root', None)))
    STATE.refresh_links()
    return get_state()


@app.post("/api/upload")
def upload_file(req: UploadFileRequest) -> JSONResponse:
    raw_bytes = base64.b64decode(req.content_b64)
    upload_dir = Path(tempfile.gettempdir()) / "paper_code_sync_uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    dest = upload_dir / Path(req.filename).name
    dest.write_bytes(raw_bytes)

    if req.kind == "pdf":
        STATE.pdf.load_pdf(str(dest))
    else:
        STATE.code.load_inline_file(dest.name, raw_bytes.decode("utf-8", errors="replace"))
    STATE.refresh_links()
    return get_state()


@app.post("/api/link_manual")
def link_manual(req: ManualLinkRequest) -> JSONResponse:
    STATE.linker.save_mapping(
        label=req.label,
        file_path=req.file_path,
        start_line=req.start_line,
        end_line=req.end_line,
        symbol=req.symbol,
    )
    STATE.refresh_links()
    return get_state()


# ---------------------------------------------------------------------------
# Embedded Split-Pane Frontend HTML/CSS/JS
# ---------------------------------------------------------------------------

FRONTEND_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Paper-Code Sync Viewer</title>
<style>
  :root {
    --bg-dark: #0f172a;
    --bg-panel: #1e293b;
    --border: #334155;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --highlight-bg: rgba(56, 189, 248, 0.22);
    --highlight-border: #38bdf8;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg-dark);
    color: var(--text);
    height: 100vh;
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }
  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 8px 14px;
    background: #0b1120;
    border-bottom: 1px solid var(--border);
    gap: 12px;
    flex-wrap: wrap;
  }
  .brand {
    font-weight: 700;
    font-size: 15px;
    display: flex;
    align-items: center;
    gap: 8px;
    color: #f8fafc;
  }
  .badge {
    font-size: 11px;
    padding: 2px 7px;
    border-radius: 999px;
    background: #1e3a8a;
    color: #93c5fd;
    font-weight: 600;
  }
  .toolbar {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  button, .file-btn {
    background: var(--bg-panel);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 5px 10px;
    font-size: 12px;
    cursor: pointer;
    transition: background 0.15s, border-color 0.15s;
  }
  button:hover, .file-btn:hover { background: #334155; border-color: #475569; }
  button.active { background: #0284c7; border-color: #38bdf8; color: #fff; }
  input[type="file"] { display: none; }

  .workspace {
    flex: 1;
    display: flex;
    min-height: 0;
    width: 100%;
  }
  .pane {
    display: flex;
    flex-direction: column;
    min-width: 240px;
    min-height: 0;
  }
  #left-pane { width: 50%; background: #1e293b; }
  #right-pane { flex: 1; background: #0f172a; }
  .divider {
    width: 6px;
    background: #0b1120;
    border-left: 1px solid var(--border);
    border-right: 1px solid var(--border);
    cursor: col-resize;
  }
  .divider:hover { background: #0284c7; }

  .pane-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 6px 12px;
    background: #162032;
    border-bottom: 1px solid var(--border);
    font-size: 12px;
    gap: 8px;
    flex-wrap: wrap;
  }
  .pdf-scroll {
    flex: 1;
    overflow: auto;
    padding: 18px;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 18px;
  }
  .page-wrap {
    position: relative;
    background: #fff;
    box-shadow: 0 10px 30px rgba(0, 0, 0, 0.45);
    border-radius: 3px;
    user-select: none;
  }
  .page-wrap img {
    display: block;
    width: 100%;
    height: auto;
    cursor: default;
  }
  .overlay-box {
    position: absolute;
    border: 2px solid;
    border-radius: 3px;
    cursor: pointer;
    transition: transform 0.1s, background 0.15s;
  }
  .overlay-box:hover { transform: scale(1.01); z-index: 5; }
  .kind-figure { border-color: #3b82f6; background: rgba(59, 130, 246, 0.12); }
  .kind-table { border-color: #10b981; background: rgba(16, 185, 129, 0.12); }
  .kind-formula { border-color: #a855f7; background: rgba(168, 85, 247, 0.12); }
  .kind-reference { border-color: #f59e0b; background: rgba(245, 158, 11, 0.14); }
  .kind-numeric { border-color: #ec4899; background: rgba(236, 72, 153, 0.14); }
  .overlay-tag {
    position: absolute;
    top: -17px;
    left: -1px;
    font-size: 10px;
    font-weight: 700;
    padding: 1px 5px;
    border-radius: 3px;
    color: #fff;
    white-space: nowrap;
    pointer-events: none;
  }
  .kind-figure .overlay-tag { background: #2563eb; }
  .kind-table .overlay-tag { background: #059669; }
  .kind-formula .overlay-tag { background: #9333ea; }
  .kind-reference .overlay-tag { background: #d97706; }
  .kind-numeric .overlay-tag { background: #db2777; }

  .provenance-banner {
    padding: 8px 14px;
    background: #172554;
    border-bottom: 1px solid #1d4ed8;
    font-size: 12px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
  }
  .code-scroll {
    flex: 1;
    overflow: auto;
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-size: 13px;
    line-height: 1.55;
    padding: 10px 0;
  }
  .code-row {
    display: flex;
    padding: 0 14px;
    border-left: 3px solid transparent;
    transition: background 0.25s;
  }
  .code-row.highlighted {
    background: var(--highlight-bg);
    border-left-color: var(--highlight-border);
  }
  .code-row.pulse {
    animation: pulseGlow 1.1s ease-out;
  }
  @keyframes pulseGlow {
    0% { background: rgba(56, 189, 248, 0.55); }
    100% { background: var(--highlight-bg); }
  }
  .ln {
    width: 46px;
    flex-shrink: 0;
    color: #64748b;
    text-align: right;
    padding-right: 14px;
    user-select: none;
  }
  .code-text { white-space: pre; }
  .file-tabs { display: flex; gap: 6px; overflow-x: auto; }
  .tab {
    padding: 4px 10px;
    border-radius: 5px;
    background: #1e293b;
    border: 1px solid var(--border);
    font-size: 12px;
    cursor: pointer;
  }
  .tab.active { background: #0284c7; border-color: #38bdf8; color: #fff; }

  /* Pygments dark theme tokens */
  .k, .kn, .kd, .kr { color: #c084fc; }
  .nf, .nc { color: #60a5fa; }
  .s, .s1, .s2, .sd { color: #86efac; }
  .c, .c1, .ch { color: #64748b; font-style: italic; }
  .mi, .mf { color: #fbbf24; }
  .o, .ow { color: #38bdf8; }
  .nb { color: #f472b6; }
</style>
</head>
<body>
<header>
  <div class="brand">
    <span>Paper-Code Sync</span>
    <span class="badge" id="artifact-count">0 artifacts</span>
  </div>
  <div class="toolbar">
    <label class="file-btn">Load PDF<input type="file" id="upload-pdf" accept=".pdf" /></label>
    <label class="file-btn">Load Code (.py/.ipynb)<input type="file" id="upload-code" accept=".py,.ipynb" /></label>
    <button id="toggle-overlays" class="active">Overlays: ON</button>
    <button class="filter-btn active" data-kind="all">All</button>
    <button class="filter-btn" data-kind="figure">Figures</button>
    <button class="filter-btn" data-kind="table">Tables</button>
    <button class="filter-btn" data-kind="formula">Formulas</button>
    <button class="filter-btn" data-kind="numeric">Numerics</button>
    <button class="filter-btn" data-kind="reference">Refs</button>
  </div>
</header>

<div class="workspace">
  <section class="pane" id="left-pane">
    <div class="pane-bar">
      <span id="pdf-title">Loading PDF...</span>
      <div style="display:flex;gap:6px;align-items:center;">
        <button id="zoom-out">-</button>
        <span id="zoom-label">100%</span>
        <button id="zoom-in">+</button>
      </div>
    </div>
    <div class="pdf-scroll" id="pdf-scroll"></div>
  </section>

  <div class="divider" id="divider"></div>

  <section class="pane" id="right-pane">
    <div class="pane-bar">
      <div class="file-tabs" id="file-tabs"></div>
      <span id="code-status" style="color:var(--muted)">Click any PDF artifact</span>
    </div>
        <div id="bind-bar" style="display:flex; padding:8px 14px; background:#0b1120; border-bottom:1px solid #334155; font-size:12px; align-items:center; gap:8px; flex-wrap:wrap;">
      <span style="color:#38bdf8; font-weight:700;">Manual Bind:</span>
      <input id="bind-label" type="text" placeholder="Click PDF item/word or type label" style="padding:4px 8px; border-radius:4px; border:1px solid #475569; background:#1e293b; color:#f8fafc; font-size:12px; width:195px;" />
      <span id="bind-range" style="color:#94a3b8;">Click start &amp; end lines below</span>
      <input id="bind-symbol" type="text" placeholder="Symbol (optional)" style="padding:4px 8px; border-radius:4px; border:1px solid #475569; background:#1e293b; color:#f8fafc; font-size:12px; width:130px;" />
      <button id="bind-save-btn" onclick="saveManualBinding()" disabled style="padding:4px 10px; border-radius:4px; border:none; background:#10b981; color:#fff; font-weight:600; cursor:pointer;">Bind &amp; Save</button>
      <button onclick="clearBindSelection()" style="padding:4px 8px; border-radius:4px; border:1px solid #475569; background:transparent; color:#cbd5e1; cursor:pointer;">Clear</button><button id="edit-code-btn" onclick="toggleCodeEditor(true)" style="padding:4px 9px; border-radius:4px; border:1px solid #3b82f6; background:#1e3a8a; color:#dbeafe; cursor:pointer; font-weight:600;">Edit Code</button><button id="save-code-btn" onclick="saveEditedCode()" style="display:none; padding:4px 9px; border-radius:4px; border:none; background:#2563eb; color:#fff; cursor:pointer; font-weight:600;">Save &amp; Re-index</button><button id="cancel-code-btn" onclick="toggleCodeEditor(false)" style="display:none; padding:4px 8px; border-radius:4px; border:1px solid #475569; background:transparent; color:#cbd5e1; cursor:pointer;">Cancel</button>
    </div>
    <div class="provenance-banner" id="provenance-banner" style="display:none;">
      <span id="provenance-text"></span>
      <span id="provenance-conf" class="badge"></span>
    </div>
    <div class="code-scroll" id="code-scroll"></div><textarea id="code-editor" spellcheck="false" style="display:none; flex:1; width:100%; border:none; overflow:auto; padding:12px 16px; background:#0b1120; color:#e8eef5; font-family:ui-monospace,Menlo,Consolas,monospace; font-size:13px; line-height:1.55; resize:none; outline:none;"></textarea>
  </section>
</div>

<script>
let appState = null;
let currentFile = null;
let currentLines = [];
let showOverlays = true;
let activeFilter = "all";
let zoomPct = 100;

async function fetchState() {
  const res = await fetch("/api/state");
  appState = await res.json();
  document.getElementById("pdf-title").textContent = appState.pdf_name || "No PDF loaded";
  document.getElementById("artifact-count").textContent = `${appState.artifacts.length} artifacts`;
  renderPdfPages();
  const badgeEl = document.getElementById("artifact-count");
  if (badgeEl && Array.isArray(appState.artifacts)) {
    badgeEl.textContent = appState.artifacts.length + " artifacts";
  }
  renderFileTabs();
  if (appState.files.length && (!currentFile || !appState.files.some(f => f.path === currentFile))) {
    await loadCodeFile(appState.files[0].path);
  }
}

function renderPdfPages() {
  const container = document.getElementById("pdf-scroll");
  container.innerHTML = "";
  const widthPx = Math.round(640 * (zoomPct / 100));

  for (let p = 0; p < appState.num_pages; p++) {
    const wrap = document.createElement("div");
    wrap.className = "page-wrap";
    wrap.style.width = `${widthPx}px`;

    const img = document.createElement("img");
    img.src = `/api/pdf/page/${p}?t=${Date.now()}`;
    img.addEventListener("click", (e) => onPdfClick(p, e, wrap));
    wrap.appendChild(img);

    if (showOverlays) {
      const pageArts = appState.artifacts.filter(
        a => a.page === p && (activeFilter === "all" || a.kind === activeFilter)
      );
      for (const art of pageArts) {
        const box = document.createElement("div");
        box.className = `overlay-box kind-${art.kind}`;
        const [x0, y0, x1, y1] = art.bbox;
        box.style.left = `${x0 * 100}%`;
        box.style.top = `${y0 * 100}%`;
        box.style.width = `${Math.max(1.5, (x1 - x0) * 100)}%`;
        box.style.height = `${Math.max(1.5, (y1 - y0) * 100)}%`;
        box.title = art.linked_symbol
          ? `${art.label} -> ${art.linked_symbol} (L${art.linked_start_line}-L${art.linked_end_line})`
          : `${art.label} (unlinked)`;

        const tag = document.createElement("span");
        tag.className = "overlay-tag";
        tag.textContent = art.label;
        box.appendChild(tag);

        box.addEventListener("click", (e) => {
          e.stopPropagation();
          jumpToArtifact(art);
        });
        wrap.appendChild(box);
      }
    }
    container.appendChild(wrap);
  }
}

async function onPdfClick(page, event, wrap) {
  const rect = wrap.getBoundingClientRect();
  const x = (event.clientX - rect.left) / rect.width;
  const y = (event.clientY - rect.top) / rect.height;
  const res = await fetch("/api/click", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ page, x, y })
  });
  const data = await res.json();
  if (data.matched && data.artifact) {
    jumpToArtifact(data.artifact);
  } else {
    const _lbl = (data && (data.word || (data.artifact && data.artifact.label))) || `p${page + 1}_spot`;
    const _aid = (data && data.artifact && data.artifact.artifact_id) || "";
    if (typeof setBindTarget === "function") setBindTarget(_lbl, "", _aid);
    document.getElementById("code-status").textContent = "No linked code found for that spot";
  }
}

async function jumpToArtifact(art) {
  if (typeof setBindTarget === "function") setBindTarget(art.label, art.linked_symbol || "", art.artifact_id || "");
  if (!art.linked_file) {
    document.getElementById("code-status").textContent = `Unlinked artifact: ${art.label}`;
    return;
  }
  if (currentFile !== art.linked_file) {
    await loadCodeFile(art.linked_file);
  }
  highlightCodeRange(art.linked_start_line, art.linked_end_line);

  const banner = document.getElementById("provenance-banner");
  banner.style.display = "flex";
  document.getElementById("provenance-text").textContent =
    `${art.label} -> ${art.linked_symbol}() [L${art.linked_start_line}-L${art.linked_end_line}] (${art.match_reason || "matched"})`;
  document.getElementById("provenance-conf").textContent =
    `${Math.round((art.confidence || 1) * 100)}% match`;
  document.getElementById("code-status").textContent = `Jumped to ${art.linked_symbol}`;
}

function renderFileTabs() {
  const tabs = document.getElementById("file-tabs");
  tabs.innerHTML = "";
  for (const f of appState.files) {
    const t = document.createElement("div");
    t.className = `tab ${f.path === currentFile ? "active" : ""}`;
    t.textContent = f.name;
    t.onclick = () => loadCodeFile(f.path);
    tabs.appendChild(t);
  }
}

async function loadCodeFile(path) {
  currentFile = path;
  renderFileTabs();
  const res = await fetch(`/api/code/file?path=${encodeURIComponent(path)}`);
  const data = await res.json();
  currentLines = data.lines;
  const scroll = document.getElementById("code-scroll");
  scroll.innerHTML = currentLines
    .map(
      l => `<div class="code-row" id="code-line-${l.line}" onclick="handleCodeLineClick(${l.line}, event)" style="cursor:pointer;"><span class="ln">${l.line}</span><span class="code-text">${l.html}</span></div>`
    )
    .join("");
}

function toggleCodeEditor(on){const sc=document.getElementById("code-scroll"),ed=document.getElementById("code-editor"),eb=document.getElementById("edit-code-btn"),sb=document.getElementById("save-code-btn"),cb=document.getElementById("cancel-code-btn");if(on){if(!currentFile){alert("No code file selected.");return;}const domRows=[...sc.querySelectorAll(".code-text")];ed.value=domRows.length?domRows.map(el=>el.textContent).join("\n"):(currentLines||[]).map(l=>l.raw??l.code??l.text??"").join("\n");sc.style.display="none";ed.style.display="block";eb.style.display="none";sb.style.display="inline-block";cb.style.display="inline-block";ed.focus();}else{ed.style.display="none";sc.style.display="block";eb.style.display="inline-block";sb.style.display="none";cb.style.display="none";}}async function saveEditedCode(){const ed=document.getElementById("code-editor");const res=await fetch("/api/save_code",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({file_path:currentFile,content:ed.value})});const p=await res.json();if(!res.ok){alert(p.detail||"Save failed");return;}appState=p;renderPdfPages();const c=document.getElementById("artifact-count");if(c&&Array.isArray(p.artifacts))c.textContent=p.artifacts.length+" artifacts";toggleCodeEditor(false);await loadCodeFile(currentFile);}document.getElementById("code-editor")?.addEventListener("keydown",e=>{if(e.key==="Tab"){e.preventDefault();const el=e.target,st=el.selectionStart;el.value=el.value.substring(0,st)+"    "+el.value.substring(el.selectionEnd);el.selectionStart=el.selectionEnd=st+4;}});
let bindState = { active: false, label: "", filePath: "", startLine: null, endLine: null };

function openBindBar(art) {
  const activeTab = document.querySelector(".file-tab.active");
  const currentFile = activeTab ? (activeTab.dataset.path || activeTab.textContent.trim()) : "";
  bindState = {
    active: true,
    label: art.label || art.text || art.id || "",
    filePath: art.linked_file || currentFile,
    startLine: art.linked_start_line || null,
    endLine: art.linked_end_line || null,
  };
  document.getElementById("bind-label").textContent = bindState.label;
  document.getElementById("bind-symbol").value = art.linked_symbol || "";
  document.getElementById("bind-bar").style.display = "flex";
  updateBindRangeUI();
}

function closeBindBar() {
  bindState.active = false;
  document.getElementById("bind-bar").style.display = "none";
  document.querySelectorAll(".code-row").forEach(el => { el.style.outline = ""; });
}

function handleCodeLineClick(lineNum, event) {
  if (!bindState.active) return;
  const activeTab = document.querySelector(".file-tab.active");
  if (activeTab) bindState.filePath = activeTab.dataset.path || activeTab.textContent.trim();
  if (event && event.shiftKey && bindState.startLine !== null) {
    bindState.endLine = Math.max(bindState.startLine, lineNum);
    bindState.startLine = Math.min(bindState.startLine, lineNum);
  } else if (bindState.startLine === null || bindState.endLine !== null) {
    bindState.startLine = lineNum;
    bindState.endLine = null;
  } else {
    bindState.endLine = Math.max(bindState.startLine, lineNum);
    bindState.startLine = Math.min(bindState.startLine, lineNum);
  }
  updateBindRangeUI();
}

function updateBindRangeUI() {
  const rangeEl = document.getElementById("bind-range");
  const saveBtn = document.getElementById("bind-save-btn");
  document.querySelectorAll(".code-row").forEach(el => { el.style.outline = ""; });
  if (bindState.startLine === null) {
    rangeEl.textContent = "Click start line in code pane (Shift+click for end line)";
    saveBtn.disabled = true;
    return;
  }
  const end = bindState.endLine ?? bindState.startLine;
  rangeEl.textContent = `${bindState.filePath} : lines ${bindState.startLine}-${end}`;
  saveBtn.disabled = false;
  for (let ln = bindState.startLine; ln <= end; ln++) {
    const row = document.getElementById(`code-line-${ln}`);
    if (row) row.style.outline = "1px solid #38bdf8";
  }
}

async function saveArtifactBinding() {
  if (!bindState.label || !bindState.filePath || bindState.startLine === null) return;
  const end = bindState.endLine ?? bindState.startLine;
  const symbol = document.getElementById("bind-symbol").value.trim();
  const res = await fetch("/api/bind_artifact", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      label: bindState.label,
      file_path: bindState.filePath,
      start_line: bindState.startLine,
      end_line: end,
      symbol: symbol,
    }),
  });
  if (!res.ok) { alert("Save failed: " + (await res.text())); return; }
  closeBindBar();
  if (typeof fetchState === "function") await fetchState();
  else if (typeof loadState === "function") await loadState();
}

function highlightCodeRange(startLine, endLine) {
  document.querySelectorAll(".code-row.highlighted").forEach(el => {
    el.classList.remove("highlighted", "pulse");
  });
  for (let ln = startLine; ln <= endLine; ln++) {
    const row = document.getElementById(`code-line-${ln}`);
    if (row) {
      row.classList.add("highlighted", "pulse");
    }
  }
  const target = document.getElementById(`code-line-${startLine}`);
  if (target) {
    target.scrollIntoView({ behavior: "smooth", block: "center" });
  }
}

// Controls
document.getElementById("toggle-overlays").onclick = (e) => {
  showOverlays = !showOverlays;
  e.target.classList.toggle("active", showOverlays);
  e.target.textContent = `Overlays: ${showOverlays ? "ON" : "OFF"}`;
  renderPdfPages();
};

document.querySelectorAll(".filter-btn").forEach(btn => {
  btn.onclick = () => {
    document.querySelectorAll(".filter-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    activeFilter = btn.dataset.kind;
    renderPdfPages();
  };
});

document.getElementById("zoom-in").onclick = () => {
  zoomPct = Math.min(180, zoomPct + 15);
  document.getElementById("zoom-label").textContent = `${zoomPct}%`;
  renderPdfPages();
};
document.getElementById("zoom-out").onclick = () => {
  zoomPct = Math.max(60, zoomPct - 15);
  document.getElementById("zoom-label").textContent = `${zoomPct}%`;
  renderPdfPages();
};

async function handleFileUpload(input, kind) {
  const file = input.files[0];
  if (!file) return;
  const buf = await file.arrayBuffer();
  const bytes = new Uint8Array(buf);
  let binary = "";
  for (let i = 0; i < bytes.byteLength; i++) binary += String.fromCharCode(bytes[i]);
  const b64 = btoa(binary);
  await fetch("/api/upload", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ kind, filename: file.name, content_b64: b64 })
  });
  await fetchState();
}
document.getElementById("upload-pdf").onchange = (e) => handleFileUpload(e.target, "pdf");
document.getElementById("upload-code").onchange = (e) => handleFileUpload(e.target, "code");

// Resizable split divider
const divider = document.getElementById("divider");
const leftPane = document.getElementById("left-pane");
let dragging = false;
divider.addEventListener("mousedown", () => { dragging = true; });
window.addEventListener("mouseup", () => { dragging = false; });
window.addEventListener("mousemove", (e) => {
  if (!dragging) return;
  const pct = Math.min(78, Math.max(22, (e.clientX / window.innerWidth) * 100));
  leftPane.style.width = `${pct}%`;
});

let bindStartLine = null;
let bindEndLine = null;
let bindArtifactId = "";

function setBindTarget(label, symbol, artifactId) {
  const el = document.getElementById("bind-label");
  const sym = document.getElementById("bind-symbol");
  if (el) el.value = label || "";
  if (sym) sym.value = symbol || "";
  bindArtifactId = artifactId || "";
  updateBindUI();
}

function clearBindSelection() {
  bindStartLine = null;
  bindEndLine = null;
  document.querySelectorAll("[id^='code-line-']").forEach(function(r) { r.style.outline = ""; });
  updateBindUI();
}

function selectBindLine(lineNum, event) {
  if (event && event.shiftKey && bindStartLine !== null) {
    bindEndLine = Math.max(bindStartLine, lineNum);
    bindStartLine = Math.min(bindStartLine, lineNum);
  } else if (bindStartLine === null || bindEndLine !== null) {
    bindStartLine = lineNum;
    bindEndLine = null;
  } else {
    bindEndLine = Math.max(bindStartLine, lineNum);
    bindStartLine = Math.min(bindStartLine, lineNum);
  }
  updateBindUI();
}

document.addEventListener("click", function(e) {
  const row = e.target.closest("[id^='code-line-']");
  if (!row) return;
  const lineNum = parseInt(row.id.replace("code-line-", ""), 10);
  if (!isNaN(lineNum)) selectBindLine(lineNum, e);
});

function updateBindUI() {
  const label = (document.getElementById("bind-label")?.value || "").trim();
  const rangeEl = document.getElementById("bind-range");
  const saveBtn = document.getElementById("bind-save-btn");
  document.querySelectorAll("[id^='code-line-']").forEach(function(r) { r.style.outline = ""; });
  if (bindStartLine === null) {
    if (rangeEl) rangeEl.textContent = "Click start & end lines below";
    if (saveBtn) saveBtn.disabled = true;
    return;
  }
  const end = bindEndLine !== null ? bindEndLine : bindStartLine;
  if (rangeEl) rangeEl.textContent = "Lines " + bindStartLine + "-" + end;
  if (saveBtn) saveBtn.disabled = !label || !currentFile;
  for (let ln = bindStartLine; ln <= end; ln++) {
    const row = document.getElementById("code-line-" + ln);
    if (row) row.style.outline = "1px solid #38bdf8";
  }
}

document.getElementById("bind-label")?.addEventListener("input", updateBindUI);

function copyJsonDrawer() {
  const txt = document.getElementById("json-drawer-content")?.textContent || "";
  if (navigator.clipboard) navigator.clipboard.writeText(txt);
}

function downloadJsonDrawer() {
  const txt = document.getElementById("json-drawer-content")?.textContent || "{}";
  const blob = new Blob([txt + "\n"], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "artifacts_map.json";
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

async function saveManualBinding() {
  const label = document.getElementById("bind-label").value.trim();
  const symbol = document.getElementById("bind-symbol").value.trim() || "manual_link";
  if (!label || !currentFile || bindStartLine === null) return;
  const end = bindEndLine !== null ? bindEndLine : bindStartLine;
  const res = await fetch("/api/manual_bind", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      artifact_id: bindArtifactId || null,
      label: label,
      file_path: currentFile,
      start_line: bindStartLine,
      end_line: end,
      symbol: symbol
    })
  });
  if (!res.ok) {
    alert("Bind failed (" + res.status + "): " + await res.text());
    return;
  }
  const payload = await res.json();
  appState = payload;
  renderPdfPages();
  const _cntEl = document.getElementById("artifact-count");
  if (_cntEl && Array.isArray(payload.artifacts)) {
    _cntEl.textContent = payload.artifacts.length + " artifacts";
  }
  highlightCodeRange(bindStartLine, end);
  document.getElementById("code-status").textContent = 'Bound "' + label + '" -> L' + bindStartLine + "-L" + end;
  clearBindSelection();

  const drawer = document.getElementById("json-drawer");
  const pre = document.getElementById("json-drawer-content");
  if (drawer && pre) {
    pre.textContent = JSON.stringify(payload.updated_map_json || {}, null, 2);
    drawer.style.display = "flex";
  }
}

fetchState();
</script>

<div id="json-drawer" style="display:none; position:fixed; left:0; right:0; bottom:0; height:220px; background:#020617; border-top:2px solid #10b981; z-index:9999; flex-direction:column; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; box-shadow:0 -6px 20px rgba(0,0,0,0.5);">
  <div style="display:flex; justify-content:space-between; align-items:center; padding:6px 14px; background:#0f172a; border-bottom:1px solid #1e293b; font-size:12px;">
    <span style="color:#10b981; font-weight:700;">Updated artifacts_map.json</span>
    <div style="display:flex; gap:8px;">
      <button onclick="copyJsonDrawer()" style="padding:3px 9px; border-radius:4px; border:1px solid #475569; background:#1e293b; color:#f8fafc; cursor:pointer; font-size:11px;">Copy JSON</button>
      <button onclick="downloadJsonDrawer()" style="padding:3px 9px; border-radius:4px; border:1px solid #10b981; background:#064e3b; color:#ecfdf5; cursor:pointer; font-size:11px; font-weight:600;">Download JSON</button>
      <button onclick="document.getElementById('json-drawer').style.display='none'" style="padding:3px 9px; border-radius:4px; border:1px solid #475569; background:transparent; color:#94a3b8; cursor:pointer; font-size:11px;">Close</button>
    </div>
  </div>
  <pre id="json-drawer-content" style="margin:0; padding:10px 14px; overflow:auto; flex:1; color:#e2e8f0; font-size:12px; line-height:1.45;"></pre>
</div>

</body>
</html>
"""


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


class ManualBindPayload(BaseModel):
    artifact_id: str | None = None
    label: str
    file_path: str
    start_line: int
    end_line: int
    symbol: str = "manual_link"


def _persist_manual_binding(req: ManualBindPayload) -> dict[str, Any]:
    target = None
    if req.artifact_id:
        for a in STATE.pdf.artifacts:
            if a.artifact_id == req.artifact_id:
                target = a
                break
    if target is None:
        for a in STATE.pdf.artifacts:
            if a.label.strip().lower() == req.label.strip().lower():
                target = a
                break

    sym = req.symbol.strip() or "manual_link"
    if target is not None:
        target.linked_file = req.file_path
        target.linked_start_line = req.start_line
        target.linked_end_line = req.end_line
        target.linked_symbol = sym
        target.match_reason = "manual_map"
        target.confidence = 1.0
    else:
        # Create a clickable artifact on page 0 near matching word if found
        bbox = [0.08, 0.08, 0.25, 0.11]
        found_page = 0
        q = req.label.strip().lower()
        for pno, words in STATE.pdf.page_words.items():
            for w in words:
                if q and q in w["text"].lower():
                    bbox = [w["x0"], w["y0"], w["x1"], w["y1"]]
                    found_page = pno
                    break
            else:
                continue
            break
        STATE.pdf.artifacts.append(
            PdfArtifact(
                artifact_id=f"art_{len(STATE.pdf.artifacts) + 1}",
                kind="numeric",
                label=req.label.strip(),
                page=found_page,
                bbox=bbox,
                text=req.label.strip(),
                linked_file=req.file_path,
                linked_start_line=req.start_line,
                linked_end_line=req.end_line,
                linked_symbol=sym,
                match_reason="manual_map",
                confidence=1.0,
            )
        )

    # Persist to artifacts_map.json on disk
    map_file = getattr(STATE.linker, "map_path", None)
    if not map_file:
        base_dir = os.path.dirname(STATE.pdf.pdf_path) if STATE.pdf.pdf_path else tempfile.gettempdir()
        map_file = os.path.join(base_dir, "artifacts_map.json")
        STATE.linker.map_path = map_file

    existing: dict[str, Any] = {"artifacts": {}}
    if os.path.isfile(map_file):
        try:
            loaded = json.loads(Path(map_file).read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            pass
    if "artifacts" not in existing or not isinstance(existing["artifacts"], dict):
        existing["artifacts"] = {}

    existing["artifacts"][req.label.strip()] = {
        "file_path": req.file_path,
        "start_line": req.start_line,
        "end_line": req.end_line,
        "symbol": sym,
    }
    [existing.setdefault("artifacts", {}).setdefault(str(a.text).strip(), {"file_path": a.linked_file, "start_line": int(a.linked_start_line), "end_line": int(a.linked_end_line or a.linked_start_line), "symbol": a.linked_symbol or "auto_linked"}) for a in STATE.pdf.artifacts if a.linked_file and a.linked_start_line]
    Path(map_file).write_text(json.dumps(existing, indent=2), encoding="utf-8")
    Path("artifacts_map.json").write_text(json.dumps(existing, indent=2), encoding="utf-8")
    if hasattr(STATE.linker, "manual_map"):
        STATE.linker.manual_map[req.label.strip().lower()] = existing["artifacts"][req.label.strip()]
    return existing


@app.get("/api/map_json")
def get_map_json() -> JSONResponse:
    map_file = getattr(STATE.linker, "map_path", None)
    if map_file and os.path.isfile(map_file):
        data = json.loads(Path(map_file).read_text(encoding="utf-8"))
        return JSONResponse({"map_path": str(map_file), "content": data})
    return JSONResponse({"map_path": str(map_file or "artifacts_map.json"), "content": {"artifacts": {}}})


@app.post("/api/manual_bind")
def post_manual_bind(req: ManualBindPayload) -> JSONResponse:
    updated_json = _persist_manual_binding(req)
    state_payload = get_state()
    if isinstance(state_payload, JSONResponse):
        body = json.loads(state_payload.body.decode("utf-8"))
    else:
        body = dict(state_payload)
    body["updated_map_json"] = updated_json
    return JSONResponse(body)


class SaveCodePayload(BaseModel):
    file_path: str
    content: str


@app.post("/api/save_code")
def post_save_code(req: SaveCodePayload) -> JSONResponse:
    resolved = _resolve_under_root(req.file_path, getattr(STATE, "allowed_root", None))
    loaded = {os.path.realpath(p) for p in STATE.code.files.keys()}
    if not getattr(STATE, "allowed_root", None) and os.path.realpath(resolved) not in loaded:
        raise HTTPException(status_code=403, detail="Target file is not loaded in workspace")
    if resolved.endswith(".py"):
        Path(resolved).write_text(req.content, encoding="utf-8")
    elif resolved.endswith(".ipynb"):
        nb = json.loads(Path(resolved).read_text(encoding="utf-8"))
        chunks, cur_idx, buf = {}, None, []
        for ln in req.content.splitlines():
            m = re.match(r"^# %% \[Cell (\d+) - (code|markdown)\]$", ln.strip())
            if m:
                if cur_idx is not None:
                    chunks[cur_idx] = buf
                cur_idx = int(m.group(1)) if m.group(2) == "code" else None
                buf = []
            elif cur_idx is not None:
                buf.append(ln)
        if cur_idx is not None:
            chunks[cur_idx] = buf
        for idx, cell in enumerate(nb.get("cells", []), start=1):
            if cell.get("cell_type") == "code" and idx in chunks:
                lines_out = chunks[idx][:-1] if chunks[idx] and chunks[idx][-1] == "" else chunks[idx]
                cell["source"] = [line_str + "\n" for line_str in lines_out[:-1]] + ([lines_out[-1]] if lines_out else [])
        Path(resolved).write_text(json.dumps(nb, indent=2) + "\n", encoding="utf-8")
    else:
        raise HTTPException(status_code=400, detail="Only .py and .ipynb files can be edited inline")
    STATE.code.load_paths(list(STATE.code.files.keys()) or [resolved])
    STATE.refresh_links()
    return get_state()


def main() -> None:
    parser = argparse.ArgumentParser(description="Side-by-side Research Paper PDF & Code Sync Viewer")
    parser.add_argument("--pdf", help="Path to research paper PDF")
    parser.add_argument("--code", nargs="+", help="Path(s) to .py / .ipynb files or source directory")
    parser.add_argument("--map", help="Optional path to artifacts_map.json")
    parser.add_argument("--root", type=str, default=None, help="Restrict /api/load_local to paths inside this directory")
    parser.add_argument("--port", type=int, default=8765, help="Server port (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser")
    args = parser.parse_args()
    STATE.allowed_root = os.path.realpath(os.path.expanduser(args.root)) if args.root else None

    if args.pdf and args.code:
        pdf_path = args.pdf
        code_paths = args.code
        map_path = args.map
    else:
        demo_pdf, demo_code, demo_map = create_demo_workspace()
        pdf_path = args.pdf or demo_pdf
        code_paths = args.code or [demo_code]
        map_path = args.map or demo_map
        print("Loaded built-in demo workspace (use --pdf and --code to load your own files).")

    STATE.pdf.load_pdf(pdf_path)
    STATE.code.load_paths(code_paths)
    if map_path:
        STATE.linker.load_map_file(map_path)
    STATE.refresh_links()

    url = f"http://127.0.0.1:{args.port}"
    print(f"Paper-Code Sync Viewer running at {url}")
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
