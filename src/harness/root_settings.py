"""Operator controls for future root launches. Session edits stay with the native writer."""

import copy
import sys
import tomllib
from pathlib import Path

from . import config, discovery, edits, host, install, named, store, terminal_settings

OLD = "gpt-6.2-astra"
NEW = "gpt-6.3-astra"
FIELDS = ("model", "effort", "service_tier")


def register(roots, output_flag):
    cmd = roots.add_parser("settings", help="inspect session and next-launch choices for one root")
    cmd.add_argument("name", metavar="SEAT")
    mode = cmd.add_mutually_exclusive_group()
    mode.add_argument("--pick", action="store_true", help="interactive operator picker")
    mode.add_argument("--reset", action="store_true", help="inherit the role and team settings")
    mode.add_argument(
        "--upgrade", action="store_true", help="preview Astra 6.2 to 6.3 at unchanged effort"
    )
    cmd.add_argument("--model")
    cmd.add_argument("--effort")
    cmd.add_argument("--tier", dest="service_tier", choices=["inherit", "default", "priority"])
    cmd.add_argument("--apply", metavar="PREVIEW", help="confirm this exact next-launch preview")
    output_flag(cmd)


def supported(root, choices):
    model = root["model"]
    choice = choices.get(model)
    if (
        not choice
        or root["effort"] not in choice["efforts"]
        or root.get("service_tier", "inherit") not in choice["tiers"]
    ):
        raise ValueError(
            f"Unavailable model, effort or tier for {model}. Run root settings SEAT --pick to choose a supported combination."
        )


def _view(root):
    return dict(
        model=root["model"],
        effort=root["effort"],
        service_tier=root.get("service_tier", "inherit"),
        source={k: root["provenance"].get(k, "native inheritance") for k in FIELDS},
    )


def _session(repo, alias):
    dep = discovery.deployment_for(discovery.for_seat(repo, alias))
    if not dep:
        return {}
    with store.connect(dep.directory, dep.id, readonly=True) as db:
        row = next((r for r in store.seats(db) if r["alias"] == alias), None)
        if not row:
            return {}
        return dict(
            lineage=row["lineage"],
            epoch=row["epoch"],
            phase=row["phase"],
            observed=terminal_settings.report(
                db, row["lineage"], row["epoch"], row["native_thread"]
            ),
        )


def inspect(repo, alias, files, changes, mode, *, base_lock=None, expected=None):
    layout = config.compile_config(files, validate_codex=False)
    if config.seat_provider(files, alias)[0] != "codex":
        raise ValueError(
            "Use the original provider terminal. Only Codex root settings are supported here."
        )
    identity = named._identity(repo, layout, alias, accept=True)
    target = Path(identity["target"][0])
    report = host.host_report()
    choices = host.choices(report, worktree=target)
    current = layout["roots"][alias]
    before = tomllib.loads(files["team.toml"])
    after = copy.deepcopy(before)
    seat = after["roots"][alias]
    if mode == "upgrade":
        if current["model"] == OLD:
            seat["model"] = NEW
    elif mode == "reset":
        for key in FIELDS:
            seat.pop(key, None)
    else:
        for key, value in changes.items():
            if key == "service_tier" and value == "inherit":
                seat.pop(key, None)
            else:
                seat[key] = value
    result = {**files, "team.toml": edits.edit_manifest_text(files["team.toml"], before, after)}
    proposed = config.compile_config(result, validate_codex=False)["roots"][alias]
    try:
        supported(current, choices)
        problem = None
    except ValueError as exc:
        problem = str(exc)
    session = _session(repo, alias)
    pin = dict(
        target=identity,
        generation={k: v for k, v in session.items() if k != "observed"},
        files=files,
        lock=base_lock if base_lock is not None else install.read_lock(repo.worktree / ".harness"),
        worker=host.codex_build(report),
        choices=choices,
        mode=mode,
        changes=changes,
        after=result,
    )
    if named._identity(repo, layout, alias, accept=True) != identity:
        raise store.StateConflict("The target worktree changed. Preview again.")
    preview = store.fingerprint(store.encoded(pin))
    if expected is not None and preview != expected:
        raise store.StateConflict("Changed settings, target or catalog. Preview again.")
    if changes or mode == "reset" or (mode == "upgrade" and current["model"] == OLD):
        supported(proposed, choices)
        for child in proposed["slots"].values():
            supported(child, choices)
    return dict(
        seat=alias,
        scope="next-launch",
        before=_view(current),
        unavailable=problem,
        proposed=_view(proposed),
        changed=result != files,
        session=session,
        choices=choices,
        worker=report.get("cli_version"),
        preview=preview,
    ), result


def check_journal(directory, journal):
    """Recreate the confirmed single-seat edit even if the new lock is already on disk."""
    scope = journal["root_settings"]
    if (
        not isinstance(scope, dict)
        or set(scope) != {"seat", "changes", "mode", "preview"}
        or not isinstance(scope["seat"], str)
        or not isinstance(scope["changes"], dict)
        or set(scope["changes"]) - set(FIELDS)
        or scope["mode"] not in (None, "reset", "upgrade")
        or bool(scope["changes"]) == bool(scope["mode"])
    ):
        raise install.InstallConflict("Invalid root settings journal.")
    lock = install.parse_lock(directory, journal["old_lock"])
    repo = discovery.discover(directory.parent)
    if (
        repo.worktree != directory.parent
        or lock["template"] != journal["template"]
        or lock.get("pins", {}) != journal["pins"]
    ):
        raise install.InstallConflict("The root settings base changed.")
    checked, result = inspect(
        repo, scope["seat"], journal["before"], scope["changes"], scope["mode"], base_lock=lock
    )
    if (
        not checked["changed"]
        or checked["preview"] != scope["preview"]
        or result != journal["after"]
    ):
        raise store.StateConflict(
            "Cannot verify the pending root settings edit. Inspect its original target and worker."
        )


def describe(row):
    def show(value):
        return " · ".join(f"{value[k]} ({value['source'][k]})" for k in FIELDS)

    lines = [
        f"Default for this root ({row['seat']}) · {show(row['before'])}",
        "This session · "
        + row["session"].get("observed", {}).get("summary", "no verified observation"),
        "Use /model or /fast on the original terminal for this session. A native user-wide save affects other teams.",
    ]
    if row["unavailable"]:
        lines.append("Original default · " + row["unavailable"])
    if row["changed"]:
        lines.append(
            (
                "Saved for future launches · "
                if row.get("applied")
                else "Proposed for future launches · "
            )
            + show(row["proposed"])
        )
        if not row.get("applied"):
            lines.append("Repeat with --apply " + row["preview"])
    else:
        lines.append("No change to the root default.")
    return "\n".join(lines)


def _choose(label, options):
    if not options:
        raise ValueError("No compatible option on this host. Keep the current settings.")
    for n, option in enumerate(options, 1):
        print(f"  {n}. {option}")
    value = input(label + " (number, Enter to cancel) ").strip()
    if not value:
        return None
    if not value.isdecimal() or not 1 <= int(value) <= len(options):
        raise ValueError("Choose a listed number.")
    return options[int(value) - 1]


def _menu(row):
    print(describe(row))
    mode = _choose(
        "Scope",
        [
            "This session",
            "Default for this root",
            "Reset to inherited defaults",
            "Upgrade this Astra 6.2 root",
        ],
    )
    if mode == "Reset to inherited defaults":
        return {}, "reset"
    if mode == "Upgrade this Astra 6.2 root":
        return {}, "upgrade"
    if mode != "Default for this root":
        return {}, None
    choices = row["choices"]
    model = _choose("Model", sorted(m for m, c in choices.items() if c["efforts"]))
    if model:
        effort = _choose("Effort", choices[model]["efforts"])
        if effort:
            tier = _choose("Service tier", choices[model]["tiers"])
            if tier:
                return dict(model=model, effort=effort, service_tier=tier), None
    return {}, None


def run(repo, args):
    alias = args.name
    directory = repo.worktree / ".harness"
    changes = {k: getattr(args, k) for k in FIELDS if getattr(args, k) is not None}
    if (args.pick or args.reset or args.upgrade) and changes:
        raise ValueError("Choose one of picker, reset, upgrade or explicit settings.")
    mode = "reset" if args.reset else "upgrade" if args.upgrade else None
    if (directory / edits.PENDING).exists():
        raise store.StateConflict("Resolve the pending edit with harness init before preview.")
    files = config.read_config(directory)
    row, transform_result = inspect(repo, alias, files, changes, mode, expected=args.apply)
    confirmation = args.apply
    if args.pick:
        if (
            confirmation is not None
            or not sys.stdin.isatty()
            or not sys.stdout.isatty()
            or "--json" in sys.argv
        ):
            raise ValueError(
                "Use --pick in an interactive operator terminal without --apply or --json."
            )
        try:
            changes, mode = _menu(row)
            if changes or mode:
                selected, transform_result = inspect(repo, alias, files, changes, mode)
                if row["preview"] != inspect(repo, alias, files, {}, None)[0]["preview"]:
                    raise store.StateConflict("Selection context changed. Reopen the picker.")
                row = selected
                if row["changed"]:
                    print(describe(row))
                    if input("Save for this root only? [y/N] ").strip().lower() == "y":
                        confirmation = row["preview"]
        except EOFError:
            raise ValueError("Picker closed. No changes saved.") from None
    if confirmation is not None:
        if not (mode or changes) or confirmation != row["preview"]:
            raise store.StateConflict(
                "Stale or mismatched settings preview. Inspect this root again."
            )
        if row["changed"]:

            def transform(current):
                return inspect(repo, alias, current, changes, mode, expected=confirmation)[1]

            def guard(current):
                if current != files:
                    raise store.StateConflict("Configuration changed. Preview again.")

            edit = edits.apply(
                repo.worktree,
                transform,
                guard=guard,
                root_settings=dict(seat=alias, changes=changes, mode=mode, preview=confirmation),
            )
            if (
                edit["affected_seats"] != [alias]
                or config.read_config(directory) != transform_result
            ):
                raise store.UnresolvedEffect(
                    "Read back the saved root and edit journal. Do not repeat the write."
                )
            row["effective"] = _view(
                config.compile_config(config.read_config(directory), validate_codex=False)["roots"][
                    alias
                ]
            )
            if row["effective"] != row["proposed"]:
                raise store.UnresolvedEffect("Root readback changed. Inspect the saved settings.")
            row["applied"] = True
    message = describe(row)
    if not (changes or mode):
        message += (
            "\nWorker "
            + str(row["worker"])
            + " · --pick to choose\n"
            + "\n".join(
                f"{m}  {', '.join(c['efforts']) or 'no verified effort'}  {', '.join(c['tiers'])}"
                for m, c in row["choices"].items()
            )
        )
    return {"settings": row, "message": message}
