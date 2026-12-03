"""macOS code paths, exercised on any OS by faking the platform (no real process is signalled)."""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from qtrader import app as A  # noqa: E402
from qtrader import config  # noqa: E402


def test_default_state_dir_per_platform(monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\x\AppData\Local")
    assert config.default_state_dir() == os.path.join(r"C:\Users\x\AppData\Local", "USAutoTrader", "state")
    monkeypatch.delenv("LOCALAPPDATA")
    monkeypatch.setattr(sys, "platform", "darwin")
    assert config.default_state_dir().endswith(
        os.path.join("Library", "Application Support", "USAutoTrader", "state"))
    monkeypatch.setattr(sys, "platform", "linux")
    assert config.default_state_dir() == "state"


def test_process_running_posix(monkeypatch):
    monkeypatch.setattr(A, "WINDOWS", False)
    calls = []

    def fake_kill(pid, sig):
        calls.append((pid, sig))
        if pid == 2:
            raise ProcessLookupError
        if pid == 3:
            raise PermissionError

    monkeypatch.setattr(A.os, "kill", fake_kill)
    assert A.process_running(1) is True          # exists
    assert A.process_running(2) is False         # gone
    assert A.process_running(3) is True          # exists, other user
    assert A.process_running(None) is False and A.process_running("x") is False
    assert all(sig == 0 for _, sig in calls)     # only ever the harmless "does it exist" probe


def test_keep_awake_macos_uses_caffeinate(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(A, "_caffeinate", None)
    started = []

    class P:
        def __init__(self, cmd):
            started.append(cmd)
            self.done = None

        def poll(self):
            return self.done

        def terminate(self):
            self.done = 0

    monkeypatch.setattr(subprocess, "Popen", P)
    assert A.keep_awake(True) is True
    assert started == [["caffeinate", "-i", "-w", str(os.getpid())]]
    assert A.keep_awake(True) is True and len(started) == 1     # already running: not started twice
    p = A._caffeinate
    assert A.keep_awake(False) is False and p.done == 0 and A._caffeinate is None


def test_start_command_has_unix_line_endings():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "start.command"), "rb") as f:
        data = f.read()
    assert data.startswith(b"#!/bin/bash\n") and b"\r" not in data
