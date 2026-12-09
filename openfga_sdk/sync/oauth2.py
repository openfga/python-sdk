import logging
import os
import random
import threading
import time
import weakref

from collections.abc import Callable
from concurrent.futures import Future
from datetime import datetime, timedelta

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
from openfga_sdk.sync.rest import NETWORK_ERRORS
from openfga_sdk.telemetry.attributes import TelemetryAttributes
from openfga_sdk.telemetry.telemetry import Telemetry


logger = logging.getLogger(__name__)

# Every live client, so a forked child can be given fresh synchronization state
_instances: "weakref.WeakSet[OAuth2Client]" = weakref.WeakSet()


def _reset_after_fork() -> None:
    """
    In a forked child only the forking thread survives, so a lock held by another
    thread would stay locked forever and an exchange recorded in the parent would
    never finish. Keep the token, drop both.
    """
    for instance in list(_instances):
        instance._lock = threading.Lock()
        instance._exchange = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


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
        self._exchange: Future[str] | None = None
        self._lock = threading.Lock()
        self._clock: Callable[[], datetime] = utc_now
        self._random: Callable[[], float] = random.random
        self._telemetry = Telemetry()

        if configuration is None:
            configuration = Configuration.get_default_copy()

        self.configuration = configuration

        _instances.add(self)

    def _request_token(self, client) -> tuple[str, int]:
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
                raw_response = client.request(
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
                    time.sleep(min(jitter(attempt, min_wait_in_ms), max_wait_in_sec))
                    continue
                raise
            except NETWORK_ERRORS:
                if attempt < max_retry:
                    time.sleep(min(jitter(attempt, min_wait_in_ms), max_wait_in_sec))
                    continue
                raise

            if 500 <= raw_response.status <= 599 or raw_response.status == 429:
                if attempt < max_retry and raw_response.status != 501:
                    time.sleep(min(jitter(attempt, min_wait_in_ms), max_wait_in_sec))
                    continue

            if 200 <= raw_response.status <= 299:
                return parse_token_response(raw_response)

            # Any other status that isn't retried (e.g. 400, 401, 403)
            raise AuthenticationError(http_resp=raw_response)

        # Only for mypy: the loop always returns or raises on the last attempt
        raise AssertionError(
            "unreachable: the last attempt returns or raises"
        )  # pragma: no cover

    def get_access_token(self, client) -> str:
        """
        Return a usable access token, starting a refresh or an exchange when due
        """
        # No lock needed because _token_state is only ever replaced whole
        t = self._token_state
        if t is not None and self._clock() < t.refresh_at:
            return t.access_token

        # Set under the lock so only one thread runs the exchange, outside the lock
        owner = False
        with self._lock:
            # Read again since another thread may have changed it after the check above
            t = self._token_state
            now = self._clock()
            if t is not None and now < t.refresh_at:
                return t.access_token
            if t is not None and now < t.expires_at:
                if t.is_retry and retry_inside_cutoff(t, now, self._refresh_config):
                    self._token_state = deferred_until_expiry(t)
                else:
                    self._start_background_locked(client)
                return t.access_token
            # Kept locally because _exchange is cleared when the exchange ends
            future = self._exchange
            if future is None:
                future = Future()
                self._exchange = future
                owner = True

        if owner:
            return self._run_exchange(future, client, background=False)
        return future.result()

    def get_authentication_header(self, client) -> dict[str, str]:
        """
        If configured, return the header for authentication
        """
        return {"Authorization": f"Bearer {self.get_access_token(client)}"}

    def discard_if_past_age_guard(self, access_token: str) -> bool:
        """
        Drop the stored token if it is the one that was rejected and is old enough.
        Returns whether the caller may fetch a token and resend. A token that was
        already replaced counts as dropped.
        """
        with self._lock:
            t = self._token_state
            if t is None or t.access_token != access_token:
                return True
            age = self._clock() - t.received_at
            if timedelta(0) <= age < t.age_guard:
                return False
            self._token_state = None
            return True

    def _start_background_locked(self, client) -> None:
        """
        Start a refresh on a daemon thread unless one is running. Caller holds the lock.
        """
        if self._exchange is not None:
            return
        future: Future[str] = Future()
        self._exchange = future
        threading.Thread(
            target=self._run_exchange_in_background,
            args=(future, client),
            # Never delays exit and can't be cancelled, so there is no close()
            daemon=True,
            name="openfga-token-exchange",
        ).start()

    def _run_exchange_in_background(self, future, client) -> None:
        try:
            self._run_exchange(future, client, background=True)
        except BaseException:
            # Already recorded on the future and logged; nothing may reach excepthook
            pass

    def _retire_locked(self, future) -> None:
        if self._exchange is future:
            self._exchange = None

    def _run_exchange(self, future, client, background: bool) -> str:
        """
        Run the token exchange on this thread and publish the outcome on `future`
        """
        client_id = self._credentials.configuration.client_id
        try:
            access_token, expires_in = self._request_token(client)
            received_at = self._clock()
            with self._lock:
                # May raise OverflowError: nothing has been stored or retired yet
                self._token_state = new_token_state(
                    access_token,
                    expires_in,
                    received_at,
                    self._refresh_config,
                    self._random,
                )
                self._retire_locked(future)
        except BaseException as err:
            with self._lock:
                previous_state = self._token_state
                self._retire_locked(future)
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
            future.set_exception(err)
            raise

        self._count(self._telemetry.metrics.credentialsRequest, client_id)
        future.set_result(access_token)
        return access_token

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
