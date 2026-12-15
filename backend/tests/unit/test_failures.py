import pytest
from pydantic_ai.exceptions import (
    FallbackExceptionGroup,
    ModelContextWindowExceededError,
    OutputTokenLimitExceeded,
)

from hivegent.failures import describe_failure


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (
            ModelContextWindowExceededError("m", "secret"),
            "The conversation is too long",
        ),
        (
            FallbackExceptionGroup(
                "secret", [ModelContextWindowExceededError("m", "secret")]
            ),
            "The conversation is too long",
        ),
        (
            ExceptionGroup("secret", [OutputTokenLimitExceeded("secret")]),
            "The response reached the length limit",
        ),
        (RuntimeError("secret"), "The response failed"),
    ],
)
def test_describes_a_failure_by_its_kind_alone(error: BaseException, text: str) -> None:
    described = describe_failure(error)

    assert described.startswith(text)
    assert "(Reference: " in described
    assert "secret" not in described
