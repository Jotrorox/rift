//! A broker also publishes logins for other backends. Keep a bounded window
//! of wire messages and decode them only when the game requests that player.
use std::{
    collections::VecDeque,
    time::{Duration, Instant},
};

use rift_messaging::Message;
use rift_permissions::{CompiledSubject, Uuid};
use serde::Deserialize;

const LIFETIME: Duration = Duration::from_secs(60);
const MAX_PLAYERS: usize = 1024;
const MAX_BYTES: usize = 8 * 1024 * 1024;

#[derive(Clone, PartialEq, Eq, Deserialize)]
pub(crate) struct Version {
    pub(crate) revision: u64,
    expires: u64,
    started: u64,
    #[serde(default)]
    resync: u64,
    #[serde(default)]
    peer: String,
}

#[derive(Default)]
pub(crate) struct PreLogin {
    pending: VecDeque<(Uuid, Instant, Message)>,
    bytes: usize,
}

impl PreLogin {
    pub(crate) fn offer(&mut self, id: Uuid, message: Message, now: Instant) {
        self.take(id);
        self.bytes += message.payload.len();
        self.pending.push_back((id, now, message));
        self.prune(now);
    }

    pub(crate) fn prune(&mut self, now: Instant) {
        while let Some((_, received, _)) = self.pending.front() {
            if self.pending.len() <= MAX_PLAYERS
                && self.bytes <= MAX_BYTES
                && now.duration_since(*received) < LIFETIME
            {
                break;
            }
            self.bytes -= self.pending.pop_front().unwrap().2.payload.len();
        }
    }

    pub(crate) fn take(&mut self, id: Uuid) -> Option<Message> {
        let at = self.pending.iter().position(|(key, _, _)| *key == id)?;
        let (_, _, message) = self.pending.remove(at)?;
        self.bytes -= message.payload.len();
        Some(message)
    }
}

/// A federated publication may have the same revision as a different
/// broker's store. Compare the entire watch before trusting its contents.
pub(crate) fn decode(id: Uuid, message: Message, version: &Version) -> Option<CompiledSubject> {
    #[derive(Deserialize)]
    struct Push {
        watch: Version,
        #[serde(flatten)]
        subject: CompiledSubject,
    }
    let push: Push = serde_json::from_slice(&message.payload).ok()?;
    (push.watch == *version && push.subject.uuid == id && push.subject.revision == version.revision)
        .then_some(push.subject)
}

#[cfg(test)]
mod tests {
    use super::*;
    use rift_permissions::wire;
    use serde_json::json;

    const PLAYER: Uuid = Uuid::from_u128(123);

    fn watch() -> serde_json::Value {
        json!({"revision": 7, "expires": 500, "started": 12, "resync": 3, "peer": "east"})
    }

    fn push() -> Message {
        Message {
            subject: wire::update_subject(PLAYER).into(),
            reply: None,
            sender: None,
            payload: serde_json::to_vec(&json!({
                "uuid": PLAYER, "revision": 7, "watch": watch(), "primary_group": "builder",
                "entries": [], "prefix": [], "suffix": [], "meta": [],
            }))
            .unwrap()
            .into(),
        }
    }

    #[test]
    fn only_a_matching_player_and_live_store_can_prime_a_login() {
        let version = serde_json::from_value(watch()).unwrap();
        assert_eq!(
            decode(PLAYER, push(), &version).unwrap().primary_group,
            "builder"
        );
        assert!(decode(Uuid::from_u128(456), push(), &version).is_none());
        for key in ["revision", "expires", "started", "resync", "peer"] {
            let mut other = watch();
            other[key] = if key == "peer" {
                json!("west")
            } else {
                json!(8)
            };
            assert!(decode(PLAYER, push(), &serde_json::from_value(other).unwrap()).is_none());
        }
        let mut malformed = push();
        malformed.payload = b"{}".as_slice().into();
        assert!(decode(PLAYER, malformed, &version).is_none());
    }

    #[test]
    fn consume_once_and_evict_by_age_count_and_bytes() {
        let mut cache = PreLogin::default();
        let now = Instant::now();
        let message = push();
        cache.offer(PLAYER, message.clone(), now);
        cache.offer(PLAYER, message.clone(), now);
        assert_eq!(cache.take(PLAYER).unwrap(), message);
        assert!(cache.take(PLAYER).is_none());
        assert_eq!(cache.bytes, 0);
        cache.offer(PLAYER, message.clone(), now);
        cache.prune(now + LIFETIME);
        assert!(cache.take(PLAYER).is_none());
        for i in 0..=MAX_PLAYERS {
            cache.offer(Uuid::from_u128(i as u128), message.clone(), now);
        }
        assert!(cache.take(Uuid::from_u128(0)).is_none());
        assert_eq!(cache.pending.len(), MAX_PLAYERS);
        let mut big = message;
        big.payload = vec![0; MAX_BYTES].into();
        cache.offer(PLAYER, big, now);
        assert_eq!(cache.pending.len(), 1);
        assert_eq!(cache.bytes, MAX_BYTES);
    }
}
