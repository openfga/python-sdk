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


ROOT = Path(__file__).resolve().parent.parent

# Gets a token, makes it due for a refresh, so the next call starts a background
# refresh against a token endpoint that fails, then exits without closing anything.
SCRIPT = textwrap.dedent(
    """
    import asyncio
    import logging

    import urllib3

    from openfga_sdk import rest
    from openfga_sdk.configuration import Configuration
    from openfga_sdk.credentials import CredentialConfiguration, Credentials
    from openfga_sdk.exceptions import ServiceException
    from openfga_sdk.oauth2 import OAuth2Client


    def response(body, status):
        headers = urllib3.response.HTTPHeaderDict({"content-type": "application/json"})
        obj = urllib3.HTTPResponse(body.encode(), headers, status, preload_content=False)
        return rest.RESTResponse(obj, obj.data)


    class FakeRest:
        def __init__(self):
            self.calls = 0

        async def request(self, **_):
            self.calls += 1
            if self.calls == 1:
                return response('{"access_token": "T1", "expires_in": 3600}', 200)
            raise ServiceException(http_resp=response("{}", 503))


    async def main():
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
        assert await client.get_access_token(rest_client) == "T1"

        # Due for a refresh. The call returns the current token and starts a
        # background exchange that fails
        state = client._token_state
        client._clock = lambda: state.refresh_at
        assert await client.get_access_token(rest_client) == "T1"
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert rest_client.calls == 2, rest_client.calls
        assert client._token_state.is_retry


    logging.getLogger("openfga_sdk").setLevel(logging.CRITICAL)
    asyncio.run(main())
    print("done")
    """
)


class TestTokenExit(TestCase):
    def run_script(self):
        started = time.monotonic()
        result = subprocess.run(
            [sys.executable, "-c", SCRIPT],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        return result, time.monotonic() - started

    def assert_clean_exit(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "done")
        for message in (
            "Task exception was never retrieved",
            "Traceback",
            "Task was destroyed but it is pending",
        ):
            self.assertNotIn(message, result.stderr)

    def test_21_a_failed_background_refresh_raises_nothing_in_the_application(self):
        result, _ = self.run_script()

        self.assert_clean_exit(result)
