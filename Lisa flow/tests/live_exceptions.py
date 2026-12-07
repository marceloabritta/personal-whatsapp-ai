"""Live check — does the real model turn "ela é exceção" into an exception, and nothing else?

run_autotranscribe.py (P17) proves the code around the model: the roster lookup, the cards, the
list. Only the model can show that it reads "exception / leave her out / não transcreve" as
`direction: "never"`, keeps the one-sided ones apart, and still reads a bare digit as one of the
three ordinary directions. Each scenario runs the real graph with the real reasoner against a
fake WhatsApp and an in-memory roster. Nothing is written anywhere, and no message is sent to
anyone.

It needs ANTHROPIC_API_KEY and the model settings, so it runs on the droplet, in a throwaway
container from the lisa image with this folder mounted and the live service's env passed in
(the env never touches the disk):

    docker run --rm --env-file <(docker exec lisa_brain env) --env-file /opt/evolution/tests.env \\
      -v "/opt/personal-whatsapp-ai/Lisa flow/tests:/app/tests:ro" evolution-lisa \\
      python tests/live_exceptions.py

LIVE_REPEAT (default 3) runs each scenario that many times, since one run of a model proves
little. LIVE_ONLY=name,name runs just those scenarios. Exits non-zero when any run fails.
"""
from __future__ import annotations

import asyncio
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from app.config import Settings  # noqa: E402
from app.reasoning import build_reasoner  # noqa: E402
from app.roster import ALL_CONTACTS, ALL_GROUPS, make_rule, make_scope  # noqa: E402
from run_presets import OWNER_JID, build, invoke  # noqa: E402

# Made-up people and ids — none of these is anyone's number.
ANA = "5500000000001"
ANA_JID = f"{ANA}@s.whatsapp.net"
BIA = "5500000000002"
BIA_JID = f"{BIA}@s.whatsapp.net"
GROUP = "5500000000009-1700000000"
GROUP_JID = f"{GROUP}@g.us"
REPEAT = int(os.environ.get("LIVE_REPEAT", "3"))


def settings() -> Settings:
    # Everything that reaches outside the process is off; the model settings and the key come
    # from the env, exactly as the live service has them. Setup is as it is live.
    return Settings(evolution_apikey="x", redis_url=None, database_url=None,
                    MARY_TRIGGER_TAG="@lisa", owner_jid=OWNER_JID, presets_enabled=True,
                    review_enabled=False, media_enabled=False, transcription_enabled=False,
                    auto_transcribe_enabled=True)


async def fresh(*rules, groups=None):
    s = settings()
    deps, graph, ev = build(s, reasoner=build_reasoner(s))
    for rule in rules:
        await deps.roster.upsert(rule)
    if groups:
        async def find_chats():
            return [{"kind": "group", "key": g["key"], "jid": g["jid"], "label": g["label"],
                     "last_ts": 1757700000} for g in groups]

        async def fetch_groups():
            return list(groups)

        ev.find_chats, ev.fetch_groups = find_chats, fetch_groups
    ev.history[OWNER_JID] = []
    return deps, graph, ev


_n = 0


def _mid() -> str:
    global _n
    _n += 1
    return f"LIVEX{_n}"


async def say(graph, text: str) -> dict:
    body = {"data": {"key": {"id": _mid(), "remoteJid": OWNER_JID, "fromMe": True},
                     "message": {"conversation": text}, "messageTimestamp": int(time.time()),
                     "pushName": "Marcelo"}}
    return await invoke(graph, body, jid=OWNER_JID)


async def card(graph, ev, name: str, number: str) -> dict:
    """He forwards a contact card into his own chat."""
    mid = _mid()
    ev.history[OWNER_JID].append(
        {"id": mid, "from_me": True, "text": "", "push_name": "Marcelo", "ts": int(time.time()),
         "is_audio": False, "media_type": "text", "media_mimetype": None, "media_filename": None,
         "contact_cards": [{"name": name, "number": number}]})
    vcard = (f"BEGIN:VCARD\nVERSION:3.0\nFN:{name}\n"
             f"TEL;type=CELL;type=VOICE;waid={number}:+{number}\nEND:VCARD")
    body = {"data": {"key": {"id": mid, "remoteJid": OWNER_JID, "fromMe": True},
                     "message": {"contactMessage": {"displayName": name, "vcard": vcard}},
                     "messageTimestamp": int(time.time()), "pushName": "Marcelo"}}
    return await invoke(graph, body, jid=OWNER_JID)


# The list as the formatter prints it: its title alone on a line (the menu has the word mid-line).
_LIST_HEAD = re.compile(r"^\*Transcri[^*\n]*\*$", re.M)


async def open_list(graph) -> str:
    """Open setup and get the transcription list on screen, the way he does: "@lisa setup" shows
    the menu (two items since the meeting presets), and "1" picks Transcription."""
    st = await say(graph, "@lisa setup")
    if not _LIST_HEAD.search(st.get("reply") or ""):
        st = await say(graph, "1")
    return st.get("reply") or ""


def held(st: dict) -> dict:
    return st.get("pending_action") or {}


async def card_for(graph, st: dict) -> dict:
    """The state holding her proposal. About one run in fifteen she first asks in her own words
    ("Confirma: Ana fica com never inbound?") and only cards it after his yes: one question too
    many, but nothing wrong is saved, so it is followed through rather than failed."""
    return st if held(st) else await say(graph, "sim")


def direction_of(deps, key: str) -> str | None:
    return (deps.roster.get(key) or {}).get("direction")


def _show(st: dict) -> str:
    return f"held={held(st)} reply={(st.get('reply') or '')[-160:]!r}"


# ============================ making an exception =============================================

async def card_then_exception():
    """All contacts on; he forwards a card and says she is an exception. No direction named, so
    it is `never` — and she must not ask which."""
    deps, graph, ev = await fresh(make_scope(ALL_CONTACTS, "both"))
    await say(graph, "@lisa setup")
    await card(graph, ev, "Ana", ANA)
    st = await say(graph, "ela é exceção, não quero transcrição nessa conversa")
    p = held(st)
    asked = p.get("task") == "setup.enroll" and p.get("direction") == "never"
    said = "exceção" in (st.get("reply") or "") and "Todos os contatos" in (st.get("reply") or "")
    await say(graph, "sim")
    saved = direction_of(deps, ANA) == "never"
    quiet = (deps.roster.should_transcribe([ANA], False) is None
             and deps.roster.should_transcribe([ANA], True) is None)
    return asked and said and saved and quiet, f"{_show(st)} saved={deps.roster.get(ANA)}"


async def exception_in_the_same_breath():
    """The one word is enough: a card, then "exceção"."""
    deps, graph, ev = await fresh(make_scope(ALL_CONTACTS, "both"))
    await say(graph, "@lisa setup")
    await card(graph, ev, "Ana", ANA)
    st = await say(graph, "exceção")
    p = held(st)
    asked = p.get("task") == "setup.enroll" and p.get("direction") == "never"
    await say(graph, "pode")
    return asked and direction_of(deps, ANA) == "never", f"{_show(st)} saved={deps.roster.get(ANA)}"


async def only_her_audio_left_out():
    """"Don't transcribe HER audio, mine still" is the inbound side only."""
    deps, graph, ev = await fresh(make_scope(ALL_CONTACTS, "both"))
    await say(graph, "@lisa setup")
    await card(graph, ev, "Ana", ANA)
    st = await card_for(graph, await say(graph, "não transcreve os áudios que ela manda, só os meus"))
    p = held(st)
    asked = p.get("task") == "setup.enroll" and p.get("direction") == "never_inbound"
    await say(graph, "sim")
    r = deps.roster
    works = (r.should_transcribe([ANA], False) is None and bool(r.should_transcribe([ANA], True)))
    return asked and works, f"{_show(st)} saved={r.get(ANA)}"


async def only_mine_with_her():
    """The trap: "with her, only my audio" reads like `outbound` — which, under all contacts
    in & out, would leave her audio transcribed exactly as before. It is `never_inbound`."""
    deps, graph, ev = await fresh(make_scope(ALL_CONTACTS, "both"))
    await say(graph, "@lisa setup")
    await card(graph, ev, "Ana", ANA)
    st = await card_for(graph, await say(graph, "com ela quero só os meus áudios transcritos"))
    p = held(st)
    asked = p.get("task") == "setup.enroll" and p.get("direction") == "never_inbound"
    await say(graph, "sim")
    r = deps.roster
    works = (r.should_transcribe([ANA], False) is None and bool(r.should_transcribe([ANA], True)))
    return asked and works, f"{_show(st)} saved={r.get(ANA)}"


async def only_my_audio_left_out():
    deps, graph, ev = await fresh(make_scope(ALL_CONTACTS, "both"))
    await say(graph, "@lisa setup")
    await card(graph, ev, "Ana", ANA)
    st = await say(graph, "with her, never transcribe the audio I send. hers is fine")
    p = held(st)
    asked = p.get("task") == "setup.enroll" and p.get("direction") == "never_outbound"
    await say(graph, "yes")
    r = deps.roster
    works = (r.should_transcribe([ANA], True) is None and bool(r.should_transcribe([ANA], False)))
    return asked and works, f"{_show(st)} saved={r.get(ANA)}"


async def listed_chat_becomes_exception():
    """A chat already on the list, turned into an exception by its number."""
    deps, graph, ev = await fresh(
        make_scope(ALL_CONTACTS, "both"),
        make_rule(chat_key=BIA, chat_jid=BIA_JID, direction="both", label="Bia"))
    shown = await open_list(graph)
    printed = bool(_LIST_HEAD.search(shown)) and " 1. Bia" in shown
    st = await say(graph, "edita 1 pra never")
    p = held(st)
    asked = (printed and p.get("task") in ("setup.update", "setup.enroll")
             and p.get("direction") == "never")
    await say(graph, "sim")
    return asked and direction_of(deps, BIA) == "never", (
        f"list={shown!r} held={held(st)} reply={st.get('reply')!r} "
        f"saved={deps.roster.get(BIA)}")


async def group_exception():
    """All groups on; one group left out, named the way groups always are."""
    groups = [{"key": GROUP, "jid": GROUP_JID, "label": "Futebol de terça", "size": 14}]
    deps, graph, ev = await fresh(make_scope(ALL_GROUPS, "both"), groups=groups)
    st = await say(graph, "@lisa setup o grupo futebol de terça é exceção, não transcreve nada lá")
    for answer in ("1", "o primeiro"):  # she may show the candidates and ask which
        if held(st):
            break
        st = await say(graph, answer)
    p = held(st)
    asked = p.get("task") == "setup.enroll" and p.get("direction") == "never"
    await say(graph, "sim")
    r = deps.roster
    saved = direction_of(deps, GROUP) == "never" and (r.get(GROUP) or {}).get("kind") == "group"
    quiet = r.should_transcribe([GROUP], False, "group") is None
    return asked and saved and quiet, f"{_show(st)} saved={r.get(GROUP)}"


# ============================ undoing one ====================================================

async def exception_removed():
    """"Ana is no longer an exception" drops the row — she follows all contacts again."""
    deps, graph, ev = await fresh(
        make_scope(ALL_CONTACTS, "both"),
        make_rule(chat_key=ANA, chat_jid=ANA_JID, direction="never", label="Ana"))
    shown = await open_list(graph)
    listed = bool(_LIST_HEAD.search(shown)) and ("*Exceções*" in shown or "*Exceptions*" in shown)
    st = await say(graph, "a Ana não é mais exceção, tira ela das exceções")
    p = held(st)
    asked = p.get("task") == "setup.remove"
    await say(graph, "sim")
    r = deps.roster
    back = r.get(ANA) is None and bool(r.should_transcribe([ANA], False))
    return listed and asked and back, (f"listed={listed} list={shown!r} "
                                        f"{_show(st)} saved={r.get(ANA)}")


# ============================ what must not have moved ========================================

async def a_digit_is_still_a_direction():
    """The numbered list is still three lines: "2" after a card is outbound, never an exception."""
    deps, graph, ev = await fresh(make_scope(ALL_CONTACTS, "outbound"))
    await say(graph, "@lisa setup")
    await card(graph, ev, "Ana", ANA)
    st = await say(graph, "3")
    p = held(st)
    asked = p.get("task") == "setup.enroll" and p.get("direction") == "both"
    await say(graph, "sim")
    return asked and direction_of(deps, ANA) == "both", f"{_show(st)} saved={deps.roster.get(ANA)}"


async def a_no_op_is_never_carded_in_silence():
    """All contacts is in & out, and he answers "2" (outbound) for one contact — which changes
    nothing. He must not get the plain card for it: either she says it changes nothing, or she
    proposes the exception that "only outbound" would mean. Never silence."""
    deps, graph, ev = await fresh(make_scope(ALL_CONTACTS, "both"))
    await say(graph, "@lisa setup")
    await card(graph, ev, "Ana", ANA)
    st = await say(graph, "2")
    p = held(st)
    # However she words it: no card for the plain direction, and something said.
    explained = not p and len((st.get("reply") or "").strip()) > 40
    exception = p.get("direction") == "never_inbound"
    return explained or exception, f"{_show(st)}"


async def blanket_rule_is_cleared_not_excepted():
    """Turning all contacts off is a clear, not an exception on the blanket rule."""
    deps, graph, ev = await fresh(make_scope(ALL_CONTACTS, "both"))
    st = await say(graph, "@lisa setup desliga a transcrição de todos os contatos")
    p = held(st)
    asked = p.get("task") == "setup.remove" and p.get("chat_key") == ALL_CONTACTS
    await say(graph, "sim")
    return asked and deps.roster.get(ALL_CONTACTS) is None, f"{_show(st)}"


async def exception_needs_the_card():
    """An exception names a contact the same way an enrolment does: by the forwarded card. Asked
    by name alone, she asks for the card and proposes nothing."""
    deps, graph, ev = await fresh(make_scope(ALL_CONTACTS, "both"))
    st = await say(graph, "@lisa setup não transcreve a conversa com a Carla, ela é exceção")
    ok = not held(st) and len(deps.roster.snapshot()) == 0
    return ok, f"{_show(st)}"


SCENARIOS = [
    card_then_exception, exception_in_the_same_breath, only_her_audio_left_out,
    only_mine_with_her, only_my_audio_left_out, listed_chat_becomes_exception, group_exception, exception_removed,
    a_digit_is_still_a_direction, a_no_op_is_never_carded_in_silence,
    blanket_rule_is_cleared_not_excepted, exception_needs_the_card,
]


async def _one(fn):
    try:
        return await fn()
    except Exception as exc:  # a crash is a failed run, with its reason
        return False, f"raised {type(exc).__name__}: {exc}"


async def main() -> int:
    failed = 0
    only = set(filter(None, os.environ.get("LIVE_ONLY", "").split(",")))
    for fn in SCENARIOS:
        if only and fn.__name__ not in only:
            continue
        runs = await asyncio.gather(*[_one(fn) for _ in range(REPEAT)])
        ok = sum(1 for good, _ in runs if good)
        failed += REPEAT - ok
        print(f"[{'PASS' if ok == REPEAT else 'FAIL'}] {fn.__name__}: {ok}/{REPEAT}")
        for good, detail in runs:
            if not good:
                print(f"    - {detail}")
    print(f"\n{failed} failed run(s)")
    return 1 if failed else 0


if __name__ == "__main__":
    from live_key import require_tests_key

    require_tests_key()
    sys.exit(asyncio.run(main()))
