from datetime import datetime, timezone

import pytest

from openfga_sdk import ReadResponse, RelationshipCondition, Tuple, TupleKey
from openfga_sdk.client.models import ClientTuple, ClientWriteRequest


@pytest.mark.parametrize(
    "condition",
    [
        None,
        RelationshipCondition(name="during_business_hours"),
        RelationshipCondition(name="in_region", context={"region": "eu"}),
    ],
)
def test_read_tuple_key_round_trips_through_a_write_request(condition):
    key = TupleKey(
        user="user:anne", relation="viewer", object="document:1", condition=condition
    )
    response = ReadResponse(
        tuples=[Tuple(key=key, timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc))],
        continuation_token="",
    )

    item = ClientTuple.from_tuple_key(response.tuples[0].key)

    assert isinstance(item, ClientTuple)
    assert ClientWriteRequest(writes=[item]).writes_tuple_keys.tuple_keys == [key]


def test_editing_converted_condition_leaves_read_key_unchanged():
    key = TupleKey(
        user="user:anne",
        relation="viewer",
        object="document:1",
        condition=RelationshipCondition(name="in_regions", context={"regions": ["eu"]}),
    )

    item = ClientTuple.from_tuple_key(key)
    item.object = "document:copy"
    item.condition.name = "allowed_regions"
    item.condition.context["regions"].append("us")

    written = ClientWriteRequest(writes=[item]).writes_tuple_keys.tuple_keys[0]
    assert written.object == "document:copy"
    assert written.condition.name == "allowed_regions"
    assert written.condition.context == {"regions": ["eu", "us"]}

    assert key.object == "document:1"
    assert key.condition.name == "in_regions"
    assert key.condition.context == {"regions": ["eu"]}
