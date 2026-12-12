# SPDX-FileCopyrightText: sumu Authors
# SPDX-License-Identifier: AGPL-3.0
"""Exercise dynamic font-atlas updates while checking stable chrome text pixels."""

import ctypes
import os
import sys
import time
from ctypes import wintypes

from PIL import ImageChops, ImageGrab

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "python"))
sys.path.insert(0, os.path.join(ROOT, "python", "sumu"))

import sumu_core  # noqa: E402
from sumu import i18n  # noqa: E402


def main():
    user32 = ctypes.windll.user32
    player = sumu_core.Player(1300, 760, False)
    try:
        i18n.apply_to_player(player)
        video = os.environ.get("SHOT_VIDEO", os.path.join(ROOT, "native", "trace", "test_clip.mp4"))
        if not os.path.isfile(video):
            raise RuntimeError(f"missing test clip: {video}")
        player.open(video)
        player.pause()

        hwnd = user32.FindWindowW(None, "sumu")
        if not hwnd:
            raise RuntimeError("player window not found")
        user32.ShowWindow(hwnd, 9)
        user32.SetForegroundWindow(hwnd)
        user32.SetWindowPos(hwnd, -1, 60, 10, 0, 0, 0x1)

        def tick(seconds):
            deadline = time.perf_counter() + seconds
            while time.perf_counter() < deadline:
                player.pump_messages()
                player.ui_tick()
                time.sleep(0.004)

        tick(0.5)
        scale = float(os.environ.get("SUMU_UI_SCALE", user32.GetDpiForWindow(hwnd) / 96.0))
        rc = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rc))
        gear = (rc.left + round(18 * scale), rc.top + round(18 * scale))
        user32.SetCursorPos(*gear)
        tick(0.1)
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        user32.mouse_event(0x0004, 0, 0, 0, 0)
        tick(0.3)
        if not player.browser_state()["settings_open"]:
            raise RuntimeError("settings did not open")

        def grab_chrome():
            user32.SetCursorPos(rc.right - 12, rc.bottom - 12)
            tick(0.15)
            image = ImageGrab.grab(bbox=(rc.left, rc.top, rc.right, rc.bottom))
            width, height = image.size
            bar_h = round(36 * scale)
            title = image.crop((round(174 * scale), 0,
                                width - round(142 * scale), bar_h))
            time_bar = image.crop((0, height - bar_h, width, height))
            return title, time_bar

        baseline = grab_chrome()
        labels = i18n.native_strings()
        for index in range(1600):
            labels["lead_label"] = f"{chr(0x4E00 + index)} 缓冲窗口"
            player.set_ui_strings(labels)
            player.pump_messages()
            player.ui_tick()
            time.sleep(0.003)
        tick(0.5)
        final = grab_chrome()

        for name, before, after in zip(("title", "time bar"), baseline, final):
            diff = ImageChops.difference(before, after)
            if diff.getbbox() is not None:
                out = os.path.join(ROOT, "native", "trace", f"font_texture_{name.replace(' ', '_')}_diff.png")
                diff.save(out)
                raise AssertionError(f"{name} pixels changed during atlas growth: {out}")
        print("[PASS] title and bottom-bar pixels stable across 1600 dynamic glyph updates")
    finally:
        player.close()


if __name__ == "__main__":
    main()
