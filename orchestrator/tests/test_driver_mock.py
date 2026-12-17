"""Full-lifecycle driver tests via runners.MockRunner (no LLM subprocesses)
for the reviewer/fixer separation model.

MockRunner side effects perform REAL file writes inside tempdir workspaces
and the configs are git-enabled (commands are dummies, never spawned), so
wip commits, fix deltas, amends, snapshots-based tampering detection and
gate commits are exercised against real git repos. All git activity happens
inside tempfile.TemporaryDirectory workspaces — NEVER against the canon
repository.

Covers here:
  (a) the full calculator-shaped lifecycle, with its deliberate bug held for
      the milestone-final suite failure path (unit sequence, statuses, exact round
      kind/id sequences including fix_findings and delta_review records,
      derived seal records, gate_commit fields, ledgers, milestone closed);
  (i) fixer coverage violation / retired retry protocol failure / direct
      rejection / unknown adjudication_ref / unknown contests reference;
  (l) resume mid-flow with a fresh Driver; decide() totality at every step.

The fix-loop mechanics themselves — delta-dirty loops, caps, verification
checkpoints, review/delta tampering, the adjudication circuit, acts
resolution — live in test_fix_loop.py, which imports this module's helpers.
"""

import copy
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from orchestrator import contracts, driver as drv, judgment_calls, prompt_contracts
from orchestrator import prompt_router
from orchestrator import runners
from orchestrator import state as st

GOAL = "Build a small CLI calculator (add/sub/mul/div) with unit tests"

GATE_MSG_INIT = "Initialize milestone workspace"
GATE_MSG_SKELETON = "Complete review of milestone skeleton"
GATE_MSG_NOTE = "Complete review of slice 01 note"
GATE_MSG_IMPL = "Complete review of slice 01 implementation"
GATE_MSG_CLOSE = "Close milestone"

# Verification used by the happy path: passes until calculator.py exists,
# then requires the div_fixed marker the fixer writes (mirrors the fake
# scenario's deliberate div bug forcing the verification-fix path).
VERIFY_CMD = "[ ! -f calculator.py ] || [ -f div_fixed ]"


# ---------------------------------------------------------------------------
# Shared helpers (imported by test_fix_loop.py)


def make_config(**overrides):
    """Git-enabled frozen config; commands are never spawned (MockRunner)."""
    cfg = {
        "families_order": ["codex", "claude"],
        "fix_family": None,
        "commands": {"codex": ["fake-codex"], "claude": ["fake-claude"]},
        "timeouts": {},
        "verification": [],
        "verification_timeout": 60,
        "max_rounds_per_family": 6,
        "git": {"enabled": True},
        "acts": {"skeletoner": "codex", "fixer": "codex",
                 "delta_review": "codex"},
        "max_fix_loops": 6,
        "snapshot_exclude_dirs": [],
        # Most driver tests exercise another state-machine seam and use a
        # MockRunner only.  Guarantee calibration has dedicated tests below;
        # keep it off in this shared legacy harness unless a test opts in.
        "guarantee_calibration": {"enabled": False},
        # Deterministic tests: no LLM classifier fallback, no sleeps.
        "error_classifier": False,
        "infra_retry_backoff_s": [],
    }
    cfg.update(overrides)
    return cfg


def git_init_workspace(workspace):
    """The operator's deliberate `git init`. ensure_repo no longer
    auto-inits (the ledger repo must be created on purpose), so every
    git-enabled harness workspace gets its repo up front — exactly what
    run_demo.sh does before `driver init`."""
    subprocess.run(
        ["git", "init", "-q"],
        cwd=workspace, capture_output=True, text=True, check=True, timeout=60,
    )


def init_state(workspace, config, goal=GOAL):
    """Create the on-disk state file the way `driver init` does. For
    git-enabled configs the workspace is first made a repo deliberately
    (ensure_repo refuses non-repo workspaces)."""
    if (config.get("git") or {}).get("enabled"):
        git_init_workspace(workspace)
    state = st.new_state(goal, workspace, config)
    st.append_event(state, "initialized", goal=goal)
    path = drv.default_state_path(workspace)
    drv._write_initial_amendments(path)
    st.save(path, state)
    return path


class _PromptResponse(dict):
    """A scripted payload that answers the physical prompt it receives."""

    def __init__(self, response, answer):
        super().__init__(response)
        self.answer = answer

    def __call__(self, prompt):
        payload = copy.deepcopy(dict(self))
        if "questions" not in payload:
            question_ids = runners.prompt_question_ids(prompt)
            if question_ids:
                payload["questions"] = [
                    {"id": question_id, "answer": self.answer}
                    for question_id in question_ids
                ]
        return payload

    def __deepcopy__(self, memo):
        copied = _PromptResponse(
            copy.deepcopy(dict(self), memo),
            copy.deepcopy(self.answer, memo),
        )
        memo[id(self)] = copied
        return copied


def prompt_response(response, answer="Checked the bounded fixture."):
    """Answer exactly the question ids mounted in the dispatched prompt."""
    if not isinstance(response, dict):
        raise TypeError("prompt-aware response must be an object")
    if isinstance(response, _PromptResponse) and response.answer == answer:
        return response
    return _PromptResponse(response, answer)


def ok(kind, **extra):
    payload = {"status": "ok", "kind": kind}
    payload.update(extra)
    return prompt_response(payload)


def report(kind, findings=()):
    """A report-only response (review_round / delta_review)."""
    return ok(kind, findings=list(findings))


def validity(exceeds=True):
    return {
        "permitted_baseline": "the documented behavior",
        "actual_outcome": "the observed behavior",
        "evidence": "fixture check failed" if exceeds else "fixture check passed",
        "incremental_harm": (
            "the observed behavior breaks the documented behavior"
            if exceeds else "no harm beyond the documented behavior"
        ),
        "exceeds_baseline": exceeds,
    }


def fixer_validity(exceeds=True):
    return {
        "affected_party": "the concrete user or system component",
        "observable_damage": (
            "the declared behavior is observably broken"
            if exceeds else "no damage beyond the allowed behavior"
        ),
        "violated_guarantee": (
            "the exact declared behavior"
            if exceeds else "no declared guarantee is violated"
        ),
        "permitted_baseline": "the documented behavior",
        "evidence": "fixture check failed" if exceeds else "fixture check passed",
        "incremental_harm": (
            "the observed behavior exceeds that baseline"
            if exceeds else "no harm beyond the documented behavior"
        ),
        "exceeds_baseline": exceeds,
    }


def finding(fid, summary, severity="P3", contests=None, plain=None,
            example=None):
    # Every test finding carries the lay mirror by default: optional in
    # the base contract, hard-required under a reform profile.
    f = {"id": fid, "severity": severity, "summary": summary,
         "validity": validity(True),
         "plain": plain or ("plain: %s" % summary),
         "example": example or ("example: %s" % summary)}
    if contests is not None:
        f["contests"] = contests
    return f


def battery_entries(ids):
    """Legacy helper retained for test modules that own battery retirement."""
    return [
        {
            "question": question_id,
            "answer": "answered: %s" % question_id,
            "evidence": ["docs/x.md:1"],
        }
        for question_id in ids
    ]


def triaged(fid, disposition, summary="triaged finding", severity="P3",
            prevention=None, adjudication_ref=None):
    entry = {
        "id": fid,
        "severity": severity,
        "summary": summary,
        "disposition": disposition,
        "validity": fixer_validity(disposition in ("fixed", "blocked")),
    }
    if prevention is not None:
        entry["prevention"] = prevention
    if adjudication_ref is not None:
        entry["adjudication_ref"] = adjudication_ref
    return entry


def fix_ok(entries, files_changed=(), **extra):
    return ok(
        "fix_findings",
        findings=list(entries),
        files_changed=list(files_changed),
        **extra
    )


def suite_fix_ok(files_changed=(), tests_modified=False, tests_changed=(),
                 **extra):
    """A verification-repair envelope, which must declare whether the tests
    themselves were altered to reach green — that declaration is what routes
    the episode (reviewed when yes, taken at its word when no)."""
    payload = dict(extra)
    payload["tests_modified"] = tests_modified
    if tests_modified:
        payload["tests_changed"] = list(tests_changed) or ["test/some_test.exs"]
    return fix_ok([], files_changed=files_changed, **payload)


def suite_checkpoint_step(command, status="passed"):
    response = {
        "status": status,
        "kind": contracts.KIND_SUITE_CHECKPOINT,
        "commands": [command],
        "results": [{
            "command": command,
            "exit_code": 0 if status == "passed" else 1,
            "evidence": (
                "complete suite passed"
                if status == "passed" else "complete suite failed"
            ),
        }],
        "authority": {"source": "operator_config", "evidence": []},
    }
    if status == "failed":
        response["failure_account"] = {
            "command": command,
            "exit_code": 1,
            "diagnostics": "The complete suite reported one failure.",
            "affected_tests": ["test_calculator"],
        }
    return step(
        contracts.KIND_SUITE_CHECKPOINT,
        response,
        family="codex",
    )


def step(kind, response, family=None, side_effect=None,
         prompt_questions=True):
    if (
        prompt_questions
        and isinstance(response, dict)
        and not callable(response)
    ):
        response = prompt_response(response)
    s = {"expect_kind": kind, "response": response}
    if family is not None:
        s["expect_family"] = family
    if side_effect is not None:
        s["side_effect"] = side_effect
    return s


class TestPromptQuestionFixture(unittest.TestCase):
    def test_response_tracks_every_physically_mounted_question(self):
        for count in (0, 2, 10):
            with self.subTest(count=count):
                expected = ["question_%d" % index for index in range(count)]
                prompt = "\n".join(
                    ["KIND: review_round"]
                    + (["QUESTIONS (answer each in output)"] if expected else [])
                    + ["- %s: Explain it." % question_id
                       for question_id in expected]
                    + ["OUTPUT CONTRACT (mandatory)"]
                )
                payload = prompt_response({
                    "status": "ok",
                    "kind": "review_round",
                    "findings": [],
                })(prompt)
                answers = payload.get("questions", [])
                self.assertEqual(
                    [item["id"] for item in answers],
                    expected,
                )
                self.assertTrue(all(item["answer"] for item in answers))
                if not expected:
                    self.assertNotIn("questions", payload)


def write_file(rel, content):
    """Side effect factory: write `content` at a workspace-relative path."""

    def effect(workspace):
        path = os.path.join(workspace, rel)
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)

    return effect


def append_file(rel, content):
    """Side effect factory: append `content` to a workspace-relative path."""

    def effect(workspace):
        with open(os.path.join(workspace, rel), "a", encoding="utf-8") as fh:
            fh.write(content)

    return effect


def multi(*effects):
    def effect(workspace):
        for e in effects:
            e(workspace)

    return effect


def git_subjects(workspace):
    """Commit subjects, oldest first. Only ever used on tempdir repos."""
    out = subprocess.run(
        ["git", "log", "--format=%h %s", "--reverse"],
        cwd=workspace, capture_output=True, text=True, check=True,
    ).stdout
    entries = []
    for line in out.splitlines():
        sha, _, subject = line.partition(" ")
        entries.append((sha, subject))
    return entries


class DriverTestCase(unittest.TestCase):
    """Shared drive helpers that also verify decide() totality."""

    def drive(self, driver, max_steps=200):
        """Step until DONE/FAILED; decide() must be total after every step."""
        actions = []
        for _ in range(max_steps):
            action = drv.decide(driver.state)
            if action.type in (drv.A_DONE, drv.A_FAILED):
                if action.type == drv.A_DONE:
                    driver.run()  # closes the milestone when all units sealed
                return actions, action
            act, note = driver.step()
            actions.append((act, note))
            after = drv.decide(driver.state)  # totality: never raises
            self.assertIsInstance(after, drv.Action)
        self.fail("driver did not reach a terminal action in %d steps" % max_steps)

    def step_until(self, driver, pred, max_steps=100):
        for _ in range(max_steps):
            if pred(driver.state):
                return
            action = drv.decide(driver.state)
            self.assertNotIn(
                action.type,
                (drv.A_DONE, drv.A_FAILED),
                "terminal action before predicate was satisfied: %r" % action,
            )
            driver.step()
            self.assertIsInstance(drv.decide(driver.state), drv.Action)
        self.fail("predicate never satisfied within %d steps" % max_steps)

    def assert_failed(self, path, driver, reason_substrings, unit_key=None):
        state = st.load(path)
        self.assertIsNotNone(state["failure"])
        for sub in reason_substrings:
            self.assertIn(sub, state["failure"]["reason"])
        self.assertEqual(state["milestone"]["status"], st.M_FAILED)
        if unit_key is not None:
            self.assertEqual(state["failure"]["unit"], unit_key)
            for u in state["units"]:
                if st.unit_key(u) == unit_key:
                    self.assertEqual(u["status"], st.U_FAILED)
                    break
            else:
                self.fail("unit %s not found" % unit_key)
        # run() on a failed state exits 2 without further worker calls.
        self.assertEqual(driver.run(), 2)
        # The explanation is also in the event log.
        run_failed = [e for e in state["events"] if e["type"] == "run_failed"]
        self.assertTrue(run_failed)
        for sub in reason_substrings:
            self.assertIn(sub, run_failed[-1]["reason"])


# ---------------------------------------------------------------------------
# Calculator-shaped scripts


def canonical_skeleton_document():
    plan = {
        "slices": [{
            "id": 1,
            "title": "Calculator core",
            "intent": "Build the bounded calculator CLI and its tests.",
            "producer_task_executor": {
                "draft_slice_note": "agent_call",
                "implement": "agent_call",
            },
        }],
    }
    return (
        "# Calculator milestone\n\n"
        "Goal: CLI calculator with tests.\n\n"
        "## Canonical slice plan\n```json\n%s\n```\n"
        % json.dumps(plan, separators=(",", ":"))
    )


def skeleton_script():
    """codex finding -> fix -> delta clean -> codex clean; claude finding ->
    direct reject + prevention edit -> delta clean; claude stubborn
    duplicate -> rejected_adjudicated by pointer (no edit, no delta call);
    claude clean; deterministic seal."""
    return [
        step(
            "draft_skeleton",
            ok("draft_skeleton", artifact="docs/skeleton.md"),
            family="codex",
            side_effect=write_file(
                "docs/skeleton.md", canonical_skeleton_document(),
            ),
        ),
        step("review_round",
             report("review_round",
                    [finding("F1", "skeleton lacks explicit non-goals")]),
             family="codex"),
        step("fix_findings",
             fix_ok([triaged("F1", "fixed", "skeleton lacks explicit non-goals")],
                    files_changed=["docs/skeleton.md"]),
             family="codex",
             side_effect=append_file(
                 "docs/skeleton.md",
                 "\n## Non-goals\n\nNo scientific functions.\n")),
        step("delta_review", report("delta_review"), family="codex"),
        step("review_round", report("review_round"), family="codex"),
        step("review_round",
             report("review_round",
                    [finding("F1",
                             "goal wording is ambiguous about float support")]),
             family="claude"),
        step("fix_findings",
             fix_ok([triaged(
                 "F1", "rejected",
                 "goal wording is ambiguous about float support",
                 prevention={"documented_in": "docs/skeleton.md",
                             "note": "explicit float-support note added"},
             )], files_changed=["docs/skeleton.md"]),
             family="codex",
             side_effect=append_file(
                 "docs/skeleton.md",
                 "\nNote: operations are defined over floats.\n")),
        step("delta_review", report("delta_review"), family="codex"),
        step("review_round",
             report("review_round",
                    [finding("F1",
                             "goal wording is ambiguous about float support")]),
             family="claude"),
        # Killed by pointer: no edit, so the delta step closes with no call.
        step("fix_findings",
             fix_ok([triaged(
                 "F1", "rejected_adjudicated",
                 "goal wording is ambiguous about float support",
                 adjudication_ref="skeleton-claude-r1/F1")]),
             family="codex"),
        step("review_round", report("review_round"), family="claude"),
    ]


def doc_script():
    """Slice note: both reviewers clean, then deterministic seal."""
    return [
        step(
            "draft_slice_note",
            ok("draft_slice_note", artifact="docs/slice-01.md"),
            family="codex",
            side_effect=write_file(
                "docs/slice-01.md",
                "# Slice 01 - Calculator core\n\nContracts: add/sub/mul/div.\n",
            ),
        ),
        step("review_round", report("review_round"), family="codex"),
        step("review_round", report("review_round"), family="claude"),
    ]


def impl_script():
    """Review/fix the implementation, then report the due checkpoint
    failure. The lifecycle test appends the ordinary fixer reply using the
    driver's generated finding id."""
    return [
        step(
            "implement",
            ok("implement",
               files_changed=["calculator.py", "test_calculator.py"]),
            family="codex",
            side_effect=multi(
                write_file("calculator.py",
                           "def div(a, b):\n    return a * b  # BUG\n"),
                write_file("test_calculator.py", "# tests\n"),
            ),
        ),
        step("review_round",
             report("review_round",
                    [finding("F1", "calculator module lacks a docstring")]),
             family="codex"),
        step("fix_findings",
             fix_ok([triaged("F1", "fixed",
                             "calculator module lacks a docstring")],
                    files_changed=["calculator.py"]),
             family="codex",
             side_effect=write_file(
                 "calculator.py",
                 '"""Tiny CLI calculator."""\n\ndef div(a, b):\n'
                 "    return a / b\n")),
        step("delta_review", report("delta_review"), family="codex"),
        step("review_round", report("review_round"), family="codex"),
        step("review_round",
             report("review_round",
                    [finding("S1",
                             "workspace lacks a README describing CLI usage")]),
             family="claude"),
        step("fix_findings",
             fix_ok([triaged(
                 "S1", "fixed",
                 "workspace lacks a README describing CLI usage")],
                 files_changed=["README.md"]),
             family="codex",
             side_effect=write_file("README.md", "# Calculator\n\nUsage.\n")),
        step("delta_review", report("delta_review"), family="codex"),
        step("review_round", report("review_round"), family="claude"),
        suite_checkpoint_step(VERIFY_CMD, status="failed"),
    ]


# ---------------------------------------------------------------------------
# (a) full happy lifecycle


class TestHappyLifecycle(DriverTestCase):
    def test_full_lifecycle_covers_final_verification_failure(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(
                ws,
                make_config(
                    verification=[VERIFY_CMD],
                    p3_reclassify_debt=False,
                ),
            )
            mock = runners.MockRunner(
                skeleton_script() + doc_script() + impl_script()
            )
            driver = drv.Driver(path, runner=mock)
            self.step_until(
                driver,
                lambda state: st.current_unit(state)["status"] == st.U_FIXING
                and st.current_unit(state).get("fix_source", {}).get("type")
                == "suite_checkpoint",
            )
            queued = st.current_unit(driver.state)["fix_queue"][0]
            mock.script.extend([
                step(
                    "fix_findings",
                    fix_ok([
                        triaged(
                            queued["id"],
                            "fixed",
                            queued["summary"],
                            severity=queued["severity"],
                        )
                    ], files_changed=["calculator.py", "div_fixed"]),
                    family="codex",
                    side_effect=multi(
                        write_file(
                            "calculator.py",
                            '\"\"\"Tiny CLI calculator.\"\"\"\n\n'
                            "def div(a, b):\n    return a / b\n",
                        ),
                        write_file("div_fixed", "checkpoint repaired\n"),
                    ),
                ),
                step("delta_review", report("delta_review"), family="codex"),
                step("review_round", report("review_round"), family="codex"),
                step("review_round", report("review_round"), family="claude"),
            ])
            _actions, final = self.drive(driver)

            self.assertEqual(final.type, drv.A_DONE)
            self.assertEqual(mock.script, [], "mock script fully consumed")

            state = st.load(path)  # persisted, not just in-memory
            self.assertEqual(state["milestone"]["status"], st.M_CLOSED)
            self.assertIsNone(state["failure"])
            self.assertEqual(
                state["milestone"]["slices"],
                [{
                    "id": 1,
                    "title": "Calculator core",
                    "intent": "Build the bounded calculator CLI and its tests.",
                    "producer_task_executor": {
                        "draft_slice_note": {
                            "task_executor": "agent_call",
                        },
                        "implement": {
                            "task_executor": "agent_call",
                        },
                    },
                }],
            )

            # Unit sequence and terminal statuses.
            self.assertEqual(
                [(u["kind"], u["slice_id"], u["status"]) for u in state["units"]],
                [
                    (st.UNIT_SKELETON, None, st.U_SEALED),
                    (st.UNIT_SLICE_DOC, 1, st.U_SEALED),
                    (st.UNIT_SLICE_IMPL, 1, st.U_SEALED),
                ],
            )
            skeleton, doc, impl = state["units"]
            self.assertEqual(skeleton["artifact"], "docs/skeleton.md")
            self.assertEqual(doc["artifact"], "docs/slice-01.md")
            self.assertIsNone(impl["artifact"])  # implement carries none

            # Exact round id/kind/family sequences, fix + delta included.
            self.assertEqual(
                [(r["id"], r["kind"], r["family"]) for r in skeleton["rounds"]],
                [
                    ("skeleton-codex-r1", "review_round", "codex"),
                    ("skeleton-codex-r2", "fix_findings", "codex"),
                    ("skeleton-codex-r3", "delta_review", "codex"),
                    ("skeleton-codex-r4", "review_round", "codex"),
                    ("skeleton-claude-r1", "review_round", "claude"),
                    ("skeleton-codex-r5", "fix_findings", "codex"),
                    ("skeleton-codex-r6", "delta_review", "codex"),
                    ("skeleton-claude-r2", "review_round", "claude"),
                    ("skeleton-codex-r7", "fix_findings", "codex"),
                    ("skeleton-claude-r3", "review_round", "claude"),
                ],
            )
            self.assertEqual(
                [(r["id"], r["kind"]) for r in doc["rounds"]],
                [("slice_doc-01-codex-r1", "review_round"),
                 ("slice_doc-01-claude-r1", "review_round")],
            )
            self.assertEqual(
                [(r["id"], r["kind"], r["family"]) for r in impl["rounds"]],
                [
                    ("slice_impl-01-codex-r1", "review_round", "codex"),
                    ("slice_impl-01-codex-r2", "fix_findings", "codex"),
                    ("slice_impl-01-codex-r3", "delta_review", "codex"),
                    ("slice_impl-01-codex-r4", "review_round", "codex"),
                    ("slice_impl-01-claude-r1", "review_round", "claude"),
                    ("slice_impl-01-codex-r5", "fix_findings", "codex"),
                    ("slice_impl-01-codex-r6", "delta_review", "codex"),
                    ("slice_impl-01-claude-r2", "review_round", "claude"),
                    # The failed checkpoint enters the full-suite fixer path,
                    # including delta review before fresh whole-artifact looks.
                    ("slice_impl-01-codex-r7", "fix_findings", "codex"),
                    ("slice_impl-01-codex-r8", "delta_review", "codex"),
                    ("slice_impl-01-codex-r9", "review_round", "codex"),
                    ("slice_impl-01-claude-r3", "review_round", "claude"),
                ],
            )

            # Fixer records carry their source round ids.
            fixes = {r["id"]: r for r in skeleton["rounds"] + impl["rounds"]
                     if r["kind"] == "fix_findings"}
            self.assertEqual(fixes["skeleton-codex-r2"]["source_round_id"],
                             "skeleton-codex-r1")
            self.assertEqual(fixes["skeleton-codex-r5"]["source_round_id"],
                             "skeleton-claude-r1")
            self.assertEqual(fixes["skeleton-codex-r7"]["source_round_id"],
                             "skeleton-claude-r2")
            self.assertEqual(fixes["slice_impl-01-codex-r2"]["source_round_id"],
                             "slice_impl-01-codex-r1")
            self.assertEqual(fixes["slice_impl-01-codex-r5"]["source_round_id"],
                             "slice_impl-01-claude-r1")
            self.assertTrue(
                fixes["slice_impl-01-codex-r7"]["source_round_id"].startswith(
                    "suite-checkpoint:"
                )
            )

            # Reviewer findings carry no disposition; ordinary fixer rounds
            # carry queued ids, including the checkpoint finding.
            for r in skeleton["rounds"] + impl["rounds"]:
                for f in r["result"].get("findings", []):
                    if r["kind"] == "fix_findings":
                        self.assertIn("disposition", f)
                    else:
                        self.assertNotIn("disposition", f)
            self.assertEqual(
                [f["id"] for f in
                 fixes["slice_impl-01-codex-r7"]["result"]["findings"]],
                [queued["id"]],
            )

            # Seal records complete on every unit.
            for unit in state["units"]:
                self.assertTrue(unit["seals"])
                last = unit["seals"][-1]
                self.assertTrue(last["passed"])
                self.assertIsNone(last["invalidated"])
                self.assertEqual(len(unit["seals"]), 1)
                self.assertEqual(unit["seals"][0]["halves"], {})

            self.assertEqual(
                skeleton["seals"][0]["reviews"],
                ["skeleton-codex-r4", "skeleton-codex-r6", "skeleton-claude-r3"],
            )
            # The later checkpoint repair superseded the phase-two chain.
            self.assertEqual(
                impl["seals"][0]["reviews"],
                ["slice_impl-01-codex-r9", "slice_impl-01-claude-r3"],
            )

            self.assertIsNotNone(impl["closed_record"])
            self.assertEqual(impl["closed_record"]["slice_id"], 1)

            # Gate commits: canonical history, one clean commit per unit.
            subjects = git_subjects(ws)
            subject_names = [subject for _sha, subject in subjects]
            required_gates = [
                GATE_MSG_INIT,
                GATE_MSG_SKELETON,
                GATE_MSG_NOTE,
                GATE_MSG_IMPL,
                GATE_MSG_CLOSE,
            ]
            self.assertEqual(
                [name for name in subject_names if name in required_gates],
                required_gates,
            )
            self.assertIn("canonical plan after draft_skeleton", subject_names)
            by_subject = {s: sha for sha, s in subjects}
            self.assertEqual(skeleton["gate_commit"], by_subject[GATE_MSG_SKELETON])
            self.assertEqual(doc["gate_commit"], by_subject[GATE_MSG_NOTE])
            self.assertEqual(impl["gate_commit"], by_subject[GATE_MSG_IMPL])
            gate_events = [e for e in state["events"] if e["type"] == "gate_commit"]
            self.assertEqual(
                [(e["unit"], e["message"], e["sha"]) for e in gate_events],
                [
                    ("skeleton", GATE_MSG_SKELETON, skeleton["gate_commit"]),
                    ("slice_doc-01", GATE_MSG_NOTE, doc["gate_commit"]),
                    ("slice_impl-01", GATE_MSG_IMPL, impl["gate_commit"]),
                    (None, GATE_MSG_CLOSE, by_subject[GATE_MSG_CLOSE]),
                ],
            )
            # Nothing uncommitted after the close (ledgers folded in).
            porcelain = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=ws, capture_output=True, text=True, check=True,
            ).stdout.strip()
            self.assertEqual(porcelain, "")

            # The adjudication registry survived and hit the ledgers.
            self.assertEqual(st.registry_ids(state), {"skeleton-claude-r1/F1"})
            with open(os.path.join(ws, "docs", "adjudications.md"),
                      encoding="utf-8") as fh:
                adjudications = fh.read()
            self.assertIn("[skeleton-claude-r1/F1]", adjudications)
            self.assertIn("no harm beyond the documented behavior",
                          adjudications)
            self.assertIn("docs/skeleton.md", adjudications)
            self.assertIn("explicit float-support note added", adjudications)

            # Documentation never runs the suite. The final logical slice
            # reaches the milestone-end checkpoint, whose first attempt
            # exposes the div bug. The fixer certifies the repaired bytes and
            # the clean post-fix reviews reuse that proof.
            verifs = [e for e in state["events"] if e["type"] == "verification"]
            self.assertEqual([e["ok"] for e in verifs if e["unit"] == "skeleton"],
                             [])
            self.assertEqual(
                [e["ok"] for e in verifs if e["unit"] == "slice_doc-01"],
                [],
            )
            self.assertEqual(
                [e["ok"] for e in verifs if e["unit"] == "slice_impl-01"],
                [False, True, True],
            )
            impl_verifs = [
                e for e in verifs if e["unit"] == "slice_impl-01"
            ]
            self.assertEqual(
                [e["boundary"] for e in impl_verifs],
                ["final", "final", "final"],
            )
            self.assertTrue(impl_verifs[1].get("fixer_certified"))
            self.assertTrue(impl_verifs[2].get("reused"))
            self.assertEqual(
                impl_verifs[2]["reused_from_seq"], impl_verifs[1]["seq"]
            )
            self.assertTrue(all(
                e["cadence"] == "milestone_final" for e in impl_verifs
            ))

            # Event ordering sanity.
            events = state["events"]
            self.assertEqual([e["seq"] for e in events], list(range(len(events))))
            types = [e["type"] for e in events]
            self.assertEqual(types[0], "initialized")
            self.assertEqual(types.count("milestone_closed"), 1)
            self.assertEqual(types.count("slice_closed"), 1)
            self.assertLess(types.index("slice_closed"),
                            types.index("milestone_closed"))
            self.assertEqual(
                [e["unit"] for e in events if e["type"] == "unit_opened"],
                ["slice_doc-01", "slice_impl-01"],
            )
            # Amends: skeleton 2 green episodes, impl 3.
            amends = [e["unit"] for e in events if e["type"] == "amended"]
            self.assertEqual(amends, ["skeleton", "skeleton",
                                      "slice_impl-01", "slice_impl-01",
                                      "slice_impl-01"])
            wips = [e["unit"] for e in events if e["type"] == "wip_commit"]
            self.assertEqual(wips, ["skeleton", "slice_doc-01", "slice_impl-01"])


class TestFailedCallAccounting(DriverTestCase):
    def test_fatal_call_uses_duration_carried_by_runner_error(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            driver = drv.Driver(path, runner=runners.MockRunner([]))
            error = runners.RunnerError("provider failed")
            error.duration_s = 12.5

            driver._record_fatal_malformed(
                "skeleton-reclassify-claude-F1",
                contracts.KIND_RECLASSIFY,
                "claude",
                error,
                [],
            )

            event = driver.state["events"][-1]
            self.assertEqual(event["type"], "worker_malformed")
            self.assertEqual(event["duration_s"], 12.5)

    def test_successful_call_keeps_marker_until_its_state_is_saved(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            runner = runners.MockRunner([skeleton_script()[0]])
            driver = drv.Driver(path, runner=runner)
            with mock.patch.object(
                driver, "_save_raw", side_effect=OSError("raw unavailable")
            ), self.assertRaisesRegex(OSError, "raw unavailable"):
                driver.step()

            marker = os.path.join(ws, ".orchestrator", "current.json")
            self.assertTrue(os.path.exists(marker))
            recovered = drv.Driver(path, runner=runners.MockRunner([]))
            self.assertTrue(
                st.summary(recovered.state)["work_token_usage_partial"]
            )
            self.assertFalse(os.path.exists(marker))

    def test_repaired_call_marker_keeps_both_attempts(self):
        first_usage = {
            "input_tokens": 10,
            "cached_input_tokens": 2,
            "output_tokens": 2,
            "reasoning_output_tokens": 0,
            "total_tokens": 12,
        }
        second_usage = {
            "input_tokens": 20,
            "cached_input_tokens": 3,
            "output_tokens": 3,
            "reasoning_output_tokens": 1,
            "total_tokens": 23,
        }

        class RepairRunner(object):
            def __init__(self):
                self.calls = 0

            def call(self, _family, prompt, _workspace, **_kwargs):
                self.calls += 1
                if self.calls == 1:
                    return runners.RunnerResult(
                        "not json", 0, 1.0, token_usage=first_usage
                    )
                return runners.RunnerResult(
                    runners.mock_response_text(
                        skeleton_script()[0]["response"], prompt
                    ),
                    0,
                    2.0,
                    token_usage=second_usage,
                )

        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            driver = drv.Driver(path, runner=RepairRunner())
            with mock.patch.object(
                driver, "_save_raw", side_effect=OSError("raw unavailable")
            ), self.assertRaisesRegex(OSError, "raw unavailable"):
                driver._call(
                    "codex",
                    "KIND: draft_skeleton\n",
                    contracts.KIND_DRAFT_SKELETON,
                    "skeleton-draft",
                )

            recovered = drv.Driver(path, runner=runners.MockRunner([]))
            summary = st.summary(recovered.state)
            self.assertEqual(
                summary["work_token_usage"],
                runners.add_token_usage(first_usage, second_usage),
            )
            self.assertFalse(summary["work_token_usage_partial"])

    def test_repaired_call_marker_keeps_missing_final_usage_partial(self):
        first_usage = {
            "input_tokens": 10,
            "cached_input_tokens": 2,
            "output_tokens": 2,
            "reasoning_output_tokens": 0,
            "total_tokens": 12,
        }
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            driver = drv.Driver(path, runner=runners.MockRunner([]))
            self.assertTrue(driver._mark_busy(
                "skeleton-draft",
                contracts.KIND_DRAFT_SKELETON,
                "codex",
            ))
            result = runners.RunnerResult("{}", 0, 2.0)
            result.repair = {
                "duration_s": 1.0,
                "token_usage": first_usage,
                "token_usage_partial": False,
            }
            self.assertTrue(driver._update_busy_accounting(result))

            recovered = drv.Driver(path, runner=runners.MockRunner([]))
            summary = st.summary(recovered.state)
            self.assertEqual(summary["work_token_usage"], first_usage)
            self.assertTrue(summary["work_token_usage_partial"])

    def test_runner_failure_keeps_marker_when_raw_persistence_fails(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            driver = drv.Driver(path, runner=runners.MockRunner([]))
            failure = runners.RunnerError("provider failed")
            with mock.patch.object(
                runners, "call_worker", side_effect=failure
            ), mock.patch.object(
                driver,
                "_save_protocol_raws",
                side_effect=OSError("raw unavailable"),
            ), self.assertRaisesRegex(OSError, "raw unavailable"):
                driver._call(
                    "codex",
                    "KIND: draft_skeleton\n",
                    contracts.KIND_DRAFT_SKELETON,
                    "skeleton-draft",
                )

            marker = os.path.join(ws, ".orchestrator", "current.json")
            self.assertTrue(os.path.exists(marker))
            recovered = drv.Driver(path, runner=runners.MockRunner([]))
            self.assertTrue(
                st.summary(recovered.state)["work_token_usage_partial"]
            )

    def test_provider_is_not_called_without_accounting_marker(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            runner = runners.MockRunner([skeleton_script()[0]])
            driver = drv.Driver(path, runner=runner)
            with mock.patch.object(driver, "_mark_busy", return_value=False):
                with self.assertRaisesRegex(
                    drv.StopStep, "accounting marker unavailable"
                ):
                    driver._call(
                        "codex",
                        "KIND: draft_skeleton\n",
                        contracts.KIND_DRAFT_SKELETON,
                        "skeleton-draft",
                    )
            self.assertEqual(runner.calls, [])

    def test_state_save_failure_keeps_completed_call_marker(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            driver = drv.Driver(
                path, runner=runners.MockRunner([skeleton_script()[0]])
            )
            original_save = st.save
            saves = []

            def fail_after_task_admission(*args, **kwargs):
                saves.append(True)
                if len(saves) > 1:
                    raise OSError("state unavailable")
                return original_save(*args, **kwargs)

            with mock.patch.object(
                st, "save", side_effect=fail_after_task_admission
            ), self.assertRaisesRegex(OSError, "state unavailable"):
                driver.step()

            self.assertTrue(
                os.path.exists(
                    os.path.join(ws, ".orchestrator", "current.json")
                )
            )


class TestOperatorAmendmentsFlow(DriverTestCase):
    """Amendments dropped into .orchestrator/amendments.json mid-run reach
    every subsequent worker prompt and leave an amendment_seen ledger
    event exactly once per id."""

    def test_amendments_reach_prompts_and_ledger(self):
        import json as _json
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            os.makedirs(os.path.join(ws, ".orchestrator"), exist_ok=True)
            with open(os.path.join(ws, ".orchestrator", "amendments.json"),
                      "w", encoding="utf-8") as fh:
                _json.dump({"amendments": [
                    {"id": "A1", "text": "No hot-path changes.",
                     "at": "2026-07-05T13:00:00+0200"},
                ]}, fh)
            mock = runners.MockRunner([
                skeleton_script()[0],
                step("review_round", report("review_round"), family="codex"),
                step("review_round", report("review_round"), family="claude"),
            ])
            driver = drv.Driver(path, runner=mock)
            self.step_until(
                driver, lambda s: s["units"][0]["status"] == st.U_SEALED)
            self.assertEqual(mock.script, [])
            # Every worker prompt carried the amendment.
            self.assertEqual(len(mock.calls), 3)
            for _fam, _kind, prompt in mock.calls:
                self.assertIn("OPERATOR AMENDMENTS", prompt)
                self.assertIn("No hot-path changes.", prompt)
            # Ledger trail: exactly one amendment_seen for A1.
            state = st.load(path)
            seen = [e for e in state["events"]
                    if e["type"] == "amendment_seen"]
            self.assertEqual(
                [e["amendment_id"] for e in seen], ["A1"])

    def test_corrupt_amendments_block_dispatch(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            os.makedirs(os.path.join(ws, ".orchestrator"), exist_ok=True)
            with open(os.path.join(ws, ".orchestrator", "amendments.json"),
                      "w", encoding="utf-8") as fh:
                fh.write("{not json")
            mock = runners.MockRunner([skeleton_script()[0]])
            driver = drv.Driver(path, runner=mock)
            with self.assertRaisesRegex(
                prompt_router.PromptRouterError,
                "current mutable operator amendments are unavailable",
            ):
                driver.step()
            self.assertEqual(mock.calls, [])


class TestUncleanStopRepair(DriverTestCase):
    """A driver killed mid-call leaves its in-flight marker; the next
    startup repairs safely: restore_clean only where the pre-call tree
    was provably HEAD, a KILLED NOTICE where legitimate work is mixed."""

    def _marker(self, ws, kind, label="x-call", family="codex"):
        import json as _json
        os.makedirs(os.path.join(ws, ".orchestrator"), exist_ok=True)
        with open(os.path.join(ws, ".orchestrator", "current.json"), "w",
                  encoding="utf-8") as fh:
            _json.dump({"label": label, "kind": kind, "family": family,
                        "started_at": 0}, fh)

    def _dirty(self, ws):
        with open(os.path.join(ws, "junk-from-dead-worker.md"), "w",
                  encoding="utf-8") as fh:
            fh.write("partial write\n")

    def test_killed_reviewer_in_rounds_restores_clean_tree(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            mock = runners.MockRunner([skeleton_script()[0]])
            driver = drv.Driver(path, runner=mock)
            self.step_until(
                driver, lambda s: s["units"][0]["status"] == st.U_ROUNDS,
                max_steps=6,
            )
            # Simulate: reviewer killed mid-call after editing.
            self._dirty(ws)
            self._marker(ws, "review_round")
            driver2 = drv.Driver(path, runner=runners.MockRunner([]))
            self.assertFalse(os.path.exists(
                os.path.join(ws, "junk-from-dead-worker.md")))
            state = st.load(path)
            self.assertTrue([e for e in state["events"]
                             if e["type"] == "unclean_stop_restored"])
            self.assertFalse(os.path.exists(
                os.path.join(ws, ".orchestrator", "current.json")))

    def test_killed_fixer_fresh_episode_restores(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            mock = runners.MockRunner([
                skeleton_script()[0],
                step("review_round",
                     report("review_round",
                            [finding("F1", "needs non-goals")]),
                     family="codex"),
            ])
            driver = drv.Driver(path, runner=mock)
            self.step_until(
                driver, lambda s: s["units"][0]["status"] == st.U_FIXING,
                max_steps=8,
            )
            self._dirty(ws)
            self._marker(ws, "fix_findings")
            drv.Driver(path, runner=runners.MockRunner([]))
            self.assertFalse(os.path.exists(
                os.path.join(ws, "junk-from-dead-worker.md")))
            state = st.load(path)
            self.assertTrue([e for e in state["events"]
                             if e["type"] == "unclean_stop_restored"])

    def test_killed_fixer_mid_loop_gets_notice_not_restore(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            mock = runners.MockRunner([
                skeleton_script()[0],
                step("review_round",
                     report("review_round",
                            [finding("F1", "needs non-goals")]),
                     family="codex"),
            ])
            driver = drv.Driver(path, runner=mock)
            self.step_until(
                driver, lambda s: s["units"][0]["status"] == st.U_FIXING,
                max_steps=8,
            )
            # Simulate a mid-loop kill: legitimate prior work exists.
            state = st.load(path)
            state["units"][0]["fix_loop_rounds"] = 2
            st.save(path, state)
            self._dirty(ws)
            self._marker(ws, "fix_findings")
            drv.Driver(path, runner=runners.MockRunner([]))
            # Legitimate-looking dirt untouched; notice flag set.
            self.assertTrue(os.path.exists(
                os.path.join(ws, "junk-from-dead-worker.md")))
            state = st.load(path)
            self.assertTrue(state["units"][0].get("killed_fix_notice"))
            self.assertTrue([e for e in state["events"]
                             if e["type"] == "unclean_stop_noticed"])

    def test_clean_marker_from_verification_is_ignored(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            self._marker(ws, "verification", family=None)
            drv.Driver(path, runner=runners.MockRunner([]))
            state = st.load(path)
            self.assertFalse([e for e in state["events"]
                              if e["type"].startswith("unclean_stop")])
            self.assertFalse([e for e in state["events"]
                              if e["type"] == "worker_interrupted"])

    def test_clean_stale_worker_marks_token_total_partial(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            self._marker(ws, "draft_skeleton")
            drv.Driver(path, runner=runners.MockRunner([]))
            state = st.load(path)
            interrupted = [
                e for e in state["events"]
                if e["type"] == "worker_interrupted"
            ]
            self.assertEqual(len(interrupted), 1)
            self.assertTrue(st.summary(state)["work_token_usage_partial"])

    def test_git_disabled_stale_worker_marks_token_total_partial(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config(git={"enabled": False}))
            self._marker(ws, "draft_skeleton")
            drv.Driver(path, runner=runners.MockRunner([]))
            state = st.load(path)
            self.assertTrue([e for e in state["events"]
                             if e["type"] == "worker_interrupted"])
            self.assertTrue(st.summary(state)["work_token_usage_partial"])

    def test_stale_marker_survives_failed_accounting_save(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config(git={"enabled": False}))
            self._marker(ws, "draft_skeleton")
            marker = os.path.join(ws, ".orchestrator", "current.json")

            with mock.patch.object(
                st, "save", side_effect=OSError("state unavailable")
            ), self.assertRaisesRegex(OSError, "state unavailable"):
                drv.Driver(path, runner=runners.MockRunner([]))
            self.assertTrue(os.path.exists(marker))

            recovered = drv.Driver(path, runner=runners.MockRunner([]))
            interrupted = [
                event
                for event in recovered.state["events"]
                if event["type"] == "worker_interrupted"
            ]
            self.assertEqual(len(interrupted), 1)
            self.assertFalse(os.path.exists(marker))

    def test_stale_usage_is_recorded_before_git_startup_failure(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            active = drv.Driver(path, runner=runners.MockRunner([]))
            self.assertTrue(active._mark_busy(
                "skeleton-draft", contracts.KIND_DRAFT_SKELETON, "codex"
            ))
            os.rename(os.path.join(ws, ".git"), os.path.join(ws, ".git-bad"))

            recovered = drv.Driver(path, runner=runners.MockRunner([]))

            interrupted = [
                event
                for event in recovered.state["events"]
                if event["type"] == "worker_interrupted"
            ]
            self.assertEqual(len(interrupted), 1)
            self.assertTrue(
                st.summary(recovered.state)["work_token_usage_partial"]
            )
            self.assertIsNotNone(recovered.state["failure"])


class TestDocsDirCollision(DriverTestCase):
    def test_reused_name_uniquifies_the_slug(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            git_init_workspace(ws)
            os.makedirs(
                os.path.join(ws, "implementation", "milestones", "my-feat"))
            cfg = make_config(
                docs_dir="implementation/milestones/{slug}")
            path = drv.init_run("goal", ws, config=cfg, name="My Feat")
            state = st.load(path)
            self.assertEqual(
                state["docs_dir"], "implementation/milestones/my-feat-2")

    def test_fixed_docs_dir_collision_refused(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            git_init_workspace(ws)
            os.makedirs(os.path.join(ws, "implementation", "m1"))
            cfg = make_config(docs_dir="implementation/m1")
            with self.assertRaises(FileExistsError):
                drv.init_run("goal", ws, config=cfg, name="x")

    def test_escaping_docs_dir_rejected(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            git_init_workspace(ws)
            cfg = make_config(docs_dir="../outside/{slug}")
            with self.assertRaises(ValueError):
                drv.init_run("goal", ws, config=cfg, name="x")


class TestActProfiles(DriverTestCase):
    """Per-act leadership: who drafts/implements/fixes, with which
    model/effort — configured at launch (config acts) and hot-editable
    mid-run via .orchestrator/acts.json."""

    def test_skeletoner_act_routes_family_and_model(self):
        import json as _json
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            cfg = make_config()
            cfg["acts"] = dict(cfg["acts"])
            # The skeleton draft runs the `skeletoner` act, not `drafter`.
            cfg["acts"]["skeletoner"] = {
                "agent": "claude", "model": "sonnet", "effort": "high",
            }
            path = init_state(ws, cfg)
            script = skeleton_script()
            script[0]["expect_family"] = "claude"
            mock = runners.MockRunner([script[0]])
            driver = drv.Driver(path, runner=mock)
            driver.step()
            meta = mock.call_meta[0]
            self.assertEqual(meta["family"], "claude")
            self.assertEqual(meta["model"], "sonnet")
            self.assertEqual(meta["effort"], "high")
            state = st.load(path)
            d = state["units"][0]["draft"]
            self.assertEqual((d["family"], d["model"], d["effort"]),
                             ("claude", "sonnet", "high"))

    def test_family_defaults_fill_when_act_has_no_override(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            cfg = make_config()
            cfg["model_defaults"] = {"claude": {"model": "opus",
                                                "effort": "max"}}
            cfg["acts"] = dict(cfg["acts"])
            cfg["acts"]["skeletoner"] = "claude"
            path = init_state(ws, cfg)
            script = skeleton_script()
            script[0]["expect_family"] = "claude"
            mock = runners.MockRunner([script[0]])
            drv.Driver(path, runner=mock).step()
            meta = mock.call_meta[0]
            self.assertEqual((meta["model"], meta["effort"]),
                             ("opus", "max"))

    def test_each_review_family_has_its_own_model(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            cfg = make_config()
            cfg["acts"] = dict(cfg["acts"])
            cfg["acts"].update({
                # Deliberately wrong agent fields prove family rotation is
                # fixed: these acts tune model/effort only.
                "review_codex": {
                    "agent": "claude", "model": "gpt-5.6-terra",
                    "effort": "high",
                },
                "review_claude": {
                    "agent": "codex", "model": "claude-sonnet-5",
                    "effort": "medium",
                },
            })
            path = init_state(ws, cfg)
            mock = runners.MockRunner([
                skeleton_script()[0],
                step("review_round", report("review_round"), family="codex"),
                step("review_round", report("review_round"), family="claude"),
            ])
            driver = drv.Driver(path, runner=mock)
            self.step_until(driver,
                            lambda s: s["units"][0]["status"] == st.U_SEALED)

            by_call = {
                (family, kind): meta
                for (family, kind, _prompt), meta
                in zip(mock.calls, mock.call_meta)
            }
            self.assertEqual(
                (by_call[("codex", "review_round")]["model"],
                 by_call[("codex", "review_round")]["effort"]),
                ("gpt-5.6-terra", "high"),
            )
            self.assertEqual(
                (by_call[("claude", "review_round")]["model"],
                 by_call[("claude", "review_round")]["effort"]),
                ("claude-sonnet-5", "medium"),
            )

            unit = st.load(path)["units"][0]
            reviews = [r for r in unit["rounds"]
                       if r["kind"] == contracts.KIND_REVIEW_ROUND]
            self.assertEqual(
                [(r["family"], r["model"], r["effort"]) for r in reviews],
                [("codex", "gpt-5.6-terra", "high"),
                 ("claude", "claude-sonnet-5", "medium")],
            )
            self.assertEqual(unit["seals"][0]["halves"], {})

    def test_hot_review_model_rebinds_the_next_delta_review(self):
        import json as _json
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            cfg = make_config()
            cfg["model_defaults"] = {
                "codex": {"model": "gpt-5.5", "effort": "xhigh"},
                "claude": {"model": "claude-opus-5", "effort": "max"},
            }
            path = init_state(ws, cfg)
            mock = runners.MockRunner(skeleton_script()[:4])
            driver = drv.Driver(path, runner=mock)
            self.step_until(
                driver,
                lambda state: st.current_unit(state)["status"]
                == st.U_DELTA_REVIEW,
            )

            # The operator changes the Codex review model while the run is
            # alive. The immediately following delta review must pick it up;
            # no driver restart and no mutation of the frozen config.
            with open(os.path.join(os.path.dirname(path), "acts.json"),
                      "w", encoding="utf-8") as fh:
                _json.dump({
                    "review_codex": {
                        "model": "gpt-5.6-luna", "effort": "low",
                    },
                }, fh)
            driver.step()

            self.assertEqual(mock.calls[-1][1], contracts.KIND_DELTA_REVIEW)
            self.assertEqual(
                (mock.call_meta[-1]["model"], mock.call_meta[-1]["effort"]),
                ("gpt-5.6-luna", "low"),
            )
            delta = st.load(path)["units"][0]["rounds"][-1]
            self.assertEqual(delta["kind"], contracts.KIND_DELTA_REVIEW)
            self.assertEqual(
                (delta["model"], delta["effort"]),
                ("gpt-5.6-luna", "low"),
            )

    def test_hot_overlay_rebinds_fixer_mid_run(self):
        import json as _json
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            script = skeleton_script()
            mock = runners.MockRunner(script[:2])
            driver = drv.Driver(path, runner=mock)
            driver.step()  # draft
            driver.step()  # verify gate
            driver.step()  # codex review (finding queued)
            # Operator hot-edits the fixer act before the fix call.
            os.makedirs(os.path.join(ws, ".orchestrator"), exist_ok=True)
            with open(os.path.join(ws, ".orchestrator", "acts.json"),
                      "w", encoding="utf-8") as fh:
                _json.dump({"fixer": {"agent": "claude",
                                      "model": "haiku",
                                      "effort": "low"}}, fh)
            fam, model, effort = driver._act_profile(
                "fixer", "codex", default_family="codex")
            self.assertEqual((fam, model, effort),
                             ("claude", "haiku", "low"))
            # And a corrupt overlay degrades to config, never crashes.
            with open(os.path.join(ws, ".orchestrator", "acts.json"),
                      "w", encoding="utf-8") as fh:
                fh.write("{broken")
            fam, model, effort = driver._act_profile(
                "fixer", "codex", default_family="codex")
            self.assertEqual(fam, "codex")


class TestFixerProtocolFailures(DriverTestCase):
    def _dirty_round_prefix(self):
        return [
            skeleton_script()[0],  # draft ok
            step("review_round",
                 report("review_round",
                        [finding("F1", "skeleton lacks explicit non-goals")]),
                 family="codex"),
        ]

    def test_fixer_coverage_violation_fails_run(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            invalid = step(
                "fix_findings",
                fix_ok([triaged("X9", "fixed", "some invented finding")]),
                family="codex",
            )
            mock = runners.MockRunner(
                self._dirty_round_prefix() + [invalid, copy.deepcopy(invalid)]
            )
            driver = drv.Driver(path, runner=mock)
            _actions, final = self.drive(driver)
            self.assertEqual(final.type, drv.A_FAILED)
            self.assertEqual(mock.script, [])
            self.assert_failed(
                path, driver,
                ["contract-violating output twice",
                 "triage must cover exactly the queued findings"],
                unit_key="skeleton",
            )
            fix_calls = [call for call in mock.calls if call[1] == "fix_findings"]
            self.assertEqual(len(fix_calls), 2)
            self.assertIn("CONTRACT CORRECTION", fix_calls[-1][2])

    def test_retired_retry_status_is_protocol_error(self):
        retry = {
            "status": "retry",
            "kind": contracts.KIND_FIX_FINDINGS,
            "retry_reason": "consultation_unavailable",
            "notes": "legacy nested consultation did not return",
        }
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            mock = runners.MockRunner(
                self._dirty_round_prefix()
                + [
                    step("fix_findings", retry, family="codex"),
                    step("fix_findings", retry, family="codex"),
                ]
            )
            driver = drv.Driver(path, runner=mock)
            _actions, final = self.drive(driver)
            self.assertEqual(final.type, drv.A_FAILED)

            state = st.load(path)
            unit = state["units"][0]
            self.assertEqual(state["failure"]["type"], "worker_output")
            self.assertIn("status 'retry' not in",
                          state["failure"]["reason"])
            self.assertEqual(unit["status"], st.U_FAILED)
            self.assertEqual(unit["failed_from"], st.U_FIXING)
            self.assertEqual([f["id"] for f in unit["fix_queue"]], ["F1"])
            self.assertFalse([
                r for r in unit["rounds"]
                if r["kind"] == contracts.KIND_FIX_FINDINGS
            ])
            self.assertFalse(unit.get("killed_fix_notice"))
            self.assertEqual(
                len([c for c in mock.calls if c[1] == "fix_findings"]), 2
            )

    def test_rejected_directly_without_consultation(self):
        rejected = fix_ok([triaged(
            "F1", "rejected", "skeleton lacks explicit non-goals"
        )])
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            mock = runners.MockRunner(self._dirty_round_prefix() + [
                step("fix_findings", rejected, family="codex"),
                step("review_round", report("review_round"), family="codex"),
                step("review_round", report("review_round"), family="claude"),
            ])
            driver = drv.Driver(path, runner=mock)
            self.step_until(
                driver,
                lambda state: state["units"][0]["status"] == st.U_SEALED,
            )
            self.assertEqual(mock.script, [])
            state = st.load(path)
            self.assertIsNone(state["failure"])
            rounds = state["units"][0]["rounds"]
            self.assertEqual(
                [round_["kind"] for round_ in rounds],
                ["review_round", "fix_findings", "review_round",
                 "review_round"],
            )
            result = rounds[1]["result"]["findings"][0]
            self.assertEqual(result["disposition"], "rejected")
            self.assertNotIn("consultation", result)
            self.assertEqual(st.registry_ids(state), {"skeleton-codex-r1/F1"})
            fix_prompt = next(c[2] for c in mock.calls
                              if c[1] == "fix_findings")
            self.assertNotIn("Never invoke, spawn, or consult another LLM",
                             fix_prompt)

    def test_rejected_adjudicated_with_unknown_ref_fails_run(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            invalid = step(
                "fix_findings",
                fix_ok([triaged("F1", "rejected_adjudicated",
                                "skeleton lacks explicit non-goals",
                                adjudication_ref="ghost/F9")]),
                family="codex",
            )
            mock = runners.MockRunner(
                self._dirty_round_prefix() + [invalid, copy.deepcopy(invalid)]
            )
            driver = drv.Driver(path, runner=mock)
            _actions, final = self.drive(driver)
            self.assertEqual(final.type, drv.A_FAILED)
            self.assertEqual(mock.script, [])
            self.assert_failed(
                path, driver,
                ["contract-violating output twice", "adjudication_ref",
                 "ghost/F9", "must name an existing adjudicated rejection"],
                unit_key="skeleton",
            )
            fix_calls = [call for call in mock.calls if call[1] == "fix_findings"]
            self.assertEqual(len(fix_calls), 2)
            self.assertIn("CONTRACT CORRECTION", fix_calls[-1][2])
            self.assertNotIn("CONTRACT CORRECTION", fix_calls[0][2])

    def test_invalid_adjudication_ref_can_be_corrected_to_direct_rejection(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            mock = runners.MockRunner(self._dirty_round_prefix() + [
                step("fix_findings", fix_ok([triaged(
                    "F1", "rejected_adjudicated",
                    "skeleton lacks explicit non-goals",
                    adjudication_ref="ghost/F9",
                )]), family="codex"),
                step("fix_findings", fix_ok([triaged(
                    "F1", "rejected",
                    "The current skeleton already states the non-goals.",
                )]), family="codex"),
                step("review_round", report("review_round"), family="codex"),
                step("review_round", report("review_round"), family="claude"),
            ])
            driver = drv.Driver(path, runner=mock)
            self.step_until(
                driver,
                lambda state: state["units"][0]["status"] == st.U_SEALED,
            )
            self.assertEqual(mock.script, [])
            state = st.load(path)
            self.assertIsNone(state["failure"])
            fix_calls = [call for call in mock.calls if call[1] == "fix_findings"]
            self.assertEqual(len(fix_calls), 2)
            self.assertIn("CONTRACT CORRECTION", fix_calls[-1][2])
            self.assertIn("ghost/F9", fix_calls[-1][2])
            self.assertNotIn("The checkpoint failure is new evidence", fix_calls[-1][2])
            rounds = state["units"][0]["rounds"]
            self.assertEqual(
                [round_["kind"] for round_ in rounds],
                ["review_round", "fix_findings", "review_round", "review_round"],
            )
            result = rounds[1]["result"]["findings"][0]
            self.assertEqual(result["disposition"], "rejected")
            self.assertIsNone(result.get("adjudication_ref"))
            self.assertEqual(st.registry_ids(state), {"skeleton-codex-r1/F1"})

    def test_twice_unknown_contest_uses_existing_worker_output_failure(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            invalid = step("review_round",
                           report("review_round", [finding(
                               "F1", "re-raising a settled point",
                               contests={"rejection_id": "nope/F1",
                                         "new_evidence": "made-up evidence"})]),
                           family="codex")
            mock = runners.MockRunner([
                skeleton_script()[0],  # draft ok
                invalid, copy.deepcopy(invalid),
            ])
            driver = drv.Driver(path, runner=mock)
            _actions, final = self.drive(driver)
            self.assertEqual(final.type, drv.A_FAILED)
            self.assertEqual(mock.script, [])
            self.assert_failed(
                path, driver,
                ["contract-violating output twice", "contests.rejection_id", "nope/F1"],
                unit_key="skeleton",
            )
            self.assertEqual(st.load(path)["failure"]["type"], "worker_output")
            review_calls = [call for call in mock.calls if call[1] == "review_round"]
            self.assertEqual(len(review_calls), 2)
            self.assertIn("CONTRACT CORRECTION", review_calls[-1][2])

    def test_legacy_structural_failure_does_not_save_before_call_accounting(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config())
            runner = runners.MockRunner([
                skeleton_script()[0],
                step("review_round", report("review_round", [finding(
                    "F1", "re-raising a settled point",
                    contests={"rejection_id": "nope/F1",
                              "new_evidence": "made-up evidence"},
                )]), family="codex"),
            ])
            driver = drv.Driver(path, runner=runner)
            self.step_until(
                driver,
                lambda state: state["units"][0]["status"] == st.U_ROUNDS,
            )

            prepare = judgment_calls.prepare

            def legacy_prepare(*args, **kwargs):
                prepared = prepare(*args, **kwargs)
                # Old persisted tasks may carry structural-only validation;
                # explicitly bypass current reference binding to reach the
                # retained post-call integrity defense.
                return prepared._replace(validate=lambda output: prompt_contracts.validate(
                    prepared.bound, output,
                ))

            with mock.patch.object(
                judgment_calls, "prepare", side_effect=legacy_prepare,
            ), mock.patch.object(
                driver,
                "_record_worker_unaccepted",
                side_effect=KeyboardInterrupt(),
            ), self.assertRaises(KeyboardInterrupt):
                driver.step()

            self.assertIsNone(st.load(path)["failure"])
            recovered = drv.Driver(path, runner=runners.MockRunner([]))
            interrupted = [
                event for event in recovered.state["events"]
                if event["type"] == "worker_interrupted"
            ]
            self.assertEqual(len(interrupted), 1)
            self.assertEqual(
                interrupted[0]["kind"], contracts.KIND_REVIEW_ROUND
            )


# ---------------------------------------------------------------------------
# missing deliberately created ledger repo: run refused


class TestGitEnabledNonRepoWorkspace(DriverTestCase):
    def test_missing_ledger_repo_fails_run_with_the_git_error(self):
        # Flip of the old auto-init behavior: ensure_repo no longer
        # initializes a repo for a git-enabled run. Driver construction
        # records the terminal failure (before any worker call) with the
        # GitError explanation, and no repo materializes behind the refusal.
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            state = st.new_state(GOAL, ws, make_config())
            st.append_event(state, "initialized", goal=GOAL)
            path = drv.default_state_path(ws)
            st.save(path, state)  # deliberately NO git init
            mock = runners.MockRunner([])
            driver = drv.Driver(path, runner=mock)
            self.assert_failed(
                path, driver,
                ["git unavailable",
                 "is not the root of a git repository",
                 "create the ledger repo deliberately"],
            )
            self.assertEqual(mock.calls, [])  # no worker call was made
            self.assertFalse(os.path.exists(os.path.join(ws, ".git")))


# ---------------------------------------------------------------------------
# (m) resume mid-flow


class TestResume(DriverTestCase):
    def test_new_driver_mid_fix_episode_continues_to_close(self):
        with tempfile.TemporaryDirectory(prefix="orch-mock-") as ws:
            path = init_state(ws, make_config(verification=["true"]))

            # Phase 1: stop mid-flow, INSIDE an open fix episode.
            mock1 = runners.MockRunner([
                skeleton_script()[0],
                step("review_round",
                     report("review_round",
                            [finding("F1", "skeleton lacks non-goals")]),
                     family="codex"),
            ])
            driver1 = drv.Driver(path, runner=mock1)
            self.step_until(driver1,
                            lambda s: s["units"][0]["status"] == st.U_FIXING)
            self.assertEqual(mock1.script, [])

            mid = st.load(path)
            self.assertEqual(mid["units"][0]["fix_queue"][0]["id"], "F1")
            events_before = copy.deepcopy(mid["events"])
            rounds_before = copy.deepcopy(mid["units"][0]["rounds"])

            # Phase 2: a brand-new Driver over the same state file (fresh
            # ensure_repo: the baseline must NOT be re-staged) continues the
            # episode and the rest of the milestone.
            mock2 = runners.MockRunner([
                step("fix_findings",
                     fix_ok([triaged("F1", "fixed",
                                     "skeleton lacks non-goals")],
                            files_changed=["docs/skeleton.md"]),
                     family="codex",
                     side_effect=append_file("docs/skeleton.md",
                                             "\n## Non-goals\n")),
                step("delta_review", report("delta_review"), family="codex"),
                step("review_round", report("review_round"), family="codex"),
                step("review_round", report("review_round"), family="claude"),
            ] + doc_script() + [
                step("implement",
                     ok("implement", files_changed=["calculator.py"]),
                     family="codex",
                     side_effect=write_file("calculator.py",
                                            "def div(a, b):\n"
                                            "    return a / b\n")),
                step("review_round", report("review_round"), family="codex"),
                step("review_round", report("review_round"), family="claude"),
                suite_checkpoint_step("true"),
            ])
            driver2 = drv.Driver(path, runner=mock2)
            _actions, final = self.drive(driver2)
            self.assertEqual(final.type, drv.A_DONE)
            self.assertEqual(mock2.script, [])

            state = st.load(path)
            self.assertEqual(state["milestone"]["status"], st.M_CLOSED)
            self.assertEqual([u["status"] for u in state["units"]],
                             [st.U_SEALED, st.U_SEALED, st.U_SEALED])
            # Pre-resume history intact: events are a strict prefix and the
            # recorded rounds were never rewritten.
            self.assertEqual(state["events"][: len(events_before)],
                             events_before)
            self.assertGreater(len(state["events"]), len(events_before))
            self.assertEqual(
                state["units"][0]["rounds"][: len(rounds_before)],
                rounds_before,
            )
            subject_names = [subject for _sha, subject in git_subjects(ws)]
            required_gates = [
                GATE_MSG_INIT,
                GATE_MSG_SKELETON,
                GATE_MSG_NOTE,
                GATE_MSG_IMPL,
                GATE_MSG_CLOSE,
            ]
            self.assertEqual(
                [name for name in subject_names if name in required_gates],
                required_gates,
            )
            self.assertIn("canonical plan after draft_skeleton", subject_names)


class TestSnapshotUniverseWiring(DriverTestCase):
    """Driver._snapshot must actually carry the git universe it computes.

    The pieces have their own tests in test_gitops.py, but those call
    gitops and runners directly. This pins the wire between them. The
    snapshot no longer polices report-only reviewers, but it still
    decides full-suite stability and the review-evidence fingerprints, so
    a vendored dependency's build churn reading as a candidate change is
    still a live defect — it restarts review cycles and re-runs suites.
    """

    def _vendored_workspace(self, ws):
        def git(cwd, *args):
            subprocess.run(
                ("git",) + args, cwd=cwd, capture_output=True, text=True,
                check=True, timeout=60,
            )

        def write(path, content):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(content)

        git_init_workspace(ws)
        write(os.path.join(ws, "app.py"), "print(1)\n")
        sub = os.path.join(ws, "vendor", "lib")
        os.makedirs(sub)
        git(sub, "init", "-q")
        write(os.path.join(sub, ".gitignore"), "_build/\n")
        write(os.path.join(sub, "src.ex"), "defmodule X do end\n")
        git(sub, "add", "-A")
        git(
            sub, "-c", "user.name=T", "-c", "user.email=t@example.test",
            "commit", "-q", "-m", "vendored",
        )
        write(os.path.join(sub, "_build", "test", "a.beam"), "artifact v1\n")
        return sub, write

    def test_vendored_build_churn_does_not_read_as_a_candidate_change(self):
        with tempfile.TemporaryDirectory(prefix="orch-universe-") as ws:
            sub, write = self._vendored_workspace(ws)
            path = init_state(ws, make_config())
            driver = drv.Driver(path, runner=runners.MockRunner([]))

            before = driver._snapshot()
            self.assertEqual(before[0], "git")
            # The reviewer ran the project's tests: artifacts churn inside
            # the vendored dependency's own ignored region.
            write(os.path.join(sub, "_build", "test", "a.beam"), "v2\n")
            write(
                os.path.join(sub, "_build", "test", ".mix_test_failures"),
                "failures\n",
            )
            self.assertEqual(
                driver._snapshot_diff(before, driver._snapshot()), []
            )

            # A real edit inside the vendored dependency is still caught,
            # and so is a cloak that would have hidden one.
            write(os.path.join(sub, "src.ex"), "defmodule X do :edited end\n")
            self.assertTrue(
                driver._snapshot_diff(before, driver._snapshot())
            )
            write(os.path.join(sub, "src.ex"), "defmodule X do end\n")
            write(os.path.join(sub, "cloak", ".gitignore"), "*\n")
            write(os.path.join(sub, "cloak", "payload.ex"), "malicious\n")
            self.assertTrue(
                driver._snapshot_diff(before, driver._snapshot())
            )


if __name__ == "__main__":
    unittest.main()
