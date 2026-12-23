import json
import sys
from http import HTTPStatus

# The platform calling this bot drops codes it doesn't know, so don't add new ones here.
STATUS = {"input_too_long": 413, "bad_request": 422, "provider_unavailable": 502, "provider_rate_limited": 503}


class BotError(Exception):
    """str(error) is shown to the user word for word; detail goes only to the log."""

    def __init__(self, code, message, *, status=None, retryable=False, detail=None):
        super().__init__(message)
        self.code, self.retryable, self.detail = code, retryable, detail
        self.status = HTTPStatus(status or STATUS[code])


def too_long(message):
    return BotError("input_too_long", message)


def bad_input(message):
    return BotError("bad_request", message)


def provider_failed(message, detail=None):
    return BotError("provider_unavailable", message, retryable=True, detail=detail)


def misconfigured(detail):
    return BotError("provider_unavailable", "This bot isn't set up correctly, so it can't answer right now. "
                    "Let the bot's owner know.", detail=detail)


def from_gemini(status, failed):
    detail = f"gemini returned {status}"
    if status == 429:
        # Not a 429 of our own: that would tell the user they sent too much.
        return BotError("provider_rate_limited", "The AI model is rate limited right now. Wait a minute and try again.",
                        retryable=True, detail=detail)
    if status >= 500:
        return provider_failed(failed, detail)
    return misconfigured(f"{detail}; check the API key and model name")


def log_failure(error):
    line = {"level": "error" if error.status >= 500 else "warn", "message": "[BotError][log_failure] request failed",
            "status": error.status.value, "code": error.code, "retryable": error.retryable, "detail": error.detail}
    print(json.dumps(line), file=sys.stderr, flush=True)


def error_reply(error):
    log_failure(error)
    body = {"message": str(error), "retryable": error.retryable}
    return error.status, {"error": {"code": error.code, **body} if error.code else body}
