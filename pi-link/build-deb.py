#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Build the beitlab-pi-link .deb (Architecture: all) from this folder with dpkg-deb.

  python3 build-deb.py [--out DIR]     writes DIR/beitlab-pi-link_<version>_all.deb and DIR/install.sh
                                       (default dist/), and removes older packages from DIR

  python3 build-deb.py --release-assets DIR [--release-repo OWNER/REPO]
                                       writes the assets of the GitHub release pi-link-v<version>:
                                       DIR/beitlab-pi-link_<version>_all.deb, DIR/install-pi.sh and
                                       DIR/SHA256SUMS (older packages in DIR are removed)

DIR (--out) then holds exactly one package and the one-line installer (install.sh, with the
placeholders @STUDIO_URL@, @PI_LINK_VERSION@, @PI_LINK_SHA256@ and @PI_LINK_DEB_URL@; Studio's
Studio fills in the first three when it serves the installer at /v1/device/install/pi.sh and
leaves the package URL empty). The release's install-pi.sh has the version, the
SHA-256 and the release's package URL filled in and the Studio address empty, so it needs --url.

The package tree (every file owned by root):

  /usr/bin/beitlab-pi-link                      0755  the link
  /usr/lib/beitlab-pi-link/pi-job               0755  the job helper (runs as beitlab-job)
  /lib/systemd/system/beitlab-pi-link.service   0644  the link's unit
  /lib/systemd/system/beitlab-pi-terminal.service 0644  the terminal's unit
  /etc/sudoers.d/beitlab-pi-link                0440  beitlab-pi-link -> (beitlab-job) pi-job only
  /usr/share/doc/beitlab-pi-link/README.md      0644
  /usr/share/doc/beitlab-pi-link/copyright      0644  MIT

The maintainer scripts (debian/postinst, prerm, postrm) make the accounts and folders at install.
Standard library only; needs dpkg-deb (Debian, Ubuntu, Raspberry Pi OS).
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILES = (
    ("beitlab-pi-link.py", "usr/bin/beitlab-pi-link", 0o755),
    ("pi-job", "usr/lib/beitlab-pi-link/pi-job", 0o755),
    ("systemd/beitlab-pi-link.service", "lib/systemd/system/beitlab-pi-link.service", 0o644),
    ("systemd/beitlab-pi-terminal.service", "lib/systemd/system/beitlab-pi-terminal.service", 0o644),
    ("sudoers", "etc/sudoers.d/beitlab-pi-link", 0o440),
    ("README.md", "usr/share/doc/beitlab-pi-link/README.md", 0o644),
    ("../LICENSE", "usr/share/doc/beitlab-pi-link/copyright", 0o644),
)
CONTROL = (("control", 0o644), ("conffiles", 0o644), ("postinst", 0o755), ("prerm", 0o755),
           ("postrm", 0o755))


def version() -> str:
    m = re.search(r'^VERSION = "([0-9][0-9A-Za-z.+~-]*)"$', (HERE / "beitlab-pi-link.py").read_text(), re.M)
    if not m:
        raise SystemExit("build-deb: no VERSION in beitlab-pi-link.py")
    return m.group(1)


def stage(root: Path) -> str:
    """Write the package tree under `root`; returns the version."""
    ver = version()
    for src, dest, mode in FILES:
        target = root / dest
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(HERE / src, target)
        target.chmod(mode)
    debian = root / "DEBIAN"
    debian.mkdir()
    for name, mode in CONTROL:
        text = (HERE / "debian" / name).read_text().replace("@VERSION@", ver)
        (debian / name).write_text(text)
        (debian / name).chmod(mode)
    for d in [p for p in root.rglob("*") if p.is_dir()] + [root]:
        d.chmod(0o755)
    return ver


def build(out: Path) -> Path:
    dpkg = shutil.which("dpkg-deb")
    if dpkg is None:
        raise SystemExit("build-deb: needs dpkg-deb")
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "pkg"
        root.mkdir()
        ver = stage(root)
        deb = out / f"beitlab-pi-link_{ver}_all.deb"
        subprocess.run([dpkg, "--root-owner-group", "-Zxz", "--build", str(root), str(deb)],  # noqa: S603
                       check=True, stdout=subprocess.DEVNULL)
    # Studio serves the one package in DIR: older ones go.
    for old in out.glob("beitlab-pi-link_*_all.deb"):
        if old != deb:
            old.unlink()
    installer = out / "install.sh"
    shutil.copyfile(HERE / "install.sh", installer)
    installer.chmod(0o644)
    return deb


RELEASE_REPO = "beitlab-inc/beitlab-os-milkv-duo-sdk"
PLACEHOLDERS = ("@STUDIO_URL@", "@PI_LINK_VERSION@", "@PI_LINK_SHA256@", "@PI_LINK_DEB_URL@")
# The values go between single quotes in a shell script: only these characters, ever.
SAFE = {"@STUDIO_URL@": re.compile(r"(https?://[A-Za-z0-9.:/_~%-]+)?"),
        "@PI_LINK_VERSION@": re.compile(r"[0-9][0-9A-Za-z.+~-]*"),
        "@PI_LINK_SHA256@": re.compile(r"[0-9a-f]{64}"),
        "@PI_LINK_DEB_URL@": re.compile(r"(https://[A-Za-z0-9.:/_~%+-]+)?")}


def fill_installer(values: dict[str, str]) -> str:
    """install.sh with every placeholder replaced by a checked value (empty allowed where the
    installer allows it)."""
    text = (HERE / "install.sh").read_text()
    for name in PLACEHOLDERS:
        value = values.get(name, "")
        if not SAFE[name].fullmatch(value):
            raise ValueError(f"build-deb: {name} value {value!r} is not allowed")
        if text.count(name) != 1:
            raise ValueError(f"build-deb: install.sh must hold {name} once")
        text = text.replace(name, value)
    return text


def release_assets(out: Path, repo: str = RELEASE_REPO) -> list[Path]:
    """The GitHub release pi-link-v<version>: the package, install-pi.sh and SHA256SUMS."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError(f"build-deb: bad repository {repo!r}")
    deb = build(out)
    (out / "install.sh").unlink()  # the template is for the dist/ a Studio serves, not the release
    ver = version()
    sha = hashlib.sha256(deb.read_bytes()).hexdigest()
    url = f"https://github.com/{repo}/releases/download/pi-link-v{ver}/{deb.name}"
    installer = out / "install-pi.sh"
    installer.write_text(fill_installer({"@PI_LINK_VERSION@": ver, "@PI_LINK_SHA256@": sha,
                                         "@PI_LINK_DEB_URL@": url}))
    installer.chmod(0o644)
    sums = out / "SHA256SUMS"
    sums.write_text("".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n"
                            for p in (deb, installer)))
    sums.chmod(0o644)
    return [deb, installer, sums]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=HERE / "dist")
    parser.add_argument("--release-assets", type=Path, metavar="DIR",
                        help="write the GitHub release assets to DIR instead")
    parser.add_argument("--release-repo", default=RELEASE_REPO, metavar="OWNER/REPO")
    args = parser.parse_args(argv[1:])
    if args.release_assets:
        for path in release_assets(args.release_assets, args.release_repo):
            print(path)
        return 0
    print(build(args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
