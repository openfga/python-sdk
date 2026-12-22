from openfga_sdk.exceptions import ApiException, RateLimitExceededError


class _Response:
    status = 429
    reason = "Too Many Requests"
    data = b"{}"

    def __init__(self, headers):
        self._headers = headers

    def getheaders(self):
        return self._headers


def test_api_exception_keeps_the_response_headers_the_server_sends():
    exc = RateLimitExceededError(
        http_resp=_Response(
            {
                "X-RateLimit-Limit": "100",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "1700000000",
                "Fga-Request-Id": "req-1",
                "Fga-Query-Duration-Ms": "12",
                "Openfga-Authorization-Model-Id": "01H0GVCS1HCQM6SJRJ4A026FZ9",
                "Retry-After": "5",
            }
        )
    )

    assert exc.header == {
        "x-ratelimit-limit": "100",
        "x-ratelimit-remaining": "0",
        "x-ratelimit-reset": "1700000000",
        "fga-request-id": "req-1",
        "fga-query-duration-ms": "12",
        "openfga-authorization-model-id": "01H0GVCS1HCQM6SJRJ4A026FZ9",
        "retry-after": "5",
    }


def test_api_exception_header_has_every_kept_name_when_the_server_omits_it():
    exc = ApiException(http_resp=_Response({"Fga-Request-Id": "req-1"}))

    assert exc.header["fga-request-id"] == "req-1"
    assert exc.header["x-ratelimit-remaining"] is None
    assert exc.header["openfga-authorization-model-id"] is None
