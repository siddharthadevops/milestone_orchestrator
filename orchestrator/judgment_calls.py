"""Prepared prompt and reply boundary for direct milestone judgments/repair.

The driver owns scheduling and repository transitions.  This adapter owns the
fresh routed charge, the complete current authority block, and the validator
bound to exactly the sections, questions, safeguards, and roots served to one
physical review, delta-review, fixer, or rating attempt.
"""

from __future__ import annotations

import collections
import copy
import json

from . import (
    contracts,
    prompt_authority,
    prompt_contracts,
    prompt_router,
    prompt_sets,
    prompts,
    verifiers,
    workareas,
)


JUDGMENT_JOBS = frozenset((
    "review_round@skeleton",
    "review_round@slice_doc",
    "review_round@slice_impl",
    "delta_review@skeleton",
    "delta_review@slice_doc",
    "delta_review@slice_impl",
    "fix_findings@skeleton",
    "fix_findings@slice_doc",
    "fix_findings@slice_impl",
    "reclassify@doc",
    "merge_repair@workspace",
    "suite_checkpoint@workspace",
))

_REQUIRED_JOB_PAYLOADS = {
    "review_round@skeleton": frozenset((
        "workspace", "task", "goal_path", "skeleton_path",
    )),
    "review_round@slice_doc": frozenset((
        "workspace", "task", "goal_path", "skeleton_path", "target",
        "reference_path",
    )),
    "review_round@slice_impl": frozenset((
        "workspace", "task", "goal_path", "skeleton_path", "target",
        "reference_path",
    )),
    "delta_review@skeleton": frozenset((
        "workspace", "delta_base_revision", "goal_path",
    )),
    "delta_review@slice_doc": frozenset((
        "workspace", "delta_base_revision", "goal_path", "skeleton_path",
        "reference_path",
    )),
    "delta_review@slice_impl": frozenset((
        "workspace", "delta_base_revision", "goal_path", "skeleton_path",
        "reference_path",
    )),
    "fix_findings@skeleton": frozenset((
        "workspace", "goal_path", "skeleton_path", "queued_findings",
    )),
    "fix_findings@slice_doc": frozenset((
        "workspace", "task_subject", "goal_path", "skeleton_path",
        "editable_path", "queued_findings",
    )),
    "fix_findings@slice_impl": frozenset((
        "workspace", "task_subject", "goal_path", "skeleton_path",
        "editable_path", "queued_findings",
    )),
    "reclassify@doc": frozenset((
        "workspace", "artifact_path", "builders",
        "finding_severity",
        "finding_id",
        "finding_summary",
        "finding_plain",
        "finding_example",
    )),
    "merge_repair@workspace": frozenset((
        "workspace", "wipe_reason", "wipe_boundary", "source_kind",
        "source_base_role", "source_base_revision", "accepted_revision",
        "opening_reconciliation_account", "required_outcome",
    )),
    "suite_checkpoint@workspace": frozenset((
        "workspace", "checkpoint_reason",
    )),
}

_REQUIRED_CONTRACT_SECTIONS = {
    "review_round": frozenset((
        "review_contract", "review_blocked", "need_rethink",
    )),
    "delta_review": frozenset((
        "review_contract", "review_blocked", "need_rethink",
    )),
    "fix_findings": frozenset((
        "fix_results", "fix_blocked", "need_rethink",
    )),
    "reclassify": frozenset(("reclassify_result",)),
    "merge_repair": frozenset(("merge_repair_result",)),
    "suite_checkpoint": frozenset(("suite_checkpoint_result",)),
}

_SHARED_CONTRACT_SECTIONS = frozenset((
    "envelope_compact", "envelope_verbose", "questions_output",
))

_PROJECT_AUTHORITY_FIELDS = frozenset((
    "project",
    "work_area",
    "primary",
    "additional",
    "reuse_sources",
    "safeguards",
))

PreparedJudgmentCall = collections.namedtuple(
    "PreparedJudgmentCall",
    ("prompt", "validate", "prompt_set_fallback", "bound", "complete"),
)
PreparedJudgmentCall.__new__.__defaults__ = (None,)


def _current_amendments(amendments):
    """Render one unconditional, replacing mutable-authority block."""
    if not isinstance(amendments, (list, tuple)):
        raise prompt_router.PromptRouterError(
            "current amendments must be a sequence"
        )
    if any(not isinstance(item, dict) for item in amendments):
        raise prompt_router.PromptRouterError(
            "current amendments contain a malformed entry"
        )
    operator = [
        item for item in amendments
        if item.get("authority") != "brainstorming_design"
    ]
    design = [
        item for item in amendments
        if item.get("authority") == "brainstorming_design"
    ]
    return prompt_authority.current_amendments(operator, design)


def _validate_project_authority(authority):
    missing = sorted(_PROJECT_AUTHORITY_FIELDS - set(authority))
    if missing:
        raise prompt_router.PromptRouterError(
            "project_context is missing authority field %r" % missing[0]
        )
    for field in ("project", "work_area"):
        if not isinstance(authority[field], str) or not authority[field]:
            raise prompt_router.PromptRouterError(
                "project_context.%s must be a non-empty string" % field
            )
    if not isinstance(authority["primary"], dict):
        raise prompt_router.PromptRouterError(
            "project_context.primary must be an object"
        )
    if not isinstance(authority["additional"], list):
        raise prompt_router.PromptRouterError(
            "project_context.additional must be a list"
        )
    if not isinstance(authority["safeguards"], list):
        raise prompt_router.PromptRouterError(
            "project_context.safeguards must be a list"
        )
    reuse_sources = authority["reuse_sources"]
    if reuse_sources is not None:
        try:
            workareas._meta_value({"reuse_sources": reuse_sources})
        except ValueError as exc:
            raise prompt_router.PromptRouterError(
                "project_context.%s" % exc
            ) from exc


def _mounted_variable_declarations(prompt):
    declarations = collections.Counter()
    for section in ("instructions", "output_contract"):
        for unit in prompt[section]:
            for declaration in unit["variables"]:
                declarations[declaration["name"]] += 1
    return declarations


def _mounted_variable_substitutions(prompt, variable):
    placeholder = "{{%s}}" % variable
    return sum(
        line.count(placeholder)
        for section in ("instructions", "output_contract")
        for unit in prompt[section]
        for line in unit["text"]
    )


def prepare(
    home,
    *,
    job,
    material,
    values,
    amendments,
    prompt_set="default",
    project_context=None,
    workspace=None,
    queued_findings=None,
    correction=None,
    fixer_recovery_state=None,
    design_correction=None,
    configured_suite_commands=None,
    periodic_checkpoint=None,
    suite_repair=None,
    suite_checkpoint_origin=False,
    adjudication_ids=(),
    contestable_ids=(),
    implementation_rating=False,
):
    """Freshly resolve, render, bind, and pair one direct technical charge."""
    if job not in JUDGMENT_JOBS:
        raise prompt_router.PromptRouterError(
            "job %r is not a direct milestone judgment/repair charge" % job
        )
    if not isinstance(values, dict):
        raise prompt_router.PromptRouterError("values must be an object")
    if set(values).intersection((
        "operator_amendments", "ecosystem_map", "queued_findings",
        "contract_correction", "fixer_recovery_state",
        "verification_commands", "periodic_checkpoint", "suite_repair",
        "suite_checkpoint_origin", "adjudication_ids", "contestable_ids",
    )):
        raise prompt_router.PromptRouterError(
            "judgment-owned values are adapter-owned"
        )
    kind = prompt_router.DIRECT_ROUTES[job][0]
    if not isinstance(suite_checkpoint_origin, bool):
        raise prompt_router.PromptRouterError(
            "suite checkpoint origin must be a boolean"
        )
    if not isinstance(adjudication_ids, (tuple, list, set, frozenset)) or any(
        not isinstance(entry, str) or not entry.strip()
        for entry in adjudication_ids
    ):
        raise prompt_router.PromptRouterError(
            "adjudication ids must be a collection of non-empty strings"
        )
    if kind != "fix_findings" and (suite_checkpoint_origin or adjudication_ids):
        raise prompt_router.PromptRouterError(
            "only fix_findings accepts suite origin or adjudication ids"
        )
    frozen_adjudication_ids = tuple(adjudication_ids)
    if not isinstance(contestable_ids, (tuple, list, set, frozenset)) or any(
        not isinstance(entry, str) or not entry.strip()
        for entry in contestable_ids
    ):
        raise prompt_router.PromptRouterError(
            "contestable ids must be a collection of non-empty strings"
        )
    if kind not in ("review_round", "delta_review") and contestable_ids:
        raise prompt_router.PromptRouterError(
            "only review_round and delta_review accept contestable ids"
        )
    frozen_contestable_ids = frozenset(contestable_ids)
    frozen_suite_commands = None
    if kind == "suite_checkpoint":
        if configured_suite_commands is not None:
            if (
                not isinstance(configured_suite_commands, list)
                or not configured_suite_commands
                or any(
                    not isinstance(command, str) or not command.strip()
                    for command in configured_suite_commands
                )
            ):
                raise prompt_router.PromptRouterError(
                    "configured suite commands must be a non-empty string list"
                )
            frozen_suite_commands = copy.deepcopy(
                configured_suite_commands
            )
    elif configured_suite_commands is not None:
        raise prompt_router.PromptRouterError(
            "only suite_checkpoint accepts configured suite commands"
        )
    frozen_periodic_checkpoint = None
    if periodic_checkpoint is not None:
        if kind != "suite_checkpoint":
            raise prompt_router.PromptRouterError(
                "only suite_checkpoint accepts periodic checkpoint scope"
            )
        try:
            frozen_periodic_checkpoint = copy.deepcopy(
                prompt_contracts.periodic_checkpoint_context(periodic_checkpoint)
            )
        except contracts.ContractError as exc:
            raise prompt_router.PromptRouterError(str(exc)) from exc
    if kind == "fix_findings":
        if not isinstance(queued_findings, list):
            raise prompt_router.PromptRouterError(
                "fix_findings requires its queued findings"
            )
        frozen_queued_findings = copy.deepcopy(queued_findings)
    elif queued_findings is not None:
        raise prompt_router.PromptRouterError(
            "only fix_findings accepts queued findings"
        )
    else:
        frozen_queued_findings = None

    frozen_suite_repair = None
    if suite_repair is not None:
        if kind != "fix_findings" or not isinstance(suite_repair, dict):
            raise prompt_router.PromptRouterError(
                "suite repair is valid only for fix_findings"
            )
        commands = suite_repair.get("commands")
        cadence = suite_repair.get("cadence")
        if (
            not isinstance(commands, list)
            or not commands
            or any(
                not isinstance(command, str) or not command.strip()
                for command in commands
            )
            or not isinstance(cadence, str)
            or not cadence.strip()
        ):
            raise prompt_router.PromptRouterError(
                "suite repair requires commands and cadence"
            )
        frozen_suite_repair = copy.deepcopy(suite_repair)
        try:
            prompt_contracts.periodic_checkpoint_context(
                frozen_suite_repair.get("periodic_checkpoint")
            )
        except contracts.ContractError as exc:
            raise prompt_router.PromptRouterError(str(exc)) from exc

    if design_correction is None:
        design_correction_sections = ()
    elif kind != "delta_review" or not isinstance(design_correction, dict) \
            or not design_correction:
        raise prompt_router.PromptRouterError(
            "design_correction requires a non-empty delta-review context"
        )
    else:
        design_correction_sections = (
            prompts.design_correction_verdict_section(
                copy.deepcopy(design_correction)
            ),
        )

    finding_call = kind in (
        contracts.KIND_REVIEW_ROUND,
        contracts.KIND_DELTA_REVIEW,
        contracts.KIND_FIX_FINDINGS,
    )
    runtime_instructions = ()
    if finding_call:
        runtime_instructions = (
            prompts.need_rethink_instruction(kind),
            prompts.finding_evidence_instruction(kind),
        )
        if job.endswith("@slice_impl") and not suite_checkpoint_origin:
            runtime_instructions += (prompts.implementation_obligations_instruction(),)
    if suite_checkpoint_origin:
        runtime_instructions += (prompts.suite_checkpoint_fix_instruction(),)
    if kind in ("review_round", "delta_review"):
        runtime_instructions += (
            prompts.review_contests_instruction(frozen_contestable_ids),
        )
    runtime_sections = (
        (prompts.need_rethink_output_section(),)
        if finding_call else ()
    )
    if implementation_rating:
        if kind != contracts.KIND_RECLASSIFY:
            raise prompt_router.PromptRouterError(
                "only reclassify accepts an implementation rating"
            )
        runtime_sections = (prompts.implementation_damage_section(),)
    consumer_sections = design_correction_sections + runtime_sections

    charge_values = dict(values)
    implementation_scope = charge_values.get("implementation_scope")
    if implementation_scope is None:
        charge_values.pop("implementation_scope", None)
    elif not job.endswith("@slice_impl"):
        raise prompt_router.PromptRouterError(
            "only slice implementation judgments accept an implementation scope"
        )
    elif isinstance(implementation_scope, dict):
        charge_values["implementation_scope"] = (
            prompts._implementation_scope_block(implementation_scope).rstrip(
                "\n"
            )
        )
    elif not isinstance(implementation_scope, str) \
            or not implementation_scope.strip():
        raise prompt_router.PromptRouterError(
            "implementation_scope must be a non-empty string or object"
        )
    else:
        charge_values["implementation_scope"] = (
            implementation_scope.rstrip("\n")
        )
    if correction is None:
        charge_values.pop("contract_correction", None)
    elif not isinstance(correction, str) or not correction.strip():
        raise prompt_router.PromptRouterError(
            "judgment correction must be non-empty text"
        )
    else:
        charge_values["contract_correction"] = correction.strip()
    if fixer_recovery_state is None:
        charge_values.pop("fixer_recovery_state", None)
    elif (
        job.split("@", 1)[0] != "fix_findings"
        or fixer_recovery_state != "pending_partial_delta"
    ):
        raise prompt_router.PromptRouterError(
            "invalid fixer recovery state"
        )
    else:
        charge_values["fixer_recovery_state"] = fixer_recovery_state
    if frozen_queued_findings is not None:
        charge_values["queued_findings"] = json.dumps(
            frozen_queued_findings,
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        )
    amendments_block = _current_amendments(amendments)
    charge_values["operator_amendments"] = amendments_block
    if frozen_suite_commands is not None:
        charge_values["verification_commands"] = json.dumps(
            frozen_suite_commands,
            ensure_ascii=False,
            separators=(",", ":"),
        )
    if frozen_periodic_checkpoint is not None:
        charge_values["periodic_checkpoint"] = json.dumps(
            frozen_periodic_checkpoint, ensure_ascii=False, sort_keys=True, indent=2
        )
    if frozen_suite_repair is not None:
        charge_values["suite_repair"] = prompts.suite_repair_block(
            frozen_suite_repair["commands"],
            frozen_suite_repair["cadence"],
            periodic_checkpoint=frozen_suite_repair.get("periodic_checkpoint"),
        ).rstrip("\n")

    frozen_extensions = ()
    frozen_roots = ()
    authority_body = None
    if project_context is not None:
        if not isinstance(project_context, dict):
            raise prompt_router.PromptRouterError(
                "project_context must be an authority snapshot object"
            )
        authority = copy.deepcopy(project_context)
        _validate_project_authority(authority)
        frozen_extensions = tuple(
            verifiers.compile_extensions(authority["safeguards"])
        )
        primary = authority["primary"]
        additional = authority["additional"]
        roots = [primary.get("path")] + [
            root.get("path") if isinstance(root, dict) else None
            for root in additional
        ]
        if any(not isinstance(root, str) or not root for root in roots):
            raise prompt_router.PromptRouterError(
                "project_context has incomplete granted roots"
            )
        frozen_roots = tuple(roots)
        verifiers.preflight_operator_roots(
            frozen_extensions, frozen_roots
        )
        authority_body = prompts.project_context_body(authority)
        charge_values["ecosystem_map"] = authority_body

    def validate_judgment_prompt(prompt, defaulted_variables):
        required_payloads = _REQUIRED_JOB_PAYLOADS[job]
        mounted_variable_declarations = _mounted_variable_declarations(prompt)
        missing_payloads = sorted(
            required_payloads - set(mounted_variable_declarations)
        )
        if missing_payloads:
            raise prompt_sets.PromptSetError(
                "routed %s prompt omits required job payload %r"
                % (kind, missing_payloads[0])
            )
        defaulted_payloads = sorted(required_payloads & defaulted_variables)
        if defaulted_payloads:
            raise prompt_sets.PromptSetError(
                "routed %s prompt defaults required job payload %r"
                % (kind, defaulted_payloads[0])
            )
        dynamic_payloads = {
            "implementation_scope": implementation_scope is not None,
            "contract_correction": correction is not None,
            "fixer_recovery_state": fixer_recovery_state is not None,
            "verification_commands": frozen_suite_commands is not None,
            "periodic_checkpoint": frozen_periodic_checkpoint is not None,
            "suite_repair": frozen_suite_repair is not None,
        }
        for variable, supplied in dynamic_payloads.items():
            declarations = mounted_variable_declarations[variable]
            substitutions = _mounted_variable_substitutions(prompt, variable)
            if supplied and (declarations != 1 or substitutions != 1):
                raise prompt_sets.PromptSetError(
                    "routed %s prompt must bind exactly one adapter-owned "
                    "dynamic payload %r" % (kind, variable)
                )
            if (
                not supplied
                and variable in defaulted_variables
                and variable != "verification_commands"
            ):
                raise prompt_sets.PromptSetError(
                    "routed %s prompt invents adapter-owned dynamic payload %r"
                    % (kind, variable)
                )
        authority_variables = ["operator_amendments"]
        if authority_body is not None:
            authority_variables.append("ecosystem_map")
        for variable in authority_variables:
            declarations = mounted_variable_declarations[variable]
            substitutions = _mounted_variable_substitutions(prompt, variable)
            if declarations != 1 or substitutions != 1:
                raise prompt_sets.PromptSetError(
                    "routed %s prompt must mount exactly one declaration and "
                    "one substitution of adapter-owned authority variable %r"
                    % (kind, variable)
                )
        try:
            bound_prompt = prompt_contracts.bind(
                prompt,
                consumer_sections=consumer_sections,
                consumer_instructions=runtime_instructions,
            )
        except contracts.ContractError as exc:
            raise prompt_sets.PromptSetError(
                "routed judgment prompt cannot bind its served contract: %s"
                % exc
            ) from exc
        missing_sections = sorted(
            _REQUIRED_CONTRACT_SECTIONS[kind]
            - set(bound_prompt.registered_section_ids)
        )
        if missing_sections:
            raise prompt_sets.PromptSetError(
                "routed %s prompt omits required contract section %r"
                % (kind, missing_sections[0])
            )
        incompatible_sections = sorted(
            set(bound_prompt.registered_section_ids)
            - _REQUIRED_CONTRACT_SECTIONS[kind]
            - _SHARED_CONTRACT_SECTIONS
            - {section["id"] for section in consumer_sections}
        )
        if incompatible_sections:
            raise prompt_sets.PromptSetError(
                "routed %s prompt mounts incompatible contract section %r"
                % (kind, incompatible_sections[0])
            )

    resolution = prompt_router.resolve(
        home,
        job=job,
        executor="agent_call",
        material=material,
        values=charge_values,
        prompt_set=prompt_set,
        prompt_validator=validate_judgment_prompt,
    )
    runtime_instructions += prompts.test_placement_instructions(
        job, prompt_set, resolution.prompt_set_fallback
    )
    bound = prompt_contracts.bind(
        resolution.prompt,
        consumer_sections=consumer_sections,
        consumer_instructions=runtime_instructions,
    )
    reserved = prompt_contracts.reserved_output_fields(bound)
    for extension in frozen_extensions:
        if extension.field in reserved:
            raise verifiers.PolicyConfigError(
                "policy %r contract field %r collides with the routed %s "
                "reply protocol"
                % (extension.policy_id, extension.field, bound.prompt["kind"])
            )
    rendered = prompt_router.render(bound.prompt, charge_values)
    validation_workspace = workspace or charge_values.get("workspace")
    extension_fields = tuple(
        extension.field for extension in frozen_extensions
    )

    def validate(reply):
        return verifiers.validate_merged_output(
            reply,
            bound.prompt["kind"],
            frozen_extensions,
            frozen_roots,
            base_validator=lambda candidate: prompt_contracts.validate(
                bound,
                candidate,
                queued_findings=frozen_queued_findings,
                configured_suite_commands=frozen_suite_commands,
                periodic_checkpoint=frozen_periodic_checkpoint,
                suite_checkpoint_origin=suite_checkpoint_origin,
                adjudication_ids=frozen_adjudication_ids,
                contestable_ids=frozen_contestable_ids,
                workspace=validation_workspace,
                extension_fields=extension_fields,
            ),
        )

    return PreparedJudgmentCall(
        rendered,
        validate,
        resolution.prompt_set_fallback,
        bound,
        None,
    )
