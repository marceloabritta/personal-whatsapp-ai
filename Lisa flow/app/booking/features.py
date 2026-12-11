"""Facts about a time, worked out in code from his calendar, logged beside her reason for it.

Her `why` is free text; these are the same situation as numbers, so the choices that repeat can be
counted later without reading every reason ("she never offers less than 40 minutes after an
in-person meeting", "the 9:00 slots are the ones turned down"). Pure: no I/O, no names, no titles,
nothing that says what any other event is."""
from __future__ import annotations

from datetime import datetime, timedelta, tzinfo

from ..zones import zone_of

_VIDEO_WORDS = ("meet.google", "zoom.us", "teams.microsoft", "google meet", "zoom", "teams",
                "whereby", "webex", "http://", "https://")


def event_kind(e: dict) -> str:
    """"in_person" | "call" | "other" for an agenda event."""
    loc = (e.get("location") or "").strip().lower()
    if e.get("video") or (loc and any(w in loc for w in _VIDEO_WORDS)):
        return "call"
    if loc:
        return "in_person"
    return "other"


def _at(iso: str | None, zone: tzinfo | None) -> datetime | None:
    try:
        dt = datetime.fromisoformat(iso) if iso else None
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None and zone is not None:
        dt = dt.replace(tzinfo=zone)
    return dt.astimezone(zone) if zone is not None else dt


def timed_busy(agenda: dict | None, zone: tzinfo | None) -> list[tuple[datetime, datetime, dict]]:
    """[(start, end, event)] for the events that take his time, on his clock, in order."""
    out = []
    for e in (agenda or {}).get("events") or []:
        if e.get("all_day") or not e.get("busy", True):
            continue
        s, en = _at(e.get("start"), zone), _at(e.get("end"), zone)
        if s is not None and en is not None and en > s:
            out.append((s, en, e))
    return sorted(out, key=lambda x: x[0])


def slot_features(start_iso: str | None, end_iso: str | None, agenda: dict | None, *,
                  home_tz: str, counterpart_tz: str | None = None,
                  now: datetime | None = None) -> dict:
    zone = zone_of(home_tz)
    start, end = _at(start_iso, zone), _at(end_iso, zone)
    if start is None:
        return {}
    if end is None or end <= start:
        end = start + timedelta(minutes=30)
    day = start.date()
    busy = timed_busy(agenda, zone)
    same_day = [b for b in busy if b[0].date() == day or b[1].date() == day]
    before = [b for b in same_day if b[1] <= start]
    after = [b for b in same_day if b[0] >= end]
    prev = max(before, key=lambda b: b[1]) if before else None
    nxt = min(after, key=lambda b: b[0]) if after else None
    all_day = any(e.get("all_day") and (_at(e.get("start"), zone) or start).date() <= day
                  <= (_at(e.get("end"), zone) or start).date()
                  for e in (agenda or {}).get("events") or [])
    out = {
        "weekday": start.weekday(),
        "hour": round(start.hour + start.minute / 60, 2),
        "minutes": int((end - start).total_seconds() // 60),
        "day_events": len(same_day),
        "day_in_person": sum(1 for b in same_day if event_kind(b[2]) == "in_person"),
        "gap_before_min": int((start - prev[1]).total_seconds() // 60) if prev else None,
        "prev_kind": event_kind(prev[2]) if prev else None,
        "gap_after_min": int((nxt[0] - end).total_seconds() // 60) if nxt else None,
        "next_kind": event_kind(nxt[2]) if nxt else None,
        "all_day_event": all_day or None,
        "overlaps": any(s < end and en > start for s, en, _ in busy) or None,
    }
    if now is not None:
        out["days_ahead"] = (day - now.astimezone(zone).date()).days if zone else None
    other = zone_of(counterpart_tz) if counterpart_tz else None
    if other is not None and zone is not None:
        there = start.astimezone(other)
        if there.utcoffset() != start.utcoffset():
            out["their_hour"] = round(there.hour + there.minute / 60, 2)
    return {k: v for k, v in out.items() if v is not None}
