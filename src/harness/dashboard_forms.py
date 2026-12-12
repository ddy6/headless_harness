"""HTML forms for one operator-selected team worktree."""

from html import escape
from urllib.parse import quote

from . import dashboard_config, library
from .launch import OPERATOR_ADAPTERS

_TITLES = {
    "team-name": "Rename team",
    "create-role": "Create role",
    "edit-role": "Edit role",
    "add-seat": "Add root seat",
    "assign-role": "Assign role",
    "save-role": "Save role",
    "save-preset": "Save team preset",
    "import-role": "Import saved role",
    "terminal": "Open terminal",
    "archive": "Archive retired lineage",
    "unarchive": "Unarchive retired lineage",
}


def page(title, content, *, back, label="Back to team"):
    from .teams_dashboard import _CSS

    return (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{escape(title)} · Harness</title><style>{_CSS}</style></head>"
        f"<body><header><div><b>Harness</b><span>Local dashboard</span></div></header><main>"
        f'<nav><a href="{escape(back)}">{escape(label)}</a></nav><h1>{escape(title)}</h1>{content}</main></body></html>'
    )


def _hidden(name, value):
    return f'<input type="hidden" name="{escape(name)}" value="{escape(value)}">'


def _input(name, label, value="", *, required=True):
    return (
        f'<label>{escape(label)}<input name="{escape(name)}" value="{escape(value)}"'
        f' maxlength="256" {"required" if required else ""}></label>'
    )


def _select(name, label, options, selected=None):
    choices = "".join(
        f'<option value="{escape(value)}" {"selected" if value == selected else ""}>{escape(value)}</option>'
        for value in options
    )
    return f'<label>{escape(label)}<select name="{name}" required>{choices}</select></label>'


def _form(op, base, inputs, button, *, action="preview"):
    return (
        f'<form method="post" action="{action}">{_hidden("op", op)}{_hidden("base", base)}'
        f'{inputs}<button type="submit">{escape(button)}</button></form>'
    )


def _refresh_form(alias, name, action, label, ticket=None):
    fields = _hidden("alias", alias) + _hidden("name", name) + _hidden("action", action)
    if ticket:
        fields += _hidden("ticket", ticket)
    return (
        '<form method="post" action="team-refresh">'
        + fields
        + "<button>"
        + escape(label)
        + "</button></form>"
    )


def refresh_page(view):
    def button(action, label, key=None):
        return _refresh_form(
            view["identity"]["alias"], view["name"], action, label, view[key] if key else None
        )

    content = (
        '<article><pre style="white-space:pre-wrap;overflow-wrap:anywhere">'
        + escape(view["description"])
        + "</pre></article>"
    )
    phase = view["phase"]
    if phase == "preview":
        content += button("request", "Request owner handoff", "review")
    if phase == "review":
        content += button("confirm", "Confirm replacement", "confirmation")
    if phase == "verified":
        content += button("confirm", "Finish verified transfer", "confirmation")
    if phase in ("waiting", "review") or view.get("cancellable"):
        content += button("cancel", "Cancel refresh", "operation")
    if phase in ("ready", "cancelled"):
        content += button("preview", "Review a new refresh")
    return page("Refresh " + view["name"], content + button("status", "Read progress"), back="./")


def manage(repo, role=None):
    view = dashboard_config.workspace(repo)
    team, raw, base = view["team"], view["raw"], view["base"]
    where = f'<p class="meta path">{escape(str(repo.worktree))}</p>'
    roles = sorted(team["roles"])
    roots = sorted(k for k in roles if team["roles"][k]["kind"] == "root")
    if role is not None:
        if role not in team["roles"]:
            raise ValueError("Choose a configured role.")
        definition = raw["roles"][role]
        fields = (
            _hidden("role", role)
            + '<div class="fields">'
            + _input("model", "Model", definition.get("model", ""), required=False)
            + _input("effort", "Reasoning effort", definition.get("effort", ""), required=False)
            + "</div>"
            + '<label>Role instructions<textarea name="instructions" rows="12" required>\n'
            + escape(view["files"][definition["instructions"]])
            + "</textarea></label>"
        )
        body = (
            where
            + "<article><h2>Role settings</h2>"
            + _form("edit-role", base, fields, "Preview changes", action="../preview")
            + "</article>"
        )
        return page(role, body, back="../")
    seat_forms = []
    for alias in sorted(team["roots"].keys() | set(view["other_seats"])):
        spec = team["roots"].get(alias)
        inputs = _hidden("alias", alias)
        if alias in view["fresh_seats"] and spec and spec.get("provider") in OPERATOR_ADAPTERS:
            inputs += (
                _hidden("access", "operator-controlled")
                + f"<p>{escape(spec['provider'].capitalize())} controls terminal access and approvals.</p>"
            )
        elif alias in view["fresh_seats"]:
            inputs += (
                '<label>Workspace access<select name="access" required>'
                + (
                    '<option value="default" selected>Saved seat default</option><option value="read-only">Read-only</option>'
                    if alias in view["saved_access_seats"]
                    else '<option value="read-only" selected>Read-only</option>'
                )
                + '<option value="workspace-write">Workspace write</option></select></label>'
            )
        shortcuts = ""
        if spec:
            seat = _hidden("alias", alias)
            if key := view["launch_names"].get(alias):
                seat += _hidden("name", key)
                shortcuts = (
                    f"<p>Launch name <strong>{escape(key)}</strong></p>"
                    + _form(
                        "rename", base, seat + _input("new", "New launch name"), "Review rename"
                    )
                    + _form("unlink", base, seat, "Review unlink")
                    + _refresh_form(alias, key, "status", "Team refresh and progress")
                )
            else:
                shortcuts = _form(
                    "name", base, seat + _input("name", "Launch name"), "Review launch name"
                )
        seat_forms.append(
            '<div class="item"><div><strong>'
            + escape(alias)
            + "</strong>"
            + f'<div class="meta">{escape(spec["role"]) if spec else "Deployment-local seat"}</div></div>'
            + _form("terminal", base, inputs, "Review terminal action")
            + shortcuts
            + "</div>"
        )
    roles_html = "".join(
        f'<div class="item"><div><a href="role/{quote(name, safe="")}">{escape(name)}</a>'
        f'<div class="meta">{escape(team["roles"][name]["kind"])}</div></div>'
        f'<span class="meta">{escape(team["roles"][name].get("model", "Inherited model"))}</span></div>'
        for name in roles
    )
    roster = "<article><h2>Root seats</h2>" + "".join(seat_forms)
    if team["roots"]:
        roster += (
            "<details><summary>Assign a role to a seat</summary>"
            + _form(
                "assign-role",
                base,
                _select("alias", "Seat", sorted(team["roots"]))
                + _select("role", "Root role", roots),
                "Preview assignment",
            )
            + "</details>"
        )
    roster += (
        "<details><summary>Add a root seat</summary>"
        + _form(
            "add-seat",
            base,
            _input("alias", "New seat name") + _select("role", "Root role", roots),
            "Preview new seat",
        )
        + "</details></article>"
    )
    roles_panel = (
        "<article><h2>Roles</h2>"
        + roles_html
        + "<details><summary>Create from an existing role</summary>"
        + _form(
            "create-role",
            base,
            _input("name", "New role name")
            + _select("from_role", "Copy settings and instructions from", roles),
            "Preview new role",
        )
        + "</details>"
    )
    roles_panel += (
        "<details><summary>Import a saved role</summary>"
        + _form(
            "import-role",
            base,
            _input("reference", "Library reference (name@revision)"),
            "Preview import",
        )
        + "</details></article>"
    )
    save = (
        "<article><h2>Private library</h2><a href='library'>View saved revisions</a><details open><summary>Save team preset</summary>"
        + _form("save-preset", base, _input("name", "Preset name"), "Review preset")
        + "</details>"
    )
    save += (
        "<details><summary>Save a role</summary>"
        + _form(
            "save-role",
            base,
            _select("role", "Role", roles) + _input("name", "Library name"),
            "Review role export",
        )
        + "</details></article>"
    )
    rename = (
        "<article><details><summary>Rename team</summary>"
        + _form("team-name", base, _input("name", "Team name", team["team"]), "Preview rename")
        + "</details></article>"
    )
    from .teams_dashboard import graph_progress

    return page(
        team["team"],
        where
        + '<p><a href="domains">Network domains</a></p>'
        + graph_progress(view["deployment_directory"])
        + '<form action="seat-access" method="post">'
        + _select("seat", "Repository access for seat", team["roots"])
        + "<button>Inspect access</button></form>"
        + roster
        + roles_panel
        + save
        + rename,
        back="../../../",
        label="All teams",
    )


def seat_access(view, review=None, state=None):
    import json

    from .repository_access import MODES

    def show(value):
        return escape(json.dumps(value, sort_keys=True, ensure_ascii=False))

    seat = _hidden("seat", view["seat"])
    content = (
        f"<p>{escape(view['seat'])} · {escape(view['worktree'])} · revision {view['revision']}</p>"
        f"<p>Next launch: {show(view['next_launch'])}</p><p>Current writer: {show(view['active'])}</p>"
        f"<p>Team policy: {show(view['team_policy'])}</p><p>{escape(view['scope'])}</p>"
        f"<details><summary>Git topology, actors and limits</summary><p>{show(view['topology'])}</p><p>{show(view['actors'])}</p>"
        f"<p>{show(view['project_rules'])}</p><p>{escape(view['git_limits'])}</p><p>Authentication: {escape(view['authentication'])} Remote authorization: {escape(view['remote_authorization'])}</p></details>"
    )
    if state:
        content += f"<p>{escape(state)}</p>"
    if review:
        proposal = review["proposal"]
        if proposal["operation"] == "adopt":
            lineage, epoch, thread = proposal["before"]["active"]["generation"]
            content += (
                f"<p>Current generation {escape(lineage)} · epoch {epoch} · {escape(thread or 'unbound')}</p>"
                f"<p>Request on next reconnect: {show(proposal['after'])}</p>"
                "<p>Disconnect and settle the original writer before applying. "
                "This request leaves the saved launch default unchanged.</p>"
            )
        elif proposal["operation"] == "reset":
            content += "<p>Reset the next launch to inherited access. The current generation keeps its grant.</p>"
        else:
            content += "<p>Proposed default: " + show(proposal["after"]) + "</p>"
        for op in ("apply", "cancel"):
            content += (
                f'<form method="post" action="{op}-access">'
                + seat
                + _hidden("ticket", review["ticket"])
                + f"<button>{op.capitalize()}</button></form>"
            )
    else:
        content += (
            '<form method="post" action="preview-access">'
            + seat
            + _select(
                "mode",
                "Save a launch default, reset it or request adoption",
                (*MODES, "reset", "adopt"),
                (view["default"] or {}).get("mode"),
            )
            + "".join(
                f'<label><input type="checkbox" name="{field}"'
                + (" checked" if h in (view["default"] or {}).get("domains", []) else "")
                + f"> HTTPS {h}</label>"
                for field, h in (("github_git", "github.com"), ("github_api", "api.github.com"))
            )
            + "<button>Preview</button></form>"
        )
    return page("Repository access", content, back="./")


def _domain_context(view):
    actor_rows = "".join(
        f"<li>{escape(row['role'])} · <code>{escape(row['actor'])}</code> · {escape(row['status'])}"
        f" · effective revision {row['effective_revision'] if row['effective_revision'] is not None else 'unknown'}"
        f" · last verified {row['last_verified_revision'] if row['last_verified_revision'] is not None else 'unknown'}"
        f" · worker {escape((row['worker_build'] or {}).get('version') or 'unknown')} · removed grants still loaded: {escape(', '.join(row['retained_after_removal']) or 'none verified')}</li>"
        for row in view["actors"]
    )
    return (
        f"<p>{escape(view['team'])} · {escape(view['deployment'])}</p><p>{escape(view['worktree'])}</p>"
        f"<p>Desired revision {view['revision']} · {escape(', '.join(view['domains']) or 'No team grants')}</p>"
        f"<ul>{actor_rows}</ul><p>{escape(view['scope'])}</p>"
        + "".join(f"<p>{escape(path)}</p>" for path in view["project_rule_files"])
    )


def domain_page(view, state=None):
    content = _domain_context(view)
    if state:
        content += f"<p>Domain edit {escape(state)}.</p>"
    content += (
        '<form method="post" action="preview-domains">'
        + _select("action", "Operation", ["add", "remove"])
        + _input("hostname", "Exact hostname")
        + "<button>Preview edit</button></form>"
    )
    return page("Network domains", content, back="./")


def domain_review(review):
    p = review["proposal"]
    content = (
        _domain_context(p)
        + f"<p>Add: {escape(', '.join(p['add']) or 'none')} · Remove: {escape(', '.join(p['remove']) or 'none')}</p>"
    )
    content += (
        "<p>Awaiting verified cold adoption after save: "
        + escape(", ".join(p["pending_actors"]) or "no current eligible actors")
        + "</p>"
    )
    for action in ("confirm", "cancel"):
        content += (
            f'<form method="post" action="{action}-domains">'
            + _hidden("ticket", review["ticket"])
            + f"<button>{action.capitalize()}</button></form>"
        )
    return page("Review domain edit", content, back="domains")


def saved(repo):
    refs = library.saved_references(repo)
    panels = []
    for kind, title in (("roles", "Saved roles"), ("templates", "Saved team presets")):
        entries = "".join(f"<li><code>{escape(ref)}</code></li>" for ref in refs[kind])
        body = "<ul>" + entries + "</ul>" if entries else "<p>No saved revisions.</p>"
        panels.append(f"<article><h2>{title}</h2>{body}</article>")
    return page(
        "Private library",
        "".join(panels)
        + "<p>Use a role reference in <strong>Import a saved role</strong>. Start another worktree from a saved preset with <code>harness init --template name@revision</code>.</p>",
        back="./",
    )


def confirmation(repo, values, proposal, ticket):
    op = values["op"]
    content = f'<p class="meta path">{escape(str(repo.worktree))}</p><article>'
    back, back_label = "./", "Back to team"
    if op in ("name", "rename", "unlink"):
        title = {
            "name": "Save launch name",
            "rename": "Rename shortcut",
            "unlink": "Unlink shortcut",
        }[op]
        content += f"<h2>{escape(values['name'])} · {escape(values['alias'])}</h2><p>{escape(proposal['identity']['target'][0])}</p>"
        if op != "unlink":
            content += f"<p>{escape(str(proposal['settings']))}</p><code>{escape(proposal['command_line'])}</code>"
        else:
            content += "<p>The seat and its history will remain available.</p>"
    elif op == "terminal":
        label = {"launch": "Launch", "reattach": "Reattach", "resume": "Resume"}[proposal["action"]]
        title = f"{label} {values['alias']}"
        content += "<h2>Terminal action</h2><dl>"
        for key, value in proposal.get("details", {}).items():
            content += f"<dt>{escape(str(key))}</dt><dd>{escape(str(value))}</dd>"
        content += "</dl>"
    elif op in ("archive", "unarchive"):
        title = _TITLES[op]
        row = proposal["row"]
        current, desired = (
            ("Visible in Teams", "Archived")
            if proposal["archived"]
            else ("Archived", "Visible in Teams")
        )
        back, back_label = (
            ("../../../", "Back to Teams")
            if op == "archive"
            else ("../../../archived", "Back to archived lineages")
        )
        content += (
            f"<h2>{escape(row['alias'])}</h2><dl>"
            f"<dt>Deployment</dt><dd><code>{escape(proposal['deployment'])}</code></dd>"
            f"<dt>Lineage</dt><dd><code>{escape(row['lineage'])}</code></dd>"
            f"<dt>Final epoch</dt><dd>{row['epoch']}</dd>"
            f"<dt>Current visibility</dt><dd>{current}</dd>"
            f"<dt>After confirmation</dt><dd>{desired}</dd></dl>"
        )
    elif "reference" in proposal:
        title = _TITLES[op]
        content += f"<h2>{escape(proposal['reference'])}</h2><p>Save to your private library.</p><p>Roles: {escape(', '.join(proposal['roles']))}</p>"
        content += (
            "<details><summary>Included files</summary><ul>"
            + "".join(f"<li>{escape(p)}</li>" for p in proposal["assets"])
            + "</ul></details>"
        )
    else:
        title = _TITLES[op]
        seats = ", ".join(proposal["affected_seats"]) or "none"
        content += f"<h2>Changes for the next launch</h2><p>Affected seats: {escape(seats)}</p>"
        for item in proposal["files"]:
            content += f"<h3>{escape(item['path'])}</h3><pre>{escape(item['incoming_diff'])}</pre>"
        if not proposal["files"]:
            content += "<p>Managed files already match.</p>"
    content += (
        '</article><form method="post" action="confirm">'
        + _hidden("ticket", ticket)
        + f'<button type="submit">Confirm {escape(title.lower())}</button></form>'
    )
    return page(title, content, back=back, label=back_label)


def result(message, *, visibility=None):
    body = f"<article><p>{escape(message)}</p></article>"
    if visibility is not None:
        row, retired, archived = visibility
        state = "Archived" if row["archived"] else "Visible in Teams"
        body += (
            f"<p>Current visibility: <strong>{state}</strong></p>"
            f'<p class="meta">{retired} retired total · {archived} archived</p>'
        )
        if row["reason"]:
            body += f"<p>{escape(row['reason'])}</p>"
        body += '<p><a href="../../../archived">View archived lineages</a></p>'
        return page("Action result", body, back="../../../", label="Back to Teams")
    return page("Action result", body, back="./")
