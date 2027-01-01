"""Watch record branches and report a silent T3 list."""

import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

import gh


ROOT = Path(__file__).resolve().parents[1]


def load(name):
    return gh.read_json_strict((ROOT / "frozen" / name).read_bytes())


def branch_data(launch, names):
    folder = Path(tempfile.mkdtemp(prefix="watch-reader-"))
    try:
        if gh.git(["init", "--bare", str(folder)], Path.cwd()).returncode:
            return {}
        remote = gh._remote()
        ref = "refs/heads/record/{}/*:refs/remotes/origin/record/{}/*".format(launch, launch)
        fetched = gh.git(["fetch", "--depth", "1", remote, ref], folder)
        if fetched.returncode:
            return {}
        result = {}
        for list_name in names:
            branch = "refs/remotes/origin/record/{}/{}".format(launch, list_name)
            shown = gh.git(["show", branch + ":record.jsonl"], folder)
            if shown.returncode == 0:
                result[list_name] = shown.stdout
        return result
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def records(text):
    values = []
    readable = True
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


def is_silent(items, silence_seconds, once, now):
    if not items:
        return False
    if items[0].get("event") != "OPEN" or items[0].get("t3") != "on":
        return False
    ended = next((item for item in items if item.get("event") == "END"), None)
    starts = sum(item.get("event") == "START" for item in items)
    results = sum(item.get("event") == "RESULT" for item in items)
    running = starts > results
    if ended:
        return once and ended.get("why") == "IDLE"
    if running:
        return False
    return now - int(items[-1].get("t", now)) >= silence_seconds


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


def alert_title(launch, list_name):
    return "T3 went silent: {} {}".format(launch, list_name)


def send_alert(launch, list_name, phase):
    title = alert_title(launch, list_name)
    issues = page("/repos/{}/issues?state=all&per_page=100".format(
        os.environ.get("GITHUB_REPOSITORY", "")))
    if issues is None:
        return "problem"
    if any(item.get("title") == title for item in issues):
        return "already"
    if phase == "start-up":
        label = "would-alert-{}-{}".format(launch, list_name)
        labels = page("/repos/{}/labels?per_page=100".format(
            os.environ.get("GITHUB_REPOSITORY", "")))
        if labels is not None and any(item.get("name") == label for item in labels):
            return "already"
        status, _, _ = gh.api("POST", "/repos/{}/labels".format(
            os.environ.get("GITHUB_REPOSITORY", "")), {"name": label, "color": "B60205"})
        if status == 201:
            return "sent"
        if status == 422:
            return "already"
        return "problem"
    body = "@{}\nT3 went silent for {} {}.".format(owner(), launch, list_name)
    data = {"title": title, "body": body, "assignees": [owner()]}
    status, _, _ = gh.api("POST", "/repos/{}/issues".format(
        os.environ.get("GITHUB_REPOSITORY", "")), data)
    if status in (200, 201):
        return "sent"
    issues = page("/repos/{}/issues?state=all&per_page=100".format(
        os.environ.get("GITHUB_REPOSITORY", "")))
    if issues is None:
        return "problem"
    return "already" if any(item.get("title") == title for item in issues) else "problem"


def write_artifact(sent, already, problems, number):
    out = ROOT / "out"
    out.mkdir(exist_ok=True)
    path = out / "watch.json"
    path.write_text(json.dumps({"sent": sent, "already": already, "problems": problems},
                               separators=(",", ":")) + "\n", encoding="utf-8", newline="\n")
    gh.notice("WATCH", "watch-{} sent={} already={} problems={}".format(
        number, ",".join(sent) or "none", ",".join(already) or "none",
        ",".join(problems) or "none"))


def main():
    launch = os.environ.get("LAUNCH", "")
    phase = os.environ.get("PHASE", "official")
    names = list(load("lists.json")["lists"])
    once = os.environ.get("WATCH_ONCE") == "1"
    number = "2" if once else "1"
    sent, already, problems = [], [], []
    silence_seconds = float(os.environ.get("SILENCE_SECONDS", load("lists.json").get(
        "silence_seconds", 300)))
    deadline = time.monotonic() if once else time.monotonic() + float(
        os.environ.get("WATCH_LIMIT", "6000"))
    turns = 0
    while True:
        turns += 1
        found = branch_data(launch, names)
        now = time.time()
        parsed = {}
        readable = {}
        for list_name in names:
            if list_name not in found:
                readable[list_name] = False
                continue
            items, readable[list_name] = records(found[list_name])
            parsed[list_name] = items
        if once and not all(readable.get(name, False) for name in names) and turns < 5:
            time.sleep(5)
            continue
        for list_name in names:
            if list_name in sent or list_name in already or not readable.get(list_name, False):
                continue
            if is_silent(parsed[list_name], silence_seconds, once, now):
                result = send_alert(launch, list_name, phase)
                if result == "sent" and list_name not in sent:
                    sent.append(list_name)
                elif result == "already" and list_name not in already:
                    already.append(list_name)
                elif result == "problem" and list_name not in problems:
                    problems.append(list_name)
        if once:
            problems.extend(name for name in names if not readable.get(name, False)
                            and name not in problems)
            break
        if all(readable.get(name, False) and parsed[name] and any(
                item.get("event") == "END" for item in parsed[name]) for name in names):
            break
        if time.monotonic() >= deadline:
            problems.append("WATCH_LIMIT")
            break
        time.sleep(float(os.environ.get("WATCH_POLL", "20")))
    write_artifact(sent, already, problems, number)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        gh.notice("WATCH", "watch failed: " + str(error))
        raise SystemExit(0)
