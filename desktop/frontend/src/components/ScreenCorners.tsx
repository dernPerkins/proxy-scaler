import { useEffect, useState } from "react";
import { getTrueFullScreen, listenTrueFullScreen, type ScreenOutline } from "../tauri";

// True Full Screen (macOS) puts a square window on a display whose corners
// are round. A window with a title bar gets its rounded corners and light
// edge line from macOS; this mode works by taking the title bar away, so
// macOS draws neither and the page just ran square into the glass.
//
// Rust hands over the display's real outline (fullscreen_menu.rs
// `screen_outline`), and this stands in for the system's edge: everything
// outside the outline is painted black, and a hairline follows it round,
// over the whole app. Renders nothing outside that mode, or on a screen
// macOS gives no outline for.
//
// The line's numbers were picked by eye on a MacBook Pro (2026-12-10):
// - INSET: drawn right on the outline, the glass ate into the line around
//   the corners, so it sits half a point inside.
// - EDGE / CORNER: the share of --text in the line. On the curves the same
//   line covers fewer pixels and reads dimmer, so the corners get more.
// - CORNER_FULL / CORNER_END: the corner strength holds this far from a
//   round corner of the screen, then fades back to EDGE, both as a share of
//   how far that corner's curve runs (Rust measures it off the outline:
//   57px there, so 45px and 80px). The change lands on the straight run
//   just past the curve. A square corner gets no boost.
const INSET = 0.5;
const EDGE = 11;
const CORNER = 19;
const CORNER_FULL = 0.78;
const CORNER_END = 1.39;

const tint = (percent: number) => `color-mix(in srgb, var(--text) ${percent}%, transparent)`;
// The corners are a second line over the first, so its strength is what's
// missing between EDGE and CORNER once the two are layered.
const CORNER_BOOST = tint(((CORNER - EDGE) / (100 - EDGE)) * 100);

export default function ScreenCorners() {
  const [outline, setOutline] = useState<ScreenOutline | null>(null);

  useEffect(() => {
    let cancelled = false;
    let unlisten: (() => void) | undefined;
    void getTrueFullScreen().then((s) => !cancelled && setOutline(s?.screenOutline ?? null));
    void listenTrueFullScreen((s) => setOutline(s.active ? s.screenOutline : null)).then((fn) => {
      if (cancelled) fn();
      else unlisten = fn;
    });
    return () => {
      cancelled = true;
      unlisten?.();
    };
  }, []);

  if (!outline) return null;
  const { width, height, path, corners } = outline;
  // Clockwise from the top left, as `corners` is.
  const cornerPoints = [
    [0, 0],
    [width, 0],
    [width, height],
    [0, height],
  ];
  // The outline shrunk about the screen's centre, so a 1px line centred on
  // it lies INSET inside the real one.
  const inset = `translate(${INSET + 0.5} ${INSET + 0.5}) scale(${
    (width - 2 * INSET - 1) / width
  } ${(height - 2 * INSET - 1) / height})`;
  return (
    <svg
      className="screen-corners"
      viewBox={`0 0 ${width} ${height}`}
      preserveAspectRatio="none"
      aria-hidden="true"
    >
      <defs>
        <radialGradient id="screen-corners-fade">
          <stop offset={CORNER_FULL / CORNER_END} stopColor="#fff" />
          <stop offset="1" stopColor="#fff" stopOpacity="0" />
        </radialGradient>
        <mask
          id="screen-corners-curves"
          maskUnits="userSpaceOnUse"
          x="0"
          y="0"
          width={width}
          height={height}
        >
          {cornerPoints.map(
            ([cx, cy], i) =>
              corners[i] > 0 && (
                <circle
                  key={i}
                  cx={cx}
                  cy={cy}
                  r={corners[i] * CORNER_END}
                  fill="url(#screen-corners-fade)"
                />
              ),
          )}
        </mask>
      </defs>
      {/* The line all the way round, then again over just the round
          corners. */}
      <path className="screen-corners-edge" style={{ stroke: tint(EDGE) }} transform={inset} d={path} />
      <g mask="url(#screen-corners-curves)">
        <path
          className="screen-corners-edge"
          style={{ stroke: CORNER_BOOST }}
          transform={inset}
          d={path}
        />
      </g>
      {/* The whole screen with the outline punched out of it (evenodd). */}
      <path
        className="screen-corners-mask"
        fillRule="evenodd"
        d={`M0 0H${width}V${height}H0Z${path}`}
      />
    </svg>
  );
}
