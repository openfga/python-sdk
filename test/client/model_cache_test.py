import asyncio
import sys

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase, skipIf
from unittest.mock import AsyncMock, Mock

from openfga_sdk.client._model_cache import ModelCache, _TokenRequests
from openfga_sdk.client._model_cache_base import (
    TokenRequestError,
    model_read_fails_call,
)
from openfga_sdk.exceptions import (
    ForbiddenException,
    NotFoundException,
    RateLimitExceededError,
    ServiceException,
    UnauthorizedException,
    ValidationException,
)


API = object()
KEY = ("store", "model")


def cache_reading(read, **kwargs):
    """
    A cache that reads models with read(store_id, authorization_model_id), not the API.
    """
    cache = ModelCache(**kwargs)
    cache._read = lambda api, store_id, model_id, options: read(store_id, model_id)
    return cache


class TestTokenRequests(IsolatedAsyncioTestCase):
    async def test_get_access_token_returns_the_wrapped_token(self):
        oauth2_client = Mock(get_access_token=AsyncMock(return_value="T1"))
        rest_client = object()

        token = await _TokenRequests(oauth2_client).get_access_token(rest_client)

        self.assertEqual(token, "T1")
        oauth2_client.get_access_token.assert_awaited_once_with(rest_client)

    async def test_an_exception_becomes_a_token_request_error(self):
        original = ValueError("no token")
        oauth2_client = Mock(get_access_token=AsyncMock(side_effect=original))

        with self.assertRaises(TokenRequestError) as raised:
            await _TokenRequests(oauth2_client).get_access_token(object())

        self.assertIs(raised.exception.error, original)
        self.assertIs(raised.exception.__cause__, original)

    async def test_a_cancellation_is_not_wrapped(self):
        cancelled = asyncio.CancelledError()
        oauth2_client = Mock(get_access_token=AsyncMock(side_effect=cancelled))

        with self.assertRaises(asyncio.CancelledError) as raised:
            await _TokenRequests(oauth2_client).get_access_token(object())

        self.assertIs(raised.exception, cancelled)

    async def test_discard_if_past_age_guard_forwards_to_the_wrapped_client(self):
        for result in (True, False):
            with self.subTest(result=result):
                oauth2_client = Mock(
                    discard_if_past_age_guard=Mock(return_value=result)
                )

                discarded = _TokenRequests(oauth2_client).discard_if_past_age_guard(
                    "T1"
                )

                self.assertIs(discarded, result)
                oauth2_client.discard_if_past_age_guard.assert_called_once_with("T1")


class TestAsyncModelCache(IsolatedAsyncioTestCase):
    async def test_parallel_lookups_share_one_read_and_later_lookups_hit(self):
        release = asyncio.Event()
        reads = 0

        async def read(*_):
            nonlocal reads
            reads += 1
            await release.wait()
            return "model"

        cache = cache_reading(read)
        lookups = [asyncio.ensure_future(cache.get(API, *KEY)) for _ in range(3)]
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(*lookups)

        self.assertEqual(reads, 1)
        self.assertEqual([(r.aliases, r.hit) for r in results], [("model", False)] * 3)

        later = await cache.get(API, *KEY)
        self.assertEqual((later.aliases, later.hit, reads), ("model", True, 1))

    async def test_a_failed_read_is_not_cached(self):
        reads = 0
        error = RateLimitExceededError(status=429)

        async def read(*_):
            nonlocal reads
            reads += 1
            raise error

        cache = cache_reading(read)
        first = await cache.get(API, *KEY)
        second = await cache.get(API, *KEY)

        self.assertIs(first.error, error)
        self.assertIs(second.error, error)
        self.assertIsNone(second.aliases)
        self.assertEqual(reads, 2)

    @skipIf(sys.version_info < (3, 12), "eager tasks need Python 3.12+")
    async def test_retries_a_failed_read_that_finished_eagerly(self):
        asyncio.get_running_loop().set_task_factory(asyncio.eager_task_factory)
        reads = 0

        async def read(*_):
            nonlocal reads
            reads += 1
            raise RuntimeError("forbidden")

        cache = cache_reading(read)
        await cache.get(API, *KEY)
        self.assertEqual(cache._loading, {})

        await cache.get(API, *KEY)
        self.assertEqual(reads, 2)

    async def test_drops_the_least_recently_used_model(self):
        async def read(store, model):
            return f"{store}/{model}"

        cache = cache_reading(read, max_models=2)

        await cache.get(API, "a", "1")
        await cache.get(API, "b", "1")
        self.assertTrue((await cache.get(API, "a", "1")).hit)
        await cache.get(API, "c", "1")

        self.assertTrue((await cache.get(API, "a", "1")).hit)
        self.assertFalse((await cache.get(API, "b", "1")).hit)

    async def test_a_cancelled_caller_does_not_cancel_the_shared_read(self):
        release = asyncio.Event()

        async def read(*_):
            await release.wait()
            return "model"

        cache = cache_reading(read)
        cancelled = asyncio.ensure_future(cache.get(API, *KEY))
        waiting = asyncio.ensure_future(cache.get(API, *KEY))
        await asyncio.sleep(0)
        cancelled.cancel()
        release.set()

        self.assertEqual((await waiting).aliases, "model")
        with self.assertRaises(asyncio.CancelledError):
            await cancelled

    async def test_close_cancels_in_flight_reads_without_caching_them(self):
        started = asyncio.Event()
        hang = True

        async def read(*_):
            if hang:
                started.set()
                await asyncio.Event().wait()
            return "model"

        cache = cache_reading(read)
        lookup = asyncio.ensure_future(cache.get(API, *KEY))
        await started.wait()
        await cache.close()

        with self.assertRaises(asyncio.CancelledError):
            await lookup

        hang = False
        self.assertEqual((await cache.get(API, *KEY)).aliases, "model")

    async def test_keys_on_both_the_store_and_the_model(self):
        reads = []
        errors = {("c", "1"): RateLimitExceededError(status=429)}

        async def read(store, model):
            reads.append((store, model))
            if (store, model) in errors:
                raise errors[(store, model)]
            return f"{store}/{model}"

        cache = cache_reading(read)

        async def get(store, model):
            return await cache.get(API, store, model)

        self.assertEqual((await get("a", "1")).aliases, "a/1")
        self.assertEqual((await get("b", "1")).aliases, "b/1")
        self.assertEqual((await get("a", "2")).aliases, "a/2")
        self.assertTrue((await get("a", "1")).hit)
        self.assertTrue((await get("b", "1")).hit)
        self.assertTrue((await get("a", "2")).hit)
        self.assertEqual(reads, [("a", "1"), ("b", "1"), ("a", "2")])

        await get("c", "1")
        self.assertEqual((await get("d", "1")).aliases, "d/1")
        self.assertEqual((await get("c", "2")).aliases, "c/2")
        self.assertEqual(reads[3:], [("c", "1"), ("d", "1"), ("c", "2")])


def with_code(error, code):
    error.parsed_exception = SimpleNamespace(code=code)
    return error


class TestModelReadFailsCall(TestCase):
    def test_fails_when_the_model_is_missing_or_the_credentials_cannot_read_it(self):
        for error, fails in [
            (
                with_code(
                    ValidationException(status=400), "authorization_model_not_found"
                ),
                True,
            ),
            (with_code(NotFoundException(status=404), "store_id_not_found"), True),
            (UnauthorizedException(status=401), True),
            (ForbiddenException(status=403), True),
            (with_code(ValidationException(status=400), "validation_error"), False),
            (RateLimitExceededError(status=429), False),
            (ServiceException(status=500), False),
            (TimeoutError(), False),
            (ValueError("The authorization model response is empty"), False),
            (None, False),
        ]:
            with self.subTest(error=repr(error)):
                self.assertEqual(model_read_fails_call(error), fails)
