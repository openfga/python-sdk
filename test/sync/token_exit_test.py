"""
RFC scenario 21. A failed background token refresh raises nothing in the application,
and the process can exit without closing the client.

Tests named test_<n>_... check RFC test scenario <n> from
https://github.com/openfga/rfcs/blob/main/20261124-sdk-preemptive-token-refresh.md#test-scenarios
"""

import os
import subprocess
import sys
import time

from unittest import TestCase


ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Gets a token that is due for a refresh, so the call starts a background refresh
# against a token endpoint that either fails or never answers, then exits without
# closing anything.
SCRIPT = """
import sys, threading, time
from datetime import datetime, timedelta, timezone

from openfga_sdk.credentials import CredentialConfiguration, Credentials
from openfga_sdk.configuration import Configuration
from openfga_sdk.exceptions import ServiceException
from openfga_sdk.oauth2_common import new_token_state
from openfga_sdk.sync.oauth2 import OAuth2Client

mode = sys.argv[1]
requested = threading.Event()
configuration = Configuration()
configuration.retry_params.max_retry = 0
credentials = Credentials(
    method="client_credentials",
    configuration=CredentialConfiguration(
        client_id="id", client_secret="secret", api_issuer="issuer.fga.example"
    ),
)
oauth2 = OAuth2Client(credentials, configuration)
oauth2._token_state = new_token_state(
    "T1", 1000, datetime.now(timezone.utc) - timedelta(seconds=900),
    0.8,
)


class Endpoint:
    def request(self, **kwargs):
        requested.set()
        if mode == "hang":
            threading.Event().wait()
        raise ServiceException(status=500, reason="boom")


assert oauth2.get_access_token(Endpoint()) == "T1"
if mode == "fail":
    for thread in threading.enumerate():
        if thread.name == "openfga-token-exchange":
            thread.join(10)
    assert oauth2._token_state.is_retry
if mode == "hang":
    assert requested.wait(5), "the background refresh never reached the endpoint"
print("done")
"""


class TestProcessExit(TestCase):
    def run_script(self, mode):
        started = time.monotonic()
        result = subprocess.run(
            [sys.executable, "-c", SCRIPT, mode],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        return result, time.monotonic() - started

    def assert_clean_exit(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "done")
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("Exception in thread", result.stderr)

    def test_21_a_failed_background_refresh_raises_nothing_in_the_application(self):
        result, elapsed = self.run_script("fail")

        self.assert_clean_exit(result)
        self.assertLess(elapsed, 30)

    def test_21_the_process_exits_without_waiting_for_a_hanging_refresh(self):
        result, elapsed = self.run_script("hang")

        self.assert_clean_exit(result)
        self.assertLess(elapsed, 30)
