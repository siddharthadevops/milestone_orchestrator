"""Standalone service lifecycle for product-neutral Brainstorming sessions.

This module deliberately owns no milestone state.  It binds an authenticated
caller to one Brainstorming SessionStore record, launches one independent
lifecycle process, projects durable progress for polling, and composes a
target-safe pause that can resume under the same session identity.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unicodedata
from dataclasses import dataclass
from datetime import datetime

from orchestrator import beam, brainstorming
from orchestrator import brainstorming_coordination as coordination
from orchestrator import brainstorming_execution as execution
from orchestrator import driver, errclass, kvstore, pricing, prompt_sets, registry
from orchestrator import runners, session_calls, session_repository, staffing

try:
    import fcntl
except ImportError:  # pragma: no cover - the production service is POSIX
    fcntl = None


SCHEMA_VERSION = 1
CURRENT_PROFILE_TASK_CALLER_PREFIX = "task-profile:"
SERVICE_DIRNAME = "brainstorming"
REGISTRY_FILENAME = "sessions.json"
STATE_DIRNAME = "state"
LOGS_DIRNAME = "logs"
STOP_WAIT_S = 5.0

INVALID_REQUEST = "invalid_brainstorming_request"
UNKNOWN_SESSION = "unknown_brainstorming_session"
TARGET_IN_USE = "brainstorming_target_in_use"
STOP_INCOMPLETE = "brainstorming_stop_incomplete"
SESSION_RUNNING = "brainstorming_session_running"
EXTERNAL_INTERVENTION_CONFLICT = "brainstorming_external_intervention_conflict"
FLOOR_INTERVENTION_CONFLICT = "brainstorming_floor_intervention_conflict"
CONTINUATION_CONFLICT = "brainstorming_continuation_conflict"
UNAVAILABLE = "brainstorming_unavailable"
_PROJECT_REQUEST_ERRORS = {
    "invalid_project",
    "invalid_name",
    "unknown_work_area",
    "malformed_work_area",
    "workspace_mismatch",
    "missing_primary_path",
    "missing_additional_root",
}

_REGISTRY_LOCKS = {}
_REGISTRY_LOCKS_GUARD = threading.Lock()
_CHILDREN = {}  # pid -> (home, session_id, Popen-compatible process)
_CHILDREN_LOCK = threading.Lock()


class PublicLifecycleError(RuntimeError):
    """One intentionally small, non-diagnostic public lifecycle refusal."""

    def __init__(self, status, code):
        RuntimeError.__init__(self, code)
        self.status = status
        self.code = code


class LifecycleStop(BaseException):
    """Internal asynchronous stop delivered to the lifecycle process."""


@dataclass
class GatedLaunch:
    process: object
    release: object
    abort: object


def service_directory(home):
    return os.path.join(os.path.abspath(home), SERVICE_DIRNAME)


def state_directory(home):
    return os.path.join(service_directory(home), STATE_DIRNAME)


def registry_path(home):
    return os.path.join(service_directory(home), REGISTRY_FILENAME)


def _registry_lock_path(home):
    return registry_path(home) + ".lock"


def _registry_thread_lock(path):
    with _REGISTRY_LOCKS_GUARD:
        lock = _REGISTRY_LOCKS.get(path)
        if lock is None:
            lock = threading.RLock()
            _REGISTRY_LOCKS[path] = lock
        return lock


@contextlib.contextmanager
def _locked_registry(home):
    path = _registry_lock_path(home)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with _registry_thread_lock(path):
        handle = open(path, "a+", encoding="utf-8")
        try:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            handle.close()


def _new_registry():
    return {"schema_version": SCHEMA_VERSION, "sessions": []}


def _validate_target_identity(identity):
    brainstorming._exact_keys(
        identity, ("device", "inode", "tail"), (), "target_identity"
    )
    if (
        type(identity["device"]) is not int
        or identity["device"] < 0
        or type(identity["inode"]) is not int
        or identity["inode"] < 0
        or not isinstance(identity["tail"], list)
        or any(not isinstance(item, str) for item in identity["tail"])
    ):
        raise RuntimeError("invalid Brainstorming service registry")
    return copy.deepcopy(identity)


def _validate_record(record):
    has_target_path = "target_path" in record
    has_target_identity = "target_identity" in record
    if has_target_path is not has_target_identity:
        raise RuntimeError("invalid Brainstorming service registry")
    brainstorming._exact_keys(
        record,
        (
            "id",
            "caller",
            "project",
            "work_area",
            "pid",
            "created_at",
            "runtime",
            "execution_context",
        ) + (
            ("target_path", "target_identity")
            if has_target_path else ()
        ),
        # The staffing router's durable binding on this registry. Presence of
        # `staffing_session` says the router staffs the automatic calls; its
        # value is the session they resolve through, or `None` for the default
        # document. Historical production records may also carry a frozen
        # `staffing_material`; it remains readable but no longer routes calls.
        ("staffing_session", "staffing_material", "prompt_set"),
        "service_record",
    )
    try:
        kvstore.validate_fragment(record["id"], "session_id")
        brainstorming._text(record["caller"], "service_record.caller")
        if has_target_path:
            brainstorming._text(
                record["target_path"], "service_record.target_path"
            )
        brainstorming._text(
            record["created_at"], "service_record.created_at"
        )
    except (ValueError, brainstorming.ContractError) as exc:
        raise RuntimeError("invalid Brainstorming service registry") from exc
    project = record["project"]
    work_area = record["work_area"]
    if (project is None) != (work_area is None):
        raise RuntimeError("invalid Brainstorming service registry")
    if project is not None:
        try:
            brainstorming._text(project, "service_record.project")
            brainstorming._text(work_area, "service_record.work_area")
        except brainstorming.ContractError as exc:
            raise RuntimeError(
                "invalid Brainstorming service registry"
            ) from exc
    pid = record["pid"]
    if pid is not None and (type(pid) is not int or pid <= 0):
        raise RuntimeError("invalid Brainstorming service registry")
    if "prompt_set" in record:
        try:
            prompt_sets.validate_name(record["prompt_set"])
        except prompt_sets.PromptSetError as exc:
            raise RuntimeError(
                "invalid Brainstorming service registry"
            ) from exc
    if "staffing_session" in record:
        session = record["staffing_session"]
        if session is not None and (
            not isinstance(session, str) or not session.strip()
        ):
            raise RuntimeError("invalid Brainstorming service registry")
    if "staffing_material" in record:
        if "staffing_session" not in record:
            raise RuntimeError("invalid Brainstorming service registry")
        material = record["staffing_material"]
        if material is not None and not isinstance(material, str):
            raise RuntimeError("invalid Brainstorming service registry")
        try:
            if material is not None:
                material.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise RuntimeError(
                "invalid Brainstorming service registry"
            ) from exc
    if has_target_identity:
        _validate_target_identity(record["target_identity"])
    try:
        brainstorming._json_copy(record["runtime"], "service_record.runtime")
        brainstorming._json_copy(
            record["execution_context"],
            "service_record.execution_context",
        )
    except brainstorming.ContractError as exc:
        raise RuntimeError("invalid Brainstorming service registry") from exc
    if not has_target_path:
        context = record["execution_context"]
        workspace = (
            context.get("workspace_path")
            if isinstance(context, dict) else None
        )
        if (
            not isinstance(workspace, str)
            or not workspace
            or os.path.abspath(workspace) != workspace
        ):
            raise RuntimeError("invalid Brainstorming service registry")
    return copy.deepcopy(record)


def _load_registry(home):
    path = registry_path(home)
    if not os.path.exists(path):
        return _new_registry()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError) as exc:
        raise RuntimeError("invalid Brainstorming service registry") from exc
    if (
        not isinstance(document, dict)
        or set(document) != {"schema_version", "sessions"}
        or document["schema_version"] != SCHEMA_VERSION
        or not isinstance(document["sessions"], list)
    ):
        raise RuntimeError("invalid Brainstorming service registry")
    seen = set()
    sessions = []
    unrecognized = []
    for record in document["sessions"]:
        try:
            checked = _validate_record(record)
        except (RuntimeError, ValueError, brainstorming.ContractError):
            # A record another writer generation shaped differently must not
            # poison every other session's read: one foreign-schema record in
            # the shared registry took a whole run down mid-wait (2026-08-21).
            # Reads skip it, saves carry it through verbatim, and only its
            # own writer generation interprets it.
            unrecognized.append(copy.deepcopy(record))
            continue
        if checked["id"] in seen:
            raise RuntimeError("invalid Brainstorming service registry")
        seen.add(checked["id"])
        sessions.append(checked)
    return {
        "schema_version": SCHEMA_VERSION,
        "sessions": sessions,
        "unrecognized_sessions": unrecognized,
    }


def _save_registry(home, document):
    checked = _new_registry()
    seen = set()
    for record in document.get("sessions", []):
        record = _validate_record(record)
        if record["id"] in seen:
            raise RuntimeError("invalid Brainstorming service registry")
        seen.add(record["id"])
        checked["sessions"].append(record)
    # Records this generation could not read are preserved byte-for-byte:
    # tolerating them on load and dropping them on save would silently
    # delete another generation's sessions.
    for record in document.get("unrecognized_sessions", []):
        checked["sessions"].append(copy.deepcopy(record))
    directory = service_directory(home)
    os.makedirs(directory, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=".brainstorming-sessions-", suffix=".json", dir=directory
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(
                checked,
                handle,
                ensure_ascii=False,
                sort_keys=True,
                indent=2,
            )
            handle.write("\n")
        os.replace(temporary, registry_path(home))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _find_record(document, session_id):
    for record in document["sessions"]:
        if record["id"] == session_id:
            return record
    return None


def _new_session_id():
    return "bs-" + secrets.token_hex(16)


def validate_create_body(body):
    """Validate the exact caller-owned creation shape."""
    try:
        brainstorming._exact_keys(
            body,
            ("request", "participants", "closure_policy"),
            # One optional staffing session, at the top level, as inherited
            # context: the discussion's automatic calls resolve through the
            # session the caller names, and never through a document copied
            # into this body or a second staffing value. Absent — like
            # explicitly null — is the default document, not "no router".
            # The caller's access to the named session is decided by the
            # route, which is the only place that knows who is asking.
            ("project", "work_area", "create_target_parents",
             "staffing_session", "prompt_set"),
            "brainstorming create body",
        )
        request = brainstorming.validate_request(body["request"])
        for field in (
            ("workspace_path",)
            if brainstorming.target_free_repository_request(request) else
            ("workspace_path", "target_path")
        ):
            if "\x00" in request[field]:
                raise brainstorming.ContractError(
                    "request.%s is not a valid filesystem path" % field
                )
        raw_participants = body["participants"]
        if not isinstance(raw_participants, list):
            raise brainstorming.ContractError(
                "participants must be an ordered list"
            )
        participants = []
        ids = set()
        initial_count = 0
        contrary_count = 0
        common_sense_count = 0
        for index, participant in enumerate(raw_participants):
            context = "participants[%d]" % index
            # A caller may pin what a seat is staffed with — its model
            # family, and the model/effort that seat runs at. All three
            # stay OPTIONAL: omitted, the service resolves the family by
            # rotation and the family's own defaults, exactly as before.
            delivery = participant.get("delivery")
            if delivery == "llm":
                brainstorming._exact_keys(
                    participant,
                    ("id", "role", "delivery"),
                    ("model_family", "model", "effort"),
                    context,
                )
            elif delivery == "external":
                brainstorming._exact_keys(
                    participant,
                    ("id", "role", "delivery", "external_provider"),
                    ("model_family", "model", "effort"),
                    context,
                )
                if participant["external_provider"] not in (
                    "narrator",
                    "manual",
                ):
                    raise brainstorming.ContractError(
                        "%s.external_provider is invalid" % context
                    )
                if (
                    participant["external_provider"] == "narrator"
                    and participant.get("role") != "common_sense"
                ):
                    raise brainstorming.ContractError(
                        "%s narrator delivery requires the common_sense "
                        "role" % context
                    )
                if (
                    participant["external_provider"] == "manual"
                    and any(
                        field in participant
                        for field in ("model_family", "model", "effort")
                    )
                ):
                    raise brainstorming.ContractError(
                        "%s manual delivery cannot configure a model" % context
                    )
            else:
                raise brainstorming.ContractError(
                    "%s.delivery is invalid" % context
                )
            participant_id = brainstorming._text(
                participant["id"], "%s.id" % context
            )
            if participant_id in ids:
                raise brainstorming.ContractError(
                    "participant ids must be unique"
                )
            if participant["role"] not in brainstorming.ROLES:
                raise brainstorming.ContractError(
                    "%s.role is invalid" % context
                )
            ids.add(participant_id)
            initial_count += participant["role"] == "initial_position"
            contrary_count += participant["role"] == "contrary_position"
            common_sense_count += participant["role"] == "common_sense"
            checked_participant = {
                "id": participant_id,
                "role": participant["role"],
                "delivery": delivery,
            }
            if delivery == "external":
                if participant["role"] == "initial_position":
                    raise brainstorming.ContractError(
                        "an external participant cannot own the target"
                    )
                checked_participant["external_provider"] = participant[
                    "external_provider"
                ]
            for field in ("model_family", "model", "effort"):
                if field in participant:
                    checked_participant[field] = brainstorming._text(
                        participant[field], "%s.%s" % (context, field)
                    )
            participants.append(checked_participant)
        if (
            initial_count != 1
            or contrary_count < 1
            or common_sense_count > 1
        ):
            raise brainstorming.ContractError(
                "participants require exactly one initial position, at "
                "least one contrary position, and at most one common-sense "
                "participant"
            )
        policy = body["closure_policy"]
        if policy not in brainstorming.CLOSURE_POLICIES:
            raise brainstorming.ContractError("closure_policy is invalid")
        has_project = "project" in body
        has_work_area = "work_area" in body
        if has_project != has_work_area:
            raise brainstorming.ContractError(
                "project and work_area must be supplied together"
            )
        project = work_area = None
        if has_project:
            project = brainstorming._text(body["project"], "project")
            work_area = brainstorming._text(body["work_area"], "work_area")
        # Opt-in mkdir of the target's missing parent folders at creation
        # (the panel's "New" flow: a fresh session folder under an existing
        # directory). Absent or false keeps the historical refusal: a
        # target whose parent does not exist is an invalid request.
        create_parents = body.get("create_target_parents", False)
        if type(create_parents) is not bool:
            raise brainstorming.ContractError(
                "create_target_parents must be a boolean"
            )
        if (
            brainstorming.target_free_repository_request(request)
            and create_parents
        ):
            raise brainstorming.ContractError(
                "target-free repository requests cannot create target parents"
            )
        staffing_session = body.get("staffing_session")
        if staffing_session is not None:
            staffing_session = brainstorming._text(
                staffing_session, "staffing_session"
            )
        try:
            prompt_set = prompt_sets.validate_name(
                body.get("prompt_set", prompt_sets.DEFAULT_SET_NAME)
            )
        except prompt_sets.PromptSetError as exc:
            raise brainstorming.ContractError(
                "prompt_set is invalid"
            ) from exc
        return {
            "request": request,
            "participants": participants,
            "closure_policy": policy,
            "project": project,
            "work_area": work_area,
            "create_target_parents": create_parents,
            "staffing_session": staffing_session,
            "prompt_set": prompt_set,
        }
    except (TypeError, ValueError, brainstorming.ContractError) as exc:
        raise PublicLifecycleError(400, INVALID_REQUEST) from exc


def _resolve_creation_context(home, checked, project_record):
    request = checked["request"]
    if checked["project"] is None:
        workspace = os.path.abspath(request["workspace_path"])
        if not os.path.isdir(workspace):
            raise PublicLifecycleError(400, INVALID_REQUEST)
        context = {
            "workspace_path": workspace,
            "project": None,
            "work_area": None,
            "primary": None,
            "additional": [],
        }
        return context, driver.load_config(None)

    if (
        not isinstance(project_record, dict)
        or project_record.get("slug") != checked["project"]
    ):
        raise PublicLifecycleError(404, "unknown_project")
    binding = {
        "directory": registry.projects_base(home),
        "project": checked["project"],
        "work_area": checked["work_area"],
    }
    if project_record.get("defaults") is not None:
        binding["defaults"] = project_record["defaults"]
    try:
        workspace, project_block, config = driver._resolve_project_binding(
            binding,
            request["workspace_path"],
            None,
        )
    except driver.ProjectResolutionError as exc:
        if exc.cause in _PROJECT_REQUEST_ERRORS:
            raise PublicLifecycleError(400, exc.cause) from exc
        raise PublicLifecycleError(503, UNAVAILABLE) from exc
    except (TypeError, ValueError) as exc:
        raise PublicLifecycleError(400, INVALID_REQUEST) from exc
    context = {
        "workspace_path": workspace,
        "project": project_block["project"],
        "work_area": project_block["work_area"],
        "primary": project_block["primary"],
        "additional": project_block["additional"],
    }
    return context, config


def _executable_available(argv, workspace):
    if not argv or not isinstance(argv[0], str) or not argv[0].strip():
        return False
    executable = argv[0].replace("{workspace}", workspace)
    if os.path.sep in executable:
        candidate = executable
        if not os.path.isabs(candidate):
            candidate = os.path.join(workspace, candidate)
        return os.path.isfile(candidate) and os.access(candidate, os.X_OK)
    search_path = os.environ.get("PATH")
    if search_path is not None:
        search_path = os.pathsep.join(
            item if os.path.isabs(item) else os.path.join(workspace, item)
            for item in search_path.split(os.pathsep)
        )
    return shutil.which(executable, path=search_path) is not None


# ---------------------------------------------------------------------------
# Staffing: the owner's session decides every automatic call
#
# Brainstorming chooses its people, their order, their rounds and its
# agreement rule. It no longer chooses the intelligence behind an automatic
# seat: a router-backed discussion inherits ONE staffing session from its
# owner and asks it immediately before every physical provider call. A
# The session's material is the milestone's theme. Session and document edits
# reach the next call — a later turn, a closure vote, the failure classifier,
# or the agreed production effect — while calls already made stay unchanged.
#
# Nothing here is a snapshot. The roster still records a family per seat
# because the durable run config has always carried one, and that entry is
# the router's answer at creation, kept for the read-only view and for the
# binding key. It decides nothing: every dispatch resolves again.


class _SeatStaffing:
    """One seat's live staffing, resolved afresh at every physical call.

    Callable, so the execution seam uses it exactly as it uses any other
    current-participant resolver, and it carries the LAST answer's fallback
    note beside itself — the milestone driver's own dispatch-resolver shape
    — so the activity entry for that call can say the default document
    answered without the answer growing a fourth key. Milestone material is
    read from the session at each call too; standalone sessions keep their
    existing resolver semantics.
    """

    def __init__(
        self,
        home,
        session,
        role,
        index,
        families,
        round_number=None,
        milestone_material=False,
    ):
        self.home = home
        self.session = session
        self.role = role
        self.index = index
        self.families = tuple(families or ())
        self.milestone_material = bool(milestone_material)
        # Fixed for a seat whose action has no discussion round of its own
        # (the failure classifier); otherwise the caller supplies it.
        self.round_number = round_number
        self.staffing_fallback = None

    def __call__(self, round_number=1):
        resolution = staffing.resolve(
            self.home,
            self.session,
            self.role,
            index=self.index,
            round=(
                self.round_number if self.round_number is not None
                else round_number
            ),
            material=(
                staffing.session_material(self.home, self.session)
                if self.milestone_material else None
            ),
            families=list(self.families),
        )
        self.staffing_fallback = resolution.staffing_fallback
        return dict(resolution.answer)

    def as_dispatch(self):
        """The same live answer as ``(family, model, effort)``.

        The shape the shared failure classifier's dispatch hook already
        takes from the milestone driver, so the classifier seam needs no
        second resolver of its own.
        """
        def dispatch():
            answer = self()
            return answer["agent"], answer["model"], answer["effort"]

        return dispatch


def _seat_positions(participants):
    """Each participant's 1-based position in the persisted roster.

    The seat index the router is asked for: `brainstorm 1` is the roster's
    first seat, `2` the second, `3` the third. The standard milestone
    roster is therefore Initial Position, Contrary Position, Dante.
    """
    return {
        participant["id"]: index
        for index, participant in enumerate(participants, start=1)
    }


def _router_roster_families(staffing_binding, families):
    """The family each persisted Brainstorming roster position describes.

    Creating a discussion dispatches nothing.  It therefore uses the public
    descriptive family read, which can answer an unhonourable declared split,
    and leaves the split judgement to each later physical call.  A document
    may omit a roster position; that position inherits role index 1 exactly as
    resolution does.
    """
    material = (
        staffing.session_material(
            staffing_binding["home"], staffing_binding["session"]
        )
        if staffing_binding.get("milestone_material") else None
    )
    try:
        seats = staffing.session_seats(
            staffing_binding["home"],
            staffing_binding["session"],
            "brainstorm",
            material=material,
            families=families,
        )
        seat_families = staffing.session_seat_families(
            staffing_binding["home"],
            staffing_binding["session"],
            "brainstorm",
            material=material,
            families=families,
        )
    except staffing.StaffingError as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc
    by_index = dict(zip(seats, seat_families))
    return by_index, by_index[1]


def _runtime_document(
    config, families, commands, timeouts, model_defaults,
    executors, external_providers,
):
    """The runtime the lifecycle child rebuilds its bindings from.

    One assembly for both selection rules — the roster's own pins and
    rotation, and the router's per-seat answer — so the two can only differ
    in WHO fills a seat, never in what the child is handed.
    """
    runtime = {
        "families_order": families,
        "commands": {
            family: copy.deepcopy(commands[family]) for family in families
        },
        "timeouts": {
            family: copy.deepcopy(timeouts.get(family))
            for family in families
            if family in timeouts
        },
        "model_defaults": {
            family: copy.deepcopy(model_defaults.get(family) or {})
            for family in families
        },
        "executors": executors,
        "external_providers": external_providers,
        "worker_stall_window_s": config.get("worker_stall_window_s"),
        "worker_stall_min_cpu_s": config.get("worker_stall_min_cpu_s"),
        "error_classifier": bool(config.get("error_classifier", True)),
        # How each family is paid for, so a discussion turn's price carries
        # the same two readings the milestone side records.
        "billing": copy.deepcopy(config.get("billing") or {}),
    }
    try:
        return brainstorming._json_copy(runtime, "runtime")
    except brainstorming.ContractError as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc


def _runtime_and_roster(
    config,
    participants,
    closure_policy,
    workspace,
    static_binding=False,
    staffing_binding=None,
):
    commands = config.get("commands")
    order = config.get("families_order")
    if (
        not isinstance(commands, dict)
        or (not static_binding and not isinstance(order, list))
    ):
        raise PublicLifecycleError(503, UNAVAILABLE)
    # A router-backed session reads no configured default, so it does not
    # read one to judge it either: the model and the effort come from the
    # session's document before every call, discovery below skips these
    # entries, and the runtime is built from an empty map. A retired input
    # that decides nothing must not be able to refuse a create either — a
    # non-object left in this key by a generic settings editor would take
    # down every discussion in the project over a value none of them uses.
    model_defaults = (
        {}
        if static_binding or staffing_binding is not None
        else (config.get("model_defaults") or {})
    )
    if not isinstance(model_defaults, dict):
        raise PublicLifecycleError(503, UNAVAILABLE)
    timeouts = config.get("timeouts") or {}
    if not isinstance(timeouts, dict):
        raise PublicLifecycleError(503, UNAVAILABLE)
    probe = runners.SubprocessRunner(
        commands,
        timeouts,
        participant_process_factory=_spawn_participant,
    )
    families = []
    if static_binding:
        pinned_by_family = {}
        for participant in participants:
            if (
                participant["delivery"] == "external"
                and participant.get("external_provider") != "narrator"
            ):
                continue
            try:
                family = brainstorming._text(
                    participant.get("model_family"),
                    "static participant.model_family",
                )
                model = brainstorming._text(
                    participant.get("model"), "static participant.model"
                )
                effort = brainstorming._text(
                    participant.get("effort"), "static participant.effort"
                )
            except brainstorming.ContractError as exc:
                raise PublicLifecycleError(503, UNAVAILABLE) from exc
            pinned_by_family.setdefault(family, []).append((model, effort))
        for family, pins in pinned_by_family.items():
            if (
                family not in commands
                or not probe.supports_session_continuation(family)
            ):
                raise PublicLifecycleError(503, UNAVAILABLE)
            for model, effort in pins:
                try:
                    argv = runners.apply_model_effort(
                        commands[family], model, effort
                    )
                except (TypeError, ValueError, runners.RunnerError) as exc:
                    raise PublicLifecycleError(503, UNAVAILABLE) from exc
                if not _executable_available(argv, workspace):
                    raise PublicLifecycleError(503, UNAVAILABLE)
            if any(pin != pins[0] for pin in pins[1:]):
                raise PublicLifecycleError(503, UNAVAILABLE)
            model_defaults[family] = {
                "model": pins[0][0],
                "effort": pins[0][1],
            }
            families.append(family)
    else:
        for family in order:
            if (
                not isinstance(family, str)
                or family in families
                or not probe.supports_session_continuation(family)
            ):
                continue
            if staffing_binding is not None:
                # Router law reaches discovery too. What makes a family
                # runnable for a router-backed session is its command
                # template, not a configured default: the model and the
                # effort come from the session's document immediately
                # before every call. Filling the template here would let a
                # retired input decide which families the document may
                # assign — a family without defaults would silently vanish
                # from the set the seats resolve against, and the runtime
                # below drops those same defaults precisely so no second
                # answer survives. Only the shape apply_model_effort itself
                # requires is checked.
                argv = commands[family]
                if any(not isinstance(item, str) for item in argv):
                    continue
            else:
                defaults = model_defaults.get(family) or {}
                if not isinstance(defaults, dict):
                    continue
                model = defaults.get("model")
                effort = defaults.get("effort")
                try:
                    argv = runners.apply_model_effort(
                        commands[family], model, effort
                    )
                except (TypeError, ValueError, runners.RunnerError):
                    continue
            if _executable_available(argv, workspace):
                families.append(family)
    if not families:
        raise PublicLifecycleError(503, UNAVAILABLE)

    # One executor binding per SEAT, not per family: two seats on the same
    # family may legitimately resolve different live models, and the roster's
    # executor_ref is the only key the sealed execution seam looks a binding
    # up by.
    def seat_ref(family, participant_id):
        return "brainstorming-%s-%s" % (family, participant_id)

    if staffing_binding is not None:
        return _router_runtime_and_roster(
            config,
            participants,
            closure_policy,
            staffing_binding,
            families,
            commands,
            timeouts,
            seat_ref,
        )

    # Delivery and role are independent. LLM seats are resolved against the
    # installed families; external seats receive one stable connector ref.
    eligible = []
    selected = []
    rotation = 0
    for participant in participants:
        if participant["delivery"] == "external":
            external_ref = "brainstorming-external-%s" % participant["id"]
            entry = {
                "id": participant["id"],
                "role": participant["role"],
                "delivery": "external",
                "external_ref": external_ref,
            }
            selected.append(entry)
            eligible.append(copy.deepcopy(entry))
            continue
        seat_families = (
            [participant["model_family"]]
            if participant.get("model_family") is not None
            else families
        )
        for family in seat_families:
            if family not in families:
                raise PublicLifecycleError(400, INVALID_REQUEST)
            eligible.append(
                {
                    "id": participant["id"],
                    "role": participant["role"],
                    "delivery": "llm",
                    "executor_ref": seat_ref(family, participant["id"]),
                    "model_family": family,
                }
            )
        pinned = participant.get("model_family")
        if pinned is None:
            family = families[rotation % len(families)]
            rotation += 1
        elif pinned in families:
            family = pinned
        else:
            raise PublicLifecycleError(400, INVALID_REQUEST)
        selected.append(
            {
                "id": participant["id"],
                "role": participant["role"],
                "delivery": "llm",
                "executor_ref": seat_ref(family, participant["id"]),
                "model_family": family,
            }
        )
    # The rotation is pin-blind, so pins can herd every seat onto one
    # family (lead pinned codex + a default seat: rotation hands the
    # default seat codex too) — a shape the sealed cross-family rule then
    # rightly refuses, blaming the caller for the service's own choice.
    # While an unpinned seat can still diversify, flip the last one to
    # the first other available family; a roster with no pins is never
    # herded (indexes 0 and 1 already differ), so this changes nothing
    # for the historical path.
    selected_llms = [
        entry for entry in selected if entry["delivery"] == "llm"
    ]
    if len(families) > 1 and selected_llms and len(
        {entry["model_family"] for entry in selected_llms}
    ) == 1:
        mono = selected_llms[0]["model_family"]
        for participant, entry in zip(
            reversed(participants), reversed(selected)
        ):
            if (
                participant["delivery"] == "llm"
                and participant.get("model_family") is None
            ):
                family = next(f for f in families if f != mono)
                entry["model_family"] = family
                entry["executor_ref"] = seat_ref(family, entry["id"])
                break
    try:
        run_config = brainstorming.resolve_run_config(
            selected, closure_policy, eligible
        )
    except brainstorming.ContractError as exc:
        # A roster the caller pinned into a shape the sealed rules refuse
        # (notably same-family while a cross-family one is eligible) is a
        # bad request; only an unpinned roster failing here is a fault of
        # the service's own rotation.
        if any(
            participant.get("model_family") is not None
            for participant in participants
        ):
            raise PublicLifecycleError(400, INVALID_REQUEST) from exc
        raise PublicLifecycleError(503, UNAVAILABLE) from exc
    # Each seat's resolved model/effort, recorded once so the lifecycle
    # child rebuilds the exact same bindings without re-deriving them.
    executors = {}
    external_providers = {}
    for participant, entry in zip(participants, selected):
        if entry["delivery"] == "llm":
            family = entry["model_family"]
            binding_ref = entry["executor_ref"]
        elif participant["external_provider"] == "narrator":
            family = participant.get("model_family") or families[0]
            if family not in families:
                raise PublicLifecycleError(400, INVALID_REQUEST)
            binding_ref = entry["external_ref"]
        else:
            external_providers[entry["external_ref"]] = {"kind": "manual"}
            continue
        defaults = model_defaults.get(family) or {}
        executors[binding_ref] = {
            "model_family": family,
            "model": participant.get("model") or defaults.get("model"),
            "effort": participant.get("effort") or defaults.get("effort"),
        }
        if entry["delivery"] == "external":
            external_providers[entry["external_ref"]] = {
                "kind": "narrator",
                "model_family": family,
            }
    runtime = _runtime_document(
        config, families, commands, timeouts, model_defaults,
        executors, external_providers,
    )
    return runtime, run_config, eligible


def _router_runtime_and_roster(
    config,
    participants,
    closure_policy,
    staffing_binding,
    families,
    commands,
    timeouts,
    seat_ref,
):
    """Build the durable roster and runtime from the owner's session.

    Router law replaces roster law here. Family rotation, the same-family
    diversification flip and any `model_family`/`model`/`effort` a caller
    pinned in the create body decide nothing: each automatic seat takes the
    family the session's document assigns it. Model and effort are not roster
    values; the physical call resolves them live. Two seats sharing one family
    is therefore an ordinary descriptive answer — the ONLY split rule left is
    a `distinct_families` the document itself declares, which the router
    enforces at each dispatch it affects — so the eligible roster is exactly
    the selected one and the sealed cross-family refusal has no alternative to
    prefer.
    """
    positions = _seat_positions(participants)
    roster_families, first_family = _router_roster_families(
        staffing_binding, families
    )
    selected = []
    executors = {}
    external_providers = {}
    for participant in participants:
        external = participant["delivery"] == "external"
        if external and participant["external_provider"] != "narrator":
            # A manual external participant makes no agent call, so it asks
            # the router nothing.
            external_ref = "brainstorming-external-%s" % participant["id"]
            selected.append({
                "id": participant["id"],
                "role": participant["role"],
                "delivery": "external",
                "external_ref": external_ref,
            })
            external_providers[external_ref] = {"kind": "manual"}
            continue
        family = roster_families.get(
            positions[participant["id"]], first_family
        )
        if family not in families:
            # The document answers with a family this machine cannot run.
            # There is nothing to bind, and the lifecycle says so the way it
            # says every other unusable roster.
            raise PublicLifecycleError(503, UNAVAILABLE)
        if external:
            binding_ref = "brainstorming-external-%s" % participant["id"]
            selected.append({
                "id": participant["id"],
                "role": participant["role"],
                "delivery": "external",
                "external_ref": binding_ref,
            })
            external_providers[binding_ref] = {
                "kind": "narrator",
                "model_family": family,
            }
        else:
            binding_ref = seat_ref(family, participant["id"])
            selected.append({
                "id": participant["id"],
                "role": participant["role"],
                "delivery": "llm",
                "executor_ref": binding_ref,
                "model_family": family,
            })
        executors[binding_ref] = {
            "model_family": family,
        }
    eligible = copy.deepcopy(selected)
    try:
        run_config = brainstorming.resolve_run_config(
            selected, closure_policy, eligible
        )
    except brainstorming.ContractError as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc
    # Every family this machine has keeps its command and its timeout, so a
    # live edit that moves a seat onto another one still finds something to
    # run it with. Configured model defaults are dropped: the router
    # supplies the model and the effort per call, and a default left here
    # would be a second, silent answer.
    runtime = _runtime_document(
        config, families, commands, timeouts, {},
        executors, external_providers,
    )
    return runtime, run_config, eligible


def resolve_static_participants(
    config, participants, closure_policy, workspace
):
    """Resolve complete create-body pins with the lifecycle's roster rule.

    Direct Brainstorming tasks have no profile authority to consult after
    ordering.  This helper deliberately reuses the same executable-aware
    family rotation and model defaults that session admission uses, then
    projects the selected bindings back into the existing participant shape.
    Passing the returned participants to session creation therefore validates
    the frozen choice without selecting again.
    """
    runtime, run_config, _eligible = _runtime_and_roster(
        config, participants, closure_policy, workspace
    )
    by_id = {participant["id"]: participant for participant in participants}
    resolved = []
    for seat in run_config["participants"]:
        source = by_id.get(seat["id"])
        if source is None:
            raise PublicLifecycleError(503, UNAVAILABLE)
        binding_ref = (
            seat["executor_ref"]
            if seat["delivery"] == "llm"
            else seat["external_ref"]
        )
        binding = (runtime.get("executors") or {}).get(binding_ref)
        if not isinstance(binding, dict):
            raise PublicLifecycleError(503, UNAVAILABLE)
        try:
            pinned = copy.deepcopy(source)
            pinned.update({
                "model_family": brainstorming._text(
                    binding.get("model_family"), "resolved participant family"
                ),
                "model": brainstorming._text(
                    binding.get("model"), "resolved participant model"
                ),
                "effort": brainstorming._text(
                    binding.get("effort"), "resolved participant effort"
                ),
            })
        except brainstorming.ContractError as exc:
            raise PublicLifecycleError(503, UNAVAILABLE) from exc
        resolved.append(pinned)
    return brainstorming._json_copy(resolved, "resolved participants")


def _staffing_binding(home, session, milestone_material=False):
    """Where this discussion's automatic calls ask.

    ``home`` is the service home the router's documents and sessions live
    under — the same home this service already runs from — and ``session``
    is the staffing session id, or ``None`` for the default document.
    The session itself is the single live material authority.
    """
    binding = {"home": os.path.abspath(home), "session": session}
    if milestone_material:
        binding["milestone_material"] = True
    return binding


def _validate_staffing_session(value):
    """Accept one staffing session reference: an id, or nothing."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise PublicLifecycleError(400, INVALID_REQUEST)
    return value


def _record_staffing_binding(
    home, record, supplied=None, milestone_material=False,
):
    """Where one stored record's automatic calls ask, or ``None``.

    ``None`` is the pre-cutover answer and the whole of compatibility: a
    stored explicit static binding keeps its own pins, and nothing here
    rewrites its record to say otherwise. Historical task-local material is
    readable but no longer participates in routing.
    """
    if not _router_staffed(record):
        return None
    return _staffing_binding(
        home,
        record_staffing_session(record, supplied),
        milestone_material=milestone_material,
    )


def _resolved_target_path(request, execution_context, owned_target_path=None):
    """Resolve and contain the target path without touching the filesystem."""
    path = coordination.resolve_target_path(request)
    primary = execution_context.get("primary")
    if primary is not None:
        primary_path = primary.get("path") if isinstance(primary, dict) else None
        if (
            not isinstance(primary_path, str)
            or not kvstore.path_is_inside_roots(path, [primary_path])
        ):
            if (
                owned_target_path is None
                or os.path.abspath(owned_target_path) != path
            ):
                raise PublicLifecycleError(400, INVALID_REQUEST)
    return path


def _require_capturable(path):
    """Fail fast on a target the coordination layer would refuse."""
    try:
        coordination.capture_target(path)
    except coordination.CoordinationRejected as exc:
        raise PublicLifecycleError(400, INVALID_REQUEST) from exc


def _ensure_target_parents(path):
    """Create the target's missing parent folders; return what was created.

    Runs only after containment and authority-overlap validation, under
    the registry lock. The returned list (deepest first) is exactly the
    set of directories this call brought into existence, so a failed
    create can remove them — and nothing else — on the way out.
    """
    parent = os.path.dirname(os.path.abspath(path))
    missing = []
    probe = parent
    while not os.path.lexists(probe):
        missing.append(probe)
        upper = os.path.dirname(probe)
        if upper == probe:
            break
        probe = upper
    if not missing:
        return []
    try:
        os.makedirs(parent, exist_ok=True)
    except OSError as exc:
        _remove_created_dirs(missing)
        raise PublicLifecycleError(400, INVALID_REQUEST) from exc
    return missing


def _remove_created_dirs(created):
    """Best-effort compensation: remove only empty, still-ours folders."""
    for directory in created:
        try:
            os.rmdir(directory)
        except FileNotFoundError:
            continue
        except OSError:
            # Non-empty or otherwise busy: someone already relies on it —
            # never force anything beyond what this create added.
            return


def _discard_created_dirs(home, target_path, created):
    """Compensate a failed create's mkdir, never a sibling's adoption.

    Runs outside the registry lock (the create's with-block has exited by
    the time its except paths run), so a concurrent create may have found
    these folders existing and registered its own session INSIDE them —
    on the same target or on any other artifact under the same fresh
    folders (its target file may legitimately not exist yet, so the
    empty-folder rmdir guard alone cannot protect it). Re-checking under
    the lock — for any registered target that equals ours or lives under
    any folder this create added, in raw or realpath form — makes removal
    and adoption mutually exclusive; compensation stays best-effort.
    """
    if not created:
        return
    try:
        with _locked_registry(home):
            document = _load_registry(home)
            guarded = set()
            for directory in created:
                guarded.add(os.path.abspath(directory))
                guarded.add(os.path.realpath(directory))
            for record in document["sessions"]:
                if "target_path" not in record:
                    continue
                for recorded in (
                    os.path.abspath(record["target_path"]),
                    os.path.realpath(record["target_path"]),
                ):
                    if recorded == target_path or any(
                        recorded == directory
                        or recorded.startswith(directory + os.sep)
                        for directory in guarded
                    ):
                        return
            _remove_created_dirs(created)
    except Exception:
        pass


def _target_identity(path):
    chain = brainstorming._existing_ancestor_chain(path)
    if not chain:
        raise PublicLifecycleError(400, INVALID_REQUEST)
    ancestor, tail = chain[0]
    try:
        observed = os.stat(ancestor)
    except OSError as exc:
        raise PublicLifecycleError(400, INVALID_REQUEST) from exc
    normalized = [
        unicodedata.normalize("NFC", component) for component in tail
    ]
    if brainstorming._filesystem_ignores_case(ancestor):
        normalized = [component.casefold() for component in normalized]
    return {
        "device": observed.st_dev,
        "inode": observed.st_ino,
        "tail": normalized,
    }


def _target_overlaps_service_directory(authority_path, target_path):
    """Protect the service tree without inventing a sibling lock authority."""
    authority_path = os.path.abspath(authority_path)
    target_path = os.path.abspath(target_path)
    authority_real = os.path.realpath(authority_path)
    target_real = os.path.realpath(target_path)
    try:
        common = os.path.commonpath((authority_real, target_real))
    except ValueError:
        common = None
    if common in (authority_real, target_real):
        return True
    return brainstorming._paths_overlap_from_existing_ancestor(
        authority_path, target_path
    )


def _reject_authority_overlap(home, store, target_path):
    try:
        if _target_overlaps_service_directory(
            service_directory(home), target_path
        ):
            raise coordination.CoordinationRejected(
                "target overlaps Brainstorming service authority"
            )
        for authority in (registry_path(home), store.path):
            if brainstorming._target_overlaps_state_storage(
                authority, target_path
            ):
                raise coordination.CoordinationRejected(
                    "target overlaps Brainstorming service authority"
                )
        coordination._reject_store_target_alias(store.path, target_path)
    except coordination.CoordinationRejected as exc:
        raise PublicLifecycleError(400, INVALID_REQUEST) from exc


def _same_target(record, target_path, identity):
    if "target_path" not in record:
        return False
    recorded_path = record["target_path"]
    if (
        recorded_path == target_path
        or os.path.realpath(recorded_path) == os.path.realpath(target_path)
    ):
        return True
    try:
        if os.path.samefile(recorded_path, target_path):
            return True
    except (FileNotFoundError, OSError):
        pass
    # A completed lead turn may replace the artifact and therefore change its
    # inode.  Compare only the live name identity: the admission-time inode can
    # later belong to an unrelated artifact and is no longer target authority.
    try:
        current_identity = _target_identity(recorded_path)
    except PublicLifecycleError:
        return False
    return brainstorming._same_json_value(current_identity, identity)


def _paths_overlap(first, second):
    first = os.path.abspath(first)
    second = os.path.abspath(second)
    first_real = os.path.realpath(first)
    second_real = os.path.realpath(second)
    try:
        common = os.path.commonpath((first_real, second_real))
    except ValueError:
        common = None
    if common in (first_real, second_real):
        return True
    return brainstorming._paths_overlap_from_existing_ancestor(first, second)


def _record_mutation_path(record):
    if "target_path" in record:
        return record["target_path"]
    context = record.get("execution_context")
    if isinstance(context, dict):
        return context.get("workspace_path")
    return None


def _target_is_active(store, record):
    try:
        snapshot = store.read(record["id"])
    except Exception as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc
    return (
        snapshot is None
        or snapshot.state["status"] not in brainstorming.TERMINAL_STATUSES
    )


def _spawn_participant(execution_context, argv, popen_kwargs):
    """Use the caller-resolved context without narrowing inherited authority."""
    if not isinstance(execution_context, dict):
        raise RuntimeError("execution context is unavailable")
    return subprocess.Popen(argv, **popen_kwargs)


def _launch_lifecycle_process(
    home, session_id, staffing_session=None
):
    """Spawn one child blocked until its binding and session are durable."""
    logs = os.path.join(service_directory(home), LOGS_DIRNAME)
    os.makedirs(logs, exist_ok=True)
    log_path = os.path.join(logs, "%s.log" % session_id)
    read_fd, write_fd = os.pipe()
    log_handle = open(log_path, "a", encoding="utf-8")
    try:
        argv = [
                sys.executable,
                "-u",
                "-m",
                "orchestrator.brainstorming_lifecycle",
                "run",
                "--home",
                os.path.abspath(home),
                "--session",
                session_id,
                "--start-fd",
                str(read_fd),
            ]
        if staffing_session is not None:
            argv.extend([
                "--staffing-session",
                _validate_staffing_session(staffing_session),
            ])
        process = subprocess.Popen(
            argv,
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            pass_fds=(read_fd,),
        )
    except BaseException:
        os.close(read_fd)
        os.close(write_fd)
        log_handle.close()
        try:
            os.unlink(log_path)
        except OSError:
            pass
        raise
    finally:
        if not log_handle.closed:
            log_handle.close()
    os.close(read_fd)

    released = {"done": False}

    def release():
        if released["done"]:
            return
        released["done"] = True
        try:
            os.write(write_fd, b"1")
        except OSError:
            pass
        finally:
            os.close(write_fd)

    def abort():
        if not released["done"]:
            released["done"] = True
            try:
                os.close(write_fd)
            except OSError:
                pass
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except OSError:
                try:
                    process.terminate()
                except OSError:
                    pass
            try:
                process.wait(timeout=STOP_WAIT_S)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    process.wait(timeout=1)
                except (OSError, subprocess.TimeoutExpired):
                    pass

    return GatedLaunch(process, release, abort)


def _release_started(launch):
    """Open the start gate only for a child that is still alive.

    A child that died before its gate opened — an argv its generation
    cannot parse, an interpreter that failed to start — used to leave a
    session that would run nothing forever (2026-08-21). Its death is loud
    here instead: the caller's error path aborts and rolls back. The check
    is a non-blocking poll: by release time the record persistence has
    given a spawn-refused child ample time to exit.
    """
    if launch.process.poll() is not None:
        raise PublicLifecycleError(503, UNAVAILABLE)
    launch.release()


def _track_child(home, session_id, process):
    with _CHILDREN_LOCK:
        _CHILDREN[process.pid] = (
            os.path.abspath(home),
            session_id,
            process,
        )


def _tracked_child(pid):
    with _CHILDREN_LOCK:
        return _CHILDREN.get(pid)


def _clear_pid(home, session_id, pid):
    try:
        with _locked_registry(home):
            document = _load_registry(home)
            record = _find_record(document, session_id)
            if record is not None and record["pid"] == pid:
                record["pid"] = None
                _save_registry(home, document)
    except Exception:
        pass


def reap_children(home):
    home = os.path.abspath(home)
    exited = []
    with _CHILDREN_LOCK:
        for pid, (child_home, session_id, process) in list(
            _CHILDREN.items()
        ):
            if child_home == home and process.poll() is not None:
                exited.append((pid, session_id))
                del _CHILDREN[pid]
    for pid, session_id in exited:
        _clear_pid(home, session_id, pid)


def _process_alive(record):
    pid = record.get("pid")
    if not pid:
        return False
    tracked = _tracked_child(pid)
    if tracked is not None:
        return tracked[2].poll() is None
    return registry.session_leader_alive(pid)


def _record_by_id(home, session_id):
    try:
        kvstore.validate_fragment(session_id, "session_id")
    except ValueError as exc:
        raise PublicLifecycleError(404, UNKNOWN_SESSION) from exc
    reap_children(home)
    try:
        with _locked_registry(home):
            record = _find_record(_load_registry(home), session_id)
            if record is None:
                raise PublicLifecycleError(404, UNKNOWN_SESSION)
            return copy.deepcopy(record)
    except PublicLifecycleError:
        raise
    except Exception as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc


def _authorize_record(record, authorize):
    if not callable(authorize):
        raise PublicLifecycleError(503, UNAVAILABLE)
    authorize(copy.deepcopy(record))


def _iso_epoch(value):
    """Return epoch seconds for service timestamps, or None if malformed."""
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except (TypeError, ValueError):
        return None


def _is_milestone_session(record):
    caller = record.get("caller")
    return isinstance(caller, str) and caller.startswith("milestone:")


def _router_staffed(record):
    """True when this record's automatic calls are staffed by the router.

    Two ways in, and no third. A record written since the cutover carries
    the `staffing_session` mark, whatever its value. A record written
    BEFORE it carries no mark, so its caller decides: an attached one — a
    milestone unit, or a task admitted under the profile authority — was
    already staffed per dispatch rather than by explicit seat pins, and its
    next call resolves through the session its owning run binds, which the
    launcher supplies. Everything else is a stored explicit static binding
    and keeps exactly the pins it was admitted with.
    """
    if "staffing_session" in record:
        return True
    caller = record.get("caller")
    return _is_milestone_session(record) or (
        isinstance(caller, str)
        and caller.startswith(CURRENT_PROFILE_TASK_CALLER_PREFIX)
    )


def record_staffing_session(record, supplied=None):
    """The staffing session one record's calls resolve through.

    *supplied* is the launcher's own answer — the only source a
    pre-cutover attached record has, since its registry entry predates the
    mark and is never rewritten to add one. A record that carries the mark
    is its own authority.
    """
    if "staffing_session" in record:
        return record["staffing_session"]
    return supplied


def record_prompt_set(record):
    """Return a standalone record's prompt set, defaulting old records."""
    try:
        return prompt_sets.validate_name(
            record.get("prompt_set", prompt_sets.DEFAULT_SET_NAME)
        )
    except (AttributeError, prompt_sets.PromptSetError) as exc:
        raise RuntimeError("invalid Brainstorming service registry") from exc


def session_prompt_set(record, state):
    """Return the one prompt-set authority for this session."""
    charge = session_calls.charge_from_state(state)
    return (
        charge["prompt_set"]
        if charge is not None else record_prompt_set(record)
    )


def _activity_projection(store, record, state):
    activity = store.read_activity(record["id"])
    events = [] if activity is None else copy.deepcopy(activity["events"])
    completed_actions = {
        event["action_id"]
        for event in events
        if event["status"] == "completed"
    }
    for event in events:
        event["recovered"] = (
            event["status"] == "failed"
            and event["action_id"] in completed_actions
        )
    attempt = store.read_turn_attempt(record["id"])
    intervention = store.read_external_intervention(record["id"])
    attempt_call_recorded = bool(
        attempt is not None
        and any(
            event["action_id"] == attempt["token"]
            and event["provider_attempt"]
            == attempt.get("provider_attempt", 1)
            for event in events
        )
    )
    external_call_recorded = bool(
        intervention is not None
        and intervention["provider_attempt"] > 0
        and any(
            event["action_id"] == intervention["token"]
            and event["provider_attempt"]
            == intervention["provider_attempt"]
            for event in events
        )
    )
    retry = (
        None
        if attempt is None
        else copy.deepcopy(attempt.get("operational_retry"))
    )
    process_alive = _process_alive(record)
    orphaned_call = bool(
        (
            not process_alive
            and (
                attempt is not None
                and not attempt["quiescent"]
                and retry is None
            )
        )
        or (
            intervention is not None
            and intervention["provider_attempt"] > 0
            # A claim refused before its provider started is not an
            # unrecorded call: the absent activity is the truth about it.
            and not intervention.get("dispatch_refused", False)
            and not external_call_recorded
            and (
                intervention["provider_quiescent"] or not process_alive
            )
        )
    )
    in_flight = None
    if (
        process_alive
        and attempt is not None
        and not attempt["quiescent"]
        and not attempt_call_recorded
    ):
        # Live staffing can change after dispatch. The turn attempt does
        # not retain call identity, so the creation roster is not proof of
        # what an active router-staffed call is running.
        if _router_staffed(record):
            participant = {}
        else:
            participants = {
                participant["id"]: participant
                for participant in _view_participants(record, state)
            }
            participant = participants.get(attempt["participant_id"]) or {}
        kind = attempt.get("kind", "discussion_turn")
        stage = (
            (attempt.get("action_context") or {}).get("stage")
            if kind == "closure"
            else "discussion"
        )
        roster_size = len(state["run_config"]["participants"])
        completed = attempt["completed_turn_count"]
        round_number = (
            completed // roster_size + 1
            if kind == "discussion_turn"
            else max(1, completed // roster_size)
        )
        in_flight = {
            "action_id": attempt["token"],
            "provider_attempt": attempt.get("provider_attempt", 1),
            "started_at": attempt.get("started_at"),
            "kind": kind,
            "stage": stage,
            "round": round_number,
            "participant_id": attempt["participant_id"],
            "model_family": participant.get("model_family"),
            "model": participant.get("model"),
            "effort": participant.get("effort"),
        }
    external = None
    if intervention is not None:
        external = {
            "token": intervention["token"],
            "participant_id": intervention["participant_id"],
            "action_kind": intervention["action_kind"],
            "round": intervention["round"],
            "created_at": intervention["created_at"],
            "provider_attempt": intervention["provider_attempt"],
            "provider_quiescent": intervention["provider_quiescent"],
            "answered": intervention["response"] is not None,
        }
    action_epochs = [_iso_epoch(record.get("created_at"))]
    action_epochs.extend(
        _iso_epoch(event["at"]) for event in events
    )
    if in_flight is not None:
        action_epochs.append(in_flight["started_at"])
    if intervention is not None:
        action_epochs.append(intervention["created_at"])
        if intervention["response"] is not None:
            action_epochs.append(intervention["response"]["received_at"])
    return {
        "activity": events,
        "work_duration_s": (
            None
            if activity is None
            else sum(event["duration_s"] for event in events)
        ),
        "work_token_usage": runners.add_token_usage(
            *(event.get("token_usage") for event in events)
        ),
        "work_token_usage_partial": orphaned_call or any(
            event.get("token_usage_partial", False)
            or (
                event.get("duration_s", 0) > 0
                and event.get("token_usage") is None
            )
            for event in events
        ),
        "work_cost": _add_session_cost(events),
        "work_cost_partial": orphaned_call or any(
            event.get("cost_partial", False)
            or (
                event.get("duration_s", 0) > 0
                and event.get("cost") is None
            )
            for event in events
        ),
        "in_flight": in_flight,
        "retry": retry,
        "external_intervention": external,
        "last_action_epoch": max(
            epoch for epoch in action_epochs if epoch is not None
        ),
    }


def _projection(home, record):
    try:
        store = brainstorming.SessionStore(state_directory(home))
        snapshot = store.read(record["id"])
        if snapshot is None:
            raise PublicLifecycleError(503, UNAVAILABLE)
        projected = {
            "id": record["id"],
            "caller": record["caller"],
            "project": record["project"],
            "work_area": record["work_area"],
            "process": "running" if _process_alive(record) else "stopped",
            "revision": snapshot.revision,
            "state": snapshot.state,
        }
        projected.update(_round_facts(snapshot.state))
        projected["recoverable"] = (
            projected["process"] == "stopped"
            and brainstorming.recoverable_operational_failure(snapshot.state)
        )
        projected.update(_activity_projection(store, record, snapshot.state))
        return projected
    except PublicLifecycleError:
        raise
    except Exception as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc


def _round_facts(state):
    progress = brainstorming.coordination_projection(state)
    used = 0 if progress is None else progress["rounds_used"]
    maximum = brainstorming.effective_max_rounds(state)
    remaining = maximum - used
    return {
        "rounds_used": used,
        "max_rounds": maximum,
        "rounds_remaining": remaining,
        "exhausted": state["status"] == "waiting" and remaining == 0,
    }


def _rollback_unreleased_creation(
    home, store, session_id, recovery_revision=None
):
    """Compensate a create fault while the lifecycle child is still gated."""
    with _locked_registry(home):
        document = _load_registry(home)
        record = _find_record(document, session_id)
        if record is not None:
            document["sessions"].remove(record)
            _save_registry(home, document)
        store.discard_unlaunched(session_id, recovery_revision)


def create_session(
    home,
    body,
    caller,
    project_record=None,
    launcher=None,
):
    """Expose only the sealed lifecycle vocabulary for every create fault."""
    try:
        return _create_session(
            home,
            body,
            caller,
            project_record=project_record,
            launcher=launcher,
        )
    except PublicLifecycleError:
        raise
    except Exception as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc


def _create_session(
    home,
    body,
    caller,
    project_record=None,
    launcher=None,
):
    """Validate, bind, durably create, and launch one standalone session.

    Every standalone discussion opened here is Staffing Router-backed. The
    body's optional `staffing_session` says WHICH session its automatic calls ask;
    omitting it does not opt out of the router, it takes the default
    document at `medium` with this machine's configured families — and the
    durable mark records that, so a restart of a session created today can
    never be read as a pre-cutover record whose seats carry static pins.
    Prompt Router selection is independent and applies to every turn.
    """
    checked = validate_create_body(body)
    source_payload = (
        (checked["request"].get("context") or {}).get("source_payload") or {}
    )
    session_charge = (
        source_payload.get("session_charge")
        if isinstance(source_payload, dict) else None
    )
    if (
        isinstance(session_charge, dict)
        and session_charge.get("job")
        == prompt_router.STANDALONE_REPOSITORY_SESSION_JOB
    ):
        # This charge grants an editing seat the whole repository.  Only the
        # task adapter may mint it after task admission and a real Git
        # checkpoint; accepting caller-authored copies would bypass both.
        raise PublicLifecycleError(400, INVALID_REQUEST)
    try:
        caller = brainstorming._text(caller, "caller")
    except brainstorming.ContractError as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc
    context, config = _resolve_creation_context(
        home, checked, project_record
    )
    checked["request"]["workspace_path"] = context["workspace_path"]
    return _create_session_with_context(
        home,
        checked,
        caller,
        context,
        config,
        launcher,
        staffing_selection={"session": checked["staffing_session"]},
    )


def create_resolved_session(
    home,
    body,
    caller,
    execution_context,
    config,
    launcher=None,
    owned_target_path=None,
    staffing_selection=None,
    static_binding=False,
    beam_versions=None,
):
    """Create for an already-resolved milestone without resolving roots again."""
    try:
        checked = validate_create_body(body)
        if checked["staffing_session"] is not None:
            # An owner that resolved its own roots supplies its session as
            # the argument beside them, so the body's caller-owned field
            # stays the standalone route's alone. Refusing here keeps one
            # channel: two could disagree, and the argument would win
            # silently.
            raise brainstorming.ContractError(
                "a resolved create carries its staffing session as an "
                "argument, not in the request body"
            )
        caller = brainstorming._text(caller, "caller")
        context = brainstorming._json_copy(
            execution_context, "execution_context"
        )
        brainstorming._exact_keys(
            context,
            (
                "workspace_path",
                "project",
                "work_area",
                "primary",
                "additional",
            ),
            (),
            "execution_context",
        )
        workspace = brainstorming._text(
            context["workspace_path"], "execution_context.workspace_path"
        )
        if os.path.abspath(workspace) != workspace or not os.path.isdir(
            workspace
        ):
            raise brainstorming.ContractError(
                "execution_context.workspace_path must be an existing "
                "absolute directory"
            )
        if checked["request"]["workspace_path"] != workspace:
            raise brainstorming.ContractError(
                "request workspace does not match resolved execution context"
            )
        if (
            checked["project"] != context["project"]
            or checked["work_area"] != context["work_area"]
        ):
            raise brainstorming.ContractError(
                "request binding does not match resolved execution context"
            )
        if not isinstance(config, dict):
            raise brainstorming.ContractError(
                "resolved config must be an object"
            )
        if owned_target_path is not None:
            owned_target_path = brainstorming._text(
                owned_target_path, "owned_target_path"
            )
            if os.path.abspath(owned_target_path) != owned_target_path:
                raise brainstorming.ContractError(
                    "owned_target_path must be absolute"
                )
        return _create_session_with_context(
            home,
            checked,
            caller,
            context,
            config,
            launcher,
            owned_target_path=owned_target_path,
            staffing_selection=staffing_selection,
            static_binding=static_binding,
            beam_versions=beam_versions,
        )
    except PublicLifecycleError:
        raise
    except (TypeError, ValueError, brainstorming.ContractError) as exc:
        raise PublicLifecycleError(400, INVALID_REQUEST) from exc
    except Exception as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc


def _create_session_with_context(
    home,
    checked,
    caller,
    context,
    config,
    launcher,
    owned_target_path=None,
    staffing_selection=None,
    static_binding=False,
    beam_versions=None,
):
    # `staffing_selection` present — even carrying no session — is what
    # makes this a Staffing Router-backed session: its automatic dispatches
    # resolve through that router, and the durable record says so for every later
    # restart. Absent, nothing changes: the roster's own pins and rotation
    # stay the authority they were.
    staffing_binding = None
    if staffing_selection is not None:
        session = _validate_staffing_session(staffing_selection.get("session"))
        source_payload = (
            (checked["request"].get("context") or {}).get("source_payload")
            or {}
        )
        staffing_binding = _staffing_binding(
            home,
            session,
            milestone_material=(
                isinstance(source_payload, dict)
                and "session_charge" in source_payload
            ),
        )
    runtime, run_config, eligible = _runtime_and_roster(
        config,
        checked["participants"],
        checked["closure_policy"],
        context["workspace_path"],
        static_binding=static_binding,
        staffing_binding=staffing_binding,
    )
    if beam_versions:
        runtime["beam_versions"] = dict(beam_versions)
    store = brainstorming.SessionStore(state_directory(home))
    target_free_repository = brainstorming.target_free_repository_request(
        checked["request"]
    )
    if target_free_repository and owned_target_path is not None:
        raise PublicLifecycleError(400, INVALID_REQUEST)
    target_path = (
        None
        if target_free_repository else
        _resolved_target_path(
            checked["request"], context,
            owned_target_path=owned_target_path,
        )
    )
    repository = session_repository.context_from_state(
        {"request": checked["request"]}
    )
    if target_free_repository and repository is None:
        raise PublicLifecycleError(400, INVALID_REQUEST)
    if not target_free_repository:
        _reject_authority_overlap(home, store, target_path)
    if not target_free_repository and not checked["create_target_parents"]:
        # Historical fail-fast: without the opt-in, a target whose parent
        # is missing (or otherwise uncapturable) refuses before anything
        # is spawned or written.
        _require_capturable(target_path)
    launcher = launcher or _launch_lifecycle_process
    launch = None
    session_id = None
    session_creation_attempted = False
    recovery_baseline = None
    created_dirs = []

    try:
        reap_children(home)
        with _locked_registry(home):
            document = _load_registry(home)
            if not target_free_repository and checked["create_target_parents"]:
                # Under the registry lock, after every pure validation: a
                # concurrent create of the same fresh folder serializes
                # here, so cleanup can never remove a sibling's folder.
                created_dirs = _ensure_target_parents(target_path)
            identity = (
                None
                if target_free_repository else _target_identity(target_path)
            )
            for record in document["sessions"]:
                if not _target_is_active(store, record):
                    continue
                recorded_scope = _record_mutation_path(record)
                overlaps_repository_scope = (
                    isinstance(recorded_scope, str)
                    and (
                        target_free_repository
                        or "target_path" not in record
                    )
                    and _paths_overlap(
                        (
                            context["workspace_path"]
                            if target_free_repository else target_path
                        ),
                        recorded_scope,
                    )
                )
                if overlaps_repository_scope or (
                    not target_free_repository
                    and _same_target(record, target_path, identity)
                ):
                    raise PublicLifecycleError(409, TARGET_IN_USE)
            session_id = _new_session_id()
            while (
                _find_record(document, session_id) is not None
                or store.read(session_id) is not None
            ):
                session_id = _new_session_id()
            try:
                # The child is released only after the record below is
                # durable, so a router-backed session needs no launch
                # argument at creation: its own record already names the
                # staffing session it resolves through.
                launch = launcher(home, session_id)
            except Exception as exc:
                raise PublicLifecycleError(503, UNAVAILABLE) from exc
            if (
                launch is None
                or not hasattr(launch, "process")
                or type(getattr(launch.process, "pid", None)) is not int
                or launch.process.pid <= 0
            ):
                raise PublicLifecycleError(503, UNAVAILABLE)
            session_creation_attempted = True
            created = store.create(
                session_id,
                checked["request"],
                run_config,
                eligible,
            )
            running = store.transition(
                session_id, created.revision, "running"
            )
            if repository is None:
                recovery_baseline = coordination.capture_target(target_path)
                store.initialize_coordination(
                    session_id,
                    running.revision,
                    recovery_baseline,
                )
            else:
                store.initialize_repository_coordination(
                    session_id,
                    running.revision,
                    repository["pre_session_commit"],
                )
            record = {
                "id": session_id,
                "caller": caller,
                "project": checked["project"],
                "work_area": checked["work_area"],
                "pid": launch.process.pid,
                "created_at": registry.now_iso(),
                "runtime": runtime,
                "execution_context": context,
            }
            if not target_free_repository:
                record["target_path"] = target_path
                record["target_identity"] = identity
            if staffing_binding is not None:
                record["staffing_session"] = staffing_binding["session"]
            if repository is None:
                record["prompt_set"] = checked["prompt_set"]
            document["sessions"].append(record)
            _save_registry(home, document)
        projected = _projection(home, record)
        _track_child(home, session_id, launch.process)
        _release_started(launch)
        return projected
    except PublicLifecycleError:
        if launch is not None:
            launch.abort()
        if session_creation_attempted:
            _rollback_unreleased_creation(
                home,
                store,
                session_id,
                (
                    None
                    if recovery_baseline is None
                    else recovery_baseline["revision"]
                ),
            )
        _discard_created_dirs(home, target_path, created_dirs)
        raise
    except (brainstorming.ContractError, coordination.CoordinationRejected) as exc:
        if launch is not None:
            launch.abort()
        if session_creation_attempted:
            _rollback_unreleased_creation(
                home,
                store,
                session_id,
                (
                    None
                    if recovery_baseline is None
                    else recovery_baseline["revision"]
                ),
            )
        _discard_created_dirs(home, target_path, created_dirs)
        raise PublicLifecycleError(400, INVALID_REQUEST) from exc
    except Exception as exc:
        if launch is not None:
            launch.abort()
        if session_creation_attempted:
            try:
                _rollback_unreleased_creation(
                    home,
                    store,
                    session_id,
                    (
                        None
                        if recovery_baseline is None
                        else recovery_baseline["revision"]
                    ),
                )
            except Exception as rollback_error:
                raise PublicLifecycleError(503, UNAVAILABLE) from rollback_error
        _discard_created_dirs(home, target_path, created_dirs)
        raise PublicLifecycleError(503, UNAVAILABLE) from exc


def inspect_session(home, session_id, authorize):
    """Authorize from immutable service metadata, then read durable state."""
    record = _record_by_id(home, session_id)
    _authorize_record(record, authorize)
    return _projection(home, record)


def view_external_intervention(home, session_id, authorize):
    """Expose the pending transport-neutral turn after session authorization."""
    record = _record_by_id(home, session_id)
    _authorize_record(record, authorize)
    try:
        store = brainstorming.SessionStore(state_directory(home))
        return store.read_external_intervention(session_id)
    except Exception as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc


def submit_external_intervention(home, session_id, body, authorize):
    """Deliver one external response; stale and duplicate tokens conflict."""
    record = _record_by_id(home, session_id)
    _authorize_record(record, authorize)
    try:
        brainstorming._exact_keys(
            body,
            ("token", "response"),
            (),
            "external intervention submission",
        )
        token = brainstorming._text(
            body["token"], "external intervention submission.token"
        )
        if not isinstance(body["response"], dict):
            raise brainstorming.ContractError(
                "external intervention submission.response must be an object"
            )
    except (TypeError, ValueError, brainstorming.ContractError) as exc:
        raise PublicLifecycleError(400, INVALID_REQUEST) from exc
    try:
        store = brainstorming.SessionStore(state_directory(home))
        delivered = store.submit_external_intervention(
            session_id, token, body["response"]
        )
        return delivered
    except (
        brainstorming.HistoryRewriteError,
        brainstorming.SessionNotFound,
    ) as exc:
        raise PublicLifecycleError(
            409, EXTERNAL_INTERVENTION_CONFLICT
        ) from exc
    except (TypeError, ValueError, brainstorming.ContractError) as exc:
        raise PublicLifecycleError(400, INVALID_REQUEST) from exc
    except Exception as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc


def floor_author_id(email):
    """Derive the bridge entity id for an authenticated caller."""
    digest = hashlib.sha256(
        brainstorming._text(email, "floor intervention author email")
        .strip().lower().encode("utf-8")
    ).hexdigest()
    return "entity_%s" % digest[:32]


def submit_floor_intervention(home, session_id, body, authorize, author_email):
    """Append one out-of-turn intervention at the current turn boundary.

    The append consumes no round, target revision, or provider call; the
    running lifecycle picks it up on its next state read. A terminal session
    conflicts instead of growing its closed record.
    """
    record = _record_by_id(home, session_id)
    _authorize_record(record, authorize)
    try:
        brainstorming._exact_keys(
            body,
            ("text", "author_name"),
            ("author_id",),
            "floor intervention submission",
        )
        text = brainstorming._text(
            body["text"], "floor intervention submission.text"
        )
        author_name = brainstorming._text(
            body["author_name"],
            "floor intervention submission.author_name",
        )
        author_id = body.get("author_id")
        if author_id is None:
            author_id = floor_author_id(author_email)
        else:
            author_id = brainstorming._text(
                author_id, "floor intervention submission.author_id"
            )
        if not brainstorming.FLOOR_AUTHOR_ID_RE.match(author_id):
            raise brainstorming.ContractError(
                "floor intervention submission.author_id must be "
                "label_hex32-shaped"
            )
    except (TypeError, ValueError, brainstorming.ContractError) as exc:
        raise PublicLifecycleError(400, INVALID_REQUEST) from exc
    try:
        store = brainstorming.SessionStore(state_directory(home))
        while True:
            snapshot = store.read(session_id)
            if snapshot is None:
                raise brainstorming.SessionNotFound(session_id)
            if snapshot.state["status"] in brainstorming.TERMINAL_STATUSES:
                raise PublicLifecycleError(409, FLOOR_INTERVENTION_CONFLICT)
            projection = brainstorming.coordination_projection(snapshot.state)
            fact = {
                "after_completed_turns": (
                    0
                    if projection is None
                    else len(projection["completed_turns"])
                ),
                "author_id": author_id,
                "author_name": author_name,
                "plain": text,
                "at": time.time(),
            }
            try:
                accepted = store.record_floor_intervention(
                    session_id, snapshot.revision, fact
                )
            except brainstorming.RevisionConflict:
                continue
            return {
                "revision": accepted.revision,
                "intervention": fact,
            }
    except PublicLifecycleError:
        raise
    except (
        brainstorming.IllegalTransition,
        brainstorming.HistoryRewriteError,
        brainstorming.SessionNotFound,
    ) as exc:
        raise PublicLifecycleError(409, FLOOR_INTERVENTION_CONFLICT) from exc
    except (TypeError, ValueError, brainstorming.ContractError) as exc:
        raise PublicLifecycleError(400, INVALID_REQUEST) from exc
    except Exception as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc


def _list_projection(store, record):
    """One cheap list row: immutable service metadata first, then state.

    A session whose durable state is unreadable still lists — with its
    state-derived fields null and the fault named — because one broken
    session must never hide every other session from the operator.
    """
    row = {
        "id": record["id"],
        "caller": record["caller"],
        "project": record["project"],
        "work_area": record["work_area"],
        "created_at": record["created_at"],
        "process": "running" if _process_alive(record) else "stopped",
        "status": None,
        "request": None,
        "revision": None,
        "rounds_used": None,
        "max_rounds": None,
        "rounds_remaining": None,
        "exhausted": None,
        "work_duration_s": None,
        "work_token_usage": None,
        "work_token_usage_partial": False,
        "work_cost": None,
        "work_cost_partial": False,
        "last_action_epoch": _iso_epoch(record["created_at"]),
        "in_flight": None,
        "retry": None,
        "external_intervention": None,
        "state_error": None,
        "recoverable": False,
    }
    if "target_path" in record:
        row["target_path"] = record["target_path"]
    else:
        row["workspace_path"] = record["execution_context"][
            "workspace_path"
        ]
    try:
        snapshot = store.read(record["id"])
        if snapshot is None:
            raise RuntimeError("Brainstorming session state is unavailable")
        state = snapshot.state
        row.update(
            {
                "status": state["status"],
                "request": state["request"]["request"],
                "revision": snapshot.revision,
                "recoverable": (
                    row["process"] == "stopped"
                    and brainstorming.recoverable_operational_failure(state)
                ),
                **_round_facts(state),
            }
        )
        activity = _activity_projection(store, record, state)
        row["work_duration_s"] = activity["work_duration_s"]
        row["work_token_usage"] = activity["work_token_usage"]
        row["work_token_usage_partial"] = activity[
            "work_token_usage_partial"
        ]
        row["work_cost"] = activity["work_cost"]
        row["work_cost_partial"] = activity["work_cost_partial"]
        row["in_flight"] = activity["in_flight"]
        row["retry"] = activity["retry"]
        row["external_intervention"] = activity["external_intervention"]
        row["last_action_epoch"] = activity["last_action_epoch"]
    except Exception as exc:  # one row's fault is not the list's fault
        row["state_error"] = str(exc)
    return row


def list_sessions(home, visible):
    """Project every session the caller may see, newest creation first.

    `visible` is a predicate over the immutable service record, so the
    authorization decision is taken before any durable state is read —
    the same ordering the single-session routes use.
    """
    if not callable(visible):
        raise PublicLifecycleError(503, UNAVAILABLE)
    reap_children(home)
    try:
        with _locked_registry(home):
            records = _load_registry(home)["sessions"]
    except Exception as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc
    visible_records = [
        copy.deepcopy(record)
        for record in records
        if visible(copy.deepcopy(record))
    ]
    store = brainstorming.SessionStore(state_directory(home))
    rows = []
    for record in visible_records:
        row = _list_projection(store, record)
        rows.append(row)
    rows.sort(key=lambda row: row["created_at"], reverse=True)
    return rows


def delete_session(home, session_id, authorize, purge=False):
    """Forget one stopped session; with purge, drop its durable state too.

    A session with a running process refuses (stop it first) — deletion never
    signals a process. Without purge only the service record is removed: the panel
    forgets the session, its target is freed for a new discussion, and
    the durable state stays on disk as evidence (a milestone replaying a
    retained revision keeps working). With purge the session's private keys,
    transcript, prompts, and outputs are removed FIRST — a purge fault leaves
    the record in place so the operator can simply retry. The target and any
    final chat delivered beside it are never touched either way.
    """
    record = _record_by_id(home, session_id)
    _authorize_record(record, authorize)
    try:
        with _locked_registry(home):
            document = _load_registry(home)
            record = _find_record(document, session_id)
            if record is None:
                raise PublicLifecycleError(404, UNKNOWN_SESSION)
            with _STOPS_GUARD:
                stopping = (
                    os.path.abspath(home), session_id
                ) in _STOPS_IN_FLIGHT
            if stopping or _process_alive(record):
                # Stop still owns this service record until it finishes.
                raise PublicLifecycleError(409, SESSION_RUNNING)
            if purge:
                store = brainstorming.SessionStore(state_directory(home))
                store.discard_session(session_id)
            document["sessions"] = [
                item
                for item in document["sessions"]
                if item["id"] != session_id
            ]
            _save_registry(home, document)
    except PublicLifecycleError:
        raise
    except Exception as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc
    return {"deleted": session_id, "purged": bool(purge)}


def _projected_seat_staffing(staffing_binding, index, families):
    """One seat's live answer for the read-only view, or nothing.

    Best-effort: a surfaced condition or an unreadable input leaves the
    seat blank rather than showing a creation roster the next dispatch
    would contradict.
    """
    resolver = _SeatStaffing(
        staffing_binding["home"],
        staffing_binding["session"],
        "brainstorm",
        index,
        families,
        milestone_material=staffing_binding.get(
            "milestone_material", False
        ),
    )
    try:
        return resolver(1)
    except staffing.StaffingError:
        return {}


def _view_participants(record, state, staffing_binding=None):
    """Expose current or standalone seat settings without runtime commands.

    For a router-backed session this is a LIVE read, not the creation
    roster: what a seat would run on if it were dispatched now. It is
    best-effort bookkeeping — an unreadable answer is omitted rather than
    replaced by the roster it would contradict — and it staffs nothing.
    """
    runtime = record.get("runtime") or {}
    executors = runtime.get("executors") or {}
    defaults = runtime.get("model_defaults") or {}
    external_providers = runtime.get("external_providers") or {}
    positions = _seat_positions(state["run_config"]["participants"])
    # A record staffed per dispatch never falls back to its creation roster:
    # that roster is not proof of what the next call would run, so with
    # nothing to resolve through the seat is simply blank.
    router_record = _router_staffed(record)
    projected = []
    for participant in state["run_config"]["participants"]:
        binding_ref = (
            participant["executor_ref"]
            if participant["delivery"] == "llm"
            else participant["external_ref"]
        )
        binding = executors.get(binding_ref) or {}
        provider = external_providers.get(participant.get("external_ref"))
        router_seat = router_record and (
            participant["delivery"] == "llm"
            or (
                isinstance(provider, dict)
                and provider.get("kind") == "narrator"
            )
        )
        if router_seat:
            current = (
                {} if staffing_binding is None
                else _projected_seat_staffing(
                    staffing_binding,
                    positions[participant["id"]],
                    runtime.get("families_order") or [],
                )
            )
            model_family = current.get("agent")
            model = current.get("model")
            effort = current.get("effort")
        else:
            model_family = binding.get("model_family") or participant.get(
                "model_family"
            )
            family_defaults = defaults.get(model_family) or {}
            model = binding.get("model") or family_defaults.get("model")
            effort = binding.get("effort") or family_defaults.get("effort")
        projected.append(
            {
                "id": participant["id"],
                "role": participant["role"],
                "delivery": participant["delivery"],
                "external_provider": (
                    None if provider is None else provider["kind"]
                ),
                "model_family": model_family,
                "model": model,
                "effort": effort,
            }
        )
    return projected


def view_session(
    home, session_id, authorize, preview_limit,
    resolve_staffing_session=None,
):
    """Project one authorized durable revision for the dedicated view."""
    record = _record_by_id(home, session_id)
    _authorize_record(record, authorize)
    try:
        store = brainstorming.SessionStore(state_directory(home))
        snapshot = store.read(record["id"])
        if snapshot is None:
            raise RuntimeError("Brainstorming session state is unavailable")
        state = snapshot.state
        progress = brainstorming.coordination_projection(state)
        target_free_repository = (
            brainstorming.target_free_repository_session(state)
        )
        target = (
            None
            if target_free_repository else
            {
                "ref": state["request"]["target_path"],
                "revision": None,
                "changed": None,
                "exists": None,
                "content": None,
                "truncated": False,
            }
        )
        repository_authority = None
        if target_free_repository:
            repository = session_repository.context_from_state(state)
            accepted = (
                None
                if progress is None else
                progress["accepted_target_revision"]
            )
            base = repository["pre_session_commit"]
            repository_authority = {
                "source_base_revision": base,
                "accepted_revision": accepted,
                "range": (
                    None if accepted is None else "%s..%s" % (base, accepted)
                ),
            }
        if (
            not target_free_repository
            and target is not None
            and progress is not None
            and progress["accepted_target_revision"] is not None
        ):
            if brainstorming.repository_session(state):
                target.update(
                    {
                        "revision": progress["accepted_target_revision"],
                        "changed": progress["accepted_target_revision"]
                        != state.get("recovery_baseline_revision"),
                    }
                )
            else:
                accepted = store.read_target_revision(
                    record["id"], progress["accepted_target_revision"]
                )
                exists, content = brainstorming.target_revision_content(accepted)
                target.update(
                    {
                        "revision": accepted["revision"],
                        "changed": accepted["revision"]
                        != state.get("recovery_baseline_revision"),
                        "exists": exists,
                    }
                )
                if exists:
                    try:
                        text = content.decode("utf-8")
                    except UnicodeDecodeError:
                        pass
                    else:
                        target["content"] = text[:preview_limit]
                        target["truncated"] = len(text) > preview_limit
        turns = [] if progress is None else progress["completed_turns"]
        round_facts = _round_facts(state)
        activity = _activity_projection(store, record, state)
        supplied = None
        if callable(resolve_staffing_session):
            try:
                supplied = resolve_staffing_session(record)
            except Exception:
                # Monitoring stays available when the owning run cannot be
                # reached; the record's own mark still decides whether this
                # session is router-backed at all.
                supplied = None
        staffing_binding = _record_staffing_binding(
            home,
            record,
            supplied,
            milestone_material=(
                session_calls.charge_from_state(state) is not None
            ),
        )
        closing_summary = state.get("closing_summary")
        final_agreement = None
        if state["status"] == "success" and closing_summary is not None:
            final_agreement = {
                "markdown": closing_summary["reason"],
                "open_questions": copy.deepcopy(
                    closing_summary.get("open_questions", [])
                ),
                "unresolved_objections": copy.deepcopy(
                    closing_summary["unresolved_objections"]
                ),
            }
        return {
            "id": record["id"],
            "caller": record["caller"],
            "status": state["status"],
            "request": state["request"]["request"],
            "process": "running" if _process_alive(record) else "stopped",
            "revision": snapshot.revision,
            "target": target,
            "repository": repository_authority,
            "staffing_session": (
                staffing_binding["session"] if staffing_binding else None
            ),
            "recoverable": (
                not _process_alive(record)
                and brainstorming.recoverable_operational_failure(state)
            ),
            "participants": _view_participants(
                record, state, staffing_binding=staffing_binding
            ),
            "same_family_fallback": state["run_config"][
                "same_family_fallback"
            ],
            "closure_policy": state["run_config"]["closure_policy"],
            "pause_after_round": state["request"].get("pause_after_round", False),
            "paused_after_round": state.get("paused_after_round", False),
            "closure_ballots": [
                copy.deepcopy(event["fact"])
                for event in state["transcript_events"]
                if event["kind"] == "closure_ballot"
            ],
            "round": {
                "current": turns[-1]["round"] if turns else 0,
                "completed": round_facts["rounds_used"],
                "maximum": round_facts["max_rounds"],
                "remaining": round_facts["rounds_remaining"],
            },
            "exhausted": round_facts["exhausted"],
            "transcript_markdown": brainstorming.render_transcript(state),
            "result": copy.deepcopy(state.get("result")),
            "final_agreement": final_agreement,
            "activity": activity["activity"],
            "work_duration_s": activity["work_duration_s"],
            "work_token_usage": activity["work_token_usage"],
            "work_token_usage_partial": activity[
                "work_token_usage_partial"
            ],
            "work_cost": activity["work_cost"],
            "work_cost_partial": activity["work_cost_partial"],
            "in_flight": activity["in_flight"],
            "retry": activity["retry"],
            "external_intervention": activity["external_intervention"],
        }
    except PublicLifecycleError:
        raise
    except Exception as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc


def view_activity(home, session_id, activity_id, authorize, preview_limit):
    """Return one authorized provider-call record and its bounded raw text."""
    record = _record_by_id(home, session_id)
    _authorize_record(record, authorize)
    try:
        store = brainstorming.SessionStore(state_directory(home))
        activity = store.read_activity(record["id"])
        if activity is None:
            raise PublicLifecycleError(404, UNKNOWN_SESSION)
        selected = next(
            (
                item
                for item in activity["events"]
                if item["id"] == activity_id
            ),
            None,
        )
        if selected is None:
            raise PublicLifecycleError(404, UNKNOWN_SESSION)
        raw_text = None
        truncated = False
        if selected.get("raw_ref"):
            raw_text = store.read_activity_output(
                record["id"], selected["raw_ref"]
            )
            truncated = len(raw_text) > preview_limit
            raw_text = raw_text[:preview_limit]
        return {
            "event": copy.deepcopy(selected),
            "raw_text": raw_text,
            "truncated": truncated,
        }
    except PublicLifecycleError:
        raise
    except Exception as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc


def _positive_control_value(body, field):
    try:
        brainstorming._exact_keys(body, (field,), (), "continuation control")
        value = body[field]
        if type(value) is not int or value <= 0:
            raise brainstorming.ContractError(
                "continuation control.%s must be a positive integer" % field
            )
        return value
    except (TypeError, ValueError, brainstorming.ContractError) as exc:
        raise PublicLifecycleError(400, INVALID_REQUEST) from exc


def add_rounds(home, session_id, body, authorize):
    """Raise one authorized absolute ceiling without launching work."""
    record = _record_by_id(home, session_id)
    _authorize_record(record, authorize)
    maximum = _positive_control_value(body, "maximum")
    try:
        store = brainstorming.SessionStore(state_directory(home))
        store.extend_rounds(session_id, maximum)
        return _projection(home, record)
    except (
        brainstorming.IllegalTransition,
        brainstorming.HistoryRewriteError,
    ) as exc:
        raise PublicLifecycleError(409, CONTINUATION_CONFLICT) from exc
    except brainstorming.SessionNotFound as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc
    except PublicLifecycleError:
        raise
    except Exception as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc


def continue_session(
    home,
    session_id,
    body,
    authorize,
    resolve_staffing_session=None,
):
    """Top up and launch one exact authorized waiting revision."""
    record = _record_by_id(home, session_id)
    _authorize_record(record, authorize)
    waiting_revision = _positive_control_value(body, "waiting_revision")
    token = (os.path.abspath(home), session_id)
    launch = None
    try:
        store = brainstorming.SessionStore(state_directory(home))
        with _locked_registry(home):
            with _STOPS_GUARD:
                if token in _STOPS_IN_FLIGHT:
                    raise PublicLifecycleError(409, CONTINUATION_CONFLICT)
            document = _load_registry(home)
            current = _find_record(document, session_id)
            if current is None:
                raise PublicLifecycleError(404, UNKNOWN_SESSION)
            snapshot = store.read(session_id)
            if snapshot is None:
                raise PublicLifecycleError(503, UNAVAILABLE)
            if (
                snapshot.revision != waiting_revision
                or snapshot.state["status"] != "waiting"
                or _process_alive(current)
            ):
                raise PublicLifecycleError(409, CONTINUATION_CONFLICT)
            supplied = None
            if (
                resolve_staffing_session is not None
                and "staffing_session" not in current
                and _router_staffed(current)
            ):
                supplied = _validate_staffing_session(
                    resolve_staffing_session(current)
                )
            prior_pid = current.get("pid")

            def prepare_launch():
                nonlocal launch
                try:
                    launch = _launch_lifecycle_process(
                        home,
                        session_id,
                        staffing_session=record_staffing_session(
                            current, supplied
                        ),
                    )
                except Exception as exc:
                    raise PublicLifecycleError(503, UNAVAILABLE) from exc
                if launch.process.poll() is not None:
                    raise PublicLifecycleError(503, UNAVAILABLE)
                current["pid"] = launch.process.pid
                _save_registry(home, document)
                # The child remains excluded by this registry lock while the
                # session CAS commits.  Running preparation inside the CAS
                # lock also prevents a stale continuation from spawning after
                # another session revision has already won.
                _release_started(launch)

            try:
                store.continue_waiting(
                    session_id,
                    waiting_revision,
                    before_accept=prepare_launch,
                )
            except BaseException:
                if launch is not None:
                    current["pid"] = prior_pid
                    _save_registry(home, document)
                raise
            resumed = copy.deepcopy(current)
        _track_child(home, session_id, launch.process)
        return _projection(home, resumed)
    except PublicLifecycleError:
        if launch is not None:
            launch.abort()
        raise
    except (
        brainstorming.IllegalTransition,
        brainstorming.HistoryRewriteError,
        brainstorming.RevisionConflict,
        brainstorming.SessionNotFound,
    ) as exc:
        if launch is not None:
            launch.abort()
        raise PublicLifecycleError(409, CONTINUATION_CONFLICT) from exc
    except Exception as exc:
        if launch is not None:
            launch.abort()
        raise PublicLifecycleError(503, UNAVAILABLE) from exc


def _signal_lifecycle(record):
    pid = record.get("pid")
    if not pid or not _process_alive(record):
        return True
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return not _process_alive(record)
    deadline = time.monotonic() + STOP_WAIT_S
    while time.monotonic() < deadline:
        if not _process_alive(record):
            return True
        time.sleep(0.05)
    return not _process_alive(record)


def _failure_result(state, reason):
    projection = brainstorming.coordination_projection(state)
    result = {
        "outcome": "failure",
        "transcript_ref": state["transcript_ref"],
        "rounds_used": 0 if projection is None else projection["rounds_used"],
        "reason": reason,
    }
    if not brainstorming.target_free_repository_session(state):
        result["target_ref"] = state["request"]["target_path"]
    return result


def _closing_summary(state, reason, proportionality):
    projection = brainstorming.coordination_projection(state)
    accepted_record_exists = bool(
        projection
        and (
            projection["completed_turns"]
            or state.get("transcript_events")
        )
    )
    unresolved = []
    if accepted_record_exists:
        unresolved.append(
            "The lifecycle ended before accepted discussion turns and ballots "
            "were classified into a terminal objection account; consult those "
            "records above."
        )
    return {
        "reason": reason,
        "unresolved_objections": unresolved,
        "affected_parties": (
            "No participant-authored terminal account established the affected "
            "parties before the lifecycle ended."
        ),
        "damage_altitude": (
            "No participant-authored terminal account established the realistic "
            "damage altitude before the lifecycle ended."
        ),
        "proportionality": proportionality,
        "escalation_evidence": (
            "The lifecycle did not classify whether accepted discussion records "
            "contain concrete escalation evidence; consult those records above."
            if accepted_record_exists
            else None
        ),
    }


# Stops currently running. In-process like _CHILDREN — one service owns a home.
_STOPS_IN_FLIGHT = set()
_STOPS_GUARD = threading.Lock()


def stop_session(home, session_id, authorize):
    """Pause worker activity without closing or discarding the session."""
    record = _record_by_id(home, session_id)
    _authorize_record(record, authorize)
    token = (os.path.abspath(home), session_id)
    with _STOPS_GUARD:
        _STOPS_IN_FLIGHT.add(token)
    try:
        # Re-read after announcing the stop so deletion either wins first or
        # observes the active stop and refuses.
        record = _record_by_id(home, session_id)
        return _stop_authorized(home, session_id, record)
    except PublicLifecycleError:
        raise
    except Exception as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc
    finally:
        with _STOPS_GUARD:
            _STOPS_IN_FLIGHT.discard(token)


def abandon_session(home, session_id, authorize, reason):
    """Stop and terminalize one task-owned discussion as operator failure.

    Direct session Stop remains a pause.  This stricter operation belongs to
    the direct-task host: once that owner accepts Stop, its discussion cannot
    remain actionable.  The process is made quiet before the existing atomic
    interruption/failure successor chooses against concurrent closure.
    """
    record = _record_by_id(home, session_id)
    _authorize_record(record, authorize)
    token = (os.path.abspath(home), session_id)
    with _STOPS_GUARD:
        _STOPS_IN_FLIGHT.add(token)
    try:
        record = _record_by_id(home, session_id)
        projection = _stop_authorized(home, session_id, record)
        if projection["state"]["status"] in brainstorming.TERMINAL_STATUSES:
            return projection
        store = brainstorming.SessionStore(state_directory(home))
        for _attempt in range(8):
            snapshot = store.read(session_id)
            if snapshot is None:
                raise PublicLifecycleError(503, UNAVAILABLE)
            if snapshot.state["status"] in brainstorming.TERMINAL_STATUSES:
                return _projection(home, _record_by_id(home, session_id))
            progress = brainstorming.coordination_projection(snapshot.state)
            interruption = {
                "after_completed_turns": (
                    0 if progress is None else len(progress["completed_turns"])
                ),
                "plain": reason,
            }
            try:
                store.close_with_interruption(
                    session_id,
                    snapshot.revision,
                    interruption,
                    _failure_result(snapshot.state, reason),
                    _closing_summary(
                        snapshot.state,
                        reason,
                        "Ending the explicitly stopped discussion preserves "
                        "its accepted history and prevents further task work.",
                    ),
                )
                return _projection(home, _record_by_id(home, session_id))
            except brainstorming.RevisionConflict:
                continue
        raise PublicLifecycleError(503, UNAVAILABLE)
    except PublicLifecycleError:
        raise
    except Exception as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc
    finally:
        with _STOPS_GUARD:
            _STOPS_IN_FLIGHT.discard(token)


def _stop_authorized(home, session_id, record):
    store = brainstorming.SessionStore(state_directory(home))
    try:
        snapshot = store.read(session_id)
    except Exception as exc:
        raise PublicLifecycleError(503, UNAVAILABLE) from exc
    if snapshot is None:
        raise PublicLifecycleError(503, UNAVAILABLE)
    if snapshot.state["status"] in brainstorming.TERMINAL_STATUSES:
        return _projection(home, record)

    if not _signal_lifecycle(record):
        raise PublicLifecycleError(409, STOP_INCOMPLETE)
    if record.get("pid"):
        _clear_pid(home, session_id, record["pid"])
        record["pid"] = None
    current = _record_by_id(home, session_id)
    return _projection(home, current)


def start_session(
    home,
    session_id,
    authorize,
    resolve_staffing_session=None,
    recover_revision=None,
    before_recovery=None,
    resume_round_pause=True,
):
    """Resume a stopped session, optionally reopening an exact operational failure.

    *resolve_staffing_session*, when given, is called with the stored record
    and answers the staffing session its calls resolve through. It is the
    only source a PRE-CUTOVER attached record has — its registry entry
    predates the durable mark and this restart does not add one — and it is
    ignored both for a record that carries the mark, which is its own
    authority, and for a pre-cutover explicit static binding, which the
    router does not staff at all.
    """
    record = _record_by_id(home, session_id)
    _authorize_record(record, authorize)
    token = (os.path.abspath(home), session_id)
    launch = None
    try:
        store = brainstorming.SessionStore(state_directory(home))
        with _locked_registry(home):
            with _STOPS_GUARD:
                if token in _STOPS_IN_FLIGHT:
                    raise PublicLifecycleError(409, STOP_INCOMPLETE)
            document = _load_registry(home)
            current = _find_record(document, session_id)
            if current is None:
                raise PublicLifecycleError(404, UNKNOWN_SESSION)
            snapshot = store.read(session_id)
            if snapshot is None:
                raise PublicLifecycleError(503, UNAVAILABLE)
            recovering = recover_revision is not None
            if recovering:
                if (
                    type(recover_revision) is not int
                    or snapshot.revision != recover_revision
                    or not brainstorming.recoverable_operational_failure(snapshot.state)
                    or _process_alive(current)
                    or store.read_turn_attempt(session_id) is not None
                    or store.read_external_intervention(session_id) is not None
                    or store.read_task_effect_attempt(session_id) is not None
                ):
                    raise PublicLifecycleError(409, CONTINUATION_CONFLICT)
                try:
                    session_repository.require_accepted_repository(
                        snapshot.state, session_id=session_id
                    )
                except session_repository.SessionRepositoryError as exc:
                    raise PublicLifecycleError(409, CONTINUATION_CONFLICT) from exc
            if (
                (snapshot.state["status"] in brainstorming.TERMINAL_STATUSES
                 and not recovering)
                or snapshot.state["status"] == "waiting"
                or (snapshot.state.get("paused_after_round", False)
                    and not resume_round_pause)
                or _process_alive(current)
            ):
                return _projection(home, current)
            supplied = None
            if (
                resolve_staffing_session is not None
                and "staffing_session" not in current
                and _router_staffed(current)
            ):
                # Asked ONLY when the record cannot answer AND the answer
                # would decide something. A marked record is its own
                # authority, and a stored explicit static binding is staffed
                # by its own pins; reaching outside either for a session
                # neither of them asks would also hand that outside lookup a
                # veto: its failure — an owning run deregistered, moved or
                # no longer exposing the wait attachment — would refuse a
                # restart the record can fully staff on its own.
                supplied = _validate_staffing_session(
                    resolve_staffing_session(current)
                )
            launch = _launch_lifecycle_process(
                home,
                session_id,
                staffing_session=record_staffing_session(current, supplied),
            )
            if launch.process.poll() is not None:
                raise PublicLifecycleError(503, UNAVAILABLE)
            current["pid"] = launch.process.pid
            _save_registry(home, document)
            if recovering:
                store.recover_operational_failure(
                    session_id, recover_revision, before_accept=before_recovery
                )
            elif snapshot.state.get("paused_after_round", False):
                def release_paused_round():
                    if brainstorming.repository_session(snapshot.state):
                        try:
                            session_repository.require_accepted_repository(
                                snapshot.state, session_id=session_id
                            )
                        except session_repository.SessionRepositoryError as exc:
                            raise PublicLifecycleError(409, CONTINUATION_CONFLICT) from exc
                    # As with Continue, the registry lock excludes the child
                    # until the exact session revision has been accepted.
                    _release_started(launch)

                store.release_round_pause(
                    session_id, snapshot.revision,
                    before_accept=release_paused_round,
                )
            resumed = copy.deepcopy(current)
        _track_child(home, session_id, launch.process)
        if not snapshot.state.get("paused_after_round", False):
            _release_started(launch)
        return _projection(home, resumed)
    except PublicLifecycleError:
        if launch is not None:
            launch.abort()
            _clear_pid(home, session_id, launch.process.pid)
        raise
    except (brainstorming.RevisionConflict, brainstorming.IllegalTransition) as exc:
        if launch is not None:
            launch.abort()
            _clear_pid(home, session_id, launch.process.pid)
        raise PublicLifecycleError(409, CONTINUATION_CONFLICT) from exc
    except Exception as exc:
        if launch is not None:
            launch.abort()
            _clear_pid(home, session_id, launch.process.pid)
        raise PublicLifecycleError(503, UNAVAILABLE) from exc


def _record_classifier_activity(
    store, session_id, call, billing=None, staffing_fallback=None
):
    """Record the classifier's physical LLM call without making it a turn."""
    attempt = store.read_turn_attempt(session_id)
    snapshot = store.read(session_id)
    if attempt is None or snapshot is None:
        return
    provider_attempt = attempt.get("provider_attempt", 1)
    action_id = "%s:classifier" % attempt["token"]
    digest = hashlib.sha256(
        ("%s:%d" % (action_id, provider_attempt)).encode("utf-8")
    ).hexdigest()[:20]
    event_id = "activity-%s" % digest
    try:
        raw_ref = store.save_activity_output(
            session_id, event_id, call.get("raw") or ""
        )
    except Exception:
        raw_ref = None
    participants = snapshot.state["run_config"]["participants"]
    completed = attempt["completed_turn_count"]
    kind = attempt.get("kind", "discussion_turn")
    round_number = (
        completed // len(participants) + 1
        if kind == "discussion_turn"
        else max(1, completed // len(participants))
    )
    event = {
        "id": event_id,
        "action_id": action_id,
        "provider_attempt": provider_attempt,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "started_at": float(call["started_at"]),
        "duration_s": float(call["duration_s"]),
        "kind": "classifier",
        "stage": "classification",
        "round": round_number,
        "participant_id": "recovery-classifier",
        "model_family": call["family"],
        "model": call.get("model"),
        "effort": call.get("effort"),
        "status": call["status"],
    }
    if staffing_fallback:
        event["staffing_fallback"] = staffing_fallback
    if raw_ref is not None:
        event["raw_ref"] = raw_ref
    prompt_path = call.get("prompt_path")
    if isinstance(prompt_path, str) and prompt_path:
        event["prompt_ref"] = os.path.basename(prompt_path)
    token_usage = runners.normalize_token_usage(call.get("token_usage"))
    if token_usage is not None:
        event["token_usage"] = token_usage
    if call.get("token_usage_partial", False):
        event["token_usage_partial"] = True
    quoted = pricing.quote_many(
        call.get("family"),
        call.get("model"),
        call.get("cost_payloads"),
        billing=(billing or {}).get(call.get("family")),
    )
    if quoted.api_usd is not None and quoted.real_usd is not None:
        event["cost"] = quoted.as_dict()
    else:
        event["cost_partial"] = True
    if call["status"] == "failed":
        event["failure_type"] = call.get("failure_type") or "execution"
        event["error"] = str(
            call.get("error") or "failure classifier call failed"
        )[:4000]
    store.append_activity(session_id, event)
    store.finish_turn_classifier_call(session_id)


def _add_session_cost(events):
    """Sum a session's priced turns. An unpriced one leaves the flag to say
    so rather than being dropped from the amount."""
    total = None
    for event in events:
        cost = event.get("cost")
        if not isinstance(cost, dict):
            continue
        if total is None:
            total = {"api_usd": 0.0, "real_usd": 0.0}
        for field in ("api_usd", "real_usd"):
            amount = cost.get(field)
            if isinstance(amount, (int, float)) and not isinstance(
                amount, bool
            ):
                total[field] += float(amount)
    return total


def _participant_execution(
    store,
    record,
    participant_process_factory,
    staffing_binding=None,
):
    runtime = record["runtime"]
    session_id = record["id"]

    def record_prompt(family, prompt):
        attempt = store.read_turn_attempt(session_id)
        label = session_id
        if attempt is not None:
            stage = (attempt.get("action_context") or {}).get("stage")
            label = "%s-%03d-%s%s" % (
                attempt.get("kind", "discussion_turn"),
                attempt["completed_turn_count"] + 1,
                attempt["participant_id"],
                ("-" + stage) if stage else "",
            )
        else:
            effect_attempt = store.read_task_effect_attempt(session_id)
            if effect_attempt is not None:
                label = "production-effect-%s" % effect_attempt["token"]
        return runners.save_prompt_trace(
            store.prompt_directory(session_id),
            family,
            prompt,
            label=label,
        )

    provider = runners.SubprocessRunner(
        runtime["commands"],
        runtime.get("timeouts") or {},
        env=beam.worker_env(runtime.get("beam_versions")),
        stall_window_s=runtime.get("worker_stall_window_s"),
        stall_min_cpu_s=runtime.get("worker_stall_min_cpu_s"),
        participant_process_factory=participant_process_factory,
        prompt_recorder=record_prompt,
    )
    snapshot = store.read(record["id"])
    if snapshot is None:
        raise brainstorming.SessionNotFound(record["id"])
    activity = store.read_activity(session_id)
    activity_events = (activity or {}).get("events") or []
    positions = _seat_positions(snapshot.state["run_config"]["participants"])
    available = list(runtime.get("families_order") or [])
    bindings = {}
    for participant in snapshot.state["run_config"]["participants"]:
        binding_ref = (
            participant["executor_ref"]
            if participant["delivery"] == "llm"
            else participant["external_ref"]
        )
        seat = (runtime.get("executors") or {}).get(binding_ref)
        if seat is None:
            if participant["delivery"] == "external":
                continue
            family = participant["model_family"]
            seat = runtime.get("model_defaults", {}).get(family) or {}
        else:
            family = seat["model_family"]
        participant_session = snapshot.state.get(
            "participant_sessions", {}
        ).get(participant["id"])
        prior_calls = [
            event for event in activity_events
            if event.get("participant_id") == participant["id"]
        ]
        if (
            staffing_binding is None
            and family == "codex"
            and participant_session is not None
            and prior_calls
            and all(event.get("token_usage") is not None
                    for event in prior_calls)
        ):
            provider.seed_codex_session_usage(
                brainstorming.provider_session_ref(
                    binding_ref, participant_session
                ),
                runners.add_token_usage(
                    *(event["token_usage"] for event in prior_calls)
                ),
            )
        current_resolver = None
        if staffing_binding is not None:
            # One resolver per SEAT: the role and the roster position are
            # fixed by the persisted roster, and only the discussion round
            # moves — the execution seam supplies it immediately before the
            # physical call.
            current_resolver = _SeatStaffing(
                staffing_binding["home"],
                staffing_binding["session"],
                "brainstorm",
                positions[participant["id"]],
                available,
                milestone_material=staffing_binding.get(
                    "milestone_material", False
                ),
            )

        bindings[binding_ref] = execution.RunnerParticipantExecutor(
            family,
            provider,
            model=seat.get("model"),
            effort=seat.get("effort"),
            current_resolver=current_resolver,
            fresh_each_call=current_resolver is not None,
        )

    def classify_failure(session_id, participant, _executor, exc):
        classifier_resolver = None
        if staffing_binding is None:
            failed_family = _executor.model_family
            families = runtime.get("families_order") or [failed_family]
            opposite = next(
                (family for family in families if family != failed_family),
                failed_family,
            )
            defaults = (
                (runtime.get("model_defaults") or {}).get(opposite) or {}
            )
            classifier = opposite
            cls_model = defaults.get("model")
            cls_effort = defaults.get("effort")
        else:
            # Which family types a failure is the document's own `classify`
            # seat, not the family opposite the call that failed. Resolved
            # by the dispatch hook and NOWHERE else: the LLM stage sits
            # behind the deterministic patterns and behind
            # `error_classifier`, so most failures never make a classifier
            # call at all — and asking here would let a surfaced condition
            # stop a call nobody was going to make, and bury the failure the
            # discussion actually has under it.
            classifier_resolver = _SeatStaffing(
                staffing_binding["home"],
                staffing_binding["session"],
                "classify",
                1,
                available,
                round_number=1,
                milestone_material=staffing_binding.get(
                    "milestone_material", False
                ),
            )
            classifier = cls_model = cls_effort = None
        error_type, resume_at, evidence = errclass.classify_worker_failure(
            exc,
            runner=provider,
            opposite_family=classifier,
            workspace=snapshot.state["request"]["workspace_path"],
            use_llm=bool(runtime.get("error_classifier", True)),
            classifier_model=cls_model,
            classifier_effort=cls_effort,
            on_llm_start=lambda call: store.begin_turn_classifier_call(
                session_id, call
            ),
            on_llm_call=lambda call: _record_classifier_activity(
                store,
                session_id,
                call,
                runtime.get("billing"),
                staffing_fallback=getattr(
                    classifier_resolver, "staffing_fallback", None
                ),
            ),
            resolve_dispatch=(
                None if classifier_resolver is None
                else classifier_resolver.as_dispatch()
            ),
        )
        return {
            "error_type": error_type,
            "resume_at": resume_at,
            "evidence": evidence,
        }

    return execution.ParticipantExecution(
        store, bindings, failure_classifier=classify_failure,
        billing=(runtime.get("billing") or {}),
    )


def apply_production_effect(
    home,
    session_id,
    authorize,
    prompt,
    validator,
    staffing_session=None,
    participant_process_factory=None,
):
    """Dispatch post-agreement work through the session's resolved lead.

    The agreed production call is an automatic call like any other: a
    router-backed discussion resolves it afresh here, so a session or
    document or material edit made after the discussion closed reaches it.
    """
    record = _record_by_id(home, session_id)
    _authorize_record(record, authorize)
    store = brainstorming.SessionStore(state_directory(home))
    snapshot = store.read(session_id)
    if snapshot is None or snapshot.state["status"] != "success":
        raise PublicLifecycleError(409, STOP_INCOMPLETE)
    participant_execution = _participant_execution(
        store,
        record,
        participant_process_factory or _spawn_participant,
        staffing_binding=_record_staffing_binding(
            home,
            record,
            _validate_staffing_session(staffing_session),
            milestone_material=(
                session_calls.charge_from_state(snapshot.state) is not None
            ),
        ),
    )
    return participant_execution.production_effect(
        session_id,
        prompt,
        record["execution_context"],
        validator,
    )


def _safe_operational_failure(store, coordinator, session_id):
    """Record the stopped discussion and fail after exact target recovery."""
    reason = "The discussion stopped because participant execution failed."
    try:
        intervention = store.read_external_intervention(session_id)
        if (
            intervention is not None
            and not intervention["provider_quiescent"]
        ):
            return False
        for _attempt in range(8):
            snapshot = store.read(session_id)
            if snapshot is None:
                return False
            if snapshot.state["status"] in brainstorming.TERMINAL_STATUSES:
                return True
            try:
                snapshot = coordinator.prepare(session_id)
            except brainstorming.RevisionConflict:
                continue
            result = _failure_result(snapshot.state, reason)
            summary = _closing_summary(
                snapshot.state,
                reason,
                "Ending the failed discussion preserves its last accepted work.",
            )
            projection = brainstorming.coordination_projection(snapshot.state)
            if projection is None:
                return False
            interruption = {
                "after_completed_turns": len(projection["completed_turns"]),
                "plain": reason,
            }
            try:
                store.close_with_interruption(
                    session_id,
                    snapshot.revision,
                    interruption,
                    result,
                    summary,
                    failure_origin="operational",
                )
                return True
            except brainstorming.RevisionConflict:
                continue
        return False
    except Exception:
        return False


def _wait_operational_retry(pending):
    retry = pending.retry
    print(
        "[recovery] %s; retrying the same Brainstorming action in 5 minutes"
        % retry["error_type"],
        flush=True,
    )
    while True:
        remaining = retry["retry_at"] - time.time()
        if remaining <= 0:
            return
        time.sleep(min(60.0, remaining))


def _wait_for_external_response(
    store,
    participant_execution,
    record,
    pending,
    execution_context,
    turn_preparer=None,
):
    """Wait without a target lock; optionally let the narrator answer."""
    token = pending.intervention["token"]
    while True:
        intervention = store.read_external_intervention(record["id"])
        if intervention is None:
            return
        if intervention["token"] != token:
            raise brainstorming.HistoryRewriteError(
                "external intervention changed while waiting"
            )
        if intervention["response"] is not None:
            return
        provider = (record["runtime"].get("external_providers") or {}).get(
            next(
                participant["external_ref"]
                for participant in store.read(record["id"]).state[
                    "run_config"
                ]["participants"]
                if participant["id"] == intervention["participant_id"]
            )
        )
        if provider is None:
            raise brainstorming.HistoryRewriteError(
                "external participant has no provider binding"
            )
        if not intervention["provider_quiescent"]:
            raise brainstorming.HistoryRewriteError(
                "an earlier external provider call is not confirmed finished"
            )
        if provider["kind"] == "manual":
            time.sleep(1.0)
            continue

        claimed = store.claim_external_intervention(record["id"], token)
        snapshot = store.read(record["id"])
        prepare_call = None
        if (
            claimed["action_kind"] == "discussion_turn"
            and turn_preparer is not None
        ):
            participant = next(
                item for item in snapshot.state["run_config"]["participants"]
                if item["id"] == claimed["participant_id"]
            )
            revision = (
                snapshot.state["accepted_target_revision"]
                or snapshot.state["recovery_baseline_revision"]
            )
            target_revision = (
                revision
                if brainstorming.repository_session(snapshot.state)
                else store.read_target_revision(record["id"], revision)
            )
            prepare_call = lambda correction: turn_preparer(
                snapshot.state,
                participant,
                claimed["round"],
                target_revision,
                correction,
            )
            prompt = None
        else:
            prompt = coordination.build_external_narrator_prompt(
                snapshot.state, claimed
            )
        try:
            if claimed["action_kind"] == "discussion_turn":
                exchange = (
                    participant_execution.exchange_prepared_quiescent
                    if prepare_call is not None else
                    participant_execution.exchange_quiescent
                )
                args = (
                    (record["id"], claimed["participant_id"], prepare_call,
                     execution_context)
                    if prepare_call is not None else
                    (record["id"], claimed["participant_id"], prompt,
                     execution_context)
                )
                repository_backed = brainstorming.repository_session(
                    snapshot.state
                )
                envelope, result = exchange(
                    *args,
                    before_repair=lambda: store.retry_external_provider(
                        record["id"], token
                    ),
                    after_validate=(
                        None
                        if repository_backed else
                        lambda accepted: store.complete_external_provider(
                            record["id"],
                            token,
                            {"markdown": accepted["markdown"]},
                        )
                    ),
                )
                if repository_backed:
                    outcome = getattr(result, "repository_turn", None) or {}
                    completed_revision = outcome.get("revision")
                    if completed_revision is None:
                        raise brainstorming.HistoryRewriteError(
                            "repository narrator exposed no Git revision"
                        )
                    store.complete_external_provider(
                        record["id"],
                        token,
                        {
                            "markdown": envelope["markdown"],
                            "target_revision": completed_revision,
                            "ready": envelope.get("ready") is True,
                        },
                    )
            else:
                envelope, _result = (
                    participant_execution.exchange_control_quiescent(
                        record["id"],
                        claimed["participant_id"],
                        prompt,
                        execution_context,
                        coordination.validate_closure_vote_envelope,
                        before_repair=lambda: store.retry_external_provider(
                            record["id"], token
                        ),
                        after_validate=lambda accepted: (
                            store.complete_external_provider(
                                record["id"],
                                token,
                                {"vote": accepted["vote"]},
                            )
                        ),
                    )
                )
        except session_repository.ReadOnlyTurnInvalidated as exc:
            store.mark_external_provider_quiescent(
                record["id"], token
            )
            outcome = getattr(exc, "repository_turn", None) or {}
            completed_revision = outcome.get("revision")
            current = store.read(record["id"])
            if (
                completed_revision is not None
                and current is not None
                and brainstorming.repository_session(current.state)
                and completed_revision
                != (
                    current.state["accepted_target_revision"]
                    or current.state["recovery_baseline_revision"]
                )
            ):
                coordination.advance_repository_revision_after_round_extensions(
                    store,
                    record["id"],
                    current,
                    completed_revision,
                )
                store.discard_unanswered_external_intervention(
                    record["id"], token
                )
                return
            continue
        except BaseException as exc:
            latest = store.read_external_intervention(record["id"])
            if latest is not None and latest["response"] is not None:
                return
            if getattr(exc, "worker_quiescent", None) is True:
                # A refusal before the provider started leaves no call to
                # account for; the preservation below then writes nothing.
                store.mark_external_provider_quiescent(
                    record["id"],
                    token,
                    dispatch_refused=getattr(
                        exc, "brainstorming_dispatch_refused", False
                    ) is True,
                )
            classification = getattr(
                exc, "brainstorming_failure_classification", None
            )
            if (
                not isinstance(classification, dict)
                or classification.get("error_type")
                not in brainstorming.RECOVERABLE_FAILURE_TYPES
            ):
                raise
            print(
                "[recovery] %s; retrying the external narrator in 5 minutes"
                % classification["error_type"],
                flush=True,
            )
            deadline = time.monotonic() + coordination.OPERATIONAL_RETRY_S
            while time.monotonic() < deadline:
                time.sleep(min(60.0, deadline - time.monotonic()))
            continue
        return


def _lifecycle_at_rest(state):
    return (
        state["status"] in (*brainstorming.TERMINAL_STATUSES, "waiting")
        or state.get("paused_after_round", False)
    )


def run_lifecycle(
    home,
    session_id,
    participant_process_factory=None,
    require_pid_claim=True,
    staffing_session=None,
):
    """Drive complete ordered rounds and closure until one terminal result."""
    try:
        with _locked_registry(home):
            record = _find_record(_load_registry(home), session_id)
            if record is None:
                return 2
            record = copy.deepcopy(record)
        if require_pid_claim and record["pid"] != os.getpid():
            return 2
        store = brainstorming.SessionStore(state_directory(home))
        seed = store.read(session_id)
        milestone_material = bool(
            seed is not None
            and session_calls.charge_from_state(seed.state) is not None
        )
        staffing_binding = _record_staffing_binding(
            home,
            record,
            staffing_session,
            milestone_material=milestone_material,
        )
        participant_execution = _participant_execution(
            store,
            record,
            participant_process_factory or _spawn_participant,
            staffing_binding=staffing_binding,
        )
        prompt_set = (
            prompt_sets.DEFAULT_SET_NAME
            if seed is None else session_prompt_set(record, seed.state)
        )
        prompt_project_context = (
            record["execution_context"]
            if isinstance(record["execution_context"].get("primary"), dict)
            else None
        )
        turn_preparer = (
            None if seed is None else
            lambda state, participant, round_number, target_revision,
                   correction: session_calls.prepare_turn(
                       home,
                       state,
                       participant,
                       round_number,
                       target_revision,
                       correction,
                       staffing_session=(
                           staffing_binding["session"]
                           if staffing_binding is not None else None
                       ),
                       prompt_set=prompt_set,
                       project_context=prompt_project_context,
                       session_id=session_id,
                   )
        )
        coordinator = coordination.BrainstormingCoordinator(
            store, participant_execution, turn_preparer=turn_preparer
        )
        resumed = coordinator.reconcile_external_intervention(session_id)
        if _lifecycle_at_rest(resumed.state):
            return 0
        while True:
            try:
                prepared = coordinator.prepare(session_id)
                break
            except coordination.OperationalRetryPending as pending:
                _wait_operational_retry(pending)
        if _lifecycle_at_rest(prepared.state):
            return 0
        execution_context = record["execution_context"]

        if brainstorming.repository_session(prepared.state):
            while True:
                snapshot = store.read(session_id)
                if snapshot is None:
                    return 2
                if _lifecycle_at_rest(snapshot.state):
                    return 0
                try:
                    snapshot = coordinator.run_next_turn(
                        session_id, execution_context
                    )
                except coordination.ExternalInterventionPending as pending:
                    _wait_for_external_response(
                        store,
                        participant_execution,
                        record,
                        pending,
                        execution_context,
                        turn_preparer,
                    )
                    continue
                except brainstorming.RevisionConflict:
                    continue
                if _lifecycle_at_rest(snapshot.state):
                    return 0

        discussion_due_after_closure = False
        while True:
            snapshot = store.read(session_id)
            if snapshot is None:
                return 2
            if _lifecycle_at_rest(snapshot.state):
                return 0
            pending_attempt = store.read_turn_attempt(session_id)
            projection = brainstorming.coordination_projection(snapshot.state)
            participant_count = len(snapshot.state["run_config"]["participants"])
            closure_due = (
                projection is not None
                and projection["rounds_used"] > 0
                and len(projection["completed_turns"])
                == projection["rounds_used"] * participant_count
                and snapshot.state.get("continued_after_rounds")
                != projection["rounds_used"]
                and not any(
                    event["kind"] == "closure_ballot"
                    and event["fact"]["after_completed_rounds"]
                    == projection["rounds_used"]
                    for event in snapshot.state["transcript_events"]
                )
            )
            if (
                not discussion_due_after_closure
                and (
                    closure_due
                    or (
                        pending_attempt is not None
                        and pending_attempt.get("kind", "discussion_turn")
                        == "closure"
                    )
                )
            ):
                try:
                    snapshot = coordinator.run_closure(
                        session_id, execution_context
                    )
                except coordination.ExternalInterventionPending as pending:
                    _wait_for_external_response(
                        store,
                        participant_execution,
                        record,
                        pending,
                        execution_context,
                        turn_preparer,
                    )
                    continue
                except coordination.OperationalRetryPending as pending:
                    _wait_operational_retry(pending)
                    continue
                except brainstorming.RevisionConflict:
                    continue
                if _lifecycle_at_rest(snapshot.state):
                    return 0
                discussion_due_after_closure = True
                continue
            discussion_due_after_closure = False
            starting_round = snapshot.state["rounds_used"]
            while snapshot.state["rounds_used"] == starting_round:
                try:
                    snapshot = coordinator.run_next_turn(
                        session_id, execution_context
                    )
                except coordination.ExternalInterventionPending as pending:
                    _wait_for_external_response(
                        store,
                        participant_execution,
                        record,
                        pending,
                        execution_context,
                        turn_preparer,
                    )
                    continue
                except coordination.OperationalRetryPending as pending:
                    _wait_operational_retry(pending)
                    continue
                except brainstorming.RevisionConflict:
                    snapshot = store.read(session_id)
                    if (
                        snapshot is not None
                        and _lifecycle_at_rest(snapshot.state)
                    ):
                        return 0
                if (
                    snapshot is not None
                    and _lifecycle_at_rest(snapshot.state)
                ):
                    return 0
    except LifecycleStop:
        return 3
    except session_repository.ResumableRepositoryTurnError:
        # The rejected call's repository was restored, or its unchanged
        # accepted authority was verified after a recoverable provider fault.
        # This also covers a routed external narrator. Stop without closing so
        # Start, after a runtime repair, repeats this same seat and round.
        traceback.print_exc(file=sys.stderr)
        return 3
    except Exception:
        traceback.print_exc(file=sys.stderr)
        try:
            store
            coordinator
        except UnboundLocalError:
            return 3
        return 4 if _safe_operational_failure(
            store, coordinator, session_id
        ) else 3


def _install_stop_handler():
    def stop(_signum, _frame):
        runners.kill_active_worker_groups()
        raise LifecycleStop()

    signal.signal(signal.SIGTERM, stop)


def _wait_for_start(fd):
    try:
        return os.read(fd, 1) == b"1"
    finally:
        os.close(fd)


def main(argv=None):
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    run = subparsers.add_parser("run")
    run.add_argument("--home", required=True)
    run.add_argument("--session", required=True)
    run.add_argument("--start-fd", required=True, type=int)
    # The staffing session a PRE-CUTOVER attached record resolves through:
    # its registry entry predates the durable mark and is never rewritten to
    # add one, so its launcher — the run that owns it — supplies the
    # reference here. A record that carries the mark is its own authority
    # and needs no argument.
    run.add_argument("--staffing-session")
    # Retired flags a pre-cutover driver still in memory passes when it
    # spawns this newer on-disk module: accepted and ignored, so the
    # executor starts instead of dying in argparse (2026-08-21 deploy skew
    # left sessions running with a dead executor). Keep for one deploy
    # generation past the staffing cutover.
    run.add_argument("--model-profile-state", help=argparse.SUPPRESS)
    run.add_argument("--model-profiles-home", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.command != "run" or not _wait_for_start(args.start_fd):
        return 2
    _install_stop_handler()
    return run_lifecycle(
        args.home,
        args.session,
        staffing_session=args.staffing_session,
    )


if __name__ == "__main__":
    raise SystemExit(main())
