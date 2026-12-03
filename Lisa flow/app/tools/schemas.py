"""Per-verb input schemas for the calendar tool.

These compose into the calendar skill's enforced-JSON output as the `actions.items` anyOf — one
flat object per verb (see skills.output_schema_for). Each entry is (required, properties)
WITHOUT the `task` discriminator; the fan-out injects `task: {const: "calendar.<verb>"}`.

UNION-CAP RULE (hard): Anthropic structured outputs reject a schema with more than 16
union/array-typed params (`anyOf` or `type:array`). So optional fields are simply LEFT OUT
of `required` (plain-typed) — never wrapped as `anyOf:[T, null]`. The handler reads inputs
with `.get()`, so an absent optional is None either way. The only arrays here are the
`attendees` lists. See tests/run_step3.py for the <= 16 guard."""
from __future__ import annotations

_STR = {"type": "string"}
_INT = {"type": "integer"}
_BOOL = {"type": "boolean"}
# The weekday of the event's day, as she means it. Checked in code against "start"
# (skills/weekday_check.py) and dropped before anything runs. REQUIRED on create and update, so it
# adds nothing to the 24-optional cap (calendar sits at 23).
_WEEKDAY = {"type": "string", "enum": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
                                       "Saturday", "Sunday"]}
# The zone the event's time was said in, as an IANA name ("America/Los_Angeles"). Checked in code
# against the offset in "start" (skills/timezone_check.py); kept on the action only when it is
# another clock than the owner's, where the card shows both and the event is stored in it.
# REQUIRED on create and update, like `weekday`, so it adds nothing to the 24-optional cap.
_ZONE = {"type": "string"}
_STRARR = {"type": "array", "items": {"type": "string"}}


def _verb(required: list[str], properties: dict) -> dict:
    """A verb's input contract: mandatory fields in `required`, the rest optional by omission."""
    return {"required": list(required), "properties": dict(properties)}


# NO `confirmed` FIELD, DELIBERATELY. Approval is `_approved_by`, stamped by resolve_pending on
# the owner's own message and absent from every schema the model sees (skills/confirm.py). A
# model-writable approval flag was only ever advisory — the gate stopped reading it when a
# repeated tool failure had the model set it itself — so it was three optional slots and three
# lines of prompt buying nothing. Those slots are what `all_day` is paid for. Do not reintroduce it.

# create — needs only title + start; everything else optional.
# NB: Anthropic caps the TOTAL optional-parameter count of an enforced schema at 24 (a
# separate limit from the 16 union/array cap; see count_optionals + run_step3) — verified
# against the live API, which rejects 25 with "too many optional parameters". duration_min
# was dropped (use `end`) to keep margin under it; the handler still honours it if present.
CREATE = _verb(
    ["title", "start", "weekday", "timezone"],
    {
        "title": _STR,
        "start": _STR,            # ISO 8601 with offset, resolved by the model
        "weekday": _WEEKDAY,      # the start's weekday; a check, never sent to Google
        "timezone": _ZONE,        # the zone the time was said in; checked against start's offset
        "end": _STR,              # ISO 8601; omitted -> start + default_meeting_minutes
        "virtual": _BOOL,         # true -> Google Meet link; nulls location (video wins)
        "location": _STR,
        "attendees": _STRARR,     # emails — ALWAYS the complete final list, never a delta
        "send_invites": _BOOL,    # default true; false -> don't email guests (sendUpdates=none)
        "all_day": _BOOL,         # true -> a whole-day event; start/end are read as dates
    },
)

# list — the plain agenda read; no required fields. "hours" is an hour range on each day of the
# window ("17:00-18:00"): the read had one start and one end, so "what do I have between 17 and 18
# every day this week" could only be asked as the whole week. It is the 24th optional of 24.
LIST = _verb(
    [],
    {"time_min": _STR, "time_max": _STR, "hours": _STR},
)

# find — the robust prose->event_id resolver; no required fields (the model fills what it inferred).
FIND = _verb(
    [],
    {
        "query": _STR,            # full-text over summary/description/location/attendees
        "attendee": _STR,         # name or email to anchor/rank on
        "time_min": _STR,
        "time_max": _STR,
    },
)

# update — needs a resolved event_id; any create-like field may be patched.
UPDATE = _verb(
    ["event_id", "weekday", "timezone"],
    {
        "event_id": _STR,
        "weekday": _WEEKDAY,      # the event's weekday after the change; checked when "start" moves
        "timezone": _ZONE,        # the zone a new "start" is said in; ignored when it does not move
        "title": _STR,
        "start": _STR,
        "end": _STR,
        "virtual": _BOOL,
        "location": _STR,
        "attendees": _STRARR,     # ALWAYS the complete final list — patch REPLACES the array
        "send_invites": _BOOL,
        "all_day": _BOOL,
    },
)

# delete — needs a resolved event_id.
DELETE = _verb(
    ["event_id"],
    {
        "event_id": _STR,
        "send_invites": _BOOL,   # default true; false -> cancel without emailing the guests
    },
)

# remember — the address-book write. EVERY field is required, so this branch adds ZERO to both
# enforced-schema caps (a branch contributes len(properties) - len(required) optionals, and no
# anyOf/array here). Verified against the live fan-out: 8/16 unions, 23/24 optionals, unchanged
# (24/24 since `hours` on list).
# It is a side-effect verb: stripped at the confirm node, never executed, never rendered.
REMEMBER = _verb(
    ["name", "email"],
    {"name": _STR, "email": _STR},
)

CALENDAR_TASK_SCHEMAS: dict[str, dict] = {
    "create": CREATE,
    "list": LIST,
    "find": FIND,
    "update": UPDATE,
    "delete": DELETE,
    "remember": REMEMBER,
}
