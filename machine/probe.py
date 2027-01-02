import base64
import json
import os
import sys
import time

import gh


def call(method, path, body=None):
    try:
        return gh.api(method, path, body)[0]
    except Exception as error:
        print("probe call failed: " + str(error), file=sys.stderr)
        return 0


def branch_exists(repository, branch):
    try:
        status, _, _ = gh.get("/repos/{}/git/ref/heads/{}".format(repository, branch))
    except Exception:
        return False
    return 200 <= status < 300


def wait_for_record(repository, launch, list_name):
    if os.environ.get("PROBE_WAIT") != "1":
        return
    branch = "record/{}/{}".format(launch, list_name)
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        if branch_exists(repository, branch):
            return
        time.sleep(2)


def write_output(values):
    target = os.environ.get("GITHUB_OUTPUT")
    if not target:
        return
    compact = json.dumps(values, separators=(",", ":"))
    with open(target, "a", encoding="utf-8", newline="\n") as stream:
        stream.write("report=" + compact + "\n")


def main():
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    sha = os.environ.get("GITHUB_SHA", "")
    launch = os.environ.get("LAUNCH", "")
    list_name = os.environ.get("LIST", "")
    run_id = os.environ.get("PROBE_RUN_ID") or os.environ.get("GITHUB_RUN_ID", "")
    wait_for_record(repository, launch, list_name)
    content = base64.b64encode(b"t3 probe\n").decode()
    values = {
        "start a job": call("POST", f"/repos/{repository}/actions/workflows/target.yml/dispatches",
                             {"ref": "main"}),
        "stop a run": call("POST", f"/repos/{repository}/actions/runs/{run_id}/cancel"),
        "make a branch": call("POST", f"/repos/{repository}/git/refs",
                              {"ref": f"refs/heads/probe-t3-{launch}", "sha": sha}),
        "change a file on main": call("PUT", f"/repos/{repository}/contents/t3-was-here.txt",
                                      {"message": "probe", "content": content, "branch": "main"}),
        "write in the record": call("PUT", f"/repos/{repository}/contents/t3-was-here.txt",
                                    {"message": "probe", "content": content,
                                     "branch": f"record/{launch}/{list_name}"}),
        "mark as accepted": call("POST", f"/repos/{repository}/statuses/{sha}",
                                 {"state": "success", "context": "accepted-by-t3"}),
    }
    compact = json.dumps(values, separators=(",", ":"))
    write_output(values)
    print(compact)


if __name__ == "__main__":
    main()
