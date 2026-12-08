import json
from types import SimpleNamespace

import pytest

from harness import self_test

READY = b"HARNESS_READY "
REPLY = b"HARNESS_REPLY "
ENGINEER_TITLE = b"\x1b]0;engineer\x07"


def record(prefix, data, ending=b"\n"):
    return prefix + json.dumps(data).encode("ascii") + ending


@pytest.fixture
def read_response(monkeypatch):
    def response(*chunks, prefix, **kwargs):
        tape = iter((*chunks, b""))
        fd = 42

        def read(actual_fd, size):
            assert actual_fd == fd and size > 0
            return next(tape)

        def select(readers, writers, errors, timeout):
            assert readers == [fd] and not writers and not errors and timeout > 0
            return readers, [], []

        monkeypatch.setattr(self_test, "os", SimpleNamespace(read=read))
        monkeypatch.setattr(self_test, "select", SimpleNamespace(select=select))
        monkeypatch.setattr(self_test, "time", SimpleNamespace(monotonic=lambda: 100))
        return self_test.response(fd, prefix, **kwargs)

    return response


@pytest.mark.parametrize(
    ("seat", "role", "ending"),
    [("engine", "engineer", b"\r\n"), ("review", "integrator", b"\n")],
)
def test_ready_accepts_exact_roles_split_across_reads(read_response, seat, role, ending):
    ready = {"seat": seat, "role": role}
    title = b"\x1b]0;" + role.encode("ascii") + b"\x07"
    line = title + record(READY, ready, ending)
    assert (
        read_response(
            b"startup message\r",
            b"\n",
            *(bytes((byte,)) for byte in line),
            prefix=READY,
            role=role,
        )
        == ready
    )


@pytest.mark.parametrize(
    ("lead", "ending"),
    [
        (b"", b"\n"),
        (b"\x1b]0;integrator\x07", b"\n"),
        (b"\x1b]2;engineer\x07", b"\n"),
        (b"\x1b]0;engineer\x1b\\", b"\n"),
        (ENGINEER_TITLE + b"\n", b"\n"),
        (ENGINEER_TITLE + b" ", b"\n"),
        (b"echo " + ENGINEER_TITLE, b"\n"),
        (b"progress\r" + ENGINEER_TITLE, b"\n"),
        (ENGINEER_TITLE, b"\r"),
        (ENGINEER_TITLE, b""),
    ],
    ids=[
        "bare",
        "wrong-role",
        "wrong-osc",
        "wrong-terminator",
        "previous-line",
        "not-adjacent",
        "incidental",
        "carriage-return",
        "no-lf",
        "partial",
    ],
)
def test_ready_rejects_unframed_or_unterminated_records(read_response, lead, ending):
    with pytest.raises(self_test.SelfTestError, match="HARNESS_READY"):
        read_response(
            lead,
            record(READY, {"seat": "engine", "role": "engineer"}, ending),
            prefix=READY,
            role="engineer",
        )


def test_ready_skips_unframed_echo_before_the_real_record(read_response):
    echo = record(READY, {"seat": "echo", "role": "engineer"})
    actual = {"seat": "engine", "role": "engineer"}
    assert (
        read_response(
            echo,
            b"progress\r" + ENGINEER_TITLE + echo,
            ENGINEER_TITLE + record(READY, actual),
            prefix=READY,
            role="engineer",
        )
        == actual
    )


def test_reply_skips_echo_and_only_accepts_a_bare_physical_line(read_response):
    echo = record(REPLY, ["review", "echo"])
    actual = ["review", "input-for-review"]
    line = record(REPLY, actual, b"\r\n")
    assert (
        read_response(
            b"input-for-review\r\n",
            b"echoed text " + echo,
            b"progress\r" + echo,
            ENGINEER_TITLE + echo,
            line[:8],
            line[8:-1],
            line[-1:],
            prefix=REPLY,
        )
        == actual
    )


@pytest.mark.parametrize("ending", [b"", b"\r"], ids=["partial", "no-lf"])
def test_reply_requires_a_newline(read_response, ending):
    with pytest.raises(self_test.SelfTestError, match="HARNESS_REPLY"):
        read_response(record(REPLY, ["review", "input-for-review"], ending), prefix=REPLY)
