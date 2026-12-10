"""Offline contract tests. No model, sandbox, or production evidence is implied."""
from __future__ import annotations

import importlib
import json
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace

import pytest

from grokcell.execution import (ActionOffer, CheckContract, CheckResult, Evidence,
                               ExecutionBlocked, JsonSnapshot, Limits, OutcomeUnknown,
                               Permission, PreviewRuntime, Reply)
from grokcell.execution.examples import (REPAIR, FixtureChooser, FixtureWorker,
                                        RepairFixtureVerifier, demo_runtime,
                                        dependency_workflow, repair_workflow)


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


def make_runtime(*, chooser=None, worker=None, verifier=None, limits=Limits(), effects=None):
    clock = Clock()
    permission = Permission("grant", "operator", effects or (
        "read", "decide", "generate", "check", "admit", "yield"), 150.0)
    runtime = PreviewRuntime(permission=permission, dependencies=JsonSnapshot.capture({"fixture": 1}),
                             chooser=chooser or FixtureChooser("repair"),
                             workers={"generate": worker or FixtureWorker(REPAIR)},
                             verifier=verifier or RepairFixtureVerifier(), limits=limits, clock=clock)
    return runtime, clock


def prepared(runtime):
    observation = runtime.read("input", JsonSnapshot.capture({"failure": "wrong sum"}))
    decision = runtime.decide("route", observation, (ActionOffer("repair", "generate", "add"),))
    return observation, decision


def candidate_for(runtime):
    observation, decision = prepared(runtime)
    return runtime.call("proposal", observation, decision, JsonSnapshot.capture({"task": "repair"}),
                        artifact_type="python_component")


def test_snapshot_owns_nested_values_and_canonical_bytes():
    source = {"a": [{"b": 1}]}
    value = JsonSnapshot.capture(source)
    source["a"][0]["b"] = 2
    value.value()["a"].append(3)
    assert value.value() == {"a": [{"b": 1}]}
    assert value == JsonSnapshot.capture({"a": [{"b": 1}]})
    with pytest.raises(FrozenInstanceError):
        value.raw = b"null"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), {1: "x"}, {"x": object()}, (1, 2)])
def test_unsupported_json_refused(value):
    with pytest.raises((ValueError, TypeError)):
        JsonSnapshot.capture(value)


@pytest.mark.parametrize("raw", [b'{"b":2, "a":1}', b'{"a":1,"a":2}', b'NaN', b'bad'])
def test_noncanonical_snapshots_refused(raw):
    with pytest.raises(ValueError):
        JsonSnapshot(raw)


@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_resource_limits_are_positive_integers(value):
    with pytest.raises(ValueError):
        Limits(max_calls=value)


def test_free_reply_allowed_but_invalid_cost_refused():
    assert Reply("repair", 0).actual_microusd == 0
    for cost in (-1, True, 0.5, float("nan")):
        with pytest.raises(ValueError):
            Reply("repair", cost)


def test_permission_copies_effects_and_rejects_bad_expiry():
    effects = ["read"]
    permission = Permission("p", "owner", effects, 150)
    effects.append("admit")
    assert permission.effects == ("read",)
    with pytest.raises(ValueError):
        replace(permission, expires_at=float("nan"))


@pytest.mark.parametrize("name,workflow", [("repair", repair_workflow), ("dependency", dependency_workflow)])
def test_two_workflows_replay_without_new_calls_or_admissions(name, workflow, monkeypatch):
    import socket
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("network forbidden"))
    runtime = demo_runtime(name)
    first = workflow(runtime)
    second = workflow(runtime)
    assert first == second
    audit = runtime.audit()
    assert audit["revision"] == 1 and audit["calls"] == 2
    assert audit["durable"] is False and audit["live_execution_enabled"] is False
    assert first.assurance == "offline_preview"


def test_replay_rejects_changed_inputs():
    runtime, _ = make_runtime()
    runtime.read("read", JsonSnapshot.capture({"n": 1}))
    with pytest.raises(ExecutionBlocked, match="replay input"):
        runtime.read("read", JsonSnapshot.capture({"n": 2}))


def test_arbitrary_decision_cannot_expand_authority():
    runtime, _ = make_runtime(chooser=FixtureChooser("deploy"))
    with pytest.raises(ExecutionBlocked, match="outside permitted"):
        prepared(runtime)
    assert runtime.audit()["revision"] == 0


def test_offer_must_fit_permission():
    runtime, _ = make_runtime()
    observation = runtime.read("input", JsonSnapshot.capture({}))
    with pytest.raises(ExecutionBlocked, match="exceeds permission"):
        runtime.decide("route", observation, (ActionOffer("deploy", "deploy", "production"),))


def test_live_adapters_are_not_enabled_by_environment(monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "not-a-real-key")
    class Live(FixtureChooser):
        mode = "live"
    with pytest.raises(ExecutionBlocked, match="live adapters"):
        make_runtime(chooser=Live("repair"))


def test_forged_evidence_cannot_admit():
    runtime, _ = make_runtime()
    candidate = candidate_for(runtime)
    forged = Evidence(candidate.identity, "forged", "verifier", "env", (CheckResult("x", "pass"),))
    with pytest.raises(ExecutionBlocked, match="not issued"):
        runtime.admit("admit", candidate, forged)
    evidence = runtime.check("check", candidate)
    with pytest.raises(ExecutionBlocked, match="not issued"):
        runtime.admit("admit", candidate, replace(evidence, environment_hash="different"))
    assert runtime.audit()["revision"] == 0


@pytest.mark.parametrize("results", [(), (CheckResult("other", "pass"),),
                                    (CheckResult("expected_bytes", "pass"),) * 2])
def test_missing_extra_duplicate_checks_do_not_issue_evidence(results):
    class BadVerifier(RepairFixtureVerifier):
        def verify(self, candidate):
            return results
    runtime, _ = make_runtime(verifier=BadVerifier())
    with pytest.raises(ExecutionBlocked, match="mandatory checks"):
        runtime.check("check", candidate_for(runtime))


@pytest.mark.parametrize("status", ["fail", "unknown"])
def test_nonpassing_mandatory_checks_refuse_admission(status):
    class Nonpassing(RepairFixtureVerifier):
        def verify(self, candidate):
            return (CheckResult("expected_bytes", status),)
    runtime, _ = make_runtime(verifier=Nonpassing())
    candidate = candidate_for(runtime)
    evidence = runtime.check("check", candidate)
    with pytest.raises(ExecutionBlocked, match="did not pass"):
        runtime.admit("admit", candidate, evidence)


def test_empty_contract_rejected():
    with pytest.raises(ValueError):
        CheckContract("c", "v", "e", ())


def test_dependency_fixture_change_invalidates_existing_evidence():
    runtime, _ = make_runtime()
    candidate = candidate_for(runtime)
    evidence = runtime.check("check", candidate)
    runtime.replace_dependencies(JsonSnapshot.capture({"fixture": 2, "data.csv": "changed"}))
    with pytest.raises(ExecutionBlocked, match="dependency snapshot"):
        runtime.admit("admit", candidate, evidence)


@pytest.mark.parametrize("action", ["cancel", "revoke", "expire"])
def test_current_authority_checked_at_admission(action):
    runtime, clock = make_runtime()
    candidate = candidate_for(runtime)
    evidence = runtime.check("check", candidate)
    if action == "expire":
        clock.now = 200
    else:
        getattr(runtime, action)()
    with pytest.raises(ExecutionBlocked):
        runtime.admit("admit", candidate, evidence)
    assert runtime.audit()["revision"] == 0


def test_second_admission_with_old_revision_refused():
    runtime, _ = make_runtime()
    candidate = candidate_for(runtime)
    evidence = runtime.check("check", candidate)
    first = runtime.admit("admit", candidate, evidence)
    assert runtime.admit("admit", candidate, evidence) == first
    with pytest.raises(ExecutionBlocked, match="stale"):
        runtime.admit("another-admit", candidate, evidence)


def test_interrupted_request_retains_reservation_and_never_resends():
    class Crash(BaseException):
        pass
    class Interrupted(FixtureWorker):
        def propose(self, request):
            raise Crash()
    runtime, _ = make_runtime(worker=Interrupted(REPAIR))
    observation, decision = prepared(runtime)
    kwargs = dict(artifact_type="python_component", reserve_microusd=100)
    with pytest.raises(Crash):
        runtime.call("proposal", observation, decision, JsonSnapshot.capture({}), **kwargs)
    with pytest.raises(OutcomeUnknown):
        runtime.call("proposal", observation, decision, JsonSnapshot.capture({}), **kwargs)
    assert runtime.audit()["calls"] == 2
    assert runtime.audit()["liability_microusd"] == 100


def test_unknown_but_bounded_cost_does_not_reset_budget():
    class MissingUsage(FixtureWorker):
        def propose(self, request):
            return Reply(REPAIR, None)
    runtime, _ = make_runtime(worker=MissingUsage(REPAIR), limits=Limits(max_microusd=100))
    observation, decision = prepared(runtime)
    runtime.call("one", observation, decision, JsonSnapshot.capture({}),
                 artifact_type="python_component", reserve_microusd=70)
    with pytest.raises(ExecutionBlocked, match="budget"):
        runtime.call("two", observation, decision, JsonSnapshot.capture({}),
                     artifact_type="python_component", reserve_microusd=31)
    runtime.call("two", observation, decision, JsonSnapshot.capture({}),
                 artifact_type="python_component", reserve_microusd=30)
    assert runtime.audit()["liability_microusd"] == 100


def test_over_reservation_charge_blocks_further_effects():
    class Overcharged(FixtureWorker):
        def propose(self, request):
            return Reply(REPAIR, 101)
    runtime, _ = make_runtime(worker=Overcharged(REPAIR))
    observation, decision = prepared(runtime)
    with pytest.raises(ExecutionBlocked, match="bound breached"):
        runtime.call("proposal", observation, decision, JsonSnapshot.capture({}),
                     artifact_type="python_component", reserve_microusd=100)
    assert runtime.audit()["liability_microusd"] == 101
    with pytest.raises(ExecutionBlocked):
        runtime.read("more", JsonSnapshot.capture({}))


def test_late_result_kept_for_audit_but_cannot_admit():
    runtime, _ = make_runtime()
    class Canceling(FixtureWorker):
        def propose(self, request):
            runtime.cancel()
            return Reply(REPAIR)
    runtime._workers["generate"] = Canceling(REPAIR)
    observation, decision = prepared(runtime)
    with pytest.raises(ExecutionBlocked, match="canceled"):
        runtime.call("proposal", observation, decision, JsonSnapshot.capture({}),
                     artifact_type="python_component")
    assert runtime.audit()["journal"][-1]["status"] == "complete"
    assert runtime.audit()["revision"] == 0


def test_steps_and_calls_and_bytes_have_separate_limits():
    runtime, _ = make_runtime(limits=Limits(max_steps=1))
    runtime.read("one", JsonSnapshot.capture({}))
    with pytest.raises(ExecutionBlocked, match="step limit"):
        runtime.read("two", JsonSnapshot.capture({}))
    runtime, _ = make_runtime(limits=Limits(max_calls=1))
    observation, decision = prepared(runtime)
    with pytest.raises(ExecutionBlocked, match="call limit"):
        runtime.call("proposal", observation, decision, JsonSnapshot.capture({}), artifact_type="python")
    runtime, _ = make_runtime(limits=Limits(max_bytes=2))
    with pytest.raises(ExecutionBlocked, match="byte limit"):
        runtime.read("one", JsonSnapshot.capture({"long": "value"}))


def test_yield_requires_explicit_same_process_resume():
    runtime, _ = make_runtime()
    runtime.yield_("pause", "operator review")
    with pytest.raises(ExecutionBlocked, match="yielded"):
        runtime.read("read", JsonSnapshot.capture({}))
    runtime.resume()
    runtime.read("read", JsonSnapshot.capture({}))
    runtime.cancel()
    runtime.resume()
    with pytest.raises(ExecutionBlocked, match="canceled"):
        runtime.read("new", JsonSnapshot.capture({}))


def test_contract_change_refuses_admission():
    verifier = RepairFixtureVerifier()
    runtime, _ = make_runtime(verifier=verifier)
    candidate = candidate_for(runtime)
    evidence = runtime.check("check", candidate)
    verifier.contract = replace(verifier.contract, id="weakened-contract")
    with pytest.raises(ExecutionBlocked, match="contract changed"):
        runtime.admit("admit", candidate, evidence)


def test_offline_cli_and_lazy_parent_import():
    result = subprocess.run([sys.executable, "-m", "grokcell.execution", "dependency", "--replay"],
                            capture_output=True, text=True, check=True)
    assert json.loads(result.stdout)["calls"] == 2
    import grokcell
    assert "GrokCellSurface" in dir(grokcell)
    with pytest.raises(AttributeError):
        getattr(grokcell, "not_an_export")


def test_legacy_exports_when_full_repository_is_present():
    pytest.importorskip("osahr", reason="local sparse checkout lacks kernel; CI uses full repository")
    import grokcell
    for name in grokcell.__all__:
        assert getattr(grokcell, name) is not None
    assert grokcell.GrokCellSurface is importlib.import_module("grokcell.surface").GrokCellSurface


def test_changed_reservation_is_a_replay_mismatch():
    runtime, _ = make_runtime()
    observation = runtime.read("input", JsonSnapshot.capture({}))
    offers = (ActionOffer("repair", "generate", "add"),)
    runtime.decide("route", observation, offers, reserve_microusd=10)
    with pytest.raises(ExecutionBlocked, match="replay input"):
        runtime.decide("route", observation, offers, reserve_microusd=20)


@pytest.mark.parametrize("now", [99.0, float("nan"), float("inf")])
def test_clock_regression_or_nonfinite_time_fails_closed(now):
    runtime, clock = make_runtime()
    clock.now = now
    with pytest.raises(ExecutionBlocked):
        runtime.read("read", JsonSnapshot.capture({}))


def test_wrong_candidate_cannot_use_edited_passing_evidence():
    runtime, _ = make_runtime(worker=FixtureWorker(b"def add(a, b): return 0"))
    candidate = candidate_for(runtime)
    evidence = runtime.check("check", candidate)
    with pytest.raises(ExecutionBlocked, match="did not pass"):
        runtime.admit("admit", candidate, evidence)
    forged = replace(evidence, checks=(CheckResult("expected_bytes", "pass"),))
    with pytest.raises(ExecutionBlocked, match="not issued"):
        runtime.admit("admit", candidate, forged)


# OSAHR_Cell#29 outside review (2026-12-09), findings 1 to 3, same-object preview runtime.

class _ChargedWorker:
    """Offline worker whose billable reply is refused by runtime validation."""
    id = "charged-worker-v1"
    mode = "offline"
    reservation_microusd = 50

    def __init__(self, content, actual):
        self.content, self.actual = content, actual

    def propose(self, request):
        return Reply(self.content, self.actual)


def test_refused_oversized_candidate_keeps_its_observed_charge_and_breach():
    runtime, _ = make_runtime(worker=_ChargedWorker(b"x" * 65, 80), limits=Limits(max_bytes=64))
    observation, decision = prepared(runtime)
    with pytest.raises(ExecutionBlocked, match="candidate byte limit"):
        runtime.call("proposal", observation, decision, JsonSnapshot.capture({}),
                     artifact_type="python_component")
    audit = runtime.audit()
    row = next(item for item in audit["journal"] if item["step"] == "proposal")
    assert row["status"] == "outcome_unknown"
    assert row["actual"] == 80
    assert audit["liability_microusd"] == 80
    assert audit["bound_breached"] is True


def test_refused_decision_keeps_its_observed_charge_and_breach():
    class ChargedChooser:
        id = "charged-chooser-v1"
        mode = "offline"
        reservation_microusd = 10

        def choose(self, observation, offers):
            return Reply("not-an-offer", 30)

    runtime, _ = make_runtime(chooser=ChargedChooser())
    observation = runtime.read("input", JsonSnapshot.capture({"failure": "wrong sum"}))
    with pytest.raises(ExecutionBlocked, match="outside permitted offers"):
        runtime.decide("route", observation, (ActionOffer("repair", "generate", "add"),))
    audit = runtime.audit()
    row = next(item for item in audit["journal"] if item["step"] == "route")
    assert row["actual"] == 30
    assert audit["liability_microusd"] == 30
    assert audit["bound_breached"] is True


def test_editing_a_returned_audit_does_not_change_the_live_journal():
    class MetadataChooser:
        id = "metadata-chooser-v1"
        mode = "offline"

        def choose(self, observation, offers):
            return Reply("repair", 0, JsonSnapshot.capture(
                {"model_mismatch": False, "request_id": "visible"}))

    runtime, _ = make_runtime(chooser=MetadataChooser())
    prepared(runtime)
    first = runtime.audit()
    route = next(item for item in first["journal"] if item["step"] == "route")
    route["provider"]["model_mismatch"] = True
    route["provider"]["request_id"] = "redacted"
    second = runtime.audit()
    assert second["model_mismatch_steps"] == []
    route = next(item for item in second["journal"] if item["step"] == "route")
    assert route["provider"] == {"model_mismatch": False, "request_id": "visible"}


def test_replay_at_the_exact_step_limit_does_not_use_steps():
    runtime, _ = make_runtime(limits=Limits(max_steps=5))
    first = repair_workflow(runtime)
    assert runtime.audit()["steps"] == 5
    assert repair_workflow(runtime) == first
    assert runtime.audit()["steps"] == 5
    assert runtime.audit()["revision"] == 1


def test_replay_leaves_exactly_enough_steps_to_check_and_admit():
    runtime, _ = make_runtime(limits=Limits(max_steps=5))
    observation = runtime.read("input", JsonSnapshot.capture({
        "component": "add", "public_failure": "add(2, 3) returned -1"}))
    decision = runtime.decide("route", observation, (
        ActionOffer("repair", "generate", "add"), ActionOffer("stop", "yield", "review")))
    runtime.call("proposal", observation, decision, JsonSnapshot.capture({"task": "repair add"}),
                 artifact_type="python_component")
    accepted = repair_workflow(runtime)
    assert accepted.revision == 1
    audit = runtime.audit()
    assert audit["steps"] == 5 and audit["calls"] == 2


# OSAHR_Cell#29 round 4: decisions and evidence are recorded under the runtime
# lock, so a concurrent operator checkpoint never iterates them mid-change.

def _lock_held_by_writer(lock):
    """True if another thread cannot take the lock now, i.e. the writer holds it."""
    import threading
    acquired = []

    def probe():
        got = lock.acquire(blocking=False)
        if got:
            lock.release()
        acquired.append(got)

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join(timeout=5)
    assert acquired, "lock probe did not finish"
    return not acquired[0]


def test_decisions_and_evidence_are_recorded_under_the_runtime_lock():
    runtime, _ = make_runtime()
    held = {}

    class LockCheckingSet(set):
        def add(self, item):
            held["decision"] = _lock_held_by_writer(runtime._lock)
            super().add(item)

    class LockCheckingDict(dict):
        def __setitem__(self, key, value):
            held["evidence"] = _lock_held_by_writer(runtime._lock)
            super().__setitem__(key, value)

    runtime._decisions = LockCheckingSet()
    runtime._evidence = LockCheckingDict()
    candidate = candidate_for(runtime)
    evidence = runtime.check("check", candidate)
    assert held == {"decision": True, "evidence": True}
    assert evidence in runtime._evidence.values()
    assert len(runtime._decisions) == 1


# OSAHR_Cell#29 outside review of aa07434 (2026-12-10), finding 3: a same-process
# cancel() or revoke() that commits after the intent stops the dispatch.

@pytest.mark.parametrize("action", ["cancel", "revoke"])
def test_control_committed_after_the_intent_prevents_the_dispatch(action):
    sent = []

    class CountingWorker(FixtureWorker):
        def propose(self, request):
            sent.append(request)
            return super().propose(request)

    runtime, _ = make_runtime(worker=CountingWorker(REPAIR))
    observation, decision = prepared(runtime)

    def control_after_intent(stage):
        # Runs right after the intent commit, as an operator cancel() or
        # revoke() that takes the lock in the gap before the dispatch would.
        if stage == "intent" and runtime._pending_step == "proposal":
            getattr(runtime, action)()

    runtime._checkpoint = control_after_intent
    with pytest.raises(ExecutionBlocked, match="canceled or revoked"):
        runtime.call("proposal", observation, decision, JsonSnapshot.capture({"task": "repair"}),
                     artifact_type="python_component", reserve_microusd=30)
    assert sent == []
    audit = runtime.audit()
    row = next(item for item in audit["journal"] if item["step"] == "proposal")
    assert row["status"] == "outcome_unknown"
    assert audit["liability_microusd"] == 30


def test_control_committed_after_a_local_intent_prevents_the_transition():
    runtime, _ = make_runtime()
    value = JsonSnapshot.capture({"late": True})

    def cancel_after_intent(stage):
        if stage == "intent" and runtime._pending_step == "late":
            runtime.cancel()

    runtime._checkpoint = cancel_after_intent
    with pytest.raises(ExecutionBlocked, match="canceled or revoked"):
        runtime.read("late", value)
    assert not any(item.value == value for item in runtime._observations.values())


def test_check_runs_inside_the_run_time_left():
    from grokcell.execution.ports import dispatch_seconds_left
    seen = []

    class RecordingVerifier(RepairFixtureVerifier):
        def verify(self, candidate):
            seen.append(dispatch_seconds_left())
            return super().verify(candidate)

    runtime, clock = make_runtime(verifier=RecordingVerifier())
    candidate = candidate_for(runtime)
    clock.now = 125.0  # 25 of the run's 30 seconds used: 5 left
    runtime.check("verification", candidate)
    assert len(seen) == 1 and seen[0] is not None and 0 < seen[0] <= 5
