---
name: devbox-context-budget
description: Prepare bounded worker packets, evidence-based handoffs and durable checkpoints when coordinating or resuming multi-agent feature work.
---

Send each worker the objective, relevant acceptance IDs and constraints, owned files and symbols, dependency and contract references, open findings, and checks it can run. Start from a fresh context when the CLI permits and the packet is sufficient. Reuse a worker's context for a focused follow-up when helpful. The coordinator can summarize the state without a dedicated summarizer agent.

Search for relevant symbols before reading full files. Send links to unchanged records. Capture long output in a project-local log, retain the command's actual exit status and include useful failure excerpts. To recover evidence, inspect the raw log or rerun the original command directly. With RTK, use `rtk proxy <command> ...` for unfiltered output. For commands with side effects, preserve the original log instead of replaying the command.

Ask for a handoff with task ID, files, behavior, checks and actual results, remaining uncertainty and next action. At a phase boundary or before handing off a session, only the coordinator updates the project-local checkpoint. Include the objective and user constraints, snapshot identity, tasks and file owners, contracts and architecture decisions, open findings and blockers, checks run with results, pending decisions and installation approvals, next actions and authoritative file references. Reconcile the checkpoint with the current tree and evidence on resume.

A checkpoint helps a later session recover state. Writing it leaves the live conversation intact. Native CLI compaction is a separate client operation. A lower model price changes cost per token. Selective retrieval and shorter output can reduce the number of tokens consumed. Do not infer savings without measurement, change the configured model, or impose context sizes or compaction thresholds.
