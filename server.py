import base64
import hmac
import json
import os
import re
import shutil
import tempfile
import threading
from http import HTTPStatus
from socketserver import ThreadingMixIn
from urllib.error import HTTPError
from urllib.parse import quote, unquote
from urllib.request import Request, urlopen
from wsgiref.simple_server import WSGIServer, make_server

import audio
from audio import timestamp
from errors import BotError, bad_input, error_reply, from_gemini, log_failure, misconfigured, provider_failed, too_long
from jobs import Jobs, with_retries


MAX_BODY_BYTES = 24 * 1024 * 1024
MAX_NOTES_CHARS = 30_000
MAX_HISTORY_CHARS = 60_000
MAX_REPLY_CHARS = 12_000
# Base64 grows audio by a third; 14 MB keeps the inline Gemini request under its 20 MB limit.
MAX_AUDIO_BYTES = 14_000_000
MAX_TRANSCRIPT_CHARS = 80_000
MAX_UPLOAD_BYTES = 500_000_000
MAX_CONTEXT_CHARS = 2_000
NO_SPEECH = "NO_SPEECH"
GEMINI_AUDIO_TYPES = {
    "audio/wav": "audio/wav", "audio/x-wav": "audio/wav", "audio/wave": "audio/wav",
    "audio/mp3": "audio/mp3", "audio/mpeg": "audio/mp3",
    "audio/aiff": "audio/aiff", "audio/x-aiff": "audio/aiff",
    "audio/aac": "audio/aac", "audio/ogg": "audio/ogg",
    "audio/flac": "audio/flac", "audio/x-flac": "audio/flac",
}
TRANSCRIBE_INSTRUCTIONS = f"""Transcribe this meeting recording verbatim in its original language.
Start every line with a [mm:ss] timestamp, then the speaker and a colon. Use a speaker's name only when the
recording makes clear who is talking; otherwise label them Speaker 1, Speaker 2 and so on, consistently.
Return only the transcript. If the recording has no speech, return exactly {NO_SPEECH}."""
INSTRUCTIONS = """You turn meeting notes or transcripts into a follow-up the team can act on.
Transcripts may have [mm:ss] timestamps and Speaker 1 / Speaker 2 labels. Keep a label as the owner unless
the transcript makes clear who that speaker is.

For new notes, reply in plain text (no Markdown, no asterisks or # headings) with exactly these sections:
Summary
One or two sentences.

Decisions
- one line per decision

Action items
- task · Owner: name · Due: date

Open questions
- one line per unresolved question

Rules:
- Use only what the notes say. Never invent people, owners, dates, numbers or decisions.
- When an owner or due date is not in the notes, write "not stated".
- Keep due dates as written unless the user gives the meeting date and asks for absolute dates.
- When a section has nothing, write "- None found".
- If the text is not meeting notes or a transcript, ask for them in one sentence instead.

For follow-up messages, revise your latest result as asked (reassign, filter, add, remove, reword) and
return the full updated result in the same format, unless the user asks for something else such as a
follow-up email. Keep emails short and use only facts from the notes and earlier replies. You don't know
who is sending the email, so sign it "[Your name]" unless the user says who they are."""

LABEL = re.compile(r"^(open question|question|decision|action item|action|todo)s?\s*[:\-]\s*", re.I)
SPEAKER = re.compile(r"^([A-Z][a-z]+|Speaker \d+(?: \(part \d+\))?):\s+")
BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)]|\[\d{1,2}:\d{2}(?::\d{2})?\])\s*")
DECISION = re.compile(r"\b(decided|agreed)\b", re.I)
ACTION = re.compile(r"\b(will|todo|action)\b|'ll\b", re.I)
DUE = re.compile(
    r"\s*\b(?:by|before|due)\s+(today|tonight|tomorrow|eod|end of (?:the )?(?:day|week|month)|next week"
    r"|(?:mon|tues|wednes|thurs|fri|satur|sun)day|\d{1,2}(?:st|nd|rd|th)?\s+[a-z]{3,}"
    r"|[a-z]{3,}\s+\d{1,2}(?:st|nd|rd|th)?)\b",
    re.I,
)
NAMED_OWNER = re.compile(r"^([A-Z][a-z]+)\s+(?:will|is going to|to)\b")
NOT_OWNERS = {"We", "They", "Someone", "Everyone", "Team", "It", "This", "That", "He", "She"}


class ThreadedServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def classify(raw_line):
    line = BULLET.sub("", raw_line).strip()
    speaker = None
    if match := SPEAKER.match(line):
        speaker, line = match.group(1), line[match.end():]
    label = None
    if match := LABEL.match(line):
        label, line = match.group(1).lower(), line[match.end():]
    if not line:
        return None
    if line.endswith("?") or label in ("question", "open question"):
        return "question", line
    if label == "decision" or DECISION.search(line):
        return "decision", line.rstrip(".")
    if label or ACTION.search(line) or DUE.search(line):
        return "action", format_action(line, speaker)
    return None


def format_action(line, speaker):
    due = "not stated"
    if match := DUE.search(line):
        due, line = match.group(1), line[:match.start()] + line[match.end():]
    line = line.strip().rstrip(".")
    owner = "not stated"
    if speaker and re.match(r"I(?: will|'ll)\b", line):
        owner = speaker
        line = re.sub(r"^I(?: will|'ll)\s+", "", line)
    elif (match := NAMED_OWNER.match(line)) and match.group(1) not in NOT_OWNERS:
        owner = match.group(1)
    elif match := re.search(r"@(\w+)", line):
        owner = match.group(1)
    task = line[:1].upper() + line[1:]
    return f"{task} · Owner: {owner} · Due: {due}"


def plural(count, word):
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def demo_follow_up(notes):
    found = {"decision": [], "action": [], "question": []}
    for line in notes.splitlines():
        if item := classify(line):
            found[item[0]].append(item[1])
    if not any(found.values()):
        return ("Demo mode couldn't find decisions, action items or questions. Paste meeting notes with lines "
                "like \"We agreed to…\", \"Priya will… by Friday\" or a question.")

    def section(title, items):
        return title + "\n" + "\n".join(f"- {item}" for item in items or ["None found"])

    summary = (f"Demo mode found {plural(len(found['decision']), 'decision')}, "
               f"{plural(len(found['action']), 'action item')} and "
               f"{plural(len(found['question']), 'open question')}. AI mode writes a real summary.")
    return "\n\n".join([
        "Summary\n" + summary,
        section("Decisions", found["decision"]),
        section("Action items", found["action"]),
        section("Open questions", found["question"]),
    ])


def parse_history(history):
    if not isinstance(history, list) or not all(
        isinstance(turn, dict) and turn.get("role") in ("user", "bot") and isinstance(turn.get("text"), str)
        for turn in history
    ):
        raise ValueError
    return [{"role": turn["role"], "text": turn["text"]} for turn in history if turn["text"].strip()]


def merge_roles(turns):
    merged = []
    for turn in turns:
        if merged and merged[-1]["role"] == turn["role"]:
            merged[-1] = {"role": turn["role"], "text": merged[-1]["text"] + "\n\n" + turn["text"]}
        else:
            merged.append(turn)
    return merged


def trim_history(turns):
    if sum(len(turn["text"]) for turn in turns) <= MAX_HISTORY_CHARS:
        return turns
    first, budget, tail = turns[0], MAX_HISTORY_CHARS - len(turns[0]["text"]), []
    for turn in reversed(turns[1:]):
        if len(turn["text"]) > budget:
            break
        tail.insert(0, turn)
        budget -= len(turn["text"])
    while tail and tail[0]["role"] == first["role"]:
        tail.pop(0)
    return [first, *tail]


def call_gemini(api_key, system, contents, *, max_tokens, max_chars, timeout, failed, incomplete):
    model = os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite"
    request = Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{quote(model)}:generateContent",
        data=json.dumps({
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": contents,
            # Minimal thinking keeps replies inside the caller's timeout on long transcripts.
            "generationConfig": {"maxOutputTokens": max_tokens, "thinkingConfig": {"thinkingLevel": "minimal"}},
        }).encode(),
        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            result = json.load(response)
    except HTTPError as error:
        error.close()
        raise from_gemini(error.code, failed) from error
    except (OSError, ValueError) as error:
        raise provider_failed(failed, type(error).__name__) from error

    try:
        candidate = result["candidates"][0]
        if candidate["finishReason"] != "STOP":
            raise ValueError
        reply = "".join(
            part["text"] for part in candidate["content"]["parts"]
            if "text" in part and not part.get("thought")
        ).strip()
        if not reply or len(reply) > max_chars:
            raise ValueError
    except (TypeError, KeyError, IndexError, ValueError) as error:
        raise provider_failed(incomplete, "incomplete model reply") from error
    return reply


def generate_follow_up(turns, api_key, timeout=15):
    contents = [{"role": "model" if turn["role"] == "bot" else "user", "parts": [{"text": turn["text"]}]}
                for turn in turns]
    return call_gemini(
        api_key, INSTRUCTIONS, contents, max_tokens=4096, max_chars=MAX_REPLY_CHARS, timeout=timeout,
        failed="The follow-up could not be generated. Try again shortly.",
        incomplete="The model did not return a complete follow-up. Try again, or split long notes into two messages.",
    )


def transcribe_gemini(media_type, data, api_key):
    contents = [{"role": "user", "parts": [
        {"inlineData": {"mimeType": GEMINI_AUDIO_TYPES[media_type], "data": base64.b64encode(data).decode()}},
    ]}]
    return call_gemini(
        api_key, TRANSCRIBE_INSTRUCTIONS, contents, max_tokens=16384, max_chars=MAX_TRANSCRIPT_CHARS,
        timeout=float(os.environ.get("TRANSCRIBE_TIMEOUT_SECONDS") or 60),
        failed="The recording could not be transcribed. Try again shortly.",
        incomplete="The recording could not be transcribed completely. Try a shorter recording.",
    )


_whisper_model = None
# One transcription at a time: parallel CPU inference slows every request down and multiplies memory.
_whisper_lock = threading.Lock()


def transcribe_local(data):
    global _whisper_model
    try:
        from faster_whisper import WhisperModel
    except ImportError as error:
        raise misconfigured("TRANSCRIBER=local needs faster-whisper: pip install -r requirements-local.txt") from error
    with _whisper_lock:
        try:
            if _whisper_model is None:
                _whisper_model = WhisperModel(os.environ.get("WHISPER_MODEL") or "small",
                                              device="cpu", compute_type="int8")
        except Exception as error:
            raise misconfigured("the Whisper model could not be loaded; check WHISPER_MODEL") from error
        try:
            with tempfile.NamedTemporaryFile() as audio_file:
                audio_file.write(data)
                audio_file.flush()
                segments, _ = _whisper_model.transcribe(audio_file.name, vad_filter=True)
                lines = [f"[{timestamp(s.start)}] {s.text.strip()}" for s in segments if s.text.strip()]
        except Exception as error:
            raise bad_input("The recording could not be read. Check that it is an audio file.") from error
    return "\n".join(lines)


def run_transcriber(media_type, data, api_key):
    if len(data) > MAX_AUDIO_BYTES:
        raise too_long(f"Recordings can be up to {MAX_AUDIO_BYTES / 1_000_000:g} MB. "
                       "Send a shorter or lower-bitrate recording.")
    provider = os.environ.get("TRANSCRIBER") or "gemini"
    if provider == "gemini":
        if not api_key:
            raise misconfigured("TRANSCRIBER=gemini needs GEMINI_API_KEY; TRANSCRIBER=local runs without one")
        if media_type not in GEMINI_AUDIO_TYPES:
            raise bad_input("I can read wav, mp3, aiff, aac, ogg and flac recordings. Convert the file and try again.")
        transcript = transcribe_gemini(media_type, data, api_key)
    elif provider == "local":
        transcript = transcribe_local(data)
    else:
        raise misconfigured("TRANSCRIBER must be gemini or local")
    return "" if transcript == NO_SPEECH else transcript


def transcribe(media_type, data, api_key):
    transcript = run_transcriber(media_type, data, api_key)
    if not transcript:
        raise bad_input("No speech was found in the recording.")
    return transcript


def resolve_secret(envelope, name, provider, field):
    secrets, connections = envelope.get("secrets", {}), envelope.get("connections", {})
    if not isinstance(secrets, dict) or not all(isinstance(v, str) for v in secrets.values()):
        raise ValueError("secrets must be an object of string values.")
    if not isinstance(connections, dict) or not all(isinstance(v, dict) for v in connections.values()):
        raise ValueError("connections must be an object of objects.")
    connection_value = connections.get(provider, {}).get(field)
    return (secrets.get(name)
            or (connection_value if isinstance(connection_value, str) else None)
            or os.environ.get(name))


def parse_recordings(attachments):
    if not isinstance(attachments, list):
        raise ValueError
    recordings = []
    for item in attachments:
        if not isinstance(item, dict):
            raise ValueError
        if item.get("type") != "audio":
            continue
        media_type, data = item.get("media_type"), item.get("data_base64")
        if not isinstance(media_type, str) or not isinstance(data, str):
            raise ValueError
        recordings.append((media_type.lower(), base64.b64decode(data, validate=True)))
    return recordings


def follow_up(notes, history, api_key, timeout=15):
    if os.environ.get("MEETING_FOLLOW_UP_DEMO") == "1":
        if history:
            return "Follow-up requests need AI mode. Paste new notes to try demo extraction again."
        return demo_follow_up(notes)
    if not api_key:
        raise misconfigured("GEMINI_API_KEY is not set; MEETING_FOLLOW_UP_DEMO=1 runs without it")
    turns = merge_roles([*trim_history(merge_roles(history)), {"role": "user", "text": notes}])
    if turns[0]["role"] == "bot":
        turns.insert(0, {"role": "user", "text": "(Uploaded a meeting recording.)"})
    return generate_follow_up(turns, api_key, timeout)


def respond(notes, recordings, history, api_key):
    if len(recordings) > 1:
        raise bad_input("Send one recording per message.")
    if recordings:
        transcript = transcribe(*recordings[0], api_key)
        context = f"{notes}\n\n" if notes else ""
        demo = os.environ.get("MEETING_FOLLOW_UP_DEMO") == "1"
        try:
            summary = follow_up(f"{context}Meeting transcript:\n{transcript}", [] if demo else history, api_key)
        except BotError as error:
            # Still a 200: an error would throw away a transcript that can take a minute to make.
            log_failure(error)
            summary = f"{error}\n\nThe transcript is ready, so you can ask me to summarise it again."
        return f"{summary}\n\nTranscript\n{transcript}"
    if not notes:
        return ("Paste your meeting notes or transcript, or attach a recording, and I'll pull out decisions, "
                "action items and open questions.")
    if len(notes) > MAX_NOTES_CHARS:
        raise too_long(f"Shorten or split your notes to {MAX_NOTES_CHARS:,} characters and try again.")
    return follow_up(notes, history, api_key)


def process_job(job, folder, update):
    api_key = os.environ.get("GEMINI_API_KEY")
    update(status="transcribing")
    duration, pauses = audio.normalise(folder / "upload", folder / "audio.wav")
    chunks = audio.plan_chunks(duration, pauses)
    placed = []
    for number, (start, end) in enumerate(chunks, 1):
        update(parts_done=number - 1, parts_total=len(chunks))
        saved = folder / f"part-{number}.txt"
        if not saved.exists():
            audio.cut(folder / "audio.wav", folder / "part.mp3", start, end)
            data = (folder / "part.mp3").read_bytes()
            text = with_retries(lambda: run_transcriber("audio/mp3", data, api_key))
            (folder / "part.tmp").write_text(text)
            (folder / "part.tmp").replace(saved)
        placed.append(audio.place(saved.read_text(), start, end, number if len(chunks) > 1 else None))
    transcript = "\n".join(text for text in placed if text)
    if not transcript:
        raise bad_input("No speech was found in the recording.")

    update(status="summarising", parts_done=len(chunks))
    context = f"{job['context']}\n\n" if job["context"] else ""
    if len(chunks) > 1:
        context += ('Speaker labels restart in every part of this transcript. "Speaker 1 (part 1)" and '
                    '"Speaker 1 (part 2)" may be different people, so never treat them as the same person.\n\n')
    notes = f"{context}Meeting transcript:\n{transcript}"
    try:
        return {"follow_up": with_retries(lambda: follow_up(notes, [], api_key, timeout=60)), "transcript": transcript}
    except BotError as error:
        log_failure(error)
        return {"follow_up": None, "transcript": transcript,
                "error": {"code": error.code, "message": str(error), "retryable": error.retryable}}


def open_jobs():
    folder = os.environ.get("JOBS_DIR")
    if not folder:
        return None
    if not shutil.which("ffmpeg"):
        raise SystemExit("JOBS_DIR needs ffmpeg to split recordings. Install it, or unset JOBS_DIR.")
    return Jobs(folder, process_job, float(os.environ.get("JOB_KEEP_HOURS") or 24))


jobs = None


def job_view(job):
    fields = ("id", "status", "parts_done", "parts_total", "follow_up", "transcript", "error")
    return {name: job[name] for name in fields if name in job}


def create_job(environ):
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    if length <= 0:
        raise BotError("bad_request", "Send the recording as the request body, with a Content-Length.", status=400)
    if length > MAX_UPLOAD_BYTES:
        raise too_long(f"Recordings can be up to {MAX_UPLOAD_BYTES // 1_000_000} MB.")
    # A header, not a query string, because the server prints request lines to its log.
    context = unquote(environ.get("HTTP_X_MEETING_CONTEXT", "")).strip()
    if len(context) > MAX_CONTEXT_CHARS:
        raise too_long(f"Meeting context can be up to {MAX_CONTEXT_CHARS:,} characters.")
    return HTTPStatus.ACCEPTED, job_view(jobs.add(environ["wsgi.input"], length, context))


def handle_job(method, path, environ):
    check_token(environ)
    if (method, path) == ("POST", "/jobs"):
        return create_job(environ)
    job_id = path.removeprefix("/jobs/")
    if method == "GET" and (job := jobs.load(job_id)):
        return HTTPStatus.OK, job_view(job)
    if method == "DELETE" and jobs.delete(job_id):
        return HTTPStatus.OK, {"id": job_id, "status": "deleted"}
    raise BotError("bad_request", "Job not found. Results are deleted after a while.", status=404)


def check_token(environ):
    token = os.environ.get("BOT_AUTH_TOKEN")
    if token:
        actual = environ.get("HTTP_AUTHORIZATION", "").encode()
        if not hmac.compare_digest(actual, f"Bearer {token}".encode()):
            raise BotError(None, "This bot rejected the platform's credentials. Let the bot's owner know.", status=401)


def invoke(environ):
    check_token(environ)

    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
        if length <= 0:
            raise ValueError
        if length > MAX_BODY_BYTES:
            raise too_long("This message and its chat history are over the 24 MiB limit. "
                           "Send less, or start a new chat.")
        envelope = json.loads(environ["wsgi.input"].read(length))
        notes = envelope["input"]["text"].strip()
    except (AttributeError, ValueError, TypeError, KeyError, RecursionError):
        raise BotError("bad_request", "Send JSON with a string at input.text.", status=400)
    try:
        history = parse_history(envelope.get("history", []))
    except ValueError:
        raise BotError("bad_request", "history must be a list of {role: user|bot, text} objects.", status=400)
    try:
        recordings = parse_recordings(envelope["input"].get("attachments", []))
    except ValueError:
        raise BotError("bad_request", "input.attachments must be a list of {type, media_type, data_base64} "
                       "with valid base64.", status=400)

    try:
        api_key = resolve_secret(envelope, "GEMINI_API_KEY", "gemini", "api_key")
    except ValueError as error:
        raise BotError("bad_request", str(error), status=400)

    return HTTPStatus.OK, {"output": {"text": respond(notes, recordings, history, api_key)}}


def app(environ, start_response):
    route = environ["REQUEST_METHOD"], environ["PATH_INFO"]
    if route == ("GET", "/health"):
        status, payload = HTTPStatus.OK, {"status": "ok"}
    elif route == ("POST", "/invoke"):
        try:
            status, payload = invoke(environ)
        except BotError as error:
            status, payload = error_reply(error)
    elif jobs and (route[1] == "/jobs" or route[1].startswith("/jobs/")):
        try:
            status, payload = handle_job(*route, environ)
        except BotError as error:
            status, payload = error_reply(error)
    else:
        status, payload = error_reply(BotError("bad_request", "Route not found.", status=404))

    body = json.dumps(payload).encode()
    start_response(f"{status.value} {status.phrase}", [
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
    ])
    return [body]


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    host = os.environ.get("BOT_HOST", "127.0.0.1")
    jobs = open_jobs()
    if jobs:
        jobs.start()
    with make_server(host, port, app, server_class=ThreadedServer) as server:
        print(f"Meeting Follow-Up is listening on {host}:{server.server_port}", flush=True)
        server.serve_forever()
