"""What a failed chat run tells its user, without the internals of its error."""

import logging
from secrets import token_hex

from pydantic_ai.exceptions import (
    ContentFilterError,
    ModelAuthenticationError,
    ModelConnectionError,
    ModelContextWindowExceededError,
    ModelNotFoundError,
    ModelQuotaExceededError,
    ModelRateLimitError,
    ModelRequestRejectedError,
    ModelRequestTimeout,
    ModelUnavailableError,
    OutputTokenLimitExceeded,
    RunTimedOut,
    UsageLimitExceeded,
)

from .shared.l10n import Localized

__all__ = ["describe_failure"]

logger = logging.getLogger(__name__)

_BUSY = Localized(
    en="The language model is busy. Please try again shortly.",
    de="Das Sprachmodell ist ausgelastet. Bitte versuchen Sie es gleich erneut.",
)
_UNREACHABLE = Localized(
    en="The language model did not respond. Please try again.",
    de="Das Sprachmodell hat nicht geantwortet. Bitte versuchen Sie es erneut.",
)
_TOO_LONG = Localized(
    en="The conversation is too long for the language model. Please compact it or start a new one.",
    de="Die Konversation ist zu lang für das Sprachmodell. Bitte komprimieren Sie sie oder beginnen Sie eine neue.",
)
_CUT_OFF = Localized(
    en="The response reached the length limit of the language model. Please try again.",
    de="Die Antwort hat das Längenlimit des Sprachmodells erreicht. Bitte versuchen Sie es erneut.",
)
_EXHAUSTED = Localized(
    en="The response reached the limits of a turn.",
    de="Die Antwort hat die Grenzen eines Durchgangs erreicht.",
)
_REFUSED = Localized(
    en="The language model refused the request.",
    de="Das Sprachmodell hat die Anfrage abgelehnt.",
)
_MISCONFIGURED = Localized(
    en="The language model is not set up correctly. Please contact the operators.",
    de="Das Sprachmodell ist nicht richtig eingerichtet. Bitte wenden Sie sich an den Betrieb.",
)
_FAILED = Localized(
    en="The response failed. Please try again.",
    de="Die Antwort ist fehlgeschlagen. Bitte versuchen Sie es erneut.",
)


def _reason(error: BaseException) -> Localized[str]:
    """What failed, told by the kind of *error* alone, the generic failure for any kind not listed.

    A group, such as a ``FallbackExceptionGroup`` or a task group's, failed with its last error.
    """
    match error:
        case BaseExceptionGroup(exceptions=[*_, last]):
            return _reason(last)
        case ModelRateLimitError() | ModelUnavailableError():
            return _BUSY
        case ModelConnectionError() | ModelRequestTimeout() | RunTimedOut():
            return _UNREACHABLE
        case ModelContextWindowExceededError():
            return _TOO_LONG
        case (
            ModelAuthenticationError()
            | ModelNotFoundError()
            | ModelQuotaExceededError()
        ):
            return _MISCONFIGURED
        case ContentFilterError() | ModelRequestRejectedError():
            return _REFUSED
        case OutputTokenLimitExceeded():
            return _CUT_OFF
        case UsageLimitExceeded():
            return _EXHAUSTED
        case _:
            return _FAILED


def _referenced(reason: Localized[str], reference: str) -> Localized[str]:
    return Localized(
        en=f"{reason.en} (Reference: {reference})",
        de=f"{reason.de} (Referenz: {reference})",
    )


def describe_failure(error: BaseException) -> str:
    """Log *error* under a new reference and tell the user what failed, in their language, naming the reference.

    The text depends on the kind of the error alone, so nothing it carries, such
    as a provider's response, reaches the user, while the reference finds the
    error in the log.

    Examples:
        >>> describe_failure(RuntimeError("secret")).startswith("The response failed.")
        True
    """
    reference = token_hex(4)
    logger.error("Chat run failed, reference %s", reference, exc_info=error)

    return _referenced(_reason(error), reference).current
