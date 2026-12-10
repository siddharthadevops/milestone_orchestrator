"""Final-only milestone verification and recovery of older checkpoints."""

import copy
import io
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from orchestrator import brainstorming_milestone, canonical_plan, contracts, gitops
from orchestrator import driver as drv, state as st, tasks
from orchestrator.tests import test_driver_mock as base
from orchestrator.tests.test_suite_checkpoint_call import _document
from orchestrator.tests.test_worker_tasks import _created, _rethink


class MilestoneVerificationCadenceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="milestone-verify-")
        self.workspace = self.temp.name
        self._git("init", "-q")
        self._git("config", "user.email", "tests@example.invalid")
        self._git("config", "user.name", "Tests")
        with open(os.path.join(self.workspace, "app.txt"), "w") as handle:
            handle.write("current\n")
        self._git("add", "app.txt")
        self._git("commit", "-qm", "baseline")
        self.config = base.make_config(verification=[base.VERIFY_CMD])
        self.path = os.path.join(self.workspace, ".git", "orchestrator-state.json")

    def tearDown(self):
        self.temp.cleanup()

    def _git(self, *args):
        return subprocess.run(
            ("git",) + args,
            cwd=self.workspace,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def _order(self, executor, configuration):
        return {
            "task_executor": executor,
            "configuration": configuration,
            "staffing_session": None,
            "request": {
                "work_area": {
                    "workspace_path": self.workspace,
                    "primary": self.workspace,
                    "additional": [],
                },
                "request": "Deliver the slice.",
                "context": {},
                "reference_documents": [],
            },
        }

    @staticmethod
    def _success(native=None):
        return tasks.validate_result({
            "status": "success",
            "duration_s": 0,
            "token_usage": None,
            "token_usage_partial": True,
            "cost": None,
            "cost_partial": True,
            "native_result": native or {},
        })

    def _complete_deep(
        self, state, slice_id, unit, existing=False, persist_admission=None
    ):
        parent = tasks.admit_task(
            state,
            self._order(
                "deep_task",
                tasks.resolve_deep_task_configuration({}, self.config),
            ),
            {},
            self.workspace,
        )
        child = tasks.admit_related_task(
            state,
            parent["id"],
            "implementation",
            unit.get("part") or "a",
            self._order(
                "reviewed_task",
                tasks.resolve_reviewed_task_configuration(
                    {"task_kind": "implement"}, self.config
                ),
            ),
            {},
            self.workspace,
        )
        if persist_admission is not None:
            persist_admission()
        child_result = self._success()
        tasks.record_task_result(state, child["id"], child_result)
        tasks.record_task_result(
            state,
            parent["id"],
            tasks.deep_task_result("success", [child_result]),
        )
        unit.update({
            "status": st.U_SEALED,
            "gate_commit": self._git("rev-parse", "--short", "HEAD"),
            "closed_record": {"slice_id": slice_id},
            "reviewed_task_id": child["id"],
        })
        if not existing:
            state["units"].append(unit)
        st.append_event(
            state, "slice_closed", unit=st.unit_key(unit), slice_id=slice_id
        )
        return parent

    def _fixture(self, total=5, completed=5, split=None, activated=True):
        state = st.new_state("goal", self.workspace, self.config)
        state["milestone"][st.SKELETON_COMPOSITION_KEY] = 1
        state["milestone"][st.DEEP_SLICE_COMPOSITION_KEY] = 1
        if activated:
            state["milestone"][st.MILESTONE_VERIFICATION_CADENCE_KEY] = 1
        state["milestone"]["canonical_plan_anchor"] = {
            "path": "skeleton.md",
            "revision": self._git("rev-parse", "HEAD"),
        }
        state["milestone"]["slices"] = [
            {"id": value, "title": "Slice %d" % value, "intent": "work"}
            for value in range(1, total + 1)
        ]
        state["units"][0].update({
            "status": st.U_SEALED,
            "artifact": "skeleton.md",
            "gate_commit": self._git("rev-parse", "--short", "HEAD"),
        })
        for slice_id in range(1, completed + 1):
            note = st._new_unit(st.UNIT_SLICE_DOC, slice_id)
            note.update({"status": st.U_SEALED, "artifact": "slice.md"})
            state["units"].append(note)
            implementation = st._new_unit(st.UNIT_SLICE_IMPL, slice_id)
            if slice_id == split:
                implementation["status"] = st.U_SEALED
                implementation["implementation_cut"] = {
                    "part": "a", "next_part": "b",
                    "cut_scope": "part a", "remaining_scope": "part b",
                }
                state["units"].append(implementation)
                implementation = st._new_unit(
                    st.UNIT_SLICE_IMPL, slice_id, part="b"
                )
            self._complete_deep(state, slice_id, implementation)
        drv._write_initial_amendments(self.path)
        st.save_new(self.path, state)
        return drv.Driver(self.path, runner=base.runners.MockRunner([]))

    def _verification_records(self, subject):
        return subject._milestone_verification_records()

    def _live_checkpoint(self):
        document = _document(range(1, 6))
        for path, content in (
            ("skeleton.md", document),
            ("slice.md", "# Slice\n"),
            (".gitignore", "\n".join(gitops.ignore_lines()) + "\n"),
        ):
            base.write_file(path, content)(self.workspace)
        self._git("add", "-A")
        self._git("commit", "-qm", "verification authority")
        subject = self._fixture()
        subject.state["milestone"]["slices"] = canonical_plan.validate_canonical_plan(
            document
        )["projection"]
        subject._prepare_milestone_verification()
        unit = subject._milestone_verification_unit(
            self._verification_records(subject)[-1]
        )
        subject._prepare_complete_verification(unit)
        return subject, unit

    @staticmethod
    def _checkpoint_reply(status):
        output = {
            "kind": "suite_checkpoint", "status": status,
            "commands": [base.VERIFY_CMD],
            "authority": {"source": "operator_config", "evidence": []},
            "results": [{
                "command": base.VERIFY_CMD,
                "exit_code": 0 if status == "passed" else 1,
                "evidence": "The full suite finished with status %s." % status,
            }],
        }
        if status == "not_verified":
            output["deferred_failures"] = [{
                "command": base.VERIFY_CMD, "owner_slice_id": 6,
                "authorization": "skeleton.md: intermediate verification exception",
                "evidence": "The unchanged consumer is owned by slice 6.",
            }]
        elif status == "failed":
            output["failure_account"] = {
                "command": base.VERIFY_CMD, "exit_code": 1,
                "diagnostics": "A current-slice defect remains in app.txt.",
                "affected_tests": ["current_slice_regression"],
            }
        return output

    def _run_checkpoint(self, subject, unit, output, side_effect=None):
        subject.runner = base.runners.MockRunner([
            base.step("suite_checkpoint", output, side_effect=side_effect),
        ])
        return subject.reviewed_work.execute(subject.reviewed_work.next_action(unit))

    @staticmethod
    def _defer_helper_failure(unit):
        unit["debt"].append({
            "id": "claude-C1", "severity": "P2",
            "summary": "Three stale metadata helpers mask 54 Chat tests; "
                       "no pending slice owns these failures.",
            "raised_by": "claude", "cleared_by": "codex",
            "drift_risk": "high", "drift_damage": "medium",
            "reason": "The prior review deferred the helper changes.",
        })

    def test_final_gate_recovers_unconsumed_pass_without_running_again(self):
        subject, unit = self._live_checkpoint()
        reply = self._checkpoint_reply("passed")
        _note, sealed, _context, result = self._run_checkpoint(
            subject, unit, reply,
            side_effect=base.write_file("snapshot.txt", "normal suite output\n"),
        )
        self.assertIs(sealed, unit)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["native_result"]["production_result"], reply)
        self.assertIsNotNone(subject._current_complete_verification_event(unit))
        self.assertEqual(unit["fix_queue"], [])
        self.assertEqual(self._git("show", "HEAD:snapshot.txt"), "normal suite output")
        self.assertEqual(self._git("status", "--porcelain"), "")
        # Simulate a crash after the Git gate, before consuming the task result.
        subject._save()
        subject = drv.Driver(self.path, runner=base.runners.MockRunner([]))
        self.assertTrue(subject._prepare_milestone_verification())
        self.assertFalse(subject._prepare_milestone_verification())
        self.assertEqual(len(self._verification_records(subject)), 1)
        self.assertTrue(subject._milestone_final_verification_current())
        self.assertIsNone(subject.state["failure"])
        self.assertEqual(subject.runner.calls, [])

    def test_final_gate_rejects_bytes_changed_after_pass(self):
        subject, unit = self._live_checkpoint()
        subject.runner = base.runners.MockRunner([
            base.step("suite_checkpoint", self._checkpoint_reply("passed")),
        ])
        subject._do_verify(unit)
        self.assertEqual(unit["status"], st.U_SEALED)
        base.write_file("app.txt", "changed after checkpoint\n")(self.workspace)
        subject._gate_commit(unit)
        self.assertEqual(unit["status"], st.U_PRE_SEAL_VERIFY)
        self.assertIsNone(subject.reviewed_work.result(unit))
        self.assertFalse(unit.get("gate_commit"))

    def test_final_at_multiple_of_five_cannot_defer_failed_suite(self):
        subject, unit = self._live_checkpoint()
        context = subject._milestone_verification_context(
            self._verification_records(subject)[-1]
        )
        self.assertFalse(context["periodic"])
        self.assertTrue(context["final"])
        prepared = subject._routed_suite_checkpoint_prepare_call(
            unit, tasks.REVIEWED_COMPLETE_VERIFICATION, [base.VERIFY_CMD]
        )(None)
        with self.assertRaises(contracts.ContractError):
            prepared.validate(self._checkpoint_reply("not_verified"))
        self._run_checkpoint(subject, unit, self._checkpoint_reply("failed"))
        self.assertEqual(unit["status"], st.U_FIXING)
        self.assertFalse(subject._milestone_final_verification_current())

    def test_final_repair_reuses_certification_after_delta_and_family_reviews(self):
        subject, unit = self._live_checkpoint()
        self._defer_helper_failure(unit)
        failed = self._checkpoint_reply("failed")
        failed["failure_account"]["diagnostics"] = (
            "54 metadata helper failures have no authorized pending-slice exception."
        )
        self._run_checkpoint(subject, unit, failed)
        queued = unit["fix_queue"][0]
        subject.runner.script.extend([
            base.step("fix_findings", base.fix_ok([
                base.triaged(queued["id"], "fixed", queued["summary"], severity="P1")
            ], files_changed=["app.txt"]),
                side_effect=base.write_file("app.txt", "current defect repaired\n")),
            base.step("delta_review", base.report("delta_review")),
            base.step("review_round", base.report("review_round")),
            base.step("review_round", base.report("review_round")),
        ])
        result = None
        for _ in range(12):
            _note, _sealed, _context, result = subject.reviewed_work.execute(
                subject.reviewed_work.next_action(unit)
            )
            if result is not None:
                break
        self.assertIsNotNone(result)
        self.assertTrue(result["native_result"]["production_result"]["fixer_certified"])
        events = [e for e in subject.state["events"] if e["type"] == "verification"]
        self.assertEqual([e["status"] for e in events], ["failed", "passed", "passed"])
        self.assertTrue(events[1]["fixer_certified"])
        self.assertEqual(events[2]["reused_from_seq"], events[1]["seq"])
        self.assertEqual(sum(kind == "suite_checkpoint" for _, kind, _ in
                             subject.runner.calls), 1)
        fixer_prompt = next(prompt for _, kind, prompt in subject.runner.calls
                            if kind == "fix_findings")
        self.assertNotIn("\nDEFERRED DEBT", fixer_prompt)
        self.assertNotIn("\nADJUDICATED REJECTIONS", fixer_prompt)
        self.assertNotIn("claude-C1", fixer_prompt)
        self.assertIn("54 metadata helper failures", fixer_prompt)
        self.assertIn("need_rethink", fixer_prompt)
        review_prompts = [prompt for _, kind, prompt in subject.runner.calls
                          if kind in ("delta_review", "review_round")]
        self.assertTrue(all("claude-C1" in prompt for prompt in review_prompts))
        self.assertEqual(unit["debt"][0]["id"], "claude-C1")
        self.assertEqual(len(unit["seals"][-1]["reviews"]), 2)
        subject._consume_milestone_verification_result(unit, result)
        self.assertFalse(subject._prepare_milestone_verification())
        self.assertTrue(subject._milestone_final_verification_current())

    def test_suite_fixer_invalid_adjudication_uses_existing_contract_correction(self):
        subject, unit = self._live_checkpoint()
        self._defer_helper_failure(unit)
        self._run_checkpoint(subject, unit, self._checkpoint_reply("failed"))
        queued = unit["fix_queue"][0]
        subject.runner.script.extend([
            base.step("fix_findings", base.fix_ok([
                base.triaged(queued["id"], "rejected_adjudicated", queued["summary"],
                             severity="P1", adjudication_ref="claude-C1")
            ])),
            base.step("fix_findings", base.fix_ok([
                base.triaged(queued["id"], "fixed", queued["summary"], severity="P1")
            ], files_changed=["app.txt"]),
                side_effect=base.write_file("app.txt", "helper repaired\n")),
        ])
        subject._do_fix(unit)
        self.assertIsNone(subject.state["failure"])
        self.assertEqual(unit["status"], st.U_DELTA_REVIEW)
        self.assertEqual([kind for _, kind, _ in subject.runner.calls],
                         ["suite_checkpoint", "fix_findings", "fix_findings"])
        self.assertEqual(unit["fix_loop_rounds"], 1)
        self.assertEqual(unit["rounds"][-1]["result"]["findings"][0]["disposition"],
                         "fixed")
        self.assertEqual(st.registry_ids(subject.state), set())

    def test_suite_fixer_rethink_preserves_queue_bytes_and_repair_context(self):
        subject, unit = self._live_checkpoint()
        self._defer_helper_failure(unit)
        self._run_checkpoint(subject, unit, self._checkpoint_reply("failed"))
        base.write_file("app.txt", "pending partial repair\n")(self.workspace)
        base.write_file("pending-helper.txt", "untracked candidate bytes\n")(self.workspace)
        subject._ensure_goal_ledger()
        before = copy.deepcopy({key: unit[key] for key in
                                ("fix_queue", "fix_source", "debt", "rounds")})
        before_tree = gitops.snapshot_worktree_tree(self.workspace)
        subject.runner.script.append(base.step("fix_findings", _rethink("fix_findings")))
        created = _created("suite-design-conflict", self.path, self.workspace)
        with mock.patch.object(brainstorming_milestone, "create_session",
                               return_value=created) as create:
            subject._do_fix(unit)
        create.assert_called_once()
        self.assertEqual(unit["status"], st.U_FIXING)
        self.assertEqual({key: unit[key] for key in before}, before)
        self.assertIn("suite_repair", unit["fix_source"])
        self.assertEqual(unit["brainstorming_wait"]["session_id"], created["id"])
        self.assertEqual(gitops.snapshot_worktree_tree(self.workspace), before_tree)
        self.assertIsNone(subject.state["failure"])
        self.assertEqual([e["status"] for e in subject.state["events"]
                          if e["type"] == "verification"], ["failed"])

    def test_suite_origin_excludes_context_after_delta_but_preserves_other_roles(self):
        subject, unit = self._live_checkpoint()
        self._defer_helper_failure(unit)
        self._run_checkpoint(subject, unit, self._checkpoint_reply("failed"))
        st.record_round(subject.state, unit, "codex", "fix_findings", base.fix_ok([
            base.triaged("prior-F1", "rejected", "An unrelated settled finding")
        ]), meta={"source_round_id": "prior-review"})
        self.assertEqual(st.registry_ids(subject.state), {"prior-review/prior-F1"})
        unit["fix_source"]["type"] = "delta"
        # Old states recover origin from the immutable root transition.
        unit["fix_source"].pop("origin_type")
        values = subject._judgment_values(unit, "fix_findings", {})
        self.assertNotIn("adjudicated_rejections", values)
        self.assertNotIn("deferred_debt", values)
        prepared = subject._routed_judgment_prepare_call(
            unit, "fix_findings", "suite-fix", queued_findings=unit["fix_queue"]
        )(None)
        self.assertNotIn("\nDEFERRED DEBT", prepared.prompt)
        self.assertNotIn("\nADJUDICATED REJECTIONS", prepared.prompt)
        for kind, context in (("review_round", {}),
                              ("delta_review", {"delta_base_revision": "HEAD"})):
            values = subject._judgment_values(unit, kind, context)
            self.assertIn("claude-C1", values["deferred_debt"])
            self.assertIn("prior-review/prior-F1", values["adjudicated_rejections"])
        unit["fix_source"]["origin_type"] = "round"
        values = subject._judgment_values(unit, "fix_findings", {})
        self.assertIn("claude-C1", values["deferred_debt"])
        self.assertIn("prior-review/prior-F1", values["adjudicated_rejections"])

    def _mark_verification_success(self, subject):
        record = self._verification_records(subject)[-1]
        unit = subject._milestone_verification_unit(record)
        event = st.append_event(
            subject.state,
            "verification",
            unit=st.unit_key(unit),
            cadence=tasks.REVIEWED_COMPLETE_VERIFICATION,
            status="passed",
            ok=True,
            stable=True,
            commands=[base.VERIFY_CMD],
            candidate_after=subject._verification_candidate_fingerprint(),
        )
        unit["seals"].append({
            "attempt": 1,
            "reviews": [],
            "verification_event_seq": event["seq"],
        })
        unit["status"] = st.U_SEALED
        st.append_event(subject.state, "seal_satisfied", unit=st.unit_key(unit))
        unit["gate_commit"] = self._git("rev-parse", "HEAD")
        st.append_event(
            subject.state, "gate_commit",
            unit=st.unit_key(unit), sha=unit["gate_commit"],
        )
        result = subject.reviewed_work.result(unit)
        self.assertIsNotNone(result)
        self.assertTrue(subject._consume_milestone_verification_result(
            unit, result
        ))
        subject._save()
        return record

    def test_only_final_slice_admits_one_verification_sibling(self):
        for total in (5, 6, 10, 19):
            with self.subTest(total=total):
                self.path = os.path.join(self.workspace, ".git", str(total), "state.json")
                subject = self._fixture(total=total, completed=0)
                state = subject.state
                for slice_id in range(1, total + 1):
                    self.assertFalse(subject._prepare_milestone_verification())
                    self.assertEqual(self._verification_records(subject), [])
                    note = st.current_unit(state)
                    self.assertEqual(
                        st.unit_identity(note), (st.UNIT_SLICE_DOC, slice_id, None)
                    )
                    note.update({"status": st.U_SEALED, "artifact": "slice.md"})
                    unit = st.ensure_due_unit(state)
                    self._complete_deep(
                        state, slice_id, unit, existing=True,
                        persist_admission=subject._save,
                    )
                    subject._advance_milestone_after_gate(unit)

                records = self._verification_records(subject)
                self.assertEqual(len(records), 1)
                self.assertNotIn("parent", records[0])
                self.assertEqual(
                    records[0]["order"]["configuration"]["task_kind"],
                    tasks.REVIEWED_COMPLETE_VERIFICATION,
                )
                context = subject._milestone_verification_context(records[0])
                self.assertEqual(context["completed_slice_ids"], list(range(1, total + 1)))
                self.assertTrue(context["final"])
                self.assertFalse(context["periodic"])
                self.assertEqual(
                    st.current_unit(state)["kind"], st.UNIT_MILESTONE_VERIFICATION
                )
                self.assertFalse(subject._prepare_milestone_verification())
                self.assertEqual(len(self._verification_records(subject)), 1)

    def _historical_periodic_checkpoint(self):
        """Persist the former five-of-nineteen sibling without using today's scheduler."""
        subject = self._fixture(total=19, completed=5)
        state = subject.state
        parents = [
            task["id"] for task in state["tasks"]
            if task["order"]["task_executor"] == "deep_task"
        ]
        unit = st._new_unit(st.UNIT_MILESTONE_VERIFICATION, None, part="1")
        kind = tasks.REVIEWED_COMPLETE_VERIFICATION
        configuration = tasks.resolve_reviewed_task_configuration(
            {"task_kind": kind}, self.config
        )
        order = self._order("reviewed_task", configuration)
        order["request"]["context"] = {
            "unit": st.unit_key(unit),
            "milestone_verification": {
                "completed_deep_task_ids": parents,
                "completed_slice_ids": list(range(1, 6)),
                "periodic": True,
                "final": False,
            },
        }
        record = tasks.admit_task(state, order, {}, self.workspace)
        unit.update({
            "reviewed_task_id": record["id"],
            "reviewed_task_kind": kind,
            "reviewed_policy": {
                k: v for k, v in configuration.items() if k != "task_kind"
            },
            "status": st.U_ROUNDS,
        })
        state["units"].append(unit)
        st.append_event(
            state, "milestone_verification_admitted", unit=st.unit_key(unit),
            task_id=record["id"], completed_slice_ids=[1, 2, 3, 4, 5],
            periodic=True, final=False,
        )
        subject._save()
        return subject, unit

    def test_in_progress_periodic_review_is_superseded_before_slice_six(self):
        subject, unit = self._historical_periodic_checkpoint()
        st.append_event(
            subject.state, "verification", unit=st.unit_key(unit),
            status="failed", ok=False, stable=True, commands=[base.VERIFY_CMD],
        )
        st.record_round(
            subject.state, unit, "codex", "review_round", base.report("review_round")
        )
        subject._save()
        old = copy.deepcopy(subject.state)
        self.assertEqual(st.unit_key(st.current_unit(old)), "milestone_verification-1")

        subject = drv.Driver(self.path, runner=base.runners.MockRunner([]))
        self.assertTrue(subject._prepare_milestone_verification())
        self.assertFalse(subject._prepare_milestone_verification())
        self.assertEqual(st.unit_key(st.current_unit(subject.state)), "slice_doc-06")
        self.assertEqual(subject.runner.calls, [])
        subject = drv.Driver(self.path, runner=base.runners.MockRunner([]))
        self.assertFalse(subject._prepare_milestone_verification())
        self.assertIsNone(subject.state["failure"])
        self.assertEqual(subject.state["events"][:len(old["events"])], old["events"])
        record, = self._verification_records(subject)
        self.assertEqual(record["order"], old["tasks"][-1]["order"])
        self.assertEqual(record["result"]["status"], "failure")
        self.assertIn("superseded", record["result"]["reason"])
        self.assertIsNone(record["result"]["native_result"])
        retired = subject._milestone_verification_unit(record)
        self.assertEqual(retired["status"], st.U_FAILED)
        self.assertEqual(retired["failed_from"], st.U_ROUNDS)
        self.assertEqual(retired["rounds"], unit["rounds"])
        self.assertFalse(subject._milestone_final_verification_current())
        self.assertEqual([event["status"] for event in subject.state["events"]
                          if event["type"] == "verification"], ["failed"])
        self.assertEqual(st.unit_key(st.current_unit(subject.state)), "slice_doc-06")
        self.assertEqual(subject.runner.calls, [])

    def test_interrupted_intermediate_repair_finishes_its_delta_before_retirement(self):
        document = _document(range(1, 20))
        base.write_file("skeleton.md", document)(self.workspace)
        base.write_file(".gitignore", "\n".join(gitops.ignore_lines()) + "\n")(self.workspace)
        self._git("add", "-A")
        self._git("commit", "-qm", "verification authority")
        subject, unit = self._historical_periodic_checkpoint()
        subject.state["milestone"]["slices"] = canonical_plan.validate_canonical_plan(
            document
        )["projection"]
        self._git("commit", "--allow-empty", "-qm", "wip: milestone_verification-1")
        finding = base.finding("regression", "Repair the reported regression", severity="P1")
        st.enter_fix_episode(
            subject.state, unit, [finding], "suite_checkpoint", "codex",
            "suite-checkpoint:1", st.U_PRE_SEAL_VERIFY,
        )
        unit["fix_source"]["suite_repair"] = {
            "commands": [base.VERIFY_CMD], "cadence": "complete_verification",
        }
        unit["killed_fix_notice"] = True
        subject._save()
        subject.runner.script.extend([
            base.step("fix_findings", base.fix_ok([
                base.triaged("regression", "fixed", finding["summary"], severity="P1")
            ], files_changed=["app.txt"]),
                side_effect=base.write_file("app.txt", "repaired\n")),
            base.step("delta_review", base.report("delta_review")),
        ])

        self.assertEqual(subject.step()[0].type, drv.A_FIX)
        self.assertEqual(subject.step()[0].type, drv.A_DELTA_REVIEW)
        self.assertTrue(subject._prepare_milestone_verification())
        self.assertEqual(self._git("show", "HEAD:app.txt"), "repaired")
        self.assertEqual(st.unit_key(st.current_unit(subject.state)), "slice_doc-06")
        self.assertFalse(any(e.get("fixer_certified") for e in subject.state["events"]))
        self.assertNotIn("\nFULL-SUITE REPAIR\n", subject.runner.calls[0][2])

    def test_resuming_slice_six_does_not_restore_a_retired_periodic_review(self):
        subject, _unit = self._historical_periodic_checkpoint()
        self.assertTrue(subject._prepare_milestone_verification())
        retired, = self._verification_records(subject)
        self.assertEqual(retired["result"]["status"], "failure")
        self.assertIn("superseded", retired["result"]["reason"])

        note = st.current_unit(subject.state)
        self.assertEqual(st.unit_key(note), "slice_doc-06")
        note.update({"status": st.U_SEALED, "artifact": "slice.md"})
        implementation = st.ensure_due_unit(subject.state)
        implementation["status"] = st.U_ROUNDS
        st.fail_run(
            subject.state, "review interrupted", unit=implementation, type_="timeout"
        )
        subject._save()

        self.assertEqual(self._resume_with_commands([]), 0)

        subject = drv.Driver(self.path, runner=base.runners.MockRunner([]))
        resumed = next(event for event in reversed(subject.state["events"])
                       if event["type"] == "resumed")
        self.assertEqual(resumed["restored"], {"slice_impl-06": st.U_ROUNDS})
        self.assertFalse(subject._prepare_milestone_verification())
        self.assertEqual(self._verification_records(subject), [retired])
        self.assertEqual(subject._milestone_verification_unit(retired)["status"], st.U_FAILED)
        self.assertEqual(st.unit_key(st.current_unit(subject.state)), "slice_impl-06")
        self.assertEqual(subject.runner.calls, [])

    def test_resume_after_old_periodic_failure_continues_without_replacement(self):
        subject, unit = self._historical_periodic_checkpoint()
        st.fail_run(
            subject.state, "periodic suite blocked", unit=unit, type_="suite_checkpoint"
        )
        self.assertTrue(subject._prepare_milestone_verification())
        failed, = self._verification_records(subject)
        self.assertEqual(failed["result"]["status"], "failure")

        before = self._saved_state_bytes()
        self.assertEqual(self._resume_with_commands(["python3 tests/replacement.py"]), 2)
        self.assertEqual(self._saved_state_bytes(), before)
        self.assertEqual(self._resume_with_commands([]), 0)

        subject = drv.Driver(self.path, runner=base.runners.MockRunner([]))
        self.assertIsNone(subject.state["failure"])
        self.assertEqual(subject.state["milestone"]["status"], st.M_OPEN)
        self.assertEqual(subject.config["verification"], [base.VERIFY_CMD])
        self.assertFalse(subject._prepare_milestone_verification())
        self.assertEqual(self._verification_records(subject), [failed])
        self.assertEqual(subject._milestone_verification_unit(failed)["status"], st.U_FAILED)
        self.assertEqual(st.unit_key(st.current_unit(subject.state)), "slice_doc-06")
        self.assertEqual(subject.runner.calls, [])

    def test_shortened_plan_cannot_promote_a_previous_periodic_pass_to_final(self):
        subject, _unit = self._historical_periodic_checkpoint()
        self._mark_verification_success(subject)
        old, = self._verification_records(subject)
        self.assertEqual(old["result"]["status"], "success")
        subject.state["milestone"]["slices"] = subject.state["milestone"]["slices"][:5]
        self.assertFalse(subject._milestone_final_verification_current())
        self.assertTrue(subject._prepare_milestone_verification())
        retained, fresh = self._verification_records(subject)
        self.assertEqual(retained, old)
        self.assertTrue(subject._milestone_verification_context(fresh)["final"])
        self.assertIsNone(fresh["result"])
        self.assertFalse(subject._milestone_final_verification_current())
        self._mark_verification_success(subject)
        self.assertTrue(subject._milestone_final_verification_current())

    def test_parts_count_once_and_explicit_resume_admits_fresh_verification(self):
        subject = self._fixture(split=4)
        subject._prepare_milestone_verification()
        record = self._verification_records(subject)[0]
        context = subject._milestone_verification_context(record)
        self.assertEqual(context["completed_slice_ids"], [1, 2, 3, 4, 5])
        self.assertFalse(subject._prepare_milestone_verification())
        self.assertEqual(len(self._verification_records(subject)), 1)
        unit = subject._milestone_verification_unit(record)
        unit["status"] = st.U_PRE_SEAL_VERIFY
        st.fail_run(
            subject.state, "suite blocked", unit=unit,
            type_="suite_checkpoint",
        )
        subject._prepare_milestone_verification()
        failed_result = copy.deepcopy(
            tasks.task_record(subject.state, record["id"])["result"]
        )
        self.assertEqual(failed_result["status"], "failure")
        st.resume_run(subject.state)
        subject._save()
        subject = drv.Driver(self.path, runner=base.runners.MockRunner([]))

        self.assertTrue(subject._prepare_milestone_verification())

        records = self._verification_records(subject)
        self.assertIsNone(subject.state["failure"])
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["result"], failed_result)
        self.assertEqual(
            subject._milestone_verification_unit(records[0])["status"],
            st.U_FAILED,
        )
        self.assertNotEqual(records[1]["id"], records[0]["id"])
        self.assertIsNone(records[1]["result"])
        self.assertEqual(
            subject._milestone_verification_context(records[1]), context
        )
        self.assertEqual(
            st.unit_key(subject._milestone_verification_unit(records[1])),
            "milestone_verification-2",
        )

    def _failed_checkpoint_for_command_override(self, terminal=True):
        old_command = "python3 tests/run_tests.py all --report .test-reports/all.json"
        self.config["verification"] = [old_command]
        subject, unit = self._live_checkpoint()
        reply = self._checkpoint_reply("failed")
        reply["commands"] = [old_command]
        reply["results"][0]["command"] = old_command
        reply["failure_account"]["command"] = old_command
        self._run_checkpoint(subject, unit, reply)
        self.assertEqual(unit["fix_source"]["suite_repair"]["commands"], [old_command])
        st.fail_run(subject.state, "operator changed the required suite", unit=unit,
                    type_="worker_blocked")
        if terminal:
            subject._prepare_milestone_verification()
        else:
            subject._save()
        return subject, unit, old_command

    def _resume_with_commands(self, commands):
        arguments = ["resume", "--state", self.path]
        for command in commands:
            arguments.extend(("--verification-command", command))
        with mock.patch("sys.stdout", new=io.StringIO()), \
                mock.patch("sys.stderr", new=io.StringIO()):
            return drv.main(arguments)

    def _saved_state_bytes(self):
        with open(self.path, "rb") as handle:
            return handle.read()

    def test_resume_with_commands_preserves_failure_and_certifies_fresh_plan(self):
        subject, old_unit, old_command = self._failed_checkpoint_for_command_override()
        old_record = copy.deepcopy(self._verification_records(subject)[0])
        old_source = copy.deepcopy(old_unit["fix_source"])
        old_queue = copy.deepcopy(old_unit["fix_queue"])
        old_events = copy.deepcopy(subject.state["events"])
        commands = ["python3 tests/run_tests.py checkpoint", "python3.9 tests/run_tests.py fast"]

        self.assertEqual(self._resume_with_commands(commands), 0)

        saved = st.load(self.path)
        self.assertEqual(saved["config"]["verification"], commands)
        self.assertEqual(saved["events"][:len(old_events)], old_events)
        changes = [event for event in saved["events"] if event["type"] == "verification_commands_changed"]
        self.assertEqual(len(changes), 1)
        self.assertEqual((changes[0]["unit"], changes[0]["previous_commands"], changes[0]["commands"]),
                         (st.unit_key(old_unit), [old_command], commands))
        subject = drv.Driver(self.path, runner=base.runners.MockRunner([]))
        self.assertTrue(subject._prepare_milestone_verification())
        records = self._verification_records(subject)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0], old_record)
        retained = subject._milestone_verification_unit(records[0])
        self.assertEqual(retained["status"], st.U_FAILED)
        self.assertEqual(retained["fix_source"], old_source)
        self.assertEqual(retained["fix_queue"], old_queue)
        fresh = subject._milestone_verification_unit(records[1])
        self.assertEqual(st.unit_key(fresh), "milestone_verification-2")
        self.assertFalse(subject._prepare_milestone_verification())
        subject._prepare_complete_verification(fresh)
        reply = self._checkpoint_reply("passed")
        reply["commands"] = commands
        reply["results"] = [{"command": command, "exit_code": 0,
                             "evidence": "The operator-selected check passed."} for command in commands]

        self._run_checkpoint(subject, fresh, reply)

        self.assertEqual(len(subject.runner.calls), 1)
        prompt = subject.runner.calls[0][2]
        for command in commands:
            self.assertIn(command, prompt)
        self.assertNotIn(old_command, prompt)
        event = next(event for event in reversed(subject.state["events"])
                     if event["type"] == "verification")
        self.assertEqual((event["unit"], event["status"], event["commands"]),
                         (st.unit_key(fresh), "passed", commands))
        self.assertEqual(event["results"], reply["results"])
        self.assertEqual(subject.state["events"][:len(old_events)], old_events)
        self.assertEqual(self._verification_records(subject)[0], old_record)

    def test_resume_command_override_refuses_nonterminal_verification(self):
        self._failed_checkpoint_for_command_override(terminal=False)
        before = self._saved_state_bytes()
        self.assertEqual(self._resume_with_commands(["python3 tests/run_tests.py checkpoint"]), 2)
        self.assertEqual(self._saved_state_bytes(), before)

    def test_resume_command_override_refuses_ordinary_failure(self):
        subject = self._fixture(total=6)
        unit = st._new_unit(st.UNIT_SLICE_IMPL, 6)
        unit["status"] = st.U_FIXING
        subject.state["units"].append(unit)
        st.fail_run(subject.state, "ordinary implementation blocked", unit=unit, type_="worker_blocked")
        subject._save()
        before = self._saved_state_bytes()
        self.assertEqual(self._resume_with_commands(["python3 tests/run_tests.py checkpoint"]), 2)
        self.assertEqual(self._saved_state_bytes(), before)

    def test_resume_command_override_refuses_blank_and_concurrent_mutation(self):
        self._failed_checkpoint_for_command_override()
        before = self._saved_state_bytes()
        self.assertEqual(self._resume_with_commands([" "]), 2)
        self.assertEqual(self._saved_state_bytes(), before)
        if st.fcntl is not None:
            with st.exclusive_mutation(self.path):
                self.assertEqual(self._resume_with_commands(["python3 tests/run_tests.py checkpoint"]), 2)
            self.assertEqual(self._saved_state_bytes(), before)

    def test_each_terminal_failure_requires_resume_and_restart_never_duplicates(self):
        subject = self._fixture()
        self.assertTrue(subject._prepare_milestone_verification())
        failed_results = []

        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                records = self._verification_records(subject)
                self.assertEqual(len(records), attempt)
                unit = subject._milestone_verification_unit(records[-1])
                unit["status"] = st.U_PRE_SEAL_VERIFY
                st.fail_run(
                    subject.state, "suite blocked attempt %d" % attempt,
                    unit=unit, type_="suite_checkpoint",
                )
                self.assertTrue(subject._prepare_milestone_verification())
                failed_results.append(copy.deepcopy(
                    self._verification_records(subject)[-1]["result"]
                ))

                self.assertFalse(subject._prepare_milestone_verification())
                subject = drv.Driver(
                    self.path, runner=base.runners.MockRunner([])
                )
                self.assertFalse(subject._prepare_milestone_verification())
                self.assertIsNotNone(subject.state["failure"])
                self.assertEqual(
                    len(self._verification_records(subject)), attempt
                )

                restored = st.resume_run(subject.state)
                self.assertEqual(restored, {st.unit_key(unit): st.U_PRE_SEAL_VERIFY})
                subject._save()
                subject = drv.Driver(
                    self.path, runner=base.runners.MockRunner([])
                )
                self.assertTrue(subject._prepare_milestone_verification())
                self.assertIsNone(subject.state["failure"])
                records = self._verification_records(subject)
                self.assertEqual(len(records), attempt + 1)
                self.assertEqual(
                    sum(record["result"] is None for record in records), 1
                )
                for old_record, result in zip(records, failed_results):
                    self.assertEqual(old_record["result"], result)
                    self.assertEqual(
                        subject._milestone_verification_unit(old_record)["status"],
                        st.U_FAILED,
                    )
                self.assertEqual(
                    st.unit_key(subject._milestone_verification_unit(records[-1])),
                    "milestone_verification-%d" % (attempt + 1),
                )

                subject = drv.Driver(
                    self.path, runner=base.runners.MockRunner([])
                )
                self.assertFalse(subject._prepare_milestone_verification())
                self.assertEqual(
                    len(self._verification_records(subject)), attempt + 1
                )
                self.assertEqual(subject.runner.calls, [])

    def test_final_reuses_only_current_active_five_slice_verification(self):
        subject = self._fixture(total=5)
        subject._prepare_milestone_verification()
        self._mark_verification_success(subject)
        self.assertTrue(subject._milestone_final_verification_current())
        self.assertFalse(subject._prepare_milestone_verification())
        with open(os.path.join(self.workspace, "app.txt"), "w") as handle:
            handle.write("changed after proof\n")
        self.assertFalse(subject._milestone_final_verification_current())
        self.assertTrue(subject._prepare_milestone_verification())
        self.assertEqual(len(self._verification_records(subject)), 2)

    def test_crash_and_reconciliation_never_duplicate_or_reuse_superseded_verification(self):
        subject = self._fixture(total=5)
        subject._prepare_milestone_verification()
        first = self._verification_records(subject)[0]
        subject = drv.Driver(self.path, runner=base.runners.MockRunner([]))
        self.assertFalse(subject._prepare_milestone_verification())
        self.assertEqual(len(self._verification_records(subject)), 1)

        unit = next(
            item for item in subject.state["units"]
            if item.get("kind") == st.UNIT_SLICE_IMPL
            and item.get("slice_id") == 5
        )
        st.requeue_implementation_after_reconciliation(
            subject.state, unit, "accepted-revision"
        )
        unit.pop("reviewed_task_id", None)
        subject._save()
        self._complete_deep(
            subject.state, 5, unit, existing=True,
            persist_admission=subject._save,
        )
        subject._save()
        subject._prepare_milestone_verification()
        self.assertEqual(tasks.task_record(subject.state, first["id"])[
            "result"]["status"], "failure")
        self.assertEqual(len(self._verification_records(subject)), 2)
        self.assertEqual(sum(
            record["result"] is None
            for record in self._verification_records(subject)
        ), 1)

    def test_activation_replaces_only_new_runs_in_slice_cadence(self):
        activated = self._fixture(total=1, completed=0)
        unit = st._new_unit(st.UNIT_SLICE_IMPL, 1)
        activated.state["units"].extend((
            st._new_unit(st.UNIT_SLICE_DOC, 1), unit,
        ))
        self.assertIsNone(activated._in_slice_verification_cadence(unit))
        activated.state["milestone"].pop(
            st.MILESTONE_VERIFICATION_CADENCE_KEY
        )
        self.assertEqual(
            activated._in_slice_verification_cadence(unit), "milestone_final"
        )


if __name__ == "__main__":
    unittest.main()
