# OpenRedundancy: Codex specifics

Read [AGENTS.md](AGENTS.md) for project rules and validation commands. Install global
MeritPrompts rules with `node D:/MeritClaude/install.mjs --codex --apply` before starting the
session.

Use the routing table in `D:/MeritClaude/CODEX.md`: GPT-6.1 Sol Max lead/heavy review, Sol Medium
standard workers, Sol High sub-supervisors, Luna High discovery/mechanical work, and Terra
Medium visual/writing work. Honor user selections and runtime availability. Do not duplicate
the model table here; keep project-specific overrides below. GPT-6.1 Sol Max is the ceiling;
never use Astra, including for fallbacks or review.

- Run Python checks through `.venv/Scripts/python.exe` in the repository; never install models,
  datasets, or caches outside the data root (default `data\`, override `OPENREDUNDANCY_HOME`).
- Project-local MeritPrompts tools are available at `tools/merit/branch.mjs` and
  `tools/merit/working-docs-audit.mjs`.
- Read relevant global lessons explicitly under `D:/MeritClaude/lessons/global/`; Claude's
  `@file` imports do not load them in Codex.
