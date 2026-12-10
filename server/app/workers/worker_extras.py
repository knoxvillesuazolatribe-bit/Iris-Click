"""Phase 6 and 9 features wired into the tracking worker through small hooks.

Built once in TrackingWorker.__init__; each worker hook calls one method here
inside contextlib.suppress, so a failure never affects clicks, Back or the cursor.
"""

import time
import tkinter as tk
from collections.abc import Callable

from app.config import STORAGE_DIR, Settings
from app.desktop.chimes import Chimes
from app.desktop.target_assist import tk_button_targets
from app.schemas.camera import DeviceSettings
from app.workers.both_blink import IGNORED, BothBlinkRouter
from app.workers.edge_scroll import WHEEL_DELTA, EdgeScroller, post_wheel
from app.workers.screenshot_capture import ScreenshotTaker
from app.workers.virtual_keyboard import VirtualKeyboard
from app.workers.worker_notes import WorkerNotes
from app.voice.controller import VoiceController
from app.voice.recognizer import Recognizer
from app.voice.whisper_stt import shared_dictation


VOICE_SCROLL_NOTCHES = 4  # one "Scroll down"
COMFORT_EVERY_S = 2.0  # how often the Settings page's voice comfort choices are read again


def comfort_reader(settings: Settings, clock: Callable[[], float] = time.monotonic) -> Callable[[], DeviceSettings]:
    """This computer's voice comfort choices (chimes, pacing), read again every few seconds so a
    change on the Settings page applies without restarting."""
    cache: dict = {"at": float("-inf"), "value": DeviceSettings()}

    def read() -> DeviceSettings:
        if clock() - cache["at"] >= COMFORT_EVERY_S:
            from app.services.camera_service import read_device_settings
            try:
                cache["value"] = read_device_settings(settings)
            except Exception:  # noqa: BLE001 - keep the last good choice
                pass
            cache["at"] = clock()
        return cache["value"]
    return read


def widget_rect(widget: tk.Misc) -> tuple[int, int, int, int]:
    x, y = widget.winfo_rootx(), widget.winfo_rooty()
    return x, y, x + widget.winfo_width(), y + widget.winfo_height()


def _no_scroll_areas(control_bar: tk.Misc, keyboard: VirtualKeyboard) -> list[tuple[int, int, int, int]]:
    """Edge scroll never starts on the control bar or the open keyboard."""
    areas = [widget_rect(control_bar)]
    for child in control_bar.winfo_children():  # the open Voice Guide
        if isinstance(child, tk.Toplevel) and child.winfo_viewable():
            areas.append(widget_rect(child))
    if keyboard.visible:
        areas.append(widget_rect(keyboard.win))
    return areas


def control_bar_inset(control_bar: tk.Misc, screen_h: int, gap_px: int = 8) -> int:
    """Height the control bar takes at the top of the screen (0 when it was dragged lower).

    The bar is docked TOP_MARGIN_PX (8) below the edge and reserves the same gap under it.
    """
    _, top, _, bottom = widget_rect(control_bar)
    if top > screen_h // 4:
        return 0
    return bottom + gap_px


class WorkerExtras:
    def __init__(self, root: tk.Misc, control_bar: tk.Misc, settings: Settings,
                 profile_id: str | None, screen_w: int, screen_h: int,
                 announce: Callable[[str, float], None] | None = None,
                 on_mic_state: Callable[[str], None] = lambda state: None,
                 on_badge: Callable[[str, str], None] = lambda text, kind: None,
                 click: Callable[[], bool] = lambda: False,
                 speaking: Callable[[], bool] = lambda: False,
                 bar: Callable[[str, object], tuple[bool, str]] | None = None,
                 flash: Callable[[str], None] = lambda button: None,
                 read_aloud: Callable[[str], bool] = lambda text: False):
        # The callbacks below capture locals, never self: a cycle back to this object
        # would leave the Tk windows to the garbage collector, which may run on another
        # thread, and Tk aborts when it is torn down off its own thread.
        notes = WorkerNotes(
            root, control_bar, screen_w, screen_h,
            announce=(lambda text: announce(text, time.monotonic())) if announce else None)
        screenshot = ScreenshotTaker(settings, profile_id, notify=notes.post_toast)
        keyboard = VirtualKeyboard(
            root, screen_w, screen_h, anchor=control_bar,
            on_toggle=lambda shown: notes.post_toast("Keyboard open" if shown else "Keyboard closed"))
        self.notes, self.screenshot, self.keyboard = notes, screenshot, keyboard
        self.edge_scroll = EdgeScroller(settings, screen_w, screen_h,
                                        exclude=lambda: _no_scroll_areas(control_bar, keyboard),
                                        on_scroll=notes.show_scroll,
                                        top_inset=lambda: control_bar_inset(control_bar, screen_h))
        # PWD comfort: chimes and the patient pause, as chosen on the Settings page.
        comfort = comfort_reader(settings)
        chimes = Chimes(STORAGE_DIR / "chimes", enabled=lambda: comfort().voice_chimes)
        self.chimes = chimes
        # Panel revision: voice commands and voice typing (muted until the control bar's Mic button).
        self.voice = VoiceController(
            feedback=notes.post_feedback, on_state=on_mic_state, badge=on_badge, click=click,
            speaking=lambda: speaking() or chimes.playing(),  # never listen to IrisClick's own sounds
            chime=chimes.play, read_aloud=read_aloud, pacing=lambda: comfort().voice_pacing,
            flash=flash, **({"bar": bar} if bar else {}),
            # Accurate dictation: Whisper re-reads each dictated phrase on this computer (whisper_stt).
            recognizer_factory=lambda heard, error: Recognizer(
                heard, error, dictation=shared_dictation(STORAGE_DIR / "models")),
            scroll=lambda direction: post_wheel(screen_w // 2, screen_h // 2, VOICE_SCROLL_NOTCHES *
                                                (WHEEL_DELTA if direction == "up" else -WHEEL_DELTA)))
        self.both = BothBlinkRouter(
            schedule=root.after, cancel=root.after_cancel,
            on_single=lambda: screenshot.take(time.monotonic()),
            on_double=keyboard.toggle)

    def observe_closure(self, eyes_closing: bool, now: float) -> None:
        self.screenshot.observe(eyes_closing, now)

    def both_blink(self, now: float) -> str:
        """Screenshot (single) or keyboard (double); what happened, for the worker log."""
        if self.screenshot.is_resting():
            return IGNORED
        return self.both.blink(now)

    def mic_pressed(self) -> bool:
        """Mic button: the microphone open (standby) or closed."""
        return self.voice.mic_pressed()

    def voice_pressed(self) -> bool:
        """Voice button: standby or active."""
        return self.voice.toggle()

    def voice_tick(self) -> None:
        self.voice.process_pending()

    def stop_voice(self) -> None:
        if not self.voice.muted:
            self.voice.stop()

    def toggle_keyboard(self) -> bool:
        return self.keyboard.toggle()

    def keyboard_targets(self) -> list:
        """The keyboard's keys for cursor snapping, while it is open."""
        if not self.keyboard.visible:
            return []
        return tk_button_targets(self.keyboard.win)

    def cursor_drawn(self, x: float, y: float, now: float,
                     raw: tuple[float, float] | None = None) -> None:
        self.edge_scroll.update(x, y, now, raw=raw)

    def scroll_tick(self, now: float) -> None:
        """Every worker tick (20 ms), between camera frames: keeps an edge scroll gliding."""
        self.edge_scroll.tick(now)
