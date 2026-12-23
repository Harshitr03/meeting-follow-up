import io
import json
import shutil
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults

import jobs
import server
from errors import bad_input, provider_failed

RECORDING = (Path(__file__).parent / "samples" / "standup-recording.wav").read_bytes()


def request(method, path, body=b"", **headers):
    environ = {}
    setup_testing_defaults(environ)
    environ.update(REQUEST_METHOD=method, PATH_INFO=path, CONTENT_LENGTH=str(len(body)), **headers)
    environ["wsgi.input"] = io.BytesIO(body)
    statuses = []
    payload = b"".join(server.app(environ, lambda status, _: statuses.append(int(status.split()[0]))))
    return statuses[0], json.loads(payload)


class JobTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.log = io.StringIO()
        for change in (redirect_stderr(self.log), patch.object(jobs, "RETRY_WAITS", (0, 0)),
                       patch.dict("os.environ", {"GEMINI_API_KEY": "test"}, clear=False)):
            change.__enter__()
            self.addCleanup(change.__exit__, None, None, None)

    def open(self, process=server.process_job, start=True):
        queue = jobs.Jobs(self.folder, process)
        change = patch.object(server, "jobs", queue)
        change.start()
        self.addCleanup(change.stop)
        if start:
            queue.start()
        return queue

    def finish(self, job_id):
        for _ in range(500):
            _, job = request("GET", f"/jobs/{job_id}")
            if job.get("status") in jobs.FINISHED:
                return job
            time.sleep(0.02)
        self.fail(f"job did not finish: {job}")


class QueueTests(JobTest):
    def test_job_runs_in_the_background_and_keeps_only_the_result(self):
        self.open(lambda job, folder, update: {"follow_up": job["context"], "transcript": "hi"})
        status, job = request("POST", "/jobs", b"audio", HTTP_X_MEETING_CONTEXT="Attendees%3A%20Zo%C3%AB")
        self.assertEqual((status, job["status"]), (202, "queued"))
        done = self.finish(job["id"])
        self.assertEqual((done["status"], done["follow_up"], done["transcript"]), ("done", "Attendees: Zoë", "hi"))
        time.sleep(0.05)
        self.assertEqual([file.name for file in (self.folder / job["id"]).iterdir()], ["job.json"])

    def test_failures_are_stored_with_their_message(self):
        def broken(job, folder, update):
            raise bad_input("No speech was found in the recording.") if job["context"] else KeyError("secret detail")
        self.open(broken)
        _, known = request("POST", "/jobs", b"audio", HTTP_X_MEETING_CONTEXT="x")
        _, unknown = request("POST", "/jobs", b"audio")
        self.assertEqual(self.finish(known["id"])["error"]["code"], "bad_request")
        self.assertNotIn("secret detail", json.dumps(self.finish(unknown["id"])))

    def test_restart_finishes_waiting_jobs_and_drops_broken_uploads(self):
        queue = self.open(start=False)
        _, job = request("POST", "/jobs", b"audio")
        (self.folder / ("x" * 22)).mkdir()
        self.open(lambda job, folder, update: {"follow_up": "resumed", "transcript": ""})
        self.assertEqual(self.finish(job["id"])["follow_up"], "resumed")
        self.assertFalse((self.folder / ("x" * 22)).exists())

    def test_a_job_that_keeps_crashing_the_server_is_given_up(self):
        queue = self.open(start=False)
        job = queue.add(io.BytesIO(b"audio"), 5, "")
        queue.save({**job, "attempts": jobs.MAX_ATTEMPTS})
        self.open(lambda *_: self.fail("should not run"))
        self.assertEqual(self.finish(job["id"])["status"], "failed")

    def test_queue_is_limited(self):
        self.open(start=False)
        results = [request("POST", "/jobs", b"audio") for _ in range(jobs.MAX_WAITING + 1)]
        self.assertEqual([status for status, _ in results], [202] * jobs.MAX_WAITING + [429])
        self.assertEqual(results[-1][1]["error"]["code"], "bot_overloaded")

    def test_bad_uploads_leave_nothing_behind(self):
        self.open(start=False)
        self.assertEqual(request("POST", "/jobs")[0], 400)
        with patch.object(server, "MAX_UPLOAD_BYTES", 3):
            self.assertEqual(request("POST", "/jobs", b"audio")[0], 413)
        with self.assertRaises(jobs.BotError):
            server.jobs.add(io.BytesIO(b"au"), 5, "")
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_delete_and_unknown_ids(self):
        self.open(start=False)
        _, job = request("POST", "/jobs", b"audio")
        self.assertEqual(request("DELETE", f"/jobs/{job['id']}")[0], 200)
        for path in (f"/jobs/{job['id']}", "/jobs/", "/jobs/..", "/jobs/../server.py"):
            self.assertEqual(request("GET", path)[0], 404, path)
            self.assertEqual(request("DELETE", path)[0], 404, path)

    def test_deleting_a_running_job_stops_it(self):
        seen = []

        def process(job, folder, update):
            request("DELETE", f"/jobs/{job['id']}")
            update(status="transcribing")
            seen.append("carried on")
        queue = self.open(process, start=False)
        job = queue.add(io.BytesIO(b"audio"), 5, "")
        queue.run(job)
        self.assertEqual((seen, list(self.folder.iterdir())), ([], []))

    def test_old_results_are_purged(self):
        queue = self.open(start=False)
        for age, kept in ((3600, True), (90000, False)):
            job = queue.add(io.BytesIO(b"audio"), 5, "")
            queue.save({**job, "status": "done", "finished_at": time.time() - age})
            queue.purge()
            self.assertEqual(queue.load(job["id"]) is not None, kept)

    def test_token_and_disabled_jobs(self):
        self.assertEqual(request("POST", "/jobs", b"audio")[0], 404)
        self.open(start=False)
        with patch.dict("os.environ", BOT_AUTH_TOKEN="right"):
            self.assertEqual(request("POST", "/jobs", b"audio")[0], 401)
            self.assertEqual(request("POST", "/jobs", b"audio", HTTP_AUTHORIZATION="Bearer right")[0], 202)


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class RecordingTests(JobTest):
    def setUp(self):
        super().setUp()
        change = patch.multiple(server.audio, CHUNK_SECONDS=5, CUT_WINDOW_SECONDS=1)
        change.start()
        self.addCleanup(change.stop)

    def test_parts_are_retried_joined_in_order_and_summarised(self):
        self.open()
        parts = iter([provider_failed("busy"), "[00:01] Speaker 1: first", "", "[00:01] Speaker 1: third"])

        def transcriber(*_):
            reply = next(parts, "")
            if isinstance(reply, Exception):
                raise reply
            return reply
        with patch.object(server, "run_transcriber", side_effect=transcriber), \
                patch.object(server, "follow_up", return_value="Summary") as follow_up:
            _, job = request("POST", "/jobs", RECORDING, HTTP_X_MEETING_CONTEXT="Launch%20sync")
            done = self.finish(job["id"])
        self.assertEqual((done["status"], done["follow_up"]), ("done", "Summary"), done)
        self.assertEqual(done["parts_done"], done["parts_total"])
        lines = done["transcript"].splitlines()
        self.assertEqual(lines[0], "[00:01] Speaker 1 (part 1): first")
        self.assertRegex(lines[1], r"^\[00:1\d\] Speaker 1 \(part 3\): third$")
        notes = follow_up.call_args.args[0]
        self.assertTrue(notes.startswith("Launch sync\n\n"))
        self.assertIn("may be different people", notes)

    def test_restart_does_not_transcribe_finished_parts_again(self):
        queue = self.open(start=False)
        job = queue.add(io.BytesIO(RECORDING), len(RECORDING), "")
        (self.folder / job["id"] / "part-1.txt").write_text("[00:00] Priya: saved earlier")
        with patch.object(server, "run_transcriber", return_value="") as transcriber, \
                patch.object(server, "follow_up", return_value="Summary"):
            queue.run(job)
        self.assertEqual(job["transcript"], "[00:00] Priya: saved earlier")
        self.assertEqual(transcriber.call_count, job["parts_total"] - 1)

    def test_failed_summary_keeps_the_transcript(self):
        queue = self.open(start=False)
        job = queue.add(io.BytesIO(RECORDING), len(RECORDING), "")
        with patch.object(server, "run_transcriber", return_value="[00:00] Priya: hi"), \
                patch.object(server, "follow_up", side_effect=provider_failed("The follow-up failed.")):
            queue.run(job)
        self.assertEqual((job["status"], job["follow_up"], job["error"]["message"]), ("done", None, "The follow-up failed."))
        self.assertIn("Priya: hi", job["transcript"])

    def test_silence_is_reported(self):
        queue = self.open(start=False)
        job = queue.add(io.BytesIO(RECORDING), len(RECORDING), "")
        with patch.object(server, "run_transcriber", return_value=""):
            queue.run(job)
        self.assertEqual(job["error"]["message"], "No speech was found in the recording.")


if __name__ == "__main__":
    unittest.main()
