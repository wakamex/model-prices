"""Start the price update workflow when models.dev changes a tracked provider, and report
its failures to the model-prices agent session.

Meant to run every minute from a timer. Each run asks for the head of models.dev's default
branch with `git ls-remote`, which costs one small request. Only when the head has moved
does it list the provider folders through the GitHub API, one request, and compare the
tree hashes of the tracked providers with the last run's. models.dev merges reseller
catalog syncs many times an hour, so most new heads change no tracked provider and start
nothing. A change starts `update-prices.yml`, which imports, checks, and publishes.

Each run also looks at the workflow's latest completed run. A failure is sent once,
through Panetone, to the session named model-prices, with the run's link and its failed
check lines; it is marked as reported only once Panetone accepts it, and its Panetone
message id is derived from the run, so a repeated send delivers nothing. A failure whose only
errors are fetch timeouts or HTTP 5xx server errors is sent only when the run before it also
failed, since such a failure usually clears on the next run.

A run that cannot reach GitHub, such as during a brief network outage, logs it and exits
cleanly; only UNREACHABLE_LIMIT such runs in a row fail the unit, so a lasting outage or
a broken GitHub login still shows as a failed service.

It also starts `watch-pages.yml` once an hour. GitHub runs this repository's scheduled
workflows hours late, and an hourly schedule there ran twice in thirteen hours, while a
dispatched run starts at once; the pages are still fetched from GitHub's runners.

State is kept in $XDG_STATE_HOME/model-prices/models-dev.json, and is replaced whole on
each save. The workflows' own schedules still run, so a missed change is picked up later.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from model_prices.backfill import LAB_PROVIDERS, TRACKED_PROVIDERS  # noqa: E402

MODELS_DEV = "anomalyco/models.dev"
REPOSITORY = "wakamex/model-prices"
WORKFLOW = "update-prices.yml"
PAGE_WATCH = "watch-pages.yml"
PAGE_WATCH_INTERVAL = 3600
SESSION = "model-prices"
GH = os.environ.get("GH", "gh")
PANETONE = os.environ.get("PANETONE", "panetone")
STATE = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / (
    "model-prices/models-dev.json")
# A tracked provider's files can link to another provider's, such as StepFun's global
# models to its China ones, so those folders are watched too.
WATCHED = {*TRACKED_PROVIDERS, *LAB_PROVIDERS}
# Runs in a row that cannot reach GitHub before the unit fails.
UNREACHABLE_LIMIT = 10


# The run's end, which main sets inside the unit's 120-second start timeout, so a slow network
# ends a run as a counted timeout before systemd kills it.
RUN_SECONDS = 100
deadline: float | None = None


def _run(*command: str) -> str:
    """A command's output, given at most 60 seconds and no more than the run has left."""
    left = 60.0 if deadline is None else min(60.0, deadline - time.monotonic())
    if left <= 0:
        raise subprocess.TimeoutExpired(command, 0)
    return subprocess.run(command, check=True, capture_output=True, text=True, timeout=left).stdout


def head() -> str:
    """The commit at the head of models.dev's default branch."""
    return _run("git", "ls-remote", f"https://github.com/{MODELS_DEV}.git", "HEAD").split()[0]


def tracked_trees(commit: str) -> dict[str, str]:
    """The tree hash of each watched provider folder at `commit`."""
    listing = json.loads(_run(GH, "api", f"repos/{MODELS_DEV}/contents/providers?ref={commit}"))
    return {entry["name"]: entry["sha"] for entry in listing if entry["name"] in WATCHED}


def failed_lines(run: int) -> list[str]:
    """The check report lines and raised errors of a failed run, or its failed step's last
    lines when it has none. The whole log is read, since a step that records a failure
    for a later step to report, such as reading an official page, does not fail itself."""
    def messages(*flags: str) -> list[str]:
        log = _run(GH, "run", "view", str(run), "--repo", REPOSITORY, *flags).splitlines()
        return [re.sub(r"\x1b\[[0-9;]*m", "", line.split("Z ", 1)[-1]) for line in log]
    found = [line for line in messages("--log")
             if line.startswith(("mismatch  ", "error     ", "conflict  ", "held      ", "FAIL: "))
             or re.match(r"[A-Za-z]+Error: ", line)]
    return found or messages("--log-failed")[-15:]


def transient(lines: list[str]) -> bool:
    """Whether a failure's only reported errors are fetch timeouts or server errors, such
    as Cloudflare's 522 when a provider's server does not answer."""
    return bool(lines) and all("timed out" in line or re.search(r"HTTP Error 5\d\d", line)
                               for line in lines)


def report_failure(state: dict) -> None:
    """Send the latest completed workflow run's failure, once."""
    runs = json.loads(_run(GH, "run", "list", "--repo", REPOSITORY, "--workflow", WORKFLOW,
                           "--status", "completed", "--limit", "2",
                           "--json", "databaseId,conclusion,url,event"))
    if not runs or runs[0]["databaseId"] == state.get("reported"):
        return
    latest = runs[0]
    if latest["conclusion"] == "failure":
        lines = failed_lines(latest["databaseId"])
        if transient(lines) and not (len(runs) > 1 and runs[1]["conclusion"] == "failure"):
            return
        message = (f"The {latest['event']} run of {WORKFLOW} failed: {latest['url']}\n\n"
                   + "\n".join(lines[:30]) + "\n\nFix it, publish, and reply with the commit.")
        # A message id derived from the run makes a repeated send deliver nothing, such as
        # when the state could not be saved after the send.
        message_id = uuid.uuid5(uuid.NAMESPACE_URL, latest["url"])
        _run(PANETONE, "send", "--mode", "idle", "--as", "model-prices-watch", "--to", SESSION,
             "--id", str(message_id), message)
        print(f"reported run {latest['databaseId']}")
    state["reported"] = latest["databaseId"]


def main() -> int:
    global deadline
    deadline = time.monotonic() + RUN_SECONDS
    state = load()
    try:
        check(state)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        state["unreachable"] = state.get("unreachable", 0) + 1
        save(state)
        if state["unreachable"] >= UNREACHABLE_LIMIT:
            raise
        detail = getattr(error, "stderr", None) or error
        print(f"models.dev check skipped ({state['unreachable']} in a row): "
              f"{str(detail).strip()}", file=sys.stderr)
        return 0
    state.pop("unreachable", None)
    save(state)
    return 0


def load() -> dict:
    """The saved state. An unreadable one starts over as the first run does, recording
    models.dev's current state, since a failure there would stop every later run."""
    try:
        return json.loads(STATE.read_text())
    except FileNotFoundError:
        return {}
    except ValueError as error:
        print(f"state in {STATE} unreadable, starting over: {error}", file=sys.stderr)
        return {}


def save(state: dict) -> None:
    # Written beside the state and renamed over it, so a run killed mid-write leaves the
    # previous state whole.
    STATE.parent.mkdir(parents=True, exist_ok=True)
    partial = STATE.with_suffix(".partial")
    partial.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")
    partial.replace(STATE)


def recorded(state: dict, updates: dict, action) -> None:
    """Save `updates` to the state, then run `action`, so a state that cannot be saved, such
    as on a full disk, stops the action instead of letting it repeat every minute. An action
    that fails undoes the updates, so the next run tries again."""
    missing = object()
    previous = {key: state.get(key, missing) for key in updates}

    def undo() -> None:
        for key, value in previous.items():
            if value is missing:
                state.pop(key, None)
            else:
                state[key] = value
    state.update(updates)
    try:
        save(state)
    except OSError:
        undo()
        raise
    try:
        action()
    except Exception:
        undo()
        save(state)
        raise


def start_page_watch(state: dict, now: float | None = None) -> None:
    """Start the hourly page watch when an hour has passed since this last started it."""
    now = time.time() if now is None else now
    if now - state.get("page_watch_started", 0) < PAGE_WATCH_INTERVAL:
        return
    recorded(state, {"page_watch_started": now},
             lambda: _run(GH, "workflow", "run", PAGE_WATCH, "--repo", REPOSITORY))
    print(f"started {PAGE_WATCH}")


def check(state: dict) -> None:
    """Report the latest failed workflow run, then start the workflow if models.dev changed
    a tracked provider since the last run."""
    # A report that cannot be sent, such as while no model-prices session runs, is retried
    # next minute and does not stop the models.dev check.
    try:
        report_failure(state)
    except subprocess.CalledProcessError as error:
        print(f"failure report not sent: {error.stderr.strip() or error}", file=sys.stderr)
    try:
        start_page_watch(state)
    except subprocess.CalledProcessError as error:
        print(f"page watch not started: {error.stderr.strip() or error}", file=sys.stderr)
    commit = head()
    if commit == state.get("head"):
        return
    trees = tracked_trees(commit)
    changed = sorted(name for name in trees.keys() | state.get("trees", {}).keys()
                     if trees.get(name) != state.get("trees", {}).get(name))
    # The first run records the current state without starting anything.
    start = changed and "trees" in state
    recorded(state, {"head": commit, "trees": trees},
             lambda: _run(GH, "workflow", "run", WORKFLOW, "--repo", REPOSITORY) if start else None)
    if start:
        print(f"{commit[:9]}: started {WORKFLOW} for {', '.join(changed)}")


if __name__ == "__main__":
    sys.exit(main())
