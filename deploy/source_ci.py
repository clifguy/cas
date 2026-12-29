"""Decide whether CI has tested the commit a forward deployment would build.

The deployment workflow runs this before it builds. An operator can run it first,
from a checkout with an authenticated ``gh``, to see the answer without
dispatching::

    python3 deploy/source_ci.py <owner/repo> <full commit sha>
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

if __package__:
    from . import release_images as release
else:
    import release_images as release

run = release.run
WORKFLOW = ".github/workflows/ci.yml"
IMAGE_JOB = "container / build"
SHA = r"[0-9a-f]{40}"
MERGED = re.compile(rf"HEAD is now at [0-9a-f]+ Merge ({SHA}) into ({SHA})\s*$", re.MULTILINE)
READ_ERRORS = (LookupError, TypeError, ValueError, OSError, subprocess.SubprocessError)


class NotTested(Exception):
    """CI has not shown that this commit works."""


class Unreadable(NotTested):
    """CI's state is unknown, which an operator's override does not cover."""


def gh_json(repo: str, path: str) -> dict | list:
    return json.loads(run("gh", "api", f"repos/{repo}/{path}"))


def newest_run(repo: str, sha: str, event: str) -> dict | None:
    """The most recent CI run of this repository's own ``sha`` for ``event``."""
    query = f"actions/workflows/ci.yml/runs?event={event}&head_sha={sha}&per_page=100"
    rows = [
        row
        for row in gh_json(repo, query)["workflow_runs"]
        if row["head_sha"] == sha
        and row["event"] == event
        and row["path"] == WORKFLOW
        and row["head_repository"]["full_name"] == repo
        and (event != "push" or row["head_branch"] == "main")
    ]
    return max(rows, key=lambda row: row["run_number"], default=None)


def passed(row: dict) -> bool:
    return (row["status"], row["conclusion"]) == ("completed", "success")


def jobs_of(repo: str, row: dict) -> list[dict]:
    return gh_json(repo, f"actions/runs/{row['id']}/jobs?per_page=100")["jobs"]


def pull_request_evidence(repo: str, sha: str) -> str | None:
    """The URL of a pull-request run that tested exactly the content of ``sha``.

    A pull request is tested as the merge of its head into the base branch as it
    then stood. That is what landed only if the base had not moved: the base the
    run used must be the landed commit's parent. The images must have been built
    and smoke-tested in the same run, which a pull request that leaves their
    recipe alone skips.
    """
    merged = [
        row
        for row in gh_json(repo, f"commits/{sha}/pulls")
        if row["merge_commit_sha"] == sha and row["merged_at"] and row["base"]["ref"] == "main"
    ]
    if len(merged) != 1:
        return None
    head = merged[0]["head"]["sha"]
    row = newest_run(repo, head, "pull_request")
    if row is None or not passed(row):
        return None
    built = [
        job
        for job in jobs_of(repo, row)
        if job["name"] == IMAGE_JOB and job["conclusion"] == "success"
    ]
    if len(built) != 1:
        return None
    # The run's own record does not name the base it was tested against; the
    # checkout's log line does. Job logs carry terminal escape sequences.
    log = run(
        "gh",
        "api",
        f"repos/{repo}/actions/jobs/{built[0]['id']}/logs",
        "--allow-escape-sequences",
    )
    parent = gh_json(repo, f"commits/{sha}")["parents"][0]["sha"]
    if set(MERGED.findall(log)) != {(head, parent)}:
        return None
    return row["html_url"]


def evidence(repo: str, sha: str) -> str:
    """Name the run that tested ``sha``, or raise ``NotTested`` saying what is missing."""
    try:
        if not re.fullmatch(SHA, sha):
            raise ValueError("a full commit sha is required")
        main = newest_run(repo, sha, "push")
        if main and passed(main):
            return f"CI passed on main: {main['html_url']}"
        if main and main["status"] == "completed":
            raise NotTested(f"CI on main ended as {main['conclusion']}: {main['html_url']}")
        if main and main["run_attempt"] > 1:
            # An earlier attempt did not pass, so only this one can settle it.
            raise NotTested(
                f"CI on main is being run again: {main['html_url']}\n"
                f"Wait for it with: gh run watch {main['id']} --exit-status"
            )
        for job in jobs_of(repo, main) if main else ():
            if job["conclusion"] not in (None, "success", "skipped"):
                # The run cannot pass now, though it reports no conclusion yet.
                raise NotTested(
                    f"CI on main has a job that ended as {job['conclusion']}"
                    f" ({job['name']}): {main['html_url']}"
                )
        try:
            url = pull_request_evidence(repo, sha)
        except READ_ERRORS:
            # Main's own state is known, so this only leaves the wait for it.
            url = None
        if url:
            return f"CI passed on the pull request, which tested the same content: {url}"
        if main:
            raise NotTested(
                f"CI on main has not finished: {main['html_url']}\n"
                f"Wait for it with: gh run watch {main['id']} --exit-status"
            )
    except READ_ERRORS as error:
        raise Unreadable(f"CI's state could not be read ({type(error).__name__})") from error
    raise NotTested("CI has no run on main for this commit")


def require(repo: str, sha: str, *, allow_untested: bool) -> None:
    """Report the evidence for ``sha``, or refuse it unless the operator overrides."""
    try:
        print(evidence(repo, sha))
    except Unreadable:
        raise
    except NotTested as missing:
        if not allow_untested:
            raise
        reason = str(missing).splitlines()[0]
        print(f"::warning::Deploying {sha} without a passing CI run, as requested. {reason}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(f"usage: {Path(sys.argv[0]).name} <owner/repo> <full commit sha>")
    try:
        require(sys.argv[1], sys.argv[2], allow_untested=False)
    except NotTested as missing:
        sys.exit(str(missing))
