"""Edge scroll: look at the top or bottom band of the screen to scroll.

Low-latency design (panel revision: "limit the delay to its minimum"):

* Short start: scrolling begins after ``edge_scroll_dwell_ms`` (200 ms) in a band,
  its own setting, not the 700 ms click dwell it used to borrow.
* Fast signal: the band is entered by whichever is further in, the drawn cursor or
  a lightly smoothed raw gaze point. The drawn cursor glides and snaps onto buttons
  (the browser's tab bar at the top), so on its own it reached the band late.
* Proportional, continuous speed: the deeper the gaze is in the band, the faster it
  scrolls (MIN_SPEED at the band's inner edge up to MAX_SPEED at the screen's edge),
  sent as small wheel steps, so the page glides instead of jumping a notch at a time.
  Holding past BOOST_AFTER_S speeds it up a little more for long pages.
* Hysteresis: once scrolling, it keeps going until the gaze is EXIT_MARGIN past the
  band, so jitter at the band's edge no longer restarts the wait.
* High-frequency ticks: ``update`` runs once per camera frame; ``tick`` runs on every
  20 ms worker tick between frames, so scrolling is sent ~50 times a second. All of
  this is local Win32 input inside IrisClick Desktop: there is no network round trip.

Nothing is fed while tracking is paused, the mouse is in use, a re-centre runs or
the eyes are closing, so those never scroll: ``tick`` stops after STALE_S without
an update and a gap of GAP_RESET_S starts the wait again.

The top band starts below the control bar when the bar is docked at the top
(``top_inset``): the bar reserves that strip like the taskbar.

The wheel goes to the window in the middle of the screen at the gaze's x, not to the
cursor: at the top edge the cursor is usually on the browser's tab bar, where a wheel
does not scroll the page. The cursor itself never moves. Separate from edge_reach,
which shapes left/right cursor reach.
"""

import ctypes
import logging
import math
import sys
import time
from collections.abc import Callable

from app.config import Settings

logger = logging.getLogger("irisclick.worker.edge_scroll")

UP, DOWN = "up", "down"
WHEEL_DELTA = 120                # one wheel notch
MIN_SPEED = 360.0                # wheel units per second at the band's inner edge (3 notches/s)
MAX_SPEED = 2880.0               # ... at the screen's edge (24 notches/s)
SPEED_CURVE = 1.6                # >1: gentle near the inner edge, fast only near the screen's edge
BOOST_AFTER_S, BOOST_FULL_S, BOOST = 2.0, 4.0, 1.5   # long holds speed up to x1.5
MIN_STEP = 30                    # smallest wheel step sent (a quarter notch): smooth, not chatty
EXIT_MARGIN = 0.03               # of the screen height: keep scrolling this far past the band
FAST_TAU_S = 0.06                # light smoothing of the raw gaze point (raw is jittery)
DEPTH_TAU_S = 0.08               # smoothing of the speed so it never jerks
STALE_S = 0.12                   # tick() scrolls only this long after the last update
GAP_RESET_S = 0.3                # no update this long (paused, eyes closed): start the wait again
NOTE_EVERY_S = 0.3               # refresh the "Scrolling" banner this often
WM_MOUSEWHEEL = 0x020A

Rect = tuple[int, int, int, int]  # left, top, right, bottom


def post_wheel(x: int, y: int, delta: int) -> bool:
    """Posts a wheel message (``delta`` in wheel units, 120 = one notch, + is up) to the
    window under (x, y) without moving the cursor. Falls back to an ordinary wheel."""
    try:
        if sys.platform == "win32":
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            user32.WindowFromPoint.restype = wintypes.HWND
            user32.WindowFromPoint.argtypes = [wintypes.POINT]
            user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                            wintypes.LPARAM]
            hwnd = user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
            if hwnd:
                wparam = (int(delta) & 0xFFFF) << 16
                lparam = ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)
                if user32.PostMessageW(hwnd, WM_MOUSEWHEEL, wparam, lparam):
                    return True
        import pyautogui

        pyautogui.scroll(int(delta))
        return True
    except Exception:  # noqa: BLE001
        logger.exception("Edge scroll wheel failed")
        return False


def speed_for(depth: float, held_s: float = 0.0) -> float:
    """Wheel units per second for a gaze ``depth`` into the band (0 inner edge .. 1 screen edge)."""
    depth = min(max(depth, 0.0), 1.0)
    speed = MIN_SPEED + (MAX_SPEED - MIN_SPEED) * depth ** SPEED_CURVE
    if held_s > BOOST_AFTER_S:
        ramp = min((held_s - BOOST_AFTER_S) / (BOOST_FULL_S - BOOST_AFTER_S), 1.0)
        speed *= 1.0 + (BOOST - 1.0) * ramp
    return speed


def _follow(previous: float | None, value: float, dt: float, tau: float) -> float:
    if previous is None or dt <= 0:
        return value if previous is None else previous
    return previous + (value - previous) * (1.0 - math.exp(-dt / tau))


class EdgeScroller:
    def __init__(self, settings: Settings, screen_w: int, screen_h: int,
                 exclude: Callable[[], list[Rect]] = list,
                 wheel: Callable[[int, int, int], bool] = post_wheel,
                 on_scroll: Callable[..., None] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 top_inset: Callable[[], int] = lambda: 0):
        self.enabled = settings.edge_scroll_enabled
        self.screen_w, self.screen_h = screen_w, screen_h
        self.band_px = max(1, round(screen_h * settings.edge_scroll_band))
        self.exit_px = max(1, round(screen_h * EXIT_MARGIN))
        self.dwell_s = settings.edge_scroll_dwell_ms / 1000.0
        self.exclude = exclude
        self.wheel = wheel
        self.on_scroll = on_scroll
        self.clock = clock
        self.top_inset = top_inset
        self._zone: str | None = None
        self._since = 0.0
        self._scroll_started: float | None = None
        self._last_update: float | None = None
        self._last_emit: float | None = None
        self._last_note = float("-inf")
        self._fast_y: float | None = None
        self._depth = 0.0          # smoothed depth into the band, drives the speed
        self._target_depth = 0.0
        self._x = 0.0
        self._pending = 0.0        # wheel units owed but not yet sent (smaller than MIN_STEP)

    # ---- geometry ----------------------------------------------------------------------

    def top_edge(self) -> int:
        """Where the top band starts: below the docked control bar, else the screen's edge."""
        try:
            inset = int(self.top_inset() or 0)
        except Exception:  # noqa: BLE001 - a broken inset must never stop scrolling
            return 0
        return min(max(inset, 0), self.screen_h // 4)

    def _excluded(self, x: float, y: float) -> bool:
        return any(left <= x < right and top <= y < bottom for left, top, right, bottom in self.exclude())

    def depth(self, y: float, direction: str, margin: float = 0.0) -> float | None:
        """How far ``y`` is into a band, 0 at its inner edge to 1 at the screen's edge;
        None outside it (``margin`` px past the inner edge still counts, as depth 0)."""
        if direction == UP:
            top = self.top_edge()
            inner = top + self.band_px
            if y < inner + margin:
                return min(max((inner - y) / self.band_px, 0.0), 1.0)
        else:
            inner = self.screen_h - self.band_px
            if y >= inner - margin:
                return min(max((y - inner) / self.band_px, 0.0), 1.0)
        return None

    def zone(self, x: float, y: float) -> str | None:
        """The band (x, y) is in, if any (no hysteresis; the control bar and keyboard excluded)."""
        for direction in (UP, DOWN):
            if self.depth(y, direction) is not None and not self._excluded(x, y):
                return direction
        return None

    # ---- feeding -----------------------------------------------------------------------

    def update(self, x: float, y: float, now: float | None = None,
               raw: tuple[float, float] | None = None) -> str | None:
        """Feeds the shown cursor (and, if known, the raw gaze point); returns the direction
        scrolled now, if any."""
        if not self.enabled:
            return None
        now = self.clock() if now is None else now
        dt = 0.0 if self._last_update is None else now - self._last_update
        if self._last_update is not None and dt > GAP_RESET_S:
            self._reset()
            dt = 0.0
        self._last_update = now

        if raw is not None and all(math.isfinite(v) for v in raw):
            self._fast_y = _follow(self._fast_y, float(raw[1]), dt, FAST_TAU_S)
        candidates = [y] if self._fast_y is None else [y, self._fast_y]

        zone, deepest = None, -1.0
        margin = self.exit_px if self._zone is not None else 0.0
        for direction in ((self._zone,) if self._zone else ()) + (UP, DOWN):
            for cy in candidates:
                d = self.depth(cy, direction, margin if direction == self._zone else 0.0)
                if d is not None and d > deepest and not self._excluded(x, min(max(cy, 0), self.screen_h - 1)):
                    zone, deepest = direction, d
            if zone is not None:
                break  # keep the band already being scrolled while it still counts
        self._x = x

        if zone != self._zone:
            self._zone, self._since = zone, now
            self._scroll_started = None
            self._last_emit = None
            self._pending = 0.0
            self._depth = 0.0
        if zone is None:
            return None
        self._target_depth = deepest
        return self._emit(now)

    def tick(self, now: float | None = None) -> str | None:
        """Between camera frames (every worker tick): keeps an active scroll gliding."""
        if not self.enabled or self._zone is None or self._last_update is None:
            return None
        now = self.clock() if now is None else now
        if now - self._last_update > STALE_S:
            return None
        return self._emit(now)

    # ---- output ------------------------------------------------------------------------

    def _emit(self, now: float) -> str | None:
        zone = self._zone
        if zone is None or now - self._since < self.dwell_s:
            return None
        if self._scroll_started is None:  # first step right at the end of the wait
            self._scroll_started = now
            self._depth = self._target_depth
            self._last_emit = now
            self._pending = float(MIN_STEP)
        else:
            dt = max(0.0, now - (self._last_emit or now))
            self._last_emit = now
            self._depth = _follow(self._depth, self._target_depth, dt, DEPTH_TAU_S)
            self._pending += speed_for(self._depth, now - self._scroll_started) * dt
        if self._pending < MIN_STEP:
            return None
        step = int(self._pending)
        self._pending -= step
        middle_x = int(min(max(self._x, 0), self.screen_w - 1))
        self.wheel(middle_x, self.screen_h // 2, step if zone == UP else -step)
        if self.on_scroll is not None and now - self._last_note >= NOTE_EVERY_S:
            self._last_note = now
            self._note(zone)
        return zone

    def _note(self, zone: str) -> None:
        try:
            self.on_scroll(zone, self.band_px, int(NOTE_EVERY_S * 2000), top_px=self.top_edge())
        except TypeError:  # an older banner without top_px
            self.on_scroll(zone, self.band_px, int(NOTE_EVERY_S * 2000))

    def _reset(self) -> None:
        self._zone = None
        self._scroll_started = None
        self._last_emit = None
        self._pending = 0.0
        self._depth = 0.0
        self._fast_y = None

    @property
    def scrolling(self) -> bool:
        return self._scroll_started is not None
