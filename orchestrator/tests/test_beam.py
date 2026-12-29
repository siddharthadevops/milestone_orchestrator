"""Fast checkpoint: local fake toolchains, real child processes, no providers."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from orchestrator import beam, driver, runners, state
from orchestrator.tests.test_run_init import RunInitTestCase


PINS = {"erlang": "29.2.1", "elixir": "1.20.5-otp-29"}
OTHER = {"erlang": "28.5.0.3", "elixir": "1.19.5-otp-28"}


def write_pins(workspace, pins):
    (Path(workspace) / ".tool-versions").write_text(
        "# selected by the primary checkout\nnodejs 22.0.0\n"
        + "".join("%s   %s # pinned\n" % pair for pair in pins.items())
    )


def script(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)


def install(home, pins):
    root = home / ".local/share/beam"
    erlang = root / ("erlang-" + pins["erlang"]) / "bin"
    elixir = root / ("elixir-" + pins["elixir"]) / "bin"
    script(erlang / "erl", 'echo "%s"' % pins["erlang"])
    script(elixir / "elixir", 'echo "$(erl) %s"' % pins["elixir"])
    script(elixir / "mix", 'exec elixir')
    return elixir, erlang


class TestProjectPins(RunInitTestCase):
    def test_only_primary_root_selects_the_pair(self):
        self.seed()
        write_pins(self.repo, PINS)
        write_pins(self.lib, OTHER)
        path = driver.init_run("goal", project=self.binding())
        self.assertEqual(state.load(path)["milestone"]["beam_versions"], PINS)


class TestBeam(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="toolchain with spaces ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ws = self.root / "project"
        self.ws.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.fake = self.root / "ambient"
        script(self.fake / "mix", "echo wrong-toolchain")
        patch = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "PATH": str(self.fake) + os.pathsep + os.defpath,
            "ZDOTDIR": str(self.home),
        })
        patch.start()
        self.addCleanup(patch.stop)
        opts = mock.patch.object(beam, "BREW_OPT_DIRS", ())
        opts.start()
        self.addCleanup(opts.stop)

    def test_no_file_or_unrelated_file_keeps_inheritance(self):
        write_pins(self.root, OTHER)
        self.assertEqual(beam.read_pins(self.ws), {})
        write_pins(self.ws, {})
        self.assertIsNone(beam.worker_env(beam.read_pins(self.ws)))

    def test_no_shell_syntax_paths_duplicates_or_mixed_otp(self):
        path = self.ws / ".tool-versions"
        for bad in ("erlang 28", "erlang 29.2.1 28", "erlang ../29",
                    "erlang 29\nerlang 29", "erlang $(touch marker)"):
            with self.subTest(bad=bad):
                path.write_text(bad + "\nelixir 1.20.5-otp-29\n")
                with self.assertRaises(beam.ToolchainError):
                    driver.init_run("invalid", str(self.ws))
        self.assertFalse((self.ws / "marker").exists())
        self.assertEqual(list(self.ws.iterdir()), [path])

    def test_two_worker_families_independent_and_parent_unchanged(self):
        before = os.environ.copy()
        subjects = []
        for pins in (PINS, OTHER):
            install(self.home, pins)
            cmd = [sys.executable, "-c",
                   "import os, subprocess; print(subprocess.check_output(['mix'], "
                   "text=True).strip(), os.getenv('CLAUDE_CODE_DISABLE_WORKFLOWS', '-'))"]
            env = beam.worker_env(pins)
            env.pop("CLAUDE_CODE_DISABLE_WORKFLOWS", None)
            subjects.append(runners.SubprocessRunner(
                {"codex": cmd, "claude": cmd}, {}, env=env
            ))
        for family in ("codex", "claude"):
            for runner, pins in zip(subjects, (PINS, OTHER)):
                result = runner.call(family, "test", str(self.ws))
                self.assertEqual(result.exit_code, 0)
                self.assertEqual(result.text.strip(), "%s %s %s" % (
                    pins["erlang"], pins["elixir"], "1" if family == "claude" else "-"
                ))
        self.assertEqual(os.environ, before)

    def test_login_shells_reapply_pins_after_existing_profiles(self):
        install(self.home, PINS)
        for shell, profile in (("zsh", ".zprofile"), ("bash", "old_env")):
            with self.subTest(shell=shell):
                executable = shutil.which(shell)
                if not executable:
                    continue
                (self.home / profile).write_text(
                    'export PATH="$WRONG_BIN:$PATH"\nexport ORIGINAL_LOADED=yes\n'
                )
                with mock.patch.dict(os.environ, {
                    "BASH_ENV": str(self.home / "old_env"), "WRONG_BIN": str(self.fake),
                }):
                    env = beam.worker_env(PINS)
                child = subprocess.run(
                    [executable, "-lc", 'echo "$ORIGINAL_LOADED"; mix'],
                    cwd=self.ws, env=env, text=True, capture_output=True, timeout=10,
                )
                self.assertEqual(child.returncode, 0, child.stderr)
                self.assertEqual(child.stdout.strip().splitlines()[-2:],
                                 ["yes", "29.2.1 1.20.5-otp-29"])

    def test_child_shells_keep_a_command_the_caller_put_first(self):
        install(self.home, PINS)
        stand_in = self.root / "stand in"
        script(stand_in / "mix", "echo stand-in")
        env = beam.worker_env(PINS)
        env["PATH"] = str(stand_in) + os.pathsep + env["PATH"]
        for shell in ("bash", "zsh"):
            executable = shutil.which(shell)
            if not executable:
                continue
            nested = self.root / ("nested-" + shell)
            nested.write_text("#!%s\nmix\n" % executable)
            nested.chmod(0o755)
            for command in ("mix", '"%s"' % nested):
                with self.subTest(shell=shell, command=command):
                    child = subprocess.run(
                        [executable, "-c", command], cwd=self.ws, env=env,
                        text=True, capture_output=True, timeout=10,
                    )
                    self.assertEqual(child.returncode, 0, child.stderr)
                    self.assertEqual(child.stdout.strip(), "stand-in")

    def test_startup_files_of_child_shells_only_add_directories_behind(self):
        install(self.home, PINS)
        other = self.root / "other tools"
        other.mkdir()
        for shell, startup in (("zsh", ".zshenv"), ("bash", "old_env")):
            executable = shutil.which(shell)
            if not executable:
                continue
            (self.home / startup).write_text(
                'export PATH="$WRONG_BIN:${PATH%:*}:/new:${PATH##*:}:/last"\n'
                'export ORIGINAL_LOADED=yes\n'
            )
            with mock.patch.dict(os.environ, {
                "BASH_ENV": str(self.home / "old_env"), "WRONG_BIN": str(self.fake),
            }):
                env = beam.worker_env(PINS)
            pinned = env["PATH"]
            for received in (pinned, str(other) + os.pathsep + pinned):
                with self.subTest(shell=shell, received=received):
                    child = subprocess.run(
                        [executable, "-c", 'echo "$ORIGINAL_LOADED"; mix; echo "$PATH"'],
                        cwd=self.ws, env=dict(env, PATH=received),
                        text=True, capture_output=True, timeout=10,
                    )
                    self.assertEqual(child.returncode, 0, child.stderr)
                    self.assertEqual(child.stdout.splitlines(), [
                        "yes", "29.2.1 1.20.5-otp-29",
                        received + ":/new:/last",
                    ])

    def test_versions_frozen_on_resume_with_no_host_environment_in_state(self):
        install(self.home, PINS)
        write_pins(self.ws, PINS)
        path = driver.init_run("test", str(self.ws))
        write_pins(self.ws, OTHER)
        subject = driver.Driver(path)
        subject._prepare_worker_env()
        self.assertIn("elixir-1.20.5-otp-29/bin", subject.runner.env["PATH"])
        saved = state.load(path)
        self.assertEqual(saved["milestone"]["beam_versions"], PINS)
        self.assertNotIn(str(self.home), Path(path).read_text())
        saved["milestone"]["beam_versions"] = OTHER
        with self.assertRaises(state.HistoryRewriteError):
            state.save(path, saved)

    def test_literal_elixir_install_name_still_checks_the_build(self):
        elixir, _ = install(self.home, PINS)
        destination = self.home / ".asdf/installs/elixir/1.20.5"
        destination.parent.mkdir(parents=True)
        elixir.parent.rename(destination)
        env = beam.worker_env(dict(PINS, elixir="1.20.5"))
        self.assertEqual(shutil.which("mix", path=env["PATH"]),
                         str(destination / "bin/mix"))

    def test_missing_installation_and_wrong_patch_block_before_dispatch(self):
        write_pins(self.ws, PINS)
        path = driver.init_run("test", str(self.ws))
        for missing in (True, False):
            with self.subTest(missing=missing):
                if not missing:
                    _, erl = install(self.home, PINS)
                    script(erl / "erl", "echo 29.0.1")
                subject = driver.Driver(path)
                with mock.patch.object(subject.runner, "call") as call:
                    action, reason = subject.step()
                    self.assertEqual(action.type, driver.A_FAILED)
                    call.assert_not_called()
                self.assertIn("29.2.1", reason)
                saved = state.load(path)
                self.assertEqual(saved["failure"]["type"], "orchestrator")
                state.resume_run(saved)
                state.save(path, saved)

    def test_already_running_panel_can_launch_a_fresh_milestone(self):
        install(self.home, PINS)
        write_pins(self.ws, PINS)
        path = self.old_panel_state(started=False)
        subject = driver.Driver(path)
        subject._prepare_worker_env()
        self.assertEqual(state.load(path)["milestone"]["beam_versions"], PINS)
        self.assertIn("erlang-29.2.1/bin", subject.runner.env["PATH"])

    def test_old_panel_failure_cannot_resume_on_the_wrong_runtime(self):
        path = self.old_panel_state(started=False)
        (self.ws / ".tool-versions").write_text("elixir incompatible\n")
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                subject = driver.Driver(path)
                action, _ = subject.step()
                self.assertEqual(action.type, driver.A_FAILED)
                saved = state.load(path)
                state.resume_run(saved)
                state.save(path, saved)
        install(self.home, PINS)
        write_pins(self.ws, PINS)
        driver.Driver(path)._prepare_worker_env()
        self.assertEqual(state.load(path)["milestone"]["beam_versions"], PINS)

    def test_preexisting_milestone_never_reads_or_binds_versions(self):
        path = self.old_panel_state(started=True)
        subject = driver.Driver(path)
        before = Path(path).read_bytes()
        with mock.patch.object(beam, "read_pins", side_effect=AssertionError):
            subject._prepare_worker_env()
        self.assertIsNone(subject.runner.env)
        self.assertEqual(Path(path).read_bytes(), before)

    def old_panel_state(self, started):
        saved = state.new_state("test", str(self.ws), driver.load_config())
        for event in ("initialized", "project_resolved", "staffing_session_bound"):
            state.append_event(saved, event)
        if started:
            state.append_event(saved, "worker_called")
        path = driver.default_state_path(str(self.ws))
        state.save_new(path, saved)
        return path
