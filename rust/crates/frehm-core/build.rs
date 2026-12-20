//! Compile-time bridge for pure Media I/O via host-installed FFmpeg libav libraries.
//! Zero external Rust crates; `libavfilter` is NEVER linked or used.
//!
//! Public beta (`v0.1.0-beta.1`) requires FFmpeg development headers and libraries
//! (`libavformat`, `libavcodec`, `libavutil`, `libswscale`, `libswresample`) when building
//! from source. Missing tools/libraries or `FREHM_DISABLE_LIBAV=1` fail early here with
//! actionable diagnostics instead of cascading into late `rustc` module errors.

use std::env;
use std::path::PathBuf;
use std::process::{self, Command};

const REQUIRED_PKGS: [&str; 5] = [
    "libavformat",
    "libavcodec",
    "libavutil",
    "libswscale",
    "libswresample",
];

fn fail_with_diagnostic(code: &str, headline: &str, missing: &[&str], detail: Option<&str>) -> ! {
    eprintln!();
    eprintln!("error[{}]: {}", code, headline);
    if !missing.is_empty() {
        eprintln!("Missing required FFmpeg/libav development packages:");
        for pkg in missing {
            eprintln!("  - {}", pkg);
        }
    }
    if let Some(d) = detail {
        let trimmed = d.trim();
        if !trimmed.is_empty() {
            eprintln!("Details:\n{}", trimmed);
        }
    }
    eprintln!();
    eprintln!(
        "Frehm source builds require pkg-config and FFmpeg development libraries: {}",
        REQUIRED_PKGS.join(", ")
    );
    eprintln!("(Note: libavfilter is NOT required and is never linked.)");
    eprintln!("How to fix:");
    eprintln!("  macOS (Apple Silicon / Homebrew):");
    eprintln!("    brew install ffmpeg pkg-config");
    eprintln!("    # If pkg-config still cannot find them, ensure PKG_CONFIG_PATH includes:");
    eprintln!("    #   /opt/homebrew/lib/pkgconfig  (or $(brew --prefix ffmpeg)/lib/pkgconfig)");
    eprintln!("  Ubuntu / Debian:");
    eprintln!("    sudo apt-get install -y ffmpeg pkg-config gcc libc6-dev \\");
    eprintln!(
        "      libavformat-dev libavcodec-dev libavutil-dev libswscale-dev libswresample-dev"
    );
    eprintln!();
    process::exit(1);
}

fn main() {
    println!("cargo:rerun-if-changed=src/libav_shim.c");
    println!("cargo:rerun-if-env-changed=FREHM_DISABLE_LIBAV");
    println!("cargo:rerun-if-env-changed=PKG_CONFIG");
    println!("cargo:rerun-if-env-changed=PKG_CONFIG_PATH");
    println!("cargo:rerun-if-env-changed=CC");
    println!("cargo:rustc-check-cfg=cfg(frehm_has_libav)");

    if env::var("FREHM_DISABLE_LIBAV")
        .map(|v| v == "1")
        .unwrap_or(false)
    {
        fail_with_diagnostic(
            "FREHM_BUILD_E_LIBAV_DISABLED",
            "Building Frehm with FREHM_DISABLE_LIBAV=1 is not supported in this beta release.",
            &REQUIRED_PKGS,
            Some("Unset FREHM_DISABLE_LIBAV and ensure the required FFmpeg development headers are installed."),
        );
    }

    let pkg_config = env::var("PKG_CONFIG").unwrap_or_else(|_| "pkg-config".to_string());
    match Command::new(&pkg_config).arg("--version").output() {
        Ok(o) if o.status.success() => {}
        Ok(o) => {
            let err = String::from_utf8_lossy(&o.stderr).into_owned();
            fail_with_diagnostic(
                "FREHM_BUILD_E_PKG_CONFIG_MISSING",
                &format!("`{}` returned a non-zero exit status.", pkg_config),
                &[],
                Some(&err),
            );
        }
        Err(e) => {
            fail_with_diagnostic(
                "FREHM_BUILD_E_PKG_CONFIG_MISSING",
                &format!("Required build tool `{}` was not found.", pkg_config),
                &[],
                Some(&e.to_string()),
            );
        }
    }

    let mut missing_pkgs: Vec<&str> = Vec::new();
    for pkg in REQUIRED_PKGS {
        let ok = Command::new(&pkg_config)
            .args(["--exists", pkg])
            .status()
            .map(|s| s.success())
            .unwrap_or(false);
        if !ok {
            missing_pkgs.push(pkg);
        }
    }
    if !missing_pkgs.is_empty() {
        let err_detail = Command::new(&pkg_config)
            .arg("--print-errors")
            .arg("--exists")
            .args(&missing_pkgs)
            .output()
            .map(|o| String::from_utf8_lossy(&o.stderr).into_owned())
            .unwrap_or_default();
        fail_with_diagnostic(
            "FREHM_BUILD_E_LIBAV_MISSING",
            "Required FFmpeg/libav development libraries were not found via pkg-config.",
            &missing_pkgs,
            Some(&err_detail),
        );
    }

    let cflags_out = match Command::new(&pkg_config)
        .arg("--cflags")
        .args(REQUIRED_PKGS)
        .output()
    {
        Ok(o) if o.status.success() => String::from_utf8_lossy(&o.stdout).into_owned(),
        Ok(o) => {
            let err = String::from_utf8_lossy(&o.stderr).into_owned();
            fail_with_diagnostic(
                "FREHM_BUILD_E_PKG_CONFIG_FAILED",
                "pkg-config --cflags failed for required FFmpeg/libav packages.",
                &[],
                Some(&err),
            );
        }
        Err(e) => fail_with_diagnostic(
            "FREHM_BUILD_E_PKG_CONFIG_FAILED",
            "Failed to execute pkg-config --cflags.",
            &[],
            Some(&e.to_string()),
        ),
    };

    let libs_out = match Command::new(&pkg_config)
        .arg("--libs")
        .args(REQUIRED_PKGS)
        .output()
    {
        Ok(o) if o.status.success() => String::from_utf8_lossy(&o.stdout).into_owned(),
        Ok(o) => {
            let err = String::from_utf8_lossy(&o.stderr).into_owned();
            fail_with_diagnostic(
                "FREHM_BUILD_E_PKG_CONFIG_FAILED",
                "pkg-config --libs failed for required FFmpeg/libav packages.",
                &[],
                Some(&err),
            );
        }
        Err(e) => fail_with_diagnostic(
            "FREHM_BUILD_E_PKG_CONFIG_FAILED",
            "Failed to execute pkg-config --libs.",
            &[],
            Some(&e.to_string()),
        ),
    };

    let out_dir = PathBuf::from(env::var("OUT_DIR").expect("OUT_DIR missing"));
    let obj_path = out_dir.join("libav_shim.o");
    let lib_path = out_dir.join("libfrehm_libav_shim.a");

    let cc = env::var("CC").unwrap_or_else(|_| "cc".to_string());
    let mut cc_cmd = Command::new(&cc);
    cc_cmd.args(["-O3", "-fPIC", "-c", "src/libav_shim.c", "-o"]);
    cc_cmd.arg(&obj_path);
    for tok in cflags_out.split_whitespace() {
        cc_cmd.arg(tok);
    }
    match cc_cmd.output() {
        Ok(o) if o.status.success() => {}
        Ok(o) => {
            let err = format!(
                "{}\n{}",
                String::from_utf8_lossy(&o.stdout),
                String::from_utf8_lossy(&o.stderr)
            );
            fail_with_diagnostic(
                "FREHM_BUILD_E_SHIM_COMPILE_FAILED",
                &format!("Failed to compile src/libav_shim.c with `{}`.", cc),
                &[],
                Some(&err),
            );
        }
        Err(e) => fail_with_diagnostic(
            "FREHM_BUILD_E_SHIM_COMPILE_FAILED",
            &format!("C compiler `{}` could not be executed.", cc),
            &[],
            Some(&e.to_string()),
        ),
    }

    match Command::new("ar")
        .arg("rcs")
        .arg(&lib_path)
        .arg(&obj_path)
        .output()
    {
        Ok(o) if o.status.success() => {}
        Ok(o) => {
            let err = String::from_utf8_lossy(&o.stderr).into_owned();
            fail_with_diagnostic(
                "FREHM_BUILD_E_ARCHIVE_FAILED",
                "Failed to archive libfrehm_libav_shim.a with `ar`.",
                &[],
                Some(&err),
            );
        }
        Err(e) => fail_with_diagnostic(
            "FREHM_BUILD_E_ARCHIVE_FAILED",
            "Archiver `ar` could not be executed.",
            &[],
            Some(&e.to_string()),
        ),
    }

    println!("cargo:rustc-cfg=frehm_has_libav");
    println!("cargo:rustc-link-search=native={}", out_dir.display());
    println!("cargo:rustc-link-lib=static=frehm_libav_shim");

    for tok in libs_out.split_whitespace() {
        if let Some(dir) = tok.strip_prefix("-L") {
            println!("cargo:rustc-link-search=native={}", dir);
        } else if let Some(lib) = tok.strip_prefix("-l") {
            println!("cargo:rustc-link-lib=dylib={}", lib);
        }
    }
}
