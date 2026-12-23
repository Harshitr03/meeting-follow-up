import base64
import io
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError
from wsgiref.util import setup_testing_defaults

from server import app

SAMPLES = Path(__file__).parent / "samples"
NOTES = (SAMPLES / "standup-notes.txt").read_text()
RECORDING = (SAMPLES / "standup-recording.wav").read_bytes()
TRANSCRIPT = ("[00:00] Speaker 1: We agreed to list CSV Cleaner on Friday.\n"
              "[00:05] Arjun: I will fix the bug by end of week.")


def call(method, path, body=b"", authorization=""):
    environ = {}
    setup_testing_defaults(environ)
    environ.update(REQUEST_METHOD=method, PATH_INFO=path,
                   CONTENT_LENGTH=str(len(body)), HTTP_AUTHORIZATION=authorization)
    environ["wsgi.input"] = io.BytesIO(body)
    statuses = []
    payload = b"".join(app(environ, lambda status, headers: statuses.append(int(status.split()[0]))))
    return statuses[0], json.loads(payload)


def invoke(text, history=None, authorization="", attachments=None):
    body = json.dumps({"input": {"text": text, "attachments": attachments or []}, "history": history or [],
                       "invocation_id": "test"}).encode()
    return call("POST", "/invoke", body, authorization)


def audio(data=RECORDING, media_type="audio/wav"):
    return {"type": "audio", "media_type": media_type, "data_base64": base64.b64encode(data).decode()}


def fake_whisper(segments):
    model = MagicMock()
    model.transcribe.return_value = (iter(segments), types.SimpleNamespace(language="en"))
    return types.SimpleNamespace(WhisperModel=MagicMock(return_value=model)), model


def gemini_reply(text, finish="STOP"):
    return io.BytesIO(json.dumps({"candidates": [{"finishReason": finish, "content": {
        "role": "model", "parts": [{"text": "thinking", "thought": True}, {"text": text}]}}]}).encode())


DEMO = {"MEETING_FOLLOW_UP_DEMO": "1"}
AI = {"GEMINI_API_KEY": "test", "GEMINI_MODEL": "test-model"}
NO_NETWORK = AssertionError("Unexpected provider call")


class DemoTests(unittest.TestCase):
    def test_extracts_sections_from_sample_notes_without_network(self):
        with patch.dict("os.environ", DEMO, clear=True), patch("server.urlopen", side_effect=NO_NETWORK):
            status, payload = invoke(NOTES)
        self.assertEqual(status, 200)
        text = payload["output"]["text"]
        self.assertIn("Decisions\n"
                      "- We agreed to launch CSV Cleaner this Friday\n"
                      "- Decided to keep the free tier at 3 runs per user\n", text)
        self.assertIn("Action items\n"
                      "- Priya will write the setup guide · Owner: Priya · Due: Thursday\n"
                      "- Fix the byte-order mark bug · Owner: Arjun · Due: end of week\n"
                      "- Update the pricing page · Owner: not stated · Due: not stated\n", text)
        self.assertIn("Open questions\n- Do we need a Hindi version of the listing?", text)
        self.assertNotIn("logo", text)

    def test_empty_section_says_none_found(self):
        with patch.dict("os.environ", DEMO, clear=True):
            _, payload = invoke("We decided to ship on Friday.")
        self.assertIn("Action items\n- None found", payload["output"]["text"])

    def test_text_without_meeting_content_asks_for_notes(self):
        with patch.dict("os.environ", DEMO, clear=True):
            _, payload = invoke("hello there")
        self.assertIn("couldn't find", payload["output"]["text"])

    def test_follow_up_explains_ai_mode_is_needed(self):
        history = [{"role": "user", "text": NOTES}, {"role": "bot", "text": "Summary\n..."}]
        with patch.dict("os.environ", DEMO, clear=True), patch("server.urlopen", side_effect=NO_NETWORK):
            _, payload = invoke("Arjun owns the demo video", history)
        self.assertIn("AI mode", payload["output"]["text"])


class AiModeTests(unittest.TestCase):
    def send(self, text, history=None, reply=None):
        with patch.dict("os.environ", AI, clear=True):
            with patch("server.urlopen", return_value=reply or gemini_reply("Summary\nDone.")) as send:
                status, payload = invoke(text, history)
        request = send.call_args.args[0]
        return status, payload, request, json.loads(request.data)

    def test_new_notes_send_one_user_turn_and_skip_thought_parts(self):
        status, payload, request, sent = self.send(NOTES)
        self.assertEqual((status, payload), (200, {"output": {"text": "Summary\nDone."}}))
        self.assertEqual(request.full_url,
                         "https://generativelanguage.googleapis.com/v1beta/models/test-model:generateContent")
        self.assertEqual(request.get_header("X-goog-api-key"), "test")
        self.assertEqual(sent["contents"], [{"role": "user", "parts": [{"text": NOTES.strip()}]}])
        self.assertIn("not stated", sent["systemInstruction"]["parts"][0]["text"])
        self.assertEqual(sent["generationConfig"]["thinkingConfig"], {"thinkingLevel": "minimal"})

    def test_history_becomes_ordered_turns_with_consecutive_roles_merged(self):
        history = [
            {"role": "user", "text": "notes A"},
            {"role": "user", "text": "notes B"},
            {"role": "bot", "text": "summary"},
        ]
        _, _, _, sent = self.send("Priya owns it", history)
        self.assertEqual(sent["contents"], [
            {"role": "user", "parts": [{"text": "notes A\n\nnotes B"}]},
            {"role": "model", "parts": [{"text": "summary"}]},
            {"role": "user", "parts": [{"text": "Priya owns it"}]},
        ])

    def test_long_history_keeps_original_notes_and_latest_turns(self):
        history = [{"role": "user", "text": "original notes"}]
        for i in range(6):
            history += [{"role": "bot", "text": f"reply {i} " + "x" * 40},
                        {"role": "user", "text": f"ask {i} " + "y" * 40}]
        history.append({"role": "bot", "text": "latest reply"})
        with patch("server.MAX_HISTORY_CHARS", 200):
            _, _, _, sent = self.send("one more", history)
        texts = [turn["parts"][0]["text"] for turn in sent["contents"]]
        self.assertEqual(texts[0], "original notes")
        self.assertEqual(texts[-2:], ["latest reply", "one more"])
        self.assertNotIn("reply 0", " ".join(texts))
        self.assertLessEqual(sum(len(t) for t in texts[:-1]), 200)

    def test_truncated_reply_is_not_returned(self):
        status, payload, _, _ = self.send(NOTES, reply=gemini_reply("Summary", finish="MAX_TOKENS"))
        self.assertEqual(status, 502)
        self.assertIn("did not return a complete", payload["error"]["message"])

    def test_network_failure_is_readable(self):
        with patch.dict("os.environ", AI, clear=True):
            with patch("server.urlopen", side_effect=URLError("internal provider details")):
                status, payload = invoke(NOTES)
        self.assertEqual(status, 502)
        self.assertNotIn("internal", payload["error"]["message"])
        self.assertIn("Try again", payload["error"]["message"])

    def test_rate_limit_is_readable(self):
        error = HTTPError("https://example.test", 429, "Too Many Requests", {}, io.BytesIO())
        with patch.dict("os.environ", AI, clear=True), patch("server.urlopen", side_effect=error):
            status, payload = invoke(NOTES)
        self.assertEqual(status, 503)
        self.assertIn("rate limited", payload["error"]["message"])
        self.assertTrue(payload["error"]["retryable"])


class AudioTests(unittest.TestCase):
    def test_gemini_transcribes_then_summarises_with_transcript_in_reply(self):
        replies = [gemini_reply(TRANSCRIPT), gemini_reply("Summary\nDone.")]
        with patch.dict("os.environ", AI, clear=True), patch("server.urlopen", side_effect=replies) as send:
            status, payload = invoke("Launch sync, 12 Nov", attachments=[audio()])
        self.assertEqual(status, 200)
        self.assertEqual(payload["output"]["text"], "Summary\nDone.\n\nTranscript\n" + TRANSCRIPT)
        transcribe, follow_up = (json.loads(c.args[0].data) for c in send.call_args_list)
        parts = transcribe["contents"][0]["parts"]
        self.assertIn({"inlineData": {"mimeType": "audio/wav", "data": base64.b64encode(RECORDING).decode()}}, parts)
        notes = follow_up["contents"][-1]["parts"][0]["text"]
        self.assertTrue(notes.startswith("Launch sync, 12 Nov"))
        self.assertIn(TRANSCRIPT, notes)

    def test_message_text_is_optional_with_a_recording(self):
        replies = [gemini_reply(TRANSCRIPT), gemini_reply("Summary\nDone.")]
        with patch.dict("os.environ", AI, clear=True), patch("server.urlopen", side_effect=replies):
            _, payload = invoke("", attachments=[audio()])
        self.assertTrue(payload["output"]["text"].startswith("Summary"))

    def test_local_transcriber_with_demo_runs_without_network(self):
        module, model = fake_whisper([
            types.SimpleNamespace(start=0.0, text=" We agreed to ship on Friday."),
            types.SimpleNamespace(start=65.2, text=" Priya will write the guide by Thursday."),
        ])
        env = {**DEMO, "TRANSCRIBER": "local", "WHISPER_MODEL": "tiny"}
        with patch.dict("os.environ", env, clear=True), patch.dict(sys.modules, {"faster_whisper": module}), \
                patch("server._whisper_model", None), patch("server.urlopen", side_effect=NO_NETWORK):
            status, payload = invoke("", attachments=[audio()])
        text = payload["output"]["text"]
        self.assertEqual(status, 200)
        self.assertIn("- We agreed to ship on Friday\n", text)
        self.assertIn("- Priya will write the guide · Owner: Priya · Due: Thursday", text)
        self.assertIn("Transcript\n[00:00] We agreed to ship on Friday.\n[01:05] Priya will write", text)
        module.WhisperModel.assert_called_once_with("tiny", device="cpu", compute_type="int8")
        self.assertTrue(model.transcribe.call_args.kwargs["vad_filter"])

    def test_local_transcriber_without_package_explains_install(self):
        env = {**DEMO, "TRANSCRIBER": "local"}
        with patch.dict("os.environ", env, clear=True), patch.dict(sys.modules, {"faster_whisper": None}), \
                patch("server._whisper_model", None):
            status, payload = invoke("", attachments=[audio()])
        self.assertEqual((status, payload["error"]["retryable"]), (502, False))

    def test_no_speech_is_reported(self):
        module, _ = fake_whisper([])
        env = {**DEMO, "TRANSCRIBER": "local"}
        with patch.dict("os.environ", env, clear=True), patch.dict(sys.modules, {"faster_whisper": module}), \
                patch("server._whisper_model", None):
            status, payload = invoke("", attachments=[audio()])
        self.assertEqual(status, 422)
        self.assertIn("No speech", payload["error"]["message"])

    def test_gemini_transcriber_without_key_explains_options(self):
        with patch.dict("os.environ", DEMO, clear=True), patch("server.urlopen", side_effect=NO_NETWORK):
            status, payload = invoke("", attachments=[audio()])
        self.assertEqual((status, payload["error"]["retryable"]), (502, False))

    def test_unknown_transcriber_is_reported(self):
        with patch.dict("os.environ", {**AI, "TRANSCRIBER": "whisperx"}, clear=True):
            status, payload = invoke("", attachments=[audio()])
        self.assertEqual((status, payload["error"]["retryable"]), (502, False))

    def test_format_gemini_cannot_read_is_rejected_before_upload(self):
        with patch.dict("os.environ", AI, clear=True), patch("server.urlopen", side_effect=NO_NETWORK):
            status, payload = invoke("", attachments=[audio(media_type="audio/mp4")])
        self.assertEqual(status, 422)
        self.assertIn("mp3", payload["error"]["message"])

    def test_recording_over_limit_is_rejected(self):
        with patch.dict("os.environ", AI, clear=True), patch("server.MAX_AUDIO_BYTES", 10), \
                patch("server.urlopen", side_effect=NO_NETWORK):
            status, payload = invoke("", attachments=[audio()])
        self.assertEqual(status, 413)
        self.assertIn("MB", payload["error"]["message"])

    def test_only_one_recording_per_message(self):
        with patch.dict("os.environ", AI, clear=True), patch("server.urlopen", side_effect=NO_NETWORK):
            status, payload = invoke("", attachments=[audio(), audio()])
        self.assertEqual(status, 422)
        self.assertIn("one recording", payload["error"]["message"])

    def test_invalid_base64_is_a_bad_request(self):
        broken = {"type": "audio", "media_type": "audio/wav", "data_base64": "not base64!"}
        with patch.dict("os.environ", AI, clear=True):
            status, payload = invoke("", attachments=[broken])
        self.assertEqual(status, 400)
        self.assertIn("attachments", payload["error"]["message"])

    def test_transcription_failure_is_readable(self):
        with patch.dict("os.environ", AI, clear=True), \
                patch("server.urlopen", side_effect=URLError("internal provider details")):
            status, payload = invoke("", attachments=[audio()])
        self.assertEqual(status, 502)
        self.assertIn("transcribe", payload["error"]["message"])
        self.assertNotIn("internal", payload["error"]["message"])

    def test_transcript_survives_a_failed_summary(self):
        replies = [gemini_reply("[00:00] Speaker 1: Priya will write the guide."), URLError("down")]
        with patch.dict("os.environ", AI, clear=True), patch("server.urlopen", side_effect=replies):
            status, payload = invoke("", attachments=[audio()])
        self.assertEqual(status, 200)
        self.assertIn("could not be generated", payload["output"]["text"])
        self.assertIn("Priya will write the guide.", payload["output"]["text"])

    def test_follow_up_after_recording_starts_with_a_user_turn(self):
        history = [{"role": "bot", "text": "Summary\nDone.\n\nTranscript\n" + TRANSCRIPT}]
        with patch.dict("os.environ", AI, clear=True), \
                patch("server.urlopen", return_value=gemini_reply("Summary\nUpdated.")) as send:
            invoke("Priya owns the bug fix", history)
        contents = json.loads(send.call_args.args[0].data)["contents"]
        self.assertEqual([turn["role"] for turn in contents], ["user", "model", "user"])


class SecretTests(unittest.TestCase):
    def sent_key(self, envelope_extra, env):
        body = json.dumps({"input": {"text": NOTES}, **envelope_extra}).encode()
        with patch.dict("os.environ", env, clear=True), \
                patch("server.urlopen", return_value=gemini_reply("Summary\nDone.")) as send:
            status, payload = call("POST", "/invoke", body)
        self.assertEqual(status, 200)
        return send.call_args.args[0].get_header("X-goog-api-key")

    def test_envelope_secret_wins_over_connection_and_env(self):
        extra = {"secrets": {"GEMINI_API_KEY": "renter"}, "connections": {"gemini": {"api_key": "conn"}}}
        self.assertEqual(self.sent_key(extra, {"GEMINI_API_KEY": "vendor"}), "renter")

    def test_connection_is_used_when_there_is_no_secret(self):
        extra = {"connections": {"gemini": {"api_key": "conn"}}}
        self.assertEqual(self.sent_key(extra, {"GEMINI_API_KEY": "vendor"}), "conn")

    def test_env_is_the_fallback(self):
        self.assertEqual(self.sent_key({"secrets": {}}, {"GEMINI_API_KEY": "vendor"}), "vendor")

    def test_renter_key_alone_enables_ai_mode(self):
        self.assertEqual(self.sent_key({"secrets": {"GEMINI_API_KEY": "renter"}}, {}), "renter")

    def test_malformed_secrets_are_rejected(self):
        for extra in ({"secrets": "key"}, {"secrets": {"GEMINI_API_KEY": 5}}, {"connections": {"gemini": "x"}}):
            body = json.dumps({"input": {"text": NOTES}, **extra}).encode()
            with patch.dict("os.environ", AI, clear=True):
                status, payload = call("POST", "/invoke", body)
            self.assertEqual(status, 400, extra)
            self.assertIn(next(iter(extra)), payload["error"]["message"])


class RequestTests(unittest.TestCase):
    def test_empty_text_asks_for_notes(self):
        with patch.dict("os.environ", DEMO, clear=True):
            status, payload = invoke("   ")
        self.assertEqual(status, 200)
        self.assertIn("Paste your meeting notes", payload["output"]["text"])

    def test_text_over_limit_asks_to_shorten(self):
        with patch.dict("os.environ", DEMO, clear=True):
            status, payload = invoke("a" * 30_001)
        self.assertEqual(status, 413)
        self.assertIn("30,000", payload["error"]["message"])

    def test_oversized_body_is_rejected(self):
        with patch.dict("os.environ", DEMO, clear=True), patch("server.MAX_BODY_BYTES", 1024):
            status, _ = invoke("notes", [{"role": "user", "text": "x" * 2000}])
        self.assertEqual(status, 413)

    def test_malformed_history_is_rejected(self):
        for history in ({"role": "user"}, [{"role": "system", "text": "x"}], [{"role": "user", "text": 3}]):
            body = json.dumps({"input": {"text": "notes"}, "history": history}).encode()
            with patch.dict("os.environ", DEMO, clear=True):
                status, payload = call("POST", "/invoke", body)
            self.assertEqual(status, 400, history)
            self.assertIn("history", payload["error"]["message"])

    def test_missing_history_is_treated_as_new_notes(self):
        body = json.dumps({"input": {"text": NOTES}}).encode()
        with patch.dict("os.environ", DEMO, clear=True):
            status, payload = call("POST", "/invoke", body)
        self.assertEqual(status, 200)
        self.assertIn("Decisions", payload["output"]["text"])

    def test_bearer_token_is_enforced(self):
        with patch.dict("os.environ", {**DEMO, "BOT_AUTH_TOKEN": "secret"}, clear=True):
            self.assertEqual(invoke(NOTES)[0], 401)
            self.assertEqual(invoke(NOTES, authorization="Bearer wrong")[0], 401)
            self.assertEqual(invoke(NOTES, authorization="Bearer secret")[0], 200)

    def test_unconfigured_bot_explains_setup(self):
        with patch.dict("os.environ", {}, clear=True):
            _, payload = invoke(NOTES)
        self.assertEqual(payload["error"]["code"], "provider_unavailable")
        self.assertFalse(payload["error"]["retryable"])

    def test_health_and_unknown_routes(self):
        self.assertEqual(call("GET", "/health"), (200, {"status": "ok"}))
        self.assertEqual(call("GET", "/nope")[0], 404)


if __name__ == "__main__":
    unittest.main()
