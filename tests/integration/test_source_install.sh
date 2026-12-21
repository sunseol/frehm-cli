#!/usr/bin/env bash
# Run the public installer in disposable homes, including an offline repeat.
set -euo pipefail

root="$(cd "$(dirname "$0")/../.." && pwd)"
installer="$root/install.sh"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
export RUSTUP_HOME="${RUSTUP_HOME:-$HOME/.rustup}"
export CARGO_HOME="${CARGO_HOME:-$HOME/.cargo}"
export HOME="$work/사용자 home" SHELL=/bin/bash
unset ZDOTDIR FREHM_INSTALL_PREFIX
mkdir -p "$HOME" "$work/mock"
cd "$work"
export TMPDIR="$work"
profile="$HOME/.bashrc"
if [[ $(uname -s) == Darwin ]]; then profile="$HOME/.bash_profile"; fi
echo 'export KEEP_ME=yes' > "$profile"

# A corrupt archive must stop before installation or changes to the shell profile.
cat > mock/curl <<'EOF'
#!/bin/sh
case "$*" in
    *codeload.github.com*) if [ -n "${REAL_CURL:-}" ]; then exec "$REAL_CURL" "$@"; fi ;;
esac
while [ "$#" -gt 0 ]; do
    if [ "$1" = -o ]; then echo corrupt > "$2"; exit 0; fi
    shift
done
exit 1
EOF
chmod +x mock/curl
unset REAL_CURL
if PATH="$work/mock:$PATH" sh "$installer" --setup > bad.log 2>&1; then exit 1; fi
grep -q 'SHA-256 mismatch' bad.log
[[ ! -e $HOME/.local/frehm && $(cat "$profile") == 'export KEEP_ME=yes' ]]

# Exercise the piped script, our actual pinned source and a new login's PATH.
prefix="$HOME/.local/frehm"
prebuilt=no
case "$(uname -s)-$(uname -m)" in
    Darwin-arm64) if [[ $(sw_vers -productVersion | cut -d. -f1) -ge 12 ]]; then prebuilt=yes; fi ;;
    Linux-x86_64|Linux-aarch64) if getconf GNU_LIBC_VERSION >/dev/null 2>&1; then prebuilt=yes; fi ;;
esac
if [[ $prebuilt == yes ]]; then
    # Accept the pinned source but reject a corrupt native package before setup.
    if REAL_CURL=$(command -v curl) PATH="$work/mock:$PATH" sh "$installer" --setup > bad-core.log 2>&1; then exit 1; fi
    grep -q 'SHA-256 mismatch.*frehm-core-' bad-core.log
    [[ ! -e $prefix && $(cat "$profile") == 'export KEEP_ME=yes' ]]

    mkdir no-rust
    cat > no-rust/cargo <<'EOF'
#!/bin/sh
touch "$HOME/rust-was-called"
exit 99
EOF
    cp no-rust/cargo no-rust/rustc
    chmod +x no-rust/*
    PATH="$work/no-rust:$PATH" sh -s -- --setup < "$installer"
    [[ ! -e $HOME/rust-was-called ]]
    grep -q '"core_sha256":' "$prefix/INSTALL_MANIFEST.json"
else
    sh -s -- --setup < "$installer"
fi
export PATH="$prefix/bin:$PATH"
[[ $(command -v frehm) == "$prefix/bin/frehm" ]]
frehm --version
frehm --help | grep -F 'Interactive first edit: frehm'
frehm demo --fast --output-dir demo >/dev/null
frehm validate demo/project.json --check-assets >/dev/null
frehm start demo/demo_final.mp4 --text "첫 편집" >/dev/null
frehm validate frehm-edit/project.json --check-assets >/dev/null
[[ -s frehm-edit/final.mp4 && -s frehm-edit/preview.png ]]
[[ -s $prefix/LICENSE && -s $prefix/THIRD_PARTY_NOTICES.md ]]
PATH="$work/mock:$PATH" sh "$installer" --setup
[[ ! -e $prefix/backup && $(grep -c '# Frehm CLI' "$profile") == 1 ]]
PATH=/usr/bin:/bin bash -c '. "$1" && [[ $KEEP_ME == yes ]] && frehm --version' bash "$profile"

# Refuse to remove changed files. Keep the original profile and user projects.
cp "$prefix/LICENSE" saved
echo changed >> "$prefix/LICENSE"
if sh "$installer" --uninstall > modified.log 2>&1; then exit 1; fi
grep -q 'FREHM_INSTALL_E_MODIFIED_FILE' modified.log
grep -q changed "$prefix/LICENSE"
cp saved "$prefix/LICENSE"
sh "$installer" --uninstall
[[ ! -e $prefix/bin/frehm && -s demo/project.json && -s frehm-edit/final.mp4 ]]
PATH=/usr/bin:/bin bash -c '. "$1" && [[ $KEEP_ME == yes && $PATH == /usr/bin:/bin ]]' bash "$profile"
