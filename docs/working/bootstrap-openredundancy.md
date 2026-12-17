# Bootstrap OpenRedundancy Repository

Status: Complete
Status detail: Repository bootstrapped with project-local MeritPrompts setup, F:-enforced storage, multi-type Hugging Face transformers CLI, offline Wikipedia/FTS5 engine, F:-drive .venv, and 64 passing tests.
Created: 2026-12-17
Last updated: 2026-12-17
Owner: Lead supervisor
Scope: Set up OpenRedundancy with project-local MeritPrompts hooks/files, F-drive enforced storage, multi-type Hugging Face transformers CLI, offline Wikipedia/knowledge FTS5 engine, and automated tests.
Paired document: none
Related: [AGENTS.md](../../AGENTS.md), [architecture overview](../architecture/overview.md), [README.md](../../README.md)

---

## Current State

**What is true now:**
- `OpenRedundancy` is fully bootstrapped on `F:\openmodels\OpenRedundancy` with project-local MeritPrompts files (`AGENTS.md`, `CLAUDE.md`, `CODEX.md`, `GEMINI.md`, `.claude/hooks/*`, `.claude/settings.json`, `.claude/agents/*`, `.claude/skills/*`, `.agents/agents/*`, `tools/merit/*`, `docs/working/*`, `docs/architecture/overview.md`).
- The Python package `openredundancy` (`src/openredundancy/`) is installed editable inside an isolated `F:`-drive virtual environment (`F:\openmodels\OpenRedundancy\.venv`, inheriting system CUDA PyTorch 2.5.1+cu121 for the NVIDIA RTX 3060 12 GB with `tokenizers 0.22.2` and `transformers 4.57.1` working cleanly).
- CLI entry points `openredundancy` and `ored` provide online download commands (`models download`, `knowledge download-wikipedia`, `knowledge download-url`) and strictly offline usage (`models run`, `models chat`, `knowledge ingest`, `knowledge search`, `knowledge read`, `ask`, `status`, `doctor`).
- Mechanical invariants verified: non-`F:` data paths raise `StorageLocationError` (verified both in unit tests and live CLI `--data-dir C:\forbidden status` -> exit 1); offline inference locks `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `HF_DATASETS_OFFLINE=1`, and `local_files_only=True`.

**Done:**
- MeritPrompts scaffolding, hooks, agents, skills, tools, working docs, and architecture docs.
- Core `config.py` + `registry.py`, `models.py` (`worker-models`), `knowledge.py` (`worker-knowledge`), and `cli.py` + 64 tests across `tests/test_*.py`.
- Live smoke verification of `doctor`, `status`, `knowledge catalog`, `C:` rejection, and `.claude/hooks/`.

**Not done:**
- Live multi-GB Hugging Face model download and full Wikipedia dump download/benchmark (intentionally deferred until the user chooses which models and dumps to download).

**Blockers:** none.

---

## Design and Stable Interfaces

### Mechanical Invariants
1. **Strict `F:` drive enforcement**: `StorageConfig` validates that `data_dir` and all derived paths reside on `F:` via `ensure_f_drive(path)`. Any non-`F:` path raises `StorageLocationError` unless an explicit test-only flag `allow_non_f_drive=True` is passed to `StorageConfig(...)`.
2. **Hard offline lock**: `apply_environment(config, offline=True)` redirects `HF_HOME`, `HF_HUB_CACHE`, `HF_DATASETS_CACHE`, `TORCH_HOME`, `XDG_CACHE_HOME`, `PIP_CACHE_DIR`, `OPENREDUNDANCY_HOME` to `config` paths on `F:` and sets `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `HF_DATASETS_OFFLINE=1`, `HF_HUB_DISABLE_TELEMETRY=1`. All offline `transformers` calls pass `local_files_only=True` and load from the local model directory.
3. **Module boundaries**: `cli.py` -> `models.py` / `knowledge.py` -> `registry.py` -> `config.py`.

---

## Worker Briefs

### Brief: worker-models
- Agent: worker (Gemini 4 Neon Medium)
- Repository: `F:\openmodels\OpenRedundancy`, branch `feat/bootstrap-repo`
- Task: Implement `src/openredundancy/models.py` and unit tests (`tests/test_config.py`, `tests/test_registry.py`, `tests/test_models.py`).
- Owns (may edit): `src/openredundancy/models.py`, `tests/test_config.py`, `tests/test_registry.py`, `tests/test_models.py`, `docs/working/bootstrap-openredundancy/reports/worker-models.md`.
- Report to: `docs/working/bootstrap-openredundancy/reports/worker-models.md`

### Brief: worker-knowledge
- Agent: worker (Gemini 4 Neon Medium)
- Repository: `F:\openmodels\OpenRedundancy`, branch `feat/bootstrap-repo`
- Task: Implement `src/openredundancy/knowledge.py` and unit tests (`tests/test_knowledge.py`).
- Owns (may edit): `src/openredundancy/knowledge.py`, `tests/test_knowledge.py`, `docs/working/bootstrap-openredundancy/reports/worker-knowledge.md`.
- Report to: `docs/working/bootstrap-openredundancy/reports/worker-knowledge.md`

---

## Work Ledger

### 2026-12-17 — Initialize branches and MeritPrompts project scaffolding
- Agent: supervisor
- Changed: `AGENTS.md`, `CLAUDE.md`, `CODEX.md`, `GEMINI.md`, `.claude/`, `.agents/`, `tools/merit/`, `.gitignore`, `README.md`, `docs/architecture/overview.md`, `docs/working/`
- Why: Set up OpenRedundancy with self-contained MeritPrompts instructions, hooks, agents, skills, tools, and working documentation.
- Validation: `node tools/merit/working-docs-audit.mjs` -> `working-docs: passed (2 documents)`; `node --check .claude/hooks/*.mjs` -> all 10 hooks syntax-checked OK.
- Outcome: Accepted
- Follow-up: Create core `config.py` and `registry.py`, then dispatch `worker-models` and `worker-knowledge` in parallel.

### 2026-12-17 — Implement core package, parallel model & knowledge engines, CLI, and F: venv
- Agent: supervisor (integrating `worker-models` and `worker-knowledge`)
- Changed: `pyproject.toml`, `src/openredundancy/__init__.py`, `src/openredundancy/config.py`, `src/openredundancy/registry.py`, `src/openredundancy/models.py`, `src/openredundancy/knowledge.py`, `src/openredundancy/cli.py`, `tests/test_*.py`, `docs/working/bootstrap-openredundancy/reports/*`
- Why: Build the complete offline-first Hugging Face transformers & Wikipedia/FTS5 CLI strictly enforced onto the `F:` drive, with stop-word-filtered natural-language BM25 fallback and isolated `F:`-drive `.venv`.
- Validation: `.venv/Scripts/python.exe -m pytest -q` -> `64 passed in 3.84s`; `.venv/Scripts/python.exe -m ruff check src tests` -> `All checks passed!`; `.venv/Scripts/openredundancy.exe doctor` -> exit 0 (Python 3.10.5, F: 1479.55 GiB free, transformers 4.57.1, torch 2.5.1+cu121, RTX 3060 12.0 GiB); `.venv/Scripts/openredundancy.exe --data-dir C:\forbidden status` -> exit 1 (`Storage error: All OpenRedundancy data must be installed on the F: drive`); `.claude/hooks/git-guard.mjs` & `session-context.mjs` -> expected JSON/context output.
- Outcome: Accepted
- Follow-up: Regenerate working-docs index, merge `feat/bootstrap-repo` into `dev`, and promote `dev` to `main`.

---

## Open Questions

None.
