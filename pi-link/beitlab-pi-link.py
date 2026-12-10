#!/usr/bin/python3 -I
# SPDX-License-Identifier: MIT
"""beitlab-pi-link: connects a Raspberry Pi to the beitlab Robotics Studio.

The Pi connects outbound to the Studio over HTTPS (plain HTTP only to a lab address on a
private network) and long-polls for jobs, with the hub protocol of the Milk-V Duo S `beitlab-link`
(claim code, heartbeat, long-poll, results and output chunks). Nothing listens on the Pi.

Only four jobs exist here: `status`, `linux.put`, `linux.run` and
`linux.stop`. Anything else is refused ("not allowed on a Raspberry Pi link") and logged. There is no
generic command job.

The link runs as its own system user `beitlab-pi-link`. A student's program never runs with that
identity: `linux.run` hands the script on stdin to the `pi-job` helper through
`sudo -n -u beitlab-job`, which only lowers privilege. `beitlab-job` has no sudo rule, cannot read
the device secret (systemd hands it to this service alone) and cannot touch the link's files. Scripts
are staged privately in /var/lib/beitlab-pi-link/staging/ (the link's, 0700) and run in
/var/lib/beitlab-pi-link/jobs/ (the job account's, 0700). Standard library only.

The human terminal is a separate channel, never a job: a second
service, beitlab-pi-terminal (`--terminal`, as root), does only the `/v1/device/terminal` exchange
and opens the terminal user's own login shell in a PTY, as that user. The terminal user is a local
account the Pi's owner chose (`--set-terminal-user`); never root or the two beitlab accounts. No
executable, environment, path or command comes from the server.

  beitlab-pi-link                         run the link (beitlab-pi-link.service)
  beitlab-pi-link --terminal              run the terminal (beitlab-pi-terminal.service)
  beitlab-pi-link --card                  print the board card: hostname, board type, claim code
  beitlab-pi-link --claim-code            print the claim code
  beitlab-pi-link --init                  as root, once (the package does it): make the device secret
  beitlab-pi-link --set-url URL           as root: the Studio address (https://, or http:// on a lab
                                          network)
  beitlab-pi-link --set-terminal-user NAME  as root: the account the Studio terminal opens
  beitlab-pi-link --clear-terminal-user   as root: no terminal
  beitlab-pi-link --version
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import logging
import os
import pwd
import random
import re
import secrets
import select
import shlex
import signal
import socket
import ssl
import stat
import struct
import subprocess
import sys
import termios
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

VERSION = "0.2.0"
LINK = f"beitlab-pi-link/{VERSION}"
HARDWARE = "raspberry_pi"
log = logging.getLogger("beitlab-pi-link")

HEARTBEAT_S = 10
POLL_WAIT_S = 25
MAX_JOBS = 8
MAX_SCRIPT_BYTES = 256 * 1024
MAX_CHUNK = 16 * 1024
MAX_REPLY = 256 * 1024
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
ETC = "/etc/beitlab-pi-link"
STATE = "/var/lib/beitlab-pi-link"
JOB_HELPER = "/usr/lib/beitlab-pi-link/pi-job"


# ---- settings -------------------------------------------------------------------------------------
# Production uses the defaults. The environment overrides exist for the tests and a test board (a
# test board); none of them comes from the server.

def _env_path(name: str, default: str) -> Path:
    return Path(os.environ.get(name) or default)


class Config:
    def __init__(self) -> None:
        creds = os.environ.get("CREDENTIALS_DIRECTORY")
        # The service gets the secret through LoadCredential=; root (--card) reads the file itself.
        secret = f"{creds}/device-secret" if creds else f"{ETC}/device-secret"
        self.url_file = _env_path("BEITLAB_PI_LINK_URL_FILE", f"{ETC}/url")
        self.secret_file = _env_path("BEITLAB_PI_LINK_SECRET_FILE", secret)
        self.secret_store = _env_path("BEITLAB_PI_LINK_SECRET_STORE", f"{ETC}/device-secret")
        self.status_file = _env_path("BEITLAB_PI_LINK_STATUS_FILE",
                                     os.environ.get("RUNTIME_DIRECTORY", "/run/beitlab-pi-link") + "/status")
        self.staging_dir = _env_path("BEITLAB_PI_LINK_STAGING_DIR", f"{STATE}/staging")
        self.model_file = _env_path("BEITLAB_PI_LINK_MODEL_FILE", "/proc/device-tree/model")
        self.os_release_file = _env_path("BEITLAB_PI_LINK_OS_RELEASE", "/etc/os-release")
        # linux.run: `<job_runner> NAME` with the script on stdin; `<job_runner> --stop NAME` ends
        # what is left of that run, `<job_runner> --stop-all` what is left of every run.
        self.job_runner = shlex.split(os.environ.get("BEITLAB_PI_LINK_JOB_RUNNER")
                                      or f"sudo -n -u beitlab-job {JOB_HELPER}")
        self.hostname = os.environ.get("BEITLAB_PI_LINK_HOSTNAME") or socket.gethostname()
        self.heartbeat_s = float(os.environ.get("BEITLAB_PI_LINK_HEARTBEAT_S", HEARTBEAT_S))
        self.poll_wait_s = int(os.environ.get("BEITLAB_PI_LINK_POLL_WAIT_S", POLL_WAIT_S))
        self.terminal_user_file = _env_path("BEITLAB_PI_LINK_TERMINAL_USER_FILE", f"{ETC}/terminal-user")
        # The accounts the terminal may open. As root (the terminal service, --set-terminal-user)
        # these are always the system's own files; the overrides are for the tests and a test board,
        # which run as an ordinary user and can only ever open their own shell.
        as_root = os.geteuid() == 0
        self.passwd_file = None if as_root else (os.environ.get("BEITLAB_PI_LINK_PASSWD_FILE") or None)
        self.shells_file = Path("/etc/shells") if as_root else _env_path("BEITLAB_PI_LINK_SHELLS_FILE",
                                                                          "/etc/shells")

    def terminal_user(self) -> str:
        return self.read(self.terminal_user_file)

    @staticmethod
    def read(path: Path, default: str = "") -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return default

    def url(self) -> str:
        return self.read(self.url_file).rstrip("/")

    def secret(self) -> str:
        return self.read(self.secret_file).lower()

    def model(self) -> str:
        # The device tree's model ends with a NUL ("Raspberry Pi 5 Model B Rev 1.0\0").
        return self.read(self.model_file).replace("\x00", "")[:80] or "unknown"

    def os_release(self) -> str:
        fields = {}
        for line in self.read(self.os_release_file).splitlines():
            key, sep, value = line.partition("=")
            if sep:
                fields[key.strip()] = value.strip().strip('"')
        return (fields.get("PRETTY_NAME") or fields.get("NAME") or "")[:64]


def valid_url(url: str) -> bool:
    """https://, or http:// to a private-network host (the lab Compose stack)."""
    parts = urllib.parse.urlsplit(url)
    if parts.username or parts.password or parts.query or parts.fragment:
        return False
    if parts.scheme == "https" and parts.hostname:
        return True
    if parts.scheme != "http" or not parts.hostname:
        return False
    host = parts.hostname
    if host.endswith(".local") or host == "localhost" or "." not in host:
        return True
    return bool(re.match(r"^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|127\.)\d", host))


# ---- claim code (the same derivation and vectors as Studio and the Duo S link) ----------

SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def secret_hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("ascii")).hexdigest()


def claim_code(secret: str) -> str:
    digest = hashlib.sha256(b"beitlab-claim-v1" + bytes.fromhex(secret_hash(secret))).digest()
    bits = int.from_bytes(digest[:4], "big") >> 2
    return "".join(CROCKFORD[(bits >> shift) & 31] for shift in range(25, -1, -5))


# ---- job allowlist (an independent copy of the argument rules Studio checks
# for a Pi: status, linux.put, linux.run, linux.stop) ---

class Refused(ValueError):
    pass


NAME_RE = re.compile(r"^[a-z0-9_]{1,32}$")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _int(args: dict, key: str, lo: int, hi: int, default: int | None = None) -> int:
    v = args.get(key, default)
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise Refused(f"{key} must be an integer in {lo}..{hi}")
    return v


def _str(args: dict, key: str, pattern: re.Pattern) -> str:
    v = args.get(key)
    if not isinstance(v, str) or not pattern.match(v):
        raise Refused(f"{key} is not valid")
    return v


def _only(args: dict, *keys: str) -> None:
    extra = set(args) - set(keys)
    if extra:
        raise Refused(f"unexpected argument {sorted(map(str, extra))[0][:40]!r}")


def _no_args(args: dict) -> dict:
    _only(args)
    return {}


def _linux_put(args: dict) -> dict:
    _only(args, "name", "script", "sha256")
    script = args.get("script")
    if not isinstance(script, str) or len(script) > MAX_SCRIPT_BYTES:
        raise Refused("script must be text of at most 256 KiB")
    return {"name": _str(args, "name", NAME_RE), "script": script, "sha256": _str(args, "sha256", SHA_RE)}


def _linux_run(args: dict) -> dict:
    _only(args, "name", "timeout_s")
    return {"name": _str(args, "name", NAME_RE), "timeout_s": _int(args, "timeout_s", 1, 600, 60)}


def _linux_stop(args: dict) -> dict:
    _only(args, "name")
    return {"name": _str(args, "name", NAME_RE)}


# The only jobs a Pi runs; Studio refuses the rest for a Pi too.
ALLOWLIST = {
    "status": _no_args,
    "linux.put": _linux_put,
    "linux.run": _linux_run,
    "linux.stop": _linux_stop,
}


def check_job(job: object) -> tuple[str, dict]:
    """Validate a job from the hub. Returns (type, normalized args) or raises Refused."""
    if not isinstance(job, dict) or set(job) - {"id", "type", "args"}:
        raise Refused("malformed job")
    kind, args = job.get("type"), job.get("args", {})
    if not isinstance(kind, str) or kind not in ALLOWLIST:
        raise Refused(f"job type {str(kind)[:40]!r} is not allowed on a Raspberry Pi link")
    if not isinstance(args, dict):
        raise Refused("args must be an object")
    return kind, ALLOWLIST[kind](args)


# ---- hub client ---------------------------------------------------------------------------------

class HubError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Hub:
    def __init__(self, url: str, secret: str):
        if not valid_url(url):
            raise ValueError("bad Studio address")
        self.url = url
        self.headers = {"Authorization": f"Device {secret}", "User-Agent": LINK}
        self.ssl = ssl.create_default_context()
        # No redirects (a redirect could carry the device secret elsewhere) and no proxy from the
        # environment: the link talks to the configured address only.
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect(), urllib.request.HTTPSHandler(context=self.ssl))

    def request(self, method: str, path: str, body: object = None, *, timeout: float = 15):
        data = None
        headers = dict(self.headers)
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        # The scheme is https:// or a lab http:// (valid_url, checked in __init__); never file:.
        req = urllib.request.Request(self.url + path, data=data, method=method, headers=headers)  # noqa: S310
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                payload = resp.read(MAX_REPLY + 1)
                if resp.status == 204:
                    return None
                if len(payload) > MAX_REPLY:
                    raise HubError(0, "reply too large")
                return json.loads(payload or b"null")
        except urllib.error.HTTPError as exc:
            raise HubError(exc.code, f"HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise HubError(0, str(getattr(exc, "reason", exc))[:200]) from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Output:
    """Buffers a job's output and posts it in chunks (every 0.5 s or 4 KiB)."""

    def __init__(self, hub: Hub, job_id: str):
        self.hub, self.job_id = hub, job_id
        self.buf: dict[str, list[str]] = {}
        self.size = 0
        self.last = time.monotonic()
        self.lock = threading.Lock()

    def write(self, stream: str, text: str) -> None:
        with self.lock:
            self.buf.setdefault(stream, []).append(text)
            self.size += len(text)
            due = self.size >= 4096 or time.monotonic() - self.last >= 0.5
        if due:
            self.flush()

    def flush(self) -> None:
        with self.lock:
            pending, self.buf, self.size, self.last = self.buf, {}, 0, time.monotonic()
        for stream, parts in pending.items():
            text = "".join(parts)
            for i in range(0, len(text), MAX_CHUNK):
                try:
                    self.hub.request("POST", f"/v1/device/jobs/{self.job_id}/output",
                                     {"stream": stream, "text": text[i:i + MAX_CHUNK]})
                except HubError as exc:
                    log.warning("output for job %s lost: %s", self.job_id, exc)
                    return


# ---- the link -----------------------------------------------------------------------------------

class Link:
    def __init__(self, cfg: Config, hub: Hub):
        self.cfg, self.hub = cfg, hub
        self.stop = threading.Event()
        self.runs: dict[str, subprocess.Popen] = {}
        self.runs_lock = threading.Lock()
        self.active = threading.BoundedSemaphore(MAX_JOBS)
        self.boot_id = Config.read(Path("/proc/sys/kernel/random/boot_id"))[:64]
        self.state = {"state": "connecting", "url": cfg.url(), "claimed": "unknown", "error": ""}

    def set_state(self, **kw: str) -> None:
        self.state.update({k: str(v) for k, v in kw.items()})
        self.state["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        write_status(self.cfg.status_file, self.state)

    # -- heartbeat --
    def heartbeat_body(self) -> dict:
        return {
            "hostname": self.cfg.hostname,
            "release": self.cfg.os_release(),
            "hardware": HARDWARE,
            "boot_id": self.boot_id,
            "uptime_s": proc_uptime(),
            "link_version": VERSION,
            "link": LINK,
            # The terminal service (--terminal) serves terminal_v1; it is offered only while the
            # Pi's owner has set a valid terminal user.
            "capabilities": ["terminal_v1"] if terminal_user_or_none(self.cfg) else [],
            "rtos": {},
        }

    def heartbeat(self) -> bool:
        try:
            r = self.hub.request("POST", "/v1/device/heartbeat", self.heartbeat_body())
        except HubError as exc:
            if exc.status == 401:
                self.set_state(state="unauthorized", error="the Studio does not accept this Pi (revoked?)")
            else:
                self.set_state(state="offline", error=str(exc))
            return False
        claimed = isinstance(r, dict) and r.get("claimed") is True
        self.set_state(state="online", claimed="yes" if claimed else "no", error="")
        return True

    def heartbeat_loop(self) -> None:
        while not self.stop.wait(self.cfg.heartbeat_s):
            self.heartbeat()

    # -- jobs --
    def poll_loop(self) -> None:
        backoff = 1.0
        while not self.stop.is_set():
            try:
                job = self.hub.request("GET", f"/v1/device/jobs?wait={self.cfg.poll_wait_s}",
                                       timeout=self.cfg.poll_wait_s + 10)
                backoff = 1.0
            except HubError as exc:
                delay = 60.0 if exc.status == 401 else backoff
                log.info("poll failed (%s); retrying in %.0f s", exc, delay)
                if exc.status == 401:
                    self.heartbeat()
                self.stop.wait(delay * random.uniform(0.8, 1.2))  # noqa: S311 - jitter, not crypto
                backoff = min(backoff * 2, 60.0)
                continue
            if job is not None:
                self.dispatch(job)

    def dispatch(self, job: object) -> None:
        job_id = job.get("id") if isinstance(job, dict) else None
        if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
            log.warning("refused a job without a valid id")
            return
        try:
            kind, args = check_job(job)
        except Refused as exc:
            log.warning("refused job %s: %s", job_id, exc)
            self.result(job_id, {"ok": False, "error": f"refused by the board: {exc}"})
            return
        if not self.active.acquire(blocking=False):
            self.result(job_id, {"ok": False, "error": "the board is busy; try again"})
            return
        threading.Thread(target=self.run_job, args=(job_id, kind, args), daemon=True,
                         name=f"job-{job_id}").start()

    def result(self, job_id: str, res: dict) -> None:
        try:
            self.hub.request("POST", f"/v1/device/jobs/{job_id}/result", res)
        except HubError as exc:
            log.warning("result for job %s lost: %s", job_id, exc)

    JOBS = {"status": "job_status", "linux.put": "job_linux_put", "linux.run": "job_linux_run",
            "linux.stop": "job_linux_stop"}

    def run_job(self, job_id: str, kind: str, args: dict) -> None:
        out = Output(self.hub, job_id)
        try:
            log.info("job %s: %s", job_id, kind)
            res = getattr(self, self.JOBS[kind])(args, out)
        except Exception as exc:  # a failing job must never stop the link
            log.exception("job %s failed", job_id)
            res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:2000]}
        finally:
            self.active.release()
        out.flush()
        self.result(job_id, res)

    def job_status(self, args: dict, out: Output) -> dict:
        with self.runs_lock:
            running = sorted(n for n, p in self.runs.items() if p is None or p.poll() is None)
        return {"ok": True, "data": {
            "hardware": HARDWARE, "model": self.cfg.model(), "os": self.cfg.os_release(),
            "kernel": os.uname().release[:64], "uptime_s": proc_uptime(), "link": LINK,
            "running": running}}

    def script_path(self, name: str) -> Path:
        """The staged script for NAME, always directly inside the staging folder."""
        if not NAME_RE.match(name):
            raise Refused("name is not valid")
        path = self.cfg.staging_dir / f"{name}.py"
        if path.parent != self.cfg.staging_dir:
            raise Refused("the script must stay in the staging folder")
        return path

    def job_linux_put(self, args: dict, out: Output) -> dict:
        data = args["script"].encode("utf-8")
        if len(data) > MAX_SCRIPT_BYTES:
            return {"ok": False, "error": "the script is larger than 256 KiB"}
        if hashlib.sha256(data).hexdigest() != args["sha256"]:
            return {"ok": False, "error": "the script is damaged (sha256 mismatch)"}
        save_private(self.cfg.staging_dir, self.script_path(args["name"]), data)
        out.write("stdout", f"saved {args['name']}.py ({len(data)} bytes)\n")
        return {"ok": True}

    def job_linux_run(self, args: dict, out: Output) -> dict:
        name = args["name"]
        try:
            script = read_private(self.cfg.staging_dir, self.script_path(name))
        except FileNotFoundError:
            return {"ok": False, "error": f"{name}.py does not exist; send it first (linux.put)"}
        except Refused as exc:
            return {"ok": False, "error": str(exc)}
        with self.runs_lock:
            if name in self.runs and (self.runs[name] is None or self.runs[name].poll() is None):
                return {"ok": False, "error": f"{name} is already running; stop it first"}
            self.runs[name] = None  # reserved until the process exists
        try:
            # The job's own account, never the link's.
            rc = stream_process(self.cfg.job_runner + [name], args["timeout_s"], out, self.stop,
                                stdin=script, register=lambda p: self._register(name, p))
        finally:
            self.end_run(name)
        if rc in (-signal.SIGTERM, -signal.SIGKILL):
            out.write("stderr", f"\n{name} was stopped\n")
        return {"ok": rc == 0, "exit_code": rc}

    def _register(self, name: str, proc: subprocess.Popen) -> None:
        with self.runs_lock:
            self.runs[name] = proc

    def end_run(self, name: str) -> None:
        """After a run, KILL what it left behind. The link may signal sudo but not the job account,
        so the helper does it. With no other run going, every job-account process is ended."""
        with self.runs_lock:
            self.runs.pop(name, None)
            others = any(p is None or p.poll() is None for p in self.runs.values())
            if others:
                self.helper("--stop", name)
            else:
                self.helper("--stop-all")

    def helper(self, *args: str) -> None:
        rc, text = run_cmd(self.cfg.job_runner + list(args), timeout=10)
        if rc != 0:
            log.warning("job helper %s: exit %s %s", " ".join(args), rc, text.strip()[:200])

    def job_linux_stop(self, args: dict, out: Output) -> dict:
        with self.runs_lock:
            proc = self.runs.get(args["name"])
        if proc is None or proc.poll() is not None:
            out.write("stdout", f"{args['name']} is not running\n")
            return {"ok": True}
        terminate(proc)
        out.write("stdout", f"stopped {args['name']}\n")
        return {"ok": True}

    # -- main --
    def run(self) -> int:
        self.set_state(state="connecting")
        with self.runs_lock:
            self.helper("--stop-all")  # what an earlier link left running
        while not self.stop.is_set() and not self.heartbeat():
            self.stop.wait(min(60.0, 5.0 * random.uniform(0.8, 1.2)))  # noqa: S311
        threading.Thread(target=self.heartbeat_loop, daemon=True, name="heartbeat").start()
        self.poll_loop()
        self.stop.set()
        with self.runs_lock:
            runs = [p for p in self.runs.values() if p is not None]
        for proc in runs:
            terminate(proc)
        with self.runs_lock:
            self.helper("--stop-all")
        self.set_state(state="stopped")
        return 0


# ---- helpers ------------------------------------------------------------------------------------

def minimal_env() -> dict[str, str]:
    return {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "PYTHONUNBUFFERED": "1"}


def run_cmd(argv: list[str], *, timeout: float = 30) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,  # noqa: S603
                           check=False, env=minimal_env())
    except FileNotFoundError:
        return 127, f"{argv[0]}: not found\n"
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]}: timed out after {timeout:.0f} s\n"
    return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")


def proc_uptime() -> float:
    try:
        return round(float(Path("/proc/uptime").read_text().split()[0]), 1)
    except (OSError, ValueError, IndexError):
        return 0.0


def _private_dir(folder: Path) -> None:
    """The staging folder exists, is a real folder (not a link) and only this user can use it."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = os.lstat(folder)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise Refused("the staging folder is not the link's own")
    if st.st_mode & 0o077:
        os.chmod(folder, 0o700)


def save_private(folder: Path, path: Path, data: bytes) -> None:
    """Write `path` (directly inside `folder`) atomically, 0600; never through a symlink."""
    if path.parent != folder:
        raise Refused("the script must stay in the staging folder")
    _private_dir(folder)
    tmp = folder / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)  # replaces a symlink itself, never its target
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def read_private(folder: Path, path: Path) -> bytes:
    if path.parent != folder:
        raise Refused("the script must stay in the staging folder")
    _private_dir(folder)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        if isinstance(exc, FileNotFoundError):
            raise
        raise Refused(f"{path.name} is not a plain file") from None
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise Refused(f"{path.name} is not a plain file")
        data = f.read(MAX_SCRIPT_BYTES + 1)
    if len(data) > MAX_SCRIPT_BYTES:
        raise Refused("the script is larger than 256 KiB")
    return data


def write_status(path: Path, state: dict[str, str]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text("".join(f"{k}={str(v).replace(chr(10), ' ')}\n" for k, v in state.items()))
        os.replace(tmp, path)
    except OSError:
        pass


def terminate(proc: subprocess.Popen) -> None:
    """TERM the run's process group (sudo relays it to the job), then KILL it after 3 s."""
    for sig, wait in ((signal.SIGTERM, 3), (signal.SIGKILL, 3)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            proc.wait(wait)
            return
        except subprocess.TimeoutExpired:
            continue


def stream_process(argv: list[str], seconds: int, out: Output, stop: threading.Event, *,
                   stdin: bytes, register=None) -> int:
    """Run argv (no shell) in a new session, write `stdin` to it and close it, stream stdout and
    stderr to `out`, and stop it after `seconds`."""
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,  # noqa: S603
                                stderr=subprocess.PIPE, env=minimal_env(), start_new_session=True,
                                cwd="/")
    except OSError as exc:
        out.write("stderr", f"{argv[0]}: {exc}\n")
        return 127
    if register:
        register(proc)

    def feed():
        try:
            proc.stdin.write(stdin)
        except OSError:  # the helper ended or refused the input
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def pump(pipe, stream):
        for line in iter(pipe.readline, b""):
            out.write(stream, line.decode("utf-8", "replace"))
        pipe.close()

    threads = [threading.Thread(target=feed, daemon=True),
               threading.Thread(target=pump, args=(proc.stdout, "stdout"), daemon=True),
               threading.Thread(target=pump, args=(proc.stderr, "stderr"), daemon=True)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + seconds
    timed_out = False
    while proc.poll() is None:
        if stop.is_set() or time.monotonic() >= deadline:
            timed_out = time.monotonic() >= deadline
            terminate(proc)
            break
        time.sleep(0.1)
    for t in threads[1:]:
        t.join(timeout=2)
    if timed_out:
        out.write("stderr", f"\nstopped after {seconds} s\n")
    return proc.wait()


# ---- the terminal user -------------------------------------------------------

USER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}")
# Never the terminal user: root, and the two accounts of this package (the link holds the device
# secret's service; students' programs run as beitlab-job).
RESERVED_USERS = ("root", "beitlab-job", "beitlab-pi-link")
NO_LOGIN_SHELLS = ("nologin", "false")


def getpw(cfg: Config, name: str) -> pwd.struct_passwd:
    """The passwd entry of `name`; KeyError when there is none."""
    if cfg.passwd_file is None:
        return pwd.getpwnam(name)
    for line in Config.read(Path(cfg.passwd_file)).splitlines():
        f = line.split(":")
        if len(f) == 7 and f[0] == name:
            try:
                return pwd.struct_passwd((f[0], f[1], int(f[2]), int(f[3]), f[4], f[5], f[6]))
            except ValueError:
                break
    raise KeyError(name)


def terminal_account(cfg: Config, name: str) -> pwd.struct_passwd:
    """The account the terminal opens, checked: a valid name of an existing user with a login shell,
    never root (uid or group 0), beitlab-job or beitlab-pi-link. Raises Refused."""
    if not isinstance(name, str) or not USER_RE.fullmatch(name):
        raise Refused("the terminal user is not set or is not a valid user name")
    if name in RESERVED_USERS:
        raise Refused(f"{name} cannot be the terminal user")
    try:
        pw = getpw(cfg, name)
    except KeyError:
        raise Refused(f"there is no user {name} on this Pi") from None
    if pw.pw_uid == 0 or pw.pw_gid == 0:
        raise Refused(f"{name} is root (uid or group 0) and cannot be the terminal user")
    for other in RESERVED_USERS[1:]:
        try:
            same = getpw(cfg, other).pw_uid == pw.pw_uid
        except KeyError:
            same = False
        if same:
            raise Refused(f"{name} is the {other} account and cannot be the terminal user")
    shell = pw.pw_shell
    listed = {s.strip() for s in Config.read(cfg.shells_file).splitlines() if s.strip().startswith("/")}
    if (not shell.startswith("/") or os.path.basename(shell) in NO_LOGIN_SHELLS
            or not os.path.isfile(shell) or not os.access(shell, os.X_OK)
            or (listed and shell not in listed)):
        raise Refused(f"{name} has no login shell")
    return pw


def terminal_user_or_none(cfg: Config) -> str | None:
    try:
        return terminal_account(cfg, cfg.terminal_user()).pw_name
    except Refused:
        return None


def set_terminal_user(cfg: Config, name: str) -> None:
    """Save the terminal user (root, 0644) after the same checks the terminal makes."""
    terminal_account(cfg, name)
    path = cfg.terminal_user_file
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write(name + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def clear_terminal_user(cfg: Config) -> None:
    cfg.terminal_user_file.unlink(missing_ok=True)


# ---- the human terminal (not a job) -----------------------------------
# The protocol of the Duo S link's terminal: the same exchange, bounds, sequence numbers and
# timeouts. It runs in its own service (--terminal), never in the link that runs jobs.

TERMINAL_LOST_S = 25
TERMINAL_MAX_S = 600
TERMINAL_CHECK_S = 5
TERMINAL_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
SESSION_RE = re.compile(r"[0-9a-f-]{36}")


def terminal_env(pw: pwd.struct_passwd) -> dict[str, str]:
    """The shell's whole environment: nothing of the service (no credentials) and nothing from the
    server."""
    return {"TERM": "xterm-256color", "HOME": pw.pw_dir, "USER": pw.pw_name, "LOGNAME": pw.pw_name,
            "SHELL": pw.pw_shell, "PATH": TERMINAL_PATH, "LANG": "C.UTF-8"}


def drop_privileges(pw: pwd.struct_passwd) -> None:
    """Become the terminal user for good. As root: initgroups, setgid, setuid. Otherwise (the tests,
    a test board) only one's own account can be opened."""
    if os.geteuid() == 0:
        os.initgroups(pw.pw_name, pw.pw_gid)
        os.setgid(pw.pw_gid)
        os.setuid(pw.pw_uid)
        try:
            os.setuid(0)
        except PermissionError:
            pass
        else:
            raise RuntimeError("the privilege drop did not hold")
    if set(os.getresuid()) != {pw.pw_uid} or set(os.getresgid()) != {pw.pw_gid}:
        raise Refused(f"only root can open the shell of {pw.pw_name}")


def terminal_child(cfg: Config, name: str) -> int:
    """In the PTY: check the account again, drop to it, and exec its login shell in its home."""
    try:
        pw = terminal_account(cfg, name)
        if not os.isatty(0):
            raise Refused("not on a terminal")
        drop_privileges(pw)
    except (Refused, OSError, RuntimeError) as exc:
        print(f"beitlab-pi-link: {exc}", file=sys.stderr)
        return 2
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    os.tcsetpgrp(0, os.getpgrp())
    try:
        os.chdir(pw.pw_dir)
    except OSError:
        os.chdir("/")
    # A login shell ("-bash"), as login(1) starts it.
    os.execve(pw.pw_shell, ["-" + os.path.basename(pw.pw_shell)], terminal_env(pw))  # noqa: S606
    return 127  # not reached


class PtyShell:
    """A controlling PTY with the terminal user's login shell. The child is a fresh interpreter of
    this program (`--terminal-child NAME`), which drops privilege before it execs the shell: no
    pre-exec callback in a threaded process, and no service credential in its environment."""

    def __init__(self, cfg: Config, user: str, cols=80, rows=24):
        self.master, slave = os.openpty()
        self.proc = None
        try:
            self.resize(cols, rows)
            env = {"PATH": TERMINAL_PATH, "LANG": "C.UTF-8"}
            if cfg.passwd_file:  # never as root (Config)
                env["BEITLAB_PI_LINK_PASSWD_FILE"] = str(cfg.passwd_file)
                env["BEITLAB_PI_LINK_SHELLS_FILE"] = str(cfg.shells_file)
            self.proc = subprocess.Popen(  # noqa: S603 - fixed argv, the user name checked
                [sys.executable, "-I", str(Path(__file__).resolve()), "--terminal-child", user],
                stdin=slave, stdout=slave, stderr=slave, cwd="/", env=env,
                start_new_session=True, close_fds=True)
            os.set_blocking(self.master, False)
        except BaseException:
            os.close(self.master)
            raise
        finally:
            os.close(slave)

    def resize(self, cols, rows):
        if type(cols) is not int or type(rows) is not int or not 20 <= cols <= 300 or not 5 <= rows <= 120:
            raise ValueError("invalid terminal size")
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def read(self) -> bytes:
        try:
            return os.read(self.master, 8192)
        except OSError:  # BlockingIOError: nothing yet; EIO: the shell has gone
            return b""

    def write(self, data: bytes, stop: threading.Event) -> None:
        if len(data) > 4096:
            raise ValueError("terminal input too large")
        end = time.monotonic() + 5
        while data and not stop.is_set():
            try:
                count = os.write(self.master, data)
                data = data[count:]
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise ValueError("terminal input stalled") from None
                select.select([], [self.master], [], 0.1)

    def close(self) -> None:
        if self.master < 0:
            return
        groups = {self.proc.pid} if self.proc else set()
        try:
            groups.add(os.tcgetpgrp(self.master))
        except OSError:
            pass
        # The foreground group first seen on the tty (a shell may have handed it to sleep or top),
        # then HUP, TERM and KILL to every group, even if the shell ends before its child.
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGKILL):
            for group in groups:
                if group <= 1 or group == os.getpgrp():
                    continue
                try:
                    os.killpg(group, sig)
                except (ProcessLookupError, PermissionError):
                    pass
            if sig != signal.SIGKILL and self.proc:
                try:
                    self.proc.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    pass
        if self.proc:
            self.proc.wait(timeout=3)
        try:
            os.close(self.master)
        except OSError:
            pass
        self.master = -1


def program_stamp() -> tuple | None:
    """Changes when the package replaces this program (an upgrade)."""
    try:
        st = os.stat(Path(__file__).resolve())
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def terminal_loop(cfg: Config, hub: Hub, stop: threading.Event) -> str:
    """The /v1/device/terminal exchange. Returns why it ended: stopped, or (between sessions) the
    terminal user is no longer valid or the program was upgraded, so systemd starts the new one."""
    shell = None
    session_id = None
    input_ack = output_seq = 0
    pending = b""
    last_ok = time.monotonic()
    started = last_ok
    next_check = last_ok + TERMINAL_CHECK_S
    stamp = program_stamp()
    error = ""
    try:
        while not stop.is_set():
            now = time.monotonic()
            if not session_id and now >= next_check:
                next_check = now + TERMINAL_CHECK_S
                if terminal_user_or_none(cfg) is None:
                    return "the terminal user is no longer set"
                if program_stamp() != stamp:
                    return "beitlab-pi-link was updated"
            if shell and (now - last_ok >= TERMINAL_LOST_S or now - started >= TERMINAL_MAX_S):
                shell.close()
                shell = None
                error = "Board terminal connection timed out"
            if shell and not pending:
                pending = shell.read()
                if pending:
                    output_seq += 1
            # Once the shell exits, drain the PTY completely before sending the exit marker.
            exited = bool(session_id and (error or (shell and shell.proc.poll() is not None and not pending)))
            body = dict(session_id=session_id, input_ack=input_ack, output_seq=output_seq,
                        data=base64.b64encode(pending).decode("ascii"), exited=exited,
                        exit_code=shell.proc.returncode if shell else None, error=error)
            try:
                reply = hub.request("POST", "/v1/device/terminal", body, timeout=5)
                last_ok = time.monotonic()
                session = (reply or {}).get("session")
                new_id = session.get("id") if session else None
                if new_id != session_id:
                    if shell:
                        shell.close()
                        shell = None
                        log.info("terminal session closed")
                    # Hub ids are UUIDs; no path or command comes through this channel.
                    if new_id is not None and not (isinstance(new_id, str) and SESSION_RE.fullmatch(new_id)):
                        raise ValueError("invalid terminal session")
                    session_id = new_id
                    input_ack = output_seq = 0
                    pending = b""
                    error = ""
                    if session_id:
                        try:
                            user = terminal_account(cfg, cfg.terminal_user()).pw_name
                            shell = PtyShell(cfg, user, session["cols"], session["rows"])
                            started = time.monotonic()
                            log.info("terminal session opened as %s", user)
                        except Refused as exc:
                            log.warning("terminal refused: %s", exc)
                            error = "No terminal user is set on this Pi"
                        except Exception:
                            log.exception("terminal: could not open the PTY")
                            error = "Could not open the board PTY"
                if session_id and not error:
                    if reply.get("output_ack") == output_seq:
                        pending = b""
                    for event in reply.get("events", []):
                        seq = event["seq"]
                        if seq <= input_ack:
                            continue
                        if seq != input_ack + 1:
                            raise ValueError("terminal input sequence gap")
                        if event["kind"] == "resize":
                            shell.resize(event["cols"], event["rows"])
                        elif event["kind"] == "input":
                            shell.write(base64.b64decode(event["data"], validate=True), stop)
                        else:
                            raise ValueError("invalid terminal event")
                        input_ack = seq
                stop.wait(0.08 if session_id else 1)
            except HubError as exc:
                # Auth rejection closes at once; a network failure has the bounded watchdog above.
                if exc.status in (401, 403) and shell:
                    shell.close()
                    shell = None
                    error = "Board authorization ended"
                stop.wait(1 if session_id else 5)
            except (ValueError, KeyError, TypeError, AttributeError, OSError):
                if shell:
                    shell.close()
                    shell = None
                error = "Board terminal protocol error"
                stop.wait(1)
    finally:
        if shell:
            shell.close()
    return "stopped"


# Said by the installer and on the Pi's card in Studio.
TERMINAL_WARNING = ("Whoever controls the Studio account that claimed this Pi can act as the terminal user, "
                    "and as root if that user has sudo.")
EXIT_NO_TERMINAL = 3  # beitlab-pi-terminal.service: RestartPreventExitStatus=3


def terminal_main(cfg: Config) -> int:
    url, secret = cfg.url(), cfg.secret()
    if not url or not valid_url(url):
        log.error("no valid Studio address; the terminal stays off")
        return EXIT_NO_TERMINAL
    if not SHA_RE.match(secret):
        log.error("no device secret (%s); the terminal stays off", cfg.secret_file)
        return EXIT_NO_TERMINAL
    try:
        user = terminal_account(cfg, cfg.terminal_user()).pw_name
    except Refused as exc:
        log.error("the terminal stays off: %s", exc)
        return EXIT_NO_TERMINAL
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    log.info("beitlab-pi-link %s terminal: %s, shells as %s", VERSION, url, user)
    reason = terminal_loop(cfg, Hub(url, secret), stop)
    log.info("terminal ended: %s", reason)
    return 0


# ---- entry points ---------------------------------------------------------------------------------

def card(cfg: Config) -> str:
    secret = cfg.secret()
    code = claim_code(secret) if SHA_RE.match(secret) else "(no device secret: run beitlab-pi-link --init)"
    return (f"Hostname:    {cfg.hostname}\nBoard type:  Raspberry Pi ({cfg.model()})\n"
            f"Claim code:  {code}\nStudio:      {cfg.url() or '(not set)'}\n"
            f"Terminal:    {terminal_user_or_none(cfg) or 'off'}\n")


def init_secret(cfg: Config) -> bool:
    """Make the device secret once (root, 0600). Never replaces one: that would be a new board."""
    path = cfg.secret_store
    if SHA_RE.match(Config.read(path).lower()):
        return False
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(secrets.token_hex(32) + "\n")
    os.chmod(path, 0o600)
    return True


def set_url(cfg: Config, url: str) -> None:
    url = url.strip().rstrip("/")
    if not valid_url(url):
        raise ValueError("use https://, or http:// to an address on a private network")
    cfg.url_file.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    tmp = cfg.url_file.with_name(cfg.url_file.name + ".tmp")
    tmp.write_text(url + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, cfg.url_file)


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    cfg = Config()
    args = argv[1:]
    if len(args) == 2 and args[0] == "--terminal-child":
        return terminal_child(cfg, args[1])
    if args == ["--version"]:
        print(VERSION)
        return 0
    if args == ["--terminal"]:
        return terminal_main(cfg)
    if args == ["--card"]:
        sys.stdout.write(card(cfg))
        return 0
    if args == ["--claim-code"]:
        secret = cfg.secret()
        if not SHA_RE.match(secret):
            print("beitlab-pi-link: no device secret", file=sys.stderr)
            return 1
        print(claim_code(secret))
        return 0
    if args == ["--init"]:
        made = init_secret(cfg)
        print("device secret made" if made else "device secret kept")
        return 0
    if len(args) == 2 and args[0] == "--set-url":
        try:
            set_url(cfg, args[1])
        except ValueError as exc:
            print(f"beitlab-pi-link: {exc}", file=sys.stderr)
            return 2
        print("Studio address set; restart the link: systemctl restart beitlab-pi-link")
        return 0
    if len(args) == 2 and args[0] == "--set-terminal-user":
        try:
            set_terminal_user(cfg, args[1])
        except (Refused, OSError) as exc:
            print(f"beitlab-pi-link: {exc}", file=sys.stderr)
            return 2
        print(f"Terminal user set to {args[1]}; start the terminal: "
              "systemctl enable --now beitlab-pi-terminal")
        print(TERMINAL_WARNING)
        return 0
    if args == ["--clear-terminal-user"]:
        try:
            clear_terminal_user(cfg)
        except OSError as exc:
            print(f"beitlab-pi-link: {exc}", file=sys.stderr)
            return 2
        print("Terminal user cleared; stop the terminal: systemctl disable --now beitlab-pi-terminal")
        return 0
    if args:
        print(__doc__, file=sys.stderr)
        return 2
    url, secret = cfg.url(), cfg.secret()
    if not url:
        log.info("no Studio address set; the link stays off")
        write_status(cfg.status_file, {"state": "disabled"})
        return 0
    if not valid_url(url):
        log.error("Studio address refused: use https://, or http:// on a private network")
        write_status(cfg.status_file, {"state": "error", "error": "bad Studio address"})
        return 1
    if not SHA_RE.match(secret):
        log.error("no device secret (%s); run beitlab-pi-link --init as root", cfg.secret_file)
        write_status(cfg.status_file, {"state": "error", "error": "no device secret"})
        return 1
    if os.geteuid() == 0:
        log.error("refusing to run as root; the service runs as beitlab-pi-link")
        return 1
    link = Link(cfg, Hub(url, secret))
    signal.signal(signal.SIGTERM, lambda *_: link.stop.set())
    signal.signal(signal.SIGINT, lambda *_: link.stop.set())
    log.info("beitlab-pi-link %s: %s as %s", VERSION, url, cfg.hostname)
    return link.run()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
