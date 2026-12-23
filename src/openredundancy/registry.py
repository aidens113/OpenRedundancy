"""Atomic JSON registry tracking locally installed models and offline knowledge sources."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openredundancy.config import sanitize_slug

# Schema 2: local_path / index_path are stored relative to the data root (the registry's
# folder). Schema 1 stored absolute paths; those are rebased on load.
SCHEMA_VERSION = 2

_PATH_FIELDS = ("local_path", "index_path")
_DATA_ROOT_TOP_LEVEL = ("models", "knowledge", "indexes", "bin", "cache", "tmp")


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def directory_size_bytes(path: Path) -> int:
    """Compute total size in bytes of a file or directory tree."""
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                continue
    return total


@dataclass
class ModelRecord:
    """Metadata for a locally downloaded Hugging Face model stored in the data root."""

    id: str
    repo_id: str
    task: str
    local_path: str
    revision: str = "main"
    size_bytes: int = 0
    downloaded_at: str = field(default_factory=utc_now_iso)
    architectures: list[str] = field(default_factory=list)
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ModelRecord:
        return cls(
            id=str(data["id"]),
            repo_id=str(data["repo_id"]),
            task=str(data["task"]),
            local_path=str(data["local_path"]),
            revision=str(data.get("revision", "main")),
            size_bytes=int(data.get("size_bytes", 0)),
            downloaded_at=str(data.get("downloaded_at", "")),
            architectures=[str(a) for a in data.get("architectures", [])],
            notes=str(data.get("notes", "")),
        )


@dataclass
class KnowledgeRecord:
    """Metadata for a locally stored, optionally FTS5-indexed knowledge source in the data root."""

    id: str
    kind: str
    title: str
    source_uri: str
    local_path: str
    index_path: str | None = None
    document_count: int = 0
    size_bytes: int = 0
    downloaded_at: str = field(default_factory=utc_now_iso)
    sha256: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> KnowledgeRecord:
        return cls(
            id=str(data["id"]),
            kind=str(data["kind"]),
            title=str(data["title"]),
            source_uri=str(data["source_uri"]),
            local_path=str(data["local_path"]),
            index_path=str(data["index_path"]) if data.get("index_path") else None,
            document_count=int(data.get("document_count", 0)),
            size_bytes=int(data.get("size_bytes", 0)),
            downloaded_at=str(data.get("downloaded_at", "")),
            sha256=str(data["sha256"]) if data.get("sha256") else None,
            metadata=dict(data.get("metadata", {})),
        )


class Registry:
    """Persistent atomic JSON manifest for installed models and offline knowledge bases."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _empty_state(self) -> dict[str, Any]:
        return {"schema_version": SCHEMA_VERSION, "models": {}, "knowledge": {}}

    @property
    def data_root(self) -> Path:
        """The data root that relative registry paths are anchored to (registry's folder)."""
        return self.path.parent.resolve()

    def _to_absolute(self, value: str) -> str:
        """Resolve a stored path against the data root, rebasing legacy absolute paths."""
        raw = Path(value)
        if not raw.is_absolute():
            return str((self.data_root / raw).resolve())
        if raw.exists():
            return str(raw)
        # Legacy absolute path from a moved or re-lettered data root: keep the part from the
        # first top-level data-root folder onward and anchor it to the current data root.
        parts = raw.parts
        for index, part in enumerate(parts):
            if part.lower() in _DATA_ROOT_TOP_LEVEL:
                return str(self.data_root.joinpath(*parts[index:]))
        return str(raw)

    def _to_stored(self, value: str) -> str:
        """Store paths inside the data root relative to it (POSIX separators)."""
        raw = Path(value)
        if not raw.is_absolute():
            return raw.as_posix()
        try:
            return raw.resolve().relative_to(self.data_root).as_posix()
        except ValueError:
            return str(raw)

    def _convert_paths(self, state: dict[str, Any], convert: Any) -> dict[str, Any]:
        converted = {
            "schema_version": state["schema_version"],
            "models": {},
            "knowledge": {},
        }
        for section in ("models", "knowledge"):
            for key, item in state[section].items():
                entry = dict(item)
                for field_name in _PATH_FIELDS:
                    if entry.get(field_name):
                        entry[field_name] = convert(str(entry[field_name]))
                converted[section][key] = entry
        return converted

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return self._empty_state()
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return self._empty_state()
        state = {
            "schema_version": int(raw.get("schema_version", SCHEMA_VERSION)),
            "models": dict(raw.get("models", {})),
            "knowledge": dict(raw.get("knowledge", {})),
        }
        return self._convert_paths(state, self._to_absolute)

    def _save(self, state: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stored = self._convert_paths(state, self._to_stored)
        stored["schema_version"] = SCHEMA_VERSION
        tmp_path = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        tmp_path.write_text(json.dumps(stored, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp_path, self.path)

    # --- Models ----------------------------------------------------------------

    def list_models(self) -> list[ModelRecord]:
        state = self._load()
        return [
            ModelRecord.from_dict(item)
            for _, item in sorted(state["models"].items(), key=lambda kv: kv[0])
        ]

    def get_model(self, identifier: str) -> ModelRecord | None:
        state = self._load()
        models = state["models"]
        if identifier in models:
            return ModelRecord.from_dict(models[identifier])

        lowered = identifier.strip().lower()
        for item in models.values():
            if str(item.get("repo_id", "")).lower() == lowered:
                return ModelRecord.from_dict(item)

        try:
            slug = sanitize_slug(identifier)
        except ValueError:
            return None
        if slug in models:
            return ModelRecord.from_dict(models[slug])
        return None

    def upsert_model(self, record: ModelRecord) -> ModelRecord:
        state = self._load()
        state["models"][record.id] = record.to_dict()
        self._save(state)
        return record

    def remove_model(self, identifier: str) -> ModelRecord | None:
        existing = self.get_model(identifier)
        if existing is None:
            return None
        state = self._load()
        state["models"].pop(existing.id, None)
        self._save(state)
        return existing

    # --- Knowledge -------------------------------------------------------------

    def list_knowledge(self) -> list[KnowledgeRecord]:
        state = self._load()
        return [
            KnowledgeRecord.from_dict(item)
            for _, item in sorted(state["knowledge"].items(), key=lambda kv: kv[0])
        ]

    def get_knowledge(self, source_id: str) -> KnowledgeRecord | None:
        state = self._load()
        knowledge = state["knowledge"]
        if source_id in knowledge:
            return KnowledgeRecord.from_dict(knowledge[source_id])
        try:
            slug = sanitize_slug(source_id)
        except ValueError:
            return None
        if slug in knowledge:
            return KnowledgeRecord.from_dict(knowledge[slug])
        return None

    def upsert_knowledge(self, record: KnowledgeRecord) -> KnowledgeRecord:
        state = self._load()
        state["knowledge"][record.id] = record.to_dict()
        self._save(state)
        return record

    def remove_knowledge(self, source_id: str) -> KnowledgeRecord | None:
        existing = self.get_knowledge(source_id)
        if existing is None:
            return None
        state = self._load()
        state["knowledge"].pop(existing.id, None)
        self._save(state)
        return existing
