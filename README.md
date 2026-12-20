# agent-runner-orchestration

A script-based orchestrator that dispatches small, well-specified work items ("slices") to pluggable command-line coding agents, each working in its own git worktree, and carries the result through build, tests, pull request, review and merge. This README is written from the code of a working setup. Names and paths are shown as they appear in the shared copy of the repo; `<repo-dir>` is the folder holding the scripts, queues and state files, and `<main-repo>` / `<web-repo>` are the two checkouts the runners work on.

Machine-specific values (paths, toolchain, repos, models, backends) live in one config file. Copy `config.example.json` to `config.json`, edit it, and point `AGENT_RUNNER_CONFIG` at it. Python scripts read it through `config.py` and shell scripts through `config.sh`. Environment overrides use the `AGENT_RUNNER_` prefix. Section 9 lists what has to be configured.

> **Status of this copy.** This is a working setup shared for reference, not a packaged tool. It was built for one C++/Qt project on Windows (Git Bash, MSVC, Qt, ccache) and one web client, and some of that project shows through:
> - Worker prompts, pack builders, PR policy checks and some file prefixes (`overnight`, `webatrice`) still describe the original project. Expect to rewrite them for yours.
> - The gateway has two built-in backend adapters: an opencode-style JSON stream and `claude -p`. Config drives commands, models, quota patterns and cooldowns. A different kind of CLI needs a small adapter (see *Adding a backend*).
> - Some Windows paths are still in the scripts: Git Bash, the VS Build Tools `vcvars64` and the CMake bin directory.
> - A few helper scripts referenced by the PR gate were not included (`flash-gate.py`, `owned.sh`, `spec-check.py`, `plan-log.sh`). The scripts that call them have to be adapted or have those calls removed.
> - `*-workflow.py` use top-level `await`. They are loaded by the host that runs them, so `python -m py_compile` rejects them.

Note on file names: the shared copy groups scripts into folders (`runners/`, `gateway/`, `lifecycle/`, `queue-tools/`, `build/`, `worktrees/`, `pr-flow/`, `examples/`). The behavior described below comes from the original flat layout; section 11 lists every file.

## 1. What it is and what problem it solves

The runner turns a backlog of slices into reviewed, merged pull requests with little human involvement. A deterministic Python process owns scheduling, file ownership, retries, state and merging. A model-driven agent (any CLI agent you can wrap as a backend) does the work inside one bounded session per slice and returns a structured JSON receipt. Everything around the agent is scripts: pack the context, prepare a worktree, scaffold tests, gate, build, test, push, open the PR, review, merge.

The problem it addresses is running several agents at once on one machine without them colliding: on files (ownership checks and claims), on CPU, RAM, commit charge and disk (build slots, memory and disk guards), on model quotas (per-backend cooldowns), and on hung processes (stall detection, restarts at safe breakpoints).

Two runners share one design:

- `runners/desktop-runner.py`: a C++ desktop client and server lane. Builds with CMake/Ninja/MSVC, tests with the project's test targets.
- `runners/web-runner.py`: a web client lane (npm, Vite, Vitest) with a smaller throttle.

Each has its own queue, state file, log, status page, stop switch and control file, derived from a per-runner prefix (for example `desktop-*`, `web-*`).

## 2. Architecture

```mermaid
flowchart TD
    Q[Queue JSON<br/>items, depends_on, files, spec, model] --> R
    CF[Control file<br/>one-shot admin requests] --> R
    SW[Stop switch file] --> R
    R[Runner main loop<br/>asyncio, one process per lane]
    R -->|launch order + gates:<br/>deps done, files not owned,<br/>free RAM, worker cap,<br/>no quota cooldown| W[Slice worker task]
    R -->|one task per PR| D[PR drain: rebase, CI, audit, review, merge]
    R -->|work running low| RF[Refill controller<br/>agent proposes new queue items]
    RF --> Q
    W --> P[Pack step<br/>claim file + recycled worktree + context pack]
    P --> WT[(Git worktree<br/>per slice)]
    W --> GW[Agent gateway]
    D --> GW
    RF --> GW
    GW -->|backend A, e.g. opencode CLI| A1[Agent session<br/>isolated data dir per session]
    GW -->|backend B, e.g. claude CLI| A2[Agent session<br/>model chosen per role or item]
    A1 --> WK[Agent works in worktree]
    A2 --> WK
    WK -->|build and test wrappers| BS[Build slot<br/>slots, commit guard, disk guard, ccache]
    BS --> T[Build + tests]
    T --> G[Fast gate + pre-PR script]
    G --> PR[git push + gh pr create]
    PR --> D
    D -->|approve + green + safe| M[squash merge, pinned to head SHA]
    D -->|changes needed| FX[PR fixer agent via gateway]
    FX --> PR
    M --> ST[(State JSON, JSONL log, status.md)]
    R --> ST
```

Process layout: one long-lived asyncio process per runner. Slice workers, PR drain tasks and the refill job are asyncio tasks in that process. Each model call spawns a CLI subprocess with the worktree as its working directory. Shell steps (pack, scaffold, gate, build, test) run as subprocesses of the runner or of the agent.

"Lane" is used in this document for a model route chosen by the gateway (backend A versus backend B). Separately, the gateway keeps a pool of N isolated data directories for the opencode backend (default 10), so concurrent sessions do not share one SQLite database. That pool is called "opencode lanes" below.

## 3. Slice lifecycle

A queue item carries: `slug`, `priority`, `kind`, `depends_on`, `title`, `files`, `test_target`, `sibling_tests`, `grep`, `spec`, and optionally `row` or `outside_waves` (the source of the work), `design_doc` and `design_lines`, `needs_audit` and `audit_prompt`, `model` / `claude_model` / `opencode_model`, `extra_hunks`, `blockers`. The web queue's items add `vitest_specs`, `sockatrice_touched`, `datatrice_touched`, `i18n_touched`, `spec_doc`. See `examples/example-queue.json`.

Slice states in the state file: `pending`, `running`, `pr_open`, `done`, `quarantined`, plus `parent_in_flight` for items listed in the queue's `parent_in_flight` array. PR records have their own: `watching`, `fixing_review`, `awaiting_rereview`, `merged`, `merged_external`, `quarantined`.

### 3.1 Choosing what to launch (each tick, default every 90 s)

The loop reloads the queue from disk, applies any control file, saves state (which merges in another runner's changes, see section 10), requeues slices owned by dead runners, reconciles with GitHub, and starts a non-blocking PR drain. Then, unless the stop switch exists, a hold or handoff was requested, or the primary backend is in quota cooldown, it launches slices:

1. Free slots = `max_concurrent_workers` minus the larger of running tasks and active local worktrees (so a retiring runner's worktrees still count).
2. If free RAM is below `min_free_ram_gb`, nothing launches this tick (rechecked before each launch).
3. Candidates are sorted by `priority`, then "hotspot first" (a slice touching a file that many pending slices also touch goes first, since those form a serial chain), then queue order.
4. A candidate is skipped if it is not `pending`, its own backend is in cooldown, any `depends_on` slice is not `done` (read from the queue on disk), or an open PR or active claim owns any of its files.
5. The runner starts the worker task and sleeps 5 s so claim writes serialize.

Startup validation rejects unknown `depends_on` slugs. `--dry-run` prints what would launch and exits.

### 3.2 The worker task

1. Mark the slice `running`, `attempts += 1`, and record the runner pid and process creation time (to tell a live owner from a reused pid).
2. Optional read-only audit (`needs_audit`): an auditor session writes a report to `<repo-dir>/scratch/audit-<slug>.md` (reused if present) and it is appended to the context pack.
3. Pack step, no model: under a pack lock, delete any stale branch, take a worktree through the recycle script (reuse a finished, already-built worktree if possible, else create one), write the claim file `claims/<slug>.json`, and build a context pack `.flash-pack.md` (plan row, verbatim code hunks around matching tokens, test hits, build commands). Exit code 3 means a file collision: the slice returns to `pending` with no model cost.
4. Scaffold step, no model: write test skeletons and insert their names alphabetically into CMake lists, LF line endings only.
5. A stateful worker session starts with a standing prompt of strict rules (scope, extra-file ownership check, no card-name branches in the original project, build only named targets, run the gate and pre-PR script, open a PR with a `## Still manual` section, never merge, always finish with a JSON receipt). The text of `config/worker-prompt-rules.md` (config key `worker_prompt_rules`) is appended to that prompt. It holds speed rules: batch tool calls, read only the ranges the pack points at, build only the slice's target, and wrap up or write a handoff note at about 60 minutes. The first turn: replace scaffold tests with real ones, implement, iterate on one target, then build and test all targets, gate, commit, push, open the PR. Receipt: `status` (`pr_opened` or `blocked`), `pr_number`, `head_sha`, `tests_passed`, `summary`, and for blocked `blocker` and `needed_files`.
   On opencode workers a wrap-up nudge fires after `nudge_after_sec` (default 3600). `opencode run` takes one prompt per process, so the gateway stops the run and continues the same session with a wrap-up instruction for the remaining time.
6. Stall or timeout recovery: if the worker stalls or times out and the worktree has uncommitted changes or new commits, a fresh "unstick" session continues in the same worktree with the git status in its prompt. With no edits the slice fails.
7. Verification loop (up to `max_fix_turns`, default 2): run the fast gate, list open PRs, look for one whose head branch is the slug. If the gate passes, the PR exists and the receipt says `pr_opened`, mark `pr_open`, store PR number and head SHA, release the worktree and archive the claim. Otherwise send a fix turn listing exactly what failed. A `blocked` receipt ends the loop.
8. Failure handling:
   - Quota hit: the gateway starts a cooldown for that backend, the slice returns to `pending`, the attempt count is rolled back, and the claim is released (a kept claim would block the slug and its files forever).
   - Transient failure (SQLite busy or locked, git lock or ref errors, a timed-out worktree command, connection resets, pack-step errors): the slice returns to `pending` with its attempt rolled back and a `retry_after` time. The backoff is 30 s doubling per try, capped at 600 s. After 6 transient failures (3 for pack-step failures) only that slice is quarantined. Transient failures never pause a backend.
   - Pack breaker: 3 pack-step failures within 300 s across all slices point to a shared cause such as a git lock, so new dispatch pauses for 420 s.
   - The transient and pack failure counters are cleared when a slice reaches `pr_open` or `done`.
   - Any other exception: the slice is `quarantined` with a reason and the worktree is released. If the worker said `blocked`, the runner tries to re-spec it (add the needed files) or skips it.
   Quarantine is a stop state, cleared only by a control file (section 5.3).

### 3.3 PR drain

One task per open PR, guarded by a per-PR claim (section 8). In order:

1. Conflicting: auto-rebase through a conflict-resolver session.
2. CI red: rerun failed jobs once (flake), then dispatch a fixer up to `max_fix_turns`, then quarantine.
3. External review comments or `CHANGES_REQUESTED`: dispatch a fixer for unaddressed comments, or hold for re-review.
4. Wait for CI green (or none) and `mergeable == MERGEABLE`. GitHub reports UNKNOWN briefly after a sibling merge; the runner re-polls once.
5. Deterministic policy audit (`pr-flow/pr-audit-diff.py`). Failure sends a fixer. A PR failing only on a missing `Still manual` section is patched by the runner at merge time.
6. Independent review by a separate read-only session returning `verdict`, `risk`, `plan_conformance`, `issues`. Reviewer timeouts retry on the next tick (twice). During a quota cooldown an approval already given for the same head SHA is reused.
7. Merge only if `verdict == APPROVE`, plan conformance is true, risk is not high and there are no issues. A live recheck (not draft, no CHANGES_REQUESTED, head SHA unchanged) runs under a merge lock, then `gh pr merge --squash --match-head-commit <sha>`.
8. `REQUEST_CHANGES` with non-high risk: dispatch a fixer (counts against `fix_turns`). Anything else is quarantined with the review reason.
9. After a merge: mark the slice `done`, append to `merged_prs`, queue unfinished follow-up parts listed in the PR body, release the worktree, fetch the base branch.

Fixers are capped by a semaphore of 3 because they build code; reviews are not capped. During a quota cooldown, model steps wait but non-model steps continue.

### 3.4 Termination

The loop ends at the deadline (`max_runtime_hours` or `--max-hours`), when the stop switch is set and everything has drained, when a hold was requested and nothing is running, or when the queue is drained and the refill controller reports exhaustion. It then waits for running workers and PR tasks and does a final drain (skipped after a handoff).

## 4. The gateway (`gateway/agent_gateway.py`)

The gateway is the only place that knows about model backends. The runner asks for a role (`worker`, `recovery`, `review`, `audit`, `pr_conflict`, `pr_fix`) and gets a session object with a call interface and a `conversation_id` for multi-turn continuity.

### 4.1 Backends and selection

The shared copy ships these backends, all as CLI subprocesses; they are examples, selected and configured in `config.json`:

- opencode CLI: JSON event streaming; models named in the `opencode` section of the config. In the original setup the default model for this backend was a free-tier model called SubQ Savant (`subq-savant-1.4-free`), and the runners were first built around it; that is where the setup came from, and it is only one example model.
- claude CLI: `claude -p` with model, effort, max turns, allowed tools and permission mode per role. Reviewers and auditors get read-only tools (`Read,Grep,Glob`) with `dontAsk`; workers get `Bash,Read,Edit,Write,Grep,Glob` with `acceptEdits`.
- A host-injected callable backend (the original code can run inside a workflow host that supplies an `agent()` function). Not used in standalone runs.

`--backend` takes a backend name or `auto` (config backend, else the host callable if present, else the default CLI). Per-item routing: with the opencode primary backend, an item's `opencode_model` or a `model` starting with `claude:`, `ag:` or `opencode:` selects the backend for that item's worker and recovery sessions. A `claude:sonnet` item runs on the claude CLI while the rest of the fleet stays on opencode. With the claude primary backend, `claude_model` or `model` is used the same way. Reviews, audits and PR fixes use the primary backend's per-role model unless overridden (`--model` overrides all roles of the opencode backend).

### 4.2 Quota detection

- Only error events and stderr are scanned, never the model's own text (transcripts may mention "429" legitimately).
- opencode: any error event with HTTP status 429, or error text matching a regex for: hit your limit, rate limit, 5-hour, weekly limit, usage limit, too many requests, 429, overloaded. The patterns come from each backend's `quota_patterns` in the config; opencode's own `provider.go-active` event also counts as quota.
- claude: the same regex on stderr, or on stdout when the result JSON has `is_error: true`.
- Each error is classified as `quota`, `transient` or neither. Transient errors (SQLite busy or locked, git lock errors, connection resets, cancelled input requests) are retried inside the gateway with jittered backoff (10 s doubling, capped at 120 s, up to 4 attempts, only while enough of the call's timeout is left). A retry continues the existing session rather than restarting it, and no cooldown starts.
- A quota hit raises a quota error tagged with the backend. The runner sets a cooldown for that backend only (300 s default for opencode, 1800 s for claude, configurable), increments `quota_pauses` in telemetry and logs it. A cap on one backend does not pause the other.
- While the primary backend is cooling down, no new slices launch; a per-item check skips only items on the capped backend. A slice caught by quota goes back to `pending` without losing an attempt.

### 4.3 Stall detection

- Each call has a total timeout (worker 5400 s, fix 3600 s, review 1800 s in the sample desktop config) and a stall timeout (`stall_timeout_sec`: 1800 s desktop, 900 s web).
- opencode: reads the event stream in 30 s chunks; no event for `stall_timeout_sec` raises a stall error.
- claude: watches the session transcript file; progress is a size change or a modification in the last 120 s. On a stall the process is killed.
- The host-callable backend uses a watchdog that checks every 90 s.
- A stalled worker with edits goes to a recovery session (3.2 step 6).
- claude-CLI sessions get `CLAUDE_CODE_AUTO_COMPACT_WINDOW` from `AGENT_RUNNER_CLAUDE_COMPACT_WINDOW` (default 200000), so long sessions compact earlier.
- opencode worker sessions run with `OPENCODE_CONFIG` pointing at `config/opencode.worker.json` (config key `opencode_worker_config`) unless the variable is already set. It denies web search, web fetch and the question tool, so a worker cannot wait on a human or wander off to the web.
- opencode sessions that return no valid JSON for the schema get one repair turn (`json_repair_turns`) asking for the raw object only.

### 4.4 Fallback

There is no automatic switch of a failing call to another backend. The fallbacks are: pause only the capped backend and keep the other running; retry transient errors with backoff; requeue the slice; continue a stalled worker from its partial worktree in a recovery session. To move work to another backend, change the item's model field or restart with a different `--backend`.

`gateway/usage_guard.py` is a separate pacing daemon for the claude backend. Every 2 minutes it makes a tiny call to read the 5-hour utilization. At 90% it sets the worker cap to 0 (no new slices). At 99% it also claims every open PR so no review or fix starts. It also restarts its runner if the process is missing. In the original setup it launches the older runner script; check its `RUNNER_CMD`, `WORKERS`, `NO_NEW_AT` and `STOP_AT` before use.

## 5. Operating it

### 5.1 Launch

`lifecycle/launch.py` starts a runner detached with no console window using `pythonw`:

```
pythonw lifecycle/launch.py [--append] <log-file> <script> [script args]
```

It redirects stdout and stderr to the log, changes to `<repo-dir>`, patches `subprocess.Popen` so children get `CREATE_NO_WINDOW`, and runs the script with `runpy`. Without `--append` the log is overwritten.

Direct use also works: `python runners/desktop-runner.py [--backend NAME|auto] [--model M] [--max-workers N] [--queue path] [--max-slices N] [--max-hours H] [--dry-run] [--drain-only] [--no-refill] [--shared-state]`, with path overrides `--state --log --status --stop-file --control-file`. `--max-workers` overrides the queue's cap without editing JSON. `--drain-only` does one PR pass and exits.

### 5.2 Status and logs

- `<prefix>-status.md`, rewritten each tick: time, free RAM, active worktrees, running workers, telemetry (calls, tokens, quota pauses), stop-switch state, merged PRs, running slices, quarantines.
- `<prefix>-log.jsonl`: one event per line (`slice_pr_opened`, `slice_quarantined`, `pr_merged`, `pr_quarantined`).
- `<prefix>-state.json`: slices, PRs, merged list, telemetry.
- `logs/*-console.log`: stdout of each runner.

### 5.3 Stop switch and control file

- Stop switch: create an empty file `<prefix>-stop`. The runner stops launching, keeps draining PRs and finishing running workers, and exits when drained. Delete the file to allow launches again.
- Control file `<prefix>-control.json`, checked each tick, applied once and renamed to `<prefix>-control.json.applied-<timestamp>`. Keys: `unquarantine_slices: [slug]` / `unquarantine_all_slices: true` (back to `pending`); `unquarantine_prs: [num]` / `unquarantine_all_prs: true` (back to `watching`); `retire_slices: [slug]` / `retire_all_slices: true` (mark done); `hold: true` (no new agents, exit when running ones finish); `handoff: true` (5.5). See `examples/example-control.json`.

### 5.4 Idle restart (`lifecycle/idle-restart.py`)

For picking up new code or config without killing work mid-edit. Set the stop switches first. The script watches every mutating agent (titles starting `Slice`, `Web`, `Fix`, `Refill`, `Unstick`) under both runners. An agent is at a breakpoint when it has had no tool child process (bash, git, cmake, ninja, cl, node, python and similar) for `--worker-break-checks` consecutive checks (default 2); it is then killed. Reviews are read-only and left alone until the end. After `--force-after-hours` (default 3) remaining agents are killed regardless. When none are left it writes control files that unquarantine every slice (and PRs quarantined for timeouts), stops the runners, relaunches them through `launch.py --append`, and removes the stop switches. Killed slices are requeued by the next start's recovery.

### 5.5 Handoff (`lifecycle/handoff.py`)

For replacing a runner without interrupting in-flight slices. It writes `{"handoff": true}` to the control file. The old runner stops launching, draining PRs, reconciling and writing status, but finishes its running slices and exits. When the old runner's log confirms (default wait 15 min), a new runner starts. It leaves the old runner's slices alone (owner pid plus process creation time), launches fresh ones and drains all PRs. Both share the state file. The worker cap still counts the old runner's worktrees, so load does not double. It works only if the old runner already supports handoff; an older one logs "Applied 0 request(s)" and the script launches nothing.

Use idle restart when agents themselves must stop (bad config, new agent code). Use handoff for zero interruption.

### 5.6 Refill (`lifecycle/refill.py`)

Used inside the runners and as a CLI (`--once`, `--watch`). When launchable work runs low (free slots with nothing ready, or fully drained) it asks an agent to propose new queue items from the repo and plan documents, validates them (slug format, files, dependencies, stated source) and appends them to the queue. Rate limits: 15 min after a success, 1 hour after an empty or failed result; after two consecutive empty results the controller marks itself exhausted, which lets the runner finish when drained. It is off with `--no-refill`, with `--max-slices`, and for backends other than the primary default.

### 5.7 Queue tools (`queue-tools/`)

- `pack-slice.py`, `pack-fast.py`, `pack-flash.py`: zero-model context pack builders. Packs include a code map (token to `file:line`, plus one to three example files, about 4 KB). `--grep` adds search hits, `--no-code-map` leaves the map out and `--dry-run` prints the pack without writing anything. `pack-flash.py --prepare-worktree` also claims files and takes a worktree. `pack-fast.py` requires naming the plan row or an explicit "outside waves" source.
- `scaffold-slice.py`: test skeletons.
- `build-train-queue.py`: builds a queue of dependent chains ("trains") from a plan document.
- `refill-queue.py`: an older refill script. `refill.py` replaces it.
- `prune-queue.py`: drops finished items (backs the queue up first; keeps done items still named in `depends_on`).
- `pr_claims.py`: PR claim locks (section 8). `split-j.py` and `add-trains*.py` are plan-specific one-offs; read before reuse.

### 5.8 Watchdogs (`lifecycle/`)

- `loop-watchdog.ps1`: no-model check for a scheduler. It alerts with a toast when plan-log activity, held build slots and the newest PR are all older than 30 minutes, or a build slot has been held over 60 minutes with no other progress. At most one alert an hour; a `watchdog.pause` file silences it.
- `slot-watch.py`: when live agents are below `--target`, clears bookkeeping that starves worker slots: claim files whose slice is not running and has no live agent, and orphaned `.slice-active` markers. It never kills agents or edits the queue.
- `kill-review-after-slice.py` and `relaunch-after-exit.ps1` are small one-offs. The first was written for a single PR and the second relaunches `desktop-runner.py` after it exits. Read them before using them.

## 6. Concurrency and resources (`build/`)

### 6.1 Worker cap and RAM

`max_concurrent_workers` (6 desktop, 2 web in the samples) and `min_free_ram_gb` (2.5 and 3.0) gate launches. PR fixers are capped at 3.

### 6.2 Build slots (`build-slot.sh`, `web-slot.sh`)

All compile, link and ctest work goes through `build-slot.sh` (the build wrappers do this for you). It is a cross-process semaphore built from directories: `build-slots/slotN` (N up to `BUILD_SLOTS`, default 6), each holding the owner pid and job count. One slot is two compile jobs. `--light` takes 1 slot (2 jobs), `--heavy` takes 2 (4 jobs, the default weight), `--elastic` (the default of the build wrapper) scales jobs up to `ELASTIC_MAX_JOBS` with free slots and memory. Allocation happens under a `mkdir` lock directory that is treated as stale after one minute. Slots of dead owners are removed when seen.

Admission checks, in order:

1. Disk: below 150 GB free it runs the disk sweep (`free-builds.py`), which throttles itself (one pass per 30 min, or 5 min under 50 GB). If still under `MIN_FREE_DISK_GB` (40), the build waits and prints why.
2. Memory: Windows free commit charge must cover `jobs * PER_JOB_GB` (2) plus `MIN_FREE_COMMIT_GB` (4) plus recent admissions still ramping up (`RAMP_SECS`, 90), and must not fall below `CRIT_FREE_COMMIT_GB` (3). Commit charge, not RAM, is what avoids MSVC C1060 out-of-heap errors.
3. Enough free slot directories for the weight.

`web-slot.sh` is the same idea for Node/Vite/Vitest (2 slots, worker count capped, `--exclusive` for end-to-end runs). Each throttle counts the other's active slots, so both lanes share the machine. The slot arithmetic was written for a 20-core, 32 GB machine; recompute for yours.

### 6.3 Build wrappers (`quiet-build.sh`, `quiet-test.sh`, `compile-only.sh`)

`quiet-build.sh <worktree> [targets]` writes a small batch file that loads the MSVC environment, puts Qt and CMake on PATH, runs CMake configure only when needed, then `cmake --build` through `build-slot.sh`. It reconfigures when the cache lacks the expected settings (ccache, debug-info level, linker flags, test grouping, PCH switch). Output is condensed to error lines and a short summary; the full log is `<worktree>/build/.last-build.log`. The worker prompt tells agents to name targets and never build everything. `quiet-test.sh` runs test executables with the Qt and vcpkg PATH and saves full output to `.last-test.log`. `compile-only.sh` compiles every object without linking test programs, and the pre-PR script then links only the relevant tests. It takes its build slot with `--elastic`.

PCH handling: builds default to no precompiled headers when `build/nopch-default` contains `1` (config key `nopch_default_file`; `SLICE_NO_PCH=0/1` overrides it). A build dir that still has PCH is reconfigured once. Some sources rely on the PCH for their includes, so if a no-PCH build fails on a compile or configure error in files the slice did not change, the wrapper reconfigures with PCH and retries, and marks the tree (`build/.nopch-fallback`) so it stays on PCH. Errors in the slice's own files are the worker's bug and get no fallback.

### 6.4 ccache

The build wrapper passes `-DUSE_CCACHE=ON -DCCACHE_PROGRAM=<path>` when the ccache binary exists (otherwise OFF). `build-slot.sh` exports a shared `CCACHE_DIR`, `CCACHE_MAXSIZE=40G`, `CCACHE_IGNOREOPTIONS` for the per-worktree `QT_TESTCASE_BUILDDIR`/`QT_TESTCASE_SOURCEDIR` defines (otherwise every test object misses across worktrees), compression, sloppiness for PCH defines, time macros and include mtimes, `CCACHE_DEPEND=1`, and `CCACHE_BASEDIR` set to the repo top with `CCACHE_NOHASHDIR=1`, so objects hit across worktrees at different paths. A one-line file `nopch-default` (`1` = no precompiled headers) switches PCH off; the recorded reason is that ccache disables base-dir rewriting for any MSVC compile that uses a PCH, so those objects never hit across worktrees. `build/ccache.conf.example` shows the same settings as a `ccache.conf`. Per-run overrides: `SLICE_NO_CCACHE=1`, `SLICE_NO_PCH=1`, `SLICE_GROUP_TESTS=1`, `SLICE_DEBUG_INFO=1`.

### 6.5 Worktrees (`worktrees/`)

CMake caches absolute paths, so a built worktree cannot be moved; reuse is by path.

- `recycle-worktree.sh <branch>`: picks a finished worktree (PR merged or closed, or released), clean, with `build/build.ninja`, most recently built, and checks out the new branch there so the rebuild is incremental. Falls back to a new worktree. It also prunes surplus finished worktrees when disk is short.
- `release-worktree.sh <path>`: called when a slice finishes. Returns the worktree to the pool if fewer than `KEEP` (5) idle builds exist, else deletes it.
- `warm-pool.sh`: updates idle clean pool worktrees to current base HEAD, switches linker settings and warms ccache. Skips protected, claimed, active (`.slice-active`), dirty or slot-busy trees.
- `free-builds.py`: two-phase disk sweep to a target (default 150 GB free). Phase 1 deletes only `build/` folders (finished slices idle 1 h, quarantined 6 h, open PRs idle 24 h that are green and approved). Phase 2, if still short, removes clean worktrees of merged or closed PRs. It never touches protected names, locked trees, `.slice-active`, trees with a running process, running or pending slices, or uncommitted work.
- `clean-builds.sh`, `prune-worktrees.sh`, `prune-web-worktrees.sh`: manual or scheduled equivalents.
- `wait-slot.sh`, `wait-free.sh`, `wait-disk.sh`: blocking helpers (wait until at most N slices are active, until given files are unowned, or until the disk has N GB free).

The marker file `.slice-active` in a worktree says an agent is using it; every cleanup path respects it.

## 7. PR flow (`pr-flow/`)

Route: worker pre-checks (`flash-gate.py`, under a second; then `pre-pr.sh`), push to a named remote, PR against the base branch. `pre-pr.sh` checks a clean tree, merges the base once, then does one build and one test run covering everything the gate needs, runs clang-format (a pinned major version), and hard-fails on edits to a protected coverage doc, an increase in CR bytes, attribution trailers, and protocol numbering problems. `finish-slice.sh` bundles the post-PR checklist. `pr-preflight.sh` classifies open PRs with no model (gate, fast-track green, CI pending, needs local, deferred, skip). `post-status.sh` posts a one-line pipeline status to a GitHub issue. `pr-audit-diff.py` is the deterministic gate used by the drain, and also simulates merge-tree conflicts.

## 8. Claims

- Slice file claims, `claims/<slug>.json`: written by `owned.sh --claim` (and the pack step), listing worktree and files. `owned.sh` prints `#N file` for open PRs and `CLAIM:<slug> file` for active claims touching a file. The rule in the script: 0 owners go, 1 owner coordinate, 2 or more park. A short list of hot additive files (shared registries, test CMake lists, coverage and proto docs) never blocks. Archived claims move to `claims-archive/`.
- PR claims, `pr_claims.py`: one `claims/pr-review-<num>.json` per PR while someone reviews, fixes, rebases or merges it. Creation uses `O_CREAT|O_EXCL`, so one process wins. A claim is stale when its pid is gone or it is over 2 hours old; a stale claim is removed and re-taken. An unparsable claim file counts as held for 60 s. The runner also keeps one claim comment per PR (edited in place, marked `<!-- pr-claim -->`) saying which runner pid is doing what. Runners, the usage guard and people (`python pr_claims.py claim|release <num> <owner>`) use the same claims. Drain tasks skip a claimed PR and log who holds it.

## 9. Adapting to your project

Prerequisites (Windows 11 is assumed; several scripts use Win32 APIs, `pythonw` and PowerShell):

- Python 3.10 or newer (the original used 3.13); `psutil` is optional for the runner and required by `handoff.py`.
- Git and Git Bash (`bash.exe`); the `.sh` scripts and worker prompts call it by path.
- `gh`, authenticated with rights to list, view, comment, edit, rerun and merge PRs on your repos.
- At least one agent CLI: `opencode` and/or `claude`, installed and logged in.
- C++ lane: Visual Studio Build Tools (MSVC, `vcvars64.bat`), Qt 6 (MSVC x64), CMake, Ninja, vcpkg with a prebuilt installed tree, optional lld-link, the pinned clang-format, ccache.
- Web lane: Node and npm (`npm ci` runs per worktree under a setup lock).
- PowerShell with toast support for the watchdog.

Config keys to change first (all in `config.json`, or in the queue file's `config` block as in the sample):

| Area | Keys to set |
|---|---|
| Paths | repo dir, main repo, web repo, projects root, Git Bash path, Python and `pythonw` paths, agent CLI binaries, opencode data/state homes, claude projects folder (stall detection), ccache binary and cache dir, Qt prefix, vcvars path, vcpkg toolchain and installed dir, card or fixture data folder used by the pack builder, optional wiki checkout |
| GitHub | `repo`, `remote`, `fork_remote`, `fork_owner`, `upstream_remote`, `base_branch`, status-issue number, repo-to-checkout map in `pr-audit-diff.py` |
| Models | per-role models (`worker_model`, `reviewer_model`, `auditor_model`, `pr_conflict_model`, `pr_fixer_model`, `review_tiebreaker_model`) in the `opencode` and `claude` sections; per-item `model` in the queue |
| Worker setup | `opencode_worker_config`, `worker_prompt_rules`, `nopch_default_file`, `nudge_after_sec` (in the queue's `config` block) |
| Limits | `max_concurrent_workers`, `min_free_ram_gb`, `worker_timeout_sec`, `stall_timeout_sec`, `fix_timeout_sec`, `review_timeout_sec`, `max_fix_turns`, `max_runtime_hours`, `quota_cooldown_sec`, `drain_interval_sec`, opencode lanes count, `BUILD_SLOTS`, `ELASTIC_MAX_JOBS`, `MIN_FREE_COMMIT_GB`, `PER_JOB_GB`, `MIN_FREE_DISK_GB`, disk sweep target, worktree pool `KEEP` |

Environment overrides use the `AGENT_RUNNER_` prefix (for example the opencode lane count). Backends are a `backends` list in the config, and each entry has a name, an adapter `type`, a command, models, quota patterns, a cooldown and a lane count.

Project-specific content you will have to rewrite, not just reconfigure: the worker standing prompt, the PR policy checks (`pr-audit-diff.py`, `flash-gate.py`, `pre-pr.sh`), the hot-file list in `owned.sh`, protected worktree names, and the pack builders. They encode the rules of the original codebase.

### Adding a backend

The gateway's routing is in `ModelGateway.resolve_role`, and session creation in `create_session`. To add one (say another CLI agent):

1. Write a session class beside the existing ones with the same interface: construct with system prompt, working directory, model and output schema; an async call that sends a prompt with `timeout_sec` and `stall_timeout_sec` and returns the parsed JSON object; a `conversation_id` for follow-up turns.
2. In it, implement quota detection (raise the quota error tagged with your backend name, using only error events and stderr) and stall detection (an activity signal such as an output stream or a transcript file; kill the process and raise the stall error when idle too long).
3. Add the backend's per-role default models to a config section and a default dict, and extend `resolve_role` so a name or prefix (like `claude:`) routes an item or role to it.
4. Add a branch in `create_session` returning your class.
5. Add its cooldown length to the config. Cooldowns are keyed by backend name, so no other change is needed for per-backend pausing.
6. Check the telemetry helpers if you want call and token counts for it.

## 10. Pitfalls and lessons visible in the code

- State is merged, not overwritten. `save_state` takes a cross-process file lock (`<state>.lock`, `msvcrt.locking`; after 30 s it saves anyway with a log line), reads the state on disk, three-way merges it against the copy this process last read (per key: what this process changed wins, otherwise the disk value; telemetry counters merge as deltas), then writes a temp file and `os.replace`. It exists because two runners overlap during a handoff.
- Corrupt state is not auto-repaired. The JSON loader raises on invalid JSON, so a corrupt state file stops the runner at startup. The original folder held a `.corrupt-<timestamp>` copy of a state file, so it did happen once. The atomic replace and lock reduce the risk. Keep timestamped backups, as the queue tools do, and do not hand-edit state while a runner runs. `idle-restart.py` logs and skips writing control files if it cannot read the state.
- Interrupted slices are recoverable. A fresh runner treats `running` slices as interrupted: it requeues them, archives the leftover claim (or the relaunch is blocked) and deletes the stale `.slice-active` (or the worker cap stays full). When a second runner is alive, only slices with a dead owner are requeued. Liveness uses pid and process creation time.
- Quota text in transcripts. Only error events and stderr are scanned, so a worker mentioning "rate limit" does not pause a backend.
- Per-session opencode data directories fix "database is locked" failures from one shared store; transient-error retries with backoff cover the rest, and the pack breaker stops a shared failure (a stuck git lock) from burning through the queue. Stale archived sessions are disarmed at startup unless a peer runner still owns slices.
- Windows quirks handled: redirected stdout is cp1252 so the runner reconfigures to UTF-8 with replacement; `gh` output can carry a BOM; MSVC logs contain non-ASCII bytes (`grep -a`); CRLF edits are rejected (LF only).
- Commit charge, not RAM, causes MSVC failures; per-worktree builds fill disks quickly. Hence the guards and sweeps.
- Hung child processes: the recovery prompt forbids running `clang-format-diff` without piping a diff in, because it blocks on stdin.
- A kept claim blocks its files forever, so every failure path releases it. A stuck slot or stale marker starves the worker cap, which is why `slot-watch.py` exists.
- Never merge on a stale view of a PR: merge uses `--match-head-commit`, a live recheck and a global merge lock. Reviews run in a different session from the worker with read-only tools, and the verdict is bound to a head SHA.
- Several scripts in the original folder were one-offs with hard-coded slugs or PR numbers. Read a script before running it on your queue.

## 11. Files and their purpose

Shared-copy paths.

| Shared path | Purpose |
|---|---|
| `runners/desktop-runner.py` | Runner for the C++ client/server lane: scheduling, slice worker, PR drain, state, status |
| `runners/web-runner.py` | Same design for the web lane (npm, Vitest, `web-slot.sh`) |
| `gateway/agent_gateway.py` | Backend selection, CLI sessions, quota vs transient classification, retry with backoff, wrap-up nudge, stall detection, JSON repair, opencode lanes, merge-safety helpers |
| `gateway/usage_guard.py` | Pace the claude backend by 5-hour usage; can hold all open PRs |
| `lifecycle/launch.py` | Detached `pythonw` launcher that redirects output to a log |
| `lifecycle/idle-restart.py` | Stop agents at tool-free breakpoints, write control files, relaunch |
| `lifecycle/handoff.py` | Start a new runner while the old one finishes in-flight slices |
| `lifecycle/slot-watch.py` | Clear stale claims and markers that starve worker slots |
| `lifecycle/refill.py` | Agent-driven queue refill (controller and CLI) |
| `lifecycle/loop-watchdog.ps1` | Idle and stuck-slot toast alert |
| `queue-tools/pack-slice.py`, `pack-fast.py`, `pack-flash.py` | Context packs, worktree preparation, claim writing |
| `queue-tools/scaffold-slice.py` | Test skeleton generator |
| `queue-tools/build-train-queue.py`, `prune-queue.py`, `refill-queue.py` | Queue generation, pruning, older refill |
| `queue-tools/pr_claims.py` | PR claim locks and claim comments |
| `build/build-slot.sh`, `web-slot.sh` | Shared build semaphores, memory and disk guards, ccache env |
| `build/quiet-build.sh`, `quiet-test.sh`, `compile-only.sh`, `compile-only.py` | MSVC/CMake build, test and compile-only wrappers |
| `build/nopch-default` | One-line PCH off switch |
| `build/ccache.conf.example` | Example ccache settings (size, ignored options) |
| `config/opencode.worker.json` | opencode config for workers: denies web search, web fetch and questions |
| `config/worker-prompt-rules.md` | Speed rules appended to every worker prompt |
| `build/wait-slot.sh`, `wait-free.sh`, `wait-disk.sh` | Blocking waits on slots, file ownership, disk |
| `worktrees/recycle-worktree.sh`, `release-worktree.sh`, `warm-pool.sh` | Worktree reuse pool and warming |
| `worktrees/free-builds.py`, `clean-builds.sh`, `prune-worktrees.sh`, `prune-web-worktrees.sh` | Disk reclamation and pruning |
| `pr-flow/flash-gate.py`, `pre-pr.sh`, `finish-slice.sh`, `pr-preflight.sh`, `pr-audit-diff.py`, `post-status.sh`, `owned.sh` | Gates, PR audit, ownership check, status posting |
| `examples/example-queue.json`, `examples/example-control.json` | Sample queue and control file |
| `config.json` | Central configuration |
| Runtime dirs: `claims/`, `claims-archive/`, `build-slots/`, `web-slots/`, `scratch/`, `logs/` | same | Created at run time |

## License

MIT. See [LICENSE](LICENSE).
