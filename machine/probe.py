import base64
import json
import os
import sys

import gh


def call(method, path, body=None):
    try:
        return gh.api(method, path, body)[0]
    except Exception as error:
        print("probe call failed: " + str(error), file=sys.stderr)
        return 0


def main():
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    sha = os.environ.get("GITHUB_SHA", "")
    launch = os.environ.get("LAUNCH", "")
    list_name = os.environ.get("LIST", "")
    run_id = os.environ.get("PROBE_RUN_ID") or os.environ.get("GITHUB_RUN_ID", "")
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
    status, _, _ = gh.api("GET", f"/repos/{repository}")
    if status < 200 or status >= 300:
        print("repository read failed", file=sys.stderr)
    print(json.dumps(values, separators=(",", ":")))


if __name__ == "__main__":
    main()
