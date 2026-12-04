"""Plumbing for driver.py: budget guard, trace binder, tool gate, stop rules, checkpoint payload.

Pure: it imports only states and messages, never encore. Everything else is passed in.
"""
import messages as msg
import states as st

AGENT = "driver"
PAYLOAD_VERSION = 1
MIN_SECRET_CHARS = 3


class BudgetGuard:
    """Wraps RunBudget.charge and remembers the first BudgetExceeded, so the loop can stop the run
    without depending on how a worker words its stop reason."""

    def __init__(self, budget):
        self.budget = budget
        self.exceeded = None

    def charge(self, kind, n=1):
        try:
            return self.budget.charge(kind, n)
        except msg.BudgetExceeded as exc:
            if self.exceeded is None:
                self.exceeded = exc
            raise


def _redact(value, secrets):
    if isinstance(value, str):
        for s in secrets:
            if isinstance(s, str) and len(s) >= MIN_SECRET_CHARS:
                value = value.replace(s, "[redacted]")
        return value
    if isinstance(value, dict):
        return {k: _redact(v, secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v, secrets) for v in value]
    return value


def make_trace(write, run_id, secrets=(), budget=None):
    """trace(event, **fields) for the workers. Adds run_id and agent when missing, redacts secrets, and
    adds the budget used so far. `write(event, **fields)` is the real trace writer, bound by the caller."""
    secrets = tuple(secrets)

    def trace(event, **fields):
        fields = _redact(fields, secrets)
        if not fields.get("run_id"):
            fields["run_id"] = run_id
        if not fields.get("agent"):
            fields["agent"] = AGENT
        if budget is not None:
            fields.setdefault("budget_used", budget.used)
        write(event, **fields)

    return trace


def gate_for(d, state):
    """gate(name) -> 'allow' | 'reject' | 'halt' for one state. The second violation sets d.halted."""
    return lambda name: st.gate_check(d, state, name)


def stage_of(step):
    """The checkpoint stage for a step, or None for DONE and STOP."""
    return step.state if step.state in st.STATES else None


def stop_run(d, state, kind, message=""):
    """End the run. The first stop wins, and a halted run keeps policy_halt."""
    if d.stop is None and not d.halted:
        d.stop = {"state": state, "kind": kind, "message": str(message)[:300]}
    return d.stop


def apply_stop_step(d, step):
    """next_step returns STOP for a stuck ladder without setting d.stop; set it so final_status sees it."""
    if step.state != "STOP":
        raise ValueError("not a STOP step")
    if d.halted or d.stop:
        return
    detail = step.detail or {}
    stop_run(d, detail.get("state", "?"), step.action, detail.get("reason", ""))


def worker_outcome(d, state, result, guard=None):
    """What the loop does after one worker dispatch: 'ok', 'continue', 'degraded' or 'stopped'."""
    result = result if isinstance(result, dict) else {}
    failure = result.get("failure") if isinstance(result.get("failure"), dict) else {}
    if (guard is not None and guard.exceeded is not None) or "budget_exceeded" in (
            result.get("reason"), failure.get("trigger")):
        stop_run(d, state, "budget_exceeded", "the run budget is used up")
        return "stopped"
    if d.halted:
        return "stopped"
    if result.get("status") == "ok":
        return "ok"
    if "cap_reached" in (result.get("reason"), failure.get("trigger")):
        return "continue"          # the radio cap is reached; next_step now offers the ladder's last step
    st.escalate(d, state, failure.get("category") or "fatal", failure.get("message") or str(result.get("reason")))
    return "stopped" if d.stop else "degraded"


def dump_payload(d, *, weather, meta):
    """The checkpoint payload: RunData plus what RunData does not hold (weather facts, request, hours)."""
    return {"version": PAYLOAD_VERSION, "data": d.to_dict(), "weather": weather, "meta": meta}


def load_payload(payload):
    """(RunData, weather, meta) from a stored payload. Raises ValueError on anything unexpected."""
    if not isinstance(payload, dict) or payload.get("version") != PAYLOAD_VERSION:
        raise ValueError("unknown checkpoint payload version")
    data, weather, meta = payload.get("data"), payload.get("weather"), payload.get("meta")
    if not isinstance(data, dict) or not isinstance(meta, dict) or not (weather is None or isinstance(weather, dict)):
        raise ValueError("checkpoint payload is malformed")
    d = st.RunData.from_dict(data)
    return d, (dict(weather) if weather is not None else None), dict(meta)
