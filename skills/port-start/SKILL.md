---
name: port-start
description: Start a validated Codex Port project and its live dashboard after an explicit request to begin work. Excludes setup, status and recovery.
---

# Launch the roadmap

Use the installed launcher `~/.agents/skills/port-start/run` from the game directory. Keep the current working directory.

Find the nearest initialized project within the repository. Read its instructions, profile, roadmap and only the handover sections needed for current boundaries. Check prior supervisors, external stop markers and ownership conflicts. Inspect the check commands and their effects. The local scheduler executes them outside the Codex worker sandbox. Run only trusted, authorized projects and checks. Do not change project permissions, bypass a pause or start a competing queue.

Check the ready phase and eligible cases with `~/.agents/skills/port-start/run status`. Distinguish actionable checks from missing evidence. Only use explicitly authorized named live checks under the integrator, with saved captures first. Workers stay offline. A case waiting for evidence is incomplete. Report the actual gap if nothing can run.

For a verification-enabled project inspect the project's guide, experiment runner and reference allowlist. Check that the launch environment supports the configured isolation and worker processes. Respect any required platform approval. Never disable isolation. The supervisor owns planning, test generation, independent coverage review and bounded replanning. Leave gaps open when the required observations are unavailable.

Run `~/.agents/skills/port-start/run start --background` once. When the user or project requests independent implementation, append `--build-ahead NAME` using the project's trusted offline smoke control from `verification.controls`. Report the returned dashboard URL and verify the phase with `~/.agents/skills/port-start/run status`. The process owns the whole plan after dispatch. Distinguish launch from verified completion. If background processes are unavailable, explain the constraint. Do not loop in chat or start additional agents.
