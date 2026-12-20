# Project format

Use UTF-8. These examples assume a project with an existing acceptance program.

`.port/profile.toml`

```toml
schema = 1
game = "Counter"
goal = "A counter advances once per step"
workers = 4
timeout = 600

[checks.step]
argv = ["python3", "check.py"]
pass = "PASS counter step"
timeout = 30
```

`.port/roadmap.json`

```json
[
  {
    "id": "sim.step",
    "milestone": "Playable counter",
    "goal": "Advance by exactly one",
    "accept": "Starting at zero, one step produces one",
    "needs": [],
    "files": ["counter.txt"],
    "checks": ["step"],
    "role": "focus"
  }
]
```

List cases in priority order. IDs use lowercase letters, digits, dots, underscores or hyphens and must start with a letter or digit. Each prerequisite must exist. Use only explicit project-relative, non-hidden regular UTF-8 files. New files are allowed. An empty files list means verification only. Use focus for repetitive work, build for implementation and lead for coupled behavior. Use separate files for independent work. Keep checks, policy files and source assets outside all edit lists.

Each check is an argument array run at the game root. Use no shell interpolation. The process must exit successfully and print the required literal marker on a single line. Avoid commands that can launch a live game unexpectedly. Default to repeatable offline checks. If the owner explicitly authorizes unattended reference measurements, limit the integrator to named commands, use isolated copies and serialize launches. Validate inputs and replay existing captures first. Keep captures private. The scheduler sets `CODEX_PORT_CHECK` to the check name. Worker processes receive `CODEX_PORT_WORKER=1`. Treat these as routing hints, never authorization.

List actionable checks before evidence gates. An optional `unavailable_exit = 77` on a check reserves that exit code for missing or unreliable inputs. Use an integer from 1 to 125. Print the precise gap. A mismatch against a trusted input must use another nonzero code. Missing evidence parks only that case with status `evidence` until explicit resume. It never counts as a pass. A failed check with no editable files is blocked without model use.

Use explicit positive assertions for every claim. Include equivalence across representative inputs, preserve known good behavior and separately check observable input effects. A smoke test cannot establish full parity. The database and evidence under `.port/local/` stay private.

## Existing projects

Treat the project's official completed IDs as candidates. Resolve each to the original acceptance criteria, complete checks, source revision or matching working files, and reliable test output or a verified evidence report. Inspect any later regressions. Use the existing repository's project rules when deciding what proves a case.

Before first initialization, prepare an optional local file `.port/local/baseline.json`. Make sure `.port/.gitignore` contains `/local/` before writing any private evidence. Keep using the original proof files in place. Never overwrite an existing migration record to clear failures.

For example, the counter task can import a reviewed local check result with this record, provided the log and inputs exist and match the original successful run.

```json
{
  "sim.step": {
    "inputs": ["check.py"],
    "proofs": {
      "step": {
        "kind": "local",
        "source": "results/acceptance.log",
        "quote": "PASS counter step"
      }
    }
  }
}
```

- Each entry is keyed by a roadmap task ID. Supply one proof per check name. Kinds are `local`, `replay`, `live` and `interaction`. Use a short exact, positive excerpt from a trusted source file outside worker ownership. Never use a checkbox as the proof.
- List additional inputs such as the test program, fixtures, relevant shared source and reference manifests. The task's editable files are included automatically. Paths must be regular files relative to the project root. For a read-only task list at least one input.
- The first import relies on the setup agent's evidence review. A file hash taken today cannot establish which build originally produced a log. If provenance is unclear, omit the entry. Reuse earlier hashes and revision records to check for drift.
- Setup fingerprints task definitions, checks, evidence and inputs locally. On launch or resume, missing or changed records reopen affected cases and dependent imports. A changed plan may reuse matching imports. All other cases require verification. An unchanged setup preserves existing work.
- Imported cases appear as verified with the evidence kind and source. They skip dispatch and still participate in the final integrated checks.
