# Meeting Follow-Up

Paste meeting notes or a transcript, or attach an audio recording, and get back a summary, decisions, action items with owners and due
dates, and open questions. Owners and dates come only from the notes; anything missing says "not stated".
Follow-up messages revise the result, for example "Priya owns the demo video" or "draft the follow-up
email". The design is in [SPEC.md](SPEC.md).

## Run locally

Run this from the bot folder. Demo mode extracts items with simple rules and works without credentials.
Follow-up messages need AI mode.

```sh
MEETING_FOLLOW_UP_DEMO=1 python3 server.py
```

In a second terminal, send the sample notes.

```sh
curl -fsS http://127.0.0.1:8080/health
python3 -c 'import json; print(json.dumps({"input": {"text": open("samples/standup-notes.txt").read()}, "history": []}))' \
  | curl -fsS http://127.0.0.1:8080/invoke -H 'Content-Type: application/json' --data-binary @- \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["output"]["text"])'
```

For AI mode, set `GEMINI_API_KEY` and start without `MEETING_FOLLOW_UP_DEMO`. The bot sends the notes
and the conversation history to the Gemini API. `GEMINI_MODEL` overrides the default model,
`gemini-3.5-flash-lite`. Set `PORT` if another bot is using 8080.

## Recordings

Attach one audio recording per message as `input.attachments: [{"type": "audio", "media_type": "audio/wav",
"data_base64": "..."}]`. Message text is optional context, such as the date and attendees. The bot
transcribes the recording, writes the follow-up from the transcript, and puts the transcript at the end of
the reply so later follow-ups can use it.

`TRANSCRIBER` picks where transcription runs:

| Value | Runs on | Needs | Notes |
| --- | --- | --- | --- |
| `gemini` (default) | Gemini API | `GEMINI_API_KEY` | wav, mp3, aiff, aac, ogg, flac. Labels speakers. |
| `local` | This machine, with faster-whisper | `pip install -r requirements-local.txt` | Any audio format. No key, no network after the model downloads. No speaker labels. |

`WHISPER_MODEL` sets the local model size (`tiny`, `base`, `small` (default), `medium`). `tiny` is fast
but mishears names; `small` is a good default on CPU. The first run downloads the model.
`TRANSCRIBE_TIMEOUT_SECONDS` (default 60) limits a Gemini transcription call.

To run fully offline, combine local transcription with demo rules:

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-local.txt
MEETING_FOLLOW_UP_DEMO=1 TRANSCRIBER=local .venv/bin/python server.py
```

Send the sample recording from a second terminal:

```sh
python3 -c 'import base64,json; print(json.dumps({"input": {"text": "", "attachments": [{"type": "audio", "media_type": "audio/wav", "data_base64": base64.b64encode(open("samples/standup-recording.wav","rb").read()).decode()}]}, "history": []}))' \
  | curl -fsS http://127.0.0.1:8080/invoke -H 'Content-Type: application/json' --data-binary @- \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["output"]["text"])'
```

## Long recordings

`/invoke` keeps the caller waiting, so it suits recordings of up to about 15 minutes. For longer ones, up to 3 hours, 500 MB
or a video file, set `JOBS_DIR` and use jobs. This needs ffmpeg; `Dockerfile.jobs` includes it.

```sh
JOBS_DIR=./jobs-data GEMINI_API_KEY=... python3 server.py
```

```sh
curl -X POST -T meeting.mp3 -H 'X-Meeting-Context: Launch%20sync' http://127.0.0.1:8080/jobs
curl http://127.0.0.1:8080/jobs/<id>
curl -X DELETE http://127.0.0.1:8080/jobs/<id>
```

The first call returns an `id` at once. `status` then moves through `queued`, `transcribing` (with `parts_done` and
`parts_total`) and `summarising` to `done` or `failed`. A finished job has `follow_up` and `transcript`.

- The recording is cut at pauses into parts of about 10 minutes. Finished parts are saved, so a restart carries on.
- Speaker numbers restart in every part, so they read `Speaker 1 (part 2)`. The bot doesn't guess that two of them are
  the same person.
- One job runs at a time and up to 5 can be unfinished. Temporary model errors are retried for a few minutes.
- The recording is deleted when the job ends, and the result after `JOB_KEEP_HOURS` (default 24).
- Jobs use the server's own `GEMINI_API_KEY`. Set `BOT_AUTH_TOKEN` before exposing this endpoint.

## Limits

- Notes up to 30,000 characters per message. Recordings up to 14 MB. Request bodies up to 24 MiB.
- When history is longer than 60,000 characters, the bot keeps the first message (the original notes) and
  the most recent turns.
- Consecutive messages from the same side are merged before they reach Gemini. This happens when a
  playground turn fails and the error is left out of the history.

## Egress and secrets

- Egress: `generativelanguage.googleapis.com` only, and only when Gemini is used. `TRANSCRIBER=local` with
  demo mode needs no egress.
- `GEMINI_API_KEY` is looked up per request in `secrets.GEMINI_API_KEY`, then
  `connections.gemini.api_key`, then the environment, so a caller can supply their own key.

## Connect a chat app

The bot is one HTTP endpoint, so any chat app or backend can call it. Host it behind HTTPS and set
`BOT_AUTH_TOKEN`; callers send the same value as a bearer token.

- Endpoint: `POST https://<your-bot-host>/invoke`
- Request: `{"input": {"text": "...", "attachments": []}, "history": [{"role": "user", "text": "..."}]}`
- Reply: `output.text`
- Failure: `{"error": {"code", "message", "retryable"}}` with a 4xx or 5xx status. Setup details go to the log.
- Timeout: 20 seconds for text, about 60 seconds for a few minutes of audio.

The Dockerfile listens on port 8080. Build it with `docker build -t meeting-follow-up .`.
`Dockerfile.local` adds faster-whisper and bakes the model into the image so it runs without network
access: `docker build -f Dockerfile.local --build-arg WHISPER_MODEL=small -t meeting-follow-up-local .`.
Run the tests with `python3 -B -m unittest -v`.

## Roadmap: joining live meetings

Today the bot works after a meeting, from notes or a recording of up to 3 hours. It doesn't join calls yet. The plan:

1. **Silent notetaker.** Send it a Google Meet link. It asks to join as a named guest, records once the host
   admits it, and sends the follow-up when the meeting ends. Zoom and Teams come after Meet.
2. **Participant.** It transcribes during the call, keeps live notes, and answers questions in the meeting chat.

The steps, design and risks are in [SPEC.md](SPEC.md#phase-3-silent-notetaker).
