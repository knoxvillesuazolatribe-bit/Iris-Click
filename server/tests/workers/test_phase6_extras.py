"""Phase 6 worker additions: edge scroll, both-eye screenshot, Forward / Next Tab."""

import queue
from types import SimpleNamespace

import pytest
from PIL import Image
from sqlalchemy import select

from app.config import get_settings
from app.core.actions.dwell_click import DwellClicker
from app.core.detection.blink_detector import BOTH, LEFT
from app.core.gaze.estimator import GazeReading
from app.desktop.system_tray import FORWARD, NEXT_TAB
from app.models import database
from app.models.calibration_record import CalibrationRecord
from app.models.screenshot import ScreenshotHistory
from app.models.system_log import SystemLog
from app.models.user import User
from app.services import active_user
from app.workers import extra_keys, tracking_worker
from app.workers.edge_scroll import (DOWN, GAP_RESET_S, MAX_SPEED, MIN_SPEED, MIN_STEP, STALE_S, UP,
                                     WHEEL_DELTA, EdgeScroller, speed_for)
from app.workers.screenshot_capture import COOLDOWN_S, MAX_CLOSURE_S, ScreenshotTaker
from app.workers.tracking_worker import TrackingWorker

W, H = 1920, 1080


@pytest.fixture
def settings(tmp_path):
    return get_settings().model_copy(update={
        "screenshots_dir": tmp_path / "screenshots", "edge_scroll_enabled": True,
        "edge_scroll_band": 0.08, "edge_scroll_dwell_ms": 200, "dwell_ms": 700})


# --- Edge scroll (low latency: short start, proportional, continuous) ---------------------

class Wheel:
    def __init__(self):
        self.calls = []

    def __call__(self, x, y, delta):
        self.calls.append((x, y, delta))
        return True

    def total(self):
        return sum(delta for _, _, delta in self.calls)


def _scroller(settings, exclude=list, **overrides):
    wheel = Wheel()
    scroller = EdgeScroller(settings.model_copy(update=overrides), W, H, exclude=exclude, wheel=wheel)
    return scroller, wheel


def _hold(scroller, x, y, start, seconds, step=0.02, raw=None):
    """Feeds a steady gaze for ``seconds``; returns (time, direction) of each scroll."""
    scrolled, t = [], start
    while t <= start + seconds + 1e-9:
        direction = scroller.update(x, y, t, raw=raw)
        if direction:
            scrolled.append((round(t, 3), direction))
        t += step
    return scrolled


def test_band_is_eight_percent_of_the_height(settings):
    scroller, _ = _scroller(settings)
    assert scroller.band_px == 86
    assert scroller.zone(500, 10) == UP
    assert scroller.zone(500, H - 10) == DOWN
    assert scroller.zone(500, H / 2) is None


def test_default_band_and_start_wait_are_the_low_latency_ones():
    defaults = get_settings().model_copy(update={"edge_scroll_enabled": True})
    scroller = EdgeScroller(defaults, W, H)
    assert scroller.dwell_s == pytest.approx(0.2)        # not the 0.7 s click dwell
    assert scroller.band_px == round(H * 0.12)


def test_no_scroll_before_the_short_start_wait(settings):
    scroller, wheel = _scroller(settings)
    assert _hold(scroller, 900, 20, 0.0, 0.18) == []
    assert wheel.calls == []


def test_scrolling_starts_200_ms_after_reaching_the_band(settings):
    scroller, wheel = _scroller(settings)
    scrolled = _hold(scroller, 900, 20, 0.0, 0.3)
    assert scrolled[0][0] == pytest.approx(0.20, abs=0.021)
    assert wheel.calls[0][:2] == (900, H // 2)  # gaze's x, middle of the screen
    assert wheel.calls[0][2] > 0                # up


def test_start_wait_follows_its_own_setting_not_the_click_dwell(settings):
    scroller, _ = _scroller(settings, edge_scroll_dwell_ms=500, dwell_ms=1500)
    assert _hold(scroller, 900, 20, 0.0, 0.48) == []
    assert _hold(scroller, 900, 20, 0.5, 0.05)


def test_scrolls_continuously_in_small_steps(settings):
    scroller, wheel = _scroller(settings)
    _hold(scroller, 900, 20, 0.0, 1.2)
    steps = [delta for _, _, delta in wheel.calls]
    assert len(steps) >= 15                     # a glide, not a notch every 0.2 s
    assert all(MIN_STEP <= s < WHEEL_DELTA for s in steps)


def test_speed_is_proportional_to_how_deep_the_gaze_is(settings):
    shallow, shallow_wheel = _scroller(settings)
    deep, deep_wheel = _scroller(settings)
    _hold(shallow, 900, 80, 0.0, 1.2)           # just inside the band's inner edge
    _hold(deep, 900, 2, 0.0, 1.2)               # at the screen's edge
    assert deep_wheel.total() > 3 * shallow_wheel.total() > 0
    assert speed_for(0.0) == MIN_SPEED and speed_for(1.0) == MAX_SPEED
    assert speed_for(0.25) < speed_for(0.5) < speed_for(0.75)


def test_one_second_at_the_edge_scrolls_about_the_expected_amount(settings):
    scroller, wheel = _scroller(settings)
    _hold(scroller, 900, H - 1, 0.0, 1.2)       # bottom edge: full speed, down
    assert wheel.total() < 0
    assert abs(wheel.total()) == pytest.approx(MAX_SPEED * 1.0, rel=0.2)


def test_bottom_band_scrolls_down(settings):
    scroller, wheel = _scroller(settings)
    _hold(scroller, 300, H - 5, 0.0, 0.5)
    assert wheel.calls and all(delta < 0 for _, _, delta in wheel.calls)
    assert {x for x, _, _ in wheel.calls} == {300}


def test_jitter_just_past_the_band_keeps_scrolling(settings):
    scroller, wheel = _scroller(settings)
    _hold(scroller, 900, 20, 0.0, 0.4)
    before = len(wheel.calls)
    # Hops up to 18 px past the band's inner edge (86 px) and back: inside the exit margin.
    t = 0.42
    for y in (100, 60, 104, 40, 100, 30) * 3:
        scroller.update(900, y, t)
        t += 0.033
    assert len(wheel.calls) > before + 5        # never stopped, no new wait


def test_leaving_the_band_stops_and_needs_a_new_wait(settings):
    scroller, wheel = _scroller(settings)
    _hold(scroller, 900, 20, 0.0, 0.4)
    assert scroller.update(900, 500, 0.42) is None
    calls = len(wheel.calls)
    assert scroller.tick(0.44) is None          # no glide after leaving
    assert _hold(scroller, 900, 20, 0.46, 0.15) == []  # a fresh start wait
    assert len(wheel.calls) == calls


def test_ticks_between_camera_frames_keep_it_gliding(settings):
    scroller, wheel = _scroller(settings)
    t, frame_every, next_frame = 0.0, 1 / 30, 0.0
    by_tick = 0
    while t <= 1.0:
        if t >= next_frame:
            scroller.update(900, 2, t)
            next_frame += frame_every
        elif scroller.tick(t):
            by_tick += 1
        t += 0.01
    assert by_tick > 10                          # scroll steps sent between frames too


def test_ticks_stop_soon_after_frames_stop(settings):
    """Paused, eyes closed, mouse in use: the worker stops feeding positions."""
    scroller, wheel = _scroller(settings)
    _hold(scroller, 900, 2, 0.0, 0.5)
    calls = len(wheel.calls)
    for i in range(1, 30):
        scroller.tick(0.5 + STALE_S + 0.01 * i)
    assert len(wheel.calls) == calls


def test_a_gap_in_updates_resets_the_wait(settings):
    scroller, wheel = _scroller(settings)
    _hold(scroller, 900, 20, 0.0, 0.15)
    assert _hold(scroller, 900, 20, 0.15 + GAP_RESET_S + 0.05, 0.15) == []
    assert wheel.calls == []


def test_raw_gaze_reaches_the_band_before_the_gliding_cursor(settings):
    """The drawn cursor can sit on a tab-bar button below the band; the eyes are already there."""
    scroller, wheel = _scroller(settings)
    scrolled = _hold(scroller, 900, 200, 0.0, 0.5, step=1 / 30, raw=(900, 10))
    assert scrolled and scrolled[0][1] == UP
    assert scrolled[0][0] <= 0.25


def test_one_jittery_raw_frame_does_not_scroll(settings):
    scroller, wheel = _scroller(settings)
    t = 0.0
    for i in range(30):
        raw = (900, 5) if i == 10 else (900, 540)  # a single wild frame at the top
        scroller.update(900, 540, t, raw=raw)
        scroller.tick(t + 0.017)
        t += 1 / 30
    assert wheel.calls == []


def test_control_bar_is_excluded(settings):
    scroller, wheel = _scroller(settings, exclude=lambda: [(700, 8, 1300, 60)])
    assert _hold(scroller, 900, 30, 0.0, 1.0) == []
    assert _hold(scroller, 200, 30, 2.0, 1.0)  # same band, outside the bar
    assert wheel.calls


def test_top_band_starts_below_the_docked_control_bar(settings):
    # The bar reserves the top 80 px like the taskbar: the band is 86 px below that.
    wheel = Wheel()
    scroller = EdgeScroller(settings, W, H, wheel=wheel, top_inset=lambda: 80,
                            exclude=lambda: [(700, 8, 1300, 72)])
    assert scroller.top_edge() == 80
    assert scroller.zone(900, 120) == UP           # the browser's tab row, just below the bar
    assert scroller.zone(900, 80 + 86 - 1) == UP   # last pixel row of the band is 165
    assert scroller.zone(900, 80 + 86) is None
    assert scroller.zone(900, 30) is None          # on the bar itself: never scrolls
    assert scroller.zone(900, H - 10) == DOWN      # bottom band unchanged
    assert _hold(scroller, 900, 120, 0.0, 1.0)
    assert wheel.calls and wheel.calls[0][2] > 0   # scrolled up


def test_a_broken_or_huge_inset_never_stops_scrolling(settings):
    def broken():
        raise RuntimeError("bar gone")

    assert EdgeScroller(settings, W, H, top_inset=broken).top_edge() == 0
    assert EdgeScroller(settings, W, H, top_inset=lambda: -5).top_edge() == 0
    assert EdgeScroller(settings, W, H, top_inset=lambda: 5000).top_edge() == H // 4


def test_control_bar_inset_follows_where_the_bar_is():
    from app.workers.worker_extras import control_bar_inset

    def bar(y, height=64):
        return SimpleNamespace(winfo_rootx=lambda: 700, winfo_rooty=lambda: y,
                               winfo_width=lambda: 600, winfo_height=lambda: height)

    assert control_bar_inset(bar(8), H) == 8 + 64 + 8   # docked at the top
    assert control_bar_inset(bar(600), H) == 0          # dragged down the screen


def test_scroll_banner_is_refreshed_not_flooded(settings):
    shown = []
    scroller = EdgeScroller(settings, W, H, wheel=Wheel(), top_inset=lambda: 80,
                            on_scroll=lambda *a, **k: shown.append((a, k)))
    _hold(scroller, 900, 100, 0.0, 1.2)
    assert 2 <= len(shown) <= 5                     # every ~0.3 s, not every step
    assert shown[0][1]["top_px"] == 80              # banner sits below the docked bar


def test_disabled_never_scrolls(settings):
    scroller, wheel = _scroller(settings, edge_scroll_enabled=False)
    assert _hold(scroller, 900, 20, 0.0, 2.0) == []
    assert scroller.tick(1.0) is None
    assert wheel.calls == []


# --- Screenshot ------------------------------------------------------------------

@pytest.fixture
def taker(settings):
    notes = []
    shot = ScreenshotTaker(settings, profile_id="desk", notify=notes.append,
                           grab=lambda: Image.new("RGB", (64, 36), "navy"), background=False)
    shot.notes = notes
    return shot


def _blink(taker, now, closed_for=0.5):
    taker.observe(True, now - closed_for)
    taker.observe(False, now)
    return taker.on_both_blink(now)


def _rows(factory, model):
    with factory() as session:
        return session.scalars(select(model)).all()


def test_short_both_eye_blink_saves_a_screenshot(taker, settings, test_database):
    with test_database() as session:
        user = User(full_name="Ana Cruz", role="assistive_user")
        session.add(user)
        session.flush()
        session.add(CalibrationRecord(user_id=user.user_id, profile_name="Desk",
                                      status="Successful", profile_file_id="desk"))
        session.commit()
        user_id = user.user_id
        calibration_id = session.scalar(select(CalibrationRecord.calibration_id))
    active_user.set_user_id(user_id)

    assert _blink(taker, 10.0) is True
    files = list(settings.screenshots_dir.glob("IrisClick_*.png"))
    assert len(files) == 1 and Image.open(files[0]).size == (64, 36)
    row = _rows(test_database, ScreenshotHistory)[0]
    assert (row.user_id, row.calibration_id, row.file_name) == (user_id, calibration_id, files[0].name)
    assert [l.activity_type for l in _rows(test_database, SystemLog)] == ["screenshot"]
    assert taker.notes == [f"Screenshot saved to {settings.screenshots_dir}"]


def test_resting_eyes_take_no_screenshot(taker, settings):
    assert _blink(taker, 10.0, closed_for=MAX_CLOSURE_S + 0.5) is False
    assert not settings.screenshots_dir.exists()


def test_cooldown_between_screenshots(taker):
    assert _blink(taker, 10.0) is True
    assert _blink(taker, 10.0 + COOLDOWN_S - 0.1) is False
    assert _blink(taker, 10.0 + COOLDOWN_S + 0.1) is True


def test_no_signed_in_user_is_saved_without_a_user(taker, settings, test_database):
    active_user.set_user_id(None)
    _blink(taker, 10.0)
    assert len(list(settings.screenshots_dir.glob("IrisClick_*.png"))) == 1
    assert _rows(test_database, ScreenshotHistory)[0].user_id is None


def test_user_who_signs_in_later_is_used(taker, settings, make_assistive, test_database):
    active_user.set_user_id(None)
    later = make_assistive()
    active_user._write(active_user._path, later)  # written by the server process
    _blink(taker, 10.0)
    assert list(settings.screenshots_dir.glob("IrisClick_*.png"))
    assert _rows(test_database, ScreenshotHistory)[0].user_id == later


@pytest.fixture
def make_assistive(test_database):
    def make():
        with test_database() as session:
            user = User(full_name="Ben Reyes", role="assistive_user")
            session.add(user)
            session.commit()
            return user.user_id
    return make


def test_grab_failure_is_reported_not_faked(settings, test_database):
    notes = []

    def broken():
        raise OSError("no screen")

    shot = ScreenshotTaker(settings, notify=notes.append, grab=broken, background=False)
    _blink(shot, 10.0)
    assert notes == ["Screenshot failed: it could not be saved"]
    assert _rows(test_database, ScreenshotHistory) == []


def test_file_is_kept_when_the_database_is_down(taker, settings, monkeypatch):
    def down():
        raise RuntimeError("database unreachable")

    monkeypatch.setattr(database, "get_session_factory", down)
    active_user.set_user_id(None)
    _blink(taker, 10.0)
    assert list(settings.screenshots_dir.glob("IrisClick_*.png"))
    assert taker.notes == [f"Screenshot saved to {settings.screenshots_dir} (not added to your history)"]


def test_background_save_runs_off_the_tracking_thread(settings, test_database):
    notes = []
    shot = ScreenshotTaker(settings, notify=notes.append,
                           grab=lambda: Image.new("RGB", (8, 8)), background=True)
    _blink(shot, 10.0)
    shot.wait_idle()
    assert notes == [f"Screenshot saved to {settings.screenshots_dir}"]


# --- Hooks in tracking_worker.py ---------------------------------------------------

class FakeExtras:
    def __init__(self, fail=False):
        self.fail, self.both, self.closures, self.cursor = fail, [], [], []

    def both_blink(self, now):
        if self.fail:
            raise RuntimeError("broken extra")
        self.both.append(now)
        return True


def _blink_host(settings, side, extras):
    return SimpleNamespace(
        blink=SimpleNamespace(update=lambda *_: side),
        settings=settings.model_copy(update={"swap_blink_sides": False,
                                             "right_blink_action": "go_back"}),
        mouse=SimpleNamespace(left_click=lambda *a: calls.append("left_click"),
                              go_back=lambda: calls.append("go_back")),
        dwell=DwellClicker(), paused=False, _wink_point=None, _extras=extras)


calls: list = []


@pytest.fixture(autouse=True)
def _clear_calls():
    calls.clear()


def test_both_eye_blink_hook_calls_the_screenshot(settings):
    extras = FakeExtras()
    TrackingWorker._handle_blink(_blink_host(settings, BOTH, extras), GazeReading(face_found=True))
    assert len(extras.both) == 1
    assert calls == []


def test_a_broken_screenshot_never_breaks_winks(settings):
    broken = FakeExtras(fail=True)
    TrackingWorker._handle_blink(_blink_host(settings, BOTH, broken), GazeReading(face_found=True))
    TrackingWorker._handle_blink(_blink_host(settings, LEFT, broken), GazeReading(face_found=True))
    TrackingWorker._handle_blink(_blink_host(settings, LEFT, None), GazeReading(face_found=True))
    assert calls == ["left_click", "left_click"]


@pytest.mark.parametrize(("command", "keys"), [(FORWARD, ("alt", "right")),
                                               (NEXT_TAB, ("ctrl", "tab"))])
def test_forward_and_next_tab_send_their_keys(settings, monkeypatch, command, keys):
    pressed = []
    monkeypatch.setattr(extra_keys.pyautogui, "hotkey", lambda *k: pressed.append(k))
    commands = queue.Queue()
    commands.put(command)
    quits = []
    host = SimpleNamespace(commands=commands, settings=settings, quit=lambda: quits.append(1))
    TrackingWorker._handle_commands(host)
    assert pressed == [keys]
    assert quits == []


def test_unknown_key_command_does_nothing(monkeypatch):
    pressed = []
    monkeypatch.setattr(extra_keys.pyautogui, "hotkey", lambda *k: pressed.append(k))
    assert extra_keys.press("explode") is False
    assert pressed == []


def test_worker_imports_the_phase6_modules():
    assert tracking_worker.WorkerExtras is not None
    assert tracking_worker.extra_keys is not None
