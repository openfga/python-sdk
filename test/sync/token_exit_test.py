"""
RFC scenario 21. A failed background token refresh raises nothing in the application,
and the process can exit without closing the client.

Tests named test_<n>_... check RFC test scenario <n> from
https://github.com/openfga/rfcs/blob/main/20261124-sdk-preemptive-token-refresh.md#test-scenarios
"""

import subprocess
import sys
import textwrap
import time

from pathlib import Path
from unittest import TestCase


ROOT = Path(__file__).resolve().parent.parent.parent

# Gets a token, makes it due for a refresh, so the next call starts a background
# refresh against a token endpoint that either fails or never answers, then exits
# without closing anything.
SCRIPT = textwrap.dedent(
    """
    import sys
    import threading

    import urllib3

    from openfga_sdk.configuration import Configuration
    from openfga_sdk.credentials import CredentialConfiguration, Credentials
    from openfga_sdk.exceptions import ServiceException
    from openfga_sdk.sync import rest
    from openfga_sdk.sync.oauth2 import OAuth2Client


    def response(body, status):
        headers = urllib3.response.HTTPHeaderDict({"content-type": "application/json"})
        obj = urllib3.HTTPResponse(body.encode(), headers, status, preload_content=False)
        return rest.RESTResponse(obj, obj.data)


    mode = sys.argv[1]
    requested = threading.Event()


    class FakeRest:
        def __init__(self):
            self.calls = 0

        def request(self, **_):
            self.calls += 1
            if self.calls == 1:
                return response('{"access_token": "T1", "expires_in": 3600}', 200)
            requested.set()
            if mode == "hang":
                threading.Event().wait()
            raise ServiceException(http_resp=response("{}", 503))


    configuration = Configuration()
    configuration.retry_params.max_retry = 0
    credentials = Credentials(
        method="client_credentials",
        configuration=CredentialConfiguration(
            client_id="id",
            client_secret="secret",
            api_issuer="issuer.fga.example",
            api_audience="aud",
        ),
    )
    client = OAuth2Client(credentials, configuration)
    rest_client = FakeRest()
    assert client.get_access_token(rest_client) == "T1"

    # Due for a refresh. The call returns the current token and starts a
    # background exchange
    state = client._token_state
    client._clock = lambda: state.refresh_at
    assert client.get_access_token(rest_client) == "T1"
    if mode == "fail":
        for thread in threading.enumerate():
            if thread.name == "openfga-token-exchange":
                thread.join(10)
        assert rest_client.calls == 2, rest_client.calls
        assert client._token_state.is_retry
    if mode == "hang":
        assert requested.wait(5), "the background refresh never reached the endpoint"
    print("done")
    """
)


class TestTokenExit(TestCase):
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
        result, _ = self.run_script("fail")

        self.assert_clean_exit(result)

    def test_21_the_process_exits_without_waiting_for_a_hanging_refresh(self):
        result, elapsed = self.run_script("hang")

        self.assert_clean_exit(result)
        self.assertLess(elapsed, 30)
