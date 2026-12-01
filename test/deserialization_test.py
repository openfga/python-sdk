from unittest.mock import MagicMock

import pytest

from openfga_sdk.api_client import ApiClient
from openfga_sdk.configuration import Configuration
from openfga_sdk.exceptions import FgaValidationException
from openfga_sdk.rest import RESTResponse


def rest_response(data: bytes) -> RESTResponse:
    response = MagicMock()
    response.status = 200
    response.reason = "OK"
    return RESTResponse(response=response, data=data)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,response_type",
    [
        pytest.param(b'{"allowed": "false"}', "CheckResponse", id="bool-as-string"),
        pytest.param(b'{"allowed": 1}', "CheckResponse", id="bool-as-number"),
        pytest.param(b"not json", "CheckResponse", id="non-json-object"),
        pytest.param(
            b'{"objects": "doc:1"}', "ListObjectsResponse", id="list-as-string"
        ),
        pytest.param(b'{"objects": [1]}', "ListObjectsResponse", id="string-as-number"),
    ],
)
async def test_async_response_wrong_types_raise_validation_error(body, response_type):
    async with ApiClient(Configuration(api_url="http://example.com")) as client:
        with pytest.raises(FgaValidationException):
            client.deserialize(rest_response(body), response_type)


@pytest.mark.asyncio
async def test_async_response_correct_types_still_deserialize():
    async with ApiClient(Configuration(api_url="http://example.com")) as client:
        check = client.deserialize(
            rest_response(b'{"allowed": false}'), "CheckResponse"
        )
        objects = client.deserialize(
            rest_response(b'{"objects": ["doc:1"]}'), "ListObjectsResponse"
        )

    assert check.allowed is False
    assert objects.objects == ["doc:1"]
