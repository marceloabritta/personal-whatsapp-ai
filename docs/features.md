# Lisa's features in detail

The [main README](../README.md) has the overview and the setup. This page covers the features that
have settings or rules of their own.

- [Automatic transcription](#automatic-transcription)
- [Meeting presets](#meeting-presets)
- [When you are already busy](#when-you-are-already-busy)
- [Finding a time with someone](#finding-a-time-with-someone)
- [Paying by pix](#paying-by-pix)
- [Searching your history](#searching-your-history)
- [WhatsApp for Claude sessions (MCP)](#whatsapp-for-claude-sessions-mcp)

"Off by default" means off in the code. `evolution/docker-compose.yml` turns most of these on.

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

## Finding a time with someone

    @lisa find a time for me and Felipe

Ask in the chat with that person. Lisa reads your calendar, offers three times there, waits for the
answer and books the one they pick.

- She waits up to 72 hours (`BOOKING_WINDOW_HOURS`), or until the last time she offered has started.
- While she waits, a small model reads each message and wakes her only for those about the booking.
- Your request counts as your permission: a time she offered is booked without a second yes from
  you. Set `BOOKING_DELEGATED=false` to approve every booking on a card.
- If nobody answers, she tells you in your chat with yourself. She does not chase the other person.

Off by default. Turn it on with `BOOKING_ENABLED=true` on the flow.

## Paying by pix

    @lisa pay this

Ask in the chat where you were asked for money. Lisa works out the amount and the pix key, then asks
your bank's WhatsApp assistant to start the payment. **Only you can confirm it**, in the bank's own
chat, with your password. She forwards the bank's receipt to the chat you called her in.

If she is unsure of the amount or the key, she asks you in your chat with yourself, never in the
chat with the other person.

This needs a bank whose assistant takes pix requests on WhatsApp. Off by default. Turn it on with
`PAY_ENABLED=true` and the assistant's chat in `PAY_BANK_JID`.

## Searching your history

    @lisa who did I talk to about the kitchen quote?

This works only in your chat with yourself. An agent with read-only tools searches the messages
Evolution has stored, and can send back files it finds. It has three switches, all off by default:

| Setting | What it does |
|---|---|
| `HISTORY_INDEX_ENABLED` | Copies stored messages into a search index (`lisa_search`) |
| `HISTORY_VOICE_CAPTURE_ENABLED` | Transcribes voice notes from **every** chat, so they can be searched |
| `HISTORY_ENABLED` | Lets Lisa answer from the index |

Voice capture sends the audio to AssemblyAI, which bills for it. `HISTORY_VOICE_DAILY_MINUTES` (240)
caps the minutes per day.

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
paid ones are capped per day (`MCP_TRANSCRIBE_DAILY_CAP`). It holds no model or Google keys.
The code is in `Lisa flow/app/mcp/`; `python -m app.mcp --fake` runs it
over invented data, and `tests/run_mcp_read.py` and `tests/run_mcp_send.py` check it.

Each Claude session holds its own server process, and the Claude app keeps a session's process for
days after its last message. So a session that makes no tool call for `MCP_IDLE_EXIT_MINUTES` (180)
is closed, and gets its tools back with `/mcp`; the desktop chat app is left alone
(`MCP_IDLE_KEEP_CLIENTS`). `tests/run_mcp_idle.py` checks it.

### From the phone, or with the Mac off

The SSH route needs the Mac. For Claude on the owner's phone and in the desktop app with the Mac
off, the same image runs once more as `whatsapp_mcp_http` (`python -m app.mcp --http`): one
long-lived server that a custom connector of his claude.ai account calls from Anthropic's servers.

- **Reads only.** `send_message` is not offered there: nothing on that side asks his yes.
- **The secret.** It answers only a request carrying `MCP_HTTP_TOKEN` as its bearer token
  (`WHATSAPP_MCP_HTTP_TOKEN` in `.env`, at least 32 characters); anything else gets 401.
- **The door.** `mcp_gate` (Caddy, `evolution/mcp-gate/Caddyfile`) holds the certificate for
  `MCP_PUBLIC_HOST` and passes on only `/mcp` from Anthropic's address ranges.
- **Adding it.** In claude.ai: Connectors, add a custom connector, URL
  `https://<MCP_PUBLIC_HOST>/mcp`, sign-in method "API key" sent as `Authorization: Bearer`.
  It then shows in the desktop and phone apps of that account.
- **Changing the secret** means a new value in `.env`, `up -d whatsapp_mcp_http`, and removing
  and adding the connector again.

`tests/run_mcp_http.py` checks it.

`send_message` sends one text, picture or file from the owner's own account. Claude Code asks him before every send
(an `ask` permission rule on his Mac), and the server refuses an empty or over-long text, or a
recipient that is neither a chat he has nor a number on WhatsApp. Every attempt is recorded in
`mcp_log.sends`. Lisa takes each send as a message he typed: Evolution posts no webhook for a
message it sends itself, so the server hands every send to the dispatcher (`DISPATCHER_URL`),
shaped as the webhook for his typing. A text opening with `@lisa` summons her, and in a chat where
she waits on his answer, it answers her. `MCP_SEND_ENABLED: "false"` turns sending off and leaves
reading as it is.
