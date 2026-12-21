#!/bin/sh
# Frehm CLI installer. Keep the entry point last so a partial download
# cannot start an installation. Update source and core pins after CI passes.
set -eu

revision=0c4e76ba4ce661ce98e9088b75951cc3a35b7a01
archive_sha=ab16e0b46352e4592ddf71bd8b831bb0dee475acdaf1040c6aa5dcac7ed592b2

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

# The native package contains a relocatable Rust object. Only compile the
# C bridge and link against the local FFmpeg libraries on supported hosts.
select_core() {
    target=
    core_sha=
    case "$mode" in --source|--uninstall) return ;; esac
    case "$os-$(uname -m)" in
        Darwin-arm64)
            [ "$(sw_vers -productVersion | cut -d. -f1)" -ge 12 ] || return 0
            target=macos-arm64
            core_sha=9015719e1c20d56e0257e1562e23d8b367e35d2c90d6fc636e3536d9133209ca ;;
        Linux-x86_64|Linux-aarch64)
            getconf GNU_LIBC_VERSION >/dev/null 2>&1 || return 0
            if [ "$(uname -m)" = x86_64 ]; then
                target=linux-x86_64
                core_sha=f9f69c20e8ce17cb30e7e3a1afbb9c5c9e95babb2de225e9171d63dc449ce9af
            else
                target=linux-arm64
                core_sha=d4b9b4fb02e7a7a7b3d95b1e1341a98bd930675e90fc7b675b33b59fef0adc7a
            fi ;;
    esac
}

download() {
    curl -qfsSL --proto '=https' --proto-redir '=https' --retry 2 --connect-timeout 15 --max-time 180 \
        "$1" -o "$2"
    [ "$(digest "$2")" = "$3" ] || die "SHA-256 mismatch for $1. No installation attempted."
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

compiler_ready() {
    [ -n "$target" ] && return 0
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
    if compiler_ready && media_ready && have cc; then return; fi
    [ "$mode" = --setup ] || die "Check cc, pkg-config and FFmpeg development files. Source builds also need Rust 1.85+ and Cargo. Use --setup to install missing tools."
    case "$os" in
        Darwin)
            have brew || die "Install Homebrew from https://brew.sh and rerun."
            if ! have cc || ! xcode-select -p >/dev/null 2>&1; then
                die "Run xcode-select --install, then rerun."
            fi
            set --
            compiler_ready || set -- "$@" rust
            have pkg-config || set -- "$@" pkgconf
            media_ready || set -- "$@" ffmpeg
            if [ "$#" -gt 0 ]; then brew install "$@" </dev/null; fi
            ;;
        Linux)
            have apt-get || die "Install cc, pkg-config and FFmpeg development files with your package manager. Source builds also need Rust 1.85+ and Cargo."
            set --
            have cc || set -- "$@" gcc libc6-dev
            media_ready || set -- "$@" ffmpeg pkg-config libavformat-dev libavcodec-dev libavutil-dev libswscale-dev libswresample-dev
            printf '%s\n' 'Checking available packages with apt-get...'
            run_apt update -qq </dev/null
            use_rustup=no
            if ! compiler_ready; then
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
    compiler_ready || die "Rust 1.85+ and Cargo must be on PATH. Update your active Rust toolchain."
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
        --setup|--install|--source|--uninstall) ;;
        --help|-h)
            printf '%s\n' 'sh install.sh [--install | --setup | --source | --uninstall]' \
                'Default: use existing tools and leave shell profiles unchanged.' \
                '--setup: install missing tools with brew or apt-get and add Frehm to Bash/Zsh PATH.' \
                '--source: build the whole CLI with the installed Rust toolchain instead of using a prebuilt core.' \
                '--uninstall: remove verified managed files only, keeping backups and shell settings.'
            return ;;
        *) die "Unknown option. See --help." ;;
    esac
    [ "$#" -le 1 ] || die "Expected a single option. See --help."
    case "${HOME:-}" in /*) ;; *) die 'HOME must be an absolute path.' ;; esac
    prefix="$HOME/.local/frehm"
    if [ -L "$prefix" ] || [ -L "$prefix/bin" ]; then die "Refusing a symlinked install directory."; fi
    os=$(uname -s)
    case "$os" in Darwin|Linux) ;; *) die "Supported platforms: macOS and Linux." ;; esac

    select_core
    if [ -n "$target" ]; then
        manifest=$(printf '{"source":"sunseol/frehm-cli","git_commit":"%s","archive_sha256":"%s","core_target":"%s","core_sha256":"%s"}' "$revision" "$archive_sha" "$target" "$core_sha")
    else
        manifest=$(printf '{"source":"sunseol/frehm-cli","git_commit":"%s","archive_sha256":"%s"}' "$revision" "$archive_sha")
    fi
    if [ "$mode" != --uninstall ] && current; then
        printf '%s\n' 'Frehm is already up to date.'
    else
        work=$(mktemp -d "${TMPDIR:-/tmp}/frehm-setup.XXXXXXXX")
        trap 'rm -rf "$work"' EXIT
        trap 'exit 1' HUP INT TERM
        printf 'Downloading Frehm source %s...\n' "$revision"
        download "https://codeload.github.com/sunseol/frehm-cli/tar.gz/$revision" "$work/source.tar.gz" "$archive_sha"
        tar -xzf "$work/source.tar.gz" -C "$work"
        src="$work/frehm-cli-$revision"
        installer="$src/packaging/beta/install.sh"
        if [ "$mode" = --uninstall ]; then
            sh "$installer" --prefix "$prefix" --uninstall
            return
        fi
        if [ -n "$target" ]; then
            printf 'Downloading Frehm core for %s...\n' "$target"
            download "https://github.com/sunseol/homebrew-tap/releases/download/frehm-core-v0.1.0-beta.1-3/frehm-core-$target.tar.gz" "$work/core.tar.gz" "$core_sha"
            tar -xzf "$work/core.tar.gz" -C "$work"
            core="$work/frehm-core-$target"
            [ "$(cat "$core/REVISION")" = "$revision" ] || die "Core and source revisions differ."
            [ "$(cat "$core/TARGET")" = "$target" ] || die "Core and host architectures differ."
        fi
        prerequisites
        mkdir "$src/packaging/beta/bin"
        if [ -n "$target" ]; then
            printf '%s\n' 'Linking Frehm with local FFmpeg...'
            (cd "$core" && sh link.sh "$src/packaging/beta/bin/frehm") || die "Link failed. Check the FFmpeg development files or use --source with Rust 1.85+."
        else
            printf '%s\n' 'Building Frehm locally...'
            (cd "$src/rust" && CARGO_TARGET_DIR="$work/target" cargo build --release --locked --offline -p frehm-cli)
            cp "$work/target/release/frehm" "$src/packaging/beta/bin/"
        fi
        cp "$src/LICENSE" "$src/THIRD_PARTY_NOTICES.md" "$src/packaging/beta/"
        printf '%s\n' "$manifest" > "$src/packaging/beta/INSTALL_MANIFEST.json"
        sh "$installer" --prefix "$prefix" --expected-os "$os" --expected-arch "$(uname -m)"
    fi
    configure_path
    case "${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}" in
        ko*) printf '%s\n' '첫 편집을 시작하려면 터미널에 frehm을 입력하고 Enter를 누르세요.' ;;
        *) printf '%s\n' 'Type frehm in a terminal and press Enter to choose a video and add a caption.' ;;
    esac
}

main "$@"
