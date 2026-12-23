# Report: byte-level progress for `models download`

## Outcome
Done (mocked/offline validation only; no live download run).

## What changed and why
- **Finding:** in the installed huggingface_hub 0.35.3 (loaded from the global Python310 site-packages, because `.venv/pyvenv.cfg` has `include-system-site-packages = true`), `snapshot_download(tqdm_class=...)` is used **only** for the whole-file "Fetching N files" bar. The docstring says so: "tqdm_class is not passed to each individual download". Per-file bytes reach `http_get` and `xet_get` bars, and `xet_get` passes hf_xet `progress_updater=[lambda b: bar.update(b)]`. Both create their bars with `huggingface_hub.utils.tqdm._get_progress_bar_context`, which looks up the module-global `huggingface_hub.utils.tqdm.tqdm` each time it runs. Polling the filesystem would not help, because xet `.incomplete` files stay 0 bytes until they finish.
- `src/openredundancy/models.py`:
  - `filter_repo_paths` / `expected_download_bytes`: these copy snapshot_download's allow/ignore glob rules (fnmatch, where a trailing `/` matches the whole folder) to compute the expected total.
  - `_repo_file_sizes` holds the repo-tree size listing that was previously inline. `list_hub_files` now calls it and behaves the same as before.
  - `_ByteProgress`: a thread-safe byte total shared across files. It ignores zero and negative updates, so counts only go up, and it clamps at the total. Already-complete local files are counted as a starting baseline.
  - `_count_hub_file_bytes`: a context manager. While snapshot_download runs, it swaps `huggingface_hub.utils.tqdm.tqdm` for a silent counting subclass and always restores the original in `finally` (guarded by a lock). If the module or attribute is missing, it does nothing.
  - `download_model(..., progress_cb=None)`: when a callback is given, it lists repo sizes to get the total (best-effort; if listing fails the total is `None`). It hides the misleading "Fetching N files" bar with a silent `tqdm_class` (a supported parameter), reports `(downloaded, total)` and finishes at the total. Without a callback the behaviour is unchanged.
- `src/openredundancy/cli.py`: `models download` now shows a Rich progress bar (percent, downloaded/total, speed, ETA) driven by `progress_cb`. models.py still does not import cli.
- `tests/test_models.py`: 4 new tests:
  - filter/total math
  - monotonic byte callbacks through the real `_get_progress_bar_context`, with float xet-style increments and a check that the patch is restored
  - total=None when listing fails
  - baseline counting of already-present files
- `README.md`: one comment line in the download section.

## Commands run and observed results
- `.venv\Scripts\python.exe -m pytest -q` -> `94 passed in 5.95s` (first run: 1 failed, a test bug where `huggingface_hub.utils.tqdm` resolves to the class; fixed by using `importlib.import_module`)
- `.venv\Scripts\python.exe -m ruff check src tests` -> `All checks passed!` (after fixing one E501)
- `node tools\merit\working-docs-audit.mjs` -> `working-docs: passed (2 documents)`
- thread_map with `_silent_tqdm_class()` -> returned `[2, 4, 6]` with no bar printed

## Not verified
- No live Hub download, so it is unconfirmed whether real hf_xet callbacks arrive often enough for a smooth bar. The code path is the one `xet_get` uses in 0.35.3.
- The hook depends on a huggingface_hub internal (the module-global `tqdm` in `utils/tqdm.py`). A future hub version could change it. In that case the bar falls back to total-only plus a final jump to 100%, and the download itself still works.
- Partial `.incomplete` resume bytes (HTTP resume) are not counted as a baseline. Counting `initial` would double-count on `http_get` retry recursion, so the bar may finish with a jump.

## Open questions / contradictions
- The venv loads huggingface_hub from the global site-packages (system-site-packages enabled), not from `.venv`. hf_xet is installed in `.venv`.
- In my shell, hf_xet tried to log under `F:\HuggingFaceHome\xet\logs` (an inherited env var) during a bare `import hf_xet` outside `apply_environment`. Worth checking that `apply_environment` also pins `HF_XET_CACHE` and the xet log dir inside the data root. Out of scope here.
