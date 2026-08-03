"""Bound newline-delimited stdio messages before the MCP SDK decodes them."""

from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path


_READ_JOIN_SECONDS = 1.0


def _forward_lines(
    source,
    destination,
    *,
    max_line_bytes: int,
    violation: threading.Event,
    process: subprocess.Popen[bytes],
) -> None:
    try:
        while not violation.is_set():
            line = source.readline(max_line_bytes + 1)
            if not line:
                break
            if len(line) > max_line_bytes or not line.endswith(b"\n"):
                violation.set()
                _terminate(process)
                return
            destination.write(line)
            destination.flush()
    except (BrokenPipeError, OSError, ValueError):
        return
    finally:
        try:
            destination.close()
        except (BrokenPipeError, OSError, ValueError):
            pass


def _terminate(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    try:
        process.terminate()
    except OSError:
        pass


def _parse_arguments(arguments: list[str]) -> tuple[int, list[str]]:
    if len(arguments) < 4 or arguments[2] != "--":
        raise ValueError("invalid guard arguments")
    try:
        max_line_bytes = int(arguments[1])
    except ValueError as exc:
        raise ValueError("invalid guard limit") from exc
    if max_line_bytes < 1024:
        raise ValueError("invalid guard limit")
    command = arguments[3:]
    if not command or not Path(command[0]).is_absolute():
        raise ValueError("invalid guard command")
    return max_line_bytes, command


def main(arguments: list[str] | None = None) -> int:
    argv = list(sys.argv if arguments is None else arguments)
    try:
        max_line_bytes, command = _parse_arguments(argv)
    except ValueError:
        print("MCP stdio guard configuration is invalid", file=sys.stderr)
        return 2

    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            shell=False,
            start_new_session=False,
        )
    except OSError:
        print("MCP stdio server could not be started", file=sys.stderr)
        return 4
    assert process.stdin is not None
    assert process.stdout is not None

    violation = threading.Event()
    inbound = threading.Thread(
        target=_forward_lines,
        args=(sys.stdin.buffer, process.stdin),
        kwargs={
            "max_line_bytes": max_line_bytes,
            "violation": violation,
            "process": process,
        },
        daemon=True,
        name="mcp-guard-stdin",
    )
    outbound = threading.Thread(
        target=_forward_lines,
        args=(process.stdout, sys.stdout.buffer),
        kwargs={
            "max_line_bytes": max_line_bytes,
            "violation": violation,
            "process": process,
        },
        daemon=True,
        name="mcp-guard-stdout",
    )
    inbound.start()
    outbound.start()

    try:
        return_code = process.wait()
    except KeyboardInterrupt:
        _terminate(process)
        return_code = process.wait()
    outbound.join(_READ_JOIN_SECONDS)
    if violation.is_set():
        print("MCP stdio wire limit exceeded", file=sys.stderr)
        return 3
    return int(return_code or 0)


if __name__ == "__main__":
    raise SystemExit(main())
