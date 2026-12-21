"""Two calendars on one account: new events go to one, the old ones stay on the other.

The real calendar and booking handlers over a fake Google that keeps a separate list of events
per calendar id. No network, no Postgres, no Anthropic key.

    cd "Lisa flow" && .venv/bin/python tests/run_two_calendars.py
Exits non-zero if any check fails.

Covers: with GOOGLE_CREATE_CALENDAR_ID unset every call is the single request it always was;
set, a create lands on that calendar, the agenda, search, busy check and booking read cover both,
an event on both calendars is read once, and a change or a cancellation acts on the calendar that
holds the event (the copy he organises, when both hold it)."""
from __future__ import annotations

import asyncio
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from app.config import Settings  # noqa: E402
from app.tools.booking import BookingService  # noqa: E402
from app.tools.calendar import GoogleCalendarService  # noqa: E402

OLD, NEW = "primary", "new@example.com"
DAY = "2031-03-12"

_checks = {"pass": 0, "fail": 0}


def check(name: str, cond: bool, detail: str = "") -> None:
    tail = f"  ({detail})" if detail else ""
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}{tail}")
    _checks["pass" if cond else "fail"] += 1


def at(h: int, m: int = 0, day: str = DAY) -> str:
    return f"{day}T{h:02d}:{m:02d}:00-03:00"


def ev(eid: str, start: str, end: str, title: str = "Reunião", **extra) -> dict:
    return {"id": eid, "summary": title, "status": "confirmed",
            "start": {"dateTime": start}, "end": {"dateTime": end}, **extra}


class _Err(Exception):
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
    def __init__(self, cals: dict) -> None:
        self.cals = {k: list(v) for k, v in cals.items()}
        self.calls: list = []

    def _find(self, kw):
        for e in self.cals.get(kw["calendarId"], []):
            if e.get("id") == kw["eventId"]:
                return e
        return None

    def list(self, **kw):
        self.calls.append(("list", kw))
        items = list(self.cals.get(kw["calendarId"], []))
        if kw.get("q"):
            items = [e for e in items if kw["q"].lower() in (e.get("summary") or "").lower()]
        return _Req({"items": items})

    def insert(self, **kw):
        self.calls.append(("insert", kw))
        e = {**kw["body"], "id": kw["body"].get("id") or "NEW1", "htmlLink": "http://cal/NEW1"}
        self.cals.setdefault(kw["calendarId"], []).append(e)
        return _Req(e)

    def get(self, **kw):
        self.calls.append(("get", kw))
        e = self._find(kw)
        return _Req(e) if e else _Req(raises=_Err(404))

    def patch(self, **kw):
        self.calls.append(("patch", kw))
        e = self._find(kw)
        if not e:
            return _Req(raises=_Err(404))
        e.update(kw["body"])
        return _Req(e)

    def delete(self, **kw):
        self.calls.append(("delete", kw))
        e = self._find(kw)
        if not e:
            return _Req(raises=_Err(404))
        self.cals[kw["calendarId"]].remove(e)
        return _Req({})


class FakeGoogle:
    def __init__(self, cals: dict) -> None:
        self._events = _Events(cals)

    def events(self):
        return self._events

    def on(self, verb: str) -> list:
        return [kw["calendarId"] for v, kw in self._events.calls if v == verb]


def service(cals: dict, create_cal: str = NEW):
    svc = GoogleCalendarService(Settings(
        google_refresh_token="r", google_client_id="c", google_client_secret="s",
        google_calendar_id=OLD, google_create_calendar_id=create_cal,
        short_links_enabled=False))
    g = FakeGoogle(cals)
    svc._svc = g
    return svc, g


WINDOW = {"time_min": at(0), "time_max": at(23, 59)}


async def p1_off() -> None:
    print("\n[1] GOOGLE_CREATE_CALENDAR_ID unset: one calendar, one request")
    svc, g = service({OLD: [ev("A", at(10), at(11))]}, create_cal="")
    check("[off] the setting ships empty", Settings().google_create_calendar_id == "")
    await svc.run("list", dict(WINDOW))
    check("[off] the agenda is one read of the one calendar", g.on("list") == [OLD])
    await svc.run("create", {"title": "X", "start": at(15), "end": at(16), "virtual": False,
                             "location": "Sala"})
    check("[off] a create lands on it", g.on("insert") == [OLD])
    await svc.run("update", {"event_id": "A", "title": "Y"})
    check("[off] an update is one get and one patch there",
          g.on("get") == [OLD] and g.on("patch") == [OLD])
    await svc.run("delete", {"event_id": "A"})
    check("[off] a delete is there too", g.on("delete") == [OLD])
    same, g2 = service({OLD: []}, create_cal=OLD)
    await same.run("list", dict(WINDOW))
    check("[off] naming the same calendar twice is still one read", g2.on("list") == [OLD])


async def p2_create_and_read() -> None:
    print("\n[2] set: creates go to the new calendar, reads cover both")
    svc, g = service({OLD: [ev("OLD1", at(10), at(11), "Antiga")],
                      NEW: [ev("NEW0", at(8), at(9), "Nova")]})
    res = await svc.run("create", {"title": "X", "start": at(15), "end": at(16),
                                   "virtual": False, "location": "Sala"})
    check("[create] on the new calendar, not the old one",
          res.get("ok") and g.on("insert") == [NEW]
          and not any(e.get("summary") == "X" for e in g._events.cals[OLD]))
    res = await svc.run("list", dict(WINDOW))
    titles = [v["title"] for v in res["data"]["items"]]
    check("[list] both calendars, in start order", titles == ["Nova", "Antiga", "X"],
          str(titles))
    check("[list] one read per calendar", sorted(g.on("list")) == sorted([NEW, OLD]))
    res = await svc.run("find", {"query": "Antiga", **WINDOW})
    check("[find] an event on the old calendar is found",
          [v["event_id"] for v in res["data"]["items"]] == ["OLD1"])
    res = await svc.run("find", {"query": "Nova", **WINDOW})
    check("[find] and one on the new calendar",
          [v["event_id"] for v in res["data"]["items"]] == ["NEW0"])


async def p3_same_event_twice() -> None:
    print("\n[3] an event on both calendars")
    declined = [{"email": NEW, "self": True, "responseStatus": "declined"}]
    accepted = [{"email": "old@example.com", "self": True, "responseStatus": "accepted"}]
    svc, _g = service({NEW: [ev("BOTH", at(10), at(11), attendees=declined)],
                       OLD: [ev("BOTH", at(10), at(11), attendees=accepted)]})
    res = await svc.run("list", dict(WINDOW))
    check("[both] read once", len(res["data"]["items"]) == 1)
    res = await svc.run("busy", {"verb": "create",
                                 "write": {"title": "X", "start": at(10), "end": at(11)}})
    check("[both] declined on one, accepted on the other: it takes his time",
          res["data"].get("conflict") is True)
    svc, _g = service({NEW: [ev("BOTH", at(10), at(11), attendees=declined)],
                       OLD: [ev("BOTH", at(10), at(11), attendees=declined)]})
    res = await svc.run("busy", {"verb": "create",
                                 "write": {"title": "X", "start": at(10), "end": at(11)}})
    check("[both] declined on both: he is free", res["data"].get("conflict") is False)


async def p4_busy_and_booking() -> None:
    print("\n[4] the busy check and the booking read")
    svc, _g = service({OLD: [ev("OLD1", at(10), at(11))], NEW: []})
    res = await svc.run("busy", {"verb": "create",
                                 "write": {"title": "X", "start": at(10, 30), "end": at(11, 30)}})
    check("[busy] a meeting on the old calendar is a conflict",
          res["data"].get("conflict") is True)
    svc, _g = service({OLD: [], NEW: [ev("NEW0", at(10), at(11))]})
    res = await svc.run("busy", {"verb": "create",
                                 "write": {"title": "X", "start": at(10, 30), "end": at(11, 30)}})
    check("[busy] and so is one on the new calendar", res["data"].get("conflict") is True)
    svc, _g = service({OLD: [ev("OLD1", at(10), at(11))], NEW: []})
    res = await svc.run("busy", {"verb": "update",
                                 "write": {"event_id": "OLD1", "start": at(10, 30)}})
    check("[busy] moving an old event within its own hour is not a clash with itself",
          res["data"].get("conflict") is False, str(res.get("data")))

    svc, g = service({OLD: [ev("OLD1", at(10), at(11), "Antiga")],
                      NEW: [ev("NEW0", at(14), at(15), "Nova")]})
    booking = BookingService.__new__(BookingService)
    booking.s, booking.calendar = svc.s, svc
    booking._now = lambda: svc._aware(at(0))
    res = booking._look({"time_min": at(0), "time_max": at(23)})
    check("[booking] the agenda she picks times from holds both calendars",
          "Antiga" in res["summary"] and "Nova" in res["summary"]
          and sorted(g.on("list")) == sorted([NEW, OLD]), res["summary"][:200])


async def p6_clock() -> None:
    print("\n[6] a calendar set to another clock")
    svc, _g = service({NEW: [ev("UTC1", f"{DAY}T07:00:00Z", f"{DAY}T07:30:00Z", "Cedo",
                                 )], OLD: [ev("OLD1", at(10), at(11), "Antiga")]})
    res = await svc.run("list", dict(WINDOW))
    views = {v["title"]: v for v in res["data"]["items"]}
    check("[clock] times Google wrote in UTC are read on his clock",
          views["Cedo"]["start"] == at(4) and views["Cedo"]["end"] == at(4, 30),
          views["Cedo"]["start"])
    check("[clock] times already on his clock are untouched",
          views["Antiga"]["start"] == at(10) and views["Antiga"]["end"] == at(11))
    check("[clock] and the agenda says 04:00, not 07:00",
          "04:00" in res["summary"] and "07:00" not in res["summary"], res["summary"][:120])
    res = await svc.run("update", {"event_id": "UTC1", "title": "Cedo 2"})
    check("[clock] the change line too", "04:00" in res["summary"], res["summary"])


async def p5_change_where_it_lives() -> None:
    print("\n[5] a change acts on the calendar that holds the event")
    svc, g = service({OLD: [ev("OLD1", at(10), at(11), "Antiga")],
                      NEW: [ev("NEW0", at(14), at(15), "Nova")]})
    res = await svc.run("update", {"event_id": "OLD1", "title": "Mudou"})
    check("[update] an old event is patched on the old calendar",
          res.get("ok") and g.on("patch") == [OLD], str(res.get("summary")))
    res = await svc.run("update", {"event_id": "NEW0", "title": "Mudou"})
    check("[update] a new one on the new calendar",
          res.get("ok") and g.on("patch") == [OLD, NEW])
    res = await svc.run("delete", {"event_id": "OLD1"})
    check("[delete] an old event is cancelled on the old calendar",
          res.get("ok") and g.on("delete") == [OLD] and res["data"]["title"] == "Mudou")
    res = await svc.run("delete", {"event_id": "NEW0"})
    check("[delete] a new one on the new calendar", g.on("delete") == [OLD, NEW])
    res = await svc.run("update", {"event_id": "GONE", "title": "Z"})
    check("[update] an id on neither calendar fails and patches nothing",
          not res.get("ok") and len(g.on("patch")) == 2)

    svc, g = service({NEW: [ev("BOTH", at(10), at(11), organizer={"email": "old@example.com"})],
                      OLD: [ev("BOTH", at(10), at(11),
                               organizer={"email": "old@example.com", "self": True})]})
    await svc.run("update", {"event_id": "BOTH", "start": at(12)})
    check("[update] on both calendars: the copy he organises is the one moved",
          g.on("patch") == [OLD])

    class Boom(_Events):
        def get(self, **kw):
            self.calls.append(("get", kw))
            return _Req(raises=_Err(500))

    svc, g = service({OLD: [ev("OLD1", at(10), at(11))], NEW: []})
    g._events = Boom(g._events.cals)
    res = await svc.run("update", {"event_id": "OLD1", "title": "Z"})
    check("[update] a failed read is a failure, never 'not on this calendar'",
          not res.get("ok") and g.on("patch") == [])


async def main() -> int:
    await p1_off()
    await p2_create_and_read()
    await p3_same_event_twice()
    await p4_busy_and_booking()
    await p5_change_where_it_lives()
    await p6_clock()
    print(f"\n{_checks['pass']} passed, {_checks['fail']} failed")
    return 1 if _checks["fail"] else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
