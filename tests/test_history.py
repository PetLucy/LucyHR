"""24-hour high/low, CSV logging and tray behavior tests. No tray or adapter is required.

    python tests/test_history.py
"""
import importlib.util
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"
SOURCE = Path(__file__).resolve().parents[1] / "lucyhr.py"
TEMP = tempfile.TemporaryDirectory(prefix="lucyhr-history-test-")
# Isolate configuration and logs from the user's real LucyHR session.
with mock.patch.dict(os.environ, HOME=TEMP.name, USERPROFILE=TEMP.name):
    spec = importlib.util.spec_from_file_location("lucyhr_history_under_test", SOURCE)
    appmod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = appmod
    spec.loader.exec_module(appmod)

APP = appmod.QApplication.instance() or appmod.QApplication([])
APP.setQuitOnLastWindowClosed(False)
DAY = 24 * 60 * 60


class ExtremesTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp(dir=TEMP.name)) / "hr.json"
        self.extremes = appmod.RollingExtremes(self.path)

    def test_rolls_over_24_hours(self):
        for ts, bpm in ((0, 160), (100, 50), (200, 120), (300, 70), (400, 90)):
            self.extremes.add(ts, bpm)
        self.assertEqual(self.extremes.current(400), ((0, 160), (100, 50)))
        self.assertEqual(self.extremes.current(DAY + 50), ((200, 120), (100, 50)))
        self.assertEqual(self.extremes.current(DAY + 150), ((200, 120), (300, 70)))
        self.assertEqual(self.extremes.current(DAY + 500), (None, None))

    def test_repeated_value_shows_first_time_and_survives_its_expiry(self):
        self.extremes.add(0, 80)
        self.extremes.add(1000, 80)
        self.assertEqual(self.extremes.current(1000)[0], (0, 80))
        self.assertEqual(self.extremes.current(DAY + 1)[0], (1000, 80))

    def test_steady_day_stays_small(self):
        for ts in range(DAY):
            self.extremes.add(ts, 80)
        self.assertLessEqual(len(self.extremes.highs), 1440)

    def test_survives_restart_and_corruption(self):
        now = time.time()
        self.extremes.add(now - DAY - 5, 200)
        self.extremes.add(now - 20, 150)
        self.extremes.add(now - 10, 60)
        self.extremes.save()
        high, low = appmod.RollingExtremes(self.path).current(now)
        self.assertEqual((high[1], low[1]), (150, 60))
        for text in ("{broken", "[]", '{"highs": [[1]]}'):
            self.path.write_text(text)
            self.assertEqual(appmod.RollingExtremes(self.path).current(now), (None, None))


class CsvTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(dir=TEMP.name)) / "csv"
        self.log = appmod.CsvLog(self.directory)
        self.addCleanup(self.log.close)

    def test_format_and_resume_in_same_file(self):
        self.assertFalse(self.directory.exists())
        ts = datetime(2026, 12, 30, 13, 45, 0).timestamp()
        self.log.write(ts, 75, 91)
        self.log.close()
        self.log.write(ts + 1, 76, None)
        self.assertEqual([p.name for p in self.directory.iterdir()], ["lucyhr_2026-12-30_13-45-00.csv"])
        self.assertEqual(self.log.path.read_bytes(), b"Timestamp,BPM,Battery Level\n"
                         b"2026-12-30 13:45:00,75,91\n2026-12-30 13:45:01,76,\n")

    def test_cull_only_touches_old_lucyhr_logs(self):
        self.log.write(time.time(), 75, None)
        old = self.directory / "lucyhr_2020-01-01_00-00-00.csv"
        recent = self.directory / "lucyhr_2020-01-02_00-00-00.csv"
        other = self.directory / "my notes.csv"
        for path in (old, recent, other):
            path.write_text("x")
        for path in (old, other, self.log.path):
            os.utime(path, (time.time() - 31 * DAY,) * 2)
        self.log.cull(0)
        self.assertTrue(old.exists())
        self.log.cull(30)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists() and other.exists() and self.log.path.exists())

    def test_write_failure_does_not_raise(self):
        self.directory.write_text("a file, not a directory")
        self.log.write(time.time(), 75, None)
        self.assertTrue(self.log.failed)


class WindowTests(unittest.TestCase):
    def setUp(self):
        for path in (appmod.CONFIG_FILE, appmod.EXTREMES_FILE):
            path.unlink(missing_ok=True)
        for patch in (mock.patch.object(appmod.MainWindow, "_start_discord_presence"),
                      mock.patch.object(appmod.MainWindow, "_is_current_worker_signal", return_value=True),
                      mock.patch.object(appmod.QSystemTrayIcon, "isSystemTrayAvailable", return_value=True)):
            patch.start()
            self.addCleanup(patch.stop)
        self.window = appmod.MainWindow()
        self.window._replace_osc_clients([])
        self.addCleanup(self.close_window)

    def close_window(self):
        self.window.shutdown()
        self.window.deleteLater()
        APP.processEvents()

    def test_readings_reach_labels_and_csv(self):
        self.assertEqual(self.window.high_label.text(), "24HR High: --")
        self.window.on_hr_update(75)
        self.assertIsNone(self.window.csv_log.path)  # off by default
        self.window.cfg["csv_log_enabled"] = True
        self.window._set_battery_level(91)
        self.window.on_hr_update(107)
        self.window.on_hr_update(0)
        self.assertRegex(self.window.high_label.text(), r"^24HR High: 107 BPM @ \d\d:\d\d:\d\d$")
        self.assertRegex(self.window.low_label.text(), r"^24HR Low: 75 BPM @ \d\d:\d\d:\d\d$")
        self.assertRegex(self.window.csv_log.path.read_text(), r"\n[\d-]{10} [\d:]{8},107,91\n$")

    def test_close_hides_to_tray_then_quit_exits(self):
        self.window.show()
        self.assertFalse(self.window.close())
        self.assertFalse(self.window.isVisible())
        self.assertFalse(self.window._shutdown_started)
        self.window.show_window()
        with mock.patch.object(appmod.QApplication, "quit") as quit_app:
            self.window.quit_application()
            quit_app.assert_called()
        self.assertTrue(self.window.close())  # Qt closes windows on quit; must not be refused

    def test_close_exits_when_disabled_or_without_tray(self):
        for disable in (True, False):
            with self.subTest(disabled=disable), mock.patch.object(appmod.QApplication, "quit"):
                window = appmod.MainWindow()
                window.show()
                if disable:
                    window.cfg["close_to_tray"] = False
                else:
                    appmod.QSystemTrayIcon.isSystemTrayAvailable.return_value = False
                self.assertTrue(window.close())
                self.assertTrue(window._shutdown_started)
                window.deleteLater()

    def test_minimize_to_tray_setting(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                self.window.cfg["minimize_to_tray"] = enabled
                self.window.show_window()
                APP.processEvents()
                self.window.showMinimized()
                for _ in range(5):
                    APP.processEvents()
                self.assertEqual(self.window.isVisible(), not enabled)
        self.window.show_window()
        self.assertFalse(self.window.isMinimized())

    def test_settings_defaults_and_round_trip(self):
        dialog = appmod.SettingsDialog(None, self.window.cfg)
        self.addCleanup(dialog.deleteLater)
        cfg = dialog.get_config()
        self.assertEqual([cfg[k] for k in ("close_to_tray", "minimize_to_tray", "csv_log_enabled",
                                           "csv_retention_days")], [True, True, False, 0])
        dialog.close_to_tray.setChecked(False)
        dialog.csv_log_enabled.setChecked(True)
        dialog.csv_retention.setCurrentIndex(dialog.csv_retention.findData(90))
        appmod.save_config(dialog.get_config())
        cfg = appmod.load_config()
        self.assertEqual([cfg[k] for k in ("close_to_tray", "csv_log_enabled", "csv_retention_days")],
                         [False, True, 90])
        for bad in (-1, 1, "30", None, True):
            appmod.save_config(dict(cfg, csv_retention_days=bad))
            self.assertEqual(appmod.load_config()["csv_retention_days"], 0)

    def test_reset_discord_application_id(self):
        dialog = appmod.SettingsDialog(None, dict(self.window.cfg, discord_application_id="123"))
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.get_config()["discord_application_id"], "123")
        dialog.reset_discord_id.click()
        self.assertEqual(dialog.get_config()["discord_application_id"], appmod.DEFAULT_DISCORD_APPLICATION_ID)


if __name__ == "__main__":
    unittest.main(verbosity=2)
