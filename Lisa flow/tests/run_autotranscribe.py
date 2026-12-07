"""End-to-end verification for automatic transcription + the setup skill.

Drives the REAL compiled graph with an in-memory checkpointer, a stub transcriber, a fake
Evolution and a stub reasoner. No network, no Postgres, no AssemblyAI key, no Anthropic key.

    cd "Lisa flow" && python tests/run_autotranscribe.py
Exits non-zero if any check fails.

Covers: roster matching, the gate's automatic branch, quoted delivery and its silence on
failure, the shared formatting contract with the manual path, the cost rails, the card/group
resolution paths, the ordinal handles, and the two structural gates (self-chat, resolved id)."""
from __future__ import annotations

import asyncio
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from langgraph.checkpoint.memory import MemorySaver  # noqa: E402

from app import chatfind  # noqa: E402
from app.cache import TranscriptionService  # noqa: E402
from app.config import Settings  # noqa: E402
from app.deps import Deps  # noqa: E402
from app.echoes import InMemoryEchoes  # noqa: E402
from app.graph import build_graph  # noqa: E402
from app.intent import detect_language  # noqa: E402
from app.nodes.context import _card_line, _collect_cards  # noqa: E402
from app.roster import (  # noqa: E402
    ALL_CONTACTS, ALL_GROUPS, DailyCap, Roster, make_rule, make_scope,
    normalize_direction, normalize_scope,
)
from app.sessions import InMemorySessions  # noqa: E402
from app.skills import (  # noqa: E402
    SKILLS, confirm_policies, count_optionals, count_unions, handlers,
    output_schema_for, render_policies, resolve_gates, routable,
)
from app.skills.setup import (  # noqa: E402
    setup_matcher, setup_no_effect_check, setup_resolve_gate,
)
from app.skills.setup_format import (  # noqa: E402
    compose_enroll, compose_remove, compose_update, direction_choices, fmt_enroll, fmt_help,
    fmt_list, fmt_menu, fmt_remove, fmt_update,
)
from app.threads import make_thread_id  # noqa: E402
from app.trace import build_trace  # noqa: E402
from app.transcribe_reply import inline_body  # noqa: E402
from app.whatsapp import chat_key, contact_cards  # noqa: E402

OWNER = "5511976001033"
OWNER_JID = f"{OWNER}@s.whatsapp.net"
MAE = "5511976004417"
MAE_JID = f"{MAE}@s.whatsapp.net"
GROUP = "120363042-1699"
GROUP_JID = f"{GROUP}@g.us"

_checks = {"pass": 0, "fail": 0}


def check(name: str, cond: bool, detail: str = "") -> None:
    tail = f"  ({detail})" if detail else ""
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}{tail}")
    _checks["pass" if cond else "fail"] += 1


# ============================ stubs =======================================================

class FakeEvolution:
    def __init__(self, chats=None, groups=None) -> None:
        self.sent: list[dict] = []
        self.media: list[dict] = []
        self.history: dict[str, list[dict]] = {}
        self._chats = chats or []
        self._groups = groups or []
        self.fail_chats = False

    async def send_text(self, number, text, *, quoted=None):
        self.sent.append({"number": number, "text": text, "quoted": quoted})
        return f"sent{len(self.sent)}"

    async def send_media(self, number, *, mediatype, mimetype, media_b64, filename, caption,
                         quoted=None):
        self.media.append({"number": number, "filename": filename, "caption": caption,
                           "quoted": quoted})
        return True

    async def get_media_base64(self, message_id, *, convert_to_mp4=False):
        import base64
        return {"base64": base64.b64encode(message_id.encode()).decode(), "mimetype": "audio/ogg"}

    async def fetch_history(self, remote_jid):
        return list(self.history.get(remote_jid, []))

    async def find_chats(self):
        return [] if self.fail_chats else list(self._chats)

    async def fetch_groups(self):
        return [] if self.fail_chats else list(self._groups)

    async def fetch_owner_jid(self):
        return OWNER_JID


class StubTranscriber:
    """Maps the audio bytes back to the wa id FakeEvolution encoded, so results are scriptable
    per id and the call log proves the cache is shared."""

    def __init__(self, script=None) -> None:
        self.script = script or {}
        self.calls: list[str] = []

    async def transcribe(self, audio: bytes, *, mimetype, language):
        wa_id = audio.decode()
        self.calls.append(wa_id)
        return self.script.get(wa_id, {"text": f"transcript of {wa_id}", "duration_sec": 5.0,
                                       "language": "en", "error": None})


class StubReasoner:
    """Returns scripted enforced-JSON decisions, one per reason call."""

    def __init__(self, replies=None) -> None:
        self.replies = list(replies or [])
        self.calls: list[dict] = []

    async def respond(self, *, system, messages, output_schema=None, server_tools=None,
                      model=None, effort=None, think=False):
        self.calls.append({"system": system, "messages": list(messages),
                           "schema": output_schema})
        base = {"state": "keep_listening", "message": None, "lang": "en", "actions": [],
                "workflow": None, "usage": {}, "provider_request_id": "req",
                "stop_reason": "end_turn", "tool_calls": [], "error_category": "none"}
        if self.replies:
            base.update(self.replies.pop(0))
        return base

    async def classify(self, *, system, messages, schema, max_tokens=32, effort="low"):
        return {"domain": "web"}


def build(settings=None, *, transcriber=None, reasoner=None, evolution=None, roster=None):
    s = settings or Settings(
        MARY_TRIGGER_TAG="@lisa", owner_jid=OWNER_JID, auto_transcribe_enabled=True,
        transcription_enabled=True, anthropic_api_key="", database_url=None, redis_url=None,
    )
    ev = evolution or FakeEvolution()
    tr = transcriber or StubTranscriber()
    rs = roster if roster is not None else Roster()
    tools = handlers(s)
    if "setup" in tools:
        tools["setup"].roster = rs
        tools["setup"].evolution = ev
    deps = Deps(
        settings=s, evolution=ev, sessions=InMemorySessions(ttl=s.loop_ttl_seconds),
        echoes=InMemoryEchoes(), trace=build_trace(), reasoner=reasoner or StubReasoner(),
        transcription=TranscriptionService(ev, tr, s),
        tools=tools, confirm_policies=confirm_policies(), render_policies=render_policies(),
        resolve_gates=resolve_gates(), roster=rs, caps=DailyCap(s.auto_transcribe_daily_cap),
    )
    return deps, build_graph(deps, MemorySaver()), ev, tr, rs


def audio_upsert(*, mid, jid, from_me, seconds=5, alt=None):
    key = {"id": mid, "remoteJid": jid, "fromMe": from_me}
    if alt:
        key["remoteJidAlt"] = alt
    return {"data": {"key": key, "message": {"audioMessage": {"seconds": seconds}},
                     "messageTimestamp": 1730000000, "pushName": "Someone"}}


def text_upsert(text, *, mid="t1", jid=OWNER_JID, from_me=True):
    return {"data": {"key": {"id": mid, "remoteJid": jid, "fromMe": from_me},
                     "message": {"conversation": text}, "messageTimestamp": 1730000000,
                     "pushName": "Marcelo"}}


def card_upsert(*, mid="c1", jid=OWNER_JID, name="Mãe", number=MAE):
    vcard = (f"BEGIN:VCARD\nVERSION:3.0\nFN:{name}\n"
             f"TEL;type=CELL;type=VOICE;waid={number}:+55 11 97600-4417\nEND:VCARD")
    return {"data": {"key": {"id": mid, "remoteJid": jid, "fromMe": True},
                     "message": {"contactMessage": {"displayName": name, "vcard": vcard}},
                     "messageTimestamp": 1730000000, "pushName": "Marcelo"}}


async def invoke(graph, body, jid=OWNER_JID):
    tid = make_thread_id("secretaria", jid)
    return await graph.ainvoke({"raw": body}, config={"configurable": {"thread_id": tid}})


# ============================ P1 — the roster =============================================

async def p1_roster():
    print("P1 — roster matching")
    r = Roster()
    await r.upsert(make_rule(chat_key=MAE, chat_jid=MAE_JID, direction="inbound", label="Mãe"))
    await r.upsert(make_rule(chat_key=GROUP, chat_jid=GROUP_JID, direction="outbound",
                             kind="group", label="Futebol"))
    await r.upsert(make_rule(chat_key="777", chat_jid="777@s.whatsapp.net", direction="both",
                             alt_key="888"))

    check("inbound matches a received clip", bool(r.should_transcribe([MAE], False)))
    check("inbound ignores one I sent", not r.should_transcribe([MAE], True))
    check("outbound matches one I sent", bool(r.should_transcribe([GROUP], True)))
    check("outbound ignores a received clip", not r.should_transcribe([GROUP], False))
    check("both matches either way",
          bool(r.should_transcribe(["777"], True)) and bool(r.should_transcribe(["777"], False)))
    check("an unlisted chat never matches", not r.should_transcribe(["999"], False))
    check("the @lid alias matches the same rule", bool(r.should_transcribe(["888"], False)))
    check("removal stops matching, alias included",
          not (await r.remove("777")) is None
          and not r.should_transcribe(["777"], False)
          and not r.should_transcribe(["888"], False))

    closed = Roster(store=object())  # a store that has never loaded
    check("fail closed: an unloaded roster matches nothing",
          closed.should_transcribe([MAE], False) is None)
    check("direction aliases normalise",
          normalize_direction("in & out") == "both" and normalize_direction("IN") == "inbound"
          and normalize_direction("sideways") is None)

    cap = DailyCap(2)
    cap.record("x"); cap.record("x")
    check("daily cap stops one chat only", not cap.allows("x") and cap.allows("y"))
    check("cap of 0 means no cap", DailyCap(0).allows("x"))


# ============================ P2 — the automatic path =====================================

async def p2_auto():
    print("P2 — the automatic path")
    deps, graph, ev, tr, roster = build()
    await roster.upsert(make_rule(chat_key=MAE, chat_jid=MAE_JID, direction="inbound",
                                  label="Mãe"))

    await invoke(graph, audio_upsert(mid="a1", jid=MAE_JID, from_me=False), jid=MAE_JID)
    check("an enrolled inbound voice note is transcribed", len(ev.sent) == 1)
    sent = ev.sent[0] if ev.sent else {}
    check("the reply quotes the original audio",
          (sent.get("quoted") or {}).get("id") == "a1", detail=str(sent.get("quoted")))
    check("it is addressed to the chat", sent.get("number") == MAE)
    check("the body is the shared transcript format",
          inline_body("transcript of a1", "en") in (sent.get("text") or ""))
    check("no model call was made", not deps.reasoner.calls)

    # Direction mismatch: the same chat, but audio I sent.
    ev.sent.clear()
    await invoke(graph, audio_upsert(mid="a2", jid=MAE_JID, from_me=True), jid=MAE_JID)
    check("a direction the rule excludes stays silent", not ev.sent)

    # A chat that is not enrolled at all.
    await invoke(graph, audio_upsert(mid="a3", jid="5511999@s.whatsapp.net", from_me=False),
                 jid="5511999@s.whatsapp.net")
    check("a non-enrolled chat stays silent", not ev.sent)
    check("and it never reached the provider", "a3" not in tr.calls)

    # Groups address the full JID.
    deps2, graph2, ev2, _, roster2 = build()
    await roster2.upsert(make_rule(chat_key=GROUP, chat_jid=GROUP_JID, direction="both",
                                   kind="group", label="Futebol"))
    await invoke(graph2, audio_upsert(mid="g1", jid=GROUP_JID, from_me=True), jid=GROUP_JID)
    check("a group is addressed by its full JID",
          bool(ev2.sent) and ev2.sent[0]["number"] == GROUP_JID)


async def p3_delivery():
    print("P3 — delivery, failure and the cost rails")
    # Long clip -> a .txt document, still quoted.
    tr = StubTranscriber({"L1": {"text": "a very long transcript", "duration_sec": 999.0,
                                 "language": "en", "error": None}})
    deps, graph, ev, _, roster = build(transcriber=tr)
    await roster.upsert(make_rule(chat_key=MAE, chat_jid=MAE_JID, direction="inbound"))
    await invoke(graph, audio_upsert(mid="L1", jid=MAE_JID, from_me=False), jid=MAE_JID)
    check("a long clip is delivered as a .txt", len(ev.media) == 1 and not ev.sent)
    check("the document is quoted too",
          bool(ev.media) and (ev.media[0].get("quoted") or {}).get("id") == "L1")

    # Provider failure -> silence by default.
    tr = StubTranscriber({"F1": {"text": "", "error": "provider"}})
    deps, graph, ev, _, roster = build(transcriber=tr)
    await roster.upsert(make_rule(chat_key=MAE, chat_jid=MAE_JID, direction="inbound"))
    await invoke(graph, audio_upsert(mid="F1", jid=MAE_JID, from_me=False), jid=MAE_JID)
    check("a provider failure says nothing in the chat", not ev.sent and not ev.media)

    # Empty audio -> silence.
    tr = StubTranscriber({"E1": {"text": "", "error": "empty"}})
    deps, graph, ev, _, roster = build(transcriber=tr)
    await roster.upsert(make_rule(chat_key=MAE, chat_jid=MAE_JID, direction="inbound"))
    await invoke(graph, audio_upsert(mid="E1", jid=MAE_JID, from_me=False), jid=MAE_JID)
    check("a silent clip says nothing", not ev.sent)

    # Failures CAN be reported when debugging.
    s = Settings(MARY_TRIGGER_TAG="@lisa", owner_jid=OWNER_JID, auto_transcribe_enabled=True,
                 auto_transcribe_report_failures=True, database_url=None, redis_url=None)
    tr = StubTranscriber({"F2": {"text": "", "error": "provider"}})
    deps, graph, ev, _, roster = build(s, transcriber=tr)
    await roster.upsert(make_rule(chat_key=MAE, chat_jid=MAE_JID, direction="inbound"))
    await invoke(graph, audio_upsert(mid="F2", jid=MAE_JID, from_me=False), jid=MAE_JID)
    check("REPORT_FAILURES=true speaks up instead", len(ev.sent) == 1)

    # Over-long clip: skipped before the provider is touched.
    s = Settings(MARY_TRIGGER_TAG="@lisa", owner_jid=OWNER_JID, auto_transcribe_enabled=True,
                 auto_transcribe_max_seconds=60, database_url=None, redis_url=None)
    deps, graph, ev, tr, roster = build(s)
    await roster.upsert(make_rule(chat_key=MAE, chat_jid=MAE_JID, direction="inbound"))
    await invoke(graph, audio_upsert(mid="X1", jid=MAE_JID, from_me=False, seconds=600),
                 jid=MAE_JID)
    check("an over-long clip is skipped", not ev.sent)
    check("and never reaches the provider", "X1" not in tr.calls)

    # Daily cap.
    s = Settings(MARY_TRIGGER_TAG="@lisa", owner_jid=OWNER_JID, auto_transcribe_enabled=True,
                 auto_transcribe_daily_cap=1, database_url=None, redis_url=None)
    deps, graph, ev, tr, roster = build(s)
    await roster.upsert(make_rule(chat_key=MAE, chat_jid=MAE_JID, direction="inbound"))
    await invoke(graph, audio_upsert(mid="C1", jid=MAE_JID, from_me=False), jid=MAE_JID)
    await invoke(graph, audio_upsert(mid="C2", jid=MAE_JID, from_me=False), jid=MAE_JID)
    check("the daily cap stops the second clip", len(ev.sent) == 1)
    check("the capped clip never reached the provider", "C2" not in tr.calls)

    # The master switch.
    s = Settings(MARY_TRIGGER_TAG="@lisa", owner_jid=OWNER_JID, auto_transcribe_enabled=False,
                 database_url=None, redis_url=None)
    deps, graph, ev, _, roster = build(s)
    await roster.upsert(make_rule(chat_key=MAE, chat_jid=MAE_JID, direction="inbound"))
    await invoke(graph, audio_upsert(mid="O1", jid=MAE_JID, from_me=False), jid=MAE_JID)
    check("AUTO_TRANSCRIBE_ENABLED=false disables the path entirely", not ev.sent)

    # Echo safety: Lisa's own outbound id is remembered so it can never be re-ingested.
    deps, graph, ev, _, roster = build()
    await roster.upsert(make_rule(chat_key=MAE, chat_jid=MAE_JID, direction="inbound"))
    await invoke(graph, audio_upsert(mid="a9", jid=MAE_JID, from_me=False), jid=MAE_JID)
    check("the transcript's own message id is recorded as an echo",
          deps.echoes.is_ours(MAE_JID, ev.sent[0]["text"] and "sent1"))


async def p4_window():
    print("P4 — an enrolled chat that is ALSO mid-conversation")
    deps, graph, ev, tr, roster = build()
    await roster.upsert(make_rule(chat_key=MAE, chat_jid=MAE_JID, direction="inbound"))
    deps.sessions.open(MAE_JID)  # a live @lisa window on the same chat
    ev.history[MAE_JID] = [
        {"id": "a5", "from_me": False, "text": "", "push_name": "Mãe", "ts": 1730000000,
         "is_audio": True, "media_type": "audio", "media_mimetype": None,
         "media_filename": None, "contact_cards": []},
    ]
    await invoke(graph, audio_upsert(mid="a5", jid=MAE_JID, from_me=False), jid=MAE_JID)
    check("the transcript is still posted", bool(ev.sent))
    check("and the normal turn runs as well", bool(deps.reasoner.calls))
    check("the provider was called ONCE for that clip (cache shared)",
          tr.calls.count("a5") == 1, detail=str(tr.calls))


# ============================ P5 — setup ==================================================

async def p5_setup_structure():
    print("P5 — the setup skill's shape")
    # With presets off (the default) the schema is the pre-presets one: exactly seven verbs.
    # The bare schema below (no settings) carries every verb, presets included — the largest it
    # can ever be — so the cap checks run against that.
    off = output_schema_for("setup", settings=Settings(evolution_apikey="x"))
    tasks = {b["properties"]["task"]["const"]
             for b in off["properties"]["actions"]["items"]["anyOf"]}
    check("setup exposes exactly its seven verbs",
          tasks == {f"setup.{v}" for v in
                    ("menu", "help", "list", "resolve", "enroll", "update", "remove")},
          detail=str(sorted(tasks)))
    sc = output_schema_for("setup")
    check("schema is under the 16-union cap", count_unions(sc) <= 16, detail=str(count_unions(sc)))
    check("schema is under the 24-optional cap", count_optionals(sc) <= 24,
          detail=str(count_optionals(sc)))
    check("setup is routable only in the self-chat",
          "setup" in routable({"is_self_chat": True})
          and "setup" not in routable({"is_self_chat": False}))
    check("the matcher fires on configuration words", setup_matcher("@lisa setup") == "yes")
    check("but NOT on a transcription request",
          setup_matcher("transcreve esse audio pra mim") == "no")
    check("every skill still has its own schema under the caps",
          all(count_unions(output_schema_for(d)) <= 16 and count_optionals(output_schema_for(d)) <= 24
              for d in SKILLS))


async def p6_cards_and_groups():
    print("P6 — naming a chat: cards and group search")
    vc = "TEL;type=CELL;waid=5511976004417:+55 11 97600-4417"
    check("a vCard's waid is the chat key",
          contact_cards({"contactMessage": {"displayName": "Mãe", "vcard": vc}})[0]["number"] == MAE)
    check("a card with no waid falls back to the printed digits",
          contact_cards({"contactMessage": {"vcard": "TEL;type=CELL:+55 (11) 98888-7777"}})[0]["number"]
          == "5511988887777")
    check("a card with no usable number is dropped, not guessed",
          contact_cards({"contactMessage": {"vcard": "FN:no phone"}}) == [])
    check("several forwarded at once all come through",
          len(contact_cards({"contactsArrayMessage": {"contacts": [
              {"vcard": "TEL;waid=111:+1"}, {"vcard": "TEL;waid=222:+2"}]}})) == 2)

    groups = [
        {"chat_key": "g1", "label": "Futebol de terça", "last_ts": 1757700000},
        {"chat_key": "g2", "label": "Futebol terça, quadra nova", "last_ts": 1755000000},
        {"chat_key": "g3", "label": "Casa Abritta", "last_ts": 1757790000},
    ]
    r = chatfind.rank("futebol", groups)
    check("a partial name matches both football groups",
          r["matched"] and len(r["candidates"]) == 2)
    check("RECENCY breaks the tie — the one I used today is first",
          r["candidates"][0]["chat_key"] == "g1")
    r = chatfind.rank("futebol terca", groups)
    check("accents and word order are tolerated", r["matched"])
    r = chatfind.rank("Casa Abritta", groups)
    check("an exact subject resolves to one", r["candidates"][0]["chat_key"] == "g3")
    r = chatfind.rank("zzz nothing", groups)
    check("nothing above threshold → the recent list, flagged as not-a-match",
          not r["matched"] and r["candidates"][0]["chat_key"] == "g3")
    r = chatfind.rank("", groups)
    check("no query at all → the recent list too", not r["matched"] and len(r["candidates"]) == 3)

    merged = chatfind.merge_groups(
        [{"kind": "group", "key": "g1", "jid": GROUP_JID, "label": "", "last_ts": 42}],
        [{"key": "g1", "jid": GROUP_JID, "label": "Futebol de terça", "size": 14}])
    check("the group subject wins over a thin chat label",
          merged[0]["label"] == "Futebol de terça" and merged[0]["last_ts"] == 42)


async def p7_gates():
    print("P7 — the structural gates")
    st = {"is_self_chat": True, "listed_chats": {"5": "e"}, "seen_chat_keys": ["e"],
          "seen_chats": {"e": {"label": "Futebol", "kind": "group", "chat_jid": GROUP_JID}}}
    patched, err = setup_resolve_gate("update", {"ordinal": 5, "direction": "outbound"}, st)
    check("an ordinal resolves to the chat it was printed against",
          err is None and patched["chat_key"] == "e")
    check("and the write is enriched with what is already known",
          patched.get("chat_jid") == GROUP_JID and patched.get("label") == "Futebol")
    check("the ordinal itself never reaches the handler", "ordinal" not in patched)
    _, err = setup_resolve_gate("update", {"ordinal": 99, "direction": "inbound"}, st)
    check("an ordinal past the end is refused", err and err["error"] == "unresolved_id")
    _, err = setup_resolve_gate("enroll", {"chat_key": "never-seen", "direction": "inbound"}, st)
    check("a key never surfaced this loop is refused", err and err["error"] == "unresolved_id")
    _, err = setup_resolve_gate("enroll", {"direction": "inbound"}, st)
    check("naming no chat at all is refused", err and err["error"] == "unresolved_id")
    _, err = setup_resolve_gate("list", {}, {"is_self_chat": False})
    check("EVERY setup action is refused outside the self-chat",
          err and err["error"] == "not_self_chat")
    stale = {"is_self_chat": True, "listed_chats": {}, "seen_chat_keys": [], "seen_chats": {}}
    _, err = setup_resolve_gate("remove", {"ordinal": 5}, stale)
    check("a number from a previous loop resolves to nothing",
          err and err["error"] == "unresolved_id")


async def p8_crud():
    print("P8 — CRUD through the real graph")
    chats = [{"kind": "group", "key": GROUP, "jid": GROUP_JID, "label": "Futebol de terça",
              "last_ts": 1757700000}]
    groups = [{"key": GROUP, "jid": GROUP_JID, "label": "Futebol de terça", "size": 14}]
    ev = FakeEvolution(chats=chats, groups=groups)

    # Script the model: list → (card) enroll → resolve → enroll group → list → update → remove.
    reasoner = StubReasoner([
        {"actions": [{"task": "setup.list"}]},
        {"actions": [{"task": "setup.enroll", "chat_key": MAE, "direction": "both",
                      "label": "Mãe", "confirmed": False}]},
        {"actions": [{"task": "setup.resolve", "query": "futebol"}]},
        {"message": "Which one?", "state": "keep_listening"},
        {"actions": [{"task": "setup.enroll", "chat_key": GROUP, "direction": "inbound",
                      "confirmed": False}]},
        {"actions": [{"task": "setup.list"}]},
        {"actions": [{"task": "setup.update", "ordinal": 2, "direction": "outbound",
                      "confirmed": False}]},
        {"actions": [{"task": "setup.remove", "ordinal": 2, "confirmed": False}]},
    ])
    deps, graph, ev, tr, roster = build(evolution=ev, reasoner=reasoner)
    ev.history[OWNER_JID] = []

    async def turn(body):
        ev.history.setdefault(OWNER_JID, [])
        return await invoke(graph, body)

    # 1. open setup → list (empty)
    st = await turn(text_upsert("@lisa setup", mid="s1"))
    check("setup routes in the self-chat", st.get("domain") == "setup")
    check("the empty list is rendered in code",
          "nothing configured yet" in (st.get("reply") or "").lower(),
          detail=(st.get("reply") or "")[:60])

    # 2. a forwarded card, then the enrol proposal
    ev.history[OWNER_JID].append(
        {"id": "c1", "from_me": True, "text": "", "push_name": "Marcelo", "ts": 1730000001,
         "is_audio": False, "media_type": "text", "media_mimetype": None, "media_filename": None,
         "contact_cards": [{"name": "Mãe", "number": MAE}]})
    st = await turn(card_upsert(mid="c1"))
    check("a forwarded card becomes a resolved chat key",
          MAE in (st.get("seen_chat_keys") or []))
    check("the card is visible to the model as a transcript line",
          any("contact card" in str(getattr(m, "content", "")) for m in st.get("messages") or []))
    check("nothing is written yet — a confirmation is pending",
          bool(st.get("pending_action")) and roster.get(MAE) is None)
    check("the confirmation names the contact and the direction",
          "Mãe" in (st.get("reply") or "") and "in & out" in (st.get("reply") or ""),
          detail=(st.get("reply") or "")[:80])

    # 3. the owner's yes actually writes it
    st = await turn(text_upsert("sim", mid="s3"))
    check("a clean yes writes the rule", roster.get(MAE) is not None)
    check("the rule carries the direction confirmed",
          (roster.get(MAE) or {}).get("direction") == "both")
    check("the gate now transcribes that chat",
          bool(roster.should_transcribe([MAE], False)))

    # 4. a group by name → candidates, no write
    st = await turn(text_upsert("@lisa setup add the futebol group", mid="s4"))
    check("a group search surfaces real candidates",
          GROUP in (st.get("seen_chat_keys") or []))
    check("a resolve on its own writes nothing", roster.get(GROUP) is None)

    # 5. enrol the group, confirm
    st = await turn(text_upsert("o primeiro", mid="s5"))
    st = await turn(text_upsert("sim", mid="s6"))
    check("the group is enrolled after its own confirmation",
          (roster.get(GROUP) or {}).get("direction") == "inbound")
    check("and it is stored as a group",
          (roster.get(GROUP) or {}).get("kind") == "group", detail=str(roster.get(GROUP)))

    # 6. list → numbering across both sections
    st = await turn(text_upsert("@lisa setup what chats are active?", mid="s7"))
    reply = st.get("reply") or ""
    check("the list titles contacts and groups separately",
          "Contacts" in reply and "Groups" in reply, detail=reply[:70])
    check("numbering runs continuously across the sections",
          " 1. " in reply and " 2. " in reply)
    check("the ordinals are remembered for the next turn",
          (st.get("listed_chats") or {}).get("2") == GROUP, detail=str(st.get("listed_chats")))

    # 7. edit by number
    st = await turn(text_upsert("edit group 2 to outbound", mid="s8"))
    check("an edit by number echoes the number AND the name it resolved to",
          "2. Futebol de terça" in (st.get("reply") or ""), detail=(st.get("reply") or "")[:80])
    check("still nothing written before the yes",
          (roster.get(GROUP) or {}).get("direction") == "inbound")
    st = await turn(text_upsert("isso", mid="s9"))
    check("the direction changed after the yes",
          (roster.get(GROUP) or {}).get("direction") == "outbound")

    # 8. remove by number
    st = await turn(text_upsert("remove 2", mid="s10"))
    st = await turn(text_upsert("sim", mid="s11"))
    check("remove drops the row", roster.get(GROUP) is None)
    check("and the gate stops matching it", not roster.should_transcribe([GROUP], True))
    check("the removal re-lists what is left",
          "Mãe" in (st.get("reply") or ""), detail=(st.get("reply") or "")[:80])


async def p9_list_render():
    print("P9 — the list is rendered by the formatter, not the model")
    data = {"contacts": [{"n": 1, "chat_key": "a", "label": "Mãe", "direction": "both",
                          "kind": "contact"},
                         {"n": 2, "chat_key": "b", "label": "Rafael", "direction": "inbound",
                          "kind": "contact"}],
            "groups": [{"n": 3, "chat_key": "c", "label": "Casa Abritta", "direction": "inbound",
                        "kind": "group"}]}
    out = fmt_list([{"data": data}], {})
    check("it is headed as the transcription list", out.startswith("*Transcription*"))
    check("contacts are titled", "*Contacts*" in out)
    check("groups are titled", "*Groups*" in out)
    check("the group continues the contacts' numbering", " 3. Casa Abritta" in out)
    check("directions use the fixed labels",
          "in & out" in out and "inbound" in out and "received" not in out)
    empty = fmt_list([{"data": {"contacts": [], "groups": []}}], {})
    check("an empty roster explains both ways in",
          "contact card" in empty and "group" in empty)
    only_contacts = fmt_list([{"data": {"contacts": data["contacts"], "groups": []}}], {})
    check("an empty section is omitted entirely", "*Groups*" not in only_contacts)




# ============ P10 — regressions from the first live run ===================================
#
# Every check here is a bug that actually happened in production on 2026-09-12, kept so it
# cannot come back.

# The exact card that broke: a landline listed FIRST, the WhatsApp number second.
LIVE_VCARD = (
    "BEGIN:VCARD\nVERSION:3.0\nN:;Bbzao;;;\nFN:Bbzao\n"
    "TEL;type=Home:+55 11 4563-9572\n"
    "TEL;type=Mobile;waid=5511994224000:+55 11 99422-4000\n"
    "EMAIL;TYPE=Home:tp.laura@gmail.com\nEND:VCARD"
)


async def p10_live_regressions():
    print("P10 — regressions from the first live run")

    # --- the wrong number was picked off a two-number card -------------------------------
    card = contact_cards({"contactMessage": {"displayName": "Bbzao", "vcard": LIVE_VCARD}})[0]
    check("a waid number beats a landline listed ABOVE it",
          card["number"] == "5511994224000", detail=card["number"])
    check("both numbers are still offered as candidates",
          [c["number"] for c in card["candidates"]] == ["551145639572", "5511994224000"])
    check("the landline is marked as not a WhatsApp account",
          card["candidates"][0]["wa"] is False and card["candidates"][1]["wa"] is True)
    check("one WhatsApp number is NOT ambiguous — there is nothing to ask",
          card["ambiguous"] is False)

    two_wa = contact_cards({"contactMessage": {"displayName": "X", "vcard":
        "FN:X\nTEL;type=Mobile;waid=111:+1\nTEL;type=Work;waid=222:+2"}})[0]
    check("TWO WhatsApp numbers is ambiguous", two_wa["ambiguous"] is True)
    no_wa = contact_cards({"contactMessage": {"displayName": "Y", "vcard":
        "FN:Y\nTEL;type=Home:+55 11 1111-1111\nTEL;type=Work:+55 11 2222-2222"}})[0]
    check("no waid at all and two printed numbers is ambiguous too",
          no_wa["ambiguous"] is True)

    check("an ambiguous card is shown NUMBERED so a digit answers it",
          "1) 111" in _card_line(two_wa) and "2) 222" in _card_line(two_wa),
          detail=_card_line(two_wa))
    check("an unambiguous card just states the number it will use",
          _card_line(card) == "[contact card: Bbzao · 5511994224000]", detail=_card_line(card))
    check("a non-WhatsApp number is called out in the line",
          "not on WhatsApp" in _card_line(no_wa))

    keys, views = _collect_cards([], [card])
    check("EVERY number on the card is a resolved id, so the other can still be chosen",
          keys == ["551145639572", "5511994224000"], detail=str(keys))
    check("and each carries the contact's name",
          all(v["label"] == "Bbzao" for v in views.values()))

    # --- the opening message changed language halfway through -----------------------------
    check("an English opener reads as English", detect_language("@lisa setup") == "en")
    check("a Portuguese message reads as Portuguese",
          detect_language("o contato tem 2 nros de telefone. vc pegou o errado.") == "pt")
    check("accents alone are enough", detect_language("configuração") == "pt")
    check("a bare digit carries NO signal, so the locked language holds",
          detect_language("1") is None)
    check("the menu is localised end to end — no English prefix on a Portuguese sentence",
          "Setup." not in fmt_menu([{"data": {"items": [{"title": "T", "summary": "s"}]}}],
                                   {"session_lang": "pt"}))

    # The whole point: setup opens in English even in a chat whose history is Portuguese.
    reasoner = StubReasoner([{"actions": [{"task": "setup.list"}]}])
    ev = FakeEvolution()
    ev.history[OWNER_JID] = [
        {"id": "h1", "from_me": True, "text": "bom dia, tudo certo por aí?", "push_name": "Marcelo",
         "ts": 1730000000, "is_audio": False, "media_type": "text", "media_mimetype": None,
         "media_filename": None, "contact_cards": []},
    ]
    deps, graph, ev, tr, roster = build(evolution=ev, reasoner=reasoner)
    st = await invoke(graph, text_upsert("@lisa setup", mid="L1"))
    check("setup opens in English despite a Portuguese history",
          st.get("session_lang") == "en", detail=str(st.get("session_lang")))
    check("and the reply really is the English rendering",
          "nothing configured yet" in (st.get("reply") or "").lower(),
          detail=(st.get("reply") or "")[:60])

    reasoner2 = StubReasoner([{"actions": [{"task": "setup.list"}]},
                              {"actions": [{"task": "setup.list"}]},
                              {"actions": [{"task": "setup.list"}]}])
    deps2, graph2, ev2, _, _ = build(evolution=FakeEvolution(), reasoner=reasoner2)
    ev2.history[OWNER_JID] = []
    await invoke(graph2, text_upsert("@lisa setup", mid="M1"))
    st = await invoke(graph2, text_upsert("o contato tem 2 numeros", mid="M2"))
    check("writing Portuguese switches the conversation to Portuguese",
          st.get("session_lang") == "pt", detail=str(st.get("session_lang")))
    st = await invoke(graph2, text_upsert("1", mid="M3"))
    check("a bare digit afterwards HOLDS Portuguese rather than flipping back",
          st.get("session_lang") == "pt", detail=str(st.get("session_lang")))

    # --- the direction had to be picked by typing a word ---------------------------------
    check("1 / 2 / 3 map to the three directions",
          (normalize_direction("1"), normalize_direction("2"), normalize_direction("3"))
          == ("inbound", "outbound", "both"))
    choices = direction_choices("en")
    check("the directions are offered as a numbered list, in a fixed order",
          choices.index("1. *inbound*") < choices.index("2. *outbound*")
          < choices.index("3. *in & out*"))
    check("the direction labels are never translated",
          "inbound" in direction_choices("pt") and "outbound" in direction_choices("pt"))
    from app.tools.setup import GUIDANCE
    check("the model is told to always offer them numbered",
          "1. **inbound**" in GUIDANCE and "2. **outbound**" in GUIDANCE)
    check("and told never to ask for the card twice",
          "never ask him to forward the card again" in GUIDANCE)




# ============ P11 — blanket rules (all contacts / all groups) =============================

async def p11_scopes():
    print("P11 — blanket rules")
    r = Roster()
    # The exact arrangement asked for: help everyone by writing out MY audio, and get Mãe's back.
    await r.upsert(make_scope(ALL_CONTACTS, "outbound"))
    await r.upsert(make_rule(chat_key="mae", chat_jid="mae@s.whatsapp.net", direction="both",
                             label="Mãe"))
    check("a chat not on the list still gets the blanket direction",
          (r.should_transcribe(["zzz"], True, "contact") or {}).get("chat_key") == ALL_CONTACTS)
    check("and NOT the direction the blanket rule excludes",
          r.should_transcribe(["zzz"], False, "contact") is None)
    check("the chat's own rule adds to it rather than replacing it",
          bool(r.should_transcribe(["mae"], False, "contact"))
          and bool(r.should_transcribe(["mae"], True, "contact")))
    check("its own rule is what matches, so the trace names the chat",
          (r.should_transcribe(["mae"], False, "contact") or {}).get("chat_key") == "mae")
    check("a contacts blanket rule does not leak into groups",
          r.should_transcribe(["g1"], True, "group") is None)
    await r.upsert(make_scope(ALL_GROUPS, "inbound"))
    check("groups take their own blanket rule",
          (r.should_transcribe(["g1"], False, "group") or {}).get("chat_key") == ALL_GROUPS)
    check("the two blanket rules are independent",
          r.should_transcribe(["g1"], True, "group") is None)

    check("blanket rules are kept out of the CHAT list",
          [x["chat_key"] for x in r.snapshot()] == ["mae"])
    check("and listed in their own fixed order",
          [x["chat_key"] for x in r.scopes()] == [ALL_CONTACTS, ALL_GROUPS])
    check("plain names resolve to the reserved keys",
          normalize_scope("all chats") == ALL_CONTACTS
          and normalize_scope("todos os grupos") == ALL_GROUPS
          and normalize_scope("M\u00e3e") is None)

    await r.remove(ALL_CONTACTS)
    check("clearing a blanket rule stops covering unlisted chats",
          r.should_transcribe(["zzz"], True, "contact") is None)
    check("but leaves the individual chats alone",
          bool(r.should_transcribe(["mae"], True, "contact")))

    # Through the handler + the write gate.
    from app.tools.setup import RosterService
    r2 = Roster()
    svc = RosterService(Settings(MARY_TRIGGER_TAG="@lisa"), roster=r2)
    res = await svc.run("enroll", {"chat_key": "all_contacts", "direction": "outbound"})
    check("a blanket rule is set through the normal enroll verb", res["ok"])
    check("and stored as a scope, not a chat", (r2.get(ALL_CONTACTS) or {}).get("kind") == "scope")
    patched, err = setup_resolve_gate("enroll", {"chat_key": "all chats", "direction": "outbound"},
                                      {"is_self_chat": True})
    check("a blanket rule needs nothing surfaced first — it names no chat",
          err is None and patched["chat_key"] == ALL_CONTACTS)
    _, err = setup_resolve_gate("enroll", {"chat_key": "all chats", "direction": "outbound"},
                                {"is_self_chat": False})
    check("but it is still refused outside the self-chat", err and err["error"] == "not_self_chat")

    await svc.run("enroll", {"chat_key": "mae", "direction": "both", "label": "M\u00e3e"})
    listed = await svc.run("list", {})
    check("ONLY chats are numbered — a blanket rule is named, not numbered",
          listed["data"]["ordinals"] == {"1": "mae"}, detail=str(listed["data"]["ordinals"]))
    out = fmt_list([listed], {})
    check("a set blanket rule is one plain line above the list",
          "All contacts - outbound" in out, detail=out[:90])
    check("numbering starts at 1 on the chats", " 1. M\u00e3e" in out)
    check("the blanket line is not inside a section header",
          "*Everyone*" not in out)
    check("an UNSET blanket rule prints no line at all", "All groups" not in out)
    check("the hint shows both ways to change something",
          'remove 2' in out and 'all contacts inbound' in out)

    conf = compose_enroll({"chat_key": ALL_CONTACTS, "direction": "outbound"}, {})
    check("the confirmation spells out that it covers unlisted chats",
          "not on the list" in conf, detail=conf)
    check("a blanket rule reads as a name, never as a key", "all_contacts" not in conf)

    from app.tools.setup import GUIDANCE
    check("the model is told the two compose rather than override",
          "ADD UP" in GUIDANCE)
    check("and told that leaving one chat out is an exception, set as a direction",
          "**Exceptions.**" in GUIDANCE and '"never_inbound"' in GUIDANCE
          and "not possible yet" not in GUIDANCE)


# ============ P12 — the transcript layout ================================================

async def p12_layout():
    print("P12 — transcript layout")
    body = inline_body("linha um\nlinha dois", "pt")
    check("Portuguese leads with Transcri\u00e7\u00e3o:", body.startswith("Transcri\u00e7\u00e3o:\n\n"),
          detail=repr(body[:24]))
    body_en = inline_body("line one\nline two", "en")
    check("English leads with Transcription:", body_en.startswith("Transcription:\n\n"),
          detail=repr(body_en[:24]))
    check("the old preamble is gone", "Here is the transcribed audio" not in body_en)
    check("the transcript still follows after a blank line, in italic",
          body_en.splitlines()[2] == "_line one_", detail=repr(body_en.splitlines()[:3]))
    check("every line is italicised on its own (italic does not span breaks)",
          body_en.splitlines()[3] == "_line two_")




# ============ P13 — the group enrolment that failed live ==================================
#
# 2026-09-12: resolving "familia marciana" worked, but the enrol that followed sent the group's
# NAME as chat_key instead of the id the resolver returned. The write gate refused it
# (unresolved_id, correctly), the retry then tripped the duplicate-confirmation suppressor, and
# the conversation dead-ended in silence. Group resolve was the ONE path still asking the model
# to carry an opaque id across turns.

LIVE_GROUPS_STATE = {
    "is_self_chat": True,
    "listed_chats": {"1": "5511941261921-1363718480", "2": "5511941261921-1365590692"},
    "seen_chat_keys": ["5511941261921-1363718480", "5511941261921-1365590692"],
    "seen_chats": {
        "5511941261921-1363718480": {"chat_key": "5511941261921-1363718480",
                                     "label": "Fam\u00edlia Marciana", "kind": "group",
                                     "chat_jid": "5511941261921-1363718480@g.us"},
        "5511941261921-1365590692": {"chat_key": "5511941261921-1365590692",
                                     "label": "Fam\u00edlia SP", "kind": "group",
                                     "chat_jid": "5511941261921-1365590692@g.us"},
    },
}


async def p13_group_enrolment():
    print("P13 — the group enrolment that failed live")

    # The exact action the model emitted.
    action = {"task": "setup.enroll", "chat_key": "Fam\u00edlia Marciana", "confirmed": False,
              "direction": "both"}
    patched, err = setup_resolve_gate("enroll", action, LIVE_GROUPS_STATE)
    check("the group NAME resolves to the id the resolver returned",
          err is None and patched["chat_key"] == "5511941261921-1363718480",
          detail=str(err or patched.get("chat_key")))
    check("and the write is enriched with the group's jid and kind",
          patched.get("chat_jid") == "5511941261921-1363718480@g.us"
          and patched.get("kind") == "group")
    check("accents and case do not matter",
          setup_resolve_gate("enroll", {"chat_key": "familia marciana", "direction": "both"},
                             LIVE_GROUPS_STATE)[0]["chat_key"] == "5511941261921-1363718480")
    check("the confirmation names the group, and says it is one",
          "Fam\u00edlia Marciana" in compose_enroll(action, LIVE_GROUPS_STATE)
          and "(group)" in compose_enroll(action, LIVE_GROUPS_STATE),
          detail=compose_enroll(action, LIVE_GROUPS_STATE))

    # The preferred path: the resolver now numbers its candidates like the list does.
    check("enrolling by the number from the resolve works",
          setup_resolve_gate("enroll", {"ordinal": 2, "direction": "inbound"},
                             LIVE_GROUPS_STATE)[0]["chat_key"] == "5511941261921-1365590692")

    # The rail is intact: only chats surfaced THIS loop, and never a coin toss.
    _, err = setup_resolve_gate("enroll", {"chat_key": "Some Other Group", "direction": "both"},
                                LIVE_GROUPS_STATE)
    check("a name that was never surfaced is still refused",
          err and err["error"] == "unresolved_id")
    dup = {"is_self_chat": True, "seen_chat_keys": ["a", "b"], "listed_chats": {},
           "seen_chats": {"a": {"label": "Fam\u00edlia"}, "b": {"label": "Fam\u00edlia"}}}
    _, err = setup_resolve_gate("enroll", {"chat_key": "Fam\u00edlia", "direction": "both"}, dup)
    check("two chats with the same name ask for the number instead of guessing",
          err and "number" in err["summary"], detail=str(err))
    _, err = setup_resolve_gate("enroll", {"chat_key": "Fam\u00edlia Marciana", "direction": "both"},
                                {"is_self_chat": False})
    check("and none of this works outside the self-chat",
          err and err["error"] == "not_self_chat")

    # The resolver publishes ordinals, which is what makes "1" addressable at all.
    chats = [{"kind": "group", "key": "g1", "jid": "g1@g.us", "label": "Fam\u00edlia Marciana",
              "last_ts": 1789215672},
             {"kind": "group", "key": "g2", "jid": "g2@g.us", "label": "Fam\u00edlia SP",
              "last_ts": 1788899006}]
    ev = FakeEvolution(chats=chats, groups=[{"key": "g1", "jid": "g1@g.us",
                                             "label": "Fam\u00edlia Marciana", "size": 9},
                                            {"key": "g2", "jid": "g2@g.us",
                                             "label": "Fam\u00edlia SP", "size": 4}])
    r = Roster()
    from app.tools.setup import RosterService
    svc = RosterService(Settings(MARY_TRIGGER_TAG="@lisa"), roster=r, evolution=ev)
    res = await svc.run("resolve", {"query": "familia marciana"})
    check("a group resolve publishes ordinals for its candidates",
          res["data"]["ordinals"] == {"1": "g1", "2": "g2"}, detail=str(res["data"].get("ordinals")))
    check("the better name match leads, recency notwithstanding",
          res["data"]["candidates"][0]["label"] == "Fam\u00edlia Marciana")

    from app.tools.setup import GUIDANCE
    check("the model is told to enrol a group BY NUMBER",
          "ordinal: 1" in GUIDANCE and "LEAVE `chat_key` OUT" in GUIDANCE)


# ============ P14 — a setup tag starts from nothing =======================================
#
# 2026-09-13: "@lisa setup" in a self-chat whose recent history was a previous, abandoned setup
# attempt came back mid-flow — first model call emitted setup.resolve for a group named in that
# old session, then proposed an enroll with chat_key "". Configuring the assistant is a form,
# not a conversation with history.

def _history(texts):
    return [{"id": f"h{i}", "from_me": True, "text": t, "push_name": "Marcelo",
             "ts": 1730000000 + i, "is_audio": False, "media_type": "text",
             "media_mimetype": None, "media_filename": None, "contact_cards": []}
            for i, t in enumerate(texts)]


OLD_ATTEMPT = ["@lisa setup", "1", "group name familia marciana", "1", "in&out", "yes",
               "the name is correct", "1", "Bbzao enrolled"]


async def p14_setup_starts_clean():
    print("P14 — a setup tag starts from nothing")
    ev = FakeEvolution()
    ev.history[OWNER_JID] = _history(OLD_ATTEMPT)
    reasoner = StubReasoner([{"actions": [{"task": "setup.list"}]}])
    deps, graph, ev, tr, roster = build(evolution=ev, reasoner=reasoner)

    st = await invoke(graph, text_upsert("@lisa setup", mid="NEW1"))
    check("only the triggering message is ingested",
          st.get("context_message_ids") == ["NEW1"], detail=str(st.get("context_message_ids")))
    seen = [m for m in (st.get("messages") or []) if getattr(m, "type", "") != "ai"]
    content = getattr(seen[0], "content", "") if seen else ""
    # One message, under its day divider and send time.
    check("the turn handed to the model is just that message",
          re.fullmatch(r"── [^\n]+ ──\n\d{2}:\d{2} Marcelo: @lisa setup", content) is not None,
          detail=repr(content))
    check("none of the abandoned attempt reaches the model",
          "familia marciana" not in str(reasoner.calls[0]["messages"]).lower()
          and "in&out" not in str(reasoner.calls[0]["messages"]))
    check("the cursor still skips the whole backlog",
          st.get("last_whatsapp_message_id") == "h8",
          detail=str(st.get("last_whatsapp_message_id")))

    # A continuation inside the loop still sees what happens IN the loop.
    ev.history[OWNER_JID].append(_history(["x"] * 10)[9])  # a later, unrelated message
    reasoner.replies.append({"actions": []})
    st = await invoke(graph, text_upsert("1", mid="NEW2"))
    check("a continuation is not wiped — the loop keeps its own messages",
          any("@lisa setup" in str(getattr(m, "content", ""))
              for m in (st.get("messages") or [])))

    # Everything else still seeds history as before.
    ev2 = FakeEvolution()
    ev2.history[OWNER_JID] = _history(["earlier chatter", "more chatter"])
    r2 = StubReasoner([{"actions": []}])
    deps2, graph2, ev2, _, _ = build(evolution=ev2, reasoner=r2)
    st = await invoke(graph2, text_upsert("@lisa what did I say earlier?", mid="Q1"))
    check("a NON-setup tag still gets the usual history window",
          len(st.get("context_message_ids") or []) > 1,
          detail=str(st.get("context_message_ids")))

    # And a setup tag in someone else's chat is not a setup tag at all.
    ev3 = FakeEvolution()
    ev3.history[MAE_JID] = _history(["oi", "tudo bem"])
    r3 = StubReasoner([{"actions": []}])
    deps3, graph3, ev3, _, _ = build(evolution=ev3, reasoner=r3)
    st = await invoke(graph3, text_upsert("@lisa setup", mid="C1", jid=MAE_JID), jid=MAE_JID)
    check("outside the self-chat the history seeds normally",
          len(st.get("context_message_ids") or []) > 1,
          detail=str(st.get("context_message_ids")))


# ============ P15 — the enroll schema forced an invented key ==============================
#
# 2026-09-13, two failures at the same final step. `chat_key` was REQUIRED on setup.enroll, so
# the enforced JSON left no way to enrol by ordinal without filling it — the model sent
# "__resolve_ordinal_1__" once and "" the next time, and the write gate refused both. A required
# field the caller cannot legitimately fill is a trap, not a contract.

async def p15_enroll_target():
    print("P15 — enrolling without inventing a key")
    st = LIVE_GROUPS_STATE
    key1 = "5511941261921-1363718480"

    b = [x for x in output_schema_for("setup")["properties"]["actions"]["items"]["anyOf"]
         if x["properties"]["task"]["const"] == "setup.enroll"][0]
    check("enroll no longer REQUIRES a chat_key",
          "chat_key" not in b["required"], detail=str(b["required"]))
    check("only the direction is genuinely required",
          set(b["required"]) == {"task", "direction"}, detail=str(b["required"]))
    check("and it can be targeted by ordinal", "ordinal" in b["properties"])

    # The two actions that actually failed.
    patched, err = setup_resolve_gate(
        "enroll", {"chat_key": "__resolve_ordinal_1__", "label": "Fam\u00edlia Marciana",
                   "direction": "both"}, st)
    check("a placeholder key falls back to the label the model got right",
          err is None and patched["chat_key"] == key1, detail=str(err or patched.get("chat_key")))
    patched, err = setup_resolve_gate("enroll", {"ordinal": 1, "direction": "both"}, st)
    check("an ordinal with NO chat_key at all now works",
          err is None and patched["chat_key"] == key1)
    patched, err = setup_resolve_gate(
        "enroll", {"chat_key": "", "label": "Fam\u00edlia SP", "direction": "inbound"}, st)
    check("an empty key falls back to the label too",
          err is None and patched["chat_key"] == "5511941261921-1365590692")

    # The rail did not soften.
    _, err = setup_resolve_gate("enroll", {"chat_key": "__nope__", "direction": "both"}, st)
    check("a key AND label that resolve to nothing are still refused",
          err and err["error"] == "unresolved_id")
    _, err = setup_resolve_gate("enroll", {"label": "Never Seen", "direction": "both"}, st)
    check("a label for a chat never surfaced is still refused",
          err and err["error"] == "unresolved_id")
    _, err = setup_resolve_gate("enroll", {"direction": "both"}, st)
    check("naming nothing whatsoever is still refused",
          err and err["error"] == "unresolved_id")
    dup = {"is_self_chat": True, "seen_chat_keys": ["a", "b"], "listed_chats": {},
           "seen_chats": {"a": {"label": "Fam\u00edlia"}, "b": {"label": "Fam\u00edlia"}}}
    _, err = setup_resolve_gate("enroll", {"label": "Fam\u00edlia", "direction": "both"}, dup)
    check("an ambiguous label still asks rather than guessing", err and "number" in err["summary"])

    check("the confirmation still names the right group",
          "Fam\u00edlia Marciana" in compose_enroll(
              {"chat_key": "__resolve_ordinal_1__", "label": "Fam\u00edlia Marciana",
               "direction": "both"}, st))

    sc = output_schema_for("setup")
    check("the schema is still inside Anthropic's caps",
          count_unions(sc) <= 16 and count_optionals(sc) <= 24,
          detail=f"{count_unions(sc)} unions / {count_optionals(sc)} optionals")

    from app.tools.setup import GUIDANCE
    check("the model is told to leave chat_key out entirely",
          "LEAVE `chat_key` OUT" in GUIDANCE and "never invent a value" in GUIDANCE)


# ============ P16 — "add" answers with the whole how-to, once ============================
#
# Saying "add" got a one-line back-and-forth that never mentioned the blanket rules, and was
# re-improvised differently each time. There is exactly one correct answer to "how do I add
# something", so it is written in code and delivered as a single message.

async def p16_help():
    print("P16 — the one-message how-to")
    out = fmt_help([], {})
    check("it is ONE message, not a question back", "?" not in out.split("\n")[0])
    check("it covers adding a contact by card",
          "contact card" in out and "*A contact*" in out)
    check("it covers adding a group by name", "*A group*" in out and "tell me the name" in out)
    check("it covers the blanket rules, which nothing else advertises",
          "*Everyone at once*" in out and "all contacts" in out and "all groups" in out)
    check("it explains that blanket and per-chat ADD UP",
          "on top of anything you set" in out)
    check("it lists the three directions, numbered",
          "1. *inbound*" in out and "2. *outbound*" in out and "3. *in & out*" in out)
    check("and it says how to change things later", "use the number on the row" in out)

    pt = fmt_help([], {"session_lang": "pt"})
    check("Portuguese gets the same structure, fully localised",
          "Como adicionar" in pt and "cart\u00e3o de contato" in pt
          and "todos os contatos" in pt and "Para mudar ou remover" in pt)
    check("the direction labels stay untranslated even in Portuguese",
          "inbound" in pt and "outbound" in pt and "in & out" in pt)

    sc = output_schema_for("setup")
    tasks = {b["properties"]["task"]["const"] for b in sc["properties"]["actions"]["items"]["anyOf"]}
    check("help is a real verb the model can call", "setup.help" in tasks)
    check("the schema is still inside the caps",
          count_unions(sc) <= 16 and count_optionals(sc) <= 24,
          detail=f"{count_unions(sc)} unions / {count_optionals(sc)} optionals")

    r = Roster()
    from app.tools.setup import RosterService
    svc = RosterService(Settings(MARY_TRIGGER_TAG="@lisa"), roster=r)
    res = await svc.run("help", {})
    check("the handler serves it without touching the roster", res["ok"])

    from app.tools.setup import GUIDANCE
    check("the model is told to call it and write nothing itself",
          "call `setup.help` and NOTHING else" in GUIDANCE
          and "Do not write that explanation yourself" in GUIDANCE)


# ============ P17 — exceptions to a blanket rule ==========================================
#
# "All contacts" on, and a few chats that must NOT be transcribed — in either direction, or in
# one. An exception is a value of `direction` (never / never_inbound / never_outbound) on the
# chat's own row, and it is the one thing that outranks the blanket rule.

ANA = "5500000000001"
ANA_JID = f"{ANA}@s.whatsapp.net"
ANA_LID = "900000000000001"
BIA = "5500000000002"
BIA_JID = f"{BIA}@s.whatsapp.net"


async def p17_exceptions():
    print("P17 — exceptions to a blanket rule")
    r = Roster()
    await r.upsert(make_scope(ALL_CONTACTS, "both"))
    await r.upsert(make_rule(chat_key=ANA, chat_jid=ANA_JID, direction="never", label="Ana",
                             alt_key=ANA_LID))
    check("never: her audio is not transcribed", r.should_transcribe([ANA], False) is None)
    check("never: mine to her is not either", r.should_transcribe([ANA], True) is None)
    check("the @lid twin of an excepted chat is excepted too",
          r.should_transcribe([ANA_LID], False) is None
          and r.should_transcribe([None, ANA_LID], True) is None)
    check("everyone else still follows the blanket rule",
          (r.should_transcribe([BIA], False) or {}).get("chat_key") == ALL_CONTACTS
          and bool(r.should_transcribe([BIA], True)))

    await r.set_direction(ANA, "never_inbound")
    check("never inbound: her audio stays out", r.should_transcribe([ANA], False) is None)
    check("never inbound: mine still follows the blanket rule",
          (r.should_transcribe([ANA], True) or {}).get("chat_key") == ALL_CONTACTS)
    await r.set_direction(ANA, "never_outbound")
    check("never outbound: mine stays out", r.should_transcribe([ANA], True) is None)
    check("never outbound: hers still follows the blanket rule",
          bool(r.should_transcribe([ANA], False)))

    # An exception on one identity beats an enrolment on the other.
    await r.upsert(make_rule(chat_key="twin-a", chat_jid="twin-a@s.whatsapp.net",
                             direction="both"))
    await r.upsert(make_rule(chat_key="twin-b", chat_jid="twin-b@s.whatsapp.net",
                             direction="never"))
    check("an exception wins whichever identity it is found under",
          r.should_transcribe(["twin-a", "twin-b"], False) is None
          and r.should_transcribe(["twin-b", "twin-a"], False) is None)

    await r.upsert(make_scope(ALL_GROUPS, "inbound"))
    await r.upsert(make_rule(chat_key="g-quiet", chat_jid="g-quiet@g.us", direction="never",
                             kind="group", label="Quiet"))
    check("a group can be an exception to all groups",
          r.should_transcribe(["g-quiet"], False, "group") is None
          and bool(r.should_transcribe(["g-other"], False, "group")))

    await r.remove(ANA)
    check("removing the exception puts the chat back under the blanket rule",
          bool(r.should_transcribe([ANA], False)) and bool(r.should_transcribe([ANA], True)))

    alone = Roster()
    await alone.upsert(make_rule(chat_key=ANA, chat_jid=ANA_JID, direction="never"))
    check("an exception with no blanket rule transcribes nothing",
          alone.should_transcribe([ANA], False) is None
          and alone.should_transcribe([ANA], True) is None)
    check("the exception words normalise",
          normalize_direction("never") == "never" and normalize_direction("nunca") == "never"
          and normalize_direction("never inbound") == "never_inbound"
          and normalize_direction("never_outbound") == "never_outbound")
    # What makes a rollback safe: a build that only knows the three directions compares the
    # stored value against inbound/outbound/both, and an exception is none of them.
    check("an exception is stored as a value no older build reads as an enrolment",
          all(d not in ("inbound", "outbound", "both")
              for d in ("never", "never_inbound", "never_outbound")))

    # --- a voice note that arrives with no phone number on it --------------------------------
    #
    # Production, 30 days to 2026-12-07: every 1:1 voice note is addressed by an opaque @lid, and
    # 25 of 385 carried no phone number beside it. A contact is excepted by phone, so those are
    # the ones an exception would have missed.
    OTHER_LID = "900000000000002"
    blind = Roster()
    await blind.upsert(make_scope(ALL_CONTACTS, "both"))
    await blind.upsert(make_rule(chat_key=ANA, chat_jid=ANA_JID, direction="never_inbound"))
    check("a chat with no phone on it might be the excepted one, so it is left alone",
          blind.should_transcribe([OTHER_LID], False, anonymous=True) is None)
    check("only in the direction the exception blocks",
          bool(blind.should_transcribe([OTHER_LID], True, anonymous=True)))
    check("a chat that IS identified is not held back by it",
          bool(blind.should_transcribe([BIA], False)))
    check("a pair that names no rule teaches nothing",
          blind.learn_twin([OTHER_LID, BIA]) is None and blind.learn_twin([ANA]) is None)
    learned = blind.learn_twin([ANA_LID, ANA])
    check("a message carrying both identities teaches the exception its twin",
          (learned or {}).get("alt_key") == ANA_LID and blind.get(ANA)["alt_key"] == ANA_LID)
    check("from then on her @lid alone is enough to leave her out",
          blind.should_transcribe([ANA_LID], False, anonymous=True) is None)
    check("and other chats with no phone on them are transcribed again",
          (blind.should_transcribe([OTHER_LID], False, anonymous=True) or {}).get("chat_key")
          == ALL_CONTACTS)
    check("learning it twice changes nothing", blind.learn_twin([ANA, ANA_LID]) is None)
    await blind.upsert(make_rule(chat_key=BIA, chat_jid=BIA_JID, direction="inbound"))
    check("two rules seen together are never merged into one",
          blind.learn_twin([ANA, BIA]) is None and blind.get(BIA)["alt_key"] is None)

    class FakeStore:
        """The durable tier, as far as the roster uses it."""
        def __init__(self, rows):
            self.rows = {r["chat_key"]: dict(r) for r in rows}
            self.alts: list[tuple] = []
            self.fail = False

        async def list_rules(self):
            return [dict(r) for r in self.rows.values()]

        async def set_alt(self, key, alt):
            if self.fail:
                raise RuntimeError("db down")
            self.alts.append((key, alt))
            self.rows[key]["alt_key"] = alt

    store = FakeStore([make_scope(ALL_CONTACTS, "both"),
                       make_rule(chat_key=ANA, chat_jid=ANA_JID, direction="never")])
    stored = Roster(store=store)
    await stored.refresh(force=True)
    stored.learn_twin([ANA_LID, ANA])
    store.fail = True
    try:
        await stored.flush_twins()
    except RuntimeError:
        pass
    await stored.refresh(force=True)
    check("a twin that could not be stored yet survives a reload of the roster",
          stored.should_transcribe([ANA_LID], False, anonymous=True) is None)
    store.fail = False
    await stored.flush_twins()
    check("and is written to the row at the next flush, once",
          store.alts == [(ANA, ANA_LID)] and store.rows[ANA]["direction"] == "never",
          detail=str(store.alts))
    await stored.flush_twins()
    check("a stored twin is not written again", len(store.alts) == 1)

    # --- the handler -----------------------------------------------------------------------
    from app.tools.setup import RosterService

    class LidEvolution(FakeEvolution):
        async def lid_twin(self, phone_jid):
            return ANA_LID if phone_jid == ANA_JID else None

    r3 = Roster()
    svc3 = RosterService(Settings(MARY_TRIGGER_TAG="@lisa"), roster=r3, evolution=LidEvolution())
    await svc3.run("enroll", {"chat_key": ANA, "direction": "never", "label": "Ana"})
    check("saving a contact looks its @lid up, so the exception holds from the first message",
          (r3.get(ANA) or {}).get("alt_key") == ANA_LID, detail=str(r3.get(ANA)))
    await svc3.run("enroll", {"chat_key": BIA, "direction": "never", "label": "Bia"})
    check("a contact with no @lid on record is saved all the same",
          (r3.get(BIA) or {}).get("direction") == "never" and r3.get(BIA)["alt_key"] is None)

    r2 = Roster()
    svc = RosterService(Settings(MARY_TRIGGER_TAG="@lisa"), roster=r2)
    res = await svc.run("enroll", {"chat_key": "all_contacts", "direction": "never"})
    check("a blanket rule cannot be an exception",
          not res["ok"] and res["error"] == "invalid_direction" and r2.get(ALL_CONTACTS) is None,
          detail=res.get("summary", "")[:60])

    res = await svc.run("enroll", {"chat_key": ANA, "direction": "never", "label": "Ana"})
    check("an exception is saved through the normal enroll verb",
          res["ok"] and (r2.get(ANA) or {}).get("direction") == "never")
    out = fmt_enroll([res], {})
    check("with no blanket rule the receipt says it changes nothing yet",
          "Ana → never" in out and "All contacts* is off" in out, detail=out)

    await svc.run("enroll", {"chat_key": "all_contacts", "direction": "outbound"})
    res = await svc.run("update", {"chat_key": ANA, "direction": "never_inbound"})
    out = fmt_update([res], {})
    check("an exception the blanket rule does not reach says so too",
          "never inbound" in out and "outbound only" in out, detail=out)
    res = await svc.run("update", {"chat_key": ANA, "direction": "never_outbound"})
    out = fmt_update([res], {})
    check("an exception that bites is a plain receipt",
          out == "Done. Ana → never outbound.", detail=out)
    # The trap the other way round: "only mine with her", saved as a plain direction.
    res = await svc.run("update", {"chat_key": ANA, "direction": "outbound"})
    out = fmt_update([res], {})
    check("a direction the blanket rule already covers is called out as changing nothing",
          "Ana → outbound." in out and "already outbound, so this changes nothing" in out
          and '"never inbound"' in out, detail=out)
    res = await svc.run("update", {"chat_key": ANA, "direction": "both"})
    check("a direction that ADDS to the blanket rule is a plain receipt",
          fmt_update([res], {}) == "Done. Ana → in & out.", detail=fmt_update([res], {}))
    await svc.run("update", {"chat_key": ANA, "direction": "never_outbound"})
    res = await svc.run("update", {"chat_key": "all_contacts", "direction": "never"})
    check("a blanket rule cannot be edited into an exception either",
          not res["ok"] and (r2.get(ALL_CONTACTS) or {}).get("direction") == "outbound")

    # --- the list ---------------------------------------------------------------------------
    await svc.run("enroll", {"chat_key": BIA, "direction": "both", "label": "Bia"})
    await svc.run("enroll", {"chat_key": "g-quiet", "chat_jid": "g-quiet@g.us",
                             "direction": "never", "label": "Quiet"})
    listed = await svc.run("list", {})
    check("exceptions are numbered last, after contacts and groups",
          listed["data"]["ordinals"] == {"1": BIA, "2": ANA, "3": "g-quiet"},
          detail=str(listed["data"]["ordinals"]))
    out = fmt_list([listed], {})
    check("they sit under their own title",
          out.index("*Contacts*") < out.index("*Exceptions*")
          and " 2. Ana" in out.split("*Exceptions*")[1], detail=out)
    check("an excepted chat is not listed among the transcribed contacts",
          "Ana" not in out.split("*Exceptions*")[0])
    check("a group there says it is a group", "Quiet (group)" in out)
    check("the list says how to leave a chat out", '"edit 1 to never"' in out)
    out_pt = fmt_list([listed], {"lang": "pt"})
    check("in Portuguese too", "*Exceções*" in out_pt and "Quiet (grupo)" in out_pt)

    state = {"is_self_chat": True, "listed_chats": listed["data"]["ordinals"],
             "seen_chat_keys": listed["data"]["seen_keys"],
             "seen_chats": {x["chat_key"]: x for b in ("contacts", "groups", "exceptions")
                            for x in listed["data"][b]}}
    card = compose_remove({"ordinal": 2}, state)
    check("removing an exception is asked as what it is — she is transcribed AGAIN",
          "exception" in card and "back to following *All contacts*" in card
          and "stops being transcribed" not in card, detail=card)
    card = compose_remove({"ordinal": 3}, state)
    check("a group's exception names all groups", "*All groups*" in card, detail=card)
    card = compose_update({"ordinal": 1, "direction": "never"}, state)
    check("turning a listed chat into an exception says what never means",
          "change in & out → *never*" in card and "even with *All contacts* on" in card,
          detail=card)
    card = compose_update({"ordinal": 2, "direction": "both"}, state)
    check("and turning one back is an ordinary change",
          "change never outbound → *in & out*?" in card and "won't" not in card, detail=card)

    gone = await svc.run("remove", {"chat_key": ANA})
    out = fmt_remove([gone], {})
    check("the receipt says the exception is gone, not that the chat left the list",
          out.startswith("Removed. Ana is no longer an exception."), detail=out[:60])
    again = await svc.run("list", {})
    check("the re-list after a removal numbers the rows exactly as the list does",
          fmt_list([again], {}) in out)

    # --- the schema the model is held to ----------------------------------------------------
    sc = output_schema_for("setup")
    enums = [b["properties"]["direction"]["enum"]
             for b in sc["properties"]["actions"]["items"]["anyOf"]
             if "direction" in b["properties"]]
    check("enroll and update both accept the three exceptions",
          len(enums) == 2 and all({"never", "never_inbound", "never_outbound"} <= set(e)
                                  for e in enums), detail=str(enums))
    check("and they cost the schema nothing",
          count_unions(sc) <= 16 and count_optionals(sc) == 21,
          detail=f"{count_unions(sc)} unions / {count_optionals(sc)} optionals")
    help_en = fmt_help([], {})
    check("the how-to covers exceptions", "*Exceptions*" in help_en and "never" in help_en)

    # --- "only mine with her", sent as a plain direction --------------------------------------
    #
    # Live, 2026-12-07: for "não transcreve os dela, só os meus" the model sent `outbound` in
    # one run out of five. Under all contacts in & out that changes nothing, so it is held back
    # before its card and the model is told which value means it.
    class _H:  # the handler, as far as the check reads it
        def __init__(self, roster):
            self.roster = roster

    async def look(roster, action, state=None):
        st = {"seen_chat_keys": [ANA, BIA, "g-quiet"], "seen_chats": {}, **(state or {})}
        return await setup_no_effect_check(
            {"task": "setup.enroll", **action}, st,
            {"handler": _H(roster), "settings": Settings(MARY_TRIGGER_TAG="@lisa")})

    rb = Roster()
    await rb.upsert(make_scope(ALL_CONTACTS, "both"))
    found = await look(rb, {"chat_key": ANA, "direction": "outbound", "label": "Ana"})
    check("a direction the blanket rule already covers is held back before its card",
          bool(found and found["hold"]), detail=str(found)[:80])
    check("the model is told which value leaves a side out",
          "never_inbound" in found["note"] and "never_outbound" in found["note"]
          and "All contacts is already in & out" in found["note"], detail=found["note"][:120])
    check("and he is told in his own words if the model cannot be asked again",
          "changes nothing" in found["say"] and '"never inbound"' in found["say"])
    found = await look(rb, {"chat_key": ANA, "direction": "never_inbound"})
    check("an exception is never held back", found is None)
    found = await look(rb, {"chat_key": "all_contacts", "direction": "inbound"})
    check("nor is a change to the blanket rule itself", found is None)
    await rb.upsert(make_rule(chat_key=ANA, chat_jid=ANA_JID, direction="never", label="Ana"))
    found = await look(rb, {"chat_key": ANA, "direction": "both"})
    check("lifting an exception by editing it is a real change, so it goes to its card",
          found is None)
    await rb.upsert(make_scope(ALL_CONTACTS, "outbound"))
    found = await look(rb, {"chat_key": BIA, "direction": "both"})
    check("a direction that adds a side to the blanket rule goes to its card", found is None)
    found = await look(rb, {"chat_key": BIA, "direction": "outbound"})
    check("the same side as the blanket rule is held back too", bool(found and found["hold"]))
    found = await look(Roster(), {"chat_key": BIA, "direction": "outbound"})
    check("with no blanket rule there is nothing to hold back", found is None)
    await rb.upsert(make_scope(ALL_GROUPS, "both"))
    found = await look(rb, {"chat_key": "g-quiet", "direction": "inbound"},
                       {"seen_chats": {"g-quiet": {"kind": "group", "label": "Quiet"}}})
    check("a group is measured against all groups",
          bool(found and found["hold"]) and "All groups" in found["note"])
    told = {"messages": [
        {"role": "user", "content": "[setup.enroll not proposed] " + found["note"]},
        {"role": "assistant", "content": "It changes nothing while All groups is on. Add anyway?"},
        {"role": "user", "content": "yes add it"}],
        "seen_chats": {"g-quiet": {"kind": "group", "label": "Quiet"}}}
    again = await look(rb, {"chat_key": "g-quiet", "direction": "inbound"}, told)
    check("told once, and he still wants it listed: the card goes out",
          again is not None and again["hold"] is False and again["trace"].get("anyway") is True)

    # Through the graph: the held-back write goes back to the model, whose second answer is
    # the exception, and THAT is the card he sees.
    reasoner = StubReasoner([
        {"actions": [{"task": "setup.list"}]},
        {"actions": [{"task": "setup.enroll", "chat_key": ANA, "direction": "outbound",
                      "label": "Ana", "confirmed": False}]},
        {"actions": [{"task": "setup.enroll", "chat_key": ANA, "direction": "never_inbound",
                      "label": "Ana", "confirmed": False}]},
    ])
    deps, graph, ev, tr, roster = build(reasoner=reasoner)
    await roster.upsert(make_scope(ALL_CONTACTS, "both"))
    ev.history[OWNER_JID] = [
        {"id": "y1", "from_me": True, "text": "", "push_name": "Marcelo", "ts": 1730000001,
         "is_audio": False, "media_type": "text", "media_mimetype": None, "media_filename": None,
         "contact_cards": [{"name": "Ana", "number": ANA}]}]
    await invoke(graph, text_upsert("@lisa setup", mid="y0"))
    st = await invoke(graph, card_upsert(mid="y1", name="Ana", number=ANA))
    card = st.get("reply") or ""
    check("the no-op is never shown to him — the card is the exception that does what he meant",
          "*never inbound*" in card and "outbound*" not in card.replace("never", ""),
          detail=card)
    check("the model was asked again, with the reason",
          len(reasoner.calls) == 3
          and any("changes nothing" in str(m.get("content") if isinstance(m, dict)
                                           else getattr(m, "content", ""))
                  for m in reasoner.calls[-1]["messages"]))
    check("and the held proposal is the exception",
          (st.get("pending_action") or {}).get("direction") == "never_inbound")

    # --- through the real graph: all contacts on, one chat left out --------------------------
    reasoner = StubReasoner([
        {"actions": [{"task": "setup.list"}]},
        {"actions": [{"task": "setup.enroll", "chat_key": ANA, "direction": "never",
                      "label": "Ana", "confirmed": False}]},
        {"actions": [{"task": "setup.list"}]},
        {"actions": [{"task": "setup.update", "ordinal": 1, "direction": "never_inbound",
                      "confirmed": False}]},
        {"actions": [{"task": "setup.remove", "ordinal": 1, "confirmed": False}]},
    ])
    deps, graph, ev, tr, roster = build(reasoner=reasoner)
    await roster.upsert(make_scope(ALL_CONTACTS, "both"))
    ev.history[OWNER_JID] = [
        {"id": "x1", "from_me": True, "text": "", "push_name": "Marcelo", "ts": 1730000001,
         "is_audio": False, "media_type": "text", "media_mimetype": None, "media_filename": None,
         "contact_cards": [{"name": "Ana", "number": ANA}]}]

    await invoke(graph, audio_upsert(mid="e0", jid=ANA_JID, from_me=False), jid=ANA_JID)
    check("before the exception, all contacts transcribes her", len(ev.sent) == 1)
    ev.sent.clear()

    await invoke(graph, text_upsert("@lisa setup", mid="x0"))
    st = await invoke(graph, card_upsert(mid="x1", name="Ana", number=ANA))
    card = st.get("reply") or ""
    check("the card he approves calls it an exception and names the blanket rule",
          "*Ana*" in card and "exception" in card and "*never*" in card
          and "even with *All contacts* on" in card, detail=card)
    check("nothing is written before his yes", roster.get(ANA) is None)
    st = await invoke(graph, text_upsert("yes", mid="x2"))
    check("his yes saves the exception", (roster.get(ANA) or {}).get("direction") == "never",
          detail=str(roster.get(ANA)))
    check("the receipt is plain — the blanket rule is on, so it bites",
          (st.get("reply") or "").endswith("\n\nDone. Ana → never."),
          detail=st.get("reply") or "")

    ev.sent.clear()
    await invoke(graph, audio_upsert(mid="e1", jid=ANA_JID, from_me=False), jid=ANA_JID)
    await invoke(graph, audio_upsert(mid="e2", jid=ANA_JID, from_me=True), jid=ANA_JID)
    # Her @lid with NO phone beside it, before the roster has ever seen the two together.
    await invoke(graph, audio_upsert(mid="e2b", jid=f"{ANA_LID}@lid", from_me=False),
                 jid=f"{ANA_LID}@lid")
    await invoke(graph, audio_upsert(mid="e3", jid=f"{ANA_LID}@lid", from_me=False,
                                     alt=ANA_JID), jid=f"{ANA_LID}@lid")
    await invoke(graph, audio_upsert(mid="e3b", jid=f"{ANA_LID}@lid", from_me=False),
                 jid=f"{ANA_LID}@lid")
    check("her chat is silent both ways, under either identity, with or without her number",
          not ev.sent, detail=str(ev.sent)[:120])
    check("and none of it reached the provider",
          not {"e1", "e2", "e2b", "e3", "e3b"} & set(tr.calls))
    check("the gate learned her @lid from the message that carried both",
          (roster.get(ANA) or {}).get("alt_key") == ANA_LID)
    await invoke(graph, audio_upsert(mid="e4", jid=BIA_JID, from_me=False), jid=BIA_JID)
    check("another contact is still transcribed", len(ev.sent) == 1)
    await invoke(graph, audio_upsert(mid="e4b", jid="900000000000002@lid", from_me=False),
                 jid="900000000000002@lid")
    check("so is a chat with no number on it, now that hers is known", len(ev.sent) == 2)

    # edit 1 to never inbound: my audio to her comes back, hers stays out
    st = await invoke(graph, text_upsert("@lisa setup list", mid="x3"))
    check("the list shows her under Exceptions, numbered",
          "*Exceptions*" in (st.get("reply") or "") and " 1. Ana" in (st.get("reply") or ""),
          detail=st.get("reply") or "")
    st = await invoke(graph, text_upsert("edit 1 to never inbound", mid="x4"))
    check("the edit is confirmed first",
          "never → *never inbound*" in (st.get("reply") or ""), detail=st.get("reply") or "")
    await invoke(graph, text_upsert("yes", mid="x5"))
    ev.sent.clear()
    await invoke(graph, audio_upsert(mid="e5", jid=ANA_JID, from_me=False), jid=ANA_JID)
    check("never inbound: hers is still silent", not ev.sent)
    await invoke(graph, audio_upsert(mid="e6", jid=ANA_JID, from_me=True), jid=ANA_JID)
    check("never inbound: mine is transcribed again", len(ev.sent) == 1)

    # remove 1: back under all contacts
    st = await invoke(graph, text_upsert("remove 1", mid="x6"))
    check("removing it is asked as going back to all contacts",
          "back to following *All contacts*" in (st.get("reply") or ""),
          detail=st.get("reply") or "")
    st = await invoke(graph, text_upsert("yes", mid="x7"))
    check("the row is gone", roster.get(ANA) is None)
    ev.sent.clear()
    await invoke(graph, audio_upsert(mid="e7", jid=ANA_JID, from_me=False), jid=ANA_JID)
    check("and she is transcribed again", len(ev.sent) == 1)


async def main() -> None:
    for fn in (p1_roster, p2_auto, p3_delivery, p4_window, p5_setup_structure,
               p6_cards_and_groups, p7_gates, p8_crud, p9_list_render,
               p10_live_regressions, p11_scopes, p12_layout, p13_group_enrolment,
               p14_setup_starts_clean, p15_enroll_target, p16_help, p17_exceptions):
        await fn()
        print()
    total = _checks["pass"] + _checks["fail"]
    print(f"{_checks['pass']}/{total} passed, {_checks['fail']} failed")
    sys.exit(1 if _checks["fail"] else 0)


if __name__ == "__main__":
    asyncio.run(main())
