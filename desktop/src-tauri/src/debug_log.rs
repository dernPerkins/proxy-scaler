// Debug Mode's log file (App Settings → Debug Mode, off by default).
//
// Installed builds otherwise keep no record of anything: the sidecar's
// stdout/stderr come through start_local_server's reader loop and are
// printed to a console that a Finder/Start-menu launch doesn't have. The
// case that prompted this: a Windows user's server died with an access
// violation a few seconds after every launch, and the only way to see the
// exit code was to talk them through starting the app from `cmd` with its
// output redirected.
//
// One writer, one file: everything goes through `line()` here — every
// sidecar line (which carries the Python side's own debug logging,
// faulthandler tracebacks and uvicorn's output), frontend errors via
// `debug_log_frontend`, and this process's own lifecycle notes and panics.
// Python never opens a log file of its own; with Debug Mode on it is
// spawned with PROXY_SCALER_DEBUG=<log level> and decides from it how much
// to say on stderr (see the Log Level setting below).
//
// Files land in the app data folder's logs/ — never the install folder,
// which is Program Files on Windows (not writable without admin) and the
// signed .app bundle on macOS. Each enable starts a new file, the newest
// KEEP_FILES are kept, and a file rolls over at MAX_FILE_BYTES. Every line
// is written straight to the file (no buffering), so a crash loses nothing
// that was already said.

use std::fs::{self, File, OpenOptions};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;

use tauri::{AppHandle, Manager};
use tauri_plugin_shell::ShellExt;

use crate::project_store::{open_db, read_app_setting_pub, write_app_setting_pub};

const SETTING_KEY: &str = "debug_mode";
// "errors" (the default, and what a missing or unknown value reads as) or
// "everything". Only Errors is what users get asked for first; Everything
// adds every request and the server's DEBUG detail.
const LEVEL_SETTING_KEY: &str = "debug_log_level";
const LEVEL_ERRORS: &str = "errors";
const LEVEL_EVERYTHING: &str = "everything";
const LOG_DIR_NAME: &str = "logs";
const FILE_PREFIX: &str = "proxy-scaler-";
const FILE_SUFFIX: &str = ".log";
const KEEP_FILES: usize = 10;
const MAX_FILE_BYTES: u64 = 25 * 1024 * 1024;
/// A single frontend message can be a whole error stack, but never needs
/// to be megabytes — this keeps a runaway caller from filling the file.
const MAX_FRONTEND_MESSAGE_CHARS: usize = 20_000;

struct LogFile {
    dir: PathBuf,
    path: PathBuf,
    file: File,
    bytes: u64,
    header: String,
}

impl LogFile {
    fn write_line(&mut self, line: &str) -> io::Result<()> {
        self.file.write_all(line.as_bytes())?;
        self.file.write_all(b"\n")?;
        self.bytes += line.len() as u64 + 1;
        Ok(())
    }
}

// A static rather than managed state: the sidecar reader task, panics and
// commands all write here, and none of them should need an AppHandle (or
// a lock held across an await) just to append a line.
static LOG: Mutex<Option<LogFile>> = Mutex::new(None);
static ENABLED: AtomicBool = AtomicBool::new(false);
// The Log Level setting: false = Only Errors, true = Everything.
static EVERYTHING: AtomicBool = AtomicBool::new(false);

pub(crate) fn is_enabled() -> bool {
    ENABLED.load(Ordering::Relaxed)
}

/// What the sidecar gets as PROXY_SCALER_DEBUG: debuglog.py decides from
/// it how much the server says (errors only, or DEBUG plus every request).
pub(crate) fn level_env() -> &'static str {
    if EVERYTHING.load(Ordering::Relaxed) {
        LEVEL_EVERYTHING
    } else {
        LEVEL_ERRORS
    }
}

/// A stored setting value, read leniently: anything but "everything" is
/// Only Errors, the smaller and safer of the two.
fn parse_level(value: Option<&str>) -> bool {
    value == Some(LEVEL_EVERYTHING)
}

fn level_label(everything: bool) -> &'static str {
    if everything {
        "Everything"
    } else {
        "Only Errors"
    }
}

/// Whether a frontend message at `level` belongs in the log. Only Errors
/// keeps errors and warnings and drops the "info" narration (connecting,
/// server ready, ...).
fn keeps_frontend_level(level: &str, everything: bool) -> bool {
    everything || level != "info"
}

fn log_dir(app: &AppHandle) -> Result<PathBuf, String> {
    app.path()
        .app_data_dir()
        .map(|dir| dir.join(LOG_DIR_NAME))
        .map_err(|e| format!("failed to resolve app data dir: {e}"))
}

fn timestamp() -> String {
    chrono::Local::now().format("%Y-%m-%d %H:%M:%S%.3f").to_string()
}

/// One log line per line of `text`, all sharing a timestamp and source tag,
/// so a multi-line traceback stays greppable by source.
fn format_lines(stamp: &str, source: &str, text: &str) -> Vec<String> {
    text.trim_end_matches(['\r', '\n'])
        .split('\n')
        .map(|l| format!("{stamp} [{source}] {}", l.trim_end_matches('\r')))
        .collect()
}

fn open_file(dir: &Path, header: &str, keep: usize) -> io::Result<LogFile> {
    fs::create_dir_all(dir)?;
    let stamp = chrono::Local::now().format("%Y%m%d-%H%M%S");
    let mut path = dir.join(format!("{FILE_PREFIX}{stamp}{FILE_SUFFIX}"));
    let mut n = 2;
    while path.exists() {
        path = dir.join(format!("{FILE_PREFIX}{stamp}-{n}{FILE_SUFFIX}"));
        n += 1;
    }
    let file = OpenOptions::new().write(true).create_new(true).open(&path)?;
    let mut log = LogFile {
        dir: dir.to_path_buf(),
        path,
        file,
        bytes: 0,
        header: header.to_string(),
    };
    for line in header.lines() {
        log.write_line(line)?;
    }
    log.write_line("")?;
    // After creating the new file, so it always counts as one of the kept.
    prune(dir, keep)?;
    Ok(log)
}

/// Deletes all but the newest `keep` log files in `dir`. Only touches
/// files this module named, never anything else a user put there.
fn prune(dir: &Path, keep: usize) -> io::Result<()> {
    let mut logs: Vec<(std::time::SystemTime, PathBuf)> = fs::read_dir(dir)?
        .filter_map(Result::ok)
        .filter(|entry| {
            let name = entry.file_name();
            let name = name.to_string_lossy();
            name.starts_with(FILE_PREFIX) && name.ends_with(FILE_SUFFIX)
        })
        .filter_map(|entry| {
            let modified = entry.metadata().and_then(|m| m.modified()).ok()?;
            Some((modified, entry.path()))
        })
        .collect();
    // Newest first; the name breaks ties, since two files opened in the
    // same second can share a modified time.
    logs.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| b.1.cmp(&a.1)));
    for (_, path) in logs.into_iter().skip(keep) {
        let _ = fs::remove_file(path);
    }
    Ok(())
}

fn header(app: &AppHandle) -> String {
    let data_dir = app
        .path()
        .app_data_dir()
        .map(|d| d.display().to_string())
        .unwrap_or_else(|e| format!("unknown ({e})"));
    format!(
        "Proxy Scaler debug log\n\
         App version: {}\n\
         OS: {} {} ({})\n\
         GPU variant: {}\n\
         Log level: {}\n\
         App data folder: {}\n\
         Opened: {}",
        app.package_info().version,
        std::env::consts::OS,
        std::env::consts::ARCH,
        std::env::consts::FAMILY,
        crate::update::gpu_variant(),
        level_label(EVERYTHING.load(Ordering::Relaxed)),
        data_dir,
        chrono::Local::now().format("%Y-%m-%d %H:%M:%S %:z"),
    )
}

/// Appends `text` under a source tag ("server", "server:err", "app",
/// "ui:error", ...). A no-op while Debug Mode is off, so callers never
/// need to check first.
pub(crate) fn line(source: &str, text: &str) {
    if !is_enabled() {
        return;
    }
    let mut guard = LOG.lock().unwrap_or_else(|e| e.into_inner());
    let Some(log) = guard.as_mut() else {
        return;
    };
    let stamp = timestamp();
    for l in format_lines(&stamp, source, text) {
        let _ = log.write_line(&l);
    }
    roll_if_full(&mut guard, MAX_FILE_BYTES);
}

/// Swaps a file that has reached `max` bytes for a fresh one carrying the
/// same header plus a pointer back. If the new file can't be opened the
/// old one simply keeps growing, which beats losing lines.
fn roll_if_full(slot: &mut Option<LogFile>, max: u64) {
    let Some(log) = slot.as_ref() else {
        return;
    };
    if log.bytes < max {
        return;
    }
    let header = format!("{}\nContinued from: {}", log.header, log.path.display());
    if let Ok(next) = open_file(&log.dir, &header, KEEP_FILES) {
        *slot = Some(next);
    }
}

fn enable(app: &AppHandle) -> Result<(), String> {
    {
        let mut guard = LOG.lock().unwrap_or_else(|e| e.into_inner());
        if guard.is_some() {
            return Ok(());
        }
        let dir = log_dir(app)?;
        let log = open_file(&dir, &header(app), KEEP_FILES)
            .map_err(|e| format!("couldn't open a log file in {}: {e}", dir.display()))?;
        *guard = Some(log);
    }
    ENABLED.store(true, Ordering::Relaxed);
    line("app", "Debug Mode on");
    Ok(())
}

fn disable() {
    line("app", "Debug Mode turned off");
    ENABLED.store(false, Ordering::Relaxed);
    *LOG.lock().unwrap_or_else(|e| e.into_inner()) = None;
}

fn setting_enabled(app: &AppHandle) -> Result<bool, String> {
    let conn = open_db(app)?;
    Ok(read_app_setting_pub(&conn, SETTING_KEY)?.as_deref() == Some("1"))
}

/// Called once from setup(): starts logging if Debug Mode was left on,
/// before anything (the sidecar in particular) has had a chance to run,
/// and routes panics into the log too.
pub(crate) fn init(app: &AppHandle) {
    let previous = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        line("app:panic", &info.to_string());
        previous(info);
    }));
    // Before enable(), so the header names the right level.
    match read_level(app) {
        Ok(everything) => EVERYTHING.store(everything, Ordering::Relaxed),
        Err(e) => eprintln!("debug log: couldn't read the Log Level setting: {e}"),
    }
    match setting_enabled(app) {
        Ok(true) => {
            if let Err(e) = enable(app) {
                eprintln!("debug log: {e}");
            }
        }
        Ok(false) => {}
        Err(e) => eprintln!("debug log: couldn't read the Debug Mode setting: {e}"),
    }
}

#[tauri::command]
pub fn get_debug_mode(app: AppHandle) -> Result<bool, String> {
    setting_enabled(&app)
}

/// Saves the setting and takes effect at once for everything this process
/// writes. The sidecar only picks up PROXY_SCALER_DEBUG when it is next
/// spawned, which the toggle's hint tells the user.
#[tauri::command]
pub fn set_debug_mode(app: AppHandle, enabled: bool) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_app_setting_pub(&conn, SETTING_KEY, if enabled { "1" } else { "0" })?;
    if enabled {
        enable(&app)
    } else {
        disable();
        Ok(())
    }
}

fn read_level(app: &AppHandle) -> Result<bool, String> {
    let conn = open_db(app)?;
    Ok(parse_level(read_app_setting_pub(&conn, LEVEL_SETTING_KEY)?.as_deref()))
}

/// "errors" or "everything".
#[tauri::command]
pub fn get_debug_log_level(app: AppHandle) -> Result<String, String> {
    Ok(if read_level(&app)? { LEVEL_EVERYTHING } else { LEVEL_ERRORS }.to_string())
}

/// Saves the Log Level and applies it at once to this process's own lines
/// and the frontend's. The server's level is fixed when it starts, like
/// Debug Mode itself.
#[tauri::command]
pub fn set_debug_log_level(app: AppHandle, level: String) -> Result<(), String> {
    if level != LEVEL_ERRORS && level != LEVEL_EVERYTHING {
        return Err(format!("unknown log level: {level}"));
    }
    let conn = open_db(&app)?;
    write_app_setting_pub(&conn, LEVEL_SETTING_KEY, &level)?;
    let everything = level == LEVEL_EVERYTHING;
    EVERYTHING.store(everything, Ordering::Relaxed);
    line("app", &format!("Log level: {}", level_label(everything)));
    Ok(())
}

#[tauri::command]
pub fn open_log_folder(app: AppHandle) -> Result<(), String> {
    let dir = log_dir(&app)?;
    // Created even with Debug Mode off, so the button always lands
    // somewhere instead of silently doing nothing.
    fs::create_dir_all(&dir).map_err(|e| format!("couldn't create {}: {e}", dir.display()))?;
    #[allow(deprecated)]
    app.shell()
        .open(dir.to_string_lossy(), None)
        .map_err(|e| e.to_string())
}

/// The frontend's way in (debugLog.ts). `level` becomes part of the source
/// tag, so it is cut down to a short word rather than trusted as given.
#[tauri::command]
pub fn debug_log_frontend(level: String, message: String) {
    if !is_enabled() {
        return;
    }
    let level: String = level
        .chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .take(12)
        .collect();
    let level = if level.is_empty() { "info".to_string() } else { level };
    if !keeps_frontend_level(&level, EVERYTHING.load(Ordering::Relaxed)) {
        return;
    }
    let message: String = if message.chars().count() > MAX_FRONTEND_MESSAGE_CHARS {
        let cut: String = message.chars().take(MAX_FRONTEND_MESSAGE_CHARS).collect();
        format!("{cut}… (truncated)")
    } else {
        message
    };
    line(&format!("ui:{level}"), &message);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "proxy-scaler-debug-log-test-{name}-{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn log_files(dir: &Path) -> Vec<PathBuf> {
        let mut files: Vec<PathBuf> = fs::read_dir(dir)
            .unwrap()
            .map(|e| e.unwrap().path())
            .filter(|p| {
                let name = p.file_name().unwrap().to_string_lossy().to_string();
                name.starts_with(FILE_PREFIX) && name.ends_with(FILE_SUFFIX)
            })
            .collect();
        files.sort();
        files
    }

    #[test]
    fn each_line_of_a_traceback_gets_the_stamp_and_source() {
        let lines = format_lines(
            "2026-12-02 13:20:59.123",
            "server:err",
            "Traceback (most recent call last):\r\n  File \"x.py\"\n",
        );
        assert_eq!(
            lines,
            vec![
                "2026-12-02 13:20:59.123 [server:err] Traceback (most recent call last):",
                "2026-12-02 13:20:59.123 [server:err]   File \"x.py\"",
            ]
        );
    }

    #[test]
    fn anything_but_everything_reads_as_only_errors() {
        assert!(parse_level(Some("everything")));
        assert!(!parse_level(Some("errors")));
        assert!(!parse_level(Some("Everything")));
        assert!(!parse_level(Some("1")));
        assert!(!parse_level(None));
    }

    #[test]
    fn only_errors_drops_frontend_info_but_keeps_warnings_and_errors() {
        assert!(!keeps_frontend_level("info", false));
        assert!(keeps_frontend_level("warn", false));
        assert!(keeps_frontend_level("error", false));
        assert!(keeps_frontend_level("info", true));
    }

    #[test]
    fn a_new_file_starts_with_the_header() {
        let dir = temp_dir("header");
        let log = open_file(&dir, "Proxy Scaler debug log\nApp version: 9.9.9", KEEP_FILES).unwrap();
        let text = fs::read_to_string(&log.path).unwrap();
        assert!(text.starts_with("Proxy Scaler debug log\nApp version: 9.9.9\n\n"));
        assert_eq!(log.bytes, text.len() as u64);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn only_the_newest_files_are_kept_and_other_files_are_left_alone() {
        let dir = temp_dir("prune");
        fs::write(dir.join("notes.txt"), "mine").unwrap();
        for i in 0..5 {
            fs::write(dir.join(format!("{FILE_PREFIX}2026010{i}-000000{FILE_SUFFIX}")), "old").unwrap();
            // Distinct modified times, oldest first.
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        let newest = open_file(&dir, "header", 3).unwrap();
        let kept = log_files(&dir);
        assert_eq!(kept.len(), 3);
        assert!(kept.contains(&newest.path));
        assert!(kept.contains(&dir.join(format!("{FILE_PREFIX}20260104-000000{FILE_SUFFIX}"))));
        assert!(kept.contains(&dir.join(format!("{FILE_PREFIX}20260103-000000{FILE_SUFFIX}"))));
        assert!(dir.join("notes.txt").exists());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_full_file_rolls_over_to_a_new_one_that_points_back() {
        let dir = temp_dir("roll");
        let first = open_file(&dir, "Proxy Scaler debug log", KEEP_FILES).unwrap();
        let first_path = first.path.clone();
        let mut slot = Some(first);

        roll_if_full(&mut slot, u64::MAX);
        assert_eq!(slot.as_ref().unwrap().path, first_path);

        slot.as_mut().unwrap().write_line("filler").unwrap();
        roll_if_full(&mut slot, 10);
        let next = slot.as_ref().unwrap();
        assert_ne!(next.path, first_path);
        let text = fs::read_to_string(&next.path).unwrap();
        assert!(text.contains(&format!("Continued from: {}", first_path.display())));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn two_files_opened_in_the_same_second_get_different_names() {
        let dir = temp_dir("same-second");
        let a = open_file(&dir, "a", KEEP_FILES).unwrap();
        let b = open_file(&dir, "b", KEEP_FILES).unwrap();
        assert_ne!(a.path, b.path);
        let _ = fs::remove_dir_all(&dir);
    }
}
