//! Path safety (symlink & dangerous path blocking), POSIX flock CAS locks, and process checks.
//! Uses minimal OS libc ABI directly (zero external crates).

use std::fs::{self, File, OpenOptions};
use std::os::unix::fs::OpenOptionsExt;
use std::os::unix::io::AsRawFd;
use std::path::{Component, Path, PathBuf};

use crate::error::{FrehmError, FrehmResult};

const LOCK_EX: i32 = 2;
const LOCK_UN: i32 = 8;

extern "C" {
    fn flock(fd: i32, operation: i32) -> i32;
    fn kill(pid: i32, sig: i32) -> i32;
    fn getpid() -> i32;
}

pub fn current_pid() -> u32 {
    unsafe { getpid() as u32 }
}

pub fn pid_is_alive(pid: i32) -> bool {
    if pid <= 0 {
        return false;
    }
    let rc = unsafe { kill(pid, 0) };
    if rc == 0 {
        return true;
    }
    let err = std::io::Error::last_os_error();
    // EPERM (1) means process exists but owned by another user; ESRCH (3) means dead
    err.raw_os_error() == Some(1)
}

/// Normalize path lexically without dereferencing symlinks.
pub fn normalize_lexical(path: &Path) -> PathBuf {
    let abs = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir()
            .unwrap_or_else(|_| PathBuf::from("."))
            .join(path)
    };
    let mut out = PathBuf::new();
    for comp in abs.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            c => out.push(c.as_os_str()),
        }
    }
    out
}

/// Verify an output file path is safe: blocks symlinks at target OR its immediate parent, and blocks directories.
pub fn check_safe_output_path(path: &Path) -> FrehmResult<PathBuf> {
    let raw = normalize_lexical(path);
    if let Ok(meta) = fs::symlink_metadata(&raw) {
        if meta.file_type().is_symlink() {
            return Err(FrehmError::new(
                "FREHM_E_OVERWRITE_PROTECTED",
                format!(
                    "Refusing to write through symlink output path: {}",
                    raw.display()
                ),
            )
            .with_path(raw.to_string_lossy()));
        }
        if meta.is_dir() {
            return Err(FrehmError::new(
                "FREHM_E_OVERWRITE_PROTECTED",
                format!("Output path is an existing directory: {}", raw.display()),
            )
            .with_path(raw.to_string_lossy()));
        }
    }
    if let Some(parent) = raw.parent() {
        let p_str = parent.to_string_lossy();
        let is_system_root = matches!(p_str.as_ref(), "" | "." | "/tmp" | "/var" | "/etc");
        if !is_system_root {
            if let Ok(pmeta) = fs::symlink_metadata(parent) {
                if pmeta.file_type().is_symlink() {
                    return Err(FrehmError::new(
                        "FREHM_E_OVERWRITE_PROTECTED",
                        format!(
                            "Refusing to write into symlink parent directory: {}",
                            parent.display()
                        ),
                    )
                    .with_path(raw.to_string_lossy()));
                }
            }
        }
    }
    Ok(raw)
}

pub fn canonicalize_existing_or_lexical(path: &Path) -> PathBuf {
    if let Ok(c) = fs::canonicalize(path) {
        return c;
    }
    let lex = normalize_lexical(path);
    if let Some(parent) = lex.parent() {
        if let Ok(cp) = fs::canonicalize(parent) {
            if let Some(name) = lex.file_name() {
                return cp.join(name);
            }
        }
    }
    lex
}

pub struct FileLockGuard {
    file: File,
}

impl Drop for FileLockGuard {
    fn drop(&mut self) {
        unsafe {
            let _ = flock(self.file.as_raw_fd(), LOCK_UN);
        }
    }
}

/// Acquire an exclusive POSIX flock on the sibling `.name.lock` file (compatible with Python frehm lockfile).
pub fn acquire_project_lock(project_path: &Path) -> FrehmResult<FileLockGuard> {
    let target = check_safe_output_path(project_path)?;
    let parent = target.parent().ok_or_else(|| {
        FrehmError::new(
            "FREHM_E_OVERWRITE_PROTECTED",
            "Project path has no parent directory",
        )
    })?;
    fs::create_dir_all(parent).map_err(|e| {
        FrehmError::new(
            "FREHM_E_INTERNAL",
            format!("Failed to create parent dir: {}", e),
        )
    })?;
    let canon_parent = fs::canonicalize(parent).unwrap_or_else(|_| parent.to_path_buf());
    let name = target
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("project.json");
    let lock_path = canon_parent.join(format!(".{}.lock", name));
    if let Ok(meta) = fs::symlink_metadata(&lock_path) {
        if meta.file_type().is_symlink() {
            return Err(FrehmError::new(
                "FREHM_E_OVERWRITE_PROTECTED",
                format!(
                    "Refusing to use symlinked lockfile: {}",
                    lock_path.display()
                ),
            )
            .with_path(lock_path.to_string_lossy()));
        }
    }
    let file = OpenOptions::new()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .mode(0o600)
        .open(&lock_path)
        .map_err(|e| {
            FrehmError::new(
                "FREHM_E_INTERNAL",
                format!("Failed to open lockfile: {}", e),
            )
        })?;
    let rc = unsafe { flock(file.as_raw_fd(), LOCK_EX) };
    if rc != 0 {
        return Err(FrehmError::new(
            "FREHM_E_INTERNAL",
            format!("flock failed: {}", std::io::Error::last_os_error()),
        ));
    }
    Ok(FileLockGuard { file })
}

pub fn unique_nonce() -> String {
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::time::{SystemTime, UNIX_EPOCH};
    static COUNTER: AtomicU64 = AtomicU64::new(1);
    let t = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos() as u64)
        .unwrap_or(0);
    let c = COUNTER.fetch_add(1, Ordering::Relaxed);
    format!(
        "{:08x}{:04x}",
        (t ^ (c.wrapping_mul(0x9e3779b97f4a7c15))) as u32,
        (c & 0xffff) as u16
    )
}
