"""Step-3 verification — the skills framework + the programmatic orchestrator.

Asserts the per-domain fan-out is well-formed (each skill gets its OWN enforced-JSON schema,
under Anthropic's 16 union / 24 optional caps), the hybrid router picks domains correctly, and
the skill-owned confirm/render policies drive the tool loop through the graph. No network, no
Postgres, no Anthropic key, no Google.

    cd "Lisa flow" && python tests/run_step3.py
Exits non-zero on the first failed check.
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from langgraph.checkpoint.memory import MemorySaver  # noqa: E402

from app.config import Settings  # noqa: E402
from app.deps import Deps, build_deps  # noqa: E402
from app.echoes import InMemoryEchoes  # noqa: E402
from app.graph import build_graph  # noqa: E402
from app.reasoning.anthropic import AnthropicReasoner  # noqa: E402
from app.sessions import InMemorySessions  # noqa: E402
from app.skills import (  # noqa: E402
    SKILLS,
    confirm_policies,
    count_optionals,
    count_unions,
    handlers,
    has_actions,
    output_schema_for,
    render_policies,
    resolve_gates,
    server_tools_for,
    system_prompt_for,
)
from app.skills.calendar import calendar_matcher  # noqa: E402
from app.skills.router import route_domain  # noqa: E402
from app.threads import make_thread_id  # noqa: E402
from app.trace import build_trace  # noqa: E402

OWNER_JID = "5511900000100@s.whatsapp.net"

_checks = {"pass": 0, "fail": 0}


def check(name: str, cond: bool, detail: str = "") -> None:
    tail = f"  ({detail})" if detail else ""
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}{tail}")
    _checks["pass" if cond else "fail"] += 1


def _branches(schema: dict) -> list[dict]:
    return schema["properties"]["actions"]["items"]["anyOf"]


def _task_const(branch: dict) -> str:
    return branch["properties"]["task"]["const"]


# ============================ P1 — per-domain schema + prompt fan-out ======================

def unit_checks() -> None:
    print("Step-3 P1 — per-domain skills fan-out")
    settings = Settings()

    # --- calendar: the local-action schema (base + actions + workflow) ---
    cal = output_schema_for("calendar")
    top = set(cal.get("required", []))
    check("calendar top-level = reasoning/state/message/lang/actions/workflow",
          top == {"reasoning", "state", "message", "lang", "actions", "workflow"},
          detail=str(sorted(top)))
    check("calendar actions is an array whose items is a single anyOf",
          cal["properties"]["actions"]["type"] == "array"
          and "anyOf" in cal["properties"]["actions"]["items"])
    tasks = {_task_const(b) for b in _branches(cal)}
    # `remember` is the address-book write — a SIDE-EFFECT verb: it appears in the schema so the
    # model can emit it, but it is stripped at the confirm node and never reaches execute.
    check("calendar actions anyOf exposes exactly the 6 calendar tasks",
          tasks == {f"calendar.{v}" for v in
                    ("create", "list", "find", "update", "delete", "remember")},
          detail=str(sorted(tasks)))
    check("remember requires task+name+email (so it costs nothing against the caps)",
          {_task_const(b): set(b["required"]) for b in _branches(cal)}["calendar.remember"]
          == {"task", "name", "email"})
    req = {_task_const(b): set(b["required"]) for b in _branches(cal)}
    # `weekday` is a check on the model's date (skills/weekday_check.py), dropped before anything runs.
    # `timezone` is the zone the time was said in, checked against start's offset
    # (skills/timezone_check.py) and kept on the action only when it is another clock than his.
    check("create requires task+title+start+weekday+timezone",
          req["calendar.create"] == {"task", "title", "start", "weekday", "timezone"})
    check("update requires task+event_id+weekday+timezone",
          req["calendar.update"] == {"task", "event_id", "weekday", "timezone"})
    create = next(b for b in _branches(cal) if _task_const(b) == "calendar.create")
    check("optional 'end' is plain-typed, not null-unioned",
          create["properties"]["end"] == {"type": "string"})
    check("every branch sets additionalProperties:false",
          all(b.get("additionalProperties") is False for b in _branches(cal)))

    # the two Anthropic schema-compilation caps — now checked PER DOMAIN.
    nu, no = count_unions(cal), count_optionals(cal)
    check("calendar schema union/array count <= 16", nu <= 16, detail=f"count={nu}")
    check("calendar schema optional-param count <= 24", no <= 24, detail=f"count={no}")

    # --- web: the native-tools lean schema (base only, NO actions) ---
    web = output_schema_for("web")
    check("web schema is the lean base (reasoning/state/message/lang)",
          set(web.get("required", [])) == {"reasoning", "state", "message", "lang"},
          detail=str(sorted(web.get("required", []))))
    check("web schema has NO actions/workflow fields",
          "actions" not in web["properties"] and "workflow" not in web["properties"])
    check("web schema is trivially under the caps",
          count_unions(web) <= 16 and count_optionals(web) == 0)
    check("has_actions: calendar True, web False",
          has_actions("calendar") and not has_actions("web"))

    # --- per-domain system prompt: the actions contract renders only for local skills ---
    sp_cal = system_prompt_for("calendar", settings)
    sp_web = system_prompt_for("web", settings)
    check("calendar prompt carries the actions/workflow contract",
          '"actions"' in sp_cal and '"workflow"' in sp_cal)
    check("web prompt has NO actions/workflow contract", '"actions"' not in sp_web)
    check("web prompt offers web search", "web search" in sp_web.lower())
    check("both prompts substitute the owner name (no stray {owner_name})",
          "Marcelo" in sp_cal and "{owner_name}" not in sp_cal and "{owner_name}" not in sp_web)

    # --- the date stamp is the OWNER's clock, not the container's -------------------------
    # The container runs UTC with no TZ. While the prompt read `datetime.now(timezone.utc)`,
    # every evening between 21:00 and midnight in Sao Paulo it asserted tomorrow's date as
    # today, and every relative date she resolved landed a day late.
    from datetime import datetime, timedelta, timezone as _tz
    from app.prompt import _WEEKDAYS, build_system_prompt, now_in

    sp_tz = build_system_prompt("Marcelo", "@lisa", tz_name="America/Sao_Paulo")
    check("prompt states the date AND the time", "Current date and time:" in sp_tz)
    check("prompt names the zone it used", "(America/Sao_Paulo)" in sp_tz)
    check("prompt no longer pins every relative date to the current clock",
          "against nothing else" not in sp_tz)
    check("prompt resolves a relative date against its own message's day",
          "against the date of the message it appears in" in sp_tz
          and '"tomorrow" in a message from yesterday is today' in sp_tz)

    sp_now, sp_label = now_in("America/Sao_Paulo")
    utc_now, _ = now_in("UTC")
    check("now_in returns the zone it actually applied", sp_label == "America/Sao_Paulo")
    check("now_in falls back to UTC on a bad zone", now_in("Not/AZone")[1] == "UTC")
    check("Sao Paulo is behind UTC", sp_now.utcoffset() < timedelta(0))
    check("the rendered date is the owner's, not the server's",
          f"{sp_now:%Y-%m-%d}" in sp_tz)
    # The regression itself: the two clocks disagree about the DAY for 3h every evening.
    # Whenever they do, the prompt must carry the owner's day. Checked on the "Current date"
    # line itself: the prompt also names tomorrow, which in that window IS UTC's date.
    if sp_now.date() != utc_now.date():
        check("during the divergence window the prompt shows the owner's day, not UTC's",
              f"Current date and time: {_WEEKDAYS[sp_now.weekday()]}, {sp_now:%Y-%m-%d}" in sp_tz
              and f"Current date and time: {_WEEKDAYS[utc_now.weekday()]}, {utc_now:%Y-%m-%d}"
              not in sp_tz)
    # A weekday name that is spelled by us, not by the container's locale.
    check("the weekday is spelled in English regardless of locale",
          _WEEKDAYS[sp_now.weekday()] in sp_tz)
    check("the weekday matches the date shown",
          _WEEKDAYS[sp_now.weekday()] == sp_now.strftime("%A"))

    # The settings path actually carries the zone through to the prompt.
    check("system_prompt_for passes the owner's zone through",
          f"({settings.calendar_timezone})" in sp_cal)

    # The transcription daily cap rolled over on the same wrong clock.
    from app.roster import DailyCap
    cap = DailyCap(2, "America/Sao_Paulo")
    cap._roll()
    check("the daily cap rolls on the owner's day",
          cap._day == f"{sp_now:%Y-%m-%d}")

    # --- runtime fan-out ---
    h = handlers(settings)
    check("handlers builds a 'calendar' handler and no 'web' handler",
          "calendar" in h and "web" not in h)
    cp, rp = confirm_policies(), render_policies()
    check("calendar confirm policy gates {create,update,delete}",
          getattr(cp["calendar"], "needs", None) == {"create", "update", "delete"})
    check("web has no confirm policy (None)", cp["web"] is None)
    check("calendar render is a per-verb map (programmatic writes/list, LLM find), web is None",
          type(cp["calendar"]).__name__ == "FlagConfirm"
          and isinstance(rp["calendar"], dict)
          and type(rp["calendar"]["create"]).__name__ == "Programmatic"
          and type(rp["calendar"]["find"]).__name__ == "LLMReadback" and rp["web"] is None)
    check("calendar confirm composes per verb + detects a clean yes",
          cp["calendar"].compose({"task": "calendar.create", "title": "T",
                                  "start": "2026-08-05T15:00:00-03:00"}, {"session_lang": "en"})
          is not None and cp["calendar"].detect("sim") == "yes"
          and cp["calendar"].detect("sim, mas 17h") == "other")
    st = server_tools_for("web", settings)
    check("web server_tools = web_search + web_fetch (with max_uses)",
          [t["type"] for t in st] == ["web_search_20260209", "web_fetch_20260209"]
          and st[0]["max_uses"] == settings.web_search_max_uses)
    check("calendar has no server tools", server_tools_for("calendar", settings) is None)

    # --- reasoner injection ---
    r = AnthropicReasoner(settings, output_schema=cal)
    check("reasoner stores the injected output_schema", r.output_schema is cal)
    r2 = AnthropicReasoner(settings)
    check("reasoner falls back to the calendar schema",
          set(r2.output_schema.get("required", [])) == top)

    # --- deps wiring ---
    deps = build_deps(settings)
    check("deps carries the calendar handler", "calendar" in (deps.tools or {}))
    check("deps carries confirm + render policies",
          bool(deps.confirm_policies) and bool(deps.render_policies))
    check("deps.reasoner default schema stays under the caps",
          count_unions(deps.reasoner.output_schema) <= 16)


# ============================ P1b — the hybrid router =====================================

class _ClsReasoner:
    """A reasoner stub exposing only classify() — for the router's ambiguity path."""

    def __init__(self, domain: str | None = None, boom: bool = False) -> None:
        self.domain, self.boom, self.calls = domain, boom, 0

    async def classify(self, *, system, messages, schema, max_tokens=32, effort="low"):
        self.calls += 1
        if self.boom:
            raise RuntimeError("classifier down")
        return {"domain": self.domain}


async def router_checks() -> None:
    print("\nStep-3 P1b — the hybrid router")
    s = Settings(default_domain="web")

    check("matcher: strong scheduling word -> yes",
          calendar_matcher("schedule a meeting on friday") == "yes")
    check("matcher: no calendar signal -> no", calendar_matcher("what's the weather?") == "no")
    check("matcher: weak/time-only signal -> maybe", calendar_matcher("move it to monday") == "maybe")

    # yes -> calendar via matcher, NO classifier call
    r = _ClsReasoner(domain="calendar")
    d, how = await route_domain({"text": "reagendar a reuniao"}, s, reasoner=r)
    check("router: matcher 'yes' routes to calendar with no LLM",
          d == "calendar" and how == "matcher" and r.calls == 0)

    # NOT obviously calendar -> the classifier decides (a keyword-less edit/cancel/confirmation is
    # never stranded on web). Here it correctly returns calendar.
    r2 = _ClsReasoner(domain="calendar")
    d, how = await route_domain({"text": "mude o titulo para TESTE"}, s, reasoner=r2)
    check("router: a keyword-less calendar edit goes to the classifier -> calendar",
          d == "calendar" and how == "classifier" and r2.calls == 1)
    check("router: a guest-word edit hits the fast path (no classifier)",
          (await route_domain({"text": "adicione a ana como convidada"}, s,
                              reasoner=_ClsReasoner(domain="calendar")))[1] == "matcher")

    # a bare confirmation with no keyword also asks the classifier (not web).
    r3 = _ClsReasoner(domain="calendar")
    d, how = await route_domain({"text": "sim, crie"}, s, reasoner=r3)
    check("router: 'sim, crie' asks the classifier -> calendar", d == "calendar" and r3.calls == 1)

    # a genuine web turn: the classifier says web.
    r4 = _ClsReasoner(domain="web")
    d, how = await route_domain({"text": "tell me a joke"}, s, reasoner=r4)
    check("router: a general turn is classified web", d == "web" and how == "classifier")

    # classifier error -> safe default (web)
    r5 = _ClsReasoner(boom=True)
    d, how = await route_domain({"text": "cancel it tomorrow"}, s, reasoner=r5)
    check("router: classifier failure falls back to web", d == "web" and how == "default")

    # loop stickiness: a continuation of an open loop sticks to the loop domain — NO model call,
    # even if the classifier would say otherwise. ("sim, crie" inside a calendar loop stays calendar.)
    r6 = _ClsReasoner(domain="web")
    d, how = await route_domain(
        {"text": "sim, crie", "loop_domain": "calendar", "loop_opened": False}, s, reasoner=r6)
    check("router: a loop continuation sticks to the loop domain (no LLM)",
          d == "calendar" and how == "loop" and r6.calls == 0)
    # an explicit calendar signal still switches INTO calendar mid-web-loop.
    d, how = await route_domain(
        {"text": "agenda uma reuniao", "loop_domain": "web", "loop_opened": False}, s, reasoner=r6)
    check("router: an explicit calendar word overrides a web loop", d == "calendar" and how == "matcher")
    # a fresh tag re-decides (loop_opened) instead of sticking to a stale loop domain.
    r7 = _ClsReasoner(domain="web")
    d, how = await route_domain(
        {"text": "tell me a joke", "loop_domain": "calendar", "loop_opened": True}, s, reasoner=r7)
    check("router: a fresh tag re-decides, not sticky", d == "web" and how == "classifier")


# ============================ P2 — the tool loop (graph-driven) ============================

class StubReasoner:
    """Scripted reasoner. Each script entry is one respond() return; missing keys default.
    classify() returns a fixed domain so any stray 'maybe' still routes to calendar."""

    def __init__(self, classify_domain: str = "calendar") -> None:
        self.calls: list = []
        self.script: list = []
        self._classify_domain = classify_domain

    async def respond(self, *, system, messages, output_schema=None, server_tools=None,
                      model=None, effort=None, think=False):
        self.calls.append({"system": system, "messages": list(messages),
                           "server_tools": server_tools})
        base = {"state": "keep_listening", "message": None, "lang": "en", "actions": [],
                "workflow": None, "usage": {"input": 1, "output": 1},
                "provider_request_id": "req_stub", "stop_reason": "end_turn",
                "tool_calls": [], "error_category": "none"}
        if self.script:
            base.update(self.script.pop(0))
        return base

    async def classify(self, *, system, messages, schema, max_tokens=32, effort="low"):
        return {"domain": self._classify_domain}


class StubCalendar:
    """Records calls; returns per-verb scripted ActionResults (default ok)."""

    def __init__(self) -> None:
        self.calls: list = []
        self.responses: dict = {}

    async def run(self, verb, inputs):
        self.calls.append((verb, dict(inputs)))
        r = self.responses.get(verb)
        if callable(r):
            return r(inputs)
        return r if r is not None else {"ok": True, "summary": f"{verb} ok", "data": {}}

    def n(self, verb: str) -> int:
        return sum(1 for v, _ in self.calls if v == verb)


class FakeEvolution:
    instance = "secretaria"

    def __init__(self, history=None) -> None:
        self.sent: list = []
        self.history = history or []

    async def send_text(self, number, text, *, quoted=None):
        mid = f"echo{len(self.sent)}"
        self.sent.append((number, text))
        return mid

    async def fetch_history(self, jid):
        return list(self.history)


def _approved(action: dict) -> dict:
    """Stamp an action as owner-approved, the way `resolve_pending` does.

    Tests that exercise execute/render need a write that is already past the gate. Setting
    `confirmed: True` in the scripted model output no longer achieves that, and deliberately so:
    `confirmed` is part of the model's OWN schema, so trusting it let the model self-approve a
    calendar write (it did, in production). The gate now trusts only this stamp, which
    `resolve_pending` writes on the owner's message and no model can reach. The gate itself is
    pinned in confirmation_checks; here we simply start from an approved action."""
    from app.state import APPROVED_BY, OWNER_YES

    return {**action, APPROVED_BY: OWNER_YES}


def _upsert(text, *, from_me=True, mid="m1", jid=OWNER_JID):
    return {"data": {
        "key": {"remoteJid": jid, "fromMe": from_me, "id": mid},
        "message": {"conversation": text},
        "messageTimestamp": 1730000000, "pushName": "Tester",
    }}


def make_toolenv(history=None, max_tool_actions=4):
    # Trigger texts in these tests carry a STRONG calendar word, so the matcher routes them to
    # the calendar skill with no classifier call — the tool loop is what's under test here.
    settings = Settings(evolution_apikey="x", loop_ttl_seconds=60,
                        context_window_messages=30, max_tool_actions=max_tool_actions)
    evo = FakeEvolution(history)
    stub = StubReasoner()
    cal = StubCalendar()
    deps = Deps(settings=settings, evolution=evo, sessions=InMemorySessions(ttl=60),
                echoes=InMemoryEchoes(ttl=3600), trace=build_trace(), reasoner=stub,
                redis=None, tools={"calendar": cal},
                confirm_policies=confirm_policies(), render_policies=render_policies(),
                resolve_gates=resolve_gates())
    return deps, evo, stub, cal, build_graph(deps, MemorySaver())


async def _invoke(graph, body, jid=OWNER_JID):
    config = {"configurable": {"thread_id": make_thread_id("secretaria", jid)}}
    return await graph.ainvoke({"raw": body}, config=config)


async def graph_checks() -> None:
    print("\nStep-3 P2 — the tool loop (skill-owned confirm + render)")

    # 0. domain routing lands on calendar, and the calendar call attaches NO web tools.
    deps, evo, stub, cal, graph = make_toolenv()
    stub.script = [{"message": "Hi."}]
    st = await _invoke(graph, _upsert("@mary schedule a call at 3pm", mid="d0"))
    check("[route] a scheduling turn routes to calendar", st.get("domain") == "calendar")
    check("[route] the calendar reason call attaches no server tools",
          stub.calls[0]["server_tools"] is None)

    # 1. CREATE happy path. Turn 1: the model emits the write with confirmed:false + message
    #    null; the SKILL composes and sends the confirmation; the handler is NOT called; ONE call.
    deps, evo, stub, cal, graph = make_toolenv()
    stub.script = [{"message": None, "actions": [
        {"task": "calendar.create", "title": "Call", "start": "2026-08-05T15:00:00-03:00",
         "confirmed": False}]}]
    st = await _invoke(graph, _upsert("@mary schedule a call at 3pm", mid="c1"))
    check("[create·ask] handler NOT called before the yes", cal.n("create") == 0)
    check("[create·ask] exactly ONE model call (no readback)", len(stub.calls) == 1)
    check("[create·ask] the SKILL composed the confirmation, not the model",
          "Confirming" in evo.sent[-1][1] and "Call" in evo.sent[-1][1]
          and "Shall I schedule" in evo.sent[-1][1])
    check("[create·ask] the write is held as pending",
          (st.get("pending_action") or {}).get("task") == "calendar.create")
    #    Turn 2: owner replies "sim" — a clean yes → run + programmatic card, ZERO model calls.
    cal.responses["create"] = {"ok": True, "summary": "created",
        "data": {"title": "Call", "start": "2026-08-05T15:00:00-03:00", "html_link": "http://cal/1"}}
    st = await _invoke(graph, _upsert("sim", mid="c2"))
    check("[create·yes] the write ran after a clean yes", cal.n("create") == 1)
    check("[create·yes] the yes turn made ZERO model calls", len(stub.calls) == 1)
    check("[create·yes] approval is the code stamp, never a field the handler sees",
          next((i for v, i in cal.calls if v == "create"), {}).get("_approved_by") is None)
    check("[create·yes] the SKILL rendered the success card",
          "Event link: http://cal/1" in evo.sent[-1][1])
    check("[create·yes] pending cleared", st.get("pending_action") is None)

    # 2. LIST — one model call, programmatic agenda (no reason ②).
    deps, evo, stub, cal, graph = make_toolenv()
    cal.responses["list"] = {"ok": True, "summary": "agenda", "data": {"items": [
        {"event_id": "L1", "title": "Academia", "start": "2026-08-05T09:00:00-03:00"}]}}
    stub.script = [{"message": None, "actions": [{"task": "calendar.list",
        "time_min": "2026-08-05T00:00:00-03:00", "time_max": "2026-08-05T23:59:59-03:00"}]}]
    await _invoke(graph, _upsert("@mary what's on my agenda tomorrow?", mid="l1"))
    check("[list] ran once, no readback (one model call)",
          cal.n("list") == 1 and len(stub.calls) == 1)
    check("[list] agenda rendered programmatically",
          "Academia" in evo.sent[-1][1] and "09:00" in evo.sent[-1][1])

    # 3. FIND (a pure "when is X") — judgment verb → reason ② writes the answer (two calls).
    deps, evo, stub, cal, graph = make_toolenv()
    cal.responses["find"] = {"ok": True, "summary": "1 [id=E1]", "data": {"items": [
        {"event_id": "E1", "title": "Dentista", "start": "2026-08-07T15:00:00-03:00"}]}}
    stub.script = [
        {"message": None, "actions": [{"task": "calendar.find", "query": "dentista"}]},
        {"message": "É sexta às 15:00."}]
    st = await _invoke(graph, _upsert("@mary quando é meu compromisso no dentista?", mid="f1"))
    check("[find] read back to the model (two calls)",
          cal.n("find") == 1 and len(stub.calls) == 2)
    check("[find] the model's answer was sent", "sexta" in evo.sent[-1][1])
    check("[find] the event was cached for a later edit", "E1" in (st.get("seen_events") or {}))

    # 4. DELETE single-match auto-resolve — reason ① emits find + a delete intent in workflow; the
    #    one match resolves IN CODE and the skill composes the cancel confirmation. ONE model call.
    deps, evo, stub, cal, graph = make_toolenv()
    cal.responses["find"] = {"ok": True, "summary": "1 [id=E7]", "data": {"items": [
        {"event_id": "E7", "title": "Dentista", "start": "2026-08-07T15:00:00-03:00"}]}}
    stub.script = [{"message": None,
        "actions": [{"task": "calendar.find", "query": "dentista"}],
        "workflow": {"task": "calendar.delete", "known_inputs": []}}]
    st = await _invoke(graph, _upsert("@mary cancela meu dentista", mid="d1"))
    check("[delete·1match] delete not run yet; the search ran",
          cal.n("delete") == 0 and cal.n("find") == 1)
    check("[delete·1match] ONE model call — no reason ② to propose it", len(stub.calls) == 1)
    check("[delete·1match] the skill composed the cancel confirmation",
          "cancellation" in evo.sent[-1][1] and "Dentista" in evo.sent[-1][1])
    check("[delete·1match] the delete is held as pending on E7",
          (st.get("pending_action") or {}).get("event_id") == "E7")
    cal.responses["delete"] = {"ok": True, "summary": "cancelled", "data": {
        "event_id": "E7", "title": "Dentista", "start": "2026-08-07T15:00:00-03:00",
        "had_attendees": False}}
    await _invoke(graph, _upsert("sim", mid="d2"))
    check("[delete·yes] delete ran, zero model calls",
          cal.n("delete") == 1 and len(stub.calls) == 1)
    from app.skills.calendar_format import _CANCELLED
    check("[delete·yes] cancellation card rendered",
          evo.sent[-1][1].split("\n")[-1] in [v[0] for t in _CANCELLED.values() for v in t],
          evo.sent[-1][1])

    # 5. confirmation detection — "sim, mas…" is NOT a clean yes → falls back to the model.
    deps, evo, stub, cal, graph = make_toolenv()
    stub.script = [
        {"message": None, "actions": [{"task": "calendar.create", "title": "Y",
            "start": "2026-08-05T10:00:00-03:00", "confirmed": False}]},
        {"message": None, "actions": [{"task": "calendar.create", "title": "Y",
            "start": "2026-08-05T17:00:00-03:00", "confirmed": False}]}]  # re-proposes at 17h
    await _invoke(graph, _upsert("@mary schedule Y at 10", mid="y1"))
    st = await _invoke(graph, _upsert("sim, mas às 17h", mid="y2"))
    check("[detect] a yes-with-a-change is NOT auto-run", cal.n("create") == 0)
    check("[detect] it fell to the model (a second reason call)", len(stub.calls) == 2)
    check("[detect] the stale 10:00 pending was cleared",
          (st.get("pending_action") or {}).get("start") != "2026-08-05T10:00:00-03:00")

    # 6. failure never fakes success — an executed write that fails reads back to the model.
    deps, evo, stub, cal, graph = make_toolenv()
    cal.responses["create"] = {"ok": False, "error": "auth", "summary": "auth error"}
    stub.script = [
        {"message": None, "actions": [_approved({"task": "calendar.create", "title": "X",
            "start": "2026-08-05T09:00:00-03:00", "confirmed": True})]},
        {"message": "Sorry — I couldn't create it (auth)."}]
    await _invoke(graph, _upsert("@mary schedule X now, go ahead", mid="x1"))
    check("[fail] failure read back to the model (no fake card)", len(stub.calls) == 2)
    check("[fail] honest error sent", "couldn't create" in evo.sent[-1][1])

    # 7. resolved-id gate stays in execute — update on an unseen id is blocked, reads back.
    deps, evo, stub, cal, graph = make_toolenv()
    stub.script = [
        {"message": None, "actions": [_approved({"task": "calendar.update", "event_id": "GHOST",
            "confirmed": True, "start": "2026-08-06T15:00:00-03:00"})]},
        {"message": "Let me find that first."}]
    await _invoke(graph, _upsert("@mary reschedule my meeting to 3pm", mid="u1"))
    check("[id-gate] update NOT run on an unresolved id", cal.n("update") == 0)
    check("[id-gate] the blocked write read back to the model", len(stub.calls) == 2)

    # 8. a fresh @mary tag wipes a pending confirmation (new request, not an accidental run).
    deps, evo, stub, cal, graph = make_toolenv()
    stub.script = [
        {"message": None, "actions": [{"task": "calendar.create", "title": "Z",
            "start": "2026-08-05T10:00:00-03:00", "confirmed": False}]},
        {"message": None, "actions": []}]
    await _invoke(graph, _upsert("@mary schedule Z at 10", mid="z1"))
    st = await _invoke(graph, _upsert("@mary what's the weather?", mid="z2"))  # fresh tag
    check("[reset] a fresh tag cleared the pending write", st.get("pending_action") is None)
    check("[reset] the held write was NOT run", cal.n("create") == 0)

    # 9. the read-back loop stays bounded by max_tool_actions.
    deps, evo, stub, cal, graph = make_toolenv(max_tool_actions=2)
    cal.responses["find"] = {"ok": True, "summary": "looking", "data": {"items": []}}
    stub.script = [
        {"actions": [{"task": "calendar.find", "query": "a"}]},
        {"actions": [{"task": "calendar.find", "query": "b"}]},
        {"actions": [{"task": "calendar.find", "query": "c"}]},
        {"message": "stopping"}]
    await _invoke(graph, _upsert("@mary check my agenda", mid="b1"))
    check("[bound] read-back stopped at max_tool_actions", cal.n("find") == 2)

    # 10. web routing — a general turn has no calendar keyword → the classifier decides web →
    #     web skill + web tools, single pass.
    deps, evo, stub, cal, graph = make_toolenv()
    stub._classify_domain = "web"  # the classifier (no matcher hit) sends this general turn to web
    stub.script = [{"message": "It's sunny in Lisbon."}]
    st = await _invoke(graph, _upsert("@mary what's the weather in Lisbon?", mid="web1"))
    check("[web] routed to web with web tools",
          st.get("domain") == "web"
          and [t["type"] for t in (stub.calls[0]["server_tools"] or [])]
          == ["web_search_20260209", "web_fetch_20260209"])
    check("[web] single pass, no calendar touched", len(stub.calls) == 1 and cal.calls == [])

    # 11. loop stickiness (the "sim, crie" bug): the loop opened on calendar; a keyword-less
    #     untagged continuation stays on calendar — NOT re-routed to web — with no classifier call.
    deps, evo, stub, cal, graph = make_toolenv()
    cal.responses["find"] = {"ok": True, "summary": "1 [id=E1]", "data": {"items": [
        {"event_id": "E1", "title": "Reunião", "start": "2026-08-05T10:30:00-03:00"}]}}
    stub.script = [
        {"message": None, "actions": [{"task": "calendar.find", "query": "reuniao",
            "time_min": "2026-08-05T00:00:00-03:00", "time_max": "2026-08-05T23:59:59-03:00"}]},
        {"message": "Você já tem uma reunião às 10:30. Quer criar mesmo assim?"},  # asks, no pending
        {"message": None, "actions": [{"task": "calendar.create", "title": "Reunião",
            "start": "2026-08-05T10:30:00-03:00", "confirmed": False}]}]
    st = await _invoke(graph, _upsert("@mary marque uma reuniao amanha 10:30", mid="s1"))
    check("[sticky] the loop opened on calendar", st.get("loop_domain") == "calendar")
    stub._classify_domain = "web"  # if stickiness failed, the classifier would send it to web
    st = await _invoke(graph, _upsert("sim, crie", mid="s2"))
    check("[sticky] a keyword-less continuation stayed on calendar (not web)",
          st.get("domain") == "calendar")
    check("[sticky] and the calendar skill proposed the create", cal.n("find") == 1)


# ============================ P3 — a programmatic render skill (stub) ======================

class _StrReasoner:
    """Emits one create action then would keep talking — but a Programmatic render should end
    the turn at `act` with a formatted reply, so respond must NOT loop back to reason."""

    def __init__(self) -> None:
        self.calls = 0

    async def respond(self, *, system, messages, output_schema=None, server_tools=None,
                      model=None, effort=None, think=False):
        self.calls += 1
        base = {"state": "keep_listening", "message": None, "lang": "en", "workflow": None,
                "usage": {"input": 1, "output": 1}, "provider_request_id": "r",
                "stop_reason": "end_turn", "tool_calls": [], "error_category": "none"}
        if self.calls == 1:
            base["actions"] = [_approved({"task": "calendar.create", "title": "Z",
                                "start": "2026-08-05T15:00:00-03:00", "confirmed": True})]
        else:
            base["message"], base["actions"] = "SHOULD NOT SEND", []
        return base

    async def classify(self, *, system, messages, schema, max_tokens=32, effort="low"):
        return {"domain": "calendar"}


async def render_checks() -> None:
    print("\nStep-3 P3 — a Programmatic render skill (no second model call)")
    from app.skills.render import Programmatic

    fmt = lambda results, state: f"Done: {results[0]['summary']}"
    settings = Settings(evolution_apikey="x", loop_ttl_seconds=60, context_window_messages=30)
    evo, cal, reasoner = FakeEvolution(), StubCalendar(), _StrReasoner()
    deps = Deps(settings=settings, evolution=evo, sessions=InMemorySessions(ttl=60),
                echoes=InMemoryEchoes(ttl=3600), trace=build_trace(), reasoner=reasoner,
                redis=None, tools={"calendar": cal},
                confirm_policies=confirm_policies(),
                render_policies={"calendar": Programmatic(fmt), "web": None})
    graph = build_graph(deps, MemorySaver())
    await _invoke(graph, _upsert("@mary schedule Z at 3pm", mid="pr1"))
    check("[render] the write ran", cal.n("create") == 1)
    check("[render] exactly ONE model call — no LLM readback", reasoner.calls == 1)
    check("[render] reply was assembled programmatically from the result",
          evo.sent and "Done: create ok" in evo.sent[-1][1])


# ===================== P4 — the Google Calendar handler (fake service) =====================

class _GErr(Exception):
    """Mimic a googleapiclient HttpError carrying resp.status."""

    def __init__(self, status: int) -> None:
        super().__init__(f"http {status}")
        self.resp = type("R", (), {"status": status})()


class _Req:
    def __init__(self, result=None, raises=None) -> None:
        self._r, self._e = result, raises

    def execute(self):
        if self._e:
            raise self._e
        return self._r


class _Events:
    def __init__(self, store: dict, raise_on: dict | None = None) -> None:
        self.store = store
        self.raise_on = raise_on or {}
        self.calls: list = []

    def list(self, **kw):
        self.calls.append(("list", kw))
        items = list(self.store["items"])
        q = kw.get("q")
        if q:
            def hay(e):
                return (e.get("summary", "") + " " + (e.get("location") or "") + " "
                        + " ".join(a.get("email", "") for a in e.get("attendees") or [])).lower()
            items = [e for e in items if q.lower() in hay(e)]
        # Google returns at most maxResults, in order.
        return _Req({"items": items[:kw.get("maxResults") or 250]})

    def insert(self, **kw):
        self.calls.append(("insert", kw))
        if "insert" in self.raise_on:
            return _Req(raises=self.raise_on["insert"])
        ev = dict(kw["body"])
        ev["id"] = "NEW1"
        ev["htmlLink"] = "http://cal/NEW1"
        if kw.get("conferenceDataVersion"):
            ev["hangoutLink"] = "http://meet.google.com/abc-defg-hij"
        self.store["items"].append(ev)
        return _Req(ev)

    def get(self, **kw):
        self.calls.append(("get", kw))
        if "get" in self.raise_on:
            return _Req(raises=self.raise_on["get"])
        for e in self.store["items"]:
            if e.get("id") == kw["eventId"]:
                return _Req(e)
        return _Req(raises=_GErr(404))

    def patch(self, **kw):
        self.calls.append(("patch", kw))
        for e in self.store["items"]:
            if e.get("id") == kw["eventId"]:
                e.update(kw["body"])
                return _Req(e)
        return _Req(raises=_GErr(404))

    def delete(self, **kw):
        self.calls.append(("delete", kw))
        self.store["items"] = [e for e in self.store["items"] if e.get("id") != kw["eventId"]]
        return _Req({})


class FakeGoogle:
    def __init__(self, items=None, raise_on=None) -> None:
        self.store = {"items": list(items or [])}
        self._events = _Events(self.store, raise_on)

    def events(self):
        return self._events


def _ev(eid, summary, start, end, attendees=None, location=None):
    return {"id": eid, "summary": summary,
            "start": {"dateTime": start}, "end": {"dateTime": end},
            "attendees": [{"email": a} for a in attendees or []],
            "location": location}


def _cal_handler(items=None, raise_on=None):
    from app.tools.calendar import GoogleCalendarService
    h = GoogleCalendarService(Settings())
    h._svc = FakeGoogle(items, raise_on)
    return h


async def calendar_checks() -> None:
    print("\nStep-3 P4 — Google Calendar handler (fake service)")
    tz = Settings().calendar_timezone

    h = _cal_handler()
    r = await h.run("create", {"title": "Call Ana", "start": "2026-08-05T15:00:00-03:00",
                               "confirmed": True})
    body = next(kw["body"] for v, kw in h._svc.events().calls if v == "insert")
    check("[create] ok + event_id", r.get("ok") and r["data"]["event_id"] == "NEW1")
    check("[create] summary == 'Call Ana', tz stamped",
          body["summary"] == "Call Ana" and body["start"]["timeZone"] == tz)
    check("[create] end defaulted to start + 45min",
          body["end"]["dateTime"] == "2026-08-05T15:45:00-03:00")

    h = _cal_handler()
    r = await h.run("create", {"title": "Sync", "start": "2026-08-05T09:00:00-03:00",
                               "virtual": True, "location": "ignored", "confirmed": True})
    ins = next(kw for v, kw in h._svc.events().calls if v == "insert")
    check("[create] virtual drops location + requests Meet",
          ins["body"]["location"] is None and "conferenceData" in ins["body"])
    check("[create] summary says 'Video call' and does NOT paste the Meet link",
          "Video call" in r["summary"] and "meet.google.com" not in r["summary"])

    r = await _cal_handler().run("create", {"start": "2026-08-05T15:00:00-03:00"})
    check("[create] missing title -> validation error", r["ok"] is False and r["error"] == "validation")

    import datetime as _dt
    h = _cal_handler([
        _ev("L1", "Standup", "2026-08-05T09:00:00-03:00", "2026-08-05T09:15:00-03:00"),
        _ev("L2", "Review", "2026-08-05T15:00:00-03:00", "2026-08-05T16:00:00-03:00"),
        _ev("L3", "Dentist", "2026-08-06T11:00:00-03:00", "2026-08-06T12:00:00-03:00"),
    ])
    r = await h.run("list", {})
    lm = next(kw["timeMin"] for v, kw in h._svc.events().calls if v == "list")
    check("[list] timeMin is tz-aware", _dt.datetime.fromisoformat(lm).tzinfo is not None)
    check("[list] agenda header is 'DD/MMM - Weekday'", "05/Aug - Wednesday" in r["summary"])
    check("[list] events are 'HH:MM - Title', time-ordered under the day",
          "09:00 - Standup\n15:00 - Review" in r["summary"])
    check("[list] empty calendar says so", (await _cal_handler([]).run("list", {}))["summary"]
          == "No upcoming events.")

    seed = [
        _ev("D1", "Dentist appointment", "2026-08-07T15:00:00-03:00", "2026-08-07T16:00:00-03:00"),
        _ev("T1", "Team standup", "2026-08-05T09:00:00-03:00", "2026-08-05T09:15:00-03:00"),
        _ev("P1", "Lunch", "2026-08-06T12:00:00-03:00", "2026-08-06T13:00:00-03:00",
            attendees=["paulo@x.com"]),
    ]
    r = await _cal_handler(seed).run("find", {"query": "dentist"})
    check("[find] full-text resolves the dentist event",
          r["ok"] and r["data"]["items"][0]["event_id"] == "D1")
    r = await _cal_handler(seed).run("find", {"query": "dentst"})
    check("[find] fuzzy fallback tolerates a typo",
          r["ok"] and r["data"]["items"][0]["event_id"] == "D1")
    r = await _cal_handler(seed).run("find", {"query": "nonexistent-zzz"})
    check("[find] no match -> empty, still ok", r["ok"] and r["data"]["items"] == [])

    h = _cal_handler([_ev("E1", "Review", "2026-08-06T15:00:00-03:00", "2026-08-06T16:00:00-03:00")])
    r = await h.run("update", {"event_id": "E1", "start": "2026-08-06T18:00:00-03:00",
                               "confirmed": True})
    patch = next(kw["body"] for v, kw in h._svc.events().calls if v == "patch")
    check("[update] original duration preserved (end = start + 60)",
          patch["end"]["dateTime"] == "2026-08-06T19:00:00-03:00")

    h = _cal_handler([_ev("E1", "Review", "2026-08-06T15:00:00-03:00", "2026-08-06T16:00:00-03:00")])
    r = await h.run("delete", {"event_id": "E1", "confirmed": True})
    check("[delete] event removed", r["ok"] and h._svc.store["items"] == [])

    r = await _cal_handler(raise_on={"insert": _GErr(403)}).run(
        "create", {"title": "X", "start": "2026-08-05T15:00:00-03:00", "confirmed": True})
    check("[error] 403 -> auth", r["ok"] is False and r["error"] == "auth")
    r = await _cal_handler().run("teleport", {})
    check("[error] unknown verb handled", r["ok"] is False and r["error"] == "unknown_verb")


# ======================= P5 — confirmation safety + the broken-pipe fix =====================
#
# Everything here exists because of one production defect: calendar.create failed on 10 of 26
# attempts with [Errno 32] Broken pipe, and the failure came back to the chat as an IDENTICAL
# "Posso agendar?" with no mention that anything had gone wrong. Four fixes, each pinned.

async def confirmation_checks() -> None:
    print("\nStep-3 P5 — confirmation safety + transport")
    from app.state import APPROVED_BY, OWNER_YES
    from app.tools.calendar import GoogleCalendarService

    # --- 1. the client: a fresh connection per call ---------------------------------------
    svc = GoogleCalendarService(Settings(google_refresh_token="r", google_client_id="c",
                                         google_client_secret="s"))
    check("[client] each call builds its OWN service", svc._service() is not svc._service())
    check("[client] credentials are shared (no extra OAuth round-trip)",
          svc._credentials() is svc._credentials())

    # --- 2. retry only what is safe to replay ---------------------------------------------
    n = {"c": 0}

    def flaky(inp):
        n["c"] += 1
        if n["c"] < 2:
            raise BrokenPipeError(32, "Broken pipe")
        return {"ok": True, "summary": "created", "data": {}}

    svc._create = flaky
    r = await svc.run("create", {"title": "t", "start": "2026-09-14T18:00:00-03:00"})
    check("[retry] a broken pipe is retried and succeeds", r.get("ok") and n["c"] == 2)

    class _R:
        status = 404

    n["c"] = 0

    def gone(inp):
        n["c"] += 1
        exc = Exception("nope")
        exc.resp = _R()
        raise exc

    svc._create = gone
    r = await svc.run("create", {"title": "t", "start": "x"})
    # The half that gets forgotten: replaying what Google actually ANSWERED is wrong.
    check("[retry] a 404 is NOT retried", (not r.get("ok")) and n["c"] == 1)
    check("[retry] a 404 stays classified as not_found", r.get("error") == "not_found")

    n["c"] = 0
    keys = []

    def always(inp):
        n["c"] += 1
        keys.append(inp.get("_idempotency_key"))
        raise ConnectionResetError(104, "reset")

    svc._create = always
    r = await svc.run("create", {"title": "t", "start": "x"})
    check("[retry] gives up after 3 attempts", n["c"] == 3)
    check("[retry] a give-up is named 'transient'", r.get("error") == "transient")
    check("[retry] one idempotency key for the whole run", len(set(keys)) == 1)
    check("[retry] the key is not shared between runs",
          (await svc.run("create", {"title": "t", "start": "x"})) is not None
          and len(set(keys)) == 2)

    # --- 3. the gate: approval is a CODE signal -------------------------------------------
    pol = confirm_policies()["calendar"]
    forged = {"task": "calendar.create", "confirmed": True}          # what the MODEL can write
    stamped = {"task": "calendar.create", APPROVED_BY: OWNER_YES}    # what resolve_pending writes
    d1 = await pol.confirm(action=forged, state={}, deps={})
    d2 = await pol.confirm(action=stamped, state={}, deps={})
    check("[gate] a model-set confirmed:true is REJECTED", not d1.get("ok"))
    check("[gate] a code-stamped approval is accepted", d2.get("ok"))

    # --- 4. only the owner may say yes ----------------------------------------------------
    # A pending create is on the table; the same word arrives from two different people.
    async def _pending_then(text, *, from_me, mid):
        deps, evo, stub, cal, graph = make_toolenv()
        stub.script = [{"actions": [{"task": "calendar.create", "title": "Dinner",
                                     "start": "2026-09-14T19:00:00-03:00", "confirmed": False}]},
                       {"message": "ok"}]
        await _invoke(graph, _upsert("@mary schedule dinner friday 7pm", mid=mid + "a"))
        st = await _invoke(graph, _upsert(text, from_me=from_me, mid=mid + "b"))
        return st, cal, evo

    st, cal, evo = await _pending_then("sim", from_me=True, mid="own")
    check("[owner] the owner's yes runs the write", cal.n("create") == 1)

    st, cal, evo = await _pending_then("sim", from_me=False, mid="oth")
    check("[owner] someone else's yes does NOT run the write", cal.n("create") == 0)
    check("[owner] and is answered with silence", not st.get("reply_body"))
    check("[owner] the proposal stays on the table", bool(st.get("pending_action")))
    check("[owner] the listening window stays open", st.get("llm_state") == "keep_listening")

    # The silent hold must not resend the previous turn's message — reply_body is per-turn
    # scratch that only `reason` refreshes, and `reason` does not run on this path.
    sent = [c for c in evo.sent] if hasattr(evo, "sent") else []
    check("[owner] a hold sends nothing at all", len(sent) <= 1)

    # --- 5. ...but everyone is still heard: the fixing loop --------------------------------
    deps, evo, stub, cal, graph = make_toolenv()
    stub.script = [
        {"actions": [{"task": "calendar.create", "title": "Dinner",
                      "start": "2026-09-14T19:00:00-03:00", "confirmed": False}]},
        # the correction comes back as a corrected proposal
        {"actions": [{"task": "calendar.create", "title": "Dinner",
                      "start": "2026-09-14T19:00:00-03:00",
                      "location": "Rua X 42", "confirmed": False}]},
    ]
    await _invoke(graph, _upsert("@mary schedule dinner friday 7pm", mid="f1"))
    st = await _invoke(graph, _upsert("the location is Rua X 42", from_me=False, mid="f2"))
    check("[fix-loop] a correction from anyone reaches the model",
          len(stub.calls) >= 2)
    check("[fix-loop] it stays in the calendar domain", st.get("domain") == "calendar")
    check("[fix-loop] the corrected proposal replaces the pending",
          (st.get("pending_action") or {}).get("location") == "Rua X 42")

    # Chit-chat from a third party must not drop the proposal — that was how the owner's later
    # "yes" ended up with nothing to resolve, so the model simply re-proposed.
    deps, evo, stub, cal, graph = make_toolenv()
    stub.script = [{"actions": [{"task": "calendar.create", "title": "Dinner",
                                 "start": "2026-09-14T19:00:00-03:00", "confirmed": False}]},
                   {"message": None}, {"message": "done"}]
    await _invoke(graph, _upsert("@mary schedule dinner friday 7pm", mid="c1"))
    await _invoke(graph, _upsert("ídolo máximo", from_me=False, mid="c2"))
    st = await _invoke(graph, _upsert("pode agendar", from_me=True, mid="c3"))
    check("[fix-loop] the proposal survives unrelated chatter", cal.n("create") == 1)

    # --- 6. a transient failure is REPORTED, not re-asked ---------------------------------
    deps, evo, stub, cal, graph = make_toolenv()
    cal.responses["create"] = {"ok": False, "error": "transient",
                               "summary": "calendar.create failed: transient"}
    stub.script = [{"actions": [{"task": "calendar.create", "title": "Dinner",
                                 "start": "2026-09-14T19:00:00-03:00", "confirmed": False}]},
                   {"message": "should not be needed"}]
    await _invoke(graph, _upsert("@mary schedule dinner friday 7pm", mid="t1"))
    st = await _invoke(graph, _upsert("sim", from_me=True, mid="t2"))
    body = st.get("reply_body") or ""
    check("[honest] the failure is reported in words", "Google" in body)
    check("[honest] it is NOT the confirmation question again", "Posso agendar" not in body)
    check("[honest] the dead proposal is dropped", st.get("pending_action") is None)

    # --- 7. the backstop: never the same question twice -----------------------------------
    deps, evo, stub, cal, graph = make_toolenv()
    action = {"task": "calendar.create", "title": "Dinner",
              "start": "2026-09-14T19:00:00-03:00", "confirmed": False}
    stub.script = [{"actions": [dict(action)]}, {"actions": [dict(action)]}]
    st1 = await _invoke(graph, _upsert("@mary schedule dinner friday 7pm", mid="r1"))
    first = st1.get("reply_body")
    st2 = await _invoke(graph, _upsert("what about it", from_me=False, mid="r2"))
    check("[no-repeat] the first confirmation is sent", bool(first))
    check("[no-repeat] an identical second one is suppressed", not st2.get("reply_body"))
    check("[no-repeat] and the proposal is still live", bool(st2.get("pending_action")))


# ================= P6 — presence semantics: false/""/[] are INSTRUCTIONS ====================
#
# Optional fields are omitted from `required` rather than wrapped anyOf:[T,null] (the union cap),
# so the handler reads them with .get() — which made `false`, `""` and `[]` indistinguishable
# from "not sent" to a truthiness test. Two layers each had their own rule and disagreed:
# `virtual: false` built an EMPTY patch that silently did nothing, while `attendees: []` built a
# patch that silently removed every guest after a confirmation that named no change at all.

async def presence_checks() -> None:
    print("\nStep-3 P6 — presence semantics + post-condition")
    from app.skills.calendar_format import compose_create, compose_update
    from app.tools.calendar import GoogleCalendarService, changes, provided, resolve_virtual

    # --- the single presence rule ---------------------------------------------------------
    for val in (False, "", [], 0):
        check(f"[provided] {val!r} counts as SENT", provided({"virtual": val}, "virtual"))
    check("[provided] a missing key is absent", not provided({}, "virtual"))
    check("[provided] an explicit null is absent", not provided({"virtual": None}, "virtual"))

    BEFORE = {"title": "Sync", "start": "2026-09-13T12:00:00-03:00",
              "location": "Sala 5", "attendees": ["a@x.com"],
              "meet_link": "https://meet.google.com/abc-defg-hij"}

    # --- the change-set -------------------------------------------------------------------
    def one(action):
        c = changes(action, BEFORE)
        return c[0] if len(c) == 1 else c

    check("[changes] virtual:false is a CLEAR", one({"virtual": False})["kind"] == "clear")
    check("[changes] location:'' is a CLEAR", one({"location": ""})["kind"] == "clear")
    check("[changes] attendees:[] is a CLEAR", one({"attendees": []})["kind"] == "clear")
    check("[changes] a new location is a SET", one({"location": "Rua X"})["kind"] == "set")
    check("[changes] an unchanged value is not a change", changes({"location": "Sala 5"}, BEFORE) == [])
    check("[changes] the same time spelled differently is not a change",
          changes({"start": "2026-09-13T15:00:00+00:00"}, BEFORE) == [])
    check("[changes] virtual:true when a Meet already exists is not a change",
          changes({"virtual": True}, BEFORE) == [])
    check("[changes] an absent field is never a change", changes({"event_id": "E1"}, BEFORE) == [])

    # --- the wire body --------------------------------------------------------------------
    svc = GoogleCalendarService(Settings())
    body, conf = svc._body_from({"virtual": False})
    check("[body] virtual:false sends conferenceData:null", body.get("conferenceData", "MISSING") is None)
    check("[body] ...and asks for the conference intent 'remove'", conf == "remove")
    body, conf = svc._body_from({"virtual": True})
    check("[body] virtual:true still creates a Meet", conf == "create")
    body, _ = svc._body_from({"location": ""})
    check("[body] location:'' clears the location", body.get("location") == "")
    body, _ = svc._body_from({"attendees": []})
    check("[body] attendees:[] clears the guests", body.get("attendees") == [])
    body, _ = svc._body_from({"event_id": "E1"})
    check("[body] a change-less action builds an EMPTY body", body == {})

    # --- the confirmation names every removal ---------------------------------------------
    st = {"session_lang": "pt", "seen_events": {"E1": BEFORE}}
    for name, action, expect in (
        ("the Meet", {"event_id": "E1", "virtual": False}, "Remover chamada de vídeo"),
        ("the location", {"event_id": "E1", "location": ""}, "Remover local"),
        ("the guests", {"event_id": "E1", "attendees": []}, "Remover todos os convidados"),
        ("the title", {"event_id": "E1", "title": ""}, "Remover título"),
    ):
        msg = compose_update({"task": "calendar.update", **action}, st) or ""
        check(f"[confirm] removing {name} is stated in words", expect in msg)
    check("[confirm] a change-less update falls to the model, not a blank ask",
          compose_update({"task": "calendar.update", "event_id": "E1",
                          "location": "Sala 5"}, st) is None)

    # --- a meeting with nowhere to go is a video call --------------------------------------
    # One resolver, read by the body builder AND the confirmation card, so the card can never say
    # "no location" for an event that is being given a Meet link (or the reverse).
    TIMED = {"title": "Sync", "start": "2026-09-14T10:00:00-03:00"}
    check("[where] a timed event with no place defaults to a Meet",
          resolve_virtual(TIMED))
    check("[where] a place named means no Meet",
          not resolve_virtual({**TIMED, "location": "Sala 5"}))
    check("[where] a blank place is still no place",
          resolve_virtual({**TIMED, "location": "   "}))
    check("[where] an explicit virtual:false wins over the default",
          not resolve_virtual({**TIMED, "virtual": False}))
    check("[where] an explicit virtual:true wins over a location",
          resolve_virtual({**TIMED, "location": "Sala 5", "virtual": True}))
    check("[where] an all-day event is not a meeting and gets no Meet",
          not resolve_virtual({"title": "Ana's birthday", "start": "2026-09-14"}))
    check("[where] ...by the flag too, even carrying a datetime",
          not resolve_virtual({**TIMED, "all_day": True}))
    prev_view = {"title": "Sync", "start": "2026-09-13T12:00:00-03:00",
                 "end": "2026-09-13T13:00:00-03:00", "location": "Sala 5"}
    pbody, pconf = svc._body_from({"start": "2026-09-14T10:00:00-03:00"}, existing=prev_view)
    check("[where] a reschedule with no place does NOT grow a Meet",
          pconf is None and "conferenceData" not in pbody)

    async def _created_with(action):
        h = _cal_handler()
        await h.run("create", {**action, "confirmed": True})
        return next(kw for v, kw in h._svc.events().calls if v == "insert")

    r = await _created_with({"title": "Sync", "start": "2026-09-14T10:00:00-03:00"})
    check("[where] create requests the Meet without being asked",
          "conferenceData" in r["body"] and r.get("conferenceDataVersion") == 1)
    r = await _created_with({"title": "Dentist", "start": "2026-09-14T10:00:00-03:00",
                             "virtual": False})
    check("[where] ...and virtual:false books a plain event",
          r["body"].get("conferenceData", "MISSING") is None)
    r = await _created_with({"title": "Sync", "start": "2026-09-14T10:00:00-03:00",
                             "location": "Sala 5"})
    check("[where] ...and a real place is booked as a place",
          r["body"].get("location") == "Sala 5" and "conferenceData" not in r["body"])
    r = await _created_with({"title": "Trip", "start": "2026-09-14", "all_day": True})
    check("[where] ...and a whole day gets no conference call at all",
          "conferenceData" not in r["body"] and not r.get("conferenceDataVersion"))

    card = compose_create({"task": "calendar.create", **TIMED}, {"session_lang": "pt"}) or ""
    check("[where] the confirmation card names the video call it is about to create",
          "Chamada de vídeo" in card or "Video call" in card)
    plain = compose_create({"task": "calendar.create", **TIMED, "virtual": False},
                           {"session_lang": "pt"}) or ""
    check("[where] ...and says nothing of the sort when there is no call",
          "deo" not in plain)

    # --- the post-condition: verify the RESPONSE, not the request -------------------------
    # The live failure: Google returned 200 for the Meet removal with the Meet still attached,
    # and we reported "Alterado".
    def _svc_returning(ev):
        class Req:
            def execute(self_inner): return ev
        class Events:
            def get(self_inner, **kw): return Req()
            def patch(self_inner, **kw): return Req()
        class Fake:
            def events(self_inner): return Events()
        s = GoogleCalendarService(Settings())
        s._svc = Fake()
        return s

    still_meeting = {"id": "E1", "summary": "Sync", "hangoutLink": "https://meet.google.com/x",
                     "start": {"dateTime": "2026-09-13T12:00:00-03:00"},
                     "end": {"dateTime": "2026-09-13T13:00:00-03:00"}}
    r = await _svc_returning(still_meeting).run("update", {"event_id": "E1", "virtual": False})
    check("[verify] a Meet that survived the patch is a FAILURE", not r["ok"])
    check("[verify] ...named as not_applied", r.get("error") == "not_applied")
    check("[verify] ...and says what did not apply", "video call still attached" in r["summary"])

    gone = dict(still_meeting); gone.pop("hangoutLink")
    r = await _svc_returning(gone).run("update", {"event_id": "E1", "virtual": False})
    check("[verify] a Meet that really went is a success", r["ok"])

    r = await _svc_returning(still_meeting).run("update", {"event_id": "E1"})
    check("[verify] an empty patch is refused before Google is called",
          (not r["ok"]) and r.get("error") == "no_change")

    # create: describe what came BACK, never what was asked for
    class InsertOnly:
        def insert(self, **kw):
            class Req:
                def execute(self_inner):
                    return {"id": "E9", "summary": "Sync", "htmlLink": "http://l",
                            "start": kw["body"].get("start"), "end": kw["body"].get("end")}
            return Req()
    class FakeIns:
        def events(self): return InsertOnly()
    s = GoogleCalendarService(Settings()); s._svc = FakeIns()
    r = await s.run("create", {"title": "Sync", "start": "2026-09-14T10:00:00-03:00",
                               "virtual": True})
    check("[verify] a Meet that was never created is NOT called a video call",
          "Video call (Google Meet)" not in r["summary"])
    check("[verify] ...and the miss is stated", "NOT CREATED" in r["summary"].upper())


async def allday_checks() -> None:
    print("\nStep-3 P7 — all-day / multi-day events + guests")
    import json
    from app.config import Settings
    from app.skills import output_schema_for
    from app.skills.base import count_optionals, count_unions
    from app.skills.calendar_format import compose_create, compose_delete, compose_update, fmt_list
    from app.tools.calendar import (GoogleCalendarService, as_day, changes, from_wire_end,
                                    is_date_only, resolve_kind, span_days, to_wire_end, _same_dt)

    # --- 1-2. the schema budget, and the field that paid for it --------------------------
    sch = output_schema_for("calendar")
    # 24 since `hours` on list: the cap itself. The next optional field has to replace one.
    check("[budget] optionals == 24 (the live-verified cap of 24)",
          count_optionals(sch) == 24, detail=f"count={count_optionals(sch)}")
    check("[budget] unions unchanged at 8", count_unions(sch) == 8)
    check("[budget] NO `confirmed` field anywhere — approval is _approved_by",
          "confirmed" not in json.dumps(sch))
    check("[budget] all_day on create AND update",
          all("all_day" in b["properties"]
              for b in sch["properties"]["actions"]["items"]["anyOf"]
              if b["properties"]["task"]["const"] in ("calendar.create", "calendar.update")))
    check("[budget] send_invites on delete, so a cancel can stay quiet",
          any("send_invites" in b["properties"]
              for b in sch["properties"]["actions"]["items"]["anyOf"]
              if b["properties"]["task"]["const"] == "calendar.delete"))

    # --- 4-7. the pure helpers ------------------------------------------------------------
    check("[day] boundary round-trips", from_wire_end(to_wire_end("2026-09-16")) == "2026-09-16")
    check("[day] span is inclusive", span_days("2026-09-14", "2026-09-16") == 3
          and span_days("2026-09-14", "2026-09-14") == 1)
    check("[kind] the flag beats the spelling",
          resolve_kind({"all_day": False, "start": "2026-09-14"}) is False
          and resolve_kind({"all_day": True, "start": "2026-09-14T09:00:00-03:00"}) is True)
    check("[kind] all_day:false is an instruction, not an absence",
          resolve_kind({"all_day": False}, {"all_day": True}) is False)
    check("[kind] with neither, the patched event keeps its kind",
          resolve_kind({"title": "x"}, {"all_day": True}) is True)
    check("[kind] a date and a naive midnight are NOT the same instant",
          not _same_dt("2026-09-14", "2026-09-14T00:00:00"))

    svc = GoogleCalendarService(Settings())

    # --- 6, 8-9. the wire body ------------------------------------------------------------
    b, _ = svc._body_from({"title": "T", "start": "2026-09-14"})
    check("[body] one all-day day -> exclusive end +1, and NO timeZone",
          b["start"] == {"date": "2026-09-14"} and b["end"] == {"date": "2026-09-15"}
          and "timeZone" not in b["start"])
    b, _ = svc._body_from({"title": "T", "start": "2026-09-14", "end": "2026-09-16"})
    check("[body] three days -> end.date 2026-09-17", b["end"] == {"date": "2026-09-17"})
    b, _ = svc._body_from({"all_day": True, "start": "2026-09-14T00:00:00-03:00"})
    check("[body] COERCION: all_day + a datetime is a whole day, not a midnight meeting",
          b["start"] == {"date": "2026-09-14"})

    # --- 13-14. conversions write BOTH sides ----------------------------------------------
    prev_allday = {"all_day": True, "start": "2026-09-14", "end": "2026-09-16"}
    b, _ = svc._body_from({"all_day": False}, existing=prev_allday)
    check("[flip] all-day -> timed writes both sides as dateTime",
          b["start"].get("dateTime") and b["end"].get("dateTime")
          and b["start"].get("date", "MISSING") is None)
    b, _ = svc._body_from({"all_day": True},
                          existing={"all_day": False, "start": "2026-09-14T15:00:00-03:00"})
    check("[flip] timed -> all-day writes both sides as date",
          b["start"].get("date") == "2026-09-14" and b["end"].get("date"))

    # --- patch-merge: a kind flip must NULL the field it replaces -------------------------
    # Google's events.patch merges nested objects, so writing {dateTime} over a stored {date}
    # leaves both set and the API answers 400 "Invalid start time". Caught in production, not
    # by a fake — a stub that just records kwargs cannot model the merge.
    b, _ = svc._body_from({"all_day": False}, existing=prev_allday)
    check("[merge] all-day -> timed nulls the stored `date`",
          b["start"].get("date", "MISSING") is None and b["end"].get("date", "MISSING") is None)
    b, _ = svc._body_from({"all_day": True},
                          existing={"all_day": False, "start": "2026-09-14T15:00:00-03:00"})
    check("[merge] timed -> all-day nulls the stored `dateTime`/`timeZone`",
          b["start"].get("dateTime", "MISSING") is None
          and b["start"].get("timeZone", "MISSING") is None)
    b, _ = svc._body_from({"title": "T", "start": "2026-09-14"})
    check("[merge] a CREATE carries no null keys — nothing to merge with",
          "dateTime" not in b["start"] and "timeZone" not in b["start"])

    # --- 12. THE REGRESSION: moving a trip must not collapse it ---------------------------
    b, _ = svc._body_from({"start": "2026-09-20"}, existing=prev_allday)
    check("[regression] moving a 3-day event keeps 3 days",
          b["start"].get("date") == "2026-09-20" and b["end"].get("date") == "2026-09-23")

    # --- 11. the view hides Google's exclusive end ----------------------------------------
    v = svc._event_view({"id": "E1", "summary": "Trip",
                         "start": {"date": "2026-09-14"}, "end": {"date": "2026-09-17"},
                         "attendees": [{"email": "ana@x.com", "responseStatus": "accepted"}]})
    check("[view] exclusive end reads back as the INCLUSIVE last day", v["end"] == "2026-09-16")
    check("[view] all_day + days surfaced", v["all_day"] is True and v["days"] == 3)
    check("[view] guest response status is carried",
          v["attendee_status"] == {"ana@x.com": "accepted"})

    # --- 10. validation before any API call -----------------------------------------------
    r = await svc.run("create", {"title": "T", "start": "2026-09-16", "end": "2026-09-14"})
    check("[validate] an end before the start is refused, with no service built",
          (not r["ok"]) and r.get("error") == "validation")

    # --- 17-19. guests + invites ----------------------------------------------------------
    calls = []
    class Ev:
        def insert(self, **kw):
            calls.append(("insert", kw))
            class R:
                def execute(s_): return {"id": "E9", "summary": "Offsite", "htmlLink": "http://l",
                                         "start": kw["body"].get("start"),
                                         "end": kw["body"].get("end"),
                                         "attendees": kw["body"].get("attendees") or []}
            return R()
        def get(self, **kw):
            class R:
                def execute(s_): return {"id": "E1", "summary": "Offsite",
                                         "start": {"date": "2026-09-14"},
                                         "end": {"date": "2026-09-17"},
                                         "attendees": [{"email": "ana@x.com"}]}
            return R()
        def delete(self, **kw):
            calls.append(("delete", kw))
            class R:
                def execute(s_): return {}
            return R()
    class FakeSvc:
        def events(self): return Ev()
    g = GoogleCalendarService(Settings()); g._svc = FakeSvc()

    calls.clear()
    r = await g.run("create", {"title": "Offsite", "start": "2026-09-14", "end": "2026-09-16",
                               "attendees": ["ana@x.com", "rafael@x.com"]})
    kw = calls[0][1]
    check("[guests] an all-day create carries BOTH the dates and the guests",
          kw["body"]["start"] == {"date": "2026-09-14"} and len(kw["body"]["attendees"]) == 2)
    check("[guests] and notifies by default", kw["sendUpdates"] == "all")
    check("[guests] the card can tell the truth about it", r["data"]["notified"] is True)

    calls.clear()
    await g.run("create", {"title": "Ferias", "start": "2026-09-14",
                           "attendees": ["ana@x.com"], "send_invites": False})
    check("[guests] send_invites:false suppresses the mail but keeps the guest",
          calls[0][1]["sendUpdates"] == "none" and calls[0][1]["body"]["attendees"])

    calls.clear()
    r = await g.run("delete", {"event_id": "E1", "send_invites": False})
    check("[guests] A QUIET CANCEL is finally possible",
          calls[0][1]["sendUpdates"] == "none")
    check("[guests] ...and the card says nobody was told", r["data"]["notified"] is False)
    calls.clear()
    await g.run("delete", {"event_id": "E1"})
    check("[guests] a plain cancel still notifies everyone", calls[0][1]["sendUpdates"] == "all")

    # --- retry policy: never replay a write that can email guests -------------------------
    check("[retry] a notifying update gets ONE attempt",
          g._attempts_for("update", {}) == 1 and g._attempts_for("delete", {}) == 1)
    check("[retry] a silent one may still be replayed",
          g._attempts_for("update", {"send_invites": False}) > 1)
    check("[retry] create keeps its retries — the idempotency key protects it",
          g._attempts_for("create", {}) > 1)

    # --- 23a. the replacement trap --------------------------------------------------------
    ev = {"title": "Offsite", "start": "2026-09-14", "end": "2026-09-16", "all_day": True,
          "attendees": ["ana@x.com", "rafael@x.com"]}
    msg = compose_update({"task": "calendar.update", "event_id": "E1",
                          "attendees": ["ana@x.com", "carla@x.com"]},
                         {"session_lang": "pt", "seen_events": {"E1": ev}})
    check("[trap] a partial guest list is shown as a REPLACEMENT, not an addition",
          "lista final" in msg)
    check("[trap] ...and names who is being dropped", "rafael@x.com" in msg.split("Removidos")[-1])

    # --- 21, 23b. the cards ---------------------------------------------------------------
    m = compose_create({"task": "calendar.create", "title": "Offsite", "all_day": True,
                        "start": "2026-09-14", "end": "2026-09-16",
                        "attendees": ["ana@x.com"]}, {"session_lang": "pt"})
    check("[card] a multi-day create reads as a span, never '12:00 AM'",
          "Dia inteiro · 3 dias" in m and "12:00" not in m)
    check("[card] ...and warns that the guests will be emailed",
          "convidados serão avisados" in m)
    m2 = compose_create({"task": "calendar.create", "title": "Ferias", "all_day": True,
                         "start": "2026-09-14", "attendees": ["ana@x.com"],
                         "send_invites": False}, {"session_lang": "pt"})
    check("[card] a silent add says so", "não serão avisados" in m2)

    conv = compose_update({"task": "calendar.update", "event_id": "E1", "all_day": True},
                          {"session_lang": "pt", "seen_events": {"E1": {
                              "title": "Revisao", "start": "2026-09-04T15:00:00-03:00",
                              "all_day": False}}})
    check("[card] a conversion is named in words", "dia inteiro" in conv.lower())
    span = compose_update({"task": "calendar.update", "event_id": "E1",
                           "start": "2026-09-14", "end": "2026-09-18"},
                          {"session_lang": "pt", "seen_events": {"E1": ev}})
    check("[card] a start+end change prints ONE when-line, not two contradictory ones",
          span.count("Nova data") + span.count("Novo horário") == 1)

    d = compose_delete({"task": "calendar.delete", "event_id": "E1", "send_invites": False},
                       {"session_lang": "pt", "seen_events": {"E1": ev}})
    check("[card] a quiet cancel is visibly quiet", "não serão avisados" in d)

    # --- 12/16. the agenda ----------------------------------------------------------------
    agenda = fmt_list([{"data": {"items": [
        {"start": "2026-09-14", "end": "2026-09-16", "all_day": True, "days": 3, "title": "Trip"},
        {"start": "2026-09-14T09:00:00-03:00", "title": "Dentista"}]}}],
        {"session_lang": "pt"})
    check("[agenda] a multi-day event shows its span", "3 dias" in agenda)
    check("[agenda] a timed event still shows its hour", "09:00 AM" in agenda)

    # --- what the MODEL reads: candidate lines must distinguish same-named events ---------
    # `execute` appends only a result's `summary` to the conversation, so everything the model
    # needs to pick between two events has to be on this one line. A date-only value through
    # _fmt rendered as "00:00", which made two same-named all-day events byte-identical.
    dupes = [
        {"event_id": "abc123", "title": "Viagem SP", "start": "2026-10-05",
         "end": "2026-10-07", "all_day": True, "days": 3, "attendees": [], "location": None},
        {"event_id": "def456", "title": "Viagem SP", "start": "2026-10-05",
         "end": "2026-10-05", "all_day": True, "days": 1,
         "attendees": ["ana@x.com"], "location": None},
    ]
    rendered = GoogleCalendarService._lines(dupes).split("\n")
    check("[model] an all-day candidate says 'all day', never 00:00",
          "all day" in rendered[1] and "00:00" not in rendered[1], rendered[1][:58])
    check("[model] a multi-day candidate carries its span",
          "3 days" in rendered[0] and "07 Oct" in rendered[0], rendered[0][:58])
    check("[model] TWO SAME-NAMED all-day events are distinguishable",
          rendered[0].split(" [id=")[0] != rendered[1].split(" [id=")[0])
    check("[model] guests still shown, for a further tiebreak", "ana@x.com" in rendered[1])
    timed = GoogleCalendarService._lines([
        {"event_id": "t1", "title": "Call", "start": "2026-10-05T15:00:00-03:00",
         "all_day": False, "attendees": [], "location": "Sala 5"}])
    check("[model] a timed candidate is unchanged", "15:00" in timed and "@ Sala 5" in timed)
    check("[model] the update read-back is span-aware too",
          "all day (3 days)" in GoogleCalendarService._fmt_when(dupes[0]))

    # --- 15. post-conditions --------------------------------------------------------------
    missed = svc._unapplied({"all_day": True, "start": "2026-09-14", "end": "2026-09-16"},
                            {"all_day": True, "start": "2026-09-14", "end": "2026-09-15"}, None)
    check("[verify] a wrong last day is caught", "last day" in missed)
    missed = svc._unapplied({"all_day": True}, {"all_day": False}, None)
    check("[verify] a conversion that did not happen is caught", "all-day setting" in missed)
    missed = svc._unapplied({"attendees": ["b@x.com", "a@x.com"]},
                            {"attendees": ["a@x.com", "b@x.com"]}, None)
    check("[verify] guest ORDER is not a failure (Google reorders them)", missed == [])
    # The live failure: she sent "Ana@x.com", Google stored "ana@x.com", and the update that had
    # worked was reported "not applied"; the card she sent next named Ana as kept AND removed.
    missed = svc._unapplied({"attendees": ["Ana@X.com"]}, {"attendees": ["ana@x.com"]}, None)
    check("[verify] guest CASE is not a failure (Google lower-cases them)", missed == [], missed)
    missed = svc._unapplied({"attendees": ["Ana@X.com"]}, {"attendees": []}, None)
    check("[verify] ...while a guest really missing still is", missed == ["guests"], missed)
    check("[verify] an address differing only in case is no change",
          changes({"attendees": ["Ana@X.com"]}, {"attendees": ["ana@x.com"]}) == [])
    st = {"session_lang": "en", "seen_events": {"E1": {
        "title": "Sync", "start": "2026-09-14T10:00:00-03:00", "end": "2026-09-14T10:45:00-03:00",
        "attendees": ["ana@x.com", "bia@x.com"]}}}
    card = compose_update({"task": "calendar.update", "event_id": "E1",
                           "attendees": ["Ana@X.com"]}, st) or ""
    check("[verify] the card removes only who is really dropped",
          "Removed: bia@x.com" in card and "ana@x.com" not in card.split("Removed")[-1], card)


def message_clock_checks() -> None:
    """Every line carries when it was sent, so a relative date is read from its own day.

    The bug this guards: "almoço amanhã" written on Tuesday and confirmed with "@lisa agendar" on
    Wednesday was booked for Thursday, because the transcript had no times and the prompt said to
    resolve "tomorrow" against the current clock "and against nothing else"."""
    print("\nStep-3 P8 — the message clock")
    from datetime import date, datetime, timedelta, timezone

    from app.prompt import _WEEKDAYS, build_system_prompt, date_legend, now_in
    from app.review.prompt import build_judge_prompt, render_transcript
    from app.skills.calendar_format import compose_create, fmt_date
    from app.whatsapp import build_labeled_transcript, stamp_lines

    tz = "America/Sao_Paulo"

    def ts(y, mo, d, h, mi):  # a São Paulo wall-clock moment as unix seconds (UTC-3, no DST)
        return int(datetime(y, mo, d, h, mi, tzinfo=timezone(timedelta(hours=-3))).timestamp())

    late = ts(2026, 10, 27, 23, 30)   # 02:30 UTC on the 28th
    t = build_labeled_transcript([
        {"text": "almoço amanhã?", "push_name": "Rodolfo", "ts": late},
        {"text": "bora", "from_me": True, "ts": ts(2026, 10, 28, 8, 42)},
        {"text": "@lisa agendar", "from_me": True, "ts": 0},
    ], "Marcelo", tz)
    lines = t.split("\n")
    check("a message at 23:30 in São Paulo sits under the São Paulo day, not UTC's",
          lines[:2] == ["── Tuesday, 27 Oct 2026 ──", "23:30 Rodolfo: almoço amanhã?"],
          detail=repr(lines[:2]))
    check("a divider opens the next local day",
          lines[2:4] == ["── Wednesday, 28 Oct 2026 ──", "08:42 Marcelo: bora"], detail=repr(lines))
    check("a record with no send time is unstamped and stays in the current day",
          lines[4:] == ["Marcelo: @lisa agendar"], detail=repr(lines))
    check("two messages on one day share one divider",
          stamp_lines([(ts(2026, 10, 28, 9, 0), "A: x"), (ts(2026, 10, 28, 9, 5), "B: y")], tz)
          == ["── Wednesday, 28 Oct 2026 ──", "09:00 A: x", "09:05 B: y"])
    check("a junk timestamp does not raise", stamp_lines([("soon", "A: x")], tz) == ["A: x"])

    sp = build_system_prompt("Marcelo", "@lisa", tz_name=tz)
    now, _ = now_in(tz)
    y, tm = now.date() - timedelta(days=1), now.date() + timedelta(days=1)
    check("the prompt names yesterday as now_in sees it",
          f"- {_WEEKDAYS[y.weekday()]}, {y:%Y-%m-%d} (yesterday)" in sp)
    check("the prompt names tomorrow as now_in sees it",
          f"- {_WEEKDAYS[tm.weekday()]}, {tm:%Y-%m-%d} (tomorrow)" in sp)
    # Live on 2026-11-10, "amanhã" agreed on Monday was booked for Wednesday in 11 of 30 runs:
    # "tomorrow from Monday's message, so Tuesday 11 Nov" — the right weekday, the wrong date.
    leg = date_legend(datetime(2026, 11, 10, 19, 55))
    check("yesterday's 'amanhã' is resolved to today's date, in so many words",
          'In a message sent yesterday (Monday, 2026-11-09), "tomorrow" / "amanhã" means TODAY, '
          'Tuesday, 2026-11-10' in leg, leg)
    check("every nearby day carries its own weekday and date",
          "- Tuesday, 2026-11-10 (TODAY)" in leg and "- Friday, 2026-11-13\n" in leg
          and "- Tuesday, 2026-11-03\n" in leg and "- Monday, 2026-11-23" in leg, leg)
    check("a time later today is said to be ahead", "It is 19:55 now" in leg and "still ahead" in leg)
    check("no line that names a date as plain 'Tomorrow is'", "Tomorrow is" not in sp)
    check("the prompt tells her each line carries its send time",
          "Each line starts with the time it was sent" in sp)
    check("the prompt says to ask when the date has already passed",
          "has already passed" in sp and "ask before you act" in sp)

    today = date(2026, 10, 28)
    check("fmt_date: today (pt)", fmt_date("2026-10-28T12:15:00-03:00", "pt", today)
          == "28/out - Quarta (hoje)")
    check("fmt_date: tomorrow (pt)", fmt_date("2026-10-29T12:15:00-03:00", "pt", today)
          == "29/out - Quinta (amanhã)")
    check("fmt_date: yesterday (en)", fmt_date("2026-10-27", "en", today)
          == "27/Oct - Tuesday (yesterday)")
    check("fmt_date: tomorrow (es)", fmt_date("2026-10-29", "es", today)
          == "29/oct - Jueves (mañana)")
    check("fmt_date: no tag two days out", fmt_date("2026-10-30", "pt", today) == "30/out - Sexta")
    check("fmt_date: no tag without a today", fmt_date("2026-10-28", "pt") == "28/out - Quarta")
    card = compose_create({"task": "calendar.create", "title": "Almoço com Rodolfo",
                           "start": "2026-10-29T12:15:00-03:00", "location": "New Dog"},
                          {"session_lang": "pt", "owner_today": "2026-10-28"})
    check("the confirmation says (amanhã) when he meant today",
          "29/out - Quinta (amanhã), 12:15" in (card or ""), detail=repr(card))

    judged = render_transcript([
        {"who": "Rodolfo", "text": "almoço amanhã?", "wa_ts": late},
        {"who": "AI Assistant", "text": "Confirmando", "wa_ts": None},
    ], tz_name=tz)
    check("the judge reads the same stamps Lisa does",
          judged == "── Tuesday, 27 Oct 2026 ──\n23:30 Rodolfo: almoço amanhã?\nAI Assistant: Confirmando",
          detail=repr(judged))
    jp = build_judge_prompt()
    check("the judge resolves a relative date against its own message's day",
          "against the date of the message it appears in" in jp
          and '"amanhã" in a message from yesterday is today' in jp)
    check("the judge files a wrong-day booking as wrong_details",
          "resolved against the wrong day is wrong — that is wrong_details" in jp)


async def quoted_reply_checks() -> None:
    """A WhatsApp reply brings the message it points at, with its sender and send time.

    "@lisa marca" sent as a reply to a lunch proposed yesterday: without this the model saw only
    "@lisa marca", and the proposal itself was often outside the 30-message window."""
    print("\nStep-3 P9 — replies to a text message")
    from datetime import datetime, timedelta, timezone

    sp = timezone(timedelta(hours=-3))
    old_ts = int(datetime(2026, 10, 27, 19, 31, tzinfo=sp).timestamp())
    fill_ts = int(datetime(2026, 10, 28, 8, 0, tzinfo=sp).timestamp())
    history = [{"id": "OLD", "from_me": False, "text": "almoço amanhã?", "push_name": "Rodolfo",
                "ts": old_ts}]
    history += [{"id": f"f{i}", "from_me": i % 2 == 0, "text": f"kkk {i}", "push_name": "Rodolfo",
                 "ts": fill_ts + i} for i in range(35)]

    def reply(text, mid, quoted_id, quoted_text, audio=False):
        quoted = ({"audioMessage": {"seconds": 5}} if audio
                  else {"conversation": quoted_text})
        return {"data": {
            "key": {"remoteJid": OWNER_JID, "fromMe": True, "id": mid},
            "message": {"conversation": text},
            "contextInfo": {"stanzaId": quoted_id, "quotedMessage": quoted},
            "messageTimestamp": fill_ts + 100, "pushName": "Tester",
        }}

    deps, evo, stub, cal, graph = make_toolenv(history=history)
    stub.script = [{"message": "ok"}]
    st = await _invoke(graph, reply("@mary marca", "q1", "OLD", "almoço amanhã?"))
    seen = stub.calls[0]["messages"][-1]
    seen = seen["content"] if isinstance(seen, dict) else getattr(seen, "content", "")
    check("[quote] the quoted message is outside the window",
          "OLD" not in (st.get("context_message_ids") or []))
    check("[quote] the model reads who sent it and when, from the history",
          '[Marcelo is replying to this message from Rodolfo, sent Tuesday, 27 Oct 2026, 19:31: '
          '"almoço amanhã?"]' in seen, detail=repr(seen[-160:]))
    check("[quote] the line comes last, after the message that quotes it",
          seen.rstrip().endswith('"almoço amanhã?"]'))
    check("[quote] it is logged for the judge, under the quoting message",
          any(r.get("who") == "Marcelo (replying to a message)" and "19:31" in (r.get("text") or "")
              for r in deps.trace.transcript))

    deps, evo, stub, cal, graph = make_toolenv(history=history)
    stub.script = [{"message": "ok"}]
    await _invoke(graph, reply("@mary marca", "q2", "GONE", "jantar sexta?"))
    seen = stub.calls[0]["messages"][-1]
    seen = seen["content"] if isinstance(seen, dict) else getattr(seen, "content", "")
    check("[quote] a message the history lost still comes through, marked undated",
          '[Marcelo is replying to an earlier message, sent at a time not known: "jantar sexta?"]'
          in seen, detail=repr(seen[-160:]))

    deps, evo, stub, cal, graph = make_toolenv(history=history)
    stub.script = [{"message": "ok"}]
    await _invoke(graph, reply("@mary marca", "q3", "LISA",
                               "*[Marcelo's AI Assistant]:*\n\nConfirming:\n\nLunch"))
    seen = stub.calls[0]["messages"][-1]
    seen = seen["content"] if isinstance(seen, dict) else getattr(seen, "content", "")
    check("[quote] a reply to her own card adds no line", "is replying to" not in seen)

    deps, evo, stub, cal, graph = make_toolenv(history=history)
    st = await _invoke(graph, reply("@mary marca", "q4", "VOICE", "", audio=True))
    check("[quote] a voice-note reply stays on the audio path",
          st.get("quoted_text_id") is None and st.get("quoted_audio_id") == "VOICE")


async def hours_checks() -> None:
    """On 2026-11-30 he asked what he had "entre 17 e 18hrs ... todos os dias dessa semana". A
    read took one start and one end, so she read the whole week, and the read stopped at ten
    events without saying so: the agenda he got ran from Sunday to Wednesday night, flights and
    hotel included, and said nothing of Thursday onwards."""
    print("\nan hour range across several days, and a long agenda")
    from app.skills import output_schema_for, system_prompt_for
    from app.skills.calendar_format import fmt_list

    def day(n: int, hhmm: str) -> str:
        return f"2026-12-{n:02d}T{hhmm}:00-03:00"

    week = [{"id": "H0", "summary": "Hotel", "start": {"date": "2026-11-29"},
             "end": {"date": "2026-12-05"}}]
    # Two events a day from Monday 30/11 to Saturday 05/12, none of them in the late afternoon...
    for i, n in enumerate((0, 1, 2, 3, 4, 5)):
        d = f"2026-11-30T" if n == 0 else None
        nine = (d + "09:00:00-03:00") if d else day(n, "09:00")
        ten = (d + "10:00:00-03:00") if d else day(n, "10:00")
        noon = (d + "12:00:00-03:00") if d else day(n, "12:00")
        one = (d + "13:00:00-03:00") if d else day(n, "13:00")
        week += [_ev(f"A{i}", f"Manha {i}", nine, ten), _ev(f"B{i}", f"Almoco {i}", noon, one)]
    # ...and three that touch 17:00-18:00: inside it, running into it, and ending as it starts.
    week += [_ev("T1", "Call tarde", day(1, "17:00"), day(1, "17:30")),
             _ev("T2", "Reuniao longa", day(4, "16:30"), day(4, "17:30")),
             _ev("T3", "Acaba as 17", day(3, "16:00"), day(3, "17:00")),
             _ev("T4", "Comeca as 18", day(3, "18:00"), day(3, "19:00"))]
    week.sort(key=lambda e: e["start"].get("dateTime") or e["start"]["date"])
    window = {"time_min": "2026-11-30T00:00:00-03:00", "time_max": "2026-12-06T23:59:59-03:00"}
    st = {"session_lang": "pt"}

    r = await _cal_handler(week).run("list", {**window, "hours": "17:00-18:00"})
    titles = [v["title"] for v in r["data"]["items"]]
    check("[hours] only what falls inside the hours, on any day of the window",
          titles == ["Call tarde", "Reuniao longa"], str(titles))
    check("[hours] an event that runs into the range counts", "Reuniao longa" in titles)
    check("[hours] one that ends as it starts, or starts as it ends, does not",
          "Acaba as 17" not in titles and "Comeca as 18" not in titles)
    check("[hours] a whole-day event does not answer an hour question", "Hotel" not in titles)
    check("[hours] the model reads the same filtered list",
          "Call tarde" in r["summary"] and "Manha" not in r["summary"] and "Hotel" not in r["summary"],
          r["summary"])
    card = fmt_list([r], st)
    check("[hours] and so does he", "Call tarde" in card and "Reuniao longa" in card
          and "Manha" not in card and "Hotel" not in card, card)

    r = await _cal_handler(week).run("list", {**window, "hours": "20:00-21:00"})
    free = fmt_list([r], st)
    check("[hours] nothing in those hours: she says the hours are free, not that the agenda is empty",
          r["data"]["items"] == [] and "20:00" in free and "21:00" in free
          and free != fmt_list([{"data": {"items": []}}], st), free)
    check("[hours] and the model is told the same", "20:00" in r["summary"], r["summary"])
    check("[hours] in each language", all(
        "20:00" in fmt_list([r], {"session_lang": lang}) for lang in ("pt", "en", "es")))

    short = await _cal_handler(week).run("list", {**window, "hours": "17h-18h"})
    check("[hours] the range written shorter is the same range",
          [v["title"] for v in short["data"]["items"]] == titles)
    r = await _cal_handler(week).run("list", {**window, "hours": "17h às 18h"})
    check("[hours] hours she cannot read are not a filter: the whole window comes back",
          len(r["data"]["items"]) == len(week), str(len(r["data"]["items"])))

    r = await _cal_handler(week).run("list", dict(window))
    check("[list] a week read is no longer cut at ten events",
          len(r["data"]["items"]) == len(week) and "Hotel" in fmt_list([r], st)
          and "Almoco 5" in fmt_list([r], st), str(len(r["data"]["items"])))
    check("[list] and a list shown whole says nothing about a cut", not r["data"].get("cut"))

    many = [_ev(f"M{i}", f"Evento {i}", f"2026-12-{1 + i // 4:02d}T{8 + i % 4:02d}:00:00-03:00",
                f"2026-12-{1 + i // 4:02d}T{8 + i % 4:02d}:30:00-03:00") for i in range(70)]
    r = await _cal_handler(many).run("list", dict(window))
    long_card = fmt_list([r], st)
    check("[list] a longer one is cut at fifty, and says so to him and to the model",
          len(r["data"]["items"]) == 50 and r["data"].get("cut") is True
          and long_card != fmt_list([{"data": {"items": r["data"]["items"]}}], st)
          and "50" in long_card.splitlines()[-1] and "50" in r["summary"].splitlines()[-1],
          long_card[-200:])
    r = await _cal_handler(many).run("list", {**window, "hours": "08:00-09:00"})
    check("[hours] the filter runs before the cut", len(r["data"]["items"]) == 18
          and not r["data"].get("cut"), str(len(r["data"]["items"])))

    h = _cal_handler(many)
    r = await h.run("list", {})
    check("[list] what is coming up, with no end named, is still the next ten",
          len(r["data"]["items"]) == 10 and not r["data"].get("cut"))

    sch = output_schema_for("calendar")
    branch = next(b for b in sch["properties"]["actions"]["items"]["anyOf"]
                  if b["properties"]["task"]["const"] == "calendar.list")
    check("[hours] the list action has the field, optional",
          "hours" in branch["properties"] and "hours" not in branch.get("required", []))
    check("[hours] and the instructions say when to send it",
          '"hours"' in system_prompt_for("calendar", Settings()))


async def asked_days_checks() -> None:
    """On 2026-11-30 he asked "e quinta e sexta?". She read both days and showed Thursday's
    events; Friday had none, so it was not on the agenda at all, and the answer read as if she
    had skipped it."""
    print("\nthe days he asked about, when one of them is empty")
    from app.skills.calendar_format import fmt_list

    stay = {"id": "S1", "summary": "Hotel", "start": {"date": "2026-11-30"},
            "end": {"date": "2026-12-04"}}
    thursday = [stay,
                _ev("Q1", "Almoco", "2026-12-03T13:30:00-03:00", "2026-12-03T14:30:00-03:00"),
                _ev("Q2", "Call", "2026-12-03T17:45:00-03:00", "2026-12-03T18:15:00-03:00"),
                _ev("Q3", "Voo", "2026-12-03T22:30:00-03:00", "2026-12-04T06:00:00-03:00")]
    two_days = {"time_min": "2026-12-03T00:00:00-03:00", "time_max": "2026-12-05T00:00:00-03:00"}
    st = {"session_lang": "pt"}

    r = await _cal_handler(thursday).run("list", dict(two_days))
    card = fmt_list([r], st)
    check("[days] the empty day he asked about has its line, saying nothing is booked",
          card.endswith("*04/dez - Sexta*\nNada marcado."), card)
    check("[days] the day with events reads as before",
          "*03/dez - Quinta*\n13:30 - Almoco\n17:45 - Call\n22:30 - Voo" in card, card)
    check("[days] the end of the window is not a day he asked about", "05/dez" not in card, card)
    check("[days] an event that began before the window stays under its own day, first",
          card.startswith("*30/nov - Segunda*"), card)
    check("[days] in each language", all(
        fmt_list([r], {"session_lang": lang}).count("\n\n") == card.count("\n\n")
        and fmt_list([r], {"session_lang": lang}).splitlines()[-1]
        for lang in ("en", "es")))

    late = {"time_min": "2026-12-03T00:00:00-03:00", "time_max": "2026-12-04T23:59:59-03:00"}
    r = await _cal_handler(thursday).run("list", late)
    check("[days] a window that ends on the day's last second covers that day and no more",
          fmt_list([r], st) == card, fmt_list([r], st))

    r = await _cal_handler(thursday).run("list", {"time_min": two_days["time_min"]})
    plain = fmt_list([r], st)
    check("[days] what is coming up, with no end named, lists only days with events",
          "Sexta" not in plain and "Nada marcado" not in plain and "Quinta" in plain, plain)

    r = await _cal_handler([]).run("list", dict(two_days))
    check("[days] nothing at all in the window is still the one empty line",
          fmt_list([r], st) == fmt_list([{"data": {"items": []}}], st))

    month = {"time_min": "2026-12-03T00:00:00-03:00", "time_max": "2026-12-11T00:00:00-03:00"}
    r = await _cal_handler(thursday).run("list", month)
    check("[days] past a week of days, only the days with events", "Nada marcado" not in fmt_list([r], st))
    week = {"time_min": "2026-12-03T00:00:00-03:00", "time_max": "2026-12-10T00:00:00-03:00"}
    r = await _cal_handler(thursday).run("list", week)
    check("[days] a week of days: each of the six empty ones has its line",
          fmt_list([r], st).count("Nada marcado.") == 6, fmt_list([r], st))

    r = await _cal_handler(thursday).run("list", {**two_days, "hours": "17:00-18:00"})
    check("[days] an hour-range read keeps to what is inside the hours",
          "Nada marcado" not in fmt_list([r], st) and "Call" in fmt_list([r], st), fmt_list([r], st))

    many = [_ev(f"M{i}", f"Evento {i}", f"2026-12-03T{i // 4:02d}:{15 * (i % 4):02d}:00-03:00",
                f"2026-12-03T{i // 4:02d}:{15 * (i % 4) + 10:02d}:00-03:00") for i in range(60)]
    r = await _cal_handler(many).run("list", dict(two_days))
    check("[days] a list that was cut does not call the days after the cut empty",
          r["data"].get("cut") is True and "Nada marcado" not in fmt_list([r], st))


async def agenda_detail_checks() -> None:
    """On 2026-12-06, after the week's agenda, he asked for the events' places and their cities.
    The agenda is built in code from hour and title; she never saw the events, answered from the
    agenda, said none had a place and guessed one city for the week. Three had one."""
    print("\na detail the agenda does not show: place, guests")
    from app.skills import system_prompt_for

    sp = " ".join(system_prompt_for("calendar", Settings()).split())
    check("[detail] the instructions say the agenda shows only hour and title",
          "The agenda shows only each event's hour and title" in sp)
    check("[detail] a question about place or guests is a find over the same window, no query",
          "emit `calendar.find` with the same time_min/time_max and no query" in sp)
    check("[detail] an event with no place on its line has none, and she says so",
          "has none on the calendar: say so" in sp)
    check("[detail] she never works out a place from a title or the agenda",
          "Never work out a place or a city from a title or from the agenda" in sp)

    week = [
        _ev("W1", "Reuniao de projeto", "2026-12-07T17:00:00-03:00", "2026-12-07T18:00:00-03:00",
            location="Setor Exemplo Quadra 0, Brasilia - DF"),
        _ev("W2", "Almoco", "2026-12-08T12:30:00-03:00", "2026-12-08T13:30:00-03:00"),
        _ev("W3", "Visita", "2026-12-10T10:00:00-03:00", "2026-12-10T11:00:00-03:00",
            attendees=["ana@example.com"], location="Rua Exemplo 100, Sao Paulo - SP"),
    ]
    window = {"time_min": "2026-12-06T00:00:00-03:00", "time_max": "2026-12-13T00:00:00-03:00"}
    r = await _cal_handler(week).run("list", dict(window))
    check("[detail] the agenda itself is unchanged: no place on it",
          "Brasilia" not in r["summary"] and "Rua Exemplo" not in r["summary"], r["summary"])
    r = await _cal_handler(week).run("find", dict(window))
    lines = r["summary"].splitlines()
    check("[detail] a time-only find gives the whole window, in order",
          [v["event_id"] for v in r["data"]["items"]] == ["W1", "W2", "W3"])
    check("[detail] with the place of each event that has one",
          any("Reuniao de projeto" in ln and "@ Setor Exemplo Quadra 0, Brasilia - DF" in ln
              for ln in lines)
          and any("Visita" in ln and "@ Rua Exemplo 100, Sao Paulo - SP" in ln
                  and "ana@example.com" in ln for ln in lines), r["summary"])
    check("[detail] and none on the line of the event that has none",
          any("Almoco" in ln and "@" not in ln for ln in lines), r["summary"])
    check("[detail] a window that fits is not called cut", "first 25" not in r["summary"])

    many = [_ev(f"N{i}", f"Evento {i}", f"2026-12-07T{i // 4:02d}:{15 * (i % 4):02d}:00-03:00",
                f"2026-12-07T{i // 4:02d}:{15 * (i % 4) + 10:02d}:00-03:00") for i in range(40)]
    r = await _cal_handler(many).run("find", dict(window))
    check("[detail] a window with more events than a find reads says it was cut",
          len(r["data"]["items"]) == 25 and "first 25" in r["summary"], r["summary"][-200:])
    r = await _cal_handler(many).run("find", {"query": "Evento", **window})
    check("[detail] a search by words is as it was", "first 25" not in r["summary"])


def _finish() -> None:
    print(f"\n{_checks['pass']} passed, {_checks['fail']} failed")
    sys.exit(1 if _checks["fail"] else 0)


if __name__ == "__main__":
    unit_checks()
    asyncio.run(router_checks())
    asyncio.run(graph_checks())
    asyncio.run(render_checks())
    asyncio.run(calendar_checks())
    asyncio.run(confirmation_checks())
    asyncio.run(presence_checks())
    asyncio.run(allday_checks())
    message_clock_checks()
    asyncio.run(quoted_reply_checks())
    asyncio.run(hours_checks())
    asyncio.run(asked_days_checks())
    asyncio.run(agenda_detail_checks())
    _finish()
