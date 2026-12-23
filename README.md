# OpenRedundancy

Offline emergency-preparedness AI and knowledge platform powered by Python, Hugging Face
`transformers`, and SQLite FTS5.

Use the `openredundancy` (or `ored`) CLI while online to download open-source Hugging Face
models of many types and reference knowledge archives (Wikipedia dumps, web archives, Hugging
Face datasets, and local document libraries) into a single local **data root** (default:
`data\` inside the repository), then run local
inference, chat, full-text search, and grounded Q&A **100% offline**.

## Key Guarantees

- **Single data root**: Every model weight, Hugging Face cache (`HF_HOME`), PyTorch
  cache, pip cache, Wikipedia dump, and SQLite FTS5 index lives under one data root (default:
  `<repo>\data`; override with the `OPENREDUNDANCY_HOME` environment variable or `--data-dir`).
  Any managed path that would resolve outside the data root fails immediately with
  `StorageLocationError`, and `doctor` flags cache variables pointing outside it.
- **Hard offline lock**: All offline inference and search commands lock `HF_HUB_OFFLINE=1`,
  `TRANSFORMERS_OFFLINE=1`, `HF_DATASETS_OFFLINE=1`, and pass `local_files_only=True`.
- **Multi-type Hugging Face & GGUF models**: Supports **any** Hugging Face repository (`org/model`,
  full `huggingface.co` URL, or catalog short key) across both Hugging Face `transformers`
  (`safetensors`: causal LLMs, vision-language `image-text-to-text`, seq2seq, summarization,
  translation, QA, embeddings, Whisper ASR, classification) **and** `.gguf` quantized models
  (including multi-quant repos and split shards) via `llama.cpp` in the data root.
- **Offline knowledge & RAG**: Streams MediaWiki `.xml` / `.xml.bz2` Wikipedia dumps, local
  Markdown/TXT/HTML/JSONL/CSV libraries, downloaded archives, or HF datasets into portable
  SQLite FTS5 full-text indexes that can be searched standalone or fed into local models via
  `openredundancy ask`.

## Setup

Run from the repository root:

```powershell
# Keep the pip cache inside the data root
$env:PIP_CACHE_DIR = "$PWD\data\cache\pip"
python -m venv --system-site-packages .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

Verify your environment and data-root configuration:

```powershell
.venv\Scripts\openredundancy.exe doctor
.venv\Scripts\openredundancy.exe status
```

## CLI Quick Reference

### Online Downloads (require internet, install strictly into the data root)

```powershell
# Browse curated modern models or search all of Hugging Face Hub live
openredundancy models catalog
openredundancy models search "qwen3" --task text-generation
openredundancy knowledge catalog

# Inspect files & sizes inside a multi-quant repo before downloading
openredundancy models files org/multi-quant-repo --filter "*Q8_0*"

# Download ANY Hugging Face model (by repo ID, full HF URL, or short catalog key);
# shows a live byte-level bar (GB done / total, MB/s, ETA) across all matched files
openredundancy models download qwen3-4b
openredundancy models download Qwen/Qwen3-VL-4B-Instruct
openredundancy models download https://huggingface.co/openai/whisper-large-v3-turbo
openredundancy models download org/multi-quant-repo --allow "*Q8_0*" --allow "*.json"
openredundancy models download BAAI/bge-m3 --task feature-extraction

# Download & index Simple English Wikipedia (~250 MB compressed) or full English Wikipedia
openredundancy knowledge download-wikipedia --edition simple
openredundancy knowledge download-wikipedia --edition en

# Download any archive URL (e.g., Kiwix ZIM, manual, dataset) into the data root
openredundancy knowledge download-url survival-manual https://example.org/manual.txt --index

# Ingest local files/folders (Markdown, TXT, HTML, JSONL, CSV, Wikipedia XML/bz2)
openredundancy knowledge ingest local-notes .\notes --title "Local Survival Notes"
```

### Offline Usage (zero internet required)

```powershell
# Inspect local inventory
openredundancy models list
openredundancy knowledge list

# Search offline Wikipedia / knowledge bases
openredundancy knowledge search "water purification boiling"
openredundancy knowledge read simplewiki "Water purification"

# Install portable llama.cpp runtimes into the data root (all = cuda + vulkan + cpu for any PC!)
openredundancy runtime install-llama-cpp --backend all
openredundancy runtime status

# Launch the interactive offline wizard (load model ONCE, stream chat + tok/s, search KBs, auto-unload)
openredundancy wizard
openredundancy shell

# Or jump directly into persistent streaming chat with a model + Wikipedia RAG
openredundancy models chat miaomiao1233--qwen4-35b-a3b-uncensored-q8-gguf --kb wikipedia-simple

# One-shot offline commands (loads model for a single command and exits)
openredundancy models run qwen--qwen3-4b --prompt "How do I purify water without power?"
openredundancy models run miaomiao1233--qwen4-35b-a3b-uncensored-q8-gguf --gguf UD-Q4_K_XL --prompt "Explain water boiling"
openredundancy models run qwen--qwen3-vl-4b-instruct --image .\diagram.png --prompt "Explain this circuit"
openredundancy ask qwen--qwen3-4b "How do I purify water without power?" --kb wikipedia-simple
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
