"""Private JSON-lines terminal controls for one explicitly selected CLI process."""

import json
import re

from . import __version__, dashboard_config, dashboard_terminal, domains, store, teams
from .confirmations import Confirmations


class SetupRefused(dashboard_terminal.TerminalControlError):
    """A consumed, matching review that never crossed the intent boundary."""

    def __init__(self, identity, ticket, message):
        super().__init__("conflict", message)
        self.identity = identity
        self.ticket = ticket


MAX_LINE = 64 * 1024
_COMMON = {"schema", "id", "op"}
_FIELDS = {
    "hello": (set(), set()),
    "workspace-inspect": ({"path"}, set()),
    "workspace-preview": ({"path", "identity", "action", "value"}, set()),
    "workspace-apply": ({"path", "identity", "ticket"}, set()),
    "workspace-receipt": ({"path", "identity", "ticket"}, set()),
    "team-refresh": ({"deployment", "worktree_key", "seat", "action", "name"}, {"ticket"}),
    "preview-name": ({"deployment", "worktree_key", "seat", "action", "name"}, {"new"}),
    "apply-name": ({"deployment", "worktree_key", "seat", "ticket"}, set()),
    "seat-access": ({"deployment", "worktree_key", "seat"}, set()),
    "preview-access": (
        {"deployment", "worktree_key", "seat", "mode", "github_git", "github_api"},
        set(),
    ),
    "apply-access": ({"deployment", "worktree_key", "seat", "ticket"}, set()),
    "cancel-access": ({"deployment", "worktree_key", "seat", "ticket"}, set()),
    "list-domains": ({"deployment", "worktree_key"}, set()),
    "preview-domains": ({"deployment", "worktree_key", "action", "hostname"}, set()),
    "confirm-domains": ({"deployment", "worktree_key", "ticket"}, set()),
    "cancel-domains": ({"deployment", "worktree_key", "ticket"}, set()),
    "preview-terminal": ({"deployment", "worktree_key", "seat"}, {"access"}),
    "confirm": ({"ticket"}, set()),
}
_SEAT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def _short(value, limit):
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= limit
        and value.isprintable()
    )


def _object(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate JSON field.")
    return values


def _nonfinite(_):
    raise ValueError("Non-finite JSON value.")


class Session:
    def __init__(self, *, tickets=None, host_problem=None):
        self.tickets = Confirmations() if tickets is None else tickets
        self.names = Confirmations()
        self.workspace_review = None
        self.host_problem = host_problem
        self.negotiated = False
        self.seen = set()

    def _dispatch(self, request, operation):
        if type(request.get("schema")) is not int or request["schema"] != 1:
            raise ValueError("Use schema 1 for terminal controls.")
        if operation not in _FIELDS:
            raise ValueError("Unknown terminal control operation.")
        required, optional = _FIELDS[operation]
        fields = request.keys() - _COMMON
        if required - fields or fields - (required | optional):
            raise ValueError("The request fields do not match this operation.")
        if self.negotiated == (operation == "hello"):
            raise ValueError("Send hello once, before any other operation.")
        if operation == "hello":
            actions, reason = (
                ([], self.host_problem) if self.host_problem else dashboard_terminal.capabilities()
            )
            self.negotiated = True
            return {
                "protocol": 1,
                **(
                    {"network_domains": True, "workspace_protocol": 1}
                    if not self.host_problem
                    else {}
                ),
                "cli_version": __version__,
                "terminal_actions": actions,
                "reason": reason,
            }
        if operation.startswith("workspace-"):
            from .workspace import control

            return control(self, request)
        if operation == "confirm":
            if not _short(request["ticket"], 128):
                raise ValueError("Use the ticket from this session's terminal preview.")
            return self.tickets.perform(request["ticket"]).result()
        if not _short(request["deployment"], 128) or not _short(request["worktree_key"], 128):
            raise ValueError("Choose an exact deployment and configuration worktree from Teams.")
        if operation == "team-refresh":
            from . import refresh

            return refresh.control(
                (request["deployment"], request["worktree_key"], request["seat"]), request
            )
        if operation.endswith("-name"):
            from . import named

            target = (request["deployment"], request["worktree_key"], request["seat"])
            if not _short(target[2], 128) or not _SEAT.fullmatch(target[2]):
                raise ValueError("Choose a seat from Teams.")
            if operation == "apply-name":
                if not _short(request["ticket"], 128):
                    raise ValueError("Missing shortcut ticket.")
                result = self.names.perform(request["ticket"], target=target)
                if result is None:
                    raise store.StateConflict("Review the shortcut again.")
                return result
            repo = teams.selected_worktree(*target[:2])
            view = named.proposal(
                repo, target[2], request["action"], request["name"], request.get("new")
            )

            def save():
                receipt = named.apply(teams.selected_worktree(*target[:2]), view)
                return {
                    "state": "saved" if view["action"] != "unlink" else "unlinked",
                    "revision": receipt["revision"],
                }

            return {"ticket": self.names.offer(target, save, expires_in=120), "proposal": view}
        if operation.endswith("-access"):
            from . import repository_access as access

            repo = teams.selected_worktree(request["deployment"], request["worktree_key"])
            seat = request["seat"]
            if not isinstance(seat, str) or not _SEAT.fullmatch(seat):
                raise ValueError("Choose a configured root.")
            if operation == "seat-access":
                return access.inspect(repo, seat)
            if operation == "preview-access":
                toggles = [request["github_git"], request["github_api"]]
                if any(v not in ("on", "off") for v in toggles):
                    raise ValueError("Choose on or off for each HTTPS host.")
                return access.preview(
                    repo,
                    seat,
                    request["mode"],
                    [h for h, v in zip(access.HOSTS, toggles) if v == "on"],
                )
            return access.finish(repo, seat, request["ticket"], cancel=operation == "cancel-access")
        if operation.endswith("-domains"):
            if self.host_problem:
                raise dashboard_terminal.TerminalControlError("unavailable", self.host_problem)
            repo = teams.selected_worktree(request["deployment"], request["worktree_key"])
            if operation == "list-domains":
                return domains.inspect(repo)
            if operation == "preview-domains":
                return domains.preview(repo, request["action"], request["hostname"])
            return domains.finish(repo, request["ticket"], cancel=operation == "cancel-domains")
        if not isinstance(request["seat"], str) or not _SEAT.fullmatch(request["seat"]):
            raise ValueError("Choose a valid seat alias.")
        if "access" in request and request["access"] not in (
            "read-only",
            "workspace-write",
            "operator-controlled",
        ):
            raise ValueError("Choose read-only or workspace write for this fresh launch.")
        if self.host_problem:
            raise dashboard_terminal.TerminalControlError("unavailable", self.host_problem)
        try:
            review = dashboard_config.preview_terminal(
                (request["deployment"], request["worktree_key"]),
                request["seat"],
                access=request.get("access"),
            )
        except Exception as error:
            raise dashboard_terminal.failure(error) from None
        ticket = dashboard_terminal.offer(self.tickets, review)
        return {
            "ticket": ticket,
            "expires_in_seconds": dashboard_terminal.TICKET_SECONDS,
            "proposal": review.proposal,
        }

    def handle(self, request):
        if not isinstance(request, dict) or not _short(identifier := request.get("id"), 64):
            return None
        operation = request.get("op")
        operation = operation if _short(operation, 32) else None
        reply = {"schema": 1, "id": identifier, "op": operation}
        try:
            if identifier in self.seen:
                raise ValueError("The request ID was already used on this session.")
            self.seen.add(identifier)
            result = self._dispatch(request, operation)
        except SetupRefused as error:
            return {
                **reply,
                "ok": False,
                "error": dict(
                    category=error.category,
                    message=str(error),
                    intent="not_started",
                    identity=error.identity,
                    ticket=error.ticket,
                ),
            }
        except dashboard_terminal.TerminalControlError as error:
            category, message = error.category, str(error)
        except store.StateConflict as error:
            category, message = "conflict", str(error)
        except ValueError as error:
            category, message = "validation", str(error)
        except Exception:
            category, message = (
                "unavailable",
                "The terminal control service could not complete the request.",
            )
        else:
            return {**reply, "ok": True, "result": result}
        return {**reply, "ok": False, "error": {"category": category, "message": message}}


def _stream(reader, writer, session):
    while frame := reader.readline(MAX_LINE + 1):
        if len(frame) > MAX_LINE or not frame.endswith(b"\n"):
            return
        try:
            request = json.loads(
                frame.decode("utf-8"), object_pairs_hook=_object, parse_constant=_nonfinite
            )
        except (ValueError, RecursionError):
            return
        reply = session.handle(request)
        if reply is None:
            return
        encoded = (store.encoded(reply) + "\n").encode("ascii")
        if len(encoded) > MAX_LINE:
            # A failed write cannot attest to any terminal outcome.
            return
        try:
            writer.write(encoded)
            writer.flush()
        except BrokenPipeError:
            return


def serve(reader, writer):
    _stream(reader, writer, Session())
    return 0
