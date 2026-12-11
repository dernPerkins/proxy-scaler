//! macOS View menu: "Toggle True Full Screen" (⌘⇧F), beside the standard
//! "Toggle Full Screen".
//!
//! Native macOS full screen (its own Space) always stops below the strip
//! beside the notch — the window server resizes the window there itself,
//! and no NSWindow/delegate hook overrides it (tested 2026-11-11 on a
//! notched MacBook Pro). The only native way to reach the top edge is the
//! older "simple" full screen Tauri exposes as `set_simple_fullscreen`: the
//! menu bar and Dock auto-hide and the window takes the whole screen frame,
//! but it stays on the current desktop instead of getting a Space of its
//! own. So it's a separate, explicitly chosen command, while the standard
//! item and the green window button stay native full screen.
//!
//! The standard item is Tauri's predefined toggleFullScreen: one, left to
//! AppKit: it swaps in its own system item labelled 🌐F, which is what
//! carries the 🌐F shortcut (⌃⌘F works too). Replacing it with our own to
//! show ⌃⌘F instead loses 🌐F entirely, so it stays.
//!
//! While true full screen is on, the frontend is told the notch height (0
//! on a screen without one) so the tab bar can grow to meet the camera
//! housing — see the `true-full-screen` event and `html.notch-full-screen`
//! in styles.css.
//!
//! It's also told the outline of the screen itself (`screen_outline`), so
//! the page can be cut to the display's rounded corners instead of running
//! square into them — see ScreenCorners.tsx.

use std::fmt::Write as _;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Mutex;

use dispatch2::{DispatchQueue, DispatchTime, MainThreadBound};
use objc2::rc::Retained;
use objc2::runtime::{AnyClass, NSObject, NSObjectProtocol};
use objc2::{msg_send, sel, MainThreadMarker};
use objc2_app_kit::{
    NSApplication, NSApplicationPresentationOptions, NSBezierPath, NSBezierPathElement, NSScreen,
    NSView, NSWindow,
};
use serde::Serialize;
use tauri::menu::{Menu, MenuEvent, MenuItem, MenuItemKind};
use tauri::{AppHandle, Emitter, Manager, WebviewWindow, Wry};

use crate::project_store;

const TOGGLE_ID: &str = "view.true_full_screen";
const QUIT_ID: &str = "app.quit";
const MAIN_WINDOW: &str = "main";
const EVENT: &str = "true-full-screen";
/// Asks the frontend for the first-use warning (TrueFullScreenPrompt.tsx).
const CONFIRM_EVENT: &str = "true-full-screen-confirm";
/// app_settings key: "1" once that warning has been confirmed.
const WARNED_KEY: &str = "true_full_screen_warned";
/// How long the web view's tracking areas stay off (see rearm_webview).
const REARM_DELAY: std::time::Duration = std::time::Duration::from_millis(100);

struct TrueFullScreenMenu {
    item: MenuItem<Wry>,
    /// Tauri can't report simple full screen (`is_fullscreen` only reflects
    /// native), so it's tracked here. Only this module enters or leaves it.
    active: AtomicBool,
    /// The notch height in points, as f64 bits, captured likewise.
    notch_inset: AtomicU64,
    /// The screen's outline, captured on entry and on resize (None while
    /// off).
    screen_outline: Mutex<Option<ScreenOutline>>,
    /// Whether the item is currently enabled, so the frequent Resized
    /// events only touch the menu when that actually changes.
    enabled: AtomicBool,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TrueFullScreen {
    active: bool,
    /// Height of the camera housing in CSS px; 0 when the screen has none.
    notch_inset: f64,
    /// The display's own shape, when macOS knows one (see `screen_outline`).
    screen_outline: Option<ScreenOutline>,
}

/// The edge of the display panel, rounded corners included, as an SVG path
/// in a `width` x `height` box (points = CSS px, origin top left).
#[derive(Clone, PartialEq, Debug, Serialize)]
pub struct ScreenOutline {
    width: f64,
    height: f64,
    path: String,
    /// How far each corner's curve runs along the edges, from the corner of
    /// the screen: top left, top right, bottom right, bottom left. 0 for a
    /// square corner.
    corners: [f64; 4],
}

/// Tauri's default menu with our item added to its View submenu. Called
/// once from setup.
pub fn install(app: &AppHandle) -> tauri::Result<()> {
    let menu = Menu::default(app)?;
    replace_quit_item(app, &menu)?;
    app.on_menu_event(on_menu_event);
    let view = menu.items()?.into_iter().find_map(|item| match item {
        MenuItemKind::Submenu(sub) if sub.text().ok().as_deref() == Some("View") => Some(sub),
        _ => None,
    });
    if let Some(view) = view {
        // ⌘⇧F (usually Find, which this app has no use for). 🌐F can't be
        // used — AppKit only honours the fn modifier on its own system menu
        // items, and logs and drops it on ours.
        let item =
            MenuItem::with_id(app, TOGGLE_ID, "Toggle True Full Screen", true, Some("Cmd+Shift+F"))?;
        view.append(&item)?;
        app.manage(TrueFullScreenMenu {
            item,
            active: AtomicBool::new(false),
            notch_inset: AtomicU64::new(0f64.to_bits()),
            screen_outline: Mutex::new(None),
            enabled: AtomicBool::new(true),
        });
    }
    // Tauri's default menu has always had a View submenu on macOS; if a
    // future version drops it, the default menu still goes in unchanged.
    app.set_menu(menu)?;
    Ok(())
}

/// For a webview that (re)loads while true full screen is already on.
#[tauri::command]
pub fn get_true_full_screen(app: AppHandle) -> TrueFullScreen {
    match app.try_state::<TrueFullScreenMenu>() {
        Some(state) => snapshot(&state),
        None => TrueFullScreen { active: false, notch_inset: 0.0, screen_outline: None },
    }
}

/// Greys the item out while the window is in native full screen, where
/// simple full screen can't be entered. Called on every main-window Resized
/// event, which tao also fires once a native transition finishes.
pub fn refresh(app: &AppHandle) {
    let Some(state) = app.try_state::<TrueFullScreenMenu>() else { return };
    let Some(window) = app.get_webview_window(MAIN_WINDOW) else { return };
    let enabled = !window.is_fullscreen().unwrap_or(false);
    if state.enabled.swap(enabled, Ordering::SeqCst) != enabled {
        let _ = state.item.set_enabled(enabled);
    }
    // A resize while true full screen is on means the screen under the
    // window changed (another resolution, or another display), so what was
    // captured on entry may be for the wrong panel.
    if state.active.load(Ordering::SeqCst) {
        let inset = notch_inset(&window);
        let outline = screen_outline(&window);
        let Ok(mut slot) = state.screen_outline.lock() else { return };
        let stale = *slot != outline
            || state.notch_inset.swap(inset.to_bits(), Ordering::SeqCst) != inset.to_bits();
        *slot = outline;
        drop(slot);
        if stale {
            let _ = window.emit(EVENT, snapshot(&state));
        }
    }
}

/// Swap the app menu's stock Quit for one of ours.
///
/// The stock item calls AppKit's `terminate:` directly, and nothing can
/// intercept that: the app gets no close request and no ExitRequested,
/// only the final Exit, on which the shell plugin hard-kills the sidecar.
/// So ⌘Q skipped the whole quit path — the prompt to name an unnamed
/// project, and the graceful sidecar shutdown. Ours asks the window to
/// close, exactly like its close button. (Dock > Quit and logging out
/// still terminate directly; the sidecar's children look after themselves
/// then — proxy_scaler/orphan_watch.py.)
fn replace_quit_item(app: &AppHandle, menu: &Menu<Wry>) -> tauri::Result<()> {
    // The app menu is the first submenu, and Quit its last item.
    let Some(MenuItemKind::Submenu(app_menu)) = menu.items()?.into_iter().next() else {
        return Ok(());
    };
    let Some(MenuItemKind::Predefined(stock_quit)) = app_menu.items()?.into_iter().last() else {
        return Ok(());
    };
    let label = stock_quit.text().unwrap_or_default();
    // Only ever the Quit item: if a future Tauri reorders its default
    // menu, leave it alone rather than replace whatever is last.
    if !label.starts_with("Quit") {
        return Ok(());
    }
    let quit = MenuItem::with_id(app, QUIT_ID, label, true, Some("Cmd+Q"))?;
    app_menu.remove(&stock_quit)?;
    app_menu.append(&quit)?;
    Ok(())
}

fn on_menu_event(app: &AppHandle, event: MenuEvent) {
    match event.id().as_ref() {
        TOGGLE_ID => toggle(app),
        QUIT_ID => crate::request_quit(app),
        _ => {}
    }
}

/// The menu item. The first time it's used to enter, the frontend is asked
/// to warn that the menu bar and Dock disappear completely
/// (TrueFullScreenPrompt.tsx), and entering waits on its confirm.
fn toggle(app: &AppHandle) {
    let Some(state) = app.try_state::<TrueFullScreenMenu>() else { return };
    let enter = !state.active.load(Ordering::SeqCst);
    if enter && !warned(app) {
        if let Some(window) = app.get_webview_window(MAIN_WINDOW) {
            let _ = window.emit(CONFIRM_EVENT, ());
        }
        return;
    }
    set_active(app, enter);
}

/// The warning's "Enter True Full Screen": remember it was seen, then enter.
#[tauri::command]
pub fn confirm_true_full_screen(app: AppHandle) {
    // A flag that didn't save only means the warning shows again next time.
    if let Ok(conn) = project_store::open_db(&app) {
        let _ = project_store::write_app_setting_pub(&conn, WARNED_KEY, "1");
    }
    // AppKit wants the main thread for all of this.
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || set_active(&handle, true));
}

/// Whether the first-use warning has been confirmed (app_settings, absent =
/// not yet). A database that can't be read counts as warned rather than
/// leaving the item unable to enter.
fn warned(app: &AppHandle) -> bool {
    project_store::open_db(app)
        .and_then(|conn| project_store::read_app_setting_pub(&conn, WARNED_KEY))
        .map_or(true, |value| value.as_deref() == Some("1"))
}

fn set_active(app: &AppHandle, enter: bool) {
    let Some(state) = app.try_state::<TrueFullScreenMenu>() else { return };
    let Some(window) = app.get_webview_window(MAIN_WINDOW) else { return };
    if state.active.load(Ordering::SeqCst) == enter {
        return;
    }
    if enter && window.is_fullscreen().unwrap_or(false) {
        return;
    }
    if window.set_simple_fullscreen(enter).is_err() {
        return;
    }
    if enter {
        hide_menu_bar_and_dock();
    }
    state.active.store(enter, Ordering::SeqCst);
    let inset = if enter { notch_inset(&window) } else { 0.0 };
    state.notch_inset.store(inset.to_bits(), Ordering::SeqCst);
    let outline = if enter { screen_outline(&window) } else { None };
    if let Ok(mut slot) = state.screen_outline.lock() {
        *slot = outline;
    }
    // Leaving puts the title bar back on the main dispatch queue (tao's
    // set_style_mask_async), so queue behind it there, for both directions.
    let for_rearm = window.clone();
    DispatchQueue::main().exec_async(move || rearm_webview(&for_rearm));
    let _ = window.emit(EVENT, snapshot(&state));
}

/// tao enters simple full screen with the menu bar and Dock set to
/// auto-hide, but an auto-hidden menu bar still owns the strip beside the
/// notch: it slides down over whatever is there as soon as the pointer
/// reaches it and takes the click, so the tab bar pinned up there couldn't
/// be used. Hidden outright, neither comes back on hover, and the strip is
/// the window's. tao saved the options it found on entry and puts those
/// back on leaving, so there's nothing to undo here.
fn hide_menu_bar_and_dock() {
    let Some(mtm) = MainThreadMarker::new() else { return };
    NSApplication::sharedApplication(mtm).setPresentationOptions(
        NSApplicationPresentationOptions::HideDock | NSApplicationPresentationOptions::HideMenuBar,
    );
}

/// tao enters and leaves simple full screen by removing and restoring the
/// title bar (.Titled), which makes AppKit swap the window's frame view and
/// re-register every tracking area in the window as if the cursor were
/// outside it. WebKit gets the page's mouse moves only through its own
/// tracking area, which then waits for a mouse-entered that never comes
/// while the cursor stays put — and in true full screen the window covers
/// the whole screen, so it can't come at all. Hover, mouseenter and cursor
/// changes went dead until ⌘Tab (reactivation re-syncs it) or the cursor
/// left the window and came back.
///
/// Taking the web view's tracking areas off for a moment and adding the
/// same ones back makes AppKit register them afresh, which works out that
/// the cursor is already inside. They have to stay off through AppKit's
/// own update pass after the swap — re-adding them in one go, or on the
/// very next turn of the main queue, gets folded into that pass and does
/// nothing (REARM_DELAY). Pinned down 2026-11-11 by driving real mouse
/// moves at the app; also tried and not enough: updateTrackingAreas,
/// refocusing the web view, re-keying the window, toggling
/// acceptsMouseMovedEvents/ignoresMouseEvents, re-adding the web view.
///
/// tao also makes its own view first responder each time, taking keyboard
/// focus off the page, so that's handed back too.
fn rearm_webview(window: &WebviewWindow) {
    let Ok(ptr) = window.ns_window() else { return };
    // SAFETY: as in notch_inset — the window's live NSWindow, and the main
    // dispatch queue runs on the main thread.
    let ns_window = unsafe { &*(ptr as *const NSWindow) };
    let Some(mtm) = MainThreadMarker::new() else { return };
    let Some(content) = ns_window.contentView() else { return };
    let Some(wk_web_view) = AnyClass::get(c"WKWebView") else { return };
    let Some(web_view) = find_view(&content, wk_web_view) else { return };
    ns_window.makeFirstResponder(Some(&web_view));
    let areas = web_view.trackingAreas();
    for area in &areas {
        web_view.removeTrackingArea(&area);
    }
    let pending = MainThreadBound::new((web_view, areas), mtm);
    let later = DispatchTime::try_from(REARM_DELAY).unwrap_or(DispatchTime::NOW);
    let _ = DispatchQueue::main().after(later, move || {
        let Some(mtm) = MainThreadMarker::new() else { return };
        let (web_view, areas) = pending.into_inner(mtm);
        for area in &areas {
            web_view.addTrackingArea(&area);
        }
    });
}

/// The first view under `view` (depth first) that is a `class`.
fn find_view(view: &NSView, class: &AnyClass) -> Option<Retained<NSView>> {
    view.subviews().into_iter().find_map(|sub| {
        if sub.isKindOfClass(class) {
            Some(sub)
        } else {
            find_view(&sub, class)
        }
    })
}

fn snapshot(state: &TrueFullScreenMenu) -> TrueFullScreen {
    TrueFullScreen {
        active: state.active.load(Ordering::SeqCst),
        notch_inset: f64::from_bits(state.notch_inset.load(Ordering::SeqCst)),
        screen_outline: state.screen_outline.lock().ok().and_then(|slot| slot.clone()),
    }
}

/// `NSScreen.safeAreaInsets.top` for the window's screen: the camera
/// housing's height in points (= CSS px), 0 on screens without one.
/// Menu events arrive on the main thread, which AppKit requires here.
fn notch_inset(window: &WebviewWindow) -> f64 {
    let Ok(ptr) = window.ns_window() else { return 0.0 };
    // SAFETY: Tauri hands back the window's live NSWindow, and this runs
    // on the main thread (menu event handlers are dispatched there).
    let ns_window = unsafe { &*(ptr as *const NSWindow) };
    ns_window.screen().map(|s| s.safeAreaInsets().top).unwrap_or(0.0)
}

/// The outline of the window's screen, for cutting the page to the
/// display's rounded corners. None on a screen with square corners.
///
/// macOS has no public API for a display's corners (checked against the
/// macOS 26 SDK and at runtime on macOS 27, 2026-12-10), but AppKit keeps
/// the panel's exact outline for its own use — it's what rounds the bottom
/// of a native full screen window — as `-[NSScreen bezelPath]`, an
/// NSBezierPath in the screen's own coordinates. That selector isn't in the
/// headers, so it's asked for defensively: a system without it, or one
/// that answers with something else, gives None and the page stays square.
///
/// Nothing here knows any particular Mac: the shape, which corners are
/// round and how far each curve runs all come from that path, so a model
/// with a different panel is whatever macOS says it is.
fn screen_outline(window: &WebviewWindow) -> Option<ScreenOutline> {
    let ptr = window.ns_window().ok()?;
    // SAFETY: as in notch_inset.
    let ns_window = unsafe { &*(ptr as *const NSWindow) };
    let screen = ns_window.screen()?;
    let bezel = bezel_path(&screen)?;
    let frame = screen.frame();
    let height = frame.size.height;

    let mut segments = Vec::new();
    // Only a buffer for the element's points; NSPoint isn't nameable here
    // without another crate.
    let mut points = [frame.origin; 3];
    for index in 0..bezel.elementCount() {
        // SAFETY: `points` holds three points, the most an element has.
        let element = unsafe { bezel.elementAtIndex_associatedPoints(index, points.as_mut_ptr()) };
        // AppKit's y runs up from the bottom edge; SVG's runs down.
        let at = |i: usize| (points[i].x, height - points[i].y);
        segments.push(match element {
            NSBezierPathElement::MoveTo => Segment::Move(at(0)),
            NSBezierPathElement::LineTo => Segment::Line(at(0)),
            NSBezierPathElement::CubicCurveTo => Segment::Cubic(at(0), at(1), at(2)),
            NSBezierPathElement::QuadraticCurveTo => Segment::Quad(at(0), at(1)),
            _ => Segment::Close,
        });
    }
    outline_from(&segments, frame.size.width, height)
}

type Point = (f64, f64);

/// One element of the bezel path, in SVG coordinates (origin top left).
#[derive(Clone, Copy)]
enum Segment {
    Move(Point),
    Line(Point),
    Quad(Point, Point),
    Cubic(Point, Point, Point),
    Close,
}

/// One closed shape out of the bezel path.
#[derive(Default)]
struct Subpath {
    svg: String,
    curved: bool,
    /// Both ends of every straight run, for finding where the curves stop.
    line_ends: Vec<Point>,
    /// Bounding box: (min, max).
    bounds: Option<(Point, Point)>,
}

impl Subpath {
    fn area(&self) -> f64 {
        self.bounds.map_or(0.0, |(min, max)| (max.0 - min.0) * (max.1 - min.1))
    }
}

/// The path carries one subpath per shape (on a MacBook Pro the panel, then
/// the camera housing); the largest is the panel. A panel with no curve in
/// it has square corners and nothing to match, so that's None.
fn outline_from(segments: &[Segment], width: f64, height: f64) -> Option<ScreenOutline> {
    let mut subpaths: Vec<Subpath> = Vec::new();
    let (mut start, mut current) = ((0.0, 0.0), (0.0, 0.0));
    for &segment in segments {
        if matches!(segment, Segment::Move(_)) || subpaths.is_empty() {
            subpaths.push(Subpath::default());
        }
        let sub = subpaths.last_mut()?;
        let (command, points): (char, &[Point]) = match &segment {
            Segment::Move(p) => ('M', std::slice::from_ref(p)),
            Segment::Line(p) => ('L', std::slice::from_ref(p)),
            Segment::Quad(c, p) => ('Q', &[*c, *p]),
            Segment::Cubic(a, b, p) => ('C', &[*a, *b, *p]),
            Segment::Close => ('Z', &[]),
        };
        sub.svg.push(command);
        for &(x, y) in points {
            let _ = write!(sub.svg, "{x:.2} {y:.2} ");
            let (min, max) = sub.bounds.get_or_insert(((x, y), (x, y)));
            *min = (min.0.min(x), min.1.min(y));
            *max = (max.0.max(x), max.1.max(y));
        }
        match segment {
            Segment::Move(p) => (start, current) = (p, p),
            Segment::Line(p) => {
                sub.line_ends.extend([current, p]);
                current = p;
            }
            Segment::Quad(_, p) | Segment::Cubic(_, _, p) => {
                sub.curved = true;
                current = p;
            }
            // Closing draws the last straight run back to the start.
            Segment::Close => {
                if current != start {
                    sub.line_ends.extend([current, start]);
                }
                current = start;
            }
        }
    }
    let panel = subpaths.into_iter().max_by(|a, b| a.area().total_cmp(&b.area()))?;
    if !panel.curved {
        return None;
    }
    // How far a corner's curve runs: from the corner of the screen to the
    // nearest end of a straight run. 0 where two straight edges meet in the
    // corner itself, i.e. that corner is square.
    let reach = |corner: Point| {
        let nearest = panel
            .line_ends
            .iter()
            .map(|p| (p.0 - corner.0).abs().max((p.1 - corner.1).abs()))
            .fold(f64::INFINITY, f64::min);
        if nearest.is_finite() { (nearest * 100.0).round() / 100.0 } else { 0.0 }
    };
    Some(ScreenOutline {
        width,
        height,
        path: panel.svg,
        corners: [(0.0, 0.0), (width, 0.0), (width, height), (0.0, height)].map(reach),
    })
}

fn bezel_path(screen: &NSScreen) -> Option<Retained<NSBezierPath>> {
    if !screen.respondsToSelector(sel!(bezelPath)) {
        return None;
    }
    // SAFETY: the selector exists, takes nothing and returns an object (or
    // nil); what kind of object is checked by the downcast.
    let object: Option<Retained<NSObject>> = unsafe { msg_send![screen, bezelPath] };
    object?.downcast::<NSBezierPath>().ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A `w` x `h` panel whose corners (top left, top right, bottom right,
    /// bottom left) curve over `r[i]`; 0 leaves that corner square.
    fn panel(w: f64, h: f64, r: [f64; 4]) -> Vec<Segment> {
        let mut out = vec![Segment::Move((r[0], 0.0)), Segment::Line((w - r[1], 0.0))];
        let mut corner = |radius: f64, at: Point, to: Point| {
            if radius > 0.0 {
                out.push(Segment::Cubic(at, at, to));
            }
            out.push(Segment::Line(to));
        };
        corner(r[1], (w, 0.0), (w, r[1]));
        corner(0.0, (w, h - r[2]), (w, h - r[2]));
        corner(r[2], (w, h), (w - r[2], h));
        corner(0.0, (r[3], h), (r[3], h));
        corner(r[3], (0.0, h), (0.0, h - r[3]));
        corner(0.0, (0.0, r[0]), (0.0, r[0]));
        corner(r[0], (0.0, 0.0), (r[0], 0.0));
        out.push(Segment::Close);
        out
    }

    #[test]
    fn a_square_cornered_screen_has_no_outline() {
        // MacBook Air M1, 13" MacBook Pro, most external displays.
        assert_eq!(outline_from(&panel(1440.0, 900.0, [0.0; 4]), 1440.0, 900.0), None);
        // AppKit's own rectangle: four points and a close.
        let rect = [
            Segment::Move((0.0, 0.0)),
            Segment::Line((1440.0, 0.0)),
            Segment::Line((1440.0, 900.0)),
            Segment::Line((0.0, 900.0)),
            Segment::Close,
        ];
        assert_eq!(outline_from(&rect, 1440.0, 900.0), None);
        assert_eq!(outline_from(&[], 1440.0, 900.0), None);
    }

    #[test]
    fn only_the_round_corners_are_reported() {
        // Notched MacBook Air and 2021-2025 MacBook Pro: round at the top,
        // square at the bottom.
        let outline = outline_from(&panel(1512.0, 982.0, [10.0, 10.0, 0.0, 0.0]), 1512.0, 982.0);
        assert_eq!(outline.unwrap().corners, [10.0, 10.0, 0.0, 0.0]);
    }

    #[test]
    fn each_corner_reports_its_own_reach() {
        let outline = outline_from(&panel(1512.0, 993.0, [57.47; 4]), 1512.0, 993.0).unwrap();
        assert_eq!(outline.corners, [57.47; 4]);
        assert!(outline.path.starts_with("M57.47 0.00 L1454.53 0.00 C"));
        assert!(outline.path.ends_with('Z'));
    }

    #[test]
    fn the_panel_is_the_largest_shape_whatever_the_order() {
        // The camera housing: a small all-curve shape, listed first here.
        let mut segments = vec![
            Segment::Move((726.0, 8.0)),
            Segment::Cubic((726.0, 40.0), (786.0, 40.0), (786.0, 8.0)),
            Segment::Close,
        ];
        segments.extend(panel(1512.0, 993.0, [57.47; 4]));
        let outline = outline_from(&segments, 1512.0, 993.0).unwrap();
        assert!(outline.path.starts_with("M57.47 0.00"));
        assert_eq!(outline.corners, [57.47; 4]);
    }
}
