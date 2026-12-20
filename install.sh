#!/bin/sh
# Frehm source installer. Keep the entry point last so a partial download
# cannot start an installation. Update both pins after the product CI passes.
set -eu

revision=663ae1b2ee3d59cc64de0b658e5c524691d3e887
archive_sha=bd15c831d7321a916e2f13bb38b700dd942067c7131e04d2b34858d25363080c

die() { printf 'Frehm: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

digest() {
    if have sha256sum; then
        sum=$(sha256sum < "$1") || return 1
    elif have shasum; then
        sum=$(shasum -a 256 < "$1") || return 1
    else
        die "Install sha256sum or shasum first."
    fi
    printf '%s\n' "${sum%% *}"
}

# Only skip the build for an intact installation of this exact source.
current() {
    state="$prefix/.frehm_install_state"
    [ -f "$state" ] && [ ! -L "$state" ] && [ -x "$prefix/bin/frehm" ] || return 1
    grep -Fxq 'schema=frehm-install-state-v1' "$state" || return 1
    for file in bin/frehm LICENSE THIRD_PARTY_NOTICES.md INSTALL_MANIFEST.json; do
        [ -f "$prefix/$file" ] && [ ! -L "$prefix/$file" ] || return 1
        hash=$(digest "$prefix/$file") || return 1
        grep -Fxq "managed=$file:$hash" "$state" || return 1
    done
    grep -Fxq "$manifest" "$prefix/INSTALL_MANIFEST.json" || return 1
    have ffmpeg && have ffprobe && "$prefix/bin/frehm" backends >/dev/null 2>&1
}

rust_ready() {
    have cargo && rustc --version 2>/dev/null |
        awk -F'[ .]' '$1 == "rustc" && ($2 > 1 || ($2 == 1 && $3 >= 85)) { ok=1 } END { exit !ok }'
}

media_ready() {
    have ffmpeg && have ffprobe && have pkg-config &&
        pkg-config --exists libavformat libavcodec libavutil libswscale libswresample
}

run_apt() {
    if [ "$(id -u)" = 0 ]; then
        apt-get "$@"
    else
        have sudo || die "An administrator must install the missing build tools."
        sudo apt-get "$@"
    fi
}

prerequisites() {
    if rust_ready && media_ready && have cc; then return; fi
    [ "$mode" = --setup ] || die "Need Rust 1.85+, Cargo, cc, pkg-config and FFmpeg development files. Use --setup to install missing tools."
    case "$os" in
        Darwin)
            have brew || die "Install Homebrew from https://brew.sh and rerun."
            if ! have cc || ! xcode-select -p >/dev/null 2>&1; then
                die "Run xcode-select --install, then rerun."
            fi
            set --
            rust_ready || set -- "$@" rust
            have pkg-config || set -- "$@" pkgconf
            media_ready || set -- "$@" ffmpeg
            if [ "$#" -gt 0 ]; then brew install "$@" </dev/null; fi
            ;;
        Linux)
            have apt-get || die "Install Rust 1.85+, Cargo, cc, pkg-config and FFmpeg development files using your package manager."
            set --
            have cc || set -- "$@" gcc libc6-dev
            media_ready || set -- "$@" ffmpeg pkg-config libavformat-dev libavcodec-dev libavutil-dev libswscale-dev libswresample-dev
            printf '%s\n' 'Checking available packages with apt-get...'
            run_apt update -qq </dev/null
            use_rustup=no
            if ! rust_ready; then
                candidate=$(LC_ALL=C apt-cache policy rustc | awk '/Candidate:/ {print $2; exit}')
                if dpkg --compare-versions "$candidate" ge 1.85; then
                    set -- "$@" rustc cargo
                elif have rustup || apt-cache show rustup >/dev/null 2>&1; then
                    # Ubuntu 24.04's default rustc is older than the workspace MSRV.
                    have rustup || set -- "$@" rustup
                    use_rustup=yes
                else
                    die "Install Rust 1.85+ from https://rustup.rs and rerun."
                fi
            fi
            if [ "$#" -gt 0 ]; then
                printf 'Installing missing build tools via apt-get: %s\n' "$*"
                run_apt install --no-remove --no-install-recommends -y "$@" </dev/null
            fi
            if [ "$use_rustup" = yes ]; then
                rustup toolchain install stable --profile minimal --no-self-update </dev/null
                export RUSTUP_TOOLCHAIN=stable
            fi
            ;;
    esac
    rust_ready || die "Rust 1.85+ and Cargo must be on PATH. Update your active Rust toolchain."
    if ! media_ready || ! have cc; then
        die "Check cc, FFmpeg and pkg-config for libavformat, libavcodec, libavutil, libswscale and libswresample."
    fi
}

configure_path() {
    # Preserve custom or symlinked shell configuration. Never source user files.
    case "${SHELL:-}" in
        */zsh) profile="${ZDOTDIR:-$HOME}/.zshrc" ;;
        */bash)
            profile="$HOME/.bashrc"
            if [ "$os" = Darwin ]; then
                for profile in "$HOME/.bash_profile" "$HOME/.bash_login" "$HOME/.profile"; do
                    if [ -e "$profile" ]; then break; fi
                done
            fi ;;
        *) profile='' ;;
    esac
    # Expand HOME and PATH at shell startup, not during installation.
    # shellcheck disable=SC2016
    line='[ ! -x "$HOME/.local/frehm/bin/frehm" ] || case ":$PATH:" in *":$HOME/.local/frehm/bin:"*) ;; *) export PATH="$HOME/.local/frehm/bin:$PATH" ;; esac # Frehm CLI'
    if [ "$mode" = --setup ] && [ -n "$profile" ] && [ ! -L "$profile" ] &&
       { [ ! -e "$profile" ] || { [ -f "$profile" ] && [ -w "$profile" ]; }; }; then
        if ! grep -Fxq "$line" "$profile" 2>/dev/null; then
            printf '\n%s\n' "$line" >> "$profile"
            printf 'Added Frehm to PATH in %s\n' "$profile"
        fi
    else
        # shellcheck disable=SC2016
        printf '%s\n' 'For future shells add this to your profile: export PATH="$HOME/.local/frehm/bin:$PATH"'
    fi
}

main() {
    mode=${1:---install}
    case "$mode" in
        --setup|--install|--uninstall) ;;
        --help|-h)
            printf '%s\n' 'sh install.sh [--install | --setup | --uninstall]' \
                'Default: use existing tools and leave shell profiles unchanged.' \
                '--setup: install missing tools with brew or apt-get and add Frehm to Bash/Zsh PATH.' \
                '--uninstall: remove verified managed files only, keeping backups and shell settings.'
            return ;;
        *) die "Unknown option. See --help." ;;
    esac
    [ "$#" -le 1 ] || die "Expected a single option. See --help."
    case "${HOME:-}" in /*) ;; *) die 'HOME must be an absolute path.' ;; esac
    prefix="$HOME/.local/frehm"
    if [ -L "$prefix" ] || [ -L "$prefix/bin" ]; then die "Refusing a symlinked install directory."; fi
    manifest=$(printf '{"source":"sunseol/frehm-cli","git_commit":"%s","archive_sha256":"%s"}' "$revision" "$archive_sha")
    os=$(uname -s)
    case "$os" in Darwin|Linux) ;; *) die "Supported platforms: macOS and Linux." ;; esac

    if [ "$mode" != --uninstall ] && current; then
        printf '%s\n' 'Frehm is already up to date.'
    else
        work=$(mktemp -d "${TMPDIR:-/tmp}/frehm-setup.XXXXXXXX")
        trap 'rm -rf "$work"' EXIT
        trap 'exit 1' HUP INT TERM
        printf 'Downloading Frehm source %s...\n' "$revision"
        curl -qfsSL --proto '=https' --proto-redir '=https' --retry 2 --connect-timeout 15 --max-time 180 \
            "https://codeload.github.com/sunseol/frehm-cli/tar.gz/$revision" -o "$work/source.tar.gz"
        [ "$(digest "$work/source.tar.gz")" = "$archive_sha" ] || die "Source SHA-256 mismatch. No installation attempted."
        tar -xzf "$work/source.tar.gz" -C "$work"
        src="$work/frehm-cli-$revision"
        installer="$src/packaging/beta/install.sh"
        if [ "$mode" = --uninstall ]; then
            sh "$installer" --prefix "$prefix" --uninstall
            return
        fi
        prerequisites
        printf '%s\n' 'Building Frehm locally...'
        (cd "$src/rust" && CARGO_TARGET_DIR="$work/target" cargo build --release --locked --offline -p frehm-cli)
        mkdir "$src/packaging/beta/bin"
        cp "$work/target/release/frehm" "$src/packaging/beta/bin/"
        cp "$src/LICENSE" "$src/THIRD_PARTY_NOTICES.md" "$src/packaging/beta/"
        printf '%s\n' "$manifest" > "$src/packaging/beta/INSTALL_MANIFEST.json"
        sh "$installer" --prefix "$prefix" --expected-os "$os" --expected-arch "$(uname -m)"
    fi
    configure_path
    printf '%s\n' 'Try: frehm demo --fast --output-dir ./frehm_demo'
}

main "$@"
