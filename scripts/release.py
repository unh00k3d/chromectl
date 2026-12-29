#!/usr/bin/env python3
"""Check that a release is complete, and print its notes. Standard library only.

    python scripts/release.py check                         # version and CHANGELOG.md agree
    python scripts/release.py check --tag v1.2.3 --dist dist   # ... and the tag and the built files
    python scripts/release.py notes                         # the changelog section of this version
"""
import argparse
import hashlib
import pathlib
import re
import sys
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent

# What `chromectl-py client install` downloads: build_client.sh writes exactly these.
CLIENTS = ("cx-linux-amd64", "cx-linux-arm64", "cx-darwin-amd64", "cx-darwin-arm64",
           "cx-windows-amd64.exe", "cx-windows-arm64.exe")


def version(root=ROOT):
    text = (root / "chromectl" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'^__version__ = "(\d+\.\d+\.\d+)"', text, re.M)
    if not m:
        raise SystemExit('chromectl/__init__.py has no __version__ = "X.Y.Z"')
    return m.group(1)


def _section(root, heading):
    """The body under the line `## heading` (a regex) in CHANGELOG.md, or "" without one."""
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    m = re.search(rf"^## {heading}\s*?\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return m.group(1).strip() if m else ""


def notes(root=ROOT):
    return _section(root, rf"\[{re.escape(version(root))}\] - \d{{4}}-\d\d-\d\d")


def _dist_problems(v, dist):
    found = []
    wheel = dist / f"chromectl-{v}-py3-none-any.whl"
    for f in (wheel, dist / f"chromectl-{v}.tar.gz"):
        if not f.is_file():
            found.append(f"{f.name} is missing from {dist}")
    if wheel.is_file():
        with zipfile.ZipFile(wheel) as z:
            if any(".data/scripts/" in n for n in z.namelist()):
                found.append(f"{wheel.name} holds a native binary, but its name promises any "
                             "platform: build it with CHROMECTL_NO_NATIVE=1")
    manifest = dist / "cx" / "SHA256SUMS"
    lines = manifest.read_text().splitlines() if manifest.is_file() else []
    sums = {name.lstrip("*"): digest for digest, name in (line.split() for line in lines)}
    for name in CLIENTS:
        f = dist / "cx" / name
        if not f.is_file():
            found.append(f"{name} is missing: run build_client.sh")
        elif sums.get(name) != hashlib.sha256(f.read_bytes()).hexdigest():
            found.append(f"{name} does not match SHA256SUMS")
    return found


def problems(root=ROOT, tag=None, dist=None):
    """Everything that stands in the way of releasing this tree, as sentences."""
    found = []
    v = version(root)
    if not notes(root):
        found.append(f"CHANGELOG.md has no '## [{v}] - YYYY-MM-DD' section with notes")
    if tag:
        if tag != f"v{v}":
            found.append(f"the tag is {tag}, but chromectl/__init__.py says {v}")
        if _section(root, r"\[Unreleased\]"):
            found.append(f"CHANGELOG.md still has notes under Unreleased: move them to {v}")
    if dist:
        found += _dist_problems(v, dist)
    return found


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("action", choices=["check", "notes"])
    p.add_argument("--tag", help="the tag being released, e.g. v1.2.3")
    p.add_argument("--dist", type=pathlib.Path, help="directory with the built files")
    a = p.parse_args()
    if a.action == "notes":
        print(notes())
        return
    found = problems(tag=a.tag, dist=a.dist)
    for line in found:
        print(f"error: {line}", file=sys.stderr)
    if found:
        sys.exit(1)
    print(f"chromectl {version()}: ok")


if __name__ == "__main__":
    main()
