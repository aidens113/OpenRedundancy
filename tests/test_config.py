"""Unit tests for openredundancy.config (F: drive enforcement, slugs, env locking, doctor)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from openredundancy.config import (
    DEFAULT_DATA_DIR,
    REQUIRED_DRIVE,
    StorageConfig,
    StorageLocationError,
    apply_environment,
    ensure_f_drive,
    load_storage_config,
    run_doctor,
    sanitize_slug,
)


def test_ensure_f_drive_accepts_f_paths() -> None:
    resolved = ensure_f_drive(Path("f:/openmodels/OpenRedundancy/data"))
    assert resolved.drive.upper() == REQUIRED_DRIVE
    assert resolved.parts[1:] == ("openmodels", "OpenRedundancy", "data")


@pytest.mark.parametrize("bad_path", ["C:/temp/openredundancy", "D:/models/cache", "c:/Users/test"])
def test_ensure_f_drive_rejects_non_f_drives(bad_path: str) -> None:
    with pytest.raises(StorageLocationError, match="F:"):
        ensure_f_drive(Path(bad_path))


def test_storage_config_rejects_c_and_d_drives() -> None:
    with pytest.raises(StorageLocationError):
        StorageConfig(data_dir=Path("C:/openredundancy_data"))
    with pytest.raises(StorageLocationError):
        StorageConfig(data_dir=Path("D:/openredundancy_data"))


def test_storage_config_allow_non_f_drive_for_tests(tmp_path: Path) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data", allow_non_f_drive=True)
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


def test_load_storage_config_uses_env_and_enforces_f(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENREDUNDANCY_HOME", raising=False)
    default_cfg = load_storage_config()
    assert default_cfg.data_dir == DEFAULT_DATA_DIR.resolve()

    monkeypatch.setenv("OPENREDUNDANCY_HOME", "F:/custom/openredundancy")
    env_cfg = load_storage_config()
    assert env_cfg.data_dir == Path("F:/custom/openredundancy").resolve()

    monkeypatch.setenv("OPENREDUNDANCY_HOME", "C:/forbidden/location")
    with pytest.raises(StorageLocationError):
        load_storage_config()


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

    cfg = StorageConfig(data_dir=tmp_path / "storage", allow_non_f_drive=True)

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
    cfg = StorageConfig(data_dir=tmp_path / "doctor_data", allow_non_f_drive=True)
    cfg.ensure_directories()

    report = run_doctor(cfg)
    expected_keys = {
        "python",
        "executable",
        "data_dir",
        "drive_ok",
        "data_dir_exists",
        "disk",
        "packages",
        "gpu",
        "leaked_env",
        "ok",
    }
    assert expected_keys.issubset(report.keys())
    assert report["drive_ok"] is True
    assert report["data_dir_exists"] is True
    assert isinstance(report["disk"]["free_gb"], float)
    assert "huggingface_hub" in report["packages"]
    assert "transformers" in report["packages"]

    # Strict F: config detects cache env vars leaking onto C:
    strict_cfg = StorageConfig(data_dir=Path("F:/openmodels/OpenRedundancy/data"))
    monkeypatch.setenv("HF_HOME", "C:/Users/someone/.cache/huggingface")
    strict_report = run_doctor(strict_cfg)
    assert strict_report["drive_ok"] is True
    assert "HF_HOME" in strict_report["leaked_env"]
    assert strict_report["ok"] is False
