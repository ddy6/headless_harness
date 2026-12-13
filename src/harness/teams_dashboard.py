"""Request-driven Teams and Usage pages for a single loopback browser session."""

import webbrowser
from html import escape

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
nav{margin-bottom:1rem}button,input,textarea,select{font:inherit;color:var(--ink)}form{display:grid;gap:.8rem;margin-top:.9rem;max-width:52rem}form button{justify-self:start}
label{display:grid;gap:.25rem;font-size:.9rem;font-weight:600}input,select,textarea{background:var(--paper);border:1px solid var(--line);border-radius:.35rem;padding:.5rem .65rem;max-width:100%;width:100%}
textarea,pre{font-family:ui-monospace,monospace;font-size:.85rem}textarea{resize:vertical}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--paper);padding:.8rem}
button{background:var(--accent);border:0;border-radius:.35rem;color:var(--card);padding:.45rem .8rem;cursor:pointer}button:focus-visible{outline:2px solid var(--ink);outline-offset:3px}
.item,.fields{display:flex;gap:1rem;align-items:center;justify-content:space-between}.fields label{flex:1;min-width:0}.item{padding:.55rem 0;border-bottom:1px solid var(--line)}.item form{margin:0}
details+details,.item+details,h2+details{margin-top:.65rem}article small{display:block;margin-top:.55rem}.manage{margin:.5rem .5rem .2rem 0}
dd{margin:0 0 .5rem;overflow-wrap:anywhere}dt{font-weight:600}@media(max-width:38rem){.fields{display:grid}}
.progress{margin-block:1rem;overflow-wrap:anywhere}.progress p{margin:.25rem 0;white-space:pre-wrap}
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


def graph_progress(directory):
    """Render the current private occurrence on demand, including on passive pages."""
    from . import graph

    try:
        state = graph.cursor(directory) if directory is not None else None
        if state is None:
            label = "Unavailable"
        elif state["revision"] is None:
            label = "No plan applied"
        elif state["complete"]:
            label = "Complete"
        elif state["blocked"]:
            label = "Blocked"
        elif state["paused"]:
            label = "Paused"
        else:
            current = state["current"]
            review = current["node"]["kind"] == "review"
            delivered = "Review in progress" if review else "In progress"
            label = {
                "queued": "Awaiting review" if review else "Queued",
                "reserved": "Awaiting delivery",
                "delivered": "Delivered to operator" if current["operator"] else delivered,
                "awaiting-turn": "Awaiting turn completion",
            }.get(current["phase"], "Needs inspection")
        fields = ""
        if state and (current := state["current"]):
            node = current["node"]
            fields = (
                f"<p><strong>{escape(current['seat'])}</strong> · {escape(node['id'])}</p>"
                f"<p>{escape(node['task'])}</p>"
            )
            if (current["handoff"] or {}).get("outcome") == "changes":
                fields += '<p class="meta">Changes requested in the preceding review.</p>'
    except (KeyError, TypeError, ValueError):
        label, fields = "Unavailable", ""
    return f'<div class="progress"><strong>Graph</strong> · {label}{fields}</div>'


def _seat_row(seat, preview):
    from .dashboard_forms import _hidden

    alias = escape(seat["alias"]) + (" (fork)" if seat["fork"] else "")
    status = _LABELS[seat["status"]]
    if prefs := seat.get("terminal_preferences"):
        status += f"<small>{escape(prefs['summary'])}</small>"
    if builds := seat.get("connected_builds"):
        status += f"<small>{escape(builds['summary'])}</small>"
    if "lineage" in seat:
        alias += f"<small><code>{escape(seat['lineage'])}</code> · epoch {escape(str(seat['epoch']))}</small>"
        alias += f"<small>Role · {escape(seat.get('role') or 'Unavailable')}</small>"
        if "archived" not in seat:
            if lanes := seat.get("coordination"):
                status += f"<small>{escape(lanes['summary'])}</small>"
            if wait := seat.get("wait_policy"):
                status += f"<small>{escape(wait['summary'])}</small>"
            if family := seat.get("family"):
                status += f"<small>{escape(family['summary'])}</small>"
            slots = seat.get("startup_slots")
            if slots is None:
                status += "<small>Startup readiness unavailable</small>"
            elif not slots:
                status += "<small>No required startup slots</small>"
            else:
                for name, slot in sorted(slots.items()):
                    status += (
                        f"<small>Startup · {escape(name)} · {slot['observed']}/{slot['count']} "
                        f"{escape(slot['ready'])}</small>"
                    )
    if "archived" in seat:
        if seat["archived"]:
            status = "Retired · Archived"
        if not seat["eligible"]:
            status += f"<small>{escape(seat['reason'])}</small>"
        elif preview:
            op = "unarchive" if seat["archived"] else "archive"
            fields = _hidden("op", op) + "".join(
                _hidden(key, str(seat[key])) for key in ("lineage", "epoch", "revision")
            )
            status += (
                f'<form method="post" action="{preview}">{fields}'
                f'<button type="submit">Review {op}</button></form>'
            )
    return (
        f'<tr><th scope="row">{alias}</th><td>{status}</td>'
        f'<td class="path">{escape(seat["worktree"] or "Unconfirmed")}</td></tr>'
    )


def render(report, *, controls=True, directories=None, archived=False):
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
        configs = team.get("configurations", [])
        key = team.get("archive_worktree_key")
        preview = f"team/{ident}/{escape(key)}/preview" if controls and key else None
        parts = [
            f'<article><div class="row"><h2>{title}</h2><span class="pill">{escape(team["coverage"].capitalize())}</span></div>',
            f'<p class="meta path">{escape(team["worktree"] or "Registered worktree unavailable")}</p>',
        ]
        for shortcut in team.get("launch_names", []):
            parts.append(
                f"<p>Launch name <strong>{escape(shortcut['name'])}</strong> · {escape(shortcut['alias'])} · {escape(shortcut['checkout'])}</p>"
            )
        if counters is None:
            parts.append('<p class="summary">Root counts unavailable on this refresh.</p>')
        else:
            configured = counters["configured"] if counters["configured"] is not None else "unknown"
            parts.append(
                f'<p class="summary">{configured} configured · {counters["forks"]} local forks · '
                f"{counters['connected']} connected / {counters['roots']} known roots · "
                f"{counters['pending_unknown']} awaiting verification · "
                f"{counters['retired']} retired total · {counters['archived']} archived</p>"
            )
            rows = "".join(_seat_row(seat, preview) for seat in team["seats"])
            if archived and not rows:
                parts.append("<p>No archived roots.</p>")
            else:
                parts.append(
                    f"<details{' open' if archived else ''}><summary>Root details</summary>"
                    "<table><thead><tr><th>Seat</th><th>Status</th><th>Worktree</th></tr>"
                    f"</thead><tbody>{rows}</tbody></table></details>"
                )
            parts.append(f'<p class="meta"><a href="usage/{ident}">View usage</a></p>')
        if directories is not None and not archived:
            parts.append(graph_progress(directories.get(team["deployment"])))
        if controls and counters is not None and not archived:
            for cfg in configs:
                label = "Manage team" if len(configs) == 1 else f"Manage {cfg['path']}"
                parts.append(
                    f'<a class="button manage" href="team/{ident}/{escape(cfg["key"])}/">{escape(label)}</a>'
                )
        parts.append(f"<small>Deployment <code>{ident}</code></small></article>")
        cards.append("".join(parts))
    if not cards:
        cards.append(
            "<p>No teams registered. Run <code>harness init</code> in a Git worktree to add one.</p>"
        )
    stamp = escape(report["refreshed_at"])
    heading = "Archived roots" if archived else "Teams"
    navigation = '<a href="./">Back to Teams</a>' if archived else '<a href="archived">Archived</a>'
    return (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{heading} · Harness</title><style>{_CSS}</style></head><body><header><div><b>Harness</b><span>Local dashboard</span></div></header>"
        f'<main><nav>{navigation}</nav><div class="heading"><div><h1>{heading}</h1><p class="when">Refreshed <time>{stamp}</time></p></div>'
        f'<a class="button" href="{"archived" if archived else "./"}">Refresh</a></div><section class="stats" aria-label="Install totals">{stats}</section>'
        + "".join(cards)
        + "</main></body></html>"
    )


def server(*, controls=True):
    from . import dashboard_http

    return dashboard_http.server(controls=controls)


def serve(*, open_browser, controls=True):
    httpd, url = server(controls=controls)
    with httpd:
        print(f"Teams dashboard  {url}\nPress Ctrl-C to close.", flush=True)
        if open_browser:
            webbrowser.open(url)
        try:
            httpd.serve_forever(poll_interval=1)
        except KeyboardInterrupt:
            pass
