from arkod.api.errors import error_response


def test_not_found_error_matches_contract():
    body = error_response("NOT_FOUND", "Задача не найдена.", "req-123")

    assert body == {
        "error": {
            "code": "NOT_FOUND",
            "message": "Задача не найдена.",
            "details": [],
            "request_id": "req-123",
        }
    }