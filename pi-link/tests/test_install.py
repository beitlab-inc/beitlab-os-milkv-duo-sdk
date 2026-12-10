"""The one-line installer (install.sh) under dash, against fake apt-get,
systemctl, curl, wget, id and getent, with a folder standing in for / and the real link behind the
fake package. Every external program it may call is a fake or an allowlisted real tool (PATH holds
nothing else), so nothing on this host is installed or started.

Host results only: the install on Raspberry Pi OS is **not verified on hardware**.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_pi_link import LINK, ME

HERE = Path(__file__).resolve().parents[1]
INSTALL = HERE / "install.sh"
LINK_PATH = HERE / "beitlab-pi-link.py"
DASH = shutil.which("dash")
URL = "https://studio.example.org"
END = "END-OF-BEITLAB-INSTALLER"
DEB_BYTES = b"!<arch>\nnot a real package, the fake apt-get only checks it is there\n"
# Real tools the installer may use besides the fakes (dash builtins cover the rest).
REAL_TOOLS = ("cat", "chmod", "cp", "cut", "dirname", "env", "grep", "mkdir", "mktemp", "rm", "sed",
              "sha256sum", "sleep", "tr", "awk", "touch")

FAKE_ID = """#!/bin/sh
# id -u: the installer's root check (FAKE_UID); id -u NAME: the fake passwd.
if [ $# -eq 1 ] && [ "$1" = -u ]; then echo "${FAKE_UID:-0}"; exit 0; fi
if [ $# -eq 2 ] && [ "$1" = -u ]; then
    awk -F: -v n="$2" '$1 == n { print $3; f = 1 } END { exit !f }' "$FAKE_PASSWD"; exit
fi
exit 1
"""
FAKE_GETENT = """#!/bin/sh
[ "$1" = passwd ] || exit 2
awk -F: -v n="$2" '$1 == n { print; f = 1 } END { exit !f }' "$FAKE_PASSWD"
"""
FAKE_DOWNLOAD = """#!/bin/sh
# {name}: copies FAKE_DEB to the -o/-O target; logs the URL and the target.
echo "$*" >> "$FAKE_LOG.args"
target='' url=''
while [ $# -gt 0 ]; do
    case $1 in -o|-O) target=$2; shift 2 ;; -*) shift ;; *) url=$1; shift ;; esac
done
echo "{name} $url -> $target" >> "$FAKE_LOG"
cp "$FAKE_DEB" "$target"
"""
FAKE_APT = """#!/bin/sh
# Stands in for apt-get and the package's maintainer scripts. Reads stdin as a real apt-get may:
# the installer must give it /dev/null, or the rest of a piped script would be eaten.
cat > /dev/null
bin=$(dirname "$0")
case $1 in
    install)
        for last in "$@"; do :; done
        echo "apt-get $1 $2 $last mode=$(stat -c %a "$last") dir=$(stat -c %a .)" >> "$FAKE_LOG"
        [ -f "$last" ] || exit 100
        cat > "$bin/beitlab-pi-link" <<EOF
#!/bin/sh
exec {py} -I {link} "\\$@"
EOF
        chmod 755 "$bin/beitlab-pi-link"
        mkdir -p "$BEITLAB_PI_INSTALL_ROOT/etc/beitlab-pi-link"
        "$bin/beitlab-pi-link" --init > /dev/null ;;
    purge)
        echo "apt-get $*" >> "$FAKE_LOG"
        rm -rf "$BEITLAB_PI_INSTALL_ROOT/etc/beitlab-pi-link" "$bin/beitlab-pi-link" ;;
    *) echo "apt-get $*" >> "$FAKE_LOG"; exit 100 ;;
esac
"""
FAKE_SYSTEMCTL = """#!/bin/sh
cat > /dev/null
echo "systemctl $*" >> "$FAKE_LOG"
# The link's first heartbeat, when the hub answers (FAKE_ONLINE=1).
if [ "$1" = restart ] && [ "$2" = beitlab-pi-link.service ] && [ "${FAKE_ONLINE:-1}" = 1 ]; then
    mkdir -p "$BEITLAB_PI_INSTALL_ROOT/run/beitlab-pi-link"
    printf 'state=online\\nclaimed=no\\n' > "$BEITLAB_PI_INSTALL_ROOT/run/beitlab-pi-link/status"
fi
exit 0
"""


RELEASE_DEB = ("https://github.com/beitlab-inc/beitlab-os-milkv-duo-sdk/releases/download/"
               f"pi-link-v{LINK.VERSION}/beitlab-pi-link_{LINK.VERSION}_all.deb")


def served(version: str = LINK.VERSION, sha: str | None = None, url: str = URL,
           deb_url: str | None = "") -> str:
    """install.sh as a Studio serves it: Studio address, version and SHA-256 filled in, the package
    URL empty (or, with deb_url=None, left unfilled)."""
    text = INSTALL.read_text()
    for name in ("@STUDIO_URL@", "@PI_LINK_VERSION@", "@PI_LINK_SHA256@", "@PI_LINK_DEB_URL@"):
        assert text.count(name) == 1, name
    text = (text.replace("@STUDIO_URL@", url).replace("@PI_LINK_VERSION@", version)
            .replace("@PI_LINK_SHA256@", sha if sha is not None else hashlib.sha256(DEB_BYTES).hexdigest()))
    return text if deb_url is None else text.replace("@PI_LINK_DEB_URL@", deb_url)


def build_module():
    spec = importlib.util.spec_from_file_location("build_deb", HERE / "build-deb.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(DASH, "needs dash")
class Installer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "root"
        (self.root / "run/systemd/system").mkdir(parents=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for tool in REAL_TOOLS + ("stat",):
            real = shutil.which(tool)
            assert real, tool
            (self.bin / tool).symlink_to(real)
        (self.bin / "python3").symlink_to(sys.executable)
        fakes = {"id": FAKE_ID, "getent": FAKE_GETENT, "curl": FAKE_DOWNLOAD.format(name="curl"),
                 "wget": FAKE_DOWNLOAD.format(name="wget"), "systemctl": FAKE_SYSTEMCTL,
                 "apt-get": FAKE_APT.format(py=shlex.quote(sys.executable), link=shlex.quote(str(LINK_PATH)))}
        for name, text in fakes.items():
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        self.log = self.tmp / "calls.log"
        self.deb = self.tmp / "pkg.deb"
        self.deb.write_bytes(DEB_BYTES)
        home = self.tmp / "home"
        home.mkdir()
        (self.tmp / "passwd").write_text(
            "root:x:0:0:root:/root:/bin/sh\n"
            f"{ME}:x:{os.getuid()}:{os.getgid()}::{home}:/bin/sh\n"
            "pi:x:4242:4242::/home/pi:/bin/sh\n"
            "toor:x:0:4243::/root:/bin/sh\n"
            "daemon:x:1:1::/usr/sbin:/usr/sbin/nologin\n"
            "nosh:x:4244:4244::/home/nosh:/bin/false\n"
            "beitlab-pi-link:x:997:997::/var/lib/beitlab-pi-link:/usr/sbin/nologin\n"
            "beitlab-job:x:998:998::/var/lib/beitlab-pi-link/jobs:/usr/sbin/nologin\n")
        (self.tmp / "shells").write_text("/bin/sh\n/bin/bash\n")
        (self.tmp / "model").write_bytes(b"Raspberry Pi 5 Model B Rev 1.0\x00")
        etc = self.root / "etc/beitlab-pi-link"
        self.env = {
            "PATH": str(self.bin), "HOME": str(self.tmp), "TMPDIR": str(self.tmp), "LANG": "C.UTF-8",
            "SUDO_USER": "pi",
            "BEITLAB_PI_INSTALL_ROOT": str(self.root), "BEITLAB_PI_INSTALL_WAIT_S": "2",
            "FAKE_LOG": str(self.log), "FAKE_DEB": str(self.deb), "FAKE_PASSWD": str(self.tmp / "passwd"),
            # The link behind the fake package, with this test's folders.
            "BEITLAB_PI_LINK_URL_FILE": str(etc / "url"),
            "BEITLAB_PI_LINK_SECRET_FILE": str(etc / "device-secret"),
            "BEITLAB_PI_LINK_SECRET_STORE": str(etc / "device-secret"),
            "BEITLAB_PI_LINK_TERMINAL_USER_FILE": str(etc / "terminal-user"),
            "BEITLAB_PI_LINK_PASSWD_FILE": str(self.tmp / "passwd"),
            "BEITLAB_PI_LINK_SHELLS_FILE": str(self.tmp / "shells"),
            "BEITLAB_PI_LINK_MODEL_FILE": str(self.tmp / "model"),
            "BEITLAB_PI_LINK_HOSTNAME": "robot-pi",
        }
        self.etc = etc

    def run_script(self, *args, script=None, env=None, piped=True):
        """`curl ... | sudo sh -s -- ARGS`: the script on dash's stdin."""
        text = served() if script is None else script
        env = dict(self.env, **(env or {}))
        if piped:
            cmd, stdin = [DASH, "-s", "--", *args], text.encode()
        else:
            path = self.tmp / "install.sh"
            path.write_text(text)
            cmd, stdin = [DASH, str(path), *args], b""
        res = subprocess.run(cmd, input=stdin, capture_output=True, env=env, timeout=60, cwd=self.tmp)
        res.out = res.stdout.decode() + res.stderr.decode()
        return res

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def secret(self) -> str:
        return (self.etc / "device-secret").read_text()

    # -- the whole install --

    def test_install(self):
        res = self.run_script()
        self.assertEqual(res.returncode, 0, res.out)
        calls = self.calls()
        self.assertEqual(calls[0].split(" -> ")[0], f"curl {URL}/v1/device/install/beitlab-pi-link.deb")
        # Checked, then installed from the temporary folder by its relative name.
        self.assertEqual(calls[1],
                         f"apt-get install -y ./beitlab-pi-link_{LINK.VERSION}_all.deb mode=644 dir=755")
        self.assertIn("systemctl enable beitlab-pi-link.service", calls)
        self.assertIn("systemctl restart beitlab-pi-link.service", calls)
        self.assertIn("systemctl enable beitlab-pi-terminal.service", calls)
        self.assertIn("systemctl restart beitlab-pi-terminal.service", calls)
        self.assertEqual((self.etc / "url").read_text(), URL + "\n")
        self.assertEqual((self.etc / "terminal-user").read_text(), "pi\n")
        self.assertEqual(oct((self.etc / "terminal-user").stat().st_mode & 0o777), "0o644")
        self.assertRegex(self.secret(), r"^[0-9a-f]{64}\n$")
        code = LINK.claim_code(self.secret().strip())
        self.assertIn(f"Claim code:  {code}", res.out)
        self.assertIn("Hostname:    robot-pi", res.out)
        self.assertIn("Raspberry Pi 5 Model B", res.out)
        self.assertIn("Connected to https://studio.example.org.", res.out)
        self.assertIn("In Studio: My boards → Add board", res.out)
        self.assertIn("Studio terminal: on, as pi.", res.out)
        self.assertIn("Whoever controls the Studio account that claimed this Pi can act as pi, and as root "
                      "if pi has sudo.", res.out)
        # The temporary folder is gone.
        target = Path(calls[0].split(" -> ")[1])
        self.assertFalse(target.parent.exists())

    def test_second_run_upgrades_and_keeps_the_secret(self):
        self.assertEqual(self.run_script().returncode, 0)
        first = self.secret()
        res = self.run_script()
        self.assertEqual(res.returncode, 0, res.out)
        self.assertEqual(self.secret(), first)  # the same board for Studio
        self.assertEqual(sum(c.startswith("apt-get install") for c in self.calls()), 2)
        self.assertFalse(any("purge" in c for c in self.calls()))
        self.assertIn(f"Claim code:  {LINK.claim_code(first.strip())}", res.out)

    def test_plain_file_run_works_too(self):
        res = self.run_script(piped=False)
        self.assertEqual(res.returncode, 0, res.out)

    def test_wget_when_there_is_no_curl(self):
        (self.bin / "curl").unlink()
        res = self.run_script()
        self.assertEqual(res.returncode, 0, res.out)
        self.assertTrue(self.calls()[0].startswith(f"wget {URL}/v1/device/install/beitlab-pi-link.deb"))

    def test_no_heartbeat_yet_is_said(self):
        res = self.run_script(env={"FAKE_ONLINE": "0", "BEITLAB_PI_INSTALL_WAIT_S": "1"})
        self.assertEqual(res.returncode, 0, res.out)
        self.assertIn("Not connected yet", res.out)
        self.assertIn("journalctl -u beitlab-pi-link", res.out)

    def test_package_url_placeholder_may_stay_unfilled(self):
        res = self.run_script(script=served(deb_url=None))
        self.assertEqual(res.returncode, 0, res.out)
        self.assertTrue(self.calls()[0].startswith(f"curl {URL}/v1/device/install/beitlab-pi-link.deb"))
        args = (self.tmp / "calls.log.args").read_text()
        self.assertIn("-fsSL --proto =https --proto-redir =https", args)

    # -- the GitHub release's install-pi.sh: no Studio address, the package from the release --

    def test_release_installer_needs_url(self):
        script = served(url="", deb_url=RELEASE_DEB)
        res = self.run_script(script=script)
        self.assertEqual(res.returncode, 1)
        self.assertIn("this installer does not know your Studio: add --url", res.out)
        self.assertEqual(self.calls(), [])
        res = self.run_script("--url", "https://my.studio.example", script=script)
        self.assertEqual(res.returncode, 0, res.out)
        self.assertEqual(self.calls()[0].split(" -> ")[0], f"curl {RELEASE_DEB}")
        self.assertIn("--proto =https --proto-redir =https", (self.tmp / "calls.log.args").read_text())
        self.assertEqual((self.etc / "url").read_text(), "https://my.studio.example\n")
        self.assertIn("Connected to https://my.studio.example.", res.out)

    def test_lab_studio_over_http_may_redirect_within_http_and_https(self):
        res = self.run_script(script=served(url="http://192.168.0.10:8090"))
        self.assertEqual(res.returncode, 0, res.out)
        self.assertIn("--proto =https,http --proto-redir =https,http",
                      (self.tmp / "calls.log.args").read_text())

    def test_bad_package_url_is_refused(self):
        for deb_url in ("http://github.com/x/beitlab-pi-link_0.2.0_all.deb",
                        "https://github.com/x/beitlab-pi-link_0.1.0_all.deb",
                        "https://github.com/x/other.deb",
                        "https://github.com/x y/beitlab-pi-link_0.2.0_all.deb",
                        "https://github.com/$(id)/beitlab-pi-link_0.2.0_all.deb",
                        "https://github.com/x?y=/beitlab-pi-link_0.2.0_all.deb",
                        "file:///beitlab-pi-link_0.2.0_all.deb"):
            with self.subTest(deb_url=deb_url):
                res = self.run_script("--url", URL, script=served(url="", deb_url=deb_url))
                self.assertEqual(res.returncode, 1, res.out)
                self.assertIn("package address", res.out)
                self.assertEqual(self.calls(), [])

    def test_bad_studio_address_in_the_installer_is_refused(self):
        # (An address holding an @ counts as not filled in; --url then gives it.)
        for url in ("https://studio example", "https://x/$(id)", "ftp://x", "https:/x", "https://x/a,b"):
            with self.subTest(url=url):
                res = self.run_script("--url", URL, script=served(url=url))
                self.assertEqual(res.returncode, 1, res.out)
                self.assertEqual(self.calls(), [])

    @unittest.skipUnless(shutil.which("dpkg-deb"), "needs dpkg-deb")
    def test_release_assets(self):
        """build-deb.py --release-assets: the package, install-pi.sh (version, SHA-256 and the
        release's package URL filled in, no Studio address) and SHA256SUMS; the installer works with
        that very package."""
        build = build_module()
        out = self.tmp / "release"
        out.mkdir()
        (out / "beitlab-pi-link_0.1.0_all.deb").write_bytes(b"old")
        paths = build.release_assets(out)
        deb = out / f"beitlab-pi-link_{LINK.VERSION}_all.deb"
        self.assertEqual(paths, [deb, out / "install-pi.sh", out / "SHA256SUMS"])
        self.assertEqual(sorted(p.name for p in out.iterdir()), sorted(p.name for p in paths))
        sums = (out / "SHA256SUMS").read_text().splitlines()
        self.assertEqual(len(sums), 2)
        for line in sums:
            digest, name = line.split("  ")
            self.assertEqual(hashlib.sha256((out / name).read_bytes()).hexdigest(), digest)
        script = (out / "install-pi.sh").read_text()
        self.assertNotIn("@", script.split("PI_LINK_DEB_URL='")[1].split("'")[0])
        for name in ("@STUDIO_URL@", "@PI_LINK_VERSION@", "@PI_LINK_SHA256@", "@PI_LINK_DEB_URL@"):
            self.assertNotIn(name, script)
        self.assertIn("STUDIO_URL=''", script)
        self.assertIn(f"PI_LINK_DEB_URL='{RELEASE_DEB}'", script)
        self.assertIn(f"PI_LINK_SHA256='{hashlib.sha256(deb.read_bytes()).hexdigest()}'", script)
        env = {"FAKE_DEB": str(deb)}
        res = self.run_script(script=script, env=env)
        self.assertEqual(res.returncode, 1)
        self.assertIn("does not know your Studio", res.out)
        res = self.run_script("--url", URL, script=script, env=env)
        self.assertEqual(res.returncode, 0, res.out)
        self.assertEqual(self.calls()[0].split(" -> ")[0], f"curl {RELEASE_DEB}")

    def test_build_fills_only_safe_values(self):
        build = build_module()
        good = {"@PI_LINK_VERSION@": "0.2.0", "@PI_LINK_SHA256@": "a" * 64, "@PI_LINK_DEB_URL@": RELEASE_DEB}
        self.assertIn("STUDIO_URL=''", build.fill_installer(good))
        for name, bad in (("@PI_LINK_VERSION@", "0.2.0'; id; '"), ("@PI_LINK_SHA256@", "A" * 64),
                          ("@PI_LINK_DEB_URL@", "https://x/'a'"), ("@PI_LINK_DEB_URL@", "http://x/y.deb"),
                          ("@STUDIO_URL@", "https://x y"), ("@STUDIO_URL@", "https://x/$(id)")):
            with self.subTest(name=name, bad=bad), self.assertRaises(ValueError):
                build.fill_installer(good | {name: bad})
        with self.assertRaises(ValueError):
            build.release_assets(self.tmp / "r", repo="evil repo/x")

    # -- refusals --

    def test_cut_off_script_runs_nothing(self):
        text = served()
        lines = text.splitlines(keepends=True)
        self.assertEqual(lines[-1], f'beitlab_pi_install "$@" {END}\n')
        # Cuts through the body, and at every byte of the last line (the call with its end marker).
        start = len(text) - len(lines[-1])
        cuts = [len(text) // 4, len(text) // 2, 3 * len(text) // 4, start - 2]
        cuts += list(range(start, len(text) - 1))
        for cut in cuts:
            for args in ([], ["--uninstall"], ["--no-terminal"]):
                with self.subTest(cut=cut, tail=text[start:cut], args=args):
                    self.run_script(*args, script=text[:cut])
                    self.assertEqual(self.calls(), [])
                    self.assertFalse(self.etc.exists())
        # The whole last line, with or without its newline, runs.
        self.assertEqual(self.run_script(script=text[:-1]).returncode, 0)

    def test_only_the_function_and_its_call_are_outside_comments(self):
        inside = False
        for line in INSTALL.read_text().splitlines():
            if line.startswith("beitlab_pi_install() {"):
                inside = True
            elif line == "}":
                inside = False
            elif not inside:
                call = f'beitlab_pi_install "$@" {END}'
                self.assertTrue(line == "" or line.startswith("#") or line == call, line)

    def test_hash_mismatch_is_refused(self):
        res = self.run_script(script=served(sha="b" * 64))
        self.assertEqual(res.returncode, 1)
        self.assertIn("SHA-256 mismatch", res.out)
        self.assertEqual(len(self.calls()), 1)  # downloaded, never installed
        self.assertFalse(Path(self.calls()[0].split(" -> ")[1]).parent.exists())
        self.assertFalse(self.etc.exists())

    def test_not_served_by_a_studio_is_refused(self):
        raw = INSTALL.read_text()
        for args in ([], ["--url", URL]):
            with self.subTest(args=args):
                res = self.run_script(*args, script=raw)
                self.assertEqual(res.returncode, 1)
                self.assertIn("no package version and checksum", res.out)
                self.assertEqual(self.calls(), [])
        # A Studio that filled in the package but not its address: --url gives it.
        res = self.run_script(script=served(url="@STUDIO_URL@"))
        self.assertIn("does not know your Studio: add --url", res.out)
        res = self.run_script("--url", "https://other.example.org/", script=served(url="@STUDIO_URL@"))
        self.assertEqual(res.returncode, 0, res.out)
        self.assertEqual((self.etc / "url").read_text(), "https://other.example.org\n")

    def test_bad_values_are_refused(self):
        for script, args in ((served(version="0.2.0 x"), []), (served(version="@PI_LINK_VERSION@"), []),
                             (served(sha="A" * 64), []), (served(sha="a" * 63), []),
                             (served(), ["--url", "ftp://studio.example.org"]),
                             (served(), ["--url", "https://studio.example.org/x'y"]),
                             (served(), ["--url", "https://studio.example.org/?a=b"]),
                             (served(), ["--bogus"]), (served(), ["--url"])):
            with self.subTest(args=args):
                res = self.run_script(*args, script=script)
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(self.calls(), [])

    def test_link_refuses_a_public_http_address(self):
        res = self.run_script("--url", "http://8.8.8.8")
        self.assertEqual(res.returncode, 1)
        self.assertIn("refused the Studio address", res.out)
        self.assertFalse((self.etc / "url").exists())

    def test_needs_root_apt_systemd_and_python(self):
        res = self.run_script(env={"FAKE_UID": "1000"})
        self.assertIn("run it as root", res.out)
        os.rmdir(self.root / "run/systemd/system")
        res = self.run_script()
        self.assertIn("does not run systemd", res.out)
        (self.bin / "apt-get").unlink()
        res = self.run_script()
        self.assertIn("no apt-get", res.out)
        self.assertEqual(self.calls(), [])

    # -- the terminal user --

    def test_terminal_user_defaults_to_the_sudo_user(self):
        res = self.run_script(env={"SUDO_USER": ME})
        self.assertEqual(res.returncode, 0, res.out)
        self.assertEqual((self.etc / "terminal-user").read_text(), f"{ME}\n")

    def test_terminal_user_named(self):
        res = self.run_script("--terminal-user", ME)
        self.assertEqual(res.returncode, 0, res.out)
        self.assertEqual((self.etc / "terminal-user").read_text(), f"{ME}\n")
        res = self.run_script(f"--terminal-user={ME}")
        self.assertEqual(res.returncode, 0, res.out)

    def test_terminal_user_never_root_or_the_beitlab_accounts(self):
        for name in ("root", "toor", "beitlab-job", "beitlab-pi-link", "daemon", "nosh", "nobody-here",
                     "-x", "a b", "pi;id"):
            with self.subTest(name=name):
                res = self.run_script("--terminal-user", name)
                self.assertEqual(res.returncode, 1, res.out)
                self.assertEqual(self.calls(), [])  # refused before anything is downloaded
                self.assertFalse(self.etc.exists())

    def test_a_sudo_user_that_cannot_be_the_terminal_user_leaves_it_off(self):
        for name in ("root", "daemon", ""):
            with self.subTest(name=name):
                res = self.run_script(env={"SUDO_USER": name})
                self.assertEqual(res.returncode, 0, res.out)
                self.assertFalse((self.etc / "terminal-user").exists())
                self.assertIn("Studio terminal: off", res.out)
                self.assertIn("systemctl disable --now beitlab-pi-terminal.service", self.calls())
                self.assertNotIn("systemctl restart beitlab-pi-terminal.service", self.calls())
                self.log.unlink(missing_ok=True)

    def test_the_link_checks_the_terminal_user_again(self):
        """A shell the installer accepts but the link does not (not in /etc/shells): the link stays
        installed, the terminal stays off, and a named user makes the run fail."""
        with open(self.tmp / "passwd", "a") as f:
            f.write("oddsh:x:4245:4245::/home/oddsh:/bin/cat\n")
        res = self.run_script("--terminal-user", "oddsh")
        self.assertEqual(res.returncode, 1, res.out)
        self.assertIn("oddsh has no login shell", res.out)
        self.assertFalse((self.etc / "terminal-user").exists())
        self.assertIn("systemctl restart beitlab-pi-link.service", self.calls())

    def test_no_terminal(self):
        self.assertEqual(self.run_script().returncode, 0)
        self.assertTrue((self.etc / "terminal-user").exists())
        self.log.unlink()
        res = self.run_script("--no-terminal")
        self.assertEqual(res.returncode, 0, res.out)
        self.assertFalse((self.etc / "terminal-user").exists())
        self.assertIn("systemctl disable --now beitlab-pi-terminal.service", self.calls())
        self.assertNotIn("systemctl enable beitlab-pi-terminal.service", self.calls())
        self.assertIn("Studio terminal: off", res.out)
        self.assertIn("Terminal:    off", res.out)
        self.assertNotIn("can act as", res.out)
        res = self.run_script("--no-terminal", "--terminal-user", "pi")
        self.assertIn("either --terminal-user or --no-terminal", res.out)

    def test_rerun_without_a_sudo_user_keeps_the_terminal_user(self):
        self.assertEqual(self.run_script().returncode, 0)
        res = self.run_script(env={"SUDO_USER": ""})
        self.assertEqual(res.returncode, 0, res.out)
        self.assertEqual((self.etc / "terminal-user").read_text(), "pi\n")

    def test_run_from_the_studio_terminal_does_not_end_itself(self):
        proc = self.root / "proc/self"
        proc.mkdir(parents=True)
        (proc / "cgroup").write_text("0::/system.slice/beitlab-pi-terminal.service\n")
        res = self.run_script()
        self.assertEqual(res.returncode, 0, res.out)
        self.assertIn("systemctl enable beitlab-pi-terminal.service", self.calls())
        self.assertNotIn("systemctl restart beitlab-pi-terminal.service", self.calls())
        self.assertIn("once you disconnect", res.out)

    # -- uninstall --

    def test_uninstall(self):
        self.assertEqual(self.run_script().returncode, 0)
        self.log.unlink()
        # Works with any copy of the script, served or not.
        res = self.run_script("--uninstall", script=INSTALL.read_text())
        self.assertEqual(res.returncode, 0, res.out)
        self.assertEqual(self.calls(), ["apt-get purge -y beitlab-pi-link"])
        self.assertFalse(self.etc.exists())
        self.assertIn("new board for Studio", res.out)


if __name__ == "__main__":
    unittest.main()
