# Project format

Use UTF-8. These examples assume a project with an existing acceptance program.

`.port/profile.toml`

```toml
schema = 1
game = "Counter"
goal = "A counter advances once per step"
workers = 4
timeout = 600
repairs_per_file = 1  # Up to 8. Overlapping repairs of one file land one by one.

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

List extra project-relative inputs in `inputs` on a task or check. Include fixtures, build registration files and data loaded dynamically. The scheduler fingerprints owned paths, command files and statically discoverable local Python imports. An input may be absent until supplied. Inputs confer no edit rights. An input may be a pattern such as `src/**/*.rs` for sources the scheduler cannot trace, such as Rust modules or assets loaded by name. Patterns are project-relative, start with a literal directory and skip hidden and linked paths. An entry that names an existing file exactly is tracked as that file, even when it contains `*`, `?` or `[`. A new matching file reopens the cases that list the pattern. An edit is also tried against the offline checks of verified cases that rest on the edited file. Only tracked inputs show which cases those are, so a missing entry leaves a break undetected until the final run.

During a trial, checks receive `CODEX_PORT_CHANGED_FILES` as a JSON list of changed project paths. Use it to verify that the build includes the proposed files and run relevant behavioral checks. The scheduler clears this variable outside trials.

Each check is an argument array run at the game root. Use no shell interpolation. The process must exit successfully and print the required literal marker on a single line. Set top-level `exact_markers = true` to require the marker as the whole line. Without it a line that contains the marker passes, so a diagnostic that quotes the marker can pass by mistake. Turning this rule on or off rechecks every case. Avoid commands that can launch a live game unexpectedly. Default to repeatable offline checks. If the owner explicitly authorizes unattended reference measurements, limit the integrator to named commands, use isolated copies and serialize launches. Validate inputs and replay existing captures first. Keep captures private. The scheduler sets `CODEX_PORT_CHECK` to the check name. The lease filename under `.port/local/` is in `CODEX_PORT_LEASE`. Worker processes receive `CODEX_PORT_WORKER=1`. Treat these as routing hints, never authorization.

List actionable checks before evidence gates. An optional `unavailable_exit = 77` on a check reserves that exit code for missing or unreliable inputs. Use an integer from 1 to 125. Print the precise gap. To classify it, also print one line `PORT_GAP {"kind": "capture", "detail": "what is missing", "fields": ["field"]}`. Kinds are `capture`, `fixture`, `permission`, `ownership`, `runner`, `conflict` and `environment`. A mismatch against a trusted input must use another nonzero code. A check that compares a long sequence in order can print one line `PORT_PROGRESS N` on failure, where N is the position of the first difference. A repair that raises N is then kept, although the check still fails, and the next repair starts from there. Never report a count of matches, because an edit could raise it by breaking an earlier position. Missing evidence parks only that case with status `evidence` until relevant inputs change. It never counts as a pass. A failed check with no editable files is blocked without model use, unless verification is enabled and a lead can name the source at fault. An optional `invalid_exit` on the experiment runner reserves another exit code for an experiment the runner rejects before measuring anything. Use it for tests that do not build, lack an assertion or carry a malformed header. Never use it for a failed assertion.

Use explicit positive assertions for every claim. Include equivalence across representative inputs, preserve known good behavior and separately check observable input effects. A smoke test cannot establish full parity. The database and evidence under `.port/local/` stay private.

## Automatic evidence

Opt in per task. Keep the existing proof check last. The scheduler tries every
required command first. If the last one explicitly signals a missing receipt,
the verification planner can assemble a reproducible alternative. Invalid
measurements and failed prerequisites cannot be skipped.

In the profile, configure an offline proof reader and trusted checks. Only
include reference commands the owner authorized. Keep the default lookahead
of zero unless checking the proof file early is safe.

```toml
[verification]
controls = ["counter_boundary"]
references = ["original_counter"]
lookahead = 1

[checks.receipt]
argv = ["python3", "receipt.py"]
pass = "REVIEWED"
unavailable_exit = 77

[checks.counter_boundary]
argv = ["python3", "boundary.py"]
pass = "BOUNDARY MATCHED"

[checks.original_counter]
argv = ["python3", "paired_counter.py"]
pass = "TWO RUNS MATCHED"
```

Add the following fields to one roadmap item. Retain all earlier checks.

```json
{
  "checks": ["counter_boundary", "receipt"],
  "evidence_gate": "receipt",
  "missing_marker": "No signed receipt for counter",
  "references": ["original_counter"],
  "comparison": {"kind": "native", "fields": ["value", "wraparound"]}
}
```

Each gate belongs to one case. A configured missing marker must appear on
one line of the check's output when the unavailable exit is returned. Keep
stale or damaged inputs distinct from a missing receipt. Set
`external_evidence` to an explanation when the original signoff remains mandatory, as for publication.

The planner can select earlier controls on the task, shared offline controls,
and references listed by both the project and task. Each experiment identifies
the fields it measures. The integrator serializes references separately from offline checks and saves each
result. A separate read-only reviewer cites every field before acceptance
and distinguishes a broken experiment from a real discrepancy. A native
field requires a repeated original comparison in its step. Use `interaction`
for observable interactions and `audit` for measurable inventory or quality
requirements. Neither can replace native measurements.

Use at most 12 steps per plan. Group related checks and leave the blocker empty when only the scheduler's own review remains. Keep missing observations and external approval requirements explicit.

An approving reviewer returns one citation per exact field. The one-based step and check must appear in `measurement_logs`. Each citation needs a distinct explanation of the assertion, fixture and result. For structured output, print one line such as `PORT_MEASUREMENT {"value":1}` and cite the marker alone as `measurement`. For a paired native experiment use `PORT_OBSERVATIONS` and the trusted runner's separate paired marker. Alternatively cite an exact `test NAME ... ok` or `Matched N ...` line. A named native check without field-specific measurements covers at most one field. A generic success marker never suffices.

### Project-specific experiments

Optionally add `guide = "tools/verification.md"` and `runner = "experiment"`
to `[verification]`. Supply a dedicated `[checks.experiment]` with a fixed argv,
positive marker and timeout. The guide describes the supported experiment
format, fixtures and observations. The command receives `CODEX_PORT_SPEC`,
an absolute path to a private JSON file with `id`, `goal`, `fields`, `checks`
and `test`. The latter is a proposed test body or declarative recipe.
Prefer data-only experiments. Treat every value as untrusted. Do not execute
model-selected shell commands. Any executable test needs a project-provided
isolation boundary for both compilation and execution, with no unsandboxed
fallback. Never permit a test author to modify the original verifier.

If the adapter itself verifies independent paired observations, set
`paired_marker` to a separate literal line emitted only after matching the
original input, both reference runs and current measurements. Filter
untrusted output so it cannot produce that marker. Leave this option unset
for ordinary tests.

An optional `prober` in `[verification]` names a dedicated check that observes
the reference on request. It runs in the reference lane and reads a JSON file
from `CODEX_PORT_SPEC` with `id`, `capture`, `goal`, `fields`, `input` and
`script`. It must validate the script against a fixed read-only grammar, refuse
anything else with a nonzero exit, repeat the observation, and store agreeing
results under `.port/local/references/<capture>/<digest>/` with a `hashes.json`
manifest. Use the unavailable exit when the reference itself is missing.
Describe the script format in the guide. Configure it only with the owner's
explicit authorization for unattended reference runs.
Set `parallel_probes = { prefixes = [TEXT], lanes = 1..8 }` when scripts that start
with one of them give the same result under any load. They then run at the same
time. `CODEX_PORT_LEASE` names the lease each one must check.

Set `offline_lanes = 1..8` in `[verification]` when offline checks can run at
the same time in one checkout. They must share a build configuration and keep
their output in private folders. `CODEX_PORT_LEASE` is then `offline-check.json`
or `offline-check-<n>.json`.

An optional `recorder = ["collect", "record"]` in `[verification]` splits
recording from comparing. Both are dedicated checks and read `CODEX_PORT_SPEC`.
`collect` gets `{"check": NAME}` and never touches the reference. If that
comparison misses a recording, it prints `PORT_RECORD ITEM` on its own line.
It passes either way. `record` gets `{"check": NAME, "item": ITEM}`, holds the
reference lane and makes only that recording. It uses the unavailable exit when
no agreeing recording exists. It must store the result outside
`.port/local/references` and outside every tracked input. The comparison moves
it there on first use, because a new capture reopens parked cases. With a
recorder every check in `references` runs outside the reference lane and must
refuse to observe the reference itself.

An optional top-level `agent` is `"codex"` (the default) or `"claude"`. It names
the command line that runs every model turn. Changing it changes the plan
version. Pause and run init first.

Optional `[models]` and `[efforts]` tables set the model and reasoning
effort per role (`focus`, `build`, `lead`) or per job (`plan`, `review`,
`triage`, `diff`, `native`). A job wins over a role. `native` is a repair of a
case whose comparison kind is native. Changing them changes the plan version.
Higher effort takes longer. Top-level `timeout` ends one model turn, after 600
seconds by default. Use about 1800 with `high`.
With `agent = "claude"` only names that start with `claude-` count. Any other
entry falls back to `claude-opus-5-6`. Its efforts are `low`, `medium`, `high`,
`xhigh` and `max`.

An optional top-level `shared` list names source that no case owns and that a
repair may borrow, such as `shared = ["src/**/*.rs", "!src/driver.rs"]`. A
leading `!` excludes. Exclude every file that judges a case, such as a script
driver, a test helper compiled into the game or a reporter. Files in a task's
`files`, check programs and the guide are never shared. Changing this list
changes the plan version. Pause and run init first.

An optional top-level `[budget]` table takes `tokens` and `stall_tokens` as
non-negative integers. `tokens` caps reported tokens per start or resume.
`stall_tokens` stops model work after that many tokens without progress.
Each case counts twice at most, for its first verified result and its first
retained repair since the start or resume. It defaults to 10,000,000. Zero
disables either.

The scheduler stores plans, repairs and review references in the local
database under the plan version. Inspect the report and experiment logs in
`.port/local/runs/`. A failed review can request a revised plan. Planning is
bounded to three rounds. Each case gets at most 12 planner and reviewer
answers until its inputs change or one of its own repairs is kept. Then it
parks as `exhausted`. A check or experiment that fails again after two
retained repairs parks its case as `conflict`, as does any failure after 12
retained repairs of one case. Edits that a case could pass on without an evidence review
are judged by a separate read-only thread before their trial. A rejection counts
as an ordinary failure. An explicit missing input parks the case after
available steps run. An empty plan with no concrete reason gets a lead
assessment. A changed input lets the planner revisit the gap once. Broken
experiments still go to review. On an
implementation blocker or three ordinary failures, one lead can split the
repair into smaller steps within the original ownership. Repeated blockers
stay visible until relevant inputs change. Quota handling is separate. Up to eight idle slots
can prepare direct successors when lookahead is enabled. Prerequisites still
gate experiments and implementation. Projects can store immutable pairs in
`.port/local/references/<check>/<input-digest>/` with a `hashes.json` manifest.
The scheduler considers captures from the case's allowed references and prerequisite cases. List additional reusable capture names in the task's `capture_sources` array. This grants no launch permission. A changed manifest or capture file among them can wake an unresolved case. So can a capture a saved plan step names.
A reference named `ref.load` matches both `ref.load/<digest>` and
`load/<digest>`. The planner sees both names in the capture inventory.
The review fingerprint includes files under both names when a selected
control or required check uses that reference.

A project runner can support an explicit cross-case replay. Start the first
line of the experiment with `// replay <check> <digest>`, followed by any
runner-specific selectors. For example, `// replay load DIGEST` selects
`.port/local/references/load/DIGEST/` using the exact directory name.
The scheduler fingerprints that capture even when no named control selects
it. The runner must validate the digest, paired inputs and observations.
This header grants no permission to launch a reference.

The manifest alone never counts as proof. The integrated pass reruns measurements
and reopens all invalidated reviews in one pass before completion. An input that
changes during that pass repeats it once.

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
