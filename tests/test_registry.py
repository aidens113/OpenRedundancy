"""Unit tests for openredundancy.registry (atomic persistence, model & knowledge CRUD)."""

from __future__ import annotations

import json
from pathlib import Path

from openredundancy.registry import (
    SCHEMA_VERSION,
    KnowledgeRecord,
    ModelRecord,
    Registry,
    directory_size_bytes,
)


def test_registry_empty_and_atomic_save(tmp_path: Path) -> None:
    reg_path = tmp_path / "nested" / "registry.json"
    reg = Registry(reg_path)

    assert reg.list_models() == []
    assert reg.list_knowledge() == []
    assert reg.get_model("missing") is None
    assert reg.get_knowledge("missing") is None

    rec = ModelRecord(
        id="qwen--qwen2.5-3b-instruct",
        repo_id="Qwen/Qwen2.5-3B-Instruct",
        task="text-generation",
        local_path=str(tmp_path / "models" / "qwen--qwen2.5-3b-instruct"),
        size_bytes=1234,
        architectures=["Qwen2ForCausalLM"],
        notes="test note",
    )
    reg.upsert_model(rec)

    assert reg_path.is_file()
    leftover_tmps = list(reg_path.parent.glob("*.tmp"))
    assert leftover_tmps == []

    raw = json.loads(reg_path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == SCHEMA_VERSION
    assert "qwen--qwen2.5-3b-instruct" in raw["models"]

    # Fresh Registry instance loads persisted record accurately.
    reloaded = Registry(reg_path).get_model("qwen--qwen2.5-3b-instruct")
    assert reloaded is not None
    assert reloaded.repo_id == "Qwen/Qwen2.5-3B-Instruct"
    assert reloaded.architectures == ["Qwen2ForCausalLM"]
    assert reloaded.size_bytes == 1234
    assert reloaded.notes == "test note"


def test_registry_model_lookup_variants_sorting_and_removal(tmp_path: Path) -> None:
    reg = Registry(tmp_path / "registry.json")

    rec_b = ModelRecord(
        id="openai--whisper-small",
        repo_id="openai/whisper-small",
        task="automatic-speech-recognition",
        local_path=str(tmp_path / "models" / "openai--whisper-small"),
    )
    rec_a = ModelRecord(
        id="baai--bge-small-en-v1.5",
        repo_id="BAAI/bge-small-en-v1.5",
        task="feature-extraction",
        local_path=str(tmp_path / "models" / "baai--bge-small-en-v1.5"),
    )
    reg.upsert_model(rec_b)
    reg.upsert_model(rec_a)

    # Sorted by id
    listed = reg.list_models()
    assert [m.id for m in listed] == ["baai--bge-small-en-v1.5", "openai--whisper-small"]

    # Lookup by exact id, case-insensitive repo_id, and slugified form
    assert reg.get_model("baai--bge-small-en-v1.5") is not None
    assert reg.get_model("baai/bge-small-en-v1.5") is not None
    assert reg.get_model("BAAI/bge-small-en-v1.5") is not None
    assert reg.get_model("OPENAI/WHISPER-SMALL") is not None
    assert reg.get_model("../invalid") is None

    # Update existing record via upsert
    rec_a.notes = "updated"
    reg.upsert_model(rec_a)
    updated = reg.get_model("BAAI/bge-small-en-v1.5")
    assert updated is not None and updated.notes == "updated"

    # Remove by repo_id and verify idempotent miss
    removed = reg.remove_model("BAAI/bge-small-en-v1.5")
    assert removed is not None and removed.id == "baai--bge-small-en-v1.5"
    assert reg.get_model("baai--bge-small-en-v1.5") is None
    assert reg.remove_model("baai--bge-small-en-v1.5") is None


def test_registry_knowledge_crud(tmp_path: Path) -> None:
    reg = Registry(tmp_path / "registry.json")

    k1 = KnowledgeRecord(
        id="simplewiki",
        kind="wikipedia-xml",
        title="Simple English Wikipedia",
        source_uri="https://dumps.wikimedia.org/simplewiki/latest/simplewiki-latest.xml.bz2",
        local_path=str(tmp_path / "knowledge" / "simplewiki"),
        index_path=str(tmp_path / "indexes" / "simplewiki.sqlite"),
        document_count=250000,
        size_bytes=4096,
        sha256="deadbeef",
        metadata={"lang": "simple"},
    )
    k2 = KnowledgeRecord(
        id="first-aid",
        kind="local-folder",
        title="Emergency First Aid Notes",
        source_uri=str(tmp_path / "notes"),
        local_path=str(tmp_path / "knowledge" / "first-aid"),
        document_count=12,
    )
    reg.upsert_knowledge(k1)
    reg.upsert_knowledge(k2)

    listed = reg.list_knowledge()
    assert [k.id for k in listed] == ["first-aid", "simplewiki"]

    fetched = reg.get_knowledge("First-Aid")
    assert fetched is not None
    assert fetched.title == "Emergency First Aid Notes"
    assert reg.get_knowledge("../bad") is None

    removed = reg.remove_knowledge("simplewiki")
    assert removed is not None and removed.sha256 == "deadbeef"
    assert reg.get_knowledge("simplewiki") is None
    assert reg.remove_knowledge("simplewiki") is None


def test_registry_handles_non_dict_json_gracefully(tmp_path: Path) -> None:
    reg_path = tmp_path / "registry.json"
    reg_path.write_text("[]", encoding="utf-8")
    reg = Registry(reg_path)
    assert reg.list_models() == []
    assert reg.list_knowledge() == []


def test_directory_size_bytes(tmp_path: Path) -> None:
    assert directory_size_bytes(tmp_path / "nonexistent") == 0

    single = tmp_path / "one.bin"
    single.write_bytes(b"12345")
    assert directory_size_bytes(single) == 5

    folder = tmp_path / "tree"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.bin").write_bytes(b"abcd")
    (folder / "sub" / "b.bin").write_bytes(b"123456")
    assert directory_size_bytes(folder) == 10


def test_registry_stores_relative_paths_and_resolves_them(tmp_path: Path) -> None:
    root = tmp_path / "data"
    reg = Registry(root / "registry.json")
    model_dir = root / "models" / "org--m"
    reg.upsert_model(
        ModelRecord(id="org--m", repo_id="org/m", task="text-generation", local_path=str(model_dir))
    )
    raw = json.loads((root / "registry.json").read_text(encoding="utf-8"))
    assert raw["models"]["org--m"]["local_path"] == "models/org--m"
    loaded = reg.get_model("org--m")
    assert loaded is not None
    assert Path(loaded.local_path) == model_dir.resolve()


def test_registry_rebases_legacy_absolute_paths_from_another_drive(tmp_path: Path) -> None:
    root = tmp_path / "data"
    (root / "models" / "org--m").mkdir(parents=True)
    legacy = {
        "schema_version": 1,
        "models": {
            "org--m": {
                "id": "org--m",
                "repo_id": "org/m",
                "task": "text-generation",
                "local_path": "Q:\\old\\place\\data\\models\\org--m",
            }
        },
        "knowledge": {
            "wiki": {
                "id": "wiki",
                "kind": "wikipedia",
                "title": "Wiki",
                "source_uri": "https://example.invalid/wiki.xml.bz2",
                "local_path": "Q:\\old\\place\\data\\knowledge\\wiki",
                "index_path": "Q:\\old\\place\\data\\indexes\\wiki.sqlite",
            }
        },
    }
    (root / "registry.json").write_text(json.dumps(legacy), encoding="utf-8")
    reg = Registry(root / "registry.json")

    model = reg.get_model("org--m")
    assert model is not None
    assert Path(model.local_path) == root.resolve() / "models" / "org--m"
    knowledge = reg.get_knowledge("wiki")
    assert knowledge is not None
    assert Path(knowledge.local_path) == root.resolve() / "knowledge" / "wiki"
    assert Path(str(knowledge.index_path)) == root.resolve() / "indexes" / "wiki.sqlite"

    # Any write migrates the file to relative, drive-free paths.
    reg.upsert_knowledge(knowledge)
    raw = json.loads((root / "registry.json").read_text(encoding="utf-8"))
    assert raw["schema_version"] == SCHEMA_VERSION
    assert raw["models"]["org--m"]["local_path"] == "models/org--m"
    assert raw["knowledge"]["wiki"]["index_path"] == "indexes/wiki.sqlite"
