"""Offline checks for the WhatsApp MCP server's send_message (app/mcp/sender.py).

Every rule a send passes, in the order it passes them: the switch, the recipient, the text, the
record written before the send. That what he could type goes out as typed, @lisa and fix-desk words
included, and is handed to the dispatcher shaped as the webhook for his typing, which Lisa's own
parsing reads as his (tag, quote, chat). Then what happens when the record, the handoff or Evolution
fails, and that every refusal leaves nothing sent or handed. Last, the same through the MCP server
in memory and through `python -m app.mcp --fake` over stdio.

Everything runs over the invented dataset (history/fake.py + mcp/fake.py): every person, number and
group is made up, and FakeEvolution sends nothing anywhere.

    cd "Lisa flow" && python tests/run_mcp_send.py

The MCP layers need the `mcp` package (requirements-mcp.txt); without it they print SKIPPED.
Exits non-zero if any check fails."""
from __future__ import annotations

import asyncio
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from app.history.fake import CHATS, OWNER_KEY  # noqa: E402
from app.identity import matched_tag  # noqa: E402
from app.mcp.fake import (BRUNO, FOUNDERS, NEWCOMER, FakeHandoff, FakeSendLog,  # noqa: E402
                          open_fake)
from app.mcp.sender import SendRefused, upsert_payload  # noqa: E402
from app.whatsapp import extract_text, get_quoted  # noqa: E402

FELIPE_LID = CHATS["felipe"][0]
FAMILY = CHATS["fam"][0]

_checks = {"pass": 0, "fail": 0}


def check(name: str, cond: bool, detail: str = "") -> None:
    tail = f"  ({detail})" if detail else ""
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}{tail}")
    _checks["pass" if cond else "fail"] += 1


async def refusal(sender, **kw) -> tuple[str, str]:
    try:
        await sender.send(**kw)
    except SendRefused as e:
        return e.rule, str(e)
    return "", ""


async def fresh(**kw):
    reader, sender, _ = await open_fake(**kw)
    return reader, sender


# --- a send that goes out --------------------------------------------------------------------

async def send_checks() -> None:
    print("sends that go out")
    reader, sender = await fresh()
    evo, rec = reader.evo, sender.log
    out = await sender.send(chat=BRUNO, text="  Oi Bruno, te ligo às 15h  ", client="claude-code 9")
    check("a contact's chat: sent, the trimmed text, to the bare number",
          evo.sent[-1]["number"] == "5511999990001" and evo.sent[-1]["text"] == "Oi Bruno, te ligo às 15h")
    check("the answer names who, when and the id, and says it went out as his",
          out.startswith("Sent to Bruno Teixeira (" + BRUNO + ") at ") and "message 3EB0SENT0001" in out
          and "went out as Marcelo's own message" in out, out)
    row = rec.rows[-1]
    check("recorded: sent, with the id and the app that asked", row["outcome"] == "sent"
          and row["wa_message_id"] == "3EB0SENT0001" and row["client"] == "claude-code 9"
          and row["chat"] == BRUNO and row["text"] == "Oi Bruno, te ligo às 15h"
          and row["rule"] is None)
    handed = sender.handoff.bodies[-1]
    data = handed["data"]
    check("handed to the dispatcher as the webhook for his typing",
          handed["event"] == "messages.upsert" and handed["instance"] == "secretaria"
          and data["key"] == {"remoteJid": BRUNO, "fromMe": True, "id": "3EB0SENT0001"}
          and extract_text(data["message"]) == "Oi Bruno, te ligo às 15h"
          and isinstance(data["messageTimestamp"], int), str(handed)[:160])
    check("... under his name, since Evolution's record has none", data["pushName"] == "Marcelo")
    check("the answer says Lisa got it as his", out.endswith("Lisa got it as his, as if he had typed it."))

    await sender.send(chat=FOUNDERS, text="Bom dia, pessoal")
    check("a group: sent to its full key, handed under it", evo.sent[-1]["number"] == FOUNDERS
          and sender.handoff.bodies[-1]["data"]["key"]["remoteJid"] == FOUNDERS)
    await sender.send(chat=OWNER_KEY, text="lembrar: comprar pão")
    check("his own chat: a note goes out", evo.sent[-1]["text"] == "lembrar: comprar pão")
    await sender.send(chat=FELIPE_LID, text="Valeu, Felipe!")
    check("a chat WhatsApp knows only by a hidden id: sent to the full @lid key",
          evo.sent[-1]["number"] == FELIPE_LID)
    out = await sender.send(chat="(11) 99999-0001", text="Chegando")
    check("a national number of someone he has a chat with: that chat",
          evo.sent[-1]["number"] == "5511999990001" and "Bruno Teixeira" in out)
    out = await sender.send(chat="+55 11 99999-0060", text="Olá, aqui é o Marcelo")
    check("a number with no chat that WhatsApp confirms: sent, said to be a new chat",
          evo.sent[-1]["number"] == NEWCOMER and "(no chat yet)" in out, out)
    out = await sender.send(chat=BRUNO, text="@lisa marca amanhã 15h com o Bruno")
    check("a text opening with @lisa goes out as typed",
          "Sent to" in out and evo.sent[-1]["text"] == "@lisa marca amanhã 15h com o Bruno")
    data = sender.handoff.bodies[-1]["data"]
    check("... and reaches Lisa tagged, as her parse reads it: from him, @lisa",
          data["key"]["fromMe"] is True and matched_tag(extract_text(data["message"]), ["@lisa"]) == "@lisa")
    await sender.send(chat=OWNER_KEY, text="fix it")
    check("'fix it' in his own chat goes out as typed",
          evo.sent[-1]["number"] == "5511900000000" and evo.sent[-1]["text"] == "fix it")
    await sender.send(chat=BRUNO, text="x" * 4000)
    check("4,000 characters go out", len(evo.sent[-1]["text"]) == 4000)

    out = await sender.send(chat=BRUNO, text="Combinado!", reply_to_msg_id="3EB0BRU00009")
    check("a reply quotes that message", evo.sent[-1]["quoted"] == {
        "remoteJid": BRUNO, "fromMe": False, "id": "3EB0BRU00009"}, str(evo.sent[-1]["quoted"]))
    check("... and is recorded as one", rec.rows[-1]["reply_to"] == "3EB0BRU00009")
    quoted = get_quoted(sender.handoff.bodies[-1]["data"])
    check("... and Lisa reads the quote in what was handed", quoted is not None
          and quoted["id"] == "3EB0BRU00009", str(quoted))
    evo.recent[BRUNO] = [{"id": "3EB0LIVE0009", "ts": 1796957000, "from_me": False,
                          "text": "Fechado?", "media_type": "text"}]
    await sender.send(chat=BRUNO, text="Fechado!", reply_to_msg_id="3EB0LIVE0009")
    check("a reply to a message too new for the index: found among WhatsApp's newest",
          evo.sent[-1]["quoted"] == {"remoteJid": BRUNO, "fromMe": False, "id": "3EB0LIVE0009"})
    check("state counts what went out today",
          await sender.state() == "on. Every send waits for the owner's yes in Claude Code; Lisa gets each send as his own message. 11 sent today.",
          await sender.state())


# --- sends that are refused ------------------------------------------------------------------

async def refusal_checks() -> None:
    print("sends that are refused, and leave nothing sent")
    reader, sender = await fresh()
    evo, rec = reader.evo, sender.log

    cases = [
        ("an empty text", dict(chat=BRUNO, text="   \n"), "empty"),
        ("4,001 characters", dict(chat=BRUNO, text="x" * 4001), "too_long"),
        ("a name instead of a key", dict(chat="Bruno", text="oi"), "unknown_chat"),
        ("a number not on WhatsApp", dict(chat="11 99999-0077", text="oi"), "not_on_whatsapp"),
        ("a hidden id he has no chat with", dict(chat="80000000000099@lid", text="oi"), "unknown_chat"),
        ("a group he is not in", dict(chat="120363000000000077@g.us", text="oi"), "unknown_group"),
        ("a reply to a message of another chat",
         dict(chat=BRUNO, text="ok", reply_to_msg_id="3EB0DIE00002"), "reply_elsewhere"),
        ("a reply to no message", dict(chat=BRUNO, text="ok", reply_to_msg_id="NOPE"), "reply_elsewhere"),
    ]
    for name, kw, rule in cases:
        got, msg = await refusal(sender, **kw)
        check(f"{name}: refused ({rule})", got == rule and "Nothing was sent" in msg, f"{got}: {msg[:90]}")
    check("the name refusal lists the key to use", BRUNO in (await refusal(sender, chat="Bruno", text="oi"))[1])
    check("every refusal is recorded with its rule", [r["rule"] for r in rec.rows
                                                      if r["outcome"] == "refused"][:len(cases)]
          == [c[2] for c in cases])
    check("none of them sent anything, or handed anything to Lisa", evo.sent == []
          and len(sender.handoff.bodies) == 0)

    print("when a part is missing or fails")
    reader, sender = await fresh(send_enabled=False)
    rule, msg = await refusal(sender, chat=BRUNO, text="oi")
    check("switched off: refused before anything", rule == "off" and reader.evo.sent == []
          and sender.log.rows == [], msg)
    check("... and status says so", await sender.state() == "off (MCP_SEND_ENABLED is not true).")

    reader, sender = await fresh(send_log=FakeSendLog(ready=False))
    rule, _ = await refusal(sender, chat=BRUNO, text="oi")
    check("no record to write to: refused", rule == "no_record" and reader.evo.sent == [])
    check("... and status says it is not ready", "not ready" in await sender.state())

    reader, sender = await fresh(send_log=FakeSendLog(down=True))
    rule, _ = await refusal(sender, chat=BRUNO, text="oi")
    check("the record failing as the send starts: refused, nothing sent", rule == "no_record"
          and reader.evo.sent == [])

    reader, sender = await fresh(handoff=FakeHandoff(fail="the dispatcher answered 502"))
    out = await sender.send(chat=BRUNO, text="oi")
    check("the dispatcher refusing the handoff: still sent, and the answer says Lisa was not told",
          out.startswith("Sent to") and out.endswith("Lisa was not told: the dispatcher answered 502.")
          and sender.log.rows[-1]["outcome"] == "sent"
          and sender.log.rows[-1]["rule"] == "not_handed: the dispatcher answered 502", out)

    class Boom(FakeHandoff):
        async def hand(self, body):
            raise RuntimeError("boom")

    reader, sender = await fresh(handoff=Boom())
    out = await sender.send(chat=BRUNO, text="oi")
    check("a handoff that raises: still sent, said plainly", out.endswith(
        "Lisa was not told: the handoff failed (RuntimeError)."), out)

    reader, sender = await fresh(handoff=None)
    out = await sender.send(chat=BRUNO, text="oi")
    check("no DISPATCHER_URL: sent, Lisa not told, and status says so",
          out.endswith("Lisa was not told: this server has no DISPATCHER_URL.")
          and "Lisa is not told of sends (no DISPATCHER_URL)" in await sender.state())

    reader, sender = await fresh(send_fails=True)
    rule, msg = await refusal(sender, chat=BRUNO, text="oi")
    check("Evolution not sending: refused, recorded as failed, nothing handed", rule == "send_failed"
          and sender.log.rows[-1]["outcome"] == "failed" and sender.handoff.bodies == [], msg)

    print("the handed message, from a bare record")
    p = upsert_payload({}, text="oi", target="5511999990001", wa_id="X1", instance="secretaria",
                       push_name="Marcelo", now=1796960000)
    check("a record with nothing in it is completed from the send",
          p["data"] == {"key": {"remoteJid": "5511999990001@s.whatsapp.net", "fromMe": True, "id": "X1"},
                        "message": {"conversation": "oi"}, "messageTimestamp": 1796960000,
                        "pushName": "Marcelo"}, str(p["data"]))
    p = upsert_payload({"key": {"remoteJid": "80000000000005@lid", "id": "X2", "fromMe": False}},
                       text="oi", target="80000000000005@lid", wa_id="X2", instance="secretaria",
                       push_name="Marcelo", now=1)
    check("Evolution's own key wins, always from him", p["data"]["key"] == {
        "remoteJid": "80000000000005@lid", "id": "X2", "fromMe": True})


# --- through MCP ------------------------------------------------------------------------------

async def mcp_checks() -> None:
    print("through the server in memory")
    try:
        from mcp.shared.memory import create_connected_server_and_client_session
    except ImportError:
        print("  SKIPPED: the mcp package is not installed")
        return
    from app.mcp.server import build_server

    box: dict = {}

    async def opener():
        reader, sender, closers = await open_fake()
        box["reader"], box["sender"] = reader, sender
        return reader, sender, closers

    server = build_server(opener)
    async with create_connected_server_and_client_session(server._mcp_server) as s:
        res = await s.call_tool("send_message", {"chat": BRUNO, "text": "Oi!"})
        check("send_message sends", not res.isError and res.content[0].text.startswith("Sent to Bruno"))
        check("the app that asked is recorded", bool(box["sender"].log.rows[-1]["client"]),
              str(box["sender"].log.rows[-1]["client"]))
        res = await s.call_tool("send_message", {"chat": BRUNO, "text": "   "})
        check("a refusal is an error result that says nothing was sent", res.isError
              and "Nothing was sent" in res.content[0].text)
        res = await s.call_tool("send_message", {"chat": FAMILY})
        check("text is required", res.isError)
        res = await s.call_tool("status", {})
        check("status counts the send", res.content[0].text.endswith("1 sent today."),
              res.content[0].text.splitlines()[-1])

    print("through stdio (python -m app.mcp --fake)")
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    params = StdioServerParameters(command=sys.executable, args=["-m", "app.mcp", "--fake"],
                                   cwd=HERE, env={**os.environ, "PYTHONPATH": HERE})
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as s:
            init = await s.initialize()
            check("the instructions say to send only what he asked for",
                  "only when Marcelo asked for that message" in (init.instructions or ""))
            check("... and that Lisa takes what is sent as his own words",
                  "Lisa takes what you send as his own words" in (init.instructions or ""))
            res = await s.call_tool("send_message", {"chat": FOUNDERS, "text": "Bom dia"})
            check("a send over stdio", not res.isError and "Fundadores SP" in res.content[0].text)


async def main() -> int:
    await send_checks()
    await refusal_checks()
    await mcp_checks()
    print(f"\n{_checks['pass']} passed, {_checks['fail']} failed")
    return 1 if _checks["fail"] else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
