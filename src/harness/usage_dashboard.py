"""Create bounded offline HTML views of observed usage aggregates."""

import html
import os
import webbrowser
from pathlib import Path

from . import usage
from .discovery import deployment_for, discover


def write(
    current_repo,
    current_directory,
    destination,
    *,
    seat=None,
    compare_worktrees=(),
    open_browser=False,
):
    compare_worktrees = tuple(compare_worktrees)
    if len(compare_worktrees) > 8:
        raise ValueError("A dashboard can compare at most eight explicit worktrees.")
    datasets = []
    deployments = {current_repo.worktree: current_directory}

    def add(repo, directory, label):
        report = usage.report(directory, seat=seat)
        datasets.append(
            {
                "label": label,
                "enabled": report["enabled"],
                "coverage": report["coverage"],
                "totals": report["totals"],
                "timing": report["timing"],
            }
        )

    add(current_repo, current_directory, current_repo.worktree.name)
    labels = {current_repo.worktree.name: 1}
    selected = {current_repo.worktree}
    for requested in compare_worktrees:
        try:
            path = requested.expanduser().resolve(strict=True)
        except OSError as error:
            raise ValueError("Each comparison must name an existing Git worktree.") from error
        if not path.is_dir() or path in selected:
            raise ValueError("Comparison worktrees must be distinct existing worktree roots.")
        comparison_repo = discover(path)
        if comparison_repo.worktree != path:
            raise ValueError("Each comparison must name the exact Git worktree root.")
        selected.add(path)
        comparison_deployment = deployment_for(comparison_repo)
        comparison_directory = comparison_deployment.directory if comparison_deployment else None
        if comparison_directory is not None and comparison_directory in deployments.values():
            raise ValueError(
                "Linked worktrees share one usage store; compare distinct deployments instead."
            )
        deployments[path] = comparison_directory
        label = path.name
        labels[label] = labels.get(label, 0) + 1
        if labels[label] > 1:
            label = f"{label} ({labels[label]})"
        add(comparison_repo, comparison_directory, label)

    target = Path(destination).expanduser()
    if not target.is_absolute():
        target = Path.cwd() / target
    try:
        parent = target.parent.resolve(strict=True)
    except OSError as error:
        raise ValueError("The dashboard output directory must already exist.") from error
    target = parent / target.name
    if target.exists() or target.is_symlink():
        raise ValueError("The dashboard output already exists; choose a new path.")
    scope = f"seat {seat}" if seat else "team"
    document = render(datasets, scope)
    encoded = document.encode("utf-8")
    flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY
    try:
        fd = os.open(target, flags, 0o600)
    except FileExistsError as error:
        raise ValueError("The dashboard output already exists; choose a new path.") from error
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    try:
        opened = webbrowser.open(target.as_uri()) if open_browser else False
    except (OSError, webbrowser.Error):
        opened = False
    return {
        "path": str(target),
        "scope": scope,
        "comparison_count": len(datasets) - 1,
        "opened": bool(opened),
        "coverage_mode": "observed-only",
        "no_coverage_worktrees": [
            item["label"]
            for item in datasets
            if not (item["coverage"]["threads"] or item["timing"]["days"])
        ],
    }


def render(datasets, scope, *, navigation=""):
    head = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">"
        f"<title>Harness usage — {html.escape(scope)}</title>"
        "<style>body{font:16px system-ui,sans-serif;max-width:72rem;margin:3rem auto;padding:0 1rem;color:#17202a}"
        "h1{font-size:1.8rem}table{border-collapse:collapse;width:100%;margin:1.5rem 0}"
        "th,td{padding:.65rem;border-bottom:1px solid #ccd1d1;text-align:left}"
        "th{background:#f4f6f7}.muted{color:#566573}code{white-space:nowrap}</style></head><body>"
        f"{navigation}<h1>Harness usage snapshots</h1><p>Scope: {html.escape(scope)}. "
        "Native counters and root time observed during managed connections.</p>"
        "<table><thead><tr><th>Worktree</th><th>Recording</th><th>Coverage</th>"
        "<th>Root input / output / total</th><th>Child input / output / total</th>"
        "<th>Connected (s)</th><th>Active (s)</th><th>Inclusive tokens/h</th></tr></thead><tbody>"
    )
    body = []
    days = []
    for item in datasets:
        coverage = item["coverage"]
        timing = item["timing"]
        if coverage["threads"]:
            coverage_text = (
                f"{coverage['threads']} thread(s); {coverage['baseline_intervals']} baseline(s); "
                f"{coverage['counter_gaps']} gap(s)"
            )
        else:
            coverage_text = "Timing only" if timing["days"] else "No coverage observed"

        def triplet(kind):
            counts = item["totals"].get(kind) or {}
            return (
                f"{counts.get('inputTokens', 0)} / {counts.get('outputTokens', 0)} / "
                f"{counts.get('totalTokens', 0)}"
            )

        body.append(
            "<tr>"
            f"<td>{html.escape(item['label'])}</td>"
            f"<td>{'enabled' if item['enabled'] else 'disabled'}</td>"
            f"<td>{html.escape(coverage_text)}</td>"
            f"<td>{html.escape(triplet('root'))}</td>"
            f"<td>{html.escape(triplet('child'))}</td>"
            f"{_timing_cells(timing)}"
            "</tr>"
        )
        if timing["days"]:
            rows = "".join(
                f"<tr><th>{html.escape(day)}</th>{_timing_cells(values)}"
                f"<td>{values['inclusive_tokens']:,}</td><td>{values['clock_gaps']}</td></tr>"
                for day, values in reversed(timing["days"].items())
            )
            days.append(
                f"<details><summary>{html.escape(item['label'])} by UTC day</summary>"
                "<table><thead><tr><th>UTC date</th><th>Connected (s)</th><th>Active (s)</th>"
                "<th>Inclusive tokens/h</th><th>Matched tokens</th><th>Clock gaps</th>"
                f"</tr></thead><tbody>{rows}</tbody></table></details>"
            )
    return (
        head + "".join(body) + "</tbody></table>"
        '<p class="muted">Team time sums observed connected hours across managed roots. '
        "The rate includes root and verified child tokens matched to those hours. "
        "Time and counts can be partial across disconnects, clock gaps, or incomplete snapshots.</p>"
        + "".join(days)
        + "</body></html>\n"
    )


def _timing_cells(timing):
    if not timing.get("connected_seconds"):
        return "<td>—</td><td>—</td><td>—</td>"
    rate = timing["tokens_per_hour"]
    rate_text = f"{rate:,.1f}" if rate is not None else "—"
    return (
        f"<td>{timing['connected_seconds']:,.2f}</td>"
        f"<td>{timing['active_seconds']:,.2f}</td><td>{rate_text}</td>"
    )
