"""A flow can hold a chat for days: untagged messages there go to it after the window lapses.

Lisa offers someone three times and then waits for their answer, which may come the next day. The
window (WINDOW_TTL, 7 minutes) is long gone by then, so she holds the chat with POST /hold and lets
it go when the booking is done. These checks drive the real /hold and /webhook routes with Redis
refusing connections (memory answers) and with a stand-in Redis. No flow runs and nothing leaves
localhost.

    pip install -r requirements.txt && python tests/run_hold.py
Exits non-zero on any failed check.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for _name in ("REDIS_URL", "AUTO_TRANSCRIBE_URL", "LISA_URL", "LISA_TAGS", "FIX_REPLY_URL"):
    os.environ.pop(_name, None)  # the app reads its routes from the environment at import

import httpx  # noqa: E402

import app as disp  # noqa: E402
from app import OwnerStore  # noqa: E402

logging.getLogger().handlers = [logging.NullHandler()]

LISA = disp.cfg.routes[0][1]
REFUSED = "redis://127.0.0.1:1/4"
CHAT = "5511999990000@s.whatsapp.net"
LID = "80000000000001@lid"
OTHER = "5511888880000@s.whatsapp.net"

_checks = {"pass": 0, "fail": 0}


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    _checks["pass" if cond else "fail"] += 1


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, tuple[str, int]] = {}

    async def set(self, key, value, ex=None):
        self.data[key] = (value, ex)
        return True

    async def get(self, key):
        item = self.data.get(key)
        return item[0] if item else None

    async def delete(self, key):
        self.data.pop(key, None)
        return 1

    async def ping(self):
        return True


def stores(redis: FakeRedis | None):
    owners = OwnerStore(None if redis else REFUSED, ttl=60)
    holds = OwnerStore(None if redis else REFUSED, ttl=60, prefix="disp:hold:")
    if redis is not None:
        owners._redis = redis
        holds._redis = redis
    return owners, holds


def upsert(text: str, from_me: bool, jid: str = CHAT) -> dict:
    return {"event": "messages.upsert", "instance": "secretaria",
            "data": {"key": {"remoteJid": jid, "fromMe": from_me, "id": "MSG"},
                     "message": {"conversation": text}}}


async def run(redis: FakeRedis | None) -> None:
    forwards: list[str] = []

    async def record_forward(url: str, body: dict) -> None:
        forwards.append(url)

    disp._forward = record_forward
    disp.app.state.owners, disp.app.state.holds = stores(redis)
    transport = httpx.ASGITransport(app=disp.app, raise_app_exceptions=False)

    async def post(client, body) -> tuple[int, int]:
        forwards.clear()
        r = await client.post("/webhook", json=body)
        return r.status_code, len(forwards)

    async with httpx.AsyncClient(transport=transport, base_url="http://dispatcher") as client:
        check("before any hold, an untagged message in a quiet chat is dropped",
              await post(client, upsert("pode ser a 2", False)) == (200, 0))

        r = await client.post("/hold", json={"jids": [CHAT, LID], "url": LISA, "ttl": 72 * 3600})
        check("POST /hold answers 200 with how many chats it held",
              r.status_code == 200 and r.json() == {"held": 2}, r.text)
        check("the held chat's untagged reply goes to Lisa",
              await post(client, upsert("pode ser a 2", False)) == (200, 1) and forwards == [LISA])
        check("so does a reply under the chat's other id (@lid)",
              await post(client, upsert("quarta fica melhor", False, LID)) == (200, 1))
        check("his own untagged message there goes too",
              await post(client, upsert("fechado", True)) == (200, 1))
        check("a chat nobody holds is still dropped",
              await post(client, upsert("oi", False, OTHER)) == (200, 0))
        check("a contact typing the tag in a held chat is forwarded once, as held",
              await post(client, upsert("@lisa oi", False)) == (200, 1))
        if redis is not None:
            check("the hold is in Redis under its own key, with the ttl asked for",
                  redis.data.get(f"disp:hold:{CHAT}") == (LISA, 72 * 3600),
                  str(redis.data.get(f"disp:hold:{CHAT}")))
            check("a held message opens no window",
                  OwnerStore._key(CHAT) not in redis.data)

        r = await client.post("/hold", json={"jids": [CHAT], "url": "http://evil:1/webhook",
                                             "ttl": 60})
        check("an address that is no configured flow cannot hold a chat", r.status_code == 400)
        r = await client.post("/hold", json={"jids": [], "ttl": 60})
        check("a hold with no chats is refused", r.status_code == 400)
        r = await client.post("/hold", json={"jids": [OTHER], "ttl": 10 ** 9})
        check("a hold is capped at HOLD_MAX_SECONDS",
              r.status_code == 200 and (redis is None
                                        or redis.data[f"disp:hold:{OTHER}"][1] == disp.cfg.hold_max))
        await client.post("/hold", json={"jids": [OTHER], "ttl": 0})

        r = await client.post("/hold", json={"jids": [CHAT, LID], "ttl": 0})
        check("ttl 0 lets the hold go", r.status_code == 200)
        check("after the release the chat is quiet again",
              await post(client, upsert("pode ser a 2", False)) == (200, 0))
        check("and so is its other id", await post(client, upsert("oi", False, LID)) == (200, 0))

        # The window rule comes first: a tag opens a window, and the hold does not change it.
        await client.post("/hold", json={"jids": [CHAT], "ttl": 3600})
        check("his tag in a held chat is forwarded once",
              await post(client, upsert("@lisa marca com a Ana", True)) == (200, 1))
        check("and the reply after it follows the window, forwarded once",
              await post(client, upsert("ok", False)) == (200, 1))
        await client.post("/hold", json={"jids": [CHAT], "ttl": 0})
        health = (await client.get("/")).json()
        check("health shows the hold ceiling", health.get("hold_max") == disp.cfg.hold_max)


async def main() -> int:
    print("\n/hold with Redis refusing connections (memory answers)")
    await run(None)
    print("\n/hold with Redis healthy")
    await run(FakeRedis())
    print(f"\n{_checks['pass']} passed, {_checks['fail']} failed")
    return 1 if _checks["fail"] else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
