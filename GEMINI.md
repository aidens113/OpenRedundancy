# OpenRedundancy: Gemini (Antigravity) specifics

Read [AGENTS.md](AGENTS.md) for project rules and validation commands. Install global
MeritPrompts rules and subagents with `node D:/MeritClaude/install.mjs --gemini --apply` before
starting the session (project-local subagent copies also live in `.agents/agents/`).

Do not use Orchestrator mode. Use `D:/MeritClaude/GEMINI.md` for routing:
- **Gemini track:** **Gemini 4 Neon (High)** for lead and `supervisor`; `worker-heavy` (High),
  `worker` (Medium), and `worker-light` / `research` (Low) by difficulty.
- **Claude track (when running Claude models in Antigravity):** **Claude Opus 5.5 (`xhigh`)**
  for lead and `supervisor`; **Opus 5.5 (`high`)** for `worker-heavy`, **Sonnet 5.5 (`medium`)**
  for `worker`, and **Haiku 5.5** (or **Sonnet 5.5 `low`**) for `worker-light` / `research`.

Honor user selections and runtime availability; do not duplicate the routing tables here.

- On Windows PowerShell 5.1, use `;` rather than `&&` for command chaining, and run Python
  checks through `.venv/Scripts/python.exe`.
- Project-local MeritPrompts tools are available at `tools/merit/branch.mjs` and
  `tools/merit/working-docs-audit.mjs` (in addition to `D:/MeritClaude/tools/`).
- Read relevant global lessons explicitly under `D:/MeritClaude/lessons/global/`; Antigravity
  does not expand Claude Code's `@file` imports.
