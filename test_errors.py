import io
import json
import unittest
from contextlib import redirect_stderr

from errors import BotError, bad_input, error_reply, from_gemini, misconfigured, provider_failed, too_long


def reply(error):
    log = io.StringIO()
    with redirect_stderr(log):
        status, payload = error_reply(error)
    return int(status), payload["error"], json.loads(log.getvalue())


class ContractTests(unittest.TestCase):
    def test_each_failure_has_its_status_code_and_retryable_flag(self):
        for error, expected in ((too_long("m"), (413, "input_too_long", False)),
                                (bad_input("m"), (422, "bad_request", False)),
                                (provider_failed("m"), (502, "provider_unavailable", True)),
                                (misconfigured("d"), (502, "provider_unavailable", False)),
                                (from_gemini(429, "m"), (503, "provider_rate_limited", True)),
                                (from_gemini(500, "m"), (502, "provider_unavailable", True)),
                                (from_gemini(403, "m"), (502, "provider_unavailable", False))):
            status, body, _ = reply(error)
            self.assertEqual((status, body["code"], body["retryable"]), expected)

    def test_setup_detail_is_logged_but_not_shown(self):
        _, body, log = reply(misconfigured("GEMINI_API_KEY is not set"))
        self.assertNotIn("GEMINI", json.dumps(body))
        self.assertEqual((log["level"], log["detail"]), ("error", "GEMINI_API_KEY is not set"))

    def test_user_messages_stay_out_of_the_log(self):
        _, body, log = reply(bad_input("Unknown channel: secret plans"))
        self.assertIn("secret plans", body["message"])
        self.assertNotIn("secret plans", json.dumps(log))
        self.assertEqual(log["level"], "warn")

    def test_code_is_left_out_when_the_contract_has_none(self):
        status, body, _ = reply(BotError(None, "m", status=401))
        self.assertEqual((status, body), (401, {"message": "m", "retryable": False}))


if __name__ == "__main__":
    unittest.main()
