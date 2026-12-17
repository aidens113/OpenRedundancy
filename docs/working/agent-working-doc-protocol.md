# Agent Working Document Protocol

Status: Active
Status detail: Installed from the MeritPrompts template on 2026-12-17 for OpenRedundancy.
Created: 2026-12-17
Last updated: 2026-12-17
Owner: Senior supervisor agent
Scope: How the supervisor and workers use `docs/working/` as durable memory and as the coordination substrate for multi-agent work.
Paired document: none
Related: [AGENTS.md](../../AGENTS.md), [working document index](./README.md)

The normative sections below, [The Protocol](#the-protocol) and
[Agent Operating Rules](#agent-operating-rules), apply to every working document in this
repository.

---

## Current State

**Adopted.** Working documents follow the header block, `Current State`, and ledger format
below. The index in [README.md](./README.md) is generated from the documents' headers by
`node tools/merit/working-docs-audit.mjs --update`, and the same tool without
`--update` checks every document against this protocol.

**Not done:** none.

**Blockers:** none.

---

## Why This Exists

Agent context does not survive a session. Workers share no context with each other or with the
supervisor. A worker's completion report is a claim, not a record. Working documents are
therefore the only channel through which one agent's knowledge reaches the next, and they have
to be treated as a durable data structure rather than as prose that accumulates: current truth
kept separate from history, status machine-readable, and every document small enough to read
inside a task budget.

---

## The Protocol

### Directory layout

```text
docs/working/
  README.md                              index of every working document
  <effort-slug>.md                       the working document
  <effort-slug>/
    reports/<agent-label>.md             worker write-back, one file per agent
    archive/YYYY-MM-DD-<topic>.md        compacted history
```

The per-effort subdirectory is created only when it is needed: when workers are dispatched, or
at the first compaction.

### Header block

Every working document opens with an H1 followed by this block, one field per line, no blank
lines between fields:

```text
Status: <controlled value>
Status detail: <one sentence>
Created: YYYY-MM-DD
Last updated: YYYY-MM-DD
Owner: <role, agent, or area>
Scope: <one or two lines>
Paired document: <path in another repository, or "none">
Related: <links>
```

`Status` takes exactly one of: `Active`, `Paused`, `Blocked`, `Complete`, `Superseded`,
`Archived`, `Unclassified`. Nuance belongs in `Status detail`, never in the `Status` value.

### Section order

1. `## Current State` — required, authoritative, under 150 lines.
2. Reference sections — objective, design, ownership, invariants, phases.
3. `## Worker Briefs` — when workers are dispatched.
4. `## Work Ledger` — append-only history.
5. `## Open Questions` — unresolved decisions, each owned by someone.

`Current State` is rewritten in place. If `Current State` and a ledger entry disagree,
`Current State` wins and the ledger entry is history.

### Work Ledger entries

Append one entry per completed unit of work. Keep each under 15 lines.

```text
### YYYY-MM-DD — <short title>
- Agent: <supervisor | worker label>
- Changed: <files or modules>
- Why: <one or two lines>
- Validation: `<exact command>` -> <actual observed result>
- Outcome: Accepted | Partial | Reverted | Blocked
- Follow-up: <next action, or "none">
```

The `Validation` line records the command that ran and what it actually printed. "Worker
reported success" is not a validation result and must not appear. If nothing was run, write
`not validated` and say why.

### Compaction

When a document passes 800 lines, or its ledger passes 20 entries, the next agent to touch it
compacts before doing anything else: fold settled outcomes into `Current State`, move
superseded detail into `docs/working/<effort-slug>/archive/YYYY-MM-DD-<topic>.md`, leave a
one-line pointer, and record the compaction in the ledger.

### Worker briefs and reports

Parallel workers must never edit the same file. Partition briefs by file, never by topic.

- The supervisor writes a brief into the working document **before** dispatch, under
  `## Worker Briefs`.
- Each worker writes its findings to `docs/working/<effort-slug>/reports/<agent-label>.md`.
- Workers never edit `Current State` or the `Work Ledger`.
- The supervisor reads the reports, independently verifies the claims, merges the outcome into
  `Current State`, and appends the ledger entry.

### Index

`docs/working/README.md` lists every working document, grouped by status. Regenerate it in the
same work unit with `node tools/merit/working-docs-audit.mjs --update`, then run
`node tools/merit/working-docs-audit.mjs` without `--update` to confirm `working-docs: passed`.

### Durability

Working documents are tracked in git and committed as part of the work that changes them, not
batched at the end.

---

## Agent Operating Rules

**Starting a task, as the senior supervisor agent**

1. Read `AGENTS.md` and the matching runtime guide (`CLAUDE.md`, `CODEX.md`, or `GEMINI.md`).
2. Read [docs/working/README.md](./README.md) and pick the relevant document.
3. Read that document's `Current State` and nothing else yet.
4. Read deeper sections, the ledger, or the archive only when the task demands it.

**Starting a task, as a worker**

Read your brief, the files it names, and the `Current State` of the working document it points
to. Nothing else.

**Ending a task**

Update `Current State`, append the ledger entry, regenerate the index, and commit.

---

## Work Ledger

### 2026-12-17 — Protocol adopted
- Agent: supervisor
- Changed: `docs/working/agent-working-doc-protocol.md`, `AGENTS.md`, `CLAUDE.md`, `CODEX.md`, `GEMINI.md`, `.claude/`, `.agents/`, `tools/merit/`
- Why: repository bootstrapped with project-local MeritPrompts scaffolding.
- Validation: not validated (pending initial index generation and audit run in bootstrap effort).
- Outcome: Accepted
- Follow-up: run `node tools/merit/working-docs-audit.mjs --update` and verify audit passes.

---

## Open Questions

None.
