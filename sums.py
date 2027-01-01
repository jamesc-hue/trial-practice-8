"""Create the launch fingerprint file."""

import hashlib
import subprocess
import sys
from pathlib import Path


EXCLUDED = {"SHA256SUMS", "launch.json"}


def tracked(folder):
    result = subprocess.run(["git", "ls-files", "-z"], cwd=folder, capture_output=True,
                            check=False)
    if result.returncode == 0:
        names = result.stdout.decode("utf-8", "strict").split("\0")
        return [Path(name) for name in names if name]
    names = []
    for path in Path(folder).rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(folder)
        if ".git" in relative.parts or "__pycache__" in relative.parts:
            continue
        names.append(relative)
    return names


def covered(folder):
    result = []
    for relative in tracked(folder):
        if relative.as_posix() in EXCLUDED:
            continue
        path = folder / relative
        if path.is_file():
            result.append(relative)
    return sorted(result, key=lambda value: value.as_posix())


def digest(path):
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def write_sums(folder):
    output = folder / "SHA256SUMS"
    lines = [digest(folder / path) + "  " + path.as_posix() for path in covered(folder)]
    output.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def main():
    folder = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).parent.resolve()
    write_sums(folder)


if __name__ == "__main__":
    main()
