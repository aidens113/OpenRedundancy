# OpenRedundancy Architecture Overview

## Mission

`OpenRedundancy` is an offline-first emergency knowledge and open-source AI toolkit built in
Python around Hugging Face `transformers` and SQLite FTS5. While internet connectivity is
available, the CLI downloads open-source models of many types and reference knowledge archives
(Wikipedia dumps, web/Kiwix archives, Hugging Face datasets, and local document collections)
into a single local data root. When internet connectivity is degraded or unavailable, the exact
same CLI operates 100% offline against that local store.

## Data-Root Storage Layout

Every byte of downloaded data, cache, index, staging temp data, and local metadata is
mechanically kept inside one data root. `src/openredundancy/config.py` validates every derived
path (`model_path`, `knowledge_path`, `index_path`, `ensure_directories`, download targets, and
registered model directories) via `ensure_within_root()` and refuses any path that resolves
outside the data root with `StorageLocationError`. No drive letter is hard-coded.

Default root: `<repo>\data`, where `<repo>` is the project root containing
`src/openredundancy` (`config.PROJECT_ROOT`). Override with `OPENREDUNDANCY_HOME` (any absolute
path) or the `--data-dir` CLI option.

```text
<repo>\
  .venv\                         Isolated Python virtual environment
  data\                          Gitignored local store (default data root; all persistent data)
    registry.json                Atomic manifest of installed models and knowledge bases
    bin\
      llama.cpp\                 Managed offline llama.cpp binaries for GGUF models
    models\
      <model-slug>\              Self-contained HF snapshot (local_dir_use_symlinks=False)
    knowledge\
      <source-id>\               Raw downloaded dumps / archives / copied documents
    indexes\
      <source-id>.sqlite         SQLite FTS5 BM25 full-text search database
    cache\
      huggingface\               HF_HOME
        hub\                     HF_HUB_CACHE
        datasets\                HF_DATASETS_CACHE
      torch\                     TORCH_HOME
      pip\                       PIP_CACHE_DIR
    tmp\                         Temporary staging for downloads/extractions
```

## Offline Enforcement Contract

Before importing or invoking Hugging Face / `transformers` in any offline command
(`models run`, `models chat`, `ask`):

1. `apply_environment(config, offline=True)` redirects `HF_HOME`, `HF_HUB_CACHE`,
   `HF_DATASETS_CACHE`, `HF_XET_CACHE`, `TORCH_HOME`, `XDG_CACHE_HOME`, and `PIP_CACHE_DIR` into the data root.
2. It locks `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `HF_DATASETS_OFFLINE=1`, and
   `HF_HUB_DISABLE_TELEMETRY=1`.
3. `transformers` loaders load directly from the registered local directory in the data root with
   `local_files_only=True`.

Offline knowledge commands (`knowledge search`, `knowledge read`) open local SQLite FTS5 files
in read-only/local mode and perform zero network I/O.

## Module Boundaries

Dependency flow is strictly unidirectional:

```text
cli.py
  ├── models.py ────┐
  └── knowledge.py ─┴──▶ registry.py ──▶ config.py
```

- **`config.py`**: Data-root containment (`ensure_within_root`), directory paths, environment
  variable locking, and `doctor` diagnostics (`storage_ok`, plus `leaked_env` for cache variables
  that resolve outside the data root).
- **`registry.py`**: Atomic JSON persistence (`registry.json`) via same-directory temp file +
  `os.replace`, tracking `ModelRecord` and `KnowledgeRecord`. Schema 2 stores `local_path` and
  `index_path` relative to the data root (the registry's folder), so the store survives moving
  the folder or the disk getting a new drive letter. Schema 1 absolute paths are rebased onto
  the current data root on load and rewritten as relative paths on the next save.
- **`models.py`**: Multi-task Hugging Face support (`text-generation`, `image-text-to-text`,
  `image-to-text`, `text2text-generation`, `summarization`, `translation`, `question-answering`,
  `feature-extraction`, `automatic-speech-recognition`, `text-classification`,
  `zero-shot-classification`, `auto`), live Hugging Face Hub search (`search_hub_models`),
  repo/URL/catalog-key resolution (`resolve_model_repo_id`), snapshot download into the data root, task
  auto-detection from `config.json`, offline inference & chat, RAG prompt augmentation from
  local knowledge hits, and a curated catalog of modern open-source models.
- **`knowledge.py`**: Curated offline knowledge catalog (Simple/Full English Wikipedia XML
  dumps, Kiwix ZIM pointers), streaming MediaWiki XML / `.xml.bz2` parser with wikitext
  cleanup, resumable streaming HTTP downloader with SHA-256 verification, recursive local file
  ingester (`.md`, `.txt`, `.html`, `.json`, `.jsonl`, `.csv`, `.xml`, `.bz2`), optional
  Hugging Face dataset ingester, and SQLite FTS5 BM25 indexer/searcher/reader.
- **`gguf.py`**: Offline GGUF model discovery (split-shard grouping, auxiliary file filtering,
  `mmproj` pairing, quant selection), `llama.cpp` runtime discovery (managed `data/bin/llama.cpp`,
  sibling `../llama.cpp/build/bin`, `OPENREDUNDANCY_LLAMA_CPP_BIN`, or `PATH`), prebuilt release
  installer (`install_llama_cpp_runtime`), and strictly offline GGUF inference (`run_gguf_offline`).
- **`session.py`**: Persistent offline `ModelSession` layer (`GgufServerSession` via loopback-only
  `127.0.0.1` `llama-server` with Windows kill-on-close Job Object + process-tree cleanup and SSE
  streaming + TPS metrics; `TransformersSession` via in-process `TextIteratorStreamer` + VRAM
  release on unload).
- **`wizard.py`**: Stateful interactive CLI wizard (`openredundancy wizard` / `shell` / `models chat`)
  for guided model/quant/KB loading, live token streaming with tok/s stats, offline `/search` &
  `/read`, `/unload`, and guaranteed unload on exit/Ctrl+C.
- **`cli.py`**: Typer + Rich command-line tool exposed as `openredundancy` and `ored`.

## Project-Local MeritPrompts Setup

To remain self-contained even offline without external repositories:
- Root instructions: `AGENTS.md`, `CLAUDE.md`, `CODEX.md`, `GEMINI.md`.
- Claude hooks, agents, skills, and project settings: `.claude/hooks/`, `.claude/agents/`,
  `.claude/skills/`, `.claude/settings.json`.
- Antigravity/Gemini subagent definitions: `.agents/agents/`.
- Local workflow tools & templates: `tools/merit/` (`branch.mjs`, `working-docs-audit.mjs`,
  `usage-report.mjs`, `publish.mjs`, `templates/`).
- Working memory: `docs/working/`.
