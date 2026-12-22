---
name: port-resume
description: Resume a paused, interrupted or blocked Codex Port run after an explicit resume request. Excludes first launch and passive status requests.
---

# Recover a run

Use the installed launcher `~/.agents/skills/port-resume/run` from the game directory. Keep the current working directory.

Inspect `~/.agents/skills/port-resume/run status`, project instructions, outstanding blockers, changed inputs and any integration journal. Recheck local commands and their effects before resuming. Confirm no scheduler holds the run lock. A detached dashboard may still serve a blocked run without holding that lock. Resolve any mixed integration with its saved originals and current diff, preserving unrelated edits. Respect external stop markers, refusals and project-specific ownership. If the profile changed, use setup to validate the revised plan. Never erase state to get past a blocker.

Run `~/.agents/skills/port-resume/run gaps` first. Resolve the gaps that hold back the most cases before resuming. A resume with unchanged gaps spends tokens and parks again. After a tooling or profile change that reopens many cases, append `--only CASE` to try one case first and report its token use before a full resume. For automatic evidence, inspect the saved plan and reviewer report for the first blocker. Confirm availability of required inputs and experiment isolation. Preserve the plan, measurements and original acceptance requirements. Respect the same reference permissions as a fresh launch.

Only on explicit resume run `~/.agents/skills/port-resume/run resume --background`. When the user or project requests independent implementation, append `--build-ahead NAME` using the project's trusted offline smoke control from `verification.controls`. This clears the tool's own pause marker, retries changed inputs and rechecks the full plan before completion. Preserve unchanged blockers. When an external prerequisite actually changes, record the change in `.port/local/recheck/<task-id>` if no tracked file reflects it. This requests rechecking and never grants approval. Return the URL and current phase. Never imply success from a launch alone.
