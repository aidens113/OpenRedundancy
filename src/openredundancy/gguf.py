"""Offline GGUF model discovery, llama.cpp runtime management, and local execution on F:."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from openredundancy.config import StorageConfig, apply_environment, ensure_f_drive
from openredundancy.registry import ModelRecord

ProgressCallback = Callable[[int, int | None], None]

LLAMA_CPP_RELEASES_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=15"
DEFAULT_USER_AGENT = "OpenRedundancy/0.1.0 (https://github.com/aidens113/OpenRedundancy)"

_SPLIT_SHARD_RE = re.compile(r"^(?P<base>.+)-(?P<index>\d{5})-of-(?P<total>\d{5})\.gguf$", re.I)
_QUANT_RE = re.compile(
    r"(UD-[A-Z0-9_]+|(?:IQ|TQ|Q)\d+(?:_[A-Z0-9]+)+|BF16|F16|F32|FP16|FP8|MXFP4)",
    re.I,
)
_AUX_PREFIXES = ("mtp-", "imatrix", "vocab-", "tokenizer")
_AUX_TOKENS = ("mmproj", "imatrix", "draft")

_BINARY_CANDIDATES_COMPLETION = (
    "llama-completion.exe",
    "llama-cli.exe",
    "llama-completion",
    "llama-cli",
)
_BINARY_CANDIDATES_CLI = (
    "llama-cli.exe",
    "llama-completion.exe",
    "llama-cli",
    "llama-completion",
)
_BINARY_CANDIDATES_SERVER = (
    "llama-server.exe",
    "llama-server",
)


class GgufError(RuntimeError):
    """Raised when GGUF discovery, runtime installation, or inference fails."""


class GgufRuntimeNotFoundError(GgufError):
    """Raised when no local llama.cpp executable is available to run a GGUF model."""


@dataclass(frozen=True)
class GgufEntry:
    """A runnable GGUF model (single file or split shard group) inside a local directory."""

    name: str
    entry_path: Path
    shard_paths: tuple[Path, ...]
    total_size_bytes: int
    quant_hint: str
    mmproj_path: Path | None = None

    @property
    def is_split(self) -> bool:
        return len(self.shard_paths) > 1


def _is_auxiliary_gguf(path: Path) -> bool:
    lower = path.name.lower()
    if any(lower.startswith(prefix) for prefix in _AUX_PREFIXES):
        return True
    return any(tok in lower for tok in _AUX_TOKENS)


def _extract_quant_hint(path: Path) -> str:
    match = _QUANT_RE.search(path.stem)
    if match:
        return match.group(1).upper()
    parent_match = _QUANT_RE.search(path.parent.name)
    if parent_match:
        return parent_match.group(1).upper()
    return "GGUF"


def _file_size_safe(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def discover_gguf_models(model_dir: Path) -> list[GgufEntry]:
    """Discover runnable GGUF models under `model_dir`, grouping split shards and mmproj files."""
    root = Path(model_dir)
    if not root.is_dir():
        return []

    all_ggufs: list[Path] = []
    mmproj_files: list[Path] = []
    for path in sorted(root.rglob("*.gguf"), key=lambda p: p.as_posix().lower()):
        if not path.is_file():
            continue
        rel_parts = [part.lower() for part in path.relative_to(root).parts]
        if ".cache" in rel_parts:
            continue
        if "mmproj" in path.name.lower():
            mmproj_files.append(path)
            continue
        if _is_auxiliary_gguf(path):
            continue
        all_ggufs.append(path)

    default_mmproj = mmproj_files[0] if mmproj_files else None

    split_groups: dict[tuple[Path, str], list[tuple[int, Path]]] = {}
    standalone: list[Path] = []
    for path in all_ggufs:
        match = _SPLIT_SHARD_RE.match(path.name)
        if match:
            key = (path.parent, match.group("base").lower())
            split_groups.setdefault(key, []).append((int(match.group("index")), path))
        else:
            standalone.append(path)

    entries: list[GgufEntry] = []
    for path in standalone:
        rel_name = path.relative_to(root).as_posix()
        entries.append(
            GgufEntry(
                name=rel_name,
                entry_path=path,
                shard_paths=(path,),
                total_size_bytes=_file_size_safe(path),
                quant_hint=_extract_quant_hint(path),
                mmproj_path=default_mmproj,
            )
        )

    for (_, _), indexed_shards in sorted(split_groups.items(), key=lambda kv: str(kv[0]).lower()):
        indexed_shards.sort(key=lambda pair: pair[0])
        shard_paths = tuple(p for _, p in indexed_shards)
        first_shard = shard_paths[0]
        rel_name = first_shard.relative_to(root).as_posix()
        entries.append(
            GgufEntry(
                name=rel_name,
                entry_path=first_shard,
                shard_paths=shard_paths,
                total_size_bytes=sum(_file_size_safe(p) for p in shard_paths),
                quant_hint=_extract_quant_hint(first_shard),
                mmproj_path=default_mmproj,
            )
        )

    entries.sort(key=lambda item: (item.total_size_bytes, item.name.lower()))
    return entries


def is_gguf_model_dir(model_dir: Path) -> bool:
    """Return True if `model_dir` contains runnable GGUF weights and no safetensors weights."""
    root = Path(model_dir)
    if not root.is_dir():
        return False
    has_safetensors = any(
        p.is_file() and ".cache" not in [part.lower() for part in p.relative_to(root).parts]
        for p in root.rglob("*.safetensors")
    )
    if has_safetensors:
        return False
    return bool(discover_gguf_models(root))


def select_gguf_file(model_dir: Path, selector: str | None = None) -> GgufEntry:
    """Pick a runnable GGUF entry from `model_dir` by selector or default smallest quant."""
    entries = discover_gguf_models(model_dir)
    if not entries:
        raise GgufError(f"No runnable .gguf model files found in {model_dir}")

    if selector is None or not selector.strip():
        return entries[0]

    needle = selector.strip()
    needle_lower = needle.lower()

    # Exact path or exact filename / relative path match first.
    for entry in entries:
        if (
            str(entry.entry_path).lower() == needle_lower
            or entry.name.lower() == needle_lower
            or entry.entry_path.name.lower() == needle_lower
            or entry.quant_hint.lower() == needle_lower
        ):
            return entry

    # Substring match across relative path, filename, or quant hint.
    matches = [
        entry
        for entry in entries
        if needle_lower in entry.name.lower() or needle_lower in entry.quant_hint.lower()
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(m.name for m in matches)
        raise GgufError(
            f"GGUF selector {selector!r} matched multiple files ({names}). "
            "Pass a more specific filename or quant name via --gguf."
        )

    available = ", ".join(f"{e.name} ({e.quant_hint})" for e in entries)
    raise GgufError(
        f"GGUF selector {selector!r} did not match any file in {model_dir}. "
        f"Available GGUF models: {available}"
    )


def has_cuda_gpu() -> bool:
    """Fast hardware probe returning True when an NVIDIA CUDA GPU is available on this host."""
    if shutil.which("nvidia-smi"):
        try:
            proc = subprocess.run(
                ["nvidia-smi", "-L"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0 and "GPU " in (proc.stdout or ""):
                return True
        except OSError:
            pass
    return False


def installed_llama_cpp_backends(config: StorageConfig) -> dict[str, Path]:
    """Return a mapping of installed managed backends (`cuda`, `vulkan`, `cpu`) to executables."""
    found: dict[str, Path] = {}
    for backend_name in ("cuda", "vulkan", "cpu"):
        bdir = config.llama_cpp_dir / backend_name
        if not bdir.is_dir():
            continue
        for binary_name in _BINARY_CANDIDATES_SERVER + _BINARY_CANDIDATES_CLI:
            candidate = bdir / binary_name
            if candidate.is_file():
                found[backend_name] = bdir
                break
    return found


def _search_dirs_for_llama_cpp(
    config: StorageConfig,
    *,
    backend: str = "auto",
    prefer_cpu: bool = False,
) -> list[Path]:
    dirs: list[Path] = []
    env_override = os.environ.get("OPENREDUNDANCY_LLAMA_CPP_BIN", "").strip()
    if env_override:
        override_path = Path(env_override)
        if override_path.is_dir():
            dirs.append(override_path)

    normalized = backend.strip().lower()
    if normalized in {"cuda", "vulkan", "cpu"}:
        dirs.append(config.llama_cpp_dir / normalized)
    else:
        if prefer_cpu:
            order = ("cpu", "vulkan", "cuda")
        elif has_cuda_gpu():
            order = ("cuda", "vulkan", "cpu")
        else:
            # Non-NVIDIA host (AMD/Intel GPU or CPU-only): skip CUDA DLLs entirely.
            order = ("vulkan", "cpu")
        for name in order:
            dirs.append(config.llama_cpp_dir / name)

    # Legacy flat install directory fallback (data/bin/llama.cpp directly).
    if config.llama_cpp_dir not in dirs:
        dirs.append(config.llama_cpp_dir)

    # Check sibling llama.cpp build folders on F: (including parent dir ..\llama.cpp).
    sibling_base = config.data_dir.parent.parent / "llama.cpp"
    for candidate in (
        sibling_base / "build" / "bin" / "Release",
        sibling_base / "build" / "bin" / "Debug",
        sibling_base / "build" / "bin",
        sibling_base,
    ):
        if candidate not in dirs:
            dirs.append(candidate)
    return dirs


def find_llama_cpp_binary(
    config: StorageConfig,
    *,
    prefer_completion: bool = False,
    backend: str = "auto",
    prefer_cpu: bool = False,
) -> Path | None:
    """Locate a local llama.cpp executable (`llama-cli` or `llama-completion`) offline."""
    candidates = _BINARY_CANDIDATES_COMPLETION if prefer_completion else _BINARY_CANDIDATES_CLI

    env_override = os.environ.get("OPENREDUNDANCY_LLAMA_CPP_BIN", "").strip()
    if env_override and backend == "auto" and not prefer_cpu:
        override_path = Path(env_override)
        if override_path.is_file():
            return override_path

    for directory in _search_dirs_for_llama_cpp(config, backend=backend, prefer_cpu=prefer_cpu):
        if not directory.is_dir():
            continue
        for binary_name in candidates:
            candidate = directory / binary_name
            if candidate.is_file():
                return candidate

    for binary_name in candidates:
        found = shutil.which(binary_name)
        if found:
            return Path(found)
    return None


def find_llama_server_binary(
    config: StorageConfig,
    *,
    backend: str = "auto",
    prefer_cpu: bool = False,
) -> Path | None:
    """Locate a local llama-server executable for persistent offline GGUF sessions."""
    env_override = os.environ.get("OPENREDUNDANCY_LLAMA_CPP_BIN", "").strip()
    if env_override and backend == "auto" and not prefer_cpu:
        override_path = Path(env_override)
        if override_path.is_file():
            if "server" in override_path.stem.lower():
                return override_path
            sibling_server = override_path.with_name(
                "llama-server.exe" if override_path.suffix.lower() == ".exe" else "llama-server"
            )
            if sibling_server.is_file():
                return sibling_server

    for directory in _search_dirs_for_llama_cpp(config, backend=backend, prefer_cpu=prefer_cpu):
        if not directory.is_dir():
            continue
        for binary_name in _BINARY_CANDIDATES_SERVER:
            candidate = directory / binary_name
            if candidate.is_file():
                return candidate

    for binary_name in _BINARY_CANDIDATES_SERVER:
        found = shutil.which(binary_name)
        if found:
            return Path(found)
    return None


def get_llama_cpp_version(binary_path: Path) -> str | None:
    """Query `--version` from a local llama.cpp executable."""
    try:
        proc = subprocess.run(
            [str(binary_path), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except OSError:
        return None
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    for line in combined.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("version:"):
            return stripped
    first_non_empty = next((line.strip() for line in combined.splitlines() if line.strip()), None)
    return first_non_empty


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> int:
    dest_resolved = dest_dir.resolve()
    extracted = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            if member.is_dir():
                continue
            target = (dest_resolved / member.filename).resolve()
            if dest_resolved not in target.parents and target != dest_resolved:
                raise GgufError(f"Unsafe zip entry outside target directory: {member.filename!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member, "r") as src_fh, target.open("wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh)
            extracted += 1
    return extracted


def _select_release_assets(
    releases: list[dict[str, Any]],
    backend: str,
) -> tuple[str, list[dict[str, Any]]]:
    normalized = backend.strip().lower()
    if normalized not in {"cuda", "vulkan", "cpu"}:
        raise ValueError(
            f"Unsupported llama.cpp backend {backend!r}. Expected one of: cuda, vulkan, cpu."
        )

    for rel in releases:
        assets = rel.get("assets") or []
        win_x64 = [
            a
            for a in assets
            if str(a.get("name", "")).lower().endswith(".zip")
            and "win" in str(a.get("name", "")).lower()
            and "x64" in str(a.get("name", "")).lower()
        ]
        if not win_x64:
            continue

        tag = str(rel.get("tag_name", "unknown"))
        if normalized == "vulkan":
            matches = [a for a in win_x64 if "vulkan" in a["name"].lower()]
            if matches:
                return (tag, [matches[0]])
        elif normalized == "cpu":
            matches = [a for a in win_x64 if "-cpu-" in a["name"].lower()]
            if matches:
                return (tag, [matches[0]])
        else:
            # Prefer CUDA 12.x (broadest driver compatibility, including PyTorch cu121 hosts),
            # falling back to any CUDA Windows x64 zip if 12.x is absent.
            cuda_main = [
                a
                for a in win_x64
                if a["name"].lower().startswith("llama-") and "cuda-12" in a["name"].lower()
            ]
            if not cuda_main:
                cuda_main = [
                    a
                    for a in win_x64
                    if a["name"].lower().startswith("llama-") and "cuda-" in a["name"].lower()
                ]
            if cuda_main:
                main_asset = cuda_main[0]
                ver_match = re.search(r"cuda-([0-9]+\.[0-9]+)", main_asset["name"], re.I)
                selected = [main_asset]
                if ver_match:
                    cuda_ver = ver_match.group(1)
                    cudart = [
                        a
                        for a in win_x64
                        if a["name"].lower().startswith("cudart-")
                        and f"cuda-{cuda_ver}" in a["name"].lower()
                    ]
                    if cudart:
                        selected.append(cudart[0])
                return (tag, selected)

    raise GgufError(
        f"No prebuilt Windows x64 llama.cpp release assets found for backend={backend!r}."
    )


def install_llama_cpp_runtime(
    config: StorageConfig,
    *,
    backend: str = "all",
    progress_cb: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Download and extract prebuilt Windows llama.cpp binaries strictly onto F:.

    `backend` may be `"cuda"`, `"vulkan"`, `"cpu"`, or `"all"` (installs all three side-by-side
    under `data/bin/llama.cpp/{cuda,vulkan,cpu}/` for plug-and-play portability across machines).
    """
    config.ensure_directories()
    apply_environment(config, offline=False)

    normalized = backend.strip().lower()
    if normalized == "all":
        backends_to_install = ("cuda", "vulkan", "cpu")
    elif normalized in {"cuda", "vulkan", "cpu"}:
        backends_to_install = (normalized,)
    else:
        raise ValueError(
            f"Unsupported llama.cpp backend {backend!r}. "
            "Expected one of: all, cuda, vulkan, cpu."
        )

    try:
        resp = requests.get(
            LLAMA_CPP_RELEASES_API,
            headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/vnd.github+json"},
            timeout=30,
        )
        resp.raise_for_status()
        releases = resp.json()
    except requests.RequestException as exc:
        raise GgufError(f"Failed to query llama.cpp releases: {exc}") from exc

    if not isinstance(releases, list):
        raise GgufError("Unexpected response format from GitHub Releases API.")

    from openredundancy.knowledge import download_file

    installed_results: list[dict[str, Any]] = []
    for target_backend in backends_to_install:
        install_dir = ensure_f_drive(
            config.llama_cpp_dir / target_backend,
            allow_non_f_drive=config.allow_non_f_drive,
        )
        install_dir.mkdir(parents=True, exist_ok=True)
        tag, assets = _select_release_assets(releases, target_backend)

        extracted_total = 0
        asset_names: list[str] = []
        for asset in assets:
            name = str(asset["name"])
            url = str(asset["browser_download_url"])
            asset_names.append(name)
            zip_dest = ensure_f_drive(
                config.tmp_dir / name, allow_non_f_drive=config.allow_non_f_drive
            )
            try:
                downloaded, _ = download_file(url, zip_dest, progress_cb=progress_cb)
                extracted_total += _safe_extract_zip(downloaded, install_dir)
            finally:
                if zip_dest.exists():
                    try:
                        zip_dest.unlink()
                    except OSError:
                        pass

        binary = find_llama_cpp_binary(config, backend=target_backend)
        if binary is None:
            raise GgufError(
                f"Extracted {extracted_total} files to {install_dir}, "
                "but neither llama-cli.exe nor llama-completion.exe was found."
            )

        version = get_llama_cpp_version(binary)
        meta = {
            "tag": tag,
            "backend": target_backend,
            "assets": asset_names,
            "binary": str(binary),
            "version": version,
            "files_extracted": extracted_total,
        }
        (install_dir / "runtime.json").write_text(
            json.dumps(meta, indent=2) + "\n", encoding="utf-8"
        )
        installed_results.append(meta)

    if len(installed_results) == 1:
        return installed_results[0]
    return {
        "tag": installed_results[0]["tag"],
        "backend": "all",
        "binary": installed_results[0]["binary"],
        "installed": installed_results,
    }


def should_auto_cpu_moe(record: ModelRecord, entry: GgufEntry) -> bool:
    """Return True when a large MoE GGUF (>10 GiB) should keep MoE experts in CPU RAM."""
    if entry.total_size_bytes < 10 * (1024**3):
        return False
    haystack = " ".join(
        [record.id, record.repo_id, entry.name, *record.architectures]
    ).lower()
    return any(tok in haystack for tok in ("moe", "-a3b", "-a22b", "mixtral", "deepseek"))


def _resolve_gpu_layers(gpu_layers: str) -> str:
    cleaned = str(gpu_layers).strip().lower()
    if not cleaned or cleaned == "auto":
        return "auto"
    if cleaned == "all":
        return "999"
    if cleaned in {"cpu", "none", "off"}:
        return "0"
    try:
        val = int(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"Invalid gpu_layers value {gpu_layers!r}. Use 'auto', 'all', 'cpu', or an integer."
        ) from exc
    if val < 0:
        raise ValueError("gpu_layers must be >= 0.")
    return str(val)


def _validate_local_image(image: str | Path) -> Path:
    raw = str(image).strip()
    if raw.lower().startswith(("http://", "https://", "ftp://")):
        raise GgufError(f"Remote image URLs are forbidden in offline GGUF mode: {raw!r}")
    path = Path(raw)
    if not path.is_file():
        raise GgufError(f"Local image file does not exist: {raw!r}")
    return path


def _clean_llama_output(raw_stdout: str, prompt: str = "") -> str:
    text = raw_stdout.replace("\r\n", "\n")

    # Strip llama-cli banner ("build : ... available commands: ...").
    if "available commands:" in text:
        after_cmds = text.split("available commands:", 1)[1]
        lines = after_cmds.splitlines()
        idx = 0
        # Skip indented command help lines and following blank lines.
        while idx < len(lines) and (lines[idx].strip() == "" or lines[idx].startswith("  ")):
            idx += 1
        text = "\n".join(lines[idx:])

    # Strip echoed "> <prompt>" block from llama-cli single-turn output.
    stripped = text.lstrip()
    if stripped.startswith("> "):
        prompt_lines = prompt.replace("\r\n", "\n").splitlines() if prompt else []
        out_lines = stripped.splitlines()
        if prompt_lines and out_lines[0][2:].strip() == prompt_lines[0].strip():
            out_lines = out_lines[len(prompt_lines) :]
        else:
            out_lines = out_lines[1:]
        text = "\n".join(out_lines)

    # Strip trailing llama.cpp interactive exit markers first.
    text = re.sub(r"\s*Exiting\.\.\.\s*$", "", text)
    text = re.sub(r"\s*\[end of text\]\s*$", "", text, flags=re.I)

    # For reasoning models (e.g. Qwen3/Qwen4), return the clean final answer after [End thinking]
    # when present; otherwise fall back to the full stripped response.
    if "[End thinking]" in text:
        after_thinking = text.rsplit("[End thinking]", 1)[1].strip()
        if after_thinking:
            return after_thinking

    return text.strip()


def run_gguf_offline(
    config: StorageConfig,
    record: ModelRecord,
    prompt: str,
    *,
    gguf_file: str | None = None,
    context: str | None = None,
    contexts: list[dict[str, str]] | None = None,
    image: str | Path | None = None,
    max_new_tokens: int | None = None,
    temperature: float = 0.2,
    ctx_size: int = 4096,
    gpu_layers: str = "auto",
    cpu_moe: bool = False,
    flash_attn: bool = True,
    binary_override: Path | None = None,
) -> dict[str, Any]:
    """Run a locally downloaded GGUF model strictly offline via llama.cpp on F:."""
    apply_environment(config, offline=True)
    config.ensure_directories()

    model_dir = ensure_f_drive(
        Path(record.local_path), allow_non_f_drive=config.allow_non_f_drive
    )
    if not model_dir.is_dir():
        raise GgufError(f"Local GGUF model directory does not exist: {model_dir}")

    available = discover_gguf_models(model_dir)
    selected = select_gguf_file(model_dir, gguf_file)
    gguf_path = ensure_f_drive(selected.entry_path, allow_non_f_drive=config.allow_non_f_drive)

    resolved_ngl = _resolve_gpu_layers(gpu_layers)
    prefer_cpu = resolved_ngl == "0"
    binary = binary_override or find_llama_cpp_binary(
        config, prefer_completion=False, prefer_cpu=prefer_cpu
    )
    if binary is None or not binary.is_file():
        raise GgufRuntimeNotFoundError(
            "No local llama.cpp executable found to run GGUF models offline. "
            "Install prebuilt binaries onto F: with:\n"
            "  openredundancy runtime install-llama-cpp --backend cuda\n"
            "(or --backend vulkan / --backend cpu), or set OPENREDUNDANCY_LLAMA_CPP_BIN."
        )

    from openredundancy.models import format_rag_prompt

    effective_prompt = prompt
    if contexts:
        effective_prompt = format_rag_prompt(prompt, contexts)
    elif context and context.strip():
        effective_prompt = format_rag_prompt(
            prompt, [{"title": "Context", "content": context.strip()}]
        )

    image_path: Path | None = None
    if image is not None and str(image).strip():
        image_path = _validate_local_image(image)
        if selected.mmproj_path is None:
            raise GgufError(
                f"Image input requested, but no mmproj*.gguf projector was found in {model_dir}."
            )

    is_completion_binary = binary.stem.lower() == "llama-completion"

    # Stage prompt in a temp file on F: to avoid Windows command-line length limits on RAG prompts.
    prompt_file_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="ored-prompt-",
            suffix=".txt",
            dir=str(config.tmp_dir),
            delete=False,
        ) as tmp_fh:
            tmp_fh.write(effective_prompt)
            prompt_file_path = Path(tmp_fh.name)

        n_predict = str(max_new_tokens) if (max_new_tokens and max_new_tokens > 0) else "-1"
        cmd: list[str] = [
            str(binary),
            "-m",
            str(gguf_path),
            "-f",
            str(prompt_file_path),
            "-n",
            n_predict,
            "--temp",
            str(temperature),
            "-c",
            str(ctx_size),
            "-ngl",
            resolved_ngl,
            "--single-turn",
            "--no-display-prompt",
            "--simple-io",
            "--color",
            "off",
            "--log-disable",
        ]
        if flash_attn:
            cmd.extend(["-fa", "on"])
        if cpu_moe:
            cmd.append("--cpu-moe")
        if is_completion_binary:
            cmd.append("-cnv")
        else:
            cmd.append("--no-show-timings")
        if image_path is not None and selected.mmproj_path is not None:
            cmd.extend(["--mmproj", str(selected.mmproj_path), "--image", str(image_path)])

        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    finally:
        if prompt_file_path is not None and prompt_file_path.exists():
            try:
                prompt_file_path.unlink()
            except OSError:
                pass

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        tail = "\n".join(detail.splitlines()[-15:]) if detail else f"exit code {proc.returncode}"
        raise GgufError(
            f"llama.cpp failed running {selected.name} (exit {proc.returncode}):\n{tail}"
        )

    output_text = _clean_llama_output(proc.stdout or "", prompt=effective_prompt)
    return {
        "model_id": record.id,
        "repo_id": record.repo_id,
        "task": "text-generation",
        "backend": "llama.cpp",
        "local_path": str(model_dir),
        "gguf_file": selected.name,
        "quant": selected.quant_hint,
        "available_ggufs": [e.name for e in available],
        "offline": True,
        "output": output_text,
        "raw": proc.stdout,
    }
