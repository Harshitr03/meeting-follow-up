import json
import queue
import re
import secrets
import shutil
import sys
import threading
import time
import traceback
from pathlib import Path

from errors import BotError, log_failure

MAX_WAITING = 5
MAX_ATTEMPTS = 3
RETRY_WAITS = (10, 30, 60, 120)
FINISHED = ("done", "failed")
JOB_ID = re.compile(r"[A-Za-z0-9_-]{22}")


class Cancelled(Exception):
    pass


def with_retries(call):
    for wait in (*RETRY_WAITS, None):
        try:
            return call()
        except BotError as error:
            if not error.retryable or wait is None:
                raise
            log_failure(error)
            time.sleep(wait)


def log(level, message, **fields):
    print(json.dumps({"level": level, "message": message, **fields}), file=sys.stderr, flush=True)


class Jobs:
    """Recordings waiting for one worker. Each job is a folder, so a restart picks up where it stopped."""

    def __init__(self, folder, process, keep_hours=24):
        self.folder, self.process, self.keep_seconds = Path(folder), process, keep_hours * 3600
        self.folder.mkdir(parents=True, exist_ok=True)
        self.waiting = queue.Queue()
        self.adding = threading.Lock()

    def start(self):
        for path in self.folder.iterdir():
            # An upload that was cut off by a restart has no job.json and can't be finished.
            if JOB_ID.fullmatch(path.name) and self.load(path.name) is None:
                shutil.rmtree(path, ignore_errors=True)
        jobs = [job for path in self.folder.iterdir() if (job := self.load(path.name))]
        for job in sorted(jobs, key=lambda job: job["created_at"]):
            if job["status"] not in FINISHED:
                self.waiting.put(job["id"])
        threading.Thread(target=self.work, daemon=True).start()

    def add(self, source, length, context):
        job_id = secrets.token_urlsafe(16)
        path = self.folder / job_id
        with self.adding:
            unfinished = sum(1 for other in self.folder.iterdir()
                             if (job := self.load(other.name)) is None or job["status"] not in FINISHED)
            if unfinished >= MAX_WAITING:
                raise BotError("bot_overloaded", "Too many recordings are waiting. Try again in a few minutes.",
                               status=429, retryable=True)
            path.mkdir(mode=0o700)
        try:
            with open(path / "upload", "wb") as upload:
                while length:
                    block = source.read(min(length, 1024 * 1024))
                    if not block:
                        raise BotError("bad_request", "The upload stopped before the end. Send it again.", status=400)
                    upload.write(block)
                    length -= len(block)
            job = {"id": job_id, "status": "queued", "created_at": time.time(), "attempts": 0, "context": context}
            self.save(job)
        except BaseException:
            shutil.rmtree(path, ignore_errors=True)
            raise
        self.waiting.put(job_id)
        return job

    def load(self, job_id):
        if not JOB_ID.fullmatch(job_id):
            return None
        try:
            return json.loads((self.folder / job_id / "job.json").read_text())
        except (FileNotFoundError, NotADirectoryError):
            return None

    def save(self, job):
        path = self.folder / job["id"]
        try:
            (path / "job.tmp").write_text(json.dumps(job))
            (path / "job.tmp").replace(path / "job.json")
        except FileNotFoundError:
            raise Cancelled from None

    def delete(self, job_id):
        if self.load(job_id) is None:
            return False
        shutil.rmtree(self.folder / job_id, ignore_errors=True)
        return True

    def work(self):
        while True:
            try:
                job_id = self.waiting.get(timeout=600)
            except queue.Empty:
                job_id = None
            try:
                if job_id and (job := self.load(job_id)):
                    self.run(job)
                self.purge()
            except Exception:
                log("error", "[Jobs][work] worker step failed", job_id=job_id, stack=traceback.format_exc())

    def run(self, job):
        path, started = self.folder / job["id"], time.time()

        def update(**fields):
            job.update(fields)
            self.save(job)

        try:
            update(attempts=job["attempts"] + 1)
            if job["attempts"] > MAX_ATTEMPTS:
                raise BotError("provider_unavailable", "This recording kept failing. Try a shorter one.",
                               detail="job was interrupted too many times")
            update(**self.process(job, path, update), status="done", finished_at=time.time())
        except Cancelled:
            pass
        except Exception as error:
            if not path.exists():
                return
            if not isinstance(error, BotError):
                log("error", "[Jobs][run] unexpected failure", job_id=job["id"], stack=traceback.format_exc())
                error = BotError("provider_unavailable", "The recording could not be processed. Try again shortly.",
                                 retryable=True, detail=type(error).__name__)
            log_failure(error)
            update(status="failed", finished_at=time.time(),
                   error={"code": error.code, "message": str(error), "retryable": error.retryable})
        finally:
            for file in path.glob("*"):
                if file.name != "job.json":
                    file.unlink(missing_ok=True)
            log("info", "[Jobs][run] job ended", job_id=job["id"], status=job["status"],
                duration_ms=int((time.time() - started) * 1000))

    def purge(self):
        for path in self.folder.iterdir():
            job = self.load(path.name)
            if job and job["status"] in FINISHED and time.time() - job["finished_at"] > self.keep_seconds:
                shutil.rmtree(path, ignore_errors=True)
