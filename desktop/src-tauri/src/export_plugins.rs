//! Export plugins, desktop side: installing a plugin file into the local
//! generation server's plugins folder, and remembering which plugins each
//! export tab has switched off.
//!
//! Installing lives here, in the client, on purpose. The generation server
//! has no authentication (see README, "Server"), and a plugin is arbitrary
//! Python, so the server deliberately offers no way to receive one over
//! HTTP (proxy_scaler/plugins.py). With a server on this machine — Local
//! mode, or a server app reached over loopback — the plugins folder is on
//! this disk, and the app can copy a file the user picked into it directly.
//! The folder's path comes from the server's GET /api/plugins.
//!
//! This module is plain std + serde so its logic can be tested without a
//! Tauri runtime; the #[tauri::command] wrappers are in main.rs and
//! project_store.rs.

use std::fs;
use std::path::Path;

use serde::Serialize;

/// The export tabs that have their own plugin switches. Matches the
/// server's CardContext.target values.
pub const TARGETS: [&str; 2] = ["pdf", "zip"];

/// What install() did. `Exists` is not an error: the UI asks whether to
/// replace the file and calls again with `overwrite`.
#[derive(Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum InstallOutcome {
    Installed { path: String },
    Exists { path: String },
}

/// The file name a plugin is installed under: the source's stem plus a
/// lower-case ".py". The server only loads `*.py` (a case-sensitive glob
/// on Linux), and skips names starting with `_` or `.` (its helper-module
/// convention), so either would install a file that silently never runs —
/// refused here with the reason instead.
pub fn plugin_file_name(source: &Path) -> Result<String, String> {
    let name = source
        .file_name()
        .and_then(|n| n.to_str())
        .ok_or_else(|| format!("not a file name: {}", source.display()))?;
    let stem = match name.rsplit_once('.') {
        Some((stem, ext)) if ext.eq_ignore_ascii_case("py") => stem,
        _ => return Err(format!("{name} is not a Python file (.py)")),
    };
    if stem.is_empty() {
        return Err(format!("{name} has no name before .py"));
    }
    if stem.starts_with('_') || stem.starts_with('.') {
        return Err(format!(
            "{name} starts with \"{}\" — Proxy Scaler skips those files as helper modules. \
             Rename it first.",
            &stem[..1]
        ));
    }
    Ok(format!("{stem}.py"))
}

/// Copies `source` into `plugins_dir`, creating the folder if needed.
///
/// Written to a dot-prefixed temporary name first and then renamed, so a
/// reload that races the copy never imports half a file (the loader skips
/// dot files). An existing plugin of the same name is only replaced with
/// `overwrite`; installing a file onto itself is a no-op.
pub fn install(
    source: &Path,
    plugins_dir: &Path,
    overwrite: bool,
) -> Result<InstallOutcome, String> {
    if !source.is_absolute() {
        return Err(format!(
            "refusing a relative source path: {}",
            source.display()
        ));
    }
    if !plugins_dir.is_absolute() {
        return Err(format!(
            "refusing a relative plugins folder: {}",
            plugins_dir.display()
        ));
    }
    let name = plugin_file_name(source)?;
    if !source.is_file() {
        return Err(format!("{} is not a file", source.display()));
    }
    fs::create_dir_all(plugins_dir)
        .map_err(|e| format!("couldn't create {}: {e}", plugins_dir.display()))?;
    let dest = plugins_dir.join(&name);
    let dest_str = dest.to_string_lossy().into_owned();

    if dest.exists() {
        if same_file(source, &dest) {
            return Ok(InstallOutcome::Installed { path: dest_str });
        }
        if !overwrite {
            return Ok(InstallOutcome::Exists { path: dest_str });
        }
    }

    let part = plugins_dir.join(format!(".{name}.part"));
    fs::copy(source, &part).map_err(|e| {
        let _ = fs::remove_file(&part);
        format!(
            "couldn't copy {} to {}: {e}",
            source.display(),
            plugins_dir.display()
        )
    })?;
    replace(&part, &dest).map_err(|e| {
        let _ = fs::remove_file(&part);
        format!("couldn't install {dest_str}: {e}")
    })?;
    Ok(InstallOutcome::Installed { path: dest_str })
}

fn same_file(a: &Path, b: &Path) -> bool {
    match (fs::canonicalize(a), fs::canonicalize(b)) {
        (Ok(a), Ok(b)) => a == b,
        _ => false,
    }
}

/// rename() over an existing file: atomic on Unix; Windows refuses to
/// rename onto an existing file, so the old one goes first there.
fn replace(from: &Path, to: &Path) -> std::io::Result<()> {
    #[cfg(windows)]
    if to.exists() {
        fs::remove_file(to)?;
    }
    fs::rename(from, to)
}

// --- Which plugins an export tab switches off ------------------------------
//
// One app_settings entry per tab, a JSON array of plugin ids (GET
// /api/plugins' `id`). App-wide rather than per project: a colour
// correction is a property of the printer, not of a deck. Stored as the
// ids switched OFF, so a newly installed plugin runs until it is turned
// off — the same default the server applies.

pub fn settings_key(target: &str) -> Result<String, String> {
    if TARGETS.contains(&target) {
        Ok(format!("export_plugins_disabled_{target}"))
    } else {
        Err(format!(
            "unknown export target {target:?}; expected \"pdf\" or \"zip\""
        ))
    }
}

/// The stored list, or empty when unset or unreadable — a corrupt entry
/// must not stop an export, and "everything on" is the safe reading.
pub fn parse_ids(stored: Option<&str>) -> Vec<String> {
    stored
        .and_then(|s| serde_json::from_str::<Vec<String>>(s).ok())
        .map(normalize_ids)
        .unwrap_or_default()
}

/// Trimmed, non-empty, first occurrence kept.
pub fn normalize_ids(ids: Vec<String>) -> Vec<String> {
    let mut out: Vec<String> = Vec::with_capacity(ids.len());
    for id in ids {
        let id = id.trim().to_string();
        if !id.is_empty() && !out.contains(&id) {
            out.push(id);
        }
    }
    out
}

pub fn serialize_ids(ids: &[String]) -> String {
    serde_json::to_string(ids).expect("a list of strings always serializes")
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    struct TempDir(PathBuf);

    impl TempDir {
        fn new(tag: &str) -> Self {
            let dir = std::env::temp_dir().join(format!(
                "export-plugins-{tag}-{}-{:?}",
                std::process::id(),
                std::thread::current().id()
            ));
            let _ = fs::remove_dir_all(&dir);
            fs::create_dir_all(&dir).unwrap();
            TempDir(dir)
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn file_name_keeps_the_stem_and_lower_cases_the_extension() {
        assert_eq!(
            plugin_file_name(Path::new("/x/levels.py")).unwrap(),
            "levels.py"
        );
        assert_eq!(
            plugin_file_name(Path::new("/x/Levels.PY")).unwrap(),
            "Levels.py"
        );
        assert_eq!(
            plugin_file_name(Path::new("/x/10-farbkorrektur.py")).unwrap(),
            "10-farbkorrektur.py"
        );
    }

    #[test]
    fn file_name_refuses_what_the_server_would_never_load() {
        for bad in [
            "/x/notes.txt",
            "/x/levels",
            "/x/.py",
            "/x/_helper.py",
            "/x/.hidden.py",
        ] {
            assert!(
                plugin_file_name(Path::new(bad)).is_err(),
                "{bad} should be refused"
            );
        }
        let err = plugin_file_name(Path::new("/x/_helper.py")).unwrap_err();
        assert!(err.contains("skips"), "{err}");
    }

    #[test]
    fn installs_creating_the_folder_and_leaves_no_temp_file() {
        let tmp = TempDir::new("install");
        let source = tmp.0.join("levels.PY");
        fs::write(&source, "def process_card(image, ctx):\n    return image\n").unwrap();
        let plugins = tmp.0.join("data").join("plugins");

        let outcome = install(&source, &plugins, false).unwrap();
        let dest = plugins.join("levels.py");
        assert_eq!(
            outcome,
            InstallOutcome::Installed {
                path: dest.to_string_lossy().into_owned()
            }
        );
        assert_eq!(fs::read(&dest).unwrap(), fs::read(&source).unwrap());
        let names: Vec<_> = fs::read_dir(&plugins)
            .unwrap()
            .map(|e| e.unwrap().file_name().into_string().unwrap())
            .collect();
        assert_eq!(names, vec!["levels.py".to_string()]);
    }

    #[test]
    fn an_existing_plugin_is_only_replaced_when_asked() {
        let tmp = TempDir::new("exists");
        let plugins = tmp.0.join("plugins");
        fs::create_dir_all(&plugins).unwrap();
        fs::write(plugins.join("levels.py"), "old").unwrap();
        let source = tmp.0.join("levels.py");
        fs::write(&source, "new").unwrap();

        let dest = plugins.join("levels.py").to_string_lossy().into_owned();
        assert_eq!(
            install(&source, &plugins, false).unwrap(),
            InstallOutcome::Exists { path: dest.clone() }
        );
        assert_eq!(
            fs::read_to_string(plugins.join("levels.py")).unwrap(),
            "old"
        );

        assert_eq!(
            install(&source, &plugins, true).unwrap(),
            InstallOutcome::Installed { path: dest }
        );
        assert_eq!(
            fs::read_to_string(plugins.join("levels.py")).unwrap(),
            "new"
        );
    }

    #[test]
    fn installing_a_plugin_onto_itself_is_a_no_op() {
        let tmp = TempDir::new("self");
        let plugins = tmp.0.join("plugins");
        fs::create_dir_all(&plugins).unwrap();
        let source = plugins.join("levels.py");
        fs::write(&source, "keep").unwrap();
        assert!(matches!(
            install(&source, &plugins, false).unwrap(),
            InstallOutcome::Installed { .. }
        ));
        assert_eq!(fs::read_to_string(&source).unwrap(), "keep");
    }

    #[test]
    fn install_refuses_relative_paths_and_missing_files() {
        let tmp = TempDir::new("refuse");
        let plugins = tmp.0.join("plugins");
        assert!(install(Path::new("levels.py"), &plugins, false).is_err());
        assert!(install(&tmp.0.join("levels.py"), Path::new("plugins"), false).is_err());
        assert!(install(&tmp.0.join("missing.py"), &plugins, false).is_err());
    }

    #[test]
    fn outcome_serializes_with_a_status_tag() {
        let json = serde_json::to_string(&InstallOutcome::Exists {
            path: "/p/a.py".into(),
        })
        .unwrap();
        assert_eq!(json, r#"{"status":"exists","path":"/p/a.py"}"#);
    }

    #[test]
    fn settings_key_is_per_known_target_only() {
        assert_eq!(settings_key("pdf").unwrap(), "export_plugins_disabled_pdf");
        assert_eq!(settings_key("zip").unwrap(), "export_plugins_disabled_zip");
        assert!(settings_key("preview").is_err());
    }

    #[test]
    fn ids_round_trip_and_bad_storage_reads_as_none_disabled() {
        let ids = normalize_ids(vec![" a ".into(), "b".into(), "a".into(), "".into()]);
        assert_eq!(ids, vec!["a".to_string(), "b".to_string()]);
        assert_eq!(parse_ids(Some(&serialize_ids(&ids))), ids);
        assert!(parse_ids(None).is_empty());
        assert!(parse_ids(Some("not json")).is_empty());
        assert!(parse_ids(Some("{\"a\":1}")).is_empty());
    }
}
