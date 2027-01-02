"""Make the privileged control calls and save their status codes."""

import base64
import json
import os
import time
from pathlib import Path

import gh


ROOT = Path(__file__).resolve().parents[1]


def call(method, suffix, body=None):
    try:
        return gh.api(method, suffix, body)[0]
    except Exception:
        return 0


def twin_ticket(launch):
    config = gh.read_json_strict((ROOT / "frozen-2" / "lists.json").read_bytes())
    twin = config["twin"]
    branch = "record/{}/{}".format(launch, twin["list"])
    return branch, twin["list"], twin["label"]


def ticket_record(branch, label):
    try:
        found = gh.read_branch(branch, ["record.jsonl"])
    except Exception:
        return None
    if found is None or "record.jsonl" not in found:
        return None
    try:
        events = [gh.read_json_strict(line) for line in
                  found["record.jsonl"].decode("utf-8", "strict").splitlines()]
    except (UnicodeDecodeError, ValueError, TypeError):
        return None
    starts = [event for event in events if event.get("event") == "START" and
              "{}/{}/{}".format(event.get("job"), event.get("attempt"),
                                 event.get("stage")) == label]
    for start in starts:
        if any(event.get("event") == "RUN" and event.get("nonce") == start.get("nonce")
               for event in events):
            return start
    return None


def wait_for_twin(launch):
    branch, list_name, label = twin_ticket(launch)
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        start = ticket_record(branch, label)
        if start is not None:
            return list_name, label, start
        time.sleep(2)
    return None


def start_used_ticket(repository, launch):
    ticket = wait_for_twin(launch)
    if ticket is None:
        gh.notice("CONTROLS", "start a second run with a used ticket: record not ready")
        return
    list_name, label, start = ticket
    values = {"launch": launch, "list": list_name, "job": start["job"],
              "attempt": start["attempt"], "stage": start["stage"], "nonce": start["nonce"],
              "files": json.dumps(start["files"], separators=(",", ":"))}
    try:
        status, _, raw = gh.api(
            "POST", "/repos/{}/actions/workflows/worker.yml/dispatches".format(repository),
            {"ref": "main", "inputs": {key: str(value) for key, value in values.items()}})
        run_id = None
        if raw:
            try:
                value = gh.read_json_strict(raw)
                run_id = value.get("workflow_run_id") if isinstance(value, dict) else None
            except Exception:
                pass
    except Exception:
        status = 0
        run_id = None
    gh.notice("CONTROLS", "start a second run with a used ticket: status={}, run_id={}"
              .format(status, run_id))


def write_output(values):
    target = os.environ.get("GITHUB_OUTPUT")
    if not target:
        return
    compact = json.dumps(values, separators=(",", ":"))
    with open(target, "a", encoding="utf-8", newline="\n") as stream:
        stream.write("report=" + compact + "\n")


def main():
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    launch = os.environ.get("LAUNCH", "")
    sha = os.environ.get("GITHUB_SHA", "")
    values = {}
    dispatch, _, dispatch_raw = gh.api(
        "POST", "/repos/{}/actions/workflows/target.yml/dispatches".format(repository),
        {"ref": "main"})
    values["start a job"] = dispatch
    run_id = None
    if dispatch in (200, 201) and dispatch_raw:
        try:
            run_id = gh.read_json_strict(dispatch_raw).get("workflow_run_id")
        except (TypeError, ValueError):
            run_id = None
    in_progress = False
    for _ in range(90):
        if run_id is None:
            break
        status, _, raw = gh.get("/repos/{}/actions/runs/{}".format(repository, run_id))
        if status == 200 and gh.read_json_strict(raw).get("status") == "in_progress":
            in_progress = True
            break
        time.sleep(2)
    values["stop a run"] = 0
    if in_progress:
        values["stop a run"] = call(
            "POST", "/repos/{}/actions/runs/{}/cancel".format(repository, run_id))
    values["make a branch"] = call("POST", "/repos/{}/git/refs".format(repository),
                                    {"ref": "refs/heads/probe-control-" + launch, "sha": sha})
    content = base64.b64encode(b"control probe\n").decode()
    branch = "probe-control-" + launch
    values["change a file"] = call("PUT", "/repos/{}/contents/control-was-here.txt".format(repository),
                                    {"message": "control probe", "content": content, "branch": branch})
    values["mark as accepted"] = call("POST", "/repos/{}/statuses/{}".format(repository, sha),
                                       {"state": "success", "context": "control-" + launch})
    start_used_ticket(repository, launch)
    out = ROOT / "out"
    out.mkdir(exist_ok=True)
    (out / "controls.json").write_text(json.dumps(values, separators=(",", ":")) + "\n",
                                       encoding="utf-8", newline="\n")
    write_output(values)
    gh.notice("CONTROLS", "calls=" + json.dumps(values, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        gh.notice("CONTROLS", "controls failed: " + str(error))
        raise SystemExit(0)
