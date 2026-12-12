import os
import sys
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from fastapi.testclient import TestClient
import paper_code_sync as pcs


def test_demo_workspace_extraction_and_linking():
    pdf_path, code_path, map_path = pcs.create_demo_workspace()
    pcs.STATE.pdf.load_pdf(pdf_path)
    pcs.STATE.code.load_paths([code_path])
    pcs.STATE.linker.load_map_file(map_path)
    pcs.STATE.refresh_links()

    assert pcs.STATE.pdf.num_pages >= 1
    fig_arts = [a for a in pcs.STATE.pdf.artifacts if a.kind == "figure"]
    assert fig_arts and fig_arts[0].linked_symbol == "plot_training_curve"


def test_manual_map_roundtrip(tmp_path):
    map_file = tmp_path / "artifacts_map.json"
    linker = pcs.ArtifactLinker()
    linker.load_map_file(str(map_file))
    linker.save_mapping("Fig. 2", "src/exp.py", 10, 25, symbol="make_fig2")

    reloaded = pcs.ArtifactLinker()
    reloaded.load_map_file(str(map_file))
    assert reloaded.explicit_map["fig. 2"]["start_line"] == 10


def test_fastapi_endpoints():
    pdf_path, code_path, map_path = pcs.create_demo_workspace()
    pcs.STATE.pdf.load_pdf(pdf_path)
    pcs.STATE.code.load_paths([code_path])
    pcs.STATE.linker.load_map_file(map_path)
    pcs.STATE.refresh_links()

    client = TestClient(pcs.app)
    res = client.get("/api/state")
    assert res.status_code == 200
    assert res.json()["num_pages"] >= 1


def test_root_restriction_blocks_traversal(tmp_path):
    allowed = tmp_path / "safe_workspace"
    allowed.mkdir()
    outside = tmp_path / "secret.pdf"
    outside.write_bytes(b"%PDF-1.4")

    pcs.STATE.allowed_root = str(allowed)
    try:
        client = TestClient(pcs.app)
        res = client.post("/api/load_local", json={"pdf_path": str(outside)})
        assert res.status_code == 403
    finally:
        pcs.STATE.allowed_root = None


def test_manual_bind_and_map_json():
    from fastapi.testclient import TestClient
    import paper_code_sync as pcs

    pdf_path, code_path, map_path = pcs.create_demo_workspace()
    pcs.STATE.pdf.load_pdf(pdf_path)
    pcs.STATE.code.load_paths([code_path])
    pcs.STATE.linker.load_map_file(map_path)
    pcs.STATE.refresh_links()

    client = TestClient(pcs.app)
    res = client.post(
        "/api/manual_bind",
        json={
            "label": "Method",
            "file_path": code_path,
            "start_line": 8,
            "end_line": 10,
            "symbol": "manual_method_link",
        },
    )
    assert res.status_code == 200
    payload = res.json()
    assert "Method" in payload["updated_map_json"]["artifacts"]
    bound_entry = payload["updated_map_json"]["artifacts"]["Method"]
    assert bound_entry["start_line"] == 8
    assert bound_entry["end_line"] == 10
    assert bound_entry["symbol"] == "manual_method_link"

    map_res = client.get("/api/map_json")
    assert map_res.status_code == 200
    map_payload = map_res.json()
    assert "Method" in map_payload["content"]["artifacts"] and len(map_payload["content"]["artifacts"]) >= 10


def test_inline_code_edit_and_reindex():
    pdf_path, code_path, map_path = pcs.create_demo_workspace()
    pcs.STATE.pdf.load_pdf(pdf_path)
    pcs.STATE.code.load_paths([code_path])
    pcs.STATE.linker.load_map_file(map_path)
    pcs.STATE.refresh_links()
    client = TestClient(pcs.app)
    orig = open(code_path, encoding="utf-8").read()
    res = client.post("/api/save_code", json={"file_path": code_path, "content": orig.replace("def load_reference_config", "# @artifact: References\ndef load_reference_config")})
    assert res.status_code == 200 and "# @artifact: References" in open(code_path, encoding="utf-8").read()


def test_inline_notebook_cell_edit_and_reindex(tmp_path):
    import json
    nb_file = tmp_path / "exp.ipynb"
    nb_data = {"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [{"cell_type": "markdown", "metadata": {}, "source": ["# Notes"]}, {"cell_type": "code", "execution_count": 1, "metadata": {}, "outputs": [{"name": "stdout", "output_type": "stream", "text": ["ok\n"]}], "source": ["x = 1\n", "print(x)"]}]}
    nb_file.write_text(json.dumps(nb_data), encoding="utf-8")
    pcs.STATE.code.load_paths([str(nb_file)])
    pcs.STATE.refresh_links()
    client = TestClient(pcs.app)
    edited = "# %% [Cell 1 - markdown]\n# # Notes\n\n# %% [Cell 2 - code]\n# @artifact: Figure 1\nx = 42\nprint(x)\n"
    res = client.post("/api/save_code", json={"file_path": str(nb_file), "content": edited})
    assert res.status_code == 200
    saved = json.loads(nb_file.read_text(encoding="utf-8"))
    assert saved["cells"][0]["source"] == ["# Notes"]
    assert saved["cells"][1]["outputs"][0]["text"] == ["ok\n"]
    assert "x = 42" in "".join(saved["cells"][1]["source"])
