"""Validate a launch checkout before any workflow fan-out."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

import gh


PROJECT = Path(__file__).resolve().parents[1]


def launch_value():
    path = PROJECT / "launch.json"
    value = gh.read_json_strict(path.read_bytes())
    if set(value) != {"id", "phase"}:
        raise ValueError("launch.json keys")
    if not isinstance(value["id"], str) or not re.fullmatch(r"[sp][1-9]", value["id"]):
        raise ValueError("launch id")
    expected = "start-up" if value["id"].startswith("s") else "official"
    if value["phase"] != expected:
        raise ValueError("launch phase")
    return value


def tracked_files():
    result = subprocess.run(["git", "ls-files", "-z"], cwd=PROJECT, capture_output=True, check=False)
    if result.returncode == 0:
        names = result.stdout.decode("utf-8", "strict").split("\0")
        return [Path(name) for name in names if name]
    names = []
    for path in PROJECT.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(PROJECT)
        if ".git" in relative.parts or "__pycache__" in relative.parts:
            continue
        names.append(relative)
    return names


def coverage():
    result = []
    for relative in tracked_files():
        if relative.as_posix() in {"SHA256SUMS", "launch.json"}:
            continue
        path = PROJECT / relative
        if not path.is_file():
            raise ValueError("missing tracked file: " + relative.as_posix())
        result.append(relative)
    return sorted(result, key=lambda item: item.as_posix())


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def verify_sums():
    sums_path = PROJECT / "SHA256SUMS"
    expected = {}
    with sums_path.open("r", encoding="utf-8", newline="") as stream:
        lines = stream.read().splitlines()
    for line in lines:
        parts = line.split("  ", 1)
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            raise ValueError("invalid SHA256SUMS line")
        if parts[1] in expected:
            raise ValueError("duplicate SHA256SUMS path")
        expected[parts[1]] = parts[0]
    actual = {path.as_posix(): digest(PROJECT / path) for path in coverage()}
    if expected != actual:
        raise ValueError("SHA256SUMS does not cover the checkout exactly")
    return hashlib.sha256(sums_path.read_bytes()).hexdigest()


def remote_branch_exists(prefix):
    remote = os.environ.get("REMOTE_URL")
    if not remote:
        remote = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
        remote += "/" + os.environ.get("GITHUB_REPOSITORY", "").strip("/") + ".git"
    result = gh.git(["ls-remote", "--heads", remote, "refs/heads/" + prefix + "*"], PROJECT)
    return result.returncode == 0 and bool(result.stdout.strip())


def output(values):
    target = os.environ.get("GITHUB_OUTPUT")
    if not target:
        return
    with open(target, "a", encoding="utf-8", newline="\n") as stream:
        for key, value in values.items():
            stream.write("{}={}\n".format(key, str(value).lower() if isinstance(value, bool) else value))


def main():
    title = "launch check"
    values = {"id": "", "phase": "", "go": False, "fingerprint": ""}
    try:
        if os.environ.get("GITHUB_RUN_ATTEMPT", "1") != "1":
            raise ValueError("workflow run attempt is not 1")
        launch = launch_value()
        values.update(launch)
        if launch["phase"] == "start-up":
            title = "START-UP ONLY, NOT A RESULT | launch check"
        if (PROJECT / "STOP").exists():
            raise ValueError("STOP exists")
        values["fingerprint"] = verify_sums()
        if remote_branch_exists("record/{}/".format(launch["id"])):
            raise ValueError("record branch already exists")
        values["go"] = True
        gh.notice(title, "launch {} phase {} fingerprint {}".format(launch["id"], launch["phase"],
                                                                      values["fingerprint"]))
    except Exception as error:
        gh.notice(title, str(error))
    output(values)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        gh.notice("START-UP ONLY, NOT A RESULT | launch check", str(error))
        raise SystemExit(0)
