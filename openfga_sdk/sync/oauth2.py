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
from openfga_sdk.constants import (
    DEFAULT_REQUEST_TIMEOUT_IN_MS,
    MAX_BACKOFF_TIME_IN_SEC,
    TOKEN_REFRESH_DEFAULT_RATIO,
)
from openfga_sdk.credentials import Credentials, _validate_token_refresh_ratio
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
    record_token_metric,
    retry_inside_cutoff,
    utc_now,
    warn_background_failure,
)
from openfga_sdk.sync.rest import NETWORK_ERRORS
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
        self._refresh_ratio: float = (
            credentials.configuration.token_refresh_ratio
            if credentials is not None
            and credentials.configuration is not None
            and credentials.configuration.token_refresh_ratio is not None
            else TOKEN_REFRESH_DEFAULT_RATIO
        )
        _validate_token_refresh_ratio(self._refresh_ratio)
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

        # None makes the REST client fall back to timeout_millisec. Use that when the
        # user set it, otherwise DEFAULT_REQUEST_TIMEOUT_IN_MS per attempt instead of
        # the timeout_millisec default
        request_timeout = (
            None  # The REST client converts timeout_millisec to seconds
            if self.configuration._timeout_millisec_set
            else DEFAULT_REQUEST_TIMEOUT_IN_MS / 1000  # Converted to seconds here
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
                    _request_timeout=request_timeout,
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

            # Not reached with the real REST client, which raises on non-2xx statuses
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
                if t.is_retry and retry_inside_cutoff(t, now):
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
        Return the Authorization header with a usable access token. Kept for
        callers of the earlier API. get_access_token returns the token itself.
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
        try:
            threading.Thread(
                target=self._run_exchange_in_background,
                args=(future, client),
                # Never delays exit and can't be cancelled, so there is no close()
                daemon=True,
                name="openfga-token-exchange",
            ).start()
        except RuntimeError as err:
            # No other thread has seen the future, so just drop it and back off
            self._exchange = None
            previous_state, now = self._back_off_locked()
            record_token_metric(
                self._telemetry.metrics.credentialsRequestFailed,
                self._credentials.configuration.client_id,
                self.configuration.telemetry,
            )
            warn_background_failure(logger, err, previous_state, now)

    def _run_exchange_in_background(self, future, client) -> None:
        try:
            self._run_exchange(future, client, background=True)
        except BaseException:
            # Already recorded on the future and logged; nothing may reach excepthook
            pass

    def _back_off_locked(self) -> tuple[_TokenState | None, datetime]:
        """
        Back off the stored token after a failed refresh. Caller holds the lock.
        """
        previous_state = self._token_state
        now = self._clock()
        state = backed_off(previous_state, now)
        if state is not None:
            self._token_state = state
        return previous_state, now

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
                    self._refresh_ratio,
                    self._random,
                )
                self._retire_locked(future)
        except BaseException as err:
            try:
                with self._lock:
                    self._retire_locked(future)
                    previous_state, now = self._back_off_locked()
                # Report real errors only, not cancellation, Ctrl-C or exit
                if isinstance(err, Exception):
                    record_token_metric(
                        self._telemetry.metrics.credentialsRequestFailed,
                        client_id,
                        self.configuration.telemetry,
                    )
                    if background:
                        warn_background_failure(logger, err, previous_state, now)
            finally:
                future.set_exception(err)
            raise

        record_token_metric(
            self._telemetry.metrics.credentialsRequest,
            client_id,
            self.configuration.telemetry,
        )
        future.set_result(access_token)
        return access_token
