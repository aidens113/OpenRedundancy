# Agent Instructions: OpenRedundancy

The global rules (roles, model routing, workflow modes, delegation, automatic git management)
load from MeritPrompts for every session. This file adds what is specific to `OpenRedundancy`
and wins where the two conflict. Project-local copies of MeritPrompts hooks, agents, skills,
and tools live inside this repository (`.claude/`, `.agents/`, `tools/merit/`) so the project
remains usable even completely offline.
Claude sessions: read [CLAUDE.md](CLAUDE.md). Codex sessions: read [CODEX.md](CODEX.md). Gemini sessions: read [GEMINI.md](GEMINI.md).

## Purpose

`OpenRedundancy` is a Python offline emergency-preparedness platform that downloads open-source
Hugging Face models (across multiple task types via `transformers`) and reference knowledge
corpora (such as Wikipedia dumps, Kiwix/web archives, Hugging Face datasets, and local
document collections) when internet connectivity is available, and lets the user run local
inference and full-text knowledge retrieval completely offline.

## Standing User Rules

1. **All data MUST live on the `F:` drive.** Model weights, Hugging Face caches (`HF_HOME`,
   `HF_HUB_CACHE`, `HF_DATASETS_CACHE`), PyTorch/pip caches, downloaded Wikipedia/knowledge
   files, SQLite FTS5 indexes, temporary download staging, and local virtual environments MUST
   be stored on `F:` (default root: `F:\openmodels\OpenRedundancy\data`, overrideable only to
   another `F:` path via `OPENREDUNDANCY_HOME`). This is enforced mechanically in
   `src/openredundancy/config.py`; never bypass it or let caches spill onto `C:`.
2. **Offline commands MUST make zero network calls.** Offline inference (`models run`,
   `models chat`, `ask`) and offline knowledge queries (`knowledge search`, `knowledge read`)
   MUST lock `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `HF_DATASETS_OFFLINE=1`, and pass
   `local_files_only=True`.

## Start Here

Read the [handoff](docs/working/handoff.md) if it exists, then the
[working document index](docs/working/README.md) and the `Current State` of the relevant
document.

- Read [docs/architecture/overview.md](docs/architecture/overview.md) before changing storage
  layout, CLI contracts, model task adapters, or knowledge indexing formats. Skip it for small
  isolated bug fixes where the module is already clear.
- Workers read only their brief, the files it names, and the `Current State` it points to.

## Repository Boundary

- `src/openredundancy/`: core Python package (config, registry, models, knowledge, CLI).
  Dependency direction: `cli` -> `models` / `knowledge` -> `registry` -> `config`. No module
  may import `cli`.
- `tests/`: pytest suite. Tests must never write to real user `data/` or trigger real network
  downloads.
- `docs/architecture/`: durable design and CLI/storage contracts.
- `docs/working/`: active plans, briefs, worker reports, and ledgers per
  [agent-working-doc-protocol.md](docs/working/agent-working-doc-protocol.md).
- `.claude/`, `.agents/`, `tools/merit/`: project-local MeritPrompts hooks, agent definitions,
  skills, and workflow tools.
- **Never commit**: `data/`, `.venv/`, downloaded models, Wikipedia dumps, SQLite indexes,
  Hugging Face tokens (`HF_TOKEN`, `.env`), or caches.

## Code Structure

- `src/openredundancy/config.py`: `F:` drive enforcement, storage directory layout, environment
  locking (`apply_environment`), and `doctor` diagnostics.
- `src/openredundancy/registry.py`: atomic JSON manifest (`registry.json`) for installed models
  and knowledge bases.
- `src/openredundancy/models.py`: multi-type Hugging Face model downloader (`snapshot_download`),
  auto task detection, offline `transformers` runner/chat, RAG context builder, curated catalog.
- `src/openredundancy/knowledge.py`: Wikipedia XML/bz2 streaming parser, URL/HF/local document
  ingester, SQLite FTS5 BM25 indexer and offline search/reader, curated knowledge catalog.
- `src/openredundancy/cli.py`: Typer + Rich CLI (`openredundancy` / `ored`).
- `tests/test_*.py`: mirrored unit and CLI tests.

## Validation

Run the narrowest relevant checks while iterating. Run these before the final response for a
code change, and pass them as `--check` to `branch.mjs finish` and `promote`:

```bash
.venv/Scripts/python.exe -m pytest -q && .venv/Scripts/python.exe -m ruff check src tests && node tools/merit/working-docs-audit.mjs
```

Automated tests mock Hugging Face downloads and `transformers` model loading so they run
fast and offline without downloading multi-gigabyte weights. Live model downloads, GPU
inference, and multi-GB Wikipedia dumps are not proven by unit tests alone; note explicitly
what was exercised live vs. mocked.

## Live Validation

- Never launch multi-GB model or Wikipedia downloads automatically during routine validation
  without explicit user direction (and always verify free space on `F:` first).
- To smoke-test the CLI live without network downloads, run
  `.venv/Scripts/openredundancy.exe doctor` and `.venv/Scripts/openredundancy.exe status`.
- Preserve any user-downloaded models and knowledge databases under `data/`; live tests must
  never delete or overwrite user data.

## Documentation Maintenance

After a substantial change, update the authored documentation in the same unit of work unless
the user says not to. Keep current-state design in `docs/architecture/overview.md`, user-facing
usage in `README.md`, and task plans/ledgers in `docs/working/`. Changes to CLI commands,
storage layout on `F:`, `registry.json` schema, or offline enforcement rules require updating
`docs/architecture/overview.md` and `README.md` in the same unit.
