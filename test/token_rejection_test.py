"""
On a 401 from the OpenFGA API, the SDK discards the token, gets a new one and resends
the request once (RFC scenarios 13 to 17, 23 and 30 to 33).

Tests named test_<n>_... check RFC test scenario <n> from
https://github.com/openfga/rfcs/blob/main/20261124-sdk-preemptive-token-refresh.md#test-scenarios
"""

import asyncio
import gc
import json

from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import aiohttp
import urllib3

from openfga_sdk import rest
from openfga_sdk.api_client import ApiClient
from openfga_sdk.client import ClientConfiguration
from openfga_sdk.client.client import OpenFgaClient
from openfga_sdk.client.models.batch_check_item import ClientBatchCheckItem
from openfga_sdk.client.models.batch_check_request import ClientBatchCheckRequest
from openfga_sdk.client.models.check_request import ClientCheckRequest
from openfga_sdk.client.models.list_objects_request import ClientListObjectsRequest
from openfga_sdk.configuration import RetryParams
from openfga_sdk.credentials import CredentialConfiguration, Credentials
from openfga_sdk.exceptions import (
    AuthenticationError,
    ForbiddenException,
    RateLimitExceededError,
    ServiceException,
    UnauthorizedException,
)
from openfga_sdk.telemetry.attributes import TelemetryAttributes
from openfga_sdk.telemetry.metrics import TelemetryMetrics
from test.oauth2_test import Clock


STORE_ID = "01YCP46JKYM8FJCQ37NMBYHE5X"
MODEL_ID = "01GXSA8YR785C4FYS3C0RTG7B1"
API_URL = "http://api.fga.example"
TOKEN_URL = "https://issuer.fga.example/oauth/token"
CHECK_URL = f"{API_URL}/stores/{STORE_ID}/check"
BATCH_CHECK_URL = f"{API_URL}/stores/{STORE_ID}/batch-check"
STREAMED_URL = f"{API_URL}/stores/{STORE_ID}/streamed-list-objects"
MODEL_URL = f"{API_URL}/stores/{STORE_ID}/authorization-models/{MODEL_ID}"
STREAMED_401_BODY = json.dumps(
    {"error": {"code": 16, "message": "invalid claims", "details": []}}
)

MODEL = {
    "id": MODEL_ID,
    "schema_version": "1.1",
    "type_definitions": [
        {"type": "user"},
        {
            "type": "document",
            "relations": {"viewer": {"this": {}}},
            "metadata": {
                "relations": {
                    "viewer": {"directly_related_user_types": [{"type": "user"}]}
                }
            },
        },
    ],
}

# For a token with expires_in 3600: age guard 300 s, refresh point at 2856 s
AGE_GUARD = 300


def response(body, status=200, headers=None):
    all_headers = urllib3.response.HTTPHeaderDict({"content-type": "application/json"})
    for key, value in (headers or {}).items():
        all_headers[key] = value
    obj = urllib3.HTTPResponse(
        body.encode("utf-8"), all_headers, status, preload_content=False
    )
    return rest.RESTResponse(obj, obj.data)


def unauthorized(code=None, headers=None):
    body = json.dumps({"code": code, "message": "nope"}) if code else ""
    return UnauthorizedException(http_resp=response(body, 401, headers))


def rejected_by_code():
    return unauthorized("invalid_claims")


def rejected_streamed():
    return UnauthorizedException(http_resp=response(STREAMED_401_BODY, 401))


def rejected_with_html():
    return UnauthorizedException(
        http_resp=response(
            "<html><body><h1>401 Unauthorized</h1></body></html>",
            401,
            {"Content-Type": "text/html"},
        )
    )


def rejected_with_text():
    return UnauthorizedException(http_resp=response("Unauthorized", 401))


def rejected_by_challenge():
    return unauthorized(
        headers={"WWW-Authenticate": 'Bearer error="invalid_token", realm="fga"'}
    )


class Server:
    """
    Fake token issuer and OpenFGA API in one. The issuer hands out T1, T2 and so on,
    each with `expires_in`, and counts them in `token_requests`. API calls are
    recorded in `api_calls`. A call that carries a token in `accepts` is answered,
    and any other token gets `reject()`.

    Hooks for single tests
    - `steps` scripts the next API responses first. Each is a function of the token
      that returns a response or raises.
    - `on_api_call` runs on every API call, for example to move the clock while a
      request is in flight.
    - `fail_token` makes the issuer answer 403.
    - `gate` holds token requests until the event is set.
    """

    def __init__(self, accepts=("T1",), reject=rejected_by_code, expires_in=3600):
        self.accepts = set(accepts)
        self.reject = reject
        self.expires_in = expires_in
        self.steps = []
        self.token_requests = 0
        self.api_calls = []  # (url, token)
        self.on_api_call = None
        self.fail_token = False
        self.gate: asyncio.Event | None = None

    async def __call__(self, method, url, **kwargs):
        await asyncio.sleep(0)
        if url == TOKEN_URL:
            if self.gate is not None:
                await self.gate.wait()
            if self.fail_token:
                return response('{"reason": "no"}', 403)
            self.token_requests += 1
            return response(
                json.dumps(
                    {
                        "access_token": f"T{self.token_requests}",
                        "expires_in": self.expires_in,
                    }
                )
            )

        token = kwargs["headers"]["Authorization"].removeprefix("Bearer ")
        self.api_calls.append((url, token))
        if self.on_api_call:
            self.on_api_call()
        if self.steps:
            return self.steps.pop(0)(token)
        if token not in self.accepts:
            raise self.reject()
        return self.answer(url)

    @staticmethod
    def answer(url):
        if url == CHECK_URL:
            return response('{"allowed": true}')
        if url == BATCH_CHECK_URL:
            return response('{"result": {"a": {"allowed": true}}}')
        if url == MODEL_URL:
            return response(json.dumps({"authorization_model": MODEL}))
        if url == STREAMED_URL:
            return response('{"result": {"object": "document:1"}}')
        raise AssertionError(f"Unexpected request: {url}")

    @property
    def tokens(self):
        return [token for _, token in self.api_calls]


def configuration(max_retry=1):
    return ClientConfiguration(
        api_url=API_URL,
        store_id=STORE_ID,
        authorization_model_id=MODEL_ID,
        credentials=Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="client-id",
                client_secret="client-secret",
                api_issuer=TOKEN_URL,
                api_audience="audience",
            ),
        ),
        retry_params=RetryParams(max_retry=max_retry, min_wait_in_ms=0),
    )


def check_request():
    return ClientCheckRequest(user="user:anne", relation="viewer", object="document:1")


async def chunks(result):
    yield json.loads(result.data)


class TestTokenRejection(IsolatedAsyncioTestCase):
    async def open(self, server, max_retry=1):
        async def handler(method, url, **kwargs):
            return await server(method, url, **kwargs)

        patcher = patch.object(rest.RESTClientObject, "request", side_effect=handler)
        patcher.start()
        self.addCleanup(patcher.stop)

        async def stream_handler(method, url, **kwargs):
            return chunks(await handler(method, url, **kwargs))

        stream_patcher = patch.object(
            rest.RESTClientObject, "stream", side_effect=stream_handler
        )
        stream_patcher.start()
        self.addCleanup(stream_patcher.stop)
        client = OpenFgaClient(configuration(max_retry))
        self.addAsyncCleanup(client.close)
        self.clock = Clock()
        self.oauth2 = client._api._oauth2_client
        self.oauth2._clock = self.clock
        self.oauth2._random = lambda: 0.0
        return client

    async def prime(self, client):
        """Get the first token and let it reach the age guard"""
        await client.check(check_request())
        self.clock.advance(AGE_GUARD)

    async def test_13_every_401_past_the_age_guard_is_resent_once(self):
        for name, reject in (
            ("error code invalid_claims", rejected_by_code),
            ("error code forbidden", lambda: unauthorized("forbidden")),
            ("no body", unauthorized),
            ("no body and only a challenge", rejected_by_challenge),
            ("an HTML body", rejected_with_html),
            ("a plain-text body", rejected_with_text),
        ):
            with self.subTest(response=name):
                server = Server(accepts=("T1", "T2"), reject=reject)
                client = await self.open(server)
                await self.prime(client)
                server.accepts = {"T2"}

                response_ = await client.check(check_request())

                self.assertTrue(response_.allowed)
                self.assertEqual(server.token_requests, 2)
                self.assertEqual(server.tokens, ["T1", "T1", "T2"])
                self.assertEqual(self.oauth2._token_state.access_token, "T2")

    async def test_an_overridden_authorization_header_is_not_blamed_on_the_token(
        self,
    ):
        override = {"in": "header", "key": "Authorization", "value": "Bearer other"}
        for request_auth, recovers in ((None, True), (override, False)):
            with self.subTest(overridden=request_auth is not None):
                server = Server(accepts=("T1", "T2"))
                client = await self.open(server)
                await self.prime(client)
                server.accepts = {"T2"}

                async def call():
                    return await client._api.api_client.call_api(
                        "/stores/{store_id}/check",
                        "POST",
                        path_params={"store_id": STORE_ID},
                        header_params={"Content-Type": "application/json"},
                        body={"tuple_key": {}},
                        response_types_map={200: "CheckResponse"},
                        auth_settings=["x"],
                        _return_http_data_only=True,
                        _request_auth=request_auth,
                        _oauth2_client=self.oauth2,
                    )

                if recovers:
                    self.assertTrue((await call()).allowed)
                    self.assertEqual(server.tokens, ["T1", "T1", "T2"])
                    self.assertEqual(server.token_requests, 2)
                    self.assertEqual(self.oauth2._token_state.access_token, "T2")
                else:
                    with self.assertRaises(UnauthorizedException):
                        await call()
                    self.assertEqual(server.tokens, ["T1", "other"])
                    self.assertEqual(server.token_requests, 1)
                    self.assertEqual(self.oauth2._token_state.access_token, "T1")

    async def test_14_token_within_the_age_guard_is_kept(self):
        server = Server(accepts=())
        client = await self.open(server)
        with self.assertRaises(UnauthorizedException):
            await client.check(check_request())
        self.assertEqual(server.token_requests, 1)
        self.assertEqual(server.tokens, ["T1"])
        self.assertEqual(self.oauth2._token_state.access_token, "T1")

    async def test_14_an_html_401_within_the_age_guard_reaches_the_caller_as_a_401(
        self,
    ):
        server = Server(accepts=(), reject=rejected_with_html)
        client = await self.open(server)
        with self.assertRaises(UnauthorizedException) as raised:
            await client.check(check_request())
        self.assertIn("<html>", raised.exception.body)
        self.assertEqual(server.token_requests, 1)
        self.assertEqual(server.tokens, ["T1"])
        self.assertEqual(self.oauth2._token_state.access_token, "T1")

    async def test_15_a_kept_token_is_reused_once_the_server_accepts_it(self):
        server = Server(accepts=())
        client = await self.open(server)
        with self.assertRaises(UnauthorizedException):
            await client.check(check_request())
        self.assertEqual(self.oauth2._token_state.access_token, "T1")

        # OpenFGA's clock has now passed the iat of the token it still holds
        server.accepts = {"T1"}
        result = await client.check(check_request())

        self.assertTrue(result.allowed)
        self.assertEqual(server.token_requests, 1)
        self.assertEqual(server.tokens, ["T1", "T1"])
        self.assertEqual(self.oauth2._token_state.access_token, "T1")

    async def test_empty_body_challenge_within_the_age_guard_is_kept(self):
        server = Server(accepts=(), reject=rejected_by_challenge)
        client = await self.open(server)
        with self.assertRaises(UnauthorizedException) as raised:
            await client.check(check_request())
        self.assertIsNone(raised.exception.parsed_exception)
        self.assertEqual(server.token_requests, 1)
        self.assertEqual(server.tokens, ["T1"])
        self.assertEqual(self.oauth2._token_state.access_token, "T1")

    async def test_14_age_guard_boundary(self):
        for age, resent in ((AGE_GUARD - 0.1, False), (AGE_GUARD, True)):
            with self.subTest(age=age):
                server = Server(accepts=("T1", "T2"))
                client = await self.open(server)
                await client.check(check_request())
                self.clock.advance(age)
                server.accepts = {"T2"}
                if resent:
                    await client.check(check_request())
                    self.assertEqual(server.token_requests, 2)
                else:
                    with self.assertRaises(UnauthorizedException):
                        await client.check(check_request())
                    self.assertEqual(server.token_requests, 1)

    async def test_14_a_short_lived_token_has_a_proportionally_shorter_age_guard(
        self,
    ):
        # A token with expires_in 60 has an age guard of 15 s
        for age, resent in ((14.9, False), (15, True)):
            with self.subTest(age=age):
                server = Server(accepts=("T1", "T2"), expires_in=60)
                client = await self.open(server)
                await client.check(check_request())
                self.clock.advance(age)
                server.accepts = {"T2"}
                if resent:
                    self.assertTrue((await client.check(check_request())).allowed)
                    self.assertEqual(server.token_requests, 2)
                    self.assertEqual(server.tokens, ["T1", "T1", "T2"])
                else:
                    with self.assertRaises(UnauthorizedException):
                        await client.check(check_request())
                    self.assertEqual(server.token_requests, 1)
                    self.assertEqual(server.tokens, ["T1", "T1"])
                    self.assertEqual(self.oauth2._token_state.access_token, "T1")

    async def test_15_a_token_rejected_for_four_minutes_is_kept_until_the_server_accepts_it(
        self,
    ):
        server = Server(accepts=())
        client = await self.open(server)

        # OpenFGA's clock is 4 minutes behind the token's iat
        elapsed = 0
        for age in (0, 120, 239):
            self.clock.advance(age - elapsed)
            elapsed = age
            with self.assertRaises(UnauthorizedException):
                await client.check(check_request())
            self.assertEqual(self.oauth2._token_state.access_token, "T1")

        self.clock.advance(240 - elapsed)
        server.accepts = {"T1"}
        result = await client.check(check_request())

        self.assertTrue(result.allowed)
        self.assertEqual(server.token_requests, 1)
        self.assertEqual(server.tokens, ["T1"] * 4)
        self.assertEqual(self.oauth2._token_state.access_token, "T1")

    async def test_15_a_token_rejected_for_six_minutes_is_replaced_at_the_age_guard(
        self,
    ):
        server = Server(accepts=())
        client = await self.open(server)

        # OpenFGA's clock is 6 minutes behind the token's iat
        elapsed = 0
        for age in (0, 120, 299):
            self.clock.advance(age - elapsed)
            elapsed = age
            with self.assertRaises(UnauthorizedException):
                await client.check(check_request())
            self.assertEqual(self.oauth2._token_state.access_token, "T1")

        self.clock.advance(AGE_GUARD - elapsed)
        server.accepts = {"T2"}
        result = await client.check(check_request())

        self.assertTrue(result.allowed)
        self.assertEqual(server.token_requests, 2)
        self.assertEqual(server.tokens, ["T1"] * 4 + ["T2"])
        self.assertEqual(self.oauth2._token_state.access_token, "T2")

    async def test_13_a_second_401_goes_to_the_caller_and_the_new_token_is_kept(self):
        server = Server(accepts=())
        client = await self.open(server)
        server.steps = [lambda token: response('{"allowed": true}')]
        await self.prime(client)

        with self.assertRaises(UnauthorizedException):
            await client.check(check_request())

        self.assertEqual(server.tokens, ["T1", "T1", "T2"])
        self.assertEqual(server.token_requests, 2)
        # The new token is within its age guard, so it is kept
        self.assertEqual(self.oauth2._token_state.access_token, "T2")

    async def test_empty_body_challenge_second_rejection_goes_to_the_caller(self):
        server = Server(accepts=(), reject=rejected_by_challenge)
        client = await self.open(server)
        server.steps = [lambda token: response('{"allowed": true}')]
        await self.prime(client)

        with self.assertRaises(UnauthorizedException) as raised:
            await client.check(check_request())

        self.assertIsNone(raised.exception.parsed_exception)
        self.assertEqual(server.tokens, ["T1", "T1", "T2"])
        self.assertEqual(server.token_requests, 2)

    async def test_16_parallel_rejections_make_one_exchange(self):
        server = Server(accepts=("T1", "T2"))
        client = await self.open(server)
        await self.prime(client)
        server.accepts = {"T2"}

        results = await asyncio.gather(
            *[client.check(check_request()) for _ in range(8)]
        )

        self.assertTrue(all(r.allowed for r in results))
        self.assertEqual(server.token_requests, 2)
        self.assertEqual(self.oauth2._token_state.access_token, "T2")
        self.assertEqual(server.tokens.count("T1"), 1 + 8)
        self.assertEqual(server.tokens.count("T2"), 8)

    async def test_16_call_started_with_no_token_that_outlasts_the_age_guard(self):
        server = Server(accepts=("T2",))
        client = await self.open(server)
        # The first request takes longer than the age guard of the token it carries
        server.on_api_call = lambda: (
            self.clock.advance(AGE_GUARD + 1) if len(server.api_calls) == 1 else None
        )

        response_ = await client.check(check_request())

        self.assertTrue(response_.allowed)
        self.assertEqual(server.token_requests, 2)
        self.assertEqual(server.tokens, ["T1", "T2"])

    async def test_17_a_403_keeps_the_token(self):
        for name, body in (
            ("code forbidden", '{"code": "forbidden"}'),
            ("code invalid_claims", '{"code": "invalid_claims"}'),
            ("no body", ""),
        ):
            with self.subTest(body=name):
                server = Server()
                client = await self.open(server)
                await self.prime(client)

                def forbidden(token):
                    raise ForbiddenException(http_resp=response(body, 403))

                server.steps = [forbidden]
                with self.assertRaises(ForbiddenException):
                    await client.check(check_request())
                self.assertEqual(server.token_requests, 1)
                self.assertEqual(server.tokens, ["T1", "T1"])
                self.assertEqual(self.oauth2._token_state.access_token, "T1")

    async def test_23_resend_happens_with_no_retries(self):
        server = Server(accepts=("T1", "T2"))
        client = await self.open(server, max_retry=0)
        await self.prime(client)
        server.accepts = {"T2"}

        response_ = await client.check(check_request())

        self.assertTrue(response_.allowed)
        self.assertEqual(server.tokens, ["T1", "T1", "T2"])

    async def test_23_resend_does_not_use_the_retry_budget(self):
        server = Server(accepts=("T1", "T2"))
        client = await self.open(server, max_retry=1)
        await self.prime(client)

        def rate_limited(token):
            raise RateLimitExceededError(http_resp=response("{}", 429))

        def reject(token):
            raise rejected_by_code()

        server.steps = [
            rate_limited,
            reject,
            rate_limited,
            lambda token: response('{"allowed": true}'),
        ]
        response_ = await client.check(check_request())

        self.assertTrue(response_.allowed)
        # Each send has its own retry: 429 then 401, and after the resend 429 then OK
        self.assertEqual(server.tokens[1:], ["T1", "T1", "T2", "T2"])

    async def test_failed_exchange_on_resend_raises_the_authentication_error(self):
        server = Server(accepts=("T1",))
        client = await self.open(server)
        await self.prime(client)
        server.accepts = set()
        server.fail_token = True

        with self.assertRaises(AuthenticationError):
            await client.check(check_request())
        self.assertEqual(server.tokens, ["T1", "T1"])

    async def test_33_clock_set_back_discards_the_token(self):
        server = Server(accepts=("T2",))
        client = await self.open(server)
        server.steps = [lambda token: response('{"allowed": true}')]
        await client.check(check_request())
        self.clock.advance(-5)

        response_ = await client.check(check_request())

        self.assertTrue(response_.allowed)
        self.assertEqual(server.token_requests, 2)
        self.assertEqual(server.tokens, ["T1", "T1", "T2"])

    async def test_30_a_streamed_401_follows_the_same_rules(self):
        request = ClientListObjectsRequest(
            user="user:anne", relation="viewer", type="document"
        )

        with self.subTest(case="at the age guard"):
            server = Server(accepts=("T1", "T2"), reject=rejected_streamed)
            client = await self.open(server)
            await self.prime(client)
            server.accepts = {"T2"}

            results = [r.object async for r in client.streamed_list_objects(request)]

            self.assertEqual(results, ["document:1"])
            self.assertEqual(server.token_requests, 2)
            self.assertEqual(server.tokens, ["T1", "T1", "T2"])
            self.assertEqual(self.oauth2._token_state.access_token, "T2")

        with self.subTest(case="within the age guard"):
            server = Server(accepts=("T2",), reject=rejected_streamed)
            client = await self.open(server)
            server.steps = [lambda token: response('{"allowed": true}')]
            await client.check(check_request())

            with self.assertRaises(UnauthorizedException):
                async for _ in client.streamed_list_objects(request):
                    pass

            self.assertEqual(server.token_requests, 1)
            self.assertEqual(server.tokens, ["T1", "T1"])
            self.assertEqual(self.oauth2._token_state.access_token, "T1")

    async def test_30_a_streamed_401_with_an_html_body_is_resent(self):
        request = ClientListObjectsRequest(
            user="user:anne", relation="viewer", type="document"
        )

        server = Server(accepts=("T1", "T2"), reject=rejected_with_html)
        client = await self.open(server)
        await self.prime(client)
        server.accepts = {"T2"}

        results = [r.object async for r in client.streamed_list_objects(request)]

        self.assertEqual(results, ["document:1"])
        self.assertEqual(server.token_requests, 2)
        self.assertEqual(server.tokens, ["T1", "T1", "T2"])
        self.assertEqual(self.oauth2._token_state.access_token, "T2")

    async def test_31_execute_api_request_resends_once_on_a_401(self):
        for max_retry in (1, 0):
            with self.subTest(max_retry=max_retry):
                server = Server(accepts=("T1", "T2"))
                client = await self.open(server, max_retry=max_retry)
                await self.prime(client)
                server.accepts = {"T2"}

                raw = await client.execute_api_request(
                    operation_name="CustomCheck",
                    method="POST",
                    path="/stores/{store_id}/check",
                    path_params={"store_id": STORE_ID},
                    body={"tuple_key": {}},
                )

                self.assertEqual(raw.status, 200)
                self.assertEqual(server.token_requests, 2)
                self.assertEqual(server.tokens, ["T1", "T1", "T2"])
                self.assertEqual(self.oauth2._token_state.access_token, "T2")

    async def test_32_execute_streamed_api_request_resends_once_on_a_401(self):
        def streamed(client):
            return client.execute_streamed_api_request(
                operation_name="CustomStreamedListObjects",
                method="POST",
                path="/stores/{store_id}/streamed-list-objects",
                path_params={"store_id": STORE_ID},
                body={},
            )

        with self.subTest(case="at the age guard"):
            server = Server(accepts=("T1", "T2"), reject=rejected_streamed)
            client = await self.open(server)
            await self.prime(client)
            server.accepts = {"T2"}

            results = [chunk async for chunk in streamed(client)]

            self.assertEqual(results, [{"result": {"object": "document:1"}}])
            self.assertEqual(server.token_requests, 2)
            self.assertEqual(server.tokens, ["T1", "T1", "T2"])
            self.assertEqual(self.oauth2._token_state.access_token, "T2")

        with self.subTest(case="within the age guard"):
            server = Server(accepts=("T2",), reject=rejected_streamed)
            client = await self.open(server)
            server.steps = [lambda token: response('{"allowed": true}')]
            await client.check(check_request())

            with self.assertRaises(UnauthorizedException):
                async for _ in streamed(client):
                    pass

            self.assertEqual(server.token_requests, 1)
            self.assertEqual(server.tokens, ["T1", "T1"])
            self.assertEqual(self.oauth2._token_state.access_token, "T1")

    async def test_resend_count_continues_across_the_resend(self):
        def rate_limited(token):
            raise RateLimitExceededError(http_resp=response("{}", 429))

        def server_error(token):
            raise ServiceException(http_resp=response('{"code": "x"}', 500))

        def reject(token):
            raise rejected_by_code()

        def allowed(token):
            return response('{"allowed": true}')

        for name, steps in {
            "retry before the resend": [rate_limited, reject, allowed],
            "retries before and after the resend": [
                server_error,
                reject,
                server_error,
                allowed,
            ],
        }.items():
            with self.subTest(case=name):
                server = Server(accepts=("T1", "T2"))
                client = await self.open(server)
                await self.prime(client)
                server.steps = list(steps)
                seen = []
                with patch.object(
                    TelemetryMetrics,
                    "request",
                    side_effect=lambda **kwargs: seen.append(
                        kwargs["attributes"].get(
                            TelemetryAttributes.http_request_resend_count
                        )
                    ),
                ):
                    await client.check(check_request())

                self.assertEqual(seen, list(range(len(steps))))

    async def test_a_network_error_attempt_carries_no_stale_response_attributes(self):
        def reject(token):
            raise rejected_by_code()

        def network_error(token):
            raise aiohttp.ClientConnectionError("down")

        def allowed(token):
            return response('{"allowed": true}')

        server = Server(accepts=("T1", "T2"))
        client = await self.open(server)
        await self.prime(client)
        server.steps = [reject, network_error, allowed]
        seen = []
        with patch.object(
            TelemetryMetrics,
            "request",
            side_effect=lambda **kwargs: seen.append(
                kwargs["attributes"].get(TelemetryAttributes.http_response_status_code)
            ),
        ):
            await client.check(check_request())

        self.assertEqual(seen, [401, None, 200])

    async def test_closing_the_api_cancels_a_held_background_refresh(self):
        server = Server()
        client = await self.open(server)
        await self.prime(client)
        self.clock.advance(2856 - AGE_GUARD)
        server.gate = asyncio.Event()
        reported = []
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, context: reported.append(context))
        self.addCleanup(loop.set_exception_handler, None)

        # The call is served by the held token while the refresh waits on the gate
        await client.check(check_request())
        for _ in range(10):
            await asyncio.sleep(0)
        task = self.oauth2._exchange
        self.assertIsNotNone(task)
        self.assertFalse(task.done())

        await client._api.close()

        self.assertTrue(task.cancelled())
        self.assertIsNone(self.oauth2._exchange)
        del task
        gc.collect()
        self.assertEqual(reported, [])

    async def test_model_cache_read_recovers_from_a_rejected_token(self):
        server = Server(accepts=("T1", "T2"))
        client = await self.open(server)
        await self.prime(client)
        server.accepts = {"T2"}

        response_ = await client.batch_check(
            ClientBatchCheckRequest(
                checks=[
                    ClientBatchCheckItem(
                        user="user:anne",
                        relation="viewer",
                        object="document:1",
                        correlation_id="a",
                    )
                ]
            ),
            options={"merge_equivalent_checks": True},
        )

        self.assertEqual(len(response_.result), 1)
        self.assertEqual(server.token_requests, 2)
        model_reads = [t for url, t in server.api_calls if url == MODEL_URL]
        self.assertEqual(model_reads, ["T1", "T2"])


class TestSentToken(IsolatedAsyncioTestCase):
    """update_params_for_auth reports the access token only if it is the one sent"""

    class FakeOAuth2:
        async def get_access_token(self, client):
            return "T1"

    async def test_reports_the_access_token_it_sent(self):
        async with ApiClient(configuration()) as api_client:
            headers = {}
            used = await api_client.update_params_for_auth(
                headers, [], None, oauth2_client=self.FakeOAuth2()
            )
        self.assertEqual(used, "T1")
        self.assertEqual(headers["Authorization"], "Bearer T1")

    async def test_reports_nothing_when_request_auth_overrides_the_header(self):
        override = {"in": "header", "key": "Authorization", "value": "Bearer other"}
        async with ApiClient(configuration()) as api_client:
            headers = {}
            used = await api_client.update_params_for_auth(
                headers,
                [],
                ["custom"],
                request_auth=override,
                oauth2_client=self.FakeOAuth2(),
            )
        self.assertIsNone(used)
        self.assertEqual(headers["Authorization"], "Bearer other")

    async def test_reports_nothing_when_a_lowercase_header_overrides_the_token(self):
        override = {"in": "header", "key": "authorization", "value": "Bearer other"}
        async with ApiClient(configuration()) as api_client:
            headers = {}
            used = await api_client.update_params_for_auth(
                headers,
                [],
                ["custom"],
                request_auth=override,
                oauth2_client=self.FakeOAuth2(),
            )
        self.assertIsNone(used)
