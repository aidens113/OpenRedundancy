# Worker Report: worker-knowledge

## Outcome

Done

## What Changed and Why

- Created `src/openredundancy/knowledge.py`:
  - Defined `KnowledgeError` and `KnowledgeNotFoundError`, `WIKIPEDIA_EDITIONS` (`"simple"` and `"en"` Wikimedia latest `pages-articles.xml.bz2` URLs), and `KNOWLEDGE_CATALOG` (Simple/Full English Wikipedia XML bz2 dumps plus Kiwix ZIM archives for Simple/Full Wikipedia, WikiMed, and iFixit).
  - Implemented `clean_wikitext(raw)` using stdlib regexes and balanced block scanners to strip MediaWiki comments, `<ref>`/block tags, wikitables `{|...|}`, nested `{{...}}` templates/infoboxes, `[[File:...]]`/`[[Image:...]]`/`[[Category:...]]` links, HTML tags, and formatting while preserving readable prose, wikilink labels, and headings.
  - Implemented streaming `iter_wikipedia_xml(xml_path, max_articles=...)` supporting `.xml`, `.xml.bz2`, and `.xml.gz` via `xml.etree.ElementTree.iterparse` with incremental element/root clearing for low RAM usage, skipping non-namespace-0 pages and `<redirect>`/`#REDIRECT` pages.
  - Implemented stdlib `sqlite3` FTS5 indexing and strictly offline search:
    - `build_fts_index(index_path, docs, batch_size=500)` writes atomically via a same-directory `.tmp` SQLite file and `os.replace`, creates `documents` + `docs_fts` (`porter unicode61`) with sync triggers, and cleans up temp files on failure.
    - `search_knowledge(config, registry, query, source_id=..., limit=5)` locks offline env via `apply_environment(config, offline=True)`, opens indexes read-only (`?mode=ro`), ranks via BM25 across one or all sources, and safely falls back to quoted alphanumeric terms on FTS5 syntax errors.
    - `get_document(config, registry, source_id, doc_identifier)` retrieves full documents strictly offline by exact `doc_key` or case-insensitive `title`.
  - Implemented online downloaders enforcing `config.ensure_directories()` and `F:` storage:
    - `download_file(url, dest, resume=True, timeout=30, progress_cb=...)` streams to a `.part` file with HTTP Range resume (206 append, 416 recovery), SHA-256 computation, and atomic rename.
    - `download_wikipedia(...)` and `download_url_source(...)` store files under `config.knowledge_path(...)`, optionally index into `config.index_path(...)`, and upsert `KnowledgeRecord` entries in `Registry`.
  - Implemented offline `ingest_local_path(...)` (single file or recursive directory supporting `.md`, `.txt`, `.rst`, `.html`/`.htm` via BeautifulSoup, `.json`, `.jsonl`, `.csv`, `.xml`, `.xml.bz2`, and optional `.pdf` via `pypdf`) and `remove_knowledge(...)` (safely deletes only managed files inside `config.knowledge_dir` / `config.indexes_dir`, preserving external uncopied user folders).
- Created `tests/test_knowledge.py`:
  - 11 unit tests covering catalog/editions, wikitext cleanup, streaming `.xml` and `.xml.bz2` parsing (redirects, namespaces, `max_articles`), multi-format local folder ingestion and error handling, atomic FTS5 indexing and temp-file cleanup, single/multi-source BM25 search with special/malformed queries, `get_document` by key and title, mocked `download_file` (fresh, HTTP 206 resume, HTTP 416 recovery), mocked `download_wikipedia` and `download_url_source` (SHA-256, storage layout, `F:` drive enforcement), and `remove_knowledge` cleanup safety.

## Commands Run and Observed Results

- `$env:PYTHONPATH='src'; python -m pytest -q tests/test_knowledge.py`:
  - Observed: `11 passed in 0.41s` (exit code 0).
- `$env:PYTHONPATH='src'; python -m ruff check src/openredundancy/knowledge.py tests/test_knowledge.py`:
  - Observed: `All checks passed!` (exit code 0).

## Not Verified

- Live network downloads against Wikimedia (`dumps.wikimedia.org`) or Kiwix (`download.kiwix.org`) were not executed (all HTTP downloads in tests were mocked).
- Live multi-GB Wikipedia dump streaming performance and peak RSS on full English Wikipedia were not benchmarked.
- Optional `.pdf` extraction with `pypdf` installed was not exercised (only missing-`pypdf` error path was tested).
- Full repository test suite (`tests/test_config.py`, `tests/test_registry.py`, `tests/test_models.py`, `tests/test_cli.py`) and `.venv` installation were not run as they are outside this brief's scope.

## Open Questions or Contradictions Found

- None.
