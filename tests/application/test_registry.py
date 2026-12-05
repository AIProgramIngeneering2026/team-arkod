
import pytest

from arkod.application.registry import Registry, UnknownOperationError


class FakeTool:
    def __init__(self, name):
        self.name = name


def test_registry_duplicate_registration_preserves_original_tool():
    # Arrange
    registry = Registry()
    first, second = FakeTool("t"), FakeTool("t")
    registry.register(first)

    # Act / Assert
    with pytest.raises(ValueError):
        registry.register(second)

    assert registry.get("t") is first


def test_registry_unknown_operation_error_contains_operation_name():
    # Arrange / Act / Assert
    with pytest.raises(UnknownOperationError) as exc:
        Registry().get("nope")

    assert exc.value.code == "unknown_operation"
    assert exc.value.operation == "nope"


@pytest.mark.parametrize("name", ["", " ", "compare_teams"])
def test_registry_empty_registry_rejects_operation_lookup(name):
    # Arrange
    registry = Registry()

    # Act / Assert
    with pytest.raises(UnknownOperationError):
        registry.get(name)


def test_registry_operation_lookup_is_case_sensitive():
    # Arrange
    registry = Registry()
    registry.register(FakeTool("compare_teams"))

    # Act / Assert
    with pytest.raises(UnknownOperationError):
        registry.get("Compare_Teams")


def test_registry_none_operation_is_rejected_as_unknown():
    # Arrange / Act / Assert
    with pytest.raises(UnknownOperationError):
        Registry().get(None)


def test_registry_instances_keep_registered_tools_isolated():
    # Arrange
    first_registry, second_registry = Registry(), Registry()
    first_registry.register(FakeTool("t"))

    # Act / Assert
    with pytest.raises(UnknownOperationError):
        second_registry.get("t")


def test_registry_multiple_tools_are_registered_and_retrieved_independently():
    # Arrange
    registry = Registry()
    first_tool, second_tool = FakeTool("a"), FakeTool("b")

    # Act
    registry.register(first_tool)
    registry.register(second_tool)

    # Assert
    assert registry.get("a") is first_tool
    assert registry.get("b") is second_tool
