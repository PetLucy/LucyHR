"""Dependency-free regression tests of the exact routing and reset functions.

The application is intentionally a single Python file. Extract its pure functions
and selected MainWindow methods with AST, avoiding GUI imports and real settings.
The separate test_osc_input.py suite uses actual Qt, python-osc, and UDP.
"""
import ast
import copy
import ipaddress
import json
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

SOURCE = Path(__file__).resolve().parents[1] / "lucyhr.py"
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))
NAMES = {"OUTPUT_PREFIX", "OUTPUT_FIELDS", "DEFAULT_CONFIG", "SOURCE_NAMES", "OSC_INPUT_HR_PATH",
         "OSC_INPUT_CONNECTED_PATH", "OSC_INPUT_EXTRA_PATHS", "OSC_INPUT_DEFAULT_PORT", "DEFAULT_DISCORD_APPLICATION_ID",
         "default_output_profile", "valid_osc_path", "output_address", "relay_address", "enabled_outputs", "relay_inputs",
         "relay_routes", "validate_output_config", "bpm_messages", "reset_messages", "parse_output_ports",
         "validate_osc_input_config", "load_config", "save_config", "remap_relay_packet", "CSV_RETENTION_DAYS"}
METHODS = {"_send_osc_messages", "send_heart_rate_osc", "_reset_osc_output", "_clear_live_heart_rate",
           "_send_osc_input_connected", "_source_settings_changed"}
selected = []
for node in TREE.body:
    if isinstance(node, ast.FunctionDef) and node.name in NAMES:
        selected.append(node)
    elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in NAMES for t in node.targets):
        selected.append(node)
    elif isinstance(node, ast.ClassDef) and node.name == "MainWindow":
        node = copy.deepcopy(node)
        node.bases = []
        node.decorator_list = []
        node.body = [m for m in node.body if isinstance(m, ast.FunctionDef) and m.name in METHODS]
        selected.append(node)
namespace = dict(copy=copy, ipaddress=ipaddress, json=json, logger=logging.getLogger("test"))
exec(compile(ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[])), str(SOURCE), "exec"), namespace)
app = SimpleNamespace(**namespace)
HR = app.OSC_INPUT_HR_PATH
PREFIX = app.OUTPUT_PREFIX


class Client:
    def __init__(self): self.messages = []
    def send_message(self, path, value): self.messages.append((path, value))


class RoutingTests(unittest.TestCase):
    def setUp(self): self.cfg = copy.deepcopy(app.DEFAULT_CONFIG)

    def test_default_profiles(self):
        for mode in app.SOURCE_NAMES:
            self.assertEqual(app.bpm_messages(self.cfg, mode, 89), [(PREFIX + "hr/heart_rate", 89)])
        self.assertTrue(self.cfg["zero_on_disconnect"])
        self.assertTrue(self.cfg["osc_input_relay"])
        self.assertEqual(app.relay_routes(self.cfg), {path: path for path in app.relay_inputs(self.cfg)})
        self.assertEqual(self.cfg["discord_application_id"], "1582539659949383883")

    def test_per_source_renaming_and_digits(self):
        profile = self.cfg["osc_output_profiles"]["polar"]
        profile["bpm"]["name"] = "Custom/BPM"
        profile["hundreds"].update(name="H", enabled=True)
        profile["ones"].update(name=PREFIX + "O", enabled=True)
        self.assertEqual(dict(app.bpm_messages(self.cfg, "polar", 127)), {PREFIX + "Custom/BPM": 127, PREFIX + "H": 1, PREFIX + "O": 7})
        self.assertEqual(app.bpm_messages(self.cfg, "pulsoid", 127), [(PREFIX + "hr/heart_rate", 127)])
        self.assertEqual(app.bpm_messages(self.cfg, "osc_input", 127), [(PREFIX + "hr/heart_rate", 127)])
        self.assertEqual(app.default_output_profile()["bpm"]["name"], "hr/heart_rate")

    def test_disable_all(self):
        self.cfg["osc_output_profiles"]["polar"]["bpm"]["enabled"] = False
        self.assertEqual(app.bpm_messages(self.cfg, "polar", 80), [])
        self.assertEqual(app.reset_messages(self.cfg, "polar"), [])

    def test_relay_mappings(self):
        self.cfg["osc_relay_mappings"] = {HR: {"name": "CustomHR", "enabled": True},
            app.OSC_INPUT_EXTRA_PATHS[0]: {"name": "Beat", "enabled": False}}
        routes = app.relay_routes(self.cfg)
        self.assertEqual(routes[HR], PREFIX + "CustomHR")
        self.assertNotIn(app.OSC_INPUT_EXTRA_PATHS[0], routes)
        self.assertEqual(dict(app.reset_messages(self.cfg, "osc_input")), {PREFIX + "hr/heart_rate": 0, PREFIX + "CustomHR": 0})
        self.cfg["osc_input_relay"] = False
        self.assertEqual(app.relay_routes(self.cfg), {})
        self.assertEqual(app.reset_messages(self.cfg, "osc_input"), [(PREFIX + "hr/heart_rate", 0)])

    def test_duplicate_same_hr_route(self):
        self.cfg["osc_relay_mappings"] = {HR: {"name": "hr/heart_rate", "enabled": True}}
        app.validate_output_config(self.cfg)
        self.assertEqual(app.reset_messages(self.cfg, "osc_input"), [(PREFIX + "hr/heart_rate", 0)])

    def test_collisions_rejected(self):
        profile = self.cfg["osc_output_profiles"]["polar"]
        profile["ones"].update(name=PREFIX + "hr/heart_rate", enabled=True)
        with self.assertRaises(ValueError): app.validate_output_config(self.cfg)
        profile["ones"]["enabled"] = False
        self.cfg["osc_relay_mappings"] = {app.OSC_INPUT_CONNECTED_PATH: {"name": "hr/heart_rate", "enabled": True}}
        with self.assertRaises(ValueError): app.validate_output_config(self.cfg)
        self.cfg["osc_relay_mappings"] = {HR: {"name": "X", "enabled": True}, app.OSC_INPUT_CONNECTED_PATH: {"name": "X", "enabled": True}}
        with self.assertRaises(ValueError): app.validate_output_config(self.cfg)

    def test_invalid_paths_and_loop(self):
        for bad in ("", "hr/*", "hr/abc def", "/input/Jump", PREFIX):
            with self.subTest(bad=bad), self.assertRaises(ValueError): app.output_address(bad)
        with self.assertRaises(ValueError): app.validate_osc_input_config(dict(self.cfg, osc_input_port=9000))
        with self.assertRaises(ValueError): app.validate_osc_input_config(dict(self.cfg, osc_input_connected_path=HR))
        app.validate_osc_input_config(self.cfg)

    def test_config_round_trip(self):
        with tempfile.TemporaryDirectory() as root:
            namespace["APP_CONFIG_DIR"] = Path(root)
            namespace["CONFIG_FILE"] = Path(root) / "config.json"
            # Function globals are namespace itself (SimpleNamespace is only for access).
            cfg = app.load_config()
            cfg["osc_output_profiles"]["pulsoid"]["bpm"]["name"] = "Test"
            cfg["osc_relay_mappings"][HR] = {"name": "Forwarded", "enabled": True}
            cfg["zero_on_disconnect"] = False
            app.save_config(cfg)
            loaded = app.load_config()
            self.assertEqual(app.enabled_outputs(loaded, "pulsoid")["bpm"], PREFIX + "Test")
            self.assertEqual(app.relay_routes(loaded)[HR], PREFIX + "Forwarded")
            self.assertFalse(loaded["zero_on_disconnect"])
            self.assertEqual(app.default_output_profile()["bpm"]["name"], "hr/heart_rate")

    def test_reset_every_source_and_destination(self):
        for mode in app.SOURCE_NAMES:
            with self.subTest(mode=mode):
                window = app.MainWindow()
                window.cfg = copy.deepcopy(self.cfg)
                window.current_source = mode
                window.cfg["osc_output_profiles"][mode]["bpm"]["name"] = "ResetBPM"
                window.cfg["osc_output_profiles"][mode]["ones"].update(name="ResetOnes", enabled=True)
                window.osc_clients = [Client(), Client()]
                window._output_dirty = False
                window._reset_osc_output()
                self.assertEqual(window.osc_clients[0].messages, [])
                window.send_heart_rate_osc(89)
                window._reset_osc_output()
                expected = [(PREFIX + "ResetBPM", 89), (PREFIX + "ResetOnes", 9),
                            (PREFIX + "ResetBPM", 0), (PREFIX + "ResetOnes", 0)]
                if mode == "osc_input": expected.append((HR, 0))
                for client in window.osc_clients: self.assertEqual(client.messages, expected)
                window._reset_osc_output()
                self.assertEqual(window.osc_clients[0].messages, expected)

    def test_reset_opt_out_and_graph_history(self):
        window = app.MainWindow()
        window.cfg = dict(self.cfg, zero_on_disconnect=False)
        window.current_source = "polar"
        window.osc_clients = [Client()]
        window._output_dirty = False
        window.last_hr_time, window.last_hr_value = 10, 80
        window.y_data = [78, 80]
        window.hr_label = SimpleNamespace(setText=lambda _: None)
        window.discord_worker = None
        window._refresh_tray_state = lambda: None
        window.send_heart_rate_osc(80)
        window._clear_live_heart_rate()
        self.assertEqual(window.osc_clients[0].messages, [(PREFIX + "hr/heart_rate", 80)])
        self.assertIsNone(window.last_hr_value)
        self.assertEqual(window.y_data, [78, 80])

    def test_settings_effective_routes(self):
        window = app.MainWindow()
        window.cfg = dict(self.cfg, source="osc_input")
        other = copy.deepcopy(window.cfg)
        other["osc_relay_mappings"][HR] = {"name": HR, "enabled": True}
        self.assertFalse(window._source_settings_changed(other))
        other["osc_relay_mappings"][HR]["name"] = "Renamed"
        self.assertTrue(window._source_settings_changed(other))


if __name__ == "__main__":
    unittest.main(verbosity=2)
