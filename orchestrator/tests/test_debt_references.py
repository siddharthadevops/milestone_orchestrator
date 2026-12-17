"""A worker's local finding ID is only unique within one report."""

import copy
import os
import tempfile
import unittest

from orchestrator import contracts, driver, ledgers, runners, service, state as st
from orchestrator.tests.test_driver_mock import (
    DriverTestCase, finding, init_state, make_config, ok, report, step, write_file,
)
from orchestrator.tests import test_p3_debt
from orchestrator.tests.test_p3_debt import draft_step, implementation_rating, reclassify


def contest(state, ref):
    return st.reopen_contested_debt(state, [{
        "id": "escalation",
        "contests": {"rejection_id": ref, "new_evidence": "Regression failed"},
    }])


class DebtReferenceTest(unittest.TestCase):
    def setUp(self):
        self.state = st.new_state("goal", "workspace", {})
        self.state["milestone"]["slices"] = [{"id": 1, "title": "first"}]
        self.state["units"][0]["status"] = st.U_SEALED
        self.doc = st.ensure_next_unit(self.state)
        self.doc["status"] = st.U_SEALED
        self.impl = st.ensure_next_unit(self.state)
        self.impl["status"] = st.U_ROUNDS

    def test_retired_reference_cannot_name_another_units_new_debt(self):
        entry = {"id": "codex-F1", "severity": "P3"}
        st.record_debt(self.state, self.doc, [entry], "round", "slice_doc-01-codex-r1")
        self.assertEqual(contest(self.state, "codex-F1"), ["codex-F1"])
        st.record_debt(self.state, self.impl, [entry], "delta", "slice_impl-01-codex-r1")
        new = self.impl["debt"][0]["id"]
        self.assertNotEqual(new, "codex-F1")
        self.assertEqual(self.state["events"][-1]["ids"], [new])
        self.assertEqual(contest(self.state, "codex-F1"), [])
        self.assertEqual(st.debt_ids(self.state), {new})
        self.assertEqual(contest(self.state, new), [new])
        with self.assertRaisesRegex(ValueError, "no active implementation debt"):
            st.requeue_implementation_debt(self.state)

    def test_rejection_namespace_and_maximum_length_are_respected(self):
        self.doc["rounds"].append({
            "kind": "fix_findings", "source_round_id": "slice_doc-01-codex-r1",
            "result": {"findings": [
                {"id": "F1", "disposition": "rejected"},
                {"id": "F" * contracts.FINDING_ID_MAX, "disposition": "rejected"},
            ]},
        })
        for ref in st.registry_ids(self.state):
            contracts.validate_report_finding(finding("Q1", "regression", contests={
                "rejection_id": ref, "new_evidence": "Regression failed",
            }), "review")
        for ref in (*st.registry_ids(self.state), "claude-" + "x" * contracts.FINDING_ID_MAX):
            st.record_debt(self.state, self.impl, [{"id": ref}], "round", "r1")
            self.assertEqual(contest(self.state, ref), [])
        refs = st.debt_ids(self.state)
        self.assertEqual(len(refs), 3)
        self.assertTrue(refs.isdisjoint(st.registry_ids(self.state)))
        for ref in refs:
            self.assertLessEqual(len(ref), contracts.FINDING_ID_MAX)
            self.assertEqual(contest(self.state, ref), [ref])

    def test_legacy_contest_preceding_a_reused_id_retires_only_the_original(self):
        self.impl["debt"].append({"id": "codex-F1", "summary": "old"})
        self.assertEqual(contest(self.state, "codex-F1"), ["codex-F1"])
        self.impl["debt"].append({"id": "codex-F1", "summary": "new"})
        remaining, = st.active_debt(self.state, self.impl)
        self.assertEqual(remaining["summary"], "new")
        self.assertNotEqual(remaining["id"], "codex-F1")
        self.assertEqual(contest(self.state, remaining["id"]), [remaining["id"]])
        self.assertFalse(st.debt_ids(self.state))

    def test_unaccepted_unfavorable_rating_is_not_a_later_fixer_decision(self):
        key = st.unit_key(self.impl)
        provisional = key + "-codex-r1"
        for attempt in ("abandoned", "accepted"):
            st.append_event(self.state, "reclassify_recorded", unit=key,
                            source_round=provisional, finding_id="codex-F1",
                            defer_ok=False, reason=attempt)
            if attempt == "abandoned":
                st.append_event(self.state, "worker_unaccepted", unit=key,
                                kind="review_round")
        st.append_event(self.state, "round_recorded", unit=key, round=provisional,
                        kind="review_round")
        _, history = st.debt_views(self.state)
        self.assertEqual(
            [(e["source_round"], e["unaccepted"]) for e in history[key]],
            [(None, True), (provisional, False)],
        )

    def test_legacy_reused_ids_are_individually_visible_and_contestable(self):
        # The same ID occurs across units and twice inside a single unit.
        for unit, name in ((self.doc, "other"), (self.impl, "first"),
                           (self.impl, "second")):
            unit["debt"].append({
                "id": "codex-F1", "severity": "P3", "summary": name,
            })
            st.append_event(self.state, "reclassify_recorded",
                            unit=st.unit_key(unit), finding_id="codex-F1",
                            defer_ok=True, duration_s=1)
        history = copy.deepcopy(self.impl["debt"])
        refs = st.debt_ids(self.state)
        self.assertEqual(len(refs), 3)
        self.assertNotIn("codex-F1", refs)
        self.assertEqual(contest(self.state, "codex-F1"), [])
        first, second = [d["id"] for d in st.active_debt(self.state, self.impl)]
        self.assertEqual(contest(self.state, second), [second])
        self.assertEqual(st.debt_ids(self.state), refs - {second})
        self.assertEqual(contest(self.state, "codex-F1"), [])
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "state.json")
            st.save(path, self.state)
            restored = st.load(path)
            detail = service.run_story(None, None, "debt:slice_impl-01", state_path=path)
        self.assertEqual(st.debt_ids(restored), refs - {second})
        for view in (st.summary(restored)["units"][-1], detail):
            self.assertEqual([d["id"] for d in view["debt"]], [first])
            self.assertEqual(
                [(e["finding_id"], e["requeued"]) for e in view["reclassify"]],
                [(first, False), (second, True)],
            )
        log = ledgers.render_review_log(restored)
        self.assertIn(first, log)
        self.assertNotIn(second, log)
        queued, = st.requeue_implementation_debt(restored)
        self.assertIn(first, queued["summary"])
        self.assertEqual(st.debt_ids(restored), refs - {first, second})
        self.assertEqual(restored["units"][-1]["debt"], history)


class DebtDriverTest(DriverTestCase):
    def test_stop_during_third_assessment_preserves_unaccepted_work_once(self):
        def stop(workspace):
            raise SystemExit("stop")

        with tempfile.TemporaryDirectory() as workspace:
            path = test_p3_debt.TestP3Debt()._impl_pending(workspace)
            stopped = runners.MockRunner([
                step("implement", ok("implement", files_changed=["calculator.py"]),
                     family="codex", side_effect=write_file("calculator.py", "x = 1")),
                step("review_round", report("review_round", [
                    finding("F1", "first"), finding("F2", "second"),
                    finding("F3", "third"),
                ]), family="codex"),
                implementation_rating("high"),
                implementation_rating("low"),
                step("reclassify", {}, family="claude", side_effect=stop),
            ])
            with self.assertRaisesRegex(SystemExit, "stop"):
                self.drive(driver.Driver(path, runner=stopped))
            retry = runners.MockRunner([
                step("review_round", report("review_round"), family="codex"),
            ])
            restarted = driver.Driver(path, runner=retry)
            # Implement, review and two ratings completed before Stop.
            self.assertAlmostEqual(st.summary(restarted.state)["work_duration_s"], 0.04)
            self.step_until(restarted, lambda s: bool(s["units"][-1]["rounds"]))
            summary = st.summary(st.load(path))
            self.assertAlmostEqual(summary["work_duration_s"], 0.05)
            ratings = summary["units"][-1]["reclassify"]
            self.assertEqual(ratings[0]["finding_id"], "codex-F1")
            for orphan in ratings:
                self.assertTrue(orphan["unaccepted"])
                self.assertIsNone(orphan["source_round"])

    def test_resumed_partial_assessment_reopens_only_the_accepted_rating(self):
        with tempfile.TemporaryDirectory() as workspace:
            path = init_state(workspace, make_config(p3_reclassify_debt=True))
            failed = runners.MockRunner([
                draft_step(),
                step("review_round", report("review_round", [
                    finding("F1", "wording"), finding("F2", "other"),
                ]), family="codex"),
                reclassify(True, family="claude", reason="wording"),
                step("reclassify", {"bad": 1}, family="claude"),
                step("reclassify", {"bad": 2}, family="claude"),
            ])
            self.drive(driver.Driver(path, runner=failed))
            state = st.load(path)
            self.assertEqual(state["failure"]["type"], "worker_output")
            self.assertFalse(state["units"][0]["debt"])
            orphan, = st.summary(state)["units"][0]["reclassify"]
            self.assertTrue(orphan["unaccepted"])
            self.assertIsNone(orphan["source_round"])
            st.resume_run(state)
            st.save(path, state)

            # The interrupted parent did not commit a round. This unrelated
            # F1 reuses its provisional round number as well as its local ID.
            retry = runners.MockRunner([
                step("review_round", report("review_round", [
                    finding("F1", "icon"),
                ]), family="codex"),
                reclassify(True, family="claude", reason="icon"),
                step("review_round", report("review_round", [finding(
                    "F3", "icon blocks checkout", severity="P1", contests={
                        "rejection_id": "codex-F1", "new_evidence": "Route fails",
                    },
                )]), family="claude"),
            ])
            self.step_until(driver.Driver(path, runner=retry),
                            lambda s: s["units"][0]["status"] == st.U_FIXING)
            state = st.load(path)
            detail = service.run_story(None, None, "debt:skeleton", state_path=path)
            for event in state["events"]:
                if event["type"] == "reclassify_recorded":
                    with open(os.path.join(workspace, event["raw_path"])) as raw:
                        self.assertIn(event["reason"], raw.read())
            self.assertFalse(detail["debt"])
            self.assertEqual(
                [(e["reason"], e["requeued"]) for e in detail["reclassify"]],
                [("wording", False), ("icon", True)],
            )
            ratings = st.summary(state)["units"][0]["reclassify"]
            for abandoned, accepted in (ratings, detail["reclassify"]):
                self.assertEqual(abandoned["provisional_round"], accepted["source_round"])
                self.assertIsNone(abandoned["source_round"])
                self.assertTrue(abandoned["unaccepted"])
                self.assertFalse(accepted["unaccepted"])
                self.assertEqual(abandoned["seq"], orphan["seq"])
                self.assertEqual(abandoned["duration_s"], orphan["duration_s"])
            self.assertEqual([e["requeued"] for e in ratings], [False, True])
            self.assertEqual(detail["duration_s"], sum(e["duration_s"] for e in ratings))

    def test_ratings_and_debt_records_share_unambiguous_references(self):
        with tempfile.TemporaryDirectory() as workspace:
            path = init_state(workspace, make_config(p3_reclassify_debt=True))
            state = st.load(path)
            st.record_debt(state, state["units"][0], [{"id": "codex-F1"}],
                           "round", "earlier")
            st.save(path, state)
            runner = runners.MockRunner([
                draft_step(),
                step("review_round", report("review_round", [
                    finding("F1", "another wording issue"),
                    finding("F2", "independent wording issue"),
                ]), family="codex"),
                reclassify(True, family="claude"),
                reclassify(True, family="claude"),
            ])
            worker = driver.Driver(path, runner=runner)
            self.step_until(worker, lambda s: len(s["units"][0]["debt"]) == 3)
            state = st.load(path)
            ids = [e["finding_id"] for e in state["events"]
                   if e["type"] == "reclassify_recorded"]
            self.assertEqual(len(ids), 2)
            self.assertNotEqual(ids[0], "codex-F1")
            self.assertEqual(ids[1], "codex-F2")
            self.assertEqual([d["id"] for d in state["units"][0]["debt"]],
                             ["codex-F1"] + ids)
            self.assertEqual(contest(state, ids[0]), [ids[0]])
            self.assertEqual(st.debt_ids(state), {"codex-F1", "codex-F2"})
