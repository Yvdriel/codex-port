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

Each check is an argument array run at the game root. Use no shell interpolation. The process must exit successfully and print the required literal marker on a single line. Avoid commands that can launch a live game unexpectedly. Configure only repeatable offline checks for unattended operation. Use separately authorized reference observations as local fixtures, with provenance and input validation. Keep them out of source control.

Use explicit positive assertions for every claim. Include equivalence across representative inputs, preserve known good behavior and separately check observable input effects. A smoke test cannot establish full parity. Changing the plan requeues every case. The database and evidence under `.port/local/` stay private.
