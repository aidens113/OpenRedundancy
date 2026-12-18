"""Unit tests for openredundancy.gguf (GGUF discovery, llama.cpp runtime, offline execution)."""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path
from typing import Any

import pytest

from openredundancy.config import StorageConfig
from openredundancy.gguf import (
    GgufError,
    GgufRuntimeNotFoundError,
    _safe_extract_zip,
    _select_release_assets,
    discover_gguf_models,
    find_llama_cpp_binary,
    install_llama_cpp_runtime,
    is_gguf_model_dir,
    run_gguf_offline,
    select_gguf_file,
)
from openredundancy.models import detect_task_from_config, run_model_offline
from openredundancy.registry import ModelRecord, Registry


def _populate_multi_quant_gguf_dir(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    # Auxiliary MTP draft file (must be skipped)
    (root / "mtp-Qwen4-35B-A3B-Q8_0.gguf").write_bytes(b"m" * 20)
    # Cache directory artifact (must be skipped)
    cache_dir = root / ".cache" / "huggingface"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "ignored.gguf").write_bytes(b"c" * 50)
    # Vision projector (must be paired as mmproj, not listed as standalone LLM)
    (root / "mmproj-model-f16.gguf").write_bytes(b"v" * 30)
    # Large standalone Q8_0 GGUF
    (root / "Qwen4-35B-A3B-Q8_0.gguf").write_bytes(b"8" * 500)
    # Smaller split UD-Q4_K_XL GGUF (2 shards)
    q4_dir = root / "UD-Q4_K_XL"
    q4_dir.mkdir()
    (q4_dir / "Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf").write_bytes(b"4" * 100)
    (q4_dir / "Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf").write_bytes(b"4" * 200)
    return root


def test_discover_and_select_gguf_models(tmp_path: Path) -> None:
    model_dir = _populate_multi_quant_gguf_dir(tmp_path / "qwen4-gguf")
    assert is_gguf_model_dir(model_dir) is True

    entries = discover_gguf_models(model_dir)
    assert len(entries) == 2

    # Sorted by total size ascending -> split Q4 (300 B) first, Q8 (500 B) second.
    q4, q8 = entries
    assert q4.is_split is True
    assert len(q4.shard_paths) == 2
    assert q4.entry_path.name.endswith("-00001-of-00002.gguf")
    assert q4.total_size_bytes == 300
    assert q4.quant_hint == "UD-Q4_K_XL"
    assert q4.mmproj_path is not None and q4.mmproj_path.name == "mmproj-model-f16.gguf"

    assert q8.is_split is False
    assert q8.total_size_bytes == 500
    assert q8.quant_hint == "Q8_0"

    # Default selection picks smallest runnable quant (UD-Q4_K_XL).
    assert select_gguf_file(model_dir).quant_hint == "UD-Q4_K_XL"
    assert select_gguf_file(model_dir, "Q8_0").quant_hint == "Q8_0"
    assert select_gguf_file(model_dir, "UD-Q4_K_XL").quant_hint == "UD-Q4_K_XL"

    with pytest.raises(GgufError, match="did not match"):
        select_gguf_file(model_dir, "IQ2_XXS")

    # Adding safetensors flips is_gguf_model_dir to False.
    (model_dir / "model.safetensors").write_bytes(b"st")
    assert is_gguf_model_dir(model_dir) is False


def test_detect_task_handles_gguf_and_qwen4_moe(tmp_path: Path) -> None:
    model_dir = _populate_multi_quant_gguf_dir(tmp_path / "qwen4")
    (model_dir / "config.json").write_text(
        json.dumps({"architectures": ["Qwen4MoeForConditionalGeneration"], "model_type": "qwen4"}),
        encoding="utf-8",
    )
    task, archs = detect_task_from_config(model_dir)
    assert task == "text-generation"
    assert archs == ["Qwen4MoeForConditionalGeneration"]


def test_find_llama_cpp_binary_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "OpenRedundancy" / "data", allow_non_f_drive=True)
    cfg.ensure_directories()
    monkeypatch.delenv("OPENREDUNDANCY_LLAMA_CPP_BIN", raising=False)
    monkeypatch.setattr("openredundancy.gguf.shutil.which", lambda _: None)

    assert find_llama_cpp_binary(cfg) is None

    # Sibling ..\llama.cpp\build\bin\Release discovery.
    sibling_bin = tmp_path / "llama.cpp" / "build" / "bin" / "Release" / "llama-cli.exe"
    sibling_bin.parent.mkdir(parents=True, exist_ok=True)
    sibling_bin.write_bytes(b"exe")
    assert find_llama_cpp_binary(cfg) == sibling_bin

    # Managed data/bin/llama.cpp takes precedence over sibling build.
    managed_bin = cfg.llama_cpp_dir / "llama-completion.exe"
    managed_bin.parent.mkdir(parents=True, exist_ok=True)
    managed_bin.write_bytes(b"exe")
    assert find_llama_cpp_binary(cfg) == managed_bin

    # Explicit env override wins over everything.
    custom_bin = tmp_path / "custom" / "llama-cli.exe"
    custom_bin.parent.mkdir(parents=True, exist_ok=True)
    custom_bin.write_bytes(b"exe")
    monkeypatch.setenv("OPENREDUNDANCY_LLAMA_CPP_BIN", str(custom_bin))
    assert find_llama_cpp_binary(cfg) == custom_bin


def test_run_gguf_offline_and_auto_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data", allow_non_f_drive=True)
    cfg.ensure_directories()
    reg = Registry(cfg.registry_path)

    model_dir = _populate_multi_quant_gguf_dir(cfg.model_path("qwen4-gguf"))
    rec = ModelRecord(
        id="qwen4-gguf",
        repo_id="miaomiao1233/Qwen4-35B-A3B-Uncensored-Q8-GGUF",
        task="text-generation",
        local_path=str(model_dir),
    )
    reg.upsert_model(rec)

    fake_bin = cfg.llama_cpp_dir / "llama-cli.exe"
    fake_bin.parent.mkdir(parents=True, exist_ok=True)
    fake_bin.write_bytes(b"exe")

    captured: dict[str, Any] = {}

    class _FakeCompleted:
        returncode = 0
        stdout = (
            "build      : b13435\n"
            "available commands:\n"
            "  /exit or Ctrl+C     stop or exit\n\n"
            "> How do I purify water?\n\n"
            "[Start thinking]\nChecking excerpt.\n[End thinking]\n\n"
            "Boil water for at least 1 minute.\n\n"
            "Exiting...\n"
        )
        stderr = ""

    def _fake_subprocess_run(cmd: list[str], **kwargs: Any) -> _FakeCompleted:
        captured["cmd"] = list(cmd)
        captured["offline_env"] = {
            "HF_HUB_OFFLINE": os.environ.get("HF_HUB_OFFLINE"),
            "TRANSFORMERS_OFFLINE": os.environ.get("TRANSFORMERS_OFFLINE"),
        }
        f_idx = cmd.index("-f")
        prompt_file = Path(cmd[f_idx + 1])
        captured["prompt_file_dir"] = prompt_file.parent
        captured["prompt_text"] = prompt_file.read_text(encoding="utf-8")
        return _FakeCompleted()

    monkeypatch.setattr("openredundancy.gguf.has_cuda_gpu", lambda: True)
    monkeypatch.setattr("openredundancy.gguf.subprocess.run", _fake_subprocess_run)

    # Auto-dispatches through run_model_offline to llama.cpp GGUF backend!
    res = run_model_offline(
        cfg,
        reg,
        "qwen4-gguf",
        "How do I purify water?",
        contexts=[{"title": "Water", "source": "wikipedia-simple", "snippet": "Boil 1 minute."}],
        gguf_file="Q8_0",
        max_new_tokens=128,
        temperature=0.3,
        gpu_layers="24",
        ctx_size=8192,
    )

    assert res["offline"] is True
    assert res["backend"] == "llama.cpp"
    assert res["quant"] == "Q8_0"
    assert res["output"] == "Boil water for at least 1 minute."
    assert captured["offline_env"] == {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
    assert captured["prompt_file_dir"] == cfg.tmp_dir
    assert "Boil 1 minute." in captured["prompt_text"]
    assert "-ngl" in captured["cmd"] and "24" in captured["cmd"]
    assert "--single-turn" in captured["cmd"]
    # Temp prompt file must be cleaned up.
    assert not list(cfg.tmp_dir.glob("ored-prompt-*.txt"))

    # Remote image URLs must be rejected offline.
    with pytest.raises(GgufError, match="Remote image URLs"):
        run_gguf_offline(
            cfg, rec, "Describe", image="https://example.org/pic.png", binary_override=fake_bin
        )

    # Missing binary produces actionable GgufRuntimeNotFoundError.
    fake_bin.unlink()
    monkeypatch.delenv("OPENREDUNDANCY_LLAMA_CPP_BIN", raising=False)
    monkeypatch.setattr("openredundancy.gguf.shutil.which", lambda _: None)
    with pytest.raises(GgufRuntimeNotFoundError, match="install-llama-cpp"):
        run_gguf_offline(cfg, rec, "hello")


def test_select_release_assets_and_install_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    releases = [
        {"tag_name": "v1.2.0", "assets": []},
        {
            "tag_name": "b13435",
            "assets": [
                {
                    "name": "llama-b13435-bin-win-cuda-12.4-x64.zip",
                    "browser_download_url": "https://example.org/llama-cuda.zip",
                },
                {
                    "name": "cudart-llama-bin-win-cuda-12.4-x64.zip",
                    "browser_download_url": "https://example.org/cudart.zip",
                },
                {
                    "name": "llama-b13435-bin-win-vulkan-x64.zip",
                    "browser_download_url": "https://example.org/llama-vulkan.zip",
                },
                {
                    "name": "llama-b13435-bin-win-cpu-x64.zip",
                    "browser_download_url": "https://example.org/llama-cpu.zip",
                },
            ],
        },
    ]

    tag, cuda_assets = _select_release_assets(releases, "cuda")
    assert tag == "b13435"
    assert [a["name"] for a in cuda_assets] == [
        "llama-b13435-bin-win-cuda-12.4-x64.zip",
        "cudart-llama-bin-win-cuda-12.4-x64.zip",
    ]
    _, vulkan_assets = _select_release_assets(releases, "vulkan")
    assert [a["name"] for a in vulkan_assets] == ["llama-b13435-bin-win-vulkan-x64.zip"]

    # Zip Slip traversal guard.
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escape.txt", "bad")
    with pytest.raises(GgufError, match="Unsafe zip entry"):
        _safe_extract_zip(evil_zip, tmp_path / "dest")

    # End-to-end mocked install_llama_cpp_runtime.
    cfg = StorageConfig(data_dir=tmp_path / "data", allow_non_f_drive=True)

    class _FakeResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> list[dict[str, Any]]:
            return releases

    monkeypatch.setattr("openredundancy.gguf.requests.get", lambda *a, **kw: _FakeResp())

    def _fake_download_file(url: str, dest: Path, **kw: Any) -> tuple[Path, str]:
        with zipfile.ZipFile(dest, "w") as zf:
            zf.writestr("llama-cli.exe", b"bin")
            zf.writestr("ggml.dll", b"dll")
        return (dest, "deadbeef")

    monkeypatch.setattr("openredundancy.knowledge.download_file", _fake_download_file)
    monkeypatch.setattr("openredundancy.gguf.get_llama_cpp_version", lambda p: "version: b13435")

    meta = install_llama_cpp_runtime(cfg, backend="vulkan")
    assert meta["tag"] == "b13435"
    assert meta["backend"] == "vulkan"
    assert Path(meta["binary"]).name == "llama-cli.exe"
    assert (cfg.llama_cpp_dir / "vulkan" / "runtime.json").is_file()

    # Verify non-CUDA host automatically skips cuda/ and selects vulkan/ -> cpu/.
    cuda_bin = cfg.llama_cpp_dir / "cuda" / "llama-cli.exe"
    cuda_bin.parent.mkdir(parents=True, exist_ok=True)
    cuda_bin.write_bytes(b"cuda-exe")
    cpu_bin = cfg.llama_cpp_dir / "cpu" / "llama-cli.exe"
    cpu_bin.parent.mkdir(parents=True, exist_ok=True)
    cpu_bin.write_bytes(b"cpu-exe")
    monkeypatch.delenv("OPENREDUNDANCY_LLAMA_CPP_BIN", raising=False)

    monkeypatch.setattr("openredundancy.gguf.has_cuda_gpu", lambda: True)
    assert find_llama_cpp_binary(cfg) == cuda_bin

    monkeypatch.setattr("openredundancy.gguf.has_cuda_gpu", lambda: False)
    assert find_llama_cpp_binary(cfg) == cfg.llama_cpp_dir / "vulkan" / "llama-cli.exe"
    assert find_llama_cpp_binary(cfg, prefer_cpu=True) == cpu_bin
