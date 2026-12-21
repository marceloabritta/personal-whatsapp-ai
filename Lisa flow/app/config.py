"""Settings — one place, read from env / .env. No secrets in code."""
from __future__ import annotations

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Evolution API (the WhatsApp gateway we call directly).
    evolution_url: str = "http://api:8080"
    evolution_apikey: str = ""
    evolution_instance: str = "secretaria"

    # Trigger tag(s). Accepts the old SECRETARY_TAG_NEW var as an alias.
    mary_trigger_tag: str = Field(
        default="@mary",
        validation_alias=AliasChoices("MARY_TRIGGER_TAG", "SECRETARY_TAG_NEW"),
    )

    owner_name: str = "Marcelo"

    # Listening loop + webhook dedup. In-memory fallback when redis_url is unset.
    redis_url: str | None = None
    loop_ttl_seconds: int = 60  # the listening-window TTL
    # The window while Lisa is waiting on an answer — a confirmation card out, details still to
    # gather, or a question she asked. Finding someone's email or checking a date takes minutes:
    # in the log, answers to her cards landed 70-210s after she asked, past the 60s window, and
    # the fresh tag that followed threw the held booking away.
    await_window_seconds: int = 300
    # How old a card may be for a fresh tag to run the yes under it (carry.py). In the log the
    # re-tag came 46-169s after the card; past half an hour the chat has likely moved on.
    carry_confirm_max_age_seconds: int = 1800

    # Memory: how many WhatsApp messages seed a fresh thread.
    context_window_messages: int = 30

    # Echo store: how long a sent message id is remembered so we never re-ingest our
    # own reply. Only needs to outlive the reseed window; default 7 days.
    echo_ttl_seconds: int = 604800

    # LangGraph checkpointer (Postgres). In-memory fallback when unset (dev/tests).
    database_url: str | None = None

    # Durable loop log (reuses DATABASE_URL; disabled when that is unset). Isolated in
    # its own schema so it never collides with Evolution's or the checkpointer's tables.
    log_enabled: bool = True
    log_schema: str = "mary_log"
    log_queue_max: int = 10_000
    log_retention_events_days: int = 90
    log_retention_loops_days: int = 365

    # Reasoning — provider-neutral selection + Anthropic knobs.
    llm_provider: str = "anthropic"
    anthropic_api_key: str = Field(
        default="", validation_alias=AliasChoices("ANTHROPIC_API_KEY")
    )
    claude_model: str = "claude-opus-4-8"
    claude_effort: str = "high"
    claude_max_tokens: int = 8192
    web_search_max_uses: int = 5
    # Anthropic prompt caching, for her calls and the review judge's. On, the part of a prompt
    # that repeats from one call to the next is read back at a tenth of the input price. Off, the
    # requests are the ones sent before it existed. It changes what a call costs and how fast it
    # starts, never what she is told: the prompt is the same text either way.
    prompt_cache_enabled: bool = True

    # Tools. The read-back loop (list/find/failure -> reason) is bounded so it can't spin.
    max_tool_actions: int = 4

    # Programmatic domain orchestrator. `default_domain` is the router's fallback skill (web is
    # read-only, so it is the safe default on a classifier miss). `router_effort` is the cheap
    # reasoning effort for the ambiguity-only domain classifier.
    default_domain: str = "web"
    router_effort: str = "low"

    # Transcription — provider-neutral seam (app/transcription/), AssemblyAI first.
    transcription_enabled: bool = True
    transcription_provider: str = "assemblyai"
    assemblyai_api_key: str = Field(
        default="", validation_alias=AliasChoices("ASSEMBLYAI_API_KEY")
    )
    # Language for the transcript. "auto" → the provider detects it (drives the fast-path
    # reply header without a reasoning pass); or pin an ISO code.
    assemblyai_language: str = "auto"
    transcription_max_poll_seconds: int = 120   # provider poll ceiling
    transcription_request_timeout: float = 60.0  # per-HTTP-call timeout
    transcription_cache_max: int = 512           # in-process LRU size (wa_id -> transcript)
    long_audio_seconds: int = 120                # past this, deliver a .txt instead of inline
    max_context_transcriptions: int = 8          # per-turn cap in the context pass
    transcription_concurrency: int = 4           # semaphore width for the context gather
    # Reactive fast path: how a reply-to-audio is recognised WITHOUT the model.
    transcribe_fuzzy_threshold: float = 0.82     # difflib ratio a token must clear
    transcribe_on_empty_reply: bool = True       # bare @mary on a voice note → transcribe

    # Media context — images & PDFs passed to the model as inline base64 blocks (the twin of the
    # transcription pass; reuses transcription_concurrency for the download gather).
    media_enabled: bool = False                  # master switch; ships off until verified
    max_context_media: int = 8                   # per-turn image/PDF cap in the context pass
    media_max_item_bytes: int = 15_000_000       # per-file ceiling before a marker fallback
    media_request_budget_bytes: int = 28_000_000 # total media/turn — headroom under Claude's 32MB

    # Auto-transcription — the roster-driven ambient path (app/roster.py + nodes/auto_transcribe).
    # Ships OFF, the way MEDIA_ENABLED did: turn it on per service once it has been watched live.
    auto_transcribe_enabled: bool = False
    auto_transcribe_max_seconds: int = 600    # skip clips longer than this (declared length)
    auto_transcribe_daily_cap: int = 40       # per-chat transcripts/day; 0 = no cap
    auto_transcribe_report_failures: bool = False  # ambient output stays quiet when it fails
    auto_transcribe_quote_reply: bool = True  # reply attached to the audio; off = plain message
    roster_cache_ttl: float = 30.0            # seconds before the gate's snapshot re-reads

    # Setup — the self-chat configuration skill (app/skills/setup.py).
    setup_enabled: bool = True
    # The listening window while a setup loop is open. Leaving the chat, finding a contact and
    # forwarding their card takes far longer than the 60s conversational window.
    setup_window_seconds: int = 300
    setup_group_candidates: int = 5           # groups offered when nothing matches well
    # The owner's own JID, for recognising his chat with himself. Derived from Evolution at boot
    # when left empty (see main.py lifespan).
    owner_jid: str = ""

    # Meeting presets (app/presets.py) — his standard meeting length, video call, guest emails
    # and saved places, set from setup. Ships OFF, the way contacts did: with it off the setup
    # verbs, the menu item and the calendar's presets block are all absent, so the build is the
    # pre-feature one. An unset preset reads as today's behaviour either way.
    presets_enabled: bool = False
    presets_cache_ttl: float = 30.0           # seconds before the snapshot re-reads the table

    # Google Calendar tool — OAuth2 refresh-token client on the owner's own account.
    google_client_id: str = ""
    google_client_secret: str = ""
    google_refresh_token: str = ""
    google_calendar_id: str = "primary"
    # A second calendar the same account may write to (shared with "make changes to events").
    # Set, new events are created there, so he organises them under that address; reads cover
    # both calendars and a change acts on the one that holds the event. Empty = one calendar.
    google_create_calendar_id: str = ""
    # The booking card's event link goes out as tinyurl.com/<code> (tools/shortlink.py) instead
    # of Google's ~130-character link. Off, the card carries the long link, as before.
    short_links_enabled: bool = True
    default_meeting_minutes: int = 45
    default_start_hour: str = "09:00:00"   # all-day -> timed, when no hour is given
    calendar_timezone: str = "America/Sao_Paulo"

    # The busy check — before a booking's card is shown, his calendar is read for that time
    # (skills/calendar.py). When something is already there no card goes out: she says he is not
    # free, never what the other thing is, and may offer one other time. Ships OFF, like the
    # features before it: with it off no read is made and the prompt says nothing about it.
    busy_check_enabled: bool = False
    # The part of a day she may offer another time in, on his clock. A meeting asked for outside
    # it widens it to hold that meeting.
    free_day_from_hour: int = 8
    free_day_until_hour: int = 20

    # Booking for him (app/booking/, skills/booking.py). "@lisa find a time for me and Felipe" in
    # the chat with that person: she reads his calendar, chooses three times, offers them there,
    # waits days for the answer, and books it. Ships OFF: with it off the skill cannot be routed
    # to, nothing about it reaches a prompt or a schema, and no chat is held.
    booking_enabled: bool = False
    # His tag is his permission: a time she offered (or checked and found free) is booked without
    # his card when the other person picks it. Off, every booking waits for his yes on a card.
    booking_delegated: bool = True
    # How long she waits for the answer: this many hours from her first offer, or until the last
    # time she offered has started, whichever comes first.
    booking_window_hours: int = 72
    # The days she reads when nobody names a range, and the most she may read at once. A time
    # outside what she read is never booked without his yes.
    booking_look_days: int = 7
    booking_look_max_days: int = 14
    # The cheap model that reads each message while a booking waits and says whether it is about
    # the booking. Only a clear yes wakes her; everything else is silence with no model call.
    booking_gate_model: str = "claude-haiku-5-5"
    # How often expired bookings are closed (and he is told), and the dispatcher's holds asserted.
    booking_sweep_seconds: int = 300
    # Where the dispatcher listens (POST /hold) and the address it forwards this flow's chats to.
    dispatcher_url: str = "http://dispatcher:8090"
    lisa_forward_url: str = "http://lisa:8000/webhook"

    # Paying for him (app/pay/, skills/pay.py). "@lisa pay this" in the chat where he was asked for
    # money: she works out the amount and the pix key, asks his bank's WhatsApp assistant to start
    # the pix, and forwards the receipt to that chat. He confirms in the bank's chat himself. Ships
    # OFF, and is off without the bank's chat: PAY_BANK_JID is that chat's phone JID
    # ("55...@s.whatsapp.net"), set in the deployment's env and never in the repo.
    pay_enabled: bool = False
    pay_bank_jid: str = ""
    # The bank chat's hidden id ("...@lid"), when known. Left empty, it is asked of Evolution.
    pay_bank_lid: str = ""
    # How long she waits for the receipt after asking the bank, and for his answer to a question.
    pay_wait_minutes: int = 30
    pay_ask_minutes: int = 30
    # How often payments that ran out of time are closed (he is told) and the holds asserted.
    pay_sweep_seconds: int = 60

    # Contact memory — the address book (app/directory.py + app/tools/people.py).
    # Ships OFF, the way MEDIA_ENABLED and AUTO_TRANSCRIBE_ENABLED did.
    contacts_enabled: bool = False
    # A SEPARATE refresh token from the calendar one. Re-minting a single shared token is how
    # the ops step would take the live calendar down.
    # Empty = the feature stays off no matter what contacts_enabled says.
    google_contacts_refresh_token: str = ""
    contacts_sync_seconds: float = 900.0      # incremental People sync cadence
    contacts_full_resync_hours: float = 96.0  # forced full sweep, before a sync token can expire
    contacts_max_in_prompt: int = 5           # contacts rendered into one turn's block
    group_guests_max: int = 6                 # a group this small lists its people as likely guests
    contacts_default_region: str = "BR"       # phonenumbers parse region for bare numbers
    contacts_write_attempts: int = 3          # OUTBOX retries; the API call itself is always 1
    # Q1: Lisa may create people — but only on a phone-confirmed identity (see Directory).
    contacts_create_people: bool = True
    # The contacts skill: find, create, update and delete on his say-so, card by card. Separate from
    # contacts_create_people, which is about what she may do silently while booking something. Ships
    # OFF: with it off nothing about the skill reaches a schema or a prompt, and that includes the
    # calendar's ability to call it.
    contacts_crud_enabled: bool = False
    # Handoffs between skills per activation (nodes/handoff.py). One lookup and back takes two.
    max_skill_calls: int = 4

    # Session review — a second model grades every turn once a session closes (app/review/).
    # OFF in code so this module ships inert to any flow that has not opted in; turned on per
    # service by env. Everything here is observation only: it never touches the reply path.
    review_enabled: bool = False
    review_scope_version: str = ""      # only review loops with this prompt_version ("" = all)
    review_judge_version: str = "v11"   # the rubric's identity; bump to re-score history
    # "api": the reaper grades each session as it closes, with review_model on the API key.
    # "deferred": no judge call on the droplet; the daily Claude Code session on his Mac grades
    # what is pending (app/review/cli.py, fixer/judge-prompt.md), on the Claude subscription.
    review_mode: str = "api"
    review_model: str = "claude-opus-4-8"   # NOT claude_model — a model judging itself favours it
    # The judge bills to its own Anthropic key, so the Console shows what grading production costs
    # apart from production itself. Unset = the judge falls back to ANTHROPIC_API_KEY.
    review_anthropic_api_key: str = Field(
        default="", validation_alias=AliasChoices("REVIEW_ANTHROPIC_API_KEY")
    )
    review_effort: str = "medium"
    review_max_tokens: int = 2048
    review_sweep_seconds: int = 60      # how often the reaper looks for quiet loops
    review_settle_seconds: int = 30     # grace past the window TTL, so the log writer has flushed
    review_batch: int = 5               # loops reviewed per sweep
    review_concurrency: int = 4         # parallel judge calls within one loop
    review_max_context_lines: int = 60  # transcript lines shown to the judge; oldest trimmed first

    # The fix loop (app/fixdesk/). A session the judge found a mistake in becomes a case; his Mac
    # investigates it in Claude Code once a day; she sends him the plan in his chat with himself;
    # "fix it" there has the Mac make the fix. OFF in code: with it off no case is opened, nothing
    # is sent and POST /fix/reply answers and does nothing. Needs the session review on.
    fix_loop_enabled: bool = False
    fix_daily_cap: int = 5          # plans sent to him per day; the rest wait for tomorrow
    fix_quiet_from: int = 22        # nothing is sent from this hour (local)...
    fix_quiet_until: int = 8        # ...until this one
    fix_desk_seconds: int = 60      # how often the desk looks for something to send
    fix_expire_days: int = 14       # a plan with no answer for this long is closed
    fix_run_at: str = "08:00"       # when the Mac's daily run starts; only what she tells him
    fix_lang: str = "en"            # the header on the desk's messages

    # History search (app/history/). Three independent switches, all OFF in code:
    #   history_index_enabled          the indexer mirrors Evolution's "Message" into lisa_search
    #   history_voice_capture_enabled  every voice note in every chat is transcribed on arrival
    #   history_enabled                the skill: "@lisa ..." in the self-chat searches the history
    history_enabled: bool = False
    history_index_enabled: bool = False
    history_voice_capture_enabled: bool = False
    history_schema: str = "lisa_search"
    # A read-only role for the skill's queries, when one exists. Unset = DATABASE_URL, with every
    # query in a read-only transaction.
    history_database_url: str | None = None
    history_model: str = "claude-sonnet-5-5"
    history_effort: str = "medium"
    # One turn's budget. Most questions take ~4 calls and ~20 s; the hard ones (several clues, no
    # literal match) needed ~40 calls and ~150 s in the 2026-11-16 eval, and at 25 / 90 s they ran out
    # before reaching the answer. Past the 100 s shutdown grace a deploy can cut such a turn short.
    history_max_tool_calls: int = 40
    history_max_seconds: int = 150
    history_ack_after_seconds: float = 8.0  # a "searching…" note goes out if the answer is slower
    history_index_interval_seconds: int = 60
    history_index_batch: int = 500             # rows per page of a sync or backfill
    history_index_pause_seconds: float = 0.25  # between pages, so the gateway's database breathes
    history_voice_interval_seconds: int = 60
    history_voice_concurrency: int = 2
    # How far back voice notes are looked for. A probe on 2026-11-16 found WhatsApp still serving
    # notes 7 and 14 days old and refusing ones 21, 28, 35 and 45 days old; the log holds a
    # transcript made from a 16-day-old one. A week past the first refusal costs one failed
    # download per note, once, and catches a straggler that lived longer.
    history_voice_backfill_days: int = 28
    history_voice_max_seconds: int = 1800   # longer clips are skipped (declared length)
    # A note this young is left to the live paths (auto-transcribe, a @lisa window). The
    # dispatcher retries a forward for 150 s, so the live path may only start that late.
    history_voice_min_age_seconds: int = 300
    # A download that fails on a note at least this old is final: it is marked expired at once.
    # A younger one is retried with backoff (10 min, doubling, 12 h at most).
    history_voice_expire_days: float = 21.0
    history_voice_max_attempts: int = 10    # tries before a note is given up on (~45 h of retries)
    # Audio minutes transcribed in any 24 hours. Normal volume is a few minutes a day; the busiest
    # day in the record was about two hours. 0 = no cap.
    history_voice_daily_minutes: int = 240
    history_max_files: int = 3              # files sent back in one turn

    prompt_version: str = "2026-11-10-last-used-address"

    @property
    def contacts_crud_on(self) -> bool:
        """The contacts skill needs the address book behind it, as well as its own switch."""
        return bool(self.contacts_crud_enabled and self.contacts_enabled
                    and self.google_contacts_refresh_token)

    @property
    def review_settle_window(self) -> float:
        """A loop is reviewable once it has been quiet for longer than the listening window plus
        a grace margin — long enough that the window has truly expired AND the log writer has
        flushed the loop's last events. The LONGEST window counts: a loop waiting on an answer
        (or a setup loop) is still open long after the conversational TTL, and grading it then
        would score a session that has not ended."""
        # Not the booking wait: a loop with an open booking is held back from review until the
        # booking closes (review/store.py), so days of waiting do not delay every other review.
        longest = max(self.loop_ttl_seconds, self.await_window_seconds, self.setup_window_seconds)
        return float(longest + self.review_settle_seconds)

    @property
    def booking_notes_on(self) -> bool:
        """His booking notes are a preset that only the booking skill reads."""
        return bool(self.presets_enabled and self.booking_enabled)

    @property
    def pay_on(self) -> bool:
        """Payments need the switch, the bank's chat and his own chat (where she asks him)."""
        return bool(self.pay_enabled and self.pay_bank_jid and self.owner_jid)

    @property
    def owner_key(self) -> str:
        """The owner's chat key — what `is_self_chat` compares against. "" when unconfigured,
        which makes every chat non-self and keeps setup unreachable rather than open."""
        from .whatsapp import chat_key

        return chat_key(self.owner_jid)

    @property
    def tags(self) -> list[str]:
        return [t.strip().lower() for t in self.mary_trigger_tag.split(",") if t.strip()]

    @property
    def primary_tag(self) -> str:
        tags = self.tags
        return tags[0] if tags else "@mary"


def load_settings() -> Settings:
    return Settings()
