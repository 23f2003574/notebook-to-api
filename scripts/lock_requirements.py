"""Regenerate or check the hash-locked dependency files.

    python scripts/lock_requirements.py            regenerate requirements.lock and requirements-dev.lock
    python scripts/lock_requirements.py --check    verify the locks are fresh (offline; used by CI)

Regeneration needs pip-tools (`pip install pip-tools`) and network access. Resolve with Python 3.11, the lowest
supported interpreter, so conditional dependencies are all captured; other versions only change the `# via`
comments. Versions never move beyond constraints.txt, and every entry carries its sha256 hashes.
Check mode compares the lock files with requirements*.txt and constraints.txt without resolving anything."""
import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGETS = (("requirements.txt", "requirements.lock"), ("requirements-dev.txt", "requirements-dev.lock"))
ENTRY = re.compile(r"^([A-Za-z0-9_.-]+)==([^\s;]+)")
HASH = re.compile(r"--hash=sha256:([0-9a-f]{64})")


def normalise(name):
    return name.lower().replace("_", "-")


def parse_lock(text):
    """{package: (version, [hashes])}"""
    out, current = {}, None
    for line in text.splitlines():
        match = ENTRY.match(line)
        if match:
            current = normalise(match.group(1))
            out[current] = (match.group(2), [])
        elif current and HASH.search(line):
            out[current][1].append(HASH.search(line).group(1))
    return out


def input_names(text):
    return {normalise(re.split(r"[=<>\[; ]", line.strip())[0]) for line in text.splitlines()
            if line.strip() and not line.startswith(("#", "-"))}


def constraint_pins(text):
    return {normalise(m.group(1)): m.group(2) for m in map(ENTRY.match, text.splitlines()) if m}


def check(root=ROOT):
    """A list of human-readable problems; empty when both locks are fresh."""
    root = Path(root)
    problems, locks = [], {}
    for source, lock in TARGETS:
        path = root / lock
        if not path.is_file():
            problems.append(f"{lock} is missing")
            continue
        locks[lock] = parse_lock(path.read_text())
        entries = locks[lock]
        if not entries:
            problems.append(f"{lock} has no pinned entries")
        problems += [f"{lock}: {name} has no hashes" for name, (_, hashes) in entries.items() if not hashes]
        missing = input_names((root / source).read_text()) - {"r", "c"} - set(entries)
        problems += [f"{lock}: {name} is required by {source} but not locked" for name in sorted(missing - {"requirements.txt"})]
    runtime, dev = locks.get("requirements.lock", {}), locks.get("requirements-dev.lock", {})
    problems += [f"requirements-dev.lock lacks {name}, which requirements.lock pins" for name in sorted(set(runtime) - set(dev))]
    pins = constraint_pins((root / "constraints.txt").read_text())
    for lock, entries in locks.items():
        for name, version in pins.items():
            if name in entries and entries[name][0] != version:
                problems.append(f"{lock}: {name} is {entries[name][0]} but constraints.txt pins {version}")
    return problems


def compile_command(source, lock):
    return [sys.executable, "-m", "piptools", "compile", "--quiet", "--generate-hashes", "--no-header", "--strip-extras",
            "-c", "constraints.txt", "-o", lock, source]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog=__doc__.split("\n\n", 1)[1])
    parser.add_argument("--check", action="store_true", help="only verify freshness, offline")
    args = parser.parse_args(argv)
    if not args.check:
        for source, lock in TARGETS:
            if subprocess.run(compile_command(source, lock), cwd=ROOT).returncode:
                print(f"could not regenerate {lock}: install pip-tools and check network access")
                return 2
    problems = check()
    for problem in problems:
        print("lock problem:", problem)
    if problems:
        print("run `python scripts/lock_requirements.py` (Python 3.11) and commit the result")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
