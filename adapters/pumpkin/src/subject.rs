//! Evaluate the same ranked permission snapshots as the Java adapter.
use std::{
    cmp::Reverse,
    collections::{BTreeMap, BTreeSet},
};

use serde::{Deserialize, Deserializer, de::Error};
use uuid::Uuid;

pub const RESERVED: [&str; 5] = ["server", "group", "world", "dimension", "gamemode"];

pub(crate) fn valid_key(key: &str) -> bool {
    !key.is_empty()
        && key.len() <= 64
        && key
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c))
}

#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct ContextSet(BTreeSet<(String, String)>);

impl ContextSet {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn insert(&mut self, key: &str, value: &str) -> Result<(), &'static str> {
        if !valid_key(key)
            || value.is_empty()
            || value.len() > 256
            || value.bytes().any(|c| c <= 32 || c == b'=' || c == 127)
        {
            return Err("invalid context key or value");
        }
        let pair = (key.to_ascii_lowercase(), value.to_ascii_lowercase());
        if RESERVED.contains(&pair.0.as_str()) && self.0.iter().any(|p| p.0 == pair.0 && *p != pair)
        {
            return Err("contradictory reserved context values");
        }
        self.0.insert(pair);
        Ok(())
    }

    pub fn contains(&self, key: &str, value: &str) -> bool {
        self.0
            .contains(&(key.to_ascii_lowercase(), value.to_ascii_lowercase()))
    }

    pub(crate) fn report<'a>(&'a self, keys: &BTreeSet<String>) -> BTreeMap<&'a str, Vec<&'a str>> {
        let mut report: BTreeMap<&str, Vec<&str>> = BTreeMap::new();
        for (key, value) in &self.0 {
            if keys.contains(key) && !RESERVED.contains(&key.as_str()) {
                report.entry(key).or_default().push(value);
            }
        }
        report
    }

    pub(crate) fn scope(&mut self, server: &str, group: Option<&str>) {
        self.0.retain(|(key, _)| key != "server" && key != "group");
        self.0
            .insert(("server".into(), server.to_ascii_lowercase()));
        if let Some(group) = group {
            self.0.insert(("group".into(), group.to_ascii_lowercase()));
        }
    }
}

impl<'de> Deserialize<'de> for ContextSet {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        #[derive(Deserialize)]
        #[serde(untagged)]
        enum Values {
            One(String),
            All(Vec<String>),
        }
        let mut result = Self::new();
        for (k, values) in BTreeMap::<String, Values>::deserialize(d)? {
            let pairs = match values {
                Values::One(value) => vec![value],
                Values::All(values) if !values.is_empty() => values,
                Values::All(_) => return Err(D::Error::custom("empty context")),
            };
            for v in pairs {
                result.insert(&k, &v).map_err(D::Error::custom)?;
            }
        }
        Ok(result)
    }
}

#[derive(Clone, Debug, Deserialize)]
struct Scope {
    ctx: ContextSet,
    rank: u32,
    exp: Option<u64>,
}

impl Scope {
    fn active(&self, contexts: &ContextSet, now: u64) -> bool {
        self.exp.is_none_or(|end| now < end) && self.ctx.0.is_subset(&contexts.0)
    }

    fn priority(&self) -> (Reverse<u32>, usize) {
        (Reverse(self.rank), self.ctx.0.len())
    }
}

#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
enum Kind {
    Group,
    Perm,
}

#[derive(Clone, Debug, Deserialize)]
struct Rule {
    k: Kind,
    key: String,
    v: bool,
    #[serde(flatten)]
    scope: Scope,
}

impl Rule {
    fn specificity(&self, node: &str) -> Option<usize> {
        match self.k {
            Kind::Group => {
                (node.strip_prefix("group.") == Some(self.key.as_str())).then_some(usize::MAX)
            }
            Kind::Perm if self.key == node => Some(usize::MAX),
            Kind::Perm if self.key == "*" => Some(1),
            Kind::Perm => {
                let prefix = self.key.strip_suffix(".*")?;
                let rest = node.strip_prefix(prefix)?.strip_prefix('.')?;
                (!rest.is_empty()).then_some(prefix.len() + 2)
            }
        }
    }
}

#[derive(Clone, Debug, Deserialize)]
struct Decoration {
    p: i32,
    t: String,
    #[serde(flatten)]
    scope: Scope,
}

#[derive(Clone, Debug, Deserialize)]
struct Value {
    key: String,
    v: String,
    #[serde(flatten)]
    scope: Scope,
}

#[derive(Clone, Debug, Deserialize)]
pub struct Subject {
    pub uuid: Uuid,
    pub revision: u64,
    pub primary_group: String,
    entries: Vec<Rule>,
    prefix: Vec<Decoration>,
    suffix: Vec<Decoration>,
    meta: Vec<Value>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct Metadata {
    pub primary_group: String,
    pub prefix: Option<String>,
    pub suffix: Option<String>,
    pub meta: BTreeMap<String, String>,
}

fn valid_node(node: &str) -> bool {
    if node == "*" {
        return true;
    }
    node.len() <= 256
        && node
            .strip_suffix(".*")
            .unwrap_or(node)
            .split('.')
            .all(|segment| {
                !segment.is_empty()
                    && segment
                        .bytes()
                        .all(|c| c.is_ascii_alphanumeric() || b":_-".contains(&c))
            })
}

impl Subject {
    /// None means that Pumpkin's default or attachment should stand.
    pub fn check(&self, node: &str, contexts: &ContextSet, now: u64) -> Option<bool> {
        if !valid_node(node) {
            return None;
        }
        let node = node.to_ascii_lowercase();
        self.entries
            .iter()
            .filter(|r| r.scope.active(contexts, now))
            .filter_map(|r| {
                Some((
                    r.specificity(&node)?,
                    r.scope.ctx.0.len(),
                    Reverse(r.scope.rank),
                    !r.v,
                ))
            })
            .max()
            .map(|(_, _, _, denied)| !denied)
    }

    pub fn groups(&self, contexts: &ContextSet, now: u64) -> Vec<String> {
        let mut result = Vec::new();
        for e in &self.entries {
            if e.k == Kind::Group && e.scope.active(contexts, now) && !result.contains(&e.key) {
                result.push(e.key.clone());
            }
        }
        result
    }

    pub fn metadata(&self, contexts: &ContextSet, now: u64) -> Metadata {
        let decoration = |items: &[Decoration]| {
            items
                .iter()
                .rev()
                .filter(|d| d.scope.active(contexts, now))
                .max_by_key(|d| (d.p, d.scope.priority()))
                .map(|d| d.t.clone())
        };
        let mut best: BTreeMap<&str, &Value> = BTreeMap::new();
        for item in &self.meta {
            if item.scope.active(contexts, now)
                && best
                    .get(item.key.as_str())
                    .is_none_or(|old| item.scope.priority() > old.scope.priority())
            {
                best.insert(&item.key, item);
            }
        }
        Metadata {
            primary_group: self.primary_group.clone(),
            prefix: decoration(&self.prefix),
            suffix: decoration(&self.suffix),
            meta: best
                .into_iter()
                .map(|(key, item)| (key.to_owned(), item.v.clone()))
                .collect(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;

    #[test]
    fn permission_fixture_corpus() {
        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../tests/fixtures/permissions");
        let mut tested = 0;
        for path in std::fs::read_dir(root).unwrap() {
            let path = path.unwrap().path();
            if !path
                .file_name()
                .unwrap()
                .to_string_lossy()
                .starts_with("resolve-")
            {
                continue;
            }
            let doc: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
            let subjects: BTreeMap<Uuid, Subject> =
                serde_json::from_value(doc["compiled"].clone()).unwrap();
            for kind in ["checks", "meta"] {
                for item in doc[kind].as_array().into_iter().flatten() {
                    let uuid = Uuid::parse_str(item["user"].as_str().unwrap()).unwrap();
                    let now = item["now"]
                        .as_u64()
                        .unwrap_or_else(|| doc["now"].as_u64().unwrap());
                    let ctx: ContextSet = item
                        .get("contexts")
                        .map(|v| serde_json::from_value(v.clone()).unwrap())
                        .unwrap_or_default();
                    let s = &subjects[&uuid];
                    assert_eq!(uuid, s.uuid);
                    if kind == "checks" {
                        assert_eq!(
                            s.check(item["node"].as_str().unwrap(), &ctx, now),
                            item["expect"].as_bool(),
                            "{path:?}"
                        );
                    } else {
                        let expect: Metadata =
                            serde_json::from_value(item["expect"].clone()).unwrap();
                        assert_eq!(s.metadata(&ctx, now), expect, "{path:?}");
                    }
                }
            }
            tested += 1;
        }
        assert!(tested >= 32);
    }
}
