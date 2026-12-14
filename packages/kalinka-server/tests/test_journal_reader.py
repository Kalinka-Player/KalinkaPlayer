"""The journal reader answers one narrow question and nothing else.

It runs with the right to read the whole system journal, so what it accepts
is the security boundary: a known source and a time range, never a unit,
path or command of the caller's choosing. A caller that goes away must not
leave journalctl running.
"""

import json
import os
import re
import shlex
import socket
import threading
import time
from pathlib import Path

import pytest

from kalinka_server import journal_reader
from kalinka_server.journal_reader import (
    SOURCE_UNITS,
    BadRequest,
    journalctl_argv,
    parse_request,
    serve,
)

REPO = Path(__file__).resolve().parents[3]

RECORD = {
    "__REALTIME_TIMESTAMP": "1700000100000000",
    "MESSAGE": "hello",
    "_SYSTEMD_UNIT": "kalinka.service",
    "PRIORITY": "6",
}


@pytest.mark.parametrize(
    "line",
    [
        b"not json\n",
        b"[]\n",
        b'{"source": "server", "since": 1}\n',
        b'{"source": "server", "since": 1, "until": 2, "unit": "sshd.service"}\n',
        b'{"source": "sshd", "since": 1, "until": 2}\n',
        b'{"source": "server", "since": "1", "until": 2}\n',
        b'{"source": "server", "since": 1.5, "until": 2}\n',
        b'{"source": "server", "since": true, "until": 2}\n',
        b'{"source": "server", "since": -1, "until": 2}\n',
        b'{"source": "server", "since": 3, "until": 2}\n',
    ],
)
def test_anything_but_a_known_source_and_a_range_is_refused(line):
    with pytest.raises(BadRequest):
        parse_request(line)


@pytest.mark.parametrize("source", ["server", "local_renderer", "supervisor"])
def test_a_valid_request_is_understood(source):
    line = json.dumps({"source": source, "since": 5, "until": 9}).encode() + b"\n"

    assert parse_request(line) == (source, 5, 9)


def test_the_command_names_only_the_source_s_own_units_across_every_boot():
    argv = journalctl_argv("server", 100, 200)

    assert argv[0] == "journalctl"
    assert [a for a in argv if a.startswith("--unit=")] == [
        "--unit=kalinka.service",
        "--unit=kalinka-upgrade.service",
        "--unit=kalinka-restart.service",
        "--unit=kalinka-plugins.service",
        "--unit=kalinka-mounts.service",
        "--unit=kalinka-media-mount@*.service",
        "--unit=kalinka-server-id.service",
    ]
    assert "--since=@100" in argv and "--until=@200" in argv
    assert "--reverse" in argv and "--output=json" in argv
    assert not any(a in ("-b", "--boot") or a.startswith("--boot=") for a in argv)
    assert not any(a.startswith(("--directory", "--file", "--root", "-D")) for a in argv)


def test_every_service_the_server_package_ships_is_in_its_source():
    """A helper's failure is told only in its own journal: a plugin that
    would not install, a share the mount helper was refused."""
    shipped = {
        unit.name.replace("@.", "@*.")
        for unit in (REPO / "packages/kalinka-server/scripts").glob("*.service")
    }

    # The reader's own records are about making an export, not what it is for.
    assert shipped - set(SOURCE_UNITS["server"]) == {"kalinka-journal-reader@*.service"}
    assert set(SOURCE_UNITS["server"]) <= shipped


def _units_in_command(command: str) -> set[str]:
    words = shlex.split(command.replace("\\\n", " "))
    return {
        unit if "." in unit else f"{unit}.service"
        for flag, unit in zip(words, words[1:])
        if flag == "-u"
    }


@pytest.mark.parametrize(
    "source, command",
    [
        ("server", r"(sudo journalctl -u kalinka (?:[^\n]*\\\n)*[^\n]*> kalinka\.log)"),
        ("local_renderer", r"For a renderer, use `([^`]*)`"),
    ],
    ids=["server", "renderer"],
)
def test_the_install_guide_saves_the_logs_of_the_same_units(source, command):
    """When the server will not start, the guide's journalctl stands in for
    the export, so it reads what the export would."""
    guide = (REPO / "docs/installation.md").read_text()
    match = re.search(command, guide)
    assert match, f"no journalctl command for the {source} in the guide"

    shown = _units_in_command(match.group(1))

    assert shown == set(SOURCE_UNITS[source])


@pytest.fixture
def fake_journalctl(tmp_path, monkeypatch):
    """A journalctl on PATH that logs its arguments and prints $RECORDS."""
    binv = tmp_path / "bin"
    binv.mkdir()
    records = tmp_path / "records.jsonl"
    records.write_text("")
    script = binv / "journalctl"
    script.write_text(
        "#!/bin/bash\n"
        f'echo "$@" >> "{tmp_path}/args.log"\n'
        'case " $* " in\n'
        '  *" --reverse "*)\n'
        f'    cat "{records}"\n'
        f'    if [ -f "{tmp_path}/hang" ]; then echo $$ > "{tmp_path}/pid"; exec sleep 30; fi\n'
        f'    [ -f "{tmp_path}/fail" ] && exit 1\n'
        "    exit 0;;\n"
        "  *) echo '{\"__REALTIME_TIMESTAMP\":\"1690000000000000\"}';;\n"
        "esac\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binv}:{os.environ['PATH']}")
    monkeypatch.setattr(journal_reader, "can_read_journal", lambda: True)
    return tmp_path


def _ask(request: bytes, timeout=10.0):
    """Run the reader on one end of a socket pair; return the other end and
    the thread serving it."""
    ours, theirs = socket.socketpair()
    ours.settimeout(timeout)
    conn_in = theirs.makefile("rb")
    conn_out = theirs.makefile("wb")
    result = {}

    def run():
        result["code"] = serve(conn_in, conn_out)
        conn_in.close()
        conn_out.close()
        theirs.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    ours.sendall(request)
    return ours, thread, result


def _answer(ours):
    return [json.loads(line) for line in ours.makefile("rb")]


def test_records_stream_back_then_an_ok_trailer_with_the_journal_start(fake_journalctl):
    (fake_journalctl / "records.jsonl").write_text(json.dumps(RECORD) + "\n")

    ours, thread, _ = _ask(b'{"source": "server", "since": 1, "until": 2}\n')
    lines = _answer(ours)
    thread.join(5)

    assert lines == [RECORD, {"status": "ok", "journal_start": 1690000000.0}]


def test_a_failing_journalctl_is_reported_as_unreadable(fake_journalctl):
    (fake_journalctl / "fail").touch()

    ours, thread, _ = _ask(b'{"source": "server", "since": 1, "until": 2}\n')

    assert _answer(ours) == [{"status": "error", "code": "journal_unreadable"}]


def test_a_reader_without_journal_access_says_so_instead_of_answering_empty(
    fake_journalctl, monkeypatch
):
    monkeypatch.setattr(journal_reader, "can_read_journal", lambda: False)

    ours, thread, _ = _ask(b'{"source": "server", "since": 1, "until": 2}\n')

    assert _answer(ours) == [{"status": "error", "code": "journal_unreadable"}]
    assert not (fake_journalctl / "args.log").exists()


def test_a_bad_request_runs_nothing(fake_journalctl):
    ours, thread, result = _ask(b'{"source": "sshd", "since": 1, "until": 2}\n')

    assert _answer(ours) == [{"status": "error", "code": "bad_request"}]
    thread.join(5)
    assert result["code"] != 0
    assert not (fake_journalctl / "args.log").exists()


def test_an_overlong_request_is_refused(fake_journalctl):
    ours, thread, _ = _ask(b"{" + b" " * 4096 + b"}\n")

    assert _answer(ours) == [{"status": "error", "code": "bad_request"}]


def test_journalctl_is_killed_and_reaped_when_the_caller_hangs_up(fake_journalctl):
    (fake_journalctl / "hang").touch()
    ours, thread, _ = _ask(b'{"source": "server", "since": 1, "until": 2}\n')
    pid_file = fake_journalctl / "pid"
    deadline = time.monotonic() + 5
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    pid = int(pid_file.read_text())

    ours.close()
    thread.join(5)

    assert not thread.is_alive()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
