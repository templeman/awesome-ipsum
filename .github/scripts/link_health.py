#!/usr/bin/env python3
"""Track how long README links have been failing, and flag the long-dead ones.

Commands, in the order the workflow runs them:
  seed         Build a history file from the old weekly report issues.
  update       Apply the latest lychee report to the history file.
  sync-issues  Make the GitHub issues match the history file.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

OLD_REPORT_LABEL = "automated issue"
REPORT_LABEL = "link-health"
DEAD_LABEL = "dead link"
REPORT_TITLE = "Link health report"
REPORT_MARKER = "<!-- link-health:report -->"

# The site refused the checker, so the link may or may not work for visitors.
UNKNOWN_CODES = ("[403]", "[429]")

FAILURE_RE = re.compile(r"^\s*[*-] (?:\[[ x]\] )?\[(\w+)\] <([^>]+)>(.*)$")
README_LINK_RE = re.compile(r"\[([^\[\]]+)\]\((https?://[^)\s]+)\)")
DEAD_MARKER_RE = re.compile(r"<!-- link-health:dead url=(\S+) since=(\S+) -->")


class ReportError(Exception):
    """The lychee report does not look the way we expect."""


# --- Parsing ---------------------------------------------------------------


def parse_failures(report):
    """Return [(url, error)] for every failure line in a lychee report."""
    failures = []
    for line in report.splitlines():
        match = FAILURE_RE.match(line)
        # Older lychee versions listed successful redirects in the same format.
        if not match or match[1].startswith("2"):
            continue
        code, url, rest = match.groups()
        reason = rest.partition("|")[2].strip()
        failures.append((url, f"[{code}] {reason}".strip()))
    return failures


def summary_count(report, name):
    match = re.search(rf"^\|[^|\n]*\b{name}\s*\|\s*(\d+)\s*\|", report, re.M)
    return int(match[1]) if match else None


def parse_report(report):
    """Return {url: error}, after checking it against the summary table.

    Without this check, a change in lychee's output format would look like
    every link recovering, and would wipe the history.
    """
    failures = parse_failures(report)
    counts = {
        name: summary_count(report, name)
        for name in ("Total", "Unique", "Errors", "Timeouts")
    }
    missing = [name for name, count in counts.items() if count is None]
    if missing:
        raise ReportError(f"summary table has no count for: {', '.join(missing)}")
    expected = counts["Errors"] + counts["Timeouts"]
    # A URL that appears twice may be counted twice but listed once.
    repeats = counts["Total"] - counts["Unique"]
    if not expected - repeats <= len(failures) <= expected:
        raise ReportError(
            f"summary reports {expected} failures, but {len(failures)} were parsed"
        )
    return dict(failures)


def normalize(url):
    """lychee adds a trailing slash to bare domains, the README may not."""
    return url.rstrip("/")


def readme_links(readme):
    return {normalize(url): name for name, url in README_LINK_RE.findall(readme)}


# --- History ---------------------------------------------------------------


def apply_report(history, failures, checked):
    """Return the new history. Links that passed lose their entry.

    An unknown result neither starts, extends nor resets a streak.
    """
    day = checked.isoformat()
    old = history["links"]
    links = {}
    for url, error in sorted(failures.items()):
        if error.startswith(UNKNOWN_CODES):
            if url in old:
                links[url] = old[url]
            continue
        previous = old.get(url, {"first_failed": day, "failed_checks": 0})
        links[url] = {
            "first_failed": previous["first_failed"],
            "last_failed": day,
            "failed_checks": previous["failed_checks"] + 1,
            "last_error": error,
        }
    return {"last_checked": day, "links": links}


def seed_history(issues):
    history = {"last_checked": None, "links": {}}
    for issue in sorted(issues, key=lambda i: i["createdAt"]):
        if issue["author"]["login"] not in ("app/github-actions", "github-actions[bot]"):
            continue
        checked = date.fromisoformat(issue["createdAt"][:10])
        history = apply_report(history, dict(parse_failures(issue["body"])), checked)
    return history


def days_failing(entry):
    first = date.fromisoformat(entry["first_failed"])
    return (date.fromisoformat(entry["last_failed"]) - first).days


# --- Issues ----------------------------------------------------------------


def cell(text):
    return text.replace("|", "\\|")


def render_report(history, names, run_url):
    links = sorted(
        history["links"].items(), key=lambda item: (-days_failing(item[1]), item[0])
    )
    lines = [REPORT_MARKER, f"Last checked: {history['last_checked']}", ""]
    if links:
        lines += [
            "| Link | Failing since | Days | Failed checks | Last error |",
            "| --- | --- | ---: | ---: | --- |",
        ]
        for url, entry in links:
            name = names.get(normalize(url), url)
            lines.append(
                f"| [{cell(name)}]({url}) | {entry['first_failed']} "
                f"| {days_failing(entry)} | {entry['failed_checks']} "
                f"| {cell(entry['last_error'])} |"
            )
    else:
        lines.append("All links are reachable.")
    lines += ["", "A single successful check resets a link's count. Blocked checks (403 or 429) are ignored."]
    if run_url:
        lines += ["", f"[Full report]({run_url})"]
    return "\n".join(lines) + "\n"


def render_dead(url, entry):
    return (
        f"<!-- link-health:dead url={url} since={entry['first_failed']} -->\n"
        f"<{url}> has not passed a check since {entry['first_failed']}.\n\n"
        f"- Days failing: {days_failing(entry)}\n"
        f"- Failed checks: {entry['failed_checks']}\n"
        f"- Last error: {entry['last_error']}\n\n"
        "Update or remove the link in the README. This issue closes by itself "
        "if the link recovers or is removed. If you close it, it stays closed "
        "unless the link recovers and then fails for this long again.\n"
    )


def plan_issues(history, names, report_issues, dead_issues, threshold, min_checks, run_url):
    """Return the list of changes that make the issues match the history."""
    actions = []

    body = render_report(history, names, run_url)
    current = next(
        (i for i in report_issues if i["state"] == "OPEN" and REPORT_MARKER in i["body"]),
        None,
    )
    if current:
        actions.append({"do": "edit", "number": current["number"], "body": body})
    else:
        actions.append(
            {"do": "create", "title": REPORT_TITLE, "label": REPORT_LABEL, "body": body}
        )

    links = history["links"]
    known = set()
    for issue in dead_issues:
        match = DEAD_MARKER_RE.search(issue["body"])
        if not match:
            continue
        url, since = match.groups()
        known.add((url, since))
        active = url in links and links[url]["first_failed"] == since
        if issue["state"] == "OPEN" and not active:
            if normalize(url) not in names:
                comment = "This link is no longer in the README."
            else:
                comment = "This link has recovered: it passed a check."
            actions.append({"do": "close", "number": issue["number"], "comment": comment})

    for url, entry in links.items():
        if days_failing(entry) < threshold or entry["failed_checks"] < min_checks:
            continue
        if (url, entry["first_failed"]) in known:
            continue
        name = names.get(normalize(url), url)
        actions.append(
            {
                "do": "create",
                "title": f"Unreachable for {threshold // 30}+ months: {name}",
                "label": DEAD_LABEL,
                "body": render_dead(url, entry),
            }
        )
    return actions


def gh(*args, stdin=None):
    result = subprocess.run(
        ["gh", *args], input=stdin, stdout=subprocess.PIPE, text=True, check=True
    )
    return result.stdout


def list_issues(label):
    return json.loads(
        gh(
            "issue", "list", "--state", "all", "--limit", "1000", "--label", label,
            "--json", "number,state,author,createdAt,body",
        )
    )


def perform(action):
    if action["do"] == "create":
        gh(
            "issue", "create", "--title", action["title"], "--label", action["label"],
            "--body-file", "-", stdin=action["body"],
        )
    elif action["do"] == "edit":
        gh("issue", "edit", str(action["number"]), "--body-file", "-", stdin=action["body"])
    else:
        gh("issue", "close", str(action["number"]), "--comment", action["comment"])


def describe(action):
    target = action.get("title") or f"#{action['number']}"
    detail = action.get("body") or action["comment"]
    return f"### {action['do'].capitalize()}: {target}\n\n{detail}\n"


# --- Commands --------------------------------------------------------------


def write_history(path, history):
    path.write_text(json.dumps(history, indent=2, ensure_ascii=False) + "\n")


def cmd_seed(args):
    history = seed_history(list_issues(OLD_REPORT_LABEL))
    write_history(args.history, history)
    print(f"Seeded {len(history['links'])} failing links, up to {history['last_checked']}")


def cmd_update(args):
    history = json.loads(args.history.read_text())
    failures = parse_report(args.report.read_text())
    write_history(args.history, apply_report(history, failures, args.date))
    unknown = [url for url, error in failures.items() if error.startswith(UNKNOWN_CODES)]
    print(f"Recorded {len(failures) - len(unknown)} failing links")
    for url in unknown:
        print(f"Unknown, checker was blocked: {url}")


def cmd_sync(args):
    actions = plan_issues(
        json.loads(args.history.read_text()),
        readme_links(args.readme.read_text()),
        list_issues(REPORT_LABEL),
        list_issues(DEAD_LABEL),
        args.threshold_days,
        args.min_failed_checks,
        args.run_url,
    )
    if args.dry_run:
        print("## Dry run: planned issue changes\n")
        print("\n".join(describe(action) for action in actions))
        return
    gh("label", "create", REPORT_LABEL, "--force", "--color", "84b6eb",
       "--description", "Rolling link check report")
    gh("label", "create", DEAD_LABEL, "--force", "--color", "fc2929",
       "--description", "Link has been unreachable for a long time")
    for action in actions:
        perform(action)
        print(f"{action['do']}: {action.get('title') or action['number']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    seed = commands.add_parser("seed")
    seed.set_defaults(run=cmd_seed)

    update = commands.add_parser("update")
    update.add_argument("--report", type=Path, required=True)
    update.add_argument(
        "--date", type=date.fromisoformat, default=datetime.now(timezone.utc).date()
    )
    update.set_defaults(run=cmd_update)

    sync = commands.add_parser("sync-issues")
    sync.add_argument("--readme", type=Path, default=Path("README.md"))
    sync.add_argument("--run-url", default="")
    sync.add_argument("--dry-run", action="store_true")
    sync.add_argument(
        "--threshold-days", type=int, default=os.environ.get("THRESHOLD_DAYS", "180")
    )
    sync.add_argument(
        "--min-failed-checks", type=int, default=os.environ.get("MIN_FAILED_CHECKS", "12")
    )
    sync.set_defaults(run=cmd_sync)

    for command in (seed, update, sync):
        command.add_argument("--history", type=Path, required=True)

    args = parser.parse_args()
    try:
        args.run(args)
    except ReportError as error:
        sys.exit(f"Unexpected lychee report, history left unchanged: {error}")


if __name__ == "__main__":
    main()
