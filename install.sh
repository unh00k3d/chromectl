#!/bin/sh
# Installs chromectl on macOS and Linux:
#
#   curl -fsSL https://raw.githubusercontent.com/unh00k3d/chromectl/master/install.sh | sh
#   curl -fsSL https://raw.githubusercontent.com/unh00k3d/chromectl/master/install.sh | sh -s -- --yes
#
# It downloads the wheel and the native front-end of a GitHub release, puts them in
# ~/.chromectl/venv and ~/.chromectl/bin, and starts `chromectl setup`, which asks before
# it changes anything else. If pipx or uv installed chromectl before, that one is
# updated instead. No root, nothing outside your home directory.
set -eu

REPO="https://github.com/unh00k3d/chromectl"
BIN="${HOME:?}/.chromectl/bin"
VENV="${HOME:?}/.chromectl/venv"
MIN_PYTHON="3.10"

usage() {
    cat <<USAGE
Install or update chromectl.

  --version X.Y.Z   install this release instead of the latest (or CHROMECTL_VERSION)
  --yes             take the suggested answer to every question of the setup
  --no-setup        only install; do not start \`chromectl setup\`
  --from DIR        install built files instead of a release (DIR/*.whl and DIR/cx/)
  --help            this text
USAGE
}

say() { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}
have() { command -v "$1" >/dev/null 2>&1; }

fetch() { # URL FILE
    if have curl; then
        curl -fsSL --retry 2 -o "$2" "$1"
    else
        wget -qO "$2" "$1"
    fi
}

# The page of the latest release redirects to its tag. (The API would do too, but limits requests.)
latest_version() {
    if have curl; then
        url=$(curl -fsSLI -o /dev/null -w '%{url_effective}' "$REPO/releases/latest") || url=""
    else
        url=$(wget -S --spider "$REPO/releases/latest" 2>&1 | sed -n 's/^ *[Ll]ocation: *\([^ ]*\).*/\1/p' | tail -n 1) || url=""
    fi
    printf '%s\n' "$url" | tr -d '\r' | sed -n 's|.*/releases/tag/v\([0-9][0-9.]*\).*|\1|p'
}

sha256() {
    if have sha256sum; then
        sha256sum "$1" | cut -d ' ' -f 1
    elif have shasum; then
        shasum -a 256 "$1" | cut -d ' ' -f 1
    else
        openssl dgst -sha256 "$1" | sed 's/.* //'
    fi
}

# The name of the native front-end for this machine, as build_client.sh writes it.
asset_name() {
    case "$(uname -s)" in
        Linux) os=linux ;;
        *) os=darwin ;;
    esac
    case "$(uname -m)" in
        x86_64 | amd64) printf 'cx-%s-amd64' "$os" ;;
        aarch64 | arm64) printf 'cx-%s-arm64' "$os" ;;
    esac
}

find_python() {
    for name in python3 python3.14 python3.13 python3.12 python3.11 python3.10 python; do
        if have "$name" && "$name" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
            command -v "$name"
            return 0
        fi
    done
}

no_python() {
    {
        say "chromectl needs Python $MIN_PYTHON or newer$1. Any one of these gets it:"
        if [ "$(uname -s)" = Darwin ]; then
            say "  brew install python"
        elif have apt-get; then
            say "  sudo apt-get install python3 python3-venv"
        elif have dnf; then
            say "  sudo dnf install python3"
        fi
        say "  curl -LsSf https://astral.sh/uv/install.sh | sh     (uv brings its own Python)"
    } >&2
    die "install one of them, then run this again"
}

# Who installed the chromectl that is there already: pipx, uv, or nobody we know.
owner() {
    if have pipx && pipx list --short 2>/dev/null | grep -q '^chromectl '; then
        say pipx
    elif have uv && uv tool list 2>/dev/null | grep -q '^chromectl '; then
        say uv
    fi
}

make_venv() {
    if [ -x "$VENV/bin/python" ] && "$VENV/bin/python" -m pip --version >/dev/null 2>&1; then
        return 0
    fi
    python=$(find_python)
    # --clear: what a broken attempt left behind goes away
    if [ -n "$python" ] && "$python" -m venv --clear "$VENV" >"$TMP/log" 2>&1; then
        return 0
    elif have uv; then
        uv venv -q --clear --seed --python ">=$MIN_PYTHON" "$VENV" || die "uv could not make $VENV"
    elif [ -n "$python" ]; then
        no_python " with its venv module, which $python lacks" # Debian ships that separately
    else
        no_python ""
    fi
}

main() {
    version="${CHROMECTL_VERSION:-}" from="" setup=1 yes=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --version | --from)
                [ $# -ge 2 ] || die "$1 needs a value"
                if [ "$1" = --version ]; then version="$2"; else from="$2"; fi
                shift
                ;;
            --yes | -y) yes=1 ;;
            --no-setup) setup="" ;;
            --help | -h)
                usage
                exit 0
                ;;
            *) die "unknown option: $1 (see --help)" ;;
        esac
        shift
    done
    case "$(uname -s)" in
        Darwin | Linux) ;;
        *) die "this installer is for macOS and Linux; for Windows see $REPO/blob/master/docs/installation.md" ;;
    esac

    TMP=$(mktemp -d "${TMPDIR:-/tmp}/chromectl.XXXXXX")
    trap 'rm -rf "${TMP:?}"' EXIT
    trap 'exit 130' INT TERM
    asset=$(asset_name)

    # Both ways end with a wheel, what to tell pipx or uv, and a directory of front-ends.
    if [ -n "$from" ]; then
        [ -d "$from" ] || die "no such directory: $from"
        from=$(cd "$from" && pwd)
        wheel=$(find "$from" -maxdepth 1 -name 'chromectl-*.whl' | sort | tail -n 1)
        [ -n "$wheel" ] || die "there is no chromectl-*.whl in $from"
        spec="$wheel" cx="$from/cx"
        say "Installing $wheel"
    else
        have curl || have wget || die "curl or wget is needed to download chromectl"
        [ -n "$version" ] || version=$(latest_version)
        version="${version#v}"
        [ -n "$version" ] || die "could not find the latest release; name one with --version X.Y.Z ($REPO/releases)"
        say "Installing chromectl $version"
        base="$REPO/releases/download/v$version"
        spec="$base/chromectl-$version-py3-none-any.whl" cx="$TMP/cx"
        wheel="$TMP/chromectl-$version-py3-none-any.whl"
        fetch "$spec" "$wheel" || die "could not download $spec — is $version a release? $REPO/releases"
        mkdir "$cx"
        if [ -n "$asset" ] && fetch "$base/SHA256SUMS" "$cx/SHA256SUMS" && fetch "$base/$asset" "$cx/part"; then
            mv "$cx/part" "$cx/$asset"
        fi
    fi
    if [ -n "$asset" ] && [ -f "$cx/$asset" ]; then
        want=$(sed -n "s/^\([0-9a-f]*\) [ *]$asset\$/\1/p" "$cx/SHA256SUMS")
        if [ -z "$want" ] || [ "$want" != "$(sha256 "$cx/$asset")" ]; then
            die "$asset does not match its checksum in SHA256SUMS"
        fi
    fi

    case "$(owner)" in
        pipx)
            say "pipx has chromectl already: updating that one"
            if ! pipx install --force "$spec" >"$TMP/log" 2>&1; then
                cat "$TMP/log" >&2
                die "pipx failed"
            fi
            py="$(pipx environment --value PIPX_LOCAL_VENVS)/chromectl/bin/chromectl-py"
            ;;
        uv)
            say "uv has chromectl already: updating that one"
            uv tool install -q --force "$spec" || die "uv failed"
            py="$(uv tool dir)/chromectl/bin/chromectl-py"
            ;;
        *)
            mkdir -p "$BIN"
            make_venv
            "$VENV/bin/python" -m pip install -q --disable-pip-version-check --force-reinstall "$wheel" ||
                die "pip could not install the package"
            py="$VENV/bin/chromectl-py"
            ln -sf "$py" "$BIN/chromectl-py"
            # The link below, from an earlier run: `client install` of 0.5.0 would write through it.
            if [ -L "$BIN/chromectl" ]; then rm -f "${HOME:?}/.chromectl/bin/chromectl"; fi
            ;;
    esac
    [ -x "$py" ] || die "the package is installed, but $py is not there"

    if [ -z "$asset" ] || [ ! -f "$cx/$asset" ]; then
        warn "no native front-end for this machine; without it a call takes ~100 ms longer"
    elif ! "$py" client install --from "$cx/$asset" --json >"$TMP/log" 2>&1; then
        cat "$TMP/log" >&2
        warn "could not install the native front-end; to try again: chromectl-py client install"
    fi
    if [ "$py" = "$VENV/bin/chromectl-py" ] && [ ! -e "$BIN/chromectl" ]; then
        ln -sf "$py" "$BIN/chromectl" # slower than the native one, and the same otherwise
    fi
    say "Installed $("$py" --version)"
    finish
}

finish() {
    if [ -n "$setup" ] && "$py" setup --help >/dev/null 2>&1; then # releases up to 0.5.0 have none
        say ""
        # A step that fails says so itself, and chromectl is installed all the same.
        # With `curl | sh`, stdin is this script, so the questions go to the terminal.
        if [ -n "$yes" ]; then
            "$py" setup --yes </dev/null || true
        elif (: </dev/tty) 2>/dev/null; then
            "$py" setup </dev/tty || true
        else
            say "There is no terminal to ask questions on. To finish, run:"
            say "  $py setup --yes"
        fi
    elif ! have chromectl; then
        say "Now put chromectl on your PATH, for example in ~/.profile:"
        # shellcheck disable=SC2016 # for the reader's shell, not this one
        say '  export PATH="$HOME/.chromectl/bin:$PATH"'
    fi
}

# The whole script has arrived when this line runs: a download that breaks off does nothing.
main "$@"
