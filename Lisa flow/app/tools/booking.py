"""The booking skill's handler: look at his calendar, offer times, book one, drop the booking.

Built from settings alone like every handler; deps attaches the calendar handler it reads and
writes through (`calendar`), the bookings record (`bookings`) and the presets (`presets`).

`look` is the one place the model is shown his calendar with titles and places, because choosing a
good time is judgment that needs them ("Almoço com Ana" at noon in Pinheiros is why 13:15 in the
Faria Lima is too tight). What it returns is for choosing only: the summary goes to the model, the
record keeps "booking.look ran", and `skills/booking.py` checks every message she then writes
against the titles and places she was shown."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from ..booking.features import event_kind, slot_features
from ..zones import zone_key, zone_of
from .base import ActionResult

log = logging.getLogger("mary.booking.tool")

_WD = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_LOOK_FIELDS = ("items(id,status,transparency,eventType,summary,location,start,end,hangoutLink,"
                "conferenceData(entryPoints(entryPointType)),attendees(self,responseStatus))")
_MAX_EVENTS = 250


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


class BookingService:
    """Local tool handler for the `booking` domain."""

    def __init__(self, settings) -> None:
        self.s = settings
        self.calendar = None   # GoogleCalendarService, attached in deps
        self.bookings = None   # booking.store.Bookings, attached in deps
        self.presets = None    # Presets, attached in deps when presets are on

    # --- helpers ---------------------------------------------------------------------------
    def _zone(self):
        return zone_of(self.s.calendar_timezone)

    def _now(self) -> datetime:
        return datetime.now(self._zone())

    def _parse(self, iso: str | None) -> datetime | None:
        try:
            dt = datetime.fromisoformat(iso) if iso else None
        except (TypeError, ValueError):
            return None
        if dt is None:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=self._zone())

    def look_range(self, inputs: dict) -> tuple[datetime, datetime]:
        """The days to read: what the model asked for, from now at the earliest, at most
        BOOKING_LOOK_MAX_DAYS long; BOOKING_LOOK_DAYS from now when it asked for nothing."""
        now = self._now().replace(second=0, microsecond=0)
        lo = self._parse(inputs.get("time_min")) or now
        lo = max(lo, now)
        hi = self._parse(inputs.get("time_max"))
        if hi is not None and hi.hour == 0 and hi.minute == 0 and hi.second == 0:
            hi = hi + timedelta(days=1)  # "until Friday" means through the end of Friday
        if hi is None or hi <= lo:
            hi = (now + timedelta(days=int(self.s.booking_look_days))).replace(hour=23, minute=59)
        cap = lo + timedelta(days=int(self.s.booking_look_max_days))
        return lo, min(hi, cap)

    # --- look ------------------------------------------------------------------------------
    def _look(self, inputs: dict) -> ActionResult:
        cal = self.calendar
        lo, hi = self.look_range(inputs)
        items = cal._service().events().list(
            calendarId=cal._cal(), timeMin=lo.isoformat(), timeMax=hi.isoformat(),
            singleEvents=True, orderBy="startTime", maxResults=_MAX_EVENTS,
            fields=_LOOK_FIELDS).execute().get("items", [])
        zone = self._zone()
        events = []
        for e in items:
            if e.get("status") == "cancelled" or e.get("eventType") == "workingLocation":
                continue
            if any(a.get("self") and a.get("responseStatus") == "declined"
                   for a in e.get("attendees") or []):
                continue
            st, en = e.get("start") or {}, e.get("end") or {}
            all_day = bool(st.get("date"))
            video = bool(e.get("hangoutLink") or any(
                p.get("entryPointType") == "video"
                for p in ((e.get("conferenceData") or {}).get("entryPoints") or [])))
            view = {
                "start": st.get("dateTime") or st.get("date"),
                "end": en.get("dateTime") or en.get("date"),
                "all_day": all_day,
                "title": (e.get("summary") or "").strip() or None,
                "location": (e.get("location") or "").strip() or None,
                "video": video,
                "busy": e.get("transparency") != "transparent" and not all_day,
            }
            if not all_day:
                s_dt, e_dt = self._parse(view["start"]), self._parse(view["end"])
                if s_dt is None or e_dt is None:
                    continue
                view["start"], view["end"] = _iso(s_dt.astimezone(zone)), _iso(e_dt.astimezone(zone))
            events.append(view)
        agenda = {"from": _iso(lo), "to": _iso(hi), "tz": self.s.calendar_timezone,
                  "events": events, "read_at": _iso(self._now())}
        return {"ok": True, "summary": self.agenda_text(agenda), "private": True,
                "data": {"state": {"booking_agenda": agenda}, "events": len(events)}}

    def agenda_text(self, agenda: dict) -> str:
        """His calendar as the model reads it: every day of the range, each event's hours, title,
        and whether it is a call or in person (and where), on his own clock."""
        zone = self._zone()
        lo, hi = self._parse(agenda["from"]), self._parse(agenda["to"])
        by_day: dict = {}
        for e in agenda["events"]:
            if e["all_day"]:
                try:
                    first = datetime.fromisoformat(e["start"]).date()
                    last = datetime.fromisoformat(e["end"]).date() - timedelta(days=1)
                except (TypeError, ValueError):
                    continue
                d = first
                while d <= last:
                    by_day.setdefault(d, []).append(("all day", e))
                    d += timedelta(days=1)
            else:
                s = self._parse(e["start"])
                by_day.setdefault(s.date(), []).append((s.strftime("%H:%M"), e))
        lines = [
            f"{self.s.owner_name}'s calendar from {lo:%a %Y-%m-%d %H:%M} to {hi:%a %Y-%m-%d %H:%M}, "
            f"on his own clock ({self.s.calendar_timezone}). It is for choosing times only: never "
            f"write any of it in a message, not a title, a place, a person or an hour of something "
            f"else he has."]
        d = lo.date()
        while d <= hi.date():
            items = sorted(by_day.get(d, []), key=lambda x: (x[0] != "all day", x[0]))
            if not items:
                lines.append(f"{_WD[d.weekday()]} {d:%Y-%m-%d}: nothing booked")
            else:
                lines.append(f"{_WD[d.weekday()]} {d:%Y-%m-%d}:")
                for when, e in items:
                    title = f'"{e["title"]}"' if e.get("title") else "(no title)"
                    if when == "all day":
                        lines.append(f"  all day  {title}")
                        continue
                    end = self._parse(e["end"]).astimezone(zone).strftime("%H:%M")
                    kind = event_kind(e)
                    how = {"call": "call", "in_person": f"in person, at {e.get('location')}",
                           "other": "no place, no call"}[kind]
                    free = "; marked free, he is available" if not e.get("busy") else ""
                    lines.append(f"  {when}-{end}  {title} ({how}{free})")
            d += timedelta(days=1)
        if len(agenda["events"]) >= _MAX_EVENTS:
            lines.append(f"(Only the first {_MAX_EVENTS} events were read; look at fewer days.)")
        return "\n".join(lines)

    # --- offer -----------------------------------------------------------------------------
    async def _offer(self, inputs: dict) -> ActionResult:
        if self.bookings is None:
            return {"ok": False, "error": "unavailable", "summary": "Bookings are unavailable."}
        agenda = inputs.get("_agenda") or {}
        tz = self.s.calendar_timezone
        minutes = int(inputs.get("minutes") or self.s.default_meeting_minutes)
        other_tz = zone_key(inputs.get("counterpart_timezone"))
        if other_tz == zone_key(tz):
            other_tz = None
        now = self._now()
        slots = []
        for s in inputs.get("slots") or []:
            slots.append({"start": s["start"], "end": s["end"], "why": s.get("why"),
                          "features": slot_features(s["start"], s["end"], agenda, home_tz=tz,
                                                    counterpart_tz=other_tz, now=now)})
        passed = []
        for p in inputs.get("passed_over") or []:
            start = self._parse(p.get("start"))
            if start is None:
                continue
            end = _iso(start + timedelta(minutes=minutes))
            passed.append({"start": p["start"], "end": end, "why": p.get("why"),
                           "features": slot_features(p["start"], end, agenda, home_tz=tz,
                                                     counterpart_tz=other_tz, now=now)})
        thread = await self.bookings.offer(
            chat=inputs.get("_chat") or {}, slots=slots, passed_over=passed, minutes=minutes,
            fmt=inputs.get("format") or "ask", counterpart_tz=other_tz,
            by=inputs.get("_by") or "owner", loop_id=inputs.get("_loop_id"),
            called_for=inputs.get("_called_for"), lang=inputs.get("_lang"),
            counterpart=inputs.get("_counterpart"), look=agenda)
        times = "; ".join(f"{s['n']}. {s['start']} to {s['end']}" for s in thread["slots"])
        until = datetime.fromtimestamp(float(thread["expires_at"]), self._zone())
        return {"ok": True,
                "summary": (f"Offered in the chat: {times}. The system wrote and sent that message. "
                            f"Wait for their answer; the booking stays open until {until:%a %Y-%m-%d %H:%M}."),
                "data": {"thread": thread, "owner": self.s.owner_name,
                         "state": {"booking_thread": thread}}}

    # --- book ------------------------------------------------------------------------------
    def calendar_write(self, inputs: dict) -> dict:
        """The booking as the calendar handler's create: a call gets a Meet, a meeting in person
        its place (a saved place's name becomes its address), and his guest-email preset."""
        write = {"title": inputs.get("title"), "start": inputs.get("start"),
                 "end": inputs.get("end")}
        for k in ("timezone", "description", "send_invites"):
            if inputs.get(k) not in (None, ""):
                write[k] = inputs[k]
        write["attendees"] = [a.strip() for a in inputs.get("attendees") or [] if a and a.strip()]
        if inputs.get("format") == "in_person":
            write["virtual"] = False
            loc = (inputs.get("location") or "").strip()
            if loc:
                place = self.presets.place(loc) if self.presets is not None else None
                write["location"] = place["address"] if place else loc
        else:
            write["virtual"] = True
        if "send_invites" not in write and self.presets is not None and not self.presets.notify_guests():
            write["send_invites"] = False
        return write

    async def _book(self, inputs: dict) -> ActionResult:
        cal = self.calendar
        write = self.calendar_write(inputs)
        delegated = bool(inputs.get("_delegated"))
        if delegated:
            # Nobody saw a card for this time, so it is looked at once more, just before it is
            # written: a time free when she offered it may have been taken since.
            seen = await cal.run("busy", {"verb": "create", "write": write})
            data = (seen or {}).get("data") or {}
            if (seen or {}).get("ok") and data.get("conflict"):
                free = ", ".join(f"{w['start']} to {w['end']}" for w in data.get("free") or [])
                return {"ok": False, "error": "busy",
                        "summary": (f"Not booked: {self.s.owner_name} is no longer free at "
                                    f"{data.get('start')} (something else was put there since you "
                                    f"offered it; never say what). Free that day: "
                                    f"{free or 'nothing long enough'}. Tell them this time is no "
                                    f"longer free and offer the nearest good alternatives "
                                    f"(booking.offer).")}
        res = await cal.run("create", write)
        if not (res or {}).get("ok"):
            return res
        d = res.get("data") or {}
        if self.bookings is not None and inputs.get("_thread_id"):
            feats = slot_features(write["start"], write["end"], inputs.get("_agenda"),
                                  home_tz=self.s.calendar_timezone, now=self._now())
            await self.bookings.booked(
                inputs.get("_thread_id"), start=write["start"], end=write["end"],
                event_id=d.get("event_id"), why=inputs.get("why"), features=feats,
                by=inputs.get("_by") or "other", delegated=delegated)
        return {**res, "data": {**d, "format": inputs.get("format"),
                                "state": {"booking_thread": None}}}

    # --- drop ------------------------------------------------------------------------------
    async def _drop(self, inputs: dict) -> ActionResult:
        if self.bookings is None or not inputs.get("_thread_id"):
            # Nothing being arranged here: a meeting already booked is not let go by this. Saying it
            # was is how "cancelei a reunião" went out with the event still on his calendar.
            return {"ok": False, "error": "nothing_open",
                    "summary": ("Nothing was cancelled: no booking is being arranged here. A meeting "
                                "already booked is still on his calendar; to cancel or move it, hand "
                                "it to the calendar skill (call), which shows him a card first.")}
        await self.bookings.close(inputs["_thread_id"], "dropped",
                                  reason=(inputs.get("reason") or "")[:200] or None,
                                  by=inputs.get("_by") or "owner")
        return {"ok": True, "summary": "The booking is closed; nobody here is waited on any more.",
                "data": {"state": {"booking_thread": None}}}

    # --- dispatch --------------------------------------------------------------------------
    async def run(self, verb: str, inputs: dict) -> ActionResult:
        try:
            if verb == "look":
                if self.calendar is None:
                    return {"ok": False, "error": "unavailable", "summary": "No calendar."}
                return await asyncio.to_thread(self._look, inputs)
            if verb == "offer":
                return await self._offer(inputs)
            if verb == "book":
                return await self._book(inputs)
            if verb == "drop":
                return await self._drop(inputs)
            if verb == "busy":  # the card's look before it is shown (skills/booking.py)
                return await self.calendar.run("busy", inputs)
        except Exception as exc:  # never raise into the graph
            log.exception("booking.%s failed", verb)
            transient = getattr(self.calendar, "_is_transient", lambda e: False)(exc)
            return {"ok": False, "error": "transient" if transient else type(exc).__name__,
                    "summary": f"booking.{verb} failed"}
        return {"ok": False, "error": "unknown_verb", "summary": f"no booking verb {verb!r}"}
