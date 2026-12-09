import asyncio
import contextlib
import logging
import random

from collections.abc import Callable
from datetime import datetime, timedelta

import aiohttp

from openfga_sdk.configuration import Configuration
from openfga_sdk.constants import MAX_BACKOFF_TIME_IN_SEC
from openfga_sdk.credentials import Credentials, TokenRefreshConfiguration
from openfga_sdk.exceptions import (
    AuthenticationError,
    RateLimitExceededError,
    ServiceException,
)
from openfga_sdk.oauth2_common import (
    _TokenState,
    backed_off,
    build_token_request,
    deferred_until_expiry,
    jitter,
    new_token_state,
    parse_token_response,
    retry_inside_cutoff,
    utc_now,
)
from openfga_sdk.rest import NETWORK_ERRORS
from openfga_sdk.telemetry.attributes import TelemetryAttributes
from openfga_sdk.telemetry.telemetry import Telemetry


logger = logging.getLogger(__name__)


def _retrieve_exception(task: asyncio.Task) -> None:
    # Marks the error as seen, so asyncio doesn't warn that it was never retrieved
    # when no caller was waiting for the exchange.
    if not task.cancelled():
        task.exception()


class OAuth2Client:
    def __init__(self, credentials: Credentials, configuration=None):
        self._credentials = credentials
        self._refresh_config: TokenRefreshConfiguration = (
            credentials.configuration.token_refresh_config
            if credentials is not None
            and credentials.configuration is not None
            and credentials.configuration.token_refresh_config is not None
            else TokenRefreshConfiguration()
        )
        self._refresh_config.validate()
        self._token_state: _TokenState | None = None
        self._exchange: asyncio.Task[str] | None = None
        self._clock: Callable[[], datetime] = utc_now
        self._random: Callable[[], float] = random.random
        self._telemetry = Telemetry()

        if configuration is None:
            configuration = Configuration.get_default_copy()

        self.configuration = configuration

    async def _request_token(self, client) -> tuple[str, int]:
        """
        Perform OAuth2 and obtain a token and its lifetime in seconds. Nothing is
        stored here.
        """
        token_url, post_params, headers = build_token_request(self._credentials)

        retry_params = self.configuration.retry_params
        max_retry = (
            retry_params.max_retry
            if retry_params is not None and retry_params.max_retry is not None
            else 0
        )
        min_wait_in_ms = (
            retry_params.min_wait_in_ms
            if retry_params is not None and retry_params.min_wait_in_ms is not None
            else 0
        )
        max_wait_in_sec = (
            retry_params.max_wait_in_sec
            if retry_params is not None and retry_params.max_wait_in_sec is not None
            else MAX_BACKOFF_TIME_IN_SEC
        )

        for attempt in range(max_retry + 1):
            try:
                raw_response = await client.request(
                    method="POST",
                    url=token_url,
                    headers=headers,
                    query_params=None,
                    body=None,
                    _preload_content=True,
                    _request_timeout=None,
                    post_params=post_params,
                )
            except (RateLimitExceededError, ServiceException) as err:
                # The REST client raises on 429 and 5xx responses instead of returning them,
                # so retry here, like the status check below intends. 501 isn't retried.
                if attempt < max_retry and err.status != 501:
                    await asyncio.sleep(
                        min(jitter(attempt, min_wait_in_ms), max_wait_in_sec)
                    )
                    continue
                raise
            except aiohttp.ClientSSLError:
                # Also a network error, but retrying won't fix it
                raise
            except NETWORK_ERRORS:
                if attempt < max_retry:
                    await asyncio.sleep(
                        min(jitter(attempt, min_wait_in_ms), max_wait_in_sec)
                    )
                    continue
                raise

            if 500 <= raw_response.status <= 599 or raw_response.status == 429:
                if attempt < max_retry and raw_response.status != 501:
                    await asyncio.sleep(
                        min(jitter(attempt, min_wait_in_ms), max_wait_in_sec)
                    )
                    continue

            if 200 <= raw_response.status <= 299:
                return parse_token_response(raw_response)

            # Any other status that isn't retried (e.g. 400, 401, 403)
            raise AuthenticationError(http_resp=raw_response)

        # Only for mypy: the loop always returns or raises on the last attempt
        raise AssertionError(
            "unreachable: the last attempt returns or raises"
        )  # pragma: no cover

    async def get_access_token(self, client) -> str:
        """
        Return a usable access token, starting a refresh or an exchange when due
        """
        t = self._token_state
        now = self._clock()
        if t is not None and now < t.refresh_at:
            return t.access_token

        if t is not None and now < t.expires_at:
            if t.is_retry and retry_inside_cutoff(t, now, self._refresh_config):
                self._token_state = deferred_until_expiry(t)
            else:
                self._start_or_join_exchange(client, background=True)
            return t.access_token

        task = self._start_or_join_exchange(client, background=False)
        return await asyncio.shield(task)

    def _start_or_join_exchange(self, client, *, background: bool) -> asyncio.Task[str]:
        if self._exchange is not None and not self._exchange.done():
            return self._exchange

        task = asyncio.create_task(
            self._run_exchange(client, background), name="openfga-token-exchange"
        )
        task.add_done_callback(_retrieve_exception)
        # With an eager task factory the exchange can finish before create_task
        # returns, so a done task must never be recorded.
        if not task.done():
            self._exchange = task
        return task

    async def _run_exchange(self, client, background: bool) -> str:
        """
        Run the token exchange in this task and store the outcome
        """
        client_id = self._credentials.configuration.client_id
        try:
            access_token, expires_in = await self._request_token(client)
            received_at = self._clock()
            # No await from here to the end of the try block
            # May raise OverflowError: nothing has been stored or retired yet
            self._token_state = new_token_state(
                access_token,
                expires_in,
                received_at,
                self._refresh_config,
                self._random,
            )
            self._retire()
        except BaseException as err:
            previous_state = self._token_state
            self._retire()
            now = self._clock()
            state = backed_off(previous_state, now, self._refresh_config)
            if state is not None:
                self._token_state = state
            # Report real errors only, not cancellation, Ctrl-C or exit
            if isinstance(err, Exception):
                self._count(self._telemetry.metrics.credentialsRequestFailed, client_id)
                if background:
                    remaining = (
                        max(0.0, (previous_state.expires_at - now).total_seconds())
                        if previous_state is not None
                        else 0.0
                    )
                    logger.warning(
                        "Background token refresh failed (%s: %s); current token expires in %.1f seconds",
                        type(err).__name__,
                        err,
                        remaining,
                    )
            raise

        self._count(self._telemetry.metrics.credentialsRequest, client_id)
        return access_token

    def _retire(self) -> None:
        if self._exchange is asyncio.current_task():
            self._exchange = None

    def _count(self, counter, client_id) -> None:
        try:
            counter(
                attributes={
                    TelemetryAttributes.fga_client_request_client_id: client_id
                },
                configuration=self.configuration.telemetry,
            )
        except Exception:
            logger.debug("Could not record token request metric", exc_info=True)

    async def get_authentication_header(self, client) -> dict[str, str]:
        """
        If configured, return the header for authentication
        """
        return {"Authorization": f"Bearer {await self.get_access_token(client)}"}

    def discard_if_past_age_guard(self, access_token: str) -> bool:
        """
        Drop the stored token if it is the one that was rejected and is old enough.
        Returns whether the caller may fetch a token and resend. A token that was
        already replaced counts as dropped.
        """
        t = self._token_state
        if t is None or t.access_token != access_token:
            return True
        age = self._clock() - t.received_at
        if timedelta(0) <= age < t.age_guard:
            return False
        self._token_state = None
        return True

    async def close(self) -> None:
        task = self._exchange
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._exchange = None
