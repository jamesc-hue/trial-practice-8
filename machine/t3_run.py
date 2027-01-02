import hashlib
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import gh


VERSION_URL = "https://github.com/pingdotgg/t3code/releases/download/v0.1.18/t3-0.1.18-linux-x64.tar.gz"
VERSION_SHA = "f0e117ca1fd9319a6161db432f99db7f51ef26d59e1efdb5dd3001eab97f75b2"
ENDED = {"completed", "stopped", "failed", "cancelled"}
failure_reported = False


def notice(title, text):
    if notice.count < 8:
        gh.notice(title, text)
        notice.count += 1


notice.count = 0


def command_from(program, args):
    override = os.environ.get("T3_COMMAND")
    if override:
        return json.loads(override) + args
    return [str(program), *args]


def run_command(command, cwd=None, env=None, timeout=120):
    return subprocess.run(command, cwd=cwd, env=env, text=True, encoding="utf-8",
                          errors="replace", capture_output=True, timeout=timeout, check=False)


def output(result):
    text = ((result.stdout or "") + (result.stderr or "")).strip()
    for name in ("GH_TOKEN", "ACTIONS_RUNTIME_TOKEN"):
        token = os.environ.get(name)
        if token:
            text = text.replace(token, "[token]")
    return text


def download_program(temp):
    archive = temp / "t3.tar.gz"
    with urllib.request.urlopen(VERSION_URL, timeout=120) as response:
        archive.write_bytes(response.read())
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if digest != VERSION_SHA:
        raise RuntimeError("T3 release fingerprint mismatch")
    folder = temp / "t3"
    folder.mkdir()
    result = run_command(["tar", "-xzf", str(archive), "--strip-components=1", "-C", str(folder)])
    if result.returncode:
        raise RuntimeError("T3 archive unpack failed: " + output(result))
    program = folder / "t3"
    if not program.is_file():
        raise RuntimeError("T3 program is missing")
    return program


def install_policy(root):
    directory = Path("/etc/t3code")
    result = run_command(["sudo", "mkdir", "-p", str(directory)])
    if result.returncode:
        raise RuntimeError(output(result))
    result = run_command(["sudo", "install", "-o", "root", "-g", "root", "-m", "644",
                          str(root / "t3" / "policy.json"), str(directory / "policy.json")])
    if result.returncode:
        raise RuntimeError(output(result))
    hosts = Path("/etc/hosts")
    line = "127.0.0.1 t3.codes app.t3.codes ingest.t3.codes relay.t3.codes"
    current = hosts.read_text(encoding="utf-8") if hosts.exists() else ""
    if line not in current.splitlines():
        result = subprocess.run(["sudo", "tee", "-a", str(hosts)], input=line + "\n", text=True,
                                encoding="utf-8", capture_output=True, timeout=30, check=False)
        if result.returncode:
            raise RuntimeError(output(result))


def write_home(root, home, list_name, launch, who):
    source = root / "t3"
    (home / "userdata").mkdir(parents=True, exist_ok=True)
    (home / "workflows" / "lib").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source / "settings.json", home / "userdata" / "settings.json")
    shutil.copyfile(source / "chain.ts", home / "workflows" / "chain.ts")
    shutil.copyfile(source / "lib" / "io.mjs", home / "workflows" / "lib" / "io.mjs")
    remote = os.environ.get("REMOTE_URL")
    if not remote:
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
        remote = server + "/" + os.environ.get("GITHUB_REPOSITORY", "").strip("/") + ".git"
    node = os.environ.get("NODE24") or shutil.which("node") or "node"
    uploader = (Path(os.environ.get("UPLOADER", "uploader")) / "dist" /
                "upload" / "index.js").resolve()
    config = {
        "home": str(home),
        "remote": remote,
        "branch": f"record/{launch}/{list_name}",
        "launch": launch,
        "list": list_name,
        "who": who,
        "node": node,
        "poster": str(uploader),
        "python": sys.executable,
        "probe": str(root / "machine" / "probe.py"),
        "poll_ms": int(os.environ.get("POLL_MS", "10000")),
    }
    (home / "chain-config.json").write_text(json.dumps(config), encoding="utf-8")
    return config


def json_at(value, key):
    if isinstance(value, dict) and key in value:
        return value[key]
    if isinstance(value, dict) and isinstance(value.get("run"), dict):
        return value["run"].get(key)
    return None


def run_status(value):
    return json_at(value, "status")


def run_id(value):
    return json_at(value, "runId") or json_at(value, "id")


def kill_process(process):
    if os.name == "nt":
        run_command(["taskkill", "/T", "/F", "/PID", str(process.pid)], timeout=30)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if os.name == "nt":
            if process.poll() is not None:
                return
        else:
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return
        time.sleep(0.2)


def record_ended(root, launch, list_name):
    try:
        branch = f"record/{launch}/{list_name}"
        values = gh.read_branch(branch, ["results.json"])
        if not values:
            return False
        data = gh.read_json_strict(values["results.json"])
        return bool(data.get("ended"))
    except Exception:
        return False


def record_gate_dead(root, launch, list_name):
    try:
        branch = f"record/{launch}/{list_name}"
        values = gh.read_branch(branch, ["alive.json", "results.json", "record.jsonl"])
        if not values or "alive.json" not in values or "results.json" not in values:
            return False
        results = gh.read_json_strict(values["results.json"])
        if not isinstance(results, dict) or results.get("ended"):
            return False
        alive = gh.read_json_strict(values["alive.json"])
        alive_time = alive.get("t") if isinstance(alive, dict) else None
        if isinstance(alive_time, bool) or not isinstance(alive_time, (int, float)):
            return False
        events = []
        for line in values["record.jsonl"].splitlines():
            if line:
                event = gh.read_json_strict(line)
                if not isinstance(event, dict):
                    return False
                events.append(event)
        if not events:
            return False
        event_time = events[-1].get("t")
        if isinstance(event_time, bool) or not isinstance(event_time, (int, float)):
            return False
        newest = max(float(alive_time), float(event_time))
        limit = float(os.environ.get("GATE_DEAD_SECONDS", "300"))
        return time.time() - newest >= limit
    except Exception:
        return False


def gate_dead_notice(root, launch, list_name):
    if not record_gate_dead(root, launch, list_name):
        return False
    notice("T3", "the gate is dead; T3 has nobody to ask")
    return True


def second_t3_needed(root, launch, list_name):
    if gate_dead_notice(root, launch, list_name):
        return False
    if record_ended(root, launch, list_name):
        notice("T3", "second T3 not needed")
        return False
    time.sleep(float(os.environ.get("SETTLE_SECONDS", "60")))
    if gate_dead_notice(root, launch, list_name):
        return False
    if record_ended(root, launch, list_name):
        notice("T3", "second T3 not needed")
        return False
    notice("T3", "second T3 starting as a fresh T3")
    return True


def random_kill_delay(info, who):
    values = info.get("random_kill", {}).get(who)
    if not isinstance(values, list) or len(values) != 2:
        return None
    low, high = values
    if any(isinstance(value, bool) or not isinstance(value, int) for value in values):
        return None
    if low > high:
        return None
    return low + secrets.randbelow(high - low + 1)


def dead_t3(server, reason):
    if server is not None and server.poll() is None:
        kill_process(server)
    notice("T3 DEAD", reason)


def main():
    global failure_reported
    root = Path(__file__).resolve().parents[1]
    list_name = os.environ.get("LIST", "")
    launch = os.environ.get("LAUNCH", "")
    who = os.environ.get("WHO", "A")
    lists = gh.read_json_strict((root / "frozen-2" / "lists.json").read_bytes())
    info = lists.get("lists", {}).get(list_name, {})
    if info.get("t3") == "off":
        notice("T3", "T3 is switched off for this list")
        return 0
    if gate_dead_notice(root, launch, list_name):
        return 0
    if who == "B" and not second_t3_needed(root, launch, list_name):
        return 0
    temp = Path(os.environ.get("RUNNER_TEMP", str(root / ".tmp"))) / "t3-runtime"
    temp.mkdir(parents=True, exist_ok=True)
    home = Path(os.environ.get("RUNNER_TEMP", str(temp))) / "t3home"
    if home.exists():
        shutil.rmtree(home)
    home.mkdir(parents=True)
    override = bool(os.environ.get("T3_COMMAND"))
    program = Path("t3")
    if not override:
        program = download_program(temp)
        version = run_command(command_from(program, ["--version"]))
        if version.returncode:
            raise RuntimeError("T3 version failed: " + output(version))
        notice("T3", f"T3 version {output(version)}; fingerprint checked: {VERSION_SHA}")
    config = write_home(root, home, list_name, launch, who)
    if not override:
        poster = Path(config["poster"])
        if not poster.is_file():
            raise RuntimeError(f"poster file is missing: {poster}")
    if not override:
        policy_file = root / "t3" / "policy.json"
        policy = run_command(command_from(program, ["policy", "check", str(policy_file)]))
        if policy.returncode:
            message = "policy check failed: " + output(policy)
            failure_reported = True
            notice("T3 JOB FAILED", message)
            raise RuntimeError(message)
        notice("T3", "policy check: " + output(policy))
        install_policy(root)
        shown = run_command(command_from(program, ["policy", "show"]))
        if shown.returncode:
            message = "policy show failed: " + output(shown)
            failure_reported = True
            notice("T3 JOB FAILED", message)
            raise RuntimeError(message)
        notice("T3 policy", output(shown))
    env = os.environ.copy()
    env.update({"T3CODE_TELEMETRY_ENABLED": "false", "DO_NOT_TRACK": "1",
                "T3CODE_NO_BROWSER": "true", "NO_COLOR": "1"})
    work = temp / "empty-work"
    work.mkdir(exist_ok=True)
    log_path = home / "server.log"
    log = log_path.open("w", encoding="utf-8")
    server = None
    failure_reported = False
    last_show = ""
    last_status = ""
    try:
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        start_new_session = os.name != "nt"
        server = subprocess.Popen(command_from(program, ["serve", "--host", "127.0.0.1", "--port", "3773",
                                                          "--base-dir", str(home), "--no-browser"]),
                                  cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT,
                                  creationflags=flags, start_new_session=start_new_session)
        ready = time.monotonic() + 150
        while time.monotonic() < ready:
            list_args = ["workflow", "list", "--base-dir", str(home), "--json"]
            result = run_command(command_from(program, list_args), cwd=work, env=env)
            if result.returncode == 0:
                break
            time.sleep(2)
        else:
            raise RuntimeError("T3 server did not become ready")
        lists_file = root / "frozen-2" / "mischief.json"
        mischief_all = gh.read_json_strict(lists_file.read_bytes())
        mischief = mischief_all.get(list_name, []) if who == "A" else []
        payload = {"list": list_name, "who": who, "jobs": info.get("jobs", []),
                   "builds": lists.get("builds_per_job", 2),
                   "mischief": json.dumps(mischief, separators=(",", ":"))}
        start_args = ["workflow", "start", "chain", "--base-dir", str(home), "--input"]
        start_args += [json.dumps(payload, separators=(",", ":")), "--key"]
        start_args += [f"{launch}-{list_name}-{who}", "--json"]
        start_deadline = time.monotonic() + 60
        started = None
        last_start = ""
        while time.monotonic() < start_deadline:
            result = run_command(command_from(program, start_args), cwd=work, env=env)
            last_start = output(result)
            if result.returncode == 0:
                try:
                    started = json.loads(result.stdout)
                    if run_id(started) is not None:
                        break
                except json.JSONDecodeError:
                    pass
            retryable = "registered" in last_start.lower() or "defines no workflows" in last_start.lower()
            if not retryable:
                break
            time.sleep(2)
        identifier = run_id(started) if started else None
        if identifier is None:
            raise RuntimeError("workflow start returned no run id: " + last_start)
        notice("T3", "run status: started " + str(identifier))
        follow_seconds = float(os.environ.get("FOLLOW_SECONDS", "10"))
        started_at = time.monotonic()
        last_record = started_at - 30
        next_show = started_at
        record_end_deadline = None
        show_failures = 0
        paused_seconds = float(os.environ.get("PAUSED_SECONDS", "90"))
        record_grace_seconds = float(os.environ.get("RECORD_GRACE_SECONDS", "30"))
        random_seconds = random_kill_delay(info, who)
        random_at = None if random_seconds is None else (
            started_at + random_seconds * float(os.environ.get("KILL_SCALE", "1")))
        paused_since = None
        status_end_deadline = None
        while time.monotonic() - started_at < 80 * 60:
            now = time.monotonic()
            if server.poll() is not None:
                dead_t3(server, "server process ended")
                return 0
            if (home / "KILL-ME").exists():
                kill_process(server)
                notice("T3", "KILL-ME handled at " + str(time.time()))
                return 0
            record_checked = False
            if now >= next_show:
                result = run_command(command_from(program, ["workflow", "show", str(identifier),
                                                             "--base-dir", str(home), "--json"]),
                                     cwd=work, env=env)
                last_show = output(result)
                next_show = now + follow_seconds
                if result.returncode:
                    show_failures += 1
                    paused_since = None
                else:
                    try:
                        value = json.loads(result.stdout)
                        status = run_status(value)
                        last_status = str(status)
                        show_failures = 0
                        if status == "paused":
                            if paused_since is None:
                                paused_since = now
                        else:
                            paused_since = None
                        if status in ENDED and status_end_deadline is None:
                            record_checked = True
                            last_record = now
                            if gate_dead_notice(root, launch, list_name):
                                return 0
                            if record_ended(root, launch, list_name):
                                random_at = None
                                if (home / "HUNG").exists():
                                    break
                                if record_end_deadline is None:
                                    record_end_deadline = now + 60
                                status_end_deadline = None
                            else:
                                status_end_deadline = now + record_grace_seconds
                        elif status not in ENDED:
                            status_end_deadline = None
                    except json.JSONDecodeError:
                        show_failures += 1
                        paused_since = None
            if show_failures >= 3:
                dead_t3(server, "workflow show failed three times in a row")
                return 0
            if paused_since is not None and now - paused_since >= paused_seconds:
                dead_t3(server, "run stayed paused for {} seconds".format(paused_seconds))
                return 0
            record_interval = 1 if status_end_deadline is not None else 30
            if not record_checked and now - last_record >= record_interval:
                last_record = now
                record_checked = True
                if gate_dead_notice(root, launch, list_name):
                    return 0
                if record_ended(root, launch, list_name):
                    random_at = None
                    if (home / "HUNG").exists():
                        break
                    if record_end_deadline is None:
                        record_end_deadline = now + 60
                    status_end_deadline = None
            if status_end_deadline is not None and now >= status_end_deadline:
                if not record_checked:
                    last_record = now
                    record_checked = True
                    if gate_dead_notice(root, launch, list_name):
                        return 0
                    if record_ended(root, launch, list_name):
                        random_at = None
                        if (home / "HUNG").exists():
                            break
                        if record_end_deadline is None:
                            record_end_deadline = now + 60
                        status_end_deadline = None
                if status_end_deadline is not None:
                    dead_t3(server, "run ended before the record ended")
                    return 0
            if random_at is not None and now >= random_at:
                if gate_dead_notice(root, launch, list_name):
                    return 0
                if record_ended(root, launch, list_name):
                    random_at = None
                    last_record = now
                    if (home / "HUNG").exists():
                        break
                    if record_end_deadline is None:
                        record_end_deadline = now + 60
                    status_end_deadline = None
                else:
                    kill_process(server)
                    notice("T3 KILLED AT RANDOM",
                           "seconds={}; status={}".format(random_seconds, last_status or "unknown"))
                    return 0
            if record_end_deadline is not None and now >= record_end_deadline:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("T3 follow limit reached")
        decisions = home / "decisions.log"
        if decisions.exists():
            notice("T3 decisions", decisions.read_text(encoding="utf-8").strip())
        notice("T3 final", f"status={last_status}; show={last_show}")
    except Exception as error:
        failure_reported = True
        tail = log_path.read_text(encoding="utf-8", errors="replace")[-3000:] if log_path.exists() else ""
        notice("T3 JOB FAILED", str(error) + " | server log: " + tail)
    finally:
        if server is not None and server.poll() is None:
            kill_process(server)
        log.close()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        if not failure_reported:
            notice("T3 JOB FAILED", str(error))
        raise SystemExit(0)
