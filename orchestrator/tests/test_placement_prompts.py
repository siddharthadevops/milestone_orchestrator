"""Test placement belongs to software implementation calls and their reviews."""

from pathlib import Path
import tempfile
import unittest

from orchestrator import author_calls, judgment_calls, prompt_sets, session_calls
from orchestrator.tests.test_author_call_cutover import implement_values
from orchestrator.tests.test_judgment_call_cutover import values_for
from orchestrator.tests.test_session_call_cutover import turn_values


class TestPlacementPrompts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = temp.name
        prompt_sets.ensure_default(self.home)

    def assert_placement_rule(self, text):
        self.assertEqual(text.count("TEST PLACEMENT"), 1)
        self.assertIn("each test file within 500 lines", text)
        self.assertIn("Only a file containing a single test", text)
        self.assertIn("may exceed 500 lines", text)

    def assert_writer(self, prepared):
        text = " ".join(prepared.prompt.split())
        self.assert_placement_rule(text)
        self.assertIn("check the scope and line count", text)
        self.assertIn("sibling named for the behavior", text)
        self.assertIn("test runner discovers the new cases", text)
        self.assertIn("path, final line count and behavior", text)

    def test_installed_default_and_fallback_guide_the_author(self):
        for name, fallback in (
            ("default", None), ("missing", prompt_sets.PROMPT_SET_FALLBACK_DEFAULT),
        ):
            with self.subTest(name=name):
                prepared = author_calls.prepare(
                    self.home, job="implement@slice_impl", material="default",
                    values=implement_values(self.home), prompt_set=name,
                )
                self.assertEqual(prepared.prompt_set_fallback, fallback)
                self.assert_writer(prepared)

    def test_fixes_including_checkpoint_repairs_use_the_same_rule(self):
        job = "fix_findings@slice_impl"
        for checkpoint in (False, True):
            with self.subTest(checkpoint=checkpoint):
                prepared = judgment_calls.prepare(
                    self.home, job=job, material="code", amendments=[],
                    values=values_for(self.home, job), queued_findings=[],
                    suite_checkpoint_origin=checkpoint,
                )
                self.assert_writer(prepared)
                self.assertIn("trace the added cases in the diff", prepared.prompt)

    def test_review_checks_only_new_cases_in_code(self):
        for kind in ("review_round", "delta_review"):
            for target in ("slice_impl", "slice_doc"):
                job = kind + "@" + target
                with self.subTest(job=job):
                    prepared = judgment_calls.prepare(
                        self.home, job=job, material="default", amendments=[],
                        values=values_for(self.home, job),
                    )
                    text = " ".join(prepared.prompt.split())
                    if target == "slice_impl":
                        self.assert_placement_rule(text)
                        self.assertIn("only for cases added by this change", text)
                        self.assertIn("trace the added cases in the diff", text)
                        self.assertIn("file size alone is never a finding", text)
                    else:
                        self.assertNotIn("TEST PLACEMENT", text)

    def test_only_the_implementation_lead_receives_writing_instructions(self):
        for job, artifact in (
            ("implement@slice_impl", None),
            ("rethink", "implementation"),
            ("rethink", "document"),
        ):
            for role in ("initial_position", "contrary_position"):
                with self.subTest(job=job, artifact=artifact, role=role):
                    values = turn_values(self.home, role)
                    if job == "rethink":
                        values.update(
                            rethink_problem="Conflicting requirements",
                            repository_authority="Current commit",
                        )
                    lead = role == "initial_position"
                    prepared = session_calls.prepare(
                        self.home, job=job, material="default", values=values,
                        role=role, lead=lead, artifact_type=artifact,
                        operator_amendments=[],
                    )
                    if lead and artifact != "document":
                        self.assert_writer(prepared)
                    else:
                        self.assertNotIn("TEST PLACEMENT", prepared.prompt)

    def test_other_domains_keep_their_own_instructions(self):
        root = Path(__file__).resolve().parents[2]
        for name in ("literature", "legal"):
            with self.subTest(name=name):
                prepared = author_calls.prepare(
                    root, job="implement@slice_impl", material="default",
                    values=implement_values(self.home), prompt_set=name,
                )
                self.assertIsNone(prepared.prompt_set_fallback)
                self.assertNotIn("TEST PLACEMENT", prepared.prompt)
