"""
Tests named test_<n>_... check RFC test scenario <n> from
https://github.com/openfga/rfcs/blob/main/20261124-sdk-preemptive-token-refresh.md#test-scenarios
"""

import http.server
import logging
import threading

from collections import deque
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock, call, patch

import urllib3

from openfga_sdk._version import USER_AGENT
from openfga_sdk.client import ClientConfiguration
from openfga_sdk.client.models.check_request import ClientCheckRequest
from openfga_sdk.configuration import Configuration, RetryParams
from openfga_sdk.constants import (
    TOKEN_EXPIRY_BUFFER_MAX_IN_SEC,
    TOKEN_REFRESH_DEFAULT_RATIO,
)
from openfga_sdk.credentials import (
    CredentialConfiguration,
    Credentials,
)
from openfga_sdk.exceptions import (
    AuthenticationError,
    FgaValidationException,
    RateLimitExceededError,
    ServiceException,
)
from openfga_sdk.oauth2_common import new_token_state, utc_now
from openfga_sdk.sync import OpenFgaClient, rest
from openfga_sdk.sync.oauth2 import OAuth2Client
from openfga_sdk.telemetry.metrics import TelemetryMetrics


# Helper function to construct mock response
def mock_response(body, status, headers=None):
    headers = urllib3.response.HTTPHeaderDict(
        {"content-type": "application/json", **(headers or {})}
    )
    obj = urllib3.HTTPResponse(body, headers, status, preload_content=False)
    return rest.RESTResponse(obj, obj.data)


class TestOAuth2Client(IsolatedAsyncioTestCase):
    """TestOAuth2Client unit test"""

    def setUp(self):
        # Other tests may leave a default configuration with timeout_millisec set
        patcher = patch.object(Configuration, "_default", None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        pass

    def test_get_authentication_valid_client_credentials(self):
        """
        Test getting authentication header when method is client credentials
        """
        client = OAuth2Client(None)
        client._token_state = new_token_state(
            "XYZ123", 3600, utc_now(), TOKEN_REFRESH_DEFAULT_RATIO
        )
        access_token = client.get_access_token(None)
        self.assertEqual(access_token, "XYZ123")

    def test_constructs_without_credentials(self):
        """
        OAuth2Client(None) builds with the default refresh ratio
        """
        client = OAuth2Client(None)
        self.assertEqual(client._refresh_ratio, TOKEN_REFRESH_DEFAULT_RATIO)

    @patch.object(rest.RESTClientObject, "request")
    def test_get_authentication_obtain_client_credentials(self, mock_request):
        """
        Test getting authentication header when method is client credential and we need to obtain token
        """
        response_body = """
{
  "expires_in": 120,
  "access_token": "AABBCCDD"
}
        """
        mock_request.return_value = mock_response(response_body, 200)

        credentials = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                api_audience="myaudience",
            ),
        )
        rest_client = rest.RESTClientObject(Configuration())
        current_time = utc_now()
        client = OAuth2Client(credentials)
        access_token = client.get_access_token(rest_client)
        self.assertEqual(access_token, "AABBCCDD")
        self.assertEqual(client._token_state.access_token, "AABBCCDD")
        self.assertGreater(client._token_state.expires_at, current_time)
        self.assertLessEqual(
            client._token_state.expires_at, current_time + timedelta(seconds=121)
        )
        expected_header = urllib3.response.HTTPHeaderDict(
            {
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": USER_AGENT,
            }
        )
        mock_request.assert_called_once_with(
            method="POST",
            url="https://issuer.fga.example/oauth/token",
            headers=expected_header,
            query_params=None,
            body=None,
            _preload_content=True,
            _request_timeout=10.0,
            post_params={
                "client_id": "myclientid",
                "client_secret": "mysecret",
                "audience": "myaudience",
                "grant_type": "client_credentials",
            },
        )
        rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    def test_get_authentication_header_returns_the_bearer_header(self, mock_request):
        """
        Test get_authentication_header returns the bearer header for the obtained token
        """
        response_body = """
{
  "expires_in": 120,
  "access_token": "AABBCCDD"
}
        """
        mock_request.return_value = mock_response(response_body, 200)

        credentials = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                api_audience="myaudience",
            ),
        )
        rest_client = rest.RESTClientObject(Configuration())
        client = OAuth2Client(credentials)
        header = client.get_authentication_header(rest_client)
        self.assertEqual(header, {"Authorization": "Bearer AABBCCDD"})
        mock_request.assert_called_once()
        rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    def test_get_authentication_obtain_client_credentials_with_scopes_list(
        self, mock_request
    ):
        """
        Test getting authentication header when method is client credentials with scopes as list
        """
        response_body = """
{
  "expires_in": 120,
  "access_token": "AABBCCDD"
}
        """
        mock_request.return_value = mock_response(response_body, 200)

        credentials = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                api_audience="myaudience",
                scopes=["read", "write", "admin"],
            ),
        )
        rest_client = rest.RESTClientObject(Configuration())
        current_time = utc_now()
        client = OAuth2Client(credentials)
        access_token = client.get_access_token(rest_client)
        self.assertEqual(access_token, "AABBCCDD")
        self.assertEqual(client._token_state.access_token, "AABBCCDD")
        self.assertGreater(client._token_state.expires_at, current_time)
        self.assertLessEqual(
            client._token_state.expires_at, current_time + timedelta(seconds=121)
        )
        expected_header = urllib3.response.HTTPHeaderDict(
            {
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": USER_AGENT,
            }
        )
        mock_request.assert_called_once_with(
            method="POST",
            url="https://issuer.fga.example/oauth/token",
            headers=expected_header,
            query_params=None,
            body=None,
            _preload_content=True,
            _request_timeout=10.0,
            post_params={
                "client_id": "myclientid",
                "client_secret": "mysecret",
                "audience": "myaudience",
                "grant_type": "client_credentials",
                "scope": "read write admin",
            },
        )
        rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    def test_get_authentication_obtain_client_credentials_with_scopes_string(
        self, mock_request
    ):
        """
        Test getting authentication header when method is client credentials with scopes as string
        """
        response_body = """
{
  "expires_in": 120,
  "access_token": "AABBCCDD"
}
        """
        mock_request.return_value = mock_response(response_body, 200)

        credentials = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                api_audience="myaudience",
                scopes="read write admin",
            ),
        )
        rest_client = rest.RESTClientObject(Configuration())
        current_time = utc_now()
        client = OAuth2Client(credentials)
        access_token = client.get_access_token(rest_client)
        self.assertEqual(access_token, "AABBCCDD")
        self.assertEqual(client._token_state.access_token, "AABBCCDD")
        self.assertGreater(client._token_state.expires_at, current_time)
        self.assertLessEqual(
            client._token_state.expires_at, current_time + timedelta(seconds=121)
        )
        expected_header = urllib3.response.HTTPHeaderDict(
            {
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": USER_AGENT,
            }
        )
        mock_request.assert_called_once_with(
            method="POST",
            url="https://issuer.fga.example/oauth/token",
            headers=expected_header,
            query_params=None,
            body=None,
            _preload_content=True,
            _request_timeout=10.0,
            post_params={
                "client_id": "myclientid",
                "client_secret": "mysecret",
                "audience": "myaudience",
                "grant_type": "client_credentials",
                "scope": "read write admin",
            },
        )
        rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    def test_get_authentication_obtain_client_credentials_failed(self, mock_request):
        """
        Test getting authentication header when method is client credential and we fail to obtain token
        """
        response_body = """
{
  "reason": "Unauthorized"
}
        """
        mock_request.return_value = mock_response(response_body, 403)

        credentials = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                api_audience="myaudience",
            ),
        )
        rest_client = rest.RESTClientObject(Configuration())
        client = OAuth2Client(credentials)
        with self.assertRaises(AuthenticationError):
            client.get_access_token(rest_client)
        rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_obtain_with_expired_client_credentials_failed(
        self, mock_request
    ):
        """
        Expired token should trigger a new token request
        """

        response_body = """
{
  "reason": "Unauthorized"
}
        """
        mock_request.return_value = mock_response(response_body, 403)

        credentials = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                api_audience="myaudience",
            ),
        )
        rest_client = rest.RESTClientObject(Configuration())
        client = OAuth2Client(credentials)

        client._token_state = new_token_state(
            "XYZ123",
            100,
            utc_now() - timedelta(seconds=240),
            TOKEN_REFRESH_DEFAULT_RATIO,
        )

        with self.assertRaises(AuthenticationError):
            client.get_access_token(rest_client)
        rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_unexpected_response_fails(self, mock_request):
        """
        Receiving an unexpected response from the server should raise an exception
        """

        response_body = """
This is not a JSON response
        """
        mock_request.return_value = mock_response(response_body, 200)

        credentials = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                api_audience="myaudience",
            ),
        )
        rest_client = rest.RESTClientObject(Configuration())
        client = OAuth2Client(credentials)

        with self.assertRaises(AuthenticationError):
            client.get_access_token(rest_client)
        rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_erroneous_response_fails(self, mock_request):
        """
        Receiving an erroneous response from the server that's missing properties should raise an exception
        """

        response_body = """
{
  "access_token": "AABBCCDD"
}
        """
        mock_request.return_value = mock_response(response_body, 200)

        credentials = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                api_audience="myaudience",
            ),
        )
        rest_client = rest.RESTClientObject(Configuration())
        client = OAuth2Client(credentials)

        with self.assertRaises(AuthenticationError):
            client.get_access_token(rest_client)
        rest_client.close()

    def _client_credentials(self):
        return Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                api_audience="myaudience",
            ),
        )

    @patch("time.sleep")
    @patch.object(rest.RESTClientObject, "request")
    def test_get_authentication_retries_raised_429_and_5xx_errors(
        self, mock_request, mock_sleep
    ):
        """
        The REST client raises on 429 and 5xx responses, and those token requests should be retried
        """
        error_body = '{"code": "internal_error", "message": "Internal Server Error"}'
        response_body = '{"expires_in": 120, "access_token": "AABBCCDD"}'

        retry_after = {"Retry-After": "120"}
        mock_request.side_effect = [
            ServiceException(http_resp=mock_response(error_body, 500, retry_after)),
            RateLimitExceededError(
                http_resp=mock_response(error_body, 429, retry_after)
            ),
            ServiceException(http_resp=mock_response(error_body, 503, retry_after)),
            mock_response(response_body, 200),
        ]

        configuration = Configuration()
        configuration.retry_params.max_retry = 5
        configuration.retry_params.min_wait_in_ms = 1

        rest_client = rest.RESTClientObject(configuration)
        client = OAuth2Client(self._client_credentials(), configuration)

        access_token = client.get_access_token(rest_client)

        self.assertEqual(mock_request.call_count, 4)
        self.assertEqual(access_token, "AABBCCDD")
        # Exponential backoff from min_wait_in_ms=1 [1, 2), [2, 4), [4, 8) ms
        # and never the 120 s of Retry-After
        waits = [call.args[0] for call in mock_sleep.call_args_list]
        self.assertEqual(len(waits), 3)
        for attempt, wait in enumerate(waits):
            self.assertGreaterEqual(wait, 2**attempt / 1000)
            self.assertLess(wait, 2 ** (attempt + 1) / 1000)
        rest_client.close()

    @patch("time.sleep")
    @patch.object(rest.RESTClientObject, "request")
    def test_get_authentication_stops_retrying_after_max_retry(
        self, mock_request, mock_sleep
    ):
        """
        After max_retry retries, the last error is raised
        """
        error_body = '{"code": "internal_error", "message": "Internal Server Error"}'
        mock_request.side_effect = [
            ServiceException(http_resp=mock_response(error_body, 500)) for _ in range(3)
        ]

        configuration = Configuration()
        configuration.retry_params.max_retry = 2
        configuration.retry_params.min_wait_in_ms = 1

        rest_client = rest.RESTClientObject(configuration)
        client = OAuth2Client(self._client_credentials(), configuration)

        with self.assertRaises(ServiceException):
            client.get_access_token(rest_client)

        self.assertEqual(mock_request.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)
        rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    def test_get_authentication_does_not_retry_501(self, mock_request):
        """
        A 501 (Not Implemented) response is not retried
        """
        error_body = '{"code": "not_implemented", "message": "Not Implemented"}'
        mock_request.side_effect = [
            ServiceException(http_resp=mock_response(error_body, 501))
        ]

        configuration = Configuration()
        configuration.retry_params.max_retry = 5
        configuration.retry_params.min_wait_in_ms = 1

        rest_client = rest.RESTClientObject(configuration)
        client = OAuth2Client(self._client_credentials(), configuration)

        with self.assertRaises(ServiceException):
            client.get_access_token(rest_client)

        self.assertEqual(mock_request.call_count, 1)
        rest_client.close()

    @patch("time.sleep")
    @patch.object(rest.RESTClientObject, "request")
    def test_get_authentication_retries_network_errors(self, mock_request, mock_sleep):
        """
        Token requests that fail with a network error are retried
        """
        response_body = '{"expires_in": 120, "access_token": "AABBCCDD"}'
        mock_request.side_effect = [
            urllib3.exceptions.ProtocolError("Connection aborted."),
            urllib3.exceptions.ConnectTimeoutError(),
            mock_response(response_body, 200),
        ]

        configuration = Configuration()
        rest_client = rest.RESTClientObject(configuration)
        client = OAuth2Client(self._client_credentials(), configuration)

        access_token = client.get_access_token(rest_client)

        self.assertEqual(mock_request.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)
        self.assertEqual(access_token, "AABBCCDD")
        rest_client.close()

    @patch("time.sleep")
    @patch.object(rest.RESTClientObject, "request")
    def test_get_authentication_raises_network_error_when_retries_exhausted(
        self, mock_request, mock_sleep
    ):
        """
        After max_retry retries, the last network error is raised
        """
        mock_request.side_effect = urllib3.exceptions.ProtocolError(
            "Connection aborted."
        )

        configuration = Configuration()
        configuration.retry_params.max_retry = 2
        rest_client = rest.RESTClientObject(configuration)
        client = OAuth2Client(self._client_credentials(), configuration)

        with self.assertRaises(urllib3.exceptions.ProtocolError):
            client.get_access_token(rest_client)

        self.assertEqual(mock_request.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)
        rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    @patch("openfga_sdk.sync.oauth2.jitter", return_value=10_000)
    @patch("time.sleep")
    def test_get_authentication_caps_retry_wait(
        self, mock_sleep, mock_jitter, mock_request
    ):
        """
        The wait between token requests is capped by max_wait_in_sec
        """
        response_body = '{"expires_in": 120, "access_token": "AABBCCDD"}'
        mock_request.side_effect = [
            urllib3.exceptions.ProtocolError("Connection aborted."),
            mock_response(response_body, 200),
        ]

        configuration = Configuration()
        configuration.retry_params.max_wait_in_sec = 7
        rest_client = rest.RESTClientObject(configuration)
        client = OAuth2Client(self._client_credentials(), configuration)

        client.get_access_token(rest_client)

        mock_sleep.assert_called_once_with(7)
        rest_client.close()

    @patch("time.sleep")
    @patch.object(rest.RESTClientObject, "request")
    def test_get_authentication_retries_5xx_responses(self, mock_request, mock_sleep):
        """
        Receiving a 5xx response from the server should be retried
        """

        error_response_body = """
{
  "code": "rate_limit_exceeded",
  "message": "Rate Limit exceeded"
}
        """

        response_body = """
{
  "expires_in": 120,
  "access_token": "AABBCCDD"
}
        """

        mock_request.side_effect = [
            mock_response(error_response_body, 429),
            mock_response(error_response_body, 429),
            mock_response(error_response_body, 429),
            mock_response(response_body, 200),
        ]

        credentials = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                api_audience="myaudience",
            ),
        )

        configuration = Configuration()
        configuration.retry_params.max_retry = 5
        configuration.retry_params.retry_interval = 0

        rest_client = rest.RESTClientObject(configuration)
        client = OAuth2Client(credentials, configuration)

        access_token = client.get_access_token(rest_client)

        mock_request.assert_called()
        self.assertEqual(mock_request.call_count, 4)  # 3 retries, 1 success
        self.assertEqual(mock_sleep.call_count, 3)
        self.assertEqual(access_token, "AABBCCDD")

    @patch.object(rest.RESTClientObject, "request")
    def test_get_authentication_without_audience(self, mock_request):
        """
        Test that audience is omitted from the token request when not provided
        (standard OAuth2 flow without Auth0 audience extension)
        """
        response_body = """
{
  "expires_in": 120,
  "access_token": "AABBCCDD"
}
        """
        mock_request.return_value = mock_response(response_body, 200)

        credentials = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
            ),
        )
        rest_client = rest.RESTClientObject(Configuration())
        client = OAuth2Client(credentials)
        access_token = client.get_access_token(rest_client)
        self.assertEqual(access_token, "AABBCCDD")
        expected_header = urllib3.response.HTTPHeaderDict(
            {
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": USER_AGENT,
            }
        )
        mock_request.assert_called_once_with(
            method="POST",
            url="https://issuer.fga.example/oauth/token",
            headers=expected_header,
            query_params=None,
            body=None,
            _preload_content=True,
            _request_timeout=10.0,
            post_params={
                "client_id": "myclientid",
                "client_secret": "mysecret",
                "grant_type": "client_credentials",
            },
        )
        rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    def test_get_authentication_refreshes_expired_token(self, mock_request):
        """
        A token past its expiry is replaced before it is returned
        """
        mock_request.side_effect = [
            mock_response('{"expires_in": 100, "access_token": "short-lived"}', 200),
            mock_response('{"expires_in": 3600, "access_token": "refreshed"}', 200),
        ]
        rest_client = rest.RESTClientObject(Configuration())
        client = OAuth2Client(make_credentials())
        clock = FakeClock()
        client._clock = clock
        client._random = lambda: 0.0

        token1 = client.get_access_token(rest_client)
        clock.set(100)
        token2 = client.get_access_token(rest_client)

        self.assertEqual(token1, "short-lived")
        self.assertEqual(token2, "refreshed")
        self.assertEqual(mock_request.call_count, 2)
        rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    def test_get_authentication_with_scopes_no_audience(self, mock_request):
        """
        Test that scope is sent and audience is omitted when only scopes are provided
        (standard OAuth2 flow)
        """
        response_body = """
{
  "expires_in": 120,
  "access_token": "AABBCCDD"
}
        """
        mock_request.return_value = mock_response(response_body, 200)

        credentials = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                scopes="read write",
            ),
        )
        rest_client = rest.RESTClientObject(Configuration())
        client = OAuth2Client(credentials)
        access_token = client.get_access_token(rest_client)
        self.assertEqual(access_token, "AABBCCDD")
        expected_header = urllib3.response.HTTPHeaderDict(
            {
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": USER_AGENT,
            }
        )
        mock_request.assert_called_once_with(
            method="POST",
            url="https://issuer.fga.example/oauth/token",
            headers=expected_header,
            query_params=None,
            body=None,
            _preload_content=True,
            _request_timeout=10.0,
            post_params={
                "client_id": "myclientid",
                "client_secret": "mysecret",
                "grant_type": "client_credentials",
                "scope": "read write",
            },
        )
        rest_client.close()


# ---------------------------------------------------------------------------
# Token lifecycle with a controlled clock
#
# With expires_in=1000, ratio 0.8 and jitter from a random() of 0, a token
# received at t=0 has these times, in seconds after t=0.
#   refresh_at 776, expires_at 970, age guard 300, retry cutoff 48.5
# ---------------------------------------------------------------------------

BASE = datetime(2030, 1, 1, tzinfo=timezone.utc)
WAIT = 10


class FakeClock:
    """A clock the test sets by hand, in seconds after BASE"""

    def __init__(self, seconds=0.0):
        self.now = BASE + timedelta(seconds=seconds)

    def __call__(self):
        return self.now

    def set(self, seconds):
        self.now = BASE + timedelta(seconds=seconds)


def at(seconds):
    return BASE + timedelta(seconds=seconds)


def token_ok(token="T2", expires_in=1000):
    return lambda: mock_response(
        f'{{"access_token": "{token}", "expires_in": {expires_in}}}', 200
    )


def unavailable():
    return ServiceException(http_resp=mock_response('{"code": "x"}', 503))


def token_rejected():
    # A non-2xx response that is returned rather than raised
    return lambda: mock_response('{"reason": "Unauthorized"}', 403)


class TokenServer:
    """
    A fake token endpoint. Outcomes are used in order, then `default`. It counts
    requests in `calls`, records the thread of each in `threads` and sets `started`
    when one arrives. Set `gate` to an Event to hold every request until it is set.
    """

    def __init__(self, *outcomes, default=None):
        self.outcomes = deque(outcomes)
        self.default = default or token_ok()
        self.calls = 0
        self.threads = []
        self.gate = None
        self.started = threading.Event()
        self._lock = threading.Lock()

    def __call__(self, *args, **kwargs):
        with self._lock:
            self.calls += 1
            outcome = self.outcomes.popleft() if self.outcomes else self.default
            self.threads.append(threading.current_thread())
        self.started.set()
        if self.gate is not None:
            assert self.gate.wait(WAIT), "token request was never released"
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome()


class CountingFuture(Future):
    """
    Counts the callers that wait on an exchange, so a test can release the exchange
    only after every waiter has joined it. The first `interrupted` waiters are
    interrupted while waiting.
    """

    target = 0
    interrupted = 0
    entered = 0
    joined = threading.Event()
    _guard = threading.Lock()

    @classmethod
    def reset(cls, target, interrupted=0):
        cls.target = target
        cls.interrupted = interrupted
        cls.entered = 0
        cls.joined = threading.Event()

    def result(self, timeout=None):
        with self._guard:
            type(self).entered += 1
            number = type(self).entered
            if number >= type(self).target:
                type(self).joined.set()
        if number <= type(self).interrupted:
            raise KeyboardInterrupt
        return super().result(timeout)


def make_credentials(refresh_ratio=None):
    return Credentials(
        method="client_credentials",
        configuration=CredentialConfiguration(
            client_id="myclientid",
            client_secret="mysecret",
            api_issuer="issuer.fga.example",
            api_audience="myaudience",
            token_refresh_ratio=refresh_ratio,
        ),
    )


def make_client(*, seconds=0.0, max_retry=0, refresh_ratio=None):
    configuration = Configuration()
    configuration.retry_params.max_retry = max_retry
    configuration.retry_params.min_wait_in_ms = 0
    client = OAuth2Client(make_credentials(refresh_ratio), configuration)
    client._clock = FakeClock(seconds)
    client._random = lambda: 0.0
    return client


def rest_client_for(server):
    return Mock(request=server)


class HungIssuer:
    """
    A local token endpoint that accepts every request and never replies. It counts
    the requests it receives.
    """

    def __init__(self):
        self.requests = 0
        self.release = threading.Event()
        issuer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                issuer.requests += 1
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                issuer.release.wait(WAIT)

            def log_message(self, *_args):
                pass

        class Server(http.server.ThreadingHTTPServer):
            def handle_error(self, *_args):
                # The client hangs up on a request that never gets a reply
                pass

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(WAIT)


def background_threads():
    return [t for t in threading.enumerate() if t.name == "openfga-token-exchange"]


def join_background():
    for thread in background_threads():
        thread.join(WAIT)
        assert not thread.is_alive(), "background refresh did not finish"


def run_in_threads(count, target):
    """Run target(index) on `count` threads; return (results, errors) lists"""
    results, errors = [], []

    def run(index):
        try:
            results.append(target(index))
        except BaseException as err:  # noqa: BLE001 - the test inspects it
            errors.append(err)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    return threads, results, errors


def join_all(threads):
    for thread in threads:
        thread.join(WAIT)
        assert not thread.is_alive(), "test thread did not finish"


class TokenLifecycleTestCase(TestCase):
    def setUp(self):
        patcher = patch.object(TelemetryMetrics, "credentialsRequest")
        self.counter_ok = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(TelemetryMetrics, "credentialsRequestFailed")
        self.counter_failed = patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        join_background()

    def primed(self, server=None, **kwargs):
        """A client holding token T1, received at t=0, with `server` as its endpoint"""
        server = server or TokenServer(token_ok("T1"))
        client = make_client(**kwargs)
        rest_client = rest_client_for(server)
        self.assertEqual(client.get_access_token(rest_client), "T1")
        server.calls = 0
        server.threads = []
        server.started.clear()
        return client, rest_client, server


class TestTokenState(TokenLifecycleTestCase):
    def test_1_before_the_refresh_point_no_request_is_made(self):
        client, rest_client, server = self.primed()
        client._clock.set(775)

        self.assertEqual(client.get_access_token(rest_client), "T1")
        self.assertEqual(server.calls, 0)
        self.assertEqual(background_threads(), [])

    def test_stored_state_comes_from_the_receive_time(self):
        client, rest_client, server = self.primed()
        state = client._token_state

        self.assertEqual(state.received_at, at(0))
        self.assertEqual(state.refresh_at, at(776))
        self.assertEqual(state.expires_at, at(970))
        self.assertEqual(state.age_guard, timedelta(seconds=300))
        self.assertFalse(state.is_retry)

    def test_2_the_refresh_point_is_drawn_once_per_token(self):
        draws = []
        client = make_client()
        client._random = lambda: draws.append(1) or 0.0
        server = TokenServer(token_ok("T1"), token_ok("T2"))
        rest_client = rest_client_for(server)

        client.get_access_token(rest_client)
        refresh_at = client._token_state.refresh_at
        self.assertEqual(len(draws), 1)
        for seconds in (10, 20, 30):
            client._clock.set(seconds)
            self.assertEqual(client.get_access_token(rest_client), "T1")
        self.assertEqual(server.calls, 1)
        self.assertEqual(len(draws), 1)
        self.assertEqual(client._token_state.refresh_at, refresh_at)

        client._clock.set(800)
        client.get_access_token(rest_client)
        join_background()
        self.assertEqual(client.get_access_token(rest_client), "T2")
        self.assertEqual(server.calls, 2)
        self.assertEqual(len(draws), 2)

    def test_4_expiry_counts_from_when_the_response_arrived(self):
        client = make_client()

        def slow_token():
            # The token request takes 5 seconds
            client._clock.set(5)
            return token_ok("T1", expires_in=3600)()

        client.get_access_token(rest_client_for(TokenServer(slow_token)))
        state = client._token_state

        self.assertEqual(client._clock(), at(5))
        self.assertEqual(state.received_at, at(5))
        self.assertEqual(state.expires_at, state.received_at + timedelta(seconds=3570))
        self.assertNotEqual(state.expires_at, at(0 + 3570))

    def test_26_short_tokens_keep_fractional_durations(self):
        client = make_client(seconds=10.4)
        server = TokenServer(token_ok("T1", expires_in=5))
        client.get_access_token(rest_client_for(server))
        state = client._token_state

        self.assertEqual(state.refresh_at, at(12.4))
        self.assertEqual(state.expires_at, at(12.9))
        self.assertEqual(state.age_guard, timedelta(seconds=1.25))

        client._clock.set(10.4 + 1.24)
        self.assertFalse(client.discard_if_past_age_guard("T1"))
        self.assertIsNotNone(client._token_state)
        client._clock.set(10.4 + 1.25)
        self.assertTrue(client.discard_if_past_age_guard("T1"))
        self.assertIsNone(client._token_state)

    def test_14_boundary_for_a_60_second_token(self):
        for age, kept in ((14.9, True), (15.0, False), (40.0, False)):
            with self.subTest(age=age):
                client = make_client()
                server = TokenServer(token_ok("T1", expires_in=60))
                client.get_access_token(rest_client_for(server))
                self.assertEqual(client._token_state.age_guard, timedelta(seconds=15))
                client._clock.set(age)
                self.assertEqual(client.discard_if_past_age_guard("T1"), not kept)
                self.assertEqual(client._token_state is not None, kept)

    def test_16_a_newer_token_is_not_discarded(self):
        client, rest_client, server = self.primed()
        client._clock.set(500)

        self.assertTrue(client.discard_if_past_age_guard("OTHER"))
        self.assertEqual(client._token_state.access_token, "T1")

    def test_no_token_allows_a_resend(self):
        client = make_client()
        self.assertTrue(client.discard_if_past_age_guard("T1"))

    def test_33_a_clock_set_back_discards_the_token(self):
        client, rest_client, server = self.primed(seconds=1000)
        client._clock.set(500)

        self.assertTrue(client.discard_if_past_age_guard("T1"))
        self.assertIsNone(client._token_state)

    def test_25_response_without_expires_in_fails_as_before(self):
        for body in ('{"access_token": "T"}', '{"access_token": "T", "expires_in": 0}'):
            with self.subTest(body=body):
                client = make_client()
                server = TokenServer(lambda body=body: mock_response(body, 200))
                with self.assertRaises(AuthenticationError):
                    client.get_access_token(rest_client_for(server))
                self.assertIsNone(client._token_state)
                self.assertIsNone(client._exchange)


class TestBackgroundRefresh(TokenLifecycleTestCase):
    def test_1_the_call_returns_at_once_and_the_exchange_runs_on_a_daemon_thread(self):
        client, rest_client, server = self.primed()
        server.gate = threading.Event()
        client._clock.set(800)

        self.assertEqual(client.get_access_token(rest_client), "T1")

        self.assertTrue(server.started.wait(WAIT))
        threads = background_threads()
        self.assertEqual(len(threads), 1)
        self.assertTrue(threads[0].daemon)
        self.assertIs(server.threads[0], threads[0])
        # Still running, and a second call at the refresh point starts nothing more
        self.assertEqual(client.get_access_token(rest_client), "T1")
        self.assertEqual(server.calls, 1)

        server.gate.set()
        join_background()
        self.assertEqual(client.get_access_token(rest_client), "T2")
        self.assertEqual(server.calls, 1)
        self.assertIsNone(client._exchange)
        self.assertEqual(client._token_state.received_at, at(800))

    def test_24_issuer_returns_the_token_the_sdk_already_holds(self):
        server = TokenServer(token_ok("T1"), token_ok("T1", expires_in=170))
        client, rest_client, server = self.primed(server)
        client._clock.set(800)

        self.assertEqual(client.get_access_token(rest_client), "T1")
        join_background()

        state = client._token_state
        self.assertEqual(state.access_token, "T1")
        self.assertEqual(state.received_at, at(800))
        self.assertEqual(state.expires_at, at(800 + 140))
        self.assertEqual(state.age_guard, timedelta(seconds=70))
        self.assertFalse(state.is_retry)
        self.assertEqual(client.get_access_token(rest_client), "T1")

    def test_5_a_failed_refresh_keeps_the_token_and_backs_off_to_half_the_time(self):
        client, rest_client, server = self.primed(
            TokenServer(token_ok("T1"), unavailable(), unavailable())
        )
        client._clock.set(800)

        self.assertEqual(client.get_access_token(rest_client), "T1")
        join_background()

        state = client._token_state
        self.assertEqual(state.access_token, "T1")
        self.assertTrue(state.is_retry)
        self.assertEqual(state.refresh_at, at(885))  # 800 + (970 - 800) / 2
        self.assertEqual(state.expires_at, at(970))
        self.assertIsNone(client._exchange)

        # No attempt before the retry is due, then one at 885
        client._clock.set(884)
        self.assertEqual(client.get_access_token(rest_client), "T1")
        self.assertEqual(background_threads(), [])
        client._clock.set(885)
        self.assertEqual(client.get_access_token(rest_client), "T1")
        join_background()
        self.assertEqual(server.calls, 2)

    def test_5_a_retry_inside_the_cutoff_is_deferred_until_the_token_expires(self):
        client, rest_client, server = self.primed(
            TokenServer(token_ok("T1"), unavailable(), unavailable())
        )
        client._clock.set(800)
        client.get_access_token(rest_client)
        join_background()
        client._clock.set(885)
        client.get_access_token(rest_client)
        join_background()

        # 885 + (970 - 885) / 2 = 927.5 is inside the cutoff of 48.5 seconds
        state = client._token_state
        self.assertEqual(state.refresh_at, state.expires_at)
        self.assertTrue(state.is_retry)

        for moment in (900, 927.5, 969):
            client._clock.set(moment)
            self.assertEqual(client.get_access_token(rest_client), "T1")
        self.assertEqual(background_threads(), [])
        self.assertEqual(server.calls, 2)

        # At expiry the next call waits for a new token
        client._clock.set(970)
        self.assertEqual(client.get_access_token(rest_client), "T2")
        self.assertEqual(server.calls, 3)

    def test_5_a_retry_reached_first_inside_the_cutoff_starts_no_exchange(self):
        client, rest_client, server = self.primed(
            TokenServer(token_ok("T1"), unavailable())
        )
        client._clock.set(800)
        client.get_access_token(rest_client)
        join_background()
        self.assertEqual(client._token_state.refresh_at, at(885))
        self.assertEqual(server.calls, 1)

        client._clock.set(925)  # the retry is due, but 970 - 925 is inside the cutoff
        self.assertEqual(client.get_access_token(rest_client), "T1")

        self.assertEqual(background_threads(), [])
        self.assertEqual(server.calls, 1)
        self.assertEqual(client._token_state.refresh_at, at(970))

    def test_5_a_first_attempt_reached_inside_the_cutoff_still_starts(self):
        client, rest_client, server = self.primed()
        client._clock.set(950)

        self.assertEqual(client.get_access_token(rest_client), "T1")
        join_background()

        self.assertEqual(server.calls, 1)
        self.assertEqual(client.get_access_token(rest_client), "T2")

    def test_5_a_retry_that_succeeds_replaces_the_token(self):
        client, rest_client, server = self.primed(
            TokenServer(token_ok("T1"), unavailable(), token_ok("T3"))
        )
        client._clock.set(800)
        client.get_access_token(rest_client)
        join_background()
        client._clock.set(885)
        client.get_access_token(rest_client)
        join_background()

        client._clock.set(886)
        self.assertEqual(client.get_access_token(rest_client), "T3")
        self.assertFalse(client._token_state.is_retry)

    def test_11_background_requests_retry_like_foreground_requests(self):
        retry_after = {"Retry-After": "120"}
        client, rest_client, server = self.primed(
            TokenServer(
                token_ok("T1"),
                ServiceException(http_resp=mock_response("{}", 503, retry_after)),
                RateLimitExceededError(http_resp=mock_response("{}", 429, retry_after)),
                urllib3.exceptions.ProtocolError(),
                token_ok("T2"),
            ),
            max_retry=3,
        )
        client._clock.set(800)

        # Retry-After is ignored, every wait is the jittered back-off
        with (
            patch("openfga_sdk.sync.oauth2.jitter", return_value=7.0),
            patch("time.sleep") as sleep,
        ):
            client.get_access_token(rest_client)
            join_background()

        self.assertEqual(server.calls, 4)
        self.assertEqual(sleep.call_args_list, [call(7.0), call(7.0), call(7.0)])
        self.assertEqual(client.get_access_token(rest_client), "T2")

    def test_11_a_501_is_not_retried_in_the_background(self):
        client, rest_client, server = self.primed(
            TokenServer(
                token_ok("T1"), ServiceException(http_resp=mock_response("{}", 501))
            ),
            max_retry=3,
        )
        client._clock.set(800)

        client.get_access_token(rest_client)
        join_background()

        self.assertEqual(server.calls, 1)

    def test_12_an_exchange_failing_before_the_request_returns_clears_its_record(self):
        client, rest_client, server = self.primed()
        client._clock.set(800)

        with patch(
            "openfga_sdk.sync.oauth2.build_token_request", side_effect=ValueError("bad")
        ):
            self.assertEqual(client.get_access_token(rest_client), "T1")
            join_background()

        self.assertIsNone(client._exchange)
        self.assertEqual(client._token_state.refresh_at, at(885))
        self.assertEqual(client.get_access_token(rest_client), "T1")

    def test_12_an_exchange_failing_before_the_request_returns_in_the_foreground(self):
        client = make_client()
        server = TokenServer(token_ok("T1"))
        rest_client = rest_client_for(server)

        with patch(
            "openfga_sdk.sync.oauth2.build_token_request", side_effect=ValueError("bad")
        ):
            with self.assertRaises(ValueError):
                client.get_access_token(rest_client)

        self.assertIsNone(client._exchange)
        self.assertEqual(server.calls, 0)
        self.assertEqual(client.get_access_token(rest_client), "T1")
        self.assertEqual(server.calls, 1)

    def test_27_unstorable_token_backs_off_the_current_token(self):
        client, rest_client, server = self.primed(
            TokenServer(token_ok("T1"), token_ok("HUGE", expires_in=10**12))
        )
        server.gate = threading.Event()
        client._clock.set(800)

        client.get_access_token(rest_client)
        self.assertTrue(server.started.wait(WAIT))
        # Until the exchange has backed off, no second one starts
        self.assertEqual(client.get_access_token(rest_client), "T1")
        self.assertEqual(server.calls, 1)
        server.gate.set()
        join_background()

        state = client._token_state
        self.assertEqual(state.access_token, "T1")
        self.assertEqual(state.expires_at, at(970))
        self.assertEqual(state.refresh_at, at(885))
        self.assertIsNone(client._exchange)
        self.counter_failed.assert_called_once()

    def test_27_unstorable_token_fails_a_foreground_call(self):
        client = make_client()
        server = TokenServer(token_ok("HUGE", expires_in=10**12))

        with self.assertRaises(OverflowError):
            client.get_access_token(rest_client_for(server))

        self.assertIsNone(client._token_state)
        self.assertIsNone(client._exchange)
        self.assertEqual(client.get_access_token(rest_client_for(TokenServer())), "T2")

    def test_exchange_runs_on_the_owner_thread_in_the_foreground(self):
        client = make_client()
        server = TokenServer()

        client.get_access_token(rest_client_for(server))

        self.assertEqual(server.threads, [threading.current_thread()])
        self.assertEqual(background_threads(), [])


class TestForegroundExchange(TokenLifecycleTestCase):
    def test_6_foreground_failure_raises_and_next_call_starts_new_exchange(self):
        client = make_client()
        server = TokenServer(token_rejected(), token_ok("T1"))
        rest_client = rest_client_for(server)

        with self.assertRaises(AuthenticationError):
            client.get_access_token(rest_client)
        self.assertIsNone(client._exchange)

        self.assertEqual(client.get_access_token(rest_client), "T1")
        self.assertEqual(server.calls, 2)

    def test_6_an_expired_token_makes_the_call_wait_for_a_new_one(self):
        client, rest_client, server = self.primed()
        client._clock.set(970)

        self.assertEqual(client.get_access_token(rest_client), "T2")
        self.assertEqual(server.calls, 1)
        self.assertEqual(server.threads, [threading.current_thread()])

    def test_6_a_failed_exchange_with_an_expired_token_leaves_the_state_alone(self):
        client, rest_client, server = self.primed(
            TokenServer(token_ok("T1"), token_rejected())
        )
        before = client._token_state
        client._clock.set(1500)

        with self.assertRaises(AuthenticationError):
            client.get_access_token(rest_client)

        self.assertIs(client._token_state, before)
        self.assertIsNone(client._exchange)
        self.assertEqual(client.get_access_token(rest_client), "T2")

    def _waiters_at_expiry(self, server, count):
        """
        Start a background refresh, let the token expire while it runs, then have
        `count` calls arrive and wait for it. Returns the (results, errors) of the calls.
        """
        client, rest_client, server = self.primed(server)
        server.gate = threading.Event()
        client._clock.set(800)
        CountingFuture.reset(target=count)
        with patch("openfga_sdk.sync.oauth2.Future", CountingFuture):
            client.get_access_token(rest_client)
            self.assertTrue(server.started.wait(WAIT))
            client._clock.set(971)
            threads, results, errors = run_in_threads(
                count, lambda _: client.get_access_token(rest_client)
            )
            self.assertTrue(CountingFuture.joined.wait(WAIT))
            self.assertEqual(results, [])
            server.gate.set()
            join_all(threads)
        self.assertEqual(server.calls, 1)
        return results, errors

    def test_7_calls_after_expiry_wait_for_the_running_background_exchange(self):
        results, errors = self._waiters_at_expiry(None, 3)

        self.assertEqual(results, ["T2"] * 3)
        self.assertEqual(errors, [])

    def test_7_calls_after_expiry_get_the_error_of_the_running_refresh(self):
        results, errors = self._waiters_at_expiry(
            TokenServer(token_ok("T1"), unavailable()), 2
        )

        self.assertEqual(results, [])
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(isinstance(e, ServiceException) for e in errors))

    def test_waiters_get_the_error_even_if_failure_handling_raises(self):
        class Exploding(logging.Handler):
            def emit(self, record):
                raise RuntimeError("handler failed")

        handler = Exploding()
        sync_logger = logging.getLogger("openfga_sdk.sync.oauth2")
        sync_logger.addHandler(handler)
        self.addCleanup(sync_logger.removeHandler, handler)

        results, errors = self._waiters_at_expiry(
            TokenServer(token_ok("T1"), unavailable()), 1
        )

        self.assertEqual(results, [])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ServiceException)

    def test_10_the_exchange_is_open_until_its_last_attempt(self):
        client = make_client(max_retry=1)
        server = TokenServer(
            urllib3.exceptions.ReadTimeoutError(None, "x", "t"), token_ok("T1")
        )
        rest_client = rest_client_for(server)
        retrying = threading.Event()
        release = threading.Event()

        def sleeper(_seconds):
            retrying.set()
            assert release.wait(WAIT)

        CountingFuture.reset(target=1)
        with (
            patch("openfga_sdk.sync.oauth2.Future", CountingFuture),
            patch("time.sleep", side_effect=sleeper),
        ):
            threads, results, errors = run_in_threads(
                1, lambda _: client.get_access_token(rest_client)
            )
            self.assertTrue(retrying.wait(WAIT))
            self.assertIsNotNone(client._exchange)  # still open between attempts
            joiners, joined_results, joined_errors = run_in_threads(
                1, lambda _: client.get_access_token(rest_client)
            )
            self.assertTrue(CountingFuture.joined.wait(WAIT))
            release.set()
            join_all(threads + joiners)

        self.assertEqual(results + joined_results, ["T1", "T1"])
        self.assertEqual(errors + joined_errors, [])
        self.assertEqual(server.calls, 2)
        self.assertIsNone(client._exchange)

    def test_10_timeout_exhausting_retries_ends_the_exchange(self):
        client = make_client(max_retry=2)
        timeout = urllib3.exceptions.ReadTimeoutError(None, "x", "t")
        server = TokenServer(timeout, timeout, timeout)

        with patch("time.sleep"):
            with self.assertRaises(urllib3.exceptions.ReadTimeoutError):
                client.get_access_token(rest_client_for(server))

        self.assertEqual(server.calls, 3)
        self.assertIsNone(client._exchange)

    def test_10_a_token_request_attempt_times_out_after_10_seconds_by_default(self):
        request = Mock(return_value=token_ok("T1")())

        client = make_client()
        self.assertEqual(client.get_access_token(Mock(request=request)), "T1")
        self.assertEqual(request.call_count, 1)
        self.assertEqual(request.call_args.kwargs["_request_timeout"], 10.0)

    def test_10_a_set_timeout_millisec_applies_to_token_requests(self):
        for name in ("constructor", "setter"):
            with self.subTest(name):
                request = Mock(return_value=token_ok("T1")())

                if name == "constructor":
                    client = OAuth2Client(
                        make_credentials(), Configuration(timeout_millisec=2000)
                    )
                else:
                    client = make_client()
                    client.configuration.timeout_millisec = 2000
                self.assertEqual(client.get_access_token(Mock(request=request)), "T1")
                self.assertEqual(request.call_count, 1)
                self.assertIsNone(request.call_args.kwargs["_request_timeout"])

    def test_10_a_hung_issuer_times_out_every_attempt(self):
        issuer = HungIssuer()
        self.addCleanup(issuer.close)
        configuration = Configuration()
        configuration.retry_params = RetryParams(max_retry=1, min_wait_in_ms=1)
        credentials = make_credentials()
        credentials.configuration.api_issuer = issuer.url
        client = OAuth2Client(credentials, configuration)
        rest_client = rest.RESTClientObject(configuration)

        with patch("openfga_sdk.sync.oauth2.DEFAULT_REQUEST_TIMEOUT_IN_MS", 200):
            with self.assertRaises(urllib3.exceptions.TimeoutError):
                client.get_access_token(rest_client)

        rest_client.close()
        self.assertEqual(issuer.requests, 2)


class TestConcurrency(TokenLifecycleTestCase):
    def test_8_many_calls_at_the_refresh_point_make_one_request(self):
        client, rest_client, server = self.primed()
        server.gate = threading.Event()
        client._clock.set(800)
        barrier = threading.Barrier(20)

        def call(_):
            barrier.wait(WAIT)
            return client.get_access_token(rest_client)

        threads, results, errors = run_in_threads(20, call)
        join_all(threads)  # none of them waits for the exchange

        self.assertEqual(results, ["T1"] * 20)
        self.assertEqual(errors, [])
        self.assertTrue(server.started.wait(WAIT))
        self.assertEqual(len(background_threads()), 1)
        server.gate.set()
        join_background()
        self.assertEqual(server.calls, 1)

    def test_a_token_stored_while_waiting_for_the_lock_is_used(self):
        client = make_client()
        server = TokenServer(token_ok("T1"))

        class LockThatLetsAnotherThreadStoreFirst:
            """Another thread stores a token just before this one gets the lock"""

            def __init__(self):
                self._lock = threading.Lock()

            def __enter__(self):
                client._token_state = new_token_state(
                    "T2",
                    1000,
                    client._clock(),
                    client._refresh_ratio,
                    client._random,
                )
                self._lock.acquire()

            def __exit__(self, *exc_info):
                self._lock.release()

        client._lock = LockThatLetsAnotherThreadStoreFirst()
        self.assertIsNone(client._token_state)

        self.assertEqual(client.get_access_token(rest_client_for(server)), "T2")
        self.assertEqual(server.calls, 0)
        self.assertIsNone(client._exchange)

    def test_8_many_calls_with_no_token_share_one_request_and_its_result(self):
        client = make_client()
        server = TokenServer(token_ok("T1"))
        server.gate = threading.Event()
        rest_client = rest_client_for(server)
        CountingFuture.reset(target=19)

        with patch("openfga_sdk.sync.oauth2.Future", CountingFuture):
            threads, results, errors = run_in_threads(
                20, lambda _: client.get_access_token(rest_client)
            )
            self.assertTrue(CountingFuture.joined.wait(WAIT))
            server.gate.set()
            join_all(threads)

        self.assertEqual(results, ["T1"] * 20)
        self.assertEqual(errors, [])
        self.assertEqual(server.calls, 1)

    def test_8_many_calls_with_no_token_share_the_error(self):
        client = make_client()
        server = TokenServer(token_rejected())
        server.gate = threading.Event()
        rest_client = rest_client_for(server)
        CountingFuture.reset(target=19)

        with patch("openfga_sdk.sync.oauth2.Future", CountingFuture):
            threads, results, errors = run_in_threads(
                20, lambda _: client.get_access_token(rest_client)
            )
            self.assertTrue(CountingFuture.joined.wait(WAIT))
            server.gate.set()
            join_all(threads)

        self.assertEqual(results, [])
        self.assertEqual(len(errors), 20)
        self.assertTrue(all(isinstance(e, AuthenticationError) for e in errors))
        self.assertEqual(server.calls, 1)
        self.assertEqual(len({id(e) for e in errors}), 1)  # the very same error
        self.counter_failed.assert_called_once()

    def test_9_an_interrupted_waiter_does_not_stop_the_exchange(self):
        client = make_client()
        server = TokenServer(token_ok("T1"))
        server.gate = threading.Event()
        rest_client = rest_client_for(server)
        CountingFuture.reset(target=4, interrupted=1)

        with patch("openfga_sdk.sync.oauth2.Future", CountingFuture):
            threads, results, errors = run_in_threads(
                5, lambda _: client.get_access_token(rest_client)
            )
            self.assertTrue(CountingFuture.joined.wait(WAIT))
            server.gate.set()
            join_all(threads)

        self.assertEqual(results, ["T1"] * 4)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], KeyboardInterrupt)
        self.assertEqual(server.calls, 1)
        self.assertEqual(client._token_state.access_token, "T1")


class TestTelemetryAndLogging(TokenLifecycleTestCase):
    def test_22_a_successful_exchange_counts_one_success(self):
        client = make_client(max_retry=1)
        server = TokenServer(unavailable(), token_ok("T1"))

        with patch("time.sleep"):
            client.get_access_token(rest_client_for(server))

        self.assertEqual(server.calls, 2)
        self.counter_ok.assert_called_once()
        self.counter_failed.assert_not_called()

    def test_22_a_failed_foreground_exchange_counts_once_and_logs_nothing(self):
        for name, max_retry, outcomes, error in (
            (
                "after all retries",
                2,
                [unavailable(), unavailable(), unavailable()],
                ServiceException,
            ),
            ("with no retries", 0, [token_rejected()], AuthenticationError),
        ):
            with self.subTest(name):
                self.counter_failed.reset_mock()
                client = make_client(max_retry=max_retry)
                server = TokenServer(*outcomes)

                with patch("time.sleep"):
                    with self.assertNoLogs("openfga_sdk.sync.oauth2", logging.WARNING):
                        with self.assertRaises(error):
                            client.get_access_token(rest_client_for(server))

                self.assertEqual(server.calls, len(outcomes))
                self.counter_failed.assert_called_once()
                self.counter_ok.assert_not_called()
                attributes = self.counter_failed.call_args.kwargs["attributes"]
                self.assertIn("myclientid", attributes.values())

    def test_22_a_failed_background_exchange_logs_one_warning(self):
        client, rest_client, server = self.primed(
            TokenServer(token_ok("T1"), unavailable())
        )
        self.counter_ok.reset_mock()
        client._clock.set(800)

        with self.assertLogs("openfga_sdk.sync.oauth2", logging.WARNING) as logs:
            client.get_access_token(rest_client)
            join_background()

        self.assertEqual(len(logs.records), 1)
        self.assertIn("ServiceException", logs.output[0])
        # T1 was received at t=0 and lives 970 s, so 170 s are left at t=800
        self.assertIn("expires in 170.0 seconds", logs.output[0])
        self.assertNotIn("mysecret", logs.output[0])
        self.counter_failed.assert_called_once()
        self.counter_ok.assert_not_called()

    def test_refresh_ratio_is_read_and_validated(self):
        client = make_client(refresh_ratio=0.5)
        self.assertEqual(client._refresh_ratio, 0.5)
        with self.assertRaises(FgaValidationException):
            OAuth2Client(_credentials_with_invalid_ratio())

    def test_the_configured_ratio_sets_the_refresh_point(self):
        expires_in = 3600
        usable = expires_in - min(TOKEN_EXPIRY_BUFFER_MAX_IN_SEC, expires_in / 2)
        for ratio, expected_ratio in [
            (0.5, 0.5),
            (0.7, 0.7),
            (0.9, 0.9),
            (None, TOKEN_REFRESH_DEFAULT_RATIO),
        ]:
            with self.subTest(ratio=ratio):

                def handler(method, url, **kwargs):
                    if url.endswith("/oauth/token"):
                        return mock_response(
                            b'{"access_token": "T1", "expires_in": 3600}', 200
                        )
                    return mock_response(b'{"allowed": true}', 200)

                patcher = patch.object(
                    rest.RESTClientObject, "request", side_effect=handler
                )
                patcher.start()
                self.addCleanup(patcher.stop)
                client = OpenFgaClient(
                    ClientConfiguration(
                        api_url="https://api.fga.example",
                        store_id="01YCP46JKYM8FJCQ37NMBYHE5X",
                        credentials=Credentials(
                            method="client_credentials",
                            configuration=CredentialConfiguration(
                                client_id="myclientid",
                                client_secret="mysecret",
                                api_issuer="issuer.fga.example",
                                token_refresh_ratio=ratio,
                            ),
                        ),
                    )
                )
                self.addCleanup(client.close)
                oauth2 = client._api._oauth2_client
                oauth2._random = lambda: 0.0

                client.check(
                    ClientCheckRequest(
                        user="user:anne", relation="viewer", object="document:1"
                    )
                )

                state = oauth2._token_state
                self.assertAlmostEqual(
                    (state.refresh_at - state.received_at).total_seconds(),
                    usable * expected_ratio,
                    places=6,
                )

    def test_metric_error_does_not_fail_a_successful_token_request(self):
        client = make_client()
        self.counter_ok.side_effect = RuntimeError("meter broken")

        self.assertEqual(
            client.get_access_token(rest_client_for(TokenServer(token_ok("T1")))), "T1"
        )

        self.counter_ok.assert_called_once()
        self.assertEqual(client._token_state.access_token, "T1")

    def test_metric_error_does_not_replace_the_token_request_error(self):
        client = make_client()
        self.counter_failed.side_effect = RuntimeError("meter broken")

        with self.assertRaises(AuthenticationError):
            client.get_access_token(rest_client_for(TokenServer(token_rejected())))

        self.counter_failed.assert_called_once()

    def test_22_an_interrupt_is_neither_counted_nor_logged(self):
        client = make_client()
        server = TokenServer(KeyboardInterrupt())

        with self.assertNoLogs("openfga_sdk.sync.oauth2", logging.WARNING):
            with self.assertRaises(KeyboardInterrupt):
                client.get_access_token(rest_client_for(server))

        self.counter_failed.assert_not_called()
        self.assertIsNone(client._exchange)

    def test_22_a_background_exchange_that_dies_of_an_interrupt_is_not_counted(self):
        client, rest_client, server = self.primed(
            TokenServer(token_ok("T1"), KeyboardInterrupt())
        )
        client._clock.set(800)
        crashes = []

        with patch.object(threading, "excepthook", crashes.append):
            client.get_access_token(rest_client)
            join_background()

        self.assertEqual(crashes, [])
        self.counter_failed.assert_not_called()
        self.assertEqual(client._token_state.refresh_at, at(885))

    def test_a_thread_that_cannot_start_leaves_no_orphan_exchange(self):
        client, rest_client, server = self.primed()
        client._clock.set(800)

        with patch.object(threading.Thread, "start", side_effect=RuntimeError("x")):
            with self.assertLogs("openfga_sdk.sync.oauth2", logging.WARNING):
                token = client.get_access_token(rest_client)

        self.assertEqual(token, "T1")
        self.assertIsNone(client._exchange)
        self.assertEqual(client._token_state.refresh_at, at(885))
        self.counter_failed.assert_called_once()
        self.assertEqual(server.calls, 0)

        # Once the token expires a foreground call gets a new token
        client._clock.set(971)
        results, errors = [], []

        def call():
            try:
                results.append(client.get_access_token(rest_client))
            except BaseException as err:  # noqa: BLE001
                errors.append(err)

        thread = threading.Thread(target=call, daemon=True)
        thread.start()
        join_all([thread])
        self.assertEqual((results, errors), (["T2"], []))


def _credentials_with_invalid_ratio():
    credentials = make_credentials()
    credentials.configuration._token_refresh_ratio = (
        5  # bypass the setter, as a later mutation would
    )
    return credentials
