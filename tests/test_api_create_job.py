import pytest
from pydantic import ValidationError

from arkod.api.schemas import CreateJobRequest


@pytest.mark.parametrize("operation", ["compare_teams", "predict_outcome"])
def test_accepts_supported_operation(operation):
    request = CreateJobRequest.model_validate({
        "operation": operation,
        "match_id": 123,
    })

    assert request.operation == operation
    assert request.match_id == 123


@pytest.mark.parametrize(("changes", "field"), [
    ({"operation": "unknown"}, "operation"),
    ({"match_id": 0}, "match_id"),
    ({"match_id": "123"}, "match_id"),
    ({"match_id": True}, "match_id"),
    ({"owner_id": "oleg"}, "owner_id"),
])
def test_rejects_invalid_field(changes, field):
    body = {"operation": "compare_teams", "match_id": 123, **changes}

    with pytest.raises(ValidationError) as exc:
        CreateJobRequest.model_validate(body)

    assert exc.value.errors()[0]["loc"] == (field,)