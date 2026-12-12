"""The base of every API model that is read but never changed after it is built."""

from pydantic import BaseModel

__all__ = ["ApiModel"]


class ApiModel(BaseModel, frozen=True):
    """A frozen model, so a request or a response cannot be changed once validated.

    Copy it with ``model_copy(update=...)`` to change a field.
    """
