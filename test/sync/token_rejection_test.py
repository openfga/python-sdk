"""
On a 401 from the OpenFGA API, the SDK discards the token, gets a new one and resends
the request once (RFC scenarios 13 to 17, 23 and 30 to 33).

Tests named test_<n>_... check RFC test scenario <n> from
https://github.com/openfga/rfcs/blob/main/20261124-sdk-preemptive-token-refresh.md#test-scenarios
"""

import json
import threading

from unittest import TestCase
from unittest.mock import patch

import urllib3

from openfga_sdk.client import ClientConfiguration
from openfga_sdk.client.models.batch_check_item import ClientBatchCheckItem
from openfga_sdk.client.models.batch_check_request import ClientBatchCheckRequest
from openfga_sdk.client.models.check_request import ClientCheckRequest
from openfga_sdk.client.models.list_objects_request import ClientListObjectsRequest
from openfga_sdk.configuration import RetryParams
from openfga_sdk.credentials import CredentialConfiguration, Credentials
from openfga_sdk.exceptions import (
    AuthenticationError,
    ForbiddenException,
    ServiceException,
    UnauthorizedException,
)
from openfga_sdk.sync import rest
from openfga_sdk.sync.api_client import ApiClient
from openfga_sdk.sync.client.client import OpenFgaClient
from openfga_sdk.telemetry.attributes import TelemetryAttributes
from openfga_sdk.telemetry.metrics import TelemetryMetrics
from test.client.batch_check_merge_test import (
    API_URL,
    MODEL,
    MODEL_ID,
    MODELS_URL,
    STORE_ID,
    TOKEN_URL,
)
from test.sync.oauth2_test import WAIT, FakeClock, join_all, run_in_threads


CHECK_URL = f"{API_URL}/stores/{STORE_ID}/check"
STREAMED_URL = f"{API_URL}/stores/{STORE_ID}/streamed-list-objects"
# For a token with expires_in 3600: age guard 300 s, refresh point at 2856 s
AGE_GUARD = 300

INVALID_CLAIMS = json.dumps({"code": "invalid_claims", "message": "invalid claims"})
STREAMED_401_BODY = json.dumps(
    {"error": {"code": 16, "message": "invalid claims", "details": []}}
)
BEARER_INVALID_TOKEN = 'Bearer error="invalid_token", error_description="expired"'


def response(body, status=200, headers=None):
    all_headers = urllib3.response.HTTPHeaderDict(
        {"content-type": "application/json", **(headers or {})}
    )
    obj = urllib3.HTTPResponse(
        body.encode("utf-8"), all_headers, status, preload_content=False
    )
    return rest.RESTResponse(obj, obj.data)


def unauthorized(body=INVALID_CLAIMS, www_authenticate=None):
    headers = {"WWW-Authenticate": www_authenticate} if www_authenticate else None
    return UnauthorizedException(http_resp=response(body, 401, headers))


def rejected_by_code():
    return unauthorized(INVALID_CLAIMS)


def rejected_streamed():
    return unauthorized(STREAMED_401_BODY)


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
    return unauthorized("", www_authenticate=BEARER_INVALID_TOKEN)


def forbidden(body='{"code": "forbidden"}'):
    return ForbiddenException(http_resp=response(body, 403))


def server_error():
    return ServiceException(http_resp=response('{"code": "internal_error"}', 500))


class Server:
    """
    Fake token issuer and OpenFGA API in one. The issuer hands out T1, T2 and so on,
    each with `expires_in`, and counts them in `token_requests`.
    `token_endpoint_down` makes it answer 403 instead.

    Each API call records its token in `api_tokens` and is decided by
    `verdict(token, number)`, where `number` counts the API calls so far. The verdict
    returns an exception to raise, or None to answer the call. `model_reads` counts
    authorization model reads, and `batch_checks` records the token of each
    BatchCheck call.
    """

    def __init__(self, verdict=None, expires_in=3600):
        self.expires_in = expires_in
        self.verdict = verdict or (lambda token, number: None)
        self.token_endpoint_down = False
        self.token_requests = 0
        self.issued = 0
        self.api_tokens = []
        self.model_reads = 0
        self.batch_checks = []
        self._lock = threading.Lock()

    def __call__(self, method, url, **kwargs):
        if url == TOKEN_URL:
            with self._lock:
                self.token_requests += 1
                self.issued += 1
                number = self.issued
            if self.token_endpoint_down:
                return response('{"reason": "Unauthorized"}', 403)
            return response(
                json.dumps(
                    {"access_token": f"T{number}", "expires_in": self.expires_in}
                )
            )

        token = kwargs["headers"]["Authorization"].removeprefix("Bearer ")
        with self._lock:
            self.api_tokens.append(token)
            number = len(self.api_tokens)
        error = self.verdict(token, number)
        if error is not None:
            raise error

        if url == CHECK_URL:
            return response('{"allowed": true}')
        if url == STREAMED_URL:
            return response('{"result": {"object": "document:1"}}')
        if url.startswith(MODELS_URL):
            with self._lock:
                self.model_reads += 1
            return response(json.dumps({"authorization_model": MODEL}))
        if url.endswith("/batch-check"):
            body = kwargs["body"]
            with self._lock:
                self.batch_checks.append(token)
            return response(
                json.dumps(
                    {
                        "result": {
                            c["correlation_id"]: {"allowed": True}
                            for c in body["checks"]
                        }
                    }
                )
            )
        raise AssertionError(f"Unexpected request: {method} {url}")


def configuration(max_retry=0):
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
        retry_params=RetryParams(max_retry=max_retry, min_wait_in_ms=1),
    )


def check_request():
    return ClientCheckRequest(user="user:anne", relation="viewer", object="document:1")


class TokenRejectionTestCase(TestCase):
    def setUp(self):
        patcher = patch.object(rest.RESTClientObject, "request")
        self.request = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(rest.RESTClientObject, "stream")
        self.stream = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def open(self, server, max_retry=0, age=AGE_GUARD):
        """
        A client whose first call has got token T1 at t=0, with the clock then moved
        to `age` seconds. `age=None` leaves the client without a token.
        """
        self.request.side_effect = server
        self.stream.side_effect = lambda *args, **kwargs: iter(
            [json.loads(server(*args, **kwargs).data)]
        )
        client = OpenFgaClient(configuration(max_retry))
        self.addCleanup(client.close)
        self.oauth2 = client._api._oauth2_client
        self.clock = self.oauth2._clock = FakeClock()
        self.oauth2._random = lambda: 0.0
        if age is not None:
            client.check(check_request())
            self.clock.set(age)
            server.api_tokens.clear()
            server.token_requests = 0
        return client

    def token(self):
        state = self.oauth2._token_state
        return state.access_token if state else None


def rejecting(token_name, error, from_number=1):
    return lambda token, number: (
        error() if token == token_name and number >= from_number else None
    )


class TestRejectedToken(TokenRejectionTestCase):
    def test_13_every_401_past_the_age_guard_is_resent_once(self):
        responses = {
            "error code invalid_claims": rejected_by_code,
            "error code forbidden": lambda: unauthorized('{"code": "forbidden"}'),
            "no body": lambda: unauthorized(""),
            "no body and only a challenge": rejected_by_challenge,
            "an HTML body": rejected_with_html,
            "a plain-text body": rejected_with_text,
        }
        for name, error in responses.items():
            with self.subTest(response=name):
                server = Server()
                client = self.open(server)
                server.verdict = rejecting("T1", error)

                result = client.check(check_request())

                self.assertTrue(result.allowed)
                self.assertEqual(server.token_requests, 1)
                self.assertEqual(server.api_tokens, ["T1", "T2"])
                self.assertEqual(self.token(), "T2")

    def test_an_overridden_authorization_header_is_not_blamed_on_the_token(self):
        server = Server()
        client = self.open(server)
        api_client = client._api.api_client
        override = {"in": "header", "key": "Authorization", "value": "Bearer other"}

        for request_auth, expected in [(None, "T1"), (override, None)]:
            headers = {}
            used = api_client.update_params_for_auth(
                headers,
                [],
                ["x"],
                request_auth=request_auth,
                oauth2_client=self.oauth2,
            )
            self.assertEqual(used, expected)
        self.assertEqual(headers["Authorization"], "Bearer other")

    def test_14_a_young_token_is_kept_and_the_401_goes_to_the_caller(self):
        server = Server()
        client = self.open(server, age=10)
        server.verdict = rejecting("T1", rejected_by_code)

        with self.assertRaises(UnauthorizedException):
            client.check(check_request())

        self.assertEqual(server.api_tokens, ["T1"])
        self.assertEqual(server.token_requests, 0)
        self.assertEqual(self.token(), "T1")

    def test_14_an_html_401_within_the_age_guard_reaches_the_caller_as_a_401(self):
        server = Server()
        client = self.open(server, age=10)
        server.verdict = rejecting("T1", rejected_with_html)

        with self.assertRaises(UnauthorizedException) as raised:
            client.check(check_request())

        self.assertIn("<html>", raised.exception.body)
        self.assertEqual(server.api_tokens, ["T1"])
        self.assertEqual(server.token_requests, 0)
        self.assertEqual(self.token(), "T1")

    def test_15_a_kept_token_is_reused_once_the_server_accepts_it(self):
        server = Server()
        client = self.open(server, age=10)
        server.verdict = rejecting("T1", rejected_by_code)
        with self.assertRaises(UnauthorizedException):
            client.check(check_request())
        self.assertEqual(self.token(), "T1")

        # OpenFGA's clock has now passed the iat of the token it still holds
        server.verdict = lambda token, number: None
        result = client.check(check_request())

        self.assertTrue(result.allowed)
        self.assertEqual(server.token_requests, 0)
        self.assertEqual(server.api_tokens, ["T1", "T1"])
        self.assertEqual(self.token(), "T1")

    def test_14_a_token_a_call_just_fetched_is_kept_too(self):
        server = Server(rejecting("T1", rejected_by_code))
        client = self.open(server, age=None)

        with self.assertRaises(UnauthorizedException):
            client.check(check_request())

        self.assertEqual(server.api_tokens, ["T1"])
        self.assertEqual(server.token_requests, 1)
        self.assertEqual(self.token(), "T1")

    def test_empty_body_challenge_within_the_age_guard_is_kept(self):
        server = Server()
        client = self.open(server, age=10)
        server.verdict = rejecting("T1", rejected_by_challenge)

        with self.assertRaises(UnauthorizedException) as raised:
            client.check(check_request())

        self.assertIsNone(raised.exception.parsed_exception)
        self.assertEqual(server.api_tokens, ["T1"])
        self.assertEqual(server.token_requests, 0)
        self.assertEqual(self.token(), "T1")

    def test_14_the_age_guard_boundary(self):
        for age, resent in [(AGE_GUARD - 0.001, False), (AGE_GUARD, True)]:
            with self.subTest(age=age):
                server = Server()
                client = self.open(server, age=age)
                server.verdict = rejecting("T1", rejected_by_code)

                if resent:
                    self.assertTrue(client.check(check_request()).allowed)
                    self.assertEqual(server.api_tokens, ["T1", "T2"])
                else:
                    with self.assertRaises(UnauthorizedException):
                        client.check(check_request())
                    self.assertEqual(server.api_tokens, ["T1"])

    def test_14_a_short_lived_token_has_a_proportionally_shorter_age_guard(self):
        # A token with expires_in 60 has an age guard of 15 s
        for age, resent in [(14.9, False), (15, True)]:
            with self.subTest(age=age):
                server = Server(expires_in=60)
                client = self.open(server, age=age)
                server.verdict = rejecting("T1", rejected_by_code)

                if resent:
                    self.assertTrue(client.check(check_request()).allowed)
                    self.assertEqual(server.token_requests, 1)
                    self.assertEqual(server.api_tokens, ["T1", "T2"])
                else:
                    with self.assertRaises(UnauthorizedException):
                        client.check(check_request())
                    self.assertEqual(server.token_requests, 0)
                    self.assertEqual(server.api_tokens, ["T1"])
                    self.assertEqual(self.token(), "T1")

    def test_15_a_token_rejected_for_four_minutes_is_kept_until_the_server_accepts_it(
        self,
    ):
        server = Server()
        client = self.open(server, age=0)
        server.verdict = rejecting("T1", rejected_by_code)

        # OpenFGA's clock is 4 minutes behind the token's iat
        for age in (0, 120, 239):
            self.clock.set(age)
            with self.assertRaises(UnauthorizedException):
                client.check(check_request())
            self.assertEqual(self.token(), "T1")

        self.clock.set(240)
        server.verdict = lambda token, number: None
        result = client.check(check_request())

        self.assertTrue(result.allowed)
        self.assertEqual(server.token_requests, 0)
        self.assertEqual(server.api_tokens, ["T1"] * 4)
        self.assertEqual(self.token(), "T1")

    def test_15_a_token_rejected_for_six_minutes_is_replaced_at_the_age_guard(self):
        server = Server()
        client = self.open(server, age=0)
        server.verdict = rejecting("T1", rejected_by_code)

        # OpenFGA's clock is 6 minutes behind the token's iat
        for age in (0, 120, 299):
            self.clock.set(age)
            with self.assertRaises(UnauthorizedException):
                client.check(check_request())
            self.assertEqual(self.token(), "T1")

        self.clock.set(AGE_GUARD)
        result = client.check(check_request())

        self.assertTrue(result.allowed)
        self.assertEqual(server.token_requests, 1)
        self.assertEqual(server.api_tokens, ["T1"] * 4 + ["T2"])
        self.assertEqual(self.token(), "T2")

    def test_13_a_second_401_goes_to_the_caller_and_the_new_token_is_kept(self):
        server = Server()
        client = self.open(server)
        server.verdict = lambda token, number: rejected_by_code()

        with self.assertRaises(UnauthorizedException):
            client.check(check_request())

        self.assertEqual(server.api_tokens, ["T1", "T2"])  # nothing sent a third time
        self.assertEqual(server.token_requests, 1)
        self.assertEqual(self.token(), "T2")

    def test_empty_body_challenge_second_rejection_goes_to_the_caller(self):
        server = Server()
        client = self.open(server)
        server.verdict = lambda token, number: rejected_by_challenge()

        with self.assertRaises(UnauthorizedException) as raised:
            client.check(check_request())

        self.assertIsNone(raised.exception.parsed_exception)
        self.assertEqual(server.api_tokens, ["T1", "T2"])
        self.assertEqual(server.token_requests, 1)
        self.assertEqual(self.token(), "T2")

    def test_16_parallel_rejections_cause_one_exchange(self):
        barrier = threading.Barrier(4)
        server = Server()
        client = self.open(server)

        def verdict(token, number):
            if token == "T1":
                barrier.wait(WAIT)
                return rejected_by_code()
            return None

        server.verdict = verdict
        threads, results, errors = run_in_threads(
            4, lambda _: client.check(check_request()).allowed
        )
        join_all(threads)

        self.assertEqual(errors, [])
        self.assertEqual(results, [True] * 4)
        self.assertEqual(server.token_requests, 1)
        self.assertEqual(self.token(), "T2")
        self.assertEqual(sorted(server.api_tokens), ["T1"] * 4 + ["T2"] * 4)

    def test_16_a_rejection_after_the_guard_does_not_reuse_the_token_just_fetched(self):
        server = Server()
        client = self.open(server, age=None)

        def slow_rejection(token, number):
            if token == "T1":
                self.clock.set(
                    AGE_GUARD
                )  # the request took long enough to age the token
                return rejected_by_code()
            return None

        server.verdict = slow_rejection

        self.assertTrue(client.check(check_request()).allowed)

        self.assertEqual(server.token_requests, 2)
        self.assertEqual(server.api_tokens, ["T1", "T2"])

    def test_17_a_403_keeps_the_token(self):
        errors = {
            "code forbidden": forbidden,
            "code invalid_claims": lambda: forbidden('{"code": "invalid_claims"}'),
            "no body": lambda: forbidden(""),
        }
        for name, error in errors.items():
            with self.subTest(body=name):
                server = Server()
                client = self.open(server)
                server.verdict = rejecting("T1", error)

                with self.assertRaises(ForbiddenException):
                    client.check(check_request())

                self.assertEqual(server.api_tokens, ["T1"])
                self.assertEqual(server.token_requests, 0)
                self.assertEqual(self.token(), "T1")

    def test_a_failed_exchange_for_the_new_token_raises_the_authentication_error(self):
        server = Server()
        client = self.open(server)
        server.verdict = rejecting("T1", rejected_by_code)
        server.token_endpoint_down = True

        with self.assertRaises(AuthenticationError):
            client.check(check_request())

        self.assertEqual(server.api_tokens, ["T1"])
        self.assertIsNone(self.token())

    def test_23_the_resend_happens_without_retries_and_keeps_both_budgets(self):
        for max_retry, plan, expected in [
            (0, {1: rejected_by_code}, [0, 1]),
            (1, {1: server_error, 2: rejected_by_code, 3: server_error}, [0, 1, 2, 3]),
        ]:
            with self.subTest(max_retry=max_retry):
                server = Server()
                client = self.open(server, max_retry=max_retry)
                counts = []

                def record(attributes=None, **_):
                    counts.append(
                        attributes[TelemetryAttributes.http_request_resend_count]
                    )

                def verdict(token, number):
                    return plan[number]() if number in plan else None

                server.verdict = verdict
                with patch.object(TelemetryMetrics, "request", side_effect=record):
                    self.assertTrue(client.check(check_request()).allowed)

                self.assertEqual(counts, expected)
                self.assertEqual(server.api_tokens[-1], "T2")
                self.assertEqual(server.token_requests, 1)

    def test_a_network_error_attempt_carries_no_stale_response_attributes(self):
        plan = {
            1: rejected_by_code,
            2: lambda: urllib3.exceptions.ProtocolError("down"),
        }
        server = Server()
        client = self.open(server, max_retry=1)
        statuses = []

        def record(attributes=None, **_):
            statuses.append(
                attributes.get(TelemetryAttributes.http_response_status_code)
            )

        server.verdict = (
            lambda token, number: plan[number]() if number in plan else None
        )
        with patch.object(TelemetryMetrics, "request", side_effect=record):
            self.assertTrue(client.check(check_request()).allowed)

        self.assertEqual(statuses, [401, None, 200])

    def test_33_a_clock_set_back_still_discards_the_token(self):
        server = Server()
        client = self.open(server, age=0)
        self.clock.set(-500)
        server.verdict = rejecting("T1", rejected_by_code)

        self.assertTrue(client.check(check_request()).allowed)

        self.assertEqual(server.api_tokens, ["T1", "T2"])

    def test_30_a_streamed_401_follows_the_same_rules(self):
        request = ClientListObjectsRequest(
            user="user:anne", relation="viewer", type="document"
        )

        with self.subTest(case="at the age guard"):
            server = Server()
            client = self.open(server)
            server.verdict = rejecting("T1", rejected_streamed)

            results = [r.object for r in client.streamed_list_objects(request)]

            self.assertEqual(results, ["document:1"])
            self.assertEqual(server.token_requests, 1)
            self.assertEqual(server.api_tokens, ["T1", "T2"])
            self.assertEqual(self.token(), "T2")

        with self.subTest(case="within the age guard"):
            server = Server()
            client = self.open(server, age=10)
            server.verdict = rejecting("T1", rejected_streamed)

            with self.assertRaises(UnauthorizedException):
                list(client.streamed_list_objects(request))

            self.assertEqual(server.token_requests, 0)
            self.assertEqual(server.api_tokens, ["T1"])
            self.assertEqual(self.token(), "T1")

    def test_30_a_streamed_401_with_an_html_body_is_resent(self):
        request = ClientListObjectsRequest(
            user="user:anne", relation="viewer", type="document"
        )

        server = Server()
        client = self.open(server)
        server.verdict = rejecting("T1", rejected_with_html)

        results = [r.object for r in client.streamed_list_objects(request)]

        self.assertEqual(results, ["document:1"])
        self.assertEqual(server.token_requests, 1)
        self.assertEqual(server.api_tokens, ["T1", "T2"])
        self.assertEqual(self.token(), "T2")

    def test_31_execute_api_request_resends_once_on_a_401(self):
        for max_retry in (1, 0):
            with self.subTest(max_retry=max_retry):
                server = Server()
                client = self.open(server, max_retry=max_retry)
                server.verdict = rejecting("T1", rejected_by_code)

                raw = client.execute_api_request(
                    operation_name="CustomCheck",
                    method="POST",
                    path="/stores/{store_id}/check",
                    path_params={"store_id": STORE_ID},
                    body={"tuple_key": {}},
                )

                self.assertEqual(raw.status, 200)
                self.assertEqual(server.token_requests, 1)
                self.assertEqual(server.api_tokens, ["T1", "T2"])
                self.assertEqual(self.token(), "T2")

    def test_32_execute_streamed_api_request_resends_once_on_a_401(self):
        def streamed(client):
            return client.execute_streamed_api_request(
                operation_name="CustomStreamedListObjects",
                method="POST",
                path="/stores/{store_id}/streamed-list-objects",
                path_params={"store_id": STORE_ID},
                body={},
            )

        with self.subTest(case="at the age guard"):
            server = Server()
            client = self.open(server)
            server.verdict = rejecting("T1", rejected_streamed)

            results = list(streamed(client))

            self.assertEqual(results, [{"result": {"object": "document:1"}}])
            self.assertEqual(server.token_requests, 1)
            self.assertEqual(server.api_tokens, ["T1", "T2"])
            self.assertEqual(self.token(), "T2")

        with self.subTest(case="within the age guard"):
            server = Server()
            client = self.open(server, age=10)
            server.verdict = rejecting("T1", rejected_streamed)

            with self.assertRaises(UnauthorizedException):
                list(streamed(client))

            self.assertEqual(server.token_requests, 0)
            self.assertEqual(server.api_tokens, ["T1"])
            self.assertEqual(self.token(), "T1")

    def test_a_rejected_model_read_recovers_through_the_model_cache(self):
        server = Server()
        client = self.open(server, age=None)
        items = [
            ClientBatchCheckItem(
                user="user:anne",
                relation="viewer",
                object="document:1",
                correlation_id=name,
            )
            for name in "ab"
        ]
        client.batch_check(ClientBatchCheckRequest(checks=items))  # T1 at t=0
        self.clock.set(AGE_GUARD)
        server.api_tokens.clear()
        # The model read is the next request to reach the server
        server.verdict = rejecting("T1", rejected_by_code)

        result = client.batch_check(
            ClientBatchCheckRequest(checks=items),
            options={"merge_equivalent_checks": True},
        )

        self.assertEqual(len(result.result), 2)
        self.assertEqual(server.model_reads, 1)
        self.assertEqual(server.api_tokens, ["T1", "T2", "T2"])
        self.assertEqual(server.token_requests, 2)


class TestSentToken(TestCase):
    """update_params_for_auth reports the access token only if it is the one sent"""

    class FakeOAuth2:
        def get_access_token(self, client):
            return "T1"

    def test_reports_the_access_token_it_sent(self):
        with ApiClient(configuration()) as api_client:
            headers = {}
            used = api_client.update_params_for_auth(
                headers, [], None, oauth2_client=self.FakeOAuth2()
            )
        self.assertEqual(used, "T1")
        self.assertEqual(headers["Authorization"], "Bearer T1")

    def test_reports_nothing_when_request_auth_overrides_the_header(self):
        override = {"in": "header", "key": "Authorization", "value": "Bearer other"}
        with ApiClient(configuration()) as api_client:
            headers = {}
            used = api_client.update_params_for_auth(
                headers,
                [],
                ["custom"],
                request_auth=override,
                oauth2_client=self.FakeOAuth2(),
            )
        self.assertIsNone(used)
        self.assertEqual(headers["Authorization"], "Bearer other")

    def test_reports_nothing_when_a_lowercase_header_overrides_the_token(self):
        override = {"in": "header", "key": "authorization", "value": "Bearer other"}
        with ApiClient(configuration()) as api_client:
            headers = {}
            used = api_client.update_params_for_auth(
                headers,
                [],
                ["custom"],
                request_auth=override,
                oauth2_client=self.FakeOAuth2(),
            )
        self.assertIsNone(used)
