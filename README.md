# OpenRedundancy

Offline emergency-preparedness AI and knowledge platform powered by Python, Hugging Face
`transformers`, and SQLite FTS5.

Use the `openredundancy` (or `ored`) CLI while online to download open-source Hugging Face
models of many types and reference knowledge archives (Wikipedia dumps, web archives, Hugging
Face datasets, and local document libraries) strictly onto your **`F:` drive**, then run local
inference, chat, full-text search, and grounded Q&A **100% offline**.

## Key Guarantees

- **Strict `F:` drive storage**: Every model weight, Hugging Face cache (`HF_HOME`), PyTorch
  cache, pip cache, Wikipedia dump, and SQLite FTS5 index is forced onto `F:` (default:
  `F:\openmodels\OpenRedundancy\data`). Attempting to configure a non-`F:` data directory fails
  immediately with `StorageLocationError`.
- **Hard offline lock**: All offline inference and search commands lock `HF_HUB_OFFLINE=1`,
  `TRANSFORMERS_OFFLINE=1`, `HF_DATASETS_OFFLINE=1`, and pass `local_files_only=True`.
- **Multi-type Hugging Face models**: Supports causal LLMs (`text-generation`), seq2seq
  (`text2text-generation`, `summarization`, `translation`), extractive QA
  (`question-answering`), embeddings (`feature-extraction`), speech-to-text
  (`automatic-speech-recognition`), classification (`text-classification`,
  `zero-shot-classification`), and vision (`image-to-text`).
- **Offline knowledge & RAG**: Streams MediaWiki `.xml` / `.xml.bz2` Wikipedia dumps, local
  Markdown/TXT/HTML/JSONL/CSV libraries, downloaded archives, or HF datasets into portable
  SQLite FTS5 full-text indexes that can be searched standalone or fed into local models via
  `openredundancy ask`.

## Setup (on `F:`)

```powershell
# Ensure pip cache and venv stay on F:
$env:PIP_CACHE_DIR = "F:\openmodels\OpenRedundancy\data\cache\pip"
python -m venv --system-site-packages F:\openmodels\OpenRedundancy\.venv
F:\openmodels\OpenRedundancy\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

Verify your environment and `F:` drive configuration:

```powershell
.venv\Scripts\openredundancy.exe doctor
.venv\Scripts\openredundancy.exe status
```

## CLI Quick Reference

### Online Downloads (require internet, install strictly to `F:`)

```powershell
# Browse curated starter models & knowledge sources
openredundancy models catalog
openredundancy knowledge catalog

# Download Hugging Face models of any supported task type
openredundancy models download Qwen/Qwen2.5-3B-Instruct --task text-generation
openredundancy models download openai/whisper-small --task automatic-speech-recognition
openredundancy models download BAAI/bge-small-en-v1.5 --task feature-extraction

# Download & index Simple English Wikipedia (~250 MB compressed) or full English Wikipedia
openredundancy knowledge download-wikipedia --edition simple
openredundancy knowledge download-wikipedia --edition en

# Download any archive URL (e.g., Kiwix ZIM, manual, dataset) to F:
openredundancy knowledge download-url survival-manual https://example.org/manual.txt --index

# Ingest local files/folders (Markdown, TXT, HTML, JSONL, CSV, Wikipedia XML/bz2)
openredundancy knowledge ingest local-notes F:\notes --title "Local Survival Notes"
```

### Offline Usage (zero internet required)

```powershell
# Inspect local inventory
openredundancy models list
openredundancy knowledge list

# Search offline Wikipedia / knowledge bases
openredundancy knowledge search "water purification boiling"
openredundancy knowledge read simplewiki "Water purification"

# Run any local Hugging Face model strictly offline
openredundancy models run qwen2.5-3b-instruct --prompt "How do I purify water without power?"

# Grounded offline Q&A (searches local knowledge bases -> passes context to local model)
openredundancy ask qwen2.5-3b-instruct "How do I purify water without power?" --kb simplewiki

# Interactive offline chat (with optional live local knowledge retrieval)
openredundancy models chat qwen2.5-3b-instruct --kb simplewiki
```

## Validation & Tests

```powershell
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m ruff check src tests
node tools/merit/working-docs-audit.mjs
```

## Documentation & Agent Workflow

- [AGENTS.md](AGENTS.md), [CLAUDE.md](CLAUDE.md), [CODEX.md](CODEX.md), [GEMINI.md](GEMINI.md):
  project-adapted MeritPrompts rules (with project-local hooks, agents, skills, and tools in
  `.claude/`, `.agents/`, and `tools/merit/`).
- [docs/architecture/overview.md](docs/architecture/overview.md): storage layout, offline
  guarantees, and module contracts.
- [docs/working/README.md](docs/working/README.md): working-document index and protocol.
