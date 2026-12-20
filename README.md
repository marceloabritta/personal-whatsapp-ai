# Personal WhatsApp AI — "Lisa"

A personal WhatsApp assistant. Send a message tagged **`@lisa`** in any chat and the
brain wakes, works, and replies. Self-hosted on a single DigitalOcean droplet.

Lisa is built on [LangGraph](https://github.com/langchain-ai/langgraph) (the open-source,
MIT library) + FastAPI, calling the WhatsApp gateway
([Evolution API](https://github.com/EvolutionAPI/evolution-api)) directly through one
internal client. Core capabilities today: **Google Calendar** actions (with your own meeting
presets), **audio transcription** — on request, or automatically for chats you enrol — and
reading **PDFs and images**.

## Layout

    Lisa flow/        The AI brain — LangGraph OSS + FastAPI. Calls Evolution's HTTP API
                      directly through one internal client. See "Lisa flow/README.md".
    dispatcher/       The ONE webhook Evolution posts to. Routes each turn to a flow by
                      @tag (and per-chat window ownership), forwarding the raw payload.
    evolution/        The Evolution API stack (WhatsApp gateway): API + Postgres + Redis,
                      via docker-compose. The flows run alongside it.
    AI Coding-kanban/ The kanban dev-tooling / board spools.

## How it works

```
WhatsApp ─▶ Evolution API ─MESSAGES_UPSERT─▶ dispatcher ─by @tag─▶ Lisa /webhook ─▶ LangGraph ─▶ reply ─▶ Evolution ─▶ WhatsApp
```

A run starts only when the owner sends a message carrying `@lisa` (or a session for that
chat is already open). Every run leaves a two-level trace: a code-level event stream and a
user-level transcript, sharing one trace id.

## Automatic transcription

Some people send a lot of voice notes. Enrol a chat once and every voice note in it comes back
transcribed, as a reply to the audio, in the same format a manual `@lisa transcribe` produces.

Configure it from the chat with yourself — nowhere else:

    @lisa setup

Add a **contact** by forwarding their contact card (the number is read from the vCard, never
guessed); add a **group** by name (matched against your own chat list, most recently active
first). Each chat is set to **inbound** (what they send), **outbound** (what you send), or
**in & out**.

Two blanket rules cover whole categories: **all contacts** and **all groups**, each with its own
direction. A chat's own rule and the blanket rule for its kind add up, so "all contacts:
outbound" plus "Mãe: in & out" writes out your audio for everyone and brings Mãe's back too.

To leave a chat **out** of a blanket rule, make it an **exception**: forward its card (or name
the group) and say "exception", or "edit 3 to never" for a chat already on the list. An
exception is **never** (nothing in that chat is transcribed), **never inbound** (their audio is
left out, yours still follows the blanket rule) or **never outbound** (the other way round), and
it is the one setting that outranks the blanket rule. Removing it puts the chat back under the
rule. A plain direction that the blanket rule already covers changes nothing, and Lisa says so
instead of saving it quietly.

`setup` also lists what is active — contacts, groups and exceptions titled separately but
numbered in one sequence, so "edit 2 to outbound" or "remove 5" is enough — and every change
is confirmed before it is written.

Off by default. Turn it on with `AUTO_TRANSCRIBE_ENABLED=true` on the flow, plus
`AUTO_TRANSCRIBE_URL` on the dispatcher so untagged voice notes reach it at all
(see `Lisa flow/.env.example`).

## Meeting presets

`@lisa setup` also holds the defaults Lisa books with when you don't say otherwise — the
**Meetings** item on the menu:

- **Standard length** — how long a meeting lasts when you give no end ("meetings of 30 min").
- **Video call** — whether a meeting with no place gets a Google Meet ("video off").
- **Guest emails** — whether guests are emailed the invite, its changes and its cancellation
  ("guest emails off"). Say "send the invite" on a booking to override it once.
- **Places** — named addresses ("save place casa: Rua Harmonia 123"). Book "at casa" and the
  event gets that address.

Every change is confirmed before it is saved, like the transcription list. The presets are
written into a booking when its confirmation is composed, so the card you approve is exactly
what is created — changing a preset afterwards does not change a booking already on the card.
An unset preset behaves exactly as Lisa did before presets existed.

Off by default. Turn it on with `PRESETS_ENABLED=true` on the flow; they are stored in
`<LOG_SCHEMA>.owner_presets` when `DATABASE_URL` is set.

## When you are already busy

Before Lisa shows the confirmation for a booking, or for moving an event, she reads your calendar
for that time. If something is already there, no card goes out. She says so in the chat the way
a secretary would, and nothing more:

> Marcelo, você já tem outro compromisso nesse horário.

- She never says what the other event is, who it is with, or when it starts and ends. She is not
  told: the read asks Google only for times.
- She offers **one** other time when the conversation gives her something to choose by (when the
  other person said they can, the part of the day you were aiming for). With nothing to go on,
  she says only that you are not free.
- She can settle the new time with the other person in the chat. When a time is agreed she checks
  it too and shows you the card; only your yes books it.
- Say "marca assim mesmo" and the card for the original time goes out.
- All-day events, events marked "free", and invitations you declined do not count as busy.

Off by default. Turn it on with `BUSY_CHECK_ENABLED=true` on the flow.

## WhatsApp for Claude sessions (MCP)

The `whatsapp_mcp` container gives the Claude sessions on the owner's Mac his chats, contacts and
groups as MCP tools: `list_chats`, `read_chat`, `search_messages`, `get_message`, `find_contact`,
`list_groups`, `group_info`, `status`, `open_file`, `transcribe_voice_note` and `send_message`. Nothing listens on a port. Each session starts its own
server over SSH and talks to it on stdin/stdout:

    claude mcp add --scope user whatsapp -- /usr/bin/ssh -T -o BatchMode=yes secretaria-droplet docker exec -i whatsapp_mcp python -m app.mcp

It reads the history index (`lisa_search`) through its own read-only database login
(`whatsapp_mcp`), and contacts, groups and the newest messages from Evolution. `open_file` reads a
file from a chat (images, PDFs, Word, Excel, PowerPoint, text) while WhatsApp still serves it, about
17 days. `transcribe_voice_note` uses Lisa's transcription service and her transcript table
(`lisa_log.transcripts`), so a note is paid for once and search and Lisa see the transcript;
paid ones are capped per day (`MCP_TRANSCRIBE_DAILY_CAP`). It holds no model or Google keys. The code is in `Lisa flow/app/mcp/`; `python -m app.mcp --fake` runs it
over invented data, and `tests/run_mcp_read.py` and `tests/run_mcp_send.py` check it.

Each Claude session holds its own server process, and the Claude app keeps a session's process for
days after its last message. So a session that makes no tool call for `MCP_IDLE_EXIT_MINUTES` (180)
is closed, and gets its tools back with `/mcp`; the desktop chat app is left alone
(`MCP_IDLE_KEEP_CLIENTS`). `tests/run_mcp_idle.py` checks it.

`send_message` sends one text from the owner's own account. Claude Code asks him before every send
(an `ask` permission rule on his Mac), and the server refuses an empty or over-long text, or a
recipient that is neither a chat he has nor a number on WhatsApp. Every attempt is recorded in
`mcp_log.sends`. Lisa takes each send as a message he typed: Evolution posts no webhook for a
message it sends itself, so the server hands every send to the dispatcher (`DISPATCHER_URL`),
shaped as the webhook for his typing. A text opening with `@lisa` summons her, and in a chat where
she waits on his answer, it answers her. `MCP_SEND_ENABLED: "false"` turns sending off and leaves
reading as it is.

## Adding a new flow without risking the core

The dispatcher fans out by tag, so a new/experimental feature ships as its **own tag → its
own agent**, leaving the core `@lisa` flow untouched. Add one `(tags, url)` route in
`dispatcher/app.py` (read from its own `*_TAGS` / `*_URL` env, like Lisa's), point a fresh
`@tag` at a new service, and iterate there — a new feature can never break `@lisa`.

Lisa is the only flow today.

## Run it

Bring up the Evolution stack, the dispatcher, and Lisa together (see
`evolution/docker-compose.yml` and `Lisa flow/README.md`), then register the **dispatcher**
as Evolution's webhook so it can route by tag:

    POST http://localhost:8080/webhook/set/<instance>
    { "webhook": { "enabled": true, "url": "http://dispatcher:8090/webhook",
                   "events": ["MESSAGES_UPSERT"] } }

## History

The previous Node.js implementation — the "secretary"/"Mary" flow, a single process serving
two tag-selected designs (`@assistant`/`@assistente` → the legacy skills stack, `@mary` → the
newer Mary skills) — has been retired now that Lisa covers the core. It is preserved on the git
branches **`archive/secretary-v1`** and **`wip-snapshot-2026-08-02`**, and remains in this
repo's history.

A later experimental `@mary` flow — a second LangGraph brain in `Mary flow/`,
run beside Lisa to try the skills orchestrator — was removed once Lisa had taken over
everything it did. It remains in this repo's history (`git log -- "Mary flow"`).

## License

See [LICENSE](LICENSE).
