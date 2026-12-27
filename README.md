# Codex Port

Plan and verify a game port from a local checkout. Codex Port gives each game its own roadmap, resumable queue and live dashboard. Install the Codex skills once and run them from any initialized game directory.

**Early release.** Use a trusted, backed-up checkout. The scheduler writes source files and runs your checks locally. A long run can consume significant Codex usage. The project includes a tiny counter example and no game data.

## Install

Use macOS or Linux, Python 3.11 or later and a signed-in [Codex CLI](https://learn.chatgpt.com/docs/app-server) with App Server support. The runtime uses the Python standard library. The installer links the skills into `~/.agents/skills` and refuses to replace other installations.

```sh
git clone https://github.com/Yvdriel/codex-port.git
cd codex-port
./install.sh
```

Keep this checkout in place. Start a new Codex session in the game project.

| Command | Effect |
| --- | --- |
| `$port-init` | Inspect the local project and create a validated plan. Stop after setup. |
| `$port-start` | In a fresh session, launch the scheduler and get the dashboard URL. |
| `$port-status` | Read progress, evidence and blockers without dispatching work. |
| `$port-resume` | Reconcile interrupted attempts and retry gaps whose inputs changed. |

The skills resolve the tooling from the installation and the project from the current directory. Lookup stops at the nearest Git root. Setup runs from the project root.

## Try it without model usage

From the tooling checkout, run this sample unchanged. Its checks already pass, so the scheduler never needs a Codex turn.

```sh
port="$PWD/bin/port"
example=$(mktemp -d)
mkdir "$example/.port"
cp examples/counter/profile.toml examples/counter/roadmap.json "$example/.port/"
cp examples/counter/check.py examples/counter/counter.txt "$example/"
cd "$example"
"$port" init
"$port" start
"$port" status
"$port" dashboard
```

Open the printed loopback address. Stop the standalone dashboard with Ctrl+C. Each checkout gets its own database and a dynamically allocated port. A background run keeps its dashboard available when blocked. A new run publishes its own URL and retires the old listener. A standalone dashboard can share the database without holding the scheduler lock.

## Operation

The same CLI is available at `~/.agents/skills/port-start/run`. For example, from a game checkout:

```sh
port="$HOME/.agents/skills/port-start/run"
"$port" start --background
"$port" status
"$port" pause
# After the run has paused and you intend to continue
"$port" resume --background
```

A foreground run stays attached. A background run uses a detached local process. The dashboard reads current state and listens for event notifications. The local database, attempt folders and supervisor log stay in `.port/local/`. Keep this directory private. Check logs and backup files may contain sensitive project material.

### Independent implementation

Add `--build-ahead NAME` to start or resume to use a smoke check from `verification.controls`. Pick a fast offline check that exercises a working build. This mode is opt-in per launch. The supervisor preserves it across scheduler restarts.

When a case has editable files and an explicit missing-proof marker, the scheduler can ask for an independent implementation pass before prerequisites finish. It skips existing proof, external signoff and invalid receipts. A case with editable files and no proof gate qualifies too while its prerequisites are open. Its own checks must fail first and pass in the trial. If the files change after an applied early edit, the marker is dropped and the case can get another pass. Builders share the normal worker limit and file reservations. They must support edits with local evidence. Proposals get the same review before their trial as ordinary repairs, and a rejected one counts as failed. The integrator tries each proposal against the named smoke check and the case's offline controls, restoring the original files on failure or interruption. A concurrent edit stops recovery for inspection.

The scheduler retries temporary builder errors up to three attempts with increasing delays. Failed and declined proposals wait for changed inputs. The dashboard lists applied changes separately. A case stays pending until its prerequisites and all normal checks pass. Only the integrated acceptance run can finish the project.

### Plan and verification

[Project format and examples](skills/port-init/format.md) describe `.port/profile.toml` and `.port/roadmap.json`. Review both before the first run. Commit them only if appropriate for your game. Keep local installations, private paths, captures and saves outside public history.

For an existing game, setup can [import reviewed evidence](skills/port-init/format.md#existing-projects) by stable task ID. The optional local baseline stays out of Git. The reviewer establishes whether each result covers the current case. The scheduler checks its excerpt, fingerprints the files and reopens stale imports. It never uses browser selections as evidence.

1. Among ready cases the scheduler starts the one that holds back the most later cases, then roadmap order. It respects dependencies, the configured worker limit and exclusive file ownership during a repair. Cases that share a file check and plan at the same time. A repair waits until no other one holds its files, the longest wait first, and if they changed the case checks again first. Set `repairs_per_file` in the profile to 2 to 8 to let that many repairs of one file overlap. Trials still run one at a time. If the file moved meanwhile, an edit lands only if its exact text is still there once and the failure still exists without it. Otherwise the case checks again, which costs no failed attempt. A review of the edits then covers the edits, not what another repair changed around them. The worker limit counts Codex sessions. A case waiting for a check lane holds none. Every pending case starts with a local check. A passing case costs no model turn.
2. On an actionable failure, a fresh read-only Codex thread proposes exact text replacements. The scheduler checks file ownership and original hashes. For a case without a proof gate a second read-only lead thread then judges the exact edits before they are tried. It also judges edits of a gated case to a file that a case without a gate reads, and any new file such a case creates. It accepts or rejects. A rejection counts as a failed repair and its reason goes to the next worker. The next worker also gets the edits a trial undid, with the failure that remained, because they may have solved the first of several causes. A trial keeps an edit that fixes some of several failing experiments and breaks none. It also keeps one after which the failing check reports a higher `PORT_PROGRESS`. The next review then names the next cause. The review of edits costs one extra turn per proposal, and none for edits that cannot apply. An approval is never stored and covers only the files as they were judged. The scheduler then saves the previous contents, applies the change and reruns the case. If its checks pass, the trial also runs the offline checks of every other verified case that rests on a changed file, and rolls back if one fails. These cover the case's own checks and those of its saved plan, never a proof gate, an experiment or a reference. After two minutes it starts no more of them, except checks whose case already kept a repair for them. The cases it left out reopen, as every case does whose input an edit changed. A check that also fails on the restored files was broken before. Its case is reopened and the repair is tried again. This costs no failed attempt the first time. The trial sees only tracked inputs. A break through any other file surfaces in the final run. One offline check and one named reference can run concurrently. Writes wait for complete check batches and exclude all checks. A waiting write goes before new check batches.
3. Missing inputs can return a configured `unavailable_exit` to park a case as `evidence` until a relevant input changes. The scheduler checks for new inputs at resume, once a minute during a run and when the queue drains. An input that arrives while the last check or model turn of a case is still running also reopens it. Output that checks rewrite on every run reopens a case once until the next verified case or retained repair. A pass counts only for the tracked inputs its check batch started with. If one changes before the pass is saved, the case is checked again and a repair stays in place. Repeated changes to a file no case owns are taken for check output and accepted the second time. Changes to source that a case owns never are. A case whose passes keep meeting such changes parks as `conflict` on the third in a row, until the next launch or a new `.port/local/recheck/<task-id>` file. A failing case with no editable files blocks without calling a model. In a verification-enabled project a lead first gets one chance to name the source at fault. The scheduler lends those files for the repair as it does for a handoff. Without a located source the case parks with an `ownership` gap. Independent cases continue while a failed attempt waits. The default worker timeout is 600 seconds. Repeated failures escalate to a lead model on the third attempt. In a verification-enabled project, a lead gets one chance to split a stalled implementation into smaller repairs after an explicit blocker or three ordinary failures. Otherwise the case parks. Worker quota errors get up to five retries with jitter, and five new ones after a restart. The delay ceilings are 60, 120, 240, 480 and 960 seconds. A sixth consecutive quota error parks the case. An error that says when to try again means the whole account is out. Then no case parks, no turn starts for an hour, and the run asks again every hour until it works. `resume` asks at once. Quota errors never count as repair failures. Those of a reviewer count apart, because a completed proposal does not end them. Checks and their output never trigger quota backoff.
4. Once all cases pass, the scheduler reruns every referenced check on the integrated checkout. A regression reopens the case and its dependents. The run then continues, so one pass reports every regression. It skips a check once all its cases are reopened, because those cases run it again themselves. A check that cannot start ends the pass. A check that fails in three final runs without a retained repair in between, while its cases pass on their own, parks those cases as `conflict` and ends the pass. If a tracked input changes during the pass, the scheduler repeats it once. The second time the same files count as check output, unless a case owns them. Any other change then stops the run. Completion covers the declared acceptance cases only. Extend the plan with `$port-init` if it misses behavior. A changed plan retains matching cases and their history. The first run after upgrading rechecks old passes that lack input fingerprints. Reported token totals and saved attempts survive the upgrade.

For a new external input that the scheduler cannot see, write a short, distinct description of the change to `.port/local/recheck/<task-id>` before resuming. The planner and a diagnosis receive the file path as an untrusted evidence lead. A plan with a concrete missing input runs its available checks and waits for a change. Failed measurements still go to independent review. The case still needs all its checks and approvals. An unchanged signal has no effect.

The default concurrency is eight, configurable from one to 32. For an existing queue, put one integer in `.port/local/workers` before start or resume. It overrides the profile on this machine without invalidating progress. Remove that file to restore the profile setting on the next launch. Start small. An optional `[models]` table maps `focus`, `build` and `lead` to Codex model IDs. Defaults are GPT-6 Luna, GPT-6.2 Sol and GPT-6.3 Astra. Missing catalog entries fall back to the catalog default. An optional `[efforts]` table takes the same keys and a reasoning effort the model supports. Both tables also take `plan`, `review`, `triage`, `diff` and `native`, which win over the role. `native` is a repair of a case that compares with the original. Without a setting a turn uses medium effort, or the lowest for `focus`. After two failures the lead model works at its highest standard effort, whatever the tables say. Availability depends on your account. Each ephemeral thread requests compaction at 48,000 tokens. Workers disable configured MCP servers and apps for the thread and reject any remaining MCP tools or resources before starting a turn. These settings leave the user's configuration intact.

Set top-level `agent = "claude"` in the profile to run every turn with a signed-in [Claude Code](https://code.claude.com/docs) instead of Codex. Turns then use Claude Opus 5.6, and share that account's limits with your own sessions. A Claude worker gets only the Read, Grep and Glob tools inside the project. It has no shell, starts without user settings or MCP servers, and saves no session. The project's `AGENTS.md` is added to its prompt. When the account is out, the run waits and tries again every hour, as with Codex.

### Gaps, handoffs and budgets

Every parked case stores why. A gap has a kind, the acceptance fields it affects and a short detail. Kinds are `capture`, `fixture`, `permission`, `ownership`, `runner`, `conflict`, `environment`, `signoff`, `exhausted`, `repair`, `check` and `evidence`. Planners and reviewers state gaps as data. A plan reaches review when it lists none, whatever its wording. A check can classify its own missing input by printing `PORT_GAP {"kind": "capture", "detail": "...", "fields": []}` before its unavailable exit. `port gaps` lists parked cases, most blocking first, with the next action per kind. The blocked summary counts them by kind.

A planner that revises a plan names the steps it keeps by number, and the integrator copies them. A reviewer cites measurements for the fields that are proven, on any verdict. Those fields keep their credit while the cited measurement stays the same. A revised plan keeps their steps and only has to supply the rest. A failed experiment no longer stops the later steps of its plan. The reviewer sees all results in one round. A runner can reserve `invalid_exit` for an experiment it rejects, such as a test that does not compile. Such a step goes back to the planner with its log. It costs no review and no planning round, up to three times per case between reviews. A check or experiment that fails again after two retained repairs of its case parks the case as `conflict` before another worker starts. So does any failure after 12 retained repairs of one case. The usual cause is two cases that need opposite behavior from one file. A parked case is checked again when its inputs change, and gets new repairs after a new `.port/local/recheck/<task-id>` file. These counts last for one start or resume, survive a supervisor restart and end for a case whose definition changes. A case gets at most 12 planner and reviewer answers until its inputs change or one of its own repairs is kept. Then it parks as `exhausted`. A diagnosis or a review of proposed edits does not count.

A worker that finds the fault in source another case owns returns `handoff` paths. The scheduler lends up to twelve such files until that repair is verified. The repair waits until no active case holds them, also when a lead's diagnosis asked for the files. A repair that turns out to need more files gets them added, up to the same limit. A later repair can borrow again. It never lends a check program or the guide. Source that no case owns can be lent when `shared` in `profile.toml` lists it. A source another case owns can be lent even when the case or its checks list it in `inputs`, match it with a pattern or import it. In a verification-enabled project a refused handoff first gets a lead assessment. For the verified owners of a lent file the trial has no time limit and also runs their references. Once a repair changed a lent file, the borrowing case is rechecked whenever that file changes.

A planner or reviewer that reports an `ownership` gap, or a `runner` gap that names project source, no longer parks the case at once. The case gets a diagnosis and one repair that makes the measurement possible, then a new plan. This happens at most twice per case. The trial of such a repair, and of any edit to shared source, tries the offline checks of every verified case, because no case names what it depends on. The time limit still applies, so the final run stays the last guard.

`[budget]` in the profile limits spend. `tokens` caps reported tokens per start or resume. The default of zero means no cap. `stall_tokens` stops model work after that many tokens without progress. Only the first verified result and the first retained repair of each case per start or resume count as progress. Repeating either does not. It defaults to 10,000,000. Zero disables it. A supervisor restart keeps both budgets. Status shows `tokens_since_progress` and `last_progress`. A halted case stays pending.

### Probes and captures

Set `prober` in `[verification]` to a dedicated check that observes the reference. A planner can then request up to four probes per plan instead of listing a capture gap. A probe names the fields, an existing project file as input and a script in the project's own format. A repair or diagnosis that needs an observation says so, and the planner gets that request at most twice until a repair is kept or the inputs change. A diagnosis that finds a step of the plan itself wrong hands it to the planner within the same limit. A reviewer that stops on a missing recording also hands it to the planner while plans and probes are left. Workers never run it. The integrator runs the prober in the serialized reference lane with the request in `CODEX_PORT_SPEC`, before the case joins a check batch, so edits continue meanwhile. `parallel_probes = { prefixes = ["# clicks "], lanes = 4 }` lets scripts with such a prefix run at the same time, each with its own `probe-<n>.json` lease. Use it only for observations that do not depend on time or load. The prober validates the script, observes the reference and stores agreeing results under `.port/local/references/probe.<case>/<digest>/` with a `hashes.json` manifest. A new capture triggers a new plan that measures the current build against it. That cycle does not use up a planning round. Each case gets at most forty probes. A probe cut off by a pause runs again after the restart and counts twice. A rejected probe returns its reason for a corrected plan. An unavailable reference parks the case with the prober's gap. With lookahead, probes of prepared cases run before their prerequisites finish. If such an early probe fails or finds no reference, the reason goes to the next planner once the case is ready. A prober executes scripts a model wrote. Make it accept a small read-only grammar and nothing else.

Set `offline_lanes` in `[verification]` to run up to eight offline checks at the same time. The default is one. Edits still wait until every check has finished. Use it only when the checks share a build configuration and write nothing outside private folders.

Set `recorder = ["collect", "record"]` in `[verification]` when a `references` check can miss several recordings. The first check names the next missing recording of one comparison, the second makes exactly that one. The comparisons themselves then only replay saved recordings, outside the reference lane. A case records what its checks miss before it joins a check batch, one recording at a time, so other cases can use the lane in between and edits continue. While the lane is idle, the scheduler records for later cases, those that block the most first. That never parks a case and never keeps a run alive. Status names the comparison under `recording`.

Add `--only CASE[,CASE]` to start or resume to work on the named cases alone. Every other case keeps its state. Use it to measure one case before reopening a large queue.

### Independent verification

[Automatic evidence](skills/port-init/format.md#automatic-evidence) is optional. When an original receipt is missing, a read-only test author selects trusted controls or proposes private experiments for a project-specific runner. A different thread reviews measurements against every required field. The integrator retains exclusive write access and runs the final checks. Native observations require paired comparisons. Missing permissions or unavailable measurements stay open.

The dashboard displays planning, checking and review activity alongside the original roadmap. Expand a case for experiment goals, repair steps and its latest report. An optional lookahead prepares upcoming tests in idle worker slots.

### Safety and recovery

- **Checks execute as your local user, outside the worker sandbox.** A check can execute code proposed by a model. Review the project, check programs and edit scopes. Use a disposable environment without secrets for untrusted code. Avoid destructive commands and network actions. Live checks require explicit authorization for the named comparisons and isolated, serialized execution by the integrator.
- Use only authorized local materials. Respect project instructions and include only code or data you can redistribute. This tool never commits, pushes or publishes a game's files.
- Keep acceptance programs independent of worker-editable files. A check must exit zero and print its configured literal marker. Choose a marker produced only by a real successful assertion. Use unique, repeatable checks. A successful smoke test establishes only its own scope.
- Both ordinary repairs and early proposals use a reversible trial. Failed checks and interruptions restore owned changes. If a repair passes its failing check and only later proof is missing, the repair can stay pending that proof. Review the diff before committing. Interrupted writes leave an integration journal. Mixed edits require manual reconciliation with the saved originals. Avoid editing the same files during a run.
- The watchdog monitors the scheduler heartbeat. It retries unexpected scheduler exits up to three times and resets that budget after five minutes of healthy runtime. A reconciliation failure or plan change stops recovery with the specific reason and a nonzero foreground exit. It cannot recover its own termination, a powered-off machine or a missing credential. Use status and explicit resume after an interruption. If a check was interrupted, confirm its process has stopped before reconciling its lease.
- There is no guarantee of uninterrupted service. A paused or blocked run is incomplete. Keep the saved database and resolve any reported blocker before resuming.

## Test

```sh
python3.11 -m unittest discover -s tests -v
```

Use your installed Python 3.11+ interpreter. Tests exercise a fake Codex App Server, temporary game directories and a local dashboard.

[MIT license](LICENSE)
