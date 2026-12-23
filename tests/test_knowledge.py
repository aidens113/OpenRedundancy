"""Unit tests for openredundancy.knowledge (FTS5, MediaWiki XML/bz2, local ingest, mocks)."""

from __future__ import annotations

import bz2
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from openredundancy import knowledge
from openredundancy.config import StorageConfig, StorageLocationError
from openredundancy.knowledge import (
    KNOWLEDGE_CATALOG,
    WIKIPEDIA_EDITIONS,
    KnowledgeError,
    KnowledgeNotFoundError,
    build_fts_index,
    clean_wikitext,
    download_file,
    download_url_source,
    download_wikipedia,
    get_document,
    ingest_local_path,
    iter_wikipedia_xml,
    remove_knowledge,
    search_knowledge,
)
from openredundancy.registry import Registry

SAMPLE_MEDIAWIKI_XML = """<?xml version="1.0" encoding="UTF-8"?>
<mediawiki xmlns="http://www.mediawiki.org/xml/export-0.10/">
  <page>
    <title>Water purification</title>
    <ns>0</ns>
    <id>101</id>
    <revision>
      <id>9001</id>
      <contributor><id>42</id></contributor>
      <text xml:space="preserve">{{Infobox emergency
| name = Water purification
| note = {{cite web|url=https://example.org|title=WHO}}
}}
&lt;!-- editorial comment --&gt;
'''Water purification''' removes [[contamination|undesirable chemicals]] and
biological contaminants.&lt;ref name="who"&gt;WHO drinking-water guidelines&lt;/ref&gt;
[[File:Boiling_water.jpg|thumb|Boiling [[water]] over a fire.]]
== Boiling ==
Bring water to a rolling boil for at least 1&amp;nbsp;minute.&lt;ref name="who" /&gt;
[[Category:Emergency preparedness]]
</text>
    </revision>
  </page>
  <page>
    <title>Talk:Water purification</title>
    <ns>1</ns>
    <id>102</id>
    <revision>
      <id>9002</id>
      <text xml:space="preserve">This talk page must be skipped.</text>
    </revision>
  </page>
  <page>
    <title>Template:Emergency</title>
    <ns>10</ns>
    <id>103</id>
    <revision>
      <id>9003</id>
      <text xml:space="preserve">Template namespace must be skipped.</text>
    </revision>
  </page>
  <page>
    <title>Boiling water</title>
    <ns>0</ns>
    <id>104</id>
    <redirect title="Water purification" />
    <revision>
      <id>9004</id>
      <text xml:space="preserve">#REDIRECT [[Water purification]]</text>
    </revision>
  </page>
  <page>
    <title>Water boiling redirect</title>
    <ns>0</ns>
    <id>105</id>
    <revision>
      <id>9005</id>
      <text xml:space="preserve">   #redirect [[Water purification]]</text>
    </revision>
  </page>
  <page>
    <title>First aid</title>
    <ns>0</ns>
    <id>106</id>
    <revision>
      <id>9006</id>
      <text xml:space="preserve">'''First aid''' is immediate [[assistance]] given to a person
with a minor or serious illness or injury.
== Wound care ==
* Clean the wound with [[potable water|clean water]].
* Apply sterile dressing.
[https://example.org/manual Field Manual]
</text>
    </revision>
  </page>
  <page>
    <title>Hypothermia</title>
    <ns>0</ns>
    <id>107</id>
    <revision>
      <id>9007</id>
      <text xml:space="preserve">Hypothermia occurs when body temperature drops below 35.0 C.
Warm the core gradually with dry blankets.</text>
    </revision>
  </page>
</mediawiki>
"""


class FakeResponse:
    """Minimal streaming HTTP response double for requests.get mocks."""

    def __init__(
        self,
        payload: bytes,
        *,
        status_code: int = 200,
        chunk_size: int = 16,
        include_length: bool = True,
    ) -> None:
        self._payload = payload
        self.status_code = status_code
        self._chunk_size = chunk_size
        self.headers: dict[str, str] = {}
        if include_length:
            self.headers["Content-Length"] = str(len(payload))

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise knowledge.requests.HTTPError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size: int = 1024):
        step = min(chunk_size, self._chunk_size) if self._chunk_size > 0 else chunk_size
        for i in range(0, len(self._payload), step):
            yield self._payload[i : i + step]


@pytest.fixture
def env_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent apply_environment calls inside tests from leaking into process env."""
    keys = (
        "OPENREDUNDANCY_HOME",
        "HF_HOME",
        "HF_HUB_CACHE",
        "HF_DATASETS_CACHE",
        "TORCH_HOME",
        "XDG_CACHE_HOME",
        "PIP_CACHE_DIR",
        "HF_HUB_OFFLINE",
        "TRANSFORMERS_OFFLINE",
        "HF_DATASETS_OFFLINE",
        "HF_HUB_DISABLE_TELEMETRY",
    )
    for key in keys:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def storage_and_registry(
    tmp_path: Path, env_isolation: None
) -> tuple[StorageConfig, Registry]:
    data_dir = tmp_path / "data"
    config = StorageConfig(data_dir=data_dir)
    config.ensure_directories()
    registry = Registry(config.registry_path)
    return config, registry


# --- Catalog & Editions -------------------------------------------------------


def test_catalog_and_wikipedia_editions() -> None:
    assert set(WIKIPEDIA_EDITIONS) >= {"simple", "en"}
    assert WIKIPEDIA_EDITIONS["simple"].endswith("simplewiki-latest-pages-articles.xml.bz2")
    assert WIKIPEDIA_EDITIONS["en"].endswith("enwiki-latest-pages-articles.xml.bz2")

    required_keys = {"id", "title", "kind", "url", "approx_size", "description"}
    assert len(KNOWLEDGE_CATALOG) >= 4
    catalog_ids = set()
    for entry in KNOWLEDGE_CATALOG:
        assert required_keys.issubset(entry.keys())
        assert entry["url"].startswith("https://")
        catalog_ids.add(entry["id"])
    assert {"wikipedia-simple", "wikipedia-en"}.issubset(catalog_ids)
    assert any(entry["kind"] == "kiwix-zim" for entry in KNOWLEDGE_CATALOG)


# --- Wikitext Cleanup ---------------------------------------------------------


def test_clean_wikitext_strips_markup_and_preserves_prose() -> None:
    raw = """
{{Infobox survival
| title = Fire starting
| ref = {{cite book|title=Bushcraft|year=2020}}
}}
<!-- Secret editor note -->
{| class="wikitable"
|-
! Fuel !! Burn time
|-
| Pine || Short
|}
'''Fire starting''' uses [[tinder|dry tinder]] and [[kindling]].<ref name="a">Citation</ref><ref />
[[File:Campfire.jpg|thumb|A [[fire|warm fire]] at night.]]
== Friction Methods ==
* Bow drill &amp; hand&nbsp;drill
[https://example.org/guide Survival Guide] [https://example.org/bare]
[[Category:Survival skills]]
"""
    cleaned = clean_wikitext(raw)
    assert "Infobox" not in cleaned
    assert "cite book" not in cleaned
    assert "Secret editor note" not in cleaned
    assert "wikitable" not in cleaned
    assert "Citation" not in cleaned
    assert "Campfire.jpg" not in cleaned
    assert "Category:" not in cleaned
    assert "https://example.org" not in cleaned
    assert "Fire starting uses dry tinder and kindling." in cleaned
    assert "Friction Methods" in cleaned
    assert "Bow drill & hand drill" in cleaned
    assert "Survival Guide" in cleaned
    assert "\xa0" not in cleaned
    assert clean_wikitext("") == ""


# --- Streaming MediaWiki XML / bz2 Parser -------------------------------------


def test_iter_wikipedia_xml_plain_and_bz2(tmp_path: Path) -> None:
    xml_file = tmp_path / "sample.xml"
    xml_file.write_text(SAMPLE_MEDIAWIKI_XML, encoding="utf-8")

    bz2_file = tmp_path / "sample.xml.bz2"
    bz2_file.write_bytes(bz2.compress(SAMPLE_MEDIAWIKI_XML.encode("utf-8")))

    for path in (xml_file, bz2_file):
        articles = list(iter_wikipedia_xml(path))
        assert [a[0] for a in articles] == ["101", "106", "107"]
        assert [a[1] for a in articles] == ["Water purification", "First aid", "Hypothermia"]
        assert "undesirable chemicals" in articles[0][2]
        assert "Infobox" not in articles[0][2]
        assert "WHO drinking-water guidelines" not in articles[0][2]
        assert "Boiling_water.jpg" not in articles[0][2]
        assert "clean water" in articles[1][2]
        assert "Field Manual" in articles[1][2]

    limited = list(iter_wikipedia_xml(bz2_file, max_articles=2))
    assert len(limited) == 2
    assert [a[1] for a in limited] == ["Water purification", "First aid"]

    assert list(iter_wikipedia_xml(bz2_file, max_articles=0)) == []

    with pytest.raises(KnowledgeError):
        list(iter_wikipedia_xml(tmp_path / "does-not-exist.xml.bz2"))


# --- Local Folder & File Ingestion --------------------------------------------


def test_ingest_local_folder_supports_multiple_formats(
    storage_and_registry: tuple[StorageConfig, Registry],
    tmp_path: Path,
) -> None:
    config, registry = storage_and_registry
    docs_dir = tmp_path / "field_manuals"
    nested_dir = docs_dir / "medical"
    nested_dir.mkdir(parents=True)

    (docs_dir / "water.md").write_text(
        "# Water Filtration Guide\n\nUse activated charcoal and boil water for safety.\n",
        encoding="utf-8",
    )
    (docs_dir / "radio.txt").write_text(
        "NOAA Weather Radio broadcasts emergency alerts on 162.400 to 162.550 MHz.",
        encoding="utf-8",
    )
    (nested_dir / "triage.html").write_text(
        "<html><head><title>Triage Protocol</title><style>body{color:red}</style></head>"
        "<body><h1>Triage</h1><script>alert('ignore')</script>"
        "<p>Assess airway, breathing, and circulation immediately.</p></body></html>",
        encoding="utf-8",
    )
    (docs_dir / "supplies.jsonl").write_text(
        json.dumps({"id": "kit-1", "title": "72-Hour Kit", "body": "Pack lithium batteries."})
        + "\n"
        + json.dumps({"id": "kit-2", "title": "Solar Charger", "text": "Foldable 20W panel."})
        + "\n",
        encoding="utf-8",
    )
    (docs_dir / "plants.csv").write_text(
        "id,title,description\n"
        "plant-1,Yarrow,Used traditionally as a field poultice for minor bleeding.\n"
        "plant-2,Plantain Leaf,Common broadleaf plant useful for insect stings.\n",
        encoding="utf-8",
    )
    (docs_dir / "tips.json").write_text(
        json.dumps(
            [{"id": "tip-1", "title": "Shelter Insulation", "body": "Elevate off cold soil."}]
        ),
        encoding="utf-8",
    )
    (docs_dir / "wiki_mini.xml.bz2").write_bytes(
        bz2.compress(SAMPLE_MEDIAWIKI_XML.encode("utf-8"))
    )
    (docs_dir / "ignored.bin").write_bytes(b"\x00\x01\x02")

    record = ingest_local_path(
        config,
        registry,
        "field-manuals",
        docs_dir,
        title="Emergency Field Manuals",
        copy_to_storage=True,
    )

    assert record.id == "field-manuals"
    assert record.kind == "local"
    assert record.title == "Emergency Field Manuals"
    assert record.document_count == 11
    assert record.index_path is not None
    assert Path(record.index_path).exists()
    assert Path(record.local_path) == config.knowledge_path("field-manuals")
    assert registry.get_knowledge("field-manuals") is not None

    # Verify each format was indexed and is searchable offline.
    assert search_knowledge(config, registry, "activated charcoal")[0]["title"] == (
        "Water Filtration Guide"
    )
    assert search_knowledge(config, registry, "NOAA 162.400")[0]["title"] == "radio"
    triage_hits = search_knowledge(config, registry, "airway breathing")
    assert triage_hits[0]["title"] == "Triage Protocol"
    assert "alert(" not in triage_hits[0]["snippet"]
    assert search_knowledge(config, registry, "lithium batteries")[0]["doc_key"] == "kit-1"
    assert search_knowledge(config, registry, "poultice bleeding")[0]["doc_key"] == "plant-1"
    assert search_knowledge(config, registry, "cold soil")[0]["doc_key"] == "tip-1"
    assert search_knowledge(config, registry, "hypothermia dry blankets")[0]["title"] == (
        "Hypothermia"
    )

    # Verify max_articles cap.
    capped = ingest_local_path(config, registry, "field-capped", docs_dir, max_articles=3)
    assert capped.document_count == 3


def test_ingest_local_path_errors_and_pdf_dependency(
    storage_and_registry: tuple[StorageConfig, Registry],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, registry = storage_and_registry

    with pytest.raises(KnowledgeError, match="does not exist"):
        ingest_local_path(config, registry, "missing", tmp_path / "nope")

    unsupported = tmp_path / "archive.tar"
    unsupported.write_bytes(b"tar-bytes")
    with pytest.raises(KnowledgeError, match="Unsupported"):
        ingest_local_path(config, registry, "bad-ext", unsupported)

    pdf_file = tmp_path / "manual.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 mock")
    monkeypatch.setitem(sys.modules, "pypdf", None)
    with pytest.raises(KnowledgeError, match="pypdf"):
        ingest_local_path(config, registry, "pdf-src", pdf_file)


# --- SQLite FTS5 BM25 Search & get_document -----------------------------------


def test_build_fts_index_and_offline_search_single_multi_and_special_chars(
    storage_and_registry: tuple[StorageConfig, Registry],
) -> None:
    config, registry = storage_and_registry

    idx1 = config.index_path("med-guide")
    count1 = build_fts_index(
        idx1,
        [
            (
                "doc-water",
                "Water Purification",
                "Boil contaminated water for one minute. Chlorine bleach also purifies water.",
                "water.txt",
            ),
            (
                "doc-aid",
                "First Aid Basics",
                "Apply direct pressure to stop bleeding and keep wounds clean.",
                "aid.txt",
            ),
            (
                "doc-c",
                "C++ Radio Controller",
                "Embedded C++ firmware for emergency packet radio beacons.",
                "radio.txt",
            ),
        ],
        batch_size=2,
    )
    assert count1 == 3
    assert idx1.exists()
    assert not list(config.indexes_dir.glob("*.tmp"))

    # Verify FTS5 schema directly.
    conn = sqlite3.connect(idx1)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"documents", "docs_fts"}.issubset(tables)
    finally:
        conn.close()

    from openredundancy.registry import KnowledgeRecord

    registry.upsert_knowledge(
        KnowledgeRecord(
            id="med-guide",
            kind="local",
            title="Medical Guide",
            source_uri="local://med",
            local_path=str(config.knowledge_path("med-guide")),
            index_path=str(idx1),
            document_count=count1,
        )
    )

    idx2 = config.index_path("shelter-guide")
    count2 = build_fts_index(
        idx2,
        [
            (
                "doc-shelter",
                "Emergency Water Storage",
                "Store one gallon of drinking water per person per day in food-grade containers.",
                "storage.txt",
            ),
        ],
    )
    registry.upsert_knowledge(
        KnowledgeRecord(
            id="shelter-guide",
            kind="local",
            title="Shelter Guide",
            source_uri="local://shelter",
            local_path=str(config.knowledge_path("shelter-guide")),
            index_path=str(idx2),
            document_count=count2,
        )
    )

    # Multi-source search.
    multi_hits = search_knowledge(config, registry, "water", limit=5)
    assert len(multi_hits) == 2
    assert {hit["source_id"] for hit in multi_hits} == {"med-guide", "shelter-guide"}
    for hit in multi_hits:
        assert set(hit.keys()) == {
            "source_id",
            "source_title",
            "doc_key",
            "title",
            "snippet",
            "score",
        }
        assert isinstance(hit["score"], float)
    # Offline env vars locked.
    assert os.environ["HF_HUB_OFFLINE"] == "1"
    assert os.environ["TRANSFORMERS_OFFLINE"] == "1"
    assert os.environ["HF_DATASETS_OFFLINE"] == "1"

    # Single-source search.
    single_hits = search_knowledge(config, registry, "water", source_id="med-guide", limit=5)
    assert len(single_hits) == 1
    assert single_hits[0]["source_id"] == "med-guide"
    assert single_hits[0]["doc_key"] == "doc-water"

    # Special characters & malformed FTS5 queries safely fall back to quoted terms.
    assert search_knowledge(config, registry, "first-aid")[0]["doc_key"] == "doc-aid"
    assert search_knowledge(config, registry, "C++: (packet) radio?")[0]["doc_key"] == "doc-c"
    assert search_knowledge(config, registry, '"water purification')[0]["doc_key"] == "doc-water"
    assert search_knowledge(config, registry, '"unclosed quote nonexistent') == []
    assert search_knowledge(config, registry, "??? ---") == []
    assert search_knowledge(config, registry, "   ") == []

    # Unknown source raises KnowledgeNotFoundError.
    with pytest.raises(KnowledgeNotFoundError):
        search_knowledge(config, registry, "water", source_id="unknown-src")

    # get_document by exact key and case-insensitive title.
    by_key = get_document(config, registry, "med-guide", "doc-aid")
    assert by_key is not None
    assert by_key["title"] == "First Aid Basics"
    assert "direct pressure" in by_key["body"]

    by_title = get_document(config, registry, "med-guide", "water purification")
    assert by_title is not None
    assert by_title["doc_key"] == "doc-water"

    assert get_document(config, registry, "med-guide", "nonexistent") is None
    with pytest.raises(KnowledgeNotFoundError):
        get_document(config, registry, "missing-source", "doc-aid")


# --- Mocked Online Downloads --------------------------------------------------


def test_download_file_fresh_resume_and_416_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = b"OpenRedundancy offline emergency archive payload 0123456789"
    expected_sha = hashlib.sha256(payload).hexdigest()
    progress_events: list[tuple[int, int | None]] = []

    def fake_get_fresh(url: str, *, stream: bool, headers: dict[str, str], timeout: int):
        assert stream is True
        assert "Range" not in headers
        assert headers.get("User-Agent", "").startswith("OpenRedundancy/")
        return FakeResponse(payload, status_code=200, chunk_size=10)

    monkeypatch.setattr(knowledge.requests, "get", fake_get_fresh)
    dest = tmp_path / "fresh.bin"
    out_path, sha = download_file(
        "https://example.org/fresh.bin",
        dest,
        progress_cb=lambda done, total: progress_events.append((done, total)),
    )
    assert out_path == dest
    assert dest.read_bytes() == payload
    assert sha == expected_sha
    assert not (tmp_path / "fresh.bin.part").exists()
    assert progress_events[-1] == (len(payload), len(payload))

    # Range resume test (HTTP 206).
    resumed_dest = tmp_path / "resumed.bin"
    part_file = tmp_path / "resumed.bin.part"
    part_file.write_bytes(payload[:15])
    seen_headers: list[dict[str, str]] = []

    def fake_get_resume(url: str, *, stream: bool, headers: dict[str, str], timeout: int):
        seen_headers.append(dict(headers))
        assert headers.get("Range") == "bytes=15-"
        return FakeResponse(payload[15:], status_code=206, chunk_size=12)

    monkeypatch.setattr(knowledge.requests, "get", fake_get_resume)
    out_path2, sha2 = download_file("https://example.org/resumed.bin", resumed_dest, resume=True)
    assert out_path2 == resumed_dest
    assert resumed_dest.read_bytes() == payload
    assert sha2 == expected_sha
    assert len(seen_headers) == 1
    assert seen_headers[0]["Range"] == "bytes=15-"
    assert seen_headers[0]["User-Agent"].startswith("OpenRedundancy/")

    # HTTP 416 stale .part recovery.
    stale_dest = tmp_path / "stale.bin"
    (tmp_path / "stale.bin.part").write_bytes(b"stale-longer-than-remote" * 5)
    calls = 0

    def fake_get_416(url: str, *, stream: bool, headers: dict[str, str], timeout: int):
        nonlocal calls
        calls += 1
        assert headers.get("User-Agent", "").startswith("OpenRedundancy/")
        if calls == 1:
            return FakeResponse(b"", status_code=416)
        assert "Range" not in headers
        return FakeResponse(payload, status_code=200, chunk_size=20)

    monkeypatch.setattr(knowledge.requests, "get", fake_get_416)
    _, sha3 = download_file("https://example.org/stale.bin", stale_dest, resume=True)
    assert calls == 2
    assert stale_dest.read_bytes() == payload
    assert sha3 == expected_sha

    with pytest.raises(KnowledgeError, match="Unsupported download URL"):
        download_file("ftp://example.org/file.bin", tmp_path / "bad.bin")


def test_download_wikipedia_mocked_and_indexed(
    storage_and_registry: tuple[StorageConfig, Registry],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, registry = storage_and_registry
    compressed = bz2.compress(SAMPLE_MEDIAWIKI_XML.encode("utf-8"))
    expected_sha = hashlib.sha256(compressed).hexdigest()
    requested_urls: list[str] = []

    def fake_get(url: str, *, stream: bool, headers: dict[str, str], timeout: int):
        requested_urls.append(url)
        return FakeResponse(compressed, status_code=200, chunk_size=128)

    monkeypatch.setattr(knowledge.requests, "get", fake_get)

    record = download_wikipedia(
        config,
        registry,
        edition="simple",
        max_articles=2,
        index=True,
    )

    assert requested_urls == [WIKIPEDIA_EDITIONS["simple"]]
    assert record.id == "wikipedia-simple"
    assert record.kind == "wikipedia"
    assert record.sha256 == expected_sha
    assert record.document_count == 2
    assert Path(record.local_path).parent == config.knowledge_path("wikipedia-simple")
    assert Path(record.local_path).exists()
    assert record.index_path == str(config.index_path("wikipedia-simple"))
    assert Path(record.index_path).exists()
    assert registry.get_knowledge("wikipedia-simple") is not None

    # Confirm downloaded Wikipedia is searchable strictly offline.
    hits = search_knowledge(config, registry, "rolling boil", source_id="wikipedia-simple")
    assert len(hits) == 1
    assert hits[0]["title"] == "Water purification"

    # Unindexed download mode.
    raw_only = download_wikipedia(
        config,
        registry,
        edition="en",
        source_id="wiki-en-raw",
        index=False,
    )
    assert raw_only.index_path is None
    assert raw_only.document_count == 0

    with pytest.raises(KnowledgeError, match="Unsupported Wikipedia edition"):
        download_wikipedia(config, registry, edition="klingon")


def test_download_url_source_mocked_and_data_root_enforcement(
    storage_and_registry: tuple[StorageConfig, Registry],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, registry = storage_and_registry
    zim_bytes = b"ZIM\x04mock-kiwix-archive"
    md_bytes = b"# Solar Power\n\nCharge LiFePO4 batteries with an MPPT controller.\n"

    def fake_get(url: str, *, stream: bool, headers: dict[str, str], timeout: int):
        if url.endswith(".zim"):
            return FakeResponse(zim_bytes, status_code=200, chunk_size=8)
        return FakeResponse(md_bytes, status_code=200, chunk_size=16)

    monkeypatch.setattr(knowledge.requests, "get", fake_get)

    zim_rec = download_url_source(
        config,
        registry,
        "kiwix-med",
        "https://download.kiwix.org/zim/wikipedia/wikipedia_en_medicine_maxi.zim",
        title="WikiMed ZIM",
        index=False,
    )
    assert zim_rec.kind == "kiwix-zim"
    assert zim_rec.sha256 == hashlib.sha256(zim_bytes).hexdigest()
    assert zim_rec.index_path is None
    assert Path(zim_rec.local_path).parent == config.knowledge_path("kiwix-med")

    md_rec = download_url_source(
        config,
        registry,
        "solar-notes",
        "https://example.org/guides/solar.md",
        title="Solar Power Notes",
        index=True,
    )
    assert md_rec.kind == "url"
    assert md_rec.document_count == 1
    assert md_rec.index_path is not None
    assert search_knowledge(config, registry, "MPPT controller")[0]["source_id"] == "solar-notes"

    # Data-root containment rejects any managed path that escapes the root.
    assert Path(md_rec.local_path).resolve().is_relative_to(config.data_dir)
    with pytest.raises(StorageLocationError):
        config.ensure_inside(config.knowledge_dir / ".." / ".." / "escaped")


# --- Removal & Cleanup --------------------------------------------------------


def test_remove_knowledge_cleans_managed_files_and_preserves_external_dirs(
    storage_and_registry: tuple[StorageConfig, Registry],
    tmp_path: Path,
) -> None:
    config, registry = storage_and_registry

    # 1. Managed copied source: both managed folder and index should be removed.
    src_a = tmp_path / "src_a"
    src_a.mkdir()
    (src_a / "notes.txt").write_text("Emergency contact checklist.", encoding="utf-8")
    rec_a = ingest_local_path(config, registry, "managed-notes", src_a, copy_to_storage=True)
    managed_dir = Path(rec_a.local_path)
    idx_a = Path(rec_a.index_path or "")
    assert managed_dir.exists() and idx_a.exists()

    removed_a = remove_knowledge(config, registry, "managed-notes", delete_files=True)
    assert removed_a.id == "managed-notes"
    assert registry.get_knowledge("managed-notes") is None
    assert not managed_dir.exists()
    assert not idx_a.exists()
    # Original source directory outside storage remains untouched.
    assert (src_a / "notes.txt").exists()

    # 2. Uncopied external source: index deleted, user's external folder preserved.
    src_b = tmp_path / "user_external_docs"
    src_b.mkdir()
    (src_b / "guide.md").write_text("# Keep Me\n\nDo not delete user folder.", encoding="utf-8")
    rec_b = ingest_local_path(config, registry, "external-notes", src_b, copy_to_storage=False)
    idx_b = Path(rec_b.index_path or "")
    assert idx_b.exists()

    remove_knowledge(config, registry, "external-notes", delete_files=True)
    assert registry.get_knowledge("external-notes") is None
    assert not idx_b.exists()
    assert (src_b / "guide.md").exists()

    # 3. delete_files=False keeps index file intact.
    rec_c = ingest_local_path(config, registry, "keep-files", src_b, copy_to_storage=False)
    idx_c = Path(rec_c.index_path or "")
    remove_knowledge(config, registry, "keep-files", delete_files=False)
    assert registry.get_knowledge("keep-files") is None
    assert idx_c.exists()

    with pytest.raises(KnowledgeNotFoundError):
        remove_knowledge(config, registry, "does-not-exist")


def test_build_fts_index_cleans_up_temp_file_on_error(tmp_path: Path) -> None:
    def failing_docs():
        yield ("k1", "Title", "Body", "src.txt")
        raise RuntimeError("boom during stream")

    target = tmp_path / "broken.sqlite"
    with pytest.raises(RuntimeError, match="boom during stream"):
        build_fts_index(target, failing_docs())

    assert not target.exists()
    assert not list(tmp_path.glob("*.tmp"))


def test_download_file_sends_user_agent_and_wraps_http_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import requests as req_lib

    from openredundancy.knowledge import DEFAULT_USER_AGENT

    seen_headers: list[dict[str, str]] = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: bytes) -> None:
            self.status_code = status_code
            self._payload = payload
            self.headers = {"Content-Length": str(len(payload))}

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise req_lib.HTTPError(f"{self.status_code} Forbidden")

        def iter_content(self, chunk_size: int = 1024):
            yield self._payload

    def _fake_get_ok(url: str, *, stream: bool, headers: dict[str, str], timeout: int):
        seen_headers.append(dict(headers))
        return _FakeResp(200, b"wikimedia-ok")

    monkeypatch.setattr("openredundancy.knowledge.requests.get", _fake_get_ok)
    dest = tmp_path / "dump.xml.bz2"
    path, _ = download_file("https://dumps.wikimedia.org/enwiki/latest/test.xml.bz2", dest)
    assert path.read_bytes() == b"wikimedia-ok"
    assert seen_headers[0]["User-Agent"] == DEFAULT_USER_AGENT

    def _fake_get_403(url: str, *, stream: bool, headers: dict[str, str], timeout: int):
        return _FakeResp(403, b"")

    monkeypatch.setattr("openredundancy.knowledge.requests.get", _fake_get_403)
    with pytest.raises(KnowledgeError, match="403 Forbidden"):
        download_file("https://dumps.wikimedia.org/enwiki/latest/forbidden.xml.bz2", tmp_path / "x")
