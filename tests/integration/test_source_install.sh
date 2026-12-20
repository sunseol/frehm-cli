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
while [ "$#" -gt 0 ]; do
    if [ "$1" = -o ]; then echo corrupt > "$2"; exit 0; fi
    shift
done
exit 1
EOF
chmod +x mock/curl
if PATH="$work/mock:$PATH" sh "$installer" --setup > bad.log 2>&1; then exit 1; fi
grep -q 'SHA-256 mismatch' bad.log
[[ ! -e $HOME/.local/frehm && $(cat "$profile") == 'export KEEP_ME=yes' ]]

# Exercise the piped script, our actual pinned source and a new login's PATH.
sh -s -- --setup < "$installer"
prefix="$HOME/.local/frehm"
export PATH="$prefix/bin:$PATH"
[[ $(command -v frehm) == "$prefix/bin/frehm" ]]
frehm --version
frehm demo --fast --output-dir demo >/dev/null
frehm validate demo/project.json --check-assets >/dev/null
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
[[ ! -e $prefix/bin/frehm && -s demo/project.json ]]
PATH=/usr/bin:/bin bash -c '. "$1" && [[ $KEEP_ME == yes && $PATH == /usr/bin:/bin ]]' bash "$profile"
