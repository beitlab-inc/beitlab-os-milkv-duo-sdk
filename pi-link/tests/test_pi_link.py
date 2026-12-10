"""beitlab-pi-link: the allowlist, the claim code, the job helper, the package, the
terminal user, and the real link against a fake Studio on localhost, with the real pi-job helper
behind a fake sudo. The terminal is in test_terminal.py, the installer in test_install.py.

Run: python3 -m unittest discover -s pi-link/tests (or pytest). Host results only: the user switch
by sudo, systemd's credentials and the Raspberry Pi OS install are **not verified on hardware**.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
LINK_PATH = HERE / "beitlab-pi-link.py"
HELPER = HERE / "pi-job"
SPEC = importlib.util.spec_from_file_location("beitlab_pi_link", LINK_PATH)
LINK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LINK)

SHA = "a" * 64
SECRET = "0123456789abcdef" * 4
ME = __import__("pwd").getpwuid(os.getuid()).pw_name


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def patched_helper(jobs_dir: Path) -> str:
    """The real pi-job with the job account, folder and python of this test (as a test board does)."""
    text = HELPER.read_text()
    for old, new in (('JOB_USER = "beitlab-job"', f"JOB_USER = {ME!r}"),
                     ('JOBS_DIR = "/var/lib/beitlab-pi-link/jobs"', f"JOBS_DIR = {str(jobs_dir)!r}"),
                     ('PYTHON = "/usr/bin/python3"', f"PYTHON = {sys.executable!r}"),
                     ("STOP_ALL_BY_UID = True", "STOP_ALL_BY_UID = False")):
        assert old in text, old
        text = text.replace(old, new)
    return text


# Stands in for sudo: records the call, checks it is exactly `-n -u beitlab-job HELPER ...`, then
# runs the helper with this user's identity (the user switch itself needs a real Pi).
FAKE_SUDO = """#!/bin/sh
echo "$*" >> "$(dirname "$0")/sudo.log"
[ "$1" = -n ] && [ "$2" = -u ] && [ "$3" = beitlab-job ] || exit 1
shift 3
exec {py} -I "$@"
"""


class Allowlist(unittest.TestCase):
    """The same argument rules Studio checks for a Pi."""

    VALID = [
        {"type": "status"},
        {"type": "status", "args": {}},
        {"type": "linux.put", "args": {"name": "two_cores_1", "script": "print('hi')\n", "sha256": SHA}},
        {"type": "linux.put", "args": {"name": "m", "script": "x" * (256 * 1024), "sha256": SHA}},
        {"type": "linux.run", "args": {"name": "main"}},
        {"type": "linux.run", "args": {"name": "main", "timeout_s": 600}},
        {"type": "linux.stop", "args": {"name": "main"}},
    ]
    DUO_S_ONLY = ["mcu.load", "mcu.log", "mcu.recover", "mcu.lock", "mcu.unlock", "mcu.ping",
                  "mailbox.send", "hardware.inspect"]
    INVALID = [
        None, {}, [], {"type": None}, {"type": "STATUS"}, {"type": "shell", "args": {"cmd": "id"}},
        {"type": "exec"}, {"type": "terminal"}, {"type": "fw.ota", "args": {"sha256": SHA}},
        {"type": "status", "args": {"extra": 1}}, {"type": "status", "extra": 1},
        {"type": "status", "args": []},
        {"type": "linux.put", "args": {"name": "../evil", "script": "", "sha256": SHA}},
        {"type": "linux.put", "args": {"name": "Main", "script": "", "sha256": SHA}},
        {"type": "linux.put", "args": {"name": "a" * 33, "script": "", "sha256": SHA}},
        {"type": "linux.put", "args": {"name": "m", "script": "x" * (256 * 1024 + 1), "sha256": SHA}},
        {"type": "linux.put", "args": {"name": "m", "script": b"x", "sha256": SHA}},
        {"type": "linux.put", "args": {"name": "m", "script": "", "sha256": "A" * 64}},
        {"type": "linux.put", "args": {"name": "m", "script": "", "sha256": SHA, "path": "/etc/x"}},
        {"type": "linux.run", "args": {"name": "main; reboot"}},
        {"type": "linux.run", "args": {"name": "main", "timeout_s": 0}},
        {"type": "linux.run", "args": {"name": "main", "timeout_s": 601}},
        {"type": "linux.run", "args": {"name": "main", "timeout_s": True}},
        {"type": "linux.run", "args": {"name": "main", "argv": ["-c", "x"]}},
        {"type": "linux.stop", "args": {}},
        {"type": "linux.stop", "args": {"name": "/main"}},
    ]

    def test_allowlist_is_exactly_the_owner_approved_four(self):
        self.assertEqual(set(LINK.ALLOWLIST), {"status", "linux.put", "linux.run", "linux.stop"})
        self.assertEqual(set(LINK.Link.JOBS), set(LINK.ALLOWLIST))

    def test_valid(self):
        for job in self.VALID:
            with self.subTest(job=job):
                self.assertEqual(LINK.check_job(job)[0], job["type"])
        self.assertEqual(LINK.check_job({"type": "linux.run", "args": {"name": "m"}})[1]["timeout_s"], 60)

    def test_invalid(self):
        for job in self.INVALID:
            with self.subTest(job=job), self.assertRaises(LINK.Refused):
                LINK.check_job(job)

    def test_duo_s_jobs_are_not_allowed_on_a_pi(self):
        for kind in self.DUO_S_ONLY:
            with self.subTest(kind=kind), self.assertRaises(LINK.Refused) as cm:
                LINK.check_job({"type": kind})
            self.assertIn("not allowed on a Raspberry Pi link", str(cm.exception))


class Identity(unittest.TestCase):
    def test_claim_code_vectors(self):
        """The claim-code vectors Studio and the Duo S link use."""
        vectors = (("00" * 32, "ATPS24"), ("0123456789abcdef" * 4, "KPGFJP"), ("ff" * 32, "FW514V"))
        for secret, code in vectors:
            self.assertEqual(LINK.claim_code(secret), code)

    def test_studio_url_rules(self):
        for url in ("https://studio.beitlab.com", "http://192.168.0.10:8090", "http://10.0.0.5",
                    "http://studio.local:8090", "http://gateway:8080", "http://localhost:8090"):
            self.assertTrue(LINK.valid_url(url), url)
        for url in ("http://studio.beitlab.com", "ftp://x", "file:///etc/passwd", "", "http://8.8.8.8",
                    "https://user:pw@studio.beitlab.com", "https://studio.beitlab.com/?next=x",
                    "http://192.168.evil.com"):
            self.assertFalse(LINK.valid_url(url), url)

    def test_hub_refuses_redirects_and_proxies(self):
        saved = dict(os.environ)
        os.environ.update(HTTPS_PROXY="http://10.9.9.9:3128", HTTP_PROXY="http://10.9.9.9:3128")
        try:
            hub = LINK.Hub("https://studio.example", SECRET)
        finally:
            os.environ.clear()
            os.environ.update(saved)
        handlers = {type(h).__name__ for h in hub.opener.handlers}
        self.assertIn("_NoRedirect", handlers)
        self.assertNotIn("HTTPRedirectHandler", handlers)
        proxies = [h for h in hub.opener.handlers if isinstance(h, urllib.request.ProxyHandler) and h.proxies]
        self.assertEqual(proxies, [])  # the environment's proxy is never used
        with self.assertRaises(ValueError):
            LINK.Hub("http://studio.example.com", SECRET)


# ---- the link against a fake hub ------------------------------------------------------------------

class FakeHub:
    def __init__(self):
        self.jobs: queue.Queue = queue.Queue()
        self.posts: list[tuple[str, dict, str]] = []
        self.gets: list[str] = []
        self.results: dict[str, dict] = {}
        self.cond = threading.Condition()
        self.refuse_auth = False
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, body=None):
                data = json.dumps(body).encode() if body is not None else b""
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def auth_ok(self):
                return not hub.refuse_auth and self.headers.get("Authorization") == f"Device {SECRET}"

            def do_GET(self):
                hub.gets.append(self.path)
                if not self.auth_ok():
                    return self.reply(401, {"detail": "no"})
                if self.path.startswith("/v1/device/jobs?"):
                    try:
                        return self.reply(200, hub.jobs.get(timeout=0.3))
                    except queue.Empty:
                        return self.reply(204)
                self.reply(404)

            def do_POST(self):
                if not self.auth_ok():
                    return self.reply(401, {"detail": "no"})
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with hub.cond:
                    hub.posts.append((self.path, body, self.headers.get("Authorization")))
                    if self.path.endswith("/result"):
                        hub.results[self.path.split("/")[4]] = body
                    hub.cond.notify_all()
                self.reply(200, {"claimed": True} if self.path.endswith("heartbeat") else {"ok": True})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def wait_result(self, job_id, timeout=15):
        with self.cond:
            if not self.cond.wait_for(lambda: job_id in self.results, timeout=timeout):
                raise AssertionError(f"no result for {job_id}")
            return self.results[job_id]

    def run(self, job, timeout=15):
        self.jobs.put(job)
        return self.wait_result(job["id"], timeout)

    def output(self, job_id, stream=None):
        with self.cond:
            return "".join(b["text"] for p, b, _ in self.posts
                           if p == f"/v1/device/jobs/{job_id}/output" and stream in (None, b["stream"]))


def fake_accounts(root: Path) -> dict[str, str]:
    """A passwd and shells file for the terminal user's checks (honoured only when not root): this
    test's own account with /bin/sh and a home in `root`, and the accounts it must never be."""
    home = root / "home"
    home.mkdir(exist_ok=True)
    (root / "passwd").write_text(
        "root:x:0:0:root:/root:/bin/sh\n"
        f"{ME}:x:{os.getuid()}:{os.getgid()}:me:{home}:/bin/sh\n"
        "pi:x:4242:4242::/home/pi:/bin/sh\n"
        "toor:x:0:4243::/root:/bin/sh\n"
        "wheelish:x:4246:0::/home/w:/bin/sh\n"
        "daemon:x:1:1::/usr/sbin:/usr/sbin/nologin\n"
        "nosh:x:4244:4244::/home/nosh:/bin/false\n"
        "oddsh:x:4245:4245::/home/oddsh:/bin/cat\n"
        "noshell:x:4247:4247::/home/noshell:/nonexistent/sh\n"
        "relsh:x:4248:4248::/home/relsh:sh\n"
        "beitlab-pi-link:x:997:997::/var/lib/beitlab-pi-link:/usr/sbin/nologin\n"
        "beitlab-job:x:998:998::/var/lib/beitlab-pi-link/jobs:/usr/sbin/nologin\n"
        "jobtwin:x:998:4249::/home/jobtwin:/bin/sh\n")
    (root / "shells").write_text("# /etc/shells\n/bin/sh\n/bin/bash\n")
    return {"BEITLAB_PI_LINK_PASSWD_FILE": str(root / "passwd"),
            "BEITLAB_PI_LINK_SHELLS_FILE": str(root / "shells"),
            "BEITLAB_PI_LINK_TERMINAL_USER_FILE": str(root / "terminal-user")}


def link_env(root: Path, hub_url: str) -> dict[str, str]:
    (root / "jobs").mkdir(mode=0o700)
    (root / "pi-job").write_text(patched_helper(root / "jobs"))
    sudo = root / "sudo"
    sudo.write_text(FAKE_SUDO.format(py=shlex.quote(sys.executable)))
    sudo.chmod(0o755)
    (root / "url").write_text(hub_url + "\n")
    (root / "secret").write_text(SECRET + "\n")
    (root / "model").write_bytes(b"Raspberry Pi 5 Model B Rev 1.0\x00")
    (root / "os-release").write_text('PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nID=debian\n')
    return {
        "BEITLAB_PI_LINK_URL_FILE": str(root / "url"),
        "BEITLAB_PI_LINK_SECRET_FILE": str(root / "secret"),
        "BEITLAB_PI_LINK_STATUS_FILE": str(root / "run" / "status"),
        "BEITLAB_PI_LINK_STAGING_DIR": str(root / "staging"),
        "BEITLAB_PI_LINK_MODEL_FILE": str(root / "model"),
        "BEITLAB_PI_LINK_OS_RELEASE": str(root / "os-release"),
        "BEITLAB_PI_LINK_JOB_RUNNER": f"{sudo} -n -u beitlab-job {root / 'pi-job'}",
        "BEITLAB_PI_LINK_HOSTNAME": "robot-pi",
        "BEITLAB_PI_LINK_HEARTBEAT_S": "0.2",
        "BEITLAB_PI_LINK_POLL_WAIT_S": "1",
    } | fake_accounts(root)


class EnvCase(unittest.TestCase):
    def set_env(self, env):
        saved = dict(os.environ)
        os.environ.update(env)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))


def alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


class LinkEndToEnd(EnvCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.hub = FakeHub()
        self.addCleanup(self.hub.server.server_close)
        self.addCleanup(self.hub.server.shutdown)
        self.set_env(link_env(self.root, self.hub.url))
        cfg = LINK.Config()
        self.link = LINK.Link(cfg, LINK.Hub(cfg.url(), cfg.secret()))
        self.thread = threading.Thread(target=self.link.run, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.link.stop.set()
        self.thread.join(timeout=10)

    def wait_for(self, check, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if check():
                return True
            time.sleep(0.05)
        return False

    def sudo_calls(self):
        log = self.root / "sudo.log"
        prefix = f"-n -u beitlab-job {self.root / 'pi-job'} "
        return [line.removeprefix(prefix) for line in log.read_text().splitlines()] if log.exists() else []

    def put(self, job_id, name, script):
        args = {"name": name, "script": script, "sha256": sha(script)}
        res = self.hub.run({"id": job_id, "type": "linux.put", "args": args})
        self.assertTrue(res["ok"], res)

    def test_heartbeat_says_what_the_board_is(self):
        self.assertTrue(self.wait_for(lambda: sum(p[0].endswith("heartbeat") for p in self.hub.posts) >= 2))
        path, body, auth = next(p for p in self.hub.posts if p[0].endswith("heartbeat"))
        self.assertEqual(auth, f"Device {SECRET}")
        self.assertEqual(body["hostname"], "robot-pi")
        self.assertEqual(body["hardware"], "raspberry_pi")
        self.assertEqual(body["link"], f"beitlab-pi-link/{LINK.VERSION}")
        self.assertEqual(body["link_version"], LINK.VERSION)
        self.assertEqual(body["release"], "Debian GNU/Linux 12 (bookworm)")
        self.assertEqual(body["capabilities"], [])  # no terminal user set: no terminal_v1
        self.assertEqual(body["rtos"], {})
        self.assertTrue(self.wait_for(lambda: "state=online" in self.status_text()))
        # The link only ever asks for jobs: never an ELF. The terminal is the other service's.
        self.assertTrue(all(g.startswith("/v1/device/jobs?wait=") for g in self.hub.gets))
        self.assertFalse(any(p[0] == "/v1/device/terminal" for p in self.hub.posts))

    def heartbeats(self):
        with self.hub.cond:
            return [b for p, b, _ in self.hub.posts if p.endswith("heartbeat")]

    def test_terminal_v1_only_while_a_valid_terminal_user_is_set(self):
        def next_capabilities():
            count = len(self.heartbeats())
            self.assertTrue(self.wait_for(lambda: len(self.heartbeats()) >= count + 2))
            return self.heartbeats()[-1]["capabilities"]

        self.assertEqual(next_capabilities(), [])
        user_file = self.root / "terminal-user"
        user_file.write_text(f"{ME}\n")
        self.assertEqual(next_capabilities(), ["terminal_v1"])
        for bad in ("root", "beitlab-job", "beitlab-pi-link", "daemon", "nosh", "missing", "", "../x"):
            user_file.write_text(bad + "\n")
            self.assertEqual(next_capabilities(), [], bad)
        user_file.write_text(f"{ME}\n")
        self.assertEqual(next_capabilities(), ["terminal_v1"])
        user_file.unlink()
        self.assertEqual(next_capabilities(), [])
        # Running jobs never touched the terminal channel.
        self.assertFalse(any(p[0] == "/v1/device/terminal" for p in self.hub.posts))

    def status_text(self):
        try:
            return (self.root / "run" / "status").read_text()
        except FileNotFoundError:
            return ""

    def test_unknown_job_and_bad_arguments_are_refused_and_logged(self):
        with self.assertLogs("beitlab-pi-link", logging.WARNING) as logs:
            load = {"elf": "e", "sha256": SHA, "size": 1}
            res = self.hub.run({"id": "j1", "type": "mcu.load", "args": load})
            self.assertFalse(res["ok"])
            self.assertIn("refused by the board", res["error"])
            self.assertIn("not allowed on a Raspberry Pi link", res["error"])
            res = self.hub.run({"id": "j2", "type": "shell", "args": {"cmd": "id"}})
            self.assertIn("not allowed on a Raspberry Pi link", res["error"])
            res = self.hub.run({"id": "j3", "type": "linux.run", "args": {"name": "main; reboot"}})
            self.assertIn("name is not valid", res["error"])
        text = "\n".join(logs.output)
        for job_id in ("j1", "j2", "j3"):
            self.assertIn(f"refused job {job_id}", text)
        self.assertEqual(self.sudo_calls(), ["--stop-all"])  # only the start-up clean-up ran

    def test_status(self):
        res = self.hub.run({"id": "j4", "type": "status"})
        self.assertTrue(res["ok"], res)
        data = res["data"]
        self.assertEqual(data["hardware"], "raspberry_pi")
        self.assertEqual(data["model"], "Raspberry Pi 5 Model B Rev 1.0")
        self.assertEqual(data["link"], f"beitlab-pi-link/{LINK.VERSION}")
        self.assertEqual(data["running"], [])

    def test_put_is_private_and_stays_in_the_staging_folder(self):
        script = "print('hello')\n"
        self.put("j5", "main", script)
        path = self.root / "staging" / "main.py"
        self.assertEqual(path.read_text(), script)
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct((self.root / "staging").stat().st_mode & 0o777), "0o700")
        bad = {"name": "main", "script": script, "sha256": "b" * 64}
        self.assertIn("sha256", self.hub.run({"id": "j6", "type": "linux.put", "args": bad})["error"])
        # A name with a path is refused before anything is written.
        outside = {"name": "../outside", "script": script, "sha256": sha(script)}
        self.assertFalse(self.hub.run({"id": "j7", "type": "linux.put", "args": outside})["ok"])
        self.assertFalse((self.root / "outside.py").exists())
        # A symlink planted in the staging folder is replaced, never written through.
        target = self.root / "target.txt"
        target.write_text("keep")
        (self.root / "staging" / "evil.py").symlink_to(target)
        res = self.hub.run({"id": "j8", "type": "linux.run", "args": {"name": "evil", "timeout_s": 5}})
        self.assertIn("not a plain file", res["error"])
        self.put("j9", "evil", script)
        self.assertEqual(target.read_text(), "keep")
        self.assertFalse((self.root / "staging" / "evil.py").is_symlink())

    def test_script_path_never_leaves_the_staging_folder(self):
        for name in ("../x", "a/b", "", ".", "x" * 33):
            with self.subTest(name=name), self.assertRaises(LINK.Refused):
                self.link.script_path(name)
        with self.assertRaises(LINK.Refused):
            LINK.save_private(self.root / "staging", self.root / "elsewhere.py", b"x")

    def test_run_goes_through_the_job_account_helper_in_its_folder(self):
        """linux.run never runs the script as the link: `sudo -n -u beitlab-job pi-job NAME` gets it on
        stdin, stages it in the jobs folder and runs it there with a fixed environment."""
        script = ("import os, sys\nprint(os.getcwd())\nprint(sorted(os.environ))\n"
                  "print(repr(sys.stdin.read()))\nprint('oops', file=sys.stderr)\nsys.exit(3)\n")
        self.put("j10", "where", script)
        res = self.hub.run({"id": "j11", "type": "linux.run", "args": {"name": "where", "timeout_s": 10}})
        self.assertEqual((res["ok"], res["exit_code"]), (False, 3))
        out = self.hub.output("j11")
        lines = self.hub.output("j11", "stdout").splitlines()
        jobs = self.root / "jobs"
        self.assertEqual(lines[0], str(jobs))
        self.assertEqual(lines[1], str(["HOME", "LANG", "PATH", "PYTHONUNBUFFERED"]))  # no SUDO_*, no secret
        self.assertEqual(lines[2], "''")  # the script came on stdin; the program gets /dev/null
        self.assertIn("oops", out)
        streams = {b["stream"] for p, b, _ in self.hub.posts if p.endswith("j11/output")}
        self.assertEqual(streams, {"stdout", "stderr"})
        self.assertEqual((jobs / "where.py").read_text(), script)
        self.assertEqual(oct((jobs / "where.py").stat().st_mode & 0o777), "0o600")
        self.assertEqual(self.sudo_calls(), ["--stop-all", "where", "--stop-all"])

    def test_default_runner_is_sudo_to_beitlab_job(self):
        saved = os.environ.pop("BEITLAB_PI_LINK_JOB_RUNNER")
        try:
            self.assertEqual(LINK.Config().job_runner,
                             ["sudo", "-n", "-u", "beitlab-job", "/usr/lib/beitlab-pi-link/pi-job"])
        finally:
            os.environ["BEITLAB_PI_LINK_JOB_RUNNER"] = saved

    def test_stop_ends_a_run_that_ignores_term(self):
        script = ("import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                  "while True:\n    print('ready', flush=True)\n    time.sleep(0.1)\n")
        self.put("j12", "stubborn", script)
        self.hub.jobs.put({"id": "j13", "type": "linux.run", "args": {"name": "stubborn", "timeout_s": 60}})
        self.assertTrue(self.wait_for(lambda: "ready" in self.hub.output("j13")))
        again = self.hub.run({"id": "j14", "type": "linux.run", "args": {"name": "stubborn"}})
        self.assertIn("already running", again["error"])
        status = self.hub.run({"id": "j15", "type": "status"})
        self.assertEqual(status["data"]["running"], ["stubborn"])
        self.assertTrue(self.hub.run({"id": "j16", "type": "linux.stop", "args": {"name": "stubborn"}})["ok"])
        res = self.hub.wait_result("j13")
        self.assertFalse(res["ok"])
        self.assertIn("was stopped", self.hub.output("j13"))
        self.assertEqual(self.sudo_calls(), ["--stop-all", "stubborn", "--stop-all"])
        self.assertFalse((self.root / "jobs" / ".stubborn.pid").exists())

    def test_timeout(self):
        script = "import time\nwhile True:\n    print('tick', flush=True)\n    time.sleep(0.1)\n"
        self.put("j17", "loop", script)
        start = time.monotonic()
        res = self.hub.run({"id": "j18", "type": "linux.run", "args": {"name": "loop", "timeout_s": 1}})
        self.assertFalse(res["ok"])
        self.assertLess(time.monotonic() - start, 8)
        self.assertIn("stopped after 1 s", self.hub.output("j18"))

    def test_what_a_run_leaves_behind_is_ended(self):
        """A program that starts a child in a session of its own and exits: nothing of it lingers."""
        script = ("import subprocess, sys\n"
                  "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
                  " start_new_session=True)\nprint(p.pid, flush=True)\n")
        self.put("j19", "daemon", script)
        res = self.hub.run({"id": "j20", "type": "linux.run", "args": {"name": "daemon", "timeout_s": 10}})
        self.assertTrue(res["ok"], self.hub.output("j20"))
        child = int(self.hub.output("j20", "stdout").split()[0])
        self.assertTrue(self.wait_for(lambda: not alive(child)), "the escaped child is still running")

    def test_a_run_being_started_counts_as_running(self):
        with self.link.runs_lock:
            self.link.runs["busy"] = None  # reserved: the helper is being started
        self.put("j23", "busy", "print(1)\n")
        res = self.hub.run({"id": "j24", "type": "linux.run", "args": {"name": "busy"}})
        self.assertIn("already running", res["error"])
        self.assertEqual(self.hub.run({"id": "j25", "type": "status"})["data"]["running"], ["busy"])
        with self.link.runs_lock:
            self.link.runs.pop("busy")

    def test_stop_of_a_name_not_running(self):
        res = self.hub.run({"id": "j21", "type": "linux.stop", "args": {"name": "nothing"}})
        self.assertTrue(res["ok"])
        self.assertIn("not running", self.hub.output("j21"))

    def test_run_of_a_script_never_sent(self):
        res = self.hub.run({"id": "j22", "type": "linux.run", "args": {"name": "missing"}})
        self.assertIn("does not exist", res["error"])

    def test_revoked_board_backs_off(self):
        self.hub.refuse_auth = True
        self.assertTrue(self.wait_for(lambda: "state=unauthorized" in self.status_text()))


class Helper(EnvCase):
    """The pi-job helper on its own."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "jobs").mkdir(mode=0o700)
        self.helper = self.root / "pi-job"
        self.helper.write_text(patched_helper(self.root / "jobs"))

    def call(self, *args, stdin=b"", helper=None):
        return subprocess.run([sys.executable, "-I", str(helper or self.helper), *args], input=stdin,
                              capture_output=True, timeout=20)

    def test_refuses_any_other_account(self):
        """The real helper runs only as beitlab-job (missing on this host, so it refuses everyone)."""
        res = self.call("main", stdin=b"print('x')\n", helper=HELPER)
        self.assertEqual(res.returncode, 2)
        self.assertFalse(any((self.root / "jobs").iterdir()))

    def test_refuses_bad_names_and_arguments(self):
        for args in (["../x"], ["main", "extra"], ["--stop"], ["--stop", "a/b"], ["--shell"], [],
                     ["--stop-all", "x"], ["Main"]):
            with self.subTest(args=args):
                self.assertEqual(self.call(*args).returncode, 2)

    def test_refuses_an_oversize_script(self):
        res = self.call("big", stdin=b"#" * (256 * 1024 + 1))
        self.assertEqual(res.returncode, 2)
        self.assertFalse((self.root / "jobs" / "big.py").exists())

    def test_refuses_a_job_folder_that_is_not_its_own(self):
        os.rmdir(self.root / "jobs")
        (self.root / "jobs").symlink_to(self.root)
        res = self.call("main", stdin=b"print(1)\n")
        self.assertEqual(res.returncode, 1)
        self.assertFalse((self.root / "main.py").exists())

    def test_stop_never_kills_a_reused_pid(self):
        """A pidfile naming a process that does not run the script (pid reuse) ends nothing."""
        sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
        other = subprocess.Popen(sleeper, start_new_session=True)
        self.addCleanup(lambda: (other.kill(), other.wait()))
        (self.root / "jobs" / ".main.pid").write_text(f"{other.pid}\n")
        self.assertEqual(self.call("--stop", "main").returncode, 0)
        time.sleep(0.2)
        self.assertIsNone(other.poll())
        self.assertFalse((self.root / "jobs" / ".main.pid").exists())

    def test_stop_all_ends_only_job_processes(self):
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (other.kill(), other.wait()))
        job = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=self.root / "jobs")
        self.addCleanup(lambda: (job.kill(), job.wait()))
        self.assertEqual(self.call("--stop-all").returncode, 0)
        self.assertEqual(job.wait(5), -signal.SIGKILL)
        self.assertIsNone(other.poll())


def listening_sockets(pid: int) -> list[str]:
    """The sockets of `pid` that listen, or are not TCP (a server or a raw/UDP socket)."""
    inodes = set()
    for fd in os.listdir(f"/proc/{pid}/fd"):
        try:
            target = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        m = re.fullmatch(r"socket:\[(\d+)\]", target)
        if m:
            inodes.add(m.group(1))
    bad = []
    for table in ("tcp", "tcp6", "udp", "udp6", "raw", "raw6"):
        try:
            rows = Path(f"/proc/{pid}/net/{table}").read_text().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            cols = row.split()
            if cols[9] in inodes and (not table.startswith("tcp") or cols[3] == "0A"):
                bad.append(f"{table}: {row}")
    return bad


class NeverListens(EnvCase):
    def test_source_opens_no_server(self):
        for path in (LINK_PATH, HELPER):
            text = path.read_text()
            for word in ("bind(", "listen(", "socketserver", "http.server", "create_server", "HTTPServer",
                         "import pty", "shell=True", "os.system(", "preexec_fn"):
                with self.subTest(path=path.name, word=word):
                    self.assertNotIn(word, text)

    def test_running_link_has_no_listening_socket(self):
        hub = FakeHub()
        self.addCleanup(hub.server.server_close)
        self.addCleanup(hub.server.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = dict(os.environ, **link_env(Path(tmp.name), hub.url))
        proc = subprocess.Popen([sys.executable, str(LINK_PATH)], env=env, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (proc.terminate(), proc.wait(10)))
        hub.jobs.put({"id": "j1", "type": "status"})
        self.assertTrue(hub.wait_result("j1")["ok"])
        fds = []
        for fd in os.listdir(f"/proc/{proc.pid}/fd"):
            try:
                fds.append(os.readlink(f"/proc/{proc.pid}/fd/{fd}"))
            except OSError:  # closed meanwhile
                continue
        self.assertTrue(any(fd.startswith("socket:") for fd in fds), "the link holds its hub connection")
        self.assertEqual(listening_sockets(proc.pid), [])


class Entry(EnvCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.set_env({"BEITLAB_PI_LINK_URL_FILE": str(self.root / "etc/url"),
                      "BEITLAB_PI_LINK_SECRET_FILE": str(self.root / "etc/device-secret"),
                      "BEITLAB_PI_LINK_SECRET_STORE": str(self.root / "etc/device-secret"),
                      "BEITLAB_PI_LINK_STATUS_FILE": str(self.root / "run/status"),
                      "BEITLAB_PI_LINK_MODEL_FILE": str(self.root / "model"),
                      "BEITLAB_PI_LINK_HOSTNAME": "robot-pi"})

    def test_no_studio_address_means_off(self):
        self.assertEqual(LINK.main(["beitlab-pi-link"]), 0)
        self.assertIn("state=disabled", (self.root / "run/status").read_text())

    def test_init_makes_the_secret_once(self):
        self.assertEqual(LINK.main(["beitlab-pi-link", "--init"]), 0)
        secret_file = self.root / "etc/device-secret"
        first = secret_file.read_text()
        self.assertRegex(first, r"^[0-9a-f]{64}\n$")
        self.assertEqual(oct(secret_file.stat().st_mode & 0o777), "0o600")
        LINK.main(["beitlab-pi-link", "--init"])
        self.assertEqual(secret_file.read_text(), first)  # kept: a new secret would be a new board

    def test_set_url(self):
        self.assertEqual(LINK.main(["beitlab-pi-link", "--set-url", "http://studio.example.com"]), 2)
        self.assertFalse((self.root / "etc/url").exists())
        self.assertEqual(LINK.main(["beitlab-pi-link", "--set-url", "https://studio.example.com/"]), 0)
        self.assertEqual((self.root / "etc/url").read_text(), "https://studio.example.com\n")

    def test_card_shows_the_claim_code(self):
        (self.root / "etc").mkdir()
        (self.root / "etc/device-secret").write_text(SECRET + "\n")
        (self.root / "model").write_bytes(b"Raspberry Pi 4 Model B Rev 1.5\x00")
        text = LINK.card(LINK.Config())
        self.assertIn("Claim code:  KPGFJP", text)
        self.assertIn("Raspberry Pi 4 Model B Rev 1.5", text)
        self.assertIn("Hostname:    robot-pi", text)

    def test_unknown_arguments(self):
        self.assertEqual(LINK.main(["beitlab-pi-link", "--terminal-child"]), 2)
        self.assertEqual(LINK.main(["beitlab-pi-link", "--set-terminal-user"]), 2)
        self.assertEqual(LINK.main(["beitlab-pi-link", "--terminal", "x"]), 2)

    def test_set_and_clear_the_terminal_user(self):
        self.set_env(fake_accounts(self.root))
        user_file = self.root / "terminal-user"
        for bad in ("root", "toor", "wheelish", "beitlab-job", "beitlab-pi-link", "jobtwin", "daemon", "nosh",
                    "oddsh", "noshell", "relsh", "missing", "", "-x", "a/b", "x" * 33, f"{ME}\n"):
            with self.subTest(name=bad):
                self.assertEqual(LINK.main(["beitlab-pi-link", "--set-terminal-user", bad]), 2)
                self.assertFalse(user_file.exists())
        self.assertEqual(LINK.main(["beitlab-pi-link", "--set-terminal-user", ME]), 0)
        self.assertEqual(user_file.read_text(), f"{ME}\n")
        self.assertEqual(oct(user_file.stat().st_mode & 0o777), "0o644")
        self.assertIn(f"Terminal:    {ME}", LINK.card(LINK.Config()))
        self.assertEqual(LINK.main(["beitlab-pi-link", "--clear-terminal-user"]), 0)
        self.assertFalse(user_file.exists())
        self.assertEqual(LINK.main(["beitlab-pi-link", "--clear-terminal-user"]), 0)  # already off
        self.assertIn("Terminal:    off", LINK.card(LINK.Config()))

    def test_terminal_user_checks_with_the_real_accounts(self):
        """This host's own passwd and /etc/shells: this test's account can be the terminal user,
        root never."""
        cfg = LINK.Config()
        self.assertIsNone(cfg.passwd_file)
        self.assertEqual(LINK.terminal_account(cfg, ME).pw_uid, os.getuid())
        with self.assertRaises(LINK.Refused):
            LINK.terminal_account(cfg, "root")

    def test_account_overrides_are_ignored_as_root(self):
        self.set_env(fake_accounts(self.root))
        real = os.geteuid
        try:
            os.geteuid = lambda: 0
            cfg = LINK.Config()
        finally:
            os.geteuid = real
        self.assertIsNone(cfg.passwd_file)
        self.assertEqual(cfg.shells_file, Path("/etc/shells"))


class Package(unittest.TestCase):
    def test_terminal_unit(self):
        unit = (HERE / "systemd/beitlab-pi-terminal.service").read_text()
        lines = [x for x in unit.splitlines() if x and not x.startswith("#")]
        for want in ("User=root", "ExecStart=/usr/bin/beitlab-pi-link --terminal",
                     "LoadCredential=device-secret:/etc/beitlab-pi-link/device-secret",
                     "ConditionPathExists=/etc/beitlab-pi-link/url",
                     "ConditionPathExists=/etc/beitlab-pi-link/terminal-user", "Restart=always",
                     "RestartPreventExitStatus=3", "KillMode=control-group", "WantedBy=multi-user.target"):
            self.assertIn(want, lines)
        settings = "\n".join(lines)
        # It administers the Pi: no sandbox that would hide /home or make /usr read-only for the shell.
        for never in ("ListenStream", "ListenDatagram", "ProtectHome", "ProtectSystem", "PrivateTmp",
                      "NoNewPrivileges", "Environment="):
            self.assertNotIn(never, settings)
        self.assertEqual(LINK.EXIT_NO_TERMINAL, 3)

    def test_unit_runs_as_the_link_user_with_the_secret_as_a_credential(self):
        unit = (HERE / "systemd/beitlab-pi-link.service").read_text()
        lines = [x for x in unit.splitlines() if x and not x.startswith("#")]
        for want in ("User=beitlab-pi-link", "Group=beitlab-pi-link", "ExecStart=/usr/bin/beitlab-pi-link",
                     "LoadCredential=device-secret:/etc/beitlab-pi-link/device-secret",
                     "ConditionPathExists=/etc/beitlab-pi-link/url", "ProtectHome=yes", "PrivateTmp=yes",
                     "ProtectSystem=full", "KillMode=control-group"):
            self.assertIn(want, lines)
        for never in ("ListenStream", "ListenDatagram", "User=root", "NoNewPrivileges=yes"):
            self.assertNotIn(never, unit.replace("NoNewPrivileges= and", ""))

    def test_sudoers_only_lowers_privilege_to_the_job_account(self):
        text = (HERE / "sudoers").read_text()
        rules = [x.split() for x in text.splitlines() if x.strip() and not x.startswith(("#", "Defaults"))]
        self.assertEqual(rules, [["beitlab-pi-link", "ALL=(beitlab-job)", "NOPASSWD:",
                                  "/usr/lib/beitlab-pi-link/pi-job"]])
        self.assertNotIn("root", " ".join(" ".join(r) for r in rules))
        self.assertNotIn("include", text)

    @unittest.skipUnless(shutil.which("visudo"), "needs visudo")
    def test_sudoers_parses(self):
        res = subprocess.run(["visudo", "-cf", str(HERE / "sudoers")], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_postinst_makes_no_sudo_job_account(self):
        text = (HERE / "debian/postinst").read_text()
        self.assertIn("adduser --quiet --system --group", text)
        self.assertIn("--shell /usr/sbin/nologin beitlab-job", text)
        self.assertIn("-m 0700 /var/lib/beitlab-pi-link/jobs", text)
        self.assertIn("-m 0700 /var/lib/beitlab-pi-link/staging", text)
        self.assertIn('sudo -n -l -U beitlab-job', text)
        self.assertIn("visudo -cqf /etc/sudoers.d/beitlab-pi-link", text)
        self.assertNotRegex(text, r"adduser --quiet beitlab-job (sudo|adm|wheel)")
        for script in ("postinst", "prerm", "postrm"):
            if shutil.which("sh"):
                res = subprocess.run(["sh", "-n", str(HERE / "debian" / script)], capture_output=True)
                self.assertEqual(res.returncode, 0, script)

    @unittest.skipUnless(os.path.isdir("/run/systemd/system"), "the scripts act only under systemd")
    def test_prerm_keeps_the_terminal_through_an_upgrade(self):
        """An upgrade may run from the Studio terminal itself: prerm never stops the terminal then."""
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "log"
            fake = Path(tmp) / "systemctl"
            fake.write_text(f'#!/bin/sh\necho "$*" >> {log}\n')
            fake.chmod(0o755)
            env = {"PATH": f"{tmp}:/usr/bin:/bin"}
            for action, calls in (("upgrade", ["stop beitlab-pi-link.service"]),
                                  ("remove", ["stop beitlab-pi-link.service",
                                              "disable beitlab-pi-link.service beitlab-pi-terminal.service",
                                              "stop beitlab-pi-terminal.service"])):
                log.unlink(missing_ok=True)
                subprocess.run(["sh", str(HERE / "debian/prerm"), action], env=env, check=True)
                self.assertEqual(log.read_text().splitlines(), calls, action)

    def test_postinst_starts_the_terminal_only_with_a_terminal_user(self):
        text = (HERE / "debian/postinst").read_text()
        self.assertIn("[ -s /etc/beitlab-pi-link/terminal-user ]", text)
        self.assertIn("systemctl enable beitlab-pi-terminal.service", text)
        self.assertIn("if ! in_terminal_service; then systemctl restart beitlab-pi-terminal.service", text)

    @unittest.skipUnless(shutil.which("dpkg-deb"), "needs dpkg-deb")
    def test_deb_contents(self):
        spec = importlib.util.spec_from_file_location("build_deb", HERE / "build-deb.py")
        build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build)
        with tempfile.TemporaryDirectory() as out:
            older = Path(out) / "beitlab-pi-link_0.1.0_all.deb"
            older.write_bytes(b"old")
            deb = build.build(Path(out))
            # dist/ holds exactly one package and the installer a Studio serves.
            self.assertEqual(sorted(p.name for p in Path(out).iterdir()), [deb.name, "install.sh"])
            self.assertEqual((Path(out) / "install.sh").read_text(), (HERE / "install.sh").read_text())
            self.assertEqual(deb.name, f"beitlab-pi-link_{LINK.VERSION}_all.deb")
            listing = subprocess.run(["dpkg-deb", "-c", str(deb)], capture_output=True, text=True,
                                     check=True).stdout
            fields = subprocess.run(["dpkg-deb", "-f", str(deb), "Package", "Version", "Architecture",
                                     "Depends"], capture_output=True, text=True, check=True).stdout
        files = {}
        for line in listing.splitlines():
            mode, owner, *_, path = line.split()
            files[path.removeprefix(".")] = (mode, owner)
        expect = {
            "/usr/bin/beitlab-pi-link": "-rwxr-xr-x",
            "/usr/lib/beitlab-pi-link/pi-job": "-rwxr-xr-x",
            "/lib/systemd/system/beitlab-pi-link.service": "-rw-r--r--",
            "/lib/systemd/system/beitlab-pi-terminal.service": "-rw-r--r--",
            "/etc/sudoers.d/beitlab-pi-link": "-r--r-----",
            "/usr/share/doc/beitlab-pi-link/README.md": "-rw-r--r--",
            "/usr/share/doc/beitlab-pi-link/copyright": "-rw-r--r--",
        }
        for path, mode in expect.items():
            self.assertEqual(files.get(path), (mode, "root/root"), path)
        self.assertEqual({p for p, (m, _) in files.items() if not m.startswith("d")}, set(expect))
        self.assertIn(f"Version: {LINK.VERSION}", fields)
        self.assertIn("Architecture: all", fields)
        self.assertIn("sudo", fields)


if __name__ == "__main__":
    unittest.main()
