"""Watch record branches and report every abnormal ending."""

from datetime import datetime, timezone
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

import gh


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SETTINGS = {
    "gate_dead_seconds": 240,
    "worker_overdue_seconds": 900,
    "refused_in_a_row": 6,
}


def load(name):
    return gh.read_json_strict((ROOT / "frozen-2" / name).read_bytes())


def branch_data(launch, names):
    folder = Path(tempfile.mkdtemp(prefix="watch-reader-"))
    try:
        if gh.git(["init", "--bare", str(folder)], Path.cwd()).returncode:
            return {}
        remote = gh._remote()
        ref = "refs/heads/record/{}/*:refs/remotes/origin/record/{}/*".format(
            launch, launch)
        fetched = gh.git(["fetch", "--depth", "1", remote, ref], folder)
        if fetched.returncode:
            return {}
        result = {}
        for list_name in names:
            branch = "refs/remotes/origin/record/{}/{}".format(launch, list_name)
            record = gh.git(["show", branch + ":record.jsonl"], folder)
            alive = gh.git(["show", branch + ":alive.json"], folder)
            result[list_name] = {
                "record": record.stdout if record.returncode == 0 else None,
                "alive": alive.stdout if alive.returncode == 0 else None,
            }
        return result
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def records(text):
    values = []
    readable = text is not None
    if text is None:
        return values, False
    for line in text.splitlines():
        if not line:
            continue
        try:
            value = gh.read_json_strict(line)
            if not isinstance(value, dict):
                readable = False
                continue
            values.append(value)
        except (TypeError, ValueError):
            readable = False
    return values, readable


def event_time(item):
    value = item.get("t") if isinstance(item, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def alive_time(raw):
    try:
        value = gh.read_json_strict(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    number = value.get("t")
    if isinstance(number, bool) or not isinstance(number, (int, float)):
        return None
    return float(number)


def setting(settings, name):
    value = (settings or {}).get(name, DEFAULT_SETTINGS[name])
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_SETTINGS[name]
    return value


def refused_answer(item):
    return item.get("event") == "ANSWER" and item.get("answer") not in ("STARTED", "DONE")


def stop_why(items, end):
    for item in reversed(items):
        label = item.get("label", "")
        if item.get("event") == "ANSWER" and label.rsplit("/", 1)[-1] == "stop":
            return item.get("why") or end.get("why", "STOPPED")
    return end.get("why", "STOPPED")


def alert_reason(items, now, silence_seconds, alive=None, second_t3_ended=None,
                 settings=None):
    if not items:
        return None
    end = next((item for item in reversed(items) if item.get("event") == "END"), None)
    if end is not None:
        why = end.get("why", "")
        if why == "CLOSED":
            return None
        if why == "STOPPED":
            code = "STOPPED: " + str(stop_why(items, end))
            lost = next((item for item in reversed(items)
                         if item.get("event") == "RESULT" and
                         item.get("outcome") == "LOST" and item.get("reason")), None)
            if lost is not None:
                code += ": " + str(lost["reason"])
            return code
        return str(why)
    if items[0].get("t3") == "off":
        return None
    last_event = event_time(items[-1])
    if alive is not None:
        times = [alive]
        if last_event is not None:
            times.append(last_event)
        if now - max(times) >= setting(settings, "gate_dead_seconds"):
            return "GATE_DEAD"
    starts = [item for item in items if item.get("event") == "START"]
    results = [item for item in items if item.get("event") == "RESULT"]
    if len(starts) > len(results):
        started = starts[-1]
        started_at = event_time(started)
        if started_at is not None and now - started_at >= setting(
                settings, "worker_overdue_seconds"):
            return "WORKER_OVERDUE"
        return None
    if second_t3_ended is not None and now - second_t3_ended >= 45:
        return "T3_DIED_TWICE"
    refused = 0
    for item in reversed(items):
        if not refused_answer(item):
            break
        refused += 1
    if refused >= setting(settings, "refused_in_a_row"):
        return "ONLY_REFUSED_REQUESTS"
    progress = next((item for item in reversed(items) if not refused_answer(item)), None)
    progress_at = event_time(progress) if progress is not None else None
    if progress_at is None or now - progress_at < silence_seconds:
        return None
    if refused_answer(items[-1]):
        last_at = event_time(items[-1])
        if last_at is not None and now - last_at < silence_seconds:
            return "ONLY_REFUSED_REQUESTS"
    return "T3_SILENT"


def is_silent(items, silence_seconds, once, now):
    return alert_reason(items, now, silence_seconds) is not None


def owner():
    return os.environ.get("GITHUB_REPOSITORY", "").split("/", 1)[0]


def page(path):
    values = []
    status, headers, raw = gh.get(path)
    if status != 200:
        return None
    value = gh.read_json_strict(raw)
    values.extend(value if isinstance(value, list) else value.get("issues", []))
    link = headers.get("Link", "")
    while 'rel="next"' in link:
        match = re.search(r"<([^>]+)>;\s*rel=\"next\"", link)
        if not match:
            break
        status, headers, raw = gh.get(match.group(1))
        if status != 200:
            return None
        value = gh.read_json_strict(raw)
        values.extend(value if isinstance(value, list) else value.get("issues", []))
        link = headers.get("Link", "")
    return values


def timestamp(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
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


def github_jobs(run_id, cache):
    if not run_id:
        return None
    suffix = "/actions/runs/{}/jobs?per_page=100".format(run_id)
    try:
        status, headers, raw = gh.get(
            "/repos/{}{}".format(os.environ.get("GITHUB_REPOSITORY", ""), suffix),
            cache.get("etag"))
        if status == 304:
            jobs = cache.get("jobs")
        elif status == 200:
            value = gh.read_json_strict(raw)
            if not isinstance(value, dict) or not isinstance(value.get("jobs"), list):
                return None
            jobs = list(value["jobs"])
            etag = headers.get("ETag")
            link = headers.get("Link", "")
            while 'rel="next"' in link:
                match = re.search(r"<([^>]+)>;\s*rel=\"next\"", link)
                if not match:
                    return None
                status, headers, raw = gh.get(match.group(1))
                if status != 200:
                    return None
                value = gh.read_json_strict(raw)
                if not isinstance(value, dict) or not isinstance(value.get("jobs"), list):
                    return None
                jobs.extend(value["jobs"])
                link = headers.get("Link", "")
            cache["etag"] = etag
            cache["jobs"] = jobs
        else:
            return None
        if not isinstance(jobs, list):
            return None
        return jobs
    except Exception:
        return None
    return None


def second_t3_ended(jobs, list_name):
    if not isinstance(jobs, list):
        return None
    name = "chain ({}) / t3-again".format(list_name)
    for job in jobs:
        if (isinstance(job, dict) and job.get("name") == name and
                job.get("status") == "completed"):
            return timestamp(job.get("completed_at"))
    return None


def alert_title(launch, list_name, code):
    return "Chain needs a look: {} {} ({})".format(launch, list_name, code)


def alert_sentence(code):
    if code.startswith("STOPPED:"):
        happened = "The list stopped because " + code[9:]
    elif code == "GATE_DEAD":
        happened = "The gate is dead"
    elif code == "WORKER_OVERDUE":
        happened = "A worker is overdue"
    elif code == "T3_DIED_TWICE":
        happened = "Both T3 runs died"
    elif code == "ONLY_REFUSED_REQUESTS":
        happened = "Only refused requests are arriving"
    elif code == "T3_SILENT":
        happened = "T3 is silent"
    elif code == "NEVER_STARTED":
        happened = "The list never started"
    elif code == "NOT_FINISHED":
        happened = "The list did not finish"
    else:
        happened = "The list ended with " + code
    return happened + ", and nothing more will start on this list."


def existing_alert(issues, labels, launch, list_name):
    prefix = "Chain needs a look: {} {} (".format(launch, list_name)
    label = "would-alert-{}-{}".format(launch, list_name)
    issue_found = any(not item.get("pull_request") and
                      str(item.get("title", "")).startswith(prefix) for item in issues)
    label_found = any(item.get("name") == label for item in labels)
    return issue_found or label_found


def send_alert(launch, list_name, code, phase, phone):
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    issues = page("/repos/{}/issues?state=all&per_page=100".format(repository))
    labels = page("/repos/{}/labels?per_page=100".format(repository))
    if issues is None or labels is None:
        return "problem"
    if existing_alert(issues, labels, launch, list_name):
        return "already"
    official_phone = phase == "official" and list_name in phone
    if official_phone:
        title = alert_title(launch, list_name, code)
        body = "@{}\n{}".format(owner(), alert_sentence(code))
        data = {"title": title, "body": body, "assignees": [owner()]}
        status, _, _ = gh.api("POST", "/repos/{}/issues".format(repository), data)
        if status in (200, 201):
            return "sent"
        refreshed = page("/repos/{}/issues?state=all&per_page=100".format(repository))
        if refreshed is not None and any(
                str(item.get("title", "")).startswith(
                    "Chain needs a look: {} {} (".format(launch, list_name))
                for item in refreshed):
            return "already"
        return "problem"
    label = "would-alert-{}-{}".format(launch, list_name)
    data = {"name": label, "color": "B60205", "description": code[:100]}
    status, _, _ = gh.api("POST", "/repos/{}/labels".format(repository), data)
    if status == 201:
        return "sent"
    if status == 422:
        return "already"
    return "problem"


def report_item(list_name, code):
    return {"list": list_name, "code": code}


def add_problem(problems, list_name, code):
    item = report_item(list_name, code)
    if item not in problems:
        problems.append(item)


def reported(list_name, values):
    return any(item.get("list") == list_name for item in values)


def write_artifact(report, number):
    out = ROOT / "out"
    out.mkdir(exist_ok=True)
    path = out / "watch.json"
    compact = json.dumps(report, separators=(",", ":"))
    path.write_text(compact + "\n", encoding="utf-8", newline="\n")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8", newline="\n") as stream:
            stream.write("report=" + compact + "\n")
    gh.notice("WATCH", "watch-{} {}".format(number, compact))


def settled(list_name, parsed, readable, sent, already):
    if reported(list_name, sent) or reported(list_name, already):
        return True
    if not readable.get(list_name, False):
        return False
    return any(item.get("event") == "END" and item.get("why") == "CLOSED"
               for item in parsed.get(list_name, []))


def main():
    launch = os.environ.get("LAUNCH", "")
    phase = os.environ.get("PHASE", "official")
    config = load("lists.json")
    names = list(config["lists"])
    phone = config.get("phone", [])
    once = os.environ.get("WATCH_ONCE") == "1"
    number = "2" if once else "1"
    sent = []
    already = []
    problems = []
    silence_seconds = float(os.environ.get("SILENCE_SECONDS", config.get(
        "silence_seconds", 300)))
    settings = {name: config.get(name, DEFAULT_SETTINGS[name]) for name in DEFAULT_SETTINGS}
    deadline = time.monotonic() if once else time.monotonic() + float(
        os.environ.get("WATCH_LIMIT", "6000"))
    job_cache = {}
    turns = 0
    while True:
        turns += 1
        found = branch_data(launch, names)
        now = time.time()
        jobs = github_jobs(os.environ.get("GITHUB_RUN_ID", ""), job_cache)
        parsed = {}
        readable = {}
        alive = {}
        for list_name in names:
            data = found.get(list_name)
            if data is None:
                readable[list_name] = False
                parsed[list_name] = []
                continue
            items, readable[list_name] = records(data.get("record"))
            parsed[list_name] = items
            alive[list_name] = alive_time(data.get("alive"))
        if once and not all(readable.get(name, False) for name in names) and turns < 5:
            time.sleep(5)
            continue
        for list_name in names:
            items = parsed[list_name]
            second = second_t3_ended(jobs, list_name)
            code = alert_reason(items, now, silence_seconds, alive.get(list_name),
                                second, settings)
            if reported(list_name, sent) or reported(list_name, already):
                continue
            if code is None:
                continue
            result = send_alert(launch, list_name, code, phase, phone)
            if result == "sent":
                sent.append(report_item(list_name, code))
            elif result == "already":
                already.append(report_item(list_name, code))
            else:
                add_problem(problems, list_name, code)
        if once:
            for name in names:
                if not readable.get(name, False):
                    add_problem(problems, name, "UNREADABLE")
            break
        if all(settled(name, parsed, readable, sent, already) for name in names):
            break
        if time.monotonic() >= deadline:
            for list_name in names:
                if settled(list_name, parsed, readable, sent, already):
                    continue
                data = found.get(list_name)
                no_record = data is None or data.get("record") is None
                code = "NEVER_STARTED" if no_record else "NOT_FINISHED"
                result = send_alert(launch, list_name, code, phase, phone)
                item = report_item(list_name, code)
                if result == "sent":
                    sent.append(item)
                elif result == "already":
                    already.append(item)
                else:
                    add_problem(problems, list_name, code)
            break
        time.sleep(float(os.environ.get("WATCH_POLL", "20")))
    write_artifact({"sent": sent, "already": already, "problems": problems}, number)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        gh.notice("WATCH", "watch failed: " + str(error))
        raise SystemExit(0)
