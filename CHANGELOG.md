# Changelog

## [0.2.0] - 2026-12-12
### Added
- Interactive **Manual Bind** toolbar (`POST /api/manual_bind` and `GET /api/map_json`) for click-to-bind PDF-to-code provenance without editing source files.
- Live bottom `artifacts_map.json` preview drawer with one-click JSON copy upon saving a manual binding.
- Pytest coverage for manual binding and map JSON retrieval (`test_manual_bind_and_map_json`).
- Packaging metadata (`[project]`, `[project.scripts]`, `[project.optional-dependencies].dev`) in `pyproject.toml` and `CITATION.cff`.

### Changed
- Replaced `crosshair` PDF cursor with standard arrow (`default`) cursor for cleaner click selection.
- Updated `README.md` with above-the-fold demo GIF, manual binding guide, `artifacts_map.json` schema, limitations, and `main`-branch Colab badge.

## [0.1.0] - 2026-12-12
### Added
- Initial release of post-hoc PDF artifact to Python AST viewer with FastAPI backend, `pypdfium2` rendering, `pdfplumber` extraction, and `--root` workspace restriction.
