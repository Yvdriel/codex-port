---
name: port-init
description: Create or update a game port profile, acceptance roadmap and local state for Codex Port. Use for first setup or a requested replan. Never launch workers during setup.
---

# Prepare one game

Use the installed launcher `~/.agents/skills/port-init/run` from the game directory. Keep the current working directory.

1. Identify the game repository root and read applicable instructions, README, linked handover, existing roadmap, source layout, tests and local evidence indexes. For a new project use the selected folder. Never scan sibling games. Respect active supervisors, stop files and checkout policy.
2. Establish the full requested release goal, target platform, supported modes and exclusions. Ask only for decisions that the project cannot settle. Use authorized local materials. Keep reference data and machine-specific paths out of Git.
3. Read [the project format](format.md). Generate `.port/profile.toml` and `.port/roadmap.json`. Preserve existing milestone and task IDs. Split the whole goal into independently verifiable cases, with precise ownership and dependencies. Include playable end-to-end checks for the final milestone. Prefer evidence reuse and a minimal repeatable case before broad implementation.
4. Use real, deterministic, non-destructive local check commands. Inspect their entry points. Require a positive result marker that excludes empty test selections. Never allow a worker to edit its judge. Separate recorded comparisons from live observations and unit tests. Do not silently substitute weaker evidence. If a necessary check is missing, create a scoped acceptance harness when authorized or surface the exact gap. Never use a placeholder success.
5. From the root run `~/.agents/skills/port-init/run init`. Report the generated plan, check commands and remaining constraints. Recommend a fresh session for `$port-start`. End here.
