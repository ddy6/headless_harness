"""Fail closed for actor-scoped runtime operations on the current topology."""

from collections.abc import Mapping
from typing import NoReturn

ACTOR_MODE = "operator-only"


class ActorUnavailable(ValueError):
    """The runtime has no supported authenticated actor channel."""


class JobUnavailable(ValueError):
    """No qualified controller provides the requested operation."""


def require_actor(claims: Mapping[str, object] | None = None) -> NoReturn:
    """Reject runtime mutation until an authenticated native channel is available.

    Caller-supplied claims and shell environment values provide context only.
    Operator configuration and inspection have separate entry points.
    """
    raise ActorUnavailable(
        "Authenticated runtime actor channel unavailable. Runtime mutation is disabled."
    )
