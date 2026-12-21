from __future__ import annotations

import dataclasses
import json
import logging
import math
import random
import re

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

# parse_http_list is not part of urllib.request's documented API: it isn't in the
# docs or in __all__ (see https://github.com/python/cpython/issues/77184). It has
# been in the standard library for over two decades and widely used projects such
# as requests and httpx depend on it, so we rely on it rather than write our own logic.
from urllib.request import parse_http_list

import urllib3

from openfga_sdk._version import USER_AGENT
from openfga_sdk.constants import (
    TOKEN_AGE_GUARD_MAX_IN_SEC,
    TOKEN_EXPIRY_BUFFER_MAX_IN_SEC,
    TOKEN_REFRESH_CUTOFF_LIFETIME_DIVISOR,
    TOKEN_REFRESH_CUTOFF_MAX_IN_SEC,
    TOKEN_REFRESH_CUTOFF_MIN_IN_SEC,
    TOKEN_REFRESH_MAX_JITTER_RATIO,
    TOKEN_REFRESH_MAX_RATIO,
)
from openfga_sdk.exceptions import AuthenticationError
from openfga_sdk.models.auth_error_code import AuthErrorCode
from openfga_sdk.telemetry.attributes import TelemetryAttributes


if TYPE_CHECKING:
    from openfga_sdk.credentials import Credentials


logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _TokenState:
    access_token: str
    received_at: datetime
    refresh_at: datetime
    expires_at: datetime
    age_guard: timedelta
    cutoff: timedelta
    is_retry: bool = False


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_token_state(
    access_token: str,
    expires_in: int,
    received_at: datetime,
    ratio: float,
    rand: Callable[[], float] = random.random,
) -> _TokenState:
    """
    Build the state for a freshly received token. OverflowError propagates
    for an absurdly large expires_in.
    """
    lifetime = timedelta(seconds=expires_in)
    buffer = min(timedelta(seconds=TOKEN_EXPIRY_BUFFER_MAX_IN_SEC), lifetime / 2)
    usable = lifetime - buffer
    jitter_range = min(TOKEN_REFRESH_MAX_JITTER_RATIO, TOKEN_REFRESH_MAX_RATIO - ratio)
    effective = ratio + rand() * jitter_range
    return _TokenState(
        access_token=access_token,
        received_at=received_at,
        refresh_at=received_at + usable * effective,
        expires_at=received_at + usable,
        age_guard=min(timedelta(seconds=TOKEN_AGE_GUARD_MAX_IN_SEC), usable / 2),
        cutoff=max(
            timedelta(seconds=TOKEN_REFRESH_CUTOFF_MIN_IN_SEC),
            min(
                timedelta(seconds=TOKEN_REFRESH_CUTOFF_MAX_IN_SEC),
                usable / TOKEN_REFRESH_CUTOFF_LIFETIME_DIVISOR,
            ),
        ),
        is_retry=False,
    )


def retry_inside_cutoff(state: _TokenState, at: datetime) -> bool:
    """
    Whether a retry at `at` would fall inside the token's retry cutoff before expiry
    """
    return state.expires_at - at <= state.cutoff


def deferred_until_expiry(state: _TokenState) -> _TokenState:
    """
    Stop background retries: the next refresh is only due when the token expires
    """
    return dataclasses.replace(state, refresh_at=state.expires_at, is_retry=True)


def backed_off(state: _TokenState | None, now: datetime) -> _TokenState | None:
    """
    State after a failed background refresh: retry at half the remaining time,
    or defer to expiry when that retry would fall inside the cutoff.
    """
    if state is None or now >= state.expires_at:
        return None
    nxt = now + (state.expires_at - now) / 2
    if retry_inside_cutoff(state, nxt):
        return deferred_until_expiry(state)
    return dataclasses.replace(state, refresh_at=nxt, is_retry=True)


REJECTED_TOKEN_CODES: frozenset[str] = frozenset(
    {
        AuthErrorCode.INVALID_CLAIMS,
        AuthErrorCode.AUTH_FAILED_INVALID_BEARER_TOKEN,
        AuthErrorCode.AUTH_FAILED_INVALID_ISSUER,
        AuthErrorCode.AUTH_FAILED_INVALID_AUDIENCE,
        AuthErrorCode.AUTH_FAILED_INVALID_SUBJECT,
    }
)

# RFC 9110 token characters
_TOKEN = r"[A-Za-z0-9!#$%&'*+.^_`|~-]+"
# "name=value" (spaces allowed around "=")
_AUTH_PARAM = re.compile(rf"({_TOKEN})\s*=\s*(.*)", re.DOTALL)
# "scheme" optionally followed by its first parameter or a token68
_CHALLENGE = re.compile(rf"({_TOKEN})(?:\s+(.*))?", re.DOTALL)


def _bearer_invalid_token(header_value: str) -> bool:
    """
    Whether a WWW-Authenticate value has a Bearer challenge with error="invalid_token"
    """
    # parse_http_list splits on commas outside quoted strings. An item whose first
    # token isn't followed by "=" starts a new challenge, and may carry that
    # challenge's first parameter. Any other item is a parameter of the current one.
    scheme = None
    for item in parse_http_list(header_value):
        param = _AUTH_PARAM.fullmatch(item)
        if param is None:
            challenge = _CHALLENGE.fullmatch(item)
            if challenge is None:
                continue
            scheme = challenge.group(1).lower()
            rest = challenge.group(2)
            param = _AUTH_PARAM.fullmatch(rest) if rest else None
            if param is None:
                continue
        name, value = param.group(1).lower(), param.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        if scheme == "bearer" and name == "error" and value.lower() == "invalid_token":
            return True
    return False


def _www_authenticate_values(headers: Mapping[str, str | None] | None) -> list[str]:
    return [
        value
        for key, value in (headers or {}).items()
        if key.lower() == "www-authenticate" and value
    ]


def is_token_rejected(
    status: int | None,
    body: bytes | bytearray | str | None,
    headers: Mapping[str, str | None] | None,
) -> bool:
    """
    Whether a response is a 401 saying the access token itself was rejected
    """
    if status != 401:
        return False

    if body:
        try:
            text = (
                body.decode("utf-8", errors="replace")
                if isinstance(body, (bytes, bytearray))
                else body
            )
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                code = parsed.get("code")
                if isinstance(code, str) and code in REJECTED_TOKEN_CODES:
                    return True
        except Exception:
            pass

    # Edge case: `headers` is ApiException.header, built from a plain dict. With the
    # async client (aiohttp) only the first value of a repeated header survives that,
    # so if WWW-Authenticate comes on several lines and the Bearer challenge isn't
    # first, it never reaches this check and error="invalid_token" is missed. The
    # body check above still works, and OpenFGA itself doesn't send this header; only
    # a proxy or gateway in front of it would. The sync client (urllib3) joins
    # repeated values and isn't affected.
    return any(_bearer_invalid_token(v) for v in _www_authenticate_values(headers))


def build_token_request(
    credentials: Credentials,
) -> tuple[str, dict[str, str], urllib3.response.HTTPHeaderDict]:
    """
    Build the token URL, form parameters and headers for a client credentials request
    """
    configuration = credentials.configuration

    token_url = credentials._parse_issuer(configuration.api_issuer)

    post_params = {
        "client_id": configuration.client_id,
        "client_secret": configuration.client_secret,
        "grant_type": "client_credentials",
    }

    if configuration.api_audience is not None and configuration.api_audience.strip():
        post_params["audience"] = configuration.api_audience

    # Add scope parameter if scopes are configured
    if configuration.scopes is not None:
        if isinstance(configuration.scopes, list):
            scope_str = " ".join(
                s.strip() for s in configuration.scopes if s and s.strip()
            )
        else:
            scope_str = (
                configuration.scopes.strip()
                if isinstance(configuration.scopes, str)
                else ""
            )
        if scope_str:
            post_params["scope"] = scope_str

    headers = urllib3.response.HTTPHeaderDict(
        {
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": USER_AGENT,
        }
    )

    return token_url, post_params, headers


def parse_token_response(raw_response) -> tuple[str, int]:
    """
    Extract (access_token, expires_in) from a successful token response
    """
    try:
        api_response = json.loads(raw_response.data)
    except Exception:
        # 2xx body isn't JSON
        raise AuthenticationError(http_resp=raw_response)

    if api_response.get("expires_in") and api_response.get("access_token"):
        return api_response.get("access_token"), int(api_response.get("expires_in"))

    # 2xx without a usable access_token or expires_in
    raise AuthenticationError(http_resp=raw_response)


def jitter(loop_count, min_wait_in_ms):
    """
    Generate a random jitter value for exponential backoff
    """
    minimum = math.ceil(2**loop_count * min_wait_in_ms)
    maximum = math.ceil(2 ** (loop_count + 1) * min_wait_in_ms)
    # randrange() raises on an empty range, e.g. when min_wait_in_ms is 0
    if maximum <= minimum:
        return minimum / 1000
    return random.randrange(minimum, maximum) / 1000


def record_token_metric(counter, client_id, configuration) -> None:
    """
    Record a token request metric. A failure to record it is logged and ignored.
    """
    try:
        counter(
            attributes={TelemetryAttributes.fga_client_request_client_id: client_id},
            configuration=configuration,
        )
    except Exception:
        logger.debug("Could not record token request metric", exc_info=True)


def warn_background_failure(
    log: logging.Logger,
    err: BaseException,
    previous_state: _TokenState | None,
    now: datetime,
) -> None:
    """
    Log one warning for a failed background refresh, with the time the current
    token has left.
    """
    remaining = (
        max(0.0, (previous_state.expires_at - now).total_seconds())
        if previous_state is not None
        else 0.0
    )
    log.warning(
        "Background token refresh failed (%s: %s); "
        "current token expires in %.1f seconds",
        type(err).__name__,
        err,
        remaining,
    )
