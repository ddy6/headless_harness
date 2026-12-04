from uuid import uuid4

import pytest

from harness.actor import ACTOR_MODE, ActorUnavailable, require_actor


def test_runtime_channel_is_unavailable_even_with_native_looking_shell_fields(monkeypatch):
    thread = str(uuid4())
    monkeypatch.setenv("CODEX_THREAD_ID", thread)
    monkeypatch.setenv("HARNESS_GENERATION", "1")
    assert ACTOR_MODE == "operator-only"
    with pytest.raises(ActorUnavailable, match="Authenticated runtime actor channel unavailable"):
        require_actor()
    with pytest.raises(ActorUnavailable) as error:
        require_actor({"thread_id": thread, "epoch": 1, "operator": True})
    assert thread not in str(error.value)
