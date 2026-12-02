"""Voice tests never depend on the window in front of the test run (on CI it is a console,
where voice typing is deliberately off). Tests that need a command window pass window_class."""

import pytest

from app.voice import typing as typing_mod


@pytest.fixture(autouse=True)
def _a_normal_window_has_focus(monkeypatch):
    monkeypatch.setattr(typing_mod, "focused_class", lambda: "Notepad")
