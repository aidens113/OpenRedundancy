"""Multi-type Hugging Face model catalog, data-root downloader, and strictly offline runner."""

from __future__ import annotations

import contextlib
import fnmatch
import importlib
import json
import shutil
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from openredundancy.config import (
    StorageConfig,
    StorageLocationError,
    apply_environment,
    ensure_within_root,
    sanitize_slug,
)
from openredundancy.registry import ModelRecord, Registry, directory_size_bytes, utc_now_iso

SUPPORTED_TASKS: tuple[str, ...] = (
    "auto",
    "text-generation",
    "text2text-generation",
    "summarization",
    "translation",
    "question-answering",
    "feature-extraction",
    "automatic-speech-recognition",
    "text-classification",
    "zero-shot-classification",
    "image-to-text",
    "image-text-to-text",
)

_TEXT_TOKENIZER_TASKS: frozenset[str] = frozenset(
    {
        "text-generation",
        "text2text-generation",
        "summarization",
        "translation",
        "question-answering",
        "feature-extraction",
        "text-classification",
        "zero-shot-classification",
    }
)

_MEDIA_PATH_TASKS: frozenset[str] = frozenset(
    {
        "automatic-speech-recognition",
        "image-to-text",
    }
)


class ModelNotFoundError(LookupError):
    """Raised when a requested model is not registered locally."""


class ModelOfflineError(RuntimeError):
    """Raised when an offline model invocation cannot be satisfied from local data-root files."""


@dataclass(frozen=True)
class CatalogModel:
    """Curated open-source Hugging Face model recommendation for offline deployment."""

    key: str
    repo_id: str
    task: str
    vram_tier: str
    size_hint: str
    description: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


MODEL_CATALOG: tuple[CatalogModel, ...] = (
    CatalogModel(
        key="qwen3-0.6b",
        repo_id="Qwen/Qwen3-0.6B",
        task="text-generation",
        vram_tier="tiny/cpu",
        size_hint="~1.2 GB",
        description="Modern Qwen3 micro LLM with thinking/non-thinking modes for CPU-only use.",
    ),
    CatalogModel(
        key="qwen3-1.7b",
        repo_id="Qwen/Qwen3-1.7B",
        task="text-generation",
        vram_tier="tiny/cpu",
        size_hint="~3.5 GB",
        description="Compact Qwen3 instruct and reasoning assistant for CPU or low-VRAM GPUs.",
    ),
    CatalogModel(
        key="smollm3-3b",
        repo_id="HuggingFaceTB/SmolLM3-3B",
        task="text-generation",
        vram_tier="rtx-3060-12gb",
        size_hint="~6.2 GB",
        description="Hugging Face 3B dual-mode reasoning LLM (128k context, 6 languages).",
    ),
    CatalogModel(
        key="phi4-mini",
        repo_id="microsoft/Phi-4-mini-instruct",
        task="text-generation",
        vram_tier="rtx-3060-12gb",
        size_hint="~7.7 GB",
        description="Microsoft 3.8B dense reasoning and 128k-context instruct model (MIT).",
    ),
    CatalogModel(
        key="qwen3-4b",
        repo_id="Qwen/Qwen3-4B",
        task="text-generation",
        vram_tier="rtx-3060-12gb",
        size_hint="~8.1 GB",
        description="Sweet-spot 4B Qwen3 reasoning/instruct LLM fitting comfortably in 12 GB VRAM.",
    ),
    CatalogModel(
        key="qwen3-8b",
        repo_id="Qwen/Qwen3-8B",
        task="text-generation",
        vram_tier="rtx-3060-12gb",
        size_hint="~16 GB",
        description="High-capability 8B Qwen3 LLM (4-bit/offload on 12 GB VRAM or 24 GB native).",
    ),
    CatalogModel(
        key="ministral3-8b",
        repo_id="mistralai/Ministral-3-8B-Instruct-2512",
        task="text-generation",
        vram_tier="rtx-3060-12gb",
        size_hint="~16 GB",
        description="Mistral 8B edge instruct model (Apache 2.0) for strong local reasoning.",
    ),
    CatalogModel(
        key="smolvlm2-2.2b",
        repo_id="HuggingFaceTB/SmolVLM2-2.2B-Instruct",
        task="image-text-to-text",
        vram_tier="rtx-3060-12gb",
        size_hint="~4.5 GB",
        description="Compact vision-language model for offline image/diagram reading and OCR.",
    ),
    CatalogModel(
        key="qwen3-vl-4b",
        repo_id="Qwen/Qwen3-VL-4B-Instruct",
        task="image-text-to-text",
        vram_tier="rtx-3060-12gb",
        size_hint="~8.9 GB",
        description="Qwen3 4B vision-language model for OCR, technical diagrams, and visual Q&A.",
    ),
    CatalogModel(
        key="qwen3-embed-0.6b",
        repo_id="Qwen/Qwen3-Embedding-0.6B",
        task="feature-extraction",
        vram_tier="tiny/cpu",
        size_hint="~1.2 GB",
        description="Compact multilingual Qwen3 embedding model (32k context) for offline RAG.",
    ),
    CatalogModel(
        key="bge-m3",
        repo_id="BAAI/bge-m3",
        task="feature-extraction",
        vram_tier="tiny/cpu",
        size_hint="~2.3 GB",
        description="Multilingual (100+ languages, 8k context) retrieval embedding workhorse.",
    ),
    CatalogModel(
        key="modernbert-embed",
        repo_id="nomic-ai/modernbert-embed-base",
        task="feature-extraction",
        vram_tier="tiny/cpu",
        size_hint="~0.6 GB",
        description="Fast ModernBERT encoder embedding model (8k context) for CPU search.",
    ),
    CatalogModel(
        key="whisper-v3-turbo",
        repo_id="openai/whisper-large-v3-turbo",
        task="automatic-speech-recognition",
        vram_tier="rtx-3060-12gb",
        size_hint="~1.6 GB",
        description="Fast 809M Whisper v3 Turbo multilingual speech-to-text (99 languages).",
    ),
    CatalogModel(
        key="distil-whisper-v3.5",
        repo_id="distil-whisper/distil-large-v3.5",
        task="automatic-speech-recognition",
        vram_tier="tiny/cpu",
        size_hint="~1.5 GB",
        description="High-accuracy distilled English Whisper v3.5 for rapid CPU/GPU transcription.",
    ),
    CatalogModel(
        key="nllb-200-600m",
        repo_id="facebook/nllb-200-distilled-600M",
        task="translation",
        vram_tier="tiny/cpu",
        size_hint="~2.5 GB",
        description="Offline neural machine translation across 200 languages in one model.",
    ),
    CatalogModel(
        key="modernbert-zeroshot",
        repo_id="MoritzLaurer/ModernBERT-large-zeroshot-v2.0",
        task="zero-shot-classification",
        vram_tier="tiny/cpu",
        size_hint="~1.6 GB",
        description="ModernBERT-large zero-shot classifier (8k context) for offline triage.",
    ),
    CatalogModel(
        key="deberta-v3-qa",
        repo_id="deepset/deberta-v3-base-squad2",
        task="question-answering",
        vram_tier="tiny/cpu",
        size_hint="~0.7 GB",
        description="Modern DeBERTa-v3 extractive question-answering over offline excerpts.",
    ),
)


def list_catalog(
    task: str | None = None,
    *,
    vram_tier: str | None = None,
) -> list[CatalogModel]:
    """Return curated catalog models, optionally filtered by task and/or VRAM tier."""
    entries = list(MODEL_CATALOG)
    if task is not None and task != "auto":
        entries = [entry for entry in entries if entry.task == task]
    if vram_tier is not None:
        target_tier = vram_tier.strip().lower()
        entries = [entry for entry in entries if target_tier in entry.vram_tier.lower()]
    return entries


def get_catalog_entry(identifier: str) -> CatalogModel | None:
    """Look up a curated catalog entry by short key or Hugging Face repo_id."""
    lowered = identifier.strip().lower()
    for entry in MODEL_CATALOG:
        if entry.key.lower() == lowered or entry.repo_id.lower() == lowered:
            return entry
    return None


def resolve_model_repo_id(repo_or_key: str) -> tuple[str, str | None]:
    """Resolve a catalog key, Hugging Face URL, or raw `org/repo` into `(repo_id, catalog_task)`."""
    cleaned = repo_or_key.strip()
    if not cleaned:
        raise ValueError("repo_id cannot be empty.")

    entry = get_catalog_entry(cleaned)
    if entry is not None:
        return (entry.repo_id, entry.task)

    for prefix in (
        "https://huggingface.co/",
        "http://huggingface.co/",
        "huggingface.co/",
    ):
        if cleaned.lower().startswith(prefix):
            tail = cleaned[len(prefix) :].split("?", 1)[0].split("#", 1)[0].strip("/")
            parts = [p for p in tail.split("/") if p]
            if len(parts) >= 2:
                return (f"{parts[0]}/{parts[1]}", None)
            if len(parts) == 1:
                return (parts[0], None)
            raise ValueError(f"Could not extract Hugging Face repo_id from URL: {repo_or_key!r}")

    return (cleaned, None)


def search_hub_models(
    config: StorageConfig,
    query: str,
    *,
    task: str | None = None,
    limit: int = 10,
    token: str | None = None,
    transformers_only: bool = True,
) -> list[dict[str, Any]]:
    """Search Hugging Face Hub online for any downloadable model matching `query`."""
    cleaned = query.strip()
    if not cleaned:
        raise ValueError("Search query cannot be empty.")
    if limit <= 0:
        return []

    apply_environment(config, offline=False)

    from huggingface_hub import HfApi  # type: ignore[import-not-found]

    api = HfApi(token=token)
    kwargs: dict[str, Any] = {
        "search": cleaned,
        "sort": "downloads",
        "direction": -1,
        "limit": limit,
    }
    filters: list[str] = []
    if transformers_only:
        filters.append("transformers")
    if task and task != "auto":
        filters.append(task)
    if filters:
        kwargs["filter"] = filters if len(filters) > 1 else filters[0]

    results: list[dict[str, Any]] = []
    for info in api.list_models(**kwargs):
        results.append(
            {
                "repo_id": str(getattr(info, "id", "")),
                "task": str(getattr(info, "pipeline_tag", None) or "unknown"),
                "downloads": int(getattr(info, "downloads", 0) or 0),
                "likes": int(getattr(info, "likes", 0) or 0),
                "gated": bool(getattr(info, "gated", False)),
            }
        )
    return results


def list_hub_files(
    config: StorageConfig,
    repo_or_key: str,
    *,
    revision: str = "main",
    token: str | None = None,
    pattern: str | None = None,
) -> list[dict[str, Any]]:
    """List files and sizes in a Hugging Face repository online before downloading."""
    repo_id, _ = resolve_model_repo_id(repo_or_key)
    apply_environment(config, offline=False)

    from huggingface_hub import HfApi  # type: ignore[import-not-found]

    files = [
        item
        for item in _repo_file_sizes(HfApi(token=token), repo_id, revision)
        if not pattern or fnmatch.fnmatch(item["path"].lower(), pattern.lower())
    ]
    files.sort(key=lambda item: item["path"].lower())
    return files


def _repo_file_sizes(api: Any, repo_id: str, revision: str) -> list[dict[str, Any]]:
    """Return ``{path, size_bytes}`` for every file (not folder) in a Hub repository tree."""
    files: list[dict[str, Any]] = []
    for entry in api.list_repo_tree(repo_id=repo_id, revision=revision, recursive=True):
        # Skip folder entries (RepoFolder has no size attribute or type == "directory").
        size = getattr(entry, "size", None)
        path = str(getattr(entry, "path", "") or getattr(entry, "rfilename", ""))
        if not path or size is None:
            continue
        files.append({"path": path, "size_bytes": int(size)})
    return files


ProgressCallback = Callable[[int, "int | None"], None]
"""Called as ``progress_cb(downloaded_bytes, total_bytes_or_None)`` during model downloads."""


def _as_pattern_list(patterns: Sequence[str] | str | None) -> list[str] | None:
    if patterns is None:
        return None
    items = [patterns] if isinstance(patterns, str) else list(patterns)
    # Mirror huggingface_hub.utils.filter_repo_objects: a trailing "/" means the whole folder.
    return [p + "*" if p.endswith("/") else p for p in items]


def filter_repo_paths(
    paths: Iterable[str],
    allow_patterns: Sequence[str] | str | None = None,
    ignore_patterns: Sequence[str] | str | None = None,
) -> list[str]:
    """Apply snapshot_download's allow/ignore glob semantics to a list of repo paths."""
    allow = _as_pattern_list(allow_patterns)
    ignore = _as_pattern_list(ignore_patterns)
    selected: list[str] = []
    for path in paths:
        if allow is not None and not any(fnmatch.fnmatch(path, p) for p in allow):
            continue
        if ignore is not None and any(fnmatch.fnmatch(path, p) for p in ignore):
            continue
        selected.append(path)
    return selected


def expected_download_bytes(
    files: Iterable[dict[str, Any]],
    allow_patterns: Sequence[str] | str | None = None,
    ignore_patterns: Sequence[str] | str | None = None,
) -> int:
    """Total size in bytes of the repo files that snapshot_download would fetch."""
    sizes = {str(item["path"]): int(item["size_bytes"]) for item in files}
    return sum(sizes[p] for p in filter_repo_paths(sizes, allow_patterns, ignore_patterns))


class _ByteProgress:
    """Thread-safe aggregator of downloaded bytes across concurrent per-file downloads."""

    def __init__(self, callback: ProgressCallback, total: int | None, baseline: int = 0) -> None:
        self._callback = callback
        self._lock = threading.Lock()
        self._done = float(baseline)
        self.total = total

    def _clamped(self) -> int:
        done = int(self._done)
        return min(done, self.total) if self.total is not None else done

    def add(self, n: float | None) -> None:
        if not n or n < 0:
            return  # Never move backwards: the callback must see monotonic byte counts.
        with self._lock:
            self._done += float(n)
            self._callback(self._clamped(), self.total)

    def report(self) -> None:
        with self._lock:
            self._callback(self._clamped(), self.total)

    def finish(self) -> None:
        with self._lock:
            if self.total is not None:
                self._done = max(self._done, float(self.total))
            self._callback(self._clamped(), self.total)


_HUB_TQDM_PATCH_LOCK = threading.Lock()


@contextlib.contextmanager
def _count_hub_file_bytes(tracker: _ByteProgress) -> Iterator[None]:
    """Route huggingface_hub's per-file byte progress (HTTP and hf_xet) into ``tracker``.

    snapshot_download does not forward ``tqdm_class`` to individual file downloads; both
    ``http_get`` and ``xet_get`` (whose hf_xet ``progress_updater`` calls ``bar.update(bytes)``)
    build their bars through ``huggingface_hub.utils.tqdm.tqdm``. We swap that class for a silent
    counting subclass for the duration of the download and always restore it afterwards.
    """
    try:
        hub_tqdm_module = importlib.import_module("huggingface_hub.utils.tqdm")
    except ImportError:
        yield
        return
    base = getattr(hub_tqdm_module, "tqdm", None)
    if not isinstance(base, type):
        yield
        return

    class _CountingTqdm(base):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["disable"] = True  # The caller renders its own aggregate progress bar.
            super().__init__(*args, **kwargs)

        def update(self, n: float | None = 1) -> Any:
            tracker.add(n)
            return super().update(n)

    with _HUB_TQDM_PATCH_LOCK:
        hub_tqdm_module.tqdm = _CountingTqdm
        try:
            yield
        finally:
            hub_tqdm_module.tqdm = base


def _silent_tqdm_class() -> type | None:
    """A tqdm class that hides snapshot_download's misleading whole-file "Fetching N files" bar."""
    try:
        from tqdm.auto import tqdm as auto_tqdm  # type: ignore[import-untyped]
    except ImportError:
        return None

    class _SilentTqdm(auto_tqdm):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["disable"] = True
            super().__init__(*args, **kwargs)

    return _SilentTqdm


def _already_present_bytes(
    target_dir: Path, files: list[dict[str, Any]], selected: set[str]
) -> int:
    """Bytes of selected files already complete in ``target_dir`` (skipped by snapshot_download)."""
    present = 0
    for item in files:
        if item["path"] not in selected:
            continue
        local = target_dir / item["path"]
        try:
            if local.is_file() and local.stat().st_size == int(item["size_bytes"]):
                present += int(item["size_bytes"])
        except OSError:
            continue
    return present


def _is_nli_config(cfg: dict[str, Any]) -> bool:
    id2label = cfg.get("id2label")
    if not isinstance(id2label, dict):
        return False
    labels = {str(v).strip().lower() for v in id2label.values()}
    return "entailment" in labels and (
        "contradiction" in labels or "not_entailment" in labels
    )


def detect_task_from_config(model_dir: Path) -> tuple[str, list[str]]:
    """Inspect `<model_dir>/config.json` (and GGUF presence) to infer task and architectures."""
    from openredundancy.gguf import is_gguf_model_dir

    config_path = Path(model_dir) / "config.json"
    if not config_path.is_file():
        return ("text-generation", [])

    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ("text-generation", [])

    if not isinstance(raw, dict):
        return ("text-generation", [])

    raw_archs = raw.get("architectures")
    architectures = (
        [str(a) for a in raw_archs if isinstance(a, str)] if isinstance(raw_archs, list) else []
    )
    if is_gguf_model_dir(Path(model_dir)):
        return ("text-generation", architectures)
    model_type = str(raw.get("model_type", "")).strip().lower()
    task_params = raw.get("task_specific_params")
    task_param_keys = (
        [str(k).lower() for k in task_params] if isinstance(task_params, dict) else []
    )

    arch_joined = " ".join(architectures)

    # 1. Automatic speech recognition
    asr_model_types = {"whisper", "wav2vec2", "hubert", "speech_to_text", "sew", "unispeech"}
    if (
        model_type in asr_model_types
        or "WhisperForConditionalGeneration" in architectures
        or "Speech2TextForConditionalGeneration" in architectures
        or "ForSpeechToText" in arch_joined
        or "ForCTC" in arch_joined
    ):
        return ("automatic-speech-recognition", architectures)

    # 2. Modern multimodal vision-language models (image-text-to-text)
    vlm_model_types = {
        "qwen3_vl",
        "qwen2_5_vl",
        "qwen2_vl",
        "smolvlm",
        "gemma3",
        "qwen3_5",
        "llava",
        "llava_next",
        "idefics3",
        "internvl",
        "paligemma",
    }
    if (
        model_type in vlm_model_types
        or "ForImageTextToText" in arch_joined
        or "VLForConditionalGeneration" in arch_joined
    ):
        return ("image-text-to-text", architectures)

    # 2a. Modern decoder/MoE LLMs that use *ForConditionalGeneration (e.g. Qwen4Moe)
    if "MoeForConditionalGeneration" in arch_joined or model_type.startswith("qwen4"):
        return ("text-generation", architectures)

    # 2b. Classic image-to-text / vision captioning
    vision_model_types = {"blip", "blip-2", "vision-encoder-decoder", "git", "pix2struct"}
    if (
        model_type in vision_model_types
        or "BlipForConditionalGeneration" in architectures
        or "Blip2ForConditionalGeneration" in architectures
        or "VisionEncoderDecoderModel" in architectures
        or "Pix2StructForConditionalGeneration" in architectures
        or "GitForCausalLM" in architectures
    ):
        return ("image-to-text", architectures)

    # 3. Extractive question answering
    if "ForQuestionAnswering" in arch_joined:
        return ("question-answering", architectures)

    # 4. Sequence / zero-shot classification
    if "ForSequenceClassification" in arch_joined:
        if _is_nli_config(raw):
            return ("zero-shot-classification", architectures)
        return ("text-classification", architectures)

    # 5. Seq2Seq (translation, summarization, text2text)
    translation_model_types = {"marian", "fsmt", "m2m_100", "nllb"}
    is_seq2seq_arch = (
        "ForConditionalGeneration" in arch_joined
        or "ForSeq2SeqLM" in arch_joined
        or "MTModel" in arch_joined
    )
    if model_type in translation_model_types or any(
        key.startswith("translation") for key in task_param_keys
    ):
        return ("translation", architectures)
    if any(key.startswith("summarization") for key in task_param_keys) or model_type == "pegasus":
        return ("summarization", architectures)
    if is_seq2seq_arch:
        return ("text2text-generation", architectures)

    # 6. Causal LM text generation
    if "ForCausalLM" in arch_joined or "LMHeadModel" in arch_joined:
        return ("text-generation", architectures)

    # 7. Encoder-only / embedding models
    encoder_model_types = {
        "bert",
        "modernbert",
        "roberta",
        "mpnet",
        "distilbert",
        "xlm-roberta",
        "electra",
        "deberta",
        "deberta-v2",
        "albert",
        "nomic_bert",
        "jina_bert",
    }
    if any(arch.endswith("Model") for arch in architectures) or model_type in encoder_model_types:
        return ("feature-extraction", architectures)

    # 8. Remaining model_type heuristics
    seq2seq_model_types = {"t5", "mt5", "bart", "mbart", "led", "longt5"}
    if model_type in seq2seq_model_types:
        return ("text2text-generation", architectures)

    return ("text-generation", architectures)


def download_model(
    config: StorageConfig,
    registry: Registry,
    repo_id: str,
    *,
    task: str = "auto",
    name: str | None = None,
    revision: str = "main",
    token: str | None = None,
    allow_patterns: list[str] | tuple[str, ...] | str | None = None,
    ignore_patterns: list[str] | tuple[str, ...] | str | None = None,
    notes: str = "",
    progress_cb: ProgressCallback | None = None,
) -> ModelRecord:
    """Download a Hugging Face model repository into the data root and record it in the Registry.

    When ``progress_cb`` is given it receives ``(downloaded_bytes, total_bytes)`` as bytes arrive
    (monotonically increasing; ``total_bytes`` is None if the repo file listing is unavailable).
    """
    cleaned_repo, catalog_task = resolve_model_repo_id(repo_id)
    if task not in SUPPORTED_TASKS:
        raise ValueError(
            f"Unsupported task {task!r}. Expected one of: {', '.join(SUPPORTED_TASKS)}."
        )

    model_id = sanitize_slug(name if name else cleaned_repo)
    target_dir = config.model_path(model_id)

    # Ensure data-root directories and redirect HF/cache env vars BEFORE importing huggingface_hub.
    config.ensure_directories()
    apply_environment(config, offline=False)
    target_dir.mkdir(parents=True, exist_ok=True)

    from huggingface_hub import snapshot_download  # type: ignore[import-not-found]

    download_kwargs: dict[str, Any] = {
        "repo_id": cleaned_repo,
        "revision": revision,
        "local_dir": str(target_dir),
        "cache_dir": str(config.hf_hub_cache),
    }
    if token is not None:
        download_kwargs["token"] = token
    if allow_patterns is not None:
        download_kwargs["allow_patterns"] = allow_patterns
    if ignore_patterns is not None:
        download_kwargs["ignore_patterns"] = ignore_patterns

    if progress_cb is None:
        snapshot_download(**download_kwargs)
    else:
        tracker = _prepare_byte_progress(
            progress_cb,
            target_dir,
            cleaned_repo,
            revision=revision,
            token=token,
            allow_patterns=allow_patterns,
            ignore_patterns=ignore_patterns,
        )
        silent = _silent_tqdm_class()
        if silent is not None:
            download_kwargs["tqdm_class"] = silent
        tracker.report()
        with _count_hub_file_bytes(tracker):
            snapshot_download(**download_kwargs)
        tracker.finish()

    detected_task, architectures = detect_task_from_config(target_dir)
    resolved_task = (catalog_task or detected_task) if task == "auto" else task
    size_bytes = directory_size_bytes(target_dir)

    record = ModelRecord(
        id=model_id,
        repo_id=cleaned_repo,
        task=resolved_task,
        local_path=str(target_dir),
        revision=revision,
        size_bytes=size_bytes,
        downloaded_at=utc_now_iso(),
        architectures=architectures,
        notes=notes,
    )
    return registry.upsert_model(record)


def _prepare_byte_progress(
    progress_cb: ProgressCallback,
    target_dir: Path,
    repo_id: str,
    *,
    revision: str,
    token: str | None,
    allow_patterns: Sequence[str] | str | None,
    ignore_patterns: Sequence[str] | str | None,
) -> _ByteProgress:
    """Compute expected total bytes (same allow/ignore filtering as snapshot_download)."""
    try:
        from huggingface_hub import HfApi  # type: ignore[import-not-found]

        files = _repo_file_sizes(HfApi(token=token), repo_id, revision)
    except Exception:  # noqa: BLE001 - listing is best-effort; snapshot_download reports real errors
        return _ByteProgress(progress_cb, None)
    selected = set(filter_repo_paths([f["path"] for f in files], allow_patterns, ignore_patterns))
    total = sum(int(f["size_bytes"]) for f in files if f["path"] in selected)
    baseline = _already_present_bytes(target_dir, files, selected)
    return _ByteProgress(progress_cb, total, baseline)


def format_rag_prompt(prompt: str, contexts: list[dict[str, str]]) -> str:
    """Inject offline knowledge snippets with titles/sources into a grounded prompt."""
    if not contexts:
        return prompt

    blocks: list[str] = []
    for idx, item in enumerate(contexts, start=1):
        title = str(item.get("title") or f"Excerpt {idx}").strip()
        source = str(item.get("source") or item.get("source_id") or "").strip()
        body = str(
            item.get("snippet") or item.get("content") or item.get("text") or ""
        ).strip()
        header = f"[{idx}] {title}" + (f" (source: {source})" if source else "")
        blocks.append(f"{header}\n{body}" if body else header)

    context_section = "\n\n".join(blocks)
    return (
        "Use the following offline reference excerpts to answer the question accurately. "
        "Cite the excerpt title when relevant, and say clearly if the excerpts do not "
        "contain the answer.\n\n"
        f"{context_section}\n\n"
        f"Question: {prompt}\n"
        "Answer:"
    )


def format_chat_prompt(
    history: list[dict[str, str]],
    user_message: str,
    *,
    contexts: list[dict[str, str]] | None = None,
    system_prompt: str | None = None,
) -> str:
    """Format a multi-turn offline chat prompt with optional RAG reference excerpts."""
    parts: list[str] = []
    if system_prompt:
        parts.append(f"System: {system_prompt.strip()}")
    if contexts:
        parts.append(format_rag_prompt(user_message, contexts))
        if not history:
            return "\n\n".join(parts)
        parts.pop()
        context_block = format_rag_prompt("", contexts).rsplit("Question:", 1)[0].strip()
        parts.append(context_block)

    for turn in history:
        role = str(turn.get("role", "user")).strip().capitalize()
        content = str(turn.get("content", "")).strip()
        if content:
            parts.append(f"{role}: {content}")

    parts.append(f"User: {user_message}")
    parts.append("Assistant:")
    return "\n\n".join(parts)


def _resolve_device(device: str) -> int | str:
    normalized = device.strip().lower()
    if normalized == "cpu":
        return -1
    if normalized == "cuda":
        return 0
    if normalized.startswith("cuda:"):
        return normalized
    if normalized == "auto":
        try:
            import torch  # type: ignore[import-not-found]

            return 0 if torch.cuda.is_available() else -1
        except Exception:
            return -1
    return device


def _pool_embedding(raw: Any) -> list[float]:
    """Mean-pool nested feature-extraction output into a single 1D float vector."""
    if hasattr(raw, "tolist"):
        raw = raw.tolist()
    if not isinstance(raw, list) or not raw:
        return []

    data: Any = raw
    while (
        isinstance(data, list)
        and len(data) == 1
        and isinstance(data[0], list)
        and data[0]
        and isinstance(data[0][0], list)
    ):
        data = data[0]

    if isinstance(data[0], (int, float)):
        return [float(x) for x in data]

    if isinstance(data[0], list):
        token_vecs = [
            [float(x) for x in token]
            for token in data
            if isinstance(token, list) and token
        ]
        if not token_vecs:
            return []
        dim = len(token_vecs[0])
        count = len(token_vecs)
        return [sum(vec[i] for vec in token_vecs) / count for i in range(dim)]

    return []


def _extract_qa_context(
    context: str | None,
    contexts: list[dict[str, str]] | None,
) -> str:
    if context and context.strip():
        return context.strip()
    if contexts:
        chunks = [
            str(c.get("snippet") or c.get("content") or c.get("text") or "").strip()
            for c in contexts
        ]
        joined = "\n\n".join(chunk for chunk in chunks if chunk)
        if joined:
            return joined
    raise ValueError("question-answering requires 'context' or non-empty 'contexts'.")


def _validate_local_media_input(prompt: str, task: str) -> Path:
    stripped = prompt.strip()
    if stripped.lower().startswith(("http://", "https://", "ftp://")):
        raise ModelOfflineError(
            f"Remote URLs are forbidden in offline mode for {task}: {prompt!r}"
        )
    media_path = Path(stripped)
    if not media_path.is_file():
        raise ModelOfflineError(
            f"Local input file does not exist for offline {task}: {prompt!r}"
        )
    return media_path


def run_model_offline(
    config: StorageConfig,
    registry: Registry,
    identifier: str,
    prompt: str,
    *,
    context: str | None = None,
    contexts: list[dict[str, str]] | None = None,
    candidate_labels: list[str] | None = None,
    image: str | Path | None = None,
    max_new_tokens: int | None = None,
    temperature: float = 0.2,
    device: str = "auto",
    task_override: str | None = None,
    gguf_file: str | None = None,
    gpu_layers: str = "auto",
    ctx_size: int = 4096,
    cpu_moe: bool = False,
) -> dict[str, Any]:
    """Run a locally installed Hugging Face (transformers) or GGUF (llama.cpp) model offline."""
    # Lock offline env vars BEFORE importing transformers or torch.
    apply_environment(config, offline=True)

    record = registry.get_model(identifier)
    if record is None:
        raise ModelNotFoundError(
            f"Model {identifier!r} is not installed in the local registry."
        )

    model_dir = ensure_within_root(Path(record.local_path), config.data_dir)
    if not model_dir.is_dir():
        raise ModelOfflineError(
            f"Local model directory for {record.id!r} does not exist: {model_dir}"
        )

    from openredundancy.gguf import is_gguf_model_dir, run_gguf_offline

    if gguf_file is not None or is_gguf_model_dir(model_dir):
        effective_ngl = "0" if device.strip().lower() == "cpu" else gpu_layers
        return run_gguf_offline(
            config,
            record,
            prompt,
            gguf_file=gguf_file,
            context=context,
            contexts=contexts,
            image=image,
            max_new_tokens=max_new_tokens,
            temperature=temperature,
            ctx_size=ctx_size,
            gpu_layers=effective_ngl,
            cpu_moe=cpu_moe,
        )

    effective_max_tokens = (
        int(max_new_tokens) if (max_new_tokens is not None and int(max_new_tokens) > 0) else 4096
    )

    task = task_override or record.task
    if task == "auto":
        task, _ = detect_task_from_config(model_dir)
    if task not in SUPPORTED_TASKS or task == "auto":
        raise ValueError(
            f"Unsupported task {task!r}. Expected one of: {', '.join(SUPPORTED_TASKS)}."
        )

    # Validate task-specific arguments before loading weights.
    qa_context: str | None = None
    media_path: Path | None = None
    if task == "question-answering":
        qa_context = _extract_qa_context(context, contexts)
    elif task == "zero-shot-classification":
        if not candidate_labels:
            raise ValueError(
                "zero-shot-classification requires a non-empty 'candidate_labels' list."
            )
    elif task in _MEDIA_PATH_TASKS:
        media_path = _validate_local_media_input(prompt, task)
    elif task == "image-text-to-text":
        if image is None or not str(image).strip():
            raise ValueError(
                "image-text-to-text requires a local 'image' file path alongside 'prompt'."
            )
        media_path = _validate_local_media_input(str(image), task)

    effective_prompt = prompt
    if task in {"text-generation", "text2text-generation"}:
        if contexts:
            effective_prompt = format_rag_prompt(prompt, contexts)
        elif context and context.strip():
            effective_prompt = format_rag_prompt(
                prompt, [{"title": "Context", "content": context.strip()}]
            )

    import transformers  # type: ignore[import-not-found]

    resolved_device = _resolve_device(device)
    pipe_kwargs: dict[str, Any] = {
        "task": task,
        "model": str(model_dir),
        "device": resolved_device,
        "model_kwargs": {"local_files_only": True},
    }

    tokenizer: Any = None
    if task in _TEXT_TOKENIZER_TASKS:
        tokenizer = transformers.AutoTokenizer.from_pretrained(
            str(model_dir),
            local_files_only=True,
        )
        pipe_kwargs["tokenizer"] = tokenizer

    pipe = transformers.pipeline(**pipe_kwargs)

    result: dict[str, Any] = {
        "model_id": record.id,
        "repo_id": record.repo_id,
        "task": task,
        "local_path": str(model_dir),
        "offline": True,
    }

    if task == "text-generation":
        generation_input = effective_prompt
        if getattr(tokenizer, "chat_template", None) and callable(
            getattr(tokenizer, "apply_chat_template", None)
        ):
            try:
                rendered = tokenizer.apply_chat_template(
                    [{"role": "user", "content": effective_prompt}],
                    tokenize=False,
                    add_generation_prompt=True,
                )
                if isinstance(rendered, str) and rendered:
                    generation_input = rendered
            except Exception:
                generation_input = effective_prompt

        gen_kwargs: dict[str, Any] = {
            "max_new_tokens": effective_max_tokens,
            "return_full_text": False,
        }
        if temperature > 0:
            gen_kwargs["do_sample"] = True
            gen_kwargs["temperature"] = temperature
        else:
            gen_kwargs["do_sample"] = False

        raw = pipe(generation_input, **gen_kwargs)
        first = raw[0] if isinstance(raw, list) and raw else raw
        if isinstance(first, dict):
            output_text = str(first.get("generated_text", ""))
        else:
            output_text = str(first)
        result["output"] = output_text.strip()
        result["raw"] = raw
        return result

    if task in {"text2text-generation", "summarization", "translation"}:
        raw = pipe(effective_prompt, max_new_tokens=effective_max_tokens)
        first = raw[0] if isinstance(raw, list) and raw else raw
        if isinstance(first, dict):
            output_text = str(
                first.get("generated_text")
                or first.get("summary_text")
                or first.get("translation_text")
                or ""
            )
        else:
            output_text = str(first)
        result["output"] = output_text.strip()
        result["raw"] = raw
        return result

    if task == "question-answering":
        raw = pipe(question=prompt, context=qa_context)
        if isinstance(raw, dict):
            result["output"] = str(raw.get("answer", ""))
            result["score"] = float(raw.get("score", 0.0))
        else:
            result["output"] = str(raw)
        result["raw"] = raw
        return result

    if task == "feature-extraction":
        raw = pipe(effective_prompt)
        vector = _pool_embedding(raw)
        result["vector"] = vector
        result["dimensions"] = len(vector)
        result["output"] = vector
        result["raw"] = raw
        return result

    if task == "text-classification":
        raw = pipe(effective_prompt)
        first = raw[0] if isinstance(raw, list) and raw else raw
        if isinstance(first, dict) and "label" in first:
            score = float(first.get("score", 0.0))
            result["output"] = f"{first['label']} ({score:.4f})"
        else:
            result["output"] = str(first)
        result["raw"] = raw
        return result

    if task == "zero-shot-classification":
        raw = pipe(effective_prompt, candidate_labels=list(candidate_labels or []))
        if isinstance(raw, dict) and raw.get("labels"):
            top_label = raw["labels"][0]
            top_score = float(raw["scores"][0]) if raw.get("scores") else 0.0
            result["output"] = f"{top_label} ({top_score:.4f})"
            result["labels"] = list(raw["labels"])
            result["scores"] = [float(s) for s in raw.get("scores", [])]
        else:
            result["output"] = str(raw)
        result["raw"] = raw
        return result

    if task == "automatic-speech-recognition":
        assert media_path is not None
        raw = pipe(str(media_path))
        if isinstance(raw, dict):
            result["output"] = str(raw.get("text", "")).strip()
        else:
            result["output"] = str(raw).strip()
        result["raw"] = raw
        return result

    if task == "image-to-text":
        assert media_path is not None
        raw = pipe(str(media_path))
        first = raw[0] if isinstance(raw, list) and raw else raw
        if isinstance(first, dict):
            output_text = str(first.get("generated_text", "")).strip()
        else:
            output_text = str(first).strip()
        result["output"] = output_text
        result["raw"] = raw
        return result

    if task == "image-text-to-text":
        assert media_path is not None
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "image", "path": str(media_path)},
                    {"type": "text", "text": effective_prompt},
                ],
            }
        ]
        raw = pipe(text=messages, max_new_tokens=effective_max_tokens, return_full_text=False)
        first = raw[0] if isinstance(raw, list) and raw else raw
        if isinstance(first, dict):
            generated = first.get("generated_text", "")
            if isinstance(generated, list) and generated:
                last = generated[-1]
                output_text = (
                    str(last.get("content", "")) if isinstance(last, dict) else str(last)
                )
            else:
                output_text = str(generated)
        else:
            output_text = str(first)
        result["output"] = output_text.strip()
        result["raw"] = raw
        return result

    raise ValueError(f"Unhandled task: {task!r}")  # pragma: no cover


def remove_model(
    config: StorageConfig,
    registry: Registry,
    identifier: str,
    *,
    delete_files: bool = True,
) -> ModelRecord:
    """Remove a model from the registry and optionally delete its local files in the data root."""
    record = registry.get_model(identifier)
    if record is None:
        raise ModelNotFoundError(
            f"Model {identifier!r} is not installed in the local registry."
        )

    if delete_files:
        local_path = ensure_within_root(Path(record.local_path), config.data_dir)
        models_root = config.models_dir.resolve()
        if local_path.exists():
            if local_path == models_root or models_root not in local_path.parents:
                raise StorageLocationError(
                    f"Refusing to delete model path outside {models_root}: {local_path}"
                )
            shutil.rmtree(local_path)

    registry.remove_model(record.id)
    return record
