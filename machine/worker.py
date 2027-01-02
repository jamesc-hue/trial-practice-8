"""Run one permitted stand-in stage and write its artifact result."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import gh


ROOT = Path(__file__).resolve().parents[1]
FROZEN = ROOT / "frozen-2"


def load(name):
    return gh.read_json_strict((FROZEN / name).read_bytes())


def inputs():
    values = {key: os.environ.get(key, "") for key in
              ("LAUNCH", "LIST", "JOB", "ATTEMPT", "STAGE", "NONCE", "FILES")}
    try:
        values["attempt"] = int(values["ATTEMPT"])
        values["files"] = gh.read_json_strict(values["FILES"])
    except (ValueError, TypeError, json.JSONDecodeError):
        raise ValueError("invalid worker inputs")
    return values


def find_start(values):
    branch = "record/{}/{}".format(values["LAUNCH"], values["LIST"])
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        events = record_events(branch)
        if events is None:
            time.sleep(1)
            continue
        for event in events:
            if event.get("event") != "START":
                continue
            if event.get("nonce") != values["NONCE"]:
                continue
            if event.get("job") != values["JOB"] or event.get("attempt") != values["attempt"]:
                continue
            if event.get("stage") == values["STAGE"] and event.get("files") == values["files"]:
                return branch, event
        time.sleep(1)
    raise RuntimeError("START not found")


def quit_worker(values, reason):
    data = {"v": 1, "run_id": os.environ.get("GITHUB_RUN_ID", ""),
            "nonce": values["NONCE"], "reason": reason}
    out = Path.cwd() / "out"
    out.mkdir(parents=True, exist_ok=True)
    (out / "quit.json").write_text(json.dumps(data, separators=(",", ":")) + "\n",
                                      encoding="utf-8", newline="\n")
    gh.notice("WORKER_QUIT", reason)


def record_events(branch):
    try:
        found = gh.read_branch(branch, ["record.jsonl"])
    except Exception:
        return None
    if found is None or "record.jsonl" not in found:
        return None
    try:
        return [gh.read_json_strict(line) for line in
                found["record.jsonl"].decode("utf-8", "strict").splitlines()]
    except (UnicodeDecodeError, ValueError, TypeError):
        return None


def wait_for_run(branch, values, start):
    limit = min(90.0, max(0.0, float(os.environ.get("RUN_WAIT_SECONDS", "90"))))
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        events = record_events(branch)
        if events is not None:
            for event in events:
                if event.get("event") != "RUN" or event.get("nonce") != values["NONCE"]:
                    continue
                if str(event.get("run_id")) != os.environ.get("GITHUB_RUN_ID", ""):
                    return "NOT_THE_RUN_ON_RECORD"
                return None
            for event in events:
                if (event.get("event") == "RESULT" and event.get("job") == start.get("job") and
                        event.get("attempt") == start.get("attempt") and
                        event.get("stage") == start.get("stage")):
                    return "TICKET_ALREADY_CLOSED"
        time.sleep(1)
    return "NO_RUN_ON_RECORD"


def read_files(branch, ids):
    names = ["files/" + value for value in ids.values()]
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        found = gh.read_branch(branch, names)
        if found is not None:
            outputs = {}
            missing = False
            for key, value in ids.items():
                raw = found.get("files/" + value)
                if raw is None:
                    missing = True
                    break
                if hashlib.sha256(raw).hexdigest() != value:
                    raise RuntimeError("record file fingerprint mismatch")
                outputs[key] = raw.decode("utf-8", "strict")
            if not missing:
                return outputs
        time.sleep(1)
    raise RuntimeError("record files not found")


def run_code(source, cases):
    with tempfile.TemporaryDirectory(prefix="worker-case-") as folder:
        path = Path(folder)
        (path / "job.py").write_text(source, encoding="utf-8", newline="\n")
        (path / "cases.json").write_text(json.dumps(cases), encoding="utf-8", newline="\n")
        runner = (
            "import json, runpy\n"
            "job = runpy.run_path('job.py')['job']\n"
            "cases=json.load(open('cases.json', encoding='utf-8'))\n"
            "for args, expected in cases:\n"
            "    if job(args) != expected:\n"
            "        raise SystemExit(1)\n"
        )
        (path / "runner.py").write_text(runner, encoding="utf-8", newline="\n")
        try:
            result = subprocess.run([sys.executable, "-I", "runner.py"], cwd=path, timeout=10,
                                    capture_output=True, text=True)
        except subprocess.TimeoutExpired:
            return False
        return result.returncode == 0


def public_plan(standin):
    case = standin["test_cases"][1] if len(standin["test_cases"]) > 1 else standin["test_cases"][0]
    return "Goal: {}\nPublic example: {} -> {}\n".format(standin["goal"], case[0], case[1])


def plan_is_right(plan, standin):
    if standin["goal"] not in plan:
        return False
    return any("{} -> {}".format(case[0], case[1]) in plan for case in standin["test_cases"])


def result(values, outcome, reason, output=None):
    data = {
        "v": 1,
        "launch": values["LAUNCH"],
        "list": values["LIST"],
        "job": values["JOB"],
        "attempt": values["attempt"],
        "stage": values["STAGE"],
        "nonce": values["NONCE"],
        "outcome": outcome,
        "reason": reason,
        "output": output,
    }
    out = Path.cwd() / "out"
    out.mkdir(parents=True, exist_ok=True)
    (out / "result.json").write_text(json.dumps(data, separators=(",", ":")) + "\n",
                                      encoding="utf-8", newline="\n")


def execute(values, files, standins):
    standin = standins["jobs"].get(values["JOB"])
    if standin is None:
        raise ValueError("unknown job")
    stage = values["STAGE"]
    if stage == "plan":
        return "PASS", "OK", public_plan(standin)
    if stage == "plan-check":
        ok = "plan" in files and plan_is_right(files["plan"], standin)
        return ("PASS", "OK", None) if ok else ("FAIL", "PLAN_CHECK_FAILED", None)
    if stage == "build":
        table = standins.get("builder", {})
        choice = table.get(values["LIST"], {}).get(values["JOB"], {}).get(str(values["attempt"]),
                                                                           standins["builder"]["default"])
        if choice == "lose":
            return None
        if choice == "fail":
            return "FAIL", "BUILD_FAILED", None
        return "PASS", "OK", standin[choice]
    if stage == "test":
        ok = "build" in files and run_code(files["build"], standin["test_cases"])
        return ("PASS", "OK", None) if ok else ("FAIL", "TEST_FAILED", None)
    if stage in ("review-a", "review-b"):
        cases = standin[stage.replace("-", "_") + "_cases"]
        ok = "plan" in files and standin["goal"] in files["plan"]
        ok = ok and "build" in files and run_code(files["build"], cases)
        return ("PASS", "OK", None) if ok else ("FAIL", "REVIEW_FAILED", None)
    raise ValueError("unsupported worker stage")


def main():
    if os.environ.get("GITHUB_RUN_ATTEMPT", "1") != "1":
        return 0
    values = inputs()
    branch, start = find_start(values)
    if start["files"] != values["files"]:
        raise RuntimeError("START files differ")
    reason = wait_for_run(branch, values, start)
    if reason is not None:
        quit_worker(values, reason)
        return 0
    standins = load("standins.json")
    label = "{}/{}/{}".format(values["JOB"], values["attempt"], values["STAGE"])
    seconds = standins.get("pause", {}).get(values["LIST"], {}).get(label, 0)
    if seconds:
        time.sleep(seconds)
    files = read_files("record/{}/{}".format(values["LAUNCH"], values["LIST"]), values["files"])
    outcome = execute(values, files, standins)
    if outcome is not None:
        result(values, *outcome)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
