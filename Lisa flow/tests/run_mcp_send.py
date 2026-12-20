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
from app.mcp import outfile  # noqa: E402
from app.mcp.fake import (BRUNO, FOUNDERS, NEWCOMER, FakeHandoff, FakeSendLog,  # noqa: E402
                          open_fake, open_fake_media)
from app.mcp.sender import SendRefused, upsert_payload  # noqa: E402
from app.whatsapp import extract_text, get_quoted, media_info  # noqa: E402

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
          (await sender.state()).startswith("on: text, and pictures or files")
          and (await sender.state()).endswith("Every send waits for the owner's yes in Claude "
                                              "Code; Lisa gets each send as his own message. "
                                              "11 sent today."),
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
        check("neither text nor file: refused", res.isError
              and "Nothing was sent" in res.content[0].text)
        res = await s.call_tool("send_message", {"chat": BRUNO, "file_text": "a,b\n1,2\n",
                                                 "file_name": "tabela.csv"})
        check("send_message sends a file, with no text", not res.isError
              and res.content[0].text.startswith("Sent the file tabela.csv (text/csv"),
              res.content[0].text)
        tool = next(t for t in (await s.list_tools()).tools if t.name == "send_message")
        check("the tool takes a link, a message id or text, and only chat is required",
              {"file_url", "file_msg_id", "file_text", "file_name", "as_document"}
              <= set(tool.inputSchema["properties"]) and tool.inputSchema["required"] == ["chat"],
              str(tool.inputSchema.get("required")))
        res = await s.call_tool("status", {})
        check("status counts the sends", res.content[0].text.endswith("2 sent today."),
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


# --- pictures and files -----------------------------------------------------------------------

def picture(fmt: str, *, size=(40, 30), mode: str = "RGB", frames: int = 1) -> bytes:
    import io

    from PIL import Image

    ims = [Image.new(mode, size, (200, 30 + 40 * i, 30) if mode == "RGB" else (200, 30, 30, 120))
           for i in range(frames)]
    out = io.BytesIO()
    ims[0].save(out, fmt, **({"save_all": True, "append_images": ims[1:]} if frames > 1 else {}))
    return out.getvalue()


async def file_checks() -> None:
    print("pictures and files")
    try:
        import PIL  # noqa: F401
    except ImportError:
        print("  SKIPPED: Pillow is not installed")
        return
    import base64

    jpg, png, webp = picture("JPEG"), picture("PNG"), picture("WEBP")
    web = {
        "https://img.example/foto.jpg": ("image/jpeg", jpg),
        "https://img.example/logo": ("application/octet-stream", png, "logo"),
        "https://img.example/arte.webp": ("image/webp", webp),
        "https://img.example/alpha.webp": ("image/webp", picture("WEBP", mode="RGBA")),
        "https://img.example/anim.gif": ("image/gif", picture("GIF", frames=3)),
        "https://img.example/lying.jpg": ("image/jpeg", b"%PDF-1.4 not a picture at all"),
        "https://docs.example/contrato.pdf": ("application/pdf", b"%PDF-1.4 " + b"x" * 5000),
        "https://docs.example/clip.mp4": ("video/mp4", b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64),
        "https://site.example/gallery": ("text/html", b"<!DOCTYPE html><html><body>...</body></html>"),
        "https://docs.example/big.bin": ("application/octet-stream", b"x" * 3000),
        "https://docs.example/empty": ("application/pdf", b""),
    }
    reader, sender, _c, _m = await open_fake_media(web=web)
    evo, rec = reader.evo, sender.log

    out = await sender.send(chat=BRUNO, text=" olha essa ", file_url="https://img.example/foto.jpg",
                            client="claude-ai 1")
    last = evo.sent[-1]
    check("a JPEG link: sent as a picture, its bytes untouched, the text as caption",
          last["mediatype"] == "image" and last["mimetype"] == "image/jpeg"
          and base64.b64decode(last["media"]) == jpg and last["text"] == "olha essa"
          and last["number"] == "5511999990001" and last["filename"] == "foto.jpg")
    check("the answer names the picture, its size, who and the id",
          out.startswith("Sent the picture foto.jpg (image/jpeg, 1 KB) with the caption to Bruno "
                         "Teixeira") and "message 3EB0SENT0001" in out, out)
    row = rec.rows[-1]
    check("recorded with where the file came from, its name, type and size",
          row["outcome"] == "sent" and row["file"] == {
              "source": "https://img.example/foto.jpg", "name": "foto.jpg",
              "type": "image/jpeg", "bytes": len(jpg)} and row["text"] == "olha essa")
    data = sender.handoff.bodies[-1]["data"]
    check("handed to Lisa as his picture, caption and all",
          "imageMessage" in data["message"] and data["key"]["fromMe"] is True
          and extract_text(data["message"]) == "olha essa"
          and (media_info(data["message"]) or {}).get("mimetype") == "image/jpeg",
          str(media_info(data["message"])))

    out = await sender.send(chat=OWNER_KEY, file_url="https://img.example/logo")
    check("no caption, and a link that names no type: the bytes decide (PNG, named .png)",
          evo.sent[-1]["mediatype"] == "image" and evo.sent[-1]["mimetype"] == "image/png"
          and evo.sent[-1]["filename"] == "logo.png" and evo.sent[-1]["text"] == ""
          and "with the caption" not in out, out)
    out = await sender.send(chat=BRUNO, file_url="https://img.example/arte.webp")
    check("a WebP is converted, so WhatsApp shows a picture",
          evo.sent[-1]["mediatype"] == "image" and evo.sent[-1]["mimetype"] == "image/jpeg"
          and evo.sent[-1]["filename"] == "arte.jpg" and "converted from WEBP" in out
          and base64.b64decode(evo.sent[-1]["media"])[:3] == b"\xff\xd8\xff", out)
    await sender.send(chat=BRUNO, file_url="https://img.example/alpha.webp")
    check("... one with transparency becomes a PNG", evo.sent[-1]["mimetype"] == "image/png"
          and evo.sent[-1]["filename"] == "alpha.png")
    out = await sender.send(chat=BRUNO, file_url="https://img.example/anim.gif")
    check("an animated GIF goes as a file, and the answer says so",
          evo.sent[-1]["mediatype"] == "document" and evo.sent[-1]["mimetype"] == "image/gif"
          and evo.sent[-1]["filename"] == "anim.gif" and "sent as a file" in out, out)
    await sender.send(chat=BRUNO, file_url="https://img.example/foto.jpg", as_document=True,
                      file_name="original.jpg")
    check("as_document: the picture as a plain file, under the name given",
          evo.sent[-1]["mediatype"] == "document" and evo.sent[-1]["mimetype"] == "image/jpeg"
          and evo.sent[-1]["filename"] == "original.jpg"
          and base64.b64decode(evo.sent[-1]["media"]) == jpg)
    await sender.send(chat=BRUNO, file_url="https://img.example/lying.jpg")
    check("a link that claims a picture but holds none goes as a document",
          evo.sent[-1]["mediatype"] == "document")
    out = await sender.send(chat=FOUNDERS, text="segue o contrato",
                            file_url="https://docs.example/contrato.pdf",
                            reply_to_msg_id=None)
    check("a PDF to a group: a document under its name",
          evo.sent[-1]["mediatype"] == "document" and evo.sent[-1]["mimetype"] == "application/pdf"
          and evo.sent[-1]["filename"] == "contrato.pdf" and evo.sent[-1]["number"] == FOUNDERS
          and out.startswith("Sent the file contrato.pdf (application/pdf, 5 KB)"), out)
    await sender.send(chat=BRUNO, file_url="https://docs.example/clip.mp4")
    check("an MP4 goes as a video", evo.sent[-1]["mediatype"] == "video"
          and evo.sent[-1]["mimetype"] == "video/mp4")
    await sender.send(chat=BRUNO, text="isso", file_url="https://img.example/foto.jpg",
                      reply_to_msg_id="3EB0BRU00009")
    check("a file can be a reply", evo.sent[-1]["quoted"] == {
        "remoteJid": BRUNO, "fromMe": False, "id": "3EB0BRU00009"}, str(evo.sent[-1]["quoted"]))

    out = await sender.send(chat=OWNER_KEY, file_msg_id="3EB0BRU00009")
    check("a file already in his WhatsApp is sent again by its message id",
          evo.sent[-1]["mediatype"] == "document" and evo.sent[-1]["mimetype"] == "application/pdf"
          and base64.b64decode(evo.sent[-1]["media"]).startswith(b"%PDF")
          and rec.rows[-1]["file"]["source"] == "3EB0BRU00009", out)
    out = await sender.send(chat=BRUNO, file_text="nome,valor\nA,1\n", file_name="tabela.csv")
    check("text written as a file", evo.sent[-1]["mediatype"] == "document"
          and evo.sent[-1]["mimetype"] == "text/csv" and evo.sent[-1]["filename"] == "tabela.csv"
          and base64.b64decode(evo.sent[-1]["media"]) == b"nome,valor\nA,1\n"
          and rec.rows[-1]["file"]["source"] == "text", out)
    await sender.send(chat=BRUNO, text="c" * 1024, file_url="https://img.example/foto.jpg")
    check("a 1,024-character caption goes out", len(evo.sent[-1]["text"]) == 1024)

    print("files that are refused")
    n_sent, n_handed = len(evo.sent), len(sender.handoff.bodies)
    sender.max_file_bytes = 2000
    n_foto = sender.fetch_url.calls.count("https://img.example/foto.jpg")
    cases = [
        ("a web page instead of the file", "not_a_file", dict(file_url="https://site.example/gallery")),
        ("a link that answers 404", "link_failed", dict(file_url="https://img.example/gone.jpg")),
        ("a file over the size limit", "too_large", dict(file_url="https://docs.example/big.bin")),
        ("an empty file", "bad_file", dict(file_url="https://docs.example/empty")),
        ("a caption over 1,024 characters", "too_long",
         dict(text="c" * 1025, file_url="https://img.example/foto.jpg")),
        ("two sources at once", "bad_file",
         dict(file_url="https://img.example/foto.jpg", file_msg_id="3EB0BRU00009")),
        ("file_text with no name", "bad_file", dict(file_text="oi")),
        ("file_text under a name that is not text", "bad_file",
         dict(file_text="oi", file_name="virus.exe")),
        ("a name with no file", "bad_file", dict(text="oi", file_name="x.pdf")),
        ("a file WhatsApp no longer serves", "source_expired", dict(file_msg_id="3EB0CAR00004")),
        ("a message that holds no file", "source_not_media", dict(file_msg_id="3EB0BRU00001")),
        ("a file for a name instead of a key", "unknown_chat",
         dict(chat="Bruno", file_url="https://img.example/foto.jpg")),
    ]
    for name, want, kw in cases:
        rule, msg = await refusal(sender, **{"chat": BRUNO, **kw})
        check(f"{name}: refused ({want})", rule == want and "Nothing was sent" in msg, f"{rule}: {msg}")
    check("none of them sent or handed anything", len(evo.sent) == n_sent
          and len(sender.handoff.bodies) == n_handed)
    check("each is recorded with its rule and where the file was to come from",
          [r["rule"] for r in rec.rows[-len(cases):]] == [c[1] for c in cases]
          and rec.rows[-len(cases)]["file_source"] == "https://site.example/gallery")
    check("a long caption, two sources or an unknown recipient are refused before any download",
          sender.fetch_url.calls.count("https://img.example/foto.jpg") == n_foto)

    reader, sender, _c, _m = await open_fake_media(web=web, send_fails=True)
    rule, _ = await refusal(sender, chat=BRUNO, file_url="https://img.example/foto.jpg")
    check("Evolution not sending the file: refused, recorded as failed", rule == "send_failed"
          and sender.log.rows[-1]["outcome"] == "failed" and sender.handoff.bodies == [])
    reader, sender, _c, _m = await open_fake_media(web=web, send_log=FakeSendLog(ready=False))
    rule, _ = await refusal(sender, chat=BRUNO, file_url="https://img.example/foto.jpg")
    check("no record to write to: refused before any download", rule == "no_record"
          and sender.fetch_url.calls == [] and reader.evo.sent == [])
    reader, sender = await fresh(web=web)
    rule, _ = await refusal(sender, chat=BRUNO, file_msg_id="3EB0BRU00009")
    check("a server with no media seam refuses a message's file", rule == "no_media")
    check("status says files can be sent, and how large", "pictures or files from a link" in
          await sender.state() and "16.0 MB" in await sender.state(), await sender.state())


async def link_checks() -> None:
    print("downloading a link")
    import httpx

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path == "/a.png":
            return httpx.Response(200, content=b"PNGDATA", headers={
                "content-type": "image/png; charset=binary",
                "content-disposition": 'attachment; filename="foto final.png"'})
        if path == "/hop":
            return httpx.Response(302, headers={"location": "https://cdn.example/a.png?x=1"})
        if path == "/inside":
            return httpx.Response(302, headers={"location": "http://internal.example/secret"})
        if path == "/loop":
            return httpx.Response(302, headers={"location": "/loop"})
        if path == "/big":
            return httpx.Response(200, content=b"x" * 5000)
        if path == "/declared":
            return httpx.Response(200, headers={"content-length": "999999999"}, content=b"x")
        return httpx.Response(404)

    hosts = {"files.example": "93.184.216.34", "cdn.example": "93.184.216.35",
             "internal.example": "10.0.0.5"}

    async def resolve(host: str) -> str:
        return outfile.pick_public(host, [hosts[host]])

    async def get(url: str, **kw):
        try:
            return await outfile.fetch_url(url, resolve=resolve, max_bytes=kw.pop("max_bytes", 4000),
                                           transport=httpx.MockTransport(handler), **kw)
        except outfile.FileRefused as e:
            return e

    got = await get("https://files.example:8443/a.png?sig=1#frag")
    req = seen[-1]
    check("the download: its bytes, type and the name the server gave",
          isinstance(got, outfile.Fetched) and got.data == b"PNGDATA"
          and got.content_type == "image/png" and got.name == "foto final.png", str(got))
    check("the request goes to the address that was checked, under the host's name",
          req.url.host == "93.184.216.34" and req.url.port == 8443
          and req.headers["host"] == "files.example:8443" and req.url.query == b"sig=1"
          and req.extensions.get("sni_hostname") == "files.example", str(req.url))
    got = await get("https://files.example/hop")
    check("a redirect is followed, its host checked again",
          isinstance(got, outfile.Fetched) and seen[-1].url.host == "93.184.216.35"
          and seen[-1].headers["host"] == "cdn.example")
    n = len(seen)
    got = await get("https://files.example/inside")
    check("a redirect into a private network is refused, and never requested",
          getattr(got, "rule", "") == "private_link" and len(seen) == n + 1, str(got))
    for url, why in (("http://internal.example/x", "a private address"),
                     ("ftp://files.example/a.png", "not http(s)"),
                     ("file:///etc/passwd", "a file path"),
                     ("/Users/someone/Desktop/foto.png", "a path on a computer"),
                     ("https://user:pw@files.example/a.png", "a login in the link")):
        n = len(seen)
        got = await get(url)
        check(f"refused with no request: {why}", getattr(got, "rule", "") in (
            "private_link", "bad_link") and len(seen) == n, str(got))
    for addr in ("127.0.0.1", "10.1.2.3", "172.18.0.4", "192.168.1.1", "169.254.169.254",
                 "100.64.0.1", "::1", "fd00::1", "::ffff:10.0.0.1", "0.0.0.0"):
        try:
            outfile.pick_public("h", ["93.184.216.34", addr])
            ok = False
        except outfile.FileRefused as e:
            ok = e.rule == "private_link"
        check(f"a host with the address {addr} among its own is refused", ok)
    check("a public host: IPv4 preferred",
          outfile.pick_public("h", ["2606:2800:220:1::1", "93.184.216.34"]) == "93.184.216.34")
    check("too many redirects", getattr(await get("https://files.example/loop"), "rule", "")
          == "link_failed")
    check("a 404", getattr(await get("https://files.example/nope"), "rule", "") == "link_failed")
    check("too large as it streams", getattr(await get("https://files.example/big"), "rule", "")
          == "too_large")
    check("too large by what it declares", getattr(await get("https://files.example/declared"),
                                                   "rule", "") == "too_large")
    check("names are cleaned of folders and control characters",
          outfile.clean_name("../../etc/pass\x00wd.txt") == "passwd.txt"
          and outfile.clean_name("a" * 300 + ".pdf").endswith(".pdf")
          and len(outfile.clean_name("a" * 300 + ".pdf")) == 120)


async def main() -> int:
    await send_checks()
    await refusal_checks()
    await file_checks()
    await link_checks()
    await mcp_checks()
    print(f"\n{_checks['pass']} passed, {_checks['fail']} failed")
    return 1 if _checks["fail"] else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
