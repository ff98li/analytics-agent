#!/usr/bin/env python3
"""Replace the chain's secrets in every log file before the logs are archived.

Usage: chain-redact-logs.py LOGS_DIR SECRET_FILE [SECRET_FILE ...]

A secret file that is missing, unreadable or holds fewer than 32 characters
is skipped. Every regular file under LOGS_DIR (symbolic links are neither
followed nor rewritten) that holds a secret is rewritten with each secret
replaced by <redacted>, through "<file>.redact-partial" and an atomic
replace that keeps the file's permission bits. A file that cannot be read or
rewritten is counted, never fatal. Prints exactly one line:

    CHAIN8_LOG_REDACTION secrets=<n used> files_changed=<n> unreadable=<n>

and never a secret, a file's content or a traceback. Exits 0, or 2 for bad
arguments.
"""

import os
import stat
import sys

sys.dont_write_bytecode = True

MIN_SECRET_LENGTH = 32
REDACTED = b"<redacted>"
PARTIAL_SUFFIX = ".redact-partial"


def read_secrets(paths):
    secrets = set()
    for path in paths:
        try:
            with open(path, "rb") as handle:
                value = handle.read().decode("utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        if len(value) < MIN_SECRET_LENGTH:
            continue
        secrets.add(value.encode("utf-8"))
    # Longest first, so a secret that holds another is replaced whole.
    return sorted(secrets, key=len, reverse=True)


def read_regular(path):
    """The bytes and permission bits of a regular file, or None."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), stat.S_IMODE(info.st_mode)
    finally:
        os.close(fd)


def rewrite(path, data, mode):
    partial = path + PARTIAL_SUFFIX
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(partial, flags, 0o600)
    try:
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fchmod(fd, mode)
        finally:
            os.close(fd)
        os.replace(partial, path)
    except OSError:
        # Only the partial file this run created is removed.
        try:
            os.unlink(partial)
        except OSError:
            pass
        raise


def redact_tree(logs_dir, secrets):
    changed = 0
    unreadable = 0

    def walk_error(_error):
        nonlocal unreadable
        unreadable += 1

    for directory, _subdirs, names in os.walk(logs_dir, onerror=walk_error, followlinks=False):
        for name in sorted(names):
            path = os.path.join(directory, name)
            try:
                info = os.lstat(path)
            except OSError:
                unreadable += 1
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            try:
                result = read_regular(path)
            except OSError:
                unreadable += 1
                continue
            if result is None:
                continue
            data, mode = result
            if not any(secret in data for secret in secrets):
                continue
            for secret in secrets:
                data = data.replace(secret, REDACTED)
            try:
                rewrite(path, data, mode)
            except OSError:
                unreadable += 1
                continue
            changed += 1
    return changed, unreadable


def main(argv):
    if len(argv) < 3 or not os.path.isdir(argv[1]):
        sys.stderr.write("usage: chain-redact-logs.py LOGS_DIR SECRET_FILE [SECRET_FILE ...]\n")
        return 2
    used = changed = unreadable = 0
    try:
        secrets = read_secrets(argv[2:])
        used = len(secrets)
        if secrets:
            changed, unreadable = redact_tree(argv[1], secrets)
    except Exception:  # never a traceback, which could quote a file's content
        unreadable += 1
    print("CHAIN8_LOG_REDACTION secrets=%d files_changed=%d unreadable=%d" % (used, changed, unreadable))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
