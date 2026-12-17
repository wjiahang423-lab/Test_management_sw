"""Offline checks for configurable measurement rows and Wafflemaker previews."""
import base64
import inspect
import re
import stat
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from urllib.parse import parse_qs, urlsplit

from PyQt5.QtCore import QTimer
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialog, QDialogButtonBox, QWidget

from app.core.context import RuntimeContext
from app.core.engine import EngineWorker
from app.core.plan_model import TestPlan as Plan
from app.core.report import ReportBuilder
from app.core.script_loader import load_function
from app.core.variable_manager import VariableManager
from app.ui.case_form import CaseEditorDialog
from app.ui.pop_dialog import PopDialog, _CameraImage, _PointCloudPlot
from scripts.chassis import wafflemaker_chassis_test as chassis


PLAN_PATH = Path(__file__).resolve().parents[1] / "data" / "plans" / "高配底盘测试.plan"


class ChassisReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QApplication.instance() or QApplication(["chassis-test", "-platform", "offscreen"])

    def setUp(self):
        self.plan = Plan.load(str(PLAN_PATH))
        self.cases = {case.case_no: case for _, _, _, case in self.plan.flatten_cases()}
        variables = VariableManager()
        variables.load_dict(self.plan.variables)
        self.context = RuntimeContext()
        self.engine = EngineWorker(self.plan, self.context, variables, None)

    def test_plan_parameters_match_functions(self):
        for case in self.cases.values():
            if case.type == "measurement":
                cfg = case.config
                function = load_function(cfg["script"], cfg["function"])
                inspect.signature(function).bind(**self.engine._build_args(cfg["params"]))
                if cfg["function"] == "check_sonar_distance":
                    self.assertEqual([r["item"] for r in cfg["returns"]], ["range_m"])
                else:
                    self.assertGreater(len(cfg["returns"]), 1)
                self.assertNotIn("passed", [r["item"] for r in cfg["returns"]])

    def test_all_document_rows_have_independent_returns_and_references(self):
        source = PLAN_PATH.parents[2] / "GPchassis.md"
        document = {}
        for line in source.read_text(encoding="utf-8").splitlines():
            parts = line.split("|")
            if len(parts) > 6 and parts[1].isdigit():
                document[int(parts[1])] = parts[5].strip()
        mapped = {}
        for case in self.cases.values():
            returns = case.config.get("returns", [])
            self.assertEqual(len({row["item"] for row in returns}), len(returns))
            for row in returns:
                match = re.match(r"^(\d+) · .+ / .+ / .+$", row.get("label", ""))
                if not match:
                    continue
                number = int(match[1])
                self.assertNotIn(number, mapped)
                mapped[number] = row["reference"]
                self.assertIn("threshold", row)
        self.assertEqual(set(mapped), set(range(1, 95)))
        self.assertEqual(mapped, document)

    def test_threshold_can_flip_mode_result_and_report_rows(self):
        case = self.cases["1000103"]
        measured = {"drive_mode": "auto", "limits_valid": True, "available": True, "mode_available": True,
                    "limits": {"hal_cmd_timeout_ms": 500, "freshness_ms": 300,
                               "max_linear_velocity_mps": 1.5, "max_angular_velocity_radps": 6.341,
                               "max_wheel_velocity_mps": 1.5, "track_width_m": 0.4731},
                    "message": "<state>"}
        mode = next(r for r in case.config["returns"] if r["item"] == "drive_mode")
        mode.update(judge="等于", threshold="manual")
        passed, detail = self.engine._judge_measurement(case.config, measured)
        self.assertFalse(passed)
        rows = self.engine._last_measurement_rows
        self.assertEqual([r["name"] for r in rows if r["passed"] is False], ["drive_mode"])
        report = ReportBuilder(self.plan, self.context, [{
            "type": "measurement", "name": case.name, "state": "FAIL", "passed": False,
            "detail": detail, "measurements": rows, "measurement_message": self.engine._last_measurement_message,
        }]).build_html()
        self.assertIn("<th>测量项</th><th>实际值</th><th>判定条件</th><th>阈值</th>", report)
        self.assertIn(f"<td>{mode['label']}</td><td>auto</td><td>等于</td><td>manual</td>", report)
        self.assertIn("文档参考（不参与判定）", report)
        self.assertIn("&lt;state&gt;", report)
        self.assertNotIn("返回值：", report)
        mode["threshold"] = "auto"
        self.assertTrue(self.engine._judge_measurement(case.config, measured)[0])

    def test_missing_actual_never_passes_a_configured_judge(self):
        cfg = {"returns": [{"item": "value", "judge": "不等于", "threshold": "0"}]}
        self.assertFalse(self.engine._judge_measurement(cfg, {})[0])
        self.assertIsNone(self.engine._last_measurement_rows[0]["value"])

    def test_camera_confirmation_releases_only_its_own_acquisition(self):
        case = self.cases["1000801"]
        self.assertNotIn("preview_url", case.config)
        case.config["preview_url"] = "http://${wafflemaker_ip}:${wafflemaker_port}/"  # 兼容旧计划
        self.engine._logger = Mock()
        for existing in (False, True):
            for accepted in (False, True):
                with self.subTest(existing=existing, accepted=accepted):
                    events = []

                    def request(ip, port, path, method="GET", payload=None, **kwargs):
                        self.assertEqual((ip, port), ("192.168.88.40", 12346))
                        if path == "/api/state":
                            return {"acquisition": {"enabled": existing}}
                        events.append((path, payload["enabled"]))
                        if path == "/api/camera":
                            self.assertEqual(payload, {"enabled": True, "idle_confirmed": True,
                                                       "lease": "preview-lease", "device": chassis.FRONT_CAMERA_DEVICE})
                            return {}
                        self.assertEqual(path, "/api/acquisition")
                        if payload["enabled"]:
                            return {"lease": "preview-lease"}
                        self.assertEqual(payload["lease"], "preview-lease")
                        return {}

                    def confirm(config, preview):
                        self.assertNotIn("preview_url", config)
                        self.assertEqual(preview[0], "camera")
                        events.append("confirm")
                        return accepted

                    with (patch.object(chassis, "_request", side_effect=request),
                          patch("app.core.engine.load_function", return_value=chassis.camera_preview_session),
                          patch.object(self.engine, "_request_pop", side_effect=confirm)):
                        passed, detail = self.engine._handle_pop(case)
                    self.assertIs(passed, accepted)
                    self.assertEqual(events, ["confirm"] if existing else [
                        ("/api/acquisition", True), ("/api/camera", True), "confirm", ("/api/acquisition", False)])
                    self.assertEqual(detail, "操作员选择：" + ("画面正常" if accepted else "画面异常或未确认"))

    def test_camera_reads_separate_rgb_and_depth_frames(self):
        device = chassis.FRONT_CAMERA_DEVICE
        channels = [{"sensor": "camera", "kind": kind, "supported": True, "vid": 34952,
                     "pid": pid, "instance_id": 0, "stream_id": 40}
                    for kind, pid in (("rgb", 4353), ("depth", 4352))]
        active = {"runtime": {"devices": [{"name": device, "enabled": True, "channels": channels}]},
                  "acquisition": {"enabled": True, "camera_device": device, "generation": "g1"},
                  "telemetry": {"state": "RUNNING", "sensors": channels}}
        pixels = {"rgb": bytes([11, 22, 33]) * 2, "depth": bytes([44, 55, 66]) * 2}

        def request(ip, port, path, **kwargs):
            if path == "/api/state":
                return active
            query = parse_qs(urlsplit(path).query)
            self.assertEqual(urlsplit(path).path, "/api/camera-frame")
            self.assertEqual(query["generation"], ["g1"])
            self.assertEqual(query["stream"], ["40"])
            kind = "rgb" if query["pid"] == ["4353"] else "depth"
            if "since" in query:
                self.assertEqual(query["since"], [kind + "-1"])
                return {"unchanged": True}
            return {"frame_id": kind + "-1", "values": {"kind": kind, "sequence": "11",
                    "preview_width": 1, "preview_height": 2, "preview_rgb": base64.b64encode(pixels[kind]).decode()}}

        with patch.object(chassis, "_request", side_effect=request):
            with chassis.camera_preview_session() as (kind, read_preview):
                self.assertEqual(kind, "camera")
                frames, message = read_preview()
                self.assertEqual(message, "")
                for key in ("rgb", "depth"):
                    self.assertEqual(frames["camera_" + key][1:], ("11", 1, 2, pixels[key]))
                self.assertEqual(read_preview(), (frames, ""))
        self.assertIsNone(chassis._decode_camera_preview({
            "preview_width": 2, "preview_height": 1, "preview_rgb": "????????"}))

    def test_camera_dialog_stops_preview_on_all_exit_paths(self):
        case = self.cases["1000801"]
        for action in ("_on_true", "_on_false", "close"):
            with self.subTest(action=action):
                frames = {}
                dialog = PopDialog({**case.config, "camera_snapshot": lambda: (time.monotonic(), frames, "")})
                dialog.show()
                self.assertFalse(dialog.btn_true.isEnabled())
                now = time.monotonic()
                frames["camera_rgb"] = (now, "1", 1, 1, b"\x11\x22\x33")
                frames["camera_depth"] = (now - 4, "2", 1, 1, b"\x44\x55\x66")
                dialog._preview_timer.timeout.emit()
                self.assertFalse(dialog.btn_true.isEnabled())
                frames["camera_depth"] = (now, "3", 1, 1, b"\x44\x55\x66")
                dialog._preview_timer.timeout.emit()
                self.assertTrue(dialog.btn_true.isEnabled())
                self.assertEqual([view.image.pixelColor(0, 0).name() for view in dialog.findChildren(_CameraImage)],
                                 ["#112233", "#445566"])
                getattr(dialog, action)()
                self.assertFalse(dialog._preview_timer.isActive())
                self.assertFalse(dialog.isVisible())
                dialog.deleteLater()

    def test_interactive_preview_is_opt_in_and_restores_last_page(self):
        from app.ui import pop_dialog as pop_module

        class FakeSignal:
            def __init__(self):
                self.callbacks = []

            def connect(self, callback):
                self.callbacks.append(callback)

            def disconnect(self, callback):
                self.callbacks.remove(callback)

            def emit(self, *args):
                for callback in tuple(self.callbacks):
                    callback(*args)

        class FakeView(QWidget):
            def __init__(self, parent=None):
                super().__init__(parent)
                self.loadStarted = FakeSignal()
                self.loadFinished = FakeSignal()
                self.loaded_url = None
                self.load_count = 0
                self._page = FakePage(None, self)

            def page(self):
                return self._page

            def setContextMenuPolicy(self, policy):
                self.context_menu_policy = policy

            def setPage(self, page):
                self._page = page

            def load(self, url):
                self.loaded_url = url
                self.load_count += 1

        class FakeProfile:
            def __init__(self, parent=None):
                self.interceptor = None

            def setUrlRequestInterceptor(self, interceptor):
                self.interceptor = interceptor

        class FakePage:
            def __init__(self, profile, parent=None):
                self.profile = profile
                self.scripts = []

            def runJavaScript(self, script, callback=None):
                self.scripts.append(script)
                if callback is not None:
                    callback(1)

        class FakeInterceptor:
            def __init__(self, profile):
                self.profile = profile

        def setup(interactive):
            config = {
                "title": "preview",
                "content": "第一行提示\n第二行不应换行",
                "preview_url": "http://127.0.0.1:12346/",
            }
            if interactive:
                config["allow_web_interaction"] = True
            return PopDialog(config)

        with (patch.dict(pop_module._INTERACTIVE_PREVIEW_CACHE, {}, clear=True),
              patch.object(pop_module, "QWebEngineView", FakeView),
              patch.object(pop_module, "QWebEngineProfile", FakeProfile),
              patch.object(pop_module, "QWebEnginePage", FakePage),
              patch.object(pop_module, "_ReadOnlyPreview", FakeInterceptor, create=True)):
            read_only = setup(False)
            interactive = setup(True)
            initial_view = interactive._preview
            initial_view.loadFinished.emit(True)
            interactive.done(QDialog.Accepted)
            restored = setup(True)

        self.addCleanup(read_only.deleteLater)
        self.addCleanup(interactive.deleteLater)
        self.addCleanup(restored.deleteLater)
        self.assertIsInstance(read_only._preview_interceptor, FakeInterceptor)
        self.assertIsNotNone(read_only._preview_profile.interceptor)
        self.assertIsNone(interactive._preview_interceptor)
        self.assertIsNone(interactive._preview_profile)
        self.assertTrue(read_only._content_label.wordWrap())
        self.assertFalse(interactive._content_label.wordWrap())
        self.assertEqual(interactive._content_label.text(), "第一行提示 第二行不应换行")
        self.assertIs(restored._preview, initial_view)
        self.assertEqual(initial_view.load_count, 1)
        self.assertEqual(len(initial_view.page().scripts), 1)
        self.assertIn("nav-control", initial_view.page().scripts[0])
        self.assertIn("page-control", initial_view.page().scripts[0])

    def test_front_cloud_confirmation_draws_live_coordinates_and_releases_acquisition(self):
        case = self.cases["1000303"]
        self.assertNotIn("preview_url", case.config)
        self.engine._logger = Mock()
        device = "robosense_lidar_sensor_front"
        channel = {"sensor": "point_cloud", "vid": 34952, "pid": 4099, "instance_id": 0, "supported": True}
        state = {"runtime": {"devices": [{"name": device, "channels": [channel]}]},
                 "acquisition": {"enabled": True, "device": device, "generation": "g1"},
                 "telemetry": {"sensors": [{**channel, "stream_id": 42}]}}
        calls = []
        observed = {}

        def request(ip, port, path, method="GET", payload=None, **kwargs):
            calls.append((path, payload))
            if path == "/api/state":
                return state if any(p == "/api/point-cloud" for p, _ in calls) else {}
            if path == "/api/acquisition":
                return {"lease": "cloud-lease"} if payload["enabled"] else {}
            if path == "/api/point-cloud":
                return {}
            return {"frame_id": "lf-1", "values": {"points_count": 3,
                    "xyz": [[1, 2, 9], [-3, 4, 0], [float("nan"), 2, 0]]}}

        def open_dialog(config):
            dialog = PopDialog(config)
            observed["url"] = config.get("preview_url")
            plot = dialog.findChild(_PointCloudPlot)
            timer = QTimer(dialog)

            def accept_frame():
                if plot and dialog.btn_true.isEnabled():
                    observed["points"] = plot.points
                    observed["rendered"] = not plot.grab().isNull()
                    dialog.btn_true.click()

            timer.timeout.connect(accept_frame)
            timer.start(25)
            watchdog = QTimer(dialog)
            watchdog.setSingleShot(True)
            watchdog.timeout.connect(dialog.reject)
            watchdog.start(3000)
            self.engine.pop_result = dialog.exec_() == QDialog.Accepted
            observed["polling_stopped"] = dialog._preview_timer is not None and not dialog._preview_timer.isActive()
            self.engine.pop_requested.set()
            dialog.deleteLater()

        self.engine.sig_request_pop.connect(open_dialog)
        try:
            with (ThreadPoolExecutor(max_workers=1) as pool,
                  patch.object(chassis, "_request", side_effect=request),
                  patch("app.core.engine.load_function", return_value=chassis.point_cloud_preview_session)):
                future = pool.submit(self.engine._handle_pop, case)
                for _ in range(100):
                    if future.done():
                        break
                    QTest.qWait(10)
                if not future.done():
                    self.engine.stop_flag.set()
                result = future.result(timeout=1)
        finally:
            self.engine.sig_request_pop.disconnect(open_dialog)

        self.assertEqual(result, (True, "操作员选择：点云正常"))
        self.assertEqual(observed, {"url": None, "points": ((1, 2), (-3, 4)),
                                    "rendered": True, "polling_stopped": True})
        query = next(p for p, _ in calls if p.startswith("/api/cloud-frame?"))
        self.assertEqual(parse_qs(urlsplit(query).query)["stream"], ["42"])
        self.assertEqual(calls[-1], ("/api/acquisition", {"enabled": False, "lease": "cloud-lease"}))

    def test_board_files_are_checked_and_judged_separately(self):
        case = self.cases["1000104"]
        args = self.engine._build_args(case.config["params"])
        args["ssh_user"] = "inspection"
        regular = SimpleNamespace(st_mode=stat.S_IFREG | 0o644)
        for remote_value, expected, message in (
            (regular, True, "两个板端文件均存在"),
            (FileNotFoundError(), False, "不存在"),
            (SimpleNamespace(st_mode=stat.S_IFDIR), False, "不是普通文件"),
            (PermissionError("denied"), None, "无法检查"),
        ):
            with self.subTest(expected=expected, message=message), patch("paramiko.SSHClient") as factory:
                client = factory.return_value.__enter__.return_value
                sftp = client.open_sftp.return_value.__enter__.return_value
                sftp.stat.side_effect = [regular, remote_value]
                measured = chassis.check_required_files(**args)
                client.load_system_host_keys.assert_called_once_with()
                self.assertEqual(client.connect.call_args.kwargs["hostname"], args["ip"])
                self.assertEqual(client.connect.call_args.kwargs["username"], args["ssh_user"])
                self.assertEqual(sftp.stat.call_args_list, [
                    call("/etc/default/bt-navigation-manager"), call("/etc/default/lightning")])
                self.assertIs(measured["bt_navigation_manager_exists"], True)
                self.assertIs(measured["lightning_exists"], expected)
                self.assertIn(message, measured["message"])
                passed, _ = self.engine._judge_measurement(case.config, measured)
                self.assertIs(passed, expected is True)
                rows = self.engine._last_measurement_rows
                self.assertEqual([(r["label"], r["passed"]) for r in rows], [
                    ("/etc/default/bt-navigation-manager", True),
                    ("/etc/default/lightning", expected is True)])

    def test_unconfigured_or_unreachable_ssh_does_not_report_files_missing(self):
        case = self.cases["1000104"]
        args = self.engine._build_args(case.config["params"])
        with patch("paramiko.SSHClient") as factory:
            no_config = chassis.check_required_files(**dict(args, ssh_user=""))
            factory.assert_not_called()
            client = factory.return_value.__enter__.return_value
            client.connect.side_effect = OSError("offline")
            offline = chassis.check_required_files(**args)
        self.assertIn("未配置板端 SSH 用户名", no_config["message"])
        self.assertIn("无法通过 SSH/SFTP", offline["message"])
        for measured in (no_config, offline):
            self.assertIsNone(measured["bt_navigation_manager_exists"])
            self.assertIsNone(measured["lightning_exists"])
            self.assertFalse(self.engine._judge_measurement(case.config, measured)[0])

    def test_board_files_ask_for_password_after_ssh_authentication_fails(self):
        from paramiko import SSHException

        case = self.cases["1000104"]
        case.config.pop("password_prompt", None)  # 复现工位仍在用旧计划的情况
        self.engine._logger = Mock()
        password = "password-entered-in-dialog"

        def enter_password(config):
            self.assertEqual(config["title"], "板端 SSH 密码")
            dialog = PopDialog(config)
            self.addCleanup(dialog.deleteLater)
            edit = dialog._password_edit
            self.assertEqual(edit.echoMode(), edit.Password)
            self.assertFalse(dialog.btn_true.isEnabled())
            edit.setText(password)
            dialog.btn_true.click()
            self.assertEqual(edit.text(), "")
            return dialog.result() == QDialog.Accepted

        with (ThreadPoolExecutor(max_workers=1) as pool,
              patch("paramiko.SSHClient") as factory,
              patch.dict(chassis.os.environ, {"CHASSIS_SSH_PASSWORD": ""}),
              patch.object(self.engine, "_request_pop", side_effect=enter_password) as prompt):
            self.engine._pool = pool
            client = factory.return_value.__enter__.return_value
            client.connect.side_effect = [SSHException("No authentication methods available"), None]
            sftp = client.open_sftp.return_value.__enter__.return_value
            sftp.stat.return_value = SimpleNamespace(st_mode=stat.S_IFREG | 0o644)
            passed, detail = self.engine._handle_measurement(case)
            self.assertTrue(passed, detail)
            prompt.assert_called_once()
            first, retry = (attempt.kwargs for attempt in client.connect.call_args_list)
            self.assertIsNone(first["password"])
            self.assertEqual(retry["password"], password)
            self.assertFalse(retry["look_for_keys"])
            self.assertNotIn(password, repr(self.engine._logger.mock_calls))
            self.assertNotIn(password, detail)

            client.connect.reset_mock(side_effect=True)
            client.connect.side_effect = SSHException("No authentication methods available")
            prompt.side_effect = None
            prompt.return_value = False
            sftp.stat.reset_mock()
            passed, detail = self.engine._handle_measurement(case)
            self.assertFalse(passed, detail)
            self.assertIn("操作员取消输入密码", detail)
            client.connect.assert_called_once()
            sftp.stat.assert_not_called()

    def test_editor_saves_threshold_without_losing_report_metadata(self):
        case = self.cases["1000103"]
        editor = CaseEditorDialog(self.engine.variables, case=case)
        self.addCleanup(editor.close)
        table = editor.forms["measurement"].widget.tableWidget_returns
        original = case.config["returns"]
        row = next(i for i, entry in enumerate(original) if entry["item"] == "drive_mode")
        self.assertEqual(table.item(row, 0).text(), "drive_mode")
        self.assertIn(original[row]["label"], table.item(row, 0).toolTip())
        table.cellWidget(row, 3).setCurrentText("等于")
        table.item(row, 4).setText("manual")
        editor._buttons.button(QDialogButtonBox.Save).click()
        self.assertEqual(editor.result(), QDialog.Accepted)
        case.config = editor.get_result()["config"]

        with TemporaryDirectory() as directory:
            saved_path = self.plan.save(str(Path(directory) / "roundtrip.plan"))
            reloaded = Plan.load(saved_path)
        restored = next(c for _, _, _, c in reloaded.flatten_cases() if c.case_no == case.case_no)
        saved_rows = restored.config["returns"]
        self.assertEqual(saved_rows, [
            dict(entry, judge="等于", threshold="manual") if i == row else entry
            for i, entry in enumerate(original)
        ])
        self.engine._judge_measurement(restored.config, {"drive_mode": "auto"})
        report_row = self.engine._last_measurement_rows[row]
        self.assertIs(report_row["passed"], False)
        self.assertEqual(report_row["label"], original[row]["label"])
        self.assertEqual(report_row["reference"], original[row]["reference"])

    def test_telemetry_summary_is_reported_and_judged(self):
        case = self.cases["1000201"]
        devices = {}
        samples = {}
        for i, (key, (device, sensor, instance, kind)) in enumerate(chassis._STREAMS.items()):
            channel = {"vid": 34952, "pid": i, "instance_id": instance,
                       "sensor": sensor, "kind": kind, "supported": True}
            devices.setdefault(device, {"name": device, "enabled": True, "channels": []})["channels"].append(channel)
            samples[key] = {**channel, "values": {}}
        samples["camera_rgb"]["values"] = {"width": 640, "height": 360, "invalid_pixels": 0}
        samples["camera_depth"]["values"] = {"width": 640, "height": 360, "invalid_pixels": 191908,
                                              "all_zero": False, "pixel_format": "Y16", "bytes_per_pixel": 2}
        samples["sonar_3"]["values"] = {"range": 0.086}
        for front_imu_ok, summary in ((False, "有效数据流 8 / 9"), (True, "有效数据流 9 / 9")):
            with self.subTest(front_imu_ok=front_imu_ok):
                samples["front_imu"]["stale"] = not front_imu_ok
                # Wafflemaker may still list a rear device in its configuration, but it is not installed.
                state = {"acquisition": {"state": "RUNNING"}, "runtime": {"devices": list(devices.values())},
                         "telemetry": {"state": "RUNNING", "sensors": [
                             sample for key, sample in samples.items() if key != "rear_imu"]}}
                args = self.engine._build_args(case.config["params"])
                self.assertIs(args["include_rear_lidar"], False)
                clock = iter([0, args["wait_s"] + 1])
                with (patch.object(chassis, "_acquisition", return_value=nullcontext()),
                      patch.object(chassis, "_state", return_value=state),
                      patch.object(chassis, "time", SimpleNamespace(monotonic=lambda: next(clock)))):
                    measured = chassis.check_telemetry(**args)
                self.assertEqual(measured["message"], summary)
                self.assertEqual(measured["values"]["camera_depth"]["valid_pixels"], 38492)
                self.assertEqual(measured["values"]["sonar_3"]["range"], 0.086)
                self.assertNotIn("rear_imu", measured)
                self.assertEqual("front_imu" in measured["values"], front_imu_ok)
                passed, _ = self.engine._judge_measurement(case.config, measured)
                self.assertEqual(passed, front_imu_ok)
                rows = self.engine._last_measurement_rows
                row = next(r for r in rows if r["name"] == "message")
                self.assertEqual(row["passed"], front_imu_ok)
                self.assertEqual({r["name"] for r in rows if r["passed"] is False},
                                 set() if front_imu_ok else {"message", "front_imu"})
                report = ReportBuilder(self.plan, self.context, [{
                    "type": "measurement", "measurements": rows, "passed": passed,
                }]).build_html()
                self.assertIn(f"<td>message</td><td>{summary}</td><td>等于</td><td>有效数据流 9 / 9</td>", report)

    def test_sonar_measures_only_the_confirmed_channel(self):
        channels = [{"sensor": "range", "vid": 8888, "pid": 1001,
                     "instance_id": i, "supported": True} for i in range(4)]
        distances = [0.08, 0.15, 0.12, 0.06]
        state = {"runtime": {"devices": [{"name": "sonar_sensor", "enabled": True, "channels": channels}]},
                 "telemetry": {"state": "RUNNING", "sensors": [
                     {**channel, "values": {"range": distance}}
                     for channel, distance in zip(channels, distances)]}}
        self.engine._logger = Mock()
        with ThreadPoolExecutor(max_workers=1) as pool:
            self.engine._pool = pool
            for i, distance in enumerate(distances):
                with self.subTest(channel=i):
                    case = self.cases[f"10009{i + 1:02}"]
                    events = []

                    def confirm(config):
                        self.assertIn(f"range#{i}", config["content"])
                        self.assertIn("10 cm", config["content"])
                        events.append("confirmed")
                        return True

                    def read_state(*args, **kwargs):
                        first_read = events == ["confirmed"]
                        events.append("read")
                        if first_read:
                            telemetry = state["telemetry"]
                            sensors = list(telemetry["sensors"])
                            sensors[i] = {**sensors[i], "stale": True, "values": {"range": 0.10}}
                            return {**state, "telemetry": {**telemetry, "sensors": sensors}}
                        return state

                    with (patch("app.core.engine.load_function", return_value=chassis.check_sonar_distance),
                          patch.object(chassis, "_acquisition", return_value=nullcontext()),
                          patch.object(chassis, "time", SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None)),
                          patch.object(chassis, "_state", side_effect=read_state) as read,
                          patch.object(self.engine, "_request_pop", side_effect=confirm) as prompt):
                        self.assertEqual(self.engine._execute_case(case, i + 1, 0, i),
                                         "PASS" if 0.08 <= distance <= 0.12 else "FAIL")
                        row, = self.engine.results[-1]["measurements"]
                        self.assertEqual(row["value"], distance)
                        self.assertEqual(row["expected"], "0.08~0.12")
                        self.assertEqual(events, ["confirmed", "read", "read"])
                        prompt.side_effect = None
                        prompt.return_value = False
                        read.reset_mock()
                        self.assertEqual(self.engine._execute_case(case, i + 1, 0, i), "FAIL")
                        self.assertIn("操作员未确认", self.engine.results[-1]["detail"])
                        read.assert_not_called()

    def test_sonar_threshold_edit_preserves_confirmation(self):
        case = self.cases["1000901"]
        editor = CaseEditorDialog(self.engine.variables, case=case)
        self.addCleanup(editor.close)
        table = editor.forms["measurement"].widget.tableWidget_returns
        table.item(0, 4).setText("0.09~0.11")
        editor._buttons.button(QDialogButtonBox.Save).click()
        self.assertEqual(editor.result(), QDialog.Accepted)
        config = editor.get_result()["config"]
        self.assertEqual(config["confirmation"], case.config["confirmation"])
        self.assertFalse(self.engine._judge_measurement(config, {"range_m": 0.08})[0])
        self.assertTrue(self.engine._judge_measurement(config, {"range_m": 0.10})[0])

    def test_single_lidar_plan_does_not_judge_rear_service_or_cloud(self):
        case = self.cases["1000101"]
        devices = [{"name": name, "enabled": True, "service": {"ActiveState": "active"}}
                   for name in {stream[0] for stream in chassis._STREAMS.values()} | {"wheels"}]
        rear = next(device for device in devices if device["name"] == chassis.REAR_LIDAR_DEVICE)
        rear["service"]["ActiveState"] = "inactive"
        args = self.engine._build_args(case.config["params"])
        for scope, expected in ((devices, "6 / 7"), ([d for d in devices if d is not rear], "6 / 6")):
            with (self.subTest(summary=expected), patch.object(chassis, "_state", return_value={
                    "runtime": {"model": "luban", "devices": scope}})):
                measured = chassis.check_server(**args)
                self.assertEqual(measured["service_summary"], expected)
                self.assertEqual(measured["required_service_summary"], "6 / 6")
                self.assertTrue(self.engine._judge_measurement(case.config, measured)[0])
        self.assertTrue(self.cases["1000302"].skip)
        self.assertFalse(self.cases["1000301"].skip)

    def test_wafflemaker_interactive_plan_cases_open_device_control(self):
        service_plan = Plan.load(str(Path(__file__).resolve().parents[1] / "data" / "plans" /
                                      "商服底盘分装线检测.plan"))
        service_cases = {case.case_no: case for _, _, _, case in service_plan.flatten_cases()}
        expected_content = {
            "1430010": "里程计",
            "1430015": "里程计",
            "1445005": "遥控",
        }
        for case_no, content_hint in expected_content.items():
            case = service_cases[case_no]
            self.assertEqual(case.type, "pop")
            self.assertEqual(case.config["preview_url"],
                             "http://${wafflemaker_ip}:${wafflemaker_port}/")
            self.assertTrue(case.config["allow_web_interaction"])
            self.assertIn(content_hint, case.config["content"])
            self.assertNotIn("\n", case.config["content"])

        self.engine._logger = Mock()
        for case_no in expected_content:
            with patch.object(self.engine, "_request_pop", return_value=True) as request:
                passed, _ = self.engine._handle_pop(service_cases[case_no])
            self.assertTrue(passed)
            pop_config = request.call_args.args[0]
            self.assertTrue(pop_config["allow_web_interaction"])
            self.assertEqual(pop_config["preview_url"],
                             "http://192.168.88.40:12346/")

    def test_manual_navigation_is_missing_until_entered(self):
        case = self.cases["1000701"]
        values = self.engine._build_args(case.config["params"])
        blank = chassis.record_manual_observations(**values)
        self.assertEqual(blank["observations"], {})
        row = next(r for r in case.config["returns"] if r["item"] == "observations.current_map")
        row.update(judge="等于", threshold="100")
        self.assertFalse(self.engine._judge_measurement(case.config, blank)[0])
        measured = chassis.record_manual_observations({"current_map": "100"})
        self.assertTrue(self.engine._judge_measurement(case.config, measured)[0])

    def test_cloud_reads_live_stream_id_and_uses_worst_frame(self):
        device = "robosense_lidar_sensor_front"
        channel = {"sensor": "point_cloud", "vid": 34952, "pid": 4099, "instance_id": 0, "supported": True}
        runtime = {"devices": [{"name": device, "enabled": True, "channels": [channel]}]}
        active = {"runtime": runtime, "acquisition": {"enabled": True, "device": device, "generation": "new"},
                  "telemetry": {"state": "RUNNING", "sensors": [{**channel, "stream_id": 42, "stale": False}]}}
        ids = iter([("1", 20), ("1", 20), ("2", 30), ("2", 30)])
        calls = []
        t = [0.0]

        def request(ip, port, path, method="GET", payload=None, **kwargs):
            calls.append((path, method, payload))
            if path == "/api/state":
                return active if any(p == "/api/point-cloud" for p, _, _ in calls) else {
                    "runtime": runtime, "acquisition": {"enabled": False}}
            if path == "/api/acquisition":
                return {"lease": "test-lease"} if payload["enabled"] else {}
            if path == "/api/point-cloud":
                return {}
            q = parse_qs(urlsplit(path).query)
            self.assertEqual(q["stream"], ["42"])
            self.assertEqual(q["generation"], ["new"])
            frame_id, invalid = next(ids)
            return {"frame_id": frame_id, "values": {
                "points_count": 100, "valid_points": 100 - invalid, "invalid_points": invalid,
                "bounds_min": [-1, -2, -3], "bounds_max": [1, 2, 3],
            }}

        with (patch.object(chassis, "_request", side_effect=request),
              patch.object(chassis, "time", SimpleNamespace(monotonic=lambda: t[0],
                                                           sleep=lambda s: t.__setitem__(0, t[0] + s)))):
            measured = chassis.check_point_cloud(device, duration_s=1)
        self.assertEqual(calls[-1], ("/api/acquisition", "POST", {"enabled": False, "lease": "test-lease"}))
        self.assertEqual((measured["frames"], measured["valid_points"], measured["invalid_ratio"]), (2, 70, 0.3))
        self.assertEqual(measured["y_range_m"], [-2, 2])
        case = self.cases["1000301"]
        self.assertFalse(self.engine._judge_measurement(case.config, measured)[0])
        next(r for r in case.config["returns"] if r["item"] == "invalid_ratio")["threshold"] = "0~0.30"
        self.assertTrue(self.engine._judge_measurement(case.config, measured)[0])


if __name__ == "__main__":
    unittest.main()
