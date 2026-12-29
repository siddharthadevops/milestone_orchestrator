# Orchestrator

A deterministic driver for the canon delivery flow. The control loop that
used to be an LLM following prose rules — sequencing phases, launching
reviews, keeping bookkeeping consistent — is now hardcoded, tested Python.
LLM CLI workers keep all content judgment: they draft, review, fix, and rate
findings when dispatched. Workers never launch other LLMs; the driver alone
decides *which* model call is legal next, records immutable history, and
enforces gates mechanically.

Motivation, from the field: mid-2026 milestone logs showed repeated gate
failures caused purely by orchestrator bookkeeping drift (stale work-log rows,
misattributed self-review lines, evidence fields forgotten). Every one of
those rules is enforced here structurally.

## What is enforced in code (was prose)

| Rule (canon) | Enforcement point |
|---|---|
| History is never rewritten | `state.save()` refuses non-append-only diffs (`HistoryRewriteError`) |
| Phase gates (draft or implement → review rounds → seal) | `state.transition_unit()` raises `IllegalTransition` |
| Family order | The first family finishes full review first. In the second phase the first family checks correction diffs and the second reviews the complete result. |
| Deterministic seal | The cited reviews cover the final candidate. Milestone closure also requires successful final verification. |
| Whoever detects never fixes: ALL reviews are report-only | `contracts.REPORT_KINDS` forbid dispositions and file changes; the report-only contract is carried by prompt and envelope, not re-verified by snapshot (see Review/fix separation) |
| A rejected finding requires a concrete fixer validity account, never another LLM call | `contracts.validate_fix_finding()` plus the routed fixer prompt |
| Eligible delta-review findings receive the same driver-owned classification as full-review findings | `_partition_defer_candidates()` partitions debt from fixer work before either review kind queues findings |
| Settled findings stay settled | milestone-global adjudication registry injected into every prompt; `contests` and `rejected_adjudicated` references validated against it; misreadable-target rejections carry a `prevention` edit |
| The fixer triages exactly what was queued | `contracts.validate_fix_coverage()` (same ids, nothing invented) |
| Round/verification-fix caps | driver executors fail the run with the explanation in the event log |
| Blocked -> stop with explanation, no silent retries | `status: "blocked"` or a `blocked` disposition ends the run; the reason is in `state.failure` and the events |
| No prose parsing of reviewer output | workers must return contract JSON (`contracts.py`); one repair retry, then the run fails, except cutoff stabilization starts a fresh stabilizer while preserving its work |

## Layout

    orchestrator/
      contracts.py   JSON protocol (single source of truth)
      state.py       append-only state machine
      runners.py     subprocess + mock runners, JSON extraction, snapshots
      prompts.py     prompt builders (KIND/FAMILY/WORKSPACE headers)
      driver.py      decide() + executors + CLI
      webapp.py      read-only dashboard (stdlib http.server)
      static/        dashboard page
      examples/calculator/   fake-LLM end-to-end scenario + real-LLM config
      tests/         unit, mock-lifecycle, fake-CLI e2e, opt-in real-LLM

Python 3.9+ standard library only. No dependencies.

## Usage

    # create a run
    python3 -m orchestrator.driver init \
      --goal "Build X" --workspace /path/to/work --config my-config.json

    # inspect / advance
    python3 -m orchestrator.driver status --workspace /path/to/work [--json]
    python3 -m orchestrator.driver next   --workspace /path/to/work
    python3 -m orchestrator.driver step   --workspace /path/to/work
    python3 -m orchestrator.driver run    --workspace /path/to/work

    # live dashboard (read-only)
    python3 -m orchestrator.driver serve  --workspace /path/to/work --port 8765

State lives at `<workspace>/.orchestrator/state.json`; raw worker outputs at
`<workspace>/.orchestrator/raw/`. A failed run keeps its full explanation in
`state.failure` and the event log; `status` prints it. Config is captured in
the state at `init`; the explicit verification override below changes only
the commands for subsequent verification.

### Erlang and Elixir for milestones

The primary workspace can pin an exact Erlang/OTP and Elixir pair in a
`.tool-versions` file at its root. Other tools and additional checkouts
do not select the runtime.

    erlang 29.2.1
    elixir 1.20.5-otp-29

The driver records the pair in `milestone.beam_versions`. A panel already
open during an upgrade can hand off a fresh run without this field, in
which case the driver reads the pins before its first step. Runs that
already started without a binding continue to inherit their environment.
Editing the pins during a run affects the next milestone.

The driver checks local installs under `~/.local/share/beam/` (for example
`erlang-29.2.1/bin` and `elixir-1.20.5-otp-29/bin`), the standard asdf and
mise install directories, then Homebrew. It checks the running OTP patch,
Elixir version and OTP build before starting workers. If the matching pair
is missing, install it and resume. The orchestrator installs nothing.

The selected directories take precedence for milestone workers, attached
discussions and the verification worker. Worker-local startup files restore
that precedence after login profiles in zsh and noninteractive Bash.
Other noninteractive child shells keep the `PATH` order they receive, so a
test can put a stand-in `mix` first. Their startup files can only add
directories behind. No shell profile on the host is edited. Verification commands should invoke
`mix` directly, since an explicit PATH override in a command takes precedence.

Disposable agent calls use Codex's `--ephemeral` (or an ephemeral app-server
thread) and Claude's `--no-session-persistence`. The runner captures the reply
and usage, then removes temporary output files directly. These calls do not
leave provider session histories on disk or move them to Trash. This also
applies to Brainstorming seats that start fresh each turn. The orchestrator
keeps its recorded prompts, results, and accounting; explicit conversations
that need subsequent turns retain their provider session for continuation.

## Local service panel (multi-run)

The repo doubles as a local programming service: projects pin nothing — you
point the panel at any workspace directory and launch milestones from the
browser.

    ./panel.sh                # from the repo root -> http://127.0.0.1:8700
    ./panel.sh --port 9000 --open

The shared ngrok launcher lives outside this repository in the sibling directory
`../ngrok`: run `../ngrok/start.sh` manually to expose Orchestrator and Agent99, or
`../ngrok/start.sh --check` to validate without starting the tunnels. That directory
owns `ngrok.yml`, public domains and local destinations. It reads the Google OAuth
policy from this repository's `orchestrator.access`, preserving one access allowlist.
It runs in the foreground; Ctrl-C stops only ngrok. Start the applications separately.

Remote access fails closed unless ngrok injects a known Google identity.
The configured administrator sees every project and assigns either configured
user from each project's **Admin users** menu; ordinary users see and operate
only assigned projects and their runs. Project creation/deletion, membership,
filesystem browsing, recents, and global profile writes remain admin-only.
Direct loopback access is the trusted administrator recovery path.

Left pane: one list per project of everything that project holds —
milestones (flag icon) and brainstorming sessions (lamp icon) together,
whatever is in progress first, then the rest newest-first. Both kinds open
in the right pane. For a milestone that is the run view — pipeline,
rounds, seal results, failure banner, event log, driver log — with Start / Stop /
Forget. For a session it is the polled session view: status and round
line, Stop/Start for pausing and resuming the same session, an activity chip
row (one chip per completed round
and ballot, a live spinner chip for the round under way, the accepted
target when one exists), the discussion transcript rendered as Markdown,
and the result below. Session metadata, participants and the accepted
target's content live behind its **Info…** button, along with a danger
zone: **Discard session…** removes a stopped session from the panel and
purges its stored discussion state (`DELETE
/api/brainstorming/sessions/<id>?purge=1`; without `purge` only the
service record is forgotten and the durable state stays as evidence — a
milestone replaying a retained revision keeps working). A session whose
process is running refuses deletion (`brainstorming_session_running`, 409 — the
same refusal covers a stop still reconciling, so a freed target can
never be rewritten by a stale stop) — stop it first. The target document and
any final sibling `chat-<session>.md` are delivered artifacts and are never
removed; deleting only frees the target for a new discussion. A session whose
stored state cannot even be read still
offers Discard from its failure screen — deletion needs only the
service record. There is no separate session
page — the panel is the only viewer.

The live human-readable `chat.md` stays in Brainstorming's private session
storage. On a terminal result, its complete final form is also delivered beside
the target as `chat-<session>.md`. Brainstorming activity is separate
operational evidence:
every physical provider call keeps its model, phase, duration and outcome,
including a malformed first response, its repair, and execution failures.
The session view shows those calls as clickable chips with raw output on
demand, a live clock for the call in progress, and accumulated LLM work.
Participant-call failures use the same classifier as milestones: it returns
only the typed failure, optional resume time and evidence. Brainstorming owns
the consequence. For retained-target discussions, a recoverable diagnosis
preserves the pending action and retries it after five minutes without consuming
a turn or round. Repository discussions stop for explicit Start after a
recoverable provider fault when the worker is quiescent and the accepted Git
revision is unchanged and clean; accepted turns and accounting remain intact.
Other diagnoses close through the existing operational-failure path. Classifier LLM
calls are separate activity, never discussion or target authority, and their
time is included in accumulated LLM work.

A milestone worker requests `need_rethink` with one explained `problem`; it
does not choose a target or echo its call kind. The discussion works across the
project repository, and its durable request, result, prompts and panel carry Git
authority rather than a target artifact. On agreement, editing turns are
already commits and the terminal handoff names the exact
`source_base_revision..accepted_revision` range. An unchanged `A..A` success is
also authoritative. The driver observes that range through the ordinary
canonical-plan boundary and opens reconciliation only when the plan actually
changed. Nothing is applied or independently re-judged at close: the
originating kind runs fresh against the resulting repository. A missing
session/range, operational failure, or no agreement stops for the operator.

Work starts from a project's **⋯ menu**, never from a standing button:
"New milestone" and "New brainstorming" are the first two items (every user
who can see the project gets them; Configure and Admin users stay
administrative). "New milestone" preselects that project and takes a goal
text **or a work-description doc path** (its content
becomes the goal, snapshotted at launch), an optional verification command,
and an optional advanced config JSON merged over defaults.

**The full suite runs only at milestone completion.** During each slice,
implementers and ordinary fixers run focused checks on the affected behavior.
Reviewers use focused checks to verify concrete claims. Splitting a slice
into parts or finishing a group of slices never triggers a full suite.

In current runs, after all logical slices finish, the driver admits a sibling
`complete_verification` task and dispatches a `suite_checkpoint` worker.
Explicit config `verification` supplies the exact ordered commands. By default
the worker discovers the repository's complete suite and may report `no_suite`
only if the repository has none. The worker runs each command at most once per
attempt and accepts normal suite changes, including formatting, dependency
locks, generated sources, and test snapshots in tracked files. It does not
make ad hoc repairs, stage, or commit. The driver records the results.
Failures cannot be deferred at closure.

When continuing an older run, the driver retires an unfinished intermediate
verification and preserves its history without recording a pass. Terminal
failures still require Resume. Resuming a failed final verification task
creates a fresh attempt and retains the prior result.

If the final verification failed after selecting the wrong suite, stop the
run and supply the replacement plan explicitly when resuming:

```sh
python3 -m orchestrator.driver resume --state /path/to/state.json \
  --verification-command 'CI=1 python3 tests/run_tests.py checkpoint --report .test-reports/checkpoint.json'
```

Repeat `--verification-command` for additional ordered commands, then use the
panel's Start or the normal `run` command. The operation takes the driver state
lock and records the configuration change and resume together. The next attempt
uses exactly that plan; prior failed results and repair commands stay unchanged.
This override requires a terminal failure of the final verification task. It neither
retargets an in-flight fixer nor turns existing test reports into passing evidence.
An amendment can explain the scope, but does not itself replace retained commands.

Panel launches enable `git.enabled` by default for gate commits, amendments
and delta reviews. Pass `{"git": {"enabled": false}}` in the advanced config
for a deliberate pure-state run.

For Git-enabled implementation calls, the driver can divide work into
separately reviewed parts under the same approved slice note. Implementers
may return a cut at a coherent boundary when slice work remains. By default,
at 500 reviewable changed lines the active worker receives a mandatory close
instruction and must acknowledge it explicitly. Crossing 750 lines starts a
three-minute grace period. A model acknowledgement extends it to ten minutes.
Transport acceptance alone does not count. During the grace period the delta
is not judged again. On expiry, a fresh worker closes the work in progress as a
coherent delivery. Stabilization has no further size cutoff and never rewrites
sound work merely to hit a number. A malformed stabilizer handoff starts
another fresh stabilization instead of failing the run. The meter is
additions plus deletions from the fixed
pre-call Git tree, including non-ignored untracked files and excluding
Markdown, text, and runtime bookkeeping. A cut becomes part `a`, completes
its own commit and ordinary review cycle, and only then opens part `b`; later
parts repeat the same strictly sequential flow. Override the thresholds and
graces with `implementation_size_control.soft_lines`, `.hard_lines`,
`.unconfirmed_grace_s`, and `.confirmed_grace_s`.

Both path fields
have a Browse… picker (`GET /api/fs`, read-only listings; a typed path that
does not exist yet opens at its nearest existing ancestor) and a dropdown of
previously used paths (`GET /api/recents`, best-effort form memory in
`~/.impl_roadmap/recents.json` — a failed recents read or write never fails
the endpoint or the launch). Known limitation: `/api/fs` performs plain
synchronous filesystem calls with no timeout, so browsing into a dead
network mount (hung NFS/SMB under `/Volumes`) blocks that request — and any
retries — until the mount recovers; the service itself stays responsive
(one daemon handler thread per request), but such a listing cannot be
cancelled. Avoid pointing the picker at dead mounts.

Persisted runs remain resumable: an old `pre_review_verify` state now opens
reviews without running the suite. An already-active old review cycle restarts
once because the declared final-suite command is now part of the evidence each
approval binds to.

Service home is `~/.impl_roadmap/` (override with `--home`): `registry.json`
(pointers to per-workspace states + PIDs; atomic writes under an advisory
lock) and `logs/<run-id>.log` (driver output). Runs execute as detached
background processes (`python3 -m orchestrator.driver run`); the panel is a
read-only poller plus launch/stop controls. Deleting a run only forgets the
registry entry — workspace files are never touched. Attaching
(`"attach": true`) adopts an existing workspace state exactly as it is on
disk; supplying a goal/goal_doc/config alongside it is rejected rather than
silently ignored.

Process semantics: the service keeps the handles of drivers it spawned and
reaps exited ones on every API call (an exited run can never linger as a
zombie shown "running"), clearing the recorded pid. Stop SIGTERMs the
driver's own process group and the driver forwards the stop to any
in-flight worker CLI's process group (workers run in their own sessions),
so no full-permission worker is orphaned mid-edit. A pid recorded by a
previous service process (after a restart) is trusted only while it is a
live process-group leader whose command runs the driver for the recorded
state file. Group leadership alone is insufficient: an OS-recycled pid can
belong to an unrelated group leader. Stale pids neither wedge start/delete
nor let stop signal that unrelated process group.

Update/restart protocol: inspect every active milestone or Brainstorming
worker immediately before stopping it. A call at or below two minutes may be
stopped; if it has already exceeded two minutes, let that exact call finish
and inspect again. Any replacement call has then only just begun and may be
stopped under the same two-minute rule. Restart on the new runtime. This
avoids throwing away substantial completed model work merely to load an
update.

Standalone Brainstorming uses a separate service record and state store under
`~/.impl_roadmap/brainstorming/`; it never creates a milestone run or registry
entry. `POST /api/brainstorming/sessions` accepts the exact generic request,
ordered participants with independent `role` and `delivery`, and closure policy, with an optional
`project`/`work_area` pair and an optional `staffing_session`. That session
must be one the caller may already read (`unknown_staffing_session` when it
does not exist, `forbidden` when it belongs elsewhere); omitting it staffs the
discussion from the `default` document at `medium`, which its activity
records. `GET /api/brainstorming/sessions/<id>` is the
polling/follow surface, and `POST /api/brainstorming/sessions/<id>/stop` and
`/start` accept no fields. These successes return
`{"ok": true, "session": ...}`. Stop halts the lifecycle without closing or
discarding the session; Start resumes that same session after an ordinary
stop. If the lifecycle does not stop within the existing shutdown window,
Stop returns `brainstorming_stop_incomplete`.

**Pause after every round** is an unchecked option in the Brainstorming task
mechanism and standalone session forms (`configuration.pause_after_round`
for tasks, `request.pause_after_round` for sessions). When enabled, each
complete roster pass stops before closure. Use **Intervene** to append your
turn, then **Resume session**, or resume without a message. The pause survives
process restarts and owning tasks cannot resume it automatically. Repository
discussions must consider any new intervention before accepting readiness;
if no rounds remain, the existing **Continue** control grants more rounds.
Omitting the option keeps automatic execution.

When a complete round reaches the limit without agreement, the session enters
non-terminal `waiting` and its process stops. Its task and any reviewed, deep,
or milestone owners remain open. The discussion view shows used, maximum, and
remaining rounds and offers **Add rounds** and **Continue**:

- `POST .../<id>/rounds` accepts exactly `{"maximum": <positive integer>}`.
  It raises the current maximum without starting work. Repeating the same
  absolute maximum is safe, and a smaller stale request cannot reduce it.
- `POST .../<id>/continue` accepts exactly
  `{"waiting_revision": <positive integer>}`, using the revision from the
  current waiting view. It resumes the same discussion with at least two
  complete rounds available, retaining a larger manually reserved allowance.
  A duplicate or stale revision returns `409 brainstorming_continuation_conflict`;
  a later exhaustion requires fresh action using that wait's revision.

Both controls use the existing authenticated session routes and return
`{"ok": true, "session": ...}`. Start cannot bypass `waiting`. The admitted
limit, accepted discussion history, and accounting are preserved. Waiting
for the operator has no timeout and consumes no reviewed execution-step budget.
Stopping an owning task explicitly abandons its discussion and leaves both
terminal. Cancellation and completed decisions cannot be reopened.

A standalone repository Brainstorming previously closed by an operational
execution failure offers **Resume session**. Its existing Start route accepts
`{"recovery_revision": <current revision>}` and checks the stopped worker,
unchanged accepted repository, owner cancellation, and workspace availability.
Recovery retains the same task and session, completed turns, transcript and
accounting. The prior failure remains in both histories; only the current
result is reopened. A stale revision conflicts without launching another worker.

An external participant publishes one durable intervention and releases the
target lock while waiting. `GET .../<id>/intervention` returns that request;
`POST .../<id>/intervention` accepts exactly its token and one response.
Restarting preserves the wait; a stopped session resumes through its explicit
Start action. A stale, duplicate, or late response conflicts instead of entering
another turn. The `narrator`
provider uses this same channel today; `manual` leaves it waiting for an
external UI.

Separately from roster turns, any authorized caller may append one
out-of-turn **floor intervention** — `POST .../<id>/floor` with
`{"text", "author_name", "author_id"?}` — into the durable discussion
record at the current turn boundary. It renders in the transcript under
its author's name and participants read it as ordinary chat history on
their next call; it consumes no round, no target revision, and no
provider call, and does not interrupt an in-flight turn (the panel's
Intervene dialog offers an explicit stop/start restart for that).
`author_id` must be label_hex32-shaped (the agent_99 entity contract, e.g.
`entity_<32 hex>`), which structurally cannot collide with roster ids;
when absent the service derives one from the authenticated caller. A
terminal session refuses with `brainstorming_floor_intervention_conflict`.

`GET /api/brainstorming/sessions` lists every session the caller may see
(`{"ok": true, "sessions": [...]}`), newest creation first — the sidebar's
source. Authorization is decided from the immutable service record before
any durable state is read, so a session in a project you are not assigned
to is simply absent rather than refused; a project-less session is
administrative. Each row carries the service metadata plus a cheap state
projection (`status`, `request`, `rounds_used`/`max_rounds`,
`rounds_remaining`, `exhausted`, `revision`);
a row also carries accumulated `work_duration_s` and any active `in_flight`
call or `external_intervention`;
a session whose state store cannot be read still lists, with those fields
null and the fault in `state_error`, because one broken session must never
hide the others.

The panel's **New brainstorming** dialog assembles exactly that create body:
project and work area (the posted `workspace_path` is the bound area's own
primary root — the seam refuses any other value), request, brief, target
document (relative to the work directory), a managed reference-document
list (add/remove, Browse for the administrator), closure policy, and the
round ceiling. Beside the target's Browse, **New…** picks an existing
directory and proposes `bs-<stamp>/DECISION.md` inside it (editable): the
create body then carries the optional `create_target_parents: true`, and
the service makes the target's missing parent folders at creation — under
the registry lock, after containment and authority-overlap validation —
and removes exactly what it created if the create fails (a folder a
concurrent create adopted is never removed). Absent or false keeps the
historical refusal for a missing parent. Panel pickers open at the bound
work area's directory when one is chosen and fall back to
`~/Development/source` (walked up to the nearest existing ancestor on
other hosts). The default roster is an Initial Position, a Contrary
Position, and Dante as an external narrator: roles and delivery, not
families — which family runs each of those seats is the discussion's
staffing session's answer (below). Dante asks anti-drift questions in the
language used by the request and discussion, then casts a binding judgment:
his vote counts, and under unanimity an unresolved material objection blocks
closure. New sessions persist
agreement protocol version 2, under which every roster seat votes; historical
sessions without that field retain their original two-position rule. The
dialog's roster rows carry the position and nothing about who runs it, and the
form's one staffing choice — document, rigor and an optional material — opens
the session that answers every seat. Dante's turn enters through the durable
external contract. Unanimity requires every voting seat to accept the exact
proposal. Majority requires a strict majority; ties and round-limit
disagreement end as an irreducible gap. The coordinator records that result
mechanically and never chooses a side.
Participant prompts use the Markdown chat as shared memory, point to the target
and reference documents, and carry only the applicable amendments instead of
duplicating the full transcript and caller payload on every turn.
Every automatic seat is staffed by the discussion's staffing session, not by
the create body: the seat's 1-based roster position resolves `brainstorm`
against that session — or against the `default` document at `medium` when the
create named none — immediately before every physical call, so a completed
session or document edit reaches the next turn, closure vote, classifier or
production effect. Two seats sharing one family is an ordinary answer; the
only split rule left is a `distinct_families` the document itself declares.
A pin still travels in the create body (`model_family` / `model` / `effort`,
all optional per participant) because the panel keeps sending one until its
own control retires, and it decides nothing — not even a pinned family this
host cannot run, which is no longer a request fault. A document that answers
with a family this host cannot run leaves nothing to bind and refuses with
`brainstorming_unavailable`. Each seat's answer at creation is recorded once
in the service record's `runtime.executors` (keyed by per-seat
`executor_ref`) as that seat's binding key and the child's initial binding,
and is never replayed: every dispatch overwrites it by resolving again. No
read-only surface shows it either — the session's **Info** view is that same
live read, what each seat would run on if it were dispatched now, without
exposing runtime commands. Refusal tokens surface verbatim; the panel
validates only form completeness.

A milestone that opens a session remains alive, observes it until terminal,
and then routes the result without a manual restart. It chips the discussion
in the unit's chronology
(the `brainstormings` array of each unit in the run summary, derived from
the ledger's `brainstorming_wait_started` event and whichever event routed
its result back — `continued`, `restarted`, `failed`, `detached`, or still
`waiting`). The chip opens that session's page and carries its consumed LLM
time; the same time is added once to the milestone total.

Panel time is completed processing work derived from the append-only ledger,
not driver wall time: draft/implement calls, review/fix/delta rounds, reported
builder gaps, repaired first strikes, reclassifications, and verification each
count once. Reused verification and a fixer's already-counted suite proof do
not count twice. Parallel review-profile calls both count because this measures
work consumed. The deterministic seal adds no work time. The global clock sums
all units; each Slice heading sums its doc + implementation units. Backoff and
interrupted calls without a completed duration stay out.

Trust model: binds 127.0.0.1, no auth. It spawns full-permission LLM CLIs,
exactly like running the driver yourself; never expose the port.

### Built-in reuse-audit safeguard

Projects can enable one built-in safeguard pair with:

    POST /api/projects/<slug>/policies/reuse-audit
    {"source": "...", "inventory": "...", "registry": "...", "version": 1}

The service writes two ordinary policies: `reuse-audit` for skeleton and
slice-note drafting, and `reuse-audit-review` for review/delta reports.
They require one per-package audit row, with citations, checked against the
immediate children of `inventory`. Required `source`, `inventory`, and
`registry` values have no built-in defaults; blank or unknown parameters
refuse with `invalid_template_params`. Omit `version` to use `1`.

Illustration only, not a baked-in ecosystem:

    {
      "source": "life_product_components",
      "inventory": "vendor/life_product_components/packages",
      "registry": "vendor/life_product_components/REGISTRY.md",
      "version": 1
    }

V1 supports one audited source per project through this template because the
field names are fixed. Additional sources can be hand-authored as ordinary
policies with distinct ids and fields. Bump `version` on any substantive
parameter change so later runs record a new `project_safeguard_seen` event.

If a work area also records `work_area_meta.reuse_sources`, keep its
`root`, `inventory`, `registry`, and `consumption` descriptors consistent
with the template parameters. The template does not read that descriptor; it
is project-wide standing law supplied explicitly by the operator.

### Creativity search objectives

New orders use `fragments_v3`. `create_genes` returns exactly
`configuration.gene_count` distinct contextual fragments, each 1–3 words
(default: 10). The service retains the complete original request, context and
ordered reference paths for both composition and evaluation. Each worker reads
the relevant source material; the extractor's vocabulary is not a substitute
for that context.

Each fragment can be affirmed, negated or omitted. `Firebase` inspires use of
Firebase; negated `Firebase` excludes it without prescribing a replacement;
omission imposes nothing. The existing sparse search supplies selection,
ordering, crossover and mutation over those three choices. It does not create
subject–verb–adjective products. Existing legacy and `sparse_v2` tasks retain
their recorded interpretation; new orders never reinterpret their checkpoints.

The compositor fulfils the brief with creative freedom, using the selected
fragments as ordered inspiration. For `casa → roja → limpiar`, presenting a
house, painting it red and then cleaning it follows the inspiration; cleaning
a red house reverses it. No sentence, scene, causal role or minimum detail is
required per fragment. The brief determines the required content and detail.
The separate evaluator judges the immutable proposal against that brief,
context, inspiration order and polarity. It cannot complete or repair the
proposal; it rejects contradictions or missing detail needed by the brief,
not creative invention itself.

New Creativity orders resolve `configuration.order_mode` to
`interchangeable` unless the caller explicitly selects `fixed`. Fixed searches
retain the admitted dimension-list order. Interchangeable searches add a
code-owned `__order__` value to each genome and present only the resulting
ordered semantic components to evaluation; the synthetic value is never a
prompt component. Stored orders from before this field existed retain fixed
ordering.

An order may provide `initial_genes` as `{"gene_pool": ["casa", "roja", "limpiar"]}`
with matching `configuration.gene_count` (3 in this example). Admission applies
the same fragment validator as the generated pool, then starts at generation
one without making or accounting for a vocabulary-extraction call. The panel accepts
pasted JSON or reads one local `.json` file into the same editor; direct API
clients send the object itself. The standalone panel intentionally sends an
empty request context, while the API continues to accept and preserve a
non-empty `request.context`.

Creativity's **Agent sessions** setting selects `configuration.session_mode`:

- `persistent` (**Keep agent sessions**) is the default for new tasks and continues each job's own provider
  conversation across calls and operator Pause/Resume. Composition and evaluation
  never share a conversation; parallel batches use separate worker slots, so one
  conversation is never used by concurrent calls. Gene creation and legacy expansion
  also have their own conversations.
- `fresh` (**Fresh per call**) starts a new conversation for each call.
  Existing orders keep their selected mode; orders saved without this field
  remain fresh.

Choose the mode when creating the task to compare both approaches. It does not
change models, rigor, prompts, genetic search or acceptance rules. Each call still
receives the current resolved prompt and exact inputs. A change of provider family
starts a new conversation for that job/slot; model and effort changes within the
same family use the current staffing in the continued conversation. Session
references and Codex usage baselines are stored outside the repository beside
the task checkpoint. Persistence can save repeated context work, but retained
history can also influence later judgments; speed and output quality should be
compared experimentally rather than assumed. It does not freeze repository files.

Creativity has three dedicated staffing roles: `creativity_create_genes`,
`creativity_compose_candidates` and `creativity_evaluate_candidates`, each with
one seat. They do not borrow the tuning of `plan`, `brainstorm` or `review`.
Legacy gene expansion uses the gene-creation role. Evaluation remains a separate
worker and uses Codex in both the `default` and `claude-lead` configurations.

The Creativity scale is deliberately lighter than implementation staffing:

| Configuration / rigor | Create genes | Compose candidates | Evaluate candidates |
| --- | --- | --- | --- |
| `default` / `low` | Luna medium | Luna medium | Luna xhigh |
| `default` / `medium` | Sol medium | Sol medium | Sol xhigh |
| `default` / `high` | Sol medium | Sol medium | Sol xhigh |
| `claude-lead` / `low` | Sonnet medium | Sonnet medium | Luna xhigh |
| `claude-lead` / `medium` | Opus medium | Opus medium | Sol xhigh |
| `claude-lead` / `high` | Opus medium | Opus medium | Sol xhigh |

Creation and composition use medium at every rigor; evaluation uses xhigh.
Rigor changes the models, not the effort. The current medium and high presets
coincide until different models are configured for those tiers.
Here Luna/Sol are GPT-6 and Sonnet/Opus are Claude Sonnet 5/Opus 5.6. These
are starting settings, not runtime model rules: the saved staffing documents
remain authoritative and editable. Other roles retain their existing tuning.

Existing installations require a coordinated staffing-schema cutover, not just
a service restart. Stop the service and any milestone drivers using the old
schema before changing the stored documents. Explicitly run the pure
`staffing.add_creativity_roles(document)` transform on each retained old document,
validate the resulting documents, and save them before starting the new code.
Keep copies of the originals and resolve session references before retiring a
document. The helper preserves existing role settings, adds the independent
Creativity scale, and refuses already-converted documents. Loading or starting
the service never rewrites operator configuration automatically; the new code
rejects documents missing the new roles, and old code rejects the extra roles.

An open Creativity task exposes **Staffing…** for its bound staffing session
and **Rigors…** for independent task-default, gene-creation, composition and
evaluation overrides. Both apply to subsequent physical calls, including the existing
contract-correction call; an already dispatched call keeps its model and effort.
Changing the session affects other work sharing that session. Job rigor overrides
take precedence over the task default, then the session rigor. Rigor selects the
staffing document's tuning; it is not a direct effort selector.

`GET /api/tasks/<id>/creativity-rigor` reads the effective override map.
`POST` to the same route accepts `{"rigor": {...}}`, replacing that whole map;
`{"rigor": {}}` clears overrides and inherits the live session. Accepted keys are
`default`, `create_genes`, `compose_candidates` and `evaluate_candidates`, with values `low`, `medium`
or `high`. These edits preserve the original order, candidates, accepted scores
and checkpoint. They are allowed while running or paused, but not after completion
or cancellation. A task without a bound session can still edit its rigor overrides.

The evaluation budget defaults to `population_size * generation_limit`, using
the values resolved for the order. The advanced `max_evaluated_candidates`
field may be left empty for this automatic budget, or set explicitly to
another cap. Existing orders keep their recorded cap.
The budget counts accepted evaluations, including any reassessment after an
evaluator change; it is not a limit on tokens, money, or all physical calls.
Repertoire exhaustion may end a search before its maximum generation count;
historical legacy orders also retain their stagnation controls.

New Creativity orders default to 10 candidate combinations over 20
generations, with all 10 candidates from one generation handled in one batch.
Each batch first receives one composition call and then a separate evaluation
call over that immutable composition. Evaluation concurrency remains 1: batch
size controls how many candidates share each call, while concurrency controls
how many two-call batch pipelines may overlap. The resulting automatic
evaluation budget is 200 evaluated candidates; composition calls do not spend
additional candidate-budget places.

`gene_count` controls the fragment pool; `population_size` controls candidate
combinations per generation. The panel exposes both separately. The task view
exposes the accepted search material and every
scored candidate evaluation, including rejected combinations and their reasons.
Rejected candidates never enter the final proposal shortlist. If no valid
candidate exists yet, rejected candidates remain provisional parents so
crossover and mutation can continue exploring instead of restarting from an
unrelated random population.

### Duel documents

Choose **Duel** in the task form, or submit `task_executor: "duel"` through
the ordinary task API. Both authors receive the same request, context and
reference documents. `configuration.max_rounds` defaults to 10 and accepts
any positive integer, including 1. The initial production counts as round 1;
every new version receives its review, including the last configured round.

Both authors produce their versions in parallel within each round. Each
candidate writes one or more documents inside its own subdirectory of the
task output directory, optionally selected by `request.output_directory`.
The driver checks that both candidates have
non-empty deliverables there. It does not audit repository changes or police
cross-directory writes. The work area and references remain reading context;
Duel does not produce a repository-wide change or merge the two versions.

After production, the driver makes one independent reviewer call that reads
and compares both latest versions. It returns a score for each candidate and
one shared Markdown report of concrete strengths, defects and better alternatives,
with Brainstorming's opposition and Dante's few concrete questions about drift.
The comparison identifies what each author could learn from or copy from the
other. Both authors receive the same report and the locations of both versions
in the next round. Reuse is encouraged; neither copying nor diversity is required.
The reviewer's own context-search answers are discarded separately.

Duel keeps three separate conversations: one for each author and one for the
joint reviewer. Their conversation identifiers are persisted for subsequent
rounds and task resumes. Staffing is still resolved for each call; changing a
seat's provider family starts a new conversation for that seat only. Existing
tasks without saved conversations start retaining them on their next calls.
Each call still receives the current prompt, request,
round and document references. Earlier source research and decisions can be
reused while valid; new or changed sources and unresolved doubts warrant another
look. The current instructions take precedence over earlier conversation turns.
Authors read the current documents and shared report; the reviewer rereads both
current deliveries and grades their achieved quality. Earlier scores establish
no floor, and revisions or compliance with past suggestions earn no automatic
increase.

The reviewer assesses five generic quality dimensions supplied by the selected
prompt set and calculates their equally weighted arithmetic mean for each candidate.
The shared report contains every dimension score, its justification, and both sums
and means; the returned scores are those means without a later overall adjustment.
The driver stores them without calculating them. Dimension judgments are independent
of the criticisms and questions, not a count of findings or a relative ranking.
The only qualitative anchor is the literal maximum: "1 es obra maestra.
te borrarías antes que tocar un byte de ese trabajo entregado." The reviewer
chooses all lower scores without prescribed bands or score distributions.

An author can permanently declare its version finished. Its documents remain
available for the joint comparison while the other author continues; subsequent
joint reviews score both latest versions without restarting a finished author.
When both authors finish, no additional review is needed. The task ends
when both authors finish or the round limit is reached, and delivers both
versions with scores and their shared report. It neither declares a winner nor discards
the lower-scoring version. The panel opens each document and review report
in its existing document viewer. Without `request.output_directory`, results
live in `<workspace>/implementation/duel/<task-id>/a` and `b`, with the shared
report in `<workspace>/implementation/duel/<task-id>/reports/round-NNN/review.md`.
Resuming a task preserves the output directory already saved in its checkpoint.

Duel owns its author and reviewer prompt routes and result question sets.
Those questions direct the agents to seek context; the driver discards their
answers. Only the author's operational decision and deliverables, and the
reviewer's scores and shared report are retained in task state. Only the authors'
finish decisions and the configured round limit determine when the task ends.
Authors use brainstorm seats 1 and 2; the joint review uses review seat 1
(Codex in the default document). The
`default` and `literature` prompt sets each supply both Duel prompts, including
the opposition critique, Dante's anti-drift questions, and context checks.
Optional `configuration.rigor`
entries `author` and `reviewer` override `default`, then the live staffing
session's rigor; all three choices support `low`, `medium`, and `high`.
Rigor still selects the models, while every Duel author and reviewer call
uses `max` effort, including with the `literature` prompt set. This is a
per-call request to Staffing Router; it does not change stored staffing
documents, session settings, or the effort of other task types.
The task uses a prompt set and staffing session, with no
strategy profile.

### Standalone task Pause, Resume and Cancel

Standalone `agent_call`, `reviewed_task`, `deep_task`, `creativity` and `duel` orders share durable
Pause/Resume controls. A manual pause or execution failure preserves the task
identity, completed phases, child identities, evidence and accounting, with
`result: null`. Failure is not an automatic retry. The panel shows the reason,
the paused pipeline position, and **Resume** once the prior execution can no
longer write. **Pause** first displays `pausing` while active work reaches a
safe boundary; it is not permission to start a concurrent replacement.

- `POST /api/tasks/<id>/pause` accepts `{}` or `{"reason": "..."}`.
- `GET /api/tasks/<id>` returns the canonical `task` and separate `lifecycle`
  metadata, including `status`, `revision`, `reason`, `source`, control
  availability and any recovery blocker. Sidebar rows include a compact
  `lifecycle` without full attempt history.
- `POST /api/tasks/<id>/resume` requires `{"revision": <paused revision>}`.
  An obsolete or repeated request returns 409; it cannot accept another run.
- `POST /api/tasks/<id>/stop` remains permanent cancellation (**Cancel task**
  in the panel), distinct from Pause. Existing terminal records are immutable.

Deep-task controls operate on the existing parent/child family: a paused child
keeps its parent open, and Resume reuses the recorded child rather than creating
a replacement. Paused state survives a panel restart. Resume refuses while the
previous worker still owns the execution lease or unrelated work owns the tree;
the panel displays that blocker and updates availability on later polls.
An attached discussion's Start/Continue cannot bypass its owner's Pause:
Resume the task first. Add rounds remains a non-starting capacity change.
Error pauses and restart adoption stop independently running owned discussions
before reporting `paused`; uncertain process/provider quiescence leaves the
family `pausing`, with live indicators and its workspace reservation intact.
Cancel also respects that boundary and preserves completed-call accounting,
even if the workspace has been removed or temporarily unmounted.

These task coordinators still run in the panel backend. This change does not
move them into independent process sessions. Brainstorming retains its existing
session controls and round-limit continuation semantics; milestone-owned tasks
remain controlled through their run.

## The flow

[WORKSPACE.md](../WORKSPACE.md#what-is-a-milestone) explains which design
decisions merit independent approval. Each milestone starts with one
`skeleton` unit. Each slice then has one `slice_doc` unit followed by one
or more `slice_impl` parts.

Documentation runs:

    draft (edit-permission worker call) -> wip commit
      -> codex review rounds (REPORT-ONLY) until a clean round
      -> claude review rounds (REPORT-ONLY) until a clean round
      -> deterministic seal

Implementation runs:

    implement (focused checks while working) -> wip commit
      -> codex review rounds (REPORT-ONLY) until a clean round
      -> claude review rounds (REPORT-ONLY) until a clean round
      -> deterministic seal from the review evidence
         the wip commit becomes the GATE COMMIT
      -> continue with the next part or slice until all are complete
      -> run complete_verification before closing the milestone

Legacy runs perform the same final check inside the last implementation
unit before its seal. Earlier slices use focused checks in both layouts.

With two distinct reviewer families, the default order is Codex then Claude.
This order applies to documentation and implementation. Codex reviews the
whole candidate until clean or debt-clean. During Claude's phase, Codex
reviews each pending fix against the exact revision Claude inspected,
regardless of who fixed it. If the diff needs more work, Codex checks the
cumulative diff after the next fix. Once accepted, Claude reviews the whole
updated candidate again. This repeats until Claude is clean or debt-clean.
The seal cites the original Codex approval, each accepted Codex diff and
the final Claude approval. No additional Claude diff review is needed.

When a provider flags a milestone worker call for possible cybersecurity
risk, the driver retries that call once on the alternative family. The active
model set determines that family's model and effort for the same role and
round. This applies to drafting, implementation, fixes, full and delta
reviews, ratings, suite checkpoints and merge repair.
The next call uses its normal assignment. A merge repair can only change
providers within the same handoff on the original clean revision.

Substitute reviews count towards the original reviewer's turn. If Claude
finds an issue while covering Codex, the fix and further reviews stay in
the Codex phase until clean or debt-clean. Claude still owes its own full
review in a double review. If the alternative is unavailable or also
refuses, the milestone stops as `cybersecurity_risk` for manual resume.
Findings and explicit `blocked` replies follow their usual handling.

An unrelated change, a missing Git baseline or a changed implementation
scope requires fresh whole reviews. A fix with no changes preserves valid
approvals. A single reviewer continues to review the whole candidate after
each accepted edit. Workers use focused checks during review.
When a checkpoint belongs to an implementation review cycle,
suite changes restart review on the resulting bytes. A successful suite result
remains evidence for those bytes; review alone does not repeat the suite. A
later edit invalidates that evidence. A `complete_verification` task accepts
normal suite transformations and proceeds to its gate without adding reviews;
fixer repairs still follow their existing review requirement.

Under a reform strategy profile (any governing profile that is not the
`legacy` compat artifact), doc-unit drafts additionally pass the question
battery gate: the skeleton and each slice note must answer a fixed set of
engineering questions (victim, machinery, consumers, cheaper alternative,
cost; slice notes inherit those and answer the slice-scoped remainder) as
structure with evidence citations — written into the document and
mirrored in the contract JSON, where presence is machine-checked
(`contracts.validate_battery`; a violation costs the worker's single
repair retry). Reviews check presence AND substance (a hollow entry or
evidence that does not support its answer is a finding) but never
re-litigate the wording of an answered, evidenced entry. Reform reviewer
findings also hard-require the `plain`/`example` lay mirror. Legacy and
profile-less runs see none of this — their prompts and worker validation
stay byte-identical to the pre-reform driver (the one global change is
that `battery` is now a reserved output key on doc-draft kinds, so a
project contract extension may no longer claim it).

### Review/fix separation (whoever detects never fixes)

Every review — codex round, claude round, and delta review — is
REPORT-ONLY: it returns findings and edits nothing. That is a CONTRACT,
carried by the prompts and by `contracts.REPORT_KINDS`, which forbid
dispositions and file-change claims in a report envelope. It is no longer
re-verified by snapshotting the workspace around the call. Operator
decision on the evidence: across 6,326 recorded report-only rounds the
check never once caught a reviewer editing code, while its false
positives — artifact churn written by the reviewer's own build or test
run, which the prompts explicitly invite — repeatedly discarded good
reviews and burned worker time. The driver uses clean reviews to advance
state; dirty reviews queue their findings for the FIX LOOP:

    findings -> FIXER (edit permissions: verifies each finding against the
      real code/doc; concedes-and-fixes, or dissents-and-justifies)
      -> DELTA REVIEW (report-only, target = the pending correction
         relative to its recorded base revision)
      -> findings? -> back to the FIXER (same episode, capped by
         max_fix_loops)
      -> green -> AMEND into the working commit
      -> full review by the family whose phase is in progress

### Test placement

The `default` prompts ask authors and fixers to check nearby test files
before adding a case. Reuse a file focused on the same behavior if it
will stay within 500 lines or the project's stricter limit. Otherwise
create a file named for the behavior and verify test discovery. A single
test that needs more than 500 lines may occupy a file of its own. Include
the path, final line count and behavior in the environment-fit answer.

Full and delta reviewers check placement only for new cases. Existing
tests can be corrected in place. The driver adds this guidance when it
prepares the call, including with previously installed `default` prompts.
The line count is a prompt instruction and has no effect on the Git meter.

### Implementation debt

A slice can leave work assigned by the plan to a later slice or delegated
part. Reviewers check the obligations of the current part. A defect in those
obligations requires a decision even if the repair looks inexpensive.

Both full and delta reports send P0, P1 and P2 implementation findings to
the fixer for correction or evidence-based rejection. With classification
enabled, only P3 may be deferred. A separate assessment must rate the
consequences of leaving it unfixed as low or medium. The driver requires
and records `damage_basis=unfixed_consequences` and uses `drift_damage`.
Repair cost and probability cannot authorize deferral. This rule also
covers implementation reviews during verification. Old profiles with a
broader floor cannot widen it. Set `impl_reclassify_from` to `disabled` to
send all to the fixer.

Documentation keeps its own `doc_reclassify_from` floor (P2 by default)
and `p3_defer_max_risk` threshold. A supported contest with new evidence
goes directly to the fixer even in a mixed report. Each accepted debt
reference identifies one entry. Recorded debt remains available after
closure and does not by itself block the milestone.

A failing final suite opens a dedicated fixer episode through the preserved
synthetic P1. The fixer receives the goal, reviewed design, project context,
amendments, proportionality rules, command plan, and exact preserved failure
account. It judges this fresh evidence directly, without deferred-debt or
adjudicated-rejection lists; `rejected_adjudicated` is forbidden for the whole
suite repair episode. A design contradiction uses the existing `need_rethink`
route. Ordinary fixers retain their settled context, with adjudication references
checked against the real registry inside the call contract, never against debt.

The final suite fixer runs the complete command plan after any repairs.
If the fixer cannot leave the suite green, `blocked` stops the run. Its `ok`
certifies a passing suite on the exact workspace bytes and commands. Repairs
still go through delta and full review. The driver reuses that result until
the workspace bytes or commands change.

In the first phase the driver can checkpoint the pending changes after
five fixes and resume full review instead of requesting one more delta.
`delta_full_review_after_fixes` controls this threshold (zero disables it).
It counts prior dirty deltas in the same episode across Stop/Start and
Resume. Phase two always requires a real first-family diff review to
preserve its earlier approval. Verification and gap repairs keep their
own delta checks.

Per-act family policy (config "acts"): fixer is a fixed family name, "self",
or "opposite" (relative to the act's origin). The
`skeletoner` act drives all skeleton content work — its draft, re-drafts, and
fixes — with one operator-chosen model (default claude-opus-5-6/max); only
skeleton reviews stay on the review families. Phase-one delta checks
prefer the latest fixer's review seat. Phase two uses the first review
family's seat. Sealing launches no family worker.

The liveness watchdog kills a worker whose whole process tree burns less than
`worker_stall_min_cpu_s` of CPU across a full `worker_stall_window_s` window (a
frozen CLI); it is typed as a recoverable timeout and auto-resumed. There is no
hard wall-clock timeout, so a legitimate long-running test suite is never
touched. Set the window to zero to disable it.

For a full review (`review_round`), the driver can supply a missing final
brace or remove one unexpected `}` immediately after a complete finding.
It checks the entire recovered response against the active contract.
Duplicate keys and ambiguous replies prevent recovery. The panel records
the incident and the original text stays in `.run/raw/`. Local recovery
uses no additional worker call.

If the outer JSON is malformed, the correction request identifies its
syntax error, line and column. A valid JSON response with a missing field
still gets the contract's field error.

When a worker returns two malformed contract outputs (the original response
and the existing single correction), the milestone stops as `worker_output`.
While the service is running, its existing guard resumes this failure after
15 minutes; another malformed pair waits another 15 minutes. The panel shows
the scheduled resume time. Ordinary `worker_protocol` integrity failures,
explicit worker stops, and operator stops still require manual action. This
does not add another correction inside a worker call or change the existing
recovery policy for unclassified failures.

### Evidence for each finding

Full and delta reviewers supply a nonblank `validity.evidence` string for
each finding. The fixer independently checks each claim before editing and
records the basis for every decision, including rejection. The driver
validates the field's presence, type and length. The agents judge whether
the evidence supports the conclusion.

Reviewers and fixers answer the domain questions in that same field.

- **Software.** Trace a supported operation. Who initiates each step,
  where does it run, and what permits that exact state and order under
  the concurrency and recovery rules? For a design contradiction, cite the
  conflicting requirements.
- **Literature.** Locate the passage. What does the reader know at that
  point? Check viewpoint, setup, payoff and the intended effect in context.
- **Legal.** Identify the parties, capacities and dates. Cite the record
  for each material fact. For legal claims, check the governing authority,
  its conditions and exceptions. Explain how missing evidence affects the
  conclusion.

### Adjudicated rejections (no infinite finding loops)

A fixer rejects directly from its concrete validity account; it never invokes
another model. When the target was correct-but-misreadable, a `prevention`
edit documents the decision in the target itself. Every rejection lands in
the milestone-global registry
(derived from the append-only rounds; ids like `skeleton-claude-r1/F1`)
and is injected into EVERY subsequent review and fix prompt. Re-raising a
settled finding requires `contests` with the registry id and genuinely new
evidence — both validated structurally (unknown ids fail the run). A
duplicate without new evidence dies by pointer: `rejected_adjudicated`
citing the registry entry. A contested finding is
never killable by pointer — the contest re-opened that adjudication, so the
fixer must fix or reject it directly from current evidence (enforced
structurally). When the fixer CONCEDES a contested finding (`fixed`), the
contested adjudication is overturned: it leaves the registry, no longer
satisfies `adjudication_ref`, and the finding may be re-raised freely. The
jurisprudence is committed at every gate in the milestone's `adjudications.md` ledger.

### Git gates and the amend discipline

With `git.enabled`, the workspace is (or becomes) its own git repository —
strictly its OWN: a workspace nested inside another repo gets an
independent nested repo, and every staging/commit operation hard-fails
rather than touch an enclosing project. Each unit opens with a wip commit
of its draft; green fix episodes AMEND it (one clean commit per unit, no
patch stacking). When the reviews cover that amended commit and scheduled
verification has passed when due, the
deterministic seal finalizes it under the canonical gate message (`Seal milestone
skeleton`, `Seal slice NN note`, `Seal slice NN implementation and close`,
`Close milestone`). At each gate the driver regenerates the markdown
ledgers from state.json — the milestone record (`README.md`; `MILESTONE.md`
in the legacy `docs_dir: "docs"` layout), `review-log.md`,
`adjudications.md`, `closures/`, all under the run's `docs_dir`
(default `implementation/milestones/<slug>/`), plus the machine-maintained
milestone index in the parent directory — and folds them into the gate.
The JSON is the source of truth; ledgers are compiled views, so
ledger-vs-state drift is structurally impossible.

Access model: workers get full READ access (sibling repositories,
dependency checkouts — whatever tracing requires; the CLI bypass flags
stay). Edits are only legitimate inside the workspace and only for
edit-kind calls; the boundary is enforced by detection, not sandboxing.

## Demo (no LLMs, ~seconds)

    orchestrator/examples/calculator/run_demo.sh

The scripted calculator demo fixes the deliberate division bug alongside
the docstring issue found by Codex. Claude then flags a missing README.
Codex reviews that patch and Claude reviews the full implementation before
sealing. Final verification passes on its first attempt.

## Tests

When a checkpoint agent discovers this repository's official normal suite,
the proportional command is:

    python3 -m unittest orchestrator.tests.suite_checkpoint

For releases, large architectural changes, and deliberate deep verification,
run the exhaustive complement manually:

    python3 -m unittest orchestrator.tests.suite_extended

The two commands partition every retained test. Verify that inventory after
changing suite membership with:

    python3 -m unittest orchestrator.tests.test_suite_inventory

The checkpoint keeps fast unit and contract coverage, central routed-prompt,
state, validation, and driver boundaries, and the real fake-CLI lifecycle.
The extended suite retains slow failure matrices, Git/service/process cases,
multi-profile and compatibility permutations, and legacy prompt-substring
checks. See `orchestrator/tests/README.md` for the measured classification.

Tiers:
1. Unit: state transitions, append-only enforcement, JSON extraction,
   contract validation, subprocess runner against tiny fake commands.
2. Mock lifecycle: full milestone via `MockRunner`, happy path and every
   failure path (blocked worker, round caps, review tampering, protocol
   violations).
3. Fake-CLI e2e: real subprocesses, the calculator scenario end to end.
4. Real LLMs (opt-in, costs quota):

       ORCH_REAL_LLM=1 python3 -m unittest \
         orchestrator.tests.test_real_llm -v

   Uses `examples/calculator/config.real.json` (codex + claude CLIs must be
   installed and authenticated).

## Operational semantics

- **Worker calls are at-least-once.** State is saved atomically only after
  a step completes; a crash between a worker CLI call and that save leaves
  the pre-call state on disk, so resuming re-executes the same call over
  the (possibly half-mutated) workspace. Bookkeeping never duplicates —
  records exist only once saved — but LLM cost and workspace edits from the
  lost execution are not rolled back.
- **One driver mutation at a time.** Each action takes an advisory `flock`
  on `<state>.lock` and refuses (`ConcurrentRunError`) if the in-memory state
  is stale relative to disk — BEFORE running any worker call. A non-terminal
  Brainstorming wait poll is read-only and skips that mutation lock; terminal,
  stale, and failed polls retain the locked path. Two concurrent `run`/`step`
  invocations cannot double-execute side effects. (`serve` is read-only and
  needs no lock.)
- **Snapshot exclusions.** Workspace snapshots skip runtime dirs and
  common Python tool caches (`.git`, `.orchestrator`, `__pycache__`,
  `.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `.hypothesis`, `.tox`,
  `*.egg-info`), so a report-only worker whose focused checks write tool
  caches is not falsely invalidated. With git enabled the tamper universe
  additionally honors `.gitignore`, at every depth: a vendored submodule or
  embedded repo is still walked as a subtree, minus the regions ITS OWN git
  ignores, so a reviewer running the project's tests does not read as
  tampering because a vendored dependency rebuilt its `_build/`. The rule
  that makes that safe is that an ignored region is outside the universe, so
  CHANGING what a repo ignores is never free: every file deciding it is
  hashed wherever it lives — `info/exclude` and `config` from the repo's
  common git dir (a linked worktree reads both from there, not from its own),
  the `core.excludesFile` target, and the rule file of any region that cloaks
  itself. A nested repo whose git cannot answer keeps the fully unfiltered
  walk. The deliberate residual, unchanged from what the workspace repo has
  always done for its own ignored regions: content inside an already-ignored
  region is not covered, and such files can never reach a diff, a commit or a
  seal. Reviewers run only focused checks. The full suite belongs to final
  verification and its dedicated repair path. Add tool-specific cache
  directory names (or fnmatch patterns) via the `snapshot_exclude_dirs`
  config list. Cache FILES written at the workspace root (e.g. coverage's
  `.coverage`) are not excludable; point such tools elsewhere (e.g.
  `COVERAGE_FILE`).
## Deliberate v0 divergences from canon v0.9

- The seal is a deterministic ledger result after the required reviews and any
  scheduled verification due at that boundary; it launches no reviewer and has
  no concurrency mode.
- The pre-relaunch self-review disappears as a bookkeeping device: every
  round already is a fresh stateless agent, and bookkeeping is code now.
- Gate commits, the amend discipline, and delta reviews require `git.enabled`
  (off by default for pure-state CLI runs; the demo config and service-panel
  launches enable it); pushing is not automated — the operator pushes.

These are inputs for canon v10, which will be written against this driver.
