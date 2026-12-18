"""Persistent offline model sessions (load once, chat/stream continuously, guaranteed unload)."""

from __future__ import annotations

import atexit
import gc
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from openredundancy.config import StorageConfig, apply_environment, ensure_f_drive
from openredundancy.gguf import (
    GgufError,
    GgufRuntimeNotFoundError,
    _resolve_gpu_layers,
    discover_gguf_models,
    find_llama_server_binary,
    is_gguf_model_dir,
    select_gguf_file,
    should_auto_cpu_moe,
)
from openredundancy.models import ModelNotFoundError, ModelOfflineError, detect_task_from_config
from openredundancy.registry import ModelRecord, Registry

TokenCallback = Callable[[str], None]
ThinkingCallback = Callable[[str], None]
StatusCallback = Callable[[str], None]

_NO_PROXIES: dict[str, str | None] = {"http": None, "https": None}


@dataclass(frozen=True)
class ChatResult:
    """Assistant reply text along with observed generation timing and throughput (tok/s)."""

    text: str
    completion_tokens: int = 0
    prompt_tokens: int = 0
    elapsed_seconds: float = 0.0
    tokens_per_second: float = 0.0
    prompt_tokens_per_second: float | None = None
    reasoning_text: str = ""
    finish_reason: str | None = None

    def format_stats(self) -> str:
        parts: list[str] = []
        if self.completion_tokens > 0:
            parts.append(f"{self.completion_tokens} tokens")
        if self.tokens_per_second > 0:
            parts.append(f"{self.tokens_per_second:.1f} tok/s")
        if self.elapsed_seconds > 0:
            parts.append(f"{self.elapsed_seconds:.1f}s")
        if self.prompt_tokens_per_second and self.prompt_tokens_per_second > 0:
            parts.append(f"prompt {self.prompt_tokens_per_second:.1f} tok/s")
        if self.finish_reason == "length":
            parts.append("STOPPED: context/token limit reached")
        return " | ".join(parts) if parts else "done"


class SessionError(RuntimeError):
    """Raised when loading, querying, or unloading a persistent model session fails."""


def _pick_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _attach_windows_kill_on_close_job(pid: int) -> int | None:
    """Attach child `pid` to a Windows Job Object so OS kills it automatically on parent exit."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.OpenProcess.restype = wintypes.HANDLE

        job_handle = kernel32.CreateJobObjectW(None, None)
        if not job_handle:
            return None

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class _BASIC_LIMIT_INFO(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _EXTENDED_LIMIT_INFO(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BASIC_LIMIT_INFO),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        job_object_extended_limit_info = 9
        limit_kill_on_job_close = 0x00002000

        info = _EXTENDED_LIMIT_INFO()
        info.BasicLimitInformation.LimitFlags = limit_kill_on_job_close
        ok_set = kernel32.SetInformationJobObject(
            job_handle,
            job_object_extended_limit_info,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok_set:
            kernel32.CloseHandle(job_handle)
            return None

        process_all_access = 0x001F0FFF
        proc_handle = kernel32.OpenProcess(process_all_access, False, int(pid))
        if not proc_handle:
            kernel32.CloseHandle(job_handle)
            return None
        try:
            ok_assign = kernel32.AssignProcessToJobObject(job_handle, proc_handle)
        finally:
            kernel32.CloseHandle(proc_handle)

        if not ok_assign:
            kernel32.CloseHandle(job_handle)
            return None
        return int(job_handle)
    except Exception:
        return None


def _close_windows_handle(handle: int | None) -> None:
    if handle is None or sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))  # type: ignore[attr-defined]
    except Exception:
        pass


def _terminate_process_tree(proc: subprocess.Popen[Any], timeout: float = 5.0) -> None:
    """Terminate a child process and its full process tree cleanly without leaving orphans."""
    if proc.poll() is not None:
        return

    try:
        proc.terminate()
    except OSError:
        pass

    try:
        proc.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        pass

    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
                check=False,
            )
        except OSError:
            pass
    try:
        proc.kill()
        proc.wait(timeout=3.0)
    except Exception:
        pass


class ModelSession(ABC):
    """Unified interface for a model kept loaded in memory across multiple offline turns."""

    backend: str = "unknown"

    def __init__(self, config: StorageConfig, record: ModelRecord) -> None:
        self.config = config
        self.record = record
        self._lock = threading.Lock()
        self._loaded = False
        self._atexit_registered = False

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    @abstractmethod
    def display_label(self) -> str:
        """Short label shown in the interactive prompt."""

    @property
    @abstractmethod
    def info(self) -> dict[str, Any]:
        """Current runtime metadata for status displays."""

    @abstractmethod
    def load(self, *, on_status: StatusCallback | None = None) -> None:
        """Load the model weights into memory/VRAM once."""

    @abstractmethod
    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        max_new_tokens: int | None = None,
        temperature: float = 0.2,
        on_token: TokenCallback | None = None,
        on_thinking: ThinkingCallback | None = None,
        show_thinking: bool = True,
        enable_thinking: bool = True,
    ) -> ChatResult:
        """Generate a reply from the already-loaded model, streaming tokens and returning TPS."""

    @abstractmethod
    def unload(self) -> None:
        """Release VRAM/RAM and stop any child process cleanly (idempotent)."""

    def _register_atexit(self) -> None:
        if not self._atexit_registered:
            atexit.register(self.unload)
            self._atexit_registered = True

    def __enter__(self) -> ModelSession:
        self.load()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.unload()


class GgufServerSession(ModelSession):
    """Persistent offline GGUF session backed by loopback-only `llama-server`."""

    backend = "llama.cpp"

    def __init__(
        self,
        config: StorageConfig,
        record: ModelRecord,
        *,
        gguf_file: str | None = None,
        gpu_layers: str = "auto",
        ctx_size: int = 16384,
        cpu_moe: bool | None = None,
        flash_attn: bool = True,
        kv_quant: str | None = "q8_0",
        cache_reuse: int = 256,
        binary_override: Path | None = None,
        startup_timeout: float = 600.0,
    ) -> None:
        super().__init__(config, record)
        self.gguf_selector = gguf_file
        self.gpu_layers = _resolve_gpu_layers(gpu_layers)
        self.ctx_size = int(ctx_size)
        self.cpu_moe_override: bool | None = cpu_moe
        self.cpu_moe: bool = bool(cpu_moe) if cpu_moe is not None else False
        self.flash_attn = bool(flash_attn)
        self.kv_quant = kv_quant
        self.cache_reuse = int(cache_reuse)
        self.binary_override = binary_override
        self.startup_timeout = float(startup_timeout)

        self._proc: subprocess.Popen[Any] | None = None
        self._job_handle: int | None = None
        self._log_path: Path | None = None
        self._log_fh: Any = None
        self._port: int | None = None
        self._selected_name: str = ""
        self._quant_hint: str = "GGUF"
        self._available_ggufs: list[str] = []
        self._binary_path: Path | None = None

    @property
    def base_url(self) -> str:
        if self._port is None:
            raise SessionError("GGUF server is not running.")
        return f"http://127.0.0.1:{self._port}"

    @property
    def display_label(self) -> str:
        return f"{self.record.id} ({self._quant_hint})"

    @property
    def info(self) -> dict[str, Any]:
        return {
            "model_id": self.record.id,
            "repo_id": self.record.repo_id,
            "backend": self.backend,
            "loaded": self.is_loaded,
            "gguf_file": self._selected_name,
            "quant": self._quant_hint,
            "gpu_layers": self.gpu_layers,
            "ctx_size": self.ctx_size,
            "cpu_moe": self.cpu_moe,
            "flash_attn": self.flash_attn,
            "kv_quant": self.kv_quant,
            "pid": self._proc.pid if self._proc and self._proc.poll() is None else None,
            "endpoint": f"127.0.0.1:{self._port}" if self._port else None,
            "binary": str(self._binary_path) if self._binary_path else None,
            "available_ggufs": list(self._available_ggufs),
        }

    def _read_log_tail(self, max_lines: int = 20) -> str:
        if self._log_path is None or not self._log_path.exists():
            return ""
        try:
            lines = self._log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(lines[-max_lines:])
        except OSError:
            return ""

    def load(self, *, on_status: StatusCallback | None = None) -> None:
        with self._lock:
            if self._loaded and self._proc is not None and self._proc.poll() is None:
                return

            apply_environment(self.config, offline=True)
            self.config.ensure_directories()

            model_dir = ensure_f_drive(
                Path(self.record.local_path),
                allow_non_f_drive=self.config.allow_non_f_drive,
            )
            if not model_dir.is_dir():
                raise GgufError(f"Local GGUF model directory does not exist: {model_dir}")

            entries = discover_gguf_models(model_dir)
            selected = select_gguf_file(model_dir, self.gguf_selector)
            gguf_path = ensure_f_drive(
                selected.entry_path, allow_non_f_drive=self.config.allow_non_f_drive
            )

            prefer_cpu = self.gpu_layers == "0"
            binary = self.binary_override or find_llama_server_binary(
                self.config, prefer_cpu=prefer_cpu
            )
            if binary is None or not binary.is_file():
                raise GgufRuntimeNotFoundError(
                    "No local llama-server executable found for persistent GGUF sessions. "
                    "Install prebuilt binaries onto F: with:\n"
                    "  openredundancy runtime install-llama-cpp --backend all\n"
                    "(or --backend cuda / vulkan / cpu), or build llama-server in ..\\llama.cpp."
                )

            self._selected_name = selected.name
            self._quant_hint = selected.quant_hint
            self._available_ggufs = [e.name for e in entries]
            self.cpu_moe = (
                self.cpu_moe_override
                if self.cpu_moe_override is not None
                else should_auto_cpu_moe(self.record, selected)
            )

            attempts: list[tuple[Path, str]] = [(binary, self.gpu_layers)]
            if self.binary_override is None and self.gpu_layers != "0":
                cpu_fallback = find_llama_server_binary(self.config, backend="cpu")
                if cpu_fallback is not None and cpu_fallback != binary:
                    attempts.append((cpu_fallback, "0"))

            last_error: BaseException | None = None
            for attempt_idx, (attempt_bin, attempt_ngl) in enumerate(attempts):
                self._binary_path = attempt_bin
                self.gpu_layers = attempt_ngl
                self._port = _pick_free_loopback_port()

                cmd: list[str] = [
                    str(attempt_bin),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(self._port),
                    "-m",
                    str(gguf_path),
                    "-c",
                    str(self.ctx_size),
                    "-ngl",
                    attempt_ngl,
                    "--no-webui",
                ]
                if self.flash_attn:
                    cmd.extend(["-fa", "on"])
                    if self.kv_quant:
                        cmd.extend(["-ctk", self.kv_quant, "-ctv", self.kv_quant])
                if self.cpu_moe and attempt_ngl != "0":
                    cmd.append("--cpu-moe")
                if self.cache_reuse > 0:
                    cmd.extend(["--cache-reuse", str(self.cache_reuse)])
                if selected.mmproj_path is not None:
                    cmd.extend(["--mmproj", str(selected.mmproj_path)])

                fd, log_name = tempfile.mkstemp(
                    prefix="ored-llama-server-",
                    suffix=".log",
                    dir=str(self.config.tmp_dir),
                )
                self._log_path = Path(log_name)
                self._log_fh = os.fdopen(fd, "w", encoding="utf-8", errors="replace")

                popen_kwargs: dict[str, Any] = {
                    "stdin": subprocess.DEVNULL,
                    "stdout": self._log_fh,
                    "stderr": subprocess.STDOUT,
                }
                if sys.platform == "win32":
                    popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

                if on_status:
                    mode_note = " (CPU fallback)" if attempt_idx > 0 else ""
                    on_status(
                        f"Starting llama-server ({selected.quant_hint}){mode_note} "
                        f"on 127.0.0.1:{self._port}..."
                    )

                try:
                    self._proc = subprocess.Popen(cmd, **popen_kwargs)
                    self._job_handle = _attach_windows_kill_on_close_job(self._proc.pid)
                    self._register_atexit()
                    self._wait_until_healthy(on_status=on_status)
                    self._loaded = True
                    return
                except SessionError as exc:
                    self._unload_unlocked()
                    last_error = exc
                    continue
                except BaseException:
                    self._unload_unlocked()
                    raise

            if last_error is not None:
                raise last_error

    def _wait_until_healthy(self, *, on_status: StatusCallback | None = None) -> None:
        assert self._proc is not None
        health_url = f"{self.base_url}/health"
        deadline = time.monotonic() + self.startup_timeout
        started_at = time.monotonic()
        last_report = 0.0

        while time.monotonic() < deadline:
            exit_code = self._proc.poll()
            if exit_code is not None:
                tail = self._read_log_tail()
                raise SessionError(
                    f"llama-server exited prematurely (code {exit_code}) while loading "
                    f"{self._selected_name}.\n{tail}".strip()
                )
            try:
                resp = requests.get(health_url, timeout=2.0, proxies=_NO_PROXIES)
                if resp.status_code == 200:
                    return
            except requests.RequestException:
                pass

            elapsed = time.monotonic() - started_at
            if on_status and elapsed - last_report >= 5.0:
                on_status(f"Loading {self._quant_hint} into VRAM/RAM ({int(elapsed)}s)...")
                last_report = elapsed
            time.sleep(0.35)

        tail = self._read_log_tail()
        raise SessionError(
            f"Timed out after {int(self.startup_timeout)}s waiting for llama-server to load "
            f"{self._selected_name}.\n{tail}".strip()
        )

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        max_new_tokens: int | None = None,
        temperature: float = 0.6,
        top_p: float = 0.95,
        presence_penalty: float = 0.5,
        on_token: TokenCallback | None = None,
        on_thinking: ThinkingCallback | None = None,
        show_thinking: bool = True,
        enable_thinking: bool = True,
    ) -> ChatResult:
        if not self._loaded or self._proc is None or self._proc.poll() is not None:
            raise SessionError("Model is not loaded. Run load() first.")

        url = f"{self.base_url}/v1/chat/completions"
        streaming = on_token is not None or on_thinking is not None
        payload: dict[str, Any] = {
            "messages": messages,
            "temperature": float(temperature),
            "top_p": float(top_p),
            "presence_penalty": float(presence_penalty),
            "stream": streaming,
        }
        if max_new_tokens is not None and int(max_new_tokens) > 0:
            payload["max_tokens"] = int(max_new_tokens)
        if not enable_thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
            payload["reasoning_budget"] = 0
        if streaming:
            payload["stream_options"] = {"include_usage": True}

        t_start = time.monotonic()
        try:
            if not streaming:
                resp = requests.post(url, json=payload, timeout=600, proxies=_NO_PROXIES)
                resp.raise_for_status()
                elapsed = max(time.monotonic() - t_start, 1e-6)
                data = resp.json()
                choice = (data.get("choices") or [{}])[0]
                msg = choice.get("message") or {}
                finish_reason = choice.get("finish_reason")
                content = str(msg.get("content") or "").strip()
                reasoning = str(msg.get("reasoning_content") or "").strip()
                usage = data.get("usage") or {}
                timings = data.get("timings") or {}
                comp_toks = int(
                    timings.get("predicted_n") or usage.get("completion_tokens") or 0
                )
                prompt_toks = int(timings.get("prompt_n") or usage.get("prompt_tokens") or 0)
                tps = float(timings.get("predicted_per_second") or 0.0)
                if tps <= 0 and comp_toks > 0:
                    tps = comp_toks / elapsed
                prompt_tps = (
                    float(timings["prompt_per_second"])
                    if timings.get("prompt_per_second")
                    else None
                )
                final_text = (
                    f"[Thinking]\n{reasoning}\n[/Thinking]\n\n{content}".strip()
                    if (show_thinking and reasoning)
                    else content
                )
                return ChatResult(
                    text=final_text,
                    completion_tokens=comp_toks,
                    prompt_tokens=prompt_toks,
                    elapsed_seconds=elapsed,
                    tokens_per_second=tps,
                    prompt_tokens_per_second=prompt_tps,
                    reasoning_text=reasoning,
                    finish_reason=str(finish_reason) if finish_reason else None,
                )

            content_chunks: list[str] = []
            reasoning_chunks: list[str] = []
            chunk_count = 0
            timings: dict[str, Any] = {}
            usage: dict[str, Any] = {}
            finish_reason_seen: str | None = None
            first_token_at: float | None = None

            with requests.post(
                url, json=payload, stream=True, timeout=600, proxies=_NO_PROXIES
            ) as resp:
                resp.raise_for_status()
                for raw_line in resp.iter_lines(decode_unicode=True):
                    if not raw_line:
                        continue
                    line = raw_line.strip()
                    if not line.startswith("data:"):
                        continue
                    body = line[5:].strip()
                    if body == "[DONE]":
                        break
                    try:
                        event = json.loads(body)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(event.get("timings"), dict):
                        timings = event["timings"]
                    if isinstance(event.get("usage"), dict):
                        usage = event["usage"]
                    choices = event.get("choices") or []
                    if not choices:
                        continue
                    if choices[0].get("finish_reason"):
                        finish_reason_seen = str(choices[0]["finish_reason"])
                    delta = choices[0].get("delta") or {}

                    reasoning_piece = delta.get("reasoning_content")
                    if reasoning_piece:
                        if first_token_at is None:
                            first_token_at = time.monotonic()
                        piece_r = str(reasoning_piece)
                        reasoning_chunks.append(piece_r)
                        chunk_count += 1
                        if on_thinking is not None:
                            on_thinking(piece_r)
                        elif show_thinking and on_token is not None:
                            on_token(piece_r)

                    content_piece = delta.get("content")
                    if content_piece:
                        if first_token_at is None:
                            first_token_at = time.monotonic()
                        piece_str = str(content_piece)
                        content_chunks.append(piece_str)
                        chunk_count += 1
                        if on_token is not None:
                            on_token(piece_str)

            elapsed = max(time.monotonic() - t_start, 1e-6)
            gen_elapsed = (
                max(time.monotonic() - first_token_at, 1e-6)
                if first_token_at is not None
                else elapsed
            )
            comp_toks = int(
                timings.get("predicted_n") or usage.get("completion_tokens") or chunk_count
            )
            prompt_toks = int(timings.get("prompt_n") or usage.get("prompt_tokens") or 0)
            tps = float(timings.get("predicted_per_second") or 0.0)
            if tps <= 0 and comp_toks > 0:
                tps = comp_toks / gen_elapsed
            prompt_tps = (
                float(timings["prompt_per_second"])
                if timings.get("prompt_per_second")
                else None
            )
            return ChatResult(
                text="".join(content_chunks).strip(),
                completion_tokens=comp_toks,
                prompt_tokens=prompt_toks,
                elapsed_seconds=elapsed,
                tokens_per_second=tps,
                prompt_tokens_per_second=prompt_tps,
                reasoning_text="".join(reasoning_chunks).strip(),
                finish_reason=finish_reason_seen,
            )
        except requests.RequestException as exc:
            raise SessionError(f"Offline llama-server request failed: {exc}") from exc

    def _unload_unlocked(self) -> None:
        self._loaded = False
        proc = self._proc
        self._proc = None
        if proc is not None:
            _terminate_process_tree(proc)

        job_handle = self._job_handle
        self._job_handle = None
        _close_windows_handle(job_handle)

        log_fh = self._log_fh
        self._log_fh = None
        if log_fh is not None:
            try:
                log_fh.close()
            except OSError:
                pass

        log_path = self._log_path
        self._log_path = None
        if log_path is not None and log_path.exists():
            try:
                log_path.unlink()
            except OSError:
                pass
        self._port = None

    def unload(self) -> None:
        with self._lock:
            self._unload_unlocked()


class TransformersSession(ModelSession):
    """Persistent in-process offline Hugging Face `transformers` session."""

    backend = "transformers"

    def __init__(
        self,
        config: StorageConfig,
        record: ModelRecord,
        *,
        device: str = "auto",
        task_override: str | None = None,
    ) -> None:
        super().__init__(config, record)
        self.device = device
        self.task_override = task_override
        self._pipe: Any = None
        self._tokenizer: Any = None
        self._task: str = record.task

    @property
    def display_label(self) -> str:
        return f"{self.record.id} ({self._task})"

    @property
    def info(self) -> dict[str, Any]:
        return {
            "model_id": self.record.id,
            "repo_id": self.record.repo_id,
            "backend": self.backend,
            "loaded": self.is_loaded,
            "task": self._task,
            "device": self.device,
        }

    def load(self, *, on_status: StatusCallback | None = None) -> None:
        with self._lock:
            if self._loaded and self._pipe is not None:
                return

            apply_environment(self.config, offline=True)
            model_dir = ensure_f_drive(
                Path(self.record.local_path),
                allow_non_f_drive=self.config.allow_non_f_drive,
            )
            if not model_dir.is_dir():
                raise ModelOfflineError(
                    f"Local model directory for {self.record.id!r} does not exist: {model_dir}"
                )

            task = self.task_override or self.record.task
            if task == "auto":
                task, _ = detect_task_from_config(model_dir)
            self._task = task

            if on_status:
                on_status(f"Loading {self.record.id} via transformers ({self.device})...")

            import transformers  # type: ignore[import-not-found]

            from openredundancy.models import _resolve_device

            resolved_device = _resolve_device(self.device)
            self._tokenizer = transformers.AutoTokenizer.from_pretrained(
                str(model_dir), local_files_only=True
            )
            self._pipe = transformers.pipeline(
                task=task,
                model=str(model_dir),
                tokenizer=self._tokenizer,
                device=resolved_device,
                model_kwargs={"local_files_only": True},
            )
            self._loaded = True
            self._register_atexit()

    def _render_messages(self, messages: list[dict[str, str]]) -> str:
        if getattr(self._tokenizer, "chat_template", None) and callable(
            getattr(self._tokenizer, "apply_chat_template", None)
        ):
            try:
                rendered = self._tokenizer.apply_chat_template(
                    messages, tokenize=False, add_generation_prompt=True
                )
                if isinstance(rendered, str) and rendered:
                    return rendered
            except Exception:
                pass
        parts: list[str] = []
        for msg in messages:
            role = str(msg.get("role", "user")).capitalize()
            content = str(msg.get("content", "")).strip()
            if content:
                parts.append(f"{role}: {content}")
        parts.append("Assistant:")
        return "\n\n".join(parts)

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        max_new_tokens: int | None = None,
        temperature: float = 0.2,
        on_token: TokenCallback | None = None,
        on_thinking: ThinkingCallback | None = None,
        show_thinking: bool = True,
        enable_thinking: bool = True,
    ) -> ChatResult:
        del on_thinking, show_thinking, enable_thinking
        if not self._loaded or self._pipe is None:
            raise SessionError("Model is not loaded. Run load() first.")

        rendered = self._render_messages(messages)
        # transformers truncates to max_length=20 if max_new_tokens is omitted, so use a generous
        # budget when the user selects uncapped (None/0) generation.
        has_cap = max_new_tokens is not None and int(max_new_tokens) > 0
        effective_max_tokens = int(max_new_tokens) if has_cap else 4096
        t_start = time.monotonic()

        # Live token streaming for real causal-LM transformers pipelines via TextIteratorStreamer.
        model_obj = getattr(self._pipe, "model", None)
        can_stream = (
            on_token is not None
            and self._task == "text-generation"
            and model_obj is not None
            and callable(getattr(model_obj, "generate", None))
            and self._tokenizer is not None
            and callable(self._tokenizer)
        )
        if can_stream:
            try:
                import transformers  # type: ignore[import-not-found]

                streamer = transformers.TextIteratorStreamer(
                    self._tokenizer, skip_prompt=True, skip_special_tokens=True
                )
                gen_kwargs: dict[str, Any] = {
                    "max_new_tokens": effective_max_tokens,
                    "return_full_text": False,
                    "streamer": streamer,
                }
                if temperature > 0:
                    gen_kwargs["do_sample"] = True
                    gen_kwargs["temperature"] = float(temperature)
                else:
                    gen_kwargs["do_sample"] = False

                errors: list[BaseException] = []

                def _worker() -> None:
                    try:
                        self._pipe(rendered, **gen_kwargs)
                    except BaseException as exc:  # pragma: no cover - defensive thread guard
                        errors.append(exc)

                thread = threading.Thread(target=_worker, daemon=True)
                thread.start()
                chunks: list[str] = []
                for piece in streamer:
                    if piece:
                        chunks.append(piece)
                        on_token(piece)
                thread.join()
                if errors:
                    raise errors[0]

                elapsed = max(time.monotonic() - t_start, 1e-6)
                reply = "".join(chunks).strip()
                tok_count = len(chunks)
                if callable(getattr(self._tokenizer, "encode", None)) and reply:
                    try:
                        tok_count = len(self._tokenizer.encode(reply, add_special_tokens=False))
                    except Exception:
                        pass
                return ChatResult(
                    text=reply,
                    completion_tokens=tok_count,
                    elapsed_seconds=elapsed,
                    tokens_per_second=(tok_count / elapsed) if tok_count > 0 else 0.0,
                )
            except Exception:
                # Fall back to non-streaming pipeline invocation (e.g. mocked/custom pipelines).
                pass

        if self._task == "text-generation":
            gen_kwargs = {
                "max_new_tokens": effective_max_tokens,
                "return_full_text": False,
            }
            if temperature > 0:
                gen_kwargs["do_sample"] = True
                gen_kwargs["temperature"] = float(temperature)
            else:
                gen_kwargs["do_sample"] = False
            raw = self._pipe(rendered, **gen_kwargs)
            first = raw[0] if isinstance(raw, list) and raw else raw
            reply = (
                str(first.get("generated_text", "")).strip()
                if isinstance(first, dict)
                else str(first).strip()
            )
        else:
            raw = self._pipe(rendered, max_new_tokens=effective_max_tokens)
            first = raw[0] if isinstance(raw, list) and raw else raw
            if isinstance(first, dict):
                reply = str(
                    first.get("generated_text")
                    or first.get("summary_text")
                    or first.get("translation_text")
                    or ""
                ).strip()
            else:
                reply = str(first).strip()

        elapsed = max(time.monotonic() - t_start, 1e-6)
        if on_token is not None and reply:
            on_token(reply)
        tok_count = max(1, len(reply.split())) if reply else 0
        if callable(getattr(self._tokenizer, "encode", None)) and reply:
            try:
                tok_count = len(self._tokenizer.encode(reply, add_special_tokens=False))
            except Exception:
                pass
        return ChatResult(
            text=reply,
            completion_tokens=tok_count,
            elapsed_seconds=elapsed,
            tokens_per_second=(tok_count / elapsed) if tok_count > 0 else 0.0,
        )

    def unload(self) -> None:
        with self._lock:
            self._loaded = False
            self._pipe = None
            self._tokenizer = None
            gc.collect()
            try:
                import torch  # type: ignore[import-not-found]

                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:
                pass


def create_model_session(
    config: StorageConfig,
    registry: Registry,
    identifier: str,
    *,
    gguf_file: str | None = None,
    gpu_layers: str = "auto",
    ctx_size: int = 16384,
    cpu_moe: bool | None = None,
    flash_attn: bool = True,
    kv_quant: str | None = "q8_0",
    device: str = "auto",
    task_override: str | None = None,
) -> ModelSession:
    """Create the appropriate persistent offline ModelSession (GGUF server or transformers)."""
    record = registry.get_model(identifier)
    if record is None:
        raise ModelNotFoundError(f"Model {identifier!r} is not installed in the local registry.")

    model_dir = ensure_f_drive(
        Path(record.local_path), allow_non_f_drive=config.allow_non_f_drive
    )
    if not model_dir.is_dir():
        raise ModelOfflineError(
            f"Local model directory for {record.id!r} does not exist: {model_dir}"
        )

    if gguf_file is not None or is_gguf_model_dir(model_dir):
        effective_ngl = "0" if device.strip().lower() == "cpu" else gpu_layers
        return GgufServerSession(
            config,
            record,
            gguf_file=gguf_file,
            gpu_layers=effective_ngl,
            ctx_size=ctx_size,
            cpu_moe=cpu_moe,
            flash_attn=flash_attn,
            kv_quant=kv_quant,
        )

    return TransformersSession(
        config,
        record,
        device=device,
        task_override=task_override,
    )
