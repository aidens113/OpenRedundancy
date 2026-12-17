# Worker Report: worker-models

## Outcome
Done

## What changed and why
- Created `src/openredundancy/models.py`:
  - `SUPPORTED_TASKS`: covers `auto`, `text-generation`, `text2text-generation`, `summarization`, `translation`, `question-answering`, `feature-extraction`, `automatic-speech-recognition`, `text-classification`, `zero-shot-classification`, and `image-to-text`.
  - `CatalogModel`, `MODEL_CATALOG`, `list_catalog`, and `get_catalog_entry`: curated open-source Hugging Face models spanning `tiny/cpu` and `rtx-3060-12gb` tiers across text generation, text2text, summarization, QA, embeddings, Whisper ASR, translation, zero-shot classification, and image-to-text.
  - `detect_task_from_config(model_dir)`: inspects `config.json` (`architectures`, `model_type`, `task_specific_params`, `id2label`) to infer the appropriate task and return `(task, architectures)`.
  - `download_model(...)`: enforces `F:` storage via `config.model_path(...)`, calls `config.ensure_directories()` and `apply_environment(config, offline=False)` **before** importing `huggingface_hub`, invokes `snapshot_download(..., local_dir=str(target_dir), local_dir_use_symlinks=False, cache_dir=str(config.hf_hub_cache), revision=revision, ...)`, auto-detects task when `task="auto"`, computes on-disk size, and persists a `ModelRecord` via `Registry.upsert_model`.
  - `format_rag_prompt(...)` and `format_chat_prompt(...)`: inject offline reference excerpts with titles and sources cleanly into grounded prompts.
  - `run_model_offline(...)`: calls `apply_environment(config, offline=True)` **before** importing `transformers`, validates the registry entry and local model directory on `F:`, loads `AutoTokenizer.from_pretrained(..., local_files_only=True)` for text tasks and passes `model_kwargs={"local_files_only": True}` to `transformers.pipeline`, supports all task types (including chat templates for instruct models, QA with context, mean-pooled 1D vectors + `dimensions` for `feature-extraction`, `candidate_labels` for `zero-shot-classification`, and local file path validation rejecting URLs for ASR and `image-to-text`).
  - `remove_model(...)`: removes the model from `Registry` and optionally deletes its local directory while refusing to delete any path outside `config.models_dir`.
  - Custom errors: `ModelNotFoundError(LookupError)` and `ModelOfflineError(RuntimeError)`.
- Created `tests/test_config.py`: covers `F:` drive enforcement rejecting `C:`/`D:`, `StorageConfig` directory layout, `load_storage_config`, `sanitize_slug` normalization and traversal guards, `apply_environment` online/offline locking, and `run_doctor` structure + leaked-env detection.
- Created `tests/test_registry.py`: covers atomic JSON save/load without leftover `.tmp` files, model/knowledge CRUD, case-insensitive `repo_id` and slug lookup variants, invalid JSON fallback, and `directory_size_bytes`.
- Created `tests/test_models.py`: covers `SUPPORTED_TASKS`, `MODEL_CATALOG`, `detect_task_from_config` across all 10 concrete tasks plus missing/corrupt configs, mocked `snapshot_download` verifying `F:` `local_dir` and `local_dir_use_symlinks=False`, hard offline lock (`HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `HF_DATASETS_OFFLINE=1`, `local_files_only=True`), RAG/chat prompt formatting, all offline task handlers, error cases, and `remove_model` safety guards.

## Commands run and observed results
1. `$env:PYTHONPATH='src'; python -m pytest -q tests/test_config.py tests/test_registry.py tests/test_models.py`
   - Failed during pytest startup before test collection: `ModuleNotFoundError: No module named 'pytest_xprocess'` inside system site-packages `anchorpy/pytest_plugin.py` (unrelated third-party pytest11 entrypoint installed in global Python 3.10).
2. `$env:PYTHONPATH='src'; $env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'; python -m pytest -q tests/test_config.py tests/test_registry.py tests/test_models.py`
   - Observed: `46 passed in 2.65s` (exit code 0).
3. `python -m ruff check src/openredundancy/models.py tests/test_config.py tests/test_registry.py tests/test_models.py`
   - Observed: `All checks passed!` (exit code 0).

## Not verified
- Live Hugging Face downloads (`snapshot_download` against huggingface.co) and live `transformers` / GPU inference on real model weights were not run (all HF/transformers calls are mocked in unit tests).
- Running pytest inside the yet-to-be-created `F:`-drive `.venv` was not run because `.venv` has not been created yet.

## Open questions or contradictions found
- **System Python `anchorpy` pytest plugin conflict**: Global Python 3.10 has `anchorpy` installed, whose `pytest11` entrypoint fails with `ModuleNotFoundError: No module named 'pytest_xprocess'` whenever pytest runs with plugin autoloading enabled. When creating `.venv` with `--system-site-packages`, the lead supervisor should consider either adding `-p no:anchorpy` to `[tool.pytest.ini_options].addopts` in `pyproject.toml` or keeping `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` / installing without broken global plugins so `.venv/Scripts/python.exe -m pytest -q` succeeds out of the box.
