"""Storage layout, strict F: drive enforcement, offline env locking, and diagnostics."""

from __future__ import annotations

import importlib
import importlib.util
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REQUIRED_DRIVE = "F:"
DEFAULT_DATA_DIR = Path("F:/openmodels/OpenRedundancy/data")

_OFFLINE_ENV_KEYS = (
    "HF_HUB_OFFLINE",
    "TRANSFORMERS_OFFLINE",
    "HF_DATASETS_OFFLINE",
)

_CACHE_ENV_KEYS = (
    "OPENREDUNDANCY_HOME",
    "HF_HOME",
    "HF_HUB_CACHE",
    "HF_DATASETS_CACHE",
    "TORCH_HOME",
    "XDG_CACHE_HOME",
    "PIP_CACHE_DIR",
)


class StorageLocationError(ValueError):
    """Raised when a configured storage or data path violates the F: drive invariant."""


def sanitize_slug(name: str) -> str:
    """Convert a model repo ID or knowledge ID into a safe, deterministic filesystem slug."""
    cleaned = name.strip().lower().replace("\\", "/")
    if not cleaned:
        raise ValueError("Identifier cannot be empty.")
    if ".." in cleaned.split("/"):
        raise ValueError(f"Identifier cannot contain path traversal segments: {name!r}")
    cleaned = cleaned.replace("/", "--")
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", cleaned)
    cleaned = re.sub(r"-{3,}", "--", cleaned).strip(".-_")
    if not cleaned:
        raise ValueError(f"Identifier produces an empty slug: {name!r}")
    return cleaned


def ensure_f_drive(path: Path | str, *, allow_non_f_drive: bool = False) -> Path:
    """Resolve `path` and mechanically enforce that it resides on the F: drive."""
    resolved = Path(path).expanduser().resolve()
    if allow_non_f_drive:
        return resolved

    drive = resolved.drive.upper()
    if drive != REQUIRED_DRIVE:
        raise StorageLocationError(
            f"All OpenRedundancy data must be installed on the {REQUIRED_DRIVE} drive; "
            f"got path {str(resolved)!r} (drive {drive or 'none'!r}). "
            f"Set OPENREDUNDANCY_HOME to a folder on {REQUIRED_DRIVE} (for example "
            f"{str(DEFAULT_DATA_DIR)!r})."
        )
    return resolved


@dataclass(frozen=True)
class StorageConfig:
    """Authoritative F:-drive directory layout for models, knowledge, indexes, and caches."""

    data_dir: Path
    allow_non_f_drive: bool = False

    def __post_init__(self) -> None:
        validated = ensure_f_drive(self.data_dir, allow_non_f_drive=self.allow_non_f_drive)
        object.__setattr__(self, "data_dir", validated)

    @property
    def models_dir(self) -> Path:
        return self.data_dir / "models"

    @property
    def knowledge_dir(self) -> Path:
        return self.data_dir / "knowledge"

    @property
    def indexes_dir(self) -> Path:
        return self.data_dir / "indexes"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def hf_home(self) -> Path:
        return self.cache_dir / "huggingface"

    @property
    def hf_hub_cache(self) -> Path:
        return self.hf_home / "hub"

    @property
    def hf_datasets_cache(self) -> Path:
        return self.hf_home / "datasets"

    @property
    def torch_home(self) -> Path:
        return self.cache_dir / "torch"

    @property
    def pip_cache_dir(self) -> Path:
        return self.cache_dir / "pip"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def bin_dir(self) -> Path:
        return self.data_dir / "bin"

    @property
    def llama_cpp_dir(self) -> Path:
        return self.bin_dir / "llama.cpp"

    @property
    def registry_path(self) -> Path:
        return self.data_dir / "registry.json"

    def all_directories(self) -> tuple[Path, ...]:
        return (
            self.data_dir,
            self.models_dir,
            self.knowledge_dir,
            self.indexes_dir,
            self.cache_dir,
            self.hf_home,
            self.hf_hub_cache,
            self.hf_datasets_cache,
            self.torch_home,
            self.pip_cache_dir,
            self.tmp_dir,
            self.bin_dir,
        )

    def ensure_directories(self) -> None:
        """Create every required storage directory after validating the F: drive rule."""
        for directory in self.all_directories():
            ensure_f_drive(directory, allow_non_f_drive=self.allow_non_f_drive)
            directory.mkdir(parents=True, exist_ok=True)

    def model_path(self, slug: str) -> Path:
        target = (self.models_dir / sanitize_slug(slug)).resolve()
        return ensure_f_drive(target, allow_non_f_drive=self.allow_non_f_drive)

    def knowledge_path(self, source_id: str) -> Path:
        target = (self.knowledge_dir / sanitize_slug(source_id)).resolve()
        return ensure_f_drive(target, allow_non_f_drive=self.allow_non_f_drive)

    def index_path(self, source_id: str) -> Path:
        target = (self.indexes_dir / f"{sanitize_slug(source_id)}.sqlite").resolve()
        return ensure_f_drive(target, allow_non_f_drive=self.allow_non_f_drive)


def load_storage_config(
    data_dir: Path | str | None = None,
    *,
    allow_non_f_drive: bool = False,
) -> StorageConfig:
    """Resolve StorageConfig from explicit path, OPENREDUNDANCY_HOME, or DEFAULT_DATA_DIR."""
    raw: Path | str
    if data_dir is not None:
        raw = data_dir
    else:
        raw = os.environ.get("OPENREDUNDANCY_HOME") or DEFAULT_DATA_DIR
    return StorageConfig(data_dir=Path(raw), allow_non_f_drive=allow_non_f_drive)


def apply_environment(config: StorageConfig, *, offline: bool = False) -> dict[str, str]:
    """Redirect all ML/cache env vars onto the configured F: storage and set offline lock."""
    env_updates = {
        "OPENREDUNDANCY_HOME": str(config.data_dir),
        "HF_HOME": str(config.hf_home),
        "HF_HUB_CACHE": str(config.hf_hub_cache),
        "HF_DATASETS_CACHE": str(config.hf_datasets_cache),
        "TORCH_HOME": str(config.torch_home),
        "XDG_CACHE_HOME": str(config.cache_dir),
        "PIP_CACHE_DIR": str(config.pip_cache_dir),
        "HF_HUB_DISABLE_TELEMETRY": "1",
    }
    if offline:
        for key in _OFFLINE_ENV_KEYS:
            env_updates[key] = "1"
    else:
        for key in _OFFLINE_ENV_KEYS:
            os.environ.pop(key, None)

    for key, value in env_updates.items():
        os.environ[key] = value
    return env_updates


def _probe_module(name: str) -> dict[str, Any]:
    spec = importlib.util.find_spec(name)
    if spec is None:
        return {"installed": False, "version": None, "error": None}
    try:
        module = importlib.import_module(name)
        return {
            "installed": True,
            "version": getattr(module, "__version__", "unknown"),
            "error": None,
        }
    except Exception as exc:  # pragma: no cover - defensive runtime probe
        return {"installed": False, "version": None, "error": str(exc)}


def run_doctor(config: StorageConfig) -> dict[str, Any]:
    """Inspect storage drive health, env vars, Python dependencies, and GPU availability."""
    drive_ok = config.allow_non_f_drive or config.data_dir.drive.upper() == REQUIRED_DRIVE
    anchor = config.data_dir
    while not anchor.exists() and anchor.parent != anchor:
        anchor = anchor.parent

    disk: dict[str, Any] = {"total_gb": None, "used_gb": None, "free_gb": None}
    if anchor.exists():
        usage = shutil.disk_usage(anchor)
        gib = 1024**3
        disk = {
            "total_gb": round(usage.total / gib, 2),
            "used_gb": round(usage.used / gib, 2),
            "free_gb": round(usage.free / gib, 2),
        }

    packages = {
        pkg: _probe_module(pkg)
        for pkg in ("huggingface_hub", "transformers", "torch", "safetensors", "accelerate")
    }

    gpu: dict[str, Any] = {"cuda_available": False, "device_name": None, "vram_gb": None}
    if packages["torch"]["installed"]:
        try:
            import torch  # type: ignore[import-not-found]

            if torch.cuda.is_available():
                props = torch.cuda.get_device_properties(0)
                gpu = {
                    "cuda_available": True,
                    "device_name": props.name,
                    "vram_gb": round(props.total_memory / (1024**3), 2),
                }
        except Exception as exc:  # pragma: no cover - defensive runtime probe
            gpu["error"] = str(exc)

    leaked_env: dict[str, str] = {}
    if not config.allow_non_f_drive:
        for key in _CACHE_ENV_KEYS:
            val = os.environ.get(key)
            if val and Path(val).drive.upper() != REQUIRED_DRIVE:
                leaked_env[key] = val

    return {
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "data_dir": str(config.data_dir),
        "drive_ok": drive_ok,
        "data_dir_exists": config.data_dir.exists(),
        "disk": disk,
        "packages": packages,
        "gpu": gpu,
        "leaked_env": leaked_env,
        "ok": bool(
            drive_ok
            and not leaked_env
            and packages["huggingface_hub"]["installed"]
            and packages["transformers"]["installed"]
        ),
    }
