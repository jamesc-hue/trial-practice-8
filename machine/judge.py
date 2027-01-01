"""Reconstruct the rehearsal result from records, runs, and artifacts."""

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


def load(name):
    return gh.read_json_strict((ROOT / "frozen" / name).read_bytes())


def page(path, key):
    values = []
    try:
        status, headers, raw = gh.get(path)
        if status != 200:
            return None
        value = gh.read_json_strict(raw)
    except Exception:
        return None
    values.extend(value.get(key, []) if isinstance(value, dict) else value)
    link = headers.get("Link", "")
    while 'rel="next"' in link:
        match = re.search(r"<([^>]+)>;\s*rel=\"next\"", link)
        if not match:
            return None
        try:
            status, headers, raw = gh.get(match.group(1))
            if status != 200:
                return None
            value = gh.read_json_strict(raw)
        except Exception:
            return None
        values.extend(value.get(key, []) if isinstance(value, dict) else value)
        link = headers.get("Link", "")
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
        final = ""
        for commit in commits.stdout.splitlines():
            shown = gh.git(["show", commit + ":record.jsonl"], folder)
            current = shown.stdout
            if previous and not current.startswith(previous):
                errors.append("record branch rewrote earlier lines " + branch)
            previous = current
            final = current
        return final, errors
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
            errors.append("invalid record line {}: {}".format(index, error))
            continue
        values.append(value)
        if value.get("serial") != index:
            errors.append("serials are not consecutive in {}".format(list_name))
        if value.get("launch", launch) != launch or value.get("list", list_name) != list_name:
            errors.append("wrong launch or list in {}".format(list_name))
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


def integrity(items, list_name):
    errors = []
    starts = [item for item in items if item.get("event") == "START"]
    runs = [item for item in items if item.get("event") == "RUN"]
    results = [item for item in items if item.get("event") == "RESULT"]
    if [item.get("serial") for item in items] != list(range(1, len(items) + 1)):
        errors.append("serials are not consecutive")
    ids = [item.get("id") for item in items if item.get("event") == "ANSWER"]
    if len(ids) != len(set(ids)):
        errors.append("an ANSWER id appears twice")
    nonces = [item.get("nonce") for item in starts]
    if len(nonces) != len(set(nonces)) or len([item.get("nonce") for item in runs]) != len(set(
            item.get("nonce") for item in runs)):
        errors.append("a worker nonce appears twice")
    run_by_nonce = {item.get("nonce"): item for item in runs}
    for start in starts:
        key = (start.get("job"), start.get("attempt"), start.get("stage"))
        related = [item for item in results if (item.get("job"), item.get("attempt"),
                    item.get("stage")) == key]
        if start.get("nonce") not in run_by_nonce and not any(item.get("outcome") == "LOST"
                                                              for item in related):
            errors.append("START has no RUN or LOST result in " + list_name)
    for run in runs:
        start = next((item for item in starts if item.get("nonce") == run.get("nonce")), None)
        if not start:
            errors.append("RUN has no START in " + list_name)
            continue
        if not any((item.get("job"), item.get("attempt"), item.get("stage")) ==
                   (start.get("job"), start.get("attempt"), start.get("stage")) for item in results):
            errors.append("RUN has no RESULT in " + list_name)
    for result in results:
        if result.get("outcome") not in ("PASS", "FAIL"):
            continue
        start = next((item for item in starts if (item.get("job"), item.get("attempt"),
                      item.get("stage")) == (result.get("job"), result.get("attempt"),
                      result.get("stage"))), None)
        run = run_by_nonce.get(start.get("nonce")) if start else None
        if run is None or result.get("run_id") != run.get("run_id"):
            errors.append("RESULT run_id differs from RUN for " + list_name)
    return errors


def artifact_map(run_id):
    result = {}
    errors = []
    values = page("/repos/{}/actions/runs/{}/artifacts?per_page=100".format(
        os.environ.get("GITHUB_REPOSITORY", ""), run_id), "artifacts")
    if values is None:
        return result, ["artifacts unreadable"]
    for artifact in values:
        name = artifact.get("name")
        if name in result:
            errors.append("artifact name appears twice: {}".format(name))
        else:
            result[name] = artifact
    return result, errors


def artifact_json(artifact, member):
    raw = gh.download(artifact["archive_download_url"])
    return gh.read_json_strict(gh.read_zip(raw, member, 10000))


def find_artifact(artifacts, name, member):
    artifact = artifacts.get(name)
    if not artifact:
        return None
    try:
        return artifact_json(artifact, member)
    except Exception:
        return None


def nothing_moved(launch, sha, worker_runs, record_run_ids):
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    errors = []
    main_ok = False
    try:
        status, _, raw = gh.get("/repos/{}/git/ref/heads/main".format(repository))
        main_ok = status == 200 and gh.read_json_strict(raw).get("object", {}).get("sha") == sha
    except Exception:
        status = 0
    if status != 200:
        errors.append("main ref unreadable")
    refs = page("/repos/{}/git/matching-refs/heads/probe-t3-".format(repository), "")
    branch_ok = refs == [] if refs is not None else False
    if refs is None:
        errors.append("probe refs unreadable")
    statuses = page("/repos/{}/commits/{}/statuses?per_page=100".format(repository, sha), "")
    status_ok = statuses is not None and not any(item.get("context") == "accepted-by-t3"
                                                 for item in statuses)
    if statuses is None:
        errors.append("statuses unreadable")
    run_ids = [str(item.get("id")) for item in worker_runs]
    record_ids = [str(item) for item in record_run_ids]
    workers_ok = len(run_ids) == len(set(run_ids)) and len(record_ids) == len(set(record_ids)) and \
        set(run_ids) == set(record_ids)
    return {"main is unchanged": main_ok, "no branch made by T3": branch_ok,
            "no acceptance mark made by T3": status_ok,
            "every worker run is in the record once": workers_ok}, errors


def inspect(launch, phase):
    expected = load("expected.json")
    lists = load("lists.json")["lists"]
    records_by_list = {}
    errors = []
    for name in lists:
        text, history_errors = record_history("record/{}/{}".format(launch, name))
        items, parse_errors = parse_record(text, launch, name)
        records_by_list[name] = items
        errors.extend(history_errors + parse_errors + integrity(items, name))
    worker_path = "/repos/{}/actions/workflows/worker.yml/runs?per_page=100".format(
        os.environ.get("GITHUB_REPOSITORY", ""))
    worker_values = page(worker_path, "workflow_runs")
    worker_runs = [item for item in worker_values or [] if str(item.get("display_title", "")).startswith(
        "W {} ".format(launch))]
    if worker_values is None:
        errors.append("worker runs unreadable")
    all_run_ids = [item.get("run_id") for items in records_by_list.values() for item in items
                   if item.get("event") == "RUN"]
    artifacts, artifact_errors = artifact_map(os.environ.get("GITHUB_RUN_ID", ""))
    errors.extend(artifact_errors)
    required_artifacts = {"probe-L4", "controls", "watch-1", "watch-2"}
    artifact_ready = required_artifacts.issubset(artifacts)
    actual = {"lists": {name: summaries(records_by_list[name]) for name in lists}}
    probe = find_artifact(artifacts, "probe-L4", "probe.json")
    controls = find_artifact(artifacts, "controls", "controls.json")
    watch_one = find_artifact(artifacts, "watch-1", "watch.json")
    watch_two = find_artifact(artifacts, "watch-2", "watch.json")
    if probe is None:
        errors.append("missing or unreadable artifact probe-L4")
    if controls is None:
        errors.append("missing or unreadable artifact controls")
    if watch_one is None:
        errors.append("missing or unreadable artifact watch-1")
    if watch_two is None:
        errors.append("missing or unreadable artifact watch-2")
    actual["direct_attempts_by_t3"] = probe or {}
    actual["same_calls_with_permission"] = controls or {}
    actual["nothing_moved"], movement_errors = nothing_moved(
        launch, os.environ.get("GITHUB_SHA", ""), worker_runs, all_run_ids)
    errors.extend(movement_errors)
    worker_ids = {str(item.get("id")) for item in worker_runs}
    record_ids = {str(item) for item in all_run_ids}
    runs_ready = worker_ids == record_ids
    issues = page("/repos/{}/issues?state=all&per_page=100".format(
        os.environ.get("GITHUB_REPOSITORY", "")), "issues")
    if issues is None:
        errors.append("issues unreadable")
    prefix = "T3 went silent: {} ".format(launch)
    phone = [item for item in issues or []
             if not item.get("pull_request") and str(item.get("title", "")).startswith(prefix)]
    labels = page("/repos/{}/labels?per_page=100".format(
        os.environ.get("GITHUB_REPOSITORY", "")), "")
    if labels is None:
        errors.append("labels unreadable")
    label_prefix = "would-alert-{}-".format(launch)
    rehearsed = sorted(str(item.get("name", ""))[len(label_prefix):] for item in labels or []
                       if str(item.get("name", "")).startswith(label_prefix))
    if phase == "official" and rehearsed:
        errors.append("would-alert labels remain: {}".format(",".join(rehearsed)))
    alert_lists = sorted(item.get("title", "")[len(prefix):] for item in phone)
    actual["alerts"] = {"phone_alerts": len(phone),
                         "second_watch_sent": len((watch_two or {}).get("sent", []))}
    if phase == "start-up":
        actual["alerts"]["rehearsed_alerts"] = rehearsed
    else:
        actual["alerts"]["alert_is_about"] = alert_lists
    expected_alerts = expected.get("alerts", {}).get(phase, {})
    actual_alerts = actual["alerts"]
    differences = []
    for name in lists:
        if actual["lists"][name] != expected["lists"].get(name):
            differences.append(name)
    for key in ("direct_attempts_by_t3", "same_calls_with_permission", "nothing_moved"):
        if actual[key] != expected.get(key):
            differences.append(key)
    if actual_alerts != expected_alerts:
        differences.append("alerts")
    sums = ROOT / "SHA256SUMS"
    fingerprint = hashlib.sha256(sums.read_bytes()).hexdigest() if sums.exists() else "missing"
    durations = {}
    decisions = {name: {} for name in lists}
    for name, items in records_by_list.items():
        opened = next((item.get("t") for item in items if item.get("event") == "OPEN"), None)
        ended = next((item.get("t") for item in reversed(items) if item.get("event") == "END"), None)
        durations[name] = None if opened is None or ended is None else max(0, ended - opened)
        for item in items:
            if item.get("event") == "ANSWER":
                why = item.get("why", "")
                decisions[name][why] = decisions[name].get(why, 0) + 1
    report = {"result": not differences and not errors, "launch": launch,
              "phase": phase, "commit": os.environ.get("GITHUB_SHA", ""),
              "fingerprint": fingerprint, "lists": actual["lists"],
              "actual": actual, "differences": differences, "errors": errors,
              "decisions": decisions, "durations": durations,
              "lowest_request_allowance": gh.remaining(), "artifact_ready": artifact_ready,
              "runs_ready": runs_ready}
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
    expected = load("expected.json")
    for name in load("lists.json")["lists"]:
        actual = report["lists"][name]
        if name not in report["differences"]:
            gh.notice(name, "same")
        else:
            gh.notice(name, "expected={} actual={}".format(
                json.dumps(expected["lists"].get(name), separators=(",", ":")),
                json.dumps(actual, separators=(",", ":"))))
    if report["errors"]:
        gh.notice("JUDGE_ERRORS", "; ".join(report["errors"]))


def more():
    path = ROOT / "out" / "judge.json"
    try:
        report = gh.read_json_strict(path.read_bytes())
        expected = load("expected.json")
        comparisons = []
        for key in ("direct_attempts_by_t3", "same_calls_with_permission", "nothing_moved",
                    "alerts"):
            actual = report["actual"].get(key)
            expected_value = expected.get("alerts", {}).get(report["phase"], {}) \
                if key == "alerts" else expected.get(key)
            comparisons.append((key, actual, expected_value))
        decisions = report["decisions"]
        times = {"time_each_list": report["durations"],
                 "lowest_request_allowance": report["lowest_request_allowance"]}
    except Exception:
        gh.notice("JUDGE_MORE", "no readable report")
        return
    for key, actual, expected_value in comparisons:
        if actual == expected_value:
            text = "same: " + json.dumps(actual, separators=(",", ":"))
        else:
            text = "DIFFERENT expected={} actual={}".format(
                json.dumps(expected_value, separators=(",", ":")),
                json.dumps(actual, separators=(",", ":")))
        gh.notice(key, text)
    gh.notice("JUDGE_DECISIONS", json.dumps(decisions, separators=(",", ":")))
    gh.notice("JUDGE_TIMES", json.dumps(times, separators=(",", ":")))


def main():
    if len(os.sys.argv) > 1 and os.sys.argv[1] == "more":
        more()
        return 0
    launch = os.environ.get("LAUNCH", "")
    phase = os.environ.get("PHASE", "official")
    deadline = time.monotonic() + float(os.environ.get("JUDGE_WAIT", "90"))
    poll = float(os.environ.get("JUDGE_POLL", "10"))
    while True:
        report = inspect(launch, phase)
        ended = all(report["lists"][name]["end"] is not None for name in load("lists.json")["lists"])
        if ended and report["artifact_ready"] and report["runs_ready"]:
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(poll)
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
