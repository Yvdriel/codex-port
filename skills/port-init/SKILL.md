---
name: port-init
description: Create or update a game port profile, acceptance roadmap and local state for Codex Port. Use for first setup or a requested replan. Never launch workers during setup.
---

# Prepare one game

Use the installed launcher `~/.agents/skills/port-init/run` from the game directory. Keep the current working directory.

1. Identify the game repository root and read applicable instructions, README, linked handover, existing roadmap, source layout, tests and local evidence indexes. For a new project use the selected folder. Never scan sibling games. Respect active supervisors, stop files and checkout policy.
2. Establish the full requested release goal, target platform, supported modes and exclusions. Ask only for decisions that the project cannot settle. Use authorized local materials. Keep reference data and machine-specific paths out of Git.
3. Read [the project format](format.md). Generate `.port/profile.toml` and `.port/roadmap.json`. Preserve existing milestone and task IDs. Split the whole goal into independently verifiable cases, with precise ownership and dependencies. Include playable end-to-end checks for the final milestone. Prefer evidence reuse and a minimal repeatable case before broad implementation.
4. Use real, deterministic, non-destructive local check commands. Inspect their entry points. Require a positive result marker that excludes empty test selections. Never allow a worker to edit its judge. Separate recorded comparisons from live observations and unit tests. Do not silently substitute weaker evidence. If a necessary check is missing, create a scoped acceptance harness when authorized or surface the exact gap. Never use a placeholder success. Split known discrepancies into independently testable steps. Keep broader acceptance intact. Put concrete controls before missing evidence gates and configure unavailable_exit for missing inputs. Check which cases are actionable with the imported prerequisites. Never treat a queue of missing review files as launch ready.
5. For a project in progress, map existing verified candidates to their stable IDs. Review the underlying evidence against the current working tree, including uncommitted changes. Follow the [migration format](format.md#existing-projects). Preserve the distinction between local, replay, live and interaction evidence. Keep unsupported, stale and partial cases pending. Never promote browser selections, inferred results, known discrepancies or a single fixture covering part of a task.
6. From the root run `~/.agents/skills/port-init/run init`. Report imported versus pending counts, evidence gaps, check commands and remaining constraints. Preserve the existing roadmaps and handover. Recommend a fresh session for `$port-start`. End here.
