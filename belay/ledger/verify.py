"""Chain and coherence verification (spec §9.2).

@spec("9.2")
"""

from __future__ import annotations

from belay.ledger.model import GENESIS_HASH, Event, VerifyReport
from belay.ledger.store import compute_hash

# Evidence required for every committed step (spec §9.2).
_REQUIRED_FOR_COMMITTED: tuple[str, ...] = (
    "step_journaled",
    "result_recorded",
    "compensation_registered",
)


def verify_chain(events: list[Event]) -> VerifyReport:
    """Recompute the hash chain (spec §9.2).

    Chains are partitioned by `session_id`. Reports the index (within
    `events`, as given) of the first event whose `prev_hash` or `hash`
    doesn't check out.
    """
    last_hash_by_session: dict[str, str] = {}
    for i, ev in enumerate(events):
        expected_prev = last_hash_by_session.get(ev.session_id, GENESIS_HASH)
        if ev.prev_hash != expected_prev:
            return VerifyReport(
                ok=False,
                errors=[f"event {i} ({ev.event_id}): prev_hash does not chain from prior event"],
                failed_index=i,
                failed_event_id=ev.event_id,
            )
        recomputed = compute_hash(ev)
        if recomputed != ev.hash:
            return VerifyReport(
                ok=False,
                errors=[f"event {i} ({ev.event_id}): hash does not match its recomputed value"],
                failed_index=i,
                failed_event_id=ev.event_id,
            )
        last_hash_by_session[ev.session_id] = ev.hash
    return VerifyReport(ok=True)


def verify_coherence(events: list[Event]) -> VerifyReport:
    """Check per-step evidence coherence (spec §9.2).

    Every `step_committed` step must also have a `step_journaled`,
    `result_recorded`, and `compensation_registered` event for the same
    step. If the journal declares a capture requirement, the step must
    also have a `state_captured` event. Older journals carry no capture
    requirement metadata, so only the unconditional checks apply to them.
    Every `compensation_executed` event must reference a committed step.
    """
    by_session: dict[str, dict[int, set[str]]] = {}
    capture_required: set[tuple[str, int]] = set()
    for ev in events:
        if ev.step_seq is None:
            continue
        types = by_session.setdefault(ev.session_id, {}).setdefault(ev.step_seq, set())
        types.add(ev.type)
        if ev.type == "step_journaled" and ev.payload.get("capture_required") is True:
            capture_required.add((ev.session_id, ev.step_seq))

    errors: list[str] = []
    for session_id, steps in by_session.items():
        for step_seq, types in steps.items():
            if "step_committed" in types:
                required_events = _REQUIRED_FOR_COMMITTED
                if (session_id, step_seq) in capture_required:
                    required_events += ("state_captured",)
                for required in required_events:
                    if required not in types:
                        errors.append(
                            f"session {session_id} step {step_seq}: committed without {required}"
                        )
            if "compensation_executed" in types and "step_committed" not in types:
                errors.append(
                    f"session {session_id} step {step_seq}: "
                    "compensation_executed references a step that was never committed"
                )
    return VerifyReport(ok=not errors, errors=errors)
