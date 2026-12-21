import json

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import urllib3

from openfga_sdk._version import USER_AGENT
from openfga_sdk.credentials import CredentialConfiguration, Credentials
from openfga_sdk.exceptions import AuthenticationError
from openfga_sdk.oauth2_common import (
    REJECTED_TOKEN_CODES,
    _TokenState,
    backed_off,
    build_token_request,
    deferred_until_expiry,
    is_token_rejected,
    new_token_state,
    parse_token_response,
    retry_inside_cutoff,
    utc_now,
)


T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def sec(n):
    return timedelta(seconds=n)


def make_state(expires_in=3600, received_at=T0, ratio=0.8, rand=lambda: 0.0):
    return new_token_state("tok", expires_in, received_at, ratio, rand)


def test_utc_now_is_aware():
    assert utc_now().tzinfo is not None


@pytest.mark.parametrize(
    ("expires_in", "buffer", "usable", "guard"),
    [
        (3600, 30, 3570, 300),
        (86400, 30, 86370, 300),
        (300, 30, 270, 135),
        (60, 30, 30, 15),
        (20, 10, 10, 5),
        (5, 2.5, 2.5, 1.25),
    ],
)
def test_buffer_usable_and_age_guard(expires_in, buffer, usable, guard):
    state = make_state(expires_in)
    assert expires_in - buffer == usable
    assert state.expires_at == T0 + sec(usable)
    assert state.age_guard == sec(guard)
    assert state.access_token == "tok"
    assert state.received_at == T0
    assert state.is_retry is False


def test_3_buffer_usable_lifetime_and_age_guard_by_lifetime():
    for expires_in, buffer, usable, guard in [
        (3600, 30, 3570, 300),
        (60, 30, 30, 15),
        (20, 10, 10, 5),
    ]:
        state = make_state(expires_in)
        assert state.expires_at - state.received_at == sec(usable)
        assert sec(expires_in) - sec(buffer) == sec(usable)
        assert state.age_guard == sec(guard)


def test_expires_at_uses_given_received_at():
    received = T0 + sec(1234)
    state = make_state(3600, received_at=received)
    assert state.expires_at == received + sec(3570)


def test_26_short_lived_token_exact_arithmetic():
    received = T0 + sec(10.4)
    state = make_state(5, received_at=received, ratio=0.8, rand=lambda: 0.0)
    assert sec(5) / 2 == sec(2.5)
    assert state.expires_at == T0 + sec(12.9)
    assert state.age_guard == sec(1.25)
    assert state.refresh_at == T0 + sec(12.4)


def test_refresh_at_jitter_bounds():
    low = make_state(3600, ratio=0.8, rand=lambda: 0)
    high = make_state(3600, ratio=0.8, rand=lambda: 1)
    assert low.refresh_at == T0 + sec(3570) * 0.8
    assert high.refresh_at == T0 + sec(3570) * 0.9


def test_20_ratio_plus_jitter_never_passes_the_maximum():
    just_under_one = 0.9999999
    state = make_state(3600, ratio=0.85, rand=lambda: just_under_one)
    assert state.refresh_at < T0 + sec(3570) * 0.9
    # The jitter range is cut to 0.9 minus the ratio, which is 0.05 here
    assert state.refresh_at == T0 + sec(3570) * (0.85 + just_under_one * (0.9 - 0.85))


@pytest.mark.parametrize("draw", [0, 0.5, 1])
def test_20_ratio_at_the_maximum_has_no_jitter(draw):
    state = make_state(3600, ratio=0.9, rand=lambda: draw)
    assert state.refresh_at == T0 + sec(3570) * 0.9


def test_huge_expires_in_overflows():
    with pytest.raises(OverflowError):
        make_state(10**12)


def test_state_is_frozen():
    state = make_state()
    with pytest.raises(AttributeError):
        state.access_token = "x"


@pytest.mark.parametrize(
    ("usable", "cutoff"),
    [
        (100, 15),
        (270, 15),
        (777, 38.85),
        (1200, 60),
        (5000, 60),
    ],
)
def test_34_cutoff_is_a_twentieth_of_the_usable_lifetime_between_15_and_60(
    usable, cutoff
):
    state = make_state(usable + 30)
    assert state.expires_at - state.received_at == sec(usable)
    assert state.cutoff == sec(cutoff)


def state_expiring_at(expires_at, cutoff=sec(60)):
    return _TokenState("tok", T0, T0, expires_at, sec(30), cutoff)


def test_retry_inside_cutoff_boundary():
    state = state_expiring_at(T0 + sec(100))
    assert retry_inside_cutoff(state, T0 + sec(40)) is True
    assert retry_inside_cutoff(state, T0 + sec(39)) is False


def test_35_retry_inside_cutoff_is_true_with_exactly_the_cutoff_left():
    state = make_state(330)
    assert state.cutoff == sec(15)
    assert retry_inside_cutoff(state, state.expires_at - sec(15)) is True
    assert retry_inside_cutoff(state, state.expires_at - sec(15.000001)) is False


def test_deferred_until_expiry():
    state = state_expiring_at(T0 + sec(100))
    out = deferred_until_expiry(state)
    assert out.refresh_at == state.expires_at
    assert out.is_retry is True
    assert out.access_token == state.access_token


def test_backed_off_halves_remaining():
    state = state_expiring_at(T0 + sec(1000))
    out = backed_off(state, T0 + sec(200))
    assert out.refresh_at == T0 + sec(600)
    assert out.is_retry is True
    assert out.expires_at == state.expires_at


def test_backed_off_rfc_cutoff_example():
    expires = T0 + sec(1000)
    state = state_expiring_at(expires)
    # fails with 3 minutes left -> retry with 90 s left
    first = backed_off(state, expires - sec(180))
    assert first.refresh_at == expires - sec(90)
    assert first.is_retry is True
    # fails with 90 s left -> next would be 45 s left, inside cutoff -> deferred
    second = backed_off(first, expires - sec(90))
    assert second.refresh_at == expires
    assert second.is_retry is True


def test_backed_off_halves_until_a_retry_would_fall_inside_the_cutoff():
    expires = T0 + sec(1000)
    state = state_expiring_at(expires, cutoff=sec(15))
    out = backed_off(state, expires - sec(40))
    assert out.refresh_at == expires - sec(20)
    assert out.is_retry is True
    out = backed_off(out, expires - sec(20))
    assert out.refresh_at == expires
    assert out.is_retry is True


@pytest.mark.parametrize("draw", [0, 0.5, 0.9999999])
def test_35_a_token_of_330_seconds_gets_a_refresh_retry_and_one_of_180_does_not(draw):
    long_lived = make_state(330, ratio=0.8, rand=lambda: draw)
    out = backed_off(long_lived, long_lived.refresh_at)
    assert out.is_retry is True
    assert out.refresh_at < out.expires_at

    short_lived = make_state(180, ratio=0.8, rand=lambda: draw)
    out = backed_off(short_lived, short_lived.refresh_at)
    assert out.is_retry is True
    assert out.refresh_at == out.expires_at


def test_backed_off_none_or_expired():
    state = state_expiring_at(T0 + sec(100))
    assert backed_off(None, T0) is None
    assert backed_off(state, T0 + sec(100)) is None
    assert backed_off(state, T0 + sec(101)) is None


def test_rejected_codes_exact():
    assert REJECTED_TOKEN_CODES == frozenset(
        {
            "invalid_claims",
            "auth_failed_invalid_bearer_token",
            "auth_failed_invalid_issuer",
            "auth_failed_invalid_audience",
            "auth_failed_invalid_subject",
        }
    )


@pytest.mark.parametrize("code", sorted(REJECTED_TOKEN_CODES))
def test_rejected_code_in_body(code):
    body = json.dumps({"code": code, "message": "x"})
    assert is_token_rejected(401, body.encode(), None) is True
    assert is_token_rejected(401, body, {}) is True
    assert is_token_rejected(401, bytearray(body.encode()), {}) is True


@pytest.mark.parametrize(
    "code", ["forbidden", "bearer_token_missing", "unauthenticated", "no_auth_error"]
)
def test_non_rejected_codes(code):
    assert is_token_rejected(401, json.dumps({"code": code}).encode(), None) is False


@pytest.mark.parametrize(
    "body",
    [None, b"", "", b"not json", b"\xff\xfe", b'["invalid_claims"]', b'{"code": 5}'],
)
def test_unusable_bodies(body):
    assert is_token_rejected(401, body, None) is False


@pytest.mark.parametrize("status", [None, 200, 400, 403, 500])
def test_only_401_counts(status):
    body = b'{"code": "invalid_claims"}'
    headers = {"WWW-Authenticate": 'Bearer error="invalid_token"'}
    assert is_token_rejected(status, body, headers) is False


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ('Bearer error="invalid_token"', True),
        ("Bearer error=invalid_token", True),
        ('bearer error="invalid_token"', True),
        ('BEARER ERROR="invalid_token"', True),
        (
            'Bearer realm="api", error="invalid_token", error_description="expired"',
            True,
        ),
        (
            'Basic realm="x", Bearer realm="api", error="invalid_token", '
            'error_description="expired"',
            True,
        ),
        ('Basic error="invalid_token"', False),
        ('Basic error=invalid_token, Bearer realm="a"', False),
        ('Bearer realm="a", Basic error="invalid_token"', False),
        ('Bearer error="insufficient_scope"', False),
        ('Bearer error_description="invalid_token"', False),
        ("Bearer", False),
        ("", False),
        ('Bearer error="invalid\\_token"', True),
        ('Bearer realm="a,b", error="invalid_token"', True),
        ('Bearer error = "invalid_token"', True),
        ('Negotiate abc==, Bearer error="invalid_token"', True),
        ("Bearer abc==", False),
        ('Basic error="invalid_token", Bearer realm="x"', False),
        ('Bearer error="invalid_token_x"', False),
        (', ,Bearer  error="INVALID_TOKEN"', True),
    ],
)
def test_www_authenticate_header(header, expected):
    assert is_token_rejected(401, None, {"www-authenticate": header}) is expected


def test_www_authenticate_unterminated_quote_does_not_raise():
    result = is_token_rejected(
        401, None, {"www-authenticate": 'Bearer error="invalid_token'}
    )
    assert isinstance(result, bool)


def test_www_authenticate_key_case():
    value = 'Bearer error="invalid_token"'
    assert is_token_rejected(401, None, {"WWW-Authenticate": value}) is True
    assert is_token_rejected(401, None, {"other": value}) is False


def make_credentials(**kwargs):
    base = {
        "client_id": "id",
        "client_secret": "secret",
        "api_issuer": "issuer.example.com",
    }
    base.update(kwargs)
    return Credentials(
        method="client_credentials", configuration=CredentialConfiguration(**base)
    )


def test_build_token_request_basic():
    url, params, headers = build_token_request(make_credentials())
    assert url == "https://issuer.example.com/oauth/token"
    assert params == {
        "client_id": "id",
        "client_secret": "secret",
        "grant_type": "client_credentials",
    }
    assert isinstance(headers, urllib3.response.HTTPHeaderDict)
    assert headers["User-Agent"] == USER_AGENT
    assert headers["Accept"] == "application/json"
    assert headers["Content-Type"] == "application/x-www-form-urlencoded"


def test_build_token_request_audience_and_scopes():
    _, params, _ = build_token_request(
        make_credentials(api_audience="aud", scopes=[" a ", "", "b"])
    )
    assert params["audience"] == "aud"
    assert params["scope"] == "a b"
    _, params, _ = build_token_request(
        make_credentials(api_audience="  ", scopes=" x y ")
    )
    assert "audience" not in params
    assert params["scope"] == "x y"
    _, params, _ = build_token_request(make_credentials(scopes=[]))
    assert "scope" not in params


def response(payload, raw=False):
    data = payload if raw else json.dumps(payload).encode()
    return SimpleNamespace(
        status=200, reason="OK", data=data, headers={}, getheaders=lambda: {}
    )


def test_parse_token_response_ok():
    assert parse_token_response(
        response({"access_token": "t", "expires_in": "120"})
    ) == (
        "t",
        120,
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"access_token": "t"},
        {"access_token": "t", "expires_in": 0},
        {"expires_in": 10},
        {"access_token": "", "expires_in": 10},
    ],
)
def test_parse_token_response_invalid(payload):
    with pytest.raises(AuthenticationError):
        parse_token_response(response(payload))


def test_parse_token_response_bad_json():
    with pytest.raises(AuthenticationError):
        parse_token_response(response(b"nope", raw=True))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("a, b ,c", ["a", "b", "c"]),
        ('Bearer realm="a,b", error="x"', ['Bearer realm="a,b"', 'error="x"']),
        ('x="a\\"b", y=1', ['x="a"b"', "y=1"]),
        ('Bearer error="invalid\\_token"', ['Bearer error="invalid_token"']),
        (', ,Bearer  error="x"', ["", "", 'Bearer  error="x"']),
        ("", []),
    ],
)
def test_parse_http_list_contract(value, expected):
    """Pin the stdlib behaviour _bearer_invalid_token relies on, so a change in a future Python version fails here first."""
    from urllib.request import parse_http_list

    assert parse_http_list(value) == expected


def test_backed_off_with_a_huge_cutoff_defers_to_expiry():
    state = state_expiring_at(T0 + sec(100), cutoff=timedelta.max)
    out = backed_off(state, T0 + sec(10))
    assert out.is_retry is True
    assert out.refresh_at == state.expires_at
