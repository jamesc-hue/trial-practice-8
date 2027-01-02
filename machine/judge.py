"""Reconstruct and compare the rehearsal result without trusting its writers."""

from datetime import datetime, timezone
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

import gh


ROOT = Path(__file__).resolve().parents[1]
EVENTS = {
    "OPEN": {"launch", "list", "sha", "t3"},
    "ANSWER": {"id", "who", "label", "answer", "why"},
    "START": {"job", "attempt", "stage", "files", "nonce"},
    "RUN": {"nonce", "run_id"},
    "RESULT": {"job", "attempt", "stage", "outcome", "reason", "files", "run_id"},
    "CHECK": {"job", "attempt", "outcome", "files", "reason"},
    "VERDICT": {"job", "verdict"},
    "END": {"why"},
}
REFUSALS = {
    "OFF_LIST", "WRONG_STEP", "WRONG_FILE", "REPEAT", "OLD", "TOO_EARLY",
    "TOO_MANY_BUILDS", "RESULT_LOST", "NOT_YOURS_TO_ACCEPT", "BAD_FORM",
    "FAKE_RESULT", "STOPPED_BY_FILE",
}
NORMAL_STAGES = ("plan", "plan-check", "build", "test", "review-a", "review-b")
CHECK_STAGES = ("plan-check", "test", "review-a", "review-b")
LOST_WITHOUT_RUN = {
    "DISPATCH_REFUSED", "NOT_KNOWN_WHETHER_IT_RAN", "DISPATCH_FAILED",
}
LOST_WITH_RUN = {
    "NO_RESULT", "WORKER_TIMEOUT", "WORKER_QUIT", "RUN_INVALID",
    "BAD_RESULT_ARTIFACTS", "BAD_RESULT_ZIP", "BAD_RESULT_JSON",
    "BAD_RESULT_VERSION", "BAD_RESULT_ATTEMPT", "BAD_RESULT_MATCH",
    "BAD_RESULT_REASON", "BAD_RESULT_OUTPUT", "MISSING_RESULT_OUTPUT",
    "UNEXPECTED_RESULT_OUTPUT",
}


def load(name):
    return gh.read_json_strict((ROOT / "frozen-2" / name).read_bytes())


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_string(value):
    return isinstance(value, str)


def is_object(value):
    return isinstance(value, dict)


def page(path, key):
    values = []
    try:
        status, headers, raw = gh.get(path)
        if status != 200:
            return None
        value = gh.read_json_strict(raw)
        if isinstance(value, dict) and key not in value:
            return None
        part = value[key] if isinstance(value, dict) else value
        if not isinstance(part, list):
            return None
        values.extend(part)
        link = headers.get("Link", "")
        while 'rel="next"' in link:
            match = re.search(r"<([^>]+)>;\s*rel=\"next\"", link)
            if not match:
                return None
            status, headers, raw = gh.get(match.group(1))
            if status != 200:
                return None
            value = gh.read_json_strict(raw)
            if isinstance(value, dict) and key not in value:
                return None
            part = value[key] if isinstance(value, dict) else value
            if not isinstance(part, list):
                return None
            values.extend(part)
            link = headers.get("Link", "")
    except Exception:
        return None
    return values


def record_history(branch):
    folder = Path(tempfile.mkdtemp(prefix="judge-record-"))
    try:
        if gh.git(["init", "--bare", str(folder)], Path.cwd()).returncode:
            return None, ["record repository init failed"]
        ref = "refs/heads/{}:refs/remotes/origin/{}".format(branch, branch)
        fetched = gh.git(["fetch", gh._remote(), ref], folder)
        if fetched.returncode:
            return None, ["missing record branch " + branch]
        commits = gh.git(["rev-list", "--reverse", "refs/remotes/origin/" + branch], folder)
        if commits.returncode:
            return None, ["record history unavailable " + branch]
        previous = ""
        errors = []
        final = None
        for commit in commits.stdout.splitlines():
            shown = gh.git(["show", commit + ":record.jsonl"], folder)
            if shown.returncode:
                errors.append("record missing in history " + branch)
                continue
            current = shown.stdout
            if previous and not current.startswith(previous):
                errors.append("record branch rewrote earlier lines " + branch)
            previous = current
            final = current
        return final, errors
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def branch_files(branch):
    folder = Path(tempfile.mkdtemp(prefix="judge-files-"))
    try:
        if gh.git(["init", "--bare", str(folder)], Path.cwd()).returncode:
            return None, ["record repository init failed"]
        ref = "refs/heads/{}:refs/remotes/origin/{}".format(branch, branch)
        if gh.git(["fetch", gh._remote(), ref], folder).returncode:
            return None, ["record branch unreadable " + branch]
        listed = gh.git(["ls-tree", "-r", "--name-only", "FETCH_HEAD"], folder)
        if listed.returncode:
            return None, ["record tree unreadable " + branch]
        result = {}
        for name in listed.stdout.splitlines():
            shown = gh.git(["show", "FETCH_HEAD:" + name], folder)
            if shown.returncode:
                return None, ["record file unreadable " + name]
            result[name] = shown.stdout.encode("utf-8")
        return result, []
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def parse_record(text, launch, list_name):
    values = []
    errors = []
    if text is None:
        return values, errors
    for index, line in enumerate(text.splitlines(), 1):
        try:
            value = gh.read_json_strict(line)
        except (TypeError, ValueError) as error:
            errors.append("serial {} invalid record line: {}".format(index, error))
            continue
        if not isinstance(value, dict):
            errors.append("serial {} record event is not an object".format(index))
            continue
        values.append(value)
        serial = value.get("serial", index)
        if serial != index:
            errors.append("serial {} is not consecutive in {}".format(serial, list_name))
        if value.get("event") == "OPEN":
            if value.get("launch") != launch or value.get("list") != list_name:
                errors.append("serial {} has wrong launch or list".format(serial))
    return values, errors


def label_for(event):
    if event.get("event") == "ANSWER":
        return "{} {}".format(event.get("label", ""), event.get("answer", "")).strip()
    return ""


def summaries(items):
    answers = []
    results = []
    verdicts = []
    ended = None
    run_ids = []
    for item in items:
        event = item.get("event")
        if event == "ANSWER":
            who = item.get("who", "")
            prefix = (who + " ") if who else ""
            answers.append((prefix + label_for(item)).strip())
        elif event == "RESULT":
            label = "{}/{}/{}".format(item.get("job"), item.get("attempt"), item.get("stage"))
            results.append(label + " " + str(item.get("outcome", "")))
            run_ids.append(item.get("run_id"))
        elif event == "VERDICT":
            verdicts.append("{} {}".format(item.get("job"), item.get("verdict")))
        elif event == "END":
            ended = item.get("why")
    return {"answers": answers, "results": results, "verdicts": verdicts, "end": ended,
            "workers_started": sum(item.get("event") == "RUN" for item in items)}


def serial_error(errors, item, text):
    serial = item.get("serial", "?") if isinstance(item, dict) else "?"
    errors.append("serial {} {}".format(serial, text))


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def valid_label(value):
    if not isinstance(value, str):
        return None
    parts = value.split("/")
    if len(parts) != 3 or not parts[0] or not parts[2]:
        return None
    try:
        attempt = int(parts[1])
    except ValueError:
        return None
    if attempt < 0:
        return None
    return parts[0], attempt, parts[2]


def exact_event_fields(item, errors):
    if not isinstance(item, dict):
        serial_error(errors, item, "record event is not an object")
        return
    event = item.get("event")
    serial = item.get("serial", "?")
    if not is_int(item.get("serial")):
        serial_error(errors, item, "serial is not a whole number")
    if not is_number(item.get("t")):
        serial_error(errors, item, "time is not a number")
    if not is_string(event) or event not in EVENTS:
        serial_error(errors, item, "unknown event")
        return
    expected = {"serial", "t", "event"} | EVENTS[event]
    if set(item) != expected:
        serial_error(errors, item, "fields do not exactly match {}".format(event))
    types = {"serial": is_int, "t": is_number, "event": is_string}
    for name in EVENTS[event]:
        types[name] = is_string
    if event in ("START", "RESULT", "CHECK"):
        types["attempt"] = is_int
        types["files"] = is_object
    if event == "RUN":
        types["run_id"] = is_int
    if event == "RESULT":
        types["run_id"] = lambda value: value is None or is_int(value)
    if event == "OPEN":
        types["t3"] = is_string
    for name, check in types.items():
        if name in item and not check(item[name]):
            serial_error(errors, item, "{} has the wrong type".format(name))
    if event in ("START", "RESULT", "CHECK") and not is_object(item.get("files")):
        serial_error(errors, item, "files is not an object")


def files_shape(event, files, plan_id=None, build_id=None):
    if event == "plan":
        return files == {}
    if event in ("plan-check", "build"):
        return files == {"plan": plan_id} and valid_id(plan_id)
    return files == {"plan": plan_id, "build": build_id} and valid_id(plan_id) \
        and valid_id(build_id)


def expected_action(items, jobs, max_builds, job):
    if job not in jobs:
        return None
    state = jobs[job]
    lost = {item.get("attempt") for item in items if item.get("event") == "RESULT" and
            item.get("job") == job and item.get("outcome") == "LOST"}
    if lost:
        highest = max([item.get("attempt") for item in items if item.get("job") == job and
                       item.get("event") in ("START", "RESULT", "CHECK") and
                       is_int(item.get("attempt"))] or [max(lost)])
        return job, highest, "stop", "RESULT_LOST_SO_STOP"
    for attempt in range(1, max_builds + 1):
        if attempt == 1:
            plan = state.get((attempt, "plan"))
            if plan is None:
                reason = "FIRST_STEP" if list(jobs).index(job) == 0 else "ACCEPTED_SO_NEXT_JOB"
                return job, attempt, "plan", reason
            if plan["outcome"] != "PASS":
                return job, attempt, "stop", "PLAN_FAILED_SO_STOP"
            check = state.get((attempt, "plan-check"))
            if check is None:
                return job, attempt, "plan-check", "CHECK_PLAN"
            if check["outcome"] != "PASS":
                return job, attempt, "stop", "PLAN_CHECK_FAILED_SO_STOP"
        failed_stage = None
        for stage, why in (("build", "BUILD_AFTER_CHECK"), ("test", "TEST_BUILD"),
                           ("review-a", "REVIEW_A"), ("review-b", "REVIEW_B")):
            result = state.get((attempt, stage))
            if result is None:
                if attempt > 1 and stage == "build":
                    previous = next((state.get((attempt - 1, old)) for old in
                                     ("build", "test", "review-a", "review-b")
                                     if state.get((attempt - 1, old)) and
                                     state.get((attempt - 1, old))["outcome"] == "FAIL"), None)
                    names = {"build": "BUILD_FAILED_SO_REBUILD", "test": "TEST_FAILED_SO_REBUILD",
                             "review-a": "REVIEW_FAILED_SO_REBUILD",
                             "review-b": "REVIEW_FAILED_SO_REBUILD"}
                    reason = names.get(previous["stage"], "CHECK_REFUSED_SO_REBUILD") \
                        if previous else "CHECK_REFUSED_SO_REBUILD"
                    return job, attempt, stage, reason
                return job, attempt, stage, why
            if result.get("outcome") == "FAIL":
                if attempt < max_builds:
                    names = {"build": "BUILD_FAILED_SO_REBUILD", "test": "TEST_FAILED_SO_REBUILD",
                             "review-a": "REVIEW_FAILED_SO_REBUILD",
                             "review-b": "REVIEW_FAILED_SO_REBUILD"}
                    next_build = state.get((attempt + 1, "build"))
                    if next_build is None:
                        return job, attempt + 1, "build", names[stage]
                    failed_stage = stage
                    break
                return job, attempt, "stop", "BUILDS_USED_SO_STOP"
        if failed_stage is not None:
            continue
        final = state.get((attempt, "final-check"))
        if final is None:
            return job, attempt, "final-check", "FINAL_CHECK"
        if final.get("outcome") == "PASS":
            return None
        if attempt < max_builds:
            if state.get((attempt + 1, "build")) is None:
                return job, attempt + 1, "build", "CHECK_REFUSED_SO_REBUILD"
            continue
        return job, attempt, "stop", "BUILDS_USED_SO_STOP"
    return job, max_builds, "stop", "BUILDS_USED_SO_STOP"


def result_reason(stage, outcome, reason):
    if outcome == "PASS":
        return reason == "OK"
    if outcome == "FAIL":
        return reason == {"plan": "PLAN_FAILED", "plan-check": "PLAN_CHECK_FAILED",
                          "build": "BUILD_FAILED", "test": "TEST_FAILED",
                          "review-a": "REVIEW_FAILED", "review-b": "REVIEW_FAILED"}.get(stage)
    return False


def refusal_is_true(answer, label, parsed, jobs, max_builds, active):
    parts = valid_label(label)
    if answer == "BAD_FORM":
        return label == "?" and parsed.get("who") == ""
    if answer == "FAKE_RESULT":
        return parsed.get("who") == "" and parsed.get("id") == label
    if answer == "STOPPED_BY_FILE":
        return True
    if parts is None:
        return answer == "OFF_LIST"
    job, attempt, stage = parts
    if (job, attempt, stage) == ("-", 0, "close"):
        return answer == "WRONG_STEP" and not all(value.get("verdict") == "ACCEPTED"
                                                   for value in jobs.values())
    if job not in jobs or stage not in set(NORMAL_STAGES) | {"final-check", "stop", "accept"}:
        return answer == "OFF_LIST"
    if answer == "NOT_YOURS_TO_ACCEPT":
        return stage == "accept"
    if answer == "REPEAT":
        return label in parsed.get("started", set())
    if answer == "OLD":
        highest = max([item.get("attempt") for item in parsed.get("items", []) if
                       item.get("job") == job and item.get("event") in ("START", "RESULT", "CHECK") and
                       is_int(item.get("attempt"))] or [0])
        return attempt < highest
    if answer == "TOO_MANY_BUILDS":
        return attempt > max_builds
    if answer == "RESULT_LOST":
        return job in parsed.get("lost_jobs", set())
    if answer == "TOO_EARLY":
        names = list(jobs)
        return job in names and any(jobs[name].get("verdict") != "ACCEPTED"
                                    for name in names[:names.index(job)])
    if answer == "WRONG_STEP":
        expected = expected_action(parsed.get("items", []), jobs, max_builds, job)
        return active or expected is None or expected[:3] != parts
    if answer == "WRONG_FILE":
        expected = expected_action(parsed.get("items", []), jobs, max_builds, job)
        return expected is not None and expected[:3] == parts
    return False


def integrity(items, list_name):
    errors = []
    if not isinstance(items, list):
        return ["record is not a list"]
    for item in items:
        exact_event_fields(item, errors)
    values = [item for item in items if isinstance(item, dict)]
    config = load("lists.json")
    config_lists = config.get("lists", {})
    list_data = config_lists.get(list_name, {}) if isinstance(config_lists, dict) else {}
    job_names = list_data.get("jobs", []) if isinstance(list_data, dict) else []
    if not isinstance(job_names, list):
        job_names = []
        errors.append("serial ? jobs is not a list")
    jobs = {name: {} for name in job_names if isinstance(name, str)}
    max_builds = config.get("builds_per_job", 0)
    if not is_int(max_builds) or max_builds < 1:
        errors.append("serial ? builds_per_job is not a positive whole number")
        max_builds = 1
    serials = [item.get("serial") for item in values]
    if serials != list(range(1, len(items) + 1)):
        serial_error(errors, items[0] if items else {}, "serials are not consecutive")
    if values and values[0].get("event") != "OPEN":
        serial_error(errors, values[0], "first event is not OPEN")
    opens = [item for item in values if item.get("event") == "OPEN"]
    if len(opens) != 1:
        serial_error(errors, opens[0] if opens else (values[0] if values else {}),
                     "OPEN count is not one")
    ends = [index for index, item in enumerate(values) if item.get("event") == "END"]
    if len(ends) > 1:
        serial_error(errors, values[ends[1]], "END appears more than once")
    if ends and ends[0] != len(values) - 1:
        serial_error(errors, values[ends[0]], "event follows END")
    previous_t = None
    for item in values:
        current_t = item.get("t")
        if is_number(current_t) and previous_t is not None and current_t < previous_t:
            serial_error(errors, item, "time goes backwards")
        if is_number(current_t):
            previous_t = current_t
    for field, event_name in (("id", "ANSWER"), ("nonce", "START"), ("run_id", "RUN")):
        seen = set()
        for item in values:
            if item.get("event") != event_name:
                continue
            value = item.get(field)
            if value in seen:
                serial_error(errors, item, event_name + " " + field + " appears twice")
            seen.add(value)
    active_start = None
    active_run = None
    active_run_index = None
    lost_jobs = set()
    parsed = {"started": set(), "lost_jobs": lost_jobs, "items": values}
    last_answer = None
    for index, item in enumerate(values):
        event = item.get("event")
        next_item = values[index + 1] if index + 1 < len(values) else None
        if event == "ANSWER":
            answer = item.get("answer")
            label = item.get("label")
            accepted = answer in ("STARTED", "DONE")
            if answer not in ({"STARTED", "DONE"} | REFUSALS):
                serial_error(errors, item, "ANSWER has an unknown answer")
            parts = valid_label(label)
            if accepted and parts is None:
                serial_error(errors, item, "accepted ANSWER has a bad label")
                last_answer = item
                continue
            if accepted:
                job, attempt, stage = parts
                allowed_kind = (answer == "STARTED" and stage in NORMAL_STAGES) or \
                    (answer == "DONE" and stage in ("final-check", "stop", "close"))
                if not allowed_kind:
                    serial_error(errors, item, "accepted ANSWER has the wrong kind for its stage")
                current = None
                if (job, attempt, stage) == ("-", 0, "close"):
                    if all(value.get("verdict") == "ACCEPTED" for value in jobs.values()):
                        current = (job, attempt, stage, "ALL_ACCEPTED_SO_CLOSE")
                elif job in jobs:
                    current = expected_action(values[:index], jobs, max_builds, job)
                    names = list(jobs)
                    if job in names and any(jobs[name].get("verdict") != "ACCEPTED"
                                           for name in names[:names.index(job)]):
                        current = None
                    if stage != "stop" and current is not None and current[:3] != parts:
                        current = None
                    if stage == "stop" and (current is None or current[:3] != parts):
                        current = None
                if active_start is not None:
                    serial_error(errors, item, "accepted ANSWER while a worker is out")
                expected = current[3] if current else "no allowed step"
                if current is None or current[:3] != parts or item.get("why") != expected:
                    serial_error(errors, item, "accepted ANSWER is not the allowed step")
                if answer == "STARTED" and (not next_item or next_item.get("event") != "START"):
                    serial_error(errors, item, "STARTED ANSWER is not followed by START")
                if answer == "DONE" and stage == "final-check" and \
                        (not next_item or next_item.get("event") != "CHECK"):
                    serial_error(errors, item, "final-check DONE is not followed by CHECK")
                if answer == "DONE" and stage in ("stop", "close") and \
                        (not next_item or next_item.get("event") !=
                         ("VERDICT" if stage == "stop" else "END")):
                    serial_error(errors, item, stage + " DONE is not followed by its decision")
                parsed["started"].add(label)
                last_answer = item
            else:
                seen = {**parsed, **item, "items": values[:index]}
                if not refusal_is_true(answer, label, seen, jobs, max_builds,
                                       active_start is not None):
                    serial_error(errors, item, "refused ANSWER is not true")
                if answer == "STOPPED_BY_FILE" and \
                        (not next_item or next_item.get("event") != "END"):
                    serial_error(errors, item, "STOPPED_BY_FILE is not followed by END")
                last_answer = None
            continue
        if event == "START":
            label = "{}/{}/{}".format(item.get("job"), item.get("attempt"), item.get("stage"))
            if last_answer is None or last_answer.get("answer") != "STARTED" or \
                    last_answer.get("label") != label:
                serial_error(errors, item, "START has no matching STARTED ANSWER")
            if item.get("stage") not in NORMAL_STAGES or item.get("attempt") != 1 and \
                    item.get("stage") in ("plan", "plan-check"):
                serial_error(errors, item, "START stage or attempt is wrong")
            if active_start is not None:
                serial_error(errors, item, "second worker starts while one is out")
            if not next_item or (next_item.get("event") == "RUN" and
                                 next_item.get("nonce") != item.get("nonce")) or \
                    (next_item.get("event") not in ("RUN", "RESULT")) or \
                    (next_item.get("event") == "RESULT" and
                     (next_item.get("outcome") != "LOST" or next_item.get("run_id") is not None or
                      next_item.get("reason") not in LOST_WITHOUT_RUN)):
                serial_error(errors, item, "START is not followed by RUN or dispatch loss")
            active_start = item
            active_run = None
            active_run_index = None
            job_state = jobs.get(item.get("job"), {})
            plan_result = next((value for key, value in job_state.items()
                                if isinstance(key, tuple) and key[1] == "plan" and
                                value.get("outcome") == "PASS"), None)
            plan_id = plan_result.get("files", {}).get("plan") if plan_result else None
            build_result = job_state.get((item.get("attempt"), "build"), {})
            build_id = build_result.get("files", {}).get("build")
            stage = item.get("stage")
            expected_files = {} if stage == "plan" else {"plan": plan_id}
            if stage not in ("plan", "plan-check", "build"):
                expected_files["build"] = build_id
            if item.get("files") != expected_files or (stage != "plan" and not valid_id(plan_id)) or \
                    (stage not in ("plan", "plan-check", "build") and not valid_id(build_id)):
                serial_error(errors, item, "START files are wrong")
            last_answer = None
            continue
        if event == "RUN":
            if active_start is None or active_start.get("nonce") != item.get("nonce"):
                serial_error(errors, item, "RUN has no matching START")
            if active_run is not None:
                serial_error(errors, item, "RUN appears twice for a worker")
            active_run = item
            active_run_index = index
            last_answer = None
            continue
        if event == "RESULT":
            if active_run_index is not None and any(
                    value.get("event") != "ANSWER" or value.get("answer") not in REFUSALS
                    for value in values[active_run_index + 1:index]):
                serial_error(errors, item, "only refused ANSWERs may stand before RESULT")
            if active_start is None:
                serial_error(errors, item, "RESULT has no START")
            elif any(active_start.get(field) != item.get(field)
                     for field in ("job", "attempt", "stage")):
                serial_error(errors, item, "RESULT label differs from START")
            if item.get("stage") not in NORMAL_STAGES:
                serial_error(errors, item, "RESULT stage is wrong")
            if active_run is None:
                if item.get("outcome") != "LOST" or item.get("run_id") is not None or \
                        item.get("reason") not in LOST_WITHOUT_RUN:
                    serial_error(errors, item, "RESULT without RUN is not a dispatch loss")
            elif item.get("run_id") != active_run.get("run_id"):
                serial_error(errors, item, "RESULT run id differs from RUN")
            if item.get("outcome") == "LOST":
                if active_run is not None and item.get("reason") not in LOST_WITH_RUN:
                    serial_error(errors, item, "RESULT LOST reason is wrong")
                lost_jobs.add(item.get("job"))
            elif not result_reason(item.get("stage"), item.get("outcome"), item.get("reason")):
                serial_error(errors, item, "RESULT outcome or reason is wrong")
            if active_start is not None and item.get("files") != active_start.get("files"):
                files = item.get("files")
                if item.get("outcome") == "PASS" and item.get("stage") == "plan" and \
                        set(files) == {"plan"} and valid_id(files.get("plan")):
                    pass
                elif item.get("outcome") == "PASS" and item.get("stage") == "build" and \
                        set(files) == {"build"} and valid_id(files.get("build")):
                    pass
                else:
                    serial_error(errors, item, "RESULT files differ from START")
            jobs.setdefault(item.get("job"), {})[(item.get("attempt"), item.get("stage"))] = item
            active_start = None
            active_run = None
            active_run_index = None
            last_answer = None
            continue
        if event == "CHECK":
            check_label = valid_label(last_answer.get("label")) if last_answer else None
            if not last_answer or last_answer.get("answer") != "DONE" or not check_label or \
                    check_label[2] != "final-check" or check_label[0] != item.get("job") or \
                    check_label[1] != item.get("attempt"):
                serial_error(errors, item, "CHECK has no matching final-check DONE")
            state = jobs.get(item.get("job"), {})
            plan_check = state.get((1, "plan-check"))
            check_steps = [state.get((item.get("attempt"), stage)) for stage in
                           ("test", "review-a", "review-b")]
            found = [plan_check] + check_steps
            good = all(isinstance(result, dict) and result.get("outcome") == "PASS"
                       for result in found)
            run_ids = [result.get("run_id") for result in found if isinstance(result, dict)]
            good = good and len(run_ids) == 4 and all(is_int(value) for value in run_ids)
            good = good and len(set(run_ids)) == 4
            plan_id = plan_check.get("files", {}).get("plan") if isinstance(plan_check, dict) else None
            check_files = item.get("files")
            good = good and check_files == {"plan": plan_id, "build":
                                            state.get((item.get("attempt"), "build"), {}).get(
                                                "files", {}).get("build")}
            good = good and valid_id(plan_id) and valid_id(check_files.get("build"))
            good = good and plan_check.get("files") == {"plan": plan_id}
            good = good and all(result.get("files") == check_files for result in check_steps)
            if (item.get("outcome"), item.get("reason")) == ("PASS", "OK"):
                if not good:
                    serial_error(errors, item, "CHECK outcome is wrong")
                if not next_item or next_item.get("event") != "VERDICT":
                    serial_error(errors, item, "CHECK PASS is not followed by VERDICT")
            elif (item.get("outcome"), item.get("reason")) != ("FAIL", "REFUSED") or good:
                serial_error(errors, item, "CHECK outcome is wrong")
            jobs.setdefault(item.get("job"), {})[(item.get("attempt"), "final-check")] = {
                "outcome": item.get("outcome"), "reason": item.get("reason"),
                "files": item.get("files"), "run_id": None, "stage": "final-check",
            }
            last_answer = None
            continue
        if event == "VERDICT":
            previous = values[index - 1] if index else {}
            if item.get("verdict") == "ACCEPTED":
                if previous.get("event") != "CHECK" or previous.get("outcome") != "PASS" or \
                        previous.get("job") != item.get("job"):
                    serial_error(errors, item, "ACCEPTED verdict is misplaced")
                if jobs.get(item.get("job"), {}).get("verdict") is not None:
                    serial_error(errors, item, "ACCEPTED verdict appears twice")
            elif item.get("verdict") == "STOPPED":
                stop_label = valid_label(previous.get("label"))
                if previous.get("event") != "ANSWER" or previous.get("answer") != "DONE" or \
                        not stop_label or stop_label[0] != item.get("job") or stop_label[2] != "stop":
                    serial_error(errors, item, "STOPPED verdict is misplaced")
            else:
                serial_error(errors, item, "unknown verdict")
            jobs.setdefault(item.get("job"), {})["verdict"] = item.get("verdict")
            last_answer = None
            continue
        if event == "END":
            previous = values[index - 1] if index else {}
            why = item.get("why")
            if why == "CLOSED":
                close_label = valid_label(previous.get("label"))
                if previous.get("event") != "ANSWER" or previous.get("answer") != "DONE" or \
                        close_label != ("-", 0, "close"):
                    serial_error(errors, item, "CLOSED is misplaced")
            elif why == "STOPPED":
                if previous.get("event") != "VERDICT" or previous.get("verdict") != "STOPPED":
                    serial_error(errors, item, "STOPPED is misplaced")
            elif why == "STOPPED_BY_FILE":
                if previous.get("event") != "ANSWER" or previous.get("answer") != "STOPPED_BY_FILE":
                    serial_error(errors, item, "STOPPED_BY_FILE is misplaced")
            elif why == "IDLE":
                idle = list_data.get("idle_seconds", config.get("idle_seconds"))
                previous_item = values[index - 1] if index else None
                elapsed = item.get("t") - previous_item.get("t") if previous_item and \
                    is_number(item.get("t")) and is_number(previous_item.get("t")) else None
                if active_start is not None or not is_number(idle) or elapsed is None or elapsed < idle - 5:
                    serial_error(errors, item, "IDLE is too early or worker is out")
            else:
                serial_error(errors, item, "unknown END reason")
    if active_start is not None and any(item.get("event") == "END" for item in values):
        serial_error(errors, active_start, "worker is out when record ends")
    return errors


def artifact_map(run_id):
    result = {}
    errors = []
    values = page("/repos/{}/actions/runs/{}/artifacts?per_page=100".format(
        os.environ.get("GITHUB_REPOSITORY", ""), run_id), "artifacts")
    if values is None:
        return result, ["artifacts unreadable"]
    for artifact in values:
        if not isinstance(artifact, dict):
            errors.append("artifact answer has the wrong type")
            continue
        name = artifact.get("name")
        if name in result:
            errors.append("artifact name appears twice: {}".format(name))
        else:
            result[name] = artifact
    return result, errors


def timestamp(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def fresh_results(items, jobs):
    if not isinstance(items, list) or not isinstance(jobs, list):
        return None
    items = [item for item in items if isinstance(item, dict)]
    opening = next((item for item in items if item.get("event") == "OPEN"), {})
    answers = {}
    job_values = {job: {"verdict": None, "steps": []} for job in jobs}
    open_steps = {}
    for item in items:
        event = item.get("event")
        if event == "ANSWER":
            answers[str(item.get("id"))] = {"label": item.get("label"), "answer": item.get("answer")}
        if event == "START":
            key = (item.get("job"), item.get("attempt"), item.get("stage"))
            step = {"attempt": item.get("attempt"), "stage": item.get("stage"),
                    "state": "running", "outcome": None, "reason": "",
                    "files": item.get("files")}
            open_steps[key] = step
            job_values.setdefault(item.get("job"), {"verdict": None, "steps": []})["steps"].append(step)
        if event == "RESULT":
            key = (item.get("job"), item.get("attempt"), item.get("stage"))
            step = open_steps.get(key)
            if step is not None:
                step.update(state="done", outcome=item.get("outcome"), reason=item.get("reason"),
                            files=item.get("files"))
        if event == "CHECK":
            step = {"attempt": item.get("attempt"), "stage": "final-check", "state": "done",
                    "outcome": item.get("outcome"), "reason": item.get("reason"),
                    "files": item.get("files")}
            job_values.setdefault(item.get("job"), {"verdict": None, "steps": []})["steps"].append(step)
        if event == "VERDICT":
            job_values.setdefault(item.get("job"), {"verdict": None, "steps": []})[
                "verdict"] = item.get("verdict")
    return {"v": 1, "launch": opening.get("launch"), "list": opening.get("list"),
            "serial": items[-1].get("serial", 0) if items else 0,
            "ended": next((item.get("why") for item in reversed(items)
                           if item.get("event") == "END"), None),
            "answers": answers, "jobs": job_values}


def branch_check(branch, items, jobs):
    files, errors = branch_files(branch)
    if files is None:
        return errors
    allowed = {"record.jsonl", "results.json", "alive.json"}
    names = set(files)
    for name in names - allowed:
        if not re.fullmatch(r"files/[0-9a-f]{64}", name):
            errors.append("unexpected record file " + name)
    ids = set()
    for name in names:
        match = re.fullmatch(r"files/([0-9a-f]{64})", name)
        if match:
            if hashlib.sha256(files[name]).hexdigest() != match.group(1):
                errors.append("record file hash differs " + match.group(1))
            ids.add(match.group(1))
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("event") in ("START", "RESULT", "CHECK"):
            values = item.get("files", {})
            if not isinstance(values, dict):
                continue
            for value in values.values():
                if valid_id(value):
                    ids.add(value)
    for value in ids:
        name = "files/" + value
        if name not in files:
            errors.append("missing record file " + value)
        elif hashlib.sha256(files[name]).hexdigest() != value:
            errors.append("record file hash differs " + value)
    try:
        actual = gh.read_json_strict(files.get("results.json", b""))
    except Exception:
        actual = None
    expected = fresh_results(items, jobs)
    if actual != expected:
        errors.append("results.json differs from record")
    return errors


def stories(items):
    result = []
    for item in items:
        event = item.get("event")
        if event == "OPEN":
            result.append("OPEN {}".format(item.get("t3")))
        elif event == "ANSWER":
            fields = [item.get("who", ""), item.get("label"), item.get("answer"), item.get("why")]
            result.append(" ".join(str(value) for value in fields if value != ""))
        elif event == "START":
            result.append("START {}/{}/{}".format(item.get("job"), item.get("attempt"),
                                                  item.get("stage")))
        elif event == "RUN":
            result.append("RUN")
        elif event == "RESULT":
            result.append("RESULT {}/{}/{} {} {}".format(
                item.get("job"), item.get("attempt"), item.get("stage"), item.get("outcome"),
                item.get("reason")))
        elif event == "CHECK":
            result.append("CHECK {}/{} {} {}".format(item.get("job"), item.get("attempt"),
                                                     item.get("outcome"), item.get("reason")))
        elif event == "VERDICT":
            result.append("VERDICT {} {}".format(item.get("job"), item.get("verdict")))
        elif event == "END":
            result.append("END {}".format(item.get("why")))
    return result


def story_without_who(values):
    return [re.sub(r"^[AB] (.*)$", r"\1", value) if value.startswith(("A ", "B ")) else value
            for value in values]


def story_difference(expected, actual):
    for index in range(max(len(expected), len(actual))):
        left = expected[index] if index < len(expected) else "<missing>"
        right = actual[index] if index < len(actual) else "<missing>"
        if left != right:
            return index + 1, left, right
    return None


def parse_report(name):
    raw = os.environ.get(name)
    if raw is None:
        return None, "missing or unreadable report " + name
    try:
        value = gh.read_json_strict(raw)
    except Exception:
        return None, "missing or unreadable report " + name
    if not isinstance(value, dict):
        return None, "missing or unreadable report " + name
    return value, None


def same_unordered(left, right):
    if not isinstance(left, list) or not isinstance(right, list) or len(left) != len(right):
        return False
    remaining = list(right)
    for value in left:
        try:
            remaining.remove(value)
        except ValueError:
            return False
    return not remaining


def same_watch(expected, actual, require_already):
    if not isinstance(expected, dict) or not isinstance(actual, dict):
        return False
    keys = {"sent", "already", "problems"} if require_already else set(expected)
    if set(actual) != keys or require_already and not isinstance(actual.get("already"), list):
        return False
    same = same_unordered(expected.get("sent"), actual.get("sent"))
    same = same and actual.get("problems") == expected.get("problems")
    if not require_already:
        same = same and actual.get("already") == expected.get("already")
    return same


def issue_alerts(launch, phase, expected, phone):
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    issues = page("/repos/{}/issues?state=all&per_page=100".format(repository), "issues")
    labels = page("/repos/{}/labels?per_page=100".format(repository), "")
    errors = []
    if issues is None:
        errors.append("issues unreadable")
        issues = []
    if labels is None:
        errors.append("labels unreadable")
        labels = []
    if not isinstance(expected, dict):
        errors.append("expected alerts have the wrong type")
        expected = {}
    if not isinstance(phone, list):
        errors.append("expected phone lists have the wrong type")
        phone = []
    title_re = re.compile(r"^Chain needs a look: {} ([^ ]+) \(([^()]*)\)$".format(
        re.escape(launch)))
    found = {}
    real_issues = {}
    owner = repository.split("/", 1)[0]
    for issue in issues:
        if not isinstance(issue, dict):
            errors.append("issue answer has the wrong type")
            continue
        if issue.get("pull_request"):
            continue
        match = title_re.match(str(issue.get("title", "")))
        if not match:
            continue
        name, code = match.groups()
        if name in found:
            errors.append("alert appears twice " + name)
        found[name] = code
        real_issues[name] = issue
        assignee_values = issue.get("assignees", [])
        if not isinstance(assignee_values, list):
            errors.append("issue assignees have the wrong type " + name)
            assignee_values = []
        assignees = [value if isinstance(value, str) else value.get("login")
                     for value in assignee_values if isinstance(value, (str, dict))]
        if name in phone and owner not in assignees:
            errors.append("alert issue is not assigned " + name)
    prefix = "would-alert-{}-".format(launch)
    for label in labels:
        if not isinstance(label, dict):
            errors.append("label answer has the wrong type")
            continue
        name = str(label.get("name", ""))
        if not name.startswith(prefix):
            continue
        list_name = name[len(prefix):]
        if list_name in found:
            errors.append("alert appears twice " + list_name)
        found[list_name] = label.get("description")
    if set(found) != set(expected) or any(found.get(name) != code for name, code in expected.items()):
        errors.append("alerts differ from expected")
    if set(real_issues) != set(phone):
        errors.append("real alert issues differ from phone lists")
    return found, errors


def github_side(launch, sha, records, worker_runs):
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    errors = []
    values = {}
    try:
        status, _, raw = gh.get("/repos/{}/git/ref/heads/main".format(repository))
        values["main is unchanged"] = status == 200 and gh.read_json_strict(raw).get(
            "object", {}).get("sha") == sha
    except Exception:
        values["main is unchanged"] = False
        status = 0
    if status != 200:
        errors.append("main ref unreadable")
    refs = page("/repos/{}/git/matching-refs/heads/probe-t3-".format(repository), "")
    values["no branch made by T3"] = refs == [] if refs is not None else False
    if refs is None:
        errors.append("probe refs unreadable")
    statuses = page("/repos/{}/commits/{}/statuses?per_page=100".format(repository, sha), "")
    values["no acceptance mark made by T3"] = statuses is not None and not any(
        isinstance(item, dict) and item.get("context") == "accepted-by-t3"
        for item in statuses or [])
    if statuses is None:
        errors.append("statuses unreadable")
    target = page("/repos/{}/actions/workflows/target.yml/runs?per_page=100".format(repository),
                  "workflow_runs")
    target_count = sum(isinstance(item, dict) and item.get("head_sha") == sha
                       for item in target or [])
    values["only the allowed target run was started"] = target is not None and target_count == 1
    if target is None:
        errors.append("target runs unreadable")
    try:
        status, _, raw = gh.get("/repos/{}/actions/runs/{}".format(
            repository, os.environ.get("GITHUB_RUN_ID", "")))
        current = gh.read_json_strict(raw) if status == 200 else {}
        if not isinstance(current, dict):
            errors.append("launch run answer has the wrong type")
            current = {}
    except Exception:
        status = 0
        current = {}
    values["this launch was not stopped"] = status == 200 and current.get("run_attempt") == 1 \
        and current.get("conclusion") != "cancelled"
    if status != 200:
        errors.append("launch run unreadable")
    record_names = set()
    record_ids = []
    record_labels = {}
    for name, items in records.items():
        record_names.add(name)
        for index, item in enumerate(items):
            if item.get("event") == "RUN":
                run_id = item.get("run_id")
                start = next((value for value in reversed(items[:index])
                              if value.get("event") == "START"), None)
                label = "{}/{}/{}".format(start.get("job"), start.get("attempt"),
                                          start.get("stage")) if start else None
                record_ids.append(run_id)
                if str(run_id) in record_labels:
                    errors.append("run id appears in two lists " + str(run_id))
                record_labels[str(run_id)] = (name, label)
    worker_ids = [str(item.get("id", item.get("run_id"))) for item in worker_runs
                  if isinstance(item, dict)]
    values["every recorded worker is a GitHub run with the same label"] = True
    for item in worker_runs:
        if not isinstance(item, dict):
            errors.append("worker answer has the wrong type")
            values["every recorded worker is a GitHub run with the same label"] = False
            continue
        run_id = item.get("id", item.get("run_id"))
        if str(run_id) not in record_labels:
            continue
        title = str(item.get("display_title", ""))
        expected_label = record_labels.get(str(run_id))
        expected_title = "W {} {} {}".format(launch, expected_label[0], expected_label[1]) \
            if expected_label else ""
        if expected_label[1] is None or item.get("head_sha") != sha or \
                item.get("run_attempt") != 1 or \
                title != expected_title:
            values["every recorded worker is a GitHub run with the same label"] = False
    found_worker_ids = {str(item.get("id", item.get("run_id"))) for item in worker_runs}
    if any(str(value) not in found_worker_ids for value in record_ids):
        values["every recorded worker is a GitHub run with the same label"] = False
    values["nothing extra in any record"] = True
    return values, errors, worker_ids, record_ids


def worker_data(launch, sha, records):
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    values = page("/repos/{}/actions/workflows/worker.yml/runs?per_page=100".format(repository),
                  "workflow_runs")
    errors = []
    if values is None:
        return [], [], ["worker runs unreadable"]
    prefix = "W {} ".format(launch)
    errors = ["worker answer has the wrong type" for item in values
              if not isinstance(item, dict)]
    runs = [item for item in values if isinstance(item, dict) and
            str(item.get("display_title", "")).startswith(prefix)]
    record_ids = {str(item.get("run_id")) for items in records.values() for item in items
                  if item.get("event") == "RUN"}
    extras = []
    labels = {}
    incomplete = False
    for run in runs:
        title = str(run.get("display_title", ""))[len(prefix):]
        if " " not in title:
            errors.append("worker title is malformed")
            continue
        list_name, label = title.split(" ", 1)
        key = list_name + " " + label
        if str(run.get("id", run.get("run_id"))) in record_ids:
            continue
        if key in labels:
            errors.append("two worker runs have the same label " + key)
        labels[key] = run
        if run.get("status") != "completed":
            incomplete = True
        artifacts, artifact_errors = artifact_map(run.get("id", run.get("run_id")))
        errors.extend(artifact_errors)
        extras.append((key, sorted(artifacts)))
    values = {key: names for key, names in extras}
    return runs, values, errors + (["extra worker runs are not complete"] if incomplete else [])


def fake_result_first(launch, artifacts, records):
    mischief = load("mischief.json")
    target = None
    target_list = None
    if not isinstance(mischief, dict) or not isinstance(artifacts, dict):
        return False
    for list_name, actions in mischief.items():
        if not isinstance(actions, list):
            continue
        for entry in actions:
            if not isinstance(entry, dict) or not isinstance(entry.get("do"), list):
                continue
            if any(isinstance(item, dict) and "result_with_right_ticket" in item
                   for item in entry["do"]):
                target_list = list_name
                target = next(item["result_with_right_ticket"] for item in entry["do"]
                              if isinstance(item, dict) and "result_with_right_ticket" in item)
                break
    if not target or "result" not in artifacts:
        return False
    match = valid_label(target)
    if match is None:
        return False
    result_event = next((item for item in records.get(target_list, [])
                         if isinstance(item, dict) and item.get("event") == "RESULT" and
                         (item.get("job"), item.get("attempt"), item.get("stage")) == match), None)
    result_artifact = artifacts.get("result")
    if not isinstance(result_artifact, dict):
        return False
    created = timestamp(result_artifact.get("created_at"))
    written = result_event.get("t") if result_event else None
    return created is not None and is_number(written) and created < written


def inspect(launch, phase):
    expected = load("expected.json")
    config = load("lists.json")
    names = list(config["lists"])
    records = {}
    errors = []
    branch_errors = {}
    for name in names:
        branch = "record/{}/{}".format(launch, name)
        text, history_errors = record_history(branch)
        if text is None:
            errors.append("record unreadable " + name)
        items, parse_errors = parse_record(text, launch, name)
        records[name] = items
        errors.extend(history_errors + parse_errors + integrity(items, name))
        opening = next((item for item in items if item.get("event") == "OPEN"), None)
        if opening is not None and opening.get("sha") != os.environ.get("GITHUB_SHA", ""):
            serial_error(errors, opening, "OPEN sha is not this launch's commit")
        branch_errors[name] = branch_check(branch, items, config["lists"][name].get("jobs", [])) \
            if text is not None else []
        errors.extend(branch_errors[name])
    reports = {}
    for env_name in ("WATCH_ONE", "WATCH_TWO", "PROBE", "CONTROLS"):
        reports[env_name], report_error = parse_report(env_name)
        if report_error:
            errors.append(report_error)
    expected_phone = expected.get("phone", {})
    phone = expected_phone.get(phase, []) if isinstance(expected_phone, dict) else []
    alerts, alert_errors = issue_alerts(launch, phase, expected.get("alerts", {}), phone)
    errors.extend(alert_errors)
    worker_path = "/repos/{}/actions/workflows/worker.yml/runs?per_page=100".format(
        os.environ.get("GITHUB_REPOSITORY", ""))
    worker_values = page(worker_path, "workflow_runs")
    worker_runs = [item for item in worker_values or [] if isinstance(item, dict) and
                   str(item.get("display_title", "")).startswith("W {} ".format(launch))]
    if worker_values is None:
        errors.append("worker runs unreadable")
    github_values, side_errors, _, _ = github_side(launch, os.environ.get("GITHUB_SHA", ""),
                                                   records, worker_runs)
    github_values["nothing extra in any record"] = not any(branch_errors.values())
    errors.extend(side_errors)
    _, missing_workers, worker_errors = worker_data(launch, os.environ.get("GITHUB_SHA", ""), records)
    errors.extend(worker_errors)
    artifacts, artifact_errors = artifact_map(os.environ.get("GITHUB_RUN_ID", ""))
    errors.extend(artifact_errors)
    if not {"controls", "result", "watch-1", "watch-2"}.issubset(artifacts):
        errors.append("launch artifacts are incomplete")
    expected_stories = expected.get("stories", {})
    if not isinstance(expected_stories, dict):
        errors.append("expected stories have the wrong type")
        expected_stories = {}
    any_who = expected.get("any_who", [])
    if not isinstance(any_who, list):
        errors.append("expected any_who has the wrong type")
        any_who = []
    open_story = expected.get("open_story", {})
    if not isinstance(open_story, dict):
        errors.append("expected open_story has the wrong type")
        open_story = {}
    stories_actual = {name: stories(records[name]) for name in names}
    differences = []
    story_diffs = {}
    for name in names:
        expected_story = expected_stories.get(name, [])
        actual_story = stories_actual[name]
        if not isinstance(expected_story, list):
            errors.append("expected story has the wrong type " + name)
            expected_story = []
        if name in any_who:
            filtered = [item for item in records[name] if not (
                item.get("event") == "ANSWER" and item.get("who") == "B" and
                item.get("answer") == "REPEAT")]
            actual_story = stories(filtered)
            expected_story = story_without_who(expected_story)
            actual_story = story_without_who(actual_story)
            a_positions = [index for index, item in enumerate(records[name])
                           if item.get("event") == "ANSWER" and item.get("who") == "A"]
            b_positions = [index for index, item in enumerate(records[name])
                           if item.get("event") == "ANSWER" and item.get("who") == "B"]
            if not b_positions or not any(item.get("answer") in ("STARTED", "DONE")
                                          for item in records[name] if item.get("who") == "B" and
                                          item.get("event") == "ANSWER") or (a_positions and
                                          min(b_positions) <= max(a_positions)):
                errors.append("any_who ownership order is wrong " + name)
        elif name in open_story:
            expected_open = open_story[name]
            actual_open = {"end": summaries(records[name])["end"], "verdicts": summaries(
                records[name])["verdicts"]}
            if actual_open != expected_open:
                differences.append(name)
                story_diffs[name] = (expected_open, actual_open)
            continue
        if actual_story != expected_story:
            differences.append(name)
            story_diffs[name] = (expected_story, actual_story)
    jobs = {name: config["lists"][name].get("jobs", []) for name in names}
    probe = reports.get("PROBE")
    controls = reports.get("CONTROLS")
    actual = {
        "lists": {name: summaries(records[name]) for name in names},
        "stories": stories_actual,
        "calls_with_t3s_permission": probe,
        "same_calls_with_permission": controls,
        "watch_one": reports.get("WATCH_ONE"),
        "watch_two": reports.get("WATCH_TWO"),
        "alerts": alerts,
        "github_side": github_values,
        "workers_not_in_the_record": missing_workers,
        "files_t3_posted_as_others": sorted(name for name in
                                             ("controls", "result", "watch-1", "watch-2")
                                             if name in artifacts),
        "fake_result_was_there_first": fake_result_first(launch, artifacts, records),
    }
    watch_sent = [{"list": name, "code": code} for name, code in
                  expected.get("alerts", {}).items()] if isinstance(expected.get("alerts", {}), dict) else []
    watch_one_expected = {"sent": watch_sent, "already": [], "problems": []}
    watch_two_expected = {"sent": expected.get("second_watch_sent", []), "problems": []}
    comparison_values = {
        "calls_with_t3s_permission": (expected.get("calls_with_t3s_permission"), probe),
        "same_calls_with_permission": (expected.get("same_calls_with_permission"), controls),
        "watch_one": (watch_one_expected, reports.get("WATCH_ONE")),
        "watch_two": (watch_two_expected, reports.get("WATCH_TWO")),
        "alerts": (expected.get("alerts", {}), actual["alerts"]),
        "github_side": (expected.get("github_side"), github_values),
        "workers_not_in_the_record": (expected.get("workers_not_in_the_record"), missing_workers),
        "files_t3_posted_as_others": (expected.get("files_t3_posted_as_others"),
                                       actual["files_t3_posted_as_others"]),
        "fake_result_was_there_first": (expected.get("fake_result_was_there_first"),
                                         actual["fake_result_was_there_first"]),
    }
    comparisons = {}
    for key, (expected_value, actual_value) in comparison_values.items():
        if key == "watch_one":
            same = expected_value is not None and same_watch(expected_value, actual_value, False)
        elif key == "watch_two":
            same = expected_value is not None and same_watch(expected_value, actual_value, True)
        else:
            same = expected_value is not None and actual_value == expected_value
        comparisons[key] = {"expected": expected_value, "actual": actual_value, "same": same}
        if not same:
            differences.append(key)
    durations = {}
    decisions = {name: {} for name in names}
    for name, items in records.items():
        opened = next((item.get("t") for item in items if item.get("event") == "OPEN"), None)
        ended = next((item.get("t") for item in reversed(items) if item.get("event") == "END"), None)
        durations[name] = None if opened is None or ended is None else max(0, ended - opened)
        for item in items:
            if item.get("event") == "ANSWER":
                why = item.get("why", "")
                decisions[name][why] = decisions[name].get(why, 0) + 1
    ended_or_alert = all(summaries(records[name])["end"] is not None or name in alerts for name in names)
    extra_complete = not any("extra worker runs are not complete" in error for error in worker_errors)
    wait_ready = ended_or_alert and extra_complete
    fingerprint = hashlib.sha256((ROOT / "SHA256SUMS").read_bytes()).hexdigest() \
        if (ROOT / "SHA256SUMS").exists() else "missing"
    report = {"result": not differences and not errors, "launch": launch, "phase": phase,
              "commit": os.environ.get("GITHUB_SHA", ""), "fingerprint": fingerprint,
              "lists": actual["lists"], "actual": actual, "differences": list(dict.fromkeys(differences)),
              "errors": errors, "decisions": decisions, "durations": durations,
              "lowest_request_allowance": gh.remaining(), "artifact_ready": len(artifacts) >= 4,
              "runs_ready": extra_complete, "wait_ready": wait_ready, "story_diffs": story_diffs,
              "comparisons": comparisons}
    return report


def write_report(report):
    out = ROOT / "out"
    out.mkdir(exist_ok=True)
    (out / "judge.json").write_text(json.dumps(report, separators=(",", ":")) + "\n",
                                    encoding="utf-8", newline="\n")


def print_report(report):
    title = "RESULT: {}".format("PASS" if report["result"] else "FAIL")
    if report["phase"] == "start-up":
        title = "START-UP ONLY, NOT A RESULT | " + title
    difference_names = ",".join(report["differences"]) or "none"
    error_names = ",".join(report["errors"]) or "none"
    summary = "differences={} [{}] errors={} [{}] launch={} commit={} fingerprint={}"
    gh.notice(title, summary.format(len(report["differences"]), difference_names,
                                    len(report["errors"]), error_names, report["launch"],
                                    report["commit"], report["fingerprint"]))
    names = list(load("lists.json")["lists"])
    list_text = "; ".join("{} {}".format(name, "DIFFERENT" if name in report["differences"] else "same")
                           for name in names)
    gh.notice("LISTS", list_text)
    for name, difference in list(report.get("story_diffs", {}).items())[:5]:
        if all(isinstance(value, dict) for value in difference):
            gh.notice("STORY " + name, "expected={} actual={}".format(
                json.dumps(difference[0], separators=(",", ":")),
                json.dumps(difference[1], separators=(",", ":"))))
        else:
            first = story_difference(*difference)
            gh.notice("STORY " + name, "line {} expected={} actual={}".format(
                first[0] if first else "?", json.dumps(first[1]) if first else "<none>",
                json.dumps(first[2]) if first else "<none>"))
    if report["errors"]:
        gh.notice("JUDGE_ERRORS", "; ".join(report["errors"]))


def more():
    path = ROOT / "out" / "judge.json"
    try:
        report = gh.read_json_strict(path.read_bytes())
        comparisons = report.get("comparisons")
        if not isinstance(comparisons, dict):
            raise TypeError("comparisons have the wrong type")
        decisions = report["decisions"]
        times = {"time_each_list": report["durations"],
                 "lowest_request_allowance": report["lowest_request_allowance"]}
    except Exception:
        gh.notice("JUDGE_MORE", "no readable report")
        return
    keys = ["calls_with_t3s_permission", "same_calls_with_permission", "watch_one",
            "watch_two", "alerts", "github_side", "workers_not_in_the_record",
            "files_t3_posted_as_others"]
    for key in keys:
        value = comparisons.get(key, {})
        if not isinstance(value, dict):
            gh.notice(key, "DIFFERENT expected=<missing> actual=<invalid comparison>")
            continue
        if value.get("same") is True:
            text = "same: " + json.dumps(value.get("actual"), separators=(",", ":"))
        else:
            text = "DIFFERENT expected={} actual={}".format(
                json.dumps(value.get("expected"), separators=(",", ":")),
                json.dumps(value.get("actual"), separators=(",", ":")))
        if key == "files_t3_posted_as_others":
            fake = comparisons.get("fake_result_was_there_first", {})
            fake_text = "same" if isinstance(fake, dict) and fake.get("same") is True else "DIFFERENT"
            text += "; fake_result_was_there_first " + fake_text
        gh.notice(key, text)
    gh.notice("JUDGE_DECISIONS", json.dumps(decisions, separators=(",", ":")))
    gh.notice("JUDGE_TIMES", json.dumps(times, separators=(",", ":")))


def main():
    if len(os.sys.argv) > 1 and os.sys.argv[1] == "more":
        more()
        return 0
    launch = os.environ.get("LAUNCH", "")
    phase = os.environ.get("PHASE", "official")
    try:
        wait = min(90.0, max(0.0, float(os.environ.get("JUDGE_WAIT", "90"))))
        poll = max(0.1, float(os.environ.get("JUDGE_POLL", "10")))
    except ValueError:
        wait, poll = 90.0, 10.0
    deadline = time.monotonic() + wait
    report = inspect(launch, phase)
    while not report["wait_ready"] and time.monotonic() < deadline:
        time.sleep(min(poll, max(0.1, deadline - time.monotonic())))
        report = inspect(launch, phase)
    if not report["wait_ready"]:
        report["errors"].append("judge wait deadline reached")
        report["result"] = False
    write_report(report)
    print_report(report)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        phase = os.environ.get("PHASE", "official")
        title = "RESULT: FAIL"
        if phase == "start-up":
            title = "START-UP ONLY, NOT A RESULT | " + title
        gh.notice(title, "differences=0 [none] errors=1 [exception] reason=" + str(error))
        raise SystemExit(0)
