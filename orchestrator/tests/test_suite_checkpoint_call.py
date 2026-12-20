import copy
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from orchestrator import canonical_plan, driver, gitops, judgment_calls, runners
from orchestrator import staffing
from orchestrator import state as st
from orchestrator.tests import test_driver_mock as base


def _slice(slice_id):
    return {
        "id": slice_id,
        "title": "Slice %d" % slice_id,
        "intent": "Deliver slice %d." % slice_id,
        "producer_task_executor": {
            "draft_slice_note": "agent_call",
            "implement": "agent_call",
        },
    }


def _document(ids):
    return (
        "# Skeleton\n\n## Canonical slice plan\n```json\n%s\n```\n"
        % json.dumps(
            {"slices": [_slice(value) for value in ids]},
            separators=(",", ":"),
        )
    )


class SuiteCheckpointCallTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="suite-checkpoint-")
        self.addCleanup(self.temp.cleanup)
        self.workspace = self.temp.name
        self.skeleton = "docs/skeleton.md"
        self.command = "python3 -m unittest discover -s tests"
        self._git("init", "-q")
        self._git("config", "user.email", "tests@example.invalid")
        self._git("config", "user.name", "Tests")
        self._write(".gitignore", "\n".join(gitops.ignore_lines()) + "\n")
        self._write(self.skeleton, _document((1,)))
        self._write("app.txt", "baseline\n")
        self._write("deps.lock", "version=1\n")
        self.head = self._commit("checkpoint baseline")
        self._git("config", "--local", gitops.BASELINE_MARK, "true")

        config = driver.load_config(None)
        driver.merge_config(config, {
            "verification": [self.command],
            "git": {"enabled": True},
            "error_classifier": False,
            "infra_retry_backoff_s": [],
        })
        self.model_home = tempfile.TemporaryDirectory(
            prefix="suite-checkpoint-models-"
        )
        self.addCleanup(self.model_home.cleanup)
        staffing.ensure_documents(self.model_home.name, config=config)
        self.checkpoint_question_ids = judgment_calls.prepare(
            self.model_home.name,
            job="suite_checkpoint@workspace",
            material="code",
            values={
                "kind": "suite_checkpoint",
                "workspace": self.workspace,
                "checkpoint_reason": "milestone_final",
            },
            amendments=[],
            configured_suite_commands=[self.command],
        ).bound.question_ids

        state = st.new_state("goal", self.workspace, config)
        state["milestone"]["slices"] = copy.deepcopy(
            canonical_plan.validate_canonical_plan(
                _document((1,))
            )["projection"]
        )
        state["milestone"][canonical_plan.ANCHOR_KEY] = {
            "path": self.skeleton,
            "revision": self.head,
        }
        skeleton = st._new_unit(st.UNIT_SKELETON, None)
        skeleton["status"] = st.U_SEALED
        skeleton["artifact"] = self.skeleton
        skeleton["gate_commit"] = self.head[:12]
        slice_note = st._new_unit(st.UNIT_SLICE_DOC, 1)
        slice_note["status"] = st.U_SEALED
        slice_note["gate_commit"] = self.head[:12]
        implementation = st._new_unit(st.UNIT_SLICE_IMPL, 1)
        implementation["status"] = st.U_PRE_SEAL_VERIFY
        state["units"] = [skeleton, slice_note, implementation]
        st.append_event(
            state,
            "gate_commit",
            unit=st.UNIT_SKELETON,
            sha=self.head,
        )
        self.state_path = driver.default_state_path(self.workspace)
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        with open(
            os.path.join(os.path.dirname(self.state_path), "amendments.json"),
            "w",
            encoding="utf-8",
        ) as handle:
            handle.write('{"amendments":[]}')
        st.save(self.state_path, state)

    def _git(self, *args):
        return subprocess.run(
            ("git",) + args,
            cwd=self.workspace,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def _write(self, relative, content):
        path = os.path.join(self.workspace, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)

    def _commit(self, message):
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)
        return self._git("rev-parse", "HEAD")

    def _response(self, status="passed", commands=None):
        commands = [self.command] if commands is None else commands
        response = {
            "status": status,
            "kind": "suite_checkpoint",
            "commands": commands,
            "results": [
                {
                    "command": command,
                    "exit_code": 0,
                    "evidence": "complete suite passed",
                }
                for command in commands
            ],
            "authority": {
                "source": "operator_config",
                "evidence": [],
            },
        }
        return self._with_questions(response)

    def _questions(self):
        return [
            {"id": question_id, "answer": "Checked."}
            for question_id in self.checkpoint_question_ids
        ]

    def _with_questions(self, response):
        questions = self._questions()
        if questions:
            response["questions"] = questions
        return response

    def test_default_config_discovers_repository_suite(self):
        self.assertNotIn("verification", driver.load_config())

    def test_refused_checkpoint_runs_the_same_suite_with_another_model(self):
        def refuse(_workspace):
            raise runners.ProviderResponseError(
                "This content was flagged for possible cybersecurity risk."
            )

        subject = self._subject(self._response())
        subject.runner.script.insert(0, {
            "expect_kind": "suite_checkpoint", "side_effect": refuse,
        })
        note, seal = self._verify(subject)
        self.assertIn("passed", note)
        seal.assert_called_once()
        first, retry = subject.runner.call_meta
        self.assertEqual((first["family"], first["effort"]), ("claude", "max"))
        self.assertEqual((retry["family"], retry["effort"]), ("codex", "xhigh"))
        self.assertEqual(subject.state["events"][-1]["family"], retry["family"])
        self.assertEqual(subject.runner.calls[0][2], subject.runner.calls[1][2])

    def _subject(self, response, side_effect=None):
        return driver.Driver(
            self.state_path,
            model_profiles_home=self.model_home.name,
            runner=runners.MockRunner([{
                "expect_kind": "suite_checkpoint",
                "side_effect": side_effect,
                "response": response,
            }]),
        )

    def _verify(self, subject, call_preparation=None):
        with mock.patch.object(
            subject, "_review_evidence_fingerprint", return_value="reviewed"
        ), mock.patch.object(
            subject, "_seal_reviews", return_value=["review-1"]
        ), mock.patch.object(
            subject, "_complete_seal_from_reviews", return_value="sealed"
        ) as seal:
            note = subject._do_verify(call_preparation=call_preparation)
        return note, seal

    def test_unchanged_configured_checkpoint_can_seal(self):
        subject = self._subject(self._response())

        note, seal = self._verify(subject)

        self.assertIn("passed", note)
        seal.assert_called_once()
        self.assertEqual(len(subject.runner.calls), 1)
        self.assertIn(json.dumps([self.command]), subject.runner.calls[0][2])
        event = subject.state["events"][-1]
        self.assertEqual(event["type"], "verification")
        self.assertTrue(event["ok"])
        self.assertTrue(event["stable"])
        self.assertEqual(event["commands"], [self.command])

    def test_checkpoint_uses_the_live_milestone_material(self):
        subject = self._subject(self._response())
        staffing.edit_session(
            self.model_home.name,
            st.staffing_session(subject.state),
            {"material": "lawyer"},
        )
        seen = []
        real_prepare = judgment_calls.prepare

        def capture(*args, **kwargs):
            seen.append(kwargs["material"])
            return real_prepare(*args, **kwargs)

        with mock.patch.object(
            judgment_calls, "prepare", side_effect=capture
        ):
            note, _seal = self._verify(subject)

        self.assertIn("passed", note)
        self.assertEqual(seen, ["lawyer"])

    def test_ordinary_mutation_is_preserved_and_pass_can_seal(self):
        def mutate(_workspace):
            self._write("app.txt", "changed by checkpoint\n")

        subject = self._subject(self._response(), side_effect=mutate)
        before = subject._verification_candidate_fingerprint()

        note, seal = self._verify(subject)

        self.assertIn("passed", note)
        seal.assert_called_once()
        with open(os.path.join(self.workspace, "app.txt"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "changed by checkpoint\n")
        event = subject.state["events"][-1]
        self.assertTrue(event["ok"])
        self.assertTrue(event["stable"])
        self.assertEqual(event["status"], "passed")
        self.assertEqual(event["candidate_before"], before)
        self.assertEqual(
            event["candidate_after"],
            subject._verification_candidate_fingerprint(),
        )
        self.assertNotEqual(event["candidate_before"], event["candidate_after"])
        self.assertFalse(any(
            candidate.get("type") == "suite_checkpoint_rerun_required"
            for candidate in subject.state["events"]
        ))

    def test_reusable_lifecycle_preserves_checkpoint_changes(self):
        def mutate(_workspace):
            self._write("app.txt", "changed by reusable checkpoint\n")

        subject = self._subject(self._response(), side_effect=mutate)
        preparation = driver.ReviewedWorkCallPreparation(subject)
        note, seal = self._verify(subject, preparation)

        self.assertIn("passed", note)
        seal.assert_called_once()
        self.assertIsNone(subject.state["failure"])
        with open(
            os.path.join(self.workspace, "app.txt"), encoding="utf-8"
        ) as handle:
            self.assertEqual(handle.read(), "changed by reusable checkpoint\n")
        event = subject.state["events"][-1]
        self.assertEqual(event["type"], "verification")
        self.assertTrue(event["ok"])
        self.assertTrue(event["stable"])
        self.assertEqual(
            event["candidate_after"],
            subject._verification_candidate_fingerprint(),
        )

    def test_real_suite_command_preserves_lock_source_and_new_snapshot(self):
        command_args = [sys.executable, "-c", (
            "import os; from pathlib import Path; "
            "assert os.environ['CI'] == '1'; "
            "assert Path('app.txt').read_text() == 'baseline\\n'; "
            "assert Path('deps.lock').read_text() == 'version=1\\n'; "
            "Path('app.txt').write_text('formatted source\\n'); "
            "Path('deps.lock').write_text('version=2\\n'); "
            "Path('snapshots').mkdir(); "
            "Path('snapshots/result.txt').write_text('accepted snapshot\\n'); "
            "print('complete suite passed')"
        )]
        self.command = shlex.join(command_args)
        state = st.load(self.state_path)
        state["config"]["verification"] = [self.command]
        os.unlink(self.state_path)
        st.save_new(self.state_path, state)
        executions = []

        def execute_suite(workspace):
            execution = subprocess.run(
                command_args,
                cwd=workspace,
                env={**os.environ, "CI": "1"},
                check=True,
                capture_output=True,
                text=True,
            )
            executions.append(execution)

        subject = self._subject(self._response(), side_effect=execute_suite)
        before = subject._verification_candidate_fingerprint()

        note, seal = self._verify(subject)

        self.assertIn("passed", note)
        seal.assert_called_once()
        self.assertEqual(len(executions), 1)
        self.assertEqual(executions[0].stdout, "complete suite passed\n")
        for path, content in (
            ("app.txt", "formatted source\n"),
            ("deps.lock", "version=2\n"),
            ("snapshots/result.txt", "accepted snapshot\n"),
        ):
            with open(os.path.join(self.workspace, path), encoding="utf-8") as handle:
                self.assertEqual(handle.read(), content)
        event = subject.state["events"][-1]
        self.assertTrue(event["ok"])
        self.assertEqual(event["commands"], [self.command])
        self.assertEqual(event["candidate_before"], before)
        self.assertEqual(
            event["candidate_after"],
            subject._verification_candidate_fingerprint(),
        )
        self.assertNotEqual(event["candidate_before"], event["candidate_after"])

    def test_reusable_lifecycle_unchanged_checkpoint_can_seal(self):
        subject = self._subject(self._response())
        preparation = driver.ReviewedWorkCallPreparation(subject)

        note, seal = self._verify(subject, preparation)

        self.assertIn("passed", note)
        seal.assert_called_once()
        self.assertIsNone(subject.state["failure"])
        event = subject.state["events"][-1]
        self.assertTrue(event["ok"])
        self.assertTrue(event["stable"])

    def test_interrupted_checkpoint_preserves_changes_on_driver_restart(self):
        subject = self._subject(self._response())
        self._write("app.txt", "formatted before interruption\n")
        self._write("snapshots/result.txt", "snapshot before interruption\n")
        self.assertTrue(subject._write_busy({
            "label": "interrupted-suite-checkpoint",
            "kind": "suite_checkpoint",
            "family": "codex",
            "started_at": 0,
        }))

        recovered = driver.Driver(
            self.state_path,
            model_profiles_home=self.model_home.name,
            runner=runners.MockRunner([]),
        )

        for path, content in (
            ("app.txt", "formatted before interruption\n"),
            ("snapshots/result.txt", "snapshot before interruption\n"),
        ):
            with open(os.path.join(self.workspace, path), encoding="utf-8") as handle:
                self.assertEqual(handle.read(), content)
        self.assertIsNone(recovered._read_busy())
        self.assertEqual(recovered.runner.calls, [])
        self.assertTrue(any(
            event.get("type") == "worker_interrupted"
            and event.get("kind") == "suite_checkpoint"
            for event in recovered.state["events"]
        ))
        self.assertFalse(any(
            event.get("type") == "unclean_stop_restored"
            for event in recovered.state["events"]
        ))

    def test_contract_correction_preserves_changes_from_rejected_attempt(self):
        malformed = self._response(commands=["wrong configured command"])

        def mutate(_workspace):
            self._write("app.txt", "changed during rejected attempt\n")

        def continue_from_changed_files(_workspace):
            with open(os.path.join(self.workspace, "app.txt"), encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "changed during rejected attempt\n")
            self._write("deps.lock", "version=2\n")

        subject = driver.Driver(
            self.state_path,
            model_profiles_home=self.model_home.name,
            runner=runners.MockRunner([
                {
                    "expect_kind": "suite_checkpoint",
                    "side_effect": mutate,
                    "response": malformed,
                },
                {
                    "expect_kind": "suite_checkpoint",
                    "side_effect": continue_from_changed_files,
                    "response": self._response(),
                },
            ]),
        )

        note, seal = self._verify(subject)

        self.assertIn("passed", note)
        seal.assert_called_once()
        self.assertEqual(len(subject.runner.calls), 2)
        self.assertIn("CONTRACT CORRECTION", subject.runner.calls[1][2])
        with open(os.path.join(self.workspace, "app.txt"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "changed during rejected attempt\n")
        with open(os.path.join(self.workspace, "deps.lock"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "version=2\n")
        event = subject.state["events"][-1]
        self.assertTrue(event["ok"])
        self.assertTrue(event["stable"])
        self.assertEqual(
            event["candidate_after"],
            subject._verification_candidate_fingerprint(),
        )

    def test_plan_and_other_changes_are_preserved_but_status_is_discarded(self):
        def change_plan(_workspace):
            self._write(self.skeleton, _document((1, 2)))
            self._write("app.txt", "unrelated checkpoint mutation\n")

        subject = self._subject(self._response(), side_effect=change_plan)

        note, seal = self._verify(subject)

        self.assertIn("invalidated", note)
        seal.assert_not_called()
        with open(os.path.join(self.workspace, self.skeleton), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), _document((1, 2)))
        with open(os.path.join(self.workspace, "app.txt"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "unrelated checkpoint mutation\n")
        event = subject.state["events"][-1]
        self.assertTrue(event["plan_changed"])
        self.assertTrue(any(
            candidate.get("type") == "suite_checkpoint_rerun_required"
            and candidate.get("plan_changed") is True
            for candidate in subject.state["events"]
        ))
        self.assertIsNone(
            subject._in_slice_verification_cadence(st.current_unit(subject.state))
        )
        self.assertEqual(
            subject._in_slice_verification_cadence(st._new_unit(st.UNIT_SLICE_IMPL, 2)),
            "milestone_final",
        )
        self.assertNotEqual(self._git("rev-parse", "HEAD"), self.head)
        self.assertEqual(
            subject.state["milestone"][canonical_plan.ANCHOR_KEY]["revision"],
            self._git("rev-parse", "HEAD"),
        )

    def test_historical_rerun_obligation_waits_for_the_current_plan_end(self):
        subject = self._subject(self._response())
        source = st.current_unit(subject.state)
        st.append_event(
            subject.state,
            "suite_checkpoint_rerun_required",
            unit=st.unit_key(source),
            cadence="four_slice_checkpoint",
        )
        subject.state["milestone"]["slices"] = canonical_plan.validate_canonical_plan(
            _document((1, 2, 3))
        )["projection"]

        self.assertIsNone(subject._in_slice_verification_cadence(source))
        self.assertIsNone(
            subject._in_slice_verification_cadence(st._new_unit(st.UNIT_SLICE_IMPL, 2))
        )
        self.assertEqual(
            subject._in_slice_verification_cadence(st._new_unit(st.UNIT_SLICE_IMPL, 3)),
            "milestone_final",
        )

    def test_in_flight_legacy_checkpoint_fixer_only_runs_focused_checks(self):
        checkpoint = base.suite_checkpoint_step(self.command, "failed")
        subject = self._subject(checkpoint["response"])
        subject.state["milestone"]["slices"] = canonical_plan.validate_canonical_plan(
            _document((1, 2))
        )["projection"]
        # Queue the same failure an earlier driver left on an intermediate slice.
        with mock.patch.object(
            subject, "_in_slice_verification_cadence",
            return_value="four_slice_checkpoint",
        ):
            self._verify(subject)
        unit = st.current_unit(subject.state)
        finding = unit["fix_queue"][0]
        original = copy.deepcopy(finding)
        subject.runner.script.append(base.step(
            "fix_findings",
            base.fix_ok([
                base.triaged(finding["id"], "fixed", finding["summary"], severity="P1")
            ], files_changed=["app.txt"]),
            side_effect=base.write_file("app.txt", "repaired\n"),
        ))
        subject._do_fix(unit)

        self.assertEqual(unit["status"], st.U_DELTA_REVIEW)
        self.assertEqual(finding, original)
        self.assertEqual(
            [kind for _, kind, _ in subject.runner.calls],
            ["suite_checkpoint", "fix_findings"],
        )
        prompt = subject.runner.calls[-1][2]
        self.assertIn("The complete suite reported one failure.", prompt)
        self.assertIn("focused checks", prompt)
        self.assertNotIn("This fix episode owns the failed", prompt)
        self.assertNotIn("then certifies the complete suite", prompt)
        self.assertNotIn("is triaged and the complete suite passes", prompt)
        self.assertFalse(any(
            event.get("fixer_certified") for event in subject.state["events"]
        ))

    def test_reconciliation_stop_records_rerun_before_reply_adoption(self):
        def replace_started_plan(_workspace):
            self._write(self.skeleton, _document((2,)))

        subject = self._subject(
            self._response(), side_effect=replace_started_plan
        )

        with mock.patch.object(
            subject, "_review_evidence_fingerprint", return_value="reviewed"
        ), mock.patch.object(
            subject, "_seal_reviews", return_value=["review-1"]
        ):
            with self.assertRaises(driver.PlanReconciliationOpened):
                subject._do_verify()

        persisted = st.load(self.state_path)
        self.assertIn(
            canonical_plan.RECONCILIATION_KEY, persisted["milestone"]
        )
        self.assertTrue(any(
            event.get("type") == "suite_checkpoint_rerun_required"
            and event.get("cadence") == "milestone_final"
            and event.get("plan_changed") is True
            for event in persisted["events"]
        ))
        self.assertFalse(any(
            event.get("type") == "verification"
            for event in persisted["events"]
        ))

    def test_discovery_ignores_historical_command_and_accepts_no_suite(self):
        state = st.load(self.state_path)
        state["config"]["verification"] = []
        state["suite_command"] = "historical narrowed command"
        os.unlink(self.state_path)
        st.save_new(self.state_path, state)
        response = {
            "status": "no_suite",
            "kind": "suite_checkpoint",
            "commands": [],
            "results": [],
            "authority": {
                "source": "repository",
                "evidence": [{
                    "path": ".gitignore",
                    "basis": "No complete suite is declared.",
                }],
            },
        }
        self._with_questions(response)
        subject = self._subject(response)

        note, seal = self._verify(subject)

        self.assertIn("no_suite", note)
        seal.assert_called_once()
        event = subject.state["events"][-1]
        self.assertEqual(event["commands"], [])
        self.assertTrue(event["ok"])

    def test_failed_checkpoint_preserves_changes_and_queues_fixer(self):
        failure = {
            "command": self.command,
            "exit_code": 1,
            "diagnostics": "test_example failed with an assertion",
            "affected_tests": ["test_example"],
        }
        response = {
            "status": "failed",
            "kind": "suite_checkpoint",
            "commands": [self.command],
            "results": [{
                "command": self.command,
                "exit_code": 1,
                "evidence": "one failing test",
            }],
            "authority": {"source": "operator_config", "evidence": []},
            "failure_account": failure,
        }
        self._with_questions(response)

        def mutate(_workspace):
            self._write("app.txt", "changed before suite failure\n")

        subject = self._subject(response, side_effect=mutate)
        before = subject._verification_candidate_fingerprint()

        note, seal = self._verify(subject)

        self.assertIn("failed", note)
        seal.assert_not_called()
        event = next(
            event for event in reversed(subject.state["events"])
            if event.get("type") == "verification"
        )
        self.assertEqual(event["status"], "failed")
        self.assertEqual(event["failure_account"], failure)
        self.assertTrue(event["stable"])
        self.assertFalse(event["ok"])
        with open(os.path.join(self.workspace, "app.txt"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "changed before suite failure\n")
        self.assertEqual(event["candidate_before"], before)
        self.assertEqual(
            event["candidate_after"],
            subject._verification_candidate_fingerprint(),
        )
        self.assertNotEqual(event["candidate_before"], event["candidate_after"])
        unit = st.current_unit(subject.state)
        self.assertEqual(unit["status"], st.U_FIXING)
        self.assertEqual(unit["fix_source"]["type"], "suite_checkpoint")
        self.assertEqual(unit["fix_source"]["return_to"], st.U_PRE_SEAL_VERIFY)
        self.assertEqual(len(unit["fix_queue"]), 1)
        finding = unit["fix_queue"][0]
        self.assertEqual(finding["severity"], "P1")
        self.assertIn("event %s" % event["seq"], finding["validity"]["evidence"])
        self.assertEqual(finding["failure_account"], failure)
        subject.state["milestone"]["slices"].append(
            canonical_plan.validate_canonical_plan(
                _document((1, 2))
            )["projection"][1]
        )
        self.assertIsNone(subject._in_slice_verification_cadence(unit))
        self.assertEqual(
            subject._in_slice_verification_cadence(st._new_unit(st.UNIT_SLICE_IMPL, 2)),
            "milestone_final",
        )


if __name__ == "__main__":
    unittest.main()
