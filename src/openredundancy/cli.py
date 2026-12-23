"""Typer + Rich CLI for OpenRedundancy (`openredundancy` / `ored`)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape as rich_escape
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TaskProgressColumn,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.table import Table

from openredundancy import __version__
from openredundancy.config import (
    StorageConfig,
    StorageLocationError,
    load_storage_config,
    run_doctor,
)
from openredundancy.gguf import (
    GgufError,
    discover_gguf_models,
    find_llama_cpp_binary,
    get_llama_cpp_version,
    install_llama_cpp_runtime,
    installed_llama_cpp_backends,
    is_gguf_model_dir,
)
from openredundancy.knowledge import (
    KNOWLEDGE_CATALOG,
    KnowledgeError,
    KnowledgeNotFoundError,
    download_url_source,
    download_wikipedia,
    get_document,
    ingest_local_path,
    remove_knowledge,
    search_knowledge,
)
from openredundancy.models import (
    ModelNotFoundError,
    ModelOfflineError,
    download_model,
    list_catalog,
    list_hub_files,
    remove_model,
    resolve_model_repo_id,
    run_model_offline,
    search_hub_models,
)
from openredundancy.registry import Registry
from openredundancy.wizard import DEFAULT_SYSTEM_PROMPT, OfflineWizard

console = Console()
err_console = Console(stderr=True)

app = typer.Typer(
    name="openredundancy",
    help=(
        "Offline emergency-preparedness AI models (Hugging Face transformers) "
        "and local knowledge (Wikipedia/FTS5) CLI strictly stored in the local data root."
    ),
    no_args_is_help=True,
)
models_app = typer.Typer(
    help="Download Hugging Face models into the data root and run them strictly offline.",
    no_args_is_help=True,
)
knowledge_app = typer.Typer(
    help="Download, ingest, index, and search offline Wikipedia and local knowledge.",
    no_args_is_help=True,
)
runtime_app = typer.Typer(
    help="Inspect or install offline inference runtimes (llama.cpp for GGUF) into the data root.",
    no_args_is_help=True,
)
app.add_typer(models_app, name="models")
app.add_typer(knowledge_app, name="knowledge")
app.add_typer(runtime_app, name="runtime")


def _format_bytes(size_bytes: int) -> str:
    value = float(max(0, size_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{size_bytes} B"


def _resolve_context(ctx: typer.Context) -> tuple[StorageConfig, Registry]:
    data_dir: Path | None = None
    if isinstance(ctx.obj, dict):
        data_dir = ctx.obj.get("data_dir")
    try:
        config = load_storage_config(data_dir)
    except StorageLocationError as exc:
        err_console.print(f"[bold red]Storage error:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc
    return config, Registry(config.registry_path)


def _fail(message: str, code: int = 1) -> None:
    err_console.print(f"[bold red]Error:[/bold red] {message}")
    raise typer.Exit(code=code)


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"openredundancy {__version__}")
        raise typer.Exit(code=0)


@app.callback()
def _root_callback(
    ctx: typer.Context,
    data_dir: Path | None = typer.Option(
        None,
        "--data-dir",
        help="Override storage root (all models, caches, and indexes live under it).",
    ),
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        help="Show OpenRedundancy version and exit.",
        is_eager=True,
    ),
) -> None:
    del version
    ctx.obj = {"data_dir": data_dir}


# --- Top-level Commands -------------------------------------------------------


@app.command("status")
def status_cmd(ctx: typer.Context) -> None:
    """Show data-root storage location, free space, and installed offline inventory."""
    config, registry = _resolve_context(ctx)
    doctor_info = run_doctor(config)
    models = registry.list_models()
    knowledge_sources = registry.list_knowledge()

    model_bytes = sum(m.size_bytes for m in models)
    knowledge_bytes = sum(k.size_bytes for k in knowledge_sources)
    total_docs = sum(k.document_count for k in knowledge_sources)

    table = Table(title="OpenRedundancy Status", show_header=False)
    table.add_column("Field", style="bold cyan")
    table.add_column("Value")
    table.add_row("Data root", str(config.data_dir))
    table.add_row("Storage root valid", "yes" if doctor_info["storage_ok"] else "NO")
    free_gb = doctor_info["disk"].get("free_gb")
    total_gb = doctor_info["disk"].get("total_gb")
    if free_gb is not None and total_gb is not None:
        table.add_row("Disk free", f"{free_gb:.2f} GiB / {total_gb:.2f} GiB")
    gpu = doctor_info["gpu"]
    gpu_text = (
        f"{gpu['device_name']} ({gpu['vram_gb']:.1f} GiB VRAM)"
        if gpu.get("cuda_available")
        else "CPU only (CUDA unavailable)"
    )
    table.add_row("Compute", gpu_text)
    table.add_row("Installed models", f"{len(models)} ({_format_bytes(model_bytes)})")
    table.add_row(
        "Knowledge bases",
        f"{len(knowledge_sources)} ({total_docs:,} docs, {_format_bytes(knowledge_bytes)})",
    )
    console.print(table)


@app.command("doctor")
def doctor_cmd(ctx: typer.Context) -> None:
    """Verify data-root enforcement, caches, Python packages, and GPU readiness."""
    config, _ = _resolve_context(ctx)
    report = run_doctor(config)

    table = Table(title="OpenRedundancy Doctor")
    table.add_column("Check", style="bold cyan")
    table.add_column("Status")
    table.add_column("Details")

    table.add_row("Python", "[green]OK[/green]", f"{report['python']} ({report['executable']})")
    table.add_row(
        "Storage root",
        "[green]OK[/green]" if report["storage_ok"] else "[red]FAIL[/red]",
        str(report["data_dir"]),
    )
    disk = report["disk"]
    if disk.get("free_gb") is not None:
        table.add_row(
            "Disk space",
            "[green]OK[/green]",
            f"{disk['free_gb']:.2f} GiB free of {disk['total_gb']:.2f} GiB",
        )
    else:
        table.add_row("Disk space", "[yellow]WARN[/yellow]", "Unable to query disk usage")

    leaked = report["leaked_env"]
    if leaked:
        details = ", ".join(f"{k}={v}" for k, v in leaked.items())
        table.add_row("Cache env vars", "[red]LEAKED OUTSIDE DATA ROOT[/red]", details)
    else:
        table.add_row(
            "Cache env vars", "[green]OK[/green]", "No cache vars pointing outside the data root"
        )

    for pkg_name, pkg_info in report["packages"].items():
        if pkg_info["installed"]:
            table.add_row(f"Package: {pkg_name}", "[green]OK[/green]", str(pkg_info["version"]))
        else:
            detail = pkg_info.get("error") or "not installed"
            table.add_row(f"Package: {pkg_name}", "[red]MISSING[/red]", str(detail))

    gpu = report["gpu"]
    if gpu.get("cuda_available"):
        table.add_row(
            "GPU / CUDA",
            "[green]OK[/green]",
            f"{gpu['device_name']} ({gpu['vram_gb']:.1f} GiB VRAM)",
        )
    else:
        table.add_row("GPU / CUDA", "[yellow]CPU[/yellow]", "CUDA not available; CPU mode")

    llama_bin = find_llama_cpp_binary(config)
    if llama_bin is not None:
        llama_ver = get_llama_cpp_version(llama_bin) or "detected"
        table.add_row("GGUF (llama.cpp)", "[green]OK[/green]", f"{llama_bin} ({llama_ver})")
    else:
        table.add_row(
            "GGUF (llama.cpp)",
            "[yellow]OPTIONAL[/yellow]",
            "Not found (run: openredundancy runtime install-llama-cpp)",
        )

    console.print(table)
    if not report["ok"]:
        raise typer.Exit(code=1)


@app.command("wizard")
@app.command("shell")
def wizard_cmd(
    ctx: typer.Context,
    model: str | None = typer.Option(
        None, "--model", "-m", help="Optional model ID to load immediately at startup."
    ),
    kb: str | None = typer.Option(
        None, "--kb", help="Optional offline knowledge base ID to attach for RAG."
    ),
    gguf: str | None = typer.Option(
        None, "--gguf", help="Specific GGUF quant or filename (for multi-quant GGUF repos)."
    ),
    gpu_layers: str = typer.Option(
        "auto", "--gpu-layers", help="GGUF GPU layers: 'auto', 'all', 'cpu', or an integer."
    ),
    ctx_size: int = typer.Option(16384, "--ctx-size", min=256, help="GGUF context window size."),
    cpu_moe: bool | None = typer.Option(
        None,
        "--cpu-moe/--no-cpu-moe",
        help="Keep MoE experts in CPU RAM (default: auto for large >10 GB MoE models).",
    ),
    max_new_tokens: int = typer.Option(
        0, "--max-new-tokens", min=0, help="Optional token cap (0 = unlimited until EOS)."
    ),
    temperature: float = typer.Option(0.6, "--temperature", min=0.0),
    top_k: int = typer.Option(3, "--top-k", min=0),
    device: str = typer.Option("auto", "--device", help="auto, cuda, or cpu."),
    show_thinking: bool = typer.Option(
        True,
        "--show-thinking/--no-show-thinking",
        help="Stream chain-of-thought reasoning live (enabled by default).",
    ),
    reasoning: bool = typer.Option(
        True,
        "--reasoning/--no-reasoning",
        help="Allow thinking models to reason before answering (toggleable via /set reasoning).",
    ),
) -> None:
    """Launch the interactive offline wizard (load once, stream chat + tok/s, auto-unload)."""
    config, registry = _resolve_context(ctx)
    wizard = OfflineWizard(
        config,
        registry,
        console=console,
        gpu_layers=gpu_layers,
        ctx_size=ctx_size,
        cpu_moe=cpu_moe,
        max_new_tokens=max_new_tokens or None,
        temperature=temperature,
        top_k=top_k,
        device=device,
        show_thinking=show_thinking,
        enable_thinking=reasoning,
    )
    wizard.run(initial_model=model, initial_kb=kb, initial_gguf=gguf)


@app.command("ask")
def ask_cmd(
    ctx: typer.Context,
    model: str = typer.Argument(..., help="Installed local model slug or repo ID."),
    question: str = typer.Argument(..., help="Question to answer strictly offline."),
    kb: str | None = typer.Option(
        None, "--kb", help="Restrict offline knowledge retrieval to one source ID."
    ),
    top_k: int = typer.Option(
        3, "--top-k", min=0, help="Number of knowledge snippets to retrieve."
    ),
    max_new_tokens: int = typer.Option(
        0, "--max-new-tokens", min=0, help="Optional token cap (0 = unlimited until EOS)."
    ),
    temperature: float = typer.Option(0.2, "--temperature", min=0.0),
    device: str = typer.Option("auto", "--device", help="auto, cuda, or cpu."),
    gguf: str | None = typer.Option(
        None, "--gguf", help="Specific GGUF quant or filename (for multi-quant GGUF repos)."
    ),
    gpu_layers: str = typer.Option(
        "auto", "--gpu-layers", help="GGUF GPU layers: 'auto', 'all', 'cpu', or an integer."
    ),
    ctx_size: int = typer.Option(4096, "--ctx-size", min=256, help="GGUF context window size."),
    cpu_moe: bool = typer.Option(
        False, "--cpu-moe", help="Keep MoE experts in CPU RAM so attention/KV stay on GPU."
    ),
) -> None:
    """Search offline knowledge bases and answer using a local Hugging Face or GGUF model."""
    config, registry = _resolve_context(ctx)
    hits: list[dict[str, Any]] = []
    if top_k > 0:
        try:
            hits = search_knowledge(config, registry, question, source_id=kb, limit=top_k)
        except KnowledgeNotFoundError as exc:
            _fail(str(exc))

    contexts = [
        {
            "title": hit["title"],
            "source": hit["source_id"],
            "snippet": hit["snippet"],
        }
        for hit in hits
    ]

    try:
        result = run_model_offline(
            config,
            registry,
            model,
            question,
            contexts=contexts or None,
            max_new_tokens=max_new_tokens or None,
            temperature=temperature,
            device=device,
            gguf_file=gguf,
            gpu_layers=gpu_layers,
            ctx_size=ctx_size,
            cpu_moe=cpu_moe,
        )
    except (
        ModelNotFoundError,
        ModelOfflineError,
        GgufError,
        StorageLocationError,
        ValueError,
    ) as exc:
        _fail(str(exc))
        return

    if hits:
        sources_table = Table(title="Offline Sources Used")
        sources_table.add_column("Source", style="cyan")
        sources_table.add_column("Title", style="bold")
        sources_table.add_column("Snippet")
        for hit in hits:
            sources_table.add_row(
                rich_escape(str(hit["source_id"])),
                rich_escape(str(hit["title"])),
                rich_escape(str(hit["snippet"])),
            )
        console.print(sources_table)

    console.print(
        Panel(
            rich_escape(str(result["output"])),
            title=f"{result['model_id']} ({result['task']}, offline)",
            border_style="green",
        )
    )


# --- Models Subcommands -------------------------------------------------------


@models_app.command("catalog")
def models_catalog_cmd(
    task: str | None = typer.Option(None, "--task", help="Filter by Hugging Face task."),
    tier: str | None = typer.Option(None, "--tier", help="Filter by VRAM tier."),
) -> None:
    """List curated open-source Hugging Face models recommended for offline use."""
    entries = list_catalog(task=task, vram_tier=tier)
    table = Table(title="Curated Open-Source Model Catalog", show_lines=True)
    table.add_column("Key", style="bold cyan", no_wrap=True)
    table.add_column("Model / Description", min_width=30)
    table.add_column("Task", style="magenta")
    table.add_column("Tier / Size")
    for item in entries:
        table.add_row(
            item.key,
            f"[green]{item.repo_id}[/green]\n[dim]{item.description}[/dim]",
            item.task,
            f"{item.vram_tier}\n[dim]{item.size_hint}[/dim]",
        )
    console.print(table)


@models_app.command("search")
def models_search_cmd(
    ctx: typer.Context,
    query: str = typer.Argument(
        ..., help="Search term for Hugging Face Hub (e.g. 'qwen3', 'whisper')."
    ),
    task: str | None = typer.Option(None, "--task", help="Optional HF pipeline tag filter."),
    limit: int = typer.Option(10, "--limit", "-n", min=1, max=50),
    all_formats: bool = typer.Option(
        False,
        "--all-formats",
        help="Include non-transformers repos (e.g. GGUF/ONNX) in search results.",
    ),
    token: str | None = typer.Option(None, "--token", envvar="HF_TOKEN", help="Optional HF token."),
) -> None:
    """Search Hugging Face Hub online to find any downloadable model."""
    config, _ = _resolve_context(ctx)
    try:
        hits = search_hub_models(
            config,
            query,
            task=task,
            limit=limit,
            token=token,
            transformers_only=not all_formats,
        )
    except (ValueError, RuntimeError) as exc:
        _fail(str(exc))
        return

    if not hits:
        console.print(f"No Hugging Face models found for {query!r}.")
        return

    table = Table(title=f"Hugging Face Hub Models: {query}")
    table.add_column("Repo ID", style="green", no_wrap=True)
    table.add_column("Task", style="cyan")
    table.add_column("Downloads", justify="right")
    table.add_column("Likes", justify="right")
    table.add_column("Access")
    for item in hits:
        access = (
            "[yellow]gated (needs HF_TOKEN)[/yellow]"
            if item["gated"]
            else "[green]open[/green]"
        )
        table.add_row(
            str(item["repo_id"]),
            str(item["task"]),
            f"{item['downloads']:,}",
            f"{item['likes']:,}",
            access,
        )
    console.print(table)
    console.print("Download any result with: [bold]openredundancy models download <Repo ID>[/bold]")


@models_app.command("files")
def models_files_cmd(
    ctx: typer.Context,
    repo_id: str = typer.Argument(
        ...,
        help="Any HF repo ID (org/model), full huggingface.co URL, or catalog key.",
    ),
    filter_pattern: str | None = typer.Option(
        None,
        "--filter",
        "-f",
        help="Optional case-insensitive glob filter (e.g. '*Q8_0*' or '*.gguf').",
    ),
    revision: str = typer.Option("main", "--revision", help="HF git branch, tag, or commit."),
    token: str | None = typer.Option(None, "--token", envvar="HF_TOKEN", help="Optional HF token."),
) -> None:
    """List files and sizes inside a Hugging Face repo online before downloading."""
    config, _ = _resolve_context(ctx)
    try:
        resolved_repo, _ = resolve_model_repo_id(repo_id)
        files = list_hub_files(
            config, resolved_repo, revision=revision, token=token, pattern=filter_pattern
        )
    except Exception as exc:
        _fail(str(exc))
        return

    if not files:
        console.print(f"No matching files found in {resolved_repo!r}.")
        return

    total_bytes = sum(f["size_bytes"] for f in files)
    table = Table(
        title=f"Files in {resolved_repo} ({len(files)} files, {_format_bytes(total_bytes)})"
    )
    table.add_column("Path", style="green")
    table.add_column("Size", justify="right", no_wrap=True)
    for item in files:
        table.add_row(str(item["path"]), _format_bytes(item["size_bytes"]))
    console.print(table)
    console.print(
        "Tip: Download specific files only with "
        f"[bold]openredundancy models download {resolved_repo} --allow \"*pattern*\"[/bold]"
    )


@models_app.command("download")
def models_download_cmd(
    ctx: typer.Context,
    repo_id: str = typer.Argument(
        ...,
        help="Any HF repo ID (org/model), full huggingface.co URL, or catalog key (e.g. qwen3-4b).",
    ),
    task: str = typer.Option("auto", "--task", help="HF task type or 'auto'."),
    name: str | None = typer.Option(None, "--name", help="Optional local alias/slug."),
    revision: str = typer.Option("main", "--revision", help="HF git branch, tag, or commit."),
    allow: list[str] | None = typer.Option(
        None,
        "--allow",
        "-a",
        help="Only download files matching glob pattern (repeatable, e.g. --allow '*Q8_0*').",
    ),
    ignore: list[str] | None = typer.Option(
        None,
        "--ignore",
        "-i",
        help="Skip files matching glob pattern (repeatable, e.g. --ignore '*.bin').",
    ),
    token: str | None = typer.Option(None, "--token", envvar="HF_TOKEN", help="Optional HF token."),
    notes: str = typer.Option("", "--notes", help="Optional notes stored in registry."),
) -> None:
    """Download any Hugging Face model snapshot online strictly into the data root."""
    config, registry = _resolve_context(ctx)
    try:
        resolved_repo, _ = resolve_model_repo_id(repo_id)
    except ValueError as exc:
        _fail(str(exc))
        return
    console.print(
        f"Downloading [bold]{resolved_repo}[/bold] onto [cyan]{config.models_dir}[/cyan]..."
    )
    with Progress(
        TextColumn("[bold blue]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        DownloadColumn(),
        TransferSpeedColumn(),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        task_id = progress.add_task(resolved_repo, total=None)
        # Rich draws nothing live when stdout is not a terminal (logs, pipes, schedulers), so
        # emit a plain progress line at most every 15 seconds there instead.
        plain_state = {"last": 0.0, "start": time.monotonic()}

        def _on_progress(downloaded: int, total: int | None) -> None:
            progress.update(task_id, completed=downloaded, total=total)
            if console.is_terminal:
                return
            now = time.monotonic()
            finished = total is not None and downloaded >= total
            if now - plain_state["last"] < 15 and not finished:
                return
            plain_state["last"] = now
            elapsed = max(now - plain_state["start"], 1e-6)
            rate = downloaded / elapsed
            line = f"  {downloaded / 1024**3:.1f} GB"
            if total:
                eta = (total - downloaded) / rate if rate > 0 else 0
                line += (
                    f" / {total / 1024**3:.1f} GB ({downloaded * 100 / total:.0f}%),"
                    f" {rate / 1024**2:.1f} MB/s, ETA {int(eta // 60)}m{int(eta % 60):02d}s"
                )
            print(line, flush=True)

        try:
            record = download_model(
                config,
                registry,
                repo_id,
                task=task,
                name=name,
                revision=revision,
                token=token,
                allow_patterns=allow or None,
                ignore_patterns=ignore or None,
                notes=notes,
                progress_cb=_on_progress,
            )
        except (StorageLocationError, ValueError, RuntimeError) as exc:
            progress.stop()
            _fail(str(exc))
            return

    console.print(
        f"[green]Installed[/green] [bold]{record.id}[/bold] "
        f"(task={record.task}, size={_format_bytes(record.size_bytes)}) -> {record.local_path}"
    )


@models_app.command("list")
def models_list_cmd(ctx: typer.Context) -> None:
    """List locally installed models stored in the data root."""
    _, registry = _resolve_context(ctx)
    records = registry.list_models()
    if not records:
        console.print(
            "No models installed yet. Run [bold]openredundancy models catalog[/bold] to browse."
        )
        return

    table = Table(title="Installed Offline Models")
    table.add_column("ID", style="bold cyan", no_wrap=True)
    table.add_column("Repo ID")
    table.add_column("Task", style="green")
    table.add_column("Size")
    table.add_column("Local Path")
    for rec in records:
        table.add_row(rec.id, rec.repo_id, rec.task, _format_bytes(rec.size_bytes), rec.local_path)
    console.print(table)


@models_app.command("info")
def models_info_cmd(
    ctx: typer.Context,
    identifier: str = typer.Argument(..., help="Model ID or Hugging Face repo ID."),
) -> None:
    """Show metadata and local path for an installed model."""
    _, registry = _resolve_context(ctx)
    record = registry.get_model(identifier)
    if record is None:
        _fail(f"Model {identifier!r} is not installed.")
        return

    table = Table(title=f"Model: {record.id}", show_header=False)
    table.add_column("Field", style="bold cyan")
    table.add_column("Value")
    table.add_row("ID", record.id)
    table.add_row("Repo ID", record.repo_id)
    table.add_row("Task", record.task)
    table.add_row("Revision", record.revision)
    table.add_row("Local Path", record.local_path)
    table.add_row("On disk", "yes" if Path(record.local_path).is_dir() else "MISSING")
    table.add_row("Size", _format_bytes(record.size_bytes))
    table.add_row("Architectures", ", ".join(record.architectures) or "unknown")
    local_dir = Path(record.local_path)
    gguf_entries = discover_gguf_models(local_dir) if local_dir.is_dir() else []
    backend_label = "llama.cpp (GGUF)" if is_gguf_model_dir(local_dir) else "transformers"
    table.add_row("Backend", backend_label)
    if gguf_entries:
        summary = "\n".join(
            f"{e.name} [{e.quant_hint}, {_format_bytes(e.total_size_bytes)}"
            + (f", {len(e.shard_paths)} shards]" if e.is_split else "]")
            for e in gguf_entries
        )
        table.add_row("GGUF models", summary)
    table.add_row("Downloaded", record.downloaded_at)
    if record.notes:
        table.add_row("Notes", record.notes)
    console.print(table)


@models_app.command("run")
def models_run_cmd(
    ctx: typer.Context,
    identifier: str = typer.Argument(..., help="Installed model ID or repo ID."),
    prompt: str = typer.Option(..., "--prompt", "-p", help="Prompt text or local media file path."),
    kb: str | None = typer.Option(
        None, "--kb", help="Optional offline knowledge source ID to retrieve RAG context from."
    ),
    top_k: int = typer.Option(3, "--top-k", min=1, help="Knowledge hits to inject when --kb used."),
    context: str | None = typer.Option(None, "--context", help="Explicit context text (e.g. QA)."),
    labels: str | None = typer.Option(
        None, "--labels", help="Comma-separated labels for zero-shot-classification."
    ),
    image: Path | None = typer.Option(
        None, "--image", help="Local image file path for image-text-to-text vision-language models."
    ),
    task: str | None = typer.Option(None, "--task", help="Override detected task type."),
    max_new_tokens: int = typer.Option(
        0, "--max-new-tokens", min=0, help="Optional token cap (0 = unlimited until EOS)."
    ),
    temperature: float = typer.Option(0.2, "--temperature", min=0.0),
    device: str = typer.Option("auto", "--device", help="auto, cuda, or cpu."),
    gguf: str | None = typer.Option(
        None, "--gguf", help="Specific GGUF quant or filename (for multi-quant GGUF repos)."
    ),
    gpu_layers: str = typer.Option(
        "auto", "--gpu-layers", help="GGUF GPU layers: 'auto', 'all', 'cpu', or an integer."
    ),
    ctx_size: int = typer.Option(4096, "--ctx-size", min=256, help="GGUF context window size."),
    cpu_moe: bool = typer.Option(
        False, "--cpu-moe", help="Keep MoE experts in CPU RAM so attention/KV stay on GPU."
    ),
) -> None:
    """Run an installed Hugging Face or GGUF model strictly offline from the data root."""
    config, registry = _resolve_context(ctx)

    contexts: list[dict[str, str]] | None = None
    if kb:
        try:
            hits = search_knowledge(config, registry, prompt, source_id=kb, limit=top_k)
        except KnowledgeNotFoundError as exc:
            _fail(str(exc))
            return
        contexts = [
            {"title": h["title"], "source": h["source_id"], "snippet": h["snippet"]} for h in hits
        ]

    candidate_labels = (
        [label.strip() for label in labels.split(",") if label.strip()] if labels else None
    )

    try:
        result = run_model_offline(
            config,
            registry,
            identifier,
            prompt,
            context=context,
            contexts=contexts,
            candidate_labels=candidate_labels,
            image=image,
            max_new_tokens=max_new_tokens or None,
            temperature=temperature,
            device=device,
            task_override=task,
            gguf_file=gguf,
            gpu_layers=gpu_layers,
            ctx_size=ctx_size,
            cpu_moe=cpu_moe,
        )
    except (
        ModelNotFoundError,
        ModelOfflineError,
        GgufError,
        StorageLocationError,
        ValueError,
    ) as exc:
        _fail(str(exc))
        return

    if result["task"] == "feature-extraction":
        dims = result.get("dimensions", 0)
        preview = ", ".join(f"{x:.4f}" for x in result.get("vector", [])[:8])
        console.print(f"[green]Embedding ({dims} dims):[/green] [{preview}, ...]")
    else:
        console.print(str(result["output"]))


@models_app.command("chat")
def models_chat_cmd(
    ctx: typer.Context,
    identifier: str = typer.Argument(..., help="Installed model ID or repo ID."),
    kb: str | None = typer.Option(
        None, "--kb", help="Optional offline knowledge source ID for live local RAG per turn."
    ),
    top_k: int = typer.Option(3, "--top-k", min=1),
    system: str = typer.Option(
        DEFAULT_SYSTEM_PROMPT,
        "--system",
        help="System prompt.",
    ),
    max_new_tokens: int = typer.Option(
        0, "--max-new-tokens", min=0, help="Optional token cap (0 = unlimited until EOS)."
    ),
    temperature: float = typer.Option(0.6, "--temperature", min=0.0),
    device: str = typer.Option("auto", "--device"),
    gguf: str | None = typer.Option(
        None, "--gguf", help="Specific GGUF quant or filename (for multi-quant GGUF repos)."
    ),
    gpu_layers: str = typer.Option(
        "auto", "--gpu-layers", help="GGUF GPU layers: 'auto', 'all', 'cpu', or an integer."
    ),
    ctx_size: int = typer.Option(16384, "--ctx-size", min=256, help="GGUF context window size."),
    cpu_moe: bool | None = typer.Option(
        None,
        "--cpu-moe/--no-cpu-moe",
        help="Keep MoE experts in CPU RAM (default: auto for large >10 GB MoE models).",
    ),
    show_thinking: bool = typer.Option(
        True,
        "--show-thinking/--no-show-thinking",
        help="Stream chain-of-thought reasoning live (enabled by default).",
    ),
    reasoning: bool = typer.Option(
        True,
        "--reasoning/--no-reasoning",
        help="Allow thinking models to reason before answering (toggleable via /set reasoning).",
    ),
) -> None:
    """Load a model ONCE into memory and start a streaming offline chat (auto-unloads on exit)."""
    config, registry = _resolve_context(ctx)
    if registry.get_model(identifier) is None:
        _fail(f"Model {identifier!r} is not installed.")
        return

    wizard = OfflineWizard(
        config,
        registry,
        console=console,
        system_prompt=system,
        gpu_layers=gpu_layers,
        ctx_size=ctx_size,
        cpu_moe=cpu_moe,
        max_new_tokens=max_new_tokens or None,
        temperature=temperature,
        top_k=top_k,
        device=device,
        show_thinking=show_thinking,
        enable_thinking=reasoning,
    )
    wizard.run(initial_model=identifier, initial_kb=kb, initial_gguf=gguf)


@models_app.command("remove")
def models_remove_cmd(
    ctx: typer.Context,
    identifier: str = typer.Argument(..., help="Installed model ID or repo ID."),
    keep_files: bool = typer.Option(
        False, "--keep-files", help="Unregister model without deleting files in the data root."
    ),
) -> None:
    """Remove an installed model from the registry (and optionally delete data-root files)."""
    config, registry = _resolve_context(ctx)
    try:
        removed = remove_model(config, registry, identifier, delete_files=not keep_files)
    except (ModelNotFoundError, StorageLocationError) as exc:
        _fail(str(exc))
        return
    console.print(f"[yellow]Removed model[/yellow] [bold]{removed.id}[/bold].")


# --- Knowledge Subcommands ----------------------------------------------------


@knowledge_app.command("catalog")
def knowledge_catalog_cmd() -> None:
    """List curated downloadable offline knowledge archives (Wikipedia, Kiwix, medical, repair)."""
    table = Table(title="Curated Offline Knowledge Catalog")
    table.add_column("ID", style="bold cyan", no_wrap=True)
    table.add_column("Title", style="green")
    table.add_column("Kind")
    table.add_column("Approx Size")
    table.add_column("Description")
    for item in KNOWLEDGE_CATALOG:
        table.add_row(
            str(item["id"]),
            str(item["title"]),
            str(item["kind"]),
            str(item["approx_size"]),
            str(item["description"]),
        )
    console.print(table)


@knowledge_app.command("download-wikipedia")
def knowledge_download_wikipedia_cmd(
    ctx: typer.Context,
    edition: str = typer.Option(
        "simple", "--edition", help="Wikipedia dump edition: 'simple' (~300 MB) or 'en' (~24 GB)."
    ),
    source_id: str | None = typer.Option(None, "--source-id", help="Optional custom source ID."),
    max_articles: int | None = typer.Option(
        None, "--max-articles", min=1, help="Optional cap on indexed articles (for quick testing)."
    ),
    no_index: bool = typer.Option(
        False, "--no-index", help="Download the archive without building the FTS5 index yet."
    ),
) -> None:
    """Download a Wikipedia XML.bz2 dump to the data root and build an offline SQLite FTS5 index."""
    config, registry = _resolve_context(ctx)
    with Progress(
        TextColumn("[bold blue]{task.description}"),
        BarColumn(),
        DownloadColumn(),
        TransferSpeedColumn(),
        console=console,
    ) as progress:
        task_id = progress.add_task(f"Wikipedia ({edition})", total=None)

        def _on_progress(downloaded: int, total: int | None) -> None:
            progress.update(task_id, completed=downloaded, total=total)

        try:
            record = download_wikipedia(
                config,
                registry,
                edition=edition,
                source_id=source_id,
                max_articles=max_articles,
                index=not no_index,
                progress_cb=_on_progress,
            )
        except (KnowledgeError, StorageLocationError, ValueError) as exc:
            _fail(str(exc))
            return

    console.print(
        f"[green]Installed[/green] [bold]{record.id}[/bold] "
        f"({record.document_count:,} articles indexed, {_format_bytes(record.size_bytes)})"
    )


@knowledge_app.command("download-url")
def knowledge_download_url_cmd(
    ctx: typer.Context,
    source_id: str = typer.Argument(..., help="Local source ID (e.g. wikimed-zim or manual)."),
    url: str = typer.Argument(..., help="HTTP/HTTPS URL to download into the data root."),
    title: str | None = typer.Option(None, "--title", help="Human-readable title."),
    index: bool = typer.Option(False, "--index", help="Also build an FTS5 index after download."),
    max_articles: int | None = typer.Option(None, "--max-articles", min=1),
) -> None:
    """Download an archive or document URL to the data root with resume and SHA-256 verification."""
    config, registry = _resolve_context(ctx)
    with Progress(
        TextColumn("[bold blue]{task.description}"),
        BarColumn(),
        DownloadColumn(),
        TransferSpeedColumn(),
        console=console,
    ) as progress:
        task_id = progress.add_task(source_id, total=None)

        def _on_progress(downloaded: int, total: int | None) -> None:
            progress.update(task_id, completed=downloaded, total=total)

        try:
            record = download_url_source(
                config,
                registry,
                source_id,
                url,
                title=title,
                index=index,
                max_articles=max_articles,
                progress_cb=_on_progress,
            )
        except (KnowledgeError, StorageLocationError, ValueError) as exc:
            _fail(str(exc))
            return

    console.print(
        f"[green]Downloaded[/green] [bold]{record.id}[/bold] "
        f"(docs={record.document_count:,}, sha256={record.sha256[:12] if record.sha256 else 'n/a'})"
    )


@knowledge_app.command("ingest")
def knowledge_ingest_cmd(
    ctx: typer.Context,
    source_id: str = typer.Argument(..., help="ID for the indexed knowledge source."),
    path: Path = typer.Argument(..., help="Local file or folder to ingest offline."),
    title: str | None = typer.Option(None, "--title", help="Human-readable title."),
    max_articles: int | None = typer.Option(None, "--max-articles", min=1),
    copy: bool = typer.Option(
        False, "--copy", help="Copy raw files into OpenRedundancy managed storage."
    ),
) -> None:
    """Ingest local docs (Markdown, TXT, HTML, JSONL, CSV, Wikipedia XML/bz2) into offline FTS5."""
    config, registry = _resolve_context(ctx)
    try:
        record = ingest_local_path(
            config,
            registry,
            source_id,
            path,
            title=title,
            max_articles=max_articles,
            copy_to_storage=copy,
        )
    except (KnowledgeError, StorageLocationError, ValueError) as exc:
        _fail(str(exc))
        return

    console.print(
        f"[green]Indexed[/green] [bold]{record.id}[/bold] "
        f"({record.document_count:,} documents) -> {record.index_path}"
    )


@knowledge_app.command("list")
def knowledge_list_cmd(ctx: typer.Context) -> None:
    """List installed offline knowledge bases in the data root."""
    _, registry = _resolve_context(ctx)
    records = registry.list_knowledge()
    if not records:
        console.print(
            "No knowledge sources installed yet. Run [bold]openredundancy knowledge catalog[/bold]."
        )
        return

    table = Table(title="Installed Offline Knowledge Sources")
    table.add_column("ID", style="bold cyan", no_wrap=True)
    table.add_column("Title")
    table.add_column("Kind", style="green")
    table.add_column("Docs", justify="right")
    table.add_column("Size", justify="right")
    table.add_column("Indexed")
    for rec in records:
        table.add_row(
            rec.id,
            rec.title,
            rec.kind,
            f"{rec.document_count:,}",
            _format_bytes(rec.size_bytes),
            "yes" if rec.index_path else "no",
        )
    console.print(table)


@knowledge_app.command("search")
def knowledge_search_cmd(
    ctx: typer.Context,
    query: str = typer.Argument(..., help="Full-text search query (runs 100% offline)."),
    source: str | None = typer.Option(None, "--source", "-s", help="Limit to one source ID."),
    limit: int = typer.Option(5, "--limit", "-n", min=1),
) -> None:
    """Search offline SQLite FTS5 knowledge indexes in the data root."""
    config, registry = _resolve_context(ctx)
    try:
        hits = search_knowledge(config, registry, query, source_id=source, limit=limit)
    except KnowledgeNotFoundError as exc:
        _fail(str(exc))
        return

    if not hits:
        console.print(f"No offline results found for {query!r}.")
        return

    table = Table(title=f"Offline Search Results: {query}")
    table.add_column("Source", style="cyan")
    table.add_column("Key", style="dim")
    table.add_column("Title", style="bold green")
    table.add_column("Snippet")
    for hit in hits:
        table.add_row(
            rich_escape(str(hit["source_id"])),
            rich_escape(str(hit["doc_key"])),
            rich_escape(str(hit["title"])),
            rich_escape(str(hit["snippet"])),
        )
    console.print(table)


@knowledge_app.command("read")
def knowledge_read_cmd(
    ctx: typer.Context,
    source_id: str = typer.Argument(..., help="Installed knowledge source ID."),
    doc_identifier: str = typer.Argument(..., help="Document key or article title."),
) -> None:
    """Read a full article from an offline knowledge base in the data root."""
    config, registry = _resolve_context(ctx)
    try:
        doc = get_document(config, registry, source_id, doc_identifier)
    except KnowledgeNotFoundError as exc:
        _fail(str(exc))
        return

    if doc is None:
        _fail(f"Document {doc_identifier!r} not found in source {source_id!r}.")
        return

    console.print(
        Panel(
            doc["body"],
            title=f"{doc['title']} [{doc['source_id']}:{doc['doc_key']}]",
            border_style="cyan",
        )
    )


@knowledge_app.command("remove")
def knowledge_remove_cmd(
    ctx: typer.Context,
    source_id: str = typer.Argument(..., help="Knowledge source ID to remove."),
    keep_files: bool = typer.Option(
        False, "--keep-files", help="Unregister without deleting managed data-root files or index."
    ),
) -> None:
    """Remove a knowledge source from the registry (and optionally delete managed files)."""
    config, registry = _resolve_context(ctx)
    try:
        removed = remove_knowledge(config, registry, source_id, delete_files=not keep_files)
    except (KnowledgeNotFoundError, StorageLocationError) as exc:
        _fail(str(exc))
        return
    console.print(f"[yellow]Removed knowledge source[/yellow] [bold]{removed.id}[/bold].")


# --- Runtime Subcommands ------------------------------------------------------


@runtime_app.command("status")
def runtime_status_cmd(ctx: typer.Context) -> None:
    """Show detected offline GGUF runtime (llama.cpp) backends and auto-selected binary."""
    config, _ = _resolve_context(ctx)
    binary = find_llama_cpp_binary(config)
    installed = installed_llama_cpp_backends(config)
    table = Table(title="Offline GGUF Runtime (llama.cpp)", show_header=False)
    table.add_column("Field", style="bold cyan")
    table.add_column("Value")
    table.add_row("Managed bin dir", str(config.llama_cpp_dir))
    table.add_row(
        "Installed backends",
        ", ".join(sorted(installed)) if installed else "[yellow]None[/yellow]",
    )
    if binary is not None:
        table.add_row("Active auto binary", str(binary))
        table.add_row("Version", get_llama_cpp_version(binary) or "unknown")
    else:
        table.add_row("Active auto binary", "[yellow]Not found[/yellow]")
        table.add_row(
            "Install command",
            "openredundancy runtime install-llama-cpp --backend all",
        )
    console.print(table)


@runtime_app.command("install-llama-cpp")
def runtime_install_llama_cpp_cmd(
    ctx: typer.Context,
    backend: str = typer.Option(
        "all",
        "--backend",
        "-b",
        help="Backend(s) to install: 'all' (cuda+vulkan+cpu), 'cuda', 'vulkan', or 'cpu'.",
    ),
) -> None:
    """Download and extract official prebuilt llama.cpp binaries strictly into the data root."""
    config, _ = _resolve_context(ctx)
    with Progress(
        TextColumn("[bold blue]{task.description}"),
        BarColumn(),
        DownloadColumn(),
        TransferSpeedColumn(),
        console=console,
    ) as progress:
        task_id = progress.add_task(f"llama.cpp ({backend})", total=None)

        def _on_progress(downloaded: int, total: int | None) -> None:
            progress.update(task_id, completed=downloaded, total=total)

        try:
            meta = install_llama_cpp_runtime(config, backend=backend, progress_cb=_on_progress)
        except (GgufError, StorageLocationError, ValueError) as exc:
            _fail(str(exc))
            return

    if meta.get("backend") == "all":
        names = ", ".join(item["backend"] for item in meta.get("installed", []))
        console.print(
            f"[green]Installed portable llama.cpp[/green] [bold]{meta['tag']}[/bold] "
            f"(backends: {names}) -> {config.llama_cpp_dir}"
        )
    else:
        console.print(
            f"[green]Installed llama.cpp[/green] [bold]{meta['tag']}[/bold] "
            f"(backend={meta['backend']}) -> {meta['binary']}"
        )


def main() -> None:
    """Console script entry point."""
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
