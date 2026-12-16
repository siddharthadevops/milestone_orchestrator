"""End-to-end test: the calculator scenario with REAL subprocesses.

Builds the same config as examples/calculator/run_demo.sh (worker commands
run python3 on examples/calculator/fake_llm.py; verification is
"python3 run_checks.py"; git gates enabled; fixer and delta reviews pinned
to codex like the demo), then drives the flow exclusively through the CLI
entrypoints (`python3 -m orchestrator.driver init/run/status --json`) with
cwd at the repo root, exactly like an operator would.

The scenario exercises the review/fix separation model end to end:
  skeleton: codex reported finding -> fixer fixes -> clean delta -> amend;
    claude reported finding -> fixer REJECTS directly with prevention;
    claude stubbornly re-raises without contests -> fixer kills it by
    pointer (rejected_adjudicated citing skeleton-claude-r1/F1); claude
    clean; the same-byte review predicate seals deterministically.
  slice note: clean everywhere.
  implementation: codex docstring finding -> fix episode (the scripted
    replacement also corrects the deliberate div bug);
    claude README finding -> fix episode; every byte change restarts review at
    codex; current codex+claude reviews precede the final sibling complete-
    verification task and satisfy one deterministic seal. No full suite runs
    before implementation or between review/fix cycles.

The run happens once in setUpClass; each test asserts one aspect.

With git enabled the workspace (a TemporaryDirectory OUTSIDE this canon
repository) becomes its OWN git repo: one amended commit per unit
finalized under the canonical gate message, generated ledgers (including
docs/adjudications.md) folded into every gate, and — the incident this
suite regression-proofs — the ENCLOSING canon repository is never touched
by the run.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

from orchestrator import state as st

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
FAKE_LLM = os.path.join(
    REPO, "orchestrator", "examples", "calculator", "fake_llm.py"
)
GOAL = "Build a small CLI calculator (add/sub/mul/div) with unit tests"

ADJ_ID = "skeleton-claude-r3/F1"

# The stable canonical gate messages, newest first around the dynamic sibling
# verification gate. Routed canonical-plan calls may leave their own
# repository-boundary commits between gates; those commits are implementation
# evidence rather than extra gates.
STABLE_GATE_MESSAGES = [
    "Close milestone",
    "Complete review of slice 01 implementation",
    "Complete review of slice 01 note",
    "Complete review of milestone skeleton",
    "Initialize milestone workspace",
]

INTERNAL_COMMIT_PREFIXES = (
    "Checkpoint before canonical-plan call",
    "canonical plan after ",
    "wip: ",
)


def _git(repo, *args):
    """Git helper: the one deliberate `init` on the temp workspace in
    setUpClass, read-only queries (status/log/ls-tree/show/rev-parse)
    everywhere else."""
    return subprocess.run(
        ["git", "-C", repo] + list(args),
        capture_output=True,
        text=True,
        timeout=60,
    )


class TestCalculatorE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="orch-e2e-")
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.work = os.path.join(cls.tmp.name, "work")
        cls.model_home = os.path.join(cls.tmp.name, "model-home")
        os.makedirs(cls.work)
        # The operator's deliberate ledger repo: ensure_repo no longer
        # auto-inits, so a git-enabled run requires the workspace to
        # already be the root of its own repository (run_demo.sh does
        # exactly this before `driver init`).
        _git(cls.work, "init", "-q")

        # Incident regression baseline: the enclosing canon repo before the
        # run. The run must leave both the worktree status and HEAD alone.
        cls.canon_status_before = _git(REPO, "status", "--porcelain").stdout
        cls.canon_head_before = _git(REPO, "log", "-1", "--format=%H").stdout

        # Same shape as examples/calculator/run_demo.sh's generated config.
        config = {
            "commands": {
                "codex": [
                    "python3", FAKE_LLM, "--workspace", "{workspace}",
                    "--family", "codex",
                ],
                "claude": [
                    "python3", FAKE_LLM, "--workspace", "{workspace}",
                    "--family", "claude",
                ],
            },
            "timeouts": {"codex": 60, "claude": 60},
            "verification": ["python3 run_checks.py"],
            "max_rounds_per_family": 6,
            "git": {"enabled": True},
            "acts": {
                "skeletoner": "codex",
                "fixer": "codex",
                "delta_review": "codex",
            },
            "max_fix_loops": 4,
            # The fake CLI scenario hardcodes docs/ artifact paths; the
            # canonical layout has its own dedicated tests.
            "docs_dir": "docs",
            "error_classifier": False,
            "guarantee_calibration": {"enabled": False},
        }
        cfg_path = os.path.join(cls.tmp.name, "demo-config.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(config, fh, indent=2)

        cls.p_init = cls._cli(
            "init", "--goal", GOAL, "--workspace", cls.work,
            "--config", cfg_path,
            "--model-profiles-home", cls.model_home,
        )
        cls.p_run = cls._cli(
            "run", "--workspace", cls.work,
            "--model-profiles-home", cls.model_home,
        )
        cls.p_status = cls._cli(
            "status", "--workspace", cls.work, "--json",
            "--model-profiles-home", cls.model_home,
        )
        try:
            cls.parsed_summary = json.loads(cls.p_status.stdout)
        except ValueError:
            cls.parsed_summary = None

        cls.canon_status_after = _git(REPO, "status", "--porcelain").stdout
        cls.canon_head_after = _git(REPO, "log", "-1", "--format=%H").stdout

    @classmethod
    def _cli(cls, *args):
        return subprocess.run(
            [sys.executable, "-m", "orchestrator.driver"] + list(args),
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=300,
        )

    # -- helpers ------------------------------------------------------------

    def summary(self):
        self.assertEqual(
            self.p_status.returncode, 0,
            "status failed: %s" % self.p_status.stderr,
        )
        self.assertIsNotNone(
            self.parsed_summary,
            "status --json did not print valid JSON:\n%s" % self.p_status.stdout,
        )
        return self.parsed_summary

    def unit(self, key):
        for u in self.summary()["units"]:
            if u["unit"] == key:
                return u
        self.fail("unit %s not in status summary" % key)

    def disk_state(self):
        return st.load(os.path.join(self.work, ".orchestrator", "state.json"))

    def state_unit(self, key):
        """The full on-disk unit record (summary() omits e.g. gate_commit)."""
        for u in self.disk_state()["units"]:
            if st.unit_key(u) == key:
                return u
        self.fail("unit %s not in on-disk state" % key)

    def fix_rounds(self, unit):
        return [r for r in unit["rounds"] if r["kind"] == "fix_findings"]

    def git_work(self, *args):
        proc = _git(self.work, *args)
        self.assertEqual(
            proc.returncode, 0,
            "git %s failed in workspace: %s" % (" ".join(args), proc.stderr),
        )
        return proc.stdout

    def _diag(self, proc):
        return "exit=%d\nstdout:\n%s\nstderr:\n%s" % (
            proc.returncode, proc.stdout, proc.stderr,
        )

    # -- CLI surface ----------------------------------------------------------

    def test_cli_exit_codes_and_output(self):
        self.assertEqual(self.p_init.returncode, 0, self._diag(self.p_init))
        self.assertIn("initialized:", self.p_init.stdout)
        self.assertEqual(self.p_run.returncode, 0, self._diag(self.p_run))
        self.assertIn("milestone closed", self.p_run.stdout)
        self.assertEqual(self.p_status.returncode, 0,
                         self._diag(self.p_status))

    def test_milestone_closed_and_all_units_sealed(self):
        summ = self.summary()
        self.assertEqual(summ["milestone_status"], "closed")
        self.assertIsNone(summ["failure"])
        self.assertIsNone(summ["current_unit"])
        self.assertIsNone(summ["current_unit_status"])
        self.assertEqual(
            [(u["unit"], u["status"]) for u in summ["units"]],
            [
                ("skeleton", "sealed"),
                ("slice_doc-01", "sealed"),
                ("slice_impl-01", "sealed"),
                ("milestone_verification-1", "sealed"),
            ],
        )
        self.assertEqual(
            summ["slices"],
            [{
                "id": 1,
                "title": "Calculator core",
                "intent": (
                    "Implement and test add, subtract, multiply, and divide "
                    "operations."
                ),
                "producer_task_executor": {
                    "draft_slice_note": {"task_executor": "agent_call"},
                    "implement": {"task_executor": "agent_call"},
                },
            }],
        )

    def test_status_json_matches_summary_shape(self):
        summ = self.summary()
        self.assertEqual(
            set(summ.keys()),
            {
                "goal",
                "workspace",
                "prompt_set",
                "milestone_status",
                "slices",
                "current_unit",
                "display_current_unit",
                "current_unit_status",
                "current_family",
                "current_model",
                "created_epoch",
                "last_event_epoch",
                "name",
                "docs_dir",
                "failure",
                "work_duration_s",
                "work_token_usage",
                "work_token_usage_partial",
                "work_cost",
                "work_cost_partial",
                "billing",
                "units",
                "events_total",
                "last_events",
                "malformed",
                "implementation_stabilization",
                "acts_config",
                "model_defaults",
                # This run reached the driver, so it carries the staffing
                # session the first start derives (amendment A2) — as the
                # id alone, never a copy of the record.
                "staffing_session",
            },
        )
        self.assertEqual(summ["goal"], GOAL)
        self.assertEqual(summ["prompt_set"], "default")
        self.assertIsInstance(summ["staffing_session"], str)
        self.assertEqual(summ["workspace"], self.work)
        self.assertIsInstance(summ["events_total"], int)
        self.assertGreater(summ["work_duration_s"], 0)
        self.assertIsInstance(summ["last_events"], list)
        self.assertLessEqual(len(summ["last_events"]), 30)
        self.assertGreaterEqual(summ["events_total"], len(summ["last_events"]))
        self.assertFalse(summ["implementation_stabilization"])
        for u in summ["units"]:
            expected_keys = {
                "unit", "display_unit", "slice_id", "part", "status",
                "artifact", "gate_sha", "wip_sha", "draft", "drafts",
                "rounds", "seals", "opened_epoch", "closed_epoch", "debt",
                "reclassify", "repairs", "brainstormings", "verifications",
                "work_duration_s", "work_token_usage",
                "work_token_usage_partial", "work_cost", "work_cost_partial",
                "task_ids",
            }
            if u["unit"] == "milestone_verification-1":
                expected_keys.add("task")
            self.assertEqual(
                set(u.keys()),
                expected_keys,
            )
        verification = self.unit("milestone_verification-1")
        self.assertEqual(verification["task"]["task_executor"], "reviewed_task")
        self.assertEqual(verification["task"]["status"], "success")
        self.assertEqual(
            verification["task"]["id"],
            self.state_unit("milestone_verification-1")["reviewed_task_id"],
        )
        # The CLI's JSON is exactly state.summary() over the on-disk state.
        self.assertEqual(summ, st.summary(self.disk_state()))

    # -- the known-good baseline: round counts and kind sequences -------------

    def test_skeleton_round_sequence(self):
        skeleton = self.unit("skeleton")
        self.assertEqual(len(skeleton["rounds"]), 11)
        self.assertEqual(
            [(r["id"], r["kind"]) for r in skeleton["rounds"]],
            [
                ("skeleton-codex-r1", "review_round"),
                ("skeleton-claude-r1", "fix_findings"),
                ("skeleton-claude-r2", "delta_review"),
                ("skeleton-codex-r2", "review_round"),
                ("skeleton-claude-r3", "review_round"),
                ("skeleton-claude-r4", "fix_findings"),
                ("skeleton-claude-r5", "delta_review"),
                ("skeleton-codex-r3", "review_round"),
                ("skeleton-claude-r6", "review_round"),
                ("skeleton-claude-r7", "fix_findings"),
                ("skeleton-claude-r8", "review_round"),
            ],
        )
        # Reviewers report; the last round of each family is clean.
        self.assertEqual(skeleton["rounds"][0]["findings"], 1)
        self.assertEqual(skeleton["rounds"][-1]["findings"], 0)
        self.assertEqual(
            [(s["attempt"], s["passed"]) for s in skeleton["seals"]],
            [(1, True)],
        )

    def test_doc_unit_is_clean_everywhere(self):
        doc = self.unit("slice_doc-01")
        self.assertEqual(
            [(r["id"], r["kind"], r["findings"]) for r in doc["rounds"]],
            [
                ("slice_doc-01-codex-r1", "review_round", 0),
                ("slice_doc-01-claude-r1", "review_round", 0),
            ],
        )
        self.assertEqual(
            [(s["attempt"], s["passed"]) for s in doc["seals"]], [(1, True)]
        )

    def test_impl_round_sequence(self):
        impl = self.unit("slice_impl-01")
        self.assertEqual(len(impl["rounds"]), 9)
        self.assertEqual(
            [(r["id"], r["kind"]) for r in impl["rounds"]],
            [
                ("slice_impl-01-codex-r1", "review_round"),
                ("slice_impl-01-codex-r2", "fix_findings"),
                ("slice_impl-01-codex-r3", "delta_review"),
                ("slice_impl-01-codex-r4", "review_round"),
                ("slice_impl-01-claude-r1", "review_round"),
                ("slice_impl-01-codex-r5", "fix_findings"),
                ("slice_impl-01-codex-r6", "delta_review"),
                ("slice_impl-01-codex-r7", "review_round"),
                ("slice_impl-01-claude-r2", "review_round"),
            ],
        )

    def test_review_findings_carry_no_disposition(self):
        # Whoever detects never fixes: report rounds record findings
        # without dispositions; triage lives only in fix_findings rounds.
        for key in ("skeleton", "slice_doc-01", "slice_impl-01"):
            unit = self.state_unit(key)
            for r in unit["rounds"]:
                for f in r["result"].get("findings", []):
                    self.assertTrue(f["validity"]["evidence"].strip())
                if r["kind"] in ("review_round", "delta_review"):
                    for f in r["result"].get("findings", []):
                        self.assertIsNone(
                            f.get("disposition"),
                            "reviewer finding %s in %s carries a disposition"
                            % (f.get("id"), r["id"]),
                        )

    # -- verification chronology -----------------------------------------------

    def test_full_suite_runs_only_at_the_due_final_boundary(self):
        impl = self.state_unit("slice_impl-01")
        verification_unit = self.state_unit("milestone_verification-1")
        events = self.disk_state()["events"]
        verifications = [
            e for e in events
            if e["type"] == "verification"
            and e["unit"] == "milestone_verification-1"
        ]
        self.assertEqual(
            [e["boundary"] for e in verifications], ["final"]
        )
        self.assertTrue(all(e["ok"] for e in verifications))
        self.assertEqual(verifications[0].get("cadence"), "complete_verification")
        self.assertEqual(verification_unit["status"], st.U_SEALED)
        # This fake's docstring fix also corrects div, so no suite-failure
        # fixer is expected here; the lifecycle mock covers that final-failure
        # path explicitly. Every fixer in this subprocess E2E came from a
        # reviewer, and the final suite happened after the last clean review.
        self.assertTrue(all(
            not str(r.get("source_round_id") or "").startswith(
                "slice_impl-01-verify-"
            )
            for r in self.fix_rounds(impl)
        ))
        last_review_seq = max(
            e["seq"] for e in events
            if e["type"] == "round_recorded"
            and e.get("unit") == "slice_impl-01"
            and e.get("kind") == "review_round"
        )
        self.assertGreater(verifications[-1]["seq"], last_review_seq)

    def test_div_bug_was_fixed_in_workspace(self):
        calc_path = os.path.join(self.work, "calculator.py")
        self.assertTrue(os.path.exists(calc_path))
        with open(calc_path, "r", encoding="utf-8") as fh:
            calc = fh.read()
        self.assertIn("return a / b", calc)
        self.assertNotIn("BUG: should divide", calc)
        # The codex impl review finding produced the module docstring fix.
        self.assertTrue(calc.startswith('"""Tiny CLI calculator'))
        # Claude's ordinary whole-artifact review produced the README fix.
        self.assertTrue(os.path.exists(os.path.join(self.work, "README.md")))

    # -- adjudicated rejections -------------------------------------------------

    def test_rejection_dispositions_in_state(self):
        skeleton = self.state_unit("skeleton")
        fixes = self.fix_rounds(skeleton)
        self.assertEqual(
            [
                (r["id"], r["source_round_id"],
                 r["result"]["findings"][0]["disposition"])
                for r in fixes
            ],
            [
                ("skeleton-claude-r1", "skeleton-codex-r1", "fixed"),
                ("skeleton-claude-r4", "skeleton-claude-r3", "rejected"),
                ("skeleton-claude-r7", "skeleton-claude-r6",
                 "rejected_adjudicated"),
            ],
        )
        rejected = fixes[1]["result"]["findings"][0]
        self.assertNotIn("consultation", rejected)
        self.assertEqual(
            rejected["prevention"]["documented_in"], "docs/skeleton.md"
        )
        # The stubborn duplicate died by pointer: the exact registry ref,
        # without reopening the settled adjudication.
        duplicate = fixes[2]["result"]["findings"][0]
        self.assertEqual(duplicate["adjudication_ref"], ADJ_ID)
        self.assertNotIn("consultation", duplicate)

    def test_adjudication_registry_derived_from_state(self):
        state = self.disk_state()
        entries = st.adjudicated_rejections(state)
        self.assertEqual([e["id"] for e in entries], [ADJ_ID])
        entry = entries[0]
        self.assertEqual(entry["unit"], "skeleton")
        self.assertEqual(entry["severity"], "P3")
        self.assertIn("float", entry["summary"])
        self.assertTrue(entry["rationale"])
        self.assertEqual(
            entry["prevention"]["documented_in"], "docs/skeleton.md"
        )
        self.assertEqual(st.registry_ids(state), {ADJ_ID})

    def test_prevention_edit_lives_in_the_skeleton_document(self):
        with open(
            os.path.join(self.work, "docs", "skeleton.md"), encoding="utf-8"
        ) as fh:
            skeleton_md = fh.read()
        self.assertIn("## Non-goals", skeleton_md)  # the conceded fix
        self.assertIn("float", skeleton_md)         # the prevention edit

    def test_adjudications_ledger_committed_at_the_gate(self):
        adjudications = self.git_work("show", "HEAD:docs/adjudications.md")
        self.assertIn("<!-- GENERATED by the orchestrator", adjudications)
        self.assertIn("# Adjudicated Rejections", adjudications)
        self.assertIn("## [%s]" % ADJ_ID, adjudications)
        self.assertIn("- unit: skeleton", adjudications)
        self.assertIn("no harm beyond the documented behavior", adjudications)
        self.assertIn(
            "- prevention: docs/skeleton.md (explicit float-support note "
            "added)",
            adjudications,
        )

    # -- deterministic seal -----------------------------------------------------

    def test_impl_seal_cites_current_same_byte_reviews(self):
        impl = self.state_unit("slice_impl-01")
        self.assertEqual(
            [(s["attempt"], s["passed"], s["invalidated"], s["halves"])
             for s in impl["seals"]],
            [(1, True, None, {})],
        )
        cited = ["slice_impl-01-codex-r7", "slice_impl-01-claude-r2"]
        self.assertEqual(impl["seals"][0]["reviews"], cited)
        satisfied = [
            e for e in self.disk_state()["events"]
            if e["type"] == "seal_satisfied"
            and e.get("unit") == "slice_impl-01"
        ]
        self.assertEqual(len(satisfied), 1)
        self.assertEqual(satisfied[0]["reviews"], cited)
        # The former seal finding is now an ordinary Claude finding. Its fix
        # changes bytes, so the cited reviews are the later codex+claude pair.
        readme_fix = self.fix_rounds(impl)[-1]
        self.assertEqual(readme_fix["source_round_id"],
                         "slice_impl-01-claude-r1")
        self.assertEqual(
            [(f["id"], f["disposition"])
             for f in readme_fix["result"]["findings"]],
            [("F1", "fixed")],
        )

    # -- raw worker outputs -------------------------------------------------------

    def test_raw_worker_outputs_exist(self):
        raw_dir = os.path.join(self.work, ".orchestrator", "raw")
        self.assertTrue(os.path.isdir(raw_dir))
        state = self.disk_state()
        expected = {
            os.path.basename(unit["draft"]["raw_path"])
            for unit in state["units"] if unit.get("draft")
        }
        expected.update(
            os.path.basename(round_["raw_path"])
            for unit in state["units"] for round_ in unit["rounds"]
        )
        present = set(os.listdir(raw_dir))
        for name in expected:
            self.assertIn(name, present)
            path = os.path.join(raw_dir, name)
            self.assertGreater(os.path.getsize(path), 0,
                               "%s is empty" % name)
        self.assertFalse(
            [name for name in present if "-seal-" in name],
            "deterministic sealing must not create worker raw outputs",
        )
        # Raw outputs remain the ordinary reviewers' verbatim JSON replies.
        with open(os.path.join(raw_dir, "slice_impl-01-claude-r1.txt"),
                  "r", encoding="utf-8") as fh:
            review = json.loads(fh.read())
        self.assertEqual(review["kind"], "review_round")
        self.assertEqual(len(review["findings"]), 1)

    def test_exact_worker_prompts_are_runtime_only_artifacts(self):
        prompt_dir = os.path.join(self.work, ".orchestrator", "prompts")
        self.assertTrue(os.path.isdir(prompt_dir))
        prompt_paths = [
            os.path.join(prompt_dir, name)
            for name in os.listdir(prompt_dir)
        ]
        self.assertTrue(prompt_paths)
        for path in prompt_paths:
            with open(path, "r", encoding="utf-8") as handle:
                prompt = handle.read()
            self.assertIn("KIND:", prompt)
            self.assertNotIn("KIND: seal", prompt)
        self.assertEqual(
            _git(self.work, "check-ignore", ".orchestrator/prompts").returncode,
            0,
        )

    # -- git gates ------------------------------------------------------------

    def test_workspace_is_its_own_repo_with_canonical_gate_commits(self):
        # The workspace repo root is the workspace itself (nested-repo
        # protection would have hard-failed otherwise).
        toplevel = self.git_work("rev-parse", "--show-toplevel").strip()
        self.assertEqual(
            os.path.realpath(toplevel), os.path.realpath(self.work)
        )
        # The six gates remain exact and ordered. Routed calls may retain
        # only their declared canonical-plan/wip boundary commits between
        # those gates.
        subjects = self.git_work("log", "--format=%s").strip().splitlines()
        verification_message = "Complete milestone verification %s" % (
            self.state_unit("milestone_verification-1")["reviewed_task_id"]
        )
        gate_messages = [
            STABLE_GATE_MESSAGES[0],
            verification_message,
            *STABLE_GATE_MESSAGES[1:],
        ]
        self.assertEqual(
            [subject for subject in subjects if subject in gate_messages],
            gate_messages,
        )
        self.assertFalse([
            subject for subject in subjects
            if subject not in gate_messages
            and not subject.startswith(INTERNAL_COMMIT_PREFIXES)
        ])
        # Each sealed unit recorded the short sha of ITS gate commit.
        sha_by_subject = {}
        for line in self.git_work("log", "--format=%h %s").strip().splitlines():
            sha, subject = line.split(" ", 1)
            sha_by_subject[subject] = sha
        for unit_key, subject in (
            ("skeleton", "Complete review of milestone skeleton"),
            ("slice_doc-01", "Complete review of slice 01 note"),
            ("slice_impl-01", "Complete review of slice 01 implementation"),
            ("milestone_verification-1", verification_message),
        ):
            self.assertEqual(
                self.state_unit(unit_key)["gate_commit"],
                sha_by_subject[subject],
                "gate_commit mismatch for %s" % unit_key,
            )
        # The workspace ends clean: everything reviewable is committed.
        self.assertEqual(self.git_work("status", "--porcelain"), "")

    def test_amend_discipline_events(self):
        events = self.disk_state()["events"]
        # One wip commit per unit.
        wips = [e for e in events if e["type"] == "wip_commit"]
        self.assertEqual(
            [e["unit"] for e in wips],
            [
                "skeleton", "slice_doc-01", "slice_impl-01",
                "milestone_verification-1",
            ],
        )
        # One amend per green fix episode: two on the skeleton and two on
        # the implementation (docstring and README review findings).
        amends = [e for e in events if e["type"] == "amended"]
        self.assertEqual(
            [e["unit"] for e in amends],
            ["skeleton", "skeleton",
             "slice_impl-01", "slice_impl-01"],
        )
        # Gate commits: four unit gates plus the milestone close.
        gates = [e for e in events if e["type"] == "gate_commit"]
        verification_message = "Complete milestone verification %s" % (
            self.state_unit("milestone_verification-1")["reviewed_task_id"]
        )
        self.assertEqual(
            [(e["unit"], e["message"]) for e in gates],
            [
                ("skeleton", "Complete review of milestone skeleton"),
                ("slice_doc-01", "Complete review of slice 01 note"),
                ("slice_impl-01", "Complete review of slice 01 implementation"),
                ("milestone_verification-1", verification_message),
                (None, "Close milestone"),
            ],
        )

    def test_ledgers_committed_and_orchestrator_dir_ignored(self):
        files = set(
            self.git_work("ls-tree", "-r", "--name-only", "HEAD")
            .strip()
            .splitlines()
        )
        self.assertIn("docs/MILESTONE.md", files)
        self.assertIn("docs/review-log.md", files)
        self.assertIn("docs/adjudications.md", files)
        self.assertIn("docs/closures/slice-01.md", files)
        # Runtime bookkeeping never enters a gate commit.
        self.assertFalse(
            [f for f in files if f.startswith(".orchestrator")],
            ".orchestrator/ leaked into a gate commit",
        )
        with open(os.path.join(self.work, ".gitignore"),
                  "r", encoding="utf-8") as fh:
            self.assertIn(".orchestrator/", fh.read())
        # The committed ledgers are the generated views of the final state.
        milestone_md = self.git_work("show", "HEAD:docs/MILESTONE.md")
        self.assertIn("<!-- GENERATED by the orchestrator", milestone_md)
        self.assertIn("Status: **closed**", milestone_md)
        review_log = self.git_work("show", "HEAD:docs/review-log.md")
        self.assertIn("# Review Log", review_log)
        self.assertIn("fix_findings", review_log)
        self.assertIn("delta_review", review_log)
        self.assertIn("1 rejected_adjudicated", review_log)
        self.assertIn(
            "- cited reviews: `slice_impl-01-codex-r7`, "
            "`slice_impl-01-claude-r2`",
            review_log,
        )

    # -- incident regression: the enclosing canon repo is untouched ------------

    def test_enclosing_canon_repo_untouched(self):
        # The first demo run polluted the enclosing canon repository when
        # the workspace was nested inside it. The workspace here is a
        # TemporaryDirectory outside the canon repo AND gitops hard-fails
        # every mutating op on a non-root workspace; either way, the canon
        # repo must be byte-for-byte unaffected by the whole run.
        self.assertEqual(self.canon_status_before, self.canon_status_after,
                         "canon repo worktree status changed during the run")
        self.assertEqual(self.canon_head_before, self.canon_head_after,
                         "canon repo HEAD changed during the run")


if __name__ == "__main__":
    unittest.main()
