"""End-to-end CLI tests for OpenRedundancy using Typer's CliRunner."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from openredundancy import cli
from openredundancy.config import StorageConfig, StorageLocationError, load_storage_config
from openredundancy.registry import ModelRecord, Registry

runner = CliRunner()


@pytest.fixture
def isolated_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StorageConfig:
    """Patch CLI storage loader to an isolated temp data root (explicit overrides pass through)."""
    data_dir = tmp_path / "data"
    cfg = StorageConfig(data_dir=data_dir)
    cfg.ensure_directories()

    def _loader(requested: Path | str | None = None) -> StorageConfig:
        if requested is not None:
            return load_storage_config(requested)
        return cfg

    monkeypatch.setattr(cli, "load_storage_config", _loader)
    return cfg


def test_version_and_status(isolated_cli: StorageConfig) -> None:
    res_ver = runner.invoke(cli.app, ["--version"])
    assert res_ver.exit_code == 0
    assert "openredundancy" in res_ver.stdout

    res_status = runner.invoke(cli.app, ["status"])
    assert res_status.exit_code == 0
    assert "OpenRedundancy Status" in res_status.stdout
    assert "Installed models" in res_status.stdout


def test_data_dir_override_is_used_by_cli(isolated_cli: StorageConfig, tmp_path: Path) -> None:
    alt_root = tmp_path / "alt_root"
    res = runner.invoke(cli.app, ["--data-dir", str(alt_root), "status"])
    assert res.exit_code == 0
    assert "Storage root valid" in res.stdout
    assert "yes" in res.stdout


def test_storage_error_is_reported_by_cli(
    isolated_cli: StorageConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _reject(requested: Path | str | None = None) -> StorageConfig:
        raise StorageLocationError("path escapes the data root")

    monkeypatch.setattr(cli, "load_storage_config", _reject)
    res = runner.invoke(cli.app, ["status"])
    assert res.exit_code == 1
    assert "data root" in res.output


def test_doctor_command(isolated_cli: StorageConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli,
        "run_doctor",
        lambda cfg: {
            "python": "3.10.5",
            "executable": ".venv/Scripts/python.exe",
            "data_dir": str(cfg.data_dir),
            "storage_ok": True,
            "data_dir_exists": True,
            "disk": {"total_gb": 1800.0, "used_gb": 300.0, "free_gb": 1500.0},
            "packages": {
                "huggingface_hub": {"installed": True, "version": "0.35.3", "error": None},
                "transformers": {"installed": True, "version": "4.57.1", "error": None},
            },
            "gpu": {"cuda_available": True, "device_name": "RTX 3060", "vram_gb": 12.0},
            "leaked_env": {},
            "ok": True,
        },
    )
    res = runner.invoke(cli.app, ["doctor"])
    assert res.exit_code == 0
    assert "RTX 3060" in res.stdout


def test_models_and_knowledge_catalogs(isolated_cli: StorageConfig) -> None:
    res_m = runner.invoke(cli.app, ["models", "catalog"])
    assert res_m.exit_code == 0
    assert "Qwen/Qwen3-4B" in res_m.stdout

    res_k = runner.invoke(cli.app, ["knowledge", "catalog"])
    assert res_k.exit_code == 0
    assert "wikipedia-simple" in res_k.stdout


def test_models_search_cli(
    isolated_cli: StorageConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cli,
        "search_hub_models",
        lambda config, query, **kwargs: [
            {
                "repo_id": "Qwen/Qwen3-4B",
                "task": "text-generation",
                "downloads": 500000,
                "likes": 800,
                "gated": False,
            }
        ],
    )
    res = runner.invoke(cli.app, ["models", "search", "qwen3", "--limit", "5"])
    assert res.exit_code == 0
    assert "Qwen/Qwen3-4B" in res.stdout
    assert "open" in res.stdout


def test_models_files_cli_and_allow_patterns(
    isolated_cli: StorageConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cli,
        "list_hub_files",
        lambda cfg, repo, **kw: [
            {"path": "Q8_0/model-00001.gguf", "size_bytes": 1024 * 1024 * 500},
        ],
    )
    res_files = runner.invoke(cli.app, ["models", "files", "demo/gguf-repo", "--filter", "*Q8*"])
    assert res_files.exit_code == 0
    assert "Q8_0/model-00001.gguf" in res_files.stdout

    captured_allow: list[object] = []

    def _fake_dl(cfg: StorageConfig, reg: Registry, repo: str, **kw: object) -> ModelRecord:
        captured_allow.append(kw.get("allow_patterns"))
        return ModelRecord(
            id="demo--gguf-repo", repo_id=repo, task="text-generation", local_path="x"
        )

    monkeypatch.setattr(cli, "download_model", _fake_dl)
    res_dl = runner.invoke(
        cli.app,
        ["models", "download", "demo/gguf-repo", "--allow", "*Q8_0*", "--allow", "*.json"],
    )
    assert res_dl.exit_code == 0
    assert captured_allow == [["*Q8_0*", "*.json"]]


def test_runtime_status_and_gguf_model_info_cli(
    isolated_cli: StorageConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "find_llama_cpp_binary", lambda cfg: None)
    res_rt = runner.invoke(cli.app, ["runtime", "status"])
    assert res_rt.exit_code == 0
    assert "install-llama-cpp" in res_rt.stdout

    registry = Registry(isolated_cli.registry_path)
    gguf_dir = isolated_cli.model_path("demo-gguf")
    gguf_dir.mkdir(parents=True, exist_ok=True)
    (gguf_dir / "demo-Q4_K_M.gguf").write_bytes(b"gguf" * 100)
    registry.upsert_model(
        ModelRecord(
            id="demo-gguf",
            repo_id="demo/gguf",
            task="text-generation",
            local_path=str(gguf_dir),
            size_bytes=400,
        )
    )

    res_info = runner.invoke(cli.app, ["models", "info", "demo-gguf"])
    assert res_info.exit_code == 0
    assert "llama.cpp (GGUF)" in res_info.stdout
    assert "demo-Q4_K_M.gguf" in res_info.stdout


def test_knowledge_ingest_search_read_and_remove(
    isolated_cli: StorageConfig,
    tmp_path: Path,
) -> None:
    docs_dir = tmp_path / "manual"
    docs_dir.mkdir()
    (docs_dir / "water.md").write_text(
        "# Water Purification\n\nBoil drinking water at a rolling boil for at least 1 minute.",
        encoding="utf-8",
    )

    res_ingest = runner.invoke(
        cli.app,
        ["knowledge", "ingest", "survival", str(docs_dir), "--title", "Survival Guide"],
    )
    assert res_ingest.exit_code == 0
    assert "Indexed" in res_ingest.stdout

    res_list = runner.invoke(cli.app, ["knowledge", "list"])
    assert res_list.exit_code == 0
    assert "survival" in res_list.stdout

    res_search = runner.invoke(cli.app, ["knowledge", "search", "rolling boil"])
    assert res_search.exit_code == 0
    assert "Water Purification" in res_search.stdout

    res_read = runner.invoke(cli.app, ["knowledge", "read", "survival", "Water Purification"])
    assert res_read.exit_code == 0
    assert "at least 1 minute" in res_read.stdout

    res_rm = runner.invoke(cli.app, ["knowledge", "remove", "survival"])
    assert res_rm.exit_code == 0
    assert "Removed knowledge source" in res_rm.stdout


def test_offline_ask_integrates_knowledge_and_model(
    isolated_cli: StorageConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docs_dir = tmp_path / "kb"
    docs_dir.mkdir()
    (docs_dir / "first_aid.md").write_text(
        "# Hypothermia First Aid\n\nMove the person indoors and warm the core gradually.",
        encoding="utf-8",
    )
    ingest_res = runner.invoke(cli.app, ["knowledge", "ingest", "med", str(docs_dir)])
    assert ingest_res.exit_code == 0

    registry = Registry(isolated_cli.registry_path)
    model_dir = isolated_cli.model_path("demo-llm")
    model_dir.mkdir(parents=True, exist_ok=True)
    registry.upsert_model(
        ModelRecord(
            id="demo-llm",
            repo_id="demo/llm",
            task="text-generation",
            local_path=str(model_dir),
        )
    )

    captured: dict[str, object] = {}

    def _fake_run(
        config: StorageConfig,
        reg: Registry,
        identifier: str,
        prompt: str,
        **kwargs: object,
    ) -> dict[str, object]:
        captured["identifier"] = identifier
        captured["prompt"] = prompt
        captured["contexts"] = kwargs.get("contexts")
        return {
            "model_id": identifier,
            "repo_id": "demo/llm",
            "task": "text-generation",
            "local_path": str(model_dir),
            "offline": True,
            "output": "Move the person indoors and warm their core gradually.",
        }

    monkeypatch.setattr(cli, "run_model_offline", _fake_run)

    ask_res = runner.invoke(
        cli.app,
        ["ask", "demo-llm", "How do I treat hypothermia?", "--kb", "med"],
    )
    assert ask_res.exit_code == 0
    assert "Hypothermia First Aid" in ask_res.stdout
    assert "warm their core gradually" in ask_res.stdout
    assert captured["identifier"] == "demo-llm"
    assert isinstance(captured["contexts"], list) and len(captured["contexts"]) == 1


def test_models_download_info_run_and_remove_cli(
    isolated_cli: StorageConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_dir = isolated_cli.model_path("demo--tiny")
    model_dir.mkdir(parents=True, exist_ok=True)

    def _fake_download(
        config: StorageConfig,
        registry: Registry,
        repo_id: str,
        **kwargs: object,
    ) -> ModelRecord:
        rec = ModelRecord(
            id="demo--tiny",
            repo_id=repo_id,
            task=str(kwargs.get("task") or "text-generation"),
            local_path=str(model_dir),
            size_bytes=2048,
        )
        return registry.upsert_model(rec)

    monkeypatch.setattr(cli, "download_model", _fake_download)
    monkeypatch.setattr(
        cli,
        "run_model_offline",
        lambda config, reg, ident, prompt, **kw: {
            "model_id": ident,
            "repo_id": "demo/tiny",
            "task": "text-generation",
            "local_path": str(model_dir),
            "offline": True,
            "output": f"offline-echo: {prompt}",
        },
    )

    dl = runner.invoke(cli.app, ["models", "download", "demo/tiny", "--task", "text-generation"])
    assert dl.exit_code == 0
    assert "Installed" in dl.stdout

    info = runner.invoke(cli.app, ["models", "info", "demo--tiny"])
    assert info.exit_code == 0
    assert "demo/tiny" in info.stdout

    run_res = runner.invoke(cli.app, ["models", "run", "demo--tiny", "--prompt", "hello"])
    assert run_res.exit_code == 0
    assert "offline-echo: hello" in run_res.stdout

    rm_res = runner.invoke(cli.app, ["models", "remove", "demo--tiny"])
    assert rm_res.exit_code == 0
    assert "Removed model" in rm_res.stdout
