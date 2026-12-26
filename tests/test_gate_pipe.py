"""Real overlapped pipe I/O without opening any desktop windows."""

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows named pipes")


def test_round_trip_and_pid_verification(monkeypatch):
    from argus import gate, gate_pipe
    from argus.config import set_profile

    set_profile("work")
    received = []

    def answer(preview):
        received.append(preview)
        return "user"

    pipe = gate_pipe.PipeServer(answer)
    pipe.start()
    try:
        # A same-user pipe owned by this Python process isn't an Argus tray.
        assert gate.request("screenshot").reason == "tray_unavailable"
        assert not received

        # Accept this test process only at the executable/ancestry check. The
        # live GetNamedPipeServerProcessId and user SID checks still run.
        monkeypatch.setattr(gate_pipe, "_is_tray", lambda process: process.pid == os.getpid())
        data = b"redacted pixels" * 70_000  # exceeds both the pipe buffer and I/O chunk
        with ThreadPoolExecutor(max_workers=3) as pool:
            calls = [pool.submit(gate.request, "screenshot", (data,), (str(i),), query=f"Query {i}") for i in range(3)]
            assert all(call.result(5).reason == "user" for call in calls)
        assert {preview.text for preview in received} == {("0",), ("1",), ("2",)}
        assert {preview.query for preview in received} == {"Query 0", "Query 1", "Query 2"}
        assert all(preview.images == (data,) and preview.deadline > time.monotonic() for preview in received)
    finally:
        pipe.close()


@pytest.mark.parametrize("name", ["argus-tray", "argus"])
def test_launchers_ignore_path(name, tmp_path, monkeypatch):
    from argus import gate_pipe

    prefix = tmp_path / "venv"
    scripts = prefix / "Scripts"
    scripts.mkdir(parents=True)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    path_entry = tmp_path / "path-entry"
    path_entry.mkdir()
    for folder in (scripts, runtime, path_entry):
        (folder / f"{name}.exe").touch()
    monkeypatch.setenv("PATH", str(path_entry))
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "executable", str(runtime / "python.exe"))
    assert gate_pipe._launchers(name) == {(scripts / f"{name}.exe").resolve(), (runtime / f"{name}.exe").resolve()}


def _uv_tool_env(tmp_path, monkeypatch, receipt: str | None):
    """A uv tool environment whose launcher copies live in a separate bin folder."""
    from pathlib import Path

    prefix, bin_dir = tmp_path / "tools" / "argus-screens", tmp_path / "bin"
    (prefix / "Scripts").mkdir(parents=True)
    bin_dir.mkdir()
    for folder in (prefix / "Scripts", bin_dir):
        for name in ("argus", "argus-tray"):
            (folder / f"{name}.exe").touch()
    if receipt is not None:
        (prefix / "uv-receipt.toml").write_text(receipt.format(bin=bin_dir.as_posix()), encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "executable", str(prefix / "Scripts" / "python.exe"))
    return Path(prefix), Path(bin_dir)


_RECEIPT = """[tool]
requirements = [{{ name = "argus-screens" }}]
entrypoints = [
    {{ name = "argus", install-path = "{bin}/argus.exe", from = "argus-screens" }},
    {{ name = "argus-tray", install-path = "{bin}/argus-tray.exe", from = "argus-screens" }},
]
"""


@pytest.mark.parametrize("name", ["argus-tray", "argus"])
def test_launchers_include_uv_tool_copies(name, tmp_path, monkeypatch):
    from argus import gate_pipe

    prefix, bin_dir = _uv_tool_env(tmp_path, monkeypatch, _RECEIPT)
    expected = {(prefix / "Scripts" / f"{name}.exe").resolve(), (bin_dir / f"{name}.exe").resolve()}
    assert gate_pipe._launchers(name) == expected


@pytest.mark.parametrize("receipt", [
    None,
    "not toml [",
    "[tool]\n",
    "[tool]\nentrypoints = 3\n",
    '[tool]\nentrypoints = ["argus-tray"]\n',
    '[tool]\nentrypoints = [{{ name = "argus-tray" }}]\n',
    '[tool]\nentrypoints = [{{ name = "argus-tray", install-path = 3 }}]\n',
    '[tool]\nentrypoints = [{{ name = "argus-tray", install-path = "argus-tray.exe" }}]\n',
    '[tool]\nentrypoints = [{{ name = "argus-tray", install-path = "{bin}/argus.exe" }}]\n',
])
def test_unusable_uv_receipt_adds_no_launcher(receipt, tmp_path, monkeypatch):
    from argus import gate_pipe

    prefix, bin_dir = _uv_tool_env(tmp_path, monkeypatch, receipt)
    monkeypatch.chdir(bin_dir)  # a relative install-path must not resolve against the cwd
    assert gate_pipe._launchers("argus-tray") == {(prefix / "Scripts" / "argus-tray.exe").resolve()}


@pytest.mark.parametrize("launcher, extra, trusted", [
    ("argus-tray", [], True),
    ("argus", ["tray"], True),
    ("argus", ["status"], False),
    ("argus-tray", ["extra"], False),
])
def test_tray_started_from_a_uv_tool_copy_is_recognised(launcher, extra, trusted, tmp_path, monkeypatch):
    """The process chain Windows shows for `uv tool install`: launcher copy, then
    the venv's pythonw redirector, then the base interpreter owning the pipe."""
    from argus import gate_pipe

    prefix, bin_dir = _uv_tool_env(tmp_path, monkeypatch, _RECEIPT)
    script = str(bin_dir / f"{launcher}.exe")
    venv_python = prefix / "Scripts" / "pythonw.exe"
    venv_python.touch()

    class Process:
        def __init__(self, exe, args, parent=None):
            self._exe, self._args, self._parent = str(exe), [str(exe), *args], parent

        def exe(self):
            return self._exe

        def cmdline(self):
            return self._args

        def parent(self):
            return self._parent

        def username(self):
            return "me"

    top = Process(script, extra)
    redirector = Process(venv_python, [script, *extra], top)
    assert gate_pipe._is_tray(Process(venv_python, [script, *extra], redirector)) is trusted


def test_no_tray_on_the_current_pipe_name_fails_closed():
    """With nothing listening on this version's pipe name (no tray, or only an
    older tray that listens on its own name), a work-profile request is refused
    as tray_unavailable rather than sent."""
    from argus import gate, gate_pipe
    from argus.config import set_profile

    set_profile("work")
    assert gate_pipe.probe() == "missing"
    assert gate.request("screenshot", (b"pixels",), ("text",)).reason == "tray_unavailable"


def test_tray_rejects_a_request_from_an_older_server():
    """A current tray parses the current request shape and refuses one from an
    older server that sends the shorter (pre-marker) policy stamp."""
    import dataclasses

    from argus import gate, gate_pipe

    good = {f.name: None for f in dataclasses.fields(gate.Preview)}
    good.update(request_id="0" * 32, tool="screenshot", deadline=time.monotonic() + 30,
                stamp=[[0, 0, 0], [0, 0, 0], [0, 0, 0], "work", "a" * 32],
                allow_trust=False, watching=False, windows=None, images=[], text=["t"], query="")
    gate_pipe._parse(dict(good))  # the current shape parses
    old = dict(good, stamp=good["stamp"][:2])
    with pytest.raises(ValueError):
        gate_pipe._parse(old)


def test_probe_reports_whether_a_verified_tray_listens(monkeypatch):
    """`argus status` / `doctor` probe: connects, verifies the server, sends nothing."""
    from argus import gate_pipe

    received = []
    pipe = gate_pipe.PipeServer(lambda preview: received.append(preview) or "user")
    pipe.start()
    try:
        assert gate_pipe.probe() == "unverified"  # this Python process isn't an Argus tray
        monkeypatch.setattr(gate_pipe, "_is_tray", lambda process: process.pid == os.getpid())
        assert gate_pipe.probe() == "verified"
    finally:
        pipe.close()
    assert not received
    assert gate_pipe.probe() == "missing"
