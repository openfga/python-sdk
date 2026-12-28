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
