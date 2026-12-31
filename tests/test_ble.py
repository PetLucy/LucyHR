"""BLE source tests with a fake scanner and client. No Bluetooth adapter is required.

    python tests/test_ble.py
"""
import importlib.util
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"
SOURCE = Path(__file__).resolve().parents[1] / "lucyhr.py"
TEMP = tempfile.TemporaryDirectory(prefix="lucyhr-ble-test-")
# Isolate configuration and logs from the user's real LucyHR session.
with mock.patch.dict(os.environ, HOME=TEMP.name, USERPROFILE=TEMP.name):
    spec = importlib.util.spec_from_file_location("lucyhr_ble_under_test", SOURCE)
    appmod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = appmod
    spec.loader.exec_module(appmod)

APP = appmod.QApplication.instance() or appmod.QApplication([])
APP.setQuitOnLastWindowClosed(False)
HRS = appmod.HR_SERVICE_UUID
COOSPO = ("AA:00:00:00:00:01", "HW706 0001", [HRS], -60)
OTHER = ("AA:00:00:00:00:02", "Other strap", [HRS], -40)
H10 = ("AA:00:00:00:00:03", "Polar H10 12345678", [], -50)
HEADPHONES = ("AA:00:00:00:00:04", "Headphones", [], -30)


class FakeScanner:
    nearby = []

    def __init__(self, detection_callback): self.callback = detection_callback

    async def __aenter__(self):
        for address, name, uuids, rssi in self.nearby:
            self.callback(SimpleNamespace(address=address, name=name),
                          SimpleNamespace(local_name=name, service_uuids=uuids, rssi=rssi))

    async def __aexit__(self, *_): pass


class FakeClient:
    connected = []
    packet = b"\x00\x48"

    def __init__(self, device, **_):
        self.device, self.is_connected = device, False

    async def connect(self):
        self.is_connected = True
        self.connected.append(self.device.address)

    async def start_notify(self, uuid, callback):
        assert uuid == appmod.HR_CHAR_UUID
        callback(None, bytearray(self.packet))

    async def disconnect(self): self.is_connected = False


def eventually(predicate, timeout=3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        APP.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return False


class BleTests(unittest.TestCase):
    def setUp(self):
        FakeClient.connected = []
        FakeClient.packet = b"\x00\x48"
        appmod.CONFIG_FILE.unlink(missing_ok=True)
        for patch in (mock.patch.object(appmod, "BleakScanner", FakeScanner),
                      mock.patch.object(appmod, "BleakClient", FakeClient),
                      mock.patch.object(appmod, "BLE_SCAN_TIMEOUT_SECONDS", 0.05),
                      mock.patch.object(appmod, "BLE_SCAN_SETTLE_SECONDS", 0.01),
                      mock.patch.object(appmod.MainWindow, "_start_discord_presence"),
                      mock.patch.object(appmod.QMessageBox, "warning")):
            patch.start()
            self.addCleanup(patch.stop)
        self.window = appmod.MainWindow()
        self.window._replace_osc_clients([])
        self.addCleanup(self.close_window)

    def close_window(self):
        self.window.shutdown()
        self.window.deleteLater()
        APP.processEvents()

    def connect(self, *nearby):
        FakeScanner.nearby = nearby
        self.window.on_connect_clicked()

    def save_device(self, device):
        self.window._remember_ble_device(device[0], device[1])

    def assert_streaming(self, device, bpm=72):
        self.assertTrue(eventually(lambda: self.window.last_hr_value == bpm))
        self.assertEqual(FakeClient.connected, [device[0]])
        self.assertTrue(eventually(lambda: self.window.connect_btn.text() == "Connected"))
        self.assertEqual(appmod.load_config()["ble_device_address"], device[0])

    def test_single_standard_monitor_connects_and_is_saved(self):
        self.connect(HEADPHONES, COOSPO)
        self.assert_streaming(COOSPO)

    def test_h10_without_advertised_service_and_uint16(self):
        FakeClient.packet = b"\x11\x2c\x01\x00\x04"  # uint16 HR plus an RR interval
        self.connect(HEADPHONES, H10)
        self.assert_streaming(H10, 300)

    def test_several_monitors_prompt_strongest_first(self):
        with mock.patch.object(appmod.QInputDialog, "getItem",
                               side_effect=lambda *a: (a[3][1], True)) as ask:
            self.connect(COOSPO, OTHER, HEADPHONES)
            self.assert_streaming(COOSPO)
        labels = ask.call_args.args[3]
        self.assertEqual(len(labels), 2)
        self.assertIn("Other strap", labels[0])

    def test_cancelled_prompt_goes_idle(self):
        with mock.patch.object(appmod.QInputDialog, "getItem", return_value=("", False)):
            self.connect(COOSPO, OTHER)
            self.assertTrue(eventually(lambda: self.window.worker is None))
        self.assertEqual(FakeClient.connected, [])
        self.assertEqual(self.window.connect_btn.text(), "Connect")
        self.assertTrue(self.window.connect_btn.isEnabled())
        self.assertEqual(self.window.status_label.text(), "Status: Idle")

    def test_saved_monitor_wins_without_prompt(self):
        self.save_device(COOSPO)
        self.connect(OTHER, COOSPO)
        self.assert_streaming(COOSPO)

    def test_missing_saved_monitor_never_swaps_silently(self):
        self.save_device(COOSPO)
        with mock.patch.object(appmod.QInputDialog, "getItem", return_value=("", False)) as ask:
            self.connect(OTHER)
            self.assertTrue(eventually(lambda: self.window.worker is None))
        self.assertIn("HW706 0001 was not found", ask.call_args.args[2])
        self.assertEqual(FakeClient.connected, [])

    def test_reconnect_does_not_prompt(self):
        FakeScanner.nearby = [OTHER]
        worker = appmod.BleWorker(COOSPO[0], COOSPO[1], reconnecting=True)
        prompts, statuses = [], []
        worker.choose_device_signal.connect(prompts.append)
        worker.status_signal.connect(statuses.append)
        worker.start()
        self.assertTrue(eventually(lambda: "HW706 0001 not found." in statuses))
        worker.wait()
        self.assertEqual(prompts, [])

    def test_nothing_found(self):
        self.connect(HEADPHONES)
        self.assertTrue(eventually(lambda: self.window.worker is None))
        self.assertIn("Heart rate monitor not found.", self.window.status_label.text())
        self.assertEqual(self.window.connect_btn.text(), "Connect")

    def test_forget_device_in_settings(self):
        self.save_device(COOSPO)
        dialog = appmod.SettingsDialog(None, self.window.cfg)
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.forget_device.text(), "Forget HW706 0001")
        self.assertFalse(self.window._source_settings_changed(dialog.get_config()))
        dialog.forget_device.click()
        self.assertEqual(dialog.get_config()["ble_device_address"], "")
        self.assertTrue(self.window._source_settings_changed(dialog.get_config()))
        self.assertFalse(dialog.forget_device.isEnabled())


if __name__ == "__main__":
    unittest.main(verbosity=2)
