# Bootstrap OpenRedundancy Repository

Status: Active
Status detail: Scaffolding and MeritPrompts setup complete; implementing core storage, model manager, knowledge indexer, CLI, and F-drive venv.
Created: 2026-12-17
Last updated: 2026-12-17
Owner: Lead supervisor
Scope: Set up OpenRedundancy with project-local MeritPrompts hooks/files, F-drive enforced storage, multi-type Hugging Face transformers CLI, offline Wikipedia/knowledge FTS5 engine, and automated tests.
Paired document: none
Related: [AGENTS.md](../../AGENTS.md), [architecture overview](../architecture/overview.md), [README.md](../../README.md)

---

## Current State

**What is true now:**
- Repository branches initialized: `main`, `dev`, and active work branch `feat/bootstrap-repo`.
- Project-local MeritPrompts setup installed: `AGENTS.md`, `CLAUDE.md`, `CODEX.md`, `GEMINI.md`, `.claude/hooks/*`, `.claude/settings.json`, `.claude/agents/*`, `.claude/skills/*`, `.agents/agents/*`, `tools/merit/*`, `docs/working/agent-working-doc-protocol.md`, and `docs/architecture/overview.md`.
- Core Python package (`src/openredundancy/`) is about to be created with stable interfaces in `config.py` and `registry.py`, followed by parallel worker implementation of `models.py` and `knowledge.py`, then `cli.py` and `F:`-drive `.venv` verification.

**Done:**
- Workspace and Python environment audit (Python 3.10.5, RTX 3060 12GB, `torch 2.5.1+cu121`, `F:` has 1.47 TB free; system `transformers`/`tokenizers` mismatch identified so `.venv` on `F:` is required).
- Git branch initialization and project-local MeritPrompts scaffolding.

**Not done:**
- Stable core modules (`pyproject.toml`, `__init__.py`, `config.py`, `registry.py`).
- Parallel worker modules (`models.py` + core/model tests; `knowledge.py` + knowledge tests).
- CLI (`cli.py` + `tests/test_cli.py`).
- `F:`-drive `.venv` setup (`--system-site-packages`, `PIP_CACHE_DIR` on `F:`), full test + lint + hook + working-doc audit verification, and merge/promote.

**Blockers:** none.

---

## Design and Stable Interfaces

### Mechanical Invariants
1. **Strict `F:` drive enforcement**: `StorageConfig` validates that `data_dir` and all derived paths reside on `F:` via `ensure_f_drive(path)`. Any non-`F:` path raises `StorageLocationError` unless an explicit test-only flag `allow_non_f_drive=True` is passed to `StorageConfig(...)`.
2. **Hard offline lock**: `apply_environment(config, offline=True)` redirects `HF_HOME`, `HF_HUB_CACHE`, `HF_DATASETS_CACHE`, `TORCH_HOME`, `XDG_CACHE_HOME`, `PIP_CACHE_DIR`, `OPENREDUNDANCY_HOME` to `config` paths on `F:` and sets `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `HF_DATASETS_OFFLINE=1`, `HF_HUB_DISABLE_TELEMETRY=1`. All offline `transformers` calls must pass `local_files_only=True` and load from the local model directory.
3. **No catch-all coupling**: `cli.py` -> `models.py` / `knowledge.py` -> `registry.py` -> `config.py`.

### Stable Interfaces (owned by Lead, frozen before worker dispatch)
- `openredundancy.config`:
  - `StorageLocationError(ValueError)`
  - `StorageConfig`: dataclass with `data_dir: Path`, `allow_non_f_drive: bool = False`, properties `models_dir`, `knowledge_dir`, `indexes_dir`, `cache_dir`, `hf_home`, `hf_hub_cache`, `hf_datasets_cache`, `torch_home`, `pip_cache_dir`, `tmp_dir`, `registry_path`; methods `ensure_directories()`, `model_path(slug: str) -> Path`, `knowledge_path(source_id: str) -> Path`, `index_path(source_id: str) -> Path`.
  - `ensure_f_drive(path: Path, *, allow_non_f_drive: bool = False) -> Path`
  - `load_storage_config(data_dir: Path | str | None = None, *, allow_non_f_drive: bool = False) -> StorageConfig`
  - `apply_environment(config: StorageConfig, *, offline: bool = False) -> dict[str, str]`
  - `sanitize_slug(name: str) -> str`
  - `run_doctor(config: StorageConfig) -> dict[str, object]`
- `openredundancy.registry`:
  - `ModelRecord`: dataclass (`id`, `repo_id`, `task`, `local_path`, `revision`, `size_bytes`, `downloaded_at`, `architectures`, `notes`).
  - `KnowledgeRecord`: dataclass (`id`, `kind`, `title`, `source_uri`, `local_path`, `index_path`, `document_count`, `size_bytes`, `downloaded_at`, `sha256`, `metadata`).
  - `Registry(path: Path)`: `list_models()`, `get_model(identifier)`, `upsert_model(record)`, `remove_model(identifier)`, `list_knowledge()`, `get_knowledge(source_id)`, `upsert_knowledge(record)`, `remove_knowledge(source_id)`.

---

## Worker Briefs

### Brief: worker-models
- Agent: worker (Gemini 4 Neon Medium; tool parameter `Model: "inherit"` or `"flash"` per runtime availability)
- Repository: `F:\openmodels\OpenRedundancy`, branch `feat/bootstrap-repo`
- Task: Implement `src/openredundancy/models.py` (multi-type Hugging Face model catalog, online `snapshot_download` to `F:`, `config.json` task auto-detection, strictly offline `transformers` runner/chat with optional RAG context injection, and model removal) plus comprehensive unit tests in `tests/test_config.py`, `tests/test_registry.py`, and `tests/test_models.py`.
- Required reads: This document's `Current State` and `Design and Stable Interfaces`, `src/openredundancy/config.py`, `src/openredundancy/registry.py`, `pyproject.toml`.
- Owns (may edit): `src/openredundancy/models.py`, `tests/test_config.py`, `tests/test_registry.py`, `tests/test_models.py`, `docs/working/bootstrap-openredundancy/reports/worker-models.md`.
- Must not touch: `src/openredundancy/config.py`, `src/openredundancy/registry.py`, `src/openredundancy/knowledge.py`, `src/openredundancy/cli.py`, `docs/working/bootstrap-openredundancy.md`, any git-mutating commands.
- Definition of done: `models.py` supports multiple HF task types (`text-generation`, `text2text-generation`, `summarization`, `translation`, `question-answering`, `feature-extraction`, `automatic-speech-recognition`, `text-classification`, `zero-shot-classification`, `image-to-text`, `auto`), enforces `F:` storage and `local_files_only=True` offline execution; all unit tests in owned test files pass with `pytest` (using mocked HF/transformers, zero network calls) and pass `ruff check`.
- Report to: `docs/working/bootstrap-openredundancy/reports/worker-models.md`

### Brief: worker-knowledge
- Agent: worker (Gemini 4 Neon Medium; tool parameter `Model: "inherit"` or `"flash"` per runtime availability)
- Repository: `F:\openmodels\OpenRedundancy`, branch `feat/bootstrap-repo`
- Task: Implement `src/openredundancy/knowledge.py` (curated offline knowledge catalog including Simple/Full English Wikipedia XML dumps and Kiwix ZIM references, streaming MediaWiki `.xml`/`.xml.bz2` parser with wikitext cleanup, resumable URL downloader with SHA-256 verification to `F:`, local folder/file ingester for `.md`/`.txt`/`.html`/`.jsonl`/`.json`/`.csv`/`.xml`/`.bz2`, optional Hugging Face dataset ingester, and SQLite FTS5 BM25 offline indexer/searcher/document reader/remover) plus comprehensive unit tests in `tests/test_knowledge.py`.
- Required reads: This document's `Current State` and `Design and Stable Interfaces`, `src/openredundancy/config.py`, `src/openredundancy/registry.py`, `pyproject.toml`.
- Owns (may edit): `src/openredundancy/knowledge.py`, `tests/test_knowledge.py`, `docs/working/bootstrap-openredundancy/reports/worker-knowledge.md`.
- Must not touch: `src/openredundancy/config.py`, `src/openredundancy/registry.py`, `src/openredundancy/models.py`, `src/openredundancy/cli.py`, `docs/working/bootstrap-openredundancy.md`, any git-mutating commands.
- Definition of done: Streaming XML/bz2 Wikipedia ingestion, local document ingestion, URL download (tested with mocks), SQLite FTS5 BM25 search across single or all sources, full document retrieval, and removal all work offline with zero external DB servers; `tests/test_knowledge.py` passes `pytest` and `ruff check`.
- Report to: `docs/working/bootstrap-openredundancy/reports/worker-knowledge.md`

---

## Work Ledger

### 2026-12-17 — Initialize branches and MeritPrompts project scaffolding
- Agent: supervisor
- Changed: `AGENTS.md`, `CLAUDE.md`, `CODEX.md`, `GEMINI.md`, `.claude/`, `.agents/`, `tools/merit/`, `.gitignore`, `docs/architecture/overview.md`, `docs/working/`
- Why: Set up OpenRedundancy with self-contained MeritPrompts instructions, hooks, agents, skills, tools, and working documentation.
- Validation: `node D:/MeritClaude/tools/branch.mjs init; node D:/MeritClaude/tools/branch.mjs start feat/bootstrap-repo` -> created `dev`, pushed `main` and `dev`, started `feat/bootstrap-repo` from `dev`.
- Outcome: Accepted
- Follow-up: Create core `config.py` and `registry.py`, then dispatch `worker-models` and `worker-knowledge` in parallel.

---

## Open Questions

None.
