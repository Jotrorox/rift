//! Isolated filesystem materialization for service instances.
//!
//! Runtime callers must stop and reap a server before removing its directory.
use std::{
    fs,
    io::{self, Write},
    path::{Component, Path, PathBuf},
    sync::atomic::{AtomicU64, Ordering},
    time::{SystemTime, UNIX_EPOCH},
};

use serde_json::{Value, json};

use crate::config::{Config, InstanceStorage, ServiceInstance};

pub(crate) const MARKER: &str = ".rift-instance.json";
static NEXT: AtomicU64 = AtomicU64::new(0);

/// A receipt allows failed registration to roll back only newly created data.
#[derive(Debug)]
pub struct Provisioned {
    created: bool,
    marker: Option<Value>,
}

/// Persist this plan before touching storage. Its generation identifies both
/// the published directory and any unfinished copy, across process restarts.
#[derive(Debug, Clone, serde::Serialize, serde::Deserialize)]
pub struct Plan {
    pub directory: PathBuf,
    pub marker: Option<Value>,
    pub stage: Option<PathBuf>,
    pub created: bool,
}

pub fn plan(config: &Config, name: &str) -> io::Result<Plan> {
    let (instance, directory) = definition(config, name)?;
    let Some(template) = &instance.template else {
        return Ok(Plan {
            directory,
            marker: None,
            stage: None,
            created: false,
        });
    };
    match fs::symlink_metadata(&directory) {
        Ok(_) => {
            if instance.storage != InstanceStorage::Persistent {
                return Err(invalid("disposable instance directory already exists"));
            }
            let marker = read_marker(&directory)?;
            verify_marker(&marker, instance, name)?;
            validate_tree(&directory, false)?;
            Ok(Plan {
                directory,
                marker: Some(marker),
                stage: None,
                created: false,
            })
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            let generation = generation();
            let stage = directory
                .parent()
                .unwrap()
                .join(format!(".rift-stage-{generation}"));
            Ok(Plan {
                directory,
                marker: Some(json!({"format":1,"group":instance.group,"name":name,
                    "template":template,"storage":instance.storage.as_str(),"generation":generation})),
                stage: Some(stage),
                created: true,
            })
        }
        Err(error) => Err(error),
    }
}

pub fn provision(config: &Config, name: &str) -> io::Result<()> {
    provision_tracked(config, name).map(|_| ())
}

pub fn provision_tracked(config: &Config, name: &str) -> io::Result<Provisioned> {
    let plan = plan(config, name)?;
    provision_planned(config, name, &plan)
}

pub fn provision_planned(config: &Config, name: &str, plan: &Plan) -> io::Result<Provisioned> {
    let (instance, directory) = definition(config, name)?;
    validate_plan(instance, name, plan)?;
    if directory != plan.directory {
        return Err(invalid("instance directory changed after planning"));
    }
    let Some(template_name) = &instance.template else {
        if instance.storage.discards_data() {
            return Err(invalid(format!(
                "{} instances require a template",
                instance.storage.as_str()
            )));
        }
        fs::create_dir_all(&directory)?;
        return Ok(Provisioned {
            created: false,
            marker: None,
        });
    };
    if fs::symlink_metadata(&directory).is_ok() {
        if instance.storage != InstanceStorage::Persistent {
            return Err(invalid("disposable instance directory already exists"));
        }
        let marker = read_marker(&directory)?;
        verify_marker(&marker, instance, name)?;
        if plan.created || Some(&marker) != plan.marker.as_ref() {
            return Err(invalid("instance ownership changed after planning"));
        }
        validate_tree(&directory, false)?;
        let template = config.templates.get(template_name);
        write_properties(
            &directory,
            instance.port,
            LOCAL_BIND,
            &managed_properties(config, template),
        )?;
        return Ok(Provisioned {
            created: false,
            marker: Some(marker),
        });
    }
    let template = config
        .templates
        .get(template_name)
        .ok_or_else(|| invalid("unknown server template"))?;
    // Check every input before creating any output, including directory aliases.
    if let Some(software) = &template.software
        && !template.server_jar.is_file()
    {
        return Err(io::Error::new(
            io::ErrorKind::NotFound,
            format!("software {} has not been downloaded yet", software.key()),
        ));
    }
    let forwarding = match (&template.software, &config.forwarding) {
        (Some(software), Some(forwarding)) if software.kind.paper_family() => {
            let secret = forwarding
                .secret_env
                .as_ref()
                .map(|variable| {
                    std::env::var(variable).map_err(|_| {
                        invalid(format!(
                            "set {variable} so new instances can be configured for {} forwarding",
                            forwarding.mode.as_str()
                        ))
                    })
                })
                .transpose()?;
            Some(InstanceForwarding::new(
                forwarding.mode,
                secret,
                config.authentication.online_mode,
            )?)
        }
        _ => None,
    };
    let assets = Assets {
        jar: template.server_jar.clone(),
        configs: template.configs.clone(),
        plugins: template.plugins.clone(),
        map: template.map.clone(),
        accept_eula: template.accept_eula,
        forwarding,
        properties: managed_properties(config, Some(template)),
    };
    let stage = plan
        .stage
        .as_ref()
        .ok_or_else(|| invalid("missing provisioning stage"))?;
    let marker = plan
        .marker
        .as_ref()
        .ok_or_else(|| invalid("missing stored storage ownership"))?;
    materialize(
        &directory,
        stage,
        marker,
        &assets,
        instance.port,
        LOCAL_BIND,
    )?;
    Ok(Provisioned {
        created: true,
        marker: plan.marker.clone(),
    })
}

/// Local servers bind loopback; Rift is their only client.
const LOCAL_BIND: &str = "127.0.0.1";

/// The files a new instance is built from, all already present on this host.
#[derive(Debug, Clone)]
pub(crate) struct Assets {
    pub jar: PathBuf,
    /// Overlaid onto the server root in order; later layers win.
    pub configs: Vec<PathBuf>,
    pub plugins: Vec<PathBuf>,
    pub map: Option<PathBuf>,
    pub accept_eula: bool,
    pub forwarding: Option<InstanceForwarding>,
    pub properties: Vec<Property>,
}

/// How a new Paper-family instance accepts Rift's player forwarding.
#[derive(Debug, Clone)]
pub(crate) enum InstanceForwarding {
    /// The secret, and whether players are authenticated online.
    Velocity(String, bool),
    BungeeCord,
    /// The token the BungeeGuard plugin accepts.
    BungeeGuard(String),
}

impl InstanceForwarding {
    pub(crate) fn new(
        mode: crate::config::ForwardingMode,
        secret: Option<String>,
        online_mode: bool,
    ) -> io::Result<Self> {
        use crate::config::ForwardingMode;
        let secret = || {
            secret
                .clone()
                .ok_or_else(|| invalid("missing forwarding secret"))
        };
        Ok(match mode {
            ForwardingMode::Velocity => Self::Velocity(secret()?, online_mode),
            ForwardingMode::BungeeCord => Self::BungeeCord,
            ForwardingMode::BungeeGuard => Self::BungeeGuard(secret()?),
        })
    }
}

/// Build a new instance in `stage`, then publish it as `directory`. Fails
/// without leaving anything behind if any input is missing or unsafe. Shared
/// by local provisioning and `rift node` agents.
pub(crate) fn materialize(
    directory: &Path,
    stage: &Path,
    marker: &Value,
    assets: &Assets,
    port: u16,
    bind: &str,
) -> io::Result<()> {
    let jar = source(&assets.jar, directory, false)?;
    let configs = assets
        .configs
        .iter()
        .map(|path| source(path, directory, true))
        .collect::<io::Result<Vec<_>>>()?;
    let map = assets
        .map
        .as_ref()
        .map(|path| source(path, directory, true))
        .transpose()?;
    let mut plugins = Vec::new();
    let mut plugin_names = std::collections::BTreeSet::new();
    for path in &assets.plugins {
        let path = source(path, directory, false)?;
        let basename = path
            .file_name()
            .ok_or_else(|| invalid("plugin has no filename"))?
            .to_owned();
        if !plugin_names.insert(basename.clone()) {
            return Err(invalid("plugin filenames must be unique"));
        }
        plugins.push((path, basename));
    }
    let parent = directory
        .parent()
        .ok_or_else(|| invalid("instance directory has no parent"))?;
    fs::create_dir_all(parent)?;
    checked_path(parent)?;
    fs::create_dir(stage)?;
    let result = (|| {
        // Write ownership atomically before copying; recovery can recognize a partial tree.
        write_marker(stage, marker)?;
        // Later layers override earlier ones, like CloudNet template priorities.
        for layer in &configs {
            copy_tree(layer, stage, true)?;
        }
        copy_file(&jar, &stage.join("server.jar"))?;
        if !plugins.is_empty() {
            fs::create_dir_all(stage.join("plugins"))?;
            for (plugin, basename) in plugins {
                copy_file(&plugin, &stage.join("plugins").join(basename))?;
            }
        }
        if let Some(map) = map {
            copy_tree(&map, &stage.join("world"), false)?;
        }
        if assets.accept_eula {
            write_file(
                &stage.join("eula.txt"),
                b"# Accepted in Rift's template configuration.\neula=true\n",
            )?;
        }
        if let Some(forwarding) = &assets.forwarding {
            write_forwarding(stage, forwarding)?;
        }
        write_properties(stage, port, bind, &assets.properties)?;
        sync_tree(stage)?;
        // Recheck immediately before publishing, so an existing world is never replaced.
        checked_path(directory)?;
        if fs::symlink_metadata(directory).is_ok() {
            return Err(invalid("instance directory appeared during provisioning"));
        }
        fs::rename(stage, directory)?;
        sync_directory(parent)
    })();
    if result.is_err() {
        let _ = fs::remove_dir_all(stage);
    }
    result
}

/// The `prepare` command that builds instance `name` on its node. Template
/// assets must live in `template_storage`, which agents fetch over HTTP.
pub fn remote_prepare(config: &Config, name: &str) -> io::Result<crate::node::protocol::Prepare> {
    let instance = config
        .instances
        .get(name)
        .ok_or_else(|| invalid("unknown instance"))?;
    let node = instance
        .node
        .as_ref()
        .and_then(|node| config.nodes.get(node))
        .ok_or_else(|| invalid("instance has no configured node"))?;
    let server = config
        .managed_servers
        .get(name)
        .ok_or_else(|| invalid("instance has no managed server"))?;
    if instance.storage == InstanceStorage::Ephemeral {
        return Err(invalid("ephemeral instances run on this host only"));
    }
    let template = instance
        .template
        .as_ref()
        .map(|template| {
            config
                .templates
                .get(template)
                .ok_or_else(|| invalid("unknown server template"))
        })
        .transpose()?;
    let mut prepare = crate::node::protocol::Prepare {
        server: name.to_owned(),
        group: instance.group.clone(),
        directory: server.directory.clone(),
        template: instance.template.clone(),
        storage: instance.storage,
        port: instance.port,
        bind: node.address.clone(),
        software: None,
        server_jar: None,
        configs: Vec::new(),
        plugins: Vec::new(),
        map: None,
        accept_eula: false,
        forwarding: None,
        forwarding_mode: None,
        forwarding_secret: None,
        properties: managed_properties(config, template)
            .into_iter()
            .map(|property| match property {
                Property::Replace(name, value) => (name.into(), value.into(), true),
                Property::Default(name, value) => (name.into(), value.into(), false),
            })
            .collect(),
    };
    let Some(template) = template else {
        if instance.storage == InstanceStorage::Disposable {
            return Err(invalid("disposable instances require a template"));
        }
        return Ok(prepare);
    };
    let assets = remote_template_assets(config, instance.template.as_deref().unwrap_or_default())?;
    if let Some(software) = &template.software
        && let Some(forwarding) = &config.forwarding
        && software.kind.paper_family()
    {
        prepare.forwarding = Some(config.authentication.online_mode);
        // Older agents know only Velocity and ignore this field.
        prepare.forwarding_mode = (forwarding.mode != crate::config::ForwardingMode::Velocity)
            .then(|| forwarding.mode.as_str().to_owned());
    }
    prepare.software = assets.software;
    prepare.server_jar = assets.server_jar;
    prepare.configs = assets.configs;
    prepare.plugins = assets.plugins;
    prepare.map = assets.map;
    prepare.accept_eula = template.accept_eula;
    Ok(prepare)
}

/// What an agent downloads for template `name`: its software, and its local
/// assets as paths relative to `template_storage`, which agents fetch over
/// HTTP. Assets elsewhere cannot be used on nodes.
pub fn remote_template_assets(
    config: &Config,
    name: &str,
) -> io::Result<crate::node::protocol::TemplateAssets> {
    let template = config
        .templates
        .get(name)
        .ok_or_else(|| invalid("unknown server template"))?;
    let storage = checked_path(&config.template_storage)?;
    let relative = |path: &Path| -> io::Result<String> {
        let path = checked_path(path)?;
        let inside = path.strip_prefix(&storage).map_err(|_| {
            invalid(format!(
                "{} must be inside template_storage ({}) to be used on nodes",
                path.display(),
                storage.display()
            ))
        })?;
        let segments: Vec<_> = inside
            .components()
            .map(|component| component.as_os_str().to_str().map(str::to_owned))
            .collect::<Option<_>>()
            .ok_or_else(|| invalid("template paths used on nodes must be UTF-8"))?;
        if segments.is_empty() {
            return Err(invalid(
                "template_storage itself cannot be a template asset",
            ));
        }
        Ok(segments.join("/"))
    };
    let (software, server_jar) = match &template.software {
        Some(software) => (Some(software.into()), None),
        None => (None, Some(relative(&template.server_jar)?)),
    };
    Ok(crate::node::protocol::TemplateAssets {
        template: name.to_owned(),
        software,
        server_jar,
        configs: template
            .configs
            .iter()
            .map(|path| relative(path))
            .collect::<io::Result<_>>()?,
        plugins: template
            .plugins
            .iter()
            .map(|path| relative(path))
            .collect::<io::Result<_>>()?,
        map: template.map.as_deref().map(relative).transpose()?,
    })
}

/// Agent side of `prepare`: reuse an owned persistent directory, or build a
/// new one from `assets` (already fetched into the agent's cache).
pub(crate) fn prepare_on_node(
    prepare: &crate::node::protocol::Prepare,
    directory: &Path,
    assets: Option<&Assets>,
) -> io::Result<Value> {
    let instance = ServiceInstance {
        group: prepare.group.clone(),
        port: prepare.port,
        template: prepare.template.clone(),
        storage: prepare.storage,
        node: None,
    };
    let properties: Vec<Property> = prepare
        .properties
        .iter()
        .map(|(name, value, replace)| {
            if *replace {
                Property::Replace(name.clone().into(), value.clone().into())
            } else {
                Property::Default(name.clone().into(), value.clone().into())
            }
        })
        .collect();
    let directory = checked_path(directory)?;
    if exists(&directory)? {
        if prepare.storage != InstanceStorage::Persistent {
            return Err(invalid("disposable instance directory already exists"));
        }
        if prepare.template.is_none() {
            return Ok(json!({"created": false, "marker": Value::Null}));
        }
        let marker = read_marker(&directory)?;
        verify_marker(&marker, &instance, &prepare.server)?;
        validate_tree(&directory, false)?;
        write_properties(&directory, prepare.port, &prepare.bind, &properties)?;
        return Ok(json!({"created": false, "marker": marker}));
    }
    let Some(template) = &prepare.template else {
        if prepare.storage == InstanceStorage::Disposable {
            return Err(invalid("disposable instances require a template"));
        }
        fs::create_dir_all(&directory)?;
        return Ok(json!({"created": false, "marker": Value::Null}));
    };
    let assets = assets.ok_or_else(|| invalid("template assets were not fetched"))?;
    let generation = generation();
    let stage = directory
        .parent()
        .ok_or_else(|| invalid("instance directory has no parent"))?
        .join(format!(".rift-stage-{generation}"));
    let marker = json!({"format":1,"group":prepare.group,"name":prepare.server,
        "template":template,"storage":prepare.storage.as_str(),"generation":generation});
    materialize(
        &directory,
        &stage,
        &marker,
        assets,
        prepare.port,
        &prepare.bind,
    )?;
    Ok(json!({"created": true, "marker": marker}))
}

/// Agent side of `remove`: delete a disposable directory Rift created for
/// exactly this server. Persistent data always stays.
pub(crate) fn remove_on_node(
    server: &str,
    directory: &Path,
    storage: InstanceStorage,
) -> io::Result<bool> {
    if storage == InstanceStorage::Persistent {
        return Ok(false);
    }
    let directory = checked_path(directory)?;
    if !exists(&directory)? {
        return Ok(false);
    }
    let marker = read_marker(&directory)?;
    if marker.get("name") != Some(&json!(server))
        || marker.get("storage") != Some(&json!(InstanceStorage::Disposable.as_str()))
    {
        return Err(invalid(
            "instance ownership marker does not match; refusing to delete",
        ));
    }
    validate_tree(&directory, false)?;
    fs::remove_dir_all(&directory)?;
    if let Some(parent) = directory.parent() {
        sync_directory(parent)?;
    }
    Ok(true)
}

/// Agent side of `discard`: delete the persistent directory of `server`
/// after it moved to another node. The directory must be named after the
/// server and, where it has an ownership marker, belong to it.
pub(crate) fn discard_on_node(server: &str, directory: &Path) -> io::Result<bool> {
    let directory = checked_path(directory)?;
    if !exists(&directory)? {
        return Ok(false);
    }
    if directory.file_name() != Some(std::ffi::OsStr::new(server)) {
        return Err(invalid(
            "the directory is not named after the server; refusing to delete",
        ));
    }
    if exists(&directory.join(MARKER))?
        && read_marker(&directory)?.get("name") != Some(&json!(server))
    {
        return Err(invalid(
            "instance ownership marker does not match; refusing to delete",
        ));
    }
    validate_tree(&directory, false)?;
    fs::remove_dir_all(&directory)?;
    if let Some(parent) = directory.parent() {
        sync_directory(parent)?;
    }
    Ok(true)
}

/// The disposable instance a directory belongs to, from its ownership marker.
pub(crate) fn disposable_owner(directory: &Path) -> Option<String> {
    let marker = read_marker(directory).ok()?;
    (marker.get("storage") == Some(&json!(InstanceStorage::Disposable.as_str())))
        .then(|| marker.get("name")?.as_str().map(str::to_owned))
        .flatten()
}

pub(crate) fn validate_plan(instance: &ServiceInstance, name: &str, plan: &Plan) -> io::Result<()> {
    if checked_path(&plan.directory)? != plan.directory {
        return Err(invalid(
            "stored instance directory must be absolute and normalized",
        ));
    }
    if let Some(marker) = &plan.marker {
        verify_marker(marker, instance, name)?;
        let token = marker["generation"].as_str().unwrap();
        if token.len() > 128
            || !token
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'-')
        {
            return Err(invalid("invalid stored ownership generation"));
        }
        let expected = plan
            .directory
            .parent()
            .unwrap()
            .join(format!(".rift-stage-{token}"));
        if plan.stage.as_ref().is_some_and(|stage| *stage != expected)
            || plan.created != plan.stage.is_some()
        {
            return Err(invalid("invalid stored provisioning stage"));
        }
    } else if instance.template.is_some()
        || instance.storage.discards_data()
        || plan.created
        || plan.stage.is_some()
    {
        return Err(invalid("missing stored storage ownership"));
    }
    Ok(())
}

/// [`validate_restored`] for a registered instance: an ephemeral instance
/// has no directory between runs.
pub(crate) fn validate_registered(instance: &ServiceInstance, plan: &Plan) -> io::Result<()> {
    if instance.storage == InstanceStorage::Ephemeral && !exists(&plan.directory)? {
        return checked_path(&plan.directory).map(drop);
    }
    validate_restored(plan)
}

/// Validate existing storage without reseeding it or changing properties.
pub(crate) fn validate_restored(plan: &Plan) -> io::Result<()> {
    checked_path(&plan.directory)?;
    if let Some(expected) = &plan.marker
        && read_marker(&plan.directory)? != *expected
    {
        return Err(invalid(
            "instance storage ownership changed; refusing to restore",
        ));
    }
    if !fs::symlink_metadata(&plan.directory)?.is_dir() {
        return Err(invalid("instance directory is not a directory"));
    }
    validate_tree(&plan.directory, false)
}

pub(crate) fn rollback_plan(plan: &Plan) -> io::Result<()> {
    if plan.created && exists(&plan.directory)? {
        validate_restored(plan)?;
        let stage = plan.stage.as_ref().unwrap();
        checked_path(stage)?;
        if exists(stage)? {
            return Err(invalid("rollback staging directory already exists"));
        }
        // Journaled staging remains recognizable even if recursive deletion is
        // interrupted after removing its ownership marker.
        fs::rename(&plan.directory, stage)?;
        sync_directory(plan.directory.parent().unwrap())?;
    }
    if let Some(stage) = &plan.stage
        && exists(stage)?
    {
        checked_path(stage)?;
        let marker = stage.join(MARKER);
        if exists(&marker)? && Some(read_marker(stage)?) != plan.marker {
            return Err(invalid("staging ownership changed; refusing recovery"));
        }
        validate_tree(stage, false)?;
        fs::remove_dir_all(stage)?;
        sync_directory(stage.parent().unwrap())?;
    }
    Ok(())
}

pub(crate) fn tombstone(plan: &Plan) -> io::Result<PathBuf> {
    let token = plan
        .marker
        .as_ref()
        .and_then(|m| m["generation"].as_str())
        .ok_or_else(|| invalid("disposable storage has no ownership generation"))?;
    Ok(plan
        .directory
        .parent()
        .unwrap()
        .join(format!(".rift-remove-{token}")))
}

/// Rename before deleting so partial recursive deletion never loses the
/// registered path's ownership proof. The database journals the deletion phase.
pub(crate) fn retire_storage(plan: &Plan) -> io::Result<()> {
    let tomb = tombstone(plan)?;
    checked_path(&tomb)?;
    if exists(&tomb)? {
        if exists(&plan.directory)? || Some(read_marker(&tomb)?) != plan.marker {
            return Err(invalid("removal storage ownership conflict"));
        }
    } else if exists(&plan.directory)? {
        validate_restored(plan)?;
        fs::rename(&plan.directory, &tomb)?;
        sync_directory(tomb.parent().unwrap())?;
    }
    Ok(())
}

pub(crate) fn delete_retired(plan: &Plan) -> io::Result<()> {
    let tomb = tombstone(plan)?;
    checked_path(&tomb)?;
    if exists(&tomb)? {
        if exists(&tomb.join(MARKER))? && Some(read_marker(&tomb)?) != plan.marker {
            return Err(invalid("removal storage ownership changed"));
        }
        validate_tree(&tomb, false)?;
        fs::remove_dir_all(&tomb)?;
        sync_directory(tomb.parent().unwrap())?;
    }
    Ok(())
}

fn exists(path: &Path) -> io::Result<bool> {
    match fs::symlink_metadata(path) {
        Ok(_) => Ok(true),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error),
    }
}

fn sync_tree(path: &Path) -> io::Result<()> {
    for entry in fs::read_dir(path)? {
        let path = entry?.path();
        if path.is_dir() {
            sync_tree(&path)?;
        } else {
            fs::OpenOptions::new().write(true).open(path)?.sync_all()?;
        }
    }
    sync_directory(path)
}

fn sync_directory(path: &Path) -> io::Result<()> {
    #[cfg(unix)]
    fs::File::open(path)?.sync_all()?;
    #[cfg(not(unix))]
    let _ = path;
    Ok(())
}

/// Preflight removal before changing runtime registration.
pub fn validate_remove(config: &Config, name: &str) -> io::Result<()> {
    let (instance, directory) = definition(config, name)?;
    if instance.storage == InstanceStorage::Persistent
        || (instance.storage == InstanceStorage::Ephemeral && !exists(&directory)?)
    {
        return Ok(());
    }
    let marker = read_marker(&directory)?;
    verify_marker(&marker, instance, name)?;
    validate_tree(&directory, false)
}

/// Remove disposable and ephemeral data only. The caller must first stop and
/// reap the process.
pub fn remove(config: &Config, name: &str) -> io::Result<()> {
    validate_remove(config, name)?;
    let (instance, directory) = definition(config, name)?;
    if instance.storage.discards_data() && exists(&directory)? {
        fs::remove_dir_all(directory)?;
    }
    Ok(())
}

/// Builds an ephemeral instance's directory from its template for each run
/// and deletes it after the run. Every copy carries the ownership marker the
/// instance was created with, so registration, restore and removal keep
/// recognizing it.
#[derive(Debug)]
pub(crate) struct Fresh {
    /// The configuration the instance was registered with; like its process
    /// definition, a reload does not change it, but template files do.
    config: std::sync::Arc<Config>,
    name: String,
    /// The creation plan's marker, from the instance database or the first copy.
    marker: std::sync::OnceLock<Value>,
    /// The current copy is the unused one built at creation.
    pristine: std::sync::atomic::AtomicBool,
}

impl Fresh {
    /// `None` unless `name` is an ephemeral instance on this host. `created`
    /// means its directory was provisioned just now, so its first run may
    /// use that copy.
    pub(crate) fn new(config: &std::sync::Arc<Config>, name: &str, created: bool) -> Option<Self> {
        let instance = config.instances.get(name)?;
        if instance.storage != InstanceStorage::Ephemeral || instance.node.is_some() {
            return None;
        }
        let fresh = Self {
            config: config.clone(),
            name: name.to_owned(),
            marker: std::sync::OnceLock::new(),
            pristine: false.into(),
        };
        if created
            && let Ok((instance, directory)) = definition(config, name)
            && let Ok(marker) = read_marker(&directory)
            && verify_marker(&marker, instance, name).is_ok()
        {
            let _ = fresh.marker.set(marker);
            fresh.pristine.store(true, Ordering::Release);
        }
        Some(fresh)
    }

    /// Whether the current copy is the unused one built at creation.
    pub(crate) fn pristine(&self) -> bool {
        self.pristine.load(Ordering::Acquire)
    }

    /// Adopt the marker recorded at creation; a different one already in
    /// use is refused.
    pub(crate) fn set_marker(&self, plan: &Plan) -> io::Result<()> {
        let marker = plan
            .marker
            .clone()
            .ok_or_else(|| invalid("missing stored storage ownership"))?;
        if self.marker.get_or_init(|| marker.clone()) != &marker {
            return Err(invalid("instance storage ownership changed"));
        }
        Ok(())
    }

    /// The plan of one copy: like a creation, journaled by its stage.
    fn plan(&self) -> io::Result<Plan> {
        let (_, directory) = definition(&self.config, &self.name)?;
        let marker = self
            .marker
            .get()
            .ok_or_else(|| invalid("ephemeral instance has no recorded ownership marker"))?;
        let token = marker["generation"]
            .as_str()
            .ok_or_else(|| invalid("missing stored ownership generation"))?;
        let stage = directory
            .parent()
            .ok_or_else(|| invalid("instance directory has no parent"))?
            .join(format!(".rift-stage-{token}"));
        Ok(Plan {
            directory,
            marker: Some(marker.clone()),
            stage: Some(stage),
            created: true,
        })
    }

    /// Replace whatever an earlier run left with a fresh copy of the template.
    pub(crate) fn provision(&self) -> io::Result<()> {
        let plan = self.plan()?;
        if self.pristine.swap(false, Ordering::AcqRel) && validate_restored(&plan).is_ok() {
            return Ok(());
        }
        rollback_plan(&plan)?;
        provision_planned(&self.config, &self.name, &plan).map(drop)
    }

    /// Delete the current copy, and any unfinished one. The caller must have
    /// stopped and reaped the process.
    pub(crate) fn discard(&self) -> io::Result<()> {
        self.pristine.store(false, Ordering::Release);
        rollback_plan(&self.plan()?)
    }
}

/// Roll back new materialization if runtime registration fails before spawning.
pub fn rollback(config: &Config, name: &str, receipt: &Provisioned) -> io::Result<()> {
    if !receipt.created {
        return Ok(());
    }
    let (_, directory) = definition(config, name)?;
    if Some(read_marker(&directory)?) != receipt.marker {
        return Err(invalid("instance ownership changed; refusing rollback"));
    }
    validate_tree(&directory, false)?;
    fs::remove_dir_all(directory)
}

fn definition<'a>(config: &'a Config, name: &str) -> io::Result<(&'a ServiceInstance, PathBuf)> {
    let instance = config
        .instances
        .get(name)
        .ok_or_else(|| invalid("unknown instance"))?;
    config
        .service_groups
        .get(&instance.group)
        .ok_or_else(|| invalid("unknown service group"))?;
    let server = config
        .managed_servers
        .get(name)
        .ok_or_else(|| invalid("instance has no managed server"))?;
    let directory = checked_path(&server.directory)?;
    for (other_name, other) in &config.managed_servers {
        if other_name == name {
            continue;
        }
        let other = checked_path(&other.directory)?;
        if directory.starts_with(&other) || other.starts_with(&directory) {
            return Err(invalid(
                "instance directory overlaps another managed server",
            ));
        }
    }
    Ok((instance, directory))
}

fn invalid(message: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, message.into())
}

// Reject symlink ancestors as well as symlink leaves, including paths with '..'.
pub(crate) fn checked_path(path: &Path) -> io::Result<PathBuf> {
    let absolute = if path.is_absolute() {
        path.to_owned()
    } else {
        std::env::current_dir()?.join(path)
    };
    let mut result = PathBuf::new();
    for component in absolute.components() {
        match component {
            // A Windows prefix (C: or \\?\C:) is not a rooted path yet.
            // Inspect it only after the following root component is appended.
            Component::Prefix(_) => {
                result.push(component.as_os_str());
                continue;
            }
            Component::CurDir => continue,
            Component::ParentDir => {
                result.pop();
            }
            _ => result.push(component.as_os_str()),
        }
        match fs::symlink_metadata(&result) {
            Ok(metadata) if metadata.file_type().is_symlink() => {
                return Err(invalid(format!(
                    "symlinks are not allowed: {}",
                    result.display()
                )));
            }
            Ok(_) => {}
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        }
    }
    if result.parent().is_none() {
        return Err(invalid("filesystem root cannot be an instance or source"));
    }
    Ok(result)
}

fn source(path: &Path, destination: &Path, directory: bool) -> io::Result<PathBuf> {
    let path = checked_path(path)?;
    let metadata = fs::symlink_metadata(&path)?;
    if (directory && !metadata.is_dir()) || (!directory && !metadata.is_file()) {
        return Err(invalid(format!(
            "unexpected template source type: {}",
            path.display()
        )));
    }
    if path.starts_with(destination) || (directory && destination.starts_with(&path)) {
        return Err(invalid("template source overlaps instance directory"));
    }
    if directory {
        validate_tree(&path, true)?;
    }
    Ok(path)
}

fn validate_tree(path: &Path, reject_marker: bool) -> io::Result<()> {
    validate_entry(path, reject_marker, true)
}

/// The console FIFO of a `keep_running` server, directly in its instance
/// directory: the one special file an instance may hold. A template may not.
#[cfg(unix)]
fn kept_console(path: &Path, metadata: &fs::Metadata) -> bool {
    use std::os::unix::fs::FileTypeExt;
    metadata.file_type().is_fifo()
        && path.file_name() == Some(std::ffi::OsStr::new(crate::managed::KEPT_CONSOLE_FILE))
}

#[cfg(not(unix))]
fn kept_console(_path: &Path, _metadata: &fs::Metadata) -> bool {
    false
}

fn validate_entry(path: &Path, reject_marker: bool, root: bool) -> io::Result<()> {
    let metadata = fs::symlink_metadata(path)?;
    if metadata.is_file() {
        return Ok(());
    }
    if !metadata.is_dir() {
        return Err(invalid(format!(
            "symlinks and special files are not allowed: {}",
            path.display()
        )));
    }
    for entry in fs::read_dir(path)? {
        let entry = entry?;
        if reject_marker && entry.file_name() == MARKER {
            return Err(invalid(
                "template may not supply an instance ownership marker",
            ));
        }
        let path = entry.path();
        if root && !reject_marker && kept_console(&path, &fs::symlink_metadata(&path)?) {
            continue;
        }
        validate_entry(&path, reject_marker, false)?;
    }
    Ok(())
}

fn copy_tree(source: &Path, destination: &Path, reject_marker: bool) -> io::Result<()> {
    checked_path(source)?;
    if !fs::symlink_metadata(source)?.is_dir() {
        return Err(invalid("template directory changed during copy"));
    }
    fs::create_dir_all(destination)?;
    for entry in fs::read_dir(source)? {
        let entry = entry?;
        if reject_marker && entry.file_name() == MARKER {
            return Err(invalid(
                "template may not supply an instance ownership marker",
            ));
        }
        let source = entry.path();
        let destination = destination.join(entry.file_name());
        let metadata = fs::symlink_metadata(&source)?;
        if metadata.is_dir() {
            copy_tree(&source, &destination, reject_marker)?;
        } else if metadata.is_file() {
            copy_file(&source, &destination)?;
        } else {
            return Err(invalid(
                "symlinks and special files are not allowed in templates",
            ));
        }
    }
    Ok(())
}

fn copy_file(source: &Path, destination: &Path) -> io::Result<()> {
    checked_path(source)?;
    if !fs::symlink_metadata(source)?.is_file() {
        return Err(invalid("template file changed during copy"));
    }
    fs::copy(source, destination)?;
    // Copies are independently writable, even when distributed templates are read-only.
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = fs::metadata(destination)?.permissions().mode();
        fs::set_permissions(destination, fs::Permissions::from_mode(mode | 0o200))?;
    }
    #[cfg(windows)]
    {
        let mut permissions = fs::metadata(destination)?.permissions();
        permissions.set_readonly(false);
        fs::set_permissions(destination, permissions)?;
    }
    Ok(())
}

fn write_marker(stage: &Path, marker: &Value) -> io::Result<()> {
    // Publish the marker by rename so a crash mid-write never leaves a zero-byte
    // or partial `.rift-instance.json` for `rollback_plan` to reject.
    let bytes = serde_json::to_vec_pretty(marker)?;
    let temporary = stage.join(format!("{MARKER}.tmp"));
    let mut file = fs::File::create(&temporary)?;
    file.write_all(&bytes)?;
    file.sync_all()?;
    drop(file);
    fs::rename(&temporary, stage.join(MARKER))
}

fn read_marker(directory: &Path) -> io::Result<Value> {
    checked_path(directory)?;
    if !fs::symlink_metadata(directory)?.is_dir() {
        return Err(invalid("instance directory is not a directory"));
    }
    let marker = directory.join(MARKER);
    checked_path(&marker)?;
    if !fs::symlink_metadata(&marker)?.is_file() {
        return Err(invalid("ownership marker is not a regular file"));
    }
    serde_json::from_slice(&fs::read(marker)?)
        .map_err(|error| invalid(format!("invalid instance ownership marker: {error}")))
}

fn verify_marker(marker: &Value, instance: &ServiceInstance, name: &str) -> io::Result<()> {
    if marker.get("format") != Some(&json!(1))
        || marker.get("group") != Some(&json!(instance.group))
        || marker.get("name") != Some(&json!(name))
        || marker.get("template") != Some(&json!(instance.template))
        || marker.get("storage") != Some(&json!(instance.storage.as_str()))
        || marker
            .get("generation")
            .and_then(Value::as_str)
            .is_none_or(str::is_empty)
    {
        return Err(invalid(
            "instance ownership marker does not match its service group, template, or storage",
        ));
    }
    Ok(())
}

fn write_file(path: &Path, contents: &[u8]) -> io::Result<()> {
    checked_path(path)?;
    if fs::symlink_metadata(path).is_ok_and(|metadata| !metadata.is_file()) {
        return Err(invalid(format!(
            "{} must be a regular file",
            path.display()
        )));
    }
    fs::write(path, contents)
}

/// Paper reads modern forwarding from `config/paper-global.yml`, and every
/// Spigot derivative reads BungeeCord forwarding from `spigot.yml`; both merge
/// their defaults into a partial file. BungeeGuard is a backend plugin that
/// the template must install; its `config.yml` gets Rift's token. A file
/// supplied by a config layer wins.
fn write_forwarding(directory: &Path, forwarding: &InstanceForwarding) -> io::Result<()> {
    match forwarding {
        InstanceForwarding::Velocity(secret, online_mode) => {
            let secret = serde_json::to_string(secret)?;
            write_secret_config(
                &directory.join("config").join("paper-global.yml"),
                &format!(
                    "# Written by Rift for Velocity modern forwarding.\nproxies:\n  velocity:\n    enabled: true\n    online-mode: {online_mode}\n    secret: {secret}\n"
                ),
            )
        }
        InstanceForwarding::BungeeCord => write_bungeecord(directory),
        InstanceForwarding::BungeeGuard(token) => {
            write_bungeecord(directory)?;
            let token = serde_json::to_string(token)?;
            write_secret_config(
                &directory
                    .join("plugins")
                    .join("BungeeGuard")
                    .join("config.yml"),
                &format!(
                    "# Written by Rift for BungeeGuard forwarding.\nallowed-tokens:\n  - {token}\n"
                ),
            )
        }
    }
}

fn write_bungeecord(directory: &Path) -> io::Result<()> {
    let path = directory.join("spigot.yml");
    if exists(&path)? {
        return Ok(());
    }
    write_file(
        &path,
        b"# Written by Rift for BungeeCord forwarding.\nsettings:\n  bungeecord: true\n",
    )
}

/// Write `contents` to `path`, readable by the owner only, unless a config
/// layer already supplied the file.
fn write_secret_config(path: &Path, contents: &str) -> io::Result<()> {
    if exists(path)? {
        return Ok(());
    }
    fs::create_dir_all(path.parent().unwrap())?;
    write_file(path, contents.as_bytes())?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(path, fs::Permissions::from_mode(0o600))?;
    }
    Ok(())
}

/// Settings Rift manages for downloaded software, besides the endpoint:
/// `Replace` always wins, `Default` applies only when no template folder set it.
#[derive(Debug, Clone)]
pub(crate) enum Property {
    Replace(
        std::borrow::Cow<'static, str>,
        std::borrow::Cow<'static, str>,
    ),
    Default(
        std::borrow::Cow<'static, str>,
        std::borrow::Cow<'static, str>,
    ),
}

/// Rift authenticates players and gates access, so downloaded servers run
/// offline behind it. New 26.x servers otherwise enable their whitelist.
fn managed_properties(
    config: &Config,
    template: Option<&crate::config::ServerTemplate>,
) -> Vec<Property> {
    if template.is_none_or(|template| template.software.is_none()) {
        return Vec::new();
    }
    let mut properties = vec![
        Property::Replace("online-mode".into(), "false".into()),
        Property::Default("white-list".into(), "false".into()),
    ];
    if config.forwarding.is_none() {
        properties.push(Property::Default(
            "enforce-secure-profile".into(),
            "false".into(),
        ));
    }
    properties
}

fn write_properties(
    directory: &Path,
    port: u16,
    bind: &str,
    managed: &[Property],
) -> io::Result<()> {
    // A newline or `=` would inject further settings into server.properties.
    if bind.is_empty() || bind.contains(|c: char| c.is_control() || c == '=' || c == '\\') {
        return Err(invalid("invalid server bind address"));
    }
    let path = directory.join("server.properties");
    checked_path(&path)?;
    match fs::symlink_metadata(&path) {
        Ok(metadata) if !metadata.is_file() => {
            return Err(invalid("server.properties must be a regular file"));
        }
        Ok(_) => {}
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(error),
    }
    let contents = match fs::read_to_string(&path) {
        Ok(contents) => contents,
        Err(error) if error.kind() == io::ErrorKind::NotFound => String::new(),
        Err(error) => return Err(error),
    };
    let mut output = String::new();
    let mut continuation = false;
    let mut generated = false;
    let mut defaults: Vec<(&str, &str)> = managed
        .iter()
        .filter_map(|property| match property {
            Property::Default(name, value) => Some((name.as_ref(), value.as_ref())),
            Property::Replace(..) => None,
        })
        .collect();
    for line in contents.lines() {
        if !continuation {
            let trimmed = line.trim_start();
            let key = trimmed.split(['=', ':', ' ', '\t']).next().unwrap_or("");
            generated = matches!(key, "server-port" | "server-ip" | "level-name")
                || managed
                    .iter()
                    .any(|property| matches!(property, Property::Replace(name, _) if name == key));
            if let Some(index) = defaults.iter().position(|(name, _)| *name == key) {
                defaults.remove(index);
            }
        }
        if !generated {
            output.push_str(line);
            output.push('\n');
        }
        continuation = (continuation || !line.trim_start().starts_with(['#', '!']))
            && line
                .as_bytes()
                .iter()
                .rev()
                .take_while(|&&b| b == b'\\')
                .count()
                % 2
                == 1;
    }
    // A blank line terminates any dangling Java-properties continuation before
    // appending the settings controlled by the allocated instance endpoint.
    if !output.is_empty() && !output.ends_with("\n\n") {
        output.push('\n');
    }
    output.push_str(&format!(
        "server-port={port}\nserver-ip={bind}\nlevel-name=world\n"
    ));
    for property in managed {
        if let Property::Replace(name, value) = property {
            output.push_str(&format!("{name}={value}\n"));
        }
    }
    for (name, value) in defaults {
        output.push_str(&format!("{name}={value}\n"));
    }
    let temporary = directory.join(format!(".rift-properties-{}", generation()));
    let result = (|| {
        let mut file = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&temporary)?;
        file.write_all(output.as_bytes())?;
        file.sync_all()?;
        fs::rename(&temporary, path)
    })();
    if result.is_err() {
        let _ = fs::remove_file(temporary);
    }
    result
}

fn generation() -> String {
    format!(
        "{}-{}-{}",
        std::process::id(),
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    struct Fixture {
        root: PathBuf,
        config: Config,
        source: String,
    }
    impl Fixture {
        fn new(storage: &str) -> Self {
            let root = std::env::temp_dir().join(format!("rift-provision-test-{}", generation()));
            fs::create_dir_all(root.join("template/configs/nested")).unwrap();
            let root = fs::canonicalize(root).unwrap();
            fs::create_dir_all(root.join("template/map/region")).unwrap();
            fs::write(root.join("template/server.jar"), b"server bytes").unwrap();
            fs::write(root.join("template/plugin.jar"), b"plugin bytes").unwrap();
            fs::write(
                root.join("template/configs/nested/settings.yml"),
                b"value: seed",
            )
            .unwrap();
            fs::write(root.join("template/configs/server.properties"), "# keep\nmotd=seed\nserver-port=1\nserver-ip=0.0.0.0\nlevel-name=old\nserver-port:2\n").unwrap();
            fs::write(root.join("template/map/level.dat"), b"map seed").unwrap();
            fs::write(root.join("template/map/region/r.0.0.mca"), b"region seed").unwrap();
            let source = format!(
                "return {{listeners={{public='127.0.0.1:25565'}},backends={{}},routes={{public='games'}},templates={{game={{server_jar='template/server.jar',plugins={{'template/plugin.jar'}},configs='template/configs',map='template/map'}}}},service_groups={{games={{template='game',storage='{storage}',directory='instances/{{name}}',command={{'java','-jar','server.jar'}},port_range={{25600,25609}}}}}}}}"
            );
            let mut config = Config::from_lua_at(&source, &root.join("rift.lua")).unwrap();
            config.add_instance("games", "games-1", 25600).unwrap();
            config.add_instance("games", "games-2", 25601).unwrap();
            Self {
                root,
                config,
                source,
            }
        }
        fn directory(&self, name: &str) -> PathBuf {
            self.config.managed_servers[name].directory.clone()
        }
        fn template(&self, suffix: &str) -> PathBuf {
            self.root.join("template").join(suffix)
        }
        fn stages(&self) -> Vec<PathBuf> {
            fs::read_dir(self.root.join("instances"))
                .into_iter()
                .flatten()
                .flatten()
                .map(|entry| entry.path())
                .filter(|path| {
                    path.file_name()
                        .unwrap()
                        .to_string_lossy()
                        .starts_with(".rift-stage-")
                })
                .collect()
        }
    }
    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.root);
        }
    }

    #[test]
    fn copies_all_assets_and_generates_instance_properties_without_assuming_eula() {
        let fixture = Fixture::new("disposable");
        provision(&fixture.config, "games-1").unwrap();
        let directory = fixture.directory("games-1");
        assert_eq!(
            fs::read(directory.join("server.jar")).unwrap(),
            b"server bytes"
        );
        assert_eq!(
            fs::read(directory.join("plugins/plugin.jar")).unwrap(),
            b"plugin bytes"
        );
        assert_eq!(
            fs::read(directory.join("nested/settings.yml")).unwrap(),
            b"value: seed"
        );
        assert_eq!(
            fs::read(directory.join("world/region/r.0.0.mca")).unwrap(),
            b"region seed"
        );
        assert!(!directory.join("eula.txt").exists());
        let properties = fs::read_to_string(directory.join("server.properties")).unwrap();
        assert_eq!(
            properties,
            "# keep\nmotd=seed\n\nserver-port=25600\nserver-ip=127.0.0.1\nlevel-name=world\n"
        );
        assert!(fixture.stages().is_empty());
        fs::write(fixture.template("configs/eula.txt"), "eula=true\n").unwrap();
        provision(&fixture.config, "games-2").unwrap();
        assert_eq!(
            fs::read_to_string(fixture.directory("games-2").join("eula.txt")).unwrap(),
            "eula=true\n"
        );
    }

    #[test]
    fn instances_and_template_have_independent_worlds_plugins_and_configs() {
        let fixture = Fixture::new("disposable");
        for name in ["games-1", "games-2"] {
            provision(&fixture.config, name).unwrap();
        }
        let first = fixture.directory("games-1");
        for (file, source, expected) in [
            ("world/level.dat", "map/level.dat", "map seed"),
            ("plugins/plugin.jar", "plugin.jar", "plugin bytes"),
            (
                "nested/settings.yml",
                "configs/nested/settings.yml",
                "value: seed",
            ),
        ] {
            fs::write(first.join(file), b"edited").unwrap();
            assert_eq!(
                fs::read_to_string(fixture.directory("games-2").join(file)).unwrap(),
                expected
            );
            assert_eq!(
                fs::read_to_string(fixture.template(source)).unwrap(),
                expected
            );
        }
        remove(&fixture.config, "games-1").unwrap();
        assert!(!first.exists());
        assert!(fixture.directory("games-2").exists());
        assert!(fixture.template("map/level.dat").exists());
    }

    #[test]
    fn template_switch_preserves_ownership_and_removes_only_selected_instances() {
        let fixture = Fixture::new("disposable");
        provision(&fixture.config, "games-1").unwrap();
        provision(&fixture.config, "games-2").unwrap();
        let first = fixture.directory("games-1");
        let original_marker = fs::read(first.join(MARKER)).unwrap();
        let unrelated = fixture.root.join("instances/unrelated/precious");
        fs::create_dir_all(unrelated.parent().unwrap()).unwrap();
        fs::write(&unrelated, "keep").unwrap();
        fs::write(fixture.template("other.jar"), "other server").unwrap();
        // The original template can disappear from configuration after the switch.
        let changed = fixture
            .source
            .replace("game={", "other={")
            .replace("template='game'", "template='other'")
            .replace("template/server.jar", "template/other.jar");
        let mut reloaded = Config::from_lua_at_with_instances(
            &changed,
            &fixture.root.join("rift.lua"),
            &fixture.config,
        )
        .unwrap();
        assert_eq!(reloaded.instances, fixture.config.instances);
        reloaded.add_instance("games", "games-3", 25602).unwrap();
        provision(&reloaded, "games-3").unwrap();
        let third = &reloaded.managed_servers["games-3"].directory;
        assert_eq!(fs::read(first.join(MARKER)).unwrap(), original_marker);
        assert_eq!(read_marker(&first).unwrap()["template"], "game");
        assert_eq!(read_marker(third).unwrap()["template"], "other");
        assert_eq!(fs::read(first.join("server.jar")).unwrap(), b"server bytes");
        assert_eq!(fs::read(third.join("server.jar")).unwrap(), b"other server");
        // A second reload must preserve both generations of ownership.
        let reloaded =
            Config::from_lua_at_with_instances(&changed, &fixture.root.join("rift.lua"), &reloaded)
                .unwrap();
        remove(&reloaded, "games-1").unwrap();
        assert!(!first.exists());
        assert!(third.exists());
        remove(&reloaded, "games-3").unwrap();
        assert!(!third.exists());
        assert_eq!(fs::read_to_string(&unrelated).unwrap(), "keep");
        assert_eq!(
            fs::read(fixture.directory("games-2").join("server.jar")).unwrap(),
            b"server bytes"
        );
        assert_eq!(
            fs::read(fixture.template("server.jar")).unwrap(),
            b"server bytes"
        );
        assert_eq!(
            fs::read(fixture.template("other.jar")).unwrap(),
            b"other server"
        );
    }

    #[test]
    fn persistent_instance_reuses_original_ownership_after_template_is_unset() {
        let fixture = Fixture::new("persistent");
        provision(&fixture.config, "games-1").unwrap();
        let directory = fixture.directory("games-1");
        let marker = fs::read(directory.join(MARKER)).unwrap();
        fs::write(directory.join("world/level.dat"), "player progress").unwrap();
        let changed = fixture.source.replace("template='game',", "");
        let mut reloaded = Config::from_lua_at_with_instances(
            &changed,
            &fixture.root.join("rift.lua"),
            &fixture.config,
        )
        .unwrap();
        provision(&reloaded, "games-1").unwrap();
        assert_eq!(fs::read(directory.join(MARKER)).unwrap(), marker);
        remove(&reloaded, "games-1").unwrap();
        assert_eq!(
            fs::read_to_string(directory.join("world/level.dat")).unwrap(),
            "player progress"
        );
        reloaded.add_instance("games", "games-3", 25602).unwrap();
        provision(&reloaded, "games-3").unwrap();
        assert!(reloaded.instances["games-3"].template.is_none());
        assert!(
            !reloaded.managed_servers["games-3"]
                .directory
                .join(MARKER)
                .exists()
        );
        // Original ownership still requires a matching marker on reuse.
        fs::write(directory.join(MARKER), "{}").unwrap();
        assert!(provision(&reloaded, "games-1").is_err());
    }

    #[test]
    fn persistent_world_reuses_owned_directory_without_reseeding_and_refreshes_port() {
        let mut fixture = Fixture::new("persistent");
        provision(&fixture.config, "games-1").unwrap();
        let directory = fixture.directory("games-1");
        fs::write(directory.join("world/level.dat"), "player builds").unwrap();
        fs::write(directory.join("server.jar"), "upgraded server").unwrap();
        fs::write(directory.join("plugins/plugin.jar"), "upgraded plugin").unwrap();
        fs::write(directory.join("nested/settings.yml"), "custom settings").unwrap();
        // Seed files may be removed after the first materialization.
        fs::remove_dir_all(fixture.root.join("template")).unwrap();
        fixture.config.instances.get_mut("games-1").unwrap().port = 25609;
        let receipt = provision_tracked(&fixture.config, "games-1").unwrap();
        rollback(&fixture.config, "games-1", &receipt).unwrap();
        remove(&fixture.config, "games-1").unwrap();
        assert_eq!(
            fs::read_to_string(directory.join("world/level.dat")).unwrap(),
            "player builds"
        );
        assert_eq!(
            fs::read_to_string(directory.join("server.jar")).unwrap(),
            "upgraded server"
        );
        assert_eq!(
            fs::read_to_string(directory.join("plugins/plugin.jar")).unwrap(),
            "upgraded plugin"
        );
        assert_eq!(
            fs::read_to_string(directory.join("nested/settings.yml")).unwrap(),
            "custom settings"
        );
        assert!(
            fs::read_to_string(directory.join("server.properties"))
                .unwrap()
                .contains("server-port=25609\n")
        );
    }

    #[test]
    fn disposable_directory_requires_explicit_removal_before_reprovisioning() {
        let fixture = Fixture::new("disposable");
        provision(&fixture.config, "games-1").unwrap();
        fs::write(
            fixture.directory("games-1").join("world/level.dat"),
            "played",
        )
        .unwrap();
        assert!(provision(&fixture.config, "games-1").is_err());
        remove(&fixture.config, "games-1").unwrap();
        provision(&fixture.config, "games-1").unwrap();
        assert_eq!(
            fs::read_to_string(fixture.directory("games-1").join("world/level.dat")).unwrap(),
            "map seed"
        );
    }

    #[test]
    fn ephemeral_runs_start_from_a_fresh_copy_with_the_creation_marker() {
        let fixture = Fixture::new("ephemeral");
        let config = std::sync::Arc::new(fixture.config.clone());
        let plan = plan(&config, "games-1").unwrap();
        provision_planned(&config, "games-1", &plan).unwrap();
        let directory = fixture.directory("games-1");
        let fresh = Fresh::new(&config, "games-1", true).unwrap();
        assert!(fresh.pristine());
        // The first run uses the copy built at creation.
        fs::write(directory.join("built-at-creation"), "yes").unwrap();
        fresh.provision().unwrap();
        assert!(directory.join("built-at-creation").exists());
        fs::write(directory.join("world/level.dat"), "played").unwrap();
        fresh.discard().unwrap();
        assert!(!directory.exists());
        // Deleting nothing is fine; the next run is a fresh copy again.
        fresh.discard().unwrap();
        fresh.provision().unwrap();
        assert_eq!(
            fs::read_to_string(directory.join("world/level.dat")).unwrap(),
            "map seed"
        );
        assert_eq!(
            read_marker(&directory).unwrap(),
            plan.marker.clone().unwrap()
        );
        // A leftover copy (a crashed run) is replaced, and an unfinished one
        // (a crash while copying) deleted.
        fs::write(directory.join("world/level.dat"), "crashed").unwrap();
        fresh.provision().unwrap();
        assert_eq!(
            fs::read_to_string(directory.join("world/level.dat")).unwrap(),
            "map seed"
        );
        fresh.discard().unwrap();
        let stage = fresh.plan().unwrap().stage.unwrap();
        fs::create_dir(&stage).unwrap();
        fs::write(stage.join("partial"), "copy").unwrap();
        fs::write(directory.parent().unwrap().join("unrelated"), "keep").unwrap();
        fresh.provision().unwrap();
        assert!(fixture.stages().is_empty());
        assert!(directory.parent().unwrap().join("unrelated").exists());
        // A restored instance learns its marker from the database; another
        // owner's directory is never deleted or reused.
        let restored = Fresh::new(&config, "games-1", false).unwrap();
        assert!(!restored.pristine());
        assert!(restored.discard().is_err());
        restored.set_marker(&plan).unwrap();
        let mut other = plan.clone();
        other.marker.as_mut().unwrap()["generation"] = json!("other");
        assert!(restored.set_marker(&other).is_err());
        let foreign = Fresh::new(&config, "games-1", false).unwrap();
        foreign.set_marker(&other).unwrap();
        assert!(foreign.discard().is_err());
        assert!(foreign.provision().is_err());
        assert!(directory.join("world").exists());
        restored.discard().unwrap();
        assert!(!directory.exists());
        // Removal accepts an instance between runs.
        validate_remove(&config, "games-1").unwrap();
        remove(&config, "games-1").unwrap();
        restored.provision().unwrap();
        remove(&config, "games-1").unwrap();
        assert!(!directory.exists());
        // Only ephemeral instances on this host get per-run copies.
        let disposable = Fixture::new("disposable");
        assert!(Fresh::new(&disposable.config.clone().into(), "games-1", true).is_none());
    }

    #[test]
    fn ephemeral_storage_requires_a_template_and_this_host() {
        let fixture = Fixture::new("ephemeral");
        assert_eq!(
            fixture.config.service_groups["games"].storage,
            InstanceStorage::Ephemeral
        );
        let without_template = fixture.source.replace("template='game',", "");
        let error = Config::from_lua_at(&without_template, &fixture.root.join("rift.lua"))
            .unwrap_err()
            .to_string();
        assert!(
            error.contains("ephemeral instances require a template"),
            "{error}"
        );
    }

    #[test]
    fn failed_copy_leaves_no_target_or_staging_files() {
        let fixture = Fixture::new("disposable");
        // A directory/file collision fails after staging and some successful copies.
        fs::create_dir(fixture.template("configs/server.jar")).unwrap();
        assert!(provision(&fixture.config, "games-1").is_err());
        assert!(!fixture.directory("games-1").exists());
        assert!(fixture.stages().is_empty());
        fs::remove_dir(fixture.template("configs/server.jar")).unwrap();
        provision(&fixture.config, "games-1").unwrap();
    }

    #[test]
    fn missing_sources_duplicate_plugins_and_supplied_markers_fail_safely() {
        let mut fixture = Fixture::new("disposable");
        let template = fixture.config.templates.get_mut("game").unwrap();
        template.plugins.push(template.plugins[0].clone());
        assert!(provision(&fixture.config, "games-1").is_err());
        fixture
            .config
            .templates
            .get_mut("game")
            .unwrap()
            .plugins
            .pop();
        fs::write(fixture.template(&format!("configs/{MARKER}")), "{} ").unwrap();
        assert!(provision(&fixture.config, "games-1").is_err());
        fs::remove_file(fixture.template(&format!("configs/{MARKER}"))).unwrap();
        fs::remove_file(fixture.template("server.jar")).unwrap();
        assert!(provision(&fixture.config, "games-1").is_err());
        assert!(!fixture.directory("games-1").exists());
    }

    #[test]
    fn unowned_directories_and_changed_markers_cannot_be_reused_or_deleted() {
        for storage in ["disposable", "persistent"] {
            let fixture = Fixture::new(storage);
            let directory = fixture.directory("games-1");
            fs::create_dir_all(&directory).unwrap();
            fs::write(directory.join("precious-world"), "keep").unwrap();
            assert!(provision(&fixture.config, "games-1").is_err());
            if storage == "disposable" {
                assert!(remove(&fixture.config, "games-1").is_err());
            }
            assert_eq!(
                fs::read_to_string(directory.join("precious-world")).unwrap(),
                "keep"
            );
            fs::remove_dir_all(&directory).unwrap();
            let receipt = provision_tracked(&fixture.config, "games-1").unwrap();
            let mut marker = read_marker(&directory).unwrap();
            marker["storage"] = json!("tampered");
            fs::write(directory.join(MARKER), serde_json::to_vec(&marker).unwrap()).unwrap();
            assert!(rollback(&fixture.config, "games-1", &receipt).is_err());
            if storage == "disposable" {
                assert!(validate_remove(&fixture.config, "games-1").is_err());
            } else {
                assert!(provision(&fixture.config, "games-1").is_err());
            }
            assert!(directory.exists());
        }
    }

    #[test]
    fn rollback_removes_only_new_generation_and_preserves_templates() {
        let fixture = Fixture::new("persistent");
        let receipt = provision_tracked(&fixture.config, "games-1").unwrap();
        rollback(&fixture.config, "games-1", &receipt).unwrap();
        assert!(!fixture.directory("games-1").exists());
        assert!(fixture.template("map/level.dat").exists());
        provision(&fixture.config, "games-1").unwrap();
        assert!(rollback(&fixture.config, "games-1", &receipt).is_err());
        assert!(fixture.directory("games-1").exists());
    }

    #[test]
    fn legacy_persistent_groups_do_not_claim_or_destroy_existing_data() {
        let mut fixture = Fixture::new("persistent");
        fixture
            .config
            .service_groups
            .get_mut("games")
            .unwrap()
            .template = None;
        fixture.config.instances.clear();
        fixture.config.backends.clear();
        fixture.config.managed_servers.clear();
        fixture
            .config
            .add_instance("games", "games-1", 25600)
            .unwrap();
        let receipt = provision_tracked(&fixture.config, "games-1").unwrap();
        let directory = fixture.directory("games-1");
        fs::write(directory.join("existing"), "keep").unwrap();
        remove(&fixture.config, "games-1").unwrap();
        rollback(&fixture.config, "games-1", &receipt).unwrap();
        assert_eq!(
            fs::read_to_string(directory.join("existing")).unwrap(),
            "keep"
        );
        assert!(!directory.join(MARKER).exists());
        assert!(!directory.join("server.properties").exists());
    }

    #[test]
    fn software_templates_layer_configs_accept_the_eula_and_configure_forwarding() {
        let root = std::env::temp_dir().join(format!("rift-provision-software-{}", generation()));
        fs::create_dir_all(root.join("local/templates/Global/server/config")).unwrap();
        let root = fs::canonicalize(root).unwrap();
        fs::create_dir_all(root.join("local/templates/Lobby/default")).unwrap();
        fs::write(
            root.join("local/templates/Global/server/server.properties"),
            "motd=global\nonline-mode=true\nwhite-list=true\n",
        )
        .unwrap();
        fs::write(
            root.join("local/templates/Global/server/shared.txt"),
            "global",
        )
        .unwrap();
        fs::write(
            root.join("local/templates/Lobby/default/shared.txt"),
            "lobby",
        )
        .unwrap();
        let variable = format!(
            "RIFT_PROVISION_TEST_SECRET_{}",
            generation().replace('-', "_")
        );
        let source = format!(
            "rift.config.listeners.public='127.0.0.1:25565'
rift.config.routes.public='lobby'
rift.config.authentication={{online_mode=true}}
rift.config.forwarding={{mode='velocity',secret_env='{variable}'}}
rift.config.templates.lobby={{software={{type='paper',version='1.21.8'}},configs={{'local/templates/Global/server','local/templates/Lobby/default'}},accept_eula=true}}
rift.config.service_groups.lobby={{template='lobby',storage='disposable',port_range={{25600,25609}}}}"
        );
        let mut config = Config::from_lua_at(&source, &root.join("rift.lua")).unwrap();
        config.add_instance("lobby", "lobby-1", 25600).unwrap();
        let error = provision(&config, "lobby-1").unwrap_err();
        assert!(
            error.to_string().contains("has not been downloaded"),
            "{error}"
        );

        let jar = &config.templates["lobby"].server_jar;
        fs::create_dir_all(jar.parent().unwrap()).unwrap();
        fs::write(jar, b"downloaded paper").unwrap();
        let error = provision(&config, "lobby-1").unwrap_err();
        assert!(error.to_string().contains(&variable), "{error}");
        // SAFETY: the variable name is unique to this test.
        unsafe { std::env::set_var(&variable, "forwarding \"secret\"") };
        provision(&config, "lobby-1").unwrap();
        let directory = config.managed_servers["lobby-1"].directory.clone();
        assert!(directory.starts_with(root.join("temp/services")));
        assert_eq!(
            fs::read(directory.join("server.jar")).unwrap(),
            b"downloaded paper"
        );
        assert_eq!(
            fs::read_to_string(directory.join("shared.txt")).unwrap(),
            "lobby"
        );
        assert!(
            fs::read_to_string(directory.join("eula.txt"))
                .unwrap()
                .contains("eula=true")
        );
        let properties = fs::read_to_string(directory.join("server.properties")).unwrap();
        assert!(properties.contains("motd=global"));
        assert!(
            properties.contains("online-mode=false") && !properties.contains("online-mode=true")
        );
        assert!(properties.contains("server-port=25600"));
        // Defaults never override a template folder; forwarding keeps secure profiles.
        assert_eq!(properties.matches("white-list=").count(), 1);
        assert!(properties.contains("white-list=true"));
        assert!(!properties.contains("enforce-secure-profile"));
        fs::write(
            root.join("local/templates/Global/server/server.properties"),
            "motd=global\n",
        )
        .unwrap();
        config.add_instance("lobby", "lobby-2", 25601).unwrap();
        provision(&config, "lobby-2").unwrap();
        let properties = fs::read_to_string(
            config.managed_servers["lobby-2"]
                .directory
                .join("server.properties"),
        )
        .unwrap();
        assert!(
            properties.contains("white-list=false") && properties.contains("online-mode=false")
        );
        let paper = fs::read_to_string(directory.join("config/paper-global.yml")).unwrap();
        assert!(paper.contains("enabled: true"));
        assert!(paper.contains("online-mode: true"));
        assert!(
            paper.contains(r#"secret: "forwarding \"secret\"""#),
            "{paper}"
        );
        unsafe { std::env::remove_var(&variable) };
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn bungeecord_forwarding_configures_spigot_and_bungeeguard() {
        for (mode, token) in [
            ("bungeecord", None),
            ("bungeeguard", Some("guard \"token\"")),
        ] {
            let root = std::env::temp_dir().join(format!("rift-provision-{mode}-{}", generation()));
            fs::create_dir_all(&root).unwrap();
            let root = fs::canonicalize(root).unwrap();
            let variable = format!("RIFT_PROVISION_TOKEN_{}", generation().replace('-', "_"));
            let secret_env = if token.is_some() {
                format!(",secret_env='{variable}'")
            } else {
                String::new()
            };
            let source = format!(
                "rift.config.listeners.public='127.0.0.1:25565'
rift.config.routes.public='lobby'
rift.config.authentication={{online_mode=true}}
rift.config.forwarding={{mode='{mode}'{secret_env}}}
rift.config.templates.lobby={{software={{type='paper',version='1.8.8'}},accept_eula=true}}
rift.config.service_groups.lobby={{template='lobby',storage='disposable',port_range={{25600,25609}}}}"
            );
            let mut config = Config::from_lua_at(&source, &root.join("rift.lua")).unwrap();
            config.add_instance("lobby", "lobby-1", 25600).unwrap();
            let jar = &config.templates["lobby"].server_jar;
            fs::create_dir_all(jar.parent().unwrap()).unwrap();
            fs::write(jar, b"downloaded paper").unwrap();
            if let Some(token) = token {
                let error = provision(&config, "lobby-1").unwrap_err();
                assert!(error.to_string().contains(&variable), "{error}");
                // SAFETY: the variable name is unique to this test.
                unsafe { std::env::set_var(&variable, token) };
            }
            provision(&config, "lobby-1").unwrap();
            let directory = config.managed_servers["lobby-1"].directory.clone();
            let spigot = fs::read_to_string(directory.join("spigot.yml")).unwrap();
            assert!(
                spigot.contains("settings:\n  bungeecord: true\n"),
                "{spigot}"
            );
            assert!(!directory.join("config/paper-global.yml").exists());
            let guard = directory.join("plugins/BungeeGuard/config.yml");
            if token.is_some() {
                let guard = fs::read_to_string(guard).unwrap();
                assert!(
                    guard.contains("allowed-tokens:\n  - \"guard \\\"token\\\"\"\n"),
                    "{guard}"
                );
                unsafe { std::env::remove_var(&variable) };
            } else {
                assert!(!guard.exists());
            }
            fs::remove_dir_all(root).unwrap();
        }
    }

    #[test]
    fn refuses_source_destination_overlap_and_nested_server_directories() {
        let mut fixture = Fixture::new("disposable");
        fixture.config.templates.get_mut("game").unwrap().configs = vec![fixture.root.clone()];
        assert!(provision(&fixture.config, "games-1").is_err());
        fixture.config.templates.get_mut("game").unwrap().configs =
            vec![fixture.template("configs")];
        fixture
            .config
            .managed_servers
            .get_mut("games-2")
            .unwrap()
            .directory = fixture.directory("games-1").join("nested-instance");
        assert!(provision(&fixture.config, "games-1").is_err());
        assert!(!fixture.directory("games-1").exists());
    }

    #[test]
    fn properties_continuations_and_comments_preserve_values_and_endpoint_settings() {
        let fixture = Fixture::new("persistent");
        fs::write(fixture.template("configs/server.properties"), "# comment with slash\\\nserver-port=wrong\\\n   123\nserver-ip:wrong\nlevel-name world\nmotd=continued\\\nserver-port=literal motd text\nother=dangling\\").unwrap();
        provision(&fixture.config, "games-1").unwrap();
        let path = fixture.directory("games-1").join("server.properties");
        let first = fs::read_to_string(&path).unwrap();
        assert!(first.contains("motd=continued\\\nserver-port=literal motd text\n"));
        assert!(first.contains("other=dangling\\\n\nserver-port=25600\n"));
        assert!(!first.contains("server-port=wrong"));
        assert!(!first.contains("server-ip:wrong"));
        assert!(!first.contains("level-name world"));
        provision(&fixture.config, "games-1").unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap(), first);
        fs::write(&path, [0xff, 0xfe]).unwrap();
        assert!(provision(&fixture.config, "games-1").is_err());
        assert_eq!(fs::read(&path).unwrap(), [0xff, 0xfe]);
    }

    #[cfg(unix)]
    #[test]
    fn special_files_are_rejected_in_templates_and_owned_properties() {
        let fixture = Fixture::new("persistent");
        let special = fixture.template("configs/fifo");
        // FIFOs exercise special-file rejection without Unix socket path limits
        // in macOS's long temporary directory names.
        assert!(
            std::process::Command::new("mkfifo")
                .arg(&special)
                .status()
                .unwrap()
                .success()
        );
        assert!(provision(&fixture.config, "games-1").is_err());
        assert!(!fixture.directory("games-1").exists());
        fs::remove_file(special).unwrap();
        provision(&fixture.config, "games-1").unwrap();
        let properties = fixture.directory("games-1").join("server.properties");
        fs::remove_file(&properties).unwrap();
        assert!(
            std::process::Command::new("mkfifo")
                .arg(&properties)
                .status()
                .unwrap()
                .success()
        );
        assert!(provision(&fixture.config, "games-1").is_err());
        assert!(
            fixture
                .directory("games-1")
                .join("world/level.dat")
                .is_file()
        );
    }

    #[cfg(unix)]
    #[test]
    fn symlink_inputs_ancestors_properties_and_cleanup_cannot_reach_external_data() {
        use std::os::unix::fs::symlink;
        let fixture = Fixture::new("disposable");
        let external = fixture.root.join("external");
        fs::create_dir(&external).unwrap();
        fs::write(external.join("precious"), "keep").unwrap();
        symlink(&external, fixture.template("map/link")).unwrap();
        assert!(provision(&fixture.config, "games-1").is_err());
        fs::remove_file(fixture.template("map/link")).unwrap();
        symlink(&external, fixture.root.join("instances")).unwrap();
        assert!(provision(&fixture.config, "games-1").is_err());
        fs::remove_file(fixture.root.join("instances")).unwrap();
        provision(&fixture.config, "games-1").unwrap();
        let directory = fixture.directory("games-1");
        symlink(&external, directory.join("world/link")).unwrap();
        assert!(validate_remove(&fixture.config, "games-1").is_err());
        assert!(remove(&fixture.config, "games-1").is_err());
        fs::remove_file(directory.join("world/link")).unwrap();
        fs::remove_file(directory.join(MARKER)).unwrap();
        symlink(external.join("precious"), directory.join(MARKER)).unwrap();
        assert!(remove(&fixture.config, "games-1").is_err());
        assert_eq!(
            fs::read_to_string(external.join("precious")).unwrap(),
            "keep"
        );
        let persistent = Fixture::new("persistent");
        provision(&persistent.config, "games-1").unwrap();
        fs::remove_file(persistent.directory("games-1").join("server.properties")).unwrap();
        symlink(
            external.join("precious"),
            persistent.directory("games-1").join("server.properties"),
        )
        .unwrap();
        assert!(provision(&persistent.config, "games-1").is_err());
        assert_eq!(
            fs::read_to_string(external.join("precious")).unwrap(),
            "keep"
        );
    }

    #[test]
    fn ownership_marker_writes_atomically_and_recovers_interrupted_staging() {
        let fixture = Fixture::new("disposable");
        let plan = plan(&fixture.config, "games-1").unwrap();
        let stage = plan.stage.as_ref().unwrap();
        fs::create_dir_all(stage).unwrap();
        // A kill before the marker rename leaves only the temporary file.
        fs::write(stage.join(format!("{MARKER}.tmp")), b"").unwrap();
        rollback_plan(&plan).unwrap();
        assert!(!stage.exists());

        // Writing the marker publishes complete JSON and leaves no temporary file.
        fs::create_dir_all(stage).unwrap();
        let expected = plan.marker.as_ref().unwrap();
        write_marker(stage, expected).unwrap();
        assert!(!stage.join(format!("{MARKER}.tmp")).exists());
        assert_eq!(&read_marker(stage).unwrap(), expected);
        rollback_plan(&plan).unwrap();
        assert!(!stage.exists());
    }
}
