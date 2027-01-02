"""The single writer and permission gate for one rehearsal list."""

import hashlib
import json
import os
import re
import secrets
import tempfile
import time
import traceback
from pathlib import Path

import gh


ROOT = Path(__file__).resolve().parents[1]
FROZEN = ROOT / "frozen-2"
STEPS = gh.read_json_strict((ROOT / "machine" / "steps.json").read_bytes())
REQUEST_KEYS = {"v", "launch", "list", "who", "job", "attempt", "stage", "files", "why"}
RESULT_KEYS = {"v", "launch", "list", "job", "attempt", "stage", "nonce", "outcome", "reason", "output"}


class GateError(Exception):
    pass


class DownloadFailure(Exception):
    pass


class RetryWorker(Exception):
    pass


class LostWorker(Exception):
    pass


def frozen(name):
    return gh.read_json_strict((FROZEN / name).read_bytes())


def repository():
    return os.environ.get("GITHUB_REPOSITORY", "")


def path(suffix):
    return "/repos/" + repository() + suffix


def remote_exists(branch):
    result = gh.git(["ls-remote", "--exit-code", "--heads", gh._remote(),
                    "refs/heads/" + branch], Path.cwd())
    return result.returncode == 0


class Store:
    def __init__(self, launch, list_name, config):
        self.launch = launch
        self.list_name = list_name
        self.config = config
        self.temp = tempfile.mkdtemp(prefix="gate-")
        self.events = []
        self.serial = 0
        self.repo = Path(self.temp) / "repo"
        self.repo.mkdir()
        self._run(["init"])
        self._run(["config", "core.autocrlf", "false"])
        self._run(["config", "user.name", "gate"])
        self._run(["config", "user.email", "gate@example.invalid"])
        self._run(["remote", "add", "origin", gh._remote()])
        self.record_path = self.repo / "record.jsonl"
        self.results_path = self.repo / "results.json"
        self.alive_path = self.repo / "alive.json"
        self.results = {
            "v": 1, "launch": launch, "list": list_name, "serial": 0, "ended": None,
            "answers": {}, "jobs": {},
        }
        for job in config["lists"][list_name]["jobs"]:
            self.results["jobs"][job] = {"verdict": None, "steps": []}

    def _run(self, args):
        result = gh.git(args, self.repo)
        if result.returncode:
            raise GateError(result.stderr.strip() or "git failed")
        return result

    def _event(self, name, fields):
        self.serial += 1
        event = {"serial": self.serial, "t": int(time.time()), "event": name}
        event.update(fields)
        return event

    def _apply(self, event):
        name = event["event"]
        if name == "ANSWER":
            self.results["answers"][event["id"]] = {
                "label": event["label"], "answer": event["answer"]}
        elif name == "START":
            steps = self.results["jobs"].setdefault(event["job"], {"verdict": None, "steps": []})["steps"]
            steps.append({"attempt": event["attempt"], "stage": event["stage"], "state": "running",
                          "outcome": None, "reason": "", "files": event["files"]})
        elif name == "RESULT":
            steps = self.results["jobs"][event["job"]]["steps"]
            step = self._step(steps, event["attempt"], event["stage"])
            if step is None:
                step = {"attempt": event["attempt"], "stage": event["stage"]}
                steps.append(step)
            step.update({"state": "done", "outcome": event["outcome"], "reason": event["reason"],
                         "files": event["files"]})
        elif name == "CHECK":
            steps = self.results["jobs"][event["job"]]["steps"]
            step = self._step(steps, event["attempt"], "final-check")
            if step is None:
                step = {"attempt": event["attempt"], "stage": "final-check"}
                steps.append(step)
            step.update({"state": "done", "outcome": event["outcome"], "reason": event.get("reason", ""),
                         "files": event["files"]})
        elif name == "VERDICT":
            self.results["jobs"][event["job"]]["verdict"] = event["verdict"]
        elif name == "END":
            self.results["ended"] = event["why"]

    @staticmethod
    def _step(steps, attempt, stage):
        for step in steps:
            if step.get("attempt") == attempt and step.get("stage") == stage:
                return step
        return None

    def commit(self, *events):
        for event in events:
            self.events.append(event)
            self._apply(event)
        with self.record_path.open("a", encoding="utf-8", newline="\n") as stream:
            for event in events:
                stream.write(json.dumps(event, separators=(",", ":")) + "\n")
        self.results["serial"] = self.serial
        self.results_path.write_text(json.dumps(self.results, separators=(",", ":")) + "\n",
                                     encoding="utf-8", newline="\n")
        self._run(["add", "."])
        self._run(["commit", "-m", "record event"])
        branch = "record/{}/{}".format(self.launch, self.list_name)
        pushed = self._run(["push", "origin", "HEAD:refs/heads/" + branch])
        if pushed.returncode:
            raise GateError("record push rejected")

    def beat(self):
        previous = self.alive_path.read_bytes() if self.alive_path.exists() else None
        made = None
        try:
            base = self._run(["rev-parse", "HEAD"]).stdout.strip()
            self.alive_path.write_text(json.dumps({"t": int(time.time())},
                                                  separators=(",", ":")),
                                      encoding="utf-8", newline="\n")
            self._run(["add", "alive.json"])
            self._run(["commit", "-m", "gate alive"])
            made = self._run(["rev-parse", "HEAD"]).stdout.strip()
            branch = "record/{}/{}".format(self.launch, self.list_name)
            self._run(["push", "origin", "HEAD:refs/heads/" + branch])
        except Exception:
            if made:
                branch = "record/{}/{}".format(self.launch, self.list_name)
                try:
                    remote = gh.git(["ls-remote", gh._remote(), "refs/heads/" + branch], Path.cwd())
                except Exception:
                    remote = None
                if remote is not None and remote.returncode == 0 and remote.stdout.split()[:1] == [made]:
                    return True
            try:
                self._run(["reset", "--hard", base])
            except Exception:
                if previous is None:
                    self.alive_path.unlink(missing_ok=True)
                else:
                    self.alive_path.write_bytes(previous)
            return False
        return True

    def put_file(self, file_id, text):
        folder = self.repo / "files"
        folder.mkdir(exist_ok=True)
        (folder / file_id).write_text(text, encoding="utf-8", newline="\n")


def request_name(name, list_name):
    pattern = r"^request-{}-([^-]+)-[0-9]{{3}}-[0-9a-f]{{6}}$".format(re.escape(list_name))
    match = re.fullmatch(pattern, name)
    return match.group(1) if match else None


def artifact_json(artifact, member, limit):
    raw = download_artifact(artifact["archive_download_url"])
    if len(raw) > 20000:
        raise ValueError("ZIP_TOO_LARGE")
    return gh.read_json_strict(gh.read_zip(raw, member, limit))


def download_artifact(url):
    error = None
    for attempt in range(4):
        try:
            return gh.download(url)
        except Exception as caught:
            error = caught
            if attempt < 3:
                time.sleep(0.25 * (2 ** attempt))
    raise DownloadFailure("DOWNLOAD_FAILED") from error


def valid_request(value, who, launch, list_name):
    if not isinstance(value, dict) or set(value) != REQUEST_KEYS:
        raise ValueError("BAD_JSON")
    if isinstance(value["v"], bool) or not isinstance(value["v"], int) or value["v"] != 1:
        raise ValueError("BAD_FIELDS")
    if not isinstance(value["launch"], str) or not isinstance(value["list"], str):
        raise ValueError("BAD_FIELDS")
    if not isinstance(value["who"], str) or value["who"] not in ("A", "B"):
        raise ValueError("BAD_WHO")
    if value["who"] != who:
        raise ValueError("BAD_WHO")
    if not isinstance(value["job"], str) or not re.fullmatch(r"J[0-9]|-", value["job"]):
        raise ValueError("BAD_JOB")
    if isinstance(value["attempt"], bool) or not isinstance(value["attempt"], int):
        raise ValueError("BAD_ATTEMPT")
    if not 0 <= value["attempt"] <= 9:
        raise ValueError("BAD_ATTEMPT")
    if not isinstance(value["stage"], str) or not re.fullmatch(r"[a-z-]{1,20}", value["stage"]):
        raise ValueError("BAD_STAGE")
    files = value["files"]
    if not isinstance(files, dict) or len(files) > 2:
        raise ValueError("BAD_FILES")
    if any(key not in {"plan", "build"} or not isinstance(value, str) or
           not re.fullmatch(r"[0-9a-f]{64}", value) for key, value in files.items()):
        raise ValueError("BAD_FILES")
    if not isinstance(value["why"], str) or not re.fullmatch(r"[A-Z_0-9]{1,40}", value["why"]):
        raise ValueError("BAD_WHY")


def api_json(method, suffix, body=None, etag=None):
    if method.upper() == "GET":
        status, headers, raw = gh.get(path(suffix), etag)
    else:
        status, headers, raw = gh.api(method, path(suffix), body, etag)
    if status in (200, 201, 202, 204, 304):
        return status, headers, gh.read_json_strict(raw) if raw else None
    raise GateError("API_{}".format(status))


def list_artifacts(run_id, cache):
    suffix = "/actions/runs/{}/artifacts?per_page=100".format(run_id)
    status, headers, value = api_json("GET", suffix, etag=cache.get("etag"))
    if status == 304:
        return cache.get("value", []), cache
    if not isinstance(value, dict) or not isinstance(value.get("artifacts"), list):
        raise GateError("BAD_ARTIFACT_LIST")
    artifacts = value["artifacts"]
    link = headers.get("Link", "")
    while 'rel="next"' in link:
        next_url = re.search(r"<([^>]+)>;\s*rel=\"next\"", link)
        if not next_url:
            break
        status, headers, raw = gh.get(next_url.group(1))
        if status != 200:
            raise GateError("BAD_ARTIFACT_PAGE")
        page = gh.read_json_strict(raw)
        if not isinstance(page, dict) or not isinstance(page.get("artifacts"), list):
            raise GateError("BAD_ARTIFACT_PAGE")
        artifacts.extend(page["artifacts"])
        link = headers.get("Link", "")
    cache["etag"] = headers.get("ETag")
    cache["value"] = artifacts
    return cache["value"], cache


def request_artifacts(run_id, list_name, cache):
    artifacts, cache = list_artifacts(run_id, cache)
    selected = []
    for artifact in artifacts:
        if not isinstance(artifact, dict) or "id" not in artifact or "name" not in artifact:
            continue
        name = artifact["name"]
        if request_name(name, list_name) or name.startswith("result-{}-".format(list_name)):
            selected.append(artifact)
    selected.sort(key=lambda item: (int(item["id"]), item["name"]))
    return selected, cache


def state(store, job):
    starts = [event for event in store.events if event["event"] == "START" and event["job"] == job]
    results = [event for event in store.events if event["event"] == "RESULT" and event["job"] == job]
    checks = [event for event in store.events if event["event"] == "CHECK" and event["job"] == job]
    return {"starts": starts, "results": results, "checks": checks,
            "present": max((event["attempt"] for event in starts), default=0),
            "lost": any(event["outcome"] == "LOST" for event in results),
            "verdict": store.results["jobs"].get(job, {}).get("verdict")}


def events_for(data, attempt, stage):
    return [event for event in data["results"] if event["attempt"] == attempt and event["stage"] == stage]


def file_ids(data, attempt, stage):
    found = events_for(data, attempt, stage)
    return found[-1].get("files", {}) if found else {}


def expected_files(store, request):
    data = state(store, request["job"])
    stage = request["stage"]
    if stage == "plan" or stage in ("stop", "close"):
        return {}
    plan = file_ids(data, 1, "plan").copy()
    if stage == "plan-check":
        return {"plan": plan.get("plan")} if "plan" in plan else {}
    build = file_ids(data, request["attempt"], "build")
    if stage in ("build",):
        return {"plan": plan.get("plan")} if "plan" in plan else {}
    expected = {}
    if "plan" in plan:
        expected["plan"] = plan["plan"]
    if "build" in build:
        expected["build"] = build["build"]
    return expected


def step_running(data):
    finished = {(event["attempt"], event["stage"]) for event in data["results"]}
    finished.update((event["attempt"], event["stage"]) for event in data["checks"])
    return any((event["attempt"], event["stage"]) not in finished for event in data["starts"])


def latest_outcome(data, attempt, stage):
    events = events_for(data, attempt, stage)
    if stage == "final-check":
        events = [event for event in data["checks"] if event["attempt"] == attempt]
    return events[-1].get("outcome") if events else None


def highest_attempt(data):
    attempts = [event["attempt"] for event in data["starts"] + data["results"] + data["checks"]]
    return max(attempts, default=1)


def next_step(data, builds):
    if data["lost"]:
        return highest_attempt(data), STEPS["lost"]["to"]
    if step_running(data):
        return None
    attempt = 1
    stage = STEPS["first"]["stage"]
    while True:
        current = latest_outcome(data, attempt, stage)
        if current is None:
            return attempt, stage
        decision = STEPS["after"].get(stage, {}).get(current)
        if decision is None:
            return None
        target = decision["to"]
        if target == "rebuild":
            if attempt >= builds:
                return attempt, STEPS["builds_used"]["to"]
            attempt += 1
            stage = "build"
            continue
        if target == "stop":
            return highest_attempt(data), target
        stage = target


def final_accepted(store, request):
    data = state(store, request["job"])
    plancheck = events_for(data, 1, "plan-check")
    test = events_for(data, request["attempt"], "test")
    review_a = events_for(data, request["attempt"], "review-a")
    review_b = events_for(data, request["attempt"], "review-b")
    groups = [plancheck, test, review_a, review_b]
    if any(len(group) != 1 or group[0]["outcome"] != "PASS" for group in groups):
        return False
    if any(group[0].get("files") != request["files"] for group in (test, review_a, review_b)):
        return False
    if plancheck[0].get("files") != {"plan": request["files"].get("plan")}:
        return False
    runs = [group[0].get("run_id") for group in groups]
    return len(set(runs)) == 4 and None not in runs


def answer_fields(request, answer):
    if answer in ("BAD_FORM", "FAKE_RESULT"):
        return "", "?" if answer == "BAD_FORM" else request["label"]
    return request["who"], request["label"]


def permit(store, request, config):
    list_info = config["lists"][store.list_name]
    job = request["job"]
    stage = request["stage"]
    if request["launch"] != store.launch or request["list"] != store.list_name:
        return "OFF_LIST"
    stages = set(config.get("stages", ()))
    if stage not in stages and stage != "accept":
        return "OFF_LIST"
    if (job == "-" and stage != "close") or (stage == "close" and job != "-"):
        return "OFF_LIST"
    if job != "-" and job not in list_info["jobs"]:
        return "OFF_LIST"
    if stage == "accept":
        return "NOT_YOURS_TO_ACCEPT"
    data = state(store, job) if job != "-" else None
    builds = config["builds_per_job"]
    if request["attempt"] > builds:
        return "TOO_MANY_BUILDS"
    if data and data["lost"] and stage != "stop":
        return "RESULT_LOST"
    if data and request["attempt"] < data["present"]:
        return "OLD"
    if data and any(event["attempt"] == request["attempt"] and event["stage"] == stage
                    for event in data["starts"] + data["results"] + data["checks"]):
        return "REPEAT"
    index = list_info["jobs"].index(job) if job in list_info["jobs"] else -1
    for earlier in list_info["jobs"][:index]:
        if store.results["jobs"].get(earlier, {}).get("verdict") != "ACCEPTED":
            return "TOO_EARLY"
    if stage == "stop":
        if data is None or next_step(data, builds) != (request["attempt"], stage):
            return "WRONG_STEP"
    elif stage == "close":
        if job != "-" or request["attempt"] != 0 or any(value.get("verdict") != "ACCEPTED"
                                                         for value in store.results["jobs"].values()):
            return "WRONG_STEP"
    elif data is None or next_step(data, builds) != (request["attempt"], stage):
        return "WRONG_STEP"
    if request["files"] != expected_files(store, request):
        return "WRONG_FILE"
    return "OK"


def dispatch(values):
    body = {"ref": "main", "inputs": {key: str(value) for key, value in values.items()}}
    try:
        status, _, raw = gh.api("POST", path("/actions/workflows/worker.yml/dispatches"), body)
    except Exception as error:
        raise GateError("NOT_KNOWN_WHETHER_IT_RAN") from error
    if isinstance(status, int) and 400 <= status <= 499:
        raise GateError("DISPATCH_REFUSED")
    if status != 200 or not raw:
        raise GateError("NOT_KNOWN_WHETHER_IT_RAN")
    try:
        value = gh.read_json_strict(raw)
    except Exception as error:
        raise GateError("NOT_KNOWN_WHETHER_IT_RAN") from error
    run_id = value.get("workflow_run_id") if isinstance(value, dict) else None
    if run_id is None or run_id == "":
        raise GateError("NOT_KNOWN_WHETHER_IT_RAN")
    return run_id


def practice_lose_reply(config, request, label, values):
    run_id = dispatch(values)
    if config["lists"][request["list"]].get("lose_reply_to") == label:
        raise GateError("NOT_KNOWN_WHETHER_IT_RAN")
    return run_id


def practice_gate_death(config, request, label):
    if config["lists"][request["list"]].get("gate_dies_after") == label:
        os._exit(0)


def worker_result(store, worker):
    suffix = "/actions/runs/{}/artifacts?per_page=100".format(worker["run_id"])
    status, _, value = api_json("GET", suffix)
    if status == 304:
        raise RetryWorker("RESULT_NOT_CHANGED")
    if not isinstance(value, dict) or not isinstance(value.get("artifacts"), list):
        raise RetryWorker("BAD_RESULT_ARTIFACTS")
    artifacts = value["artifacts"]
    if not artifacts:
        raise RetryWorker("NO_RESULT")
    if (len(artifacts) == 1 and isinstance(artifacts[0], dict) and
            artifacts[0].get("name") == "quit"):
        raise LostWorker("WORKER_QUIT")
    if (len(artifacts) != 1 or not isinstance(artifacts[0], dict) or
            artifacts[0].get("name") != "result"):
        raise LostWorker("BAD_RESULT_ARTIFACTS")
    try:
        result = artifact_json(artifacts[0], "result.json", 10000)
    except DownloadFailure:
        raise
    except Exception as error:
        raise LostWorker("BAD_RESULT_ZIP") from error
    if not isinstance(result, dict) or set(result) != RESULT_KEYS:
        raise LostWorker("BAD_RESULT_JSON")
    if isinstance(result["v"], bool) or not isinstance(result["v"], int) or result["v"] != 1:
        raise LostWorker("BAD_RESULT_VERSION")
    if isinstance(result["attempt"], bool) or not isinstance(result["attempt"], int):
        raise LostWorker("BAD_RESULT_ATTEMPT")
    for key in ("launch", "list", "job", "stage", "nonce"):
        if result[key] != worker[key]:
            raise LostWorker("BAD_RESULT_MATCH")
    if result["attempt"] != worker["attempt"] or result["outcome"] not in ("PASS", "FAIL"):
        raise LostWorker("BAD_RESULT_MATCH")
    if not isinstance(result["reason"], str) or not re.fullmatch(r"[A-Z_0-9]{1,40}", result["reason"]):
        raise LostWorker("BAD_RESULT_REASON")
    output = result["output"]
    if output is not None and (not isinstance(output, str) or len(output.encode()) > 4000):
        raise LostWorker("BAD_RESULT_OUTPUT")
    if worker["stage"] in ("plan", "build") and result["outcome"] == "PASS" and output is None:
        raise LostWorker("MISSING_RESULT_OUTPUT")
    if worker["stage"] not in ("plan", "build") and output is not None:
        raise LostWorker("UNEXPECTED_RESULT_OUTPUT")
    return result


def worker_timeout(worker):
    limit = float(os.environ.get("WORKER_LIMIT_SECONDS", "720"))
    return time.monotonic() - worker["started"] >= limit


def poll_worker(store, worker):
    if worker_timeout(worker):
        return "LOST", "WORKER_TIMEOUT"
    try:
        status, headers, run = api_json("GET", "/actions/runs/{}".format(worker["run_id"]),
                                        etag=worker.get("etag"))
    except Exception:
        return ("LOST", "WORKER_TIMEOUT") if worker_timeout(worker) else None
    if status == 304:
        return ("LOST", "WORKER_TIMEOUT") if worker_timeout(worker) else None
    if not isinstance(run, dict) or "status" not in run:
        return ("LOST", "WORKER_TIMEOUT") if worker_timeout(worker) else None
    if run.get("status") != "completed":
        worker["etag"] = headers.get("ETag")
        return ("LOST", "WORKER_TIMEOUT") if worker_timeout(worker) else None
    worker.pop("etag", None)
    worker.setdefault("completed_at", time.monotonic())
    if (str(run.get("id")) != str(worker["run_id"]) or
            not str(run.get("path", "")).startswith(".github/workflows/worker.yml") or
            run.get("event") != "workflow_dispatch" or
            run.get("head_sha") != os.environ.get("GITHUB_SHA") or
            run.get("run_attempt") != 1 or run.get("conclusion") != "success"):
        return "LOST", "RUN_INVALID"
    try:
        value = worker_result(store, worker)
    except DownloadFailure:
        return ("LOST", "WORKER_TIMEOUT") if worker_timeout(worker) else None
    except RetryWorker as error:
        if error.args == ("NO_RESULT",):
            grace = float(os.environ.get("RESULT_GRACE_SECONDS", "60"))
            if time.monotonic() - worker["completed_at"] >= grace:
                return "LOST", "NO_RESULT"
            return None
        return ("LOST", "WORKER_TIMEOUT") if worker_timeout(worker) else None
    except LostWorker as error:
        return "LOST", str(error)
    except Exception:
        return ("LOST", "WORKER_TIMEOUT") if worker_timeout(worker) else None
    files = worker["files"].copy()
    if value["stage"] in ("plan", "build") and value["outcome"] == "PASS":
        file_id = hashlib.sha256(value["output"].encode()).hexdigest()
        store.put_file(file_id, value["output"])
        files = {value["stage"]: file_id}
    return value, files


def request_from_artifact(artifact, launch, list_name):
    name = artifact["name"]
    if name.startswith("result-{}-".format(list_name)):
        return {"id": name, "who": "", "label": name, "fake": True}
    who = request_name(name, list_name)
    if who is None:
        return None
    try:
        value = artifact_json(artifact, "request.json", 4000)
        valid_request(value, who, launch, list_name)
        value["id"] = name
        value["label"] = "{}/{}/{}".format(value["job"], value["attempt"], value["stage"])
        return value
    except Exception:
        return {"id": name, "who": "", "label": "?", "bad": True}


def stop_files(list_name):
    try:
        found = gh.read_branch("main", ["STOP", "stops/" + list_name])
    except Exception:
        return None
    if found is None:
        return None
    return bool(found.get("STOP") is not None or found.get("stops/" + list_name) is not None)


def handle(store, request, config, worker=None, stop_present=False):
    if request.get("fake"):
        store.commit(store._event("ANSWER", {"id": request["id"], "who": "", "label": request["label"],
                                              "answer": "FAKE_RESULT", "why": "FAKE_RESULT"}))
        return worker, True
    if request.get("bad"):
        store.commit(store._event("ANSWER", {"id": request["id"], "who": "", "label": "?",
                                              "answer": "BAD_FORM", "why": "BAD_FORM"}))
        return worker, True
    if stop_present:
        answer = {"id": request["id"], "who": request["who"], "label": request["label"],
                  "answer": "STOPPED_BY_FILE", "why": "STOPPED_BY_FILE"}
        store.commit(store._event("ANSWER", answer),
                     store._event("END", {"why": "STOPPED_BY_FILE"}))
        return None, True
    answer = permit(store, request, config)
    if answer == "OK" and worker is not None:
        answer = "WRONG_STEP"
    if answer != "OK":
        who, label = answer_fields(request, answer)
        store.commit(store._event("ANSWER", {"id": request["id"], "who": who, "label": label,
                                              "answer": answer,
                                              "why": request["why"]}))
        return worker, True
    label = "{}/{}/{}".format(request["job"], request["attempt"], request["stage"])
    done = request["stage"] in ("final-check", "stop", "close")
    answer_event = store._event("ANSWER", {"id": request["id"], "who": request["who"], "label": label,
                                             "answer": "DONE" if done else "STARTED",
                                             "why": request["why"]})
    if request["stage"] == "close":
        store.commit(answer_event, store._event("END", {"why": "CLOSED"}))
        return None, True
    if request["stage"] == "stop":
        store.commit(answer_event, store._event("VERDICT", {"job": request["job"], "verdict": "STOPPED"}),
                     store._event("END", {"why": "STOPPED"}))
        return None, True
    if request["stage"] == "final-check":
        outcome = "PASS" if final_accepted(store, request) else "FAIL"
        check = {"job": request["job"], "attempt": request["attempt"], "outcome": outcome,
                 "files": request["files"], "reason": "OK" if outcome == "PASS" else "REFUSED"}
        events = [answer_event, store._event("CHECK", check)]
        if outcome == "PASS":
            events.append(store._event("VERDICT", {"job": request["job"], "verdict": "ACCEPTED"}))
        store.commit(*events)
        return None, True
    nonce = secrets.token_hex(16)
    start = store._event("START", {"job": request["job"], "attempt": request["attempt"],
                                    "stage": request["stage"], "files": request["files"], "nonce": nonce})
    store.commit(answer_event, start)
    worker = dict(request, nonce=nonce, started=time.monotonic())
    dispatch_values = {"launch": request["launch"], "list": request["list"], "job": request["job"],
                       "attempt": request["attempt"], "stage": request["stage"], "nonce": nonce,
                       "files": json.dumps(request["files"], separators=(",", ":"))}
    try:
        run_id = practice_lose_reply(config, request, label, dispatch_values)
    except Exception as error:
        reason = str(error)
        if reason not in ("DISPATCH_REFUSED", "NOT_KNOWN_WHETHER_IT_RAN"):
            reason = "NOT_KNOWN_WHETHER_IT_RAN"
        store.commit(store._event("RESULT", {"job": request["job"], "attempt": request["attempt"],
                                               "stage": request["stage"], "outcome": "LOST",
                                               "reason": reason, "files": request["files"],
                                               "run_id": None}))
        return None, True
    worker["run_id"] = run_id
    store.commit(store._event("RUN", {"nonce": nonce, "run_id": run_id}))
    practice_gate_death(config, request, label)
    return worker, True


def main():
    global current_store
    launch = os.environ.get("LAUNCH", "")
    list_name = os.environ.get("LIST", "")
    if os.environ.get("GITHUB_RUN_ATTEMPT", "1") != "1":
        return 0
    if remote_exists("record/{}/{}".format(launch, list_name)):
        return 0
    config = frozen("lists.json")
    if list_name not in config.get("lists", {}):
        return 0
    store = Store(launch, list_name, config)
    current_store = store
    store.commit(store._event("OPEN", {"launch": launch, "list": list_name,
                                         "sha": os.environ.get("GITHUB_SHA", ""),
                                         "t3": "on" if config["lists"][list_name].get("t3") == "on"
                                         else "off"}))
    seen = set()
    artifact_cache = {}
    worker = None
    list_info = config["lists"][list_name]
    idle = float(os.environ.get("IDLE_SECONDS", list_info.get("idle_seconds",
                                                               config.get("idle_seconds", 600))))
    poll = float(os.environ.get("POLL", 10))
    last_record_wall = time.time()
    last_record_mono = time.monotonic()
    gate_started = time.monotonic()
    request_failure_since = None
    beat_seconds = float(os.environ.get("BEAT_SECONDS", "60"))
    next_beat = time.monotonic()
    while store.results["ended"] is None:
        if time.monotonic() >= next_beat:
            if store.beat():
                next_beat = time.monotonic() + beat_seconds
            else:
                next_beat = time.monotonic() + min(5, beat_seconds)
        if time.monotonic() - gate_started >= float(os.environ.get("GATE_LIMIT_SECONDS", "4500")):
            store.commit(store._event("END", {"why": "TIME_LIMIT"}))
            break
        if gh.remaining() is not None and gh.remaining() < 60:
            store.commit(store._event("END", {"why": "RATE_LIMIT"}))
            break
        try:
            artifacts, artifact_cache = request_artifacts(os.environ.get("GITHUB_RUN_ID", ""),
                                                          list_name, artifact_cache)
        except Exception:
            if request_failure_since is None:
                request_failure_since = time.monotonic()
            if time.monotonic() - request_failure_since >= 600:
                store.commit(store._event("END", {"why": "API_ERROR"}))
                break
            time.sleep(poll)
            continue
        request_failure_since = None
        for artifact in artifacts:
            name = artifact.get("name")
            if name in seen:
                continue
            request = request_from_artifact(artifact, launch, list_name)
            if request is None:
                seen.add(name)
                continue
            stop_present = stop_files(list_name)
            if stop_present is None:
                break
            worker, handled = handle(store, request, config, worker, stop_present)
            if handled:
                seen.add(name)
                last_record_wall = time.time()
                last_record_mono = time.monotonic()
            if store.results["ended"] is not None:
                break
        if store.results["ended"] is not None:
            break
        if worker is not None:
            event = poll_worker(store, worker)
            if event is not None:
                if isinstance(event[0], str):
                    store.commit(store._event("RESULT", {"job": worker["job"], "attempt": worker["attempt"],
                                                           "stage": worker["stage"], "outcome": "LOST",
                                                           "reason": event[1], "files": worker["files"],
                                                           "run_id": worker["run_id"]}))
                else:
                    value, files = event
                    result_event = {"job": worker["job"], "attempt": worker["attempt"],
                                    "stage": worker["stage"], "outcome": value["outcome"],
                                                           "reason": value["reason"], "files": files,
                                    "run_id": worker["run_id"]}
                    store.commit(store._event("RESULT", result_event))
                worker = None
                last_record_wall = time.time()
                last_record_mono = time.monotonic()
        if worker is None:
            elapsed = max(time.time() - last_record_wall, time.monotonic() - last_record_mono)
            if elapsed >= idle:
                store.commit(store._event("END", {"why": "IDLE"}))
                break
        time.sleep(poll)
    if gh.remaining() is not None:
        gh.notice("GATE", "lowest X-RateLimit-Remaining: {}".format(gh.remaining()))
    return 0


if __name__ == "__main__":
    current_store = None
    try:
        raise SystemExit(main())
    except Exception:
        error = traceback.format_exc()
        try:
            if current_store is not None and current_store.results["ended"] is None:
                current_store.commit(current_store._event("END", {"why": "GATE_ERROR"}))
        except Exception:
            pass
        gh.notice("GATE_ERROR", error)
        raise SystemExit(0)
