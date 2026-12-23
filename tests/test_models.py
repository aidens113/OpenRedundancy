"""Unit tests for openredundancy.models (task detection, mocked downloads, offline lock, RAG)."""

from __future__ import annotations

import json
import os
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from openredundancy.config import StorageConfig, StorageLocationError, is_within_root
from openredundancy.models import (
    MODEL_CATALOG,
    SUPPORTED_TASKS,
    ModelNotFoundError,
    ModelOfflineError,
    detect_task_from_config,
    download_model,
    expected_download_bytes,
    filter_repo_paths,
    format_chat_prompt,
    format_rag_prompt,
    get_catalog_entry,
    list_catalog,
    list_hub_files,
    remove_model,
    resolve_model_repo_id,
    run_model_offline,
    search_hub_models,
)
from openredundancy.registry import ModelRecord, Registry


def test_supported_tasks_and_catalog_coverage() -> None:
    required_tasks = {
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
    }
    assert required_tasks.issubset(set(SUPPORTED_TASKS))

    catalog_tasks = {entry.task for entry in MODEL_CATALOG}
    assert "text-generation" in catalog_tasks
    assert "image-text-to-text" in catalog_tasks
    assert "question-answering" in catalog_tasks
    assert "feature-extraction" in catalog_tasks
    assert "automatic-speech-recognition" in catalog_tasks
    assert "translation" in catalog_tasks

    vram_tiers = {entry.vram_tier for entry in MODEL_CATALOG}
    assert "tiny/cpu" in vram_tiers
    assert "rtx-3060-12gb" in vram_tiers

    assert len(list_catalog("translation")) >= 1
    assert len(list_catalog(vram_tier="rtx-3060-12gb")) >= 1
    assert get_catalog_entry("qwen3-4b") is not None
    assert get_catalog_entry("Qwen/Qwen3-4B") is not None
    assert get_catalog_entry("nonexistent-model") is None


@pytest.mark.parametrize(
    ("cfg_json", "expected_task", "expected_archs"),
    [
        (
            {"architectures": ["Qwen2ForCausalLM"], "model_type": "qwen2"},
            "text-generation",
            ["Qwen2ForCausalLM"],
        ),
        (
            {"architectures": ["T5ForConditionalGeneration"], "model_type": "t5"},
            "text2text-generation",
            ["T5ForConditionalGeneration"],
        ),
        (
            {
                "architectures": ["BartForConditionalGeneration"],
                "model_type": "bart",
                "task_specific_params": {"summarization": {"max_length": 142}},
            },
            "summarization",
            ["BartForConditionalGeneration"],
        ),
        (
            {"architectures": ["MarianMTModel"], "model_type": "marian"},
            "translation",
            ["MarianMTModel"],
        ),
        (
            {"architectures": ["RobertaForQuestionAnswering"], "model_type": "roberta"},
            "question-answering",
            ["RobertaForQuestionAnswering"],
        ),
        (
            {"architectures": ["Qwen3VLForConditionalGeneration"], "model_type": "qwen3_vl"},
            "image-text-to-text",
            ["Qwen3VLForConditionalGeneration"],
        ),
        (
            {"architectures": ["Idefics3ForConditionalGeneration"], "model_type": "smolvlm"},
            "image-text-to-text",
            ["Idefics3ForConditionalGeneration"],
        ),
        (
            {
                "architectures": ["ModernBertForSequenceClassification"],
                "model_type": "modernbert",
                "id2label": {"0": "entailment", "1": "not_entailment"},
            },
            "zero-shot-classification",
            ["ModernBertForSequenceClassification"],
        ),
        (
            {"architectures": ["BertModel"], "model_type": "bert"},
            "feature-extraction",
            ["BertModel"],
        ),
        (
            {"architectures": ["WhisperForConditionalGeneration"], "model_type": "whisper"},
            "automatic-speech-recognition",
            ["WhisperForConditionalGeneration"],
        ),
        (
            {
                "architectures": ["DistilBertForSequenceClassification"],
                "model_type": "distilbert",
                "id2label": {"0": "NEGATIVE", "1": "POSITIVE"},
            },
            "text-classification",
            ["DistilBertForSequenceClassification"],
        ),
        (
            {
                "architectures": ["BartForSequenceClassification"],
                "model_type": "bart",
                "id2label": {"0": "contradiction", "1": "neutral", "2": "entailment"},
            },
            "zero-shot-classification",
            ["BartForSequenceClassification"],
        ),
        (
            {"architectures": ["BlipForConditionalGeneration"], "model_type": "blip"},
            "image-to-text",
            ["BlipForConditionalGeneration"],
        ),
    ],
)
def test_detect_task_from_config(
    tmp_path: Path,
    cfg_json: dict[str, Any],
    expected_task: str,
    expected_archs: list[str],
) -> None:
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(json.dumps(cfg_json), encoding="utf-8")

    task, archs = detect_task_from_config(model_dir)
    assert task == expected_task
    assert archs == expected_archs


def test_detect_task_from_config_missing_or_corrupt(tmp_path: Path) -> None:
    assert detect_task_from_config(tmp_path / "missing") == ("text-generation", [])

    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "config.json").write_text("{not-json", encoding="utf-8")
    assert detect_task_from_config(broken) == ("text-generation", [])


def test_download_model_stays_inside_data_root_and_no_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every download target must resolve inside the configured (temporary) data root.
    data_root = tmp_path / "data"
    cfg = StorageConfig(data_dir=data_root)
    reg = Registry(tmp_path / "registry.json")

    ensured = {"called": False}
    monkeypatch.setattr(
        StorageConfig,
        "ensure_directories",
        lambda self: ensured.__setitem__("called", True),
    )

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")

    captured: dict[str, Any] = {}

    def fake_snapshot_download(**kwargs: Any) -> str:
        captured["kwargs"] = kwargs
        captured["hf_home"] = os.environ.get("HF_HOME")
        captured["hf_hub_offline"] = os.environ.get("HF_HUB_OFFLINE")
        return str(kwargs["local_dir"])

    fake_hf = types.ModuleType("huggingface_hub")
    fake_hf.snapshot_download = fake_snapshot_download  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf)

    record = download_model(
        cfg,
        reg,
        "Qwen/Qwen2.5-3B-Instruct",
        task="text-generation",
        revision="v1.0",
        token="hf_test_token",
        allow_patterns=["*.safetensors", "*.json"],
        notes="emergency llm",
    )

    assert ensured["called"] is True
    assert is_within_root(captured["kwargs"]["local_dir"], data_root)
    assert "local_dir_use_symlinks" not in captured["kwargs"]
    assert captured["kwargs"]["revision"] == "v1.0"
    assert captured["kwargs"]["token"] == "hf_test_token"
    assert captured["kwargs"]["allow_patterns"] == ["*.safetensors", "*.json"]
    assert captured["hf_home"] == str(cfg.hf_home)
    assert captured["hf_hub_offline"] is None

    assert record.id == "qwen--qwen2.5-3b-instruct"
    assert is_within_root(record.local_path, cfg.models_dir)
    assert record.task == "text-generation"
    assert record.notes == "emergency llm"
    assert reg.get_model("Qwen/Qwen2.5-3B-Instruct") is not None


def test_download_model_auto_detects_task_and_measures_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data")
    reg = Registry(cfg.registry_path)

    def fake_snapshot_download(**kwargs: Any) -> str:
        dest = Path(kwargs["local_dir"])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "config.json").write_text(
            json.dumps({"architectures": ["BertModel"], "model_type": "bert"}),
            encoding="utf-8",
        )
        (dest / "model.safetensors").write_bytes(b"0" * 512)
        return str(dest)

    fake_hf = types.ModuleType("huggingface_hub")
    fake_hf.snapshot_download = fake_snapshot_download  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf)

    record = download_model(cfg, reg, "BAAI/bge-small-en-v1.5", task="auto")
    assert record.task == "feature-extraction"
    assert record.architectures == ["BertModel"]
    assert record.size_bytes > 512


def test_format_rag_prompt() -> None:
    assert format_rag_prompt("How to purify water?", []) == "How to purify water?"

    formatted = format_rag_prompt(
        "How long should water boil?",
        [
            {
                "title": "Water Purification",
                "source": "simplewiki",
                "snippet": "Bring water to a rolling boil for at least 1 minute.",
            },
            {
                "title": "Altitude Note",
                "source_id": "survival-guide",
                "content": "Boil for 3 minutes above 2,000 meters.",
            },
        ],
    )
    assert "[1] Water Purification (source: simplewiki)" in formatted
    assert "Bring water to a rolling boil for at least 1 minute." in formatted
    assert "[2] Altitude Note (source: survival-guide)" in formatted
    assert "Question: How long should water boil?" in formatted


def _install_fake_model(
    tmp_path: Path,
    *,
    model_id: str,
    repo_id: str,
    task: str,
) -> tuple[StorageConfig, Registry, Path]:
    cfg = StorageConfig(data_dir=tmp_path / "data")
    cfg.ensure_directories()
    reg = Registry(cfg.registry_path)
    model_dir = cfg.model_path(model_id)
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "config.json").write_text(json.dumps({"model_type": "test"}), encoding="utf-8")
    reg.upsert_model(
        ModelRecord(
            id=model_id,
            repo_id=repo_id,
            task=task,
            local_path=str(model_dir),
        )
    )
    return cfg, reg, model_dir


def _make_fake_transformers(
    monkeypatch: pytest.MonkeyPatch,
    pipe_handler: Any,
    *,
    with_chat_template: bool = False,
) -> dict[str, Any]:
    calls: dict[str, Any] = {"tokenizer": [], "pipeline": [], "pipe_calls": []}

    class FakeTokenizer:
        chat_template = "chat" if with_chat_template else None

        @classmethod
        def from_pretrained(cls, path: str, **kwargs: Any) -> FakeTokenizer:
            calls["tokenizer"].append(
                {
                    "path": path,
                    "kwargs": kwargs,
                    "hf_hub_offline": os.environ.get("HF_HUB_OFFLINE"),
                    "transformers_offline": os.environ.get("TRANSFORMERS_OFFLINE"),
                    "hf_datasets_offline": os.environ.get("HF_DATASETS_OFFLINE"),
                }
            )
            return cls()

        def apply_chat_template(
            self,
            messages: list[dict[str, str]],
            *,
            tokenize: bool = False,
            add_generation_prompt: bool = True,
        ) -> str:
            return f"<chat>{messages[0]['content']}</chat>"

    def fake_pipeline(**kwargs: Any) -> Any:
        calls["pipeline"].append(
            {
                "kwargs": kwargs,
                "hf_hub_offline": os.environ.get("HF_HUB_OFFLINE"),
                "transformers_offline": os.environ.get("TRANSFORMERS_OFFLINE"),
                "hf_datasets_offline": os.environ.get("HF_DATASETS_OFFLINE"),
            }
        )

        def _runner(*args: Any, **run_kwargs: Any) -> Any:
            calls["pipe_calls"].append({"args": args, "kwargs": run_kwargs})
            return pipe_handler(*args, **run_kwargs)

        return _runner

    fake_tf = types.ModuleType("transformers")
    fake_tf.AutoTokenizer = FakeTokenizer  # type: ignore[attr-defined]
    fake_tf.pipeline = fake_pipeline  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)
    return calls


def test_run_model_offline_enforces_hard_offline_lock_and_rag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    monkeypatch.delenv("HF_DATASETS_OFFLINE", raising=False)

    cfg, reg, _ = _install_fake_model(
        tmp_path,
        model_id="qwen-test",
        repo_id="Qwen/Qwen2.5-3B-Instruct",
        task="text-generation",
    )
    calls = _make_fake_transformers(
        monkeypatch,
        lambda text, **kw: [{"generated_text": f"Answered: {text[:20]}"}],
        with_chat_template=True,
    )

    result = run_model_offline(
        cfg,
        reg,
        "qwen-test",
        "How to filter water?",
        contexts=[{"title": "Water", "source": "wiki", "snippet": "Use sand and charcoal."}],
        max_new_tokens=64,
        temperature=0.0,
        device="cpu",
    )

    assert result["offline"] is True
    assert result["task"] == "text-generation"
    assert result["output"].startswith("Answered:")

    # Verify env locks were set BEFORE loading tokenizer and pipeline
    tok_call = calls["tokenizer"][0]
    assert tok_call["hf_hub_offline"] == "1"
    assert tok_call["transformers_offline"] == "1"
    assert tok_call["hf_datasets_offline"] == "1"
    assert tok_call["kwargs"]["local_files_only"] is True

    pipe_call = calls["pipeline"][0]
    assert pipe_call["hf_hub_offline"] == "1"
    assert pipe_call["transformers_offline"] == "1"
    assert pipe_call["kwargs"]["model_kwargs"] == {"local_files_only": True}
    assert pipe_call["kwargs"]["device"] == -1

    # Verify RAG snippet and chat template reached the pipeline
    invoked_prompt = calls["pipe_calls"][0]["args"][0]
    assert "<chat>" in invoked_prompt
    assert "Use sand and charcoal." in invoked_prompt
    assert calls["pipe_calls"][0]["kwargs"]["do_sample"] is False


def test_run_model_offline_qa_embeddings_zeroshot_asr_and_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Question answering
    cfg, reg, _ = _install_fake_model(
        tmp_path, model_id="qa-model", repo_id="deepset/roberta-qa", task="question-answering"
    )
    _make_fake_transformers(
        monkeypatch, lambda **kw: {"answer": "1 minute", "score": 0.97}
    )
    qa_res = run_model_offline(
        cfg, reg, "qa-model", "How long?", context="Boil water for 1 minute.", device="cpu"
    )
    assert qa_res["output"] == "1 minute"
    assert qa_res["score"] == pytest.approx(0.97)

    with pytest.raises(ValueError, match="context"):
        run_model_offline(cfg, reg, "qa-model", "How long?", device="cpu")

    # 2. Embeddings (feature-extraction) with 3D token output -> mean pooled 1D vector
    cfg2, reg2, _ = _install_fake_model(
        tmp_path / "emb",
        model_id="emb-model",
        repo_id="BAAI/bge-small-en-v1.5",
        task="feature-extraction",
    )
    _make_fake_transformers(
        monkeypatch, lambda text: [[[1.0, 3.0, 5.0], [3.0, 5.0, 7.0]]]
    )
    emb_res = run_model_offline(cfg2, reg2, "emb-model", "emergency radio", device="cpu")
    assert emb_res["dimensions"] == 3
    assert emb_res["vector"] == pytest.approx([2.0, 4.0, 6.0])

    # 3. Zero-shot classification
    cfg3, reg3, _ = _install_fake_model(
        tmp_path / "zs",
        model_id="zs-model",
        repo_id="facebook/bart-large-mnli",
        task="zero-shot-classification",
    )
    _make_fake_transformers(
        monkeypatch,
        lambda text, candidate_labels: {
            "labels": ["medical", "shelter"],
            "scores": [0.91, 0.09],
        },
    )
    zs_res = run_model_offline(
        cfg3,
        reg3,
        "zs-model",
        "Treating a burn wound",
        candidate_labels=["medical", "shelter"],
        device="cpu",
    )
    assert "medical" in zs_res["output"]
    assert zs_res["labels"] == ["medical", "shelter"]

    with pytest.raises(ValueError, match="candidate_labels"):
        run_model_offline(cfg3, reg3, "zs-model", "Treating a burn", device="cpu")

    # 4. ASR with local file path & rejection of URLs / missing files
    cfg4, reg4, _ = _install_fake_model(
        tmp_path / "asr",
        model_id="whisper",
        repo_id="openai/whisper-small",
        task="automatic-speech-recognition",
    )
    audio_file = tmp_path / "radio.wav"
    audio_file.write_bytes(b"RIFFfakewav")
    asr_calls = _make_fake_transformers(
        monkeypatch, lambda path: {"text": "Weather alert issued."}
    )
    asr_res = run_model_offline(cfg4, reg4, "whisper", str(audio_file), device="cpu")
    assert asr_res["output"] == "Weather alert issued."
    assert asr_calls["pipeline"][0]["kwargs"]["model_kwargs"] == {"local_files_only": True}

    with pytest.raises(ModelOfflineError, match="Remote URLs"):
        run_model_offline(cfg4, reg4, "whisper", "https://example.com/a.wav", device="cpu")
    with pytest.raises(ModelOfflineError, match="does not exist"):
        run_model_offline(cfg4, reg4, "whisper", str(tmp_path / "missing.wav"), device="cpu")

    # 5. Image-to-text with local image file
    cfg5, reg5, _ = _install_fake_model(
        tmp_path / "img",
        model_id="blip",
        repo_id="Salesforce/blip-image-captioning-base",
        task="image-to-text",
    )
    img_file = tmp_path / "map.png"
    img_file.write_bytes(b"\x89PNGfake")
    _make_fake_transformers(
        monkeypatch, lambda path: [{"generated_text": "a topographic map"}]
    )
    img_res = run_model_offline(cfg5, reg5, "blip", str(img_file), device="cpu")
    assert img_res["output"] == "a topographic map"


def test_run_model_offline_errors_on_missing_registry_or_files(
    tmp_path: Path,
) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data")
    reg = Registry(cfg.registry_path)

    with pytest.raises(ModelNotFoundError):
        run_model_offline(cfg, reg, "nonexistent", "hello")

    reg.upsert_model(
        ModelRecord(
            id="ghost",
            repo_id="org/ghost",
            task="text-generation",
            local_path=str(cfg.model_path("ghost")),
        )
    )
    with pytest.raises(ModelOfflineError, match="does not exist"):
        run_model_offline(cfg, reg, "ghost", "hello")


def test_remove_model_with_and_without_file_deletion(tmp_path: Path) -> None:
    cfg, reg, model_dir = _install_fake_model(
        tmp_path,
        model_id="tiny-llm",
        repo_id="HuggingFaceTB/SmolLM2-360M-Instruct",
        task="text-generation",
    )
    assert model_dir.is_dir()

    # Keep files
    removed = remove_model(cfg, reg, "tiny-llm", delete_files=False)
    assert removed.id == "tiny-llm"
    assert reg.get_model("tiny-llm") is None
    assert model_dir.is_dir()

    # Re-register and delete files
    reg.upsert_model(removed)
    remove_model(cfg, reg, "HuggingFaceTB/SmolLM2-360M-Instruct", delete_files=True)
    assert reg.get_model("tiny-llm") is None
    assert not model_dir.exists()

    with pytest.raises(ModelNotFoundError):
        remove_model(cfg, reg, "tiny-llm")

    # Refuse to delete path outside models_dir
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    reg.upsert_model(
        ModelRecord(
            id="escaped",
            repo_id="org/escaped",
            task="text-generation",
            local_path=str(outside),
        )
    )
    with pytest.raises(StorageLocationError):
        remove_model(cfg, reg, "escaped", delete_files=True)
    assert outside.is_dir()


def test_download_model_validation_and_custom_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data")
    reg = Registry(cfg.registry_path)

    with pytest.raises(ValueError, match="repo_id"):
        download_model(cfg, reg, "   ")
    with pytest.raises(ValueError, match="Unsupported task"):
        download_model(cfg, reg, "org/model", task="not-a-real-task")

    seen: dict[str, Any] = {}

    def fake_snapshot_download(**kwargs: Any) -> str:
        seen.update(kwargs)
        Path(kwargs["local_dir"]).mkdir(parents=True, exist_ok=True)
        return str(kwargs["local_dir"])

    fake_hf = types.ModuleType("huggingface_hub")
    fake_hf.snapshot_download = fake_snapshot_download  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf)

    rec = download_model(
        cfg,
        reg,
        "Helsinki-NLP/opus-mt-en-es",
        task="translation",
        name="en-to-es",
        ignore_patterns=["*.msgpack"],
    )
    assert rec.id == "en-to-es"
    assert seen["ignore_patterns"] == ["*.msgpack"]


def test_run_model_offline_seq2seq_classification_and_chat_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, reg, _ = _install_fake_model(
        tmp_path,
        model_id="t5-model",
        repo_id="google/flan-t5-base",
        task="text2text-generation",
    )
    _make_fake_transformers(
        monkeypatch, lambda text, **kw: [{"generated_text": "Boil for 1 min."}]
    )
    res_t2t = run_model_offline(
        cfg, reg, "t5-model", "Summarize water boiling", context="Boil water 1 min.", device="cpu"
    )
    assert res_t2t["output"] == "Boil for 1 min."

    # Summarization via task_override
    _make_fake_transformers(
        monkeypatch, lambda text, **kw: [{"summary_text": "Short summary."}]
    )
    res_sum = run_model_offline(
        cfg, reg, "t5-model", "Long article text...", task_override="summarization", device="cpu"
    )
    assert res_sum["task"] == "summarization"
    assert res_sum["output"] == "Short summary."

    # Translation via task_override
    _make_fake_transformers(
        monkeypatch, lambda text, **kw: [{"translation_text": "Agua potable"}]
    )
    res_tr = run_model_offline(
        cfg, reg, "t5-model", "Drinking water", task_override="translation", device="cpu"
    )
    assert res_tr["output"] == "Agua potable"

    # Text classification via task_override
    _make_fake_transformers(
        monkeypatch, lambda text: [{"label": "URGENT", "score": 0.9876}]
    )
    res_cls = run_model_offline(
        cfg, reg, "t5-model", "Flood warning", task_override="text-classification", device="cpu"
    )
    assert "URGENT" in res_cls["output"]

    chat_prompt = format_chat_prompt(
        [{"role": "user", "content": "Hi"}, {"role": "assistant", "content": "Hello"}],
        "How do I treat hypothermia?",
        contexts=[{"title": "Hypothermia", "source": "first-aid", "snippet": "Warm gradually."}],
        system_prompt="You are an offline emergency assistant.",
    )
    assert "System: You are an offline emergency assistant." in chat_prompt
    assert "[1] Hypothermia (source: first-aid)" in chat_prompt
    assert "User: Hi" in chat_prompt
    assert "Assistant: Hello" in chat_prompt
    assert "User: How do I treat hypothermia?" in chat_prompt


def test_resolve_model_repo_id_supports_keys_urls_and_raw_ids() -> None:
    assert resolve_model_repo_id("qwen3-4b") == ("Qwen/Qwen3-4B", "text-generation")
    assert resolve_model_repo_id("https://huggingface.co/Qwen/Qwen3-4B") == (
        "Qwen/Qwen3-4B",
        None,
    )
    whisper_url = "https://huggingface.co/openai/whisper-large-v3-turbo/tree/main"
    assert resolve_model_repo_id(whisper_url) == (
        "openai/whisper-large-v3-turbo",
        None,
    )
    assert resolve_model_repo_id("any-org/any-custom-model") == ("any-org/any-custom-model", None)

    with pytest.raises(ValueError, match="empty"):
        resolve_model_repo_id("   ")


def test_search_hub_models_queries_hf_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data")
    captured: dict[str, Any] = {}

    class _FakeModelInfo:
        def __init__(self, repo_id: str, tag: str, downloads: int, likes: int, gated: bool) -> None:
            self.id = repo_id
            self.pipeline_tag = tag
            self.downloads = downloads
            self.likes = likes
            self.gated = gated

    class _FakeHfApi:
        def __init__(self, token: str | None = None) -> None:
            captured["token"] = token

        def list_models(self, **kwargs: Any) -> list[_FakeModelInfo]:
            captured["kwargs"] = kwargs
            return [
                _FakeModelInfo("Qwen/Qwen3-4B", "text-generation", 123456, 789, False),
                _FakeModelInfo("google/gemma-3-4b-it", "image-text-to-text", 99999, 500, True),
            ]

    fake_hub = types.ModuleType("huggingface_hub")
    fake_hub.HfApi = _FakeHfApi  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hub)

    hits = search_hub_models(cfg, "qwen3", task="text-generation", limit=5)
    assert len(hits) == 2
    assert hits[0]["repo_id"] == "Qwen/Qwen3-4B"
    assert hits[0]["gated"] is False
    assert hits[1]["gated"] is True
    assert captured["kwargs"]["search"] == "qwen3"
    assert captured["kwargs"]["filter"] == ["transformers", "text-generation"]
    assert captured["kwargs"]["limit"] == 5


def test_run_model_offline_image_text_to_text_vlm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data")
    cfg.ensure_directories()
    reg = Registry(cfg.registry_path)

    model_dir = cfg.model_path("qwen--qwen3-vl-4b")
    model_dir.mkdir(parents=True, exist_ok=True)
    reg.upsert_model(
        ModelRecord(
            id="qwen--qwen3-vl-4b",
            repo_id="Qwen/Qwen3-VL-4B-Instruct",
            task="image-text-to-text",
            local_path=str(model_dir),
        )
    )

    local_img = tmp_path / "diagram.png"
    local_img.write_bytes(b"\x89PNG\r\n\x1a\n")

    captured: dict[str, Any] = {}

    def _fake_vlm_pipe(**kwargs: Any) -> list[dict[str, Any]]:
        captured["kwargs"] = kwargs
        return [{"generated_text": [{"role": "assistant", "content": "A solar circuit diagram."}]}]

    _make_fake_transformers(monkeypatch, _fake_vlm_pipe)

    res = run_model_offline(
        cfg,
        reg,
        "qwen--qwen3-vl-4b",
        "Describe this diagram",
        image=local_img,
        device="cpu",
    )
    assert res["offline"] is True
    assert res["task"] == "image-text-to-text"
    assert res["output"] == "A solar circuit diagram."
    assert captured["kwargs"]["text"][0]["content"][0]["path"] == str(local_img)

    with pytest.raises(ModelOfflineError, match="Remote URLs"):
        run_model_offline(
            cfg,
            reg,
            "qwen--qwen3-vl-4b",
            "Describe this",
            image="https://example.com/pic.png",
            device="cpu",
        )


def test_list_hub_files_filters_and_sorts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data")

    class _FakeEntry:
        def __init__(self, path: str, size: int | None) -> None:
            self.path = path
            self.size = size

    class _FakeHfApi:
        def __init__(self, token: str | None = None) -> None:
            self.token = token

        def list_repo_tree(self, **kwargs: Any) -> list[_FakeEntry]:
            return [
                _FakeEntry("folder", None),
                _FakeEntry("Q8_0/model-00001.gguf", 10_000_000),
                _FakeEntry("Q4_K_M/model.gguf", 5_000_000),
                _FakeEntry("README.md", 1200),
            ]

    fake_hub = types.ModuleType("huggingface_hub")
    fake_hub.HfApi = _FakeHfApi  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hub)

    all_files = list_hub_files(cfg, "demo/repo")
    assert [f["path"] for f in all_files] == [
        "Q4_K_M/model.gguf",
        "Q8_0/model-00001.gguf",
        "README.md",
    ]
    q8_only = list_hub_files(cfg, "demo/repo", pattern="*Q8_0*")
    assert [f["path"] for f in q8_only] == ["Q8_0/model-00001.gguf"]




_REPO_FILES = [
    {"path": "config.json", "size_bytes": 1_000},
    {"path": "README.md", "size_bytes": 500},
    {"path": "Q8_0/model-00001-of-00002.gguf", "size_bytes": 40_000},
    {"path": "Q8_0/model-00002-of-00002.gguf", "size_bytes": 30_000},
    {"path": "Q4_K_M/model.gguf", "size_bytes": 20_000},
    {"path": "pytorch_model.bin", "size_bytes": 90_000},
]


def test_expected_download_bytes_applies_allow_and_ignore_filters() -> None:
    assert expected_download_bytes(_REPO_FILES) == 181_500
    assert expected_download_bytes(_REPO_FILES, allow_patterns=["*Q8_0*"]) == 70_000
    assert expected_download_bytes(_REPO_FILES, allow_patterns="Q4_K_M/") == 20_000
    assert expected_download_bytes(_REPO_FILES, ignore_patterns=["*.bin", "*.gguf"]) == 1_500
    assert (
        expected_download_bytes(
            _REPO_FILES, allow_patterns=["*.gguf", "*.json"], ignore_patterns=["Q4_K_M/*"]
        )
        == 71_000
    )
    assert filter_repo_paths(["a.bin", "b.json"], ignore_patterns="*.bin") == ["b.json"]


def test_download_model_reports_monotonic_byte_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib

    import huggingface_hub

    # `huggingface_hub.utils.tqdm` the attribute is the class; fetch the submodule itself.
    hub_tqdm_module = importlib.import_module("huggingface_hub.utils.tqdm")

    cfg = StorageConfig(data_dir=tmp_path / "data")
    reg = Registry(cfg.registry_path)
    original_tqdm = hub_tqdm_module.tqdm

    class _FakeEntry:
        def __init__(self, path: str, size: int) -> None:
            self.path = path
            self.size = size

    class _FakeHfApi:
        def __init__(self, token: str | None = None) -> None:
            self.token = token

        def list_repo_tree(self, **kwargs: Any) -> list[_FakeEntry]:
            return [_FakeEntry(f["path"], f["size_bytes"]) for f in _REPO_FILES]

    captured: dict[str, Any] = {}

    def fake_snapshot_download(**kwargs: Any) -> str:
        captured["kwargs"] = kwargs
        # Exercise the real per-file bar factory used by http_get/xet_get (no network).
        for name, size in (
            ("Q8_0/model-00001-of-00002.gguf", 40_000),
            ("Q8_0/model-00002-of-00002.gguf", 30_000),
        ):
            with hub_tqdm_module._get_progress_bar_context(
                desc=name, log_level=20, total=size, name="huggingface_hub.xet_get"
            ) as bar:
                for _ in range(size // 10_000):
                    bar.update(10_000.0)  # hf_xet reports float byte increments
                bar.update(0)
        dest = Path(kwargs["local_dir"])
        (dest / "config.json").write_text(json.dumps({"model_type": "llama"}), encoding="utf-8")
        return str(dest)

    monkeypatch.setattr(huggingface_hub, "HfApi", _FakeHfApi)
    monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot_download)

    events: list[tuple[int, int | None]] = []
    download_model(
        cfg,
        reg,
        "demo/gguf",
        allow_patterns=["*Q8_0*"],
        progress_cb=lambda done, total: events.append((done, total)),
    )

    assert hub_tqdm_module.tqdm is original_tqdm  # patch is always restored
    assert "tqdm_class" in captured["kwargs"]  # whole-file "Fetching N files" bar is hidden
    assert events, "progress callback was never called"
    assert all(total == 70_000 for _, total in events)
    done_values = [done for done, _ in events]
    assert done_values == sorted(done_values)
    assert done_values[0] == 0
    assert 0 < done_values[1] < 70_000  # intermediate byte-level updates, not whole files
    assert done_values[-1] == 70_000


def test_download_model_progress_without_repo_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import huggingface_hub

    cfg = StorageConfig(data_dir=tmp_path / "data")
    reg = Registry(cfg.registry_path)

    class _BrokenHfApi:
        def __init__(self, token: str | None = None) -> None:
            pass

        def list_repo_tree(self, **kwargs: Any) -> list[Any]:
            raise RuntimeError("listing unavailable")

    monkeypatch.setattr(huggingface_hub, "HfApi", _BrokenHfApi)
    monkeypatch.setattr(
        huggingface_hub, "snapshot_download", lambda **kwargs: str(kwargs["local_dir"])
    )

    events: list[tuple[int, int | None]] = []
    download_model(cfg, reg, "demo/x", progress_cb=lambda d, t: events.append((d, t)))
    assert events and all(total is None for _, total in events)


def test_download_model_progress_counts_already_present_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import huggingface_hub

    cfg = StorageConfig(data_dir=tmp_path / "data")
    reg = Registry(cfg.registry_path)
    target = cfg.model_path("demo--gguf")
    (target / "Q8_0").mkdir(parents=True)
    (target / "Q8_0" / "model-00001-of-00002.gguf").write_bytes(b"0" * 40_000)

    class _FakeEntry:
        def __init__(self, path: str, size: int) -> None:
            self.path = path
            self.size = size

    class _FakeHfApi:
        def __init__(self, token: str | None = None) -> None:
            pass

        def list_repo_tree(self, **kwargs: Any) -> list[_FakeEntry]:
            return [_FakeEntry(f["path"], f["size_bytes"]) for f in _REPO_FILES]

    monkeypatch.setattr(huggingface_hub, "HfApi", _FakeHfApi)
    monkeypatch.setattr(
        huggingface_hub, "snapshot_download", lambda **kwargs: str(kwargs["local_dir"])
    )

    events: list[tuple[int, int | None]] = []
    download_model(
        cfg,
        reg,
        "demo/gguf",
        allow_patterns=["*Q8_0*"],
        progress_cb=lambda d, t: events.append((d, t)),
    )
    assert events[0] == (40_000, 70_000)
    assert events[-1] == (70_000, 70_000)
