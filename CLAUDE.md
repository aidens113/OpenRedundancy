@AGENTS.md

# OpenRedundancy: Claude Code specifics

Start a task with `/resume` and end it with `/handoff`, then `/clear`. Everything durable belongs
in `AGENTS.md` or MeritPrompts's global rules, not here.

- Project-local MeritPrompts hooks, agent definitions, and skills live under `.claude/` and are
  wired in `.claude/settings.json` so this repository stays self-contained even offline.
- Use `.venv/Scripts/python.exe` (located on `F:`) for Python commands, `pytest`, and `ruff`.
  Always keep `PIP_CACHE_DIR` and `HF_HOME` pointed inside `F:\openmodels\OpenRedundancy\data\`.
- Local MeritPrompts tools live at `tools/merit/` (mirrors `D:/MeritClaude/tools/`):
  `node tools/merit/branch.mjs` and `node tools/merit/working-docs-audit.mjs`.
