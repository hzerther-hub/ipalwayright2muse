# -*- coding: utf-8 -*-
"""Final pre-commit gate: scan the ACTUAL staged git blobs for credentials.

Reads secrets from local private files, then checks every staged blob via
`git show :<path>` so the verdict applies to exactly what will be committed.
"""
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# The panel is a separate project: the muse2api deployment it drives keeps its
# own credentials, and those must never leak into this repo either.
def _muse_dir():
    value = os.environ.get("MUSE2API_DIR", "").strip()
    if not value:
        try:
            with open(os.path.join(ROOT, "panel.env"), encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line.startswith("MUSE2API_DIR="):
                        value = line.split("=", 1)[1].strip().strip("'\"")
                        break
        except OSError:
            pass
    if not value:
        value = os.path.join(os.path.dirname(ROOT), "muse2api")
    return os.path.abspath(value)


MUSE_DIR = _muse_dir()

SECRET_FILES = ["data/chain.env", "data/muse.env", ".env"]
# Same relative names, but inside the muse2api deployment.
MUSE_SECRET_FILES = [os.path.join(MUSE_DIR, ".env"),
                     os.path.join(MUSE_DIR, "data", "muse.env"),
                     os.path.join(MUSE_DIR, "data", "chain.env"),
                     os.path.join(MUSE_DIR, "data", "PROXY-NOTES.md")]
ALLOW = {
    # Publicly routable addresses that appear in documentation are not
    # secrets. Operator-specific ones belong here, not in the source.
}
BENIGN_KEYS = {
    "HOST", "PORT", "CHAIN_LISTEN", "PROTOCOL", "MODE", "UPSTREAM_HOST",
    "UPSTREAM_PORT", "UPSTREAM_USER", "JUMP_URL", "HTTP_PROXY", "HTTPS_PROXY",
    "NO_PROXY", "ALL_PROXY", "MUSE2API_HOST", "MUSE2API_PORT", "LOG_LEVEL",
    "MUSE2API_BASE_URL", "BASE_URL", "CHAIN_LOG",
}
BENIGN_VALUE = re.compile(
    r"^(?:\d{1,5}|localhost|127\.0\.0\.1(?::\d+)?|0\.0\.0\.0(?::\d+)?"
    r"|https?://(?:localhost|127\.0\.0\.1)(?::\d+)?)$"
)


GIT_TIMEOUT = 30


class GitError(RuntimeError):
    """git could not be run or did not answer in time.

    A gate that cannot look at the staged content must NOT report PASS.
    """


def git(*args):
    """Run git, with a hard timeout.

    Every git call needs one: a credential helper waiting for input, or an
    index.lock held by another process, would otherwise wedge the pre-commit
    hook forever with the commit stuck behind it. A timeout is a failure,
    never a pass.
    """
    cmd = ["git", "-C", ROOT] + list(args)
    try:
        out = subprocess.run(
            cmd,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=GIT_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise GitError("git %s timed out after %d seconds"
                       % (" ".join(args), GIT_TIMEOUT))
    except OSError as exc:
        raise GitError("git %s failed to start: %s" % (" ".join(args), exc))
    return out.stdout.decode("utf-8", "replace"), out.returncode


def staged_files():
    """Staged paths, verbatim, that still exist in the index.

    `--name-only` C-quotes anything non-ASCII: a file named 测试.env comes
    back as "\\346\\265\\213\\350\\257\\225.env", which `git show :<path>`
    cannot resolve - the read fails and the file is skipped, so a real
    credential walks straight through the gate. `-z` hands back the raw
    NUL-separated names instead.

    `--name-status` also tells us what happened to each path: a staged
    deletion has no blob to inspect, and a rename names both sides.
    """
    out, rc = git("diff", "--cached", "--name-status", "-z")
    if rc != 0:
        raise GitError("cannot list staged files (git diff --cached exited %d)" % rc)
    tokens = out.split("\0")
    files = []
    index = 0
    while index < len(tokens):
        status = tokens[index]
        index += 1
        if not status:
            continue
        code = status[0]
        if code in ("R", "C"):
            index += 1          # old path of the rename/copy
        path = tokens[index] if index < len(tokens) else ""
        index += 1
        if code == "D":
            continue            # deleted: there is no staged blob to read
        if path:
            files.append(path)
    return files


def _is_placeholder(value):
    """True when a token is a reference to a secret, not the secret itself."""
    v = value.strip()
    if not v:
        return True
    if v.startswith("<") and v.endswith(">"):
        return True
    if re.fullmatch(r"[A-Z][A-Z0-9_]{3,}", v):      # MUSE2API_KEY, CHAIN_SOCKS_HOST
        return True
    if re.fullmatch(r"[\w.-]*(your|my|the)[-_][\w.-]*", v, re.I):
        return True
    if v.startswith(("http://", "https://", "127.0.0.1", "localhost")):
        return True
    return False


def _secret_files():
    """Every file that may hold credentials, not just the fixed list.

    New services bring their own .env, so a fixed path list would miss
    them - a key staged from services/<name>/.env has to be caught too.
    """
    files = list(SECRET_FILES)
    for root, dirs, names in os.walk(ROOT):
        dirs[:] = [d for d in dirs
                   if d not in (".git", "__pycache__", "node_modules", ".pytest_cache")]
        for name in names:
            if name == ".env" or name.endswith(".env"):
                rel = os.path.relpath(os.path.join(root, name), ROOT)
                if rel not in files:
                    files.append(rel)
    return files


def load_secrets():
    secrets = []
    for rel in _secret_files():
        path = os.path.join(ROOT, rel)
        if not os.path.isfile(path):
            continue
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip().upper()
                val = val.strip().strip('"').strip("'")
                if len(val) < 4 or key in BENIGN_KEYS or BENIGN_VALUE.match(val):
                    continue
                secrets.append((rel + ":" + key, val))
    # Credentials living in the muse2api deployment are just as secret.
    for path in MUSE_SECRET_FILES:
        if not os.path.isfile(path):
            continue
        label = os.path.relpath(path, MUSE_DIR)
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                body = fh.read()
        except OSError:
            continue
        for line in body.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip().upper()
            val = val.strip().strip('"').strip("'")
            if len(val) < 4 or key in BENIGN_KEYS or BENIGN_VALUE.match(val):
                continue
            secrets.append((label + ":" + key, val))
        # Free-form notes files hold credentials in two shapes: a markdown
        # table cell with the value in backticks, or a "pass : value" line
        # inside a code block. Only those are credentials - scanning prose
        # would flag product names like "iKuuuVPN" or "muse2api".
        if path.endswith(".md"):
            for line in body.splitlines():
                row = re.match(r"^\|\s*([^|]+?)\s*\|\s*`([^`]+)`\s*\|", line)
                if row and re.search(r"密码|口令|账号|凭证|pass|secret|token|key|user",
                                     row.group(1), re.I):
                    value = row.group(2).strip()
                    # Placeholders are not secrets: "<MUSE2API_KEY>", "MUSE2API_KEY",
                    # "your-api-key" and friends.
                    if not _is_placeholder(value):
                        secrets.append((label + ":credential", value))
                    continue
                pair = re.match(r"^\s*(pass(?:word)?|user(?:name)?|secret|token|api[_ -]?key)"
                                r"\s*[:=]\s*(\S+)\s*$", line, re.I)
                if pair:
                    value = pair.group(2).strip().strip("`")
                    if len(value) >= 6 and not value.startswith("http"):
                        secrets.append((label + ":credential", value))
    return secrets


def main():
    try:
        return _gate()
    except GitError as exc:
        print("\n*** BLOCKED: %s ***" % exc)
        return 1


def _gate():
    files = staged_files()
    secrets = load_secrets()
    print("staged files: %d" % len(files))
    print("secret literals checked: %d" % len(secrets))

    leaks = []
    unreadable = []
    for rel in files:
        blob, rc = git("show", ":" + rel)
        if rc != 0:
            # A blob we cannot read is a blob we cannot clear. Skipping it
            # silently is how a credential in a Chinese-named file got
            # committed while this gate printed PASS.
            unreadable.append(rel)
            continue
        for label, val in secrets:
            if val in ALLOW:
                continue
            if val in blob:
                leaks.append((rel, label, val))

    if leaks:
        print("\n*** BLOCKED: credentials found in staged blobs ***")
        for rel, label, val in leaks:
            m = val[:2] + "*" * max(0, len(val) - 4) + val[-2:] if len(val) > 4 else "*" * len(val)
            print("  %-40s <- %-28s %s" % (rel, label, m))
        return 1

    if unreadable:
        print("\n*** BLOCKED: staged content could not be read ***")
        for rel in unreadable:
            print("  %s" % rel)
        print("  (inspect these staged blobs by hand before committing)")
        return 1

    print("\nPASS: staged blobs contain no credential literals.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
