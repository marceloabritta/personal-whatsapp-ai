"""The timing half of the review — pure arithmetic, no model call, no I/O.

The question is about the machine, not the answer: given the conversation as it stood, how long
did the system take to say something, and was that adequate for the work?

WHAT IS MEASURED: from the LAST HUMAN MESSAGE before the reply, to the reply going out. Not
end-to-end from the start of a task (that blurs the moment a task spans several loops), and not
from the message that happened to trigger the activation — those differ on ~16% of turns, almost
all of them silent turns in busy group chats where the activation-based number is just counting
other people's chatter.

Replies and silences are scored against DIFFERENT budgets. Nobody waits on a non-answer, so a
slow silence looks free — and is not: main.py holds a per-thread lock for the whole turn, so those
seconds are charged to whoever speaks next in that chat. Producing nothing should never be slow,
whatever the topic, so silence gets one flat budget instead of the task's.

A turn that was OVERTAKEN — a newer human message landed before it finished — is measured but not
charged. The wait is real arithmetic, but it is a wait nobody was serving: the conversation had
already moved past the message the clock is counting from. v2 charged those, and its three worst
latency figures (399.7s, 293.5s, 255.9s) all turned out to be one abandoned loop running itself out.

Everything here is a pure function of already-recorded numbers, so the budgets can be re-tuned and
the whole history re-scored in milliseconds — no judge re-run, no token spend. Quality verdicts are
the expensive half; timing verdicts are free."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .taxonomy import DEFAULT_TASK_CLASS

# The listening window (config.loop_ttl_seconds). Kept as the line the baseline counts replies
# against, and no longer a gap of its own. Until v9 a turn past it was filed `window_expired` at
# major, on the belief that the session had expired as she answered and the follow-up was dropped.
# It is not: act_node reopens the window as the reply goes out (for longer when she asked
# something), and main.py holds a per-thread lock, so a message sent during a long turn reaches
# the gate after the window is open again. Six such findings were filed on history searches of
# about 70s, each with its follow-up answered. A long reply is slow, and its budget band says so.
WINDOW_SECONDS = 60.0

# Past this, a turn that delivered nothing is major rather than minor — someone waited, and got
# no answer at all.
SLOW_SILENT_SECONDS = 30.0


@dataclass(frozen=True)
class Budget:
    """`good` up to `good_s`; `slow` up to `slow_s`; `breach` beyond.

    `per_audio_second` scales the budget with the length of a voice note — the only task whose
    honest cost depends on its input size."""
    good_s: float
    slow_s: float
    per_audio_second: float = 0.0

    def band(self, secs: float, audio_sec: Optional[float] = None) -> str:
        extra = (audio_sec or 0.0) * self.per_audio_second
        if secs <= self.good_s + extra:
            return "good"
        if secs <= self.slow_s + extra * 2:
            return "slow"
        return "breach"


# RECALIBRATED from the first full run (126 turns), per task class and per turn kind. The v1
# numbers were guesses anchored on the pooled median and turned out far too tight for everything
# except calendar_write — they fired on the majority of traffic, which ranks nothing:
#
#   task            measured p50 / p90     v1 over-budget     v2 over-budget
#   calendar_write       7.0 / 16.2          4 of 67  (6%)     unchanged — well calibrated
#   ack (reply)         13.0 / 43.9          5 of  8 (63%)     good 15 / slow 30
#   silence             12.7 / 39.5         26 of 36 (72%)     good 15 / slow 30
#   transcription       20.2 / 48.1          5 of  5 (100%)    see the audio note below
#   web_lookup          39.9 / 196.8         4 of  4 (100%)    good 30 / slow 60
#
# The rule these follow: a budget should fire on the TAIL, not on the median. Anything that flags
# more than about a fifth of its own traffic is measuring the baseline, not a fault.
BUDGETS: dict[str, Budget] = {
    "ack":             Budget(good_s=15, slow_s=30),
    "calendar_read":   Budget(good_s=12, slow_s=25),
    "calendar_write":  Budget(good_s=20, slow_s=40),
    # No traffic yet to calibrate against, so these borrow calendar's: same model, same one Google
    # call. Revisit once there are real turns, by the rule above.
    "contacts_read":   Budget(good_s=12, slow_s=25),
    "contacts_write":  Budget(good_s=20, slow_s=40),
    # Transcription genuinely scales with the clip. v1 never actually scaled: the audio length was
    # looked up by the ACTIVATION message id, but the clip is the message that one REPLIES to, so
    # the lookup missed every time and the budget collapsed to a flat 15s — which is why all five
    # breached. The lookup is fixed in review/store.py; the flat part is raised to match the
    # measured floor.
    "transcription":   Budget(good_s=20, slow_s=40, per_audio_second=0.5),
    "web_lookup":      Budget(good_s=30, slow_s=60),
    "web_research":    Budget(good_s=45, slow_s=90),
}

# Silence is scored against this regardless of what the conversation was about. Still stricter
# than any reply budget — producing nothing should never be slow — but no longer firing on the
# median, which was 12.7s against a v1 budget of 8s.
SILENCE_BUDGET = Budget(good_s=15, slow_s=30)


@dataclass(frozen=True)
class Turn:
    """The measured facts about one activation. Everything here already exists in lisa_log."""
    silent: bool
    reply_ts: Optional[float] = None        # when the record was written (reply on the wire)
    last_human_ts: Optional[float] = None   # WhatsApp messageTimestamp of the newest human line
    error: bool = False                     # record.error_category != "none"
    delivery: Optional[str] = None          # "ok" | "failed" | "silent"
    audio_sec: Optional[float] = None       # voice-note length, when this turn transcribed one
    overtaken: bool = False                 # a newer human message landed before this turn ended


@dataclass(frozen=True)
class TimingScore:
    band: str                       # good | slow | breach | unknown
    wait_seconds: Optional[float]
    gaps: list                      # [(code, severity), ...]


def score_timing(turn: Turn, task_class: str = DEFAULT_TASK_CLASS) -> TimingScore:
    """Band one turn's wait and file whatever timing gaps it earns.

    Returns band "unknown" with no gaps when the wait cannot be established — the activation
    message carries no WhatsApp timestamp. Filing nothing beats guessing: an unmeasured turn must
    not be able to inflate a gap count."""
    secs = _wait(turn)

    gaps: list = []
    # A turn that errored or failed to deliver is scored even when the clock is unknown — the
    # no-answer facts stand on their own.
    sev = "major" if (secs is not None and secs > SLOW_SILENT_SECONDS) else "minor"
    if turn.error:
        gaps.append(("no_answer_error", sev))
    if turn.delivery == "failed":
        gaps.append(("delivery_failed", sev))

    if secs is None:
        return TimingScore("unknown", None, gaps)

    budget = SILENCE_BUDGET if turn.silent else BUDGETS.get(task_class, BUDGETS[DEFAULT_TASK_CLASS])
    band = budget.band(secs, turn.audio_sec)
    code = "slow_silence" if turn.silent else "slow_reply"

    if turn.overtaken:
        # Nobody was on the other end of this clock. `overtaken` means a newer human message had
        # already superseded the turn, so the wait is measured to a message the turn was never
        # answering — and the person who sent it had moved on before the seconds were spent. The
        # band is still returned, because the number is true and worth seeing; the GAP is not
        # filed, because charging a stale turn for a wait nobody served is how three of v2's
        # sixteen major findings came to be the same abandoned loop, counted three times.
        return TimingScore(band, round(secs, 3), gaps)

    if band == "breach":
        gaps.append((code, "major"))
    elif band == "slow":
        gaps.append((code, "minor"))

    return TimingScore(band, round(secs, 3), gaps)


def _wait(turn: Turn) -> Optional[float]:
    if turn.reply_ts is None or turn.last_human_ts is None:
        return None
    secs = float(turn.reply_ts) - float(turn.last_human_ts)
    # WhatsApp timestamps are whole seconds from the SENDER's clock, so a small negative skew is
    # normal and means "immediate", not "before it was asked". A large negative is a broken
    # pairing we refuse to score.
    if secs < -5:
        return None
    return max(secs, 0.0)
