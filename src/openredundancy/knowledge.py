"""Offline knowledge catalog, MediaWiki XML/bz2 parser, local ingester, and SQLite FTS5 engine."""

from __future__ import annotations

import bz2
import csv
import gzip
import hashlib
import html
import json
import os
import re
import shutil
import sqlite3
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup

from openredundancy.config import (
    StorageConfig,
    apply_environment,
    ensure_f_drive,
    sanitize_slug,
)
from openredundancy.registry import (
    KnowledgeRecord,
    Registry,
    directory_size_bytes,
    utc_now_iso,
)

ProgressCallback = Callable[[int, int | None], None]


class KnowledgeError(RuntimeError):
    """Raised when a knowledge download, ingestion, or indexing operation fails."""


class KnowledgeNotFoundError(KnowledgeError):
    """Raised when a requested knowledge source ID is not registered."""


WIKIPEDIA_EDITIONS: dict[str, str] = {
    "simple": (
        "https://dumps.wikimedia.org/simplewiki/latest/"
        "simplewiki-latest-pages-articles.xml.bz2"
    ),
    "en": (
        "https://dumps.wikimedia.org/enwiki/latest/"
        "enwiki-latest-pages-articles.xml.bz2"
    ),
}

_WIKIPEDIA_TITLES: dict[str, str] = {
    "simple": "Simple English Wikipedia",
    "en": "English Wikipedia",
}

KNOWLEDGE_CATALOG: list[dict[str, Any]] = [
    {
        "id": "wikipedia-simple",
        "title": "Simple English Wikipedia (XML bz2)",
        "kind": "wikipedia",
        "url": WIKIPEDIA_EDITIONS["simple"],
        "approx_size": "~300 MB compressed",
        "description": (
            "Concise, plain-English Wikipedia dump ideal for fast offline FTS5 indexing "
            "and compact emergency reference storage."
        ),
    },
    {
        "id": "wikipedia-en",
        "title": "Full English Wikipedia (XML bz2)",
        "kind": "wikipedia",
        "url": WIKIPEDIA_EDITIONS["en"],
        "approx_size": "~24 GB compressed",
        "description": (
            "Complete English Wikipedia article text dump for comprehensive offline "
            "encyclopedic retrieval via SQLite FTS5."
        ),
    },
    {
        "id": "kiwix-wikipedia-simple-nopic",
        "title": "Kiwix Simple English Wikipedia (ZIM, no pictures)",
        "kind": "kiwix-zim",
        "url": "https://download.kiwix.org/zim/wikipedia/wikipedia_en_simple_all_nopic.zim",
        "approx_size": "~150 MB",
        "description": (
            "Self-contained Kiwix ZIM archive of Simple English Wikipedia without images "
            "for offline browsing with Kiwix viewers."
        ),
    },
    {
        "id": "kiwix-wikipedia-en-nopic",
        "title": "Kiwix Full English Wikipedia (ZIM, no pictures)",
        "kind": "kiwix-zim",
        "url": "https://download.kiwix.org/zim/wikipedia/wikipedia_en_all_nopic.zim",
        "approx_size": "~55 GB",
        "description": (
            "Complete English Wikipedia packaged as a Kiwix ZIM archive (text-only) for "
            "long-term offline preservation."
        ),
    },
    {
        "id": "kiwix-wikimed-en",
        "title": "Kiwix WikiMed Medical Encyclopedia (ZIM)",
        "kind": "kiwix-zim",
        "url": "https://download.kiwix.org/zim/wikipedia/wikipedia_en_medicine_maxi.zim",
        "approx_size": "~2 GB",
        "description": (
            "Offline medical and first-aid reference curated from Wikipedia medical articles "
            "for emergency preparedness."
        ),
    },
    {
        "id": "kiwix-ifixit-en",
        "title": "Kiwix iFixit Repair Guides (ZIM)",
        "kind": "kiwix-zim",
        "url": "https://download.kiwix.org/zim/ifixit/ifixit_en_all.zim",
        "approx_size": "~4 GB",
        "description": (
            "Offline hardware, electronics, and equipment repair manuals from iFixit."
        ),
    },
]

# --- Wikitext cleanup regexes -------------------------------------------------

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_STRIP_BLOCK_TAGS_RE = re.compile(
    r"<(ref|gallery|math|style|script|timeline|score|imagemap)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_SELF_CLOSING_REF_RE = re.compile(r"<ref\b[^>]*/\s*>", re.IGNORECASE)
_INNER_TEMPLATE_RE = re.compile(r"\{\{[^{}]*\}\}")
_WIKILINK_RE = re.compile(r"\[\[([^\[\]]+)\]\]")
_EXT_LINK_LABEL_RE = re.compile(r"\[(?:https?|ftp)://[^\s\]]+\s+([^\]]+)\]")
_EXT_LINK_BARE_RE = re.compile(r"\[(?:https?|ftp)://[^\s\]]+\]")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HEADING_RE = re.compile(r"^=+\s*(.*?)\s*=+$", re.MULTILINE)
_BOLD_ITALIC_RE = re.compile(r"'{2,5}")
_LIST_PREFIX_RE = re.compile(r"^[ \t]*[*#:;]+[ \t]*", re.MULTILINE)
_HORIZONTAL_SPACE_RE = re.compile(r"[ \t]+")
_TRAILING_SPACE_RE = re.compile(r"[ \t]+\n")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_MAGIC_WORD_RE = re.compile(r"__[A-Z]+__")

_DROP_LINK_PREFIXES = (
    "file:",
    "image:",
    "category:",
    "media:",
    ":category:",
    ":file:",
    ":image:",
)

_FTS_TERM_RE = re.compile(r"\w+", re.UNICODE)

_TEXT_EXTENSIONS = {".md", ".markdown", ".txt", ".rst"}
_HTML_EXTENSIONS = {".html", ".htm"}
_JSONL_EXTENSIONS = {".jsonl", ".ndjson"}
_SUPPORTED_EXTENSIONS = (
    _TEXT_EXTENSIONS
    | _HTML_EXTENSIONS
    | _JSONL_EXTENSIONS
    | {".json", ".csv", ".xml", ".pdf"}
)


def _strip_balanced_blocks(text: str, open_tok: str, close_tok: str) -> str:
    """Remove balanced delimited blocks (such as MediaWiki `{| ... |}` tables)."""
    if open_tok not in text:
        return text

    out: list[str] = []
    pos = 0
    length = len(text)
    open_len = len(open_tok)
    close_len = len(close_tok)

    while pos < length:
        start = text.find(open_tok, pos)
        if start == -1:
            out.append(text[pos:])
            break

        out.append(text[pos:start])
        depth = 1
        scan = start + open_len
        while scan < length and depth > 0:
            next_open = text.find(open_tok, scan)
            next_close = text.find(close_tok, scan)
            if next_close == -1:
                # Unclosed block: stop stripping to avoid discarding the rest of the article.
                out.append(text[start:])
                return "".join(out)
            if next_open != -1 and next_open < next_close:
                depth += 1
                scan = next_open + open_len
            else:
                depth -= 1
                scan = next_close + close_len
        pos = scan

    return "".join(out)


def _strip_prefixed_wikilinks(text: str) -> str:
    """Remove `[[File:...]]`, `[[Image:...]]`, and `[[Category:...]]` with nested links."""
    if "[[" not in text:
        return text

    out: list[str] = []
    pos = 0
    length = len(text)

    while pos < length:
        start = text.find("[[", pos)
        if start == -1:
            out.append(text[pos:])
            break

        head = text[start + 2 : start + 24].lstrip().lower()
        if any(head.startswith(prefix) for prefix in _DROP_LINK_PREFIXES):
            out.append(text[pos:start])
            depth = 1
            scan = start + 2
            while scan < length and depth > 0:
                next_open = text.find("[[", scan)
                next_close = text.find("]]", scan)
                if next_close == -1:
                    out.append(text[start:])
                    return "".join(out)
                if next_open != -1 and next_open < next_close:
                    depth += 1
                    scan = next_open + 2
                else:
                    depth -= 1
                    scan = next_close + 2
            pos = scan
        else:
            out.append(text[pos : start + 2])
            pos = start + 2

    return "".join(out)


def _replace_wikilink(match: re.Match[str]) -> str:
    inner = match.group(1).strip()
    if not inner:
        return ""
    lowered = inner.lower()
    if any(lowered.startswith(prefix) for prefix in _DROP_LINK_PREFIXES):
        return ""
    if "|" in inner:
        target, label = inner.split("|", 1)
        label = label.strip()
        return label if label else target.strip()
    return inner


def clean_wikitext(raw: str) -> str:
    """Strip MediaWiki markup, templates, references, and links into clean plain text."""
    if not raw:
        return ""

    text = html.unescape(raw)
    text = _HTML_COMMENT_RE.sub("", text)
    text = _STRIP_BLOCK_TAGS_RE.sub("", text)
    text = _SELF_CLOSING_REF_RE.sub("", text)
    text = _strip_balanced_blocks(text, "{|", "|}")

    # Iteratively strip nested {{templates}} and {{infoboxes}}.
    for _ in range(10):
        updated = _INNER_TEMPLATE_RE.sub("", text)
        if updated == text:
            break
        text = updated

    text = _strip_prefixed_wikilinks(text)
    for _ in range(3):
        updated = _WIKILINK_RE.sub(_replace_wikilink, text)
        if updated == text:
            break
        text = updated

    text = _EXT_LINK_LABEL_RE.sub(r"\1", text)
    text = _EXT_LINK_BARE_RE.sub("", text)
    text = _HTML_TAG_RE.sub("", text)
    text = _MAGIC_WORD_RE.sub("", text)
    text = _HEADING_RE.sub(r"\1", text)
    text = _BOLD_ITALIC_RE.sub("", text)
    text = _LIST_PREFIX_RE.sub("", text)

    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    text = _HORIZONTAL_SPACE_RE.sub(" ", text)
    text = _TRAILING_SPACE_RE.sub("\n", text)
    text = _MULTI_NEWLINE_RE.sub("\n\n", text)
    return text.strip()


# --- Streaming MediaWiki XML Parser -------------------------------------------


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _open_xml_stream(xml_path: Path):
    lower_name = xml_path.name.lower()
    if lower_name.endswith(".bz2"):
        return bz2.open(xml_path, "rb")
    if lower_name.endswith(".gz"):
        return gzip.open(xml_path, "rb")
    return xml_path.open("rb")


def iter_wikipedia_xml(
    xml_path: Path | str,
    *,
    max_articles: int | None = None,
) -> Iterator[tuple[str, str, str]]:
    """Stream MediaWiki `.xml` or `.xml.bz2` articles yielding `(doc_id, title, clean_body)`.

    Skips non-mainspace (`ns != 0`) pages, `<redirect>` elements, and `#REDIRECT` bodies while
    clearing parsed XML elements incrementally to keep memory usage bounded.
    """
    path = Path(xml_path)
    if not path.exists():
        raise KnowledgeError(f"Wikipedia XML file does not exist: {path}")
    if max_articles is not None and max_articles <= 0:
        return

    yielded = 0
    root: ET.Element | None = None

    with _open_xml_stream(path) as stream:
        context = ET.iterparse(stream, events=("start", "end"))
        for event, elem in context:
            if event == "start":
                if root is None:
                    root = elem
                continue

            if _local_tag(elem.tag) != "page":
                continue

            try:
                ns = ""
                page_id = ""
                title = ""
                raw_text = ""
                has_redirect = False

                for child in elem:
                    child_tag = _local_tag(child.tag)
                    if child_tag == "ns":
                        ns = (child.text or "").strip()
                    elif child_tag == "id":
                        page_id = (child.text or "").strip()
                    elif child_tag == "title":
                        title = (child.text or "").strip()
                    elif child_tag == "redirect":
                        has_redirect = True
                    elif child_tag == "revision":
                        for rev_child in child:
                            if _local_tag(rev_child.tag) == "text":
                                raw_text = rev_child.text or ""
                                break

                if ns != "0" or has_redirect or not title:
                    continue
                if raw_text.lstrip().lower().startswith("#redirect"):
                    continue

                clean_body = clean_wikitext(raw_text)
                if not clean_body:
                    continue

                doc_id = page_id or sanitize_slug(title)
                yield (doc_id, title, clean_body)
                yielded += 1
                if max_articles is not None and yielded >= max_articles:
                    break
            finally:
                elem.clear()
                if root is not None:
                    root.clear()


# --- SQLite FTS5 Indexing & Offline Search ------------------------------------


def build_fts_index(
    index_path: Path | str,
    docs: Iterable[tuple[str, str, str, str]],
    *,
    batch_size: int = 500,
) -> int:
    """Build a SQLite FTS5 index atomically and return the number of indexed documents.

    Each item in `docs` is `(doc_key, title, body, source_path)`.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1.")

    target = Path(index_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f"{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(tmp_path)
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("PRAGMA journal_mode = OFF")
        conn.execute("PRAGMA temp_store = MEMORY")

        conn.executescript(
            """
            CREATE TABLE documents (
                id INTEGER PRIMARY KEY,
                doc_key TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                source_path TEXT NOT NULL
            );

            CREATE VIRTUAL TABLE docs_fts USING fts5(
                title,
                body,
                content='documents',
                content_rowid='id',
                tokenize='porter unicode61'
            );
            """
        )

        insert_sql = (
            "INSERT OR REPLACE INTO documents (doc_key, title, body, source_path) "
            "VALUES (?, ?, ?, ?)"
        )
        batch: list[tuple[str, str, str, str]] = []
        for doc_key, title, body, source_path in docs:
            batch.append((str(doc_key), str(title), str(body), str(source_path)))
            if len(batch) >= batch_size:
                conn.executemany(insert_sql, batch)
                conn.commit()
                batch.clear()
        if batch:
            conn.executemany(insert_sql, batch)
            conn.commit()
            batch.clear()

        conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('rebuild')")
        conn.executescript(
            """
            CREATE TRIGGER documents_ai AFTER INSERT ON documents BEGIN
                INSERT INTO docs_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
            END;
            CREATE TRIGGER documents_ad AFTER DELETE ON documents BEGIN
                INSERT INTO docs_fts(docs_fts, rowid, title, body)
                VALUES('delete', old.id, old.title, old.body);
            END;
            CREATE TRIGGER documents_au AFTER UPDATE ON documents BEGIN
                INSERT INTO docs_fts(docs_fts, rowid, title, body)
                VALUES('delete', old.id, old.title, old.body);
                INSERT INTO docs_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
            END;
            """
        )
        row = conn.execute("SELECT COUNT(*) FROM documents").fetchone()
        count = int(row[0]) if row else 0
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.commit()
        conn.close()
        conn = None

        os.replace(tmp_path, target)
        return count
    except Exception:
        if conn is not None:
            conn.close()
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _open_readonly_sqlite(path: Path) -> sqlite3.Connection:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True)


_STOP_WORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "how",
        "i",
        "if",
        "in",
        "is",
        "it",
        "me",
        "my",
        "of",
        "on",
        "or",
        "should",
        "that",
        "the",
        "this",
        "to",
        "we",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "with",
        "you",
        "your",
    }
)


def _quote_fts_terms(query: str, *, operator: str = " ") -> str:
    terms = _FTS_TERM_RE.findall(query)
    if not terms:
        return ""
    return operator.join(f'"{term}"' for term in terms)


def _natural_language_or_query(query: str) -> str:
    terms = _FTS_TERM_RE.findall(query)
    if not terms:
        return ""
    keywords = [t for t in terms if t.lower() not in _STOP_WORDS]
    selected = keywords or terms
    return " OR ".join(f'"{term}"' for term in selected)


def _execute_fts_search(
    conn: sqlite3.Connection,
    query: str,
    limit: int,
) -> list[tuple[str, str, str, float]]:
    sql = (
        "SELECT "
        "    d.doc_key, "
        "    d.title, "
        "    snippet(docs_fts, 1, '[', ']', '...', 24) AS snippet, "
        "    bm25(docs_fts, 5.0, 1.0) AS score "
        "FROM docs_fts "
        "JOIN documents d ON d.id = docs_fts.rowid "
        "WHERE docs_fts MATCH ? "
        "ORDER BY score ASC "
        "LIMIT ?"
    )
    cleaned = query.strip()
    rows: list[tuple[str, str, str, float]] = []
    try:
        rows = conn.execute(sql, (cleaned, limit)).fetchall()
    except sqlite3.OperationalError:
        safe_and = _quote_fts_terms(cleaned)
        if safe_and:
            try:
                rows = conn.execute(sql, (safe_and, limit)).fetchall()
            except sqlite3.OperationalError:
                rows = []

    if rows:
        return rows

    # Natural-language questions ("How do I treat hypothermia?") often contain
    # stop words or extra phrasing not present verbatim in an article; fall back
    # to stop-word-filtered OR matching so BM25 ranks the best matches first.
    or_query = _natural_language_or_query(cleaned)
    if not or_query or or_query == cleaned:
        return []
    try:
        return conn.execute(sql, (or_query, limit)).fetchall()
    except sqlite3.OperationalError:
        return []


def search_knowledge(
    config: StorageConfig,
    registry: Registry,
    query: str,
    *,
    source_id: str | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Run strictly offline BM25 full-text search across one or all indexed knowledge bases."""
    apply_environment(config, offline=True)

    if not query or not query.strip() or limit <= 0:
        return []

    if source_id is not None:
        record = registry.get_knowledge(source_id)
        if record is None:
            raise KnowledgeNotFoundError(f"Knowledge source not found: {source_id!r}")
        records = [record]
    else:
        records = registry.list_knowledge()

    results: list[dict[str, Any]] = []
    for record in records:
        if not record.index_path:
            continue
        idx_path = Path(record.index_path)
        if not idx_path.exists():
            continue

        conn = _open_readonly_sqlite(idx_path)
        try:
            rows = _execute_fts_search(conn, query, limit)
        finally:
            conn.close()

        for doc_key, title, snippet, score in rows:
            results.append(
                {
                    "source_id": record.id,
                    "source_title": record.title,
                    "doc_key": str(doc_key),
                    "title": str(title),
                    "snippet": str(snippet),
                    "score": float(score),
                }
            )

    results.sort(key=lambda item: (item["score"], item["source_id"], item["doc_key"]))
    return results[:limit]


def get_document(
    config: StorageConfig,
    registry: Registry,
    source_id: str,
    doc_identifier: str,
) -> dict[str, Any] | None:
    """Retrieve a full document strictly offline by exact `doc_key` or case-insensitive `title`."""
    apply_environment(config, offline=True)

    record = registry.get_knowledge(source_id)
    if record is None:
        raise KnowledgeNotFoundError(f"Knowledge source not found: {source_id!r}")
    if not doc_identifier or not doc_identifier.strip():
        return None
    if not record.index_path:
        return None

    idx_path = Path(record.index_path)
    if not idx_path.exists():
        return None

    identifier = doc_identifier.strip()
    conn = _open_readonly_sqlite(idx_path)
    try:
        row = conn.execute(
            "SELECT doc_key, title, body, source_path FROM documents WHERE doc_key = ? LIMIT 1",
            (identifier,),
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT doc_key, title, body, source_path FROM documents "
                "WHERE LOWER(title) = LOWER(?) LIMIT 1",
                (identifier,),
            ).fetchone()
    finally:
        conn.close()

    if row is None:
        return None

    return {
        "source_id": record.id,
        "source_title": record.title,
        "doc_key": str(row[0]),
        "title": str(row[1]),
        "body": str(row[2]),
        "source_path": str(row[3]),
    }


# --- Online Downloaders -------------------------------------------------------


def _sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _parse_content_length(headers: Any) -> int | None:
    raw = headers.get("Content-Length") if headers else None
    if raw is None:
        return None
    try:
        value = int(raw)
        return value if value >= 0 else None
    except (TypeError, ValueError):
        return None


DEFAULT_USER_AGENT = "OpenRedundancy/0.1.0 (https://github.com/aidens113/OpenRedundancy)"


def download_file(
    url: str,
    dest: Path | str,
    *,
    resume: bool = True,
    timeout: int = 30,
    progress_cb: ProgressCallback | None = None,
    user_agent: str = DEFAULT_USER_AGENT,
) -> tuple[Path, str]:
    """Stream-download `url` to `dest` via a `.part` staging file with optional Range resume.

    Returns `(dest_path, sha256_hex)`.
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise KnowledgeError(f"Unsupported download URL: {url!r}")

    dest_path = Path(dest)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(f"{dest_path.name}.part")

    existing_size = 0
    if resume and part_path.exists():
        existing_size = part_path.stat().st_size

    base_headers: dict[str, str] = {"User-Agent": user_agent}
    headers: dict[str, str] = dict(base_headers)
    if existing_size > 0:
        headers["Range"] = f"bytes={existing_size}-"

    def _stream_into_part(request_headers: dict[str, str], offset: int) -> tuple[bool, str | None]:
        try:
            with requests.get(
                url, stream=True, headers=request_headers, timeout=timeout
            ) as response:
                if response.status_code == 416 and offset > 0:
                    return (False, None)
                response.raise_for_status()

                appending = response.status_code == 206 and offset > 0
                content_len = _parse_content_length(response.headers)
                downloaded = offset if appending else 0
                total_bytes = (
                    (offset + content_len)
                    if (appending and content_len is not None)
                    else content_len
                )
                if progress_cb is not None:
                    progress_cb(downloaded, total_bytes)

                mode = "ab" if appending else "wb"
                hasher = None if appending else hashlib.sha256()

                with part_path.open(mode) as out_fh:
                    for chunk in response.iter_content(chunk_size=256 * 1024):
                        if not chunk:
                            continue
                        out_fh.write(chunk)
                        if hasher is not None:
                            hasher.update(chunk)
                        downloaded += len(chunk)
                        if progress_cb is not None:
                            progress_cb(downloaded, total_bytes)

                return (True, hasher.hexdigest() if hasher is not None else None)
        except requests.RequestException as exc:
            raise KnowledgeError(f"Download failed for {url}: {exc}") from exc

    completed, sha256_hex = _stream_into_part(headers, existing_size)
    if not completed:
        # Stale .part offset (HTTP 416): restart cleanly from byte 0.
        completed, sha256_hex = _stream_into_part(dict(base_headers), 0)

    if sha256_hex is None:
        sha256_hex = _sha256_file(part_path)

    os.replace(part_path, dest_path)
    return (dest_path, sha256_hex)


def _filename_from_url(url: str, fallback: str) -> str:
    parsed = urllib.parse.urlparse(url)
    raw_name = Path(urllib.parse.unquote(parsed.path)).name.strip()
    if not raw_name or raw_name in {".", ".."}:
        return fallback
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("._")
    return safe_name or fallback


def download_wikipedia(
    config: StorageConfig,
    registry: Registry,
    *,
    edition: str = "simple",
    source_id: str | None = None,
    max_articles: int | None = None,
    index: bool = True,
    progress_cb: ProgressCallback | None = None,
) -> KnowledgeRecord:
    """Download a Wikipedia XML bz2 dump onto F: and optionally build its SQLite FTS5 index."""
    edition_key = edition.strip().lower()
    if edition_key not in WIKIPEDIA_EDITIONS:
        supported = ", ".join(sorted(WIKIPEDIA_EDITIONS))
        raise KnowledgeError(
            f"Unsupported Wikipedia edition {edition!r}. Supported editions: {supported}."
        )

    config.ensure_directories()
    apply_environment(config, offline=False)

    resolved_id = sanitize_slug(source_id or f"wikipedia-{edition_key}")
    url = WIKIPEDIA_EDITIONS[edition_key]
    source_dir = config.knowledge_path(resolved_id)
    source_dir.mkdir(parents=True, exist_ok=True)

    filename = _filename_from_url(url, f"{resolved_id}.xml.bz2")
    dest = ensure_f_drive(source_dir / filename, allow_non_f_drive=config.allow_non_f_drive)
    downloaded_path, sha256 = download_file(url, dest, progress_cb=progress_cb)

    index_path_str: str | None = None
    doc_count = 0
    if index:
        idx_path = config.index_path(resolved_id)
        doc_iter = (
            (doc_id, title, body, str(downloaded_path))
            for doc_id, title, body in iter_wikipedia_xml(
                downloaded_path, max_articles=max_articles
            )
        )
        doc_count = build_fts_index(idx_path, doc_iter)
        index_path_str = str(idx_path)

    record = KnowledgeRecord(
        id=resolved_id,
        kind="wikipedia",
        title=_WIKIPEDIA_TITLES.get(edition_key, f"Wikipedia ({edition_key})"),
        source_uri=url,
        local_path=str(downloaded_path),
        index_path=index_path_str,
        document_count=doc_count,
        size_bytes=directory_size_bytes(source_dir),
        downloaded_at=utc_now_iso(),
        sha256=sha256,
        metadata={
            "edition": edition_key,
            "indexed": index,
            "max_articles": max_articles,
        },
    )
    return registry.upsert_knowledge(record)


def download_url_source(
    config: StorageConfig,
    registry: Registry,
    source_id: str,
    url: str,
    *,
    title: str | None = None,
    index: bool = False,
    max_articles: int | None = None,
    progress_cb: ProgressCallback | None = None,
) -> KnowledgeRecord:
    """Download an arbitrary reference URL onto F: and optionally build an FTS5 index."""
    config.ensure_directories()
    apply_environment(config, offline=False)

    resolved_id = sanitize_slug(source_id)
    source_dir = config.knowledge_path(resolved_id)
    source_dir.mkdir(parents=True, exist_ok=True)

    filename = _filename_from_url(url, f"{resolved_id}.dat")
    dest = ensure_f_drive(source_dir / filename, allow_non_f_drive=config.allow_non_f_drive)
    downloaded_path, sha256 = download_file(url, dest, progress_cb=progress_cb)

    lower_name = downloaded_path.name.lower()
    if lower_name.endswith(".zim"):
        kind = "kiwix-zim"
    elif lower_name.endswith(".xml.bz2") or lower_name.endswith(".xml"):
        kind = "wikipedia"
    else:
        kind = "url"

    index_path_str: str | None = None
    doc_count = 0
    if index:
        idx_path = config.index_path(resolved_id)
        doc_iter = _iter_local_documents(
            downloaded_path,
            root_dir=source_dir,
            max_articles=max_articles,
        )
        doc_count = build_fts_index(idx_path, doc_iter)
        index_path_str = str(idx_path)

    record = KnowledgeRecord(
        id=resolved_id,
        kind=kind,
        title=title or resolved_id,
        source_uri=url,
        local_path=str(downloaded_path),
        index_path=index_path_str,
        document_count=doc_count,
        size_bytes=directory_size_bytes(source_dir),
        downloaded_at=utc_now_iso(),
        sha256=sha256,
        metadata={
            "filename": downloaded_path.name,
            "indexed": index,
            "max_articles": max_articles,
        },
    )
    return registry.upsert_knowledge(record)


# --- Offline Local Ingestion --------------------------------------------------


def _looks_like_mediawiki_xml(path: Path) -> bool:
    try:
        with _open_xml_stream(path) as fh:
            head = fh.read(4096).decode("utf-8", errors="ignore").lower()
    except OSError:
        return False
    return "<mediawiki" in head or "<page>" in head or "<page " in head


def _extract_markdown_title(text: str, fallback: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            if heading:
                return heading
    return fallback


def _extract_dict_doc(
    item: Any,
    fallback_key: str,
    fallback_title: str,
    source_path: str,
) -> tuple[str, str, str, str] | None:
    if isinstance(item, str):
        body = item.strip()
        return (fallback_key, fallback_title, body, source_path) if body else None
    if not isinstance(item, dict):
        body = json.dumps(item, ensure_ascii=False).strip()
        return (fallback_key, fallback_title, body, source_path) if body else None

    raw_key = (
        item.get("doc_key")
        or item.get("id")
        or item.get("key")
        or fallback_key
    )
    raw_title = (
        item.get("title")
        or item.get("name")
        or item.get("heading")
        or item.get("topic")
        or item.get("question")
        or fallback_title
    )
    raw_body = (
        item.get("body")
        or item.get("text")
        or item.get("content")
        or item.get("description")
        or item.get("answer")
    )
    if raw_body is None:
        parts = [
            f"{k}: {v}"
            for k, v in item.items()
            if v is not None and str(v).strip()
        ]
        body = "\n".join(parts)
    else:
        body = str(raw_body)

    body = body.strip()
    if not body:
        return None
    return (str(raw_key), str(raw_title).strip() or fallback_title, body, source_path)


def _iter_file_documents(
    file_path: Path,
    rel_key: str,
    *,
    strict_pdf: bool = False,
) -> Iterator[tuple[str, str, str, str]]:
    lower_name = file_path.name.lower()
    suffix = file_path.suffix.lower()
    source_str = str(file_path)

    if lower_name.endswith(".xml.bz2") or suffix == ".xml":
        if _looks_like_mediawiki_xml(file_path):
            for doc_id, title, body in iter_wikipedia_xml(file_path):
                yield (f"{rel_key}#{doc_id}" if rel_key else doc_id, title, body, source_str)
            return
        with _open_xml_stream(file_path) as fh:
            raw_xml = fh.read().decode("utf-8", errors="replace")
        soup = BeautifulSoup(raw_xml, "html.parser")
        body = soup.get_text(separator="\n", strip=True)
        if body:
            yield (rel_key, file_path.stem, body, source_str)
        return

    if suffix in _TEXT_EXTENSIONS:
        raw = file_path.read_text(encoding="utf-8", errors="replace").strip()
        if not raw:
            return
        title = (
            _extract_markdown_title(raw, file_path.stem)
            if suffix in {".md", ".markdown"}
            else file_path.stem
        )
        yield (rel_key, title, raw, source_str)
        return

    if suffix in _HTML_EXTENSIONS:
        raw = file_path.read_text(encoding="utf-8", errors="replace")
        soup = BeautifulSoup(raw, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        title_tag = soup.find("title") or soup.find("h1")
        title = title_tag.get_text(strip=True) if title_tag else file_path.stem
        body = _MULTI_NEWLINE_RE.sub("\n\n", soup.get_text(separator="\n", strip=True)).strip()
        if body:
            yield (rel_key, title or file_path.stem, body, source_str)
        return

    if suffix in _JSONL_EXTENSIONS:
        with file_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line_num, line in enumerate(fh, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                doc = _extract_dict_doc(
                    parsed,
                    fallback_key=f"{rel_key}:{line_num}",
                    fallback_title=f"{file_path.stem} #{line_num}",
                    source_path=source_str,
                )
                if doc is not None:
                    yield doc
        return

    if suffix == ".json":
        raw = file_path.read_text(encoding="utf-8", errors="replace").strip()
        if not raw:
            return
        parsed = json.loads(raw)
        items: list[Any]
        if isinstance(parsed, list):
            items = parsed
        elif isinstance(parsed, dict):
            nested = None
            for list_key in ("documents", "articles", "items", "records"):
                if isinstance(parsed.get(list_key), list):
                    nested = parsed[list_key]
                    break
            items = nested if nested is not None else [parsed]
        else:
            items = [parsed]

        for idx, item in enumerate(items, start=1):
            fallback_key = rel_key if len(items) == 1 else f"{rel_key}:{idx}"
            fallback_title = file_path.stem if len(items) == 1 else f"{file_path.stem} #{idx}"
            doc = _extract_dict_doc(item, fallback_key, fallback_title, source_str)
            if doc is not None:
                yield doc
        return

    if suffix == ".csv":
        with file_path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            reader = csv.DictReader(fh)
            if not reader.fieldnames:
                return
            for row_num, row in enumerate(reader, start=1):
                if not row:
                    continue
                cleaned_row = {
                    (k.strip().lower() if k else ""): (v.strip() if isinstance(v, str) else "")
                    for k, v in row.items()
                }
                row_title = (
                    cleaned_row.get("title")
                    or cleaned_row.get("name")
                    or cleaned_row.get("heading")
                    or cleaned_row.get("topic")
                    or cleaned_row.get("question")
                    or next((v for v in cleaned_row.values() if v), "")
                    or f"{file_path.stem} #{row_num}"
                )
                explicit_body = (
                    cleaned_row.get("body")
                    or cleaned_row.get("text")
                    or cleaned_row.get("content")
                    or cleaned_row.get("description")
                    or cleaned_row.get("answer")
                )
                if explicit_body:
                    body = explicit_body
                else:
                    body = "\n".join(
                        f"{k}: {v}"
                        for k, v in row.items()
                        if k and v is not None and str(v).strip()
                    )
                if body.strip():
                    key = (
                        cleaned_row.get("doc_key")
                        or cleaned_row.get("id")
                        or f"{rel_key}:{row_num}"
                    )
                    yield (key, row_title, body.strip(), source_str)
        return

    if suffix == ".pdf":
        try:
            import pypdf  # type: ignore[import-not-found]
        except ImportError as exc:
            if strict_pdf:
                raise KnowledgeError(
                    "PDF ingestion requires the optional 'pypdf' package "
                    "(install with `pip install openredundancy[knowledge]`)."
                ) from exc
            return

        reader = pypdf.PdfReader(str(file_path))
        pages = [page.extract_text() or "" for page in reader.pages]
        body = _MULTI_NEWLINE_RE.sub("\n\n", "\n\n".join(pages)).strip()
        if body:
            yield (rel_key, file_path.stem, body, source_str)


def _is_supported_file(path: Path) -> bool:
    lower_name = path.name.lower()
    if lower_name.endswith(".xml.bz2"):
        return True
    return path.suffix.lower() in _SUPPORTED_EXTENSIONS


def _iter_local_documents(
    target_path: Path,
    *,
    root_dir: Path,
    max_articles: int | None = None,
) -> Iterator[tuple[str, str, str, str]]:
    if max_articles is not None and max_articles <= 0:
        return

    emitted = 0
    if target_path.is_file():
        if not _is_supported_file(target_path):
            raise KnowledgeError(f"Unsupported knowledge file format: {target_path.name!r}")
        for doc in _iter_file_documents(target_path, target_path.name, strict_pdf=True):
            yield doc
            emitted += 1
            if max_articles is not None and emitted >= max_articles:
                return
        return

    files = sorted(
        (p for p in target_path.rglob("*") if p.is_file() and _is_supported_file(p)),
        key=lambda p: p.relative_to(root_dir).as_posix().lower(),
    )
    for file_path in files:
        rel_key = file_path.relative_to(root_dir).as_posix()
        for doc in _iter_file_documents(file_path, rel_key, strict_pdf=False):
            yield doc
            emitted += 1
            if max_articles is not None and emitted >= max_articles:
                return


def ingest_local_path(
    config: StorageConfig,
    registry: Registry,
    source_id: str,
    path: Path | str,
    *,
    title: str | None = None,
    max_articles: int | None = None,
    copy_to_storage: bool = False,
) -> KnowledgeRecord:
    """Ingest a local file or folder into a strictly offline SQLite FTS5 index on F:."""
    apply_environment(config, offline=True)
    config.ensure_directories()

    src_path = Path(path).expanduser().resolve()
    if not src_path.exists():
        raise KnowledgeError(f"Local path does not exist: {src_path}")

    resolved_id = sanitize_slug(source_id)

    if copy_to_storage:
        dest_dir = config.knowledge_path(resolved_id)
        if dest_dir.exists():
            shutil.rmtree(dest_dir)
        if src_path.is_dir():
            shutil.copytree(src_path, dest_dir)
            effective_path = dest_dir
        else:
            dest_dir.mkdir(parents=True, exist_ok=True)
            copied_file = dest_dir / src_path.name
            shutil.copy2(src_path, copied_file)
            effective_path = copied_file
    else:
        effective_path = src_path

    idx_path = config.index_path(resolved_id)
    root_dir = effective_path if effective_path.is_dir() else effective_path.parent
    docs = _iter_local_documents(effective_path, root_dir=root_dir, max_articles=max_articles)
    doc_count = build_fts_index(idx_path, docs)

    file_sha256 = _sha256_file(effective_path) if effective_path.is_file() else None
    record = KnowledgeRecord(
        id=resolved_id,
        kind="local",
        title=title or src_path.name,
        source_uri=str(src_path),
        local_path=str(effective_path),
        index_path=str(idx_path),
        document_count=doc_count,
        size_bytes=directory_size_bytes(effective_path),
        downloaded_at=utc_now_iso(),
        sha256=file_sha256,
        metadata={
            "copied_to_storage": copy_to_storage,
            "max_articles": max_articles,
        },
    )
    return registry.upsert_knowledge(record)


# --- Removal ------------------------------------------------------------------


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def remove_knowledge(
    config: StorageConfig,
    registry: Registry,
    source_id: str,
    *,
    delete_files: bool = True,
) -> KnowledgeRecord:
    """Remove a knowledge source from the registry and optionally delete managed F: files."""
    existing = registry.get_knowledge(source_id)
    if existing is None:
        raise KnowledgeNotFoundError(f"Knowledge source not found: {source_id!r}")

    registry.remove_knowledge(existing.id)

    if delete_files:
        if existing.index_path:
            idx_path = Path(existing.index_path)
            if idx_path.exists() and _is_within(idx_path, config.indexes_dir):
                idx_path.unlink()

        managed_dir = config.knowledge_path(existing.id)
        if managed_dir.exists() and _is_within(managed_dir, config.knowledge_dir):
            shutil.rmtree(managed_dir)

        local_path = Path(existing.local_path)
        if local_path.exists() and _is_within(local_path, config.knowledge_dir):
            if local_path.is_dir():
                shutil.rmtree(local_path)
            else:
                local_path.unlink()

    return existing
