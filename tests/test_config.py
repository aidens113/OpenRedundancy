"""Unit tests for openredundancy.config (data-root containment, slugs, env locking, doctor)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from openredundancy.config import (
    _CACHE_ENV_KEYS,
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


def test_default_data_dir_is_project_relative() -> None:
    assert DEFAULT_DATA_DIR == PROJECT_ROOT / "data"
    assert (PROJECT_ROOT / "src" / "openredundancy" / "config.py").is_file()


def test_ensure_within_root_accepts_root_and_children(tmp_path: Path) -> None:
    root = tmp_path / "data"
    assert ensure_within_root(root, root) == root.resolve()
    child = ensure_within_root(root / "models" / "x", root)
    assert child == (root / "models" / "x").resolve()
    assert is_within_root(child, root)


@pytest.mark.parametrize("escape", ["..", "../sibling", "models/../../outside"])
def test_ensure_within_root_rejects_escapes(tmp_path: Path, escape: str) -> None:
    root = tmp_path / "data"
    with pytest.raises(StorageLocationError, match="data root"):
        ensure_within_root(root / escape, root)
    assert not is_within_root(root / escape, root)


def test_ensure_within_root_rejects_sibling_prefix(tmp_path: Path) -> None:
    # "data-other" shares a string prefix with "data" but is not inside it.
    root = tmp_path / "data"
    with pytest.raises(StorageLocationError):
        ensure_within_root(tmp_path / "data-other" / "file", root)


def test_storage_config_rejects_empty_root() -> None:
    with pytest.raises(StorageLocationError):
        StorageConfig(data_dir="   ")  # type: ignore[arg-type]


def test_storage_config_layout_inside_root(tmp_path: Path) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data")
    cfg.ensure_directories()

    assert cfg.models_dir.is_dir()
    assert cfg.knowledge_dir.is_dir()
    assert cfg.indexes_dir.is_dir()
    assert cfg.cache_dir.is_dir()
    assert cfg.hf_home.is_dir()
    assert cfg.hf_hub_cache.is_dir()
    assert cfg.hf_datasets_cache.is_dir()
    assert cfg.torch_home.is_dir()
    assert cfg.pip_cache_dir.is_dir()
    assert cfg.tmp_dir.is_dir()
    assert cfg.registry_path == cfg.data_dir / "registry.json"
    assert cfg.model_path("Qwen/Qwen2.5-3B-Instruct") == (
        cfg.models_dir / "qwen--qwen2.5-3b-instruct"
    ).resolve()
    assert cfg.knowledge_path("simplewiki/2026") == (
        cfg.knowledge_dir / "simplewiki--2026"
    ).resolve()
    assert cfg.index_path("simplewiki") == (cfg.indexes_dir / "simplewiki.sqlite").resolve()


def test_load_storage_config_uses_default_env_and_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENREDUNDANCY_HOME", raising=False)
    default_cfg = load_storage_config()
    assert default_cfg.data_dir == DEFAULT_DATA_DIR.resolve()

    env_root = tmp_path / "custom" / "openredundancy"
    monkeypatch.setenv("OPENREDUNDANCY_HOME", str(env_root))
    env_cfg = load_storage_config()
    assert env_cfg.data_dir == env_root.resolve()

    explicit = tmp_path / "explicit"
    assert load_storage_config(explicit).data_dir == explicit.resolve()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Qwen/Qwen2.5-3B-Instruct", "qwen--qwen2.5-3b-instruct"),
        ("  BAAI/bge-small-en-v1.5  ", "baai--bge-small-en-v1.5"),
        ("org\\model name!@#", "org--model-name"),
        ("simple_wiki_2026", "simple_wiki_2026"),
    ],
)
def test_sanitize_slug_normalizes_valid_names(raw: str, expected: str) -> None:
    assert sanitize_slug(raw) == expected


@pytest.mark.parametrize("bad", ["", "   ", "../escape", "a/../b", "..", "a\\..\\b", "..."])
def test_sanitize_slug_rejects_traversal_and_empty(bad: str) -> None:
    with pytest.raises(ValueError):
        sanitize_slug(bad)


def test_apply_environment_online_and_offline_locking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = (
        "OPENREDUNDANCY_HOME",
        "HF_HOME",
        "HF_HUB_CACHE",
        "HF_DATASETS_CACHE",
        "HF_XET_CACHE",
        "TORCH_HOME",
        "XDG_CACHE_HOME",
        "PIP_CACHE_DIR",
        "HF_HUB_DISABLE_TELEMETRY",
        "HF_HUB_OFFLINE",
        "TRANSFORMERS_OFFLINE",
        "HF_DATASETS_OFFLINE",
    )
    for key in keys:
        monkeypatch.delenv(key, raising=False)

    cfg = StorageConfig(data_dir=tmp_path / "storage")

    offline_env = apply_environment(cfg, offline=True)
    assert offline_env["HF_HUB_OFFLINE"] == "1"
    assert offline_env["TRANSFORMERS_OFFLINE"] == "1"
    assert offline_env["HF_DATASETS_OFFLINE"] == "1"
    assert os.environ["HF_HUB_OFFLINE"] == "1"
    assert os.environ["TRANSFORMERS_OFFLINE"] == "1"
    assert os.environ["HF_DATASETS_OFFLINE"] == "1"
    assert os.environ["HF_HOME"] == str(cfg.hf_home)
    assert os.environ["HF_HUB_CACHE"] == str(cfg.hf_hub_cache)
    assert os.environ["HF_DATASETS_CACHE"] == str(cfg.hf_datasets_cache)
    assert os.environ["HF_XET_CACHE"] == str(cfg.hf_home / "xet")
    assert os.environ["TORCH_HOME"] == str(cfg.torch_home)
    assert os.environ["PIP_CACHE_DIR"] == str(cfg.pip_cache_dir)
    assert os.environ["HF_HUB_DISABLE_TELEMETRY"] == "1"

    online_env = apply_environment(cfg, offline=False)
    assert "HF_HUB_OFFLINE" not in online_env
    assert "HF_HUB_OFFLINE" not in os.environ
    assert "TRANSFORMERS_OFFLINE" not in os.environ
    assert "HF_DATASETS_OFFLINE" not in os.environ
    assert os.environ["HF_HOME"] == str(cfg.hf_home)


def test_run_doctor_structure_and_leaked_env_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "doctor_data")
    cfg.ensure_directories()
    for key in _CACHE_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

    report = run_doctor(cfg)
    expected_keys = {
        "python",
        "executable",
        "data_dir",
        "storage_ok",
        "data_dir_exists",
        "disk",
        "packages",
        "gpu",
        "leaked_env",
        "ok",
    }
    assert expected_keys.issubset(report.keys())
    assert report["storage_ok"] is True
    assert report["leaked_env"] == {}
    assert report["data_dir_exists"] is True
    assert isinstance(report["disk"]["free_gb"], float)
    assert "huggingface_hub" in report["packages"]
    assert "transformers" in report["packages"]

    # A cache env var resolving outside the data root is reported as leaked.
    outside = tmp_path / "elsewhere" / ".cache" / "huggingface"
    monkeypatch.setenv("HF_HOME", str(outside))
    leaked_report = run_doctor(cfg)
    assert leaked_report["storage_ok"] is True
    assert leaked_report["leaked_env"] == {"HF_HOME": str(outside)}
    assert leaked_report["ok"] is False
