from unittest.mock import patch

import pytest

from openfga_sdk.configuration import Configuration
from openfga_sdk.sync.api_client import ApiClient
from openfga_sdk.sync.open_fga_api import OpenFgaApi


def _api_client() -> ApiClient:
    return ApiClient(Configuration(api_url="http://api.fga.example"))


def test_with_block_closes_the_api_client():
    api_client = _api_client()

    with patch.object(api_client, "close") as close:
        with OpenFgaApi(api_client) as api:
            assert isinstance(api, OpenFgaApi)

    close.assert_called_once_with()


def test_with_block_closes_the_api_client_and_keeps_the_original_error():
    api_client = _api_client()

    with patch.object(api_client, "close") as close:
        with pytest.raises(RuntimeError, match="boom"):
            with OpenFgaApi(api_client):
                raise RuntimeError("boom")

    close.assert_called_once_with()
