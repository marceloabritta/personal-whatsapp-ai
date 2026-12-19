"""End-to-end verification for booking: "@lisa acha um horário pra mim e o Felipe".

Drives the REAL compiled graph with an in-memory checkpointer, a fake Evolution, the real calendar
and booking handlers over a fake Google, and a scripted reasoner. No network, no Postgres, no
Anthropic key. The scripted model stands in for her choices; what is under test is everything code
does around them: routing, the look and what is kept of it, the hard checks on an offer, the leak
guard, the offer message, the booking record and the dispatcher hold, the relevance gate, when his
tag covers a booking and when it takes his card, the description on the event, the reasoning log
and its outcomes, the sweeper and his note, and BOOKING_ENABLED=false as the pre-feature build.

    cd "Lisa flow" && .venv/bin/python tests/run_booking.py
Exits non-zero if any check fails."""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from langgraph.checkpoint.memory import MemorySaver  # noqa: E402

from app.booking.features import slot_features  # noqa: E402
from app.booking.hold import NoHold  # noqa: E402
from app.booking.runtime import expiry_note, owner_note_sender  # noqa: E402
from app.booking.store import Bookings  # noqa: E402
from app.config import Settings  # noqa: E402
from app.deps import Deps  # noqa: E402
from app.echoes import InMemoryEchoes  # noqa: E402
from app.graph import build_graph  # noqa: E402
from app.sessions import InMemorySessions  # noqa: E402
from app.skills import (  # noqa: E402
    SKILLS, confirm_policies, count_optionals, count_unions, output_schema_for, render_policies,
    resolve_gates, routable, system_prompt_for,
)
from app.skills.booking import (  # noqa: E402
    booking_matcher, delegation_refused, leaks, offer_problems,
)
from app.skills.router import route_domain  # noqa: E402
from app.state import APPROVED_BY, OWNER_YES  # noqa: E402
from app.threads import make_thread_id  # noqa: E402
from app.tools.booking import BookingService  # noqa: E402
from app.tools.calendar import GoogleCalendarService  # noqa: E402
from app.trace import build_trace  # noqa: E402
from run_busy import FakeGoogle  # noqa: E402
from run_step3 import FakeEvolution, StubReasoner  # noqa: E402

TZ = ZoneInfo("America/Sao_Paulo")
NOW = datetime.now(TZ)
CHAT = "5512900000500@s.whatsapp.net"
LID = "80000000000500@lid"
OWNER_JID = "5511900000001@s.whatsapp.net"
SECRET = "Almoço com a Bia Secreta"
PLACE = "Rua Oculta 77, Pinheiros"
FELIPE = "felipe@acme-teste.com"

_checks = {"pass": 0, "fail": 0}


def check(name: str, cond: bool, detail: str = "") -> None:
    tail = f"  ({detail})" if detail and not cond else ""
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}{tail}")
    _checks["pass" if cond else "fail"] += 1


def _monday() -> datetime:
    """A Monday at least four days ahead, so nothing under test is in the past or today."""
    d = (NOW + timedelta(days=4)).date()
    while d.weekday() != 0:
        d += timedelta(days=1)
    return datetime(d.year, d.month, d.day, tzinfo=TZ)


MON = _monday()


def at(day: int, h: int, m: int = 0) -> str:
    """ISO on his clock: `day` 0 is the Monday, 5 the Saturday."""
    return (MON + timedelta(days=day, hours=h, minutes=m)).isoformat()


def g_event(eid: str, start: str, end: str, title: str, *, location=None, meet=False) -> dict:
    e = {"id": eid, "summary": title, "status": "confirmed",
         "start": {"dateTime": start}, "end": {"dateTime": end}}
    if location:
        e["location"] = location
    if meet:
        e["hangoutLink"] = "https://meet.google.com/abc-defg-hij"
    return e


def calendar_items() -> list:
    return [
        g_event("e1", at(0, 12), at(0, 13), SECRET, location=PLACE),
        g_event("e2", at(1, 10), at(1, 11), "Board Canary", meet=True),
    ]


SLOTS = [
    {"start": at(0, 15), "end": at(0, 15, 45), "weekday": "Monday", "why": "free afternoon"},
    {"start": at(1, 14), "end": at(1, 14, 45), "weekday": "Tuesday", "why": "after the call, room to breathe"},
    {"start": at(2, 10), "end": at(2, 10, 45), "weekday": "Wednesday", "why": "free morning"},
]
PASSED = [{"start": at(0, 13), "why": "right after an in-person lunch across town"}]


def look_action() -> dict:
    return {"task": "booking.look", "time_min": at(0, 0), "time_max": at(4, 23, 59)}


def offer_action(slots=None, fmt="ask") -> dict:
    return {"task": "booking.offer", "slots": slots or SLOTS, "passed_over": PASSED,
            "format": fmt, "minutes": 45, "counterpart_timezone": "America/Sao_Paulo"}


def book_action(start=None, end=None, *, ask_owner=False, attendees=None, weekday=None) -> dict:
    return {"task": "booking.book", "title": "Marcelo & Felipe", "start": start or SLOTS[1]["start"],
            "end": end or SLOTS[1]["end"], "weekday": weekday or "Tuesday",
            "timezone": "America/Sao_Paulo", "format": "call",
            "attendees": [FELIPE] if attendees is None else attendees,
            "description": "Conversa sobre a parceria.\nAgendado pela assistente do Marcelo via WhatsApp.",
            "why": "he picked it", "ask_owner": ask_owner}


# ============================ the harness ================================================

class GateStub(StubReasoner):
    """The scripted model, plus the relevance gate's verdicts (one per gated message)."""

    def __init__(self) -> None:
        super().__init__(classify_domain="web")
        self.gate: list = []
        self.gate_calls: list = []

    async def classify(self, *, system, messages, schema, max_tokens=32, effort="low", model=None):
        if "about_booking" in schema.get("properties", {}):
            self.gate_calls.append({"model": model, "text": messages[-1]["content"]})
            return {"about_booking": self.gate.pop(0) if self.gate else "no", "why": "scripted"}
        return {"domain": self._classify_domain}


def settings(**over) -> Settings:
    base = dict(evolution_apikey="x", booking_enabled=True, busy_check_enabled=True,
                owner_jid=OWNER_JID, owner_name="Marcelo", mary_trigger_tag="@lisa")
    base.update(over)
    return Settings(**base)


class World:
    def __init__(self, *, history=None, clock=None, **over) -> None:
        self.s = settings(**over)
        cal = GoogleCalendarService(self.s)
        cal._svc = FakeGoogle(calendar_items())
        self.google = cal._svc
        self.hold = NoHold()
        self.bookings = Bookings(self.s, hold=self.hold, clock=clock or (lambda: NOW.timestamp()))
        tool = BookingService(self.s)
        tool.calendar, tool.bookings = cal, self.bookings
        self.evo = FakeEvolution(history if history is not None else [
            {"id": "h1", "from_me": False, "text": "Bora conversar sobre a parceria!",
             "push_name": "Felipe Teste", "ts": int(NOW.timestamp()) - 600}])
        self.stub = GateStub()
        self.sessions = InMemorySessions(ttl=60)
        self.deps = Deps(settings=self.s, evolution=self.evo, sessions=self.sessions,
                         echoes=InMemoryEchoes(ttl=3600), trace=build_trace(), reasoner=self.stub,
                         redis=None, tools={"calendar": cal, "booking": tool},
                         confirm_policies=confirm_policies(), render_policies=render_policies(),
                         resolve_gates=resolve_gates(), bookings=self.bookings)
        self.graph = build_graph(self.deps, MemorySaver())
        self.n = 0

    async def say(self, text: str, *, mine: bool = True, jid: str = CHAT) -> dict:
        self.n += 1
        raw = {"data": {"key": {"remoteJid": jid, "fromMe": mine, "id": f"m{self.n}"},
                        "message": {"conversation": text},
                        "messageTimestamp": int(NOW.timestamp()),
                        "pushName": "Marcelo" if mine else "Felipe Teste"}}
        config = {"configurable": {"thread_id": make_thread_id("secretaria", jid)}}
        return await self.graph.ainvoke({"raw": raw}, config=config)

    def last(self) -> str:
        return self.evo.sent[-1][1] if self.evo.sent else ""

    def inserts(self) -> list:
        return [kw for v, kw in self.google._events.calls if v == "insert"]

    async def offered(self, *, fmt="ask") -> dict:
        """His tag, her look and her offer: the opening every flow below starts from."""
        self.stub.script = [{"actions": [look_action()], "lang": "pt"},
                            {"actions": [offer_action(fmt=fmt)], "state": "awaiting_answer",
                             "lang": "pt"}]
        return await self.say("@lisa acha um horário pra mim e o Felipe conversarmos semana que vem")


# ============================ unit checks ================================================

def unit_checks() -> None:
    print("\nRouting: only the ask to FIND a time is booking")
    for text in ("@lisa acha um horário pra mim e o Felipe", "@lisa find a time for me and Ana to talk",
                 "@lisa sugere uns horários pro Rafa", "@lisa busca un horario con Juan",
                 "@lisa vê quando ele pode"):
        check(f"yes: {text!r}", booking_matcher(text) == "yes")
    for text in ("@lisa marca reunião amanhã 15h", "@lisa qual o email do Felipe?",
                 "@lisa que horas são?", "o horário do jogo"):
        check(f"no: {text!r}", booking_matcher(text) == "no")

    print("\nThe hard lines on an offer")
    s = settings()
    agenda = {"from": at(0, 0), "to": at(4, 23, 59), "tz": "America/Sao_Paulo", "events": [
        {"start": at(0, 12), "end": at(0, 13), "all_day": False, "title": SECRET,
         "location": PLACE, "video": False, "busy": True}]}
    state = {"booking_agenda": agenda}
    check("a good offer has no problems", offer_problems(offer_action(), state, s, NOW) == [])
    bad = offer_problems(offer_action([{**SLOTS[0], "start": at(0, 12, 30), "end": at(0, 13, 15)}]),
                         state, s, NOW)
    check("a time over something already there is refused", any("overlaps" in p for p in bad), str(bad))
    check("...and the note gives only times, never the title", not any(SECRET in p for p in bad))
    out = offer_problems(offer_action([{**SLOTS[0], "start": at(7, 10), "end": at(7, 10, 45)}]),
                         state, s, NOW)
    check("a time on a day she did not read is refused", any("outside the days" in p for p in out))
    past = (NOW - timedelta(hours=2)).replace(microsecond=0)
    out = offer_problems(offer_action([{**SLOTS[0], "start": past.isoformat(),
                                        "end": (past + timedelta(minutes=45)).isoformat()}]),
                         {"booking_agenda": {**agenda, "from": (past - timedelta(days=1)).isoformat()}},
                         s, NOW)
    check("a time already past is refused", any("passed" in p for p in out), str(out))
    out = offer_problems(offer_action([{**SLOTS[0], "start": at(0, 15).replace("-03:00", "-05:00"),
                                        "end": at(0, 15, 45).replace("-03:00", "-05:00")}]),
                         state, s, NOW)
    check("a time not on his clock is refused", any("his clock" in p for p in out), str(out))
    check("four times are refused",
          any("three" in p for p in offer_problems(offer_action(SLOTS + [
              {"start": at(3, 10), "end": at(3, 10, 45), "weekday": "Thursday", "why": "x"}]),
              state, s, NOW)))
    check("no look, no offer", "look" in offer_problems(offer_action(), {}, s, NOW)[0])
    out = offer_problems({**offer_action(), "minutes": 30}, state, s, NOW)
    check("a length that disagrees with the times is refused", any("minutes" in p for p in out))

    print("\nThe leak guard")
    st = {"booking_agenda": agenda, "turn_text": "Felipe: bora!", "messages": []}
    check("her message naming his lunch is caught",
          leaks("Ele está no Almoço com a Bia Secreta, depois pode", st, "Marcelo") == [SECRET])
    check("...and the place", leaks("Ele vai estar na Rua Oculta 77 antes", st, "Marcelo") != [])
    check("a plain word that is also a title is not a leak",
          leaks("Depois do almoço fica melhor?", {**st, "booking_agenda": {"events": [
              {"title": "Almoço", "start": at(0, 12), "end": at(0, 13)}]}}, "Marcelo") == [])
    said = {**st, "turn_text": f"Felipe: te vejo no {SECRET} então"}
    check("what someone in the chat already said is theirs to repeat",
          leaks(f"Combinado, depois do {SECRET}", said, "Marcelo") == [])
    obs = {**st, "messages": [{"role": "user", "content": f"[booking.look result] ... \"{SECRET}\""}]}
    check("the look's own result does not count as said", leaks(f"no {SECRET}", obs, "Marcelo") != [])
    check("his chat with himself is not guarded",
          leaks(f"Você tem {SECRET}", {**st, "is_self_chat": True}, "Marcelo") == [])

    print("\nWhen his tag covers the booking")
    thread = {"thread_id": "t1", "status": "offered", "slots": [
        {"n": i + 1, "start": x["start"], "end": x["end"]} for i, x in enumerate(SLOTS)]}
    base = {"booking_thread": thread, "booking_agenda": {**agenda, "to": at(6, 23, 59)},
            "turn_text": f"Felipe: pode ser a 2, meu email é {FELIPE}", "messages": []}
    check("a time she offered, a guest who wrote his address here: covered",
          delegation_refused(book_action(), base, s) is None)
    free = book_action(at(3, 16), at(3, 16, 45), weekday="Thursday")
    check("a time they proposed, free in what she read: covered",
          delegation_refused(free, base, s) is None)
    check("her own doubt: his card", delegation_refused(book_action(ask_owner=True), base, s) == "she_asked")
    check("a weekend she did not offer: his card",
          delegation_refused(book_action(at(5, 10), at(5, 10, 45), weekday="Saturday"), base, s)
          == "weekend")
    check("a time over something already there: his card",
          delegation_refused(book_action(at(0, 12, 15), at(0, 13), weekday="Monday"), base, s) == "busy")
    check("a day she did not read: his card",
          delegation_refused(book_action(at(9, 10), at(9, 10, 45)), base, s) == "outside_look")
    check("a guest nobody here mentioned: his card",
          delegation_refused(book_action(attendees=[FELIPE, "outro@x.com"]), base, s) == "other_guest")
    check("a guest from the address book who is in this chat: covered",
          delegation_refused(book_action(attendees=["ana@x.com"]),
                             {**base, "seen_contacts": {"ana@x.com": {"chat_name": "Ana"}}}, s) is None)
    check("no booking open: his card", delegation_refused(book_action(), {**base, "booking_thread": None}, s)
          == "no_booking")
    check("BOOKING_DELEGATED=false: always his card",
          delegation_refused(book_action(), base, settings(booking_delegated=False)) == "delegation_off")

    print("\nFacts logged beside each choice")
    f = slot_features(at(0, 13, 30), at(0, 14, 15), agenda, home_tz="America/Sao_Paulo", now=NOW)
    check("the gap after an in-person event, and its kind",
          f.get("gap_before_min") == 30 and f.get("prev_kind") == "in_person", str(f))
    check("hour, weekday, how full the day is",
          f.get("hour") == 13.5 and f.get("weekday") == 0 and f.get("day_events") == 1, str(f))
    f2 = slot_features(at(0, 15), at(0, 15, 45), agenda, home_tz="America/Sao_Paulo",
                       counterpart_tz="America/New_York")
    check("their hour, when they are on another clock", "their_hour" in f2, str(f2))

    print("\nSchemas and the switch")
    on, off = settings(), settings(booking_enabled=False)
    sc = output_schema_for("booking", settings=on)
    check("booking's schema is inside both caps",
          count_unions(sc) <= 16 and count_optionals(sc) <= 24,
          f"{count_unions(sc)} unions / {count_optionals(sc)} optionals")
    check("the calendar's schema is unchanged by it",
          output_schema_for("calendar", settings=on) == output_schema_for("calendar", settings=off))
    check("off: booking cannot be routed to", "booking" not in routable({}, SKILLS, off)
          and "booking" in routable({}, SKILLS, on))
    on_c = settings(contacts_enabled=True, contacts_crud_enabled=True, google_contacts_refresh_token="x")
    off_c = settings(booking_enabled=False, contacts_enabled=True, contacts_crud_enabled=True,
                     google_contacts_refresh_token="x")
    check("off: the contacts skill cannot hand back to it",
          "booking" not in str(output_schema_for("contacts", settings=off_c))
          and "booking" in str(output_schema_for("contacts", settings=on_c)))
    check("off: setup has no booking-notes verb",
          "set_booking_notes" not in str(output_schema_for("setup", settings=settings(
              booking_enabled=False, presets_enabled=True)))
          and "set_booking_notes" in str(output_schema_for("setup", settings=settings(
              presets_enabled=True))))
    prompt = str(system_prompt_for("booking", on))
    check("the prompt renders with its numbers filled in",
          "next 7 days" in prompt and "At most 14 days" in prompt and "{" not in prompt.split("Booking —")[1][:3000])


async def store_checks() -> None:
    print("\nThe booking record and the hold")
    clock = {"t": NOW.timestamp()}
    s = settings()
    hold = NoHold()
    b = Bookings(s, hold=hold, clock=lambda: clock["t"])
    chat = {"jid": CHAT, "alt_jid": LID, "key": "5512900000500", "alt_key": "80000000000500",
            "kind": "contact"}
    slots = [{**x, "features": {}} for x in SLOTS]
    t = await b.offer(chat=chat, slots=slots, passed_over=[{**PASSED[0], "end": at(0, 13, 45)}],
                      minutes=45, fmt="ask", counterpart_tz=None, by="owner", loop_id="L1",
                      called_for="@lisa acha um horário", lang="pt", counterpart="Felipe", look=None)
    check("open under both of the chat's ids",
          b.open_for("5512900000500") is not None and b.open_for("80000000000500") is not None)
    limit = NOW.timestamp() + 72 * 3600
    last_start = datetime.fromisoformat(SLOTS[-1]["start"]).timestamp()
    check("it waits until the last offered time starts, or 72 h, whichever is first",
          abs(t["expires_at"] - min(limit, last_start)) < 1)
    check("the dispatcher holds both ids for that long",
          hold.calls and hold.calls[-1][0] == "hold" and set(hold.calls[-1][1]) == {CHAT, LID}
          and abs(hold.calls[-1][2] - (t["expires_at"] - NOW.timestamp())) < 2)
    check("three offered and one passed over are logged, with why",
          [r["kind"] for r in b.decisions] == ["offered"] * 3 + ["passed_over"]
          and all(r["why"] for r in b.decisions))
    t2 = await b.offer(chat=chat, slots=slots[:2], passed_over=[], minutes=45, fmt="call",
                       counterpart_tz=None, by="other", loop_id="L2", called_for=None, lang="pt",
                       counterpart=None, look=None)
    check("a second round is the same booking", t2["thread_id"] == t["thread_id"] and t2["round"] == 2)
    first = [r for r in b.decisions if r["round"] == 1 and r["kind"] == "offered"]
    check("...and the first round's times are marked turned down, by whom",
          all(r["outcome"] == "turned_down" and r["outcome_by"] == "other" for r in first))
    check("...and it remembers both loops", t2["loop_ids"] == ["L1", "L2"])
    await b.booked(t["thread_id"], start=SLOTS[1]["start"], end=SLOTS[1]["end"], event_id="E9",
                   why="picked", features={}, by="other", delegated=True)
    second = [r for r in b.decisions if r["round"] == 2 and r["kind"] == "offered"]
    check("booked: the picked time and the one not picked",
          [r["outcome"] for r in second] == ["not_picked", "picked"], str([r["outcome"] for r in second]))
    check("closed, the chat let go", b.open_for("5512900000500") is None
          and hold.calls[-1][0] == "release")

    t3 = await b.offer(chat=chat, slots=slots, passed_over=[], minutes=45, fmt="ask",
                       counterpart_tz=None, by="owner", loop_id="L3", called_for="x", lang="pt",
                       counterpart="Felipe", look=None)
    await b.booked(t3["thread_id"], start=at(3, 16), end=at(3, 16, 45), event_id="E10",
                   why="they asked for Thursday", features={"hour": 16}, by="other", delegated=True)
    other = [r for r in b.decisions if r["thread_id"] == t3["thread_id"] and r["kind"] == "booked"]
    check("a time she did not offer is logged as booked_other, with her why",
          len(other) == 1 and other[0]["outcome"] == "booked_other" and other[0]["why"])

    told: list = []
    b.on_expired = lambda th: told.append(th) or asyncio.sleep(0)
    t4 = await b.offer(chat=chat, slots=slots, passed_over=[], minutes=45, fmt="ask",
                       counterpart_tz=None, by="owner", loop_id="L4", called_for="x", lang="pt",
                       counterpart="Felipe", look=None)
    await b.sweep_once()
    check("before its time, the sweep only holds the chat again",
          b.open_for("5512900000500") is not None and not told and hold.calls[-1][0] == "hold")
    clock["t"] = t4["expires_at"] + 1
    check("past its time it is not open, even before the sweep", b.open_for("5512900000500") is None)
    await b.sweep_once()
    check("the sweep closes it as expired and tells him once",
          len(told) == 1 and b.get(t4["thread_id"])["status"] == "expired")
    rows = [r for r in b.decisions if r["thread_id"] == t4["thread_id"]]
    check("...its times marked expired", rows and all(r["outcome"] == "expired" for r in rows))
    await b.sweep_once()
    check("...and only once", len(told) == 1)

    text, lang = expiry_note({**t4, "counterpart": "Felipe"}, s)
    check("his note names who did not answer, in the booking's language",
          lang == "pt" and "Felipe" in text and "encerrei" in text, text)

    sent: list = []

    class Evo:
        async def send_text(self, number, text):
            sent.append((number, text))
            return "x1"

    deps = type("D", (), {"settings": s, "evolution": Evo(), "echoes": InMemoryEchoes(ttl=60)})()
    await owner_note_sender(deps)({**t4, "counterpart": "Felipe"})
    check("it goes to his chat with himself, framed as hers",
          sent and sent[0][0] == "5511900000001" and "[Assistente IA do Marcelo]" in sent[0][1].split("\n")[0]
          and deps.echoes.is_ours(OWNER_JID, "x1"), str(sent))


# ============================ the flows through the graph =================================

async def flow_checks() -> None:
    print("\nHis tag: she looks, then offers")
    w = World()
    out = await w.offered()
    check("routed to booking by the matcher", out.get("domain") == "booking")
    first = w.stub.calls[0]["system"]
    check("her prompt is the booking prompt, with the chat line and the length",
          "Booking —" in first and "standard meeting length: 45" in first and "one-to-one" in first)
    second = w.stub.calls[1]["messages"]
    agenda_seen = "\n".join(m["content"] for m in second if isinstance(m.get("content"), str))
    check("the look showed her his calendar, titles and places included",
          SECRET in agenda_seen and "in person, at Rua Oculta 77" in agenda_seen and "(call)" in agenda_seen)
    check("...every day of the range, the empty ones too", "nothing booked" in agenda_seen)
    rec = [r for r in out.get("action_results") or [] if r.get("task") == "booking.look"]
    check("the log keeps only that the look ran", rec and rec[0]["summary"] == "booking.look ran"
          and "state" not in (rec[0].get("data") or {}))
    offer = w.last()
    check("the offer went out: hello by name, the length, three numbered times",
          "[Assistente IA do Marcelo]" in offer.split("\n")[0] and "Oi, Felipe!" in offer and "(45 min)" in offer
          and "1. " in offer and "2. " in offer and "3. " in offer, offer)
    check("...with the format asked, since nobody said", "Google Meet ou presencial" in offer)
    check("...and nothing from his calendar", SECRET not in offer and "Rua Oculta" not in offer)
    thread = w.bookings.open_for("5512900000500")
    check("the booking is open, with her three times", thread and len(thread["slots"]) == 3)
    check("the chat is held at the dispatcher", w.hold.calls and w.hold.calls[-1][0] == "hold")
    logged = [r for r in w.bookings.decisions if r["thread_id"] == thread["thread_id"]]
    check("her reasons are logged with the facts beside them",
          len(logged) == 4 and all(r["why"] for r in logged)
          and logged[3]["features"].get("prev_kind") == "in_person")

    print("\nWhile she waits: only what is about the booking wakes her")
    calls = len(w.stub.calls)
    w.sessions.close(CHAT)  # the conversational window is long gone
    w.stub.gate = ["no"]
    out = await w.say("Viu o jogo ontem?", mine=False)
    check("the gate read it, with the cheap model", w.stub.gate_calls
          and w.stub.gate_calls[-1]["model"] == w.s.booking_gate_model)
    check("off the subject: no model call, nothing said",
          len(w.stub.calls) == calls and w.last() == offer and out.get("booking_route") == "hold")
    check("...and the record says why", (out.get("booking_heard") or {}).get("verdict") == "no")
    w.stub.gate = ["unsure"]
    await w.say("haha", mine=False)
    check("unsure is silence too", len(w.stub.calls) == calls)
    w.stub.gate = ["no"]
    await w.say("depois te mando o contrato", mine=True)
    check("his own off-subject message as well", len(w.stub.calls) == calls)

    print("\nFelipe picks a time: booked on his tag, no card")
    w.stub.gate = ["yes"]
    w.stub.script = [{"actions": [book_action()], "state": "close", "lang": "pt"}]
    out = await w.say(f"Pode ser a 2, por meet. Meu email é {FELIPE}", mine=False)
    check("routed to booking on the gate's yes", out.get("domain") == "booking")
    ins = w.inserts()
    check("one event written to his calendar", len(ins) == 1)
    body = ins[0]["body"] if ins else {}
    check("...at the time she offered, with a Meet and Felipe invited",
          body.get("start", {}).get("dateTime") == SLOTS[1]["start"] and body.get("conferenceData")
          and body.get("attendees") == [{"email": FELIPE}], str(body)[:300])
    check("...with the description for the invite",
          "parceria" in (body.get("description") or "") and "WhatsApp" in body.get("description", ""))
    done = w.last()
    check("the chat reads it booked, and who was invited",
          "Pronto, está marcado" in done and FELIPE in done and "http://cal" not in done, done)
    check("the booking is closed and the chat let go",
          w.bookings.open_for("5512900000500") is None and w.hold.calls[-1][0] == "release")
    rows = [r for r in w.bookings.decisions if r["kind"] == "offered"]
    check("outcomes: the second picked, the others not",
          [r["outcome"] for r in rows] == ["not_picked", "picked", "not_picked"],
          str([r["outcome"] for r in rows]))
    check("a busy look was made just before writing (no card was seen)",
          any(v == "list" and kw.get("fields") and "summary" not in kw["fields"]
              for v, kw in w.google._events.calls))

    print("\nHer doubt: his card, and only his yes books it")
    w = World()
    await w.offered()
    w.stub.gate = ["yes"]
    w.stub.script = [{"actions": [book_action(ask_owner=True)], "lang": "pt"}]
    await w.say(f"Pode ser a 2. {FELIPE}", mine=False)
    card = w.last()
    check("no event yet; a card in the chat with the description on it",
          not w.inserts() and "Confirmando" in card and "Descrição" in card and "parceria" in card, card)
    await w.say("sim", mine=False)
    check("Felipe's yes does not book it", not w.inserts())
    await w.say("sim", mine=True)
    check("his yes does", len(w.inserts()) == 1 and "marcado" in w.last())

    print("\nA weekend they proposed: his card")
    w = World()
    await w.offered()
    w.stub.gate = ["yes"]
    w.stub.script = [{"actions": [book_action(at(5, 10), at(5, 10, 45), weekday="Saturday")],
                      "lang": "pt"}]
    await w.say(f"Sábado 10h? {FELIPE}", mine=False)
    check("no event, a card for him", not w.inserts() and "Posso agendar" in w.last(), w.last())

    print("\nTaken since she offered it: not booked, she offers again")
    w = World()
    await w.offered()
    w.google._events.items.append(g_event("e3", at(1, 14), at(1, 15), "Outra coisa"))
    w.stub.gate = ["yes"]
    w.stub.script = [{"actions": [book_action()], "lang": "pt"},
                     {"message": "Esse horário não está mais livre. Que tal a 1 ou a 3?",
                      "state": "awaiting_answer", "lang": "pt"}]
    await w.say(f"A 2! {FELIPE}", mine=False)
    check("nothing written", not w.inserts())
    told = w.stub.calls[-1]["messages"][-1]["content"]
    check("she was told it is no longer free, without what took it",
          "no longer free" in told and "Outra coisa" not in told, told[:200])
    check("her answer went out", "não está mais livre" in w.last())
    check("the booking stays open", w.bookings.open_for("5512900000500") is not None)

    print("\nThe leak guard sends her back")
    w = World()
    await w.offered()
    w.stub.gate = ["yes"]
    w.stub.script = [{"message": f"Na segunda ele tem {SECRET}, mas a 1 está livre.",
                      "state": "awaiting_answer", "lang": "pt"},
                     {"message": "A 1 continua livre, pode ser?", "state": "awaiting_answer",
                      "lang": "pt"}]
    await w.say("Segunda serve? Por que não meio-dia?", mine=False)
    check("the message with his lunch was never sent", all(SECRET not in t for _, t in w.evo.sent))
    check("the corrected one was", "continua livre" in w.last())
    note = w.stub.calls[-1]["messages"][-1]["content"]
    check("she was told what she named", "System check" in note and SECRET in note)

    print("\nAn offer that breaks a hard line is sent back")
    w = World()
    w.stub.script = [{"actions": [look_action()], "lang": "pt"},
                     {"actions": [offer_action([{**SLOTS[0], "start": at(0, 12, 30),
                                                "end": at(0, 13, 15)}] + SLOTS[1:])],
                      "lang": "pt"},
                     {"actions": [offer_action()], "state": "awaiting_answer", "lang": "pt"}]
    await w.say("@lisa acha um horário pra mim e o Felipe")
    check("the overlapping offer never reached the chat",
          len(w.evo.sent) == 1 and "1. " in w.last())
    check("the one that went out is the corrected one",
          w.bookings.open_for("5512900000500")["slots"][0]["start"] == SLOTS[0]["start"])

    print("\nHe calls it off")
    w = World()
    await w.offered()
    w.stub.gate = ["yes"]
    w.stub.script = [{"actions": [{"task": "booking.drop", "reason": "he will arrange it himself"}],
                      "message": "Combinado, deixo com você.", "state": "close", "lang": "pt"}]
    await w.say("deixa, Lisa, eu marco com ele", mine=True)
    check("dropped: closed, let go, her one line said",
          w.bookings.open_for("5512900000500") is None and w.hold.calls[-1][0] == "release"
          and "deixo com você" in w.last(), w.last())
    rows = [r for r in w.bookings.decisions if r["kind"] == "offered"]
    check("...its times marked dropped", rows and all(r["outcome"] == "dropped" for r in rows))

    print("\nA cancel with no booking open is not a cancel")
    # Once booked, the booking is closed: "@lisa cancelar" that lands here has nothing to let go,
    # and the event is still on his calendar. Her "cancelei" line must never go out on that.
    w = World()
    w.stub._classify_domain = "booking"
    w.stub.script = [{"actions": [{"task": "booking.drop", "reason": "he asked to cancel"}],
                      "message": "Combinado, cancelei a reunião de segunda com o Felipe.",
                      "state": "close", "lang": "pt"},
                     {"message": "Não cancelei nada: a reunião já marcada continua na agenda.",
                      "state": "close", "lang": "pt"}]
    await w.say("@lisa cancelar", mine=True)
    check("no open booking: her 'cancelei' line never went out",
          all("cancelei a reuni" not in t for _, t in w.evo.sent), str(w.evo.sent))
    note = str(w.stub.calls[-1]["messages"]) if len(w.stub.calls) > 1 else ""
    check("...she was told nothing was cancelled", "nothing was cancelled" in note.lower(), note[-400:])
    res = await BookingService(w.s).run("drop", {"reason": "x"})
    check("...a drop with nothing open is not ok", res.get("ok") is False
          and res.get("error") == "nothing_open", str(res))
    schema = output_schema_for("booking", settings=w.s)
    check("...and booking can hand a booked meeting to the calendar",
          "calendar" in str(schema["properties"].get("call")))

    print("\nNot in his chat with himself")
    w = World(history=[])
    w.stub.script = [{"actions": [look_action()], "lang": "pt"},
                     {"actions": [offer_action()], "lang": "pt"},
                     {"message": "Me chame na conversa com o Felipe.", "lang": "pt"}]
    await w.say("@lisa acha um horário pra mim e o Felipe", jid=OWNER_JID)
    check("no booking opened there", w.bookings.open_for("5511900000001") is None
          and not w.hold.calls)

    print("\nOff: the pre-feature build")
    w = World(booking_enabled=False)
    route, how = await route_domain({"text": "@lisa acha um horário pra mim e o Felipe",
                                     "from_me": True, "loop_opened": True}, w.s, reasoner=w.stub)
    check("the ask goes where it went before", route != "booking", route)
    w.bookings._threads["x"] = {"thread_id": "x", "status": "offered", "chat_key": "5512900000500",
                                "expires_at": NOW.timestamp() + 999, "updated_at": 1, "slots": []}
    out = await w.say("pode ser a 2", mine=False)
    check("an open booking left behind opens no chat", out.get("decision") == "stop")


async def main() -> int:
    unit_checks()
    await store_checks()
    await flow_checks()
    print(f"\n{_checks['pass']} passed, {_checks['fail']} failed")
    return 1 if _checks["fail"] else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
