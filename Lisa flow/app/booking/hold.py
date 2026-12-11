"""The dispatcher's hold on a chat while a booking waits (dispatcher POST /hold).

The dispatcher forwards a chat's untagged messages to Lisa only while its 7-minute window is open.
The answer to the times she offered may come the next day, so she asks it to hold the chat until
the booking closes. Every call is best-effort: a hold that cannot be set costs the late answer,
never the turn, and the sweeper asserts the hold again every few minutes."""
from __future__ import annotations

import logging
from typing import Iterable

import httpx

log = logging.getLogger("mary.booking.hold")


class DispatcherHold:
    def __init__(self, base_url: str, forward_url: str, timeout: float = 3.0) -> None:
        self.url = base_url.rstrip("/") + "/hold"
        self.forward_url = forward_url
        self.timeout = timeout

    async def _post(self, jids: list[str], ttl: int) -> bool:
        if not jids:
            return False
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                r = await client.post(self.url, json={"jids": jids, "url": self.forward_url,
                                                      "ttl": max(0, int(ttl))})
            if r.status_code != 200:
                log.warning('{"booking_hold":"refused","status":%d,"ttl":%d}', r.status_code, ttl)
                return False
            return True
        except Exception as exc:  # the dispatcher being away must never fail a turn
            log.warning('{"booking_hold":"failed","error":"%s"}', type(exc).__name__)
            return False

    async def hold(self, jids: Iterable[str], ttl: int) -> bool:
        return await self._post([j for j in dict.fromkeys(jids) if j], ttl)

    async def release(self, jids: Iterable[str]) -> bool:
        return await self._post([j for j in dict.fromkeys(jids) if j], 0)


class NoHold:
    """Tests and a dev run with no dispatcher: every call succeeds and records what it was."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str], int]] = []

    async def hold(self, jids, ttl) -> bool:
        self.calls.append(("hold", [j for j in jids if j], int(ttl)))
        return True

    async def release(self, jids) -> bool:
        self.calls.append(("release", [j for j in jids if j], 0))
        return True
