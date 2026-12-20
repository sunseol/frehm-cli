# Contributing to Frehm

Korean and English reports are welcome. 한국어와 영어로 이슈와 PR을 남길 수 있습니다.

Start with the smallest reproducible example. Prefer the built-in demo to personal footage. For security issues, follow [SECURITY.md](SECURITY.md).

## Before submitting a change

1. Check the [license](LICENSE). Submit only work you have the right to share under these terms. Identify third-party material and its license.
2. Create a topic branch. Keep each change focused and add a regression test when fixing a bug.
3. Follow the [quickstart](docs/frehm_quickstart_en.md) for the media tools and headers. For Python checks use a virtual environment with the dependencies in `requirements.lock` and an editable install of this project.
4. Run the relevant tests from the repository root. For the Rust product and public-file checks, use the following commands.

```sh
(
  cd rust
  cargo fmt --all -- --check &&
  cargo clippy --locked --workspace --all-targets -- -D warnings &&
  cargo test --locked --workspace
)
python -m pytest tests/unit/test_public_beta_hygiene.py
git diff --check
```

Describe the behavior change, what you verified and any untested platforms. Leave out source footage, local caches, signed packages and credentials. CI runs the Python and Rust checks and exercises the Docker build. Maintainers handle release preparation separately.

## Updating the one-line installer

After the intended product commit passes all checks on public `main`, update `revision` in the root [install.sh](install.sh) and set `archive_sha` to the SHA-256 of its `https://codeload.github.com/sunseol/frehm-cli/tar.gz/<commit>` archive. Verify the extracted files against that commit before changing the hash. A mismatch stops installation. Keep the source pin independent of documentation-only changes.

Build all three cores for that same commit in the [Homebrew tap](https://github.com/sunseol/homebrew-tap). Verify the archives against CI and publish them before updating the formula and the core release URL and SHA-256 values in `install.sh`. Test both installers. A core from another revision or platform must fail before setup.

Run `bash tests/integration/test_source_install.sh` from the checkout. The test needs network access and an existing build toolchain. It exercises an isolated home and verifies a second install offline. The separate `packaging/beta/install.sh` manages ownership checks, backups and removal.
