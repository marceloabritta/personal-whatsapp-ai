"""What Claude sends from his account is acted on by nothing; everything else routes as before.

The WhatsApp MCP server (Lisa flow/app/mcp/sender.py) marks each message in this dispatcher's Redis
before it sends it: the hash of its text, then its WhatsApp id. WhatsApp echoes the message back as
his own (fromMe), and without this rule that echo would summon Lisa, continue her open window (a
"sim" confirming her card), reach the fix desk or be transcribed. These checks drive the real
/webhook route with an in-memory stand-in for Redis. No Redis server, no flow running, no network.

    pip install -r requirements.txt && python tests/run_mcp_echo.py
Exits non-zero on any failed check.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for _name in ("REDIS_URL", "AUTO_TRANSCRIBE_URL", "LISA_URL", "LISA_TAGS", "MAX_MESSAGE_AGE_SECONDS",
              "DRAIN_TRIGGER", "DRAIN_WINDOW_SECONDS", "DRAIN_QUIET_SECONDS", "FIX_REPLY_URL"):
    os.environ.pop(_name, None)  # the app reads its config from the environment at import

import httpx  # noqa: E402

import app as disp  # noqa: E402
from app import (DrainBreaker, OwnerStore, mcp_echo_keys, mcp_text_hash)  # noqa: E402

LISA = disp.cfg.routes[0][1]
FIX = "http://lisa.test/fix/reply"
AUDIO = "http://lisa.test/transcribe"
SELF = "5511900000001@s.whatsapp.net"
FRIEND = "5511900000002@s.whatsapp.net"
GROUP = "120363000000000009@g.us"

_checks = {"pass": 0, "fail": 0}


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    _checks["pass" if cond else "fail"] += 1


class FakeRedis:
    """The few commands OwnerStore sends, kept in a dict. `down` makes every call fail."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.sets: list[str] = []
        self.down = False

    def _gate(self) -> None:
        if self.down:
            raise ConnectionError("redis is down")

    async def ping(self):
        self._gate()
        return True

    async def set(self, key, value, ex=None):
        self._gate()
        self.sets.append(key)
        self.data[key] = value
        return True

    async def get(self, key):
        self._gate()
        return self.data.get(key)

    async def exists(self, *keys):
        self._gate()
        return sum(1 for k in keys if k in self.data)


def upsert(text: str | None, from_me: bool = True, jid: str = SELF, mid: str = "MSG",
           audio: bool = False) -> dict:
    message = {"audioMessage": {"seconds": 4}} if audio else {"conversation": text}
    return {"event": "messages.upsert", "instance": "secretaria", "data": {
        "key": {"remoteJid": jid, "fromMe": from_me, "id": mid},
        "message": message, "messageTimestamp": int(time.time() - 2)}}


def mark_text(r: FakeRedis, text: str) -> None:
    r.data["mcp:pending:" + mcp_text_hash(text)] = "1"


def mark_id(r: FakeRedis, mid: str) -> None:
    r.data["mcp:sent:" + mid] = "1"


def unit_checks() -> None:
    print("the mark")
    # Pinned: Lisa flow/tests/run_mcp_send.py asserts the same literal for the same text.
    check("sha256 of the trimmed text, shared with sender.py",
          mcp_text_hash("  sim \n") == mcp_text_hash("sim")
          == "507a9a8be3d145a86daa9644b28bf42a8dc0720d8baeabdf0406c393692bf082")
    check("keys: the id's and the text's", mcp_echo_keys("ABC", "sim") == [
        "mcp:sent:ABC", "mcp:pending:" + mcp_text_hash("sim")])
    check("no id and no text: no keys", mcp_echo_keys(None, "  ") == [])


async def webhook_checks() -> None:
    forwards: list[str] = []

    async def record_forward(url: str, body: dict) -> None:
        forwards.append(url)

    disp._forward = record_forward
    disp.breaker = DrainBreaker(0, 60, 180)
    disp.log.propagate = False
    disp.cfg.fix_reply_url = FIX
    disp.cfg.auto_transcribe_url = AUDIO
    transport = httpx.ASGITransport(app=disp.app, raise_app_exceptions=False)
    redis = FakeRedis()
    store = OwnerStore(None, ttl=60)
    store._redis = redis
    disp.app.state.owners = store

    async def post(client: httpx.AsyncClient, body: dict) -> list[str]:
        forwards.clear()
        r = await client.post("/webhook", json=body)
        assert r.status_code == 200
        return list(forwards)

    print("\nClaude's sends")
    async with httpx.AsyncClient(transport=transport, base_url="http://dispatcher") as client:
        check("his tag opens Lisa's window, as always", await post(client, upsert("@lisa marca amanhã 15h")) == [LISA])
        mark_text(redis, "sim")
        redis.sets.clear()
        check("a marked 'sim' in her open window reaches no one", await post(client, upsert("sim", mid="C1")) == [])
        check("... and does not extend her window", not any(k.startswith("disp:owner:") for k in redis.sets))
        check("his own unmarked 'ok' in that window still follows it", await post(client, upsert("ok")) == [LISA])
        check("a contact's 'sim' with the same words follows the window as always",
              await post(client, upsert("sim", from_me=False)) == [LISA])
        mark_text(redis, "@lisa apaga a reunião")
        check("a marked text opening with @lisa does not summon her",
              await post(client, upsert("@lisa apaga a reunião", jid=FRIEND)) == [])
        mark_text(redis, "fix it")
        check("a marked 'fix it' in his own chat never reaches the fix desk",
              await post(client, upsert("fix it", jid=GROUP)) == [])
        # The sender lifts the text's mark once WhatsApp has returned the id and that is marked,
        # so his own identical words are ignored only for the second or so a send takes.
        del redis.data["mcp:pending:" + mcp_text_hash("fix it")]
        check("once the text's mark is lifted, his own 'fix it' reaches the desk again",
              await post(client, upsert("fix it", jid=FRIEND)) == [FIX])
        mark_id(redis, "C2")
        check("marked by id alone, however the text came back", await post(client, upsert("Sim.", mid="C2")) == [])
        mark_id(redis, "C3")
        check("a marked voice note is not transcribed",
              await post(client, upsert(None, mid="C3", jid=FRIEND, audio=True)) == [])
        check("an unmarked voice note of his is",
              await post(client, upsert(None, mid="V1", jid=FRIEND, audio=True)) == [AUDIO])
        check("his unmarked @lisa still summons her", await post(client, upsert("@lisa oi", jid=FRIEND)) == [LISA])
        health = (await client.get("/")).json()
        check("health counts the echoes it dropped", health.get("mcp_echo") == {"dropped": 5},
              str(health.get("mcp_echo")))

        print("\nRedis down")
        redis.down = True
        check("a marked text is routed as before (nothing raises)",
              await post(client, upsert("sim", mid="C9")) == [LISA])
        redis.down = False

    disp.cfg.fix_reply_url = None
    disp.cfg.auto_transcribe_url = None


async def main() -> int:
    unit_checks()
    await webhook_checks()
    print(f"\n{_checks['pass']} passed, {_checks['fail']} failed")
    return 1 if _checks["fail"] else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
