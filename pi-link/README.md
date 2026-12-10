# beitlab-pi-link

Connects a Raspberry Pi 4 or 5 running Raspberry Pi OS (Bookworm or later) to beitlab Robotics
Studio. Once it is connected you can:

- send Python programs from Studio's editor to the Pi and run them;
- open a terminal on the Pi from your browser to manage it.

It is installed on the Pi, the robot's own computer. Nothing is installed on your computer.
MIT licence.

## Install

On the Pi, from a keyboard or over SSH (Raspberry Pi Imager can set up SSH for you), run the
following command. Replace the address with your Studio's; My boards in Studio shows this command
with the address already filled in.

```sh
curl -fsSL https://github.com/beitlab-inc/beitlab-os-milkv-duo-sdk/releases/download/pi-link-v0.2.0/install-pi.sh \
  | sudo sh -s -- --url https://<your studio>
```

The installer:

1. checks that the Pi has apt, systemd and Python 3.9 or later;
2. downloads the package and refuses it if its SHA-256 does not match the release;
3. installs it, sets your Studio's address and chooses the terminal user (below);
4. starts the link and waits up to 20 s for it to reach Studio;
5. prints the Pi's **board card**: its hostname, board type and claim code.

In Studio, open **My boards → Add board** and enter the hostname and the claim code.

The whole script is one function called on its last line, so a download that is cut short runs
nothing. Running it again upgrades the link in place, and Studio still sees the same board.

### Options

Options go after `--url`, for example `… | sudo sh -s -- --url https://<your studio> --no-terminal`.

| Option | |
| --- | --- |
| `--url URL` | your Studio's address (required) |
| `--terminal-user NAME` | the account the Studio terminal opens (default: the account that ran `sudo`) |
| `--no-terminal` | no Studio terminal on this Pi |
| `--uninstall` | remove the link and its device secret; installed again later, the Pi is a new board for Studio |

## What it does, and what it never does

- **It only connects outward.** The Pi connects out to your Studio over HTTPS. Plain HTTP is used
  only for a Studio on a private network. It never opens a listening port, and it ignores any
  proxy set in the environment.
- **Four actions, nothing else.** Studio can ask the Pi for its status, copy a Python program to
  it, run that program (for up to 10 minutes) and stop it. The Pi refuses and logs anything else.
  There is no way for Studio to run an arbitrary command.
- **Programs run in a separate account with no sudo.** They run as `beitlab-job`, which has no
  password, no sudo rule and no admin group. It is a member of `gpio`, `i2c` and `spi` where those
  groups exist. Programs run in their own folder, and they cannot read the device secret, the
  link's files or anyone's home folder.
- **Beitlab AI has no terminal.** Only a person can open the terminal.

## The Studio terminal

Studio's **Terminal** opens a real shell on the Pi, so you can manage it from the browser: apt,
raspi-config, systemctl and your robot's files.

- **Which account it uses.** The shell runs as one account you choose, the **terminal user**. By
  default this is the account that ran the installer with `sudo`; `--terminal-user NAME` picks
  another.
- **What that account must be.** It must exist and have a login shell. It can never be root or one
  of the link's own accounts.
- **It keeps its sudo.** The terminal user keeps whatever sudo you gave it.
- **The shell itself.** It opens in that user's home folder, with a minimal environment. Ctrl+C,
  the window size and UTF-8 all work.
- **When it closes.** The session ends when you disconnect, after 5 minutes without typing, or
  after 10 minutes in total.

> **Whoever controls the Studio account that claimed this Pi can act as the terminal user, and as
> root if that user has sudo.** Use `--no-terminal` (or `sudo beitlab-pi-link
> --clear-terminal-user`) on a Pi where you don't want that, or choose an account without sudo.

## Managing the link on the Pi

| Command | |
| --- | --- |
| `sudo beitlab-pi-link --card` | print the board card again |
| `sudo beitlab-pi-link --set-terminal-user NAME` / `--clear-terminal-user` | change the terminal user, or turn the terminal off |
| `systemctl status beitlab-pi-link beitlab-pi-terminal` | the link and the terminal service |
| `journalctl -u beitlab-pi-link` | the link's log |
| `sudo apt purge beitlab-pi-link` | remove it: the device secret goes, and installed again the Pi is a new board |

## Files

| Path | What |
| --- | --- |
| `/usr/bin/beitlab-pi-link` | the link |
| `/usr/lib/beitlab-pi-link/pi-job` | starts your programs as `beitlab-job` |
| `/lib/systemd/system/beitlab-pi-link.service` | the link's service |
| `/lib/systemd/system/beitlab-pi-terminal.service` | the terminal's service |
| `/etc/sudoers.d/beitlab-pi-link` | one rule: the link may start `pi-job` as `beitlab-job`, never anything as root |
| `/etc/beitlab-pi-link/` | `device-secret` (root only), `url`, `terminal-user` |
| `/var/lib/beitlab-pi-link/` | `staging/` (the link's), `jobs/` (the programs') |

## Building and testing

- **Build the package.** `python3 pi-link/build-deb.py` writes
  `pi-link/dist/beitlab-pi-link_<version>_all.deb` and `dist/install.sh`.
- **Build the release assets.** `python3 pi-link/build-deb.py --release-assets DIR` writes
  `install-pi.sh`, the package and `SHA256SUMS` for the GitHub release `pi-link-v<version>`.
- **Run the tests.** `python3 -m unittest discover -s pi-link/tests`, from the repository root.
  They run:
  - the link and the terminal against a fake Studio on localhost;
  - a real PTY as your own user;
  - the installer under `dash` with fake system tools.

  The install on Raspberry Pi OS, the terminal's switch to the terminal user and systemd's
  credentials are **not verified on hardware**.
