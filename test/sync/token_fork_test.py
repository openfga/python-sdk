import os
import signal
import threading
import time
import warnings

from concurrent.futures import Future
from unittest import TestCase, skipUnless
from unittest.mock import Mock

from openfga_sdk.sync import api_client as sync_api_client
from openfga_sdk.sync import oauth2 as sync_oauth2
from openfga_sdk.sync.oauth2 import OAuth2Client, _reset_after_fork
from test.sync.oauth2_test import FakeClock, TokenServer, make_credentials, token_ok


def client_with_expired_token(token="T1"):
    client = OAuth2Client(make_credentials())
    clock = client._clock = FakeClock()
    client._random = lambda: 0.0
    server = TokenServer(token_ok(token))
    client.get_access_token(Mock(request=server))
    clock.set(2000)  # long past the token's expiry
    return client


class TestForkSafety(TestCase):
    def test_the_reset_gives_new_state_and_keeps_the_token(self):
        client = client_with_expired_token()
        other = client_with_expired_token("T9")
        old_lock = client._lock
        old_lock.acquire()  # as if another thread held it when the process forked
        client._exchange = Future()
        token_state = client._token_state

        _reset_after_fork()

        self.assertIsNot(client._lock, old_lock)
        self.assertFalse(client._lock.locked())
        self.assertIsNone(client._exchange)
        self.assertIs(client._token_state, token_state)
        self.assertIsNot(other._lock, old_lock)
        old_lock.release()

    def test_the_reset_does_not_keep_dead_clients_alive(self):
        client = OAuth2Client(make_credentials())
        self.assertIn(client, sync_oauth2._instances)
        size = len(sync_oauth2._instances)
        del client

        self.assertLess(len(sync_oauth2._instances), size)

    @skipUnless(hasattr(os, "fork"), "needs os.fork")
    def test_a_forked_child_does_not_inherit_a_held_api_client_lock(self):
        # As if another thread was creating its OAuth2 client during the fork
        with sync_api_client._oauth2_client_lock:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                pid = os.fork()
            if pid == 0:  # child
                os._exit(int(sync_api_client._oauth2_client_lock.locked()))
            _, status = os.waitpid(pid, 0)
            self.assertTrue(sync_api_client._oauth2_client_lock.locked())

        self.assertEqual(os.waitstatus_to_exitcode(status), 0)

    @skipUnless(hasattr(os, "fork"), "needs os.fork")
    def test_a_forked_child_can_get_a_token_while_the_parent_held_the_lock(self):
        client = client_with_expired_token()
        parent_lock = client._lock
        holding = threading.Event()
        release = threading.Event()

        def hold_lock():
            with parent_lock:
                client._exchange = Future()  # an exchange that never finishes
                holding.set()
                release.wait(30)

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        self.assertTrue(holding.wait(10))
        read_end, write_end = os.pipe()
        write_end_open = True

        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                pid = os.fork()
            if pid == 0:  # child
                status = 1
                try:
                    signal.alarm(20)  # a deadlock must not outlive the test
                    token = client.get_access_token(
                        Mock(request=TokenServer(token_ok("CHILD")))
                    )
                    os.write(write_end, token.encode())
                    status = 0
                finally:
                    os._exit(status)

            os.close(write_end)
            write_end_open = False
            deadline = time.monotonic() + 30
            finished = None
            while time.monotonic() < deadline:
                finished, status = os.waitpid(pid, os.WNOHANG)
                if finished:
                    break
                time.sleep(0.01)
            if not finished:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                self.fail("the child deadlocked")

            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
            self.assertEqual(os.read(read_end, 100), b"CHILD")
            # The parent is untouched
            self.assertIs(client._lock, parent_lock)
            self.assertTrue(parent_lock.locked())
            self.assertIsNotNone(client._exchange)
        finally:
            release.set()
            holder.join(10)
            os.close(read_end)
            if write_end_open:
                os.close(write_end)
