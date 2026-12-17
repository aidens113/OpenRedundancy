# Working Document Index

Every working document in this repository is listed here, grouped by the
`Status` field of its header block. This index is derived from those headers
and regenerated when a document is created, retired, or re-statused; edit the
document's header, not this table. Read it first, pick the relevant document,
then read that document's `Current State` section before anything else.

Format, status vocabulary, ledger rules, worker briefs, and cross-repository
pairing are defined in
[Agent Working Document Protocol](./agent-working-doc-protocol.md).

## Active

| Document | Owner | Lines | Scope | Paired |
| --- | --- | --- | --- | --- |
| [agent-working-doc-protocol.md](./agent-working-doc-protocol.md) | Senior supervisor agent | 171 | How the supervisor and workers use `docs/working/` as durable memory and as the coordination substrate for multi-agent work. | none |

## Complete

| Document | Owner | Lines | Scope | Paired |
| --- | --- | --- | --- | --- |
| [bootstrap-openredundancy.md](./bootstrap-openredundancy.md) | Lead supervisor | 83 | Set up OpenRedundancy with project-local MeritPrompts hooks/files, F-drive enforced storage, multi-type Hugging Face transformers CLI, offline Wikipedia/knowledge FTS5 engine, and automated tests. | none |

⚠ marks documents over the 800-line compaction threshold (0 of 2 here).
Compact them the next time work touches them; do not schedule a bulk rewrite.
