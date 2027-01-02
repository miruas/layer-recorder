// SPDX-License-Identifier: GPL-3.0-only
//! Read Hyprland window classes without spawning hyprctl on every recorder tick.
//! Keep compositor I/O off the capture loop. Never forward or store window titles.
use serde_json::{Value, json};
use std::{
    env,
    io::{BufReader, Read, Write},
    os::unix::net::UnixStream,
    path::{Path, PathBuf},
    sync::mpsc::{self, Receiver, SyncSender},
    thread,
    time::{Duration, Instant},
};

fn query(path: &Path) -> Option<Value> {
    let mut socket = UnixStream::connect(path).ok()?;
    let limit = Some(Duration::from_millis(150));
    socket.set_read_timeout(limit).ok()?;
    socket.set_write_timeout(limit).ok()?;
    socket.write_all(b"j/activewindow").ok()?;
    let reader = BufReader::new(socket.take(65536));
    let window = serde_json::Deserializer::from_reader(reader)
        .into_iter::<Value>()
        .next()?
        .ok()?;
    let fields = window.as_object()?;
    let class = |key: &str| fields.get(key).and_then(Value::as_str).unwrap_or("");
    Some(json!({"class":class("class"), "initialClass":class("initialClass")}))
}

pub struct ActiveWindow {
    stop: SyncSender<()>,
    latest: Receiver<(Instant, Option<Value>)>,
}

impl ActiveWindow {
    pub fn new() -> Option<Self> {
        let signature = env::var("HYPRLAND_INSTANCE_SIGNATURE").ok()?;
        if signature.is_empty()
            || signature.contains('/')
            || matches!(signature.as_str(), "." | "..")
        {
            return None;
        }
        let path = PathBuf::from(env::var_os("XDG_RUNTIME_DIR")?)
            .join("hypr")
            .join(signature)
            .join(".socket.sock");
        if !path.exists() {
            return None;
        }
        let (tx, latest) = mpsc::sync_channel(2);
        let (stop, shutdown) = mpsc::sync_channel(0);
        thread::Builder::new()
            .name("window-class".into())
            .spawn(move || {
                loop {
                    let sample = query(&path);
                    if let Err(mpsc::TrySendError::Disconnected(_)) =
                        tx.try_send((Instant::now(), sample))
                    {
                        break;
                    }
                    if !matches!(
                        shutdown.recv_timeout(Duration::from_millis(950)),
                        Err(mpsc::RecvTimeoutError::Timeout)
                    ) {
                        break;
                    }
                }
            })
            .ok()?;
        Some(Self { stop, latest })
    }

    pub fn sample(&self) -> Option<Value> {
        let (at, class) = self.latest.try_iter().last()?;
        (at.elapsed() < Duration::from_secs(2))
            .then_some(class)
            .flatten()
    }
}

impl Drop for ActiveWindow {
    fn drop(&mut self) {
        let _ = self.stop.try_send(());
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::net::UnixListener;

    #[test]
    fn only_forward_class_fields() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("socket");
        let server = UnixListener::bind(&path).unwrap();
        let worker = thread::spawn(move || {
            let (mut stream, _) = server.accept().unwrap();
            let mut buf = [0; 14];
            stream.read_exact(&mut buf).unwrap();
            assert_eq!(&buf, b"j/activewindow");
            stream
                .write_all(br#"{"class":"Game","title":"private","pid":1}"#)
                .unwrap();
        });
        assert_eq!(
            query(&path),
            Some(json!({"class":"Game","initialClass":""}))
        );
        worker.join().unwrap();
    }
}
