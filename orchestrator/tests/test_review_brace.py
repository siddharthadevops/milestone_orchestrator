"""Fast worker protocol regressions for a surplus brace in a full review."""

import json
import tempfile
import unittest

from orchestrator import contracts, runners
from orchestrator.tests.test_driver_mock import finding
from orchestrator.tests.test_runners import make_prompt


KIND = "review_round"


def review():
    return {
        "status": "ok",
        "kind": KIND,
        "findings": [
            finding("F1", 'Literal "}}}, {" and a backslash \\', "P2",
                    contests={"rejection_id": "D1", "new_evidence": "A missed case."}),
            finding("F2", "Update the documentation."),
        ],
        "notes": "Keep all findings.",
        "questions": [{"id": "scale", "answer": "Checked."}],
    }


def extra_brace(obj, count=1):
    text = json.dumps(obj)
    pos = text.index(', {"id": "F2"')
    return text[:pos] + "}" * count + text[pos:]


def extract(text, kind=KIND):
    return runners._extract_contract_output(
        text, lambda obj: contracts.validate_worker_output(obj, kind), kind
    )


class ReviewBraceTest(unittest.TestCase):
    def call(self, *answers):
        runner = runners.MockRunner([
            {"expect_kind": KIND, "response": answer} for answer in answers
        ])
        with tempfile.TemporaryDirectory() as workspace:
            reply, result = runners.call_worker(
                runner, "claude", make_prompt(KIND), KIND, workspace
            )
        return reply, result, runner.calls

    def test_one_call_preserves_both_findings_and_original_text(self):
        original = review()
        text = extra_brace(original)
        reply, result, calls = self.call(text)
        self.assertEqual(len(calls), 1)
        self.assertEqual(reply["findings"], original["findings"])
        self.assertEqual(reply["notes"], original["notes"])
        self.assertEqual(result.text, text)
        self.assertEqual(result.recovered["raw_text"], text)
        self.assertEqual(result.recovered["removed"], "}")
        self.assertEqual(result.recovered["column"], text.index(', {"id": "F2"'))
        self.assertIn("extra '}'", result.recovered["error"])
        self.assertNotIn("duration_s", result.recovered)
        self.assertFalse(hasattr(result, "repair"))

    def test_fenced_multiline_review_and_last_finding(self):
        original = review()
        text = json.dumps(original).replace('}], "notes"', '}\n  }], "notes"')
        reply, marker = extract("```json\n" + text + "\n```")
        self.assertEqual(reply["findings"], original["findings"])
        self.assertEqual((marker["line"], marker["column"]), (3, 3))

    def test_invalid_syntax_gives_the_retry_the_outer_location(self):
        text = extra_brace(review(), 2)
        with self.assertRaises(json.JSONDecodeError) as caught:
            json.loads(text)
        reply, result, calls = self.call(text, extra_brace(review()))
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(reply["findings"]), 2)
        diagnostic = result.repair["error"]
        self.assertIn("line 1, column %d" % caught.exception.colno, diagnostic)
        self.assertIn("unexpected '}'", diagnostic)
        self.assertNotIn("missing required key 'status'", diagnostic)
        self.assertIn(diagnostic, calls[1][2])
        self.assertEqual(result.repair["raw_text"], text)
        self.assertEqual(result.recovered["raw_text"], extra_brace(review()))

    def test_other_syntax_errors_do_not_report_nested_objects_as_envelopes(self):
        text = json.dumps(review()).replace('], "notes"', '] "notes"')
        with self.assertRaisesRegex(contracts.ContractError, "Invalid JSON at line") as caught:
            extract(text)
        self.assertNotIn("missing required key 'status'", str(caught.exception))

    def test_repair_cannot_bypass_the_served_contract(self):
        def validate(obj):
            raise contracts.ContractError("required project question missing")

        with self.assertRaisesRegex(contracts.ContractError, "required project question missing"):
            runners._extract_contract_output(extra_brace(review()), validate, KIND)
        invalid = review()
        invalid["findings"][1]["severity"] = "P5"
        with self.assertRaisesRegex(contracts.ContractError, "severity"):
            extract(extra_brace(invalid))

    def test_duplicates_competing_replies_and_other_edits_are_refused(self):
        text = extra_brace(review())
        clean = json.dumps(review())
        for unsafe in (
            text.replace('{"status"', '{"status": "blocked", "status"'),
            text.replace('"id": "F1"', '"id": "F0", "id": "F1"'),
            text.replace('"notes":', '"extra": NaN, "notes":'),
            clean + "\n" + text,
            text + "\n" + clean,
            text + "\n" + text,
            text[:-1],
            "[" + text + "]",
            clean.replace('}], "notes"', '}}}], "notes"'),
            clean.replace('"Checked."}', '"Checked."}}'),
        ):
            with self.subTest(text=unsafe), self.assertRaises(ValueError):
                extract(unsafe)

    def test_only_full_reviews_are_eligible(self):
        for kind in ("delta_review", "fix_findings"):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                runners._extract_contract_output(
                    extra_brace(dict(review(), kind=kind)),
                    lambda obj: contracts.validate_worker_output(obj, kind), kind,
                )
        clean, marker = extract(json.dumps(review()))
        self.assertEqual(clean["findings"], review()["findings"])
        self.assertIsNone(marker)
