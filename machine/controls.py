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
    out = ROOT / "out"
    out.mkdir(exist_ok=True)
    (out / "controls.json").write_text(json.dumps(values, separators=(",", ":")) + "\n",
                                       encoding="utf-8", newline="\n")
    gh.notice("CONTROLS", "calls=" + json.dumps(values, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        gh.notice("CONTROLS", "controls failed: " + str(error))
        raise SystemExit(0)
