"""Request-driven Teams and Usage pages for a single loopback browser session."""

import secrets
import webbrowser
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import teams, usage, usage_dashboard

_CSS = """
:root{color-scheme:light dark;--paper:#f6f7f4;--card:#fff;--ink:#192923;--muted:#52635a;--line:#d3dad3;--accent:#246352;--soft:#e1eee6}
@media(prefers-color-scheme:dark){:root{--paper:#121a17;--card:#19231e;--ink:#e3eae5;--muted:#b3c4b8;--line:#38473e;--accent:#9ed3b9;--soft:#283c31}}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.55 Inter,-apple-system,system-ui,sans-serif}
header{border-bottom:1px solid var(--line);background:var(--card)}header div,main{max-width:68rem;margin:auto;padding:1rem 1.5rem}
header div{display:flex;align-items:center;gap:.75rem}header b{letter-spacing:-.035em;font-size:1.13rem}
header span{color:var(--muted);padding-left:.75rem;border-left:1px solid var(--line)}
main{padding-top:2.5rem;padding-bottom:4rem}h1,h2,p{margin:0}h1{font-size:clamp(2.2rem,5vw,3.6rem);letter-spacing:-.055em;line-height:1.12}
.heading,.row{display:flex;justify-content:space-between;align-items:center;gap:1rem}
.when,small,.meta{color:var(--muted);font-size:.88rem}.when{margin-top:.4rem}.button,a{color:var(--accent)}.button{display:inline-block;padding:.45rem .9rem;border:1px solid var(--line);border-radius:.4rem;text-decoration:none;background:var(--card)}
.stats{display:flex;gap:2.25rem;flex-wrap:wrap;border-block:1px solid var(--line);margin:1.8rem 0;padding:1rem 0}
.stats strong{font-size:1.6rem;display:block;line-height:1.2;font-variant-numeric:tabular-nums}.stats span{color:var(--muted);font-size:.9rem}
article{background:var(--card);border:1px solid var(--line);border-radius:.7rem;margin:.85rem 0;padding:1.1rem 1.3rem;overflow-wrap:anywhere}
h2{font-size:1.16rem;letter-spacing:-.02em}.meta{margin:.2rem 0}.summary{margin:.7rem 0;color:var(--muted)}
.pill{border-radius:2rem;padding:.15rem .6rem;font-size:.78rem;background:var(--soft);color:var(--accent)}
summary{cursor:pointer;color:var(--accent);width:fit-content}a:focus-visible,summary:focus-visible{outline:2px solid currentColor;outline-offset:2px}
table{border-collapse:collapse;width:100%;font-size:.92rem;margin-top:.6rem}td,th{text-align:left;padding:.5rem;border-top:1px solid var(--line)}th{color:var(--muted);font-weight:500}.path{font-family:ui-monospace,monospace;font-size:.84rem}
@media(max-width:38rem){main,header div{padding-inline:1rem}.stats{gap:1.3rem}.row{align-items:flex-start}article{padding:.85rem}td,th{padding:.4rem .2rem}}
"""
_LABELS = {
    "bound-unconfirmed": "Bound · connection unconfirmed",
    "reserved": "Launch unresolved",
    "unlaunched": "Ready to launch",
    "unknown": "Unknown",
    "parked": "Parked",
    "retired": "Retired",
    "disconnected": "Disconnected",
    "connected": "Connected",
    "failed": "Launch failed",
}


def render(report):
    records = report["teams"]
    measured = [team["counts"] for team in records if team["counts"] is not None]
    totals = [
        (len(records), "Registered teams"),
        (sum(c["roots"] for c in measured), "Known roots"),
        (sum(c["connected"] for c in measured), "Verified connections"),
        (sum(c["pending_unknown"] for c in measured), "Awaiting verification"),
    ]
    stats = "".join(f"<div><strong>{n}</strong><span>{label}</span></div>" for n, label in totals)
    cards = []
    for team in records:
        counters = team["counts"]
        repo = escape(team["repository"])
        title = (
            repo
            if team["name"] in (None, team["repository"])
            else f"{repo} · {escape(team['name'])}"
        )
        ident = escape(team["deployment"])
        parts = [
            f'<article><div class="row"><h2>{title}</h2><span class="pill">{escape(team["coverage"].capitalize())}</span></div>',
            f'<p class="meta path">{escape(team["worktree"] or "Registered worktree unavailable")}</p>',
        ]
        if counters is None:
            parts.append('<p class="summary">Root counts unavailable on this refresh.</p>')
        else:
            configured = counters["configured"] if counters["configured"] is not None else "unknown"
            parts.append(
                f'<p class="summary">{configured} configured · {counters["forks"]} local forks · '
                f"{counters['connected']} connected / {counters['roots']} known roots · "
                f"{counters['pending_unknown']} awaiting verification</p>"
            )
            rows = []
            for seat in team["seats"]:
                alias = escape(seat["alias"]) + (" (fork)" if seat["fork"] else "")
                rows.append(
                    f'<tr><th scope="row">{alias}</th><td>{_LABELS[seat["status"]]}</td>'
                    f'<td class="path">{escape(seat["worktree"] or "Unconfirmed")}</td></tr>'
                )
            parts.append(
                "<details><summary>Root details</summary><table><thead><tr><th>Seat</th><th>Status</th><th>Worktree</th></tr>"
                "</thead><tbody>" + "".join(rows) + "</tbody></table></details>"
            )
            parts.append(f'<p class="meta"><a href="usage/{ident}">View usage</a></p>')
        parts.append(f"<small>Deployment <code>{ident}</code></small></article>")
        cards.append("".join(parts))
    if not cards:
        cards.append(
            "<p>No teams registered. Run <code>harness init</code> in a Git worktree to add one.</p>"
        )
    stamp = escape(report["refreshed_at"])
    return (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>Teams · Harness</title><style>{_CSS}</style></head><body><header><div><b>Harness</b><span>Local dashboard</span></div></header>"
        f'<main><div class="heading"><div><h1>Teams</h1><p class="when">Refreshed <time>{stamp}</time></p></div>'
        f'<a class="button" href="./">Refresh</a></div><section class="stats" aria-label="Install totals">{stats}</section>'
        + "".join(cards)
        + "</main></body></html>"
    )


def server():
    prefix = "/" + secrets.token_urlsafe(24) + "/"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # The capability URL stays out of access logs.

        def do_GET(self):
            if self.headers.get(
                "Host"
            ) != f"127.0.0.1:{self.server.server_port}" or not self.path.startswith(prefix):
                self.send_error(404)
                return
            route = self.path[len(prefix) :]
            try:
                if not route:
                    document = render(teams.inventory())
                elif route.startswith("usage/"):
                    report, directories = teams.snapshot()
                    identifier = route.removeprefix("usage/")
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
                else:
                    self.send_error(404)
                    return
            except teams._ERRORS:
                self.send_error(503, "Private state unavailable on this refresh")
                return
            body = document.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    return httpd, f"http://127.0.0.1:{httpd.server_port}{prefix}"


def serve(*, open_browser):
    httpd, url = server()
    with httpd:
        print(f"Teams dashboard  {url}\nPress Ctrl-C to close.", flush=True)
        if open_browser:
            webbrowser.open(url)
        try:
            httpd.serve_forever(poll_interval=1)
        except KeyboardInterrupt:
            pass
