"""Storage layout, strict data-root containment, offline env locking, and diagnostics."""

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

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"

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
    "HF_XET_CACHE",
    "TORCH_HOME",
    "XDG_CACHE_HOME",
    "PIP_CACHE_DIR",
)


class StorageLocationError(ValueError):
    """Raised when a storage path would resolve outside the OpenRedundancy data root."""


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


def is_within_root(path: Path | str, root: Path | str) -> bool:
    """Return True when `path` resolves to `root` itself or a location beneath it."""
    resolved = Path(path).expanduser().resolve()
    resolved_root = Path(root).expanduser().resolve()
    return resolved == resolved_root or resolved.is_relative_to(resolved_root)


def ensure_within_root(path: Path | str, root: Path | str) -> Path:
    """Resolve `path` and mechanically enforce that it stays inside the data root `root`."""
    resolved = Path(path).expanduser().resolve()
    resolved_root = Path(root).expanduser().resolve()
    if not (resolved == resolved_root or resolved.is_relative_to(resolved_root)):
        raise StorageLocationError(
            "All OpenRedundancy data must stay inside the data root "
            f"{str(resolved_root)!r}; got path {str(resolved)!r}. "
            "Set OPENREDUNDANCY_HOME (or --data-dir) to move the whole data root instead."
        )
    return resolved


@dataclass(frozen=True)
class StorageConfig:
    """Authoritative data-root directory layout for models, knowledge, indexes, and caches."""

    data_dir: Path

    def __post_init__(self) -> None:
        raw = str(self.data_dir).strip()
        if not raw:
            raise StorageLocationError("The OpenRedundancy data root cannot be empty.")
        validated = Path(raw).expanduser().resolve()
        object.__setattr__(self, "data_dir", validated)

    def ensure_inside(self, path: Path | str) -> Path:
        """Resolve `path` and require it to live inside this config's data root."""
        return ensure_within_root(path, self.data_dir)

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
        """Create every required storage directory after validating data-root containment."""
        for directory in self.all_directories():
            self.ensure_inside(directory)
            directory.mkdir(parents=True, exist_ok=True)

    def model_path(self, slug: str) -> Path:
        return self.ensure_inside(self.models_dir / sanitize_slug(slug))

    def knowledge_path(self, source_id: str) -> Path:
        return self.ensure_inside(self.knowledge_dir / sanitize_slug(source_id))

    def index_path(self, source_id: str) -> Path:
        return self.ensure_inside(self.indexes_dir / f"{sanitize_slug(source_id)}.sqlite")


def load_storage_config(data_dir: Path | str | None = None) -> StorageConfig:
    """Resolve StorageConfig from explicit path, OPENREDUNDANCY_HOME, or DEFAULT_DATA_DIR."""
    raw: Path | str
    if data_dir is not None:
        raw = data_dir
    else:
        raw = os.environ.get("OPENREDUNDANCY_HOME") or DEFAULT_DATA_DIR
    return StorageConfig(data_dir=Path(raw))


def apply_environment(config: StorageConfig, *, offline: bool = False) -> dict[str, str]:
    """Redirect all ML/cache env vars into the configured data root and set offline lock."""
    env_updates = {
        "OPENREDUNDANCY_HOME": str(config.data_dir),
        "HF_HOME": str(config.hf_home),
        "HF_HUB_CACHE": str(config.hf_hub_cache),
        "HF_DATASETS_CACHE": str(config.hf_datasets_cache),
        "HF_XET_CACHE": str(config.hf_home / "xet"),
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
    """Inspect data-root health, env vars, Python dependencies, and GPU availability."""
    storage_ok = config.data_dir.is_absolute() and all(
        is_within_root(directory, config.data_dir) for directory in config.all_directories()
    )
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
    for key in _CACHE_ENV_KEYS:
        val = os.environ.get(key)
        if val and not is_within_root(val, config.data_dir):
            leaked_env[key] = val

    return {
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "data_dir": str(config.data_dir),
        "storage_ok": storage_ok,
        "data_dir_exists": config.data_dir.exists(),
        "disk": disk,
        "packages": packages,
        "gpu": gpu,
        "leaked_env": leaked_env,
        "ok": bool(
            storage_ok
            and not leaked_env
            and packages["huggingface_hub"]["installed"]
            and packages["transformers"]["installed"]
        ),
    }
