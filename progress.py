"""Checkpoint policy for the driver: which stages are done, saving them, and reading the latest state back.

Store.save refuses any second save of a done stage, so a stage is marked done only when the run can never
return to it. CURATE and VERIFY are done together, once APPROVE is reached (a failed verification sends
the run back to CURATE). The stage the run is in is saved as "started" (it can be overwritten) and a
stop is saved as "failed". Each save carries a counter n; resume loads the payload with the highest n.
"""
import checkpoints as ck
import run_support as rs
import states as st

ORDER = tuple(st.STATES)
_HOLD_BACK = "CURATE"          # not done until APPROVE is reached


def statuses(store, run_id):
    """Store.statuses, with a run that has no rows as {} (the Store raises UnknownRun for it)."""
    try:
        return store.statuses(run_id)
    except ck.UnknownRun:
        return {}


def _n(p):
    n = p.get("n")
    return n if isinstance(n, int) and not isinstance(n, bool) else 0


def done_stages(state, d):
    """The stages that are finished for good when the run is in `state` ('DONE' for a finished run)."""
    if state == "DONE":
        return list(ORDER) if d.playlist_mbid else list(ORDER[:ORDER.index("WRITE")])
    if state not in ORDER:
        return []
    i = ORDER.index(state)
    out = list(ORDER[:i])
    if i < ORDER.index("APPROVE") and _HOLD_BACK in out:
        out.remove(_HOLD_BACK)
    return out


def stop_stage(d, last_state):
    """The stage to mark failed when the run stops: the stop's own state, else the last state the run was in."""
    s = (d.stop or {}).get("state")
    if s in ORDER:
        return s
    return last_state if last_state in ORDER else None


def checkpoint(store, run_id, state, d, weather, meta, now_iso, n, status="started"):
    """Save newly finished stages as done, then the current stage with `status`. Never raises for a
    refused payload (a deny string): it reports it and the run goes on without that checkpoint."""
    out = {"done": [], "saved": None, "refused": None}
    payload = rs.dump_payload(d, weather=weather, meta=meta)
    payload["n"] = n
    try:
        have = statuses(store, run_id)
        for stage in done_stages(state, d):
            if have.get(stage) != "done":
                store.save(run_id, stage, "done", payload, now_iso)
                out["done"].append(stage)
        if state in ORDER and have.get(state) != "done":
            store.save(run_id, state, status, payload, now_iso)
            out["saved"] = state
    except ck.Rejected as exc:
        out["refused"] = str(exc)
    except ck.AlreadyDone:
        pass
    return out


def latest(store, run_id):
    """(RunData, weather, meta) from the payload with the highest n. UnknownRun when nothing is saved;
    ValueError when the payload is not one this version wrote."""
    best = None
    for stage in ORDER:
        row = store.load(run_id, stage)
        p = row.get("payload") if isinstance(row, dict) else None
        if isinstance(p, dict) and (best is None or _n(p) > _n(best)):
            best = p
    if best is None:
        raise ck.UnknownRun(f"no checkpoint for {run_id}")
    return rs.load_payload(best)


def plan(store, run_id):
    """Store.resume_plan over the seven states."""
    return store.resume_plan(run_id, ORDER)


def needs_duplicate_check(p):
    """True only when the run died inside WRITE: look the playlist up by title before creating it."""
    return p.get("first") == "WRITE" and bool(p.get("check_duplicates"))
