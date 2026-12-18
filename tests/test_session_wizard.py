"""Unit tests for persistent ModelSession (GGUF server + transformers) and OfflineWizard."""

from __future__ import annotations

import json
import os
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from openredundancy.config import StorageConfig
from openredundancy.knowledge import ingest_local_path
from openredundancy.registry import ModelRecord, Registry
from openredundancy.session import (
    ChatResult,
    GgufServerSession,
    ModelSession,
    TransformersSession,
    create_model_session,
)
from openredundancy.wizard import OfflineWizard


def test_chat_result_format_stats() -> None:
    res = ChatResult(
        text="Hello",
        completion_tokens=42,
        prompt_tokens=15,
        elapsed_seconds=2.5,
        tokens_per_second=16.8,
        prompt_tokens_per_second=95.4,
    )
    formatted = res.format_stats()
    assert "42 tokens" in formatted
    assert "16.8 tok/s" in formatted
    assert "2.5s" in formatted
    assert "prompt 95.4 tok/s" in formatted

    truncated = ChatResult(text="...", completion_tokens=4096, finish_reason="length")
    assert "STOPPED: context/token limit reached" in truncated.format_stats()


def test_gguf_server_session_loads_once_streams_and_unloads_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data", allow_non_f_drive=True)
    cfg.ensure_directories()
    model_dir = cfg.model_path("demo-gguf")
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "demo-Q4_K_M.gguf").write_bytes(b"gguf" * 100)

    rec = ModelRecord(
        id="demo-gguf",
        repo_id="demo/gguf",
        task="text-generation",
        local_path=str(model_dir),
    )

    fake_server = cfg.llama_cpp_dir / "llama-server.exe"
    fake_server.parent.mkdir(parents=True, exist_ok=True)
    fake_server.write_bytes(b"exe")

    lifecycle = {"started": 0, "terminated": 0, "health_calls": 0}
    captured_cmd: list[str] = []

    class _FakePopen:
        pid = 42424

        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            lifecycle["started"] += 1
            captured_cmd.extend(cmd)
            self._alive = True

        def poll(self) -> int | None:
            return None if self._alive else 0

        def terminate(self) -> None:
            lifecycle["terminated"] += 1
            self._alive = False

        def wait(self, timeout: float | None = None) -> int:
            self._alive = False
            return 0

        def kill(self) -> None:
            self._alive = False

    class _FakeHealthResp:
        def __init__(self, code: int) -> None:
            self.status_code = code

    def _fake_get(url: str, **kwargs: Any) -> _FakeHealthResp:
        assert url.startswith("http://127.0.0.1:")
        lifecycle["health_calls"] += 1
        return _FakeHealthResp(503 if lifecycle["health_calls"] == 1 else 200)

    class _FakeStreamResp:
        status_code = 200

        def __enter__(self) -> _FakeStreamResp:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def raise_for_status(self) -> None:
            return None

        def iter_lines(self, decode_unicode: bool = True):
            events = [
                {"choices": [{"delta": {"reasoning_content": "plan"}}]},
                {"choices": [{"delta": {"content": "Boil "}}]},
                {"choices": [{"delta": {"content": "water."}}]},
                {
                    "choices": [{"delta": {}}],
                    "timings": {
                        "predicted_n": 12,
                        "predicted_per_second": 24.5,
                        "prompt_n": 20,
                        "prompt_per_second": 120.0,
                    },
                },
            ]
            for ev in events:
                yield f"data: {json.dumps(ev)}"
            yield "data: [DONE]"

    monkeypatch.setattr("openredundancy.session.subprocess.Popen", _FakePopen)
    monkeypatch.setattr(
        "openredundancy.session._attach_windows_kill_on_close_job", lambda pid: None
    )
    monkeypatch.setattr("openredundancy.session.requests.get", _fake_get)
    monkeypatch.setattr("openredundancy.session.requests.post", lambda *a, **kw: _FakeStreamResp())

    sess = GgufServerSession(
        cfg, rec, binary_override=fake_server, gpu_layers="auto", cpu_moe=True
    )
    with sess:
        assert sess.is_loaded is True
        assert os.environ.get("HF_HUB_OFFLINE") == "1"
        assert "--host" in captured_cmd and "127.0.0.1" in captured_cmd
        assert "--no-webui" in captured_cmd
        assert "-fa" in captured_cmd and "on" in captured_cmd
        assert "-ctk" in captured_cmd and "q8_0" in captured_cmd
        assert "--cpu-moe" in captured_cmd
        assert "--cache-reuse" in captured_cmd
        assert lifecycle["started"] == 1

        # Second load() is a no-op while already loaded.
        sess.load()
        assert lifecycle["started"] == 1

        tokens: list[str] = []
        thinking: list[str] = []
        res = sess.chat(
            [{"role": "user", "content": "How to purify water?"}],
            on_token=tokens.append,
            on_thinking=thinking.append,
        )
        assert res.text == "Boil water."
        assert tokens == ["Boil ", "water."]
        assert thinking == ["plan"]
        assert res.completion_tokens == 12
        assert res.tokens_per_second == pytest.approx(24.5)
        assert res.prompt_tokens_per_second == pytest.approx(120.0)

    # Exiting context manager automatically unloaded and killed the server.
    assert sess.is_loaded is False
    assert lifecycle["terminated"] == 1
    assert not list(cfg.tmp_dir.glob("ored-llama-server-*.log"))


def test_transformers_session_reuses_loaded_pipeline_and_unloads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data", allow_non_f_drive=True)
    cfg.ensure_directories()
    reg = Registry(cfg.registry_path)

    model_dir = cfg.model_path("demo--tf")
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "config.json").write_text(
        json.dumps({"architectures": ["Qwen2ForCausalLM"], "model_type": "qwen2"}),
        encoding="utf-8",
    )
    reg.upsert_model(
        ModelRecord(
            id="demo--tf",
            repo_id="demo/tf",
            task="text-generation",
            local_path=str(model_dir),
        )
    )

    loads = {"pipeline_calls": 0}

    class _FakeTok:
        chat_template = None

        def encode(self, text: str, add_special_tokens: bool = False) -> list[int]:
            return list(range(len(text.split())))

    def _fake_pipeline(**kwargs: Any):
        loads["pipeline_calls"] += 1
        assert kwargs["model_kwargs"] == {"local_files_only": True}
        return lambda text, **kw: [{"generated_text": f"reply #{loads['pipeline_calls']}"}]

    fake_tf = types.ModuleType("transformers")
    fake_tf.AutoTokenizer = types.SimpleNamespace(  # type: ignore[attr-defined]
        from_pretrained=lambda path, local_files_only=False: _FakeTok()
    )
    fake_tf.pipeline = _fake_pipeline  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)

    sess = create_model_session(cfg, reg, "demo--tf", device="cpu")
    assert isinstance(sess, TransformersSession)
    sess.load()
    assert loads["pipeline_calls"] == 1

    streamed: list[str] = []
    r1 = sess.chat([{"role": "user", "content": "hi"}], on_token=streamed.append)
    r2 = sess.chat([{"role": "user", "content": "again"}])
    assert loads["pipeline_calls"] == 1  # Never reloaded between turns!
    assert r1.text == "reply #1"
    assert r2.text == "reply #1"
    assert streamed == ["reply #1"]
    assert r1.completion_tokens == 2
    assert r1.tokens_per_second > 0

    sess.unload()
    assert sess.is_loaded is False


class _FakeSession(ModelSession):
    backend = "llama.cpp"

    def __init__(self, config: StorageConfig, record: ModelRecord) -> None:
        super().__init__(config, record)
        self.load_count = 0
        self.unload_count = 0
        self.received_messages: list[list[dict[str, str]]] = []

    @property
    def display_label(self) -> str:
        return f"{self.record.id} (Q4_K)"

    @property
    def info(self) -> dict[str, Any]:
        return {
            "model_id": self.record.id,
            "repo_id": self.record.repo_id,
            "backend": self.backend,
            "loaded": self.is_loaded,
            "gguf_file": "demo-Q4_K.gguf",
            "quant": "Q4_K",
            "gpu_layers": "auto",
            "ctx_size": 4096,
            "endpoint": "127.0.0.1:9999",
        }

    def load(self, *, on_status: Any = None) -> None:
        self.load_count += 1
        self._loaded = True

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        max_new_tokens: int | None = None,
        temperature: float = 0.2,
        on_token: Any = None,
        on_thinking: Any = None,
        show_thinking: bool = True,
        enable_thinking: bool = True,
    ) -> ChatResult:
        del max_new_tokens, temperature, on_thinking, show_thinking, enable_thinking
        self.received_messages.append(messages)
        reply = "Boil water for 1 minute."
        if on_token:
            on_token(reply)
        return ChatResult(
            text=reply,
            completion_tokens=6,
            elapsed_seconds=0.5,
            tokens_per_second=12.0,
        )

    def unload(self) -> None:
        if self._loaded:
            self.unload_count += 1
            self._loaded = False


def test_offline_wizard_load_chat_rag_unload_and_exit_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data", allow_non_f_drive=True)
    cfg.ensure_directories()
    reg = Registry(cfg.registry_path)

    # Create a model & an offline KB.
    model_dir = cfg.model_path("demo-llm")
    model_dir.mkdir(parents=True, exist_ok=True)
    rec = ModelRecord(
        id="demo-llm", repo_id="demo/llm", task="text-generation", local_path=str(model_dir)
    )
    reg.upsert_model(rec)

    kb_dir = tmp_path / "notes"
    kb_dir.mkdir()
    (kb_dir / "water.md").write_text("# Water Safety\n\nBoil water for 1 minute.", encoding="utf-8")
    ingest_local_path(cfg, reg, "guide", kb_dir, title="Field Guide")

    created_sessions: list[_FakeSession] = []

    def _fake_factory(config: StorageConfig, registry: Registry, identifier: str, **kw: Any):
        sess = _FakeSession(config, rec)
        created_sessions.append(sess)
        return sess

    monkeypatch.setattr("openredundancy.wizard.create_model_session", _fake_factory)

    out_console = Console(record=True, width=100)
    scripted_inputs = iter(
        [
            "How do I make water safe?",
            "/status",
            "/set temp 0.5",
            "/clear",
            "/unload",
            "/search boil water",
            "/load demo-llm",
            "/exit",
        ]
    )
    monkeypatch.setattr(out_console, "input", lambda prompt="": next(scripted_inputs))

    wizard = OfflineWizard(cfg, reg, console=out_console)
    assert wizard.show_thinking is True
    assert wizard.max_new_tokens is None
    wizard.run(initial_model="demo-llm", initial_kb="guide", skip_startup_prompt=True)

    assert len(created_sessions) == 2
    # First session unloaded explicitly via /unload, second unloaded automatically on /exit!
    assert created_sessions[0].load_count == 1
    assert created_sessions[0].unload_count == 1
    assert created_sessions[1].load_count == 1
    assert created_sessions[1].unload_count == 1
    assert wizard.session is None

    # RAG context was injected into the user message!
    sent = created_sessions[0].received_messages[0]
    assert any("Water Safety" in m["content"] for m in sent)

    rendered = out_console.export_text()
    assert "12.0 tok/s" in rendered
    assert "Unloaded" in rendered


def test_offline_wizard_unloads_automatically_on_keyboard_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data", allow_non_f_drive=True)
    cfg.ensure_directories()
    reg = Registry(cfg.registry_path)

    model_dir = cfg.model_path("demo-llm")
    model_dir.mkdir(parents=True, exist_ok=True)
    rec = ModelRecord(
        id="demo-llm", repo_id="demo/llm", task="text-generation", local_path=str(model_dir)
    )
    reg.upsert_model(rec)

    sess = _FakeSession(cfg, rec)
    monkeypatch.setattr(
        "openredundancy.wizard.create_model_session", lambda *a, **kw: sess
    )

    out_console = Console(record=True, width=100)

    def _raise_ctrl_c(prompt: str = "") -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(out_console, "input", _raise_ctrl_c)

    wizard = OfflineWizard(cfg, reg, console=out_console)
    wizard.run(initial_model="demo-llm", skip_startup_prompt=True)

    assert sess.load_count == 1
    assert sess.unload_count == 1
    assert wizard.session is None
