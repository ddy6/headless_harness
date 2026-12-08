"""Loopback-only dashboard transport and process-local one-use confirmations."""

import secrets
import threading
from collections import OrderedDict
from html import escape
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl

from . import dashboard_config, dashboard_forms, teams, usage, usage_dashboard
from .install import InstallConflict
from .library import LibraryConflict
from .store import StateConflict, UnresolvedEffect


class Confirmations:
    def __init__(self):
        self.items = OrderedDict()
        self.lock = threading.Lock()

    def offer(self, target, intent):
        with self.lock:
            if len(self.items) >= 64:
                removable = next(
                    (key for key, item in self.items.items() if item["state"] != "running"), None
                )
                if removable is None:
                    raise StateConflict("Other dashboard requests are in progress.")
                del self.items[removable]
            token = secrets.token_urlsafe(24)
            self.items[token] = {"target": target, "intent": intent, "state": "new"}
            return token

    def perform(self, target, token):
        with self.lock:
            item = self.items.get(token)
            if not item or item["target"] != target:
                raise StateConflict(
                    "This confirmation is unavailable. Review the current team before requesting another action."
                )
            if item["state"] == "running":
                raise StateConflict("This action is already in progress.")
            if item["state"] == "finished":
                return item["receipt"]
            item["state"] = "running"
            intent = item.pop("intent")
        lineage = intent["archive"]["row"]["lineage"] if "archive" in intent else None
        receipt = (
            500,
            "The action could not be confirmed. Inspect the team before continuing.",
            lineage,
        )
        try:
            receipt = (200, dashboard_config.apply(*target, intent), lineage)
        except teams._ERRORS as error:
            receipt = (_status(error), str(error), lineage)
        finally:
            with self.lock:
                item.update(state="finished", receipt=receipt)
        return receipt


def _status(error):
    if isinstance(error, (StateConflict, InstallConflict, LibraryConflict, UnresolvedEffect)):
        return 409
    return 400 if isinstance(error, ValueError) else 503


def server(*, controls=True):
    from .teams_dashboard import render

    prefix = "/" + secrets.token_urlsafe(24) + "/"
    cookie = secrets.token_urlsafe(32)
    tickets = Confirmations()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # The capability URL stays out of access logs.

        def _route(self):
            host = f"127.0.0.1:{self.server.server_port}"
            if (
                self.client_address[0] != "127.0.0.1"
                or self.headers.get_all("Host") != [host]
                or not self.path.startswith(prefix)
                or "?" in self.path
            ):
                self.send_error(404)
                return None
            return self.path[len(prefix) :]

        def _html(self, status, document):
            body = document.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "same-origin" if controls else "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            forms = "'self'" if controls else "'none'"
            self.send_header(
                "Content-Security-Policy",
                f"default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action {forms}",
            )
            if controls:
                self.send_header(
                    "Set-Cookie",
                    f"harness_dashboard={cookie}; HttpOnly; SameSite=Strict; Path={prefix}",
                )
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            route = self._route()
            if route is None:
                return
            parts = route.split("/")
            try:
                if route in ("", "archived"):
                    archived = route == "archived"
                    report, directories = teams.snapshot(archived=archived)
                    document = render(
                        report, controls=controls, directories=directories, archived=archived
                    )
                elif len(parts) == 2 and parts[0] == "usage":
                    identifier = parts[1]
                    report, directories = teams.snapshot(deployment=identifier)
                    if identifier not in directories:
                        self.send_error(404)
                        return
                    team = next(t for t in report["teams"] if t["deployment"] == identifier)
                    data = usage.report(directories[identifier])
                    document = usage_dashboard.render(
                        [{**data, "label": team["repository"]}],
                        "team",
                        navigation='<nav><a href="../">Back to Teams</a></nav>',
                    )
                elif controls and len(parts) == 4 and parts[0] == "team" and parts[-1] == "library":
                    document = dashboard_forms.saved(teams.selected_worktree(parts[1], parts[2]))
                elif (
                    controls
                    and parts[0] == "team"
                    and (
                        len(parts) == 4
                        and parts[-1] == ""
                        or len(parts) == 5
                        and parts[-2] == "role"
                    )
                ):
                    repo = teams.selected_worktree(parts[1], parts[2])
                    document = dashboard_forms.manage(repo, parts[4] if len(parts) == 5 else None)
                else:
                    self.send_error(404)
                    return
            except teams._ERRORS as error:
                self._html(
                    _status(error),
                    dashboard_forms.page(
                        "Team unavailable",
                        f"<p>{escape(str(error))}</p>",
                        back=prefix,
                        label="All teams",
                    ),
                )
                return
            self._html(200, document)

        def do_POST(self):
            route = self._route()
            if route is None:
                return
            parts = route.split("/")
            if (
                not controls
                or len(parts) != 4
                or parts[0] != "team"
                or parts[3] not in ("preview", "confirm")
            ):
                self.send_error(404)
                return
            jar = SimpleCookie()
            try:
                jar.load(self.headers.get("Cookie", ""))
            except (ValueError, CookieError):
                self.send_error(403)
                return
            observed = jar.get("harness_dashboard")
            if (
                self.headers.get_all("Origin") != [f"http://127.0.0.1:{self.server.server_port}"]
                or observed is None
                or observed.value != cookie
            ):
                self.send_error(403)
                return
            if self.headers.get("Transfer-Encoding") is not None or self.headers.get_all(
                "Content-Type"
            ) != ["application/x-www-form-urlencoded"]:
                self.send_error(415)
                return
            lengths = self.headers.get_all("Content-Length") or []
            if (
                len(lengths) != 1
                or not lengths[0].isascii()
                or not lengths[0].isdigit()
                or len(lengths[0]) > 6
                or not 0 < int(lengths[0]) <= 262144
            ):
                self.send_error(413)
                return
            target = (parts[1], parts[2])
            back, back_label = "./", "Back to team"
            try:
                self.connection.settimeout(5)
                data = self.rfile.read(int(lengths[0]))
                if len(data) != int(lengths[0]):
                    raise ValueError("The submitted form was incomplete.")
                pairs = parse_qsl(
                    data.decode("utf-8"),
                    keep_blank_values=True,
                    strict_parsing=True,
                    errors="strict",
                    max_num_fields=10,
                )
                values = dict(pairs)
                if len(values) != len(pairs):
                    raise ValueError("Duplicate form field.")
                if parts[3] == "confirm":
                    if set(values) != {"ticket"}:
                        raise ValueError("Choose one reviewed confirmation.")
                    status, message, lineage = tickets.perform(target, values["ticket"])
                    visibility = None
                    if lineage is not None:
                        # A replay acknowledges the original write and displays a fresh read.
                        back, back_label = "../../../", "Back to Teams"
                        visibility = dashboard_config.archive_result(*target, lineage)
                    document = dashboard_forms.result(message, visibility=visibility)
                else:
                    op = values.get("op")
                    if op in ("archive", "unarchive"):
                        back, back_label = (
                            ("../../../", "Back to Teams")
                            if op == "archive"
                            else ("../../../archived", "Back to archived lineages")
                        )
                        repo = teams.selected_worktree(*target, require_manifest=False)
                    else:
                        repo = teams.selected_worktree(*target)
                    intent, proposal = dashboard_config.preview(repo, values)
                    ticket = tickets.offer(target, intent)
                    status, document = (
                        200,
                        dashboard_forms.confirmation(repo, values, proposal, ticket),
                    )
            except teams._ERRORS as error:
                status = _status(error)
                document = dashboard_forms.page(
                    "Review required",
                    f"<article><p>{escape(str(error))}</p></article>",
                    back=back,
                    label=back_label,
                )
            self._html(status, document)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    return httpd, f"http://127.0.0.1:{httpd.server_port}{prefix}"
