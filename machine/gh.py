"""Small GitHub and git helpers shared by the machine programs."""

import base64
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile


_remaining = None
_git_home = None


def _token():
    return os.environ.get("GH_TOKEN", "")


def _api_url(path):
    if path.startswith("http://") or path.startswith("https://"):
        return path
    base = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    return base + "/" + path.lstrip("/")


def _headers(etag=None, auth=True):
    result = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "rehearsal",
        "X-GitHub-Api-Version": "2026-03-10",
    }
    if auth and _token():
        result["Authorization"] = "Bearer " + _token()
    if etag:
        result["If-None-Match"] = etag
    return result


def _response(request):
    global _remaining
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            headers = dict(response.headers.items())
            body = response.read()
            status = response.status
    except urllib.error.HTTPError as error:
        headers = dict(error.headers.items())
        body = error.read()
        status = error.code
    value = headers.get("X-RateLimit-Remaining")
    try:
        value = int(value) if value is not None else None
    except ValueError:
        value = None
    if value is not None and (_remaining is None or value < _remaining):
        _remaining = value
    return status, headers, body


def api(method, path_or_url, body=None, etag=None):
    data = None
    headers = _headers(etag)
    if body is not None:
        data = json.dumps(body, separators=(",", ":")).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(_api_url(path_or_url), data=data, headers=headers,
                                     method=method.upper())
    return _response(request)


def get(path, etag=None):
    last = None
    for attempt in range(4):
        try:
            result = api("GET", path, etag=etag)
            if result[0] not in (429,) and not 500 <= result[0] <= 599:
                return result
            last = result
        except (OSError, urllib.error.URLError) as error:
            last = error
        if attempt < 3:
            time.sleep(0.25 * (2 ** attempt))
    if isinstance(last, tuple):
        return last
    raise last


def remaining():
    return _remaining


def download(url):
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, response, code, msg, headers, new_url):
            return None

    original_host = urllib.parse.urlsplit(url).netloc.lower()
    current = url
    opener = urllib.request.build_opener(NoRedirect)
    for _ in range(8):
        host = urllib.parse.urlsplit(current).netloc.lower()
        request = urllib.request.Request(current, headers=_headers(auth=host == original_host))
        try:
            with opener.open(request, timeout=30) as response:
                status = response.status
                location = response.headers.get("Location")
                if 300 <= status < 400 and location:
                    current = urllib.parse.urljoin(current, location)
                    continue
                if status < 200 or status >= 300:
                    raise urllib.error.HTTPError(current, status, "download failed", response.headers,
                                                 None)
                return response.read()
        except urllib.error.HTTPError as error:
            if 300 <= error.code < 400 and error.headers.get("Location"):
                current = urllib.parse.urljoin(current, error.headers["Location"])
                continue
            raise
    raise OSError("too many download redirects")


def _remote():
    remote = os.environ.get("REMOTE_URL")
    if remote:
        return remote
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    repository = os.environ.get("GITHUB_REPOSITORY", "").strip("/")
    return server + "/" + repository + ".git"


def _git_env():
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    for key in ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"):
        env.pop(key, None)
    token = _token()
    if token and _remote().lower().startswith("https://"):
        value = "basic " + base64.b64encode(("x-access-token:" + token).encode()).decode()
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.extraheader"
        env["GIT_CONFIG_VALUE_0"] = "AUTHORIZATION: " + value
    return env


def git(args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), env=_git_env(), capture_output=True,
                          text=True, encoding="utf-8", errors="replace", check=False)


def _reader_repo():
    global _git_home
    if _git_home is None:
        _git_home = tempfile.mkdtemp(prefix="record-reader-")
        result = git(["init", "--bare", _git_home], _git_home)
        if result.returncode:
            raise RuntimeError(result.stderr)
    return _git_home


def read_branch(branch, names):
    repo = _reader_repo()
    ref = "refs/heads/" + branch
    fetched = git(["fetch", "--depth", "1", _remote(), ref], repo)
    if fetched.returncode:
        return None
    output = {}
    for name in names:
        shown = git(["show", "FETCH_HEAD:" + name], repo)
        if shown.returncode == 0:
            output[name] = shown.stdout.encode("utf-8")
    return output


def read_json_strict(text):
    if isinstance(text, bytes):
        text = text.decode("utf-8", "strict")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def constant(value):
        raise ValueError("non-finite JSON number")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)


def read_zip(raw, member, limit):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        names = archive.namelist()
        if names != [member]:
            raise ValueError("unexpected zip members")
        info = archive.getinfo(member)
        if info.file_size > limit:
            raise ValueError("zip member is too large")
        data = archive.read(member)
        if len(data) > limit:
            raise ValueError("zip member is too large")
        return data


def notice(title, text):
    title = str(title).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    title = title.replace(":", "%3A").replace(",", "%2C")
    body = str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    prefix = "::notice title=" + title + "::"
    marker = "%0A[cut]"
    limit = 3300
    encoded = (prefix + body).encode("utf-8")
    cut = len(encoded) > limit
    if cut:
        available = limit - len((prefix + marker).encode("utf-8"))
        body = body.encode("utf-8")[:max(0, available)].decode("utf-8", "ignore") + marker
    line = prefix + body
    print(line.encode("utf-8")[:limit].decode("utf-8", "ignore"))


def cleanup():
    if _git_home:
        shutil.rmtree(_git_home, ignore_errors=True)
