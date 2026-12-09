import threading
import time

from unittest import TestCase
from unittest.mock import Mock

from openfga_sdk.client._model_cache_base import TokenRequestError
from openfga_sdk.exceptions import (
    ForbiddenException,
    RateLimitExceededError,
    ServiceException,
    UnauthorizedException,
    ValidationException,
)
from openfga_sdk.sync.client._model_cache import ModelCache, _TokenRequests


API = object()
KEY = ("store", "model")


def cache_reading(read, **kwargs):
    """
    A cache that reads models with read(store_id, authorization_model_id), not the API.
    """
    cache = ModelCache(**kwargs)
    cache._read = lambda api, store_id, model_id, options: read(store_id, model_id)
    return cache


class TestTokenRequests(TestCase):
    def test_get_access_token_returns_the_wrapped_token(self):
        oauth2_client = Mock(get_access_token=Mock(return_value="T1"))
        rest_client = object()

        token = _TokenRequests(oauth2_client).get_access_token(rest_client)

        self.assertEqual(token, "T1")
        oauth2_client.get_access_token.assert_called_once_with(rest_client)

    def test_an_exception_becomes_a_token_request_error(self):
        original = ValueError("no token")
        oauth2_client = Mock(get_access_token=Mock(side_effect=original))

        with self.assertRaises(TokenRequestError) as raised:
            _TokenRequests(oauth2_client).get_access_token(object())

        self.assertIs(raised.exception.error, original)
        self.assertIs(raised.exception.__cause__, original)

    def test_an_interrupt_is_not_wrapped(self):
        interrupt = KeyboardInterrupt()
        oauth2_client = Mock(get_access_token=Mock(side_effect=interrupt))

        with self.assertRaises(KeyboardInterrupt) as raised:
            _TokenRequests(oauth2_client).get_access_token(object())

        self.assertIs(raised.exception, interrupt)

    def test_discard_if_past_age_guard_forwards_to_the_wrapped_client(self):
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


class TestModelCache(TestCase):
    def test_threads_share_one_read_and_later_lookups_hit(self):
        started = threading.Event()
        release = threading.Event()
        reads = 0

        def read(*_):
            nonlocal reads
            reads += 1
            started.set()
            release.wait()
            return "model"

        cache = cache_reading(read)
        results = []
        owner = threading.Thread(target=lambda: results.append(cache.get(API, *KEY)))
        owner.start()
        started.wait()
        waiters = [
            threading.Thread(target=lambda: results.append(cache.get(API, *KEY)))
            for _ in range(3)
        ]
        for waiter in waiters:
            waiter.start()
        release.set()
        for thread in [owner, *waiters]:
            thread.join()

        self.assertEqual(reads, 1)
        self.assertEqual([r.aliases for r in results], ["model"] * 4)
        self.assertTrue(cache.get(API, *KEY).hit)

    def test_a_failed_read_is_not_cached(self):
        for error in [
            RateLimitExceededError(status=429),
            ForbiddenException(status=403),
            UnauthorizedException(status=401),
            ValidationException(status=400),
            ServiceException(status=500),
            TimeoutError(),
        ]:
            with self.subTest(error=type(error).__name__):
                reads = 0

                def read(*_):
                    nonlocal reads
                    reads += 1
                    raise error

                cache = cache_reading(read)
                self.assertIs(cache.get(API, *KEY).error, error)
                self.assertIs(cache.get(API, *KEY).error, error)
                self.assertEqual(reads, 2)

    def test_drops_the_least_recently_used_model(self):
        cache = cache_reading(lambda store, model: f"{store}/{model}", max_models=2)

        cache.get(API, "a", "1")
        cache.get(API, "b", "1")
        self.assertTrue(cache.get(API, "a", "1").hit)
        cache.get(API, "c", "1")

        self.assertTrue(cache.get(API, "a", "1").hit)
        self.assertFalse(cache.get(API, "b", "1").hit)

    def test_threads_waiting_on_a_failed_read_get_its_error(self):
        started = threading.Event()
        release = threading.Event()
        error = RuntimeError("forbidden")

        def read(*_):
            started.set()
            release.wait()
            raise error

        cache = cache_reading(read)
        results = []
        owner = threading.Thread(target=lambda: results.append(cache.get(API, *KEY)))
        owner.start()
        started.wait()
        waiters = [
            threading.Thread(target=lambda: results.append(cache.get(API, *KEY)))
            for _ in range(3)
        ]
        for waiter in waiters:
            waiter.start()
        time.sleep(0.05)
        release.set()
        for thread in [owner, *waiters]:
            thread.join()

        self.assertEqual([r.error for r in results], [error] * 4)

    def test_an_interrupted_read_is_not_cached(self):
        interrupt = True

        def read(*_):
            if interrupt:
                raise KeyboardInterrupt()
            return "model"

        cache = cache_reading(read)
        with self.assertRaises(KeyboardInterrupt):
            cache.get(API, *KEY)

        interrupt = False
        self.assertEqual(cache.get(API, *KEY).aliases, "model")

    def test_keys_on_both_the_store_and_the_model(self):
        reads = []
        errors = {("c", "1"): RateLimitExceededError(status=429)}

        def read(store, model):
            reads.append((store, model))
            if (store, model) in errors:
                raise errors[(store, model)]
            return f"{store}/{model}"

        cache = cache_reading(read)

        def get(store, model):
            return cache.get(API, store, model)

        self.assertEqual(get("a", "1").aliases, "a/1")
        self.assertEqual(get("b", "1").aliases, "b/1")
        self.assertEqual(get("a", "2").aliases, "a/2")
        self.assertTrue(get("a", "1").hit)
        self.assertTrue(get("b", "1").hit)
        self.assertTrue(get("a", "2").hit)
        self.assertEqual(reads, [("a", "1"), ("b", "1"), ("a", "2")])

        get("c", "1")
        self.assertEqual(get("d", "1").aliases, "d/1")
        self.assertEqual(get("c", "2").aliases, "c/2")
        self.assertEqual(reads[3:], [("c", "1"), ("d", "1"), ("c", "2")])
