"""Live check — the two-calendar setup against the real Google Calendar.

run_two_calendars.py proves what the code asks Google for. Only Google can show what it answers
when one account writes to a calendar another account shared with it: who the organiser is,
whether a video call is created, whether the event can then be found, moved and cancelled.

It writes ONE throwaway event on the create calendar, at 04:00 three days from now, with no guest
and no notice to anyone, and cancels it before it ends, whatever happened in between. Events
already on either calendar are only read.

It needs GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN, GOOGLE_CALENDAR_ID and
GOOGLE_CREATE_CALENDAR_ID in the environment:

    cd "Lisa flow" && .venv/bin/python tests/live_two_calendars.py
Exits non-zero if any check fails.
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from app.config import Settings  # noqa: E402
from app.tools.calendar import GoogleCalendarService  # noqa: E402

TITLE = "Lisa calendar check (safe to delete)"
_checks = {"pass": 0, "fail": 0}


def check(name: str, cond: bool, detail: str = "") -> None:
    tail = f"  ({detail})" if detail else ""
    print(f"[{'PASS' if cond else 'FAIL'}] {name}{tail}")
    _checks["pass" if cond else "fail"] += 1


def _status(exc: Exception):
    return getattr(getattr(exc, "resp", None), "status", None)


async def main() -> int:
    s = Settings(short_links_enabled=False)
    svc = GoogleCalendarService(s)
    cals = svc._cals()
    if len(cals) != 2:
        print("Needs GOOGLE_CREATE_CALENDAR_ID set to a calendar other than GOOGLE_CALENDAR_ID.")
        return 2
    new, old = cals
    api = svc._service().events()

    day = (svc._now() + timedelta(days=3)).replace(hour=4, minute=0, second=0, microsecond=0)
    start, end = day.isoformat(), (day + timedelta(minutes=30)).isoformat()
    week = dict(timeMin=svc._now().isoformat(),
                timeMax=(svc._now() + timedelta(days=14)).isoformat(),
                singleEvents=True, orderBy="startTime", maxResults=250)

    counts = {}
    for cal in cals:
        counts[cal] = api.list(calendarId=cal, **week).execute().get("items", [])
    merged = svc._list_events(**week)
    check("both calendars can be read",
          True, f"next 14 days: {len(counts[new])} on the create calendar, "
                f"{len(counts[old])} on the other, {len(merged)} merged")
    check("the merged read holds every event of both, once each",
          {e["id"] for e in merged} == {e["id"] for c in cals for e in counts[c]})

    mine = next((e for e in counts[old] if (e.get("organizer") or {}).get("self")), None)
    if mine:
        cal, _ev = svc._locate(mine["id"])
        check("an event he organises on the other calendar is located there", cal == old)
    else:
        print("[SKIP] no event of his own on the other calendar in the next 14 days")

    eid = None
    try:
        res = await svc.run("create", {"title": TITLE, "start": start, "end": end,
                                       "virtual": True, "send_invites": False})
        data = res.get("data") or {}
        eid = data.get("event_id")
        check("create succeeds", bool(res.get("ok") and eid), res.get("summary", "")[:160])
        if not eid:
            return 1
        raw = api.get(calendarId=new, eventId=eid).execute()
        org = (raw.get("organizer") or {}).get("email", "")
        check("the event is on the create calendar and he organises it under that address",
              org.lower() == new.lower(), f"organizer domain: {org.split('@')[-1]}")
        check("a video call was created", bool(data.get("meet_link")))
        check("the time comes back on his clock, whatever clock that calendar is set to",
              svc._aware(data.get("start")).utcoffset() == day.utcoffset()
              and svc._aware(data.get("start")) == day, str(data.get("start")))
        try:
            api.get(calendarId=old, eventId=eid).execute()
            on_old = True
        except Exception as exc:
            on_old = _status(exc) != 404
        check("it is not on the other calendar", not on_old)

        res = await svc.run("busy", {"verb": "create",
                                     "write": {"title": "x", "start": start, "end": end}})
        check("the busy check sees it", (res.get("data") or {}).get("conflict") is True)
        res = await svc.run("find", {"query": TITLE, "time_min": start,
                                     "time_max": (day + timedelta(days=1)).isoformat()})
        check("find returns it",
              eid in [v.get("event_id") for v in (res.get("data") or {}).get("items", [])])
        later = (day + timedelta(hours=1)).isoformat()
        res = await svc.run("update", {"event_id": eid, "start": later, "send_invites": False})
        check("update moves it", bool(res.get("ok")), res.get("summary", "")[:120])
    finally:
        if eid:
            res = await svc.run("delete", {"event_id": eid, "send_invites": False})
            try:
                gone = api.get(calendarId=new, eventId=eid).execute().get("status") == "cancelled"
            except Exception as exc:
                gone = _status(exc) in (404, 410)
            check("delete cancels it: nothing is left behind", bool(res.get("ok")) and gone)

    print(f"\n{_checks['pass']} passed, {_checks['fail']} failed")
    return 1 if _checks["fail"] else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
