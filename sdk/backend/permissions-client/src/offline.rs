//! Shared disk format for the Java, Rust, Pumpkin and C clients. A snapshot
//! contains only subjects from the last observed proxy revision.
use std::{
    collections::BTreeMap,
    fs::{self, File, OpenOptions},
    io::{self, BufWriter, Write},
    path::{Path, PathBuf},
    sync::{
        Arc,
        atomic::{AtomicU64, Ordering},
    },
    time::{Duration, Instant},
};

use rift_permissions::{CompiledSubject, Uuid, wire::SubjectBatchReply};
use serde::Serialize;

use crate::{Error, OfflinePolicy, config::Fallback};

#[derive(Default)]
pub(crate) struct Offline {
    path: Option<PathBuf>,
    fallback: Option<Fallback>,
    revision: u64,
    saved: BTreeMap<Uuid, Arc<CompiledSubject>>,
    inactive: BTreeMap<Uuid, Instant>,
    dirty: bool,
}

impl Offline {
    pub fn load(policy: &OfflinePolicy) -> Result<Self, Error> {
        let mut offline = Self::default();
        match policy {
            OfflinePolicy::Deny => {}
            OfflinePolicy::FallbackFile(path) => {
                let text = fs::read_to_string(path)
                    .map_err(|error| Error::Config(format!("{}: {error}", path.display())))?;
                offline.fallback = Some(Fallback::parse(&text)?);
            }
            OfflinePolicy::LastSnapshot(path) => {
                offline.path = Some(path.clone());
                match Self::read(path) {
                    Ok((revision, saved)) => {
                        offline.revision = revision;
                        offline.saved = saved;
                    }
                    Err(error) if error.kind() == io::ErrorKind::NotFound => {}
                    Err(error) => log::warn!("Ignoring Rift snapshot {}: {error}", path.display()),
                }
            }
        }
        Ok(offline)
    }

    fn read(path: &Path) -> io::Result<(u64, BTreeMap<Uuid, Arc<CompiledSubject>>)> {
        let snapshot: SubjectBatchReply = serde_json::from_slice(&fs::read(path)?)?;
        let mut saved = BTreeMap::new();
        for subject in snapshot.subjects {
            if subject.revision != snapshot.revision
                || saved.insert(subject.uuid, Arc::new(subject)).is_some()
            {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "mixed revisions or duplicate subjects",
                ));
            }
        }
        Ok((snapshot.revision, saved))
    }

    pub fn revision(&self) -> u64 {
        self.revision
    }

    pub fn get(&self, id: Uuid) -> Option<Arc<CompiledSubject>> {
        match &self.fallback {
            Some(data) => data
                .subject(id)
                .map(Arc::new)
                .inspect_err(|error| log::warn!("Cannot compile fallback for {id}: {error}"))
                .ok(),
            None => self.saved.get(&id).cloned(),
        }
    }

    pub fn advance(&mut self, revision: u64, force: bool) {
        if self.path.is_some() && (self.revision != revision || force) {
            self.saved.clear();
            self.inactive.clear();
            self.dirty = true;
        }
        self.revision = revision;
    }

    pub fn remember(&mut self, subject: Arc<CompiledSubject>) {
        if self.path.is_some()
            && subject.revision == self.revision
            && self.saved.get(&subject.uuid) != Some(&subject)
        {
            self.saved.insert(subject.uuid, subject);
            self.dirty = true;
        }
    }

    pub fn forget(&mut self, uuid: Uuid) {
        self.inactive.remove(&uuid);
        self.dirty |= self.saved.remove(&uuid).is_some();
    }

    pub fn dirty(&self) -> bool {
        self.dirty
    }

    pub fn next_expiry(&self, now: u64) -> Option<u64> {
        self.fallback.as_ref()?.next_expiry(now)
    }

    // Only prune when the proxy is reachable and can supply missing subjects.
    pub fn prune(&mut self, now: Instant, active: impl Fn(&Uuid) -> bool) {
        self.saved.retain(|id, _| {
            if active(id) {
                self.inactive.remove(id);
            } else if now.duration_since(*self.inactive.entry(*id).or_insert(now))
                >= Duration::from_secs(600)
            {
                self.inactive.remove(id);
                self.dirty = true;
                return false;
            }
            true
        });
    }

    // One writer takes a cheap immutable snapshot. The game-facing lock
    // must be released before serializing or performing filesystem I/O.
    pub fn take_write(&mut self) -> Option<(PathBuf, Snapshot)> {
        if !self.dirty {
            return None;
        }
        self.dirty = false;
        Some((
            self.path.clone()?,
            Snapshot {
                revision: self.revision,
                subjects: self.saved.values().cloned().collect(),
            },
        ))
    }

    pub fn retry(&mut self) {
        self.dirty = true;
    }
}

#[derive(Serialize)]
pub(crate) struct Snapshot {
    revision: u64,
    subjects: Vec<Arc<CompiledSubject>>,
}

impl Snapshot {
    pub fn write(&self, path: &Path) -> io::Result<()> {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        let (temp, file) = loop {
            let temp = path.with_file_name(format!(
                ".rift-perms-{}-{}.tmp",
                std::process::id(),
                NEXT.fetch_add(1, Ordering::Relaxed)
            ));
            match create(&temp) {
                Ok(file) => break (temp, file),
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => continue,
                Err(error) => return Err(error),
            }
        };
        let result = (|| {
            let mut writer = BufWriter::new(file);
            serde_json::to_writer(&mut writer, self)?;
            writer.flush()?;
            writer.get_ref().sync_all()?;
            drop(writer);
            fs::rename(&temp, path)
        })();
        if result.is_err() {
            let _ = fs::remove_file(temp);
        }
        result
    }
}

fn create(path: &Path) -> io::Result<File> {
    let mut options = OpenOptions::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    options.write(true).create_new(true).open(path)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn subject(id: u128) -> Arc<CompiledSubject> {
        Arc::new(CompiledSubject {
            revision: 9,
            uuid: Uuid::from_u128(id),
            primary_group: "default".into(),
            entries: vec![],
            prefix: vec![],
            suffix: vec![],
            meta: vec![],
        })
    }

    #[test]
    fn prune_only_inactive_subjects_and_clear_on_rollback() {
        let mut offline = Offline {
            path: Some("replica.json".into()),
            ..Offline::default()
        };
        let joined = subject(1);
        let left = subject(2);
        offline.advance(9, false);
        offline.remember(joined.clone());
        offline.remember(left.clone());
        assert_eq!(offline.take_write().unwrap().1.subjects.len(), 2);
        let active = |id: &Uuid| *id == joined.uuid;
        let now = Instant::now();
        offline.prune(now, active);
        offline.prune(now + Duration::from_secs(599), active);
        assert!(!offline.dirty());
        assert!(offline.get(left.uuid).is_some());
        offline.prune(now + Duration::from_secs(600), active);
        assert!(offline.get(left.uuid).is_none());
        assert_eq!(
            offline.take_write().unwrap().1.subjects,
            std::slice::from_ref(&joined)
        );
        offline.advance(8, false);
        assert!(offline.get(joined.uuid).is_none());
        assert!(offline.take_write().unwrap().1.subjects.is_empty());
    }

    #[test]
    fn malformed_snapshots_do_not_restore_any_subject() {
        let dir = std::env::temp_dir().join(format!("rift-snapshot-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        let file = dir.join("replica.json");
        let policy = OfflinePolicy::LastSnapshot(file.clone());
        for invalid in [
            Snapshot {
                revision: 8,
                subjects: vec![subject(1)],
            },
            Snapshot {
                revision: 9,
                subjects: vec![subject(1), subject(1)],
            },
        ] {
            invalid.write(&file).unwrap();
            let loaded = Offline::load(&policy).unwrap();
            assert!(loaded.saved.is_empty());
            assert_eq!(loaded.revision(), 0);
        }
        fs::remove_dir_all(dir).unwrap();
    }
}
