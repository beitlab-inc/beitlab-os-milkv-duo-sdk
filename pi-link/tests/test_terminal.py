"""The Pi's human terminal: the real `beitlab-pi-link --terminal`
against a fake Studio on localhost, with a real host PTY as this test's own user (the passwd
entry comes from a test file: /bin/sh, a home in a temporary folder), and the PTY shell on its own.

Host results only: the privilege drop as root (initgroups, setgid, setuid), systemd's credentials and
the service on Raspberry Pi OS are **not verified on hardware**.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from test_pi_link import LINK, LINK_PATH, ME, SECRET, EnvCase, fake_accounts, listening_sockets

SHELL_ENV = {"TERM", "HOME", "USER", "LOGNAME", "SHELL", "PATH", "LANG"}


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def children(pid: int) -> list[int]:
    out = []
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                stat = Path(f"/proc/{entry}/stat").read_text()
            except OSError:
                continue
            fields = stat.rsplit(")", 1)[1].split()
            if int(fields[1]) == pid and fields[0] != "Z":
                out.append(int(entry))
    return out


def alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def environ(pid: int) -> dict[str, str]:
    raw = Path(f"/proc/{pid}/environ").read_bytes()
    return dict(item.decode().split("=", 1) for item in raw.split(b"\0") if item)


def wait_for(check, timeout=10.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(step)
    return None


class AccountCase(EnvCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.set_env(fake_accounts(self.root))
        (self.root / "terminal-user").write_text(f"{ME}\n")
        self.cfg = LINK.Config()
        self.home = self.root / "home"


class Accounts(AccountCase):
    def test_terminal_account_rules(self):
        self.assertEqual(LINK.terminal_account(self.cfg, ME).pw_dir, str(self.home))
        no_shell = "no login shell"
        for name, why in (("root", "cannot be"), ("beitlab-job", "cannot be"),
                          ("beitlab-pi-link", "cannot be"), ("toor", "root"), ("wheelish", "root"),
                          ("jobtwin", "beitlab-job account"), ("daemon", no_shell), ("nosh", no_shell),
                          ("oddsh", no_shell), ("noshell", no_shell), ("relsh", no_shell),
                          ("missing", "no user"), ("", "not set"), ("../etc", "not a valid")):
            with self.subTest(name=name), self.assertRaises(LINK.Refused) as cm:
                LINK.terminal_account(self.cfg, name)
            self.assertIn(why, str(cm.exception))

    def test_shell_environment_is_only_the_seven(self):
        pw = LINK.terminal_account(self.cfg, ME)
        env = LINK.terminal_env(pw)
        self.assertEqual(set(env), SHELL_ENV)
        self.assertEqual((env["HOME"], env["USER"], env["LOGNAME"], env["SHELL"]),
                         (str(self.home), ME, ME, "/bin/sh"))

    def test_privilege_drop_as_root_order(self):
        """As root: initgroups, setgid, setuid, then a setuid(0) that must fail (mocked; the real drop
        needs root and is not verified on hardware)."""
        pw = LINK.terminal_account(self.cfg, "pi")
        calls = []

        def setuid(uid):
            calls.append(("setuid", uid))
            if uid == 0:
                raise PermissionError

        def initgroups(name, gid):
            calls.append(("initgroups", name, gid))

        with mock.patch.object(LINK.os, "geteuid", return_value=0), \
                mock.patch.object(LINK.os, "initgroups", initgroups, create=True), \
                mock.patch.object(LINK.os, "setgid", lambda g: calls.append(("setgid", g))), \
                mock.patch.object(LINK.os, "setuid", setuid), \
                mock.patch.object(LINK.os, "getresuid", return_value=(4242, 4242, 4242)), \
                mock.patch.object(LINK.os, "getresgid", return_value=(4242, 4242, 4242)):
            LINK.drop_privileges(pw)
        self.assertEqual(calls, [("initgroups", "pi", 4242), ("setgid", 4242), ("setuid", 4242),
                                 ("setuid", 0)])

    def test_privilege_drop_that_does_not_hold_is_refused(self):
        pw = LINK.terminal_account(self.cfg, "pi")
        with mock.patch.object(LINK.os, "geteuid", return_value=0), \
                mock.patch.object(LINK.os, "initgroups", lambda n, g: None, create=True), \
                mock.patch.object(LINK.os, "setgid", lambda g: None), \
                mock.patch.object(LINK.os, "setuid", lambda u: None), self.assertRaises(RuntimeError):
            LINK.drop_privileges(pw)

    def test_without_root_only_ones_own_shell(self):
        with self.assertRaises(LINK.Refused):
            LINK.drop_privileges(LINK.terminal_account(self.cfg, "pi"))
        LINK.drop_privileges(LINK.terminal_account(self.cfg, ME))  # a no-op for one's own account

    def test_terminal_child_refuses_root_and_the_job_accounts(self):
        env = dict(os.environ)
        for name in ("root", "toor", "beitlab-job", "beitlab-pi-link", "jobtwin", "daemon", "missing", "pi"):
            with self.subTest(name=name):
                res = subprocess.run([sys.executable, "-I", str(LINK_PATH), "--terminal-child", name],
                                     env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
                self.assertEqual(res.returncode, 2, res.stderr)
                self.assertIn(b"beitlab-pi-link:", res.stderr)
        # Not on a terminal: refused before anything else.
        res = subprocess.run([sys.executable, "-I", str(LINK_PATH), "--terminal-child", ME], env=env,
                             stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
        self.assertEqual(res.returncode, 2)
        self.assertIn(b"not on a terminal", res.stderr)

    def test_terminal_main_stays_off_without_a_valid_setup(self):
        url = self.root / "url"
        secret = self.root / "secret"
        self.set_env({"BEITLAB_PI_LINK_URL_FILE": str(url), "BEITLAB_PI_LINK_SECRET_FILE": str(secret)})
        self.assertEqual(LINK.main(["beitlab-pi-link", "--terminal"]), 3)  # no address
        url.write_text("https://studio.example.org\n")
        self.assertEqual(LINK.main(["beitlab-pi-link", "--terminal"]), 3)  # no secret
        secret.write_text(SECRET + "\n")
        (self.root / "terminal-user").write_text("root\n")
        self.assertEqual(LINK.main(["beitlab-pi-link", "--terminal"]), 3)  # root is never the user


class Pty(AccountCase):
    """PtyShell with a real host PTY, as this test's own account."""

    def setUp(self):
        super().setUp()
        self.shell = LINK.PtyShell(self.cfg, ME, 90, 30)
        self.addCleanup(self.shell.close)
        self.stop = threading.Event()
        self.out = b""
        # The child has dropped to the account and exec'd its login shell ("-sh").
        self.assertTrue(wait_for(lambda: Path(f"/proc/{self.shell.proc.pid}/cmdline").read_bytes()
                                 .startswith(b"-sh\0")), "no login shell")

    def until(self, expected: bytes, timeout=10):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.out += self.shell.read()
            if expected in self.out:
                end_at = self.out.index(expected) + len(expected)
                found, self.out = self.out[:end_at], self.out[end_at:]
                return found
            time.sleep(0.02)
        self.fail(f"PTY did not produce {expected!r}; got {self.out!r}")

    def test_login_shell_as_the_user_in_their_home_with_seven_variables(self):
        pid = self.shell.proc.pid
        env = environ(pid)
        self.assertEqual(set(env), SHELL_ENV)
        self.assertEqual(env["HOME"], str(self.home))
        self.assertEqual(env["TERM"], "xterm-256color")
        self.assertEqual(os.readlink(f"/proc/{pid}/cwd"), str(self.home))
        self.assertEqual(os.stat(f"/proc/{pid}").st_uid, os.getuid())
        self.shell.write(b"printf '\\303\\261 %s\\n' UTF; test -t 0 && printf 'TTY%s\\n' OK; pwd\n",
                         self.stop)
        out = self.until(b"TTYOK")
        self.assertIn("ñ UTF".encode(), out)
        self.until(str(self.home).encode())

    def test_resize_ctrl_c_exit_and_foreground_cleanup(self):
        self.shell.resize(110, 35)
        self.shell.write(b"stty size\n", self.stop)
        self.until(b"35 110")
        self.shell.write(b"sleep 60\n", self.stop)
        self.assertTrue(wait_for(lambda: os.tcgetpgrp(self.shell.master) != self.shell.proc.pid))
        self.shell.write(b"\x03", self.stop)
        self.assertTrue(wait_for(lambda: os.tcgetpgrp(self.shell.master) == self.shell.proc.pid))
        self.shell.write(b"printf 'AFTER%s\\n' CTRLC\n", self.stop)
        self.until(b"AFTERCTRLC")
        self.shell.write(b"sleep 60\n", self.stop)
        self.assertTrue(wait_for(lambda: os.tcgetpgrp(self.shell.master) != self.shell.proc.pid))
        group = os.tcgetpgrp(self.shell.master)
        self.shell.close()
        self.assertIsNotNone(self.shell.proc.returncode)
        self.assertTrue(wait_for(lambda: not alive(group)), "the foreground job outlived the session")

    def test_size_and_input_bounds(self):
        for cols, rows in ((1, 20), (301, 20), (80, 121), (80, 4), (True, 20), (80.0, 24)):
            with self.subTest(cols=cols, rows=rows), self.assertRaises(ValueError):
                self.shell.resize(cols, rows)
        with self.assertRaises(ValueError):
            self.shell.write(b"x" * 4097, self.stop)


class TerminalHub:
    """Studio's /v1/device/terminal, faked: one session at a time, input events with sequence
    numbers, output acknowledged by sequence (a resend is not stored twice)."""

    def __init__(self):
        self.lock = threading.Condition()
        self.session = None
        self.events: list[dict] = []
        self.output = b""
        self.output_seq = 0
        self.exits: list[dict] = []
        self.paths: list[str] = []
        self.idle_polls = 0
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hub.paths.append(self.path)
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                hub.paths.append(self.path)
                authorized = self.headers.get("Authorization") == f"Device {SECRET}"
                if not authorized or self.path != "/v1/device/terminal":
                    self.send_response(401)
                    self.end_headers()
                    return
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                reply = hub.exchange(body)
                data = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def exchange(self, body):
        with self.lock:
            try:
                if self.session is None:
                    self.idle_polls += body["session_id"] is None
                    return {"session": None}
                if body["session_id"] != self.session["id"]:
                    return {"session": self.session, "events": [], "output_ack": 0}
                if body["output_seq"] == self.output_seq + 1:
                    self.output += base64.b64decode(body["data"])
                    self.output_seq += 1
                if body["exited"]:
                    self.exits.append(body)
                    self.session = None
                    return {"session": None}
                return {"session": self.session, "output_ack": self.output_seq,
                        "events": [e for e in self.events if e["seq"] > body["input_ack"]]}
            finally:
                self.lock.notify_all()

    def open(self, cols=80, rows=24):
        with self.lock:
            self.session = {"id": str(uuid.uuid4()), "state": "opening", "reason": "", "cols": cols,
                            "rows": rows}
            self.events, self.output, self.output_seq = [], b"", 0

    def close(self):
        with self.lock:
            self.session = None

    def send(self, kind, data=b"", **size):
        with self.lock:
            event = {"seq": len(self.events) + 1, "kind": kind, "data": b64(data), "cols": 80, "rows": 24}
            event.update(size)
            self.events.append(event)

    def wait_output(self, marker: bytes, timeout=15):
        with self.lock:
            if not self.lock.wait_for(lambda: marker in self.output, timeout=timeout):
                raise AssertionError(f"no {marker!r} in {self.output!r}")
            return self.output


class TerminalService(AccountCase):
    """The real `beitlab-pi-link --terminal` process against the fake hub."""

    def setUp(self):
        super().setUp()
        self.hub = TerminalHub()
        self.addCleanup(self.hub.server.server_close)
        self.addCleanup(self.hub.server.shutdown)
        (self.root / "url").write_text(self.hub.url + "\n")
        (self.root / "secret").write_text(SECRET + "\n")
        env = dict(os.environ, BEITLAB_PI_LINK_URL_FILE=str(self.root / "url"),
                   BEITLAB_PI_LINK_SECRET_FILE=str(self.root / "secret"),
                   CREDENTIALS_DIRECTORY=str(self.root))
        self.proc = subprocess.Popen([sys.executable, "-I", str(LINK_PATH), "--terminal"], env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(self.end)
        with self.hub.lock:
            self.assertTrue(self.hub.lock.wait_for(lambda: self.hub.idle_polls >= 1, timeout=15))

    def end(self):
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            self.proc.wait(10)
        finally:
            self.proc.stderr.close()

    def shell_pid(self) -> int:
        self.hub.send("input", b"printf 'PID%s\\n' $$\n")
        found = wait_for(lambda: re.search(rb"PID(\d+)\r?\n", self.hub.output), timeout=15)
        self.assertTrue(found, self.hub.output)
        return int(found.group(1))

    def test_session_input_ctrl_c_resize_and_cleanup(self):
        self.hub.open(90, 30)
        pid = self.shell_pid()
        self.assertIn(pid, children(self.proc.pid))
        env = environ(pid)
        self.assertEqual(set(env), SHELL_ENV)  # no CREDENTIALS_DIRECTORY, nothing of the service
        self.assertEqual(os.readlink(f"/proc/{pid}/cwd"), str(self.home))
        self.hub.send("input", b"stty size\n")
        self.hub.wait_output(b"30 90")
        self.hub.send("resize", cols=120, rows=40)
        self.hub.send("input", b"stty size\n")
        self.hub.wait_output(b"40 120")
        self.hub.send("input", b"sleep 60\n")
        sleeper = wait_for(lambda: children(pid))
        self.assertTrue(sleeper)
        self.hub.send("input", b"\x03")
        self.assertTrue(wait_for(lambda: not any(alive(p) for p in sleeper)), "Ctrl+C did not reach sleep")
        self.hub.send("input", b"printf 'AFTER%s\\n' CTRLC\n")
        self.hub.wait_output(b"AFTERCTRLC")
        # The browser goes: the hub closes the session and the board kills what is left.
        self.hub.send("input", b"sleep 60\n")
        sleeper = wait_for(lambda: children(pid))
        self.assertTrue(sleeper)
        self.hub.close()
        self.assertTrue(wait_for(lambda: not alive(pid) and not any(alive(p) for p in sleeper)),
                        "the shell outlived its session")
        # A new session gets a new shell; `exit` ends it and the board says so.
        self.hub.open()
        pid2 = self.shell_pid()
        self.assertNotEqual(pid2, pid)
        self.hub.send("input", b"exit 7\n")
        with self.hub.lock:
            self.assertTrue(self.hub.lock.wait_for(lambda: self.hub.exits, timeout=15))
            self.assertEqual(self.hub.exits[0]["exit_code"], 7)
        self.assertTrue(wait_for(lambda: not alive(pid2)))
        # Only the terminal exchange: no jobs, no heartbeat; and nothing listens.
        self.assertEqual(set(self.hub.paths), {"/v1/device/terminal"})
        self.assertEqual(listening_sockets(self.proc.pid), [])
        self.proc.terminate()
        self.assertEqual(self.proc.wait(10), 0)

    def test_service_stop_ends_the_shell(self):
        self.hub.open()
        pid = self.shell_pid()
        self.hub.send("input", b"sleep 60\n")
        sleeper = wait_for(lambda: children(pid))
        self.assertTrue(sleeper)
        self.proc.terminate()
        self.assertEqual(self.proc.wait(10), 0)
        self.assertTrue(wait_for(lambda: not alive(pid) and not any(alive(p) for p in sleeper)))

    def test_ends_between_sessions_when_the_terminal_user_is_cleared(self):
        (self.root / "terminal-user").unlink()
        self.assertEqual(self.proc.wait(LINK.TERMINAL_CHECK_S + 10), 0)
        self.assertIn(b"the terminal user is no longer set", self.proc.stderr.read())


class Loop(AccountCase):
    """terminal_loop with a stub hub object."""

    def run_loop(self, hub, stop, timeout=8):
        result = []
        thread = threading.Thread(target=lambda: result.append(LINK.terminal_loop(self.cfg, hub, stop)))
        thread.start()
        thread.join(timeout)
        stop.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        return result[0] if result else None

    def test_exits_between_sessions_when_the_user_goes_or_the_program_changes(self):
        class Idle:
            def request(self, method, path, body, **kw):
                return {"session": None}

        with mock.patch.object(LINK, "TERMINAL_CHECK_S", 0.05):
            (self.root / "terminal-user").write_text("root\n")
            self.assertEqual(self.run_loop(Idle(), threading.Event()), "the terminal user is no longer set")
            (self.root / "terminal-user").write_text(f"{ME}\n")
            stamps = iter([(1,), (2,)])
            with mock.patch.object(LINK, "program_stamp", lambda: next(stamps)):
                self.assertEqual(self.run_loop(Idle(), threading.Event()), "beitlab-pi-link was updated")

    def test_a_session_for_a_user_no_longer_valid_is_refused(self):
        stop = threading.Event()
        sid = str(uuid.uuid4())
        posts = []

        class Hub:
            def request(self, method, path, body, **kw):
                posts.append(body)
                if body["exited"]:
                    stop.set()
                    return {"session": None}
                return {"session": {"id": sid, "cols": 80, "rows": 24}, "events": [], "output_ack": 0}

        (self.root / "terminal-user").write_text("beitlab-job\n")
        with mock.patch.object(LINK, "PtyShell", side_effect=AssertionError("no shell may open")):
            self.run_loop(Hub(), stop)
        self.assertTrue(posts[-1]["exited"])
        self.assertEqual(posts[-1]["error"], "No terminal user is set on this Pi")

    def protocol_error(self, reply):
        stop = threading.Event()
        posts, created = [], []
        real = LINK.PtyShell

        def shell(*a, **kw):
            created.append(real(*a, **kw))
            return created[-1]

        class Hub:
            def request(self, method, path, body, **kw):
                posts.append(body)
                if body["error"]:
                    stop.set()
                return reply

        with mock.patch.object(LINK, "PtyShell", shell):
            self.run_loop(Hub(), stop)
        self.assertTrue(any(p["error"] == "Board terminal protocol error" for p in posts))
        for s in created:
            self.assertIsNotNone(s.proc.returncode)
        # The board never echoes an id that is not a UUID.
        self.assertTrue(all(p["session_id"] is None or len(p["session_id"]) == 36 for p in posts))

    def test_bad_session_ids_and_events_close_the_shell(self):
        session = {"cols": 80, "rows": 24}
        for reply in ({"session": dict(session, id="../../etc/passwd")},
                      {"session": dict(session, id=str(uuid.uuid4())), "output_ack": 0,
                       "events": [{"seq": 2, "kind": "input", "data": b64(b"id\n")}]},
                      {"session": dict(session, id=str(uuid.uuid4())), "output_ack": 0,
                       "events": [{"seq": 1, "kind": "exec", "data": b64(b"id\n")}]}):
            with self.subTest(reply=reply):
                self.protocol_error(reply)

    def test_network_watchdog_closes_a_silent_shell(self):
        stop, created = threading.Event(), []
        real = LINK.PtyShell

        def shell(*a, **kw):
            created.append(real(*a, **kw))
            return created[-1]

        class Hub:
            def request(self, method, path, body, **kw):
                if body["session_id"] is None:
                    return {"session": {"id": str(uuid.uuid4()), "cols": 80, "rows": 24}}
                raise LINK.HubError(0, "offline")

        with mock.patch.object(LINK, "PtyShell", shell), mock.patch.object(LINK, "TERMINAL_LOST_S", 0.2):
            thread = threading.Thread(target=LINK.terminal_loop, args=(self.cfg, Hub(), stop))
            thread.start()
            self.assertTrue(wait_for(lambda: created and created[0].proc.poll() is not None, timeout=8))
            stop.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_revoked_board_closes_the_shell_at_once(self):
        stop, created = threading.Event(), []
        real = LINK.PtyShell

        def shell(*a, **kw):
            created.append(real(*a, **kw))
            return created[-1]

        class Hub:
            def request(self, method, path, body, **kw):
                if body["session_id"] is None:
                    return {"session": {"id": str(uuid.uuid4()), "cols": 80, "rows": 24}}
                raise LINK.HubError(401, "revoked")

        with mock.patch.object(LINK, "PtyShell", shell):
            thread = threading.Thread(target=LINK.terminal_loop, args=(self.cfg, Hub(), stop))
            thread.start()
            self.assertTrue(wait_for(lambda: created and created[0].proc.poll() is not None, timeout=5))
            stop.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
