# Meeting Follow-Up: spec

Status: phases 1 and 2 built · Phases 3 and 4 (joining live meetings) planned

## Purpose

Paste meeting notes or a transcript. Get back what was decided, who is doing what by when, and what is still open. The person can then refine the result in follow-ups instead of starting over.

## Hard parts

- Long pasted input, up to about 30,000 characters.
- Replies that depend on earlier messages, while the bot itself stores nothing.
- Multi-line structured plain text inside a chat bubble.
- A model call that has to finish inside the caller's timeout.

## Behaviour

**First message (notes or transcript).** The bot replies with four plain-text sections:

```
Summary
One or two lines.

Decisions
- Launch CSV Cleaner on Friday.

Action items
- Write the setup guide · Owner: Priya · Due: Thursday
- Record the demo video · Owner: not stated · Due: not stated

Open questions
- Do we offer a free tier?
```

- Owners and due dates come only from the notes. A missing one is written as "not stated", never guessed.
- If nothing in a section was found, it says "None found" so the person knows it was checked.
- If the input doesn't look like meeting notes, the bot asks for them instead of inventing a summary.

**Follow-ups.** The bot reads the history and revises its last result. Examples it must handle:

- "Priya owns the demo video" (update one item)
- "Only show my items, I'm Arjun" (filter)
- "Draft the follow-up email" (a short email built from the latest result)
- "Make the due dates absolute, the meeting was on 12 Nov" (date resolution)

## Modes

| Mode | When | What happens |
| --- | --- | --- |
| Demo | `MEETING_FOLLOW_UP_DEMO=1` | Rule-based extraction with no network calls: lines with "decided" or "agreed" become decisions; lines with "will", "TODO", "action" or "by <day>" become action items; a capitalised name before "will" becomes the owner. Follow-ups reply that they need AI mode. |
| AI | `GEMINI_API_KEY` set | History is mapped to Gemini turns (`user` → `user`, `bot` → `model`), followed by the new message, with a system prompt that enforces the format and the no-invention rule. |
| Not configured | neither | A reply explaining how to start in demo or AI mode. |

## Contract

- Request: a JSON envelope; `input.text` is required. `history` is optional and defaults to empty.
- Response: `{"output": {"text": "..."}}` with status 200 when the bot answers or asks for input.
- Failure: `{"error": {"code", "message", "retryable"}}`. 413 and 422 mean the input needs changing, 502 and 503 mean the model or the setup failed. `message` can be shown to the user as it is.

## Limits and errors

| Case | Reply |
| --- | --- |
| Empty text | Ask for meeting notes or a transcript. |
| Text over 30,000 characters | Ask to shorten or split the notes. |
| Request body over 24 MiB (history and recording included) | 413 |
| History over the model budget | Keep the first user message (the original notes) and the most recent turns; drop the middle. |
| Gemini 429 | 503, retryable, asking to wait a minute. |
| Gemini 5xx or timeout | 502, retryable. |
| Gemini 400, 401, 403 or 404 | 502, not retryable. The setting to check is in the bot's log. |
| Summary fails after a recording was transcribed | 200 with the transcript and a note, so the transcription isn't lost. |
| Model reply cut off (`finishReason` not `STOP`) | Ask the person to retry with shorter notes. |

## Configuration

`PORT`, `BOT_HOST`, `BOT_AUTH_TOKEN`, `GEMINI_API_KEY`, `GEMINI_MODEL` (default `gemini-3.5-flash-lite`), `MEETING_FOLLOW_UP_DEMO`.

## Out of scope for phase 1

Sending email or calendar invites, audio recordings as input (phase 2), joining meetings (phases 3 and 4), integrations with task trackers.

## Roadmap

"AI mode" (called "live" in earlier drafts) only means Gemini answers instead of the demo rules. It has nothing to do with being live in a meeting. Phases 1 and 2 work after the meeting; phases 3 and 4 attend it.

| Phase | What the person does | What the bot adds | Needs | Status |
| --- | --- | --- | --- | --- |
| 1. Transcript | Pastes notes or a transcript into chat | Follow-up and revisions in chat | Nothing new | Built |
| 2. Recording | Uploads an audio recording (video later) | Transcribes it, then runs phase 1 on the transcript | Audio attachments; background jobs for long recordings | Built: 14 MB in chat, 3 hours as a job |
| 3. Silent notetaker | Sends a meeting link before the meeting | Joins as a named guest, records, sends the follow-up when the meeting ends | Long jobs (an hour or more), results delivered later | Planned, next |
| 4. Participant | Talks to it during the meeting | Live notes, answers questions in the meeting chat when addressed by name | Phase 3 plus real-time audio | Planned |

### Phase 2: Recording

The pipeline is two steps, and each one has a provider that can be switched:

```
audio attachment ─► transcribe (TRANSCRIBER) ─► transcript ─► follow-up (demo rules or Gemini) ─► reply
                     ├─ gemini:  audio sent to the Gemini API (egress)
                     └─ local:   faster-whisper runs inside the bot (no egress, no key)
```

`TRANSCRIBER=local` with `MEETING_FOLLOW_UP_DEMO=1` runs entirely on the bot's own machine. A local summariser (a small open model) is the next step towards running fully on its own.

**Input (v1).**
- One recording per message, as `input.attachments: [{type: "audio", media_type, data_base64}]`.
- Gemini accepts wav, mp3, aiff, aac, ogg and flac. The local transcriber accepts any audio container ffmpeg can read.
- Up to 14 MB of audio, which keeps the base64 request to Gemini under its 20 MB inline limit. That's about 15 minutes of mp3 at 128 kbps, or longer at lower bitrates. Larger files go through `POST /jobs`, which splits them.
- The message text is optional context ("Launch sync on 12 Nov, attendees Priya, Arjun, Meera") and is passed along with the transcript.

**Transcript.**
- Gemini: verbatim, with `[mm:ss]` timestamps and `Speaker 1:` labels, or names when people say them.
- Local (faster-whisper): `[mm:ss]` timestamps from its segments, using voice activity detection to skip silence. No speaker labels.

**Reply.** The phase 1 follow-up, then a `Transcript` section. The transcript has to be in the reply. History only carries text, so the bot's reply is the only way follow-ups can see what was said.

**Timeouts.** Transcription gets its own timeout (`TRANSCRIBE_TIMEOUT_SECONDS`, default 60). The caller's timeout must be raised for audio. Longer recordings use background jobs instead.

**Later in phase 2:** matching speakers across the parts of a long recording, speaker diarisation for Whisper, and timestamps on each action item.

### Phase 3: Silent notetaker

```
Meeting link ─► Joiner (headless browser as a guest) ─► audio ─► transcription ─► phase 2 pipeline ─► follow-up
```

- Joining: Google Meet first, then Zoom and Teams. Evaluate the open-source meeting bots Attendee and Vexa before writing a joiner. Paid services like Recall.ai are the fallback.
- Consent is a hard requirement, not a setting. The bot joins with a clear name ("Meeting Follow-Up Notetaker"), waits for the host to admit it, posts a notice in the meeting chat, and leaves when anyone types "Notetaker, stop". It never joins without being admitted.
- Speaker names come from the meeting platform's participant list, which makes owners in action items far more reliable than in phases 1 and 2.
- The follow-up arrives as a reply in the chat that started it, and optionally by email.

**Build order.** Each step is usable or testable before the next one starts.

Steps 1 and 2 are built (`jobs.py` and `audio.py`). The joiner is next.

| Step | What gets built | Done when |
| --- | --- | --- |
| 1. Background jobs | A meeting job with a stored status (waiting, recording, transcribing, done, failed), run by a worker outside `/invoke` | A long recording finishes after the request that started it has returned |
| 2. Long audio | Split audio into chunks under the 14 MB limit, transcribe each one, merge the timestamps | A one-hour recording gives one transcript in the right order |
| 3. Joiner | A Google Meet guest that waits for admission, posts the notice, records, and leaves on "stop", on removal or when the meeting ends | It records a real test call with the host's consent |
| 4. Delivery | The joiner's audio goes through steps 1 and 2 and the existing follow-up code | The follow-up arrives in chat after the call, with no manual upload |
| 5. More platforms | Zoom, then Teams, behind the same joiner interface | The same test call passes on each one |

The joiner runs as a separate service. It needs a browser and stays up for an hour or more, while the current
bot is a small stateless server that answers in seconds.

### Phase 4: Participant

- Live notes: decisions and action items update every few minutes and can be posted to the meeting chat on request ("Notetaker, recap").
- Questions: when someone writes or says "Notetaker, …", the bot answers in the meeting chat from what has been said so far ("What did we decide on the free tier?" gives "3 runs per user, decided at 10:14").
- Text replies in the meeting chat only at first. Speaking aloud comes later, if ever, because it interrupts the meeting.
- Real-time transcription: streaming faster-whisper on short chunks, or the Gemini Live API.

### Risks

- Recording laws differ by country and state. Some require consent from everyone. The bot's description, the join notice and the "stop" command all exist because of this.
- Meeting platforms change their web clients often, and a browser-based joiner breaks when they do. That's the main maintenance cost of phases 3 and 4.
- An hour of transcription is CPU-heavy. Phase 3 needs a bigger machine or a GPU option.

## Open questions

- Should the follow-up email draft be its own command, or only appear when asked?
- Phase 3: how long should recordings be kept after the follow-up is sent? The default should be to delete them.
