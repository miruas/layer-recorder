// SPDX-License-Identifier: GPL-3.0-only
//! Wire-compatible local JSON IPC. Cached status never waits for a replay save.
use crate::{capture::Recorder, util::now};
use anyhow::{Context, Result, bail};
use serde_json::{Value, json};
use std::{
    fs::{self, OpenOptions},
    io::{BufRead, BufReader, Read, Write},
    os::{
        fd::AsRawFd,
        unix::{
            fs::{DirBuilderExt, FileTypeExt, MetadataExt, OpenOptionsExt, PermissionsExt},
            net::{UnixListener, UnixStream},
        },
    },
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, AtomicUsize, Ordering},
        mpsc::{self, SyncSender},
    },
    thread,
    time::Duration,
};
struct Job {
    message: Value,
    reply: mpsc::SyncSender<Value>,
}
fn private(path: &Path) -> Result<()> {
    match fs::DirBuilder::new().mode(0o700).create(path) {
        Ok(()) => (),
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => (),
        Err(e) => return Err(e.into()),
    };
    let m = fs::symlink_metadata(path)?;
    if !m.is_dir() || m.uid() != unsafe { libc::getuid() } {
        bail!("Control directory must be owned by this user and must not be a symlink.");
    }
    if m.mode() & 0o077 != 0 {
        bail!("Control directory must be private (0700).");
    }
    Ok(())
}
fn remove_socket(path: &Path) -> Result<()> {
    match fs::symlink_metadata(path) {
        Ok(meta) if meta.file_type().is_socket() && meta.uid() == unsafe { libc::getuid() } => {
            fs::remove_file(path)?;
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
        Err(e) => return Err(e.into()),
        _ => bail!("Refusing to replace an unrelated control path."),
    }
    Ok(())
}

pub fn serve(root: &Path, runtime: PathBuf, cache: PathBuf) -> Result<()> {
    let base = runtime.parent().context("Runtime directory")?;
    private(base)?;
    private(&runtime)?;
    fs::create_dir_all(&cache)?;
    let cache_meta = fs::symlink_metadata(&cache)?;
    if !cache_meta.is_dir() || cache_meta.uid() != unsafe { libc::getuid() } {
        bail!("The recording cache must be a user-owned directory.");
    }
    let lock = OpenOptions::new()
        .create(true)
        .mode(0o600)
        .truncate(false)
        .read(true)
        .write(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(runtime.join("daemon.lock"))?;
    if !lock.metadata()?.is_file() {
        bail!("Recorder lock must be a regular file.");
    }
    if unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
        return Ok(());
    }
    let socket = runtime.join("control.sock");
    remove_socket(&socket)?;
    let listener = UnixListener::bind(&socket)?;
    fs::set_permissions(&socket, fs::Permissions::from_mode(0o600))?;
    listener.set_nonblocking(true)?;
    let stop = Arc::new(AtomicBool::new(false));
    signal_hook::flag::register(libc::SIGINT, stop.clone())?;
    signal_hook::flag::register(libc::SIGTERM, stop.clone())?;
    let mut recorder = Recorder::new(root, cache)?;
    let cached = Arc::new(Mutex::new(recorder.status()));
    let (tx, rx) = mpsc::sync_channel::<Job>(32);
    let actor_stop = stop.clone();
    let actor_cache = cached.clone();
    let actor = thread::spawn(move || {
        if recorder.autostart() {
            if let Err(e) = recorder.toggle_replay() {
                eprintln!("Replay startup: {e:#}");
                recorder.error(format!("Replay startup: {e:#}"));
            }
        }
        *actor_cache.lock().unwrap() = recorder.status();
        let mut last_tick = 0.;
        while !actor_stop.load(Ordering::Relaxed) {
            match rx.recv_timeout(Duration::from_millis(100)) {
                Ok(job) => {
                    let shutdown = job.message["action"] == "shutdown";
                    let result = handle(&mut recorder, &job.message);
                    let success = result.is_ok();
                    let response = match result {
                        Ok(value) => json!({"ok":true,"data":value}),
                        Err(e) => json!({"ok":false,"error":format!("{e:#}")}),
                    };
                    *actor_cache.lock().unwrap() = recorder.status();
                    let _ = job.reply.send(response);
                    if shutdown && success {
                        actor_stop.store(true, Ordering::Relaxed);
                        break;
                    }
                }
                Err(mpsc::RecvTimeoutError::Timeout) => (),
                Err(_) => break,
            }
            if now() - last_tick >= 0.5 {
                recorder.tick();
                *actor_cache.lock().unwrap() = recorder.status();
                last_tick = now();
            }
        }
        if let Err(e) = recorder.shutdown() {
            eprintln!("Shutdown retained recoverable capture: {e:#}");
        }
    });
    let clients = Arc::new(AtomicUsize::new(0));
    while !stop.load(Ordering::Relaxed) {
        match listener.accept() {
            Ok((stream, _)) => {
                if clients.load(Ordering::Relaxed) >= 64 {
                    drop(stream);
                    continue;
                }
                clients.fetch_add(1, Ordering::Relaxed);
                let cache = cached.clone();
                let tx = tx.clone();
                let count = clients.clone();
                thread::spawn(move || {
                    let _ = connection(stream, cache, tx);
                    count.fetch_sub(1, Ordering::Relaxed);
                });
            }
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                let mut fd = libc::pollfd {
                    fd: listener.as_raw_fd(),
                    events: libc::POLLIN,
                    revents: 0,
                };
                unsafe {
                    libc::poll(&mut fd, 1, 100);
                }
            }
            Err(e) => {
                stop.store(true, Ordering::Relaxed);
                let _ = actor.join();
                let _ = remove_socket(&socket);
                return Err(e.into());
            }
        }
    }
    drop(listener);
    drop(tx);
    let _ = actor.join();
    remove_socket(&socket)?;
    Ok(())
}
fn connection(
    mut stream: UnixStream,
    cached: Arc<Mutex<Value>>,
    tx: SyncSender<Job>,
) -> Result<()> {
    stream.set_read_timeout(Some(Duration::from_secs(10)))?;
    stream.set_write_timeout(Some(Duration::from_secs(10)))?;
    let mut credentials: libc::ucred = unsafe { std::mem::zeroed() };
    let mut size = std::mem::size_of::<libc::ucred>() as libc::socklen_t;
    if unsafe {
        libc::getsockopt(
            stream.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_PEERCRED,
            &mut credentials as *mut _ as *mut _,
            &mut size,
        )
    } != 0
        || credentials.uid != unsafe { libc::getuid() }
    {
        bail!("Unauthorized control peer.");
    }
    let response = (|| -> Result<Value> {
        let mut bytes = Vec::new();
        BufReader::new((&mut stream).take(1_048_577)).read_until(b'\n', &mut bytes)?;
        if bytes.len() > 1_048_576 || bytes.last() != Some(&b'\n') {
            bail!("Control request must be one JSON line no larger than 1 MiB.");
        }
        let message: Value = serde_json::from_slice(&bytes)?;
        if message["action"] == "status" {
            return Ok(json!({"ok":true,"data":cached.lock().unwrap().clone()}));
        }
        let (reply, rx) = mpsc::sync_channel(1);
        tx.try_send(Job { message, reply })
            .map_err(|_| anyhow::anyhow!("Capture control queue is busy. Retry shortly."))?;
        Ok(rx
            .recv_timeout(Duration::from_secs(175))
            .context("Capture operation timed out")?)
    })();
    let response = response.unwrap_or_else(|e| json!({"ok":false,"error":format!("{e:#}")}));
    serde_json::to_writer(&mut stream, &response)?;
    stream.write_all(b"\n")?;
    stream.flush()?;
    Ok(())
}
fn handle(r: &mut Recorder, m: &Value) -> Result<Value> {
    match m["action"].as_str() {
        Some("gsr-action") => r.gsr_action(m["command"].as_str().context("Missing GSR action")?,m["seconds"].as_u64()),
        Some("set-capture-state") => r.set_state(
            m["kind"].as_str().context("Invalid capture kind")?,
            m["enabled"]
                .as_bool()
                .context("Capture state must be boolean")?,
        ),
        Some("set-paused") => r.set_paused(m["enabled"].as_bool().context("Pause state must be boolean")?),
        Some("toggle-pause") => r.toggle_pause(),
        Some("reload-settings") => r.reload(),
        Some("toggle-record") => r.toggle_record(),
        Some("game-replay") => r.game_replay(m["enabled"].as_bool().context("Expected a boolean")?),
        Some("toggle-replay") => r.toggle_replay(),
        Some("mark") => r.mark(),
        Some("save-replay") => r.save_replay(
            m["seconds"]
                .as_u64()
                .context("Replay duration must be an integer")?,
        ),
        Some("shutdown") => {
            r.shutdown()?;
            Ok(json!("stopped"))
        }
        _ => bail!("Unknown action."),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preserves_unrelated_paths_and_cleans_stale_sockets() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("control.sock");
        fs::write(&path, "keep").unwrap();
        assert!(remove_socket(&path).is_err());
        assert_eq!(fs::read_to_string(&path).unwrap(), "keep");
        let link = tmp.path().join("link");
        std::os::unix::fs::symlink(&path, &link).unwrap();
        assert!(remove_socket(&link).is_err());
        let stale = tmp.path().join("stale");
        drop(UnixListener::bind(&stale).unwrap());
        remove_socket(&stale).unwrap();
        assert!(!stale.exists());
    }

    #[test]
    fn runtime_checks_do_not_chmod_shared_parent() {
        let tmp = tempfile::tempdir().unwrap();
        let base = tmp.path().join("shared");
        fs::create_dir(&base).unwrap();
        fs::set_permissions(&base, fs::Permissions::from_mode(0o755)).unwrap();
        assert!(private(&base).is_err());
        assert_eq!(fs::metadata(base).unwrap().mode() & 0o777, 0o755);
    }
}
