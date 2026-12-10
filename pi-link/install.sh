#!/bin/sh
# SPDX-License-Identifier: MIT
# Installs beitlab-pi-link on a Raspberry Pi (Raspberry Pi OS Bookworm or later; Pi 4 and 5) so that
# Beitlab Studio can send it programs and open a terminal on it. Run it on the Pi,
# as your Studio serves it:
#
#   curl -fsSL https://<studio>/v1/device/install/pi.sh | sudo sh
#   curl -fsSL https://<studio>/v1/device/install/pi.sh | sudo sh -s -- [options]
#
# or as a release asset (install-pi.sh), which does not know your Studio, so --url is required:
#
#   curl -fsSL <release>/install-pi.sh | sudo sh -s -- --url https://<studio> [options]
#
# Options:
#   --url URL              the Studio address (default: the Studio that served this script)
#   --terminal-user NAME   the account Studio's terminal opens (default: the account that ran sudo)
#   --no-terminal          no Studio terminal on this Pi
#   --uninstall            remove beitlab-pi-link (apt-get purge); installed again, the Pi is a new
#                          board for Studio
#
# Running it again upgrades in place and keeps the device secret, so Studio sees the same board.
# The whole script is one function, called on the last line with an end marker after the options:
# a download cut short runs nothing (a cut inside the last line leaves the marker out).

beitlab_pi_install() {
    # The last argument is the end marker of the last line; without it the download was cut short.
    last='' n=$#
    for arg do
        last=$arg
        shift
        [ "$n" -gt 1 ] && set -- "$@" "$arg"
        n=$((n - 1))
    done
    if [ "$last" != END-OF-BEITLAB-INSTALLER ]; then
        printf '%s\n' "beitlab-pi-link install: the installer download was cut short; nothing was done" >&2
        exit 1
    fi

    # Filled in by the Studio that serves this script (all but the package URL), or by the release
    # packaging (build-deb.py --release-assets: the Studio address stays empty, the package URL is
    # the release's). Each value is checked below against a strict pattern.
    STUDIO_URL='@STUDIO_URL@'
    PI_LINK_VERSION='@PI_LINK_VERSION@'
    PI_LINK_SHA256='@PI_LINK_SHA256@'
    PI_LINK_DEB_URL='@PI_LINK_DEB_URL@'
    # For the tests only (sudo clears the environment): a folder standing in for / and the wait.
    root=${BEITLAB_PI_INSTALL_ROOT:-}
    wait_s=${BEITLAB_PI_INSTALL_WAIT_S:-20}

    say() { printf '%s\n' "$*"; }
    fail() { printf 'beitlab-pi-link install: %s\n' "$*" >&2; exit 1; }
    usage() {
        say "Usage: curl -fsSL <studio>/v1/device/install/pi.sh | sudo sh -s -- [options]"
        say "  --url URL             the Studio address (required with the release's install-pi.sh)"
        say "  --terminal-user NAME  the account Studio's terminal opens (default: the one that ran sudo)"
        say "  --no-terminal         no Studio terminal on this Pi"
        say "  --uninstall           remove beitlab-pi-link (the Pi is then a new board for Studio)"
    }
    # The terminal user: an existing account with a login shell, never root or the beitlab accounts.
    # beitlab-pi-link --set-terminal-user checks it again, fully.
    user_ok() {
        case $1 in
            ''|-*|*[!A-Za-z0-9_.-]*) why="'$1' is not a valid user name"; return 1 ;;
            root|beitlab-job|beitlab-pi-link) why="$1 cannot be the terminal user"; return 1 ;;
        esac
        uid=$(id -u "$1" 2>/dev/null) || { why="there is no user $1 on this Pi"; return 1; }
        [ "$uid" != 0 ] || { why="$1 is root and cannot be the terminal user"; return 1; }
        shell=$(getent passwd "$1" | cut -d: -f7)
        case $shell in
            ''|*/nologin|*/false) why="$1 has no login shell"; return 1 ;;
        esac
        return 0
    }

    url='' term_user='' term_mode=default action=install
    while [ $# -gt 0 ]; do
        case $1 in
            --url) [ $# -ge 2 ] || fail "--url needs the Studio address"; url=$2; shift 2 ;;
            --url=*) url=${1#--url=}; shift ;;
            --terminal-user) [ $# -ge 2 ] || fail "--terminal-user needs a user name"
                term_user=$2; [ "$term_mode" = off ] && term_mode=conflict || term_mode=named; shift 2 ;;
            --terminal-user=*) term_user=${1#--terminal-user=}
                [ "$term_mode" = off ] && term_mode=conflict || term_mode=named; shift ;;
            --no-terminal) [ "$term_mode" = named ] && term_mode=conflict || term_mode=off; shift ;;
            --uninstall) action=uninstall; shift ;;
            -h|--help) usage; return 0 ;;
            *) usage >&2; fail "unknown option: $1" ;;
        esac
    done
    [ "$term_mode" != conflict ] || fail "use either --terminal-user or --no-terminal"

    [ "$(id -u)" = 0 ] || fail "run it as root: curl -fsSL <studio>/v1/device/install/pi.sh | sudo sh"
    command -v apt-get >/dev/null 2>&1 \
        || fail "this computer has no apt-get; use Raspberry Pi OS (Bookworm or later)"

    if [ "$action" = uninstall ]; then
        say "Removing beitlab-pi-link and its device secret. Installed again, this Pi is a new board for Studio."
        DEBIAN_FRONTEND=noninteractive apt-get purge -y beitlab-pi-link </dev/null \
            || fail "apt-get purge beitlab-pi-link failed"
        say "beitlab-pi-link is removed. In Studio, remove this board from My boards."
        return 0
    fi

    { command -v systemctl >/dev/null 2>&1 && [ -d "$root/run/systemd/system" ]; } \
        || fail "this computer does not run systemd; use Raspberry Pi OS (Bookworm or later)"
    command -v python3 >/dev/null 2>&1 \
        && python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' </dev/null \
        || fail "needs python3 3.9 or later (Raspberry Pi OS Bookworm or later)"

    # A placeholder nobody filled in holds an @, which no real value has: it counts as empty.
    served="this installer has no package version and checksum; use the one your Studio serves (curl -fsSL https://<studio>/v1/device/install/pi.sh | sudo sh) or the release's install-pi.sh"
    case $PI_LINK_VERSION in
        ''|[!0-9]*|*[!0-9A-Za-z.+~-]*) fail "$served" ;;
    esac
    case $PI_LINK_SHA256 in
        *[!0-9a-f]*) fail "$served" ;;
    esac
    [ ${#PI_LINK_SHA256} -eq 64 ] || fail "$served"
    # An address: https:// (or http:// on a lab network), then only A-Z a-z 0-9 . : / _ ~ % -
    url_ok() {
        case $1 in https://?*|http://?*) ;; *) return 1 ;; esac
        case $1 in *[!A-Za-z0-9.:/_~%-]*) return 1 ;; esac
        return 0
    }
    case $STUDIO_URL in *@*) STUDIO_URL='' ;; esac
    [ -z "$STUDIO_URL" ] || url_ok "$STUDIO_URL" || fail "the Studio address this installer holds is not valid"
    url=${url:-$STUDIO_URL}
    [ -n "$url" ] || fail "this installer does not know your Studio: add --url, as in curl -fsSL <...>/install-pi.sh | sudo sh -s -- --url https://<your studio>"
    while :; do case $url in */) url=${url%/} ;; *) break ;; esac; done
    url_ok "$url" || fail "the Studio address must be https://<host> (or http:// on a lab network), with no spaces, quotes, ?, # or @: $url"
    # The package: from the release when the installer names it (https only, the release's file
    # name), otherwise from the Studio.
    case $PI_LINK_DEB_URL in *@*) PI_LINK_DEB_URL='' ;; esac
    if [ -n "$PI_LINK_DEB_URL" ]; then
        case $PI_LINK_DEB_URL in
            https://?*/"beitlab-pi-link_${PI_LINK_VERSION}_all.deb") ;;
            *) fail "the package address this installer holds is not valid" ;;
        esac
        case $PI_LINK_DEB_URL in *[!A-Za-z0-9.:/_~%+-]*) fail "the package address this installer holds is not valid" ;; esac
        src=$PI_LINK_DEB_URL
    else
        src="$url/v1/device/install/beitlab-pi-link.deb"
    fi

    why=''
    case $term_mode in
        named) user_ok "$term_user" || fail "$why" ;;
        default)
            term_user=${SUDO_USER:-}
            if [ -n "$term_user" ] && ! user_ok "$term_user"; then
                say "Note: $why, so the Studio terminal stays as it was (add --terminal-user NAME to choose one)."
                term_user=''
            fi ;;
        off) term_user='' ;;
    esac

    tmp=$(mktemp -d) || fail "could not make a temporary folder"
    trap 'rm -rf "$tmp"' EXIT
    trap 'exit 1' HUP INT TERM
    chmod 0700 "$tmp"
    deb="beitlab-pi-link_${PI_LINK_VERSION}_all.deb"
    say "Downloading beitlab-pi-link $PI_LINK_VERSION from $src"
    if command -v curl >/dev/null 2>&1; then
        # -L: a release download redirects (GitHub to its file host); an https:// package stays on https.
        proto='=https,http'
        case $src in https://*) proto='=https' ;; esac
        curl -fsSL --proto "$proto" --proto-redir "$proto" -o "$tmp/$deb" "$src" </dev/null \
            || fail "could not download $src"
    elif command -v wget >/dev/null 2>&1; then
        wget -q -O "$tmp/$deb" "$src" </dev/null || fail "could not download $src"
    else
        fail "needs curl or wget to download the package"
    fi
    got=$(sha256sum "$tmp/$deb" </dev/null | cut -d' ' -f1)
    [ "$got" = "$PI_LINK_SHA256" ] \
        || fail "the downloaded package is not the one this Studio published (SHA-256 mismatch); nothing was installed"
    # Checked: apt's own download user may now read it (root's folder; nobody else can write in it).
    chmod 0755 "$tmp" && chmod 0644 "$tmp/$deb"

    say "Installing beitlab-pi-link $PI_LINK_VERSION"
    (cd "$tmp" && DEBIAN_FRONTEND=noninteractive apt-get install -y \
        -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold "./$deb" </dev/null) \
        || fail "apt-get install failed (above)"
    beitlab-pi-link --set-url "$url" >/dev/null </dev/null \
        || fail "the link refused the Studio address $url: use https://, or http:// on a private network"

    status=0
    if [ "$term_mode" = off ]; then
        beitlab-pi-link --clear-terminal-user >/dev/null </dev/null || fail "could not turn the terminal off"
    elif [ -n "$term_user" ]; then
        if ! beitlab-pi-link --set-terminal-user "$term_user" >/dev/null </dev/null; then
            say "The Studio terminal stays as it was: $term_user was refused (above)." >&2
            [ "$term_mode" = named ] && status=1
        fi
    fi

    # Started from the Studio terminal itself, restarting the terminal would end this install.
    inside=no
    if grep -qs 'beitlab-pi-terminal\.service' "$root/proc/self/cgroup"; then inside=yes; fi
    systemctl daemon-reload </dev/null || true
    systemctl enable beitlab-pi-link.service >/dev/null 2>&1 </dev/null || true
    systemctl restart beitlab-pi-link.service </dev/null \
        || fail "could not start beitlab-pi-link; see: journalctl -u beitlab-pi-link"
    term_file="$root/etc/beitlab-pi-link/terminal-user"
    if [ -s "$term_file" ]; then
        systemctl enable beitlab-pi-terminal.service >/dev/null 2>&1 </dev/null || true
        if [ "$inside" = yes ]; then
            say "You ran this from the Studio terminal: it moves to the new version once you disconnect."
        else
            systemctl restart beitlab-pi-terminal.service </dev/null \
                || fail "could not start beitlab-pi-terminal; see: journalctl -u beitlab-pi-terminal"
        fi
    elif [ "$inside" = yes ]; then
        systemctl disable beitlab-pi-terminal.service >/dev/null 2>&1 </dev/null || true
    else
        systemctl disable --now beitlab-pi-terminal.service >/dev/null 2>&1 </dev/null || true
    fi

    say "Waiting for the first heartbeat (up to $wait_s s)"
    status_file="$root/run/beitlab-pi-link/status"
    online=no i=0
    while :; do
        if grep -qs '^state=online$' "$status_file"; then online=yes; break; fi
        [ "$i" -lt "$wait_s" ] || break
        sleep 1
        i=$((i + 1))
    done

    say ""
    beitlab-pi-link --card </dev/null
    say ""
    if [ "$online" = yes ]; then
        say "Connected to $url."
    else
        state=$(grep -Es '^(state|error)=' "$status_file" | tr '\n' ' ')
        say "Not connected yet (${state:-no status}). See: systemctl status beitlab-pi-link; journalctl -u beitlab-pi-link"
    fi
    say "In Studio: My boards → Add board, with the hostname and the claim code above."
    # Run the same installer again: the release's (which needs --url) or the Studio's own.
    if [ -n "$PI_LINK_DEB_URL" ]; then
        again="curl -fsSL ${PI_LINK_DEB_URL%/*}/install-pi.sh | sudo sh -s -- --url $url"
    else
        again="curl -fsSL $url/v1/device/install/pi.sh | sudo sh -s --"
    fi
    if [ -s "$term_file" ]; then
        tu=$(cat "$term_file")
        say "Studio terminal: on, as $tu."
        say "Whoever controls the Studio account that claimed this Pi can act as $tu, and as root if $tu has sudo."
        say "Turn it off: $again --no-terminal"
    else
        say "Studio terminal: off. Turn it on: $again --terminal-user NAME"
    fi
    return "$status"
}

beitlab_pi_install "$@" END-OF-BEITLAB-INSTALLER
