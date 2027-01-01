// SPDX-License-Identifier: GPL-3.0-only
//! Private tmpfs-only replay storage. Never follows an existing user-directory symlink.
use anyhow::{Context, Result, bail};
use std::{
    ffi::CString,
    fs,
    os::unix::{
        ffi::OsStrExt,
        fs::{MetadataExt, PermissionsExt},
    },
    path::{Path, PathBuf},
};
pub const MIN_FREE: u64 = 512 * 1024 * 1024;
pub fn free_bytes(path: &Path) -> Result<u64> {
    let path = CString::new(path.as_os_str().as_bytes())?;
    let mut info: libc::statvfs = unsafe { std::mem::zeroed() };
    if unsafe { libc::statvfs(path.as_ptr(), &mut info) } != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    Ok(info.f_bavail.saturating_mul(info.f_frsize))
}
pub fn check_private(path: &Path) -> Result<()> {
    let m = fs::symlink_metadata(path)?;
    if !m.is_dir() || m.uid() != unsafe { libc::getuid() } {
        bail!("RAM replay storage must be a private directory owned by this user.");
    }
    fs::set_permissions(path, fs::Permissions::from_mode(0o700))?;
    Ok(())
}
pub fn create() -> Result<PathBuf> {
    let base = Path::new("/dev/shm");
    let c = CString::new(base.as_os_str().as_bytes())?;
    let mut info: libc::statfs = unsafe { std::mem::zeroed() };
    if unsafe { libc::statfs(c.as_ptr(), &mut info) } != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    if info.f_type != libc::TMPFS_MAGIC && info.f_type != 0x858458f6 {
        bail!("RAM replay storage is unavailable: /dev/shm is not a memory filesystem.");
    }
    let private = base.join(format!("layer-{}", unsafe { libc::getuid() }));
    match fs::create_dir(&private) {
        Ok(()) => (),
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => (),
        Err(e) => return Err(e.into()),
    };
    check_private(&private)?;
    if free_bytes(&private)? < MIN_FREE {
        bail!("RAM replay storage has less than 512 MB available.");
    }
    let dir = tempfile::Builder::new()
        .prefix("buffer-")
        .tempdir_in(&private)
        .context("Create RAM buffer")?;
    fs::set_permissions(dir.path(), fs::Permissions::from_mode(0o700))?;
    Ok(dir.keep())
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn ram_directory_is_private() {
        let p = create().unwrap();
        let m = fs::metadata(&p).unwrap();
        assert_eq!(m.mode() & 0o777, 0o700);
        assert!(free_bytes(&p).unwrap() > MIN_FREE);
        fs::remove_dir_all(p).unwrap();
    }
    #[test]
    fn symlink_is_rejected() {
        let t = tempfile::tempdir().unwrap();
        let p = t.path().join("link");
        std::os::unix::fs::symlink(t.path(), &p).unwrap();
        assert!(check_private(&p).is_err());
    }
}

pub fn allocate_spool(configured: &str, default: &Path) -> Result<(tempfile::TempDir, fs::File)> {
    use std::os::fd::AsRawFd;
    let base = if configured.is_empty() {
        default.to_owned()
    } else if let Some(rest) = configured.strip_prefix("~/") {
        std::path::PathBuf::from(std::env::var("HOME")?).join(rest)
    } else {
        std::path::PathBuf::from(configured)
    };
    anyhow::ensure!(base.is_absolute() && base.is_dir(), "Temporary recording drive unavailable. Check Folders.");
    let base = base.canonicalize()?;
    anyhow::ensure!(free_bytes(&base)? >= MIN_FREE, "Temporary recording drive has less than 512 MiB free.");
    let dir = tempfile::Builder::new().prefix(".layer-recording-").tempdir_in(&base)?;
    check_private(dir.path())?;
    let lock = fs::File::open(dir.path())?;
    if unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    fs::File::open(base)?.sync_all()?;
    Ok((dir, lock))
}

pub fn available_memory() -> Option<u64> {
    let info = fs::read_to_string("/proc/meminfo").ok()?;
    let line = info.lines().find_map(|l| l.strip_prefix("MemAvailable:"))?;
    line.split_whitespace().next()?.parse::<u64>().ok()?.checked_mul(1024)
}

pub fn pressure_floor(previous: f64, elapsed: f64, limit: f64, available: u64) -> f64 {
    // Only shed the oldest replay history under real pressure, never an active recording.
    if available >= 3 * MIN_FREE { return previous; }
    let retained = (elapsed - previous).min(limit);
    previous.max(elapsed - (retained - 15.).max(15.))
}

#[cfg(test)]
mod pressure_tests {
    use super::*;

    #[test]
    fn replay_sheds_oldest_only_under_pressure() {
        assert_eq!(pressure_floor(0., 360., 300., 4 * MIN_FREE), 0.);
        assert_eq!(pressure_floor(0., 360., 300., MIN_FREE), 75.);
        assert_eq!(pressure_floor(75., 362., 300., 4 * MIN_FREE), 75.);
        assert_eq!(pressure_floor(75., 90., 300., MIN_FREE), 75.);
        assert_eq!(pressure_floor(0., 9., 300., MIN_FREE), 0.);
    }

    #[test]
    fn loop_over_twelve_hours_keeps_clock_monotonic() {
        let mut floor = 0.;
        for i in 1..=21600 {
            let elapsed = 2. * i as f64;
            let available = if i % 500 < 25 { MIN_FREE } else { 5 * MIN_FREE };
            let next = pressure_floor(floor, elapsed, 300., available);
            assert!(next >= floor && next <= (elapsed - 15.).max(0.));
            floor = next;
        }
    }
}
