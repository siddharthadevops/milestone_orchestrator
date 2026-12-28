"""Per-milestone Erlang/Elixir selection. No shell evaluation or installs."""

import os
from pathlib import Path
import re
import subprocess


BREW_OPT_DIRS = (Path("/opt/homebrew/opt"), Path("/usr/local/opt"))


class ToolchainError(ValueError):
    pass


def _validate(pins):
    if not isinstance(pins, dict) or set(pins) != {"erlang", "elixir"}:
        raise ToolchainError(".tool-versions requires one Erlang and one Elixir version")
    otp, elixir = pins["erlang"], pins["elixir"]
    if not isinstance(otp, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,3}", otp):
        raise ToolchainError("Expected an exact Erlang version in .tool-versions")
    build = isinstance(elixir, str) and re.fullmatch(
        r"[0-9]+\.[0-9]+\.[0-9]+(?:-otp-([0-9]+))?", elixir
    )
    if not build or (build[1] and build[1] != otp.split(".")[0]):
        raise ToolchainError("Expected an exact Elixir version matching OTP in .tool-versions")


def read_pins(workspace):
    """Only the primary checkout selects the worker's BEAM, never a parent."""
    path = Path(workspace) / ".tool-versions"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as exc:
        raise ToolchainError("Cannot read %s" % path) from exc
    pins = {}
    for line in lines:
        fields = line.partition("#")[0].split()
        if not fields or fields[0] not in ("erlang", "elixir"):
            continue
        if len(fields) != 2 or fields[0] in pins:
            raise ToolchainError("Expected a single %s pin in .tool-versions" % fields[0])
        pins[fields[0]] = fields[1]
    if pins:
        _validate(pins)
    return pins


def _bins(tool, version, alternate=None):
    home = Path.home()
    major = version.split(".")[0]
    roots = []
    for label in dict.fromkeys((version, alternate or version)):
        roots.extend((
            home / ".local/share/beam" / (tool + "-" + label),
            home / ".asdf/installs" / tool / label,
            home / ".local/share/mise/installs" / tool / label,
        ))
    for opt in BREW_OPT_DIRS:
        roots.extend((opt / (tool + "@" + major), opt / tool))
    for root in roots:
        directory = root / "bin"
        programs = ("erl",) if tool == "erlang" else ("elixir", "mix")
        if all(os.access(directory / name, os.X_OK) for name in programs):
            yield directory


# The major displayed by elixir --version does not identify the OTP patch.
_PROBE = """
otp = File.read!(Path.join([:code.root_dir(), "releases", System.otp_release(), "OTP_VERSION"]))
IO.puts("#{String.trim(otp)} #{System.version()}-otp-#{System.build_info().otp_release}")
"""


def worker_env(pins):
    """Only version strings are durable. Resolve and verify them on this host."""
    if not pins:
        return None
    _validate(pins)
    otp, elixir = pins["erlang"], pins["elixir"]
    build = elixir.split("-otp-")[0] + "-otp-" + otp.split(".")[0]
    for erl_bin in _bins("erlang", otp):
        for ex_bin in _bins("elixir", build, elixir):
            prefix = os.pathsep.join(map(str, (ex_bin, erl_bin)))
            env = dict(os.environ, PATH=prefix + os.pathsep + os.environ.get("PATH", os.defpath))
            try:
                result = subprocess.run(
                    [str(ex_bin / "elixir"), "-e", _PROBE], cwd="/", env=env,
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if result.returncode == 0 and result.stdout.strip() == otp + " " + build:
                _protect_login_path(env, prefix)
                return env
    raise ToolchainError(
        "No matching local toolchain for .tool-versions (Erlang %s, Elixir %s). "
        "Install both versions and resume the milestone." % (otp, build)
    )


def _protect_login_path(env, prefix):
    # macOS path_helper puts /usr/local/bin first again in login shells.
    # These startup files are visible to the worker and its children only.
    shell_dir = Path(__file__).resolve().with_name("beam_shell")
    env["ORCH_BEAM_PATH"] = prefix
    if env.get("ZDOTDIR") != str(shell_dir):
        env["ORCH_ZDOTDIR"] = env.get("ZDOTDIR") or str(Path.home())
        env["ZDOTDIR"] = str(shell_dir)
    if env.get("BASH_ENV") != str(shell_dir / "bash_env"):
        env["ORCH_BASH_ENV"] = env.get("BASH_ENV", "")
        env["BASH_ENV"] = str(shell_dir / "bash_env")
