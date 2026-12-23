# Worker report: drive-agnostic storage

## Outcome

Done for the code and docs in the brief. There is one open problem outside the brief: the user's real `data/registry.json` still holds absolute `F:\...` paths (see Open questions).

## What changed and why

- `src/openredundancy/config.py`: I deleted `REQUIRED_DRIVE`. Added `PROJECT_ROOT = Path(__file__).resolve().parents[2]`, and `DEFAULT_DATA_DIR = PROJECT_ROOT / "data"`. `ensure_f_drive` is replaced by `ensure_within_root(path, root)`, plus `is_within_root(path, root)`. Both use `Path.resolve()` and `is_relative_to`, so a sibling folder whose name merely starts with the same text (`data-other`) is still rejected. I removed `allow_non_f_drive` from `StorageConfig` and `load_storage_config`. `StorageConfig` now resolves `data_dir` (an empty value raises `StorageLocationError`) and gains `ensure_inside(path)`. `model_path`, `knowledge_path`, `index_path` and `ensure_directories` all check the path is inside the root. In the doctor report, `drive_ok` is renamed `storage_ok` (true when `data_dir` is absolute and every derived folder is inside it). `leaked_env` now lists any `_CACHE_ENV_KEYS` variable that does not resolve inside the data root.
- `__init__.py`: exports changed: `REQUIRED_DRIVE` and `ensure_f_drive` removed; `PROJECT_ROOT`, `ensure_within_root` and `is_within_root` added.
- `gguf.py`, `knowledge.py`, `models.py`, `session.py`: every `ensure_f_drive(x, allow_non_f_drive=cfg.allow_non_f_drive)` became `ensure_within_root(x, cfg.data_dir)`. `F:` wording became "data root".
- `cli.py`, `wizard.py`, `registry.py`: help text, docstrings and table titles no longer mention a drive. Doctor and status labels are now "Storage root", "Storage root valid", "LEAKED OUTSIDE DATA ROOT" and "No cache vars pointing outside the data root".
- Tests: all tests use `tmp_path` data roots, and all `F:`/`C:` path literals and `allow_non_f_drive` are gone. New tests in `test_config.py`:
  - the default root is project-relative
  - the root itself and its children are accepted
  - `..` escapes are rejected (3 cases), as is the sibling-prefix case
  - an empty root is rejected
  - `OPENREDUNDANCY_HOME` and an explicit path override the default
  - doctor flags `HF_HOME` when it points outside the root

  `test_cli.py` now checks that a `--data-dir` override works and that a `StorageLocationError` surfaces as exit 1. `test_models.py` and `test_knowledge.py` assert the containment rule.
- Docs: README.md, AGENTS.md (Standing User Rule 1 reworded as briefed, plus three other F: mentions), CLAUDE.md, CODEX.md, the pyproject.toml description and docs/architecture/overview.md. I did not touch `docs/working/` history.
- Line endings: my scripted rewrites briefly turned LF into CRLF in the src files; I converted them back to LF.

## Commands run and observed results

- `.venv\Scripts\python.exe -m pip install -e ".[dev]" --no-deps` (with `PIP_CACHE_DIR` set to the repo data cache) printed "Successfully installed openredundancy-0.1.0". The exit code was 1 only because pip's stderr went through PowerShell's `2>&1`.
- `.venv\Scripts\python.exe -m pytest -q` printed `88 passed in 5.13s`.
- `.venv\Scripts\python.exe -m ruff check src tests` printed `All checks passed!`. Before that I fixed one import-order issue with `--fix --select I001` and shortened 9 lines that were over 100 characters.
- `node tools/merit/working-docs-audit.mjs` printed `working-docs: passed (2 documents)`.
- `.venv\Scripts\openredundancy.exe status` showed Data root `E:\openmodels\OpenRedundancy\data` and Storage root valid `yes`.
- `.venv\Scripts\openredundancy.exe doctor` showed Storage root `OK` at `E:\openmodels\OpenRedundancy\data`, but Cache env vars `LEAKED OUTSIDE DATA ROOT` with `HF_HOME=F:/HuggingFaceHome/`. That is a real user-level Windows environment variable (`[Environment]::GetEnvironmentVariable('HF_HOME','User')` returns `F:/HuggingFaceHome/`), so the check is working as designed. Commands call `apply_environment`, which overrides it inside the process, but the doctor's overall `ok` is False until the user removes or changes that variable.
- Drive-letter search, using the brief's `Select-String` pattern: the only remaining hits are `D:/MeritClaude/...` in CLAUDE.md:12, CODEX.md:4,7,17 and GEMINI.md:4,7,19,20. These are paths to the external MeritPrompts tooling install, not OpenRedundancy data, and the global installer writes them. I left them alone. There are no hits in src, tests, README, AGENTS.md, pyproject.toml or the architecture docs.

## Not verified

- I did not run a live model inference or download; the tests mock both.
- I did not run the `wizard`.

## Open questions or contradictions found

1. **The real registry still points at the old drive.** The user's `data/registry.json` stores absolute `local_path` and `index_path` values under `F:\openmodels\OpenRedundancy\data\...`; that is all 11 models plus `wikipedia-simple`. The files actually live under `E:\openmodels\OpenRedundancy\data\...` (`Test-Path data\models\qwen--qwen3-1.7b` returns True, the F: path returns False). `models info qwen--qwen3-1.7b` reports "On disk: MISSING".
   - With the new rule, running any of these models raises `StorageLocationError`, because the recorded path is outside the data root. The old code failed too, with "directory does not exist".
   - The underlying fix is in `registry.py`: store paths relative to the data root, and rebase legacy absolute paths that contain a `models\`, `knowledge\` or `indexes\` segment when loading. That is a `registry.json` schema change with docs to update, and it is outside this brief.
   - I did not edit `data/registry.json` (user data).
2. **`OPENREDUNDANCY_HOME` must point at the data root.** It is itself in `_CACHE_ENV_KEYS`. If it is set to something other than the data root in use (for example together with `--data-dir`), doctor reports it as leaked. That matches the brief's definition.
