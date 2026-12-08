"""Forecast FM driver: runs the step machine (states.next_step) with injected functions.

Pure: it never imports encore. encore.py builds Deps from its own tools and calls run(). The workers and the
supervisor come in through Workers; real_workers() binds the real modules (imported only when called).
Every handler runs inside one try/except, so a bad tool call stops the run with a structured stop instead
of crashing it (the midterm loop called fn(**args) unguarded).
"""
import json
from dataclasses import dataclass
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import checkpoints as ck
import messages as msg
import progress as pg
import request_parse as rp
import run_support as rs
import states as st

AGENT = "driver"
PATTERNS = frozenset({"reflexion", "supervisor", "step_machine"})
NOT_BUILT = frozenset({"step_machine"})        # the flat baseline comes with the weather domain (decided)
MAX_LOOPS = 80
CITY_CHARS = 60
RETRY_DELAY_S = 1.0
VERIFY_RETRY_DELAY_S = 5.0                     # MusicBrainz 503s often outlast 1 s (decisions.md, live runs)
STAMP = "%Y-%m-%dT%H:%M:%S"
CITY_QUESTION = "Which city should I use for the weather? "
RELAX_QUESTION = "No 10-track set fits 45 to 55 minutes. Widen the window to 40 to 60 minutes? [y/N] "
ARTIST_NOTE = "I could not use the artist name in your request, so I used the weather tags."


@dataclass
class Deps:
    ask: Callable            # ask(question) -> answer text
    approve: Callable        # approve(summary) -> bool
    now: Callable            # () -> aware datetime
    write_trace: Callable    # write_trace(event, **fields)
    chat: Callable           # chat(messages, tools) -> reply dict
    choose: Callable         # choose(request) -> reply text (supervisor)
    reflect: Callable        # reflect(request) -> reply text (Reflexion)
    radio: Callable          # radio(prompt=, mode=) -> ToolResult JSON
    listens: Callable        # listens(count=) -> ToolResult JSON
    verify: Callable         # verify(recording_mbids=[one MBID]) -> ToolResult JSON
    create: Callable         # create(title=, recording_mbids=) -> ToolResult JSON
    find: Callable           # find(title) -> list; RAISES when the lookup fails
    session_end: Callable    # session_end(messages)
    call_tool: Callable      # call_tool(name, args) -> structured content
    discover: Callable       # () -> list of tool dicts (name, description, inputSchema, annotations)
    prefs: Callable = lambda: ((), (), ())          # (session, episodic key_facts, long_term)
    remember: Callable = lambda key, value: None    # hot-state write
    sleep: Callable = lambda s: None
    store: Optional[object] = None
    secrets: tuple = ()
    limit: int = msg.DEFAULT_BUDGET
    disable: frozenset = frozenset()
    crash_after: Optional[int] = None
    suffix: str = "0000"


@dataclass
class Workers:
    weather: Callable
    curator: Callable
    reorder: Callable
    clean_prefs: Callable
    title: Callable
    approval: Callable
    write: Callable
    final: Callable
    memory: Callable
    options: Callable
    summary: Callable
    choice_request: Callable
    decide: Callable
    brief: Callable


def real_workers() -> Workers:
    import curator_worker as cw
    import preferences as pf
    import publisher_worker as pw
    import supervisor as sv
    import weather_worker as ww
    return Workers(weather=ww.run_weather, curator=cw.run_curator, reorder=cw.reorder_candidates,
                   clean_prefs=pf.clean_preferences, title=pw.propose_title, approval=pw.request_approval,
                   write=pw.write_playlist, final=pw.build_final, memory=pw.write_memory,
                   options=sv.options_for, summary=sv.safe_summary, choice_request=sv.build_choice_request,
                   decide=sv.decide, brief=sv.build_brief)


def clean_city(text) -> Optional[str]:
    """The user's answer to the one LOCATION question: printable, one line, at most CITY_CHARS."""
    if not isinstance(text, str):
        return None
    text = "".join(c if c.isprintable() else " " for c in text)
    return " ".join(text.split())[:CITY_CHARS].strip() or None


def crash_after(fn, n):
    """--inject mcp_crash_after: calls after the n-th raise, as if the server went away. Each call_tool opens its
    own connection, so this is simulated in the client, not a real disconnect (say so in the README)."""
    if n is None:
        return fn
    calls = {"n": 0}

    def wrapped(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] > n:
            raise ConnectionError(f"injected: MCP server disconnected after {n} calls")
        return fn(*args, **kwargs)

    return wrapped


def _parse(raw):
    try:
        data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


class _Run:
    def __init__(self, deps, cfg, workers, run_id, d, weather, meta):
        self.deps, self.cfg, self.w = deps, cfg, workers
        self.run_id, self.d, self.weather, self.meta = run_id, d, weather, meta
        self.budget = msg.RunBudget(deps.limit)
        self.guard = rs.BudgetGuard(self.budget)
        self.trace = rs.make_trace(deps.write_trace, run_id, deps.secrets, self.budget)
        self.call_tool = crash_after(deps.call_tool, deps.crash_after)
        self.reflexion = "reflexion" not in deps.disable
        self.supervised = "supervisor" not in deps.disable
        self.handlers = {"ask_city": self.ask_city, "dispatch_weather": self.dispatch_weather,
                         "fetch_listens": self.fetch_listens, "call_radio": self.curate,
                         "recall_same_tag": self.curate, "different_tag": self.curate, "select": self.select,
                         "verify": self.verify, "ask_user": self.ask_user,
                         "request_approval": self.request_approval, "write": self.write}

    # ---- plumbing -------------------------------------------------------------------------------------------
    def ctx(self, agent, stage):
        return {"run_id": self.run_id, "agent": agent, "stage": stage}

    def save(self, state, status="started"):
        if self.deps.store is None or state is None:
            return
        self.meta["n"] = int(self.meta.get("n", 0)) + 1
        out = pg.checkpoint(self.deps.store, self.run_id, state, self.d, self.weather, self.meta,
                            self.deps.now().strftime(STAMP), self.meta["n"], status)
        self.trace("checkpoint", stage=state, status=status, done=out["done"], saved=out["saved"],
                   refused=out["refused"])

    def attempts_left(self, state):
        left = max(st.MAX_ATTEMPTS - self.d.attempts.get(state, 0), 0)
        return min(left, 1) if not self.reflexion else left

    def require(self, state, tool):
        if rs.gate_for(self.d, state)(tool) != "allow":
            raise RuntimeError(f"the tool gate refused {tool} in {state}")

    def tool(self, stage, name, fn, args, kind="tool"):
        """One code-run tool call, one retry if transient. Returns (data, None) or (None, (category, message))."""
        for attempt in (1, 2):
            self.guard.charge(kind)
            try:
                parsed = _parse(fn(**args))
            except Exception as exc:
                parsed = {"success": False, "error_category": "fatal", "error": f"{type(exc).__name__}: {exc}"}
            if parsed is None:
                parsed = {"success": False, "error_category": "fatal", "error": "the reply could not be read"}
            ok = parsed.get("success") is True
            cat = None if ok else (parsed.get("error_category") or "fatal")
            err = None if ok else str(parsed.get("error"))[:300]
            self.trace("tool_call", stage=stage, tool=name, args=args, success=ok, error_category=cat,
                       attempt=attempt, error=err)
            if ok:
                return parsed.get("data"), None
            if cat != "transient" or attempt == 2:
                return None, (cat, err)
            self.deps.sleep(VERIFY_RETRY_DELAY_S if kind == "verify" else RETRY_DELAY_S)

    def remember(self, key, value):
        try:
            self.deps.remember(key, value)
        except Exception as exc:
            self.trace("memory_write", stage="DONE", verdict="failed", reason=type(exc).__name__, key=key)

    def choose(self, step):
        """(option, choice) for a worker step, or None when the supervisor chose stop."""
        opts = self.w.options(step, self.cfg)
        if not opts:
            raise RuntimeError(f"no options for {step.state}/{step.action}")
        if not self.supervised:
            opt, choice = opts[0], None
            self.trace("agent_msg", agent="supervisor", stage=step.state, direction="decide",
                       verdict="disabled", option=opt.id)
        else:
            request = self.w.choice_request(step, opts, self.w.summary(self.d))
            decision = self.w.decide(opts, request, self.deps.choose, ctx=self.ctx("supervisor", step.state),
                                     trace=self.trace, charge=self.guard.charge)
            opt, choice = decision.option, decision.choice
            if opt.id != "stop":
                brief = self.w.brief(self.run_id, step.state, decision)
                self.trace("agent_msg", agent=opt.worker, stage=step.state, direction="send", verdict="brief",
                           option=getattr(brief, "action", opt.id))
        if opt.id == "stop":
            rs.stop_run(self.d, step.state, "stuck", "the supervisor stopped the run")
            return None
        return opt, choice

    # ---- handlers -------------------------------------------------------------------------------------------
    def ask_city(self, step):
        st.record_ask_city(self.d)
        try:
            answer = self.deps.ask(CITY_QUESTION)
        except Exception:
            answer = None
        city = clean_city(answer)
        self.trace("validator", stage="LOCATION", verdict="accept" if city else "reject", reason="city_answer")
        if city:
            st.set_city(self.d, city)

    def dispatch_weather(self, step):
        if self.choose(step) is None:
            return
        n = self.attempts_left("WEATHER")
        if n < 1:
            st.escalate(self.d, "WEATHER", "fatal", "attempts exhausted")
            return
        try:
            discovered = self.deps.discover()
        except Exception as exc:
            self.trace("mcp_list", stage="WEATHER", success=False, error_category="fatal",
                       error=f"{type(exc).__name__}: {exc}"[:300])
            st.escalate(self.d, "WEATHER", "fatal", "the weather server's tools could not be listed")
            return
        result = self.w.weather(chat_fn=self.deps.chat, reflect_fn=self.deps.reflect, call_tool=self.call_tool,
                                discovered=discovered, table_tags=self.cfg.table_tags, city=self.d.city,
                                hours=list(self.meta["hours"]), day_offset=self.meta["day_offset"],
                                now_fn=self.deps.now, gate=rs.gate_for(self.d, "WEATHER"), charge=self.guard.charge,
                                ctx=self.ctx("weather", "WEATHER"), trace=self.trace, secrets=self.deps.secrets,
                                on_attempt=lambda: st.record_attempt(self.d, "WEATHER"), max_attempts=n)
        if rs.worker_outcome(self.d, "WEATHER", result, self.guard) != "ok":
            return
        v = result.get("value")
        if not (isinstance(v, dict) and isinstance(v.get("location"), dict)
                and isinstance(v.get("forecast"), list) and v["forecast"]):
            st.escalate(self.d, "WEATHER", "fatal", "the weather result could not be read")
            return
        self.d.location, self.d.forecast, self.weather = dict(v["location"]), list(v["forecast"]), dict(v)
        self.reorder(list(v.get("candidates") or []))

    def reorder(self, candidates):
        """Option A: the model may only reorder the code-built candidates from stored preferences."""
        try:
            session, episodic, long_term = self.deps.prefs()
        except Exception as exc:
            self.trace("memory_read", stage="CURATE", success=False, message=type(exc).__name__)
            session, episodic, long_term = (), (), ()
        prefs = self.w.clean_prefs(session, episodic, long_term, secrets=self.deps.secrets)
        self.trace("memory_read", stage="CURATE", success=True, message=f"{len(prefs)} stored preferences")
        extra = {} if self.reflexion else {"max_attempts": 1}
        r = self.w.reorder(chat_fn=self.deps.chat, reflect_fn=self.deps.reflect, candidates=candidates, prefs=prefs,
                           ctx=self.ctx("curator", "CURATE"), charge=self.guard.charge, trace=self.trace,
                           secrets=self.deps.secrets, **extra)
        if r.get("budget_exceeded"):
            rs.stop_run(self.d, "CURATE", "budget_exceeded", "the run budget is used up")
            return
        try:
            st.set_tag_order(self.d, self.cfg, r.get("order") or candidates)
        except ValueError as exc:
            self.trace("validator", stage="CURATE", verdict="reject", reason="tag_order", detail=str(exc)[:300])

    def fetch_listens(self, step):
        self.require("CONTEXT", "get_recent_listens")
        data, err = self.tool("CONTEXT", "get_recent_listens", self.deps.listens, {"count": st.LISTENS_REQUESTED})
        listens = data.get("listens") if isinstance(data, dict) else None
        if err or not isinstance(listens, list):
            cat, text = err or ("fatal", "the listens reply could not be read")
            st.escalate(self.d, "CONTEXT", cat, text)
            return
        st.apply_listens(self.d, st.excluded_window(listens, int(self.deps.now().timestamp())))
        if listens:
            self.remember("last_recording", listens[0])

    def curate(self, step):
        picked = self.choose(step)
        if picked is None:
            return
        opt, choice = picked
        tag = getattr(choice, "tag", None)
        allowed = [tag] if tag in opt.prompts else list(opt.prompts)
        n = self.attempts_left("CURATE")
        if n < 1:
            rs.stop_run(self.d, "CURATE", "stuck", "attempts exhausted")
            return
        result = self.w.curator(chat_fn=self.deps.chat, reflect_fn=self.deps.reflect, radio_fn=self.deps.radio,
                                d=self.d, cfg=self.cfg, allowed=allowed, ctx=self.ctx("curator", "CURATE"),
                                gate=rs.gate_for(self.d, "CURATE"), charge=self.guard.charge,
                                note=getattr(choice, "note", "") or "", trace=self.trace, secrets=self.deps.secrets,
                                on_attempt=lambda: st.record_attempt(self.d, "CURATE"), max_attempts=n)
        rs.worker_outcome(self.d, "CURATE", result, self.guard)

    def select(self, step):
        r = st.run_select(self.d)
        self.trace("validator", stage="CURATE", verdict="accept" if r.get("ok") else "reject",
                   reason=r.get("reason") or "selected", total_s=r.get("total_s"))

    def verify(self, step):
        """One verify_recordings call per MBID (decided). Results are recorded even when the loop stops early,
        so a resume verifies only the MBIDs that are left."""
        self.require("VERIFY", "verify_recordings")
        valid, invalid = [], []
        try:
            for m in step.detail.get("mbids", []):
                data, err = self.tool("VERIFY", "verify_recordings", self.deps.verify, {"recording_mbids": [m]},
                                      kind="verify")
                if err:
                    rs.stop_run(self.d, "VERIFY", err[0], err[1])
                    return
                ok = {x.get("recording_mbid") for x in (data or {}).get("valid", []) if isinstance(x, dict)}
                bad = {x.get("recording_mbid") for x in (data or {}).get("invalid", []) if isinstance(x, dict)}
                if m in ok:
                    valid.append(m)
                elif m in bad:
                    invalid.append(m)
                else:
                    rs.stop_run(self.d, "VERIFY", "fatal", "the verify reply did not mention the MBID")
                    return
        finally:
            st.record_verify(self.d, valid, invalid)

    def ask_user(self, step):
        if self.choose(step) is None:
            return
        try:
            answer = self.deps.ask(RELAX_QUESTION)
        except Exception:
            answer = ""
        if isinstance(answer, str) and answer.strip().lower() in ("y", "yes"):
            st.accept_relaxed_window(self.d)
        else:
            st.decline_relaxed_window(self.d)

    def request_approval(self, step):
        if self.choose(step) is None:
            return
        if not self.d.title:
            r = self.w.title(d=self.d, chat_fn=self.deps.chat, charge=self.guard.charge,
                             ctx=self.ctx("publisher", "APPROVE"), now_fn=self.deps.now,
                             zone=st.effective_zone(self.d, self.cfg), weather=self.weather, trace=self.trace,
                             secrets=self.deps.secrets)
            if r.get("budget_exceeded"):
                rs.stop_run(self.d, "APPROVE", "budget_exceeded", "the run budget is used up")
                return
            self.save("APPROVE")                       # the title is stored before the user is asked
        self.w.approval(self.d, self.cfg, self.deps.approve, ctx=self.ctx("publisher", "APPROVE"),
                        weather=self.weather, trace=self.trace, secrets=self.deps.secrets)

    def write(self, step):
        if self.choose(step) is None:
            return
        r = self.w.write(self.d, self.cfg, self.deps.create, self.deps.find, charge=self.guard.charge,
                         ctx=self.ctx("publisher", "WRITE"), trace=self.trace, secrets=self.deps.secrets)
        if r.get("status") in ("created", "existing") and self.d.playlist_mbid:
            self.remember("active_playlist", {"id": self.d.playlist_mbid, "title": f"[Encore] {self.d.title}",
                                              "track_mbids": list(self.d.selection or [])})

    # ---- loop ---------------------------------------------------------------------------------------------
    def loop(self):
        last, step = None, None
        for _ in range(MAX_LOOPS):
            step = st.next_step(self.d, self.cfg)
            stage = rs.stage_of(step)
            if stage != last:
                if last:
                    self.trace("step_exit", stage=last)
                if stage:
                    self.trace("step_enter", stage=stage, plan_step=step.action)
                last = stage or last
            if step.state in ("DONE", "STOP"):
                return step, last
            self.save(stage)
            try:
                self.handlers[step.action](step)
            except msg.BudgetExceeded:
                rs.stop_run(self.d, step.state, "budget_exceeded", "the run budget is used up")
            except Exception as exc:
                self.trace("validator", stage=step.state, verdict="error", reason=type(exc).__name__,
                           detail=str(exc)[:300])
                rs.stop_run(self.d, step.state, "fatal", f"{type(exc).__name__}: {exc}")
        rs.stop_run(self.d, last or "?", "stuck", "the step loop did not finish")
        return st.next_step(self.d, self.cfg), last

    def finish(self, step, last, already_finished):
        if step.state == "STOP":
            rs.apply_stop_step(self.d, step)
        if not already_finished:
            self.meta["finished"] = True
            if step.state == "STOP":
                self.save(pg.stop_stage(self.d, last), "failed")
            else:
                self.save("DONE")
        final = self.w.final(self.d, self.cfg, weather=self.weather, notes=list(self.meta.get("notes", [])),
                             secrets=self.deps.secrets)
        if already_finished or final["status"] == "stuck":        # stuck: --resume can continue it
            reason = "already_finished" if already_finished else "resumable_stop"
            memory = {"requested": False, "reason": reason}
            self.trace("memory_write", stage="DONE", verdict="skipped", reason=reason)
        else:
            memory = self.w.memory(self.d, final, self.deps.session_end, request_text=self.meta.get("request", ""),
                                   charge=self.guard.charge, ctx=self.ctx("publisher", "DONE"), trace=self.trace,
                                   secrets=self.deps.secrets)
        self.trace("final", stage="DONE", verdict=final["status"],
                   message=f"status={final['status']} confidence={final.get('confidence')}")
        return {**final, "run_id": self.run_id, "used": self.budget.used, "memory": memory}


def run(deps: Deps, cfg, request: str = "", *, workers: Optional[Workers] = None,
        resume_id: Optional[str] = None) -> dict:
    """One Forecast FM run, or the rest of one with resume_id. Returns the build_final dict plus run_id, used
    (budget units) and the memory result."""
    disabled = frozenset(deps.disable)
    if disabled - PATTERNS:
        raise ValueError(f"unknown pattern(s) for --disable: {sorted(disabled - PATTERNS)}")
    if disabled & NOT_BUILT:
        raise ValueError("--disable step_machine is not built yet (it comes with the weather domain)")
    w = workers or real_workers()
    if resume_id:
        if deps.store is None:
            raise ValueError("--resume needs the checkpoint store")
        d, weather, meta = pg.latest(deps.store, resume_id)
        finished = bool(meta.get("finished"))
        if d.stop and not d.halted:                    # restart from the failed stage with a fresh budget
            d.stop, finished, meta["finished"] = None, False, False
        r = _Run(deps, cfg, w, resume_id, d, weather, meta)
        r.trace("resume", stage=rs.stage_of(st.next_step(d, cfg)) or "DONE", finished=finished)
    else:
        now = deps.now()
        run_id = ck.new_run_id(now.strftime(STAMP), deps.suffix)
        p = rp.parse_request(request, now.astimezone(ZoneInfo(cfg.fallback_zone)).hour)
        d = st.RunData(run_id=run_id)
        notes = list(p["notes"])
        if p["city"]:
            st.set_city(d, p["city"])
        if p["artist"]:
            try:
                st.add_artist(d, p["artist"], "user")
            except ValueError:
                notes.append(ARTIST_NOTE)
        meta = {"request": request if isinstance(request, str) else "", "hours": p["hours"],
                "day_offset": p["day_offset"], "notes": notes, "finished": False, "n": 0}
        finished = False
        r = _Run(deps, cfg, w, run_id, d, None, meta)
    step, last = r.loop()
    return r.finish(step, last, finished)
