#!/usr/bin/env python
"""Install local Git checks. Inspect the index or outgoing commits, never the working copy."""
import json
from pathlib import Path
import subprocess
import sys


TEMPLATE = "agent/config/model.example.json"
PATTERN = r"""(^|[^[:alnum:]])sk-[[:alnum:]_-]{20,}|api[_-]?key["']?[[:space:]]*[:=][[:space:]]*["']?[[:alnum:]_./+-]{24,}"""


def git(*args):
    return subprocess.check_output(["git", *args])


def check(commit=None):
    diff = ["diff", "--cached"] if not commit else ["diff-tree", "-r", "-m", "--root", "--no-commit-id", commit]
    files = git(*diff, "--no-renames", "--name-only", "--diff-filter=ACMT", "-z").split(b"\0")
    names = [f.decode("utf-8", "surrogateescape") for f in files if f]
    for name in names:
        path = Path(name.lower())
        if path.name == ".env" or path.name.endswith(".local.json") or path.as_posix() == "agent/config/kubeconfig.yaml":
            sys.exit("Blocked local configuration file. Keep it outside Git.")
        if path.as_posix() == TEMPLATE:
            try:
                data = json.loads(git("show", (commit or "") + ":" + name))
                if not isinstance(data, dict) or data.get("api_key") != "":
                    sys.exit("Blocked: model.example.json must have an empty api_key.")
            except ValueError:
                sys.exit("Blocked: invalid model.example.json.")
    # Only ask Git for a match status. Never log a credential or its surrounding text.
    for start in range(0, len(names), 64):
        result = subprocess.run(["git", "--literal-pathspecs", "grep", "-aiqE", "-e", PATTERN,
                                 commit or "--cached", "--", *names[start:start + 64]])
        if result.returncode == 0:
            sys.exit("Blocked possible API key in " + (commit or "staged files") + ". Remove it before publishing.")
        if result.returncode != 1:
            sys.exit("API key check failed. Git operation stopped.")


def check_push(remote):
    for line in sys.stdin:
        _, tip, _, old = line.split()
        if not tip.strip("0"):
            continue
        # Check intermediate commits too, even when a later change removes the key.
        exclude = ["^" + old] if old.strip("0") else ["--not", "--remotes=" + remote]
        for rev in git("rev-list", tip, *exclude).splitlines():
            check(rev.decode("ascii"))


def install():
    hooks = Path(git("rev-parse", "--git-path", "hooks").decode().strip())
    hooks.mkdir(exist_ok=True)
    targets = [hooks / hook for hook in ("pre-commit", "pre-push")]
    content = Path(__file__).read_bytes().replace(b"\r\n", b"\n")
    if any(p.is_symlink() or (p.exists() and p.read_bytes() != content) for p in targets):
        sys.exit("Existing Git hook found. No changes made.")
    for target in targets:
        if not target.exists():
            with target.open("xb") as f:
                f.write(content)
        target.chmod(0o755)


if __name__ == "__main__":
    name = Path(__file__).name
    if name == "pre-commit":
        check()
    elif name == "pre-push":
        check_push(sys.argv[1])
    elif sys.argv[1:] == ["--install"]:
        install()
    else:
        sys.exit("Run python scripts/guard-api-keys.py --install from the repository root.")
