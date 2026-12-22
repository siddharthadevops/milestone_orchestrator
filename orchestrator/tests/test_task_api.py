"""Focused service proof for standalone TaskExecutor ordering."""

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

from orchestrator import access, brainstorming, brainstorming_lifecycle
from orchestrator import brainstorming_tasks
from orchestrator import contracts
from orchestrator import interpreter, profiles, registry, runners, service
from orchestrator import staffing
from orchestrator import state as st
from orchestrator import task_api, tasks
from orchestrator.tests.test_driver_mock import make_config, report, skeleton_script, step


class NoopHost:
    def __init__(self):
        self.started = []

    def start(self, record, _config_resolver):
        self.started.append(record["id"])


class TaskApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="orch-task-api-")
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "home")
        self.primary = self.directory("primary")
        subprocess.run(["git", "init", "-q", self.primary], check=True)
        subprocess.run(
            ["git", "-C", self.primary, "config", "user.email",
             "test@example.com"], check=True,
        )
        subprocess.run(
            ["git", "-C", self.primary, "config", "user.name", "Test"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", self.primary, "commit", "--allow-empty", "-qm",
             "baseline"], check=True,
        )
        self.additional = self.directory("additional")
        self.outside = self.directory("outside")
        self.start_server(NoopHost())

    def directory(self, name):
        path = os.path.join(self.tmp.name, name)
        os.makedirs(path)
        return path

    def start_server(self, host):
        if hasattr(self, "_stop"):
            self._stop()
        server = service.make_server(self.home, 0, task_host=host)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stopped = []

        def stop():
            if not stopped:
                stopped.append(True)
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

        self._stop = stop
        self.addCleanup(stop)
        self.base = "http://127.0.0.1:%d" % server.server_address[1]

    def request(self, method, path, payload=None, headers=None, raw=None):
        data = raw
        if raw is None and payload is not None:
            data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

    @staticmethod
    def _age_stored_record(store, record):
        """Rewrite one stored task document as a pre-rename service left it."""
        key = task_api.task_key(record["id"])
        current = store._store.read(key)
        store._store.cas(
            key, current["revision"], dict(current["value"], record=record)
        )

    def order(self, executor="agent_call", work_area=None, **request_changes):
        request = {
            "work_area": work_area or {
                "workspace_path": self.primary,
                "primary": self.primary,
                "additional": [self.additional],
            },
            "request": "Do exactly the caller-authored work.",
            "context": {"source": "test"},
            "reference_documents": [],
        }
        request.update(request_changes)
        return {"task_executor": executor, "request": request}

    def project(self, slug, primary, users=()):
        subprocess.run(["git", "init", "-q", primary], check=True)
        subprocess.run(
            ["git", "-C", primary, "config", "user.email",
             "test@example.com"], check=True,
        )
        subprocess.run(
            ["git", "-C", primary, "config", "user.name", "Test"],
            check=True,
        )
        if subprocess.run(
            ["git", "-C", primary, "rev-parse", "--verify", "HEAD"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode != 0:
            subprocess.run(
                ["git", "-C", primary, "commit", "--allow-empty", "-qm",
                 "baseline"], check=True,
            )
        self.assertEqual(self.request("POST", "/api/projects", {"slug": slug})[0], 201)
        path = "/api/projects/%s/work-areas" % slug
        payload = {"name": "main", "primary_path": primary}
        self.assertEqual(self.request("POST", path, payload)[0], 200)
        self.assertEqual(self.request(
            "POST", "/api/projects/%s/users" % slug, {"users": list(users)}
        )[0], 200)

    @staticmethod
    def member(email=access.USER_EMAILS[0]):
        return {
            "Host": "example.ngrok-free.dev",
            access.REMOTE_HEADER: access.REMOTE_MARKER,
            access.USER_HEADER: email,
        }

    def wait_record(self, task_id, terminal=True):
        # Only a genuine hang should reach this: busy machines are slow.
        deadline = time.time() + 30
        while time.time() < deadline:
            record = task_api.StandaloneTaskStore(self.home).record(task_id)
            if (record["result"] is not None) == terminal:
                return record
            time.sleep(0.01)
        self.fail("task %s did not reach expected state" % task_id)

    def wait_lifecycle(self, task_id, expected):
        deadline = time.time() + 5
        store = task_api.StandaloneTaskStore(self.home)
        while time.time() < deadline:
            lifecycle = store.lifecycle(task_id)
            if lifecycle["status"] == expected:
                return lifecycle
            time.sleep(0.01)
        self.fail("task %s did not become %s" % (task_id, expected))

    def _sleeper(self, driver_of=None):
        """A live process. With a run id its command line also names that
        run's driver and state, which the service requires of a driver."""
        argv = [sys.executable, "-c", "import time; time.sleep(120)"]
        if driver_of is not None:
            entry = registry.get(registry.load(self.home), driver_of)
            argv += ["-m", "orchestrator.driver", "run",
                     "--state", entry["state_path"]]
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        def stop():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

        self.addCleanup(stop)
        return process

    def _manual_brainstorming(self, name, max_rounds=20):
        docs = os.path.join(self.primary, "docs")
        os.makedirs(docs, exist_ok=True)
        with open(os.path.join(docs, name), "w", encoding="utf-8") as handle:
            handle.write("initial\n")
        processes = []

        def launch(*_args, **_kwargs):
            process = self._sleeper()
            processes.append(process)
            return brainstorming_lifecycle.GatedLaunch(
                process, lambda: None, process.terminate
            )

        payload = {
            "request": {
                "workspace_path": self.primary,
                "target_path": "docs/%s" % name,
                "request": "Reach one bounded decision.",
                "context": {"brief": "Test workspace ownership."},
                "max_rounds": max_rounds,
            },
            "participants": [
                {
                    "id": "lead", "role": "initial_position",
                    "delivery": "llm",
                },
                {
                    "id": "critic", "role": "contrary_position",
                    "delivery": "llm",
                },
            ],
            "closure_policy": "unanimity",
        }
        with mock.patch.object(
            brainstorming_lifecycle,
            "_launch_lifecycle_process",
            side_effect=launch,
        ):
            status, body = self.request(
                "POST", "/api/brainstorming/sessions", payload
            )
        self.assertEqual(status, 201, body)
        self.assertEqual(len(processes), 1)
        return body["session"]["id"], processes[0]

    def _pause_manual_brainstorming(self, name):
        session_id, process = self._manual_brainstorming(name)
        process.terminate()
        process.wait(timeout=5)
        brainstorming_lifecycle.reap_children(self.home)
        session = brainstorming_lifecycle.inspect_session(
            self.home, session_id, lambda _record: None
        )
        self.assertEqual(session["process"], "stopped")
        self.assertEqual(session["state"]["status"], "running")
        return session_id

    def _attach_brainstorming_to_run(self, session_id, name):
        status, body = self.request("POST", "/api/runs", {
            "workspace": self.primary,
            "goal": "own the stopped discussion",
            "autostart": False,
            "config": {"docs_dir": "milestones-%s" % name},
        })
        self.assertEqual(status, 201, body)
        entry = registry.get(registry.load(self.home), body["run"]["id"])
        run_state = st.load(entry["state_path"])
        st.current_unit(run_state)["brainstorming_wait"] = {
            "session_id": session_id,
        }
        st.save(entry["state_path"], run_state)
        with brainstorming_lifecycle._locked_registry(self.home):
            document = brainstorming_lifecycle._load_registry(self.home)
            record = brainstorming_lifecycle._find_record(document, session_id)
            record["caller"] = "milestone:%s:skeleton" % name
            brainstorming_lifecycle._save_registry(self.home, document)
        return entry

    def _waiting_manual_brainstorming(self, name):
        session_id, process = self._manual_brainstorming(name, max_rounds=1)
        process.terminate()
        process.wait(timeout=5)
        brainstorming_lifecycle.reap_children(self.home)
        store = brainstorming.SessionStore(
            brainstorming_lifecycle.state_directory(self.home)
        )
        snapshot = store.read(session_id)
        target = brainstorming.make_target_revision(
            True, b"accepted target", 0o644
        )
        for participant in snapshot.state["run_config"]["participants"]:
            snapshot = store.record_completed_turn(
                session_id,
                snapshot.revision,
                participant["id"],
                "Round 1 contribution.",
                target,
            )
        waiting = store.wait_with_ballot(
            session_id,
            snapshot.revision,
            {
                "after_completed_rounds": 1,
                "target_revision": snapshot.state["accepted_target_revision"],
                "votes": [
                    {"participant_id": "lead", "vote": "accept"},
                    {"participant_id": "critic", "vote": "object"},
                ],
                "approved": False,
            },
        )
        self.assertEqual(waiting.state["status"], "waiting")
        return session_id, waiting

    def _attach_direct_task_session(self, task_id, session_id):
        with brainstorming_lifecycle._locked_registry(self.home):
            document = brainstorming_lifecycle._load_registry(self.home)
            record = brainstorming_lifecycle._find_record(
                document, session_id
            )
            record["caller"] = "task:%s" % task_id
            brainstorming_lifecycle._save_registry(self.home, document)

    def test_catalogue_route_reuses_shared_schema(self):
        status, body = self.request("GET", "/api/task-executors")
        self.assertEqual(status, 200)
        self.assertEqual(body, {
            "ok": True, "task_executors": tasks.task_executor_catalogue()
        })
        definition = tasks._TASK_EXECUTOR_BY_ID["brainstorming"][
            "configuration_schema"
        ]["max_rounds"]
        with mock.patch.dict(definition, {"default": 27}):
            body = self.request("GET", "/api/task-executors")[1]
            self.assertEqual(body["task_executors"][1]["configuration_schema"]
                             ["max_rounds"]["default"], 27)
            self.assertEqual(tasks.resolve_configuration("brainstorming")
                             ["max_rounds"], 27)

    def test_creativity_public_order_and_controls(self):
        from orchestrator.tests.test_creativity_task import CreativityTaskTest
        from orchestrator.tests.test_staffing_sessions import session_body
        from orchestrator.tests.test_task_controls_api import HeldHost
        from orchestrator.tests.test_tasks import creativity_configuration, legacy_creativity_configuration

        search = CreativityTaskTest()
        search.setUp()
        self.addCleanup(search.doCleanups)
        self.home, self.primary, self.additional = search.home, search.primary, search.additional
        held = HeldHost(self.home)
        self.start_server(held)
        self.project("orchestrators", self.primary, [access.USER_EMAILS[0]])
        self.project("private", self.directory("private"))
        private_session = staffing.create_session(self.home, session_body(
            work_area={"project": "private", "work_area": "main"},
        ))["id"]
        order = self.order("creativity", request=search.material["objective"],
                           reference_documents=search.references)
        configuration = creativity_configuration(
            order_mode="interchangeable",
            generation_limit=3, max_evaluated_candidates=8,
            rigor={"default": "low", "create_genes": "high", "evaluate_candidates": "medium"},
        )
        order.update(configuration=configuration, staffing_session=search.session, prompt_set="operator")
        search.write_prompt("PUBLIC CREATION PROMPT", "create_genes")
        project_order = dict(order, request=dict(order["request"], reference_documents=[],
                             work_area={"project": "orchestrators", "work_area": "main"}))
        for controls in (
            {"patience_generations": 1}, {"minimum_improvement": 0.05},
            {"max_stagnation_expansions": 1}, {"rigor": {"expand_genes": "high"}},
        ):
            with self.subTest(obsolete_controls=controls):
                code, response = self.request("POST", "/api/tasks", dict(
                    order, configuration=dict(configuration, **controls),
                ))
                self.assertEqual((code, response["error"]), (400, tasks.INVALID_TASK_REQUEST))
                self.assertEqual(held.store.records(), [])
                self.assertEqual(held.started, [])
        for invalid, headers, expected in (
            (dict(order, initial_genes={"search_material": search.material}), None,
             (400, tasks.INVALID_TASK_REQUEST)),
            (dict(order, creativity_semantics="legacy"), None, (400, tasks.INVALID_TASK_REQUEST)),
            (dict(order, configuration={"population_size": 2}), None, (400, tasks.INVALID_TASK_REQUEST)),
            (dict(order, configuration=dict(configuration, mutation_rate=0)), None,
             (400, tasks.INVALID_TASK_REQUEST)),
            (dict(project_order, request=dict(project_order["request"],
                  work_area={"project": "private", "work_area": "main"})), self.member(),
             (403, service.FORBIDDEN)),
            (dict(project_order, staffing_session=private_session), self.member(), (403, service.FORBIDDEN)),
        ):
            code, response = self.request("POST", "/api/tasks", invalid, headers)
            self.assertEqual((code, response["error"]), expected)
            self.assertEqual(held.store.records(), [])
            self.assertEqual(held.started, [])

        code, response = self.request("POST", "/api/tasks", order)
        self.assertEqual(code, 201, response)
        record = response["task"]
        self.assertEqual(record["order"]["creativity_semantics"], "fragments_v3")
        path = "/api/tasks/" + record["id"]
        self.assertEqual(self.request("GET", path)[1]["task"], record)
        self.assertEqual(self.request("GET", "/api/tasks")[1]["tasks"], [record])
        for key in ("request", "context", "reference_documents"):
            self.assertEqual(record["order"]["request"][key], order["request"][key])
        # The order also freezes the default this request left out.
        self.assertEqual(record["order"]["configuration"],
                         dict(configuration, session_mode="persistent"))
        self.assertEqual(record["order"]["prompt_set"], "operator")
        self.assertTrue(self.request("GET", path)[1]["lifecycle"]["can_pause"])
        self.assertEqual(self.request("DELETE", path)[0], 409)
        code, paused = self.request("POST", path + "/pause", {"reason": "Inspect before running"})
        self.assertEqual(code, 200, paused)
        paused = paused["lifecycle"]
        self.assertTrue(paused["can_resume"])
        self.assertEqual(self.request("GET", path)[1]["lifecycle"], paused)
        rows = self.request("GET", "/api/tasks?scope=direct")[1]["rows"]
        self.assertEqual(rows[0]["lifecycle"]["status"], "paused")
        code, refused = self.request("POST", path + "/resume", {"revision": paused["revision"] - 1})
        self.assertEqual(code, 409, refused)
        self.assertTrue(refused["error"])
        self.assertEqual(held.started, [record["id"]])

        # Resume a historical task paused before creation, retaining its obsolete controls.
        legacy = copy.deepcopy(record)
        legacy["order"].pop("creativity_semantics")
        legacy["order"]["configuration"] = legacy_creativity_configuration(**legacy["order"]["configuration"])
        legacy["order"]["configuration"]["rigor"]["expand_genes"] = "high"
        self._age_stored_record(held.store, legacy)
        self.assertEqual(self.request("GET", path)[1]["task"], legacy)
        self.assertEqual(search.calls, [])
        host = search.host()
        self.start_server(host)
        code, resumed = self.request("POST", path + "/resume", {"revision": paused["revision"]})
        self.assertEqual(code, 200, resumed)
        terminal = search._terminal(host, record["id"])
        self.assertEqual(terminal["result"]["status"], "success", terminal)
        self.assertEqual(terminal["order"], legacy["order"])
        self.assertEqual(self.request("GET", path)[1]["task"], terminal)
        self.assertIn("PUBLIC CREATION PROMPT", search.calls[0]["prompt"])
        self.assertIn(order["request"]["request"], search.calls[0]["prompt"])
        self.assertIn(json.dumps(order["request"]["context"]), search.calls[0]["prompt"])
        self.assertIn(json.dumps(search.references), search.calls[0]["prompt"])
        for job, role, rigor in (("create_genes", "plan", "high"),
                                 ("evaluate_candidates", "review", "medium"),
                                 ("expand_genes", "brainstorm", "high")):
            expected = staffing.resolve(self.home, search.session, role=role, index=1, rigor=rigor).answer
            calls = [call for call in search.calls if call["job"] == job]
            self.assertTrue(calls, job)
            for call in calls:
                self.assertEqual((call["family"], call["model"], call["effort"]),
                                 (expected["agent"], expected["model"], expected["effort"]))
        self.assertEqual(staffing.read_session(self.home, search.session)["rigor"], "medium")
        self.assertEqual(self.request("DELETE", path)[0], 200)
        self.assertEqual(self.request("GET", path)[0], 404)
        self.assertFalse(os.path.exists(task_api.creativity_checkpoint_store(self.home, record["id"]).directory))

        self.start_server(held)
        record = self.request("POST", "/api/tasks", order)[1]["task"]
        path = "/api/tasks/" + record["id"]
        self.start_server(host)
        self.assertEqual(self.request("POST", path + "/stop", {})[0], 200)
        cancelled = search._terminal(host, record["id"])
        self.assertEqual(cancelled["result"]["status"], "failure")
        self.assertIn("stopped by", cancelled["result"]["reason"])
        self.assertEqual(self.request("DELETE", path)[0], 200)

        schema = next(entry for entry in self.request("GET", "/api/task-executors")[1]["task_executors"]
                      if entry["id"] == "creativity")["configuration_schema"]
        defaults = {key: definition["default"] for key, definition in schema.items()
                    if "default" in definition}
        omitted = {key: value for key, value in order.items() if key != "configuration"}
        search.material = dict(search.material, dimensions=[
            {"id": dimension["id"], "meaning": dimension["meaning"]}
            for dimension in search.material["dimensions"]
        ], variants=[{"id": "a", "text": "Share"}, {"id": "b", "text": "Exchange"}])
        self.start_server(held)
        for submitted in (omitted, dict(order, configuration={}),
                          dict(order, configuration={"mutation_rate": 0.2}),
                          dict(order, configuration={
                              "population_size": 8,
                              "generation_limit": 10,
                              "evaluation_batch_size": 8,
                          }),
                          dict(order, configuration={"rigor": {"evaluate_candidates": "high"}})):
            with self.subTest(configuration=submitted.get("configuration")):
                code, response = self.request("POST", "/api/tasks", submitted)
                self.assertEqual(code, 201, response)
                record = response["task"]
                expected = dict(defaults, **submitted.get("configuration", {}))
                expected["max_evaluated_candidates"] = expected["population_size"] * expected["generation_limit"]
                self.assertEqual(record["order"]["configuration"], expected)
                self.assertEqual(record["order"]["creativity_semantics"], "fragments_v3")
                host.start(record, search.config)
                path = "/api/tasks/" + record["id"]
                self.assertEqual(self.request("GET", path)[1]["task"]["order"]["configuration"], expected)
                self.assertEqual(search._terminal(host, record["id"])["result"]["status"], "success")
                self.assertEqual(self.request("DELETE", path)[0], 200)

    def creativity_projection_pages(self, *, sparse=False, order_mode="fixed", all_zero=False):
        """Replay owner-produced checkpoints through the ordinary detail route."""
        from orchestrator import kvstore
        from orchestrator.tests.test_creativity_task import CreativityTaskTest, SparseCreativityTaskTest
        from orchestrator.tests.test_task_controls_api import HeldHost

        search = (SparseCreativityTaskTest if sparse else CreativityTaskTest)()
        search.setUp()
        self.addCleanup(search.doCleanups)
        self.home, self.primary, self.additional = search.home, search.primary, search.additional
        if sparse:
            search.material["dimensions"] = [
                {"id": "d%s" % i, "meaning": "<Focus & %s>" % i} for i in range(10)
            ]
            search.material["variants"][0]["text"] = "<Action & 0>"
        record = search.admit(prompt_set="operator", generation_limit=3, max_evaluated_candidates=20,
                              evaluation_batch_size=1, evaluation_concurrency=1 if sparse else 2,
                              order_mode=order_mode)
        checkpoint_store = task_api.creativity_checkpoint_store(self.home, record["id"])
        store = task_api.StandaloneTaskStore(self.home)
        snapshots = {"no_progress": (kvstore.ABSENT, store._read_document(record["id"])[1])}
        put = kvstore.LocalKVClient.put
        switched = threading.Event()

        def capture(client, key, value):
            revision = put(client, key, value)
            if client.directory != checkpoint_store.directory:
                return revision
            progress = value["progress"]
            stages = {
                "genes": value["search_material"] is None,
                "batch": value.get("evaluation", {}).get("accepted_count", 0) > progress["evaluated_candidates"],
                "comparison": progress["generations_completed"] == 1 and progress["pending"] is None,
                "rebaseline": bool(progress["pending"] and progress["pending"]["phase"] == "rebaseline"),
                "expansion": value["job"] == "expand_genes",
                "expanded": progress["expansion_interventions"] > 0,
                "prepared": value["native_result"] is not None,
            }
            for stage, reached in stages.items():
                if reached and stage not in snapshots:
                    snapshots[stage] = (copy.deepcopy(value), store._read_document(record["id"])[1])
            if stages["comparison"] and not switched.is_set():
                switched.set()
                staffing.edit_session(self.home, search.session, {"material": "business"})
            return revision

        assessed = []

        def physical(*args, **kwargs):
            result = search.physical(*args, **kwargs)
            job = search.calls[-1]["job"]
            if job == "create_genes":
                return runners.RunnerResult(result.text, 0, 1.0)  # No provider usage/price.
            reply = json.loads(result.text)
            if job == "compose_candidates":
                for item in reply["compositions"]:
                    item["proposal"] = (
                        '<img src=x onerror="alert(1)"> A useful proposal.\nA second line.'
                    )
                    search.compositions[item["candidate_id"]] = item["proposal"]
                return search.result(reply)
            for item in reply.get("evaluations", []):
                if sparse:
                    valid = not all_zero and not assessed
                    item.update(score=0.9 if valid else 0,
                                constraint_valid=valid,
                                constraint_violations=(
                                    [] if valid else ["__insufficient_detail__"]
                                ))
                    assessed.append(item["candidate_id"])
                item.update(reason="Fits the objective & constraints.",
                            assumptions=["Readers have time.", "Budget holds."])
            return search.result(reply)

        host = search.host(physical)
        make_population = task_api.creativity_search.make_population
        rng = mock.Mock()
        rng.random.side_effect = [1] * 3 + [0] * 7 + [1] * 10
        rng.randrange.side_effect = lambda bound: bound - 1 if bound > 2 else 0

        def population(*args, **kwargs):
            return make_population(*args, **kwargs, **({"rng": rng} if sparse else {}))

        with mock.patch.object(kvstore.LocalKVClient, "put", new=capture), mock.patch.object(
            task_api.creativity_search, "make_population", side_effect=population,
        ):
            host.start(record, search.config)
            terminal = search._terminal(host, record["id"])
        self.assertEqual(terminal["result"]["status"], "success", terminal)
        snapshots["terminal"] = (search.checkpoint(record), store._read_document(record["id"])[1])
        snapshots["paused"] = copy.deepcopy(snapshots["batch" if sparse else "expansion"])
        held = HeldHost(self.home)
        self.start_server(held)
        pages = {}
        calls_before = copy.deepcopy(search.calls)
        for stage, (checkpoint, document) in snapshots.items():
            if checkpoint is kvstore.ABSENT:
                os.unlink(checkpoint_store.path)
            else:
                checkpoint_store.put("checkpoint", checkpoint)
            current, _ = store._read_document(record["id"])
            self.assertTrue(store._store.cas(task_api.task_key(record["id"]), current["revision"], document).ok)
            if stage == "paused":
                with registry.locked(self.home):
                    store.pause_locked(record["id"], "Provider quota <exhausted>", source="error")
            path = "/api/tasks/" + record["id"]
            saved_document = store._read_document(record["id"])
            code, page = self.request("GET", path)
            self.assertEqual(code, 200, page)
            self.assertEqual(self.request("GET", path), (code, page))
            self.assertEqual(checkpoint_store.get("checkpoint"), checkpoint)
            self.assertEqual(store._read_document(record["id"]), saved_document)
            self.assertEqual(page["lifecycle"]["history"], store.lifecycle(record["id"])["history"])
            if "accounting" in page["lifecycle"]:
                self.assertEqual(page["lifecycle"]["accounting"], store.lifecycle(record["id"])["accounting"])
            pages[stage] = page
        self.assertEqual(search.calls, calls_before)
        self.assertEqual(held.started, [])
        return pages, snapshots

    def test_sparse_inspection_projection(self):
        for mode in ("fixed", "interchangeable"):
            for all_zero in (False, True):
                with self.subTest(mode=mode, all_zero=all_zero):
                    pages, snapshots = self.creativity_projection_pages(
                        sparse=True, order_mode=mode, all_zero=all_zero,
                    )
                    self.assertIsNone(pages["no_progress"]["creativity"])
                    self.assertIsNone(pages["genes"]["creativity"]["stop_reason"])
                    self.assertEqual(pages["batch"]["creativity"]["evaluated_candidates"], 1)
                    self.assertEqual(
                        len(pages["batch"]["creativity"]["best_candidates"]),
                        0 if all_zero else 1,
                    )
                    self.assertEqual(pages["paused"]["lifecycle"]["status"], "paused")
                    self.assertIsNone(pages["prepared"]["task"]["result"])
                    for stage, page in pages.items():
                        view, checkpoint = page["creativity"], snapshots[stage][0]
                        if view is None:
                            continue
                        self.assertEqual(view["search_material"], checkpoint["search_material"])
                        for key in ("stop_reason", "generations_completed"):
                            self.assertEqual(view[key], checkpoint["progress"][key])
                        self.assertEqual(view["evaluation_budget"], 20)
                        saved = [(batch, item) for batch in checkpoint.get("evaluation", {}).get("batches", [])
                                 for item in batch["evaluations"]]
                        self.assertEqual(len(view["candidate_evaluations"]), len(saved))
                        self.assertEqual(view["evaluated_candidates"], len(saved))
                        for projected, (batch, item) in zip(view["candidate_evaluations"], saved):
                            self.assertEqual({key: projected[key] for key in item}, item)
                            for key in ("generation", "regime_revision", "call_id", "prompt_path", "regime"):
                                self.assertEqual(projected[key], batch[key])
                            self.assertEqual(projected["current_regime"],
                                             batch["regime_revision"] == checkpoint["evaluation"]["regime_revision"])
                            self.assertEqual(projected["active_count"], len(projected["components"]))
                            self.assertEqual(projected["active_count"] + projected["omitted_count"], 10)
                        best = view["best_candidates"]
                        ranked = sorted(
                            (item for _, item in saved if item["constraint_valid"]),
                            key=lambda item: item["score"], reverse=True,
                        )[:2]
                        self.assertEqual([{key: item[key] for key in ranked[0]} for item in best], ranked)
                        self.assertEqual(view["best_score"], ranked[0]["score"] if ranked else None)
                        self.assertEqual(view["best_candidate_valid"], ranked[0]["constraint_valid"] if ranked else None)
                    view = pages["terminal"]["creativity"]
                    material = view["search_material"]
                    selected_variant = material["variants"][-1]
                    first_generation = sorted(view["candidate_evaluations"][:2], key=lambda item: item["active_count"])
                    for item, active in zip(first_generation, (3, 10)):
                        dimensions = material["dimensions"][:active]
                        if mode == "interchangeable":
                            dimensions.reverse()
                        self.assertEqual(item["components"], [
                            {
                                "dimension_id": dimension["id"],
                                "dimension": dimension["meaning"],
                                "variant_id": selected_variant["id"],
                                "variant": selected_variant["text"],
                            }
                            for dimension in dimensions
                        ])
                    self.assertFalse(view["candidate_evaluations"][0]["current_regime"])
                    self.assertTrue(view["candidate_evaluations"][-1]["current_regime"])
                    if all_zero:
                        self.assertEqual(view["best_candidates"], [])
                        self.assertTrue(all(item["score"] == 0 and not item["constraint_valid"]
                                            for item in view["candidate_evaluations"]))
                    else:
                        self.assertTrue(all(
                            item["constraint_valid"] for item in view["best_candidates"]
                        ))
                    self.assertEqual(view["stop_reason"], "generation_limit")
                    self.assertEqual(view["best_candidates"], pages["terminal"]["task"]["result"]["native_result"]["proposals"])

    def test_creativity_projection_tracks_saved_work(self):
        pages, snapshots = self.creativity_projection_pages()
        self.assertIsNone(pages["no_progress"]["creativity"])
        self.assertIsNone(pages["genes"]["creativity"]["best_score"])
        self.assertEqual(pages["batch"]["creativity"]["evaluated_candidates"], 1)
        self.assertEqual(pages["batch"]["creativity"]["best_candidates"], [])
        for stage, page in pages.items():
            view, checkpoint = page["creativity"], snapshots[stage][0]
            if view is None:
                continue
            for key in ("job", "generation"):
                self.assertEqual(view[key], checkpoint[key])
            for key in ("best_score", "reference_score", "stagnant_generations", "window_complete",
                        "consecutive_expansions", "expansion_interventions", "generations_completed"):
                self.assertEqual(view[key], checkpoint["progress"][key])
            self.assertEqual(view["evaluation_budget"], 20)
            self.assertEqual(view["search_material"], checkpoint["search_material"])
            expected_evaluations = sum(
                len(batch["evaluations"])
                for batch in checkpoint.get("evaluation", {}).get("batches", [])
            )
            self.assertEqual(len(view["candidate_evaluations"]), expected_evaluations)
            for evaluation in view["candidate_evaluations"]:
                self.assertIn("generation", evaluation)
                self.assertIn("regime_revision", evaluation)
                self.assertIn("current_regime", evaluation)
                self.assertEqual(
                    len(evaluation["components"]),
                    len(checkpoint["search_material"]["dimensions"]),
                )
        self.assertEqual(pages["comparison"]["creativity"]["best_score"], 0.4)
        self.assertTrue(pages["comparison"]["creativity"]["best_candidate_valid"])
        self.assertEqual(pages["rebaseline"]["creativity"]["best_candidates"], [])
        self.assertIsNone(pages["rebaseline"]["creativity"]["reference_score"])
        self.assertEqual(pages["expanded"]["creativity"]["expansion_interventions"], 1)
        self.assertEqual(pages["paused"]["lifecycle"]["status"], "paused")
        self.assertTrue(pages["paused"]["lifecycle"]["can_resume"])
        self.assertIsNone(pages["prepared"]["task"]["result"])
        self.assertEqual(pages["prepared"]["lifecycle"]["status"], "running")
        terminal = pages["terminal"]["task"]["result"]
        self.assertEqual(terminal["native_result"], snapshots["prepared"][0]["native_result"])
        self.assertEqual(pages["terminal"]["creativity"]["best_candidates"], terminal["native_result"]["proposals"])
        self.assertTrue(terminal["token_usage_partial"])
        self.assertTrue(terminal["cost_partial"])
        empty = copy.deepcopy(terminal)
        empty["native_result"].update(outcome="no_valid_candidates", proposals=[])
        record = copy.deepcopy(pages["terminal"]["task"])
        record["result"] = empty
        self._age_stored_record(task_api.StandaloneTaskStore(self.home), record)
        self.assertEqual(self.request("GET", "/api/tasks/" + record["id"])[1]["task"]["result"], empty)

    def test_legacy_creativity_record_resumes_with_fixed_order(self):
        from orchestrator.tests.test_creativity_task import CreativityTaskTest

        search = CreativityTaskTest()
        search.setUp()
        self.addCleanup(search.doCleanups)
        self.home, self.primary, self.additional = (
            search.home, search.primary, search.additional
        )
        record = search.admit(
            generation_limit=2,
            max_evaluated_candidates=4,
            evaluation_batch_size=1,
            evaluation_concurrency=1,
            minimum_improvement=0.25, patience_generations=2, max_stagnation_expansions=3,
            rigor={"default": "low", "expand_genes": "high"},
        )
        store = task_api.StandaloneTaskStore(self.home)
        legacy = copy.deepcopy(record)
        self.assertEqual(
            legacy["order"]["configuration"].pop("order_mode"), "fixed"
        )
        self._age_stored_record(store, legacy)

        failed = []

        def interrupt_first_evaluation(*args, **kwargs):
            result = search.physical(*args, **kwargs)
            if search.calls[-1]["job"] == "evaluate_candidates" and not failed:
                failed.append(True)
                raise runners.ProviderResponseError("pause legacy evaluation")
            return result

        host = search.host(interrupt_first_evaluation)
        host.start(record, search.config)
        paused = search._paused(host, record["id"])
        before = search.checkpoint(record)
        self.assertTrue(before["candidates"])
        self.assertTrue(all(
            "__order__" not in genome
            for genome in before["candidates"].values()
        ))
        view = task_api.creativity_view(self.home, store.record(record["id"]))
        self.assertFalse(view["initial_genes_supplied"])
        self.assertEqual(store.record(record["id"])["order"], legacy["order"])

        resumed = search.host()
        resumed.resume(record["id"], search.config, paused["revision"])
        terminal = search._terminal(resumed, record["id"])
        self.assertEqual(terminal["result"]["status"], "success")
        self.assertEqual(terminal["order"], legacy["order"])
        self.assertNotIn("order_mode", terminal["order"]["configuration"])
        checkpoint = search.checkpoint(record)
        self.assertTrue(all(
            "__order__" not in genome
            for genome in checkpoint["candidates"].values()
        ))
        expected_order = [
            dimension["id"] for dimension in search.material["dimensions"]
        ]
        for proposal in terminal["result"]["native_result"]["proposals"]:
            self.assertEqual(
                [component["dimension_id"] for component in proposal["components"]],
                expected_order,
            )
        self.assertEqual(
            [call["job"] for call in search.calls].count("create_genes"), 1
        )

    def test_direct_brainstorming_requires_git_and_service_owns_its_mode(self):
        nonrepo = self.directory("brainstorming-nonrepo")
        order = self.order(
            "brainstorming",
            work_area={
                "workspace_path": nonrepo,
                "primary": nonrepo,
                "additional": [],
            },
        )
        status, body = self.request("POST", "/api/tasks", order)
        self.assertEqual((status, body["error"]), (400, service.PRIMARY_NOT_REPO_ROOT))

        empty = self.directory("brainstorming-empty-repo")
        subprocess.run(["git", "init", "-q", empty], check=True)
        order = self.order(
            "brainstorming",
            work_area={
                "workspace_path": empty,
                "primary": empty,
                "additional": [],
            },
        )
        status, body = self.request("POST", "/api/tasks", order)
        self.assertEqual(
            (status, body["error"]), (400, service.PRIMARY_HAS_NO_COMMIT)
        )

        forced = self.order("brainstorming")
        forced["brainstorming_mode"] = "repository_review"
        status, body = self.request("POST", "/api/tasks", forced)
        self.assertEqual((status, body["error"]), (400, tasks.INVALID_TASK_REQUEST))

    def test_reviewed_task_resolves_before_admission_and_reaches_its_gate(self):
        subprocess.run(["git", "init", "-q", self.primary], check=True)
        config = make_config(docs_dir="docs")
        script = [
            skeleton_script()[0],
            step("review_round", report("review_round")),
            step("review_round", report("review_round")),
        ]
        for call in script:
            call.pop("expect_family", None)
        runner = runners.MockRunner(script)
        host = task_api.DirectTaskHost(
            self.home,
            runner_factory=lambda _config, _workspace: runner,
            poll_interval=0.01,
        )
        self.start_server(host)
        order = self.order("reviewed_task")
        order["configuration"] = {"task_kind": "draft_skeleton"}
        with mock.patch.object(
            service, "_direct_task_config", return_value=config
        ):
            status, body = self.request("POST", "/api/tasks", order)
            self.assertEqual(status, 201, body)
            record = body["task"]
            resolved = record["order"]["configuration"]
            self.assertEqual(resolved["review_breadth"], "double")
            self.assertEqual(
                resolved["producer"]["task_executor"], "agent_call"
            )
            terminal = self.wait_record(record["id"])

        result = terminal["result"]
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(
            set(result["native_result"]),
            {"production_result", "review_evidence", "gate_commit"},
        )
        lifecycle = st.load(
            task_api.reviewed_state_path(self.home, record["id"])
        )
        self.assertEqual(tasks.task_records(lifecycle), [])
        subject = subprocess.run(
            ["git", "log", "-1", "--format=%s"],
            cwd=self.primary, check=True, capture_output=True, text=True,
        ).stdout.strip()
        self.assertEqual(subject, "Complete reviewed task %s" % record["id"])

    def test_direct_reviewed_and_deep_bind_prompt_and_strategy_once(self):
        for executor, configuration in (
            ("reviewed_task", {"task_kind": "draft_skeleton"}),
            ("deep_task", {}),
        ):
            with self.subTest(executor=executor):
                order = self.order(executor)
                order["configuration"] = configuration
                order["profile"] = "light"
                order["prompt_set"] = "literature"
                with mock.patch.object(
                    service.profiles,
                    "resolve",
                    wraps=profiles.resolve,
                ) as resolved:
                    status, body = self.request("POST", "/api/tasks", order)
                self.assertEqual(status, 201, body)
                resolved.assert_called_once_with(self.home, "light")
                record = body["task"]
                self.assertEqual(record["order"]["prompt_set"], "literature")
                snapshot = record["order"]["strategy_profile"]
                self.assertEqual(snapshot["ref"]["name"], "light")
                profiles.verify_retained(snapshot["ref"], snapshot["profile"])
                policies = (
                    [record["order"]["configuration"]]
                    if executor == "reviewed_task"
                    else list(record["order"]["configuration"].values())
                )
                self.assertTrue(all(
                    policy["p3_defer_max_risk"] == "medium"
                    for policy in policies
                ))
                self.assertTrue(all(
                    policy["review_breadth"] == "single"
                    for policy in policies
                ))

                if executor == "reviewed_task":
                    path = task_api.ensure_reviewed_state(
                        self.home, record, make_config(docs_dir="docs")
                    )
                    lifecycle = st.load(path)
                    self.assertEqual(lifecycle["prompt_set"], "literature")
                    self.assertEqual(
                        lifecycle["config"]["profile_ref"], snapshot["ref"]
                    )
                    self.assertEqual(
                        lifecycle["config"]["profile"], snapshot["profile"]
                    )
                    self.assertTrue(interpreter.reform_active(lifecycle))

    def test_direct_reviewed_binding_defaults_and_service_owned_snapshot(self):
        plain = self.order("reviewed_task")
        plain["configuration"] = {"task_kind": "draft_skeleton"}
        status, body = self.request("POST", "/api/tasks", plain)
        self.assertEqual(status, 201, body)
        stored = body["task"]["order"]
        self.assertEqual(stored["prompt_set"], "default")
        self.assertNotIn("strategy_profile", stored)

        snapshot = {
            "ref": {"name": "fake", "version": 1, "hash": "0" * 64},
            "profile": {"compat": True},
        }
        refused = self.order("deep_task")
        refused["strategy_profile"] = snapshot
        status, body = self.request("POST", "/api/tasks", refused)
        self.assertEqual(
            (status, body["error"]), (400, tasks.INVALID_TASK_REQUEST)
        )
        for executor, profile in (("agent_call", "light"), ("deep_task", None)):
            invalid = self.order(executor)
            invalid["profile"] = profile
            status, body = self.request("POST", "/api/tasks", invalid)
            self.assertEqual(
                (status, body["error"]), (400, tasks.INVALID_TASK_REQUEST)
            )

    def test_direct_order_resolves_access_before_admission(self):
        self.project("mine", self.primary, [access.USER_EMAILS[0]])
        other = self.directory("other-primary")
        self.project("other", other)
        member = self.member()
        project_order = self.order(work_area={"project": "mine", "work_area": "main"})
        status, body = self.request("POST", "/api/tasks", project_order, member)
        self.assertEqual(status, 201, body)
        frozen = body["task"]["order"]["request"]["work_area"]
        self.assertEqual(frozen["project"], "mine")
        self.assertEqual(frozen["primary"]["path"], self.primary)

        additional_ref = self.order(reference_documents=[
            os.path.join(self.additional, "missing.md")
        ])
        self.assertEqual(self.request("POST", "/api/tasks", additional_ref)[0], 201)
        before = len(task_api.StandaloneTaskStore(self.home).records())
        refusals = (
            (400, tasks.INVALID_TASK_REQUEST, self.order(
                reference_documents=[os.path.join(self.outside, "secret.md")]
            ), None),
            (400, tasks.INVALID_TASK_REQUEST, self.order(
                reference_documents=["bad\x00reference"]
            ), None),
            (400, tasks.INVALID_TASK_REQUEST, self.order(
                reference_documents=["bad" + chr(0xD800)]
            ), None),
            (400, tasks.INVALID_TASK_REQUEST, self.order(
                output_directory=self.additional
            ), None),
            (400, tasks.INVALID_TASK_REQUEST, self.order(
                output_directory="bad\x00destination"
            ), None),
            (400, tasks.INVALID_TASK_REQUEST, self.order(
                output_directory="bad" + chr(0xD800)
            ), None),
            (400, tasks.INVALID_TASK_REQUEST, self.order(
                request="bad" + chr(0xD800)
            ), None),
            (400, tasks.INVALID_TASK_REQUEST, self.order(
                context={"nested": ["bad" + chr(0xDFFF)]}
            ), None),
            (400, tasks.UNKNOWN_TASK_EXECUTOR, self.order("other"), None),
            (400, tasks.INVALID_TASK_REQUEST, {**project_order, "extra": True}, member),
            (400, tasks.INVALID_TASK_REQUEST, self.order(work_area={
                "project": "mine", "work_area": "main", "extra": True,
            }), member),
            (403, service.FORBIDDEN, self.order(), member),
            (403, service.FORBIDDEN, self.order(
                work_area={"project": "other", "work_area": "main"}
            ), member),
            (404, "unknown_work_area", self.order(
                work_area={"project": "mine", "work_area": "missing"}
            ), member),
        )
        for expected_status, error, order, headers in refusals:
            with self.subTest(error=error):
                status, body = self.request("POST", "/api/tasks", order, headers)
                self.assertEqual((status, body["error"]), (expected_status, error))
                self.assertEqual(
                    len(task_api.StandaloneTaskStore(self.home).records()), before
                )
        status, body = self.request("POST", "/api/tasks", raw=b"not-json")
        self.assertEqual((status, body["error"]), (400, tasks.INVALID_TASK_REQUEST))

    def test_post_returns_durable_open_task_before_completion(self):
        entered, release = threading.Event(), threading.Event()

        class Runner:
            def call(_self, *_args, **_kwargs):
                entered.set()
                release.wait(5)
                return runners.RunnerResult("done", 0, 0.1)

        host = task_api.DirectTaskHost(
            self.home, runner_factory=lambda _config, _workspace: Runner()
        )
        self.start_server(host)
        status, body = self.request("POST", "/api/tasks", self.order())
        record = body["task"]
        self.assertEqual(status, 201)
        self.assertIsNone(record["result"])
        self.assertTrue(entered.wait(2))
        self.assertEqual(task_api.StandaloneTaskStore(self.home).record(
            record["id"]
        ), record)
        self.start_server(NoopHost())
        self.assertEqual(self.request("GET", "/api/tasks/%s" % record["id"])[1]
                         ["task"], record)
        release.set()
        self.assertEqual(self.wait_record(record["id"])["result"]["status"], "success")

    def test_direct_reviewed_detail_survives_missing_or_corrupt_activity(self):
        order = self.order("reviewed_task")
        order["configuration"] = tasks.resolve_reviewed_task_configuration(
            {"task_kind": contracts.KIND_IMPLEMENT}, defaults={}
        )
        record = task_api.StandaloneTaskStore(self.home).admit(
            order, {}, self.primary
        )

        for corrupt in (False, True):
            if corrupt:
                path = task_api.reviewed_state_path(self.home, record["id"])
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write("{not-json")
            status, body = self.request(
                "GET", "/api/tasks/%s" % record["id"]
            )
            self.assertEqual(status, 200, body)
            self.assertEqual(body["task"], record)
            self.assertEqual(body["reviewed_task"]["task_kind"], "implement")
            self.assertIsNone(body["reviewed_task"]["activity"])

    def test_direct_worker_preserves_raw_request_result_and_accounting(self):
        release = threading.Event()
        seen = []
        fail = []
        raw = '{"status":"need_rethink","artifact":"do-not-parse"}'

        class Runner:
            def call(_self, family, prompt, workspace, model=None, effort=None,
                     **_kwargs):
                seen.append((family, prompt, workspace, model, effort))
                if fail:
                    raise runners.ProviderResponseError(
                        "provider unavailable", raw_texts=["partial evidence"]
                    )
                return runners.RunnerResult(
                    raw, 0, 2.0,
                    token_usage={
                        "input_tokens": 10, "cached_input_tokens": 2,
                        "output_tokens": 5, "reasoning_output_tokens": 1,
                        "total_tokens": 15,
                    },
                    cost_payloads=[{"total_cost_usd": 0.25}],
                )

        host = task_api.DirectTaskHost(
            self.home, runner_factory=lambda _config, _workspace: Runner()
        )
        self.start_server(host)
        old = service.driver.load_config(None)
        old["families_order"] = ["codex"]
        new = service.driver.load_config(None)
        new["families_order"] = ["claude"]
        new["model_defaults"]["claude"] = {"model": "actual", "effort": "high"}
        new["billing"]["claude"] = "api"
        calls = []

        def config(_home, _project=None):
            calls.append(True)
            if len(calls) == 1:
                return copy.deepcopy(old)
            release.wait(5)
            return copy.deepcopy(new)

        with mock.patch.object(service, "_direct_task_config", side_effect=config):
            body = self.request("POST", "/api/tasks", self.order())[1]
            # Order bookkeeping, taken from the machine as it was at
            # admission. It selects nothing: the call below runs on a
            # different family entirely.
            self.assertEqual(
                body["task"]["resolved_staffing"]["agent_call"]["agent"],
                "codex",
            )
            release.set()
            record = self.wait_record(body["task"]["id"])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][1], "Do exactly the caller-authored work.")
        self.assertEqual(record["result"]["native_result"], raw)
        self.assertEqual(record["result"]["cost"], {"api_usd": 0.25, "real_usd": 0.25})
        marker = task_api.read_worker_marker(self.home, record["id"])
        # The router answered for the machine the call actually ran on, and
        # the marker records that answer — not the configured seat defaults
        # the order was admitted beside.
        answer = staffing.resolve(
            self.home, None, "implement", families=["claude"]
        ).answer
        self.assertEqual(
            (marker["family"], marker["model"], marker["effort"]),
            (answer["agent"], answer["model"], answer["effort"]),
        )
        self.assertEqual(marker["family"], "claude")
        self.assertNotEqual((marker["model"], marker["effort"]),
                            ("actual", "high"))
        self.assertEqual(seen[0][0], marker["family"])
        self.assertEqual(seen[0][3:], (marker["model"], marker["effort"]))
        self.assertEqual(marker["task_id"], record["id"])
        fail.append(True)
        failed_id = self.request("POST", "/api/tasks", self.order())[1]["task"]["id"]
        paused = self.wait_lifecycle(failed_id, "paused")
        self.assertIsNone(task_api.StandaloneTaskStore(self.home).record(failed_id)["result"])
        self.assertEqual(paused["source"], "error")
        failure = paused["history"][-1]["attempt"]
        self.assertEqual((failure["status"], failure["native_result"]),
                         ("failure", "partial evidence"))
        self.assertTrue(failure["token_usage_partial"])
        self.assertTrue(failure["cost_partial"])

    def test_retired_executor_is_refused_on_write_and_read_from_storage(self):
        """The rename is one-way: refused as new input, still run from disk."""
        store = task_api.StandaloneTaskStore(self.home)
        status, refused = self.request(
            "POST", "/api/tasks", self.order("worker")
        )
        self.assertEqual(
            (status, refused["error"]), (400, tasks.UNKNOWN_TASK_EXECUTOR)
        )
        self.assertEqual(store.records(), [])

        admitted = self.request("POST", "/api/tasks", self.order())[1]["task"]
        self.assertEqual(admitted["order"]["task_executor"], "agent_call")

        # Age the stored record into the shape every pre-rename order has.
        aged = store.records()
        aged[0]["order"]["task_executor"] = "worker"
        aged[0]["resolved_staffing"] = {
            "worker": aged[0]["resolved_staffing"]["agent_call"]
        }
        self._age_stored_record(store, aged[0])

        prompts = []

        class Runner:
            def call(_self, _family, prompt, _workspace, model=None,
                     effort=None, **_kwargs):
                prompts.append(prompt)
                return runners.RunnerResult("native text", 0, 1.0)

        host = task_api.DirectTaskHost(
            self.home, runner_factory=lambda _config, _workspace: Runner()
        )
        host.start(
            store.record(admitted["id"]),
            lambda: service.driver.load_config(None),
        )
        record = self.wait_record(admitted["id"])
        self.assertEqual(record["result"]["status"], "success", record["result"])
        self.assertEqual(record["result"]["native_result"], "native text")
        self.assertEqual(prompts, ["Do exactly the caller-authored work."])
        # Routing the retired order neither raised nor rewrote its bytes.
        self.assertEqual(record["order"]["task_executor"], "worker")
        self.assertEqual(list(record["resolved_staffing"]), ["worker"])

    def test_task_reads_name_a_stored_retired_executor_as_agent_call(self):
        """Every task read projects the current id; stored bytes keep theirs."""
        direct = self.request("POST", "/api/tasks", self.order())[1]["task"]
        store = task_api.StandaloneTaskStore(self.home)
        aged = store.records()
        aged[0]["order"]["task_executor"] = "worker"
        self._age_stored_record(store, aged[0])

        state_path = os.path.join(self.tmp.name, "aged-state.json")
        state = st.new_state("aged", self.primary, {})
        milestone = tasks.admit_task(
            state,
            direct["order"],
            {"agent_call": {"agent": "codex"}},
            self.primary,
        )
        state["tasks"][0]["order"]["task_executor"] = "worker"
        st.save_new(state_path, state)
        registry.add(self.home, registry.new_entry(
            "aged", "aged", self.primary, state_path,
        ))
        with open(state_path, "rb") as handle:
            state_before = handle.read()
        with open(task_api.records_path(self.home), "rb") as handle:
            records_before = handle.read()

        listed = {
            row["id"]: row["order"]["task_executor"]
            for row in self.request("GET", "/api/tasks")[1]["tasks"]
        }
        self.assertEqual(listed, {
            direct["id"]: "agent_call", milestone["id"]: "agent_call",
        })
        self.assertEqual(
            [
                row["order"]["task_executor"]
                for row in self.request(
                    "GET", "/api/tasks?run_id=aged"
                )[1]["tasks"]
            ],
            ["agent_call"],
        )
        for path in (
            "/api/tasks/%s" % direct["id"],
            "/api/tasks/%s" % milestone["id"],
            "/api/tasks/%s?run_id=aged" % milestone["id"],
        ):
            self.assertEqual(
                self.request("GET", path)[1]["task"]["order"]["task_executor"],
                "agent_call",
                path,
            )

        with open(state_path, "rb") as handle:
            self.assertEqual(handle.read(), state_before)
        with open(task_api.records_path(self.home), "rb") as handle:
            self.assertEqual(handle.read(), records_before)
        self.assertEqual(
            store.records()[0]["order"]["task_executor"], "worker"
        )

    def test_worker_marker_completion_failure_keeps_native_success(self):
        class Runner:
            def call(_self, *_args, **_kwargs):
                return runners.RunnerResult("completed work", 0, 0.1)

        host = task_api.DirectTaskHost(
            self.home, runner_factory=lambda _config, _workspace: Runner()
        )
        self.start_server(host)
        write_marker = task_api._write_worker_marker

        def fail_completion(home, task_id, marker):
            if marker.get("completed"):
                raise OSError("terminal marker unavailable")
            return write_marker(home, task_id, marker)

        with mock.patch.object(
            task_api, "_write_worker_marker", side_effect=fail_completion
        ):
            record = self.request("POST", "/api/tasks", self.order())[1]["task"]
            terminal = self.wait_record(record["id"])

        self.assertEqual(terminal["result"]["status"], "success")
        self.assertEqual(terminal["result"]["native_result"], "completed work")
        marker = task_api.read_worker_marker(self.home, record["id"])
        self.assertNotIn("completed", marker)

    def test_malformed_billing_configuration_keeps_cost_partial(self):
        class Runner:
            def call(_self, *_args, **_kwargs):
                return runners.RunnerResult(
                    "completed work",
                    0,
                    0.1,
                    cost_payloads=[{"total_cost_usd": 0.25}],
                )

        config = service.driver.load_config(None)
        config["billing"] = "api"
        host = task_api.DirectTaskHost(
            self.home, runner_factory=lambda _config, _workspace: Runner()
        )
        self.start_server(host)

        with mock.patch.object(
            service, "_direct_task_config", return_value=config
        ):
            task_id = self.request("POST", "/api/tasks", self.order())[1][
                "task"
            ]["id"]
            result = self.wait_record(task_id)["result"]

        self.assertEqual(result["status"], "success")
        self.assertIsNone(result["cost"])
        self.assertTrue(result["cost_partial"])
        marker = task_api.read_worker_marker(self.home, task_id)
        self.assertIsNone(marker["cost"])
        self.assertTrue(marker["cost_partial"])

    def test_direct_brainstorming_freezes_and_runs_static_order(self):
        finish_started, finish_release = threading.Event(), threading.Event()
        pins = {"dispatch_authority": "static", "participants": [{"id": "lead"}]}
        captured = []

        def start(state, task_id, config, home, **options):
            captured.append(
                (tasks.task_record(state, task_id), config, home, options)
            )
            return {
                "id": "session-one",
                "state": {
                    "status": "success",
                    "request": {
                        "context": {"source_payload": {"session_charge": {
                            "repository": {
                                "mode": "standalone_task",
                                "pre_session_commit": "0" * 40,
                            }
                        }}},
                    },
                },
            }

        def finish(state, task_id, _home, _session_id, apply_effects):
            finish_started.set()
            finish_release.wait(5)
            self.assertIsNone(apply_effects)
            return tasks.record_task_result(state, task_id, {
                "status": "success", "duration_s": 1.0,
                "token_usage": None, "token_usage_partial": True,
                "cost": None, "cost_partial": True,
                "native_result": {"agreement": "kept opaque"},
            })

        host = task_api.DirectTaskHost(self.home, poll_interval=0.01)
        self.start_server(host)
        order = self.order("brainstorming")
        order["configuration"] = {"max_rounds": 24, "closure_policy": "majority"}
        order["prompt_set"] = "operator"
        with mock.patch.object(brainstorming_tasks, "resolve_staffing", return_value=pins), \
                mock.patch.object(brainstorming_tasks, "start_task", side_effect=start), \
                mock.patch.object(brainstorming_tasks, "finish_task", side_effect=finish), \
                mock.patch.object(
                    brainstorming_tasks,
                    "apply_agreed_effects",
                    side_effect=AssertionError("repository work must not rerun"),
                ):
            status, body = self.request("POST", "/api/tasks", order)
            self.assertEqual(status, 201)
            task_id = body["task"]["id"]
            self.assertEqual(body["task"]["order"]["configuration"],
                             {"max_rounds": 24, "closure_policy": "majority",
                              "pause_after_round": False})
            self.assertEqual(body["task"]["order"]["prompt_set"], "operator")
            self.assertEqual(
                body["task"]["order"]["brainstorming_mode"],
                "repository_review",
            )
            self.assertEqual(body["task"]["resolved_staffing"], pins)
            self.assertTrue(finish_started.wait(2))
            self.assertIsNone(task_api.StandaloneTaskStore(self.home).record(task_id)
                              ["result"])
            finish_release.set()
            self.assertEqual(self.wait_record(task_id)["result"]["native_result"],
                             {"agreement": "kept opaque"})
        # The direct host carries a standalone order's staffing selection —
        # the router holding no session of its own — into every launch. A
        # stored static authority is unmoved by it and keeps its own pins.
        self.assertEqual(
            [options for _record, _config, _home, options in captured],
            [{"staffing_selection": brainstorming_tasks.standalone_staffing()}],
        )
        before = len(task_api.StandaloneTaskStore(self.home).records())
        unavailable = tasks.TaskRequestError(tasks.TASK_UNAVAILABLE, "no seats")
        with mock.patch.object(brainstorming_tasks, "resolve_staffing",
                               side_effect=unavailable):
            status, body = self.request("POST", "/api/tasks", self.order("brainstorming"))
        self.assertEqual((status, body["error"]), (503, tasks.TASK_UNAVAILABLE))
        self.assertEqual(len(task_api.StandaloneTaskStore(self.home).records()), before)

    def test_malformed_standing_config_refuses_no_standalone_order(self):
        # Exercise admission bookkeeping with a fixed fixture; this test is
        # independent of the models currently selected for real execution.
        base_config = {
            "families_order": ["codex"],
            "model_defaults": {
                "codex": {"model": "fixture-admission-model", "effort": "high"},
            },
            "commands": {"codex": ["codex", "exec", "--model", "{model}"]},
            "timeouts": {},
        }
        malformed_defaults = copy.deepcopy(base_config)
        malformed_defaults["model_defaults"] = True
        malformed_families = copy.deepcopy(base_config)
        malformed_families["families_order"] = "codex"
        malformed_command = copy.deepcopy(base_config)
        malformed_command["commands"]["codex"].append(
            {"{model}": "not an argv string"}
        )
        malformed_timeouts = copy.deepcopy(base_config)
        malformed_timeouts["timeouts"] = True

        # An agent call reads none of this at admission any more either.
        # Its one call is staffed by the router immediately before it is
        # made, so the standing families, the runtime defaults and the
        # command templates decide nothing here; the snapshot beside the
        # order is bookkeeping, and a configuration it cannot read yields
        # no snapshot rather than refusing an order it does not staff.
        for config, snapshot in (
            (malformed_defaults, {}),
            (malformed_families, {}),
            (malformed_command, {"agent_call": {
                "agent": "codex", "model": "fixture-admission-model", "effort": "high",
            }}),
        ):
            with self.subTest(executor="agent_call", config=config):
                admitted = len(
                    task_api.StandaloneTaskStore(self.home).records()
                )
                with mock.patch.object(
                    service, "_direct_task_config", return_value=config
                ):
                    status, body = self.request(
                        "POST", "/api/tasks", self.order("agent_call")
                    )
                self.assertEqual(status, 201, body)
                self.assertEqual(
                    body["task"]["resolved_staffing"], snapshot
                )
                self.assertEqual(
                    len(task_api.StandaloneTaskStore(self.home).records()),
                    admitted + 1,
                )

        # A Brainstorming order reads none of this at admission any more.
        # Its seats are staffed by the router immediately before every
        # call, so the standing rotation, the runtime defaults and the
        # command templates decide nothing here and cannot refuse the
        # order; the record it admits names the router and freezes no seat.
        for config in (
            malformed_defaults, malformed_command, malformed_timeouts,
        ):
            with self.subTest(executor="brainstorming", config=config):
                admitted = len(task_api.StandaloneTaskStore(self.home).records())
                with mock.patch.object(
                    service, "_direct_task_config", return_value=config
                ):
                    status, body = self.request(
                        "POST", "/api/tasks", self.order("brainstorming")
                    )
                self.assertEqual(status, 201, body)
                staffing = body["task"]["resolved_staffing"]
                self.assertEqual(
                    staffing["dispatch_authority"], "current_profile"
                )
                for seat in staffing["participants"]:
                    for field in ("model_family", "model", "effort"):
                        self.assertNotIn(field, seat)
                self.assertEqual(
                    len(task_api.StandaloneTaskStore(self.home).records()),
                    admitted + 1,
                )

    def test_static_recovery_inspects_owned_session_before_current_config(self):
        pins = {
            "dispatch_authority": "static",
            "participants": [{"id": "lead"}],
        }
        with mock.patch.object(
            brainstorming_tasks, "resolve_staffing", return_value=pins
        ):
            record = self.request(
                "POST", "/api/tasks", self.order("brainstorming")
            )[1]["task"]

        native = {"outcome": "failure", "reason": "session refused"}
        usage = {
            "input_tokens": 6,
            "cached_input_tokens": 1,
            "output_tokens": 4,
            "reasoning_output_tokens": 2,
            "total_tokens": 10,
        }
        projection = {
            "id": "owned-static-session",
            "caller": "task:" + record["id"],
            "process": "stopped",
            "state": {"status": "failure", "result": native},
            "work_duration_s": 7.0,
            "work_token_usage": usage,
            "work_token_usage_partial": False,
            "work_cost": {"api_usd": 0.7, "real_usd": 0.2},
            "work_cost_partial": False,
        }

        def inspect(_home, _session_id, authorize):
            authorize({"caller": projection["caller"]})
            return copy.deepcopy(projection)

        host = task_api.DirectTaskHost(self.home, poll_interval=0.01)
        with mock.patch.object(
            brainstorming_tasks.lifecycle,
            "list_sessions",
            return_value=[{"id": projection["id"]}],
        ), mock.patch.object(
            brainstorming_tasks.lifecycle,
            "inspect_session",
            side_effect=inspect,
        ):
            host._run_brainstorming(
                record,
                mock.Mock(side_effect=RuntimeError("configuration unavailable")),
            )

        result = task_api.StandaloneTaskStore(self.home).record(
            record["id"]
        )["result"]
        self.assertEqual(result["status"], "failure")
        self.assertEqual(result["reason"], native["reason"])
        self.assertEqual(result["duration_s"], 7.0)
        self.assertEqual(result["token_usage"], usage)
        self.assertEqual(result["cost"], {"api_usd": 0.7, "real_usd": 0.2})
        self.assertEqual(result["native_result"], native)

    def test_recovered_terminal_result_cannot_overwrite_accepted_stop(self):
        store = task_api.StandaloneTaskStore(self.home)
        record = store.admit(
            self.order("brainstorming"),
            {"dispatch_authority": "static", "participants": []},
            self.primary,
        )
        discovered = threading.Event()
        release = threading.Event()

        def recover_terminal(state, task_id, *_args, **_kwargs):
            tasks.record_task_result(state, task_id, {
                "status": "success",
                "duration_s": 3.0,
                "token_usage": None,
                "token_usage_partial": True,
                "cost": None,
                "cost_partial": True,
                "native_result": {
                    "outcome": "success",
                    "session_id": "recovered-terminal-session",
                },
            })
            discovered.set()
            release.wait(2)
            return None

        host = task_api.DirectTaskHost(
            self.home, store=store, poll_interval=0.001
        )
        with mock.patch.object(
            brainstorming_tasks, "start_task", side_effect=recover_terminal
        ):
            thread = host.start(record, lambda: {})
            self.assertTrue(discovered.wait(2))
            self.assertTrue(host.stop(record["id"], "stopped during recovery"))
            release.set()
            terminal = self.wait_record(record["id"])
            thread.join(timeout=2)

        self.assertEqual(terminal["result"]["status"], "failure")
        self.assertEqual(
            terminal["result"]["reason"], "stopped during recovery"
        )
        self.assertEqual(
            terminal["result"]["native_result"]["session_id"],
            "recovered-terminal-session",
        )
        self.assertFalse(thread.is_alive())

    def test_missing_open_task_workspace_does_not_abort_service_startup(self):
        pins = {
            "dispatch_authority": "static",
            "participants": [{"id": "lead"}],
        }
        with mock.patch.object(
            brainstorming_tasks, "resolve_staffing", return_value=pins
        ):
            record = self.request(
                "POST", "/api/tasks", self.order("brainstorming")
            )[1]["task"]
        shutil.rmtree(self.primary)

        server = service.make_server(self.home, 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = "http://127.0.0.1:%d/api/tasks/%s" % (
                server.server_address[1], record["id"]
            )
            with urllib.request.urlopen(url, timeout=5) as response:
                body = json.loads(response.read().decode("utf-8"))
            self.assertEqual(response.status, 200)
            self.assertEqual(body["task"]["id"], record["id"])
            self.assertIsNone(body["task"]["result"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_service_restart_adopts_brainstorming_but_reviewed_requires_resume(self):
        pins = {
            "dispatch_authority": "static",
            "participants": [{"id": "lead"}],
        }
        with mock.patch.object(
            brainstorming_tasks, "resolve_staffing", return_value=pins
        ):
            record = self.request(
                "POST", "/api/tasks", self.order("brainstorming")
            )[1]["task"]

        reviewed_primary = self.directory("restart-reviewed-primary")
        subprocess.run(["git", "init", "-q", reviewed_primary], check=True)
        reviewed_order = self.order("reviewed_task", work_area={
            "workspace_path": reviewed_primary,
            "primary": reviewed_primary,
            "additional": [],
        })
        reviewed_order["configuration"] = {"task_kind": "draft_skeleton"}
        reviewed = self.request(
            "POST", "/api/tasks", reviewed_order
        )[1]["task"]

        restarted_host = task_api.DirectTaskHost(self.home)
        resolved = {}
        direct_config = {"restart_config": "direct"}
        reviewed_config = {"restart_config": "reviewed"}

        def capture_start(current, config_resolver):
            resolved[current["id"]] = config_resolver()
            return object()

        with mock.patch.object(
            restarted_host, "start", side_effect=capture_start
        ), mock.patch.object(
            restarted_host,
            "adopt_open_tasks",
            wraps=restarted_host.adopt_open_tasks,
        ) as adoption, mock.patch.object(
            service.task_api, "DirectTaskHost", return_value=restarted_host
        ), mock.patch.object(
            service, "_direct_task_config", return_value=direct_config
        ) as direct_resolver, mock.patch.object(
            service, "_reviewed_task_config", return_value=reviewed_config
        ) as reviewed_resolver:
            server = service.make_server(self.home, 0)
            self.assertEqual(resolved, {record["id"]: direct_config})
            reviewed_resolver.assert_not_called()
            store = task_api.StandaloneTaskStore(self.home)
            paused = store.lifecycle(reviewed["id"])
            self.assertEqual(paused["status"], "paused")
            self.assertEqual(paused["source"], "interrupted")
            resumed = service.control_task(
                self.home, {"admin": True}, reviewed["id"], "resume",
                {"revision": paused["revision"]}, restarted_host,
            )
            self.assertEqual(resumed["lifecycle"]["status"], "running")
        try:
            adoption.assert_called_once()
            self.assertEqual(resolved, {
                record["id"]: direct_config,
                reviewed["id"]: reviewed_config,
            })
            direct_resolver.assert_called_once_with(self.home, None)
            reviewed_resolver.assert_called_once_with(self.home, None)
            store = task_api.StandaloneTaskStore(self.home)
            self.assertIsNone(store.record(record["id"])["result"])
            self.assertIsNone(store.record(reviewed["id"])["result"])
        finally:
            server.server_close()

    def test_standalone_brainstorming_session_restart_uses_durable_task(self):
        host = NoopHost()
        self.start_server(host)
        pins = {
            "dispatch_authority": "static",
            "participants": [{"id": "lead"}],
        }
        with mock.patch.object(
            brainstorming_tasks, "resolve_staffing", return_value=pins
        ):
            record = self.request(
                "POST", "/api/tasks", self.order("brainstorming")
            )[1]["task"]

        session_id = "standalone-session"
        session_record = {
            "id": session_id,
            "caller": "task:%s" % record["id"],
            "project": None,
            "execution_context": {"workspace_path": self.primary},
        }
        projection = {
            "id": session_id,
            "process": "running",
            "state": {"status": "running"},
        }
        captured = []

        def restart(state, task_id, config, home, session_id=None, **options):
            captured.append(
                (state, task_id, config, home, session_id, options)
            )
            return projection

        with mock.patch.object(
            service.brainstorming_lifecycle,
            "_record_by_id",
            return_value=session_record,
        ), mock.patch.object(
            service.brainstorming_lifecycle,
            "inspect_session",
            return_value={"state": {"status": "running"}, "process": "stopped"},
        ), mock.patch.object(
            brainstorming_tasks, "start_task", side_effect=restart
        ):
            status, body = self.request(
                "POST",
                "/api/brainstorming/sessions/%s/start" % session_id,
                {},
            )

        self.assertEqual((status, body["session"]), (200, projection))
        self.assertEqual(len(captured), 1)
        state, task_id, config, home, attached_session, options = captured[0]
        self.assertEqual(tasks.task_record(state, task_id), record)
        self.assertEqual((config, home, attached_session), ({}, self.home, session_id))
        # A standalone restart carries the same selection its admission did.
        self.assertEqual(
            options,
            {"staffing_selection": brainstorming_tasks.standalone_staffing(),
             "resume_round_pause": True},
        )
        self.assertEqual(host.started, [record["id"], record["id"]])

    def test_terminal_standalone_session_restart_completes_open_task(self):
        admission_host = NoopHost()
        self.start_server(admission_host)
        pins = {
            "dispatch_authority": "static",
            "participants": [{"id": "lead"}],
        }
        with mock.patch.object(
            brainstorming_tasks, "resolve_staffing", return_value=pins
        ):
            record = self.request(
                "POST", "/api/tasks", self.order("brainstorming")
            )[1]["task"]

        session_id = "terminal-standalone-session"
        session_record = {
            "id": session_id,
            "caller": "task:%s" % record["id"],
            "project": None,
            "execution_context": {"workspace_path": self.primary},
        }
        projection = {
            "id": session_id,
            "process": "stopped",
            "state": {"status": "success"},
        }
        terminal_result = {
            "status": "success",
            "duration_s": 1.0,
            "token_usage": None,
            "token_usage_partial": True,
            "cost": None,
            "cost_partial": True,
            "native_result": {"agreement": "kept opaque"},
        }

        def finish(state, task_id, *_args, **_kwargs):
            return tasks.record_task_result(state, task_id, terminal_result)

        host = task_api.DirectTaskHost(self.home, poll_interval=0.01)
        self.start_server(host)
        with mock.patch.object(
            service.brainstorming_lifecycle,
            "_record_by_id",
            return_value=session_record,
        ), mock.patch.object(
            service.brainstorming_lifecycle,
            "inspect_session",
            return_value=projection,
        ), mock.patch.object(
            brainstorming_tasks, "start_task", return_value=projection
        ) as started, mock.patch.object(
            brainstorming_tasks, "finish_task", side_effect=finish
        ):
            with service._git_sync_lease(self.home, self.primary):
                status, body = self.request(
                    "POST",
                    "/api/brainstorming/sessions/%s/start" % session_id,
                    {},
                )
            self.assertEqual(
                (status, body["error"]), (409, service.WORK_AREA_BUSY)
            )
            self.assertEqual(started.call_count, 0)
            self.assertIsNone(
                task_api.StandaloneTaskStore(self.home).record(record["id"])[
                    "result"
                ]
            )

            status, body = self.request(
                "POST",
                "/api/brainstorming/sessions/%s/start" % session_id,
                {},
            )
            completed = self.wait_record(record["id"])

        self.assertEqual((status, body["session"]), (200, projection))
        self.assertGreaterEqual(started.call_count, 2)
        self.assertEqual(completed["id"], record["id"])
        self.assertEqual(completed["result"], terminal_result)

    def test_task_list_and_inspect_apply_record_access(self):
        self.project("mine", self.primary, [access.USER_EMAILS[0]])
        other = self.directory("foreign")
        self.project("other", other)
        mine = self.request("POST", "/api/tasks", self.order(
            work_area={"project": "mine", "work_area": "main"}
        ))[1]["task"]
        foreign = self.request("POST", "/api/tasks", self.order(
            work_area={"project": "other", "work_area": "main"}
        ))[1]["task"]
        administrative = self.request("POST", "/api/tasks", self.order())[1]["task"]
        store = task_api.StandaloneTaskStore(self.home)
        store.record_result(administrative["id"], {
            "status": "success", "duration_s": 0.0,
            "token_usage": None, "token_usage_partial": True,
            "cost": None, "cost_partial": True, "native_result": "done",
        })

        state_path = os.path.join(self.tmp.name, "registered-state.json")
        state = st.new_state("registered", self.primary, {})
        milestone = tasks.admit_task(
            state, mine["order"], {"agent_call": {"agent": "codex"}}, self.primary
        )
        foreign_bound = tasks.admit_task(
            state, foreign["order"], {"agent_call": {"agent": "codex"}}, other
        )
        st.save_new(state_path, state)
        registry.add(self.home, registry.new_entry(
            "registered", "registered", self.primary, state_path,
            project="mine", work_area="main",
        ))
        with open(task_api.records_path(self.home), "rb") as handle:
            before = handle.read()
        member = self.member()
        member_tasks = self.request("GET", "/api/tasks", headers=member)[1]["tasks"]
        self.assertEqual({row["id"] for row in member_tasks}, {mine["id"], milestone["id"]})
        admin_tasks = self.request("GET", "/api/tasks")[1]["tasks"]
        self.assertEqual({row["id"] for row in admin_tasks},
                         {mine["id"], foreign["id"], administrative["id"],
                          milestone["id"], foreign_bound["id"]})
        selected_tasks = self.request(
            "GET", "/api/tasks?run_id=registered", headers=member
        )[1]["tasks"]
        self.assertEqual(
            {row["id"] for row in selected_tasks}, {milestone["id"]}
        )
        admin_selected = self.request(
            "GET", "/api/tasks?run_id=registered"
        )[1]["tasks"]
        self.assertEqual(
            {row["id"] for row in admin_selected},
            {milestone["id"], foreign_bound["id"]},
        )
        self.assertEqual(
            self.request(
                "GET",
                "/api/tasks/%s?run_id=registered" % milestone["id"],
                headers=member,
            )[1]["task"],
            milestone,
        )
        self.assertEqual(
            self.request(
                "GET", "/api/tasks/%s?run_id=registered" % mine["id"],
                headers=member,
            )[0],
            404,
        )
        self.assertEqual(self.request("GET", "/api/tasks/unknown")[0], 404)
        registry.add(self.home, registry.new_entry(
            "broken-foreign", "broken-foreign", other,
            os.path.join(self.tmp.name, "missing-foreign-state.json"),
            project="other", work_area="main",
        ))
        self.assertEqual(self.request("GET", "/api/tasks/%s" % mine["id"],
                                      headers=member)[1]["task"], mine)
        self.assertEqual(self.request(
            "GET", "/api/tasks/%s" % milestone["id"], headers=member
        )[1]["task"], milestone)
        status, body = self.request(
            "GET", "/api/tasks/%s" % foreign_bound["id"], headers=member
        )
        self.assertEqual((status, body["error"]), (403, service.FORBIDDEN))
        status, body = self.request("GET", "/api/tasks/%s" % foreign["id"],
                                    headers=member)
        self.assertEqual((status, body["error"]), (403, service.FORBIDDEN))

        registry.add(self.home, registry.new_entry(
            "broken-accessible", "broken-accessible", self.primary,
            os.path.join(self.tmp.name, "missing-accessible-state.json"),
            project="mine", work_area="main",
        ))
        status, body = self.request("GET", "/api/tasks", headers=member)
        self.assertEqual(status, 200, body)
        self.assertEqual(
            {row["id"] for row in body["tasks"]},
            {mine["id"], milestone["id"]},
        )
        status, body = self.request("GET", "/api/tasks")
        self.assertEqual(status, 200, body)
        self.assertEqual(
            {row["id"] for row in body["tasks"]},
            {
                mine["id"], foreign["id"], administrative["id"],
                milestone["id"], foreign_bound["id"],
            },
        )
        with open(task_api.records_path(self.home), "rb") as handle:
            self.assertEqual(handle.read(), before)

    def test_direct_tasks_share_the_two_way_git_sync_exclusion(self):
        before = len(task_api.StandaloneTaskStore(self.home).records())
        with service._git_sync_lease(self.home, self.primary):
            status, body = self.request("POST", "/api/tasks", self.order())
        self.assertEqual((status, body["error"]), (409, service.WORK_AREA_BUSY))
        self.assertEqual(
            len(task_api.StandaloneTaskStore(self.home).records()), before
        )

        entered, release = threading.Event(), threading.Event()

        class Runner:
            def call(_self, *_args, **_kwargs):
                entered.set()
                release.wait(5)
                return runners.RunnerResult("done", 0, 0.1)

        host = task_api.DirectTaskHost(
            self.home, runner_factory=lambda _config, _workspace: Runner()
        )
        self.start_server(host)
        self.project("mine", self.primary)
        record = self.request(
            "POST",
            "/api/tasks",
            self.order(work_area={"project": "mine", "work_area": "main"}),
        )[1]["task"]
        self.assertTrue(entered.wait(2))
        try:
            with mock.patch.object(
                service.gitops, "is_repo_root", return_value=True
            ), mock.patch.object(
                service.gitsync,
                "run_sync",
                side_effect=AssertionError("sync must not launch"),
            ):
                status, body = self.request(
                    "POST",
                    "/api/projects/mine/git-sync",
                    {"work_area": "main"},
                )
            self.assertEqual(
                (status, body["error"]), (409, service.WORK_AREA_BUSY)
            )
        finally:
            release.set()
        self.assertEqual(
            self.wait_record(record["id"])["result"]["status"], "success"
        )

    def test_direct_brainstorming_owns_workspace_against_every_run_start(self):
        entered, release = threading.Event(), threading.Event()

        status, body = self.request("POST", "/api/runs", {
            "workspace": self.primary,
            "goal": "ownership race",
            "autostart": False,
            "config": {"docs_dir": "docs"},
        })
        self.assertEqual(status, 201, body)
        entry = registry.load(self.home)["runs"][0]

        def hold_session(*_args, **_kwargs):
            entered.set()
            release.wait(5)
            return None

        store = task_api.StandaloneTaskStore(self.home)
        record = store.admit(
            self.order("brainstorming"),
            {"dispatch_authority": "static", "participants": []},
            self.primary,
        )
        host = task_api.DirectTaskHost(self.home)
        self.start_server(host)
        with mock.patch.object(
            task_api.brainstorming_tasks,
            "start_task",
            side_effect=hold_session,
        ):
            thread = host.start(record, lambda: {})
            self.assertTrue(entered.wait(2))
            try:
                with mock.patch.object(
                    service,
                    "_spawn_run_locked",
                    side_effect=AssertionError(
                        "a driver must not start in an owned workspace"
                    ),
                ):
                    status, body = self.request("POST", "/api/runs", {
                        "workspace": self.primary,
                        "goal": "second ownership race",
                        "autostart": True,
                        "config": {"docs_dir": "other-docs"},
                    })
                    self.assertEqual(
                        (status, body["error"]),
                        (409, service.WORK_AREA_BUSY),
                    )
                    self.assertEqual(
                        [item["id"] for item in registry.load(self.home)["runs"]],
                        [entry["id"]],
                    )

                    status, body = self.request(
                        "POST", "/api/runs/%s/start" % entry["id"], {}
                    )
                    self.assertEqual(
                        (status, body["error"]),
                        (409, service.WORK_AREA_BUSY),
                    )

                    run_state = st.load(entry["state_path"])
                    st.fail_run(run_state, "retry later", type_="quota")
                    st.save(entry["state_path"], run_state)
                    status, body = self.request(
                        "POST", "/api/runs/%s/resume" % entry["id"], {}
                    )
                    self.assertEqual(
                        (status, body["error"]),
                        (409, service.WORK_AREA_BUSY),
                    )
                    self.assertEqual(
                        st.load(entry["state_path"])["failure"]["reason"],
                        "retry later",
                    )
            finally:
                release.set()
                thread.join(timeout=5)

    def test_live_manual_brainstorming_blocks_every_run_start_without_ghosts(self):
        entries = []
        for name in ("start-later", "resume-later"):
            status, body = self.request("POST", "/api/runs", {
                "workspace": self.primary,
                "name": name,
                "goal": "ownership test",
                "autostart": False,
                "config": {"docs_dir": "milestones-%s" % name},
            })
            self.assertEqual(status, 201, body)
            entries.append(
                registry.get(registry.load(self.home), body["run"]["id"])
            )
        failed = st.load(entries[1]["state_path"])
        st.fail_run(failed, "retry later", type_="quota")
        st.save(entries[1]["state_path"], failed)

        self._manual_brainstorming("live-owner.md")
        before_registry = registry.load(self.home)
        before_tree = {
            os.path.relpath(os.path.join(root, name), self.primary)
            for root, _dirs, files in os.walk(self.primary)
            for name in files
        }
        with mock.patch.object(
            service,
            "_spawn_run_locked",
            side_effect=AssertionError("busy workspace must not spawn"),
        ):
            status, body = self.request("POST", "/api/runs", {
                "workspace": self.primary,
                "name": "blocked-create",
                "goal": "must leave no state",
                "autostart": True,
                "config": {"docs_dir": "blocked"},
            })
            self.assertEqual(
                (status, body["error"]), (409, service.WORK_AREA_BUSY)
            )
            status, body = self.request(
                "POST", "/api/runs/%s/start" % entries[0]["id"], {}
            )
            self.assertEqual(
                (status, body["error"]), (409, service.WORK_AREA_BUSY)
            )
            status, body = self.request(
                "POST", "/api/runs/%s/resume" % entries[1]["id"], {}
            )
            self.assertEqual(
                (status, body["error"]), (409, service.WORK_AREA_BUSY)
            )

        self.assertEqual(registry.load(self.home), before_registry)
        self.assertEqual(
            {
                os.path.relpath(os.path.join(root, name), self.primary)
                for root, _dirs, files in os.walk(self.primary)
                for name in files
            },
            before_tree,
        )
        self.assertEqual(
            st.load(entries[1]["state_path"])["failure"]["reason"],
            "retry later",
        )

    def test_live_run_blocks_starting_a_paused_manual_brainstorming(self):
        session_id = self._pause_manual_brainstorming("paused-for-run.md")
        status, body = self.request("POST", "/api/runs", {
            "workspace": self.primary,
            "goal": "hold workspace",
            "autostart": False,
            "config": {"docs_dir": "milestones"},
        })
        self.assertEqual(status, 201, body)
        run_id = body["run"]["id"]
        process = self._sleeper(driver_of=run_id)

        def spawn(home, document, entry):
            entry["pid"] = process.pid
            registry.save(home, document)
            return entry

        with mock.patch.object(service, "_spawn_run_locked", side_effect=spawn):
            status, body = self.request(
                "POST", "/api/runs/%s/start" % run_id, {}
            )
        self.assertEqual(status, 200, body)
        status, body = self.request(
            "POST", "/api/brainstorming/sessions/%s/start" % session_id, {}
        )
        self.assertEqual(
            (status, body["error"]), (409, service.WORK_AREA_BUSY)
        )
        self.assertIsNone(
            brainstorming_lifecycle._record_by_id(self.home, session_id)["pid"]
        )

    def test_live_run_blocks_continuing_a_waiting_manual_brainstorming(self):
        session_id, waiting = self._waiting_manual_brainstorming(
            "waiting-for-run.md"
        )
        status, body = self.request("POST", "/api/runs", {
            "workspace": self.primary,
            "goal": "hold workspace",
            "autostart": False,
            "config": {"docs_dir": "milestones"},
        })
        self.assertEqual(status, 201, body)
        run_id = body["run"]["id"]
        process = self._sleeper(driver_of=run_id)

        def spawn(home, document, entry):
            entry["pid"] = process.pid
            registry.save(home, document)
            return entry

        with mock.patch.object(service, "_spawn_run_locked", side_effect=spawn):
            status, body = self.request(
                "POST", "/api/runs/%s/start" % run_id, {}
            )
        self.assertEqual(status, 200, body)

        with mock.patch.object(
            brainstorming_lifecycle,
            "_launch_lifecycle_process",
            side_effect=AssertionError("busy workspace must not spawn"),
        ):
            status, body = self.request(
                "POST",
                "/api/brainstorming/sessions/%s/continue" % session_id,
                {"waiting_revision": waiting.revision},
            )

        self.assertEqual(
            (status, body["error"]), (409, service.WORK_AREA_BUSY)
        )
        self.assertEqual(
            brainstorming.SessionStore(
                brainstorming_lifecycle.state_directory(self.home)
            ).read(session_id),
            waiting,
        )
        self.assertIsNone(
            brainstorming_lifecycle._record_by_id(self.home, session_id)["pid"]
        )

    def test_owning_run_does_not_block_starting_its_stopped_brainstorming(self):
        for live_owner in (False, True):
            with self.subTest(live_owner=live_owner):
                name = "start-owner-%s" % live_owner
                session_id = self._pause_manual_brainstorming(name + ".md")
                entry = self._attach_brainstorming_to_run(session_id, name)
                if live_owner:
                    owner_process = self._sleeper(driver_of=entry["id"])

                    def spawn(home, document, current):
                        current["pid"] = owner_process.pid
                        registry.save(home, document)
                        return current

                    with mock.patch.object(
                        service, "_spawn_run_locked", side_effect=spawn
                    ):
                        status, body = self.request(
                            "POST", "/api/runs/%s/start" % entry["id"], {}
                        )
                    self.assertEqual(status, 200, body)
                owner_before = copy.deepcopy(registry.get(
                    registry.load(self.home), entry["id"]
                ))
                state_before = st.load(entry["state_path"])
                child_process = self._sleeper()

                def launch(*_args, **_kwargs):
                    return brainstorming_lifecycle.GatedLaunch(
                        child_process, lambda: None, child_process.terminate
                    )

                with mock.patch.object(
                    brainstorming_lifecycle,
                    "_launch_lifecycle_process",
                    side_effect=launch,
                ) as launched, mock.patch.object(
                    service, "_spawn_run_locked",
                    side_effect=AssertionError("child Start cannot start its owner"),
                ):
                    status, body = self.request(
                        "POST",
                        "/api/brainstorming/sessions/%s/start" % session_id,
                        {},
                    )

                self.assertEqual(status, 200, body)
                self.assertEqual(body["session"]["id"], session_id)
                self.assertEqual(body["session"]["process"], "running")
                self.assertEqual(body["session"]["state"]["status"], "running")
                launched.assert_called_once()
                self.assertEqual(
                    registry.get(registry.load(self.home), entry["id"]),
                    owner_before,
                )
                self.assertEqual(st.load(entry["state_path"]), state_before)
                brainstorming_lifecycle.stop_session(
                    self.home, session_id, lambda _record: None
                )

    def test_unrelated_run_blocks_starting_attached_brainstorming(self):
        session_id = self._pause_manual_brainstorming("attached-other-run.md")
        owner = self._attach_brainstorming_to_run(session_id, "owner")
        status, body = self.request("POST", "/api/runs", {
            "workspace": self.primary,
            "goal": "another owner of the workspace",
            "autostart": False,
            "config": {"docs_dir": "milestones-other"},
        })
        self.assertEqual(status, 201, body)
        other_id = body["run"]["id"]
        process = self._sleeper(driver_of=other_id)

        def spawn(home, document, current):
            current["pid"] = process.pid
            registry.save(home, document)
            return current

        with mock.patch.object(service, "_spawn_run_locked", side_effect=spawn):
            status, body = self.request(
                "POST", "/api/runs/%s/start" % other_id, {}
            )
        self.assertEqual(status, 200, body)
        state_before = st.load(owner["state_path"])
        with mock.patch.object(
            brainstorming_lifecycle, "_launch_lifecycle_process",
            side_effect=AssertionError("another owner must block Start"),
        ) as launch:
            status, body = self.request(
                "POST", "/api/brainstorming/sessions/%s/start" % session_id, {}
            )
        self.assertEqual((status, body["error"]), (409, service.WORK_AREA_BUSY))
        launch.assert_not_called()
        self.assertEqual(st.load(owner["state_path"]), state_before)

    def test_live_sibling_blocks_starting_attached_brainstorming(self):
        session_id = self._pause_manual_brainstorming("attached-sibling.md")
        self._attach_brainstorming_to_run(session_id, "owner")
        sibling_id, sibling_process = self._manual_brainstorming("sibling.md")
        with mock.patch.object(
            brainstorming_lifecycle, "_launch_lifecycle_process",
            side_effect=AssertionError("a live sibling must block Start"),
        ) as launch:
            status, body = self.request(
                "POST", "/api/brainstorming/sessions/%s/start" % session_id, {}
            )
        self.assertEqual((status, body["error"]), (409, service.WORK_AREA_BUSY))
        launch.assert_not_called()
        self.assertIsNone(
            brainstorming_lifecycle._record_by_id(self.home, session_id)["pid"]
        )
        self.assertEqual(
            brainstorming_lifecycle._record_by_id(self.home, sibling_id)["pid"],
            sibling_process.pid,
        )

    def test_owning_run_does_not_block_continuing_its_waiting_brainstorming(self):
        session_id, waiting = self._waiting_manual_brainstorming(
            "waiting-for-owner.md"
        )
        with brainstorming_lifecycle._locked_registry(self.home):
            document = brainstorming_lifecycle._load_registry(self.home)
            record = brainstorming_lifecycle._find_record(document, session_id)
            record["caller"] = "milestone:test:slice_impl-01-a"
            brainstorming_lifecycle._save_registry(self.home, document)

        status, body = self.request("POST", "/api/runs", {
            "workspace": self.primary,
            "goal": "own the waiting discussion",
            "autostart": False,
            "config": {"docs_dir": "milestones"},
        })
        self.assertEqual(status, 201, body)
        run_id = body["run"]["id"]
        entry = registry.get(registry.load(self.home), run_id)
        run_state = st.load(entry["state_path"])
        st.current_unit(run_state)["brainstorming_wait"] = {
            "session_id": session_id,
        }
        st.save(entry["state_path"], run_state)

        owner_process = self._sleeper(driver_of=run_id)

        def spawn(home, document, current):
            current["pid"] = owner_process.pid
            registry.save(home, document)
            return current

        with mock.patch.object(service, "_spawn_run_locked", side_effect=spawn):
            status, body = self.request(
                "POST", "/api/runs/%s/start" % run_id, {}
            )
        self.assertEqual(status, 200, body)

        continued_process = self._sleeper()

        def launch(*_args, **_kwargs):
            return brainstorming_lifecycle.GatedLaunch(
                continued_process,
                lambda: None,
                continued_process.terminate,
            )

        with mock.patch.object(
            brainstorming_lifecycle,
            "_launch_lifecycle_process",
            side_effect=launch,
        ) as launched:
            status, body = self.request(
                "POST",
                "/api/brainstorming/sessions/%s/continue" % session_id,
                {"waiting_revision": waiting.revision},
            )

        self.assertEqual(status, 200, body)
        self.assertEqual(body["session"]["id"], session_id)
        self.assertEqual(body["session"]["state"]["status"], "running")
        self.assertEqual(body["session"]["max_rounds"], 3)
        self.assertEqual(body["session"]["rounds_remaining"], 2)
        launched.assert_called_once()
        owner = st.load(entry["state_path"])
        self.assertIsNone(owner["failure"])
        self.assertEqual(
            st.current_unit(owner)["brainstorming_wait"]["session_id"],
            session_id,
        )

    def test_task_owned_continue_live_wait_returns_continuation_conflict(self):
        store = task_api.StandaloneTaskStore(self.home)
        task = store.admit(
            self.order("brainstorming"),
            {"dispatch_authority": "static", "participants": []},
            self.primary,
        )
        session_id, waiting = self._waiting_manual_brainstorming(
            "task-live-wait-conflict.md"
        )
        self._attach_direct_task_session(task["id"], session_id)
        exiting_process = self._sleeper()
        with brainstorming_lifecycle._locked_registry(self.home):
            document = brainstorming_lifecycle._load_registry(self.home)
            record = brainstorming_lifecycle._find_record(
                document, session_id
            )
            record["pid"] = exiting_process.pid
            brainstorming_lifecycle._save_registry(self.home, document)
        session_store = brainstorming.SessionStore(
            brainstorming_lifecycle.state_directory(self.home)
        )
        before = session_store.read(session_id)

        with mock.patch.object(
            brainstorming_lifecycle,
            "_launch_lifecycle_process",
            side_effect=AssertionError("a live wait must not relaunch"),
        ) as launch:
            status, refused = self.request(
                "POST",
                "/api/brainstorming/sessions/%s/continue" % session_id,
                {"waiting_revision": waiting.revision},
            )

        self.assertEqual(
            (status, refused["error"]),
            (409, brainstorming_lifecycle.CONTINUATION_CONFLICT),
        )
        launch.assert_not_called()
        self.assertEqual(session_store.read(session_id), before)

    def test_api_only_continuation_handles_direct_and_task_owned_sessions(self):
        direct_id, direct_wait = self._waiting_manual_brainstorming(
            "direct-api-continue.md"
        )
        with mock.patch.object(
            brainstorming_lifecycle,
            "_launch_lifecycle_process",
            side_effect=lambda *_args, **_kwargs: (
                lambda process: brainstorming_lifecycle.GatedLaunch(
                    process, lambda: None, process.terminate
                )
            )(self._sleeper()),
        ):
            status, direct = self.request(
                "POST",
                "/api/brainstorming/sessions/%s/continue" % direct_id,
                {"waiting_revision": direct_wait.revision},
            )
        self.assertEqual(status, 200, direct)
        self.assertEqual(direct["session"]["id"], direct_id)
        self.assertEqual(direct["session"]["state"]["status"], "running")
        self.request(
            "POST", "/api/brainstorming/sessions/%s/stop" % direct_id, {}
        )

        store = task_api.StandaloneTaskStore(self.home)
        staffing = {"dispatch_authority": "static", "participants": []}
        task = store.admit(
            self.order("brainstorming"), staffing, self.primary
        )
        session_id, waiting = self._waiting_manual_brainstorming(
            "task-owned-continue.md"
        )
        self._attach_direct_task_session(task["id"], session_id)
        host = NoopHost()
        self.start_server(host)

        with mock.patch.object(
            brainstorming_lifecycle,
            "_launch_lifecycle_process",
            side_effect=lambda *_args, **_kwargs: (
                lambda process: brainstorming_lifecycle.GatedLaunch(
                    process, lambda: None, process.terminate
                )
            )(self._sleeper()),
        ):
            status, continued = self.request(
                "POST",
                "/api/brainstorming/sessions/%s/continue" % session_id,
                {"waiting_revision": waiting.revision},
            )
        self.assertEqual(status, 200, continued)
        self.assertEqual(continued["session"]["id"], session_id)
        self.assertEqual(host.started, [task["id"]])
        self.assertIsNone(store.record(task["id"])["result"])
        self.request(
            "POST", "/api/brainstorming/sessions/%s/stop" % session_id, {}
        )

        stopped_task = store.admit(
            self.order("brainstorming"), staffing, self.primary
        )
        stopped_session, stopped_wait = self._waiting_manual_brainstorming(
            "task-owned-stopped.md"
        )
        self._attach_direct_task_session(stopped_task["id"], stopped_session)
        with registry.locked(self.home):
            store.record_stop_locked(stopped_task["id"], "stopped by operator")
        before = brainstorming.SessionStore(
            brainstorming_lifecycle.state_directory(self.home)
        ).read(stopped_session)
        status, refused = self.request(
            "POST",
            "/api/brainstorming/sessions/%s/continue" % stopped_session,
            {"waiting_revision": stopped_wait.revision},
        )
        self.assertEqual(
            (status, refused["error"]),
            (409, brainstorming_lifecycle.CONTINUATION_CONFLICT),
        )
        self.assertEqual(
            brainstorming.SessionStore(
                brainstorming_lifecycle.state_directory(self.home)
            ).read(stopped_session),
            before,
        )

    def test_task_owned_continue_maps_owner_host_launch_failure(self):
        store = task_api.StandaloneTaskStore(self.home)
        task = store.admit(
            self.order("brainstorming"),
            {"dispatch_authority": "static", "participants": []},
            self.primary,
        )
        session_id, waiting = self._waiting_manual_brainstorming(
            "task-owned-host-launch-failure.md"
        )
        self._attach_direct_task_session(task["id"], session_id)
        host = NoopHost()
        host.start = mock.Mock(side_effect=RuntimeError("private host diagnostic"))
        self.start_server(host)
        session_store = brainstorming.SessionStore(
            brainstorming_lifecycle.state_directory(self.home)
        )
        before = session_store.read(session_id)

        with mock.patch.object(
            brainstorming_lifecycle,
            "_launch_lifecycle_process",
            side_effect=AssertionError("session launch must follow owner launch"),
        ) as launch:
            status, refused = self.request(
                "POST",
                "/api/brainstorming/sessions/%s/continue" % session_id,
                {"waiting_revision": waiting.revision},
            )

        self.assertEqual(status, 503, refused)
        self.assertEqual(refused, {
            "ok": False,
            "error": brainstorming_lifecycle.UNAVAILABLE,
        })
        self.assertEqual(session_store.read(session_id), before)
        host.start.assert_called_once()
        launch.assert_not_called()

    def test_add_rounds_conflicts_after_owner_stop(self):
        store = task_api.StandaloneTaskStore(self.home)
        task = store.admit(
            self.order("brainstorming"),
            {"dispatch_authority": "static", "participants": []},
            self.primary,
        )
        session_id, _waiting = self._waiting_manual_brainstorming(
            "task-owned-stopped-rounds.md"
        )
        self._attach_direct_task_session(task["id"], session_id)
        with registry.locked(self.home):
            store.record_stop_locked(task["id"], "stopped by operator")
        session_store = brainstorming.SessionStore(
            brainstorming_lifecycle.state_directory(self.home)
        )
        before = session_store.read(session_id)

        status, refused = self.request(
            "POST",
            "/api/brainstorming/sessions/%s/rounds" % session_id,
            {"maximum": 4},
        )

        self.assertEqual(
            (status, refused["error"]),
            (409, brainstorming_lifecycle.CONTINUATION_CONFLICT),
        )
        self.assertEqual(session_store.read(session_id), before)

    def test_direct_task_stop_retries_session_settlement_failure(self):
        store = task_api.StandaloneTaskStore(self.home)
        task = store.admit(
            self.order("brainstorming"),
            {"dispatch_authority": "static", "participants": []},
            self.primary,
        )
        session_id, _waiting = self._waiting_manual_brainstorming(
            "task-stop-retry.md"
        )
        self._attach_direct_task_session(task["id"], session_id)
        projection = brainstorming_lifecycle.inspect_session(
            self.home, session_id, lambda _record: None
        )
        host = task_api.DirectTaskHost(
            self.home, store=store, poll_interval=0.001
        )
        self.start_server(host)
        abandon = brainstorming_lifecycle.abandon_session
        attempts = []

        def transient_failure(*args, **kwargs):
            attempts.append(True)
            if len(attempts) == 1:
                raise brainstorming_lifecycle.PublicLifecycleError(
                    503, brainstorming_lifecycle.UNAVAILABLE
                )
            return abandon(*args, **kwargs)

        with mock.patch.object(
            brainstorming_tasks, "start_task", return_value=projection
        ), mock.patch.object(
            brainstorming_tasks, "finish_task", return_value=None
        ), mock.patch.object(
            brainstorming_lifecycle,
            "abandon_session",
            side_effect=transient_failure,
        ):
            thread = host.start(task, lambda: {})
            deadline = time.time() + 2
            while time.time() < deadline \
                    and host.running_session_id(task["id"]) != session_id:
                time.sleep(0.01)
            self.assertEqual(host.running_session_id(task["id"]), session_id)
            status, stopped = self.request(
                "POST", "/api/tasks/%s/stop" % task["id"], {}
            )
            self.assertEqual((status, stopped["state"]), (200, "stopping"))
            terminal = self.wait_record(task["id"])
            thread.join(timeout=2)

        self.assertEqual(len(attempts), 2)
        self.assertEqual(terminal["result"]["status"], "failure")
        self.assertEqual(
            brainstorming.SessionStore(
                brainstorming_lifecycle.state_directory(self.home)
            ).read(session_id).state["status"],
            "failure",
        )
        self.assertFalse(thread.is_alive())

    def test_direct_task_stop_settles_after_concurrent_inspection_failure(self):
        store = task_api.StandaloneTaskStore(self.home)
        task = store.admit(
            self.order("brainstorming"),
            {"dispatch_authority": "static", "participants": []},
            self.primary,
        )
        session_id, _waiting = self._waiting_manual_brainstorming(
            "task-stop-inspection-race.md"
        )
        self._attach_direct_task_session(task["id"], session_id)
        projection = brainstorming_lifecycle.inspect_session(
            self.home, session_id, lambda _record: None
        )
        host = task_api.DirectTaskHost(
            self.home, store=store, poll_interval=0.001
        )
        self.start_server(host)
        inspection_started = threading.Event()
        release_failure = threading.Event()

        def failed_inspection(*_args, **_kwargs):
            inspection_started.set()
            release_failure.wait(3)
            raise brainstorming_lifecycle.PublicLifecycleError(
                503, brainstorming_lifecycle.UNAVAILABLE
            )

        with mock.patch.object(
            brainstorming_tasks, "start_task", return_value=projection
        ), mock.patch.object(
            brainstorming_tasks, "finish_task", side_effect=failed_inspection
        ):
            thread = host.start(task, lambda: {})
            self.assertTrue(inspection_started.wait(2))
            status, stopped = self.request(
                "POST", "/api/tasks/%s/stop" % task["id"], {}
            )
            self.assertEqual((status, stopped["state"]), (200, "stopping"))
            release_failure.set()
            terminal = self.wait_record(task["id"])
            thread.join(timeout=2)

        self.assertEqual(terminal["result"]["status"], "failure")
        self.assertEqual(
            brainstorming.SessionStore(
                brainstorming_lifecycle.state_directory(self.home)
            ).read(session_id).state["status"],
            "failure",
        )
        self.assertFalse(thread.is_alive())

    def test_waiting_task_stop_after_host_exit_closes_task_and_session(self):
        store = task_api.StandaloneTaskStore(self.home)
        task = store.admit(
            self.order("brainstorming"),
            {"dispatch_authority": "static", "participants": []},
            self.primary,
        )
        session_id, waiting = self._waiting_manual_brainstorming(
            "task-stop-after-host-exit.md"
        )
        self._attach_direct_task_session(task["id"], session_id)
        projection = brainstorming_lifecycle.inspect_session(
            self.home, session_id, lambda _record: None
        )
        host = task_api.DirectTaskHost(
            self.home, store=store, poll_interval=0.001
        )
        self.start_server(host)

        with mock.patch.object(
            brainstorming_tasks, "start_task", return_value=projection
        ), mock.patch.object(
            brainstorming_tasks,
            "finish_task",
            side_effect=brainstorming_lifecycle.PublicLifecycleError(
                503, brainstorming_lifecycle.UNAVAILABLE
            ),
        ):
            thread = host.start(task, lambda: {})
            thread.join(timeout=2)

        self.assertFalse(thread.is_alive())
        self.assertFalse(host.is_active(task["id"]))
        self.assertIsNone(store.record(task["id"])["result"])
        status, stopped = self.request(
            "POST", "/api/tasks/%s/stop" % task["id"], {}
        )
        self.assertEqual((status, stopped["state"]), (200, "stopping"))
        terminal = self.wait_record(task["id"])
        terminal_session = brainstorming.SessionStore(
            brainstorming_lifecycle.state_directory(self.home)
        ).read(session_id)

        self.assertEqual(terminal["result"]["status"], "failure")
        self.assertEqual(
            terminal["result"]["native_result"]["session_id"], session_id
        )
        self.assertEqual(terminal_session.state["status"], "failure")
        self.assertEqual(
            terminal_session.state["completed_turns"],
            waiting.state["completed_turns"],
        )
        self.assertIsNotNone(store.stop_reason(task["id"]))

    def test_recovery_settles_stopped_resumed_session_without_relaunch(self):
        store = task_api.StandaloneTaskStore(self.home)
        task = store.admit(
            self.order("brainstorming"),
            {"dispatch_authority": "static", "participants": []},
            self.primary,
        )
        session_id, waiting = self._waiting_manual_brainstorming(
            "task-stop-recovery.md"
        )
        self._attach_direct_task_session(task["id"], session_id)
        session_store = brainstorming.SessionStore(
            brainstorming_lifecycle.state_directory(self.home)
        )
        resumed_process = self._sleeper()
        with mock.patch.object(
            brainstorming_lifecycle,
            "_launch_lifecycle_process",
            return_value=brainstorming_lifecycle.GatedLaunch(
                resumed_process,
                lambda: None,
                resumed_process.terminate,
            ),
        ):
            brainstorming_lifecycle.continue_session(
                self.home,
                session_id,
                {"waiting_revision": waiting.revision},
                lambda _record: None,
            )
        resumed = session_store.read(session_id)
        reason = "stopped before service recovery"
        with registry.locked(self.home):
            store.record_stop_locked(task["id"], reason)
        paused = brainstorming_lifecycle.stop_session(
            self.home, session_id, lambda _record: None
        )
        self.assertEqual(paused["process"], "stopped")
        self.assertEqual(paused["state"]["status"], "running")

        recovered = task_api.DirectTaskHost(
            self.home, store=store, poll_interval=0.001
        )
        with mock.patch.object(
            brainstorming_lifecycle,
            "_launch_lifecycle_process",
            side_effect=AssertionError("accepted Stop cannot relaunch"),
        ) as launch:
            outcome = recovered.adopt_open_tasks(
                lambda _record: (lambda: {})
            )
            terminal = self.wait_record(task["id"])
            deadline = time.time() + 2
            while recovered.is_active(task["id"]) and time.time() < deadline:
                time.sleep(0.01)

        self.assertEqual(outcome["adopted"], [task["id"]])
        launch.assert_not_called()
        self.assertFalse(recovered.is_active(task["id"]))
        self.assertEqual(terminal["result"]["status"], "failure")
        self.assertEqual(terminal["result"]["reason"], reason)
        self.assertEqual(
            terminal["result"]["native_result"]["session_id"], session_id
        )
        settled = session_store.read(session_id)
        self.assertEqual(settled.state["status"], "failure")
        self.assertEqual(
            settled.state["completed_turns"], resumed.state["completed_turns"]
        )

    def test_task_stop_at_waiting_session_closes_both_and_requires_successor(self):
        store = task_api.StandaloneTaskStore(self.home)
        task = store.admit(
            self.order("brainstorming"),
            {"dispatch_authority": "static", "participants": []},
            self.primary,
        )
        session_id, waiting = self._waiting_manual_brainstorming(
            "task-stop-waiting.md"
        )
        self._attach_direct_task_session(task["id"], session_id)
        projection = brainstorming_lifecycle.inspect_session(
            self.home, session_id, lambda _record: None
        )
        host = task_api.DirectTaskHost(self.home, store=store, poll_interval=0.001)
        self.start_server(host)

        with mock.patch.object(
            brainstorming_tasks, "start_task", return_value=projection
        ), mock.patch.object(
            brainstorming_tasks, "finish_task", return_value=None
        ):
            thread = host.start(task, lambda: {})
            deadline = time.time() + 2
            while time.time() < deadline \
                    and host.running_session_id(task["id"]) != session_id:
                time.sleep(0.01)
            self.assertEqual(host.running_session_id(task["id"]), session_id)
            status, stopped = self.request(
                "POST", "/api/tasks/%s/stop" % task["id"], {}
            )
            self.assertEqual((status, stopped["state"]), (200, "stopping"))
            terminal_task = self.wait_record(task["id"])
            thread.join(timeout=2)

        terminal_session = brainstorming.SessionStore(
            brainstorming_lifecycle.state_directory(self.home)
        ).read(session_id)
        self.assertEqual(terminal_task["result"]["status"], "failure")
        self.assertEqual(terminal_session.state["status"], "failure")
        self.assertEqual(
            terminal_task["result"]["native_result"]["session_id"], session_id
        )
        self.assertEqual(
            terminal_session.state["completed_turns"],
            waiting.state["completed_turns"],
        )
        self.assertEqual(
            terminal_session.state["transcript_events"][:-1],
            waiting.state["transcript_events"],
        )
        for suffix, body in (
            ("rounds", {"maximum": 4}),
            ("continue", {"waiting_revision": waiting.revision}),
        ):
            status, refused = self.request(
                "POST",
                "/api/brainstorming/sessions/%s/%s" % (session_id, suffix),
                body,
            )
            self.assertEqual(
                (status, refused["error"]),
                (409, brainstorming_lifecycle.CONTINUATION_CONFLICT),
            )
        successor = store.admit(
            self.order("brainstorming"),
            {"dispatch_authority": "static", "participants": []},
            self.primary,
        )
        self.assertNotEqual(successor["id"], task["id"])

    def test_task_stop_settles_when_discard_wins_after_pause(self):
        store = task_api.StandaloneTaskStore(self.home)
        task = store.admit(
            self.order("brainstorming"),
            {"dispatch_authority": "static", "participants": []},
            self.primary,
        )
        session_id, _waiting = self._waiting_manual_brainstorming(
            "task-stop-discard-race.md"
        )
        self._attach_direct_task_session(task["id"], session_id)
        projection = brainstorming_lifecycle.inspect_session(
            self.home, session_id, lambda _record: None
        )
        host = task_api.DirectTaskHost(
            self.home, store=store, poll_interval=0.001
        )
        self.start_server(host)
        abandon_entered = threading.Event()
        allow_abandon = threading.Event()
        abandon = brainstorming_lifecycle.abandon_session

        def delayed_abandon(*args, **kwargs):
            abandon_entered.set()
            allow_abandon.wait(3)
            return abandon(*args, **kwargs)

        with mock.patch.object(
            brainstorming_tasks, "start_task", return_value=projection
        ), mock.patch.object(
            brainstorming_tasks, "finish_task", return_value=None
        ), mock.patch.object(
            brainstorming_lifecycle,
            "abandon_session",
            side_effect=delayed_abandon,
        ):
            thread = host.start(task, lambda: {})
            deadline = time.time() + 2
            while time.time() < deadline \
                    and host.running_session_id(task["id"]) != session_id:
                time.sleep(0.01)
            self.assertEqual(host.running_session_id(task["id"]), session_id)
            status, stopped = self.request(
                "POST", "/api/tasks/%s/stop" % task["id"], {}
            )
            self.assertEqual((status, stopped["state"]), (200, "stopping"))
            self.assertTrue(abandon_entered.wait(2))
            status, discarded = self.request(
                "DELETE",
                "/api/brainstorming/sessions/%s?purge=1" % session_id,
            )
            self.assertEqual(status, 200, discarded)
            allow_abandon.set()
            terminal = self.wait_record(task["id"])
            thread.join(timeout=2)

        self.assertEqual(terminal["result"]["status"], "failure")
        self.assertTrue(terminal["result"]["reason"].startswith("stopped by"))
        self.assertIsNone(
            brainstorming.SessionStore(
                brainstorming_lifecycle.state_directory(self.home)
            ).read(session_id)
        )
        self.assertFalse(thread.is_alive())

    def test_start_refuses_owner_stop_before_session_settlement(self):
        store = task_api.StandaloneTaskStore(self.home)
        task = store.admit(
            self.order("brainstorming"),
            {"dispatch_authority": "static", "participants": []},
            self.primary,
        )
        session_id, waiting = self._waiting_manual_brainstorming(
            "task-stop-start-race.md"
        )
        self._attach_direct_task_session(task["id"], session_id)
        session_store = brainstorming.SessionStore(
            brainstorming_lifecycle.state_directory(self.home)
        )
        resumed = session_store.continue_waiting(
            session_id, waiting.revision
        )
        projection = brainstorming_lifecycle.inspect_session(
            self.home, session_id, lambda _record: None
        )
        host = task_api.DirectTaskHost(
            self.home, store=store, poll_interval=0.001
        )
        self.start_server(host)
        abandon_entered = threading.Event()
        allow_abandon = threading.Event()
        abandon = brainstorming_lifecycle.abandon_session

        def delayed_abandon(*args, **kwargs):
            abandon_entered.set()
            allow_abandon.wait(3)
            return abandon(*args, **kwargs)

        with mock.patch.object(
            brainstorming_tasks, "start_task", return_value=projection
        ) as start_task, mock.patch.object(
            brainstorming_tasks, "finish_task", return_value=None
        ), mock.patch.object(
            brainstorming_lifecycle,
            "abandon_session",
            side_effect=delayed_abandon,
        ):
            thread = host.start(task, lambda: {})
            deadline = time.time() + 2
            while time.time() < deadline \
                    and host.running_session_id(task["id"]) != session_id:
                time.sleep(0.01)
            self.assertEqual(host.running_session_id(task["id"]), session_id)
            status, stopped = self.request(
                "POST", "/api/tasks/%s/stop" % task["id"], {}
            )
            self.assertEqual((status, stopped["state"]), (200, "stopping"))
            self.assertTrue(abandon_entered.wait(2))

            status, refused = self.request(
                "POST",
                "/api/brainstorming/sessions/%s/start" % session_id,
                {},
            )
            self.assertEqual(
                (status, refused["error"]),
                (503, brainstorming_lifecycle.UNAVAILABLE),
            )
            self.assertEqual(start_task.call_count, 1)
            self.assertEqual(session_store.read(session_id), resumed)

            allow_abandon.set()
            terminal = self.wait_record(task["id"])
            thread.join(timeout=2)

        self.assertEqual(terminal["result"]["status"], "failure")
        self.assertEqual(session_store.read(session_id).state["status"], "failure")
        self.assertFalse(thread.is_alive())

    def test_stale_running_continue_rechecks_accepted_owner_stop(self):
        store = task_api.StandaloneTaskStore(self.home)
        task = store.admit(
            self.order("brainstorming"),
            {"dispatch_authority": "static", "participants": []},
            self.primary,
        )
        session_id, waiting = self._waiting_manual_brainstorming(
            "task-stop-stale-continue.md"
        )
        self._attach_direct_task_session(task["id"], session_id)
        session_store = brainstorming.SessionStore(
            brainstorming_lifecycle.state_directory(self.home)
        )
        before = session_store.read(session_id)
        inspected = threading.Event()
        release_continue = threading.Event()
        real_inspect = brainstorming_lifecycle.inspect_session

        def stale_inspect(*args, **kwargs):
            projection = real_inspect(*args, **kwargs)
            projection["process"] = "running"
            inspected.set()
            self.assertTrue(release_continue.wait(5))
            return projection

        outcome = []

        def continue_waiting():
            outcome.append(self.request(
                "POST",
                "/api/brainstorming/sessions/%s/continue" % session_id,
                {"waiting_revision": waiting.revision},
            ))

        with mock.patch.object(
            brainstorming_lifecycle,
            "inspect_session",
            side_effect=stale_inspect,
        ), mock.patch.object(
            brainstorming_lifecycle,
            "_launch_lifecycle_process",
            side_effect=AssertionError(
                "an accepted owner Stop cannot launch continuation"
            ),
        ) as launch:
            thread = threading.Thread(target=continue_waiting)
            thread.start()
            self.assertTrue(inspected.wait(5))
            with registry.locked(self.home):
                store.record_stop_locked(task["id"], "stopped by operator")
            stopped = brainstorming_lifecycle.stop_session(
                self.home, session_id, lambda _record: None
            )
            release_continue.set()
            thread.join(timeout=5)

        self.assertFalse(thread.is_alive())
        self.assertEqual(len(outcome), 1)
        self.assertEqual(
            (outcome[0][0], outcome[0][1]["error"]),
            (409, brainstorming_lifecycle.CONTINUATION_CONFLICT),
        )
        launch.assert_not_called()
        self.assertEqual(session_store.read(session_id), before)
        self.assertEqual(stopped["state"]["status"], "waiting")
        self.assertEqual(stopped["process"], "stopped")

    def test_stale_running_start_rechecks_owner_stop_before_relaunch(self):
        store = task_api.StandaloneTaskStore(self.home)
        task = store.admit(
            self.order("brainstorming"),
            {"dispatch_authority": "static", "participants": []},
            self.primary,
        )
        session_id, _process = self._manual_brainstorming(
            "task-stop-stale-start.md"
        )
        self._attach_direct_task_session(task["id"], session_id)
        inspected = threading.Event()
        release_start = threading.Event()
        real_inspect = brainstorming_lifecycle.inspect_session

        def stale_inspect(*args, **kwargs):
            projection = real_inspect(*args, **kwargs)
            if not inspected.is_set():
                inspected.set()
                self.assertTrue(release_start.wait(5))
            return projection

        outcome = []

        def start():
            try:
                outcome.append(service._start_brainstorming_session(
                    self.home, {"admin": True}, session_id
                ))
            except Exception as exc:
                outcome.append(exc)

        with mock.patch.object(
            brainstorming_lifecycle,
            "inspect_session",
            side_effect=stale_inspect,
        ), mock.patch.object(
            brainstorming_lifecycle,
            "_launch_lifecycle_process",
            side_effect=AssertionError(
                "an accepted owner Stop cannot launch a replacement"
            ),
        ) as launch:
            thread = threading.Thread(target=start)
            thread.start()
            self.assertTrue(inspected.wait(5))
            with registry.locked(self.home):
                store.record_stop_locked(task["id"], "stopped by operator")
            stopped = brainstorming_lifecycle.stop_session(
                self.home, session_id, lambda _record: None
            )
            release_start.set()
            thread.join(timeout=5)

        self.assertFalse(thread.is_alive())
        self.assertEqual(len(outcome), 1)
        self.assertIsInstance(outcome[0], service.ApiError)
        self.assertEqual(outcome[0].status, 503)
        self.assertEqual(
            str(outcome[0]), brainstorming_lifecycle.UNAVAILABLE
        )
        launch.assert_not_called()
        self.assertEqual(
            store.owner_stop_reason(task["id"]), "stopped by operator"
        )
        self.assertEqual(stopped["state"]["status"], "running")
        self.assertEqual(stopped["process"], "stopped")

    def test_live_direct_task_blocks_starting_a_paused_manual_brainstorming(self):
        session_id = self._pause_manual_brainstorming("paused-for-task.md")
        entered, release = threading.Event(), threading.Event()

        class Runner:
            def call(_self, *_args, **_kwargs):
                entered.set()
                release.wait(5)
                return runners.RunnerResult("done", 0, 0.1)

        host = task_api.DirectTaskHost(
            self.home, runner_factory=lambda _config, _workspace: Runner()
        )
        self.start_server(host)
        record = self.request("POST", "/api/tasks", self.order())[1]["task"]
        self.assertTrue(entered.wait(2))
        try:
            status, body = self.request(
                "POST",
                "/api/brainstorming/sessions/%s/start" % session_id,
                {},
            )
            self.assertEqual(
                (status, body["error"]), (409, service.WORK_AREA_BUSY)
            )
            self.assertIsNone(
                brainstorming_lifecycle._record_by_id(
                    self.home, session_id
                )["pid"]
            )
        finally:
            release.set()
        self.assertEqual(
            self.wait_record(record["id"])["result"]["status"], "success"
        )

    def test_stop_closes_a_running_direct_task_as_operator_failure(self):
        # The stop reaches the worker through the call control (the real
        # runner binds interrupt to a group kill); whatever the interrupted
        # worker returns afterwards, the task closes as the operator's stop.
        entered, released = threading.Event(), threading.Event()

        class Runner:
            def call(_self, *_args, active_control=None, **_kwargs):
                active_control._bind(
                    lambda _text: False,
                    lambda _reason: (released.set() or True),
                )
                entered.set()
                released.wait(5)
                return runners.RunnerResult("late clean exit", 0, 0.1)

        host = task_api.DirectTaskHost(
            self.home, runner_factory=lambda _config, _workspace: Runner()
        )
        self.start_server(host)
        record = self.request("POST", "/api/tasks", self.order())[1]["task"]
        self.assertTrue(entered.wait(2))
        status, body = self.request(
            "POST", "/api/tasks/%s/stop" % record["id"], {}
        )
        self.assertEqual((status, body["stopped"], body["state"]),
                         (200, True, "stopping"))
        self.assertTrue(released.wait(2))
        result = self.wait_record(record["id"])["result"]
        self.assertEqual(result["status"], "failure")
        self.assertTrue(result["reason"].startswith("stopped by"))
        # Stopping again is not an error: the task is terminal.
        status, body = self.request(
            "POST", "/api/tasks/%s/stop" % record["id"], {}
        )
        self.assertEqual((status, body["stopped"], body["state"]),
                         (200, False, "terminal"))
        self.assertEqual(
            self.request("POST", "/api/tasks/no-such-task/stop", {})[0], 404
        )

    def test_stop_respects_project_access_and_milestone_ownership(self):
        entered, release = threading.Event(), threading.Event()

        class Runner:
            def call(_self, *_args, active_control=None, **_kwargs):
                if active_control is not None:
                    active_control._bind(
                        lambda _text: False,
                        lambda _reason: (release.set() or True),
                    )
                entered.set()
                release.wait(5)
                return runners.RunnerResult("done", 0, 0.1)

        host = task_api.DirectTaskHost(
            self.home, runner_factory=lambda _config, _workspace: Runner()
        )
        self.start_server(host)
        # A project the member cannot see: its running task is neither
        # readable nor stoppable by that member.
        other = self.directory("other-primary")
        self.project("other", other)
        foreign = self.request("POST", "/api/tasks", self.order(
            work_area={"project": "other", "work_area": "main"}
        ))[1]["task"]
        self.assertTrue(entered.wait(2))
        member = self.member()
        try:
            status, body = self.request(
                "POST", "/api/tasks/%s/stop" % foreign["id"], {}, member
            )
            self.assertEqual((status, body["error"]), (403, service.FORBIDDEN))
            # A milestone task is stopped through its run, never here.
            state_path = os.path.join(self.tmp.name, "registered-state.json")
            state = st.new_state("registered", self.primary, {})
            milestone = tasks.admit_task(
                state, foreign["order"], {"worker": {"agent": "codex"}}, other
            )
            st.save_new(state_path, state)
            registry.add(self.home, registry.new_entry(
                "registered", "registered", other, state_path,
                project="other", work_area="main",
            ))
            status, body = self.request(
                "POST", "/api/tasks/%s/stop" % milestone["id"], {}
            )
            self.assertEqual(status, 409)
            self.assertIn("milestone", body["error"])
        finally:
            release.set()
        self.wait_record(foreign["id"])

    def test_delete_forgets_a_terminal_task_and_refuses_a_running_one(self):
        entered, release = threading.Event(), threading.Event()

        class Runner:
            def call(_self, *_args, **_kwargs):
                entered.set()
                release.wait(5)
                return runners.RunnerResult("done", 0, 0.1)

        host = task_api.DirectTaskHost(
            self.home, runner_factory=lambda _config, _workspace: Runner()
        )
        self.start_server(host)
        record = self.request("POST", "/api/tasks", self.order())[1]["task"]
        self.assertTrue(entered.wait(2))
        try:
            status, body = self.request(
                "DELETE", "/api/tasks/%s" % record["id"]
            )
            self.assertEqual(status, 409)
            self.assertIn("stop", body["error"])
        finally:
            release.set()
        self.wait_record(record["id"])
        marker = task_api._marker_path(self.home, record["id"])
        self.assertTrue(os.path.exists(marker))
        status, body = self.request("DELETE", "/api/tasks/%s" % record["id"])
        self.assertEqual((status, body["deleted"]), (200, True))
        self.assertFalse(os.path.exists(marker))
        with self.assertRaises(tasks.TaskRecordError):
            task_api.StandaloneTaskStore(self.home).record(record["id"])
        self.assertEqual(
            self.request("GET", "/api/tasks/%s" % record["id"])[0], 404
        )
        self.assertEqual(
            self.request("DELETE", "/api/tasks/%s" % record["id"])[0], 404
        )
        # A member without access to the task's project cannot delete it.
        other = self.directory("other-primary")
        self.project("other", other)
        foreign = self.request("POST", "/api/tasks", self.order(
            work_area={"project": "other", "work_area": "main"}
        ))[1]["task"]
        release.set()
        self.wait_record(foreign["id"])
        status, body = self.request(
            "DELETE", "/api/tasks/%s" % foreign["id"], headers=self.member()
        )
        self.assertEqual((status, body["error"]), (403, service.FORBIDDEN))

    def test_restart_adopts_open_brainstorming_and_pauses_open_worker_tasks(self):
        # Records outlive the process; a new host re-attaches Brainstorming
        # tasks (their session is independent) and pauses ordinary calls.
        store = task_api.StandaloneTaskStore(self.home)
        worker = store.admit(
            self.order(), {"worker": {"agent": "codex"}}, self.primary
        )
        discussion = store.admit(
            self.order(executor="brainstorming"),
            {"dispatch_authority": "static", "participants": []},
            self.primary,
        )
        done = store.admit(
            self.order(), {"worker": {"agent": "codex"}}, self.primary
        )
        store.record_result(done["id"], {
            "status": "success", "duration_s": 0.0,
            "token_usage": None, "token_usage_partial": True,
            "cost": None, "cost_partial": True, "native_result": "done",
        })
        host = task_api.DirectTaskHost(self.home)
        seen = []
        with mock.patch.object(
            task_api.brainstorming_tasks, "start_task",
            side_effect=lambda state, task_id, *_a, **_k: (
                seen.append(task_id) or None
            ),
        ):
            outcome = host.adopt_open_tasks(lambda _record: (lambda: {}))
            deadline = time.time() + 5
            while host.is_active(discussion["id"]) and time.time() < deadline:
                time.sleep(0.01)
        self.assertEqual(outcome, {
            "adopted": [discussion["id"]], "closed": []
        })
        self.assertEqual(seen, [discussion["id"]])
        self.assertIsNone(store.record(worker["id"])["result"])
        paused = store.lifecycle(worker["id"])
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["source"], "interrupted")
        self.assertIn("service restart", paused["reason"])
        self.assertIsNone(store.record(discussion["id"])["result"])
        self.assertEqual(store.record(done["id"])["result"]["status"], "success")

    def test_second_order_on_a_busy_work_area_is_refused(self):
        entered, release = threading.Event(), threading.Event()

        class Runner:
            def call(_self, *_args, **_kwargs):
                entered.set()
                release.wait(5)
                return runners.RunnerResult("done", 0, 0.1)

        host = task_api.DirectTaskHost(
            self.home, runner_factory=lambda _config, _workspace: Runner()
        )
        self.start_server(host)
        first = self.request("POST", "/api/tasks", self.order())[1]["task"]
        self.assertTrue(entered.wait(2))
        try:
            status, body = self.request("POST", "/api/tasks", self.order())
            self.assertEqual(
                (status, body["error"]), (409, service.WORK_AREA_BUSY)
            )
        finally:
            release.set()
        self.assertEqual(
            self.wait_record(first["id"])["result"]["status"], "success"
        )
        # Once the tree is free again, a new order is admitted.
        entered.clear()
        second = self.request("POST", "/api/tasks", self.order())[1]["task"]
        self.assertNotEqual(first["id"], second["id"])
        self.assertTrue(entered.wait(2))
        release.set()
        self.wait_record(second["id"])

    def test_direct_interruption_adds_no_retry_or_liveness_claim(self):
        first = self.request("POST", "/api/tasks", self.order())[1]["task"]
        second = self.request("POST", "/api/tasks", self.order())[1]["task"]
        self.assertNotEqual(first["id"], second["id"])
        self.assertIsNone(task_api.StandaloneTaskStore(self.home).record(first["id"])
                          ["result"])
        for method, suffix in (
            ("POST", "start"), ("POST", "retry"), ("POST", "cancel"),
        ):
            path = "/api/tasks/%s%s" % (
                first["id"], "/" + suffix if suffix else ""
            )
            with self.subTest(method=method, path=path):
                self.assertEqual(self.request(method, path, {})[0], 404)
        # Stop and delete exist (operator, 2026-08-18); delete refuses a
        # running task rather than implying any cancel semantics.
        self.assertEqual(
            self.request("DELETE", "/api/tasks/%s" % first["id"])[0], 409
        )


if __name__ == "__main__":
    unittest.main()
