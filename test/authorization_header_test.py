import json
import threading

from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import urllib3

from openfga_sdk import rest
from openfga_sdk.api_client import ApiClient
from openfga_sdk.client import ClientConfiguration
from openfga_sdk.client.client import OpenFgaClient
from openfga_sdk.client.models.check_request import ClientCheckRequest
from openfga_sdk.configuration import Configuration
from openfga_sdk.credentials import CredentialConfiguration, Credentials
from openfga_sdk.exceptions import UnauthorizedException
from openfga_sdk.oauth2 import OAuth2Client
from openfga_sdk.sync import rest as sync_rest
from openfga_sdk.sync.api_client import ApiClient as SyncApiClient
from openfga_sdk.sync.client.client import OpenFgaClient as SyncOpenFgaClient
from openfga_sdk.sync.oauth2 import OAuth2Client as SyncOAuth2Client


STORE_ID = "01YCP46JKYM8FJCQ37NMBYHE5X"
MODEL_ID = "01GXSA8YR785C4FYS3C0RTG7B1"
API_URL = "http://api.fga.example"
TOKEN_ISSUER = "token.fga.example"
AGE_GUARD_SECONDS = 300
HEADER_CASINGS = ["Authorization", "authorization", "AUTHORIZATION", "AuThOrIzAtIoN"]


class _Clock:
    def __init__(self) -> None:
        self._now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


def _make_response(body: dict, status: int = 200) -> rest.RESTResponse:
    headers = urllib3.response.HTTPHeaderDict({"content-type": "application/json"})
    raw = json.dumps(body).encode()
    obj = urllib3.HTTPResponse(raw, headers, status, preload_content=False)
    return rest.RESTResponse(obj, obj.data)


def _check_request() -> ClientCheckRequest:
    return ClientCheckRequest(user="user:anne", relation="viewer", object="document:1")


def _api_token_config(
    api_url: str = API_URL,
    headers: dict[str, str] | None = None,
) -> ClientConfiguration:
    return ClientConfiguration(
        api_url=api_url,
        store_id=STORE_ID,
        authorization_model_id=MODEL_ID,
        credentials=Credentials(
            method="api_token",
            configuration=CredentialConfiguration(api_token="APITOKEN"),
        ),
        headers=headers,
    )


def _auth_headers(headers: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() == "authorization"}


def _client_credentials_config(
    api_url: str = API_URL,
    headers: dict[str, str] | None = None,
) -> ClientConfiguration:
    return ClientConfiguration(
        api_url=api_url,
        store_id=STORE_ID,
        authorization_model_id=MODEL_ID,
        credentials=Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                api_issuer=TOKEN_ISSUER,
                api_audience=f"{API_URL}/",
                client_id="client-id",
                client_secret="client-secret",
            ),
        ),
        headers=headers,
    )


class _WireHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.received_auth.append(self.headers.get_all("Authorization") or [])
        body = b'{"allowed":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def wire_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _WireHandler)
    server.received_auth = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    prefix = API_URL[:7]
    yield f"{prefix}127.0.0.1:{server.server_address[1]}", server.received_auth
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
