import threading

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from openfga_sdk import rest
from openfga_sdk.client import ClientConfiguration
from openfga_sdk.configuration import Configuration
from openfga_sdk.exceptions import ApiException
from openfga_sdk.sync import rest as sync_rest


class _RedirectHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/target":
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(302)
        self.send_header("Location", "/target")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def redirect_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _config(follow_redirects=None):
    if follow_redirects is None:
        return Configuration(api_url="http://127.0.0.1")
    return Configuration(api_url="http://127.0.0.1", follow_redirects=follow_redirects)


def test_follow_redirects_defaults_to_true():
    assert Configuration().follow_redirects is True
    assert ClientConfiguration().follow_redirects is True


def test_client_configuration_passes_follow_redirects():
    assert ClientConfiguration(follow_redirects=False).follow_redirects is False


def test_sync_follows_redirects_by_default(redirect_server):
    client = sync_rest.RESTClientObject(_config())
    try:
        resp = client.request("GET", f"{redirect_server}/start")
        assert resp.status == 200
        assert resp.data == b'{"ok":true}'
    finally:
        client.close()


def test_sync_raises_on_redirect_when_disabled(redirect_server):
    client = sync_rest.RESTClientObject(_config(follow_redirects=False))
    try:
        with pytest.raises(ApiException) as err:
            client.request("GET", f"{redirect_server}/start")
        assert err.value.status == 302
    finally:
        client.close()


@pytest.mark.asyncio
async def test_async_follows_redirects_by_default(redirect_server):
    client = rest.RESTClientObject(_config())
    try:
        resp = await client.request("GET", f"{redirect_server}/start")
        assert resp.status == 200
        assert resp.data == b'{"ok":true}'
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_async_raises_on_redirect_when_disabled(redirect_server):
    client = rest.RESTClientObject(_config(follow_redirects=False))
    try:
        with pytest.raises(ApiException) as err:
            await client.request("GET", f"{redirect_server}/start")
        assert err.value.status == 302
    finally:
        await client.close()


class _Sink:
    """Records every request that reaches the redirect target."""

    def __init__(self):
        self.requests = []


def _make_token_server(status, sink):
    class Target(BaseHTTPRequestHandler):
        def _record(self):
            length = int(self.headers.get("Content-Length") or 0)
            sink.requests.append((self.path, self.rfile.read(length)))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST = _record

        def log_message(self, *args):
            pass

    target = ThreadingHTTPServer(("127.0.0.1", 0), Target)
    target_url = f"http://127.0.0.1:{target.server_address[1]}/stolen"

    class Issuer(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            self.send_response(status)
            self.send_header("Location", target_url)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    issuer = ThreadingHTTPServer(("127.0.0.1", 0), Issuer)
    for server in (target, issuer):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    return issuer, target


def _oauth_config(issuer, config_cls=ClientConfiguration):
    from openfga_sdk.credentials import CredentialConfiguration, Credentials

    url = f"http://127.0.0.1:{issuer.server_address[1]}"
    return config_cls(
        api_url=url,
        follow_redirects=False,
        credentials=Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="id",
                client_secret="topsecret",
                api_issuer=url,
                api_audience="aud",
            ),
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [307, 308])
async def test_async_oauth_token_redirect_not_followed(status):
    from openfga_sdk.client import OpenFgaClient

    sink = _Sink()
    issuer, target = _make_token_server(status, sink)
    client = OpenFgaClient(_oauth_config(issuer))
    try:
        with pytest.raises(ApiException) as err:
            await client.list_stores()
        assert err.value.status == status
        assert sink.requests == []
    finally:
        await client.close()
        issuer.shutdown()
        target.shutdown()


@pytest.mark.parametrize("status", [307, 308])
def test_sync_oauth_token_redirect_not_followed(status):
    from openfga_sdk.sync import OpenFgaClient

    sink = _Sink()
    issuer, target = _make_token_server(status, sink)
    client = OpenFgaClient(_oauth_config(issuer))
    try:
        with pytest.raises(ApiException) as err:
            client.list_stores()
        assert err.value.status == status
        assert sink.requests == []
    finally:
        client.close()
        issuer.shutdown()
        target.shutdown()


def test_telemetry_tolerates_non_mapping_error_body():
    from openfga_sdk.telemetry.attributes import TelemetryAttributes

    for body in ("", "<html>moved</html>", None):
        exc = ApiException(status=302, reason="Found")
        exc.body = body
        attrs = TelemetryAttributes.fromResponse(response=exc)
        assert attrs[TelemetryAttributes.http_response_status_code] == 302


def _make_binary_redirect_server():
    class Handler(BaseHTTPRequestHandler):
        def _respond(self):
            body = b"\xff\xfe\x80 moved"
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _respond

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.asyncio
async def test_async_api_call_redirect_with_binary_body_raises_api_exception():
    from openfga_sdk.client import OpenFgaClient

    server = _make_binary_redirect_server()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    client = OpenFgaClient(ClientConfiguration(api_url=url, follow_redirects=False))
    try:
        with pytest.raises(ApiException) as err:
            await client.list_stores()
        assert err.value.status == 302
    finally:
        await client.close()
        server.shutdown()


def test_sync_api_call_redirect_with_binary_body_raises_api_exception():
    from openfga_sdk.sync import OpenFgaClient

    server = _make_binary_redirect_server()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    client = OpenFgaClient(ClientConfiguration(api_url=url, follow_redirects=False))
    try:
        with pytest.raises(ApiException) as err:
            client.list_stores()
        assert err.value.status == 302
    finally:
        client.close()
        server.shutdown()


@pytest.mark.parametrize("value", [0, 1, None, "false", "true"])
def test_follow_redirects_must_be_a_bool(value):
    from openfga_sdk.exceptions import FgaValidationException

    config = Configuration(api_url="http://127.0.0.1", follow_redirects=value)
    with pytest.raises(FgaValidationException):
        config.is_valid()


@pytest.mark.parametrize("value", [True, False])
def test_follow_redirects_accepts_a_bool(value):
    Configuration(api_url="http://127.0.0.1", follow_redirects=value).is_valid()


def _make_binary_status_server(status):
    class Handler(BaseHTTPRequestHandler):
        def _respond(self):
            body = b"\xff\xfe\x80 oops"
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _respond

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503])
async def test_async_api_call_error_with_binary_body_raises_service_exception(status):
    from openfga_sdk.client import OpenFgaClient
    from openfga_sdk.configuration import RetryParams
    from openfga_sdk.exceptions import RateLimitExceededError, ServiceException

    server = _make_binary_status_server(status)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    client = OpenFgaClient(
        ClientConfiguration(api_url=url, retry_params=RetryParams(max_retry=0))
    )
    try:
        with pytest.raises((RateLimitExceededError, ServiceException)) as err:
            await client.list_stores()
        assert err.value.status == status
    finally:
        await client.close()
        server.shutdown()


@pytest.mark.parametrize("status", [429, 503])
def test_sync_api_call_error_with_binary_body_raises_service_exception(status):
    from openfga_sdk.client.configuration import ClientConfiguration as CC
    from openfga_sdk.configuration import RetryParams
    from openfga_sdk.exceptions import RateLimitExceededError, ServiceException
    from openfga_sdk.sync import OpenFgaClient

    server = _make_binary_status_server(status)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    client = OpenFgaClient(CC(api_url=url, retry_params=RetryParams(max_retry=0)))
    try:
        with pytest.raises((RateLimitExceededError, ServiceException)) as err:
            client.list_stores()
        assert err.value.status == status
    finally:
        client.close()
        server.shutdown()
