"""
Tests named test_<n>_... check RFC test scenario <n> from
https://github.com/openfga/rfcs/blob/main/20261124-sdk-preemptive-token-refresh.md#test-scenarios
"""

import asyncio
import gc
import http.server
import logging
import ssl
import sys
import threading
import unittest

from datetime import timedelta
from unittest import IsolatedAsyncioTestCase
from unittest.mock import MagicMock, patch

import aiohttp
import urllib3

from openfga_sdk import rest
from openfga_sdk._version import USER_AGENT
from openfga_sdk.client import ClientConfiguration
from openfga_sdk.client.client import OpenFgaClient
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
from openfga_sdk.oauth2 import OAuth2Client
from openfga_sdk.oauth2_common import new_token_state, utc_now
from openfga_sdk.telemetry.metrics import TelemetryMetrics
from openfga_sdk.telemetry.telemetry import Telemetry


# Helper function to construct mock response
def mock_response(body, status, headers=None):
    headers = urllib3.response.HTTPHeaderDict(
        {"content-type": "application/json", **(headers or {})}
    )
    obj = urllib3.HTTPResponse(body, headers, status, preload_content=False)
    return rest.RESTResponse(obj, obj.data)


def make_credentials(**kwargs):
    return Credentials(
        method="client_credentials",
        configuration=CredentialConfiguration(
            client_id="myclientid",
            client_secret="mysecret",
            api_issuer="issuer.fga.example",
            api_audience="myaudience",
            **kwargs,
        ),
    )


class Clock:
    """A clock the test advances by hand"""

    def __init__(self):
        self.now = utc_now()

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


class TestOAuth2Client(IsolatedAsyncioTestCase):
    """TestOAuth2Client unit test"""

    def setUp(self):
        # Other tests may leave a default configuration with timeout_millisec set
        patcher = patch.object(Configuration, "_default", None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        pass

    async def test_get_authentication_valid_client_credentials(self):
        """
        Test getting authentication header when method is client credentials
        """
        client = OAuth2Client(None)
        client._token_state = new_token_state(
            "XYZ123", 3600, utc_now(), TOKEN_REFRESH_DEFAULT_RATIO
        )
        access_token = await client.get_access_token(None)
        self.assertEqual(access_token, "XYZ123")

    def test_constructs_without_credentials(self):
        """
        OAuth2Client(None) builds with the default refresh ratio
        """
        client = OAuth2Client(None)
        self.assertEqual(client._refresh_ratio, TOKEN_REFRESH_DEFAULT_RATIO)

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_obtain_client_credentials(self, mock_request):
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
        access_token = await client.get_access_token(rest_client)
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
        await rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_header_returns_the_bearer_header(
        self, mock_request
    ):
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
        header = await client.get_authentication_header(rest_client)
        self.assertEqual(header, {"Authorization": "Bearer AABBCCDD"})
        mock_request.assert_called_once()
        await rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_obtain_client_credentials_failed(
        self, mock_request
    ):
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
            await client.get_access_token(rest_client)
        await rest_client.close()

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
            await client.get_access_token(rest_client)
        await rest_client.close()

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
            await client.get_access_token(rest_client)
        await rest_client.close()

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
            await client.get_access_token(rest_client)
        await rest_client.close()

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

    @patch("asyncio.sleep")
    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_retries_raised_429_and_5xx_errors(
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

        access_token = await client.get_access_token(rest_client)

        self.assertEqual(mock_request.call_count, 4)
        self.assertEqual(access_token, "AABBCCDD")
        # Exponential backoff from min_wait_in_ms=1 [1, 2), [2, 4), [4, 8) ms
        # and never the 120 s of Retry-After
        waits = [call.args[0] for call in mock_sleep.call_args_list]
        self.assertEqual(len(waits), 3)
        for attempt, wait in enumerate(waits):
            self.assertGreaterEqual(wait, 2**attempt / 1000)
            self.assertLess(wait, 2 ** (attempt + 1) / 1000)
        await rest_client.close()

    @patch("asyncio.sleep")
    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_stops_retrying_after_max_retry(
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
            await client.get_access_token(rest_client)

        self.assertEqual(mock_request.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)
        await rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_does_not_retry_501(self, mock_request):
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
            await client.get_access_token(rest_client)

        self.assertEqual(mock_request.call_count, 1)
        await rest_client.close()

    @patch("asyncio.sleep")
    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_retries_network_errors(
        self, mock_request, mock_sleep
    ):
        """
        Token requests that fail with a network error are retried
        """
        response_body = '{"expires_in": 120, "access_token": "AABBCCDD"}'
        mock_request.side_effect = [
            aiohttp.ServerDisconnectedError(),
            asyncio.TimeoutError(),
            mock_response(response_body, 200),
        ]

        configuration = Configuration()
        rest_client = rest.RESTClientObject(configuration)
        client = OAuth2Client(self._client_credentials(), configuration)

        access_token = await client.get_access_token(rest_client)

        self.assertEqual(mock_request.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)
        self.assertEqual(access_token, "AABBCCDD")
        await rest_client.close()

    @patch("asyncio.sleep")
    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_raises_network_error_when_retries_exhausted(
        self, mock_request, mock_sleep
    ):
        """
        After max_retry retries, the last network error is raised
        """
        mock_request.side_effect = aiohttp.ServerDisconnectedError()

        configuration = Configuration()
        configuration.retry_params.max_retry = 2
        rest_client = rest.RESTClientObject(configuration)
        client = OAuth2Client(self._client_credentials(), configuration)

        with self.assertRaises(aiohttp.ServerDisconnectedError):
            await client.get_access_token(rest_client)

        self.assertEqual(mock_request.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)
        await rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_does_not_retry_tls_errors(self, mock_request):
        """
        Certificate and other TLS errors are raised without retrying
        """
        errors = [
            aiohttp.ClientConnectorCertificateError(
                MagicMock(), ssl.SSLCertVerificationError("certificate verify failed")
            ),
            aiohttp.ClientConnectorSSLError(MagicMock(), ssl.SSLError("wrong version")),
        ]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                mock_request.reset_mock()
                mock_request.side_effect = error

                configuration = Configuration()
                rest_client = rest.RESTClientObject(configuration)
                client = OAuth2Client(self._client_credentials(), configuration)

                with self.assertRaises(type(error)):
                    await client.get_access_token(rest_client)

                self.assertEqual(mock_request.call_count, 1)
                await rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    @patch("openfga_sdk.oauth2.jitter", return_value=10_000)
    @patch("asyncio.sleep")
    async def test_get_authentication_caps_retry_wait(
        self, mock_sleep, mock_jitter, mock_request
    ):
        """
        The wait between token requests is capped by max_wait_in_sec
        """
        response_body = '{"expires_in": 120, "access_token": "AABBCCDD"}'
        mock_request.side_effect = [
            aiohttp.ServerDisconnectedError(),
            mock_response(response_body, 200),
        ]

        configuration = Configuration()
        configuration.retry_params.max_wait_in_sec = 7
        rest_client = rest.RESTClientObject(configuration)
        client = OAuth2Client(self._client_credentials(), configuration)

        await client.get_access_token(rest_client)

        mock_sleep.assert_awaited_once_with(7)
        await rest_client.close()

    @patch("asyncio.sleep")
    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_retries_5xx_responses(
        self, mock_request, mock_sleep
    ):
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

        access_token = await client.get_access_token(rest_client)

        mock_request.assert_called()
        self.assertEqual(mock_request.call_count, 4)  # 3 retries, 1 success
        self.assertEqual(mock_sleep.call_count, 3)
        self.assertEqual(access_token, "AABBCCDD")

        await rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_keep_full_url(self, mock_request):
        """
        Fully qualified issuer URLs should not get manipulated.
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
                api_issuer="https://issuer.fga.example/something",
                api_audience="myaudience",
            ),
        )
        rest_client = rest.RESTClientObject(Configuration())
        current_time = utc_now()
        client = OAuth2Client(credentials)
        access_token = await client.get_access_token(rest_client)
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
            url="https://issuer.fga.example/something",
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
        await rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_add_scheme(self, mock_request):
        """
        Issuer URLs without scheme should get scheme prefix added.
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
                api_issuer="issuer.fga.example/something",
                api_audience="myaudience",
            ),
        )
        rest_client = rest.RESTClientObject(Configuration())
        current_time = utc_now()
        client = OAuth2Client(credentials)
        access_token = await client.get_access_token(rest_client)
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
            url="https://issuer.fga.example/something",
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
        await rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_add_path(self, mock_request):
        """
        Issuer URLs without scheme should get scheme prefix added.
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
                api_issuer="https://issuer.fga.example",
                api_audience="myaudience",
            ),
        )
        rest_client = rest.RESTClientObject(Configuration())
        current_time = utc_now()
        client = OAuth2Client(credentials)
        access_token = await client.get_access_token(rest_client)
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
        await rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_add_scheme_and_path(self, mock_request):
        """
        Issuer URLs without scheme should get scheme prefix added.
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
        access_token = await client.get_access_token(rest_client)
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
        await rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_obtain_client_credentials_with_scopes_list(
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
        access_token = await client.get_access_token(rest_client)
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
        await rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_obtain_client_credentials_with_scopes_string(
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
        access_token = await client.get_access_token(rest_client)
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
        await rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_without_audience(self, mock_request):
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
        access_token = await client.get_access_token(rest_client)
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
        await rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_refreshes_expired_token(self, mock_request):
        """
        A token past its expiry is replaced before it is returned
        """
        mock_request.side_effect = [
            mock_response('{"expires_in": 100, "access_token": "short-lived"}', 200),
            mock_response('{"expires_in": 3600, "access_token": "refreshed"}', 200),
        ]
        rest_client = rest.RESTClientObject(Configuration())
        client = OAuth2Client(make_credentials())
        clock = Clock()
        client._clock = clock
        client._random = lambda: 0.0

        token1 = await client.get_access_token(rest_client)
        clock.advance(100)
        token2 = await client.get_access_token(rest_client)

        self.assertEqual(token1, "short-lived")
        self.assertEqual(token2, "refreshed")
        self.assertEqual(mock_request.call_count, 2)
        await rest_client.close()

    @patch.object(rest.RESTClientObject, "request")
    async def test_get_authentication_with_scopes_no_audience(self, mock_request):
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
        access_token = await client.get_access_token(rest_client)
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
        await rest_client.close()


# ---------------------------------------------------------------------------
# Token lifecycle scenarios (RFC test scenarios), run with a controlled clock
# ---------------------------------------------------------------------------


def token_ok(token="T1", expires_in=3600):
    return mock_response(
        f'{{"expires_in": {expires_in}, "access_token": "{token}"}}', 200
    )


def token_rejected():
    return mock_response('{"reason": "Unauthorized"}', 403)


def unavailable():
    return ServiceException(http_resp=mock_response('{"code": "x"}', 503))


class FakeRest:
    """
    Stands in for the REST client. Each token request takes the next step, and the
    last step repeats. A step is a response to return or an exception to raise.
    When `gate` is an event, a request waits for it before it answers.
    """

    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls = 0
        self.gate: asyncio.Event | None = None

    async def request(self, **_kwargs):
        self.calls += 1
        gate = self.gate
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if gate is not None:
            await gate.wait()
        if isinstance(step, BaseException):
            raise step
        return step


async def settle():
    for _ in range(10):
        await asyncio.sleep(0)


def make_client(*, max_retry=0, refresh_ratio=None, jitter=0.0):
    credentials = make_credentials(token_refresh_ratio=refresh_ratio)
    configuration = Configuration()
    configuration.retry_params = RetryParams(max_retry=max_retry, min_wait_in_ms=0)
    client = OAuth2Client(credentials, configuration)
    client._clock = Clock()
    client._random = lambda: jitter
    client._telemetry = MagicMock()
    return client


WAIT = 10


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


# With the default settings and a random value of 0, a token with expires_in 3600
# gets a refresh point at 2856 s, expiry at 3570 s and an age guard of 300 s.
REFRESH = 2856
EXPIRY = 3570


class TestTokenLifecycle(IsolatedAsyncioTestCase):
    async def test_1_before_the_refresh_point_no_request_is_made(self):
        rest_client = FakeRest(token_ok("T1"))
        client = make_client()
        self.assertEqual(await client.get_access_token(rest_client), "T1")
        client._clock.advance(REFRESH - 1)
        self.assertEqual(await client.get_access_token(rest_client), "T1")
        await settle()
        self.assertEqual(rest_client.calls, 1)

    async def test_1_refresh_point_returns_current_token_and_refreshes_in_background(
        self,
    ):
        rest_client = FakeRest(token_ok("T1"), token_ok("T2"))
        client = make_client()
        await client.get_access_token(rest_client)
        client._clock.advance(REFRESH)
        rest_client.gate = asyncio.Event()

        self.assertEqual(await client.get_access_token(rest_client), "T1")
        await settle()
        self.assertEqual(rest_client.calls, 2)
        self.assertIsNotNone(client._exchange)

        rest_client.gate.set()
        await settle()
        self.assertIsNone(client._exchange)
        self.assertEqual(await client.get_access_token(rest_client), "T2")
        self.assertEqual(rest_client.calls, 2)

    async def test_stored_state_comes_from_the_receive_time(self):
        client = make_client()
        await client.get_access_token(FakeRest(token_ok("T1")))
        state = client._token_state
        received_at = client._clock.now

        self.assertEqual(state.received_at, received_at)
        self.assertEqual(state.refresh_at, received_at + timedelta(seconds=REFRESH))
        self.assertEqual(state.expires_at, received_at + timedelta(seconds=EXPIRY))
        self.assertEqual(state.age_guard, timedelta(seconds=300))
        self.assertFalse(state.is_retry)

    async def test_2_the_refresh_point_is_drawn_once_per_token(self):
        draws = []
        client = make_client()
        client._random = lambda: draws.append(1) or 0.0
        rest_client = FakeRest(token_ok("T1"), token_ok("T2"))

        await client.get_access_token(rest_client)
        refresh_at = client._token_state.refresh_at
        self.assertEqual(len(draws), 1)
        for _ in range(3):
            client._clock.advance(10)
            self.assertEqual(await client.get_access_token(rest_client), "T1")
        self.assertEqual(rest_client.calls, 1)
        self.assertEqual(len(draws), 1)
        self.assertEqual(client._token_state.refresh_at, refresh_at)

        client._clock.advance(REFRESH)
        await client.get_access_token(rest_client)
        await settle()
        self.assertEqual(await client.get_access_token(rest_client), "T2")
        self.assertEqual(rest_client.calls, 2)
        self.assertEqual(len(draws), 2)

    async def test_4_expiry_counts_from_when_the_response_arrived(self):
        client = make_client()
        requested_at = client._clock.now

        class SlowRest:
            async def request(self, **_kwargs):
                # The token request takes 5 seconds
                client._clock.advance(5)
                return token_ok("T1", expires_in=3600)

        self.assertEqual(await client.get_access_token(SlowRest()), "T1")

        state = client._token_state
        self.assertEqual(client._clock.now, requested_at + timedelta(seconds=5))
        self.assertEqual(state.received_at, client._clock.now)
        self.assertEqual(
            state.expires_at, state.received_at + timedelta(seconds=EXPIRY)
        )
        self.assertNotEqual(state.expires_at, requested_at + timedelta(seconds=EXPIRY))

    async def test_5_a_failed_refresh_keeps_the_token_and_backs_off_to_half_the_time(
        self,
    ):
        rest_client = FakeRest(token_ok("T1"), token_rejected())
        client = make_client()
        await client.get_access_token(rest_client)
        expires_at = client._token_state.expires_at
        client._clock.advance(REFRESH)

        self.assertEqual(await client.get_access_token(rest_client), "T1")
        await settle()

        state = client._token_state
        self.assertEqual(state.access_token, "T1")
        self.assertEqual(state.expires_at, expires_at)
        self.assertTrue(state.is_retry)
        self.assertEqual(
            state.refresh_at, client._clock.now + (expires_at - client._clock.now) / 2
        )
        self.assertIsNone(client._exchange)
        self.assertEqual(await client.get_access_token(rest_client), "T1")
        self.assertEqual(rest_client.calls, 2)

    async def test_5_a_retry_inside_the_cutoff_is_deferred_until_the_token_expires(
        self,
    ):
        # The failed refresh puts the retry inside the cutoff, so nothing more is started
        rest_client = FakeRest(token_ok("T1"), token_rejected())
        client = make_client()
        await client.get_access_token(rest_client)
        client._clock.advance(EXPIRY - 100)
        await client.get_access_token(rest_client)
        await settle()
        self.assertEqual(rest_client.calls, 2)
        self.assertEqual(client._token_state.refresh_at, client._token_state.expires_at)

        for remaining in (80, 10, 1):
            client._clock.now = client._token_state.expires_at - timedelta(
                seconds=remaining
            )
            self.assertEqual(await client.get_access_token(rest_client), "T1")
            await settle()
        self.assertEqual(rest_client.calls, 2)

        # After expiry the call waits for a new exchange
        client._clock.now = client._token_state.expires_at
        rest_client.steps = [token_ok("T2")]
        self.assertEqual(await client.get_access_token(rest_client), "T2")

    async def test_5_a_retry_reached_first_inside_the_cutoff_starts_no_exchange(self):
        rest_client = FakeRest(token_ok("T1"), token_rejected())
        client = make_client()
        await client.get_access_token(rest_client)
        client._clock.advance(REFRESH)
        await client.get_access_token(rest_client)
        await settle()
        state = client._token_state
        self.assertTrue(state.is_retry)
        self.assertGreater(state.expires_at - state.refresh_at, timedelta(seconds=60))

        # The first call after the retry point arrives inside the cutoff
        client._clock.now = state.expires_at - timedelta(seconds=30)
        self.assertEqual(await client.get_access_token(rest_client), "T1")
        await settle()
        self.assertEqual(rest_client.calls, 2)
        self.assertEqual(client._token_state.refresh_at, client._token_state.expires_at)

    async def test_5_a_first_attempt_reached_inside_the_cutoff_still_starts(self):
        rest_client = FakeRest(token_ok("T1"), token_ok("T2"))
        client = make_client()
        await client.get_access_token(rest_client)
        client._clock.advance(EXPIRY - 10)
        self.assertEqual(await client.get_access_token(rest_client), "T1")
        await settle()
        self.assertEqual(rest_client.calls, 2)
        self.assertEqual(await client.get_access_token(rest_client), "T2")

    async def test_5_a_retry_that_succeeds_replaces_the_token(self):
        rest_client = FakeRest(token_ok("T1"), token_rejected(), token_ok("T3"))
        client = make_client()
        await client.get_access_token(rest_client)
        client._clock.advance(REFRESH)
        await client.get_access_token(rest_client)
        await settle()
        client._clock.now = client._token_state.refresh_at
        await client.get_access_token(rest_client)
        await settle()

        self.assertEqual(await client.get_access_token(rest_client), "T3")
        self.assertFalse(client._token_state.is_retry)

    async def test_6_foreground_failure_raises_and_next_call_starts_new_exchange(self):
        rest_client = FakeRest(token_rejected(), token_ok("T1"))
        client = make_client()
        with self.assertRaises(AuthenticationError):
            await client.get_access_token(rest_client)
        self.assertIsNone(client._exchange)
        self.assertIsNone(client._token_state)
        self.assertEqual(await client.get_access_token(rest_client), "T1")
        self.assertEqual(rest_client.calls, 2)

    async def test_6_a_failed_exchange_with_an_expired_token_leaves_the_state_alone(
        self,
    ):
        rest_client = FakeRest(token_ok("T1"), token_rejected(), token_ok("T2"))
        client = make_client()
        await client.get_access_token(rest_client)
        before = client._token_state
        client._clock.advance(EXPIRY)
        with self.assertRaises(AuthenticationError):
            await client.get_access_token(rest_client)
        self.assertIs(client._token_state, before)
        self.assertIsNone(client._exchange)
        self.assertEqual(await client.get_access_token(rest_client), "T2")

    async def test_7_calls_after_expiry_wait_for_the_running_background_exchange(self):
        rest_client = FakeRest(token_ok("T1"), token_ok("T2"))
        client = make_client()
        await client.get_access_token(rest_client)
        client._clock.advance(REFRESH)
        rest_client.gate = asyncio.Event()
        await client.get_access_token(rest_client)
        await settle()

        client._clock.advance(EXPIRY)
        waiters = [
            asyncio.create_task(client.get_access_token(rest_client)) for _ in range(3)
        ]
        await settle()
        self.assertFalse(any(w.done() for w in waiters))
        self.assertEqual(rest_client.calls, 2)

        rest_client.gate.set()
        self.assertEqual(await asyncio.gather(*waiters), ["T2"] * 3)
        self.assertEqual(rest_client.calls, 2)

    async def test_7_calls_after_expiry_get_the_error_of_the_running_refresh(self):
        rest_client = FakeRest(token_ok("T1"), token_rejected())
        client = make_client()
        await client.get_access_token(rest_client)
        client._clock.advance(REFRESH)
        rest_client.gate = asyncio.Event()
        await client.get_access_token(rest_client)
        await settle()

        client._clock.advance(EXPIRY)
        waiters = [
            asyncio.create_task(client.get_access_token(rest_client)) for _ in range(3)
        ]
        await settle()
        rest_client.gate.set()
        results = await asyncio.gather(*waiters, return_exceptions=True)
        self.assertTrue(all(isinstance(r, AuthenticationError) for r in results))
        self.assertEqual(rest_client.calls, 2)

    async def test_8_many_calls_at_the_refresh_point_make_one_request(self):
        rest_client = FakeRest(token_ok("T1"), token_ok("T2"))
        client = make_client()
        await client.get_access_token(rest_client)
        client._clock.advance(REFRESH)
        rest_client.gate = asyncio.Event()
        results = await asyncio.gather(
            *[client.get_access_token(rest_client) for _ in range(20)]
        )
        self.assertEqual(results, ["T1"] * 20)
        rest_client.gate.set()
        await settle()
        self.assertEqual(rest_client.calls, 2)

    async def test_8_many_calls_with_no_token_share_one_request_and_its_result(self):
        rest_client = FakeRest(token_ok("T1"))
        rest_client.gate = asyncio.Event()
        client = make_client()
        tasks = [
            asyncio.create_task(client.get_access_token(rest_client)) for _ in range(20)
        ]
        await settle()
        rest_client.gate.set()
        self.assertEqual(await asyncio.gather(*tasks), ["T1"] * 20)
        self.assertEqual(rest_client.calls, 1)

    async def test_8_many_calls_with_no_token_share_the_error(self):
        rest_client = FakeRest(token_rejected())
        rest_client.gate = asyncio.Event()
        client = make_client()
        tasks = [
            asyncio.create_task(client.get_access_token(rest_client)) for _ in range(20)
        ]
        await settle()
        rest_client.gate.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        self.assertEqual(rest_client.calls, 1)
        self.assertTrue(all(isinstance(r, AuthenticationError) for r in results))
        self.assertEqual(len({id(r) for r in results}), 1)

    async def test_9_cancelling_one_waiter_leaves_the_others(self):
        rest_client = FakeRest(token_ok("T1"))
        rest_client.gate = asyncio.Event()
        client = make_client()
        tasks = [
            asyncio.create_task(client.get_access_token(rest_client)) for _ in range(3)
        ]
        await settle()
        tasks[0].cancel()
        await settle()
        rest_client.gate.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        self.assertIsInstance(results[0], asyncio.CancelledError)
        self.assertEqual(results[1:], ["T1", "T1"])
        self.assertEqual(rest_client.calls, 1)

    async def test_10_the_exchange_is_open_until_its_last_attempt(self):
        gate = asyncio.Event()
        calls = []

        class Rest:
            async def request(self, **_):
                calls.append(1)
                if len(calls) == 1:
                    raise asyncio.TimeoutError
                await gate.wait()
                return token_ok("T1")

        client = make_client(max_retry=1)
        first = asyncio.create_task(client.get_access_token(Rest()))
        await settle()
        self.assertEqual(len(calls), 2)
        self.assertIsNotNone(client._exchange)

        joiner = asyncio.create_task(client.get_access_token(Rest()))
        await settle()
        self.assertEqual(len(calls), 2)

        gate.set()
        self.assertEqual(await asyncio.gather(first, joiner), ["T1", "T1"])
        self.assertIsNone(client._exchange)

    async def test_10_timeout_exhausting_retries_ends_the_exchange(self):
        calls = []

        class Rest:
            async def request(self, **_):
                calls.append(1)
                raise asyncio.TimeoutError

        client = make_client(max_retry=2)
        with self.assertRaises(asyncio.TimeoutError):
            await client.get_access_token(Rest())
        self.assertEqual(len(calls), 3)
        self.assertIsNone(client._exchange)

    async def test_10_a_token_request_attempt_times_out_after_10_seconds_by_default(
        self,
    ):
        requests = []

        class Rest:
            async def request(self, **kwargs):
                requests.append(kwargs)
                return token_ok("T1")

        client = make_client()
        self.assertEqual(await client.get_access_token(Rest()), "T1")
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["_request_timeout"], 10.0)

    async def test_10_a_set_timeout_millisec_applies_to_token_requests(self):
        for name in ("constructor", "setter"):
            with self.subTest(name):
                requests = []

                class Rest:
                    async def request(self, **kwargs):
                        requests.append(kwargs)
                        return token_ok("T1")

                if name == "constructor":
                    client = OAuth2Client(
                        make_credentials(), Configuration(timeout_millisec=2000)
                    )
                else:
                    client = make_client()
                    client.configuration.timeout_millisec = 2000
                self.assertEqual(await client.get_access_token(Rest()), "T1")
                self.assertEqual(len(requests), 1)
                self.assertIsNone(requests[0]["_request_timeout"])

    async def test_10_a_hung_issuer_times_out_every_attempt(self):
        issuer = HungIssuer()
        self.addCleanup(issuer.close)
        configuration = Configuration()
        configuration.retry_params = RetryParams(max_retry=1, min_wait_in_ms=1)
        credentials = make_credentials()
        credentials.configuration.api_issuer = issuer.url
        client = OAuth2Client(credentials, configuration)
        rest_client = rest.RESTClientObject(configuration)

        with patch("openfga_sdk.oauth2.DEFAULT_REQUEST_TIMEOUT_IN_MS", 200):
            with self.assertRaises(asyncio.TimeoutError):
                await client.get_access_token(rest_client)

        await rest_client.close()
        self.assertEqual(issuer.requests, 2)

    async def test_11_background_requests_retry_like_foreground_requests(self):
        retry_after = {"Retry-After": "120"}
        rest_client = FakeRest(
            token_ok("T1"),
            ServiceException(http_resp=mock_response("{}", 503, retry_after)),
            RateLimitExceededError(http_resp=mock_response("{}", 429, retry_after)),
            aiohttp.ClientConnectionError(),
            token_ok("T2"),
        )
        client = make_client(max_retry=3)
        await client.get_access_token(rest_client)
        client._clock.advance(REFRESH)

        real_sleep = asyncio.sleep
        sleeps = []

        async def record_sleep(delay):
            sleeps.append(delay)
            await real_sleep(0)

        # Retry-After is ignored, every wait is the jittered back-off
        with (
            patch("openfga_sdk.oauth2.jitter", return_value=7.0),
            patch("openfga_sdk.oauth2.asyncio.sleep", record_sleep),
        ):
            await client.get_access_token(rest_client)
            await settle()
        self.assertEqual([delay for delay in sleeps if delay], [7.0, 7.0, 7.0])
        self.assertEqual(rest_client.calls, 5)
        self.assertEqual(await client.get_access_token(rest_client), "T2")

    async def test_11_501_and_ssl_errors_are_not_retried_in_the_background(self):
        for error in (
            ServiceException(http_resp=mock_response("{}", 501)),
            aiohttp.ClientSSLError(MagicMock(), ssl.SSLError()),
        ):
            with self.subTest(error=type(error).__name__):
                rest_client = FakeRest(token_ok("T1"), error)
                client = make_client(max_retry=3)
                await client.get_access_token(rest_client)
                client._clock.advance(REFRESH)
                await client.get_access_token(rest_client)
                await settle()
                self.assertEqual(rest_client.calls, 2)

    async def test_12_an_exchange_failing_before_the_request_returns_in_the_foreground(
        self,
    ):
        client = make_client()
        rest_client = FakeRest(token_ok("T1"))
        with patch(
            "openfga_sdk.oauth2.build_token_request", side_effect=ValueError("bad")
        ):
            with self.assertRaises(ValueError):
                await client.get_access_token(rest_client)
        self.assertIsNone(client._exchange)
        self.assertEqual(await client.get_access_token(rest_client), "T1")

    async def test_12_an_exchange_failing_before_the_request_returns_clears_its_record(
        self,
    ):
        client = make_client()
        rest_client = FakeRest(token_ok("T1"))
        await client.get_access_token(rest_client)
        client._clock.advance(REFRESH)
        with patch(
            "openfga_sdk.oauth2.build_token_request", side_effect=ValueError("bad")
        ):
            self.assertEqual(await client.get_access_token(rest_client), "T1")
            await settle()
        self.assertIsNone(client._exchange)
        self.assertTrue(client._token_state.is_retry)
        self.assertEqual(rest_client.calls, 1)

    @unittest.skipUnless(hasattr(asyncio, "eager_task_factory"), "needs Python 3.12")
    async def test_12_eager_task_factory(self):
        asyncio.get_running_loop().set_task_factory(asyncio.eager_task_factory)
        # Succeeding and failing exchanges that finish inside create_task
        rest_client = FakeRest(token_ok("T1"), token_rejected(), token_ok("T2"))
        client = make_client()
        self.assertEqual(await client.get_access_token(rest_client), "T1")
        self.assertIsNone(client._exchange)

        client._clock.advance(REFRESH)
        self.assertEqual(await client.get_access_token(rest_client), "T1")
        self.assertIsNone(client._exchange)
        self.assertTrue(client._token_state.is_retry)

        client._clock.advance(EXPIRY)
        self.assertEqual(await client.get_access_token(rest_client), "T2")
        self.assertIsNone(client._exchange)

        with patch(
            "openfga_sdk.oauth2.build_token_request", side_effect=ValueError("bad")
        ):
            client._clock.advance(EXPIRY)
            with self.assertRaises(ValueError):
                await client.get_access_token(rest_client)
        self.assertIsNone(client._exchange)

    async def test_22_a_successful_exchange_counts_one_success(self):
        client = make_client(max_retry=1)
        rest_client = FakeRest(unavailable(), token_ok())

        await client.get_access_token(rest_client)

        self.assertEqual(rest_client.calls, 2)
        self.assertEqual(client._telemetry.metrics.credentialsRequest.call_count, 1)
        self.assertEqual(
            client._telemetry.metrics.credentialsRequestFailed.call_count, 0
        )

    async def test_22_a_failed_foreground_exchange_counts_once_and_logs_nothing(self):
        for name, max_retry, step, error, calls in (
            ("after all retries", 2, unavailable(), ServiceException, 3),
            ("with no retries", 0, token_rejected(), AuthenticationError, 1),
        ):
            with self.subTest(name):
                client = make_client(max_retry=max_retry)
                rest_client = FakeRest(step)

                with self.assertNoLogs("openfga_sdk.oauth2", logging.WARNING):
                    with self.assertRaises(error):
                        await client.get_access_token(rest_client)

                self.assertEqual(rest_client.calls, calls)
                failed = client._telemetry.metrics.credentialsRequestFailed
                self.assertEqual(failed.call_count, 1)
                self.assertEqual(
                    client._telemetry.metrics.credentialsRequest.call_count, 0
                )
                self.assertIn(
                    "myclientid", failed.call_args.kwargs["attributes"].values()
                )

    async def test_22_cancelled_exchange_is_not_counted_or_logged(self):
        client = make_client()
        rest_client = FakeRest(token_ok("T1"), token_ok("T2"))
        await client.get_access_token(rest_client)
        client._telemetry = MagicMock()
        client._clock.advance(REFRESH)
        rest_client.gate = asyncio.Event()
        await client.get_access_token(rest_client)
        await settle()
        with self.assertNoLogs("openfga_sdk.oauth2", logging.WARNING):
            await client.close()
        self.assertEqual(
            client._telemetry.metrics.credentialsRequestFailed.call_count, 0
        )
        self.assertEqual(client._telemetry.metrics.credentialsRequest.call_count, 0)

    async def test_22_a_failed_background_exchange_logs_one_warning(self):
        client = make_client(max_retry=2)
        rest_client = FakeRest(token_ok("T1"), unavailable())
        await client.get_access_token(rest_client)
        client._clock.advance(REFRESH)
        with self.assertLogs("openfga_sdk.oauth2", logging.WARNING) as logs:
            await client.get_access_token(rest_client)
            await settle()
        self.assertEqual(len(logs.records), 1)
        message = logs.records[0].getMessage()
        self.assertIn("ServiceException", message)
        self.assertIn("expires in 714.0 seconds", message)
        self.assertNotIn("mysecret", message)
        self.assertEqual(
            client._telemetry.metrics.credentialsRequestFailed.call_count, 1
        )

    async def test_metric_error_does_not_fail_a_successful_token_request(self):
        client = make_client()
        client._telemetry = Telemetry()
        with patch.object(
            TelemetryMetrics,
            "credentialsRequest",
            side_effect=RuntimeError("meter broken"),
        ) as counter_ok:
            self.assertEqual(await client.get_access_token(FakeRest(token_ok())), "T1")
        counter_ok.assert_called_once()
        self.assertEqual(client._token_state.access_token, "T1")

    async def test_metric_error_does_not_replace_the_token_request_error(self):
        client = make_client()
        client._telemetry = Telemetry()
        with patch.object(
            TelemetryMetrics,
            "credentialsRequestFailed",
            side_effect=RuntimeError("meter broken"),
        ) as counter_failed:
            with self.assertRaises(AuthenticationError):
                await client.get_access_token(FakeRest(token_rejected()))
        counter_failed.assert_called_once()

    async def test_24_issuer_returns_the_token_the_sdk_already_holds(self):
        client = make_client()
        rest_client = FakeRest(token_ok("T1"))
        await client.get_access_token(rest_client)
        client._clock.advance(REFRESH)
        remaining = int(
            (client._token_state.expires_at - client._clock.now).total_seconds()
        )
        # The token has 714 s of usable life left, and 744 s to live
        rest_client.steps = [token_ok("T1", expires_in=remaining + 30)]
        rest_client.gate = asyncio.Event()
        self.assertEqual(await client.get_access_token(rest_client), "T1")
        rest_client.gate.set()
        await settle()
        state = client._token_state
        self.assertEqual(state.access_token, "T1")
        self.assertEqual(state.received_at, client._clock.now)
        self.assertEqual(
            state.expires_at, client._clock.now + timedelta(seconds=remaining)
        )
        self.assertEqual(state.age_guard, timedelta(seconds=300))
        self.assertFalse(state.is_retry)
        self.assertEqual(await client.get_access_token(rest_client), "T1")

    async def test_25_response_without_expires_in_fails_as_before(self):
        for body in ('{"access_token": "T"}', '{"access_token": "T", "expires_in": 0}'):
            with self.subTest(body=body):
                client = make_client()
                with self.assertRaises(AuthenticationError):
                    await client.get_access_token(FakeRest(mock_response(body, 200)))
                self.assertIsNone(client._token_state)
                self.assertIsNone(client._exchange)

    async def test_close_cancels_a_running_background_refresh(self):
        loop_errors = []
        asyncio.get_running_loop().set_exception_handler(
            lambda _loop, context: loop_errors.append(context)
        )
        client = make_client()
        rest_client = FakeRest(token_ok("T1"), token_ok("T2"))
        await client.get_access_token(rest_client)
        client._clock.advance(REFRESH)
        rest_client.gate = asyncio.Event()
        await client.get_access_token(rest_client)
        await settle()
        task = client._exchange
        self.assertIsNotNone(task)

        await client.close()
        self.assertTrue(task.cancelled())
        self.assertIsNone(client._exchange)

        # The next call after the back-off point starts a new exchange
        rest_client.gate = None
        client._clock.now = client._token_state.refresh_at
        self.assertEqual(await client.get_access_token(rest_client), "T1")
        await settle()
        self.assertEqual(rest_client.calls, 3)
        self.assertEqual(await client.get_access_token(rest_client), "T2")

        del task
        gc.collect()
        await settle()
        self.assertEqual(loop_errors, [])

    async def test_a_refresh_left_running_when_its_loop_closes_is_dropped_quietly(self):
        reported = []
        errors = []

        def scenario():
            # The test's own loop already runs in this thread, so use another
            async def leave_a_refresh_running():
                client = make_client()
                rest_client = FakeRest(token_ok("T1"), token_ok("T2"))
                await client.get_access_token(rest_client)
                client._clock.advance(REFRESH)
                rest_client.gate = asyncio.Event()
                await client.get_access_token(rest_client)
                await settle()
                self.assertIsNotNone(client._exchange)
                return client

            try:
                loop = asyncio.new_event_loop()
                client = loop.run_until_complete(leave_a_refresh_running())
                # The loop closes without client.close(), leaving the refresh pending
                loop.close()
                del client
                gc.collect()
            # An exception in this thread would not fail the test otherwise
            except BaseException as err:
                errors.append(err)

        previous_hook = sys.unraisablehook
        sys.unraisablehook = reported.append
        try:
            thread = threading.Thread(target=scenario)
            thread.start()
            thread.join()
            gc.collect()
        finally:
            sys.unraisablehook = previous_hook

        self.assertEqual(errors, [])
        retire_errors = [
            report for report in reported if isinstance(report.exc_value, RuntimeError)
        ]
        self.assertEqual(retire_errors, [])

    async def test_close_does_not_swallow_cancellation_of_its_caller(self):
        client = make_client()
        rest_client = FakeRest(token_ok("T1"), token_ok("T2"))
        await client.get_access_token(rest_client)
        client._clock.advance(REFRESH)
        unwind = asyncio.Event()
        self.addCleanup(unwind.set)

        async def slow_to_unwind(**_kwargs):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await unwind.wait()
                raise

        rest_client.request = slow_to_unwind
        await client.get_access_token(rest_client)
        await settle()
        self.assertIsNotNone(client._exchange)

        closing = asyncio.ensure_future(client.close())
        await settle()
        self.assertFalse(closing.done())
        closing.cancel()
        unwind.set()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(closing, 5)

    async def test_close_without_an_exchange_is_a_noop(self):
        client = make_client()
        await client.close()
        await client.close()

    async def test_failed_background_refresh_without_waiter_reports_nothing(self):
        loop_errors = []
        asyncio.get_running_loop().set_exception_handler(
            lambda _loop, context: loop_errors.append(context)
        )
        client = make_client()
        rest_client = FakeRest(token_ok("T1"), token_rejected())
        await client.get_access_token(rest_client)
        client._clock.advance(REFRESH)
        await client.get_access_token(rest_client)
        await settle()
        gc.collect()
        await settle()
        self.assertEqual(loop_errors, [])

    async def test_27_unstorable_token_backs_off_the_current_token(self):
        client = make_client()
        rest_client = FakeRest(token_ok("T1"), token_ok("T2", expires_in=10**12))
        await client.get_access_token(rest_client)
        expires_at = client._token_state.expires_at
        client._clock.advance(REFRESH)
        rest_client.gate = asyncio.Event()
        self.assertEqual(await client.get_access_token(rest_client), "T1")
        await settle()
        # While it runs, a call in the meantime starts no second exchange
        self.assertEqual(await client.get_access_token(rest_client), "T1")
        self.assertEqual(rest_client.calls, 2)
        rest_client.gate.set()
        await settle()

        state = client._token_state
        self.assertEqual(state.access_token, "T1")
        self.assertEqual(state.expires_at, expires_at)
        self.assertTrue(state.is_retry)
        self.assertGreater(state.refresh_at, client._clock.now)
        self.assertIsNone(client._exchange)
        self.assertEqual(
            client._telemetry.metrics.credentialsRequestFailed.call_count, 1
        )
        self.assertEqual(await client.get_access_token(rest_client), "T1")
        await settle()
        self.assertEqual(rest_client.calls, 2)

    async def test_27_unstorable_token_fails_a_foreground_call(self):
        client = make_client()
        with self.assertRaises(OverflowError):
            await client.get_access_token(FakeRest(token_ok("T1", expires_in=10**12)))
        self.assertIsNone(client._token_state)
        self.assertIsNone(client._exchange)

    async def test_refresh_ratio_is_read_and_validated(self):
        client = make_client(refresh_ratio=0.5)
        self.assertEqual(client._refresh_ratio, 0.5)
        with self.assertRaises(FgaValidationException):
            OAuth2Client(_credentials_with_invalid_ratio())

    async def test_the_configured_ratio_sets_the_refresh_point(self):
        expires_in = 3600
        usable = expires_in - min(TOKEN_EXPIRY_BUFFER_MAX_IN_SEC, expires_in / 2)
        for ratio, expected_ratio in [
            (0.5, 0.5),
            (0.7, 0.7),
            (0.9, 0.9),
            (None, TOKEN_REFRESH_DEFAULT_RATIO),
        ]:
            with self.subTest(ratio=ratio):

                async def handler(method, url, **kwargs):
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
                self.addAsyncCleanup(client.close)
                oauth2 = client._api._oauth2_client
                oauth2._random = lambda: 0.0

                await client.check(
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


def _credentials_with_invalid_ratio():
    credentials = make_credentials()
    credentials.configuration._token_refresh_ratio = (
        5  # bypass the setter, as a later mutation would
    )
    return credentials


class TestAgeGuard(IsolatedAsyncioTestCase):
    def client_with(self, expires_in, received=None):
        client = make_client()
        client._token_state = new_token_state(
            "T1",
            expires_in,
            client._clock.now if received is None else received,
            client._refresh_ratio,
            lambda: 0.0,
        )
        return client

    def test_14_boundary_for_a_60_second_token(self):
        for age, kept in ((14.9, True), (15.0, False), (40.0, False)):
            with self.subTest(age=age):
                client = self.client_with(60)
                self.assertEqual(client._token_state.age_guard, timedelta(seconds=15))
                client._clock.advance(age)
                self.assertEqual(client.discard_if_past_age_guard("T1"), not kept)
                self.assertEqual(client._token_state is not None, kept)

    def test_26_short_tokens_keep_fractional_durations(self):
        received = utc_now().replace(microsecond=0) + timedelta(seconds=0.4)
        client = self.client_with(5, received=received)
        state = client._token_state
        self.assertEqual(state.refresh_at, received + timedelta(seconds=2))
        self.assertEqual(state.expires_at, received + timedelta(seconds=2.5))
        self.assertEqual(state.age_guard, timedelta(seconds=1.25))

        client._clock.now = received + timedelta(seconds=1.24)
        self.assertFalse(client.discard_if_past_age_guard("T1"))
        self.assertIsNotNone(client._token_state)
        client._clock.now = received + timedelta(seconds=1.25)
        self.assertTrue(client.discard_if_past_age_guard("T1"))
        self.assertIsNone(client._token_state)

    def test_33_a_clock_set_back_discards_the_token(self):
        client = self.client_with(3600)
        client._clock.advance(-5)
        self.assertTrue(client.discard_if_past_age_guard("T1"))
        self.assertIsNone(client._token_state)

    def test_16_a_newer_token_is_not_discarded(self):
        client = self.client_with(3600)
        client._clock.advance(400)
        self.assertTrue(client.discard_if_past_age_guard("older"))
        self.assertEqual(client._token_state.access_token, "T1")

    def test_no_token_allows_a_resend(self):
        client = make_client()
        self.assertTrue(client.discard_if_past_age_guard("T1"))
