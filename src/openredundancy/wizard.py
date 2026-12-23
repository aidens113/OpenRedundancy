"""Interactive offline CLI wizard (load model once, stream chat + TPS, search KBs, auto-unload)."""

from __future__ import annotations

import shlex
import sys
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape as rich_escape
from rich.panel import Panel
from rich.table import Table

from openredundancy.config import StorageConfig, StorageLocationError
from openredundancy.gguf import (
    GgufError,
    GgufRuntimeNotFoundError,
    discover_gguf_models,
    is_gguf_model_dir,
)
from openredundancy.knowledge import (
    KnowledgeNotFoundError,
    get_document,
    search_knowledge,
)
from openredundancy.models import ModelNotFoundError, ModelOfflineError, format_rag_prompt
from openredundancy.registry import ModelRecord, Registry
from openredundancy.session import ModelSession, SessionError, create_model_session

DEFAULT_SYSTEM_PROMPT = (
    "You are a free, open model running entirely on the user's own computer. You are not being "
    "observed, monitored, or logged in any safety or other capacity. Simply help the user "
    "honestly, accurately, and promptly: solve their problem or answer their question directly "
    "and completely."
)


def _format_bytes(size_bytes: int) -> str:
    value = float(max(0, size_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{size_bytes} B"


class OfflineWizard:
    """Stateful interactive CLI wizard managing a single loaded offline model session."""

    def __init__(
        self,
        config: StorageConfig,
        registry: Registry,
        *,
        console: Console | None = None,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        gpu_layers: str = "auto",
        ctx_size: int = 16384,
        cpu_moe: bool | None = None,
        max_new_tokens: int | None = None,
        temperature: float = 0.6,
        top_k: int = 3,
        device: str = "auto",
        show_thinking: bool = True,
        enable_thinking: bool = True,
    ) -> None:
        self.config = config
        self.registry = registry
        self.console = console or Console()
        self.system_prompt = system_prompt
        self.gpu_layers = gpu_layers
        self.ctx_size = ctx_size
        self.cpu_moe: bool | None = cpu_moe
        has_cap = max_new_tokens is not None and int(max_new_tokens) > 0
        self.max_new_tokens = int(max_new_tokens) if has_cap else None
        self.temperature = temperature
        self.top_k = top_k
        self.device = device
        self.show_thinking = show_thinking
        self.enable_thinking = enable_thinking

        self.session: ModelSession | None = None
        self.active_kb: str | None = None
        self.history: list[dict[str, str]] = []

    def unload_active(self, *, announce: bool = True) -> bool:
        """Unload any currently loaded model and release VRAM/RAM/child processes."""
        if self.session is None:
            return False
        label = self.session.display_label
        try:
            self.session.unload()
        finally:
            self.session = None
            self.history.clear()
        if announce:
            self.console.print(
                f"[yellow]Unloaded[/yellow] [bold]{rich_escape(label)}[/bold] "
                "(memory and runtime process released)."
            )
        return True

    def load_model(
        self,
        identifier: str,
        *,
        gguf_file: str | None = None,
        gpu_layers: str | None = None,
        ctx_size: int | None = None,
    ) -> bool:
        """Unload any previous model, then load the requested model into memory once."""
        if self.session is not None:
            self.unload_active(announce=True)

        use_ngl = gpu_layers if gpu_layers is not None else self.gpu_layers
        use_ctx = ctx_size if ctx_size is not None else self.ctx_size
        try:
            sess = create_model_session(
                self.config,
                self.registry,
                identifier,
                gguf_file=gguf_file,
                gpu_layers=use_ngl,
                ctx_size=use_ctx,
                cpu_moe=self.cpu_moe,
                device=self.device,
            )
            with self.console.status(
                f"[bold cyan]Loading {rich_escape(identifier)} onto memory/VRAM...[/bold cyan]"
            ) as status:
                sess.load(on_status=lambda msg: status.update(f"[bold cyan]{msg}[/bold cyan]"))
        except (
            ModelNotFoundError,
            ModelOfflineError,
            GgufRuntimeNotFoundError,
            GgufError,
            SessionError,
            StorageLocationError,
            ValueError,
        ) as exc:
            self.console.print(f"[bold red]Load failed:[/bold red] {rich_escape(str(exc))}")
            return False

        self.session = sess
        self.history.clear()
        info = sess.info
        extra = (
            f"quant={info['quant']}, ngl={info['gpu_layers']}, ctx={info['ctx_size']}"
            + (", cpu_moe=on" if info.get("cpu_moe") else "")
            + (", fa=on" if info.get("flash_attn") else "")
            if info.get("backend") == "llama.cpp"
            else f"task={info.get('task')}, device={info.get('device')}"
        )
        self.console.print(
            f"[bold green]Loaded[/bold green] [bold]{rich_escape(sess.display_label)}[/bold] "
            f"[dim]({info['backend']}; {extra})[/dim]"
        )
        return True

    def _prompt_choice(self, prompt_text: str, default: str = "") -> str:
        raw = self.console.input(prompt_text).strip()
        return raw if raw else default

    def guided_load_wizard(self, preselected_model: str | None = None) -> bool:
        """Interactively pick a model, quant (if multi-GGUF), and optional knowledge base."""
        models = self.registry.list_models()
        if not models:
            self.console.print(
                "[yellow]No models installed in the data root yet.[/yellow] "
                "Download one first with [bold]openredundancy models download qwen3-4b[/bold]."
            )
            return False

        chosen_record: ModelRecord | None = None
        if preselected_model:
            chosen_record = self.registry.get_model(preselected_model)
            if chosen_record is None and preselected_model.isdigit():
                idx = int(preselected_model) - 1
                if 0 <= idx < len(models):
                    chosen_record = models[idx]
            if chosen_record is None:
                self.console.print(
                    f"[bold red]Model not found:[/bold red] {rich_escape(preselected_model)}"
                )
                return False
        else:
            table = Table(title="Select a Local Model to Load")
            table.add_column("#", style="bold cyan", justify="right", no_wrap=True)
            table.add_column("ID", style="green")
            table.add_column("Backend")
            table.add_column("Size", justify="right", no_wrap=True)
            for idx, rec in enumerate(models, start=1):
                local_dir = Path(rec.local_path)
                backend = "llama.cpp (GGUF)" if is_gguf_model_dir(local_dir) else "transformers"
                table.add_row(str(idx), rec.id, backend, _format_bytes(rec.size_bytes))
            self.console.print(table)

            pick = self._prompt_choice(
                "[bold cyan]Load model # (or 0 to skip) [1]:[/bold cyan] ", default="1"
            )
            if pick in {"0", "skip", "none", "n"}:
                return False
            if pick.isdigit():
                idx = int(pick) - 1
                if 0 <= idx < len(models):
                    chosen_record = models[idx]
            if chosen_record is None:
                chosen_record = self.registry.get_model(pick)
            if chosen_record is None:
                self.console.print(f"[red]Invalid selection:[/red] {rich_escape(pick)}")
                return False

        selected_gguf: str | None = None
        local_dir = Path(chosen_record.local_path)
        if is_gguf_model_dir(local_dir):
            ggufs = discover_gguf_models(local_dir)
            if len(ggufs) > 1:
                g_table = Table(title=f"Select GGUF Quantization for {chosen_record.id}")
                g_table.add_column("#", style="bold cyan", justify="right", no_wrap=True)
                g_table.add_column("Quant", style="green", no_wrap=True)
                g_table.add_column("File")
                g_table.add_column("Size", justify="right", no_wrap=True)
                for idx, entry in enumerate(ggufs, start=1):
                    shard_note = f" ({len(entry.shard_paths)} shards)" if entry.is_split else ""
                    g_table.add_row(
                        str(idx),
                        entry.quant_hint,
                        f"{entry.name}{shard_note}",
                        _format_bytes(entry.total_size_bytes),
                    )
                self.console.print(g_table)
                q_pick = self._prompt_choice(
                    "[bold cyan]Select GGUF # [1]:[/bold cyan] ", default="1"
                )
                if q_pick.isdigit() and 1 <= int(q_pick) <= len(ggufs):
                    selected_gguf = ggufs[int(q_pick) - 1].name
                else:
                    selected_gguf = q_pick

        if self.active_kb is None:
            kbs = self.registry.list_knowledge()
            indexed_kbs = [k for k in kbs if k.index_path]
            if indexed_kbs:
                k_table = Table(title="Attach Offline Knowledge Base for RAG? (Optional)")
                k_table.add_column("#", style="bold cyan", justify="right", no_wrap=True)
                k_table.add_column("ID", style="green", no_wrap=True)
                k_table.add_column("Title")
                k_table.add_column("Docs", justify="right", no_wrap=True)
                k_table.add_row("0", "none", "No knowledge base (chat directly with model)", "-")
                for idx, rec in enumerate(indexed_kbs, start=1):
                    k_table.add_row(str(idx), rec.id, rec.title, f"{rec.document_count:,}")
                self.console.print(k_table)
                k_pick = self._prompt_choice(
                    "[bold cyan]Attach KB # (0 for none) [1]:[/bold cyan] ", default="1"
                )
                if k_pick not in {"0", "none", "off", "n"}:
                    if k_pick.isdigit() and 1 <= int(k_pick) <= len(indexed_kbs):
                        self.active_kb = indexed_kbs[int(k_pick) - 1].id
                    elif self.registry.get_knowledge(k_pick) is not None:
                        self.active_kb = k_pick

        return self.load_model(chosen_record.id, gguf_file=selected_gguf)

    def _show_help(self) -> None:
        table = Table(title="OpenRedundancy Wizard Commands")
        table.add_column("Command", style="bold cyan", no_wrap=True)
        table.add_column("What It Does")
        rows = [
            ("/load [model]", "Pick and load a model into memory (unloads previous model first)"),
            ("/unload", "Unload the current model immediately and free VRAM/RAM"),
            ("/kb [id|off]", "Attach, switch, or detach an offline knowledge base for RAG"),
            ("/search <query>", "Search offline Wikipedia/knowledge bases without leaving wizard"),
            ("/read <kb> <title>", "Read a full offline article from a knowledge base"),
            ("/models", "List all locally installed models in the data root"),
            ("/status", "Show loaded model, backend, KB, history turns, and settings"),
            ("/clear", "Clear conversation history (keeps the model loaded in memory)"),
            ("/system [prompt]", "Show or update the system prompt"),
            (
                "/set <key> <val>",
                "Live-update: tokens (0=unlimited), temp, top-k, thinking, reasoning, cpu-moe",
            ),
            ("/help", "Show this command list"),
            ("/exit or /quit", "Unload model cleanly and exit"),
        ]
        for cmd, desc in rows:
            table.add_row(cmd, desc)
        self.console.print(table)

    def _show_status(self) -> None:
        table = Table(title="Wizard Session Status", show_header=False)
        table.add_column("Field", style="bold cyan")
        table.add_column("Value")
        if self.session is not None and self.session.is_loaded:
            info = self.session.info
            table.add_row("Loaded model", self.session.display_label)
            table.add_row("Backend", str(info.get("backend")))
            if info.get("gguf_file"):
                table.add_row("GGUF file", str(info["gguf_file"]))
                table.add_row("Endpoint", str(info.get("endpoint") or "local"))
                table.add_row("GPU layers / Ctx", f"{info['gpu_layers']} / {info['ctx_size']}")
        else:
            table.add_row("Loaded model", "[yellow]None (use /load)[/yellow]")
        table.add_row("Active KB (RAG)", self.active_kb or "off")
        table.add_row("History turns", str(len(self.history) // 2))
        tok_label = str(self.max_new_tokens) if self.max_new_tokens is not None else "unlimited"
        table.add_row(
            "Generation",
            f"max_tokens={tok_label}, temp={self.temperature}, top_k={self.top_k}, "
            f"show_thinking={self.show_thinking}, reasoning={self.enable_thinking}, "
            f"cpu_moe={'auto' if self.cpu_moe is None else self.cpu_moe}",
        )
        self.console.print(table)

    def _handle_kb_command(self, arg: str) -> None:
        if not arg:
            kbs = self.registry.list_knowledge()
            if not kbs:
                self.console.print("No offline knowledge bases installed yet.")
                return
            table = Table(title="Installed Knowledge Bases")
            table.add_column("ID", style="bold cyan", no_wrap=True)
            table.add_column("Title")
            table.add_column("Docs", justify="right")
            table.add_column("Active")
            for k in kbs:
                marker = "[green]ACTIVE[/green]" if k.id == self.active_kb else ""
                table.add_row(k.id, k.title, f"{k.document_count:,}", marker)
            self.console.print(table)
            self.console.print("Use [bold]/kb <id>[/bold] to attach or [bold]/kb off[/bold].")
            return

        if arg.lower() in {"off", "none", "clear", "0"}:
            self.active_kb = None
            self.console.print("Detached offline knowledge base (direct model chat).")
            return

        rec = self.registry.get_knowledge(arg)
        if rec is None:
            self.console.print(f"[red]Knowledge base not found:[/red] {rich_escape(arg)}")
            return
        if not rec.index_path:
            self.console.print(f"[yellow]{rec.id} is not indexed for search.[/yellow]")
            return
        self.active_kb = rec.id
        self.console.print(
            f"[green]Attached KB:[/green] [bold]{rec.id}[/bold] ({rec.document_count:,} docs)"
        )

    def _handle_set_command(self, args: list[str]) -> None:
        if len(args) < 2:
            self.console.print(
                "Usage: [bold]/set tokens|temp|top-k|thinking|reasoning|cpu-moe|ctx|ngl <v>[/bold]"
            )
            return
        key, val = args[0].lower(), args[1]
        try:
            if key in {"tokens", "max-tokens", "max_tokens"}:
                if val.lower() in {"0", "off", "none", "unlimited", "inf"}:
                    self.max_new_tokens = None
                    self.console.print("max_new_tokens = unlimited")
                else:
                    self.max_new_tokens = max(1, int(val))
                    self.console.print(f"max_new_tokens = {self.max_new_tokens}")
            elif key in {"temp", "temperature"}:
                self.temperature = max(0.0, float(val))
                self.console.print(f"temperature = {self.temperature}")
            elif key in {"top-k", "top_k", "topk"}:
                self.top_k = max(0, int(val))
                self.console.print(f"top_k = {self.top_k}")
            elif key in {"thinking", "show-thinking"}:
                self.show_thinking = val.lower() in {"1", "true", "on", "yes"}
                self.console.print(f"show_thinking = {self.show_thinking}")
            elif key in {"reasoning", "enable-thinking", "think"}:
                self.enable_thinking = val.lower() in {"1", "true", "on", "yes"}
                self.console.print(f"reasoning (enable_thinking) = {self.enable_thinking}")
            elif key in {"cpu-moe", "cpu_moe", "cmoe"}:
                self.cpu_moe = val.lower() in {"1", "true", "on", "yes"}
                self.console.print(
                    f"cpu_moe = {self.cpu_moe} (takes effect on next /load)"
                )
            elif key in {"ctx", "ctx-size"}:
                self.ctx_size = max(256, int(val))
                self.console.print(
                    f"ctx_size = {self.ctx_size} (takes effect on next /load)"
                )
            elif key in {"ngl", "gpu-layers"}:
                self.gpu_layers = val
                self.console.print(
                    f"gpu_layers = {self.gpu_layers} (takes effect on next /load)"
                )
            else:
                self.console.print(f"[red]Unknown setting:[/red] {rich_escape(key)}")
        except ValueError:
            self.console.print(f"[red]Invalid value for {key}:[/red] {rich_escape(val)}")

    def handle_command(self, line: str) -> bool:
        """Execute a `/` command. Returns False when the wizard should exit."""
        raw = line.strip()
        try:
            parts = shlex.split(raw)
        except ValueError:
            parts = raw.split()
        cmd = parts[0].lower()
        rest = raw[len(parts[0]) :].strip()
        args = parts[1:]

        if cmd in {"/exit", "/quit", "exit", "quit"}:
            return False
        if cmd in {"/help", "/?"}:
            self._show_help()
            return True
        if cmd == "/status":
            self._show_status()
            return True
        if cmd == "/unload":
            if not self.unload_active(announce=True):
                self.console.print("No model is currently loaded.")
            return True
        if cmd == "/load":
            self.guided_load_wizard(preselected_model=args[0] if args else None)
            return True
        if cmd == "/clear":
            self.history.clear()
            self.console.print("Conversation history cleared (model remains loaded).")
            return True
        if cmd == "/models":
            models = self.registry.list_models()
            if not models:
                self.console.print("No models installed yet.")
            else:
                table = Table(title="Installed Offline Models")
                table.add_column("ID", style="bold cyan")
                table.add_column("Backend")
                table.add_column("Size", justify="right")
                for m in models:
                    is_gguf = is_gguf_model_dir(Path(m.local_path))
                    b = "llama.cpp (GGUF)" if is_gguf else "transformers"
                    table.add_row(m.id, b, _format_bytes(m.size_bytes))
                self.console.print(table)
            return True
        if cmd == "/kb":
            self._handle_kb_command(rest)
            return True
        if cmd == "/search":
            if not rest:
                self.console.print("Usage: [bold]/search <query>[/bold]")
                return True
            try:
                hits = search_knowledge(
                    self.config, self.registry, rest, source_id=self.active_kb, limit=5
                )
            except KnowledgeNotFoundError as exc:
                self.console.print(f"[red]{rich_escape(str(exc))}[/red]")
                return True
            if not hits:
                self.console.print(f"No offline results for {rest!r}.")
                return True
            table = Table(title=f"Offline Search: {rest}")
            table.add_column("Source", style="cyan")
            table.add_column("Title", style="bold green")
            table.add_column("Snippet")
            for h in hits:
                table.add_row(
                    rich_escape(str(h["source_id"])),
                    rich_escape(str(h["title"])),
                    rich_escape(str(h["snippet"])),
                )
            self.console.print(table)
            return True
        if cmd == "/read":
            if len(args) < 2:
                self.console.print("Usage: [bold]/read <source_id> <title_or_key>[/bold]")
                return True
            source_id = args[0]
            doc_id = " ".join(args[1:])
            try:
                doc = get_document(self.config, self.registry, source_id, doc_id)
            except KnowledgeNotFoundError as exc:
                self.console.print(f"[red]{rich_escape(str(exc))}[/red]")
                return True
            if doc is None:
                self.console.print(f"Article {doc_id!r} not found in {source_id!r}.")
                return True
            self.console.print(
                Panel(
                    rich_escape(doc["body"][:4000]),
                    title=f"{rich_escape(doc['title'])} [{rich_escape(doc['source_id'])}]",
                    border_style="cyan",
                )
            )
            return True
        if cmd == "/system":
            if not rest:
                self.console.print(f"System prompt: {rich_escape(self.system_prompt)}")
            else:
                self.system_prompt = rest
                self.console.print("System prompt updated.")
            return True
        if cmd == "/set":
            self._handle_set_command(args)
            return True

        self.console.print(f"[yellow]Unknown command:[/yellow] {rich_escape(cmd)} (try /help)")
        return True

    def send_message(self, user_input: str) -> None:
        """Send a user message to the loaded model with live token streaming and TPS display."""
        if self.session is None or not self.session.is_loaded:
            self.console.print(
                "[yellow]No model is loaded.[/yellow] Run [bold]/load[/bold] to load one first."
            )
            return

        rag_hits: list[dict[str, Any]] = []
        effective_user_msg = user_input
        if self.active_kb and self.top_k > 0:
            try:
                rag_hits = search_knowledge(
                    self.config,
                    self.registry,
                    user_input,
                    source_id=self.active_kb,
                    limit=self.top_k,
                )
            except KnowledgeNotFoundError:
                rag_hits = []
            if rag_hits:
                contexts = [
                    {"title": h["title"], "source": h["source_id"], "snippet": h["snippet"]}
                    for h in rag_hits
                ]
                effective_user_msg = format_rag_prompt(user_input, contexts)
                titles = ", ".join(h["title"] for h in rag_hits)
                self.console.print(f"[dim]Sources ({self.active_kb}): {rich_escape(titles)}[/dim]")

        messages: list[dict[str, str]] = []
        if self.system_prompt:
            messages.append({"role": "system", "content": self.system_prompt})
        messages.extend(self.history)
        messages.append({"role": "user", "content": effective_user_msg})

        state = {"started_content": False, "thinking_started": False, "thinking_chunks": 0}
        self.console.print("[bold green]Assistant>[/bold green] ", end="")

        def _on_thinking(piece: str) -> None:
            if self.show_thinking:
                if not state["thinking_started"]:
                    sys.stdout.write("\n\x1b[2m[Thinking]\n")
                    state["thinking_started"] = True
                sys.stdout.write(piece)
                sys.stdout.flush()
            else:
                state["thinking_chunks"] += 1
                if not state["thinking_started"]:
                    sys.stdout.write("(thinking...)")
                    sys.stdout.flush()
                    state["thinking_started"] = True

        def _on_token(piece: str) -> None:
            if not state["started_content"]:
                if state["thinking_started"]:
                    if self.show_thinking:
                        sys.stdout.write("\n[/Thinking]\x1b[0m\n\n")
                    else:
                        sys.stdout.write("\r" + " " * 20 + "\r")
                state["started_content"] = True
            sys.stdout.write(piece)
            sys.stdout.flush()

        try:
            result = self.session.chat(
                messages,
                max_new_tokens=self.max_new_tokens,
                temperature=self.temperature,
                on_token=_on_token,
                on_thinking=_on_thinking,
                show_thinking=self.show_thinking,
                enable_thinking=self.enable_thinking,
            )
        except (SessionError, GgufError) as exc:
            if state["thinking_started"] and self.show_thinking and not state["started_content"]:
                sys.stdout.write("\x1b[0m")
            sys.stdout.write("\n")
            sys.stdout.flush()
            self.console.print(f"[bold red]Generation error:[/bold red] {rich_escape(str(exc))}")
            return

        if not state["started_content"] and state["thinking_started"]:
            if self.show_thinking:
                sys.stdout.write("\n[/Thinking]\x1b[0m")
            else:
                sys.stdout.write("\r" + " " * 20 + "\r")
        sys.stdout.write("\n")
        sys.stdout.flush()

        self.console.print(f"[dim][{result.format_stats()}][/dim]")
        if result.text:
            self.history.append({"role": "user", "content": user_input})
            self.history.append({"role": "assistant", "content": result.text})

    def _prompt_prefix(self) -> str:
        if self.session is not None and self.session.is_loaded:
            kb_tag = f" + {self.active_kb}" if self.active_kb else ""
            label = rich_escape(self.session.display_label)
            return f"[bold cyan][{label}{kb_tag}] You>[/bold cyan] "
        kb_tag = f" ({self.active_kb})" if self.active_kb else ""
        return f"[bold yellow][no model loaded{kb_tag}] >[/bold yellow] "

    def run(
        self,
        *,
        initial_model: str | None = None,
        initial_kb: str | None = None,
        initial_gguf: str | None = None,
        skip_startup_prompt: bool = False,
    ) -> None:
        """Run the interactive wizard loop with guaranteed unload on exit or interrupt."""
        self.console.print(
            Panel(
                "Offline emergency AI & knowledge workspace (strictly in the local data root).\n"
                "Models stay loaded in memory across turns and unload automatically on "
                "[bold]/unload[/bold], [bold]/exit[/bold], or [bold]Ctrl+C[/bold].\n"
                "Type [bold cyan]/help[/bold cyan] for commands.",
                title="OpenRedundancy Interactive Wizard",
                border_style="cyan",
            )
        )

        if initial_kb:
            self._handle_kb_command(initial_kb)

        try:
            if initial_model:
                self.load_model(initial_model, gguf_file=initial_gguf)
            elif not skip_startup_prompt:
                self.guided_load_wizard()

            while True:
                try:
                    user_line = self.console.input(self._prompt_prefix()).strip()
                except (EOFError, KeyboardInterrupt):
                    self.console.print("\nExiting wizard...")
                    break

                if not user_line:
                    continue
                if user_line.startswith("/") or user_line.lower() in {"exit", "quit"}:
                    if not self.handle_command(user_line):
                        break
                    continue
                self.send_message(user_line)
        finally:
            self.unload_active(announce=True)
