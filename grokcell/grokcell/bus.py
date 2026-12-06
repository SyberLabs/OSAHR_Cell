"""Priority bus with vault constraints. Legality outranks priority."""
from __future__ import annotations

import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from .acceptance import evaluate_acceptance, load_acceptance
from .artifact import Artifact, resolve_artifact, stage_artifact
from .fidelity import FidelityStore
from .messages import DrainItem, Message
from .mutant import kill_mutant
from .protocol import SUITE_BY_COMPONENT
from .runner import RunOutcome, pytest_suite, run_path, suite_hash
from .vault import ConstraintVault


Status = Literal["admit", "reject", "outcome_unknown", "hold_unresolved"]
Verdict = tuple[Status, str, Artifact | None]

# Runner outcomes that say nothing about the artifact itself.
_UNCERTAIN_RUNS = {
    RunOutcome.SANDBOX_REQUIRED: "runner_sandbox_required",
    RunOutcome.TIMEOUT: "runner_timeout",
    RunOutcome.INFRA_ERROR: "runner_infrastructure",
    RunOutcome.OUTPUT_LIMIT: "runner_output_limit",
    RunOutcome.CLEANUP_FAILED: "runner_cleanup_failed",
}
_UNCERTAIN_ACCEPTANCE = {
    "acceptance_timeout",
    "acceptance_infrastructure",
    "acceptance_output_limit",
    "acceptance_cleanup_failed",
    "runner_sandbox_required",
}


def classify(
    message: Message,
    *,
    components: list[str],
    owners: list[str],
    vault: ConstraintVault,
    fidelity: FidelityStore,
) -> Verdict:
    if str(message.source_owner or "").strip() not in owners:
        return "reject", "unknown_owner", None
    if message.kind == "oda.spawn":
        return _classify_spawn(str(message.payload.get("bot_name") or "").strip(), owners)
    if message.kind == "oda.attach_skill":
        return "reject", "use_oda_attach_skill_tool", None
    if message.kind != "forge.propose":
        return "outcome_unknown", "unsupported_kind", None
    return _classify_proposal(message.payload, components=components, vault=vault, fidelity=fidelity)


def _classify_spawn(name: str, owners: list[str]) -> Verdict:
    if not name:
        return "outcome_unknown", "missing_name", None
    if name in owners:
        return "reject", "duplicate_owner", None
    return "admit", "owner_registered", None


@dataclass(frozen=True, slots=True)
class Proposal:
    name: str
    artifact: Artifact
    requires_fidelity: bool


def _precheck(payload: dict[str, Any], components: list[str], vault: ConstraintVault) -> Verdict | Proposal:
    constraint = str(payload.get("constraint") or "")
    if constraint not in vault.concepts:
        return "outcome_unknown", "unknown_constraint", None
    requires_fidelity = vault.concepts[constraint].requires_fidelity
    name = str(payload.get("name") or "")
    if not name:
        return "outcome_unknown", "missing_name", None
    artifact = resolve_artifact(payload)
    if artifact is None:
        return "outcome_unknown", "missing_artifact", None
    if artifact.source == "payload" and name in SUITE_BY_COMPONENT:
        return "reject", "reserved_component_name", None
    if artifact.source == "suite" and not requires_fidelity:
        return "reject", "suite_requires_fidelity", None
    if name in components:
        return "reject", "duplicate_component", None
    if any(str(dep) not in components for dep in payload.get("depends_on") or []):
        return "hold_unresolved", "missing_dependency", None
    return Proposal(name, artifact, requires_fidelity)


def _classify_proposal(
    payload: dict[str, Any], *, components: list[str], vault: ConstraintVault, fidelity: FidelityStore
) -> Verdict:
    proposal = _precheck(payload, components, vault)
    if not isinstance(proposal, Proposal):
        return proposal
    name, artifact = proposal.name, proposal.artifact
    acceptance = None
    if artifact.source == "payload":
        try:
            acceptance = load_acceptance(name)
        except ValueError as exc:
            reason = str(exc)
            return ("outcome_unknown" if reason == "acceptance_suite_missing" else "reject"), reason, None
    with tempfile.TemporaryDirectory(prefix="grokcell-stage-") as raw:
        failure = _verify_staged(proposal, Path(raw), fidelity)
    if failure is not None:
        return failure
    if acceptance is None:
        return "admit", "vault_legal", artifact
    accepted, reason = evaluate_acceptance(artifact, acceptance)
    if not accepted:
        return ("outcome_unknown" if reason in _UNCERTAIN_ACCEPTANCE else "reject"), reason, None
    return "admit", "vault_legal", replace(artifact, acceptance_suite_hash=acceptance.digest)


def _verify_staged(proposal: Proposal, workdir: Path, fidelity: FidelityStore) -> Verdict | None:
    """Stage the artifact, run it, check fidelity and kill a mutant; None means it passed."""
    name, artifact = proposal.name, proposal.artifact
    expected_hash = artifact.digest()
    staged = stage_artifact(artifact, workdir)
    if suite_hash(staged) != expected_hash:
        return "reject", "artifact_stage_mismatch", None
    if artifact.source == "payload":
        outcome = RunOutcome(run_path(name, staged, store=fidelity, untrusted=True).outcome)
    else:
        outcome = pytest_suite(staged).outcome
    if outcome in _UNCERTAIN_RUNS:
        return "outcome_unknown", _UNCERTAIN_RUNS[outcome], None
    if outcome is not RunOutcome.PASS:
        return "reject", "runner_failed", None
    if suite_hash(staged) != expected_hash:
        return "reject", "runner_modified_artifact", None
    if proposal.requires_fidelity:
        ok, reason = fidelity.check(name, expected_hash=expected_hash)
        if not ok:
            return "reject", reason, None
    killed, mutant_reason = kill_mutant(staged, untrusted=artifact.source == "payload")
    if not killed:
        return ("outcome_unknown" if mutant_reason.startswith("runner_") else "reject"), mutant_reason, None
    return None


def drain_order(messages: list[Message]) -> list[Message]:
    return sorted(messages, key=lambda item: (-int(item.priority), int(item.seq)))


def as_item(message: Message, status: str, reason: str) -> DrainItem:
    return DrainItem(
        message_id=message.message_id,
        kind=message.kind,
        status=status,
        reason=reason,
        priority=message.priority,
    )
