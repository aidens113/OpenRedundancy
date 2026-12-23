"""OpenRedundancy: offline emergency AI models and reference knowledge toolkit."""

from openredundancy.config import (
    DEFAULT_DATA_DIR,
    PROJECT_ROOT,
    StorageConfig,
    StorageLocationError,
    apply_environment,
    ensure_within_root,
    is_within_root,
    load_storage_config,
    run_doctor,
    sanitize_slug,
)
from openredundancy.registry import KnowledgeRecord, ModelRecord, Registry

__version__ = "0.1.0"

__all__ = [
    "DEFAULT_DATA_DIR",
    "PROJECT_ROOT",
    "KnowledgeRecord",
    "ModelRecord",
    "Registry",
    "StorageConfig",
    "StorageLocationError",
    "__version__",
    "apply_environment",
    "ensure_within_root",
    "is_within_root",
    "load_storage_config",
    "run_doctor",
    "sanitize_slug",
]
