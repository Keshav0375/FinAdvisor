import pytest


@pytest.mark.integration
def test_ci_control_fails() -> None:
    total = 1 + 1
    assert total == 3
