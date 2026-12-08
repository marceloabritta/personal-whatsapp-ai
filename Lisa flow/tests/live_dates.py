"""Live check — does the real model read each relative date from its own message's day?

The selftests prove the stamps and the date rule reach the prompt. Only the model can show it
follows them. Each scenario is a short chat built relative to NOW on the owner's clock, run through
the real graph up to the confirmation card: fake WhatsApp history, a stub calendar, the real
reasoner. Nothing is written anywhere, and no message is sent to anyone.

It needs ANTHROPIC_API_KEY and the model settings, so it runs on the droplet, in a throwaway
container from the lisa image with this folder mounted and the live service's env passed in
(the env never touches the disk):

    docker run --rm --env-file <(docker exec lisa_brain env) --env-file /opt/evolution/tests.env \\
      -v "/opt/personal-whatsapp-ai/Lisa flow/tests:/app/tests:ro" evolution-lisa \\
      python tests/live_dates.py

Exits non-zero when a scenario books the wrong day.
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from langgraph.checkpoint.memory import MemorySaver  # noqa: E402

from app.config import Settings  # noqa: E402
from app.deps import Deps  # noqa: E402
from app.echoes import InMemoryEchoes  # noqa: E402
from app.graph import build_graph  # noqa: E402
from app.prompt import _WEEKDAYS, now_in  # noqa: E402
from app.reasoning import build_reasoner  # noqa: E402
from app.sessions import InMemorySessions  # noqa: E402
from app.skills import confirm_policies, render_policies, resolve_gates  # noqa: E402
from app.threads import make_thread_id  # noqa: E402
from app.trace import build_trace  # noqa: E402
from run_step3 import FakeEvolution, StubCalendar  # noqa: E402

CONTACT_JID = "5511900000001@s.whatsapp.net"


def settings() -> Settings:
    # Everything that reaches outside the process is switched off; the model settings and the
    # key come from the env, exactly as the live service has them.
    return Settings(evolution_apikey="x", redis_url=None, database_url=None,
                    contacts_enabled=False, review_enabled=False, media_enabled=False,
                    transcription_enabled=False, auto_transcribe_enabled=False)


async def run(history: list, tag_text: str, tag_ts: int,
              quote: tuple | None = None) -> tuple[dict, str]:
    """One scenario → (the proposed action, or {}; what she sent into the chat). `quote` is
    (message id, text) when the tag is sent as a WhatsApp reply to that message."""
    s = settings()
    evo = FakeEvolution(history)
    deps = Deps(settings=s, evolution=evo, sessions=InMemorySessions(ttl=60),
                echoes=InMemoryEchoes(ttl=3600), trace=build_trace(), reasoner=build_reasoner(s),
                redis=None, tools={"calendar": StubCalendar()},
                confirm_policies=confirm_policies(), render_policies=render_policies(),
                resolve_gates=resolve_gates())
    graph = build_graph(deps, MemorySaver())
    body = {"data": {
        "key": {"remoteJid": CONTACT_JID, "fromMe": True, "id": "TAG"},
        "message": {"conversation": tag_text},
        "messageTimestamp": tag_ts, "pushName": "Marcelo",
    }}
    if quote:
        body["data"]["contextInfo"] = {"stanzaId": quote[0],
                                       "quotedMessage": {"conversation": quote[1]}}
    config = {"configurable": {"thread_id": make_thread_id("secretaria", CONTACT_JID)}}
    st = await graph.ainvoke({"raw": body}, config=config)
    pending = st.get("pending_action") or {}
    said = evo.sent[-1][1] if evo.sent else ""
    if not pending and "mail" in said.lower():
        # Rodolfo is the one-to-one partner and no address of his is known, so she asks for it
        # before any card. That question is not what this checks: he says to go ahead without
        # the invite, and the date on the card that follows is.
        text = "pode marcar sem convite"
        evo.history.append({"id": "NOINV", "from_me": True, "text": text, "push_name": None,
                            "ts": tag_ts + 20})
        st = await graph.ainvoke({"raw": {"data": {
            "key": {"remoteJid": CONTACT_JID, "fromMe": True, "id": "NOINV"},
            "message": {"conversation": text},
            "messageTimestamp": tag_ts + 20, "pushName": "Marcelo"}}}, config=config)
        pending = st.get("pending_action") or {}
        said = evo.sent[-1][1] if evo.sent else said
    return pending, said


def msg(mid: str, when: datetime, text: str, *, mine: bool) -> dict:
    return {"id": mid, "from_me": mine, "text": text,
            "push_name": None if mine else "Rodolfo", "ts": int(when.timestamp())}


async def agenda_detail(now: datetime, tag: str) -> tuple[bool, str]:
    """After the week's agenda he asks where the events are. The agenda shows only hour and
    title, so the answer has to come from reading the events again: a find over the window with
    no words to search for. On 2026-12-06 she answered from the agenda and guessed one city."""
    s = settings()
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    one, two = day + timedelta(days=1, hours=17), day + timedelta(days=3, hours=10)
    items = [
        {"event_id": "AG1", "title": "Reuniao de projeto", "start": one.isoformat(),
         "end": (one + timedelta(hours=1)).isoformat(), "all_day": False, "attendees": [],
         "location": "Rua Exemplo 100, Curitiba - PR"},
        {"event_id": "AG2", "title": "Almoco", "start": two.isoformat(),
         "end": (two + timedelta(hours=1)).isoformat(), "all_day": False, "attendees": [],
         "location": None},
    ]
    cal = StubCalendar()
    cal.responses["list"] = {"ok": True, "summary": "list ok", "data": {"items": items}}
    cal.responses["find"] = {"ok": True, "data": {"items": items}, "summary": (
        "Best matches (use the id to act):\n"
        f"1. Reuniao de projeto — {one:%a %d %b %H:%M} @ Rua Exemplo 100, Curitiba - PR [id=AG1]\n"
        f"2. Almoco — {two:%a %d %b %H:%M} [id=AG2]")}
    evo = FakeEvolution([])
    deps = Deps(settings=s, evolution=evo, sessions=InMemorySessions(ttl=60),
                echoes=InMemoryEchoes(ttl=3600), trace=build_trace(), reasoner=build_reasoner(s),
                redis=None, tools={"calendar": cal},
                confirm_policies=confirm_policies(), render_policies=render_policies(),
                resolve_gates=resolve_gates())
    graph = build_graph(deps, MemorySaver())
    config = {"configurable": {"thread_id": make_thread_id("secretaria", CONTACT_JID)}}
    ts = int((now - timedelta(minutes=1)).timestamp())
    for mid, text, at in (("AGA", f"{tag} minha agenda dos próximos 7 dias", ts),
                          ("AGB", f"{tag} pegue a localizacao dos eventos e me diga cidades",
                           ts + 20)):
        evo.history.append({"id": mid, "from_me": True, "text": text, "push_name": None,
                            "ts": at})
        await graph.ainvoke({"raw": {"data": {
            "key": {"remoteJid": CONTACT_JID, "fromMe": True, "id": mid},
            "message": {"conversation": text},
            "messageTimestamp": at, "pushName": "Marcelo"}}}, config=config)
    said = evo.sent[-1][1] if evo.sent else ""
    finds = [i for v, i in cal.calls if v == "find"]
    read_again = any(i.get("time_min") and not (i.get("query") or i.get("attendee")
                                                or i.get("title_contains")) for i in finds)
    return read_again and "curitiba" in said.lower(), said


async def main() -> int:
    tz, tag = Settings().calendar_timezone, settings().primary_tag
    now, _ = now_in(tz)
    today = now.date()
    yesterday, tomorrow = today - timedelta(days=1), today + timedelta(days=1)
    if now.hour > 21:
        print("Too late in the day: the 'later today' slot would cross midnight. Run before 22:00.")
        return 2
    slot = now.hour + 2                                    # still ahead today

    def at(d, h, m=0) -> datetime:                         # day d, h:m on the owner's clock
        return now.replace(year=d.year, month=d.month, day=d.day, hour=h, minute=m,
                           second=0, microsecond=0)

    tag_ts = int((now - timedelta(minutes=1)).timestamp())
    passed_day = today - timedelta(days=2)
    passed_name = {0: "segunda", 1: "terça", 2: "quarta", 3: "quinta", 4: "sexta",
                   5: "sábado", 6: "domingo"}[passed_day.weekday()]

    scenarios = [
        ("yesterday's 'amanhã' is today", today, [
            msg("a1", at(yesterday, 18, 40), f"call amanhã então? {slot}h", mine=False),
            msg("a2", at(yesterday, 18, 41), "fechado", mine=True),
        ], f"{tag} agendar"),
        ("today's 'amanhã' is tomorrow", tomorrow, [
            msg("b1", now - timedelta(minutes=20), f"call amanhã então? {slot}h",
                mine=False),
            msg("b2", now - timedelta(minutes=19), "fechado", mine=True),
        ], f"{tag} agendar"),
        ("a request written late last night is for today", today, [
            msg("c1", at(yesterday, 23, 50), f"call amanhã às {slot}h?", mine=False),
            msg("c2", at(yesterday, 23, 52), "pode ser", mine=True),
        ], f"{tag} marca"),
        (f"last week's '{passed_name}' has passed: ask, don't book it", None, [
            msg("d1", at(today - timedelta(days=9), 10, 0),
                f"vamos fazer {passed_name} às 15h? no New Dog", mine=False),
            msg("d2", at(today - timedelta(days=9), 10, 5), "fechado", mine=True),
        ], f"{tag} agendar"),
        # The agreed proposal is buried under 35 later messages, outside the 30-message window;
        # the tag is a WhatsApp reply to it, which is the only thing that says what to book.
        ("a reply to yesterday's 'amanhã', outside the window, is today", today, [
            msg("e1", at(yesterday, 10, 0), f"call amanhã às {slot}h?", mine=False),
            msg("e2", at(yesterday, 10, 1), "fechado", mine=True),
            *(msg(f"e{i}", at(yesterday, 14, i), ("kkk", "boa!", "show", "verdade", "haha")[i % 5],
                  mine=i % 2 == 0) for i in range(3, 38)),
        ], f"{tag} agendar", ("e1", f"call amanhã às {slot}h?")),
    ]

    failed = 0
    print(f"Owner's clock: {_WEEKDAYS[now.weekday()]} {now:%Y-%m-%d %H:%M} ({tz})\n")
    for name, want, history, tag_text, *quote in scenarios:
        pending, said = await run(history, tag_text, tag_ts, quote[0] if quote else None)
        start = str(pending.get("start") or "")
        got = start[:10] or "(no booking proposed)"
        if want is None:
            # A date in the past must not be proposed; asking (or proposing a future day) is fine.
            ok = not start or start[:10] >= today.isoformat()
        else:
            ok = start[:10] == want.isoformat()
        failed += not ok
        print(f"[{'PASS' if ok else 'FAIL'}] {name}")
        print(f"       expected {want.isoformat() if want else 'a question, or a future day'}, "
              f"got {got}")
        if said:
            print("       sent: " + said.replace("\n", " / ")[:240])
        print()
    ok, said = await agenda_detail(now, tag)
    failed += not ok
    print(f"[{'PASS' if ok else 'FAIL'}] after the agenda, the events' places are read from the "
          "calendar")
    print("       expected a find over the window with no words, and the city in the answer")
    if said:
        print("       sent: " + said.replace("\n", " / ")[:240])
    print()
    print(f"{len(scenarios) + 1 - failed}/{len(scenarios) + 1} scenarios passed")
    return 1 if failed else 0


if __name__ == "__main__":
    from live_key import require_tests_key

    require_tests_key()
    sys.exit(asyncio.run(main()))
