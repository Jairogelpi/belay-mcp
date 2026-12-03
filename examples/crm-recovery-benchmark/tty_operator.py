"""Answer the local ChronoMCP approval prompt through a controlling terminal."""

from __future__ import annotations

import errno
import fcntl
import os
import pty
import select
import subprocess
import sys
import termios

PROMPT = b"Approve? [y/N] "


def run(answer: str, command: list[str]) -> int:
    master, slave = pty.openpty()

    def attach_terminal() -> None:
        os.setsid()
        fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

    try:
        proc = subprocess.Popen(command, pass_fds=(slave,), preexec_fn=attach_terminal)
    finally:
        os.close(slave)
    try:
        pending = b""
        while proc.poll() is None:
            if not select.select([master], [], [], 0.1)[0]:
                continue
            try:
                chunk = os.read(master, 8192)
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                break
            if not chunk:
                break
            sys.stderr.buffer.write(chunk)
            sys.stderr.buffer.flush()
            pending += chunk
            if PROMPT in pending:
                os.write(master, (answer + "\n").encode())
                pending = b""
            else:
                pending = pending[-len(PROMPT) :]
        return proc.wait(timeout=10)
    finally:
        os.close(master)
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)


if __name__ == "__main__":
    choice, *argv = sys.argv[1:]
    if choice not in {"y", "n"} or not argv:
        raise SystemExit("usage: tty_operator.py y|n command [args ...]")
    raise SystemExit(run(choice, argv))
