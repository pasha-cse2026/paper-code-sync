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
