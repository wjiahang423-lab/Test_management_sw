"""Offline checks for the GSD600 column probe, panel, and motion interlocks."""
import struct
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch
from xml.etree import ElementTree

from PyQt5.QtWidgets import QApplication, QDialog, QLabel, QPushButton, QSpinBox

from app.core.context import RuntimeContext
from app.core.engine import EngineWorker
from app.core.plan_model import TestPlan
from app.core.variable_manager import VariableManager
from app.ui.pop_dialog import PopDialog
from scripts.chassis import ethercat_column_test as column


ROOT = Path(__file__).resolve().parents[1]
STATION = dict(commissioned=True, max_speed=100, limit_speed=20, raw_speed_per_rpm=1, up_sign=-1,
               upper_bit=3, upper_active_high=True, lower_bit=5, lower_active_high=False)


HALT = 0x010F
HALTED = 0x1427


class EthercatColumnTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication(["column-test", "-platform", "offscreen"])

    def setUp(self):
        self.now = 5.0
        clock = patch.object(column.time, "monotonic", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def feedback(self, session, status=HALTED, position=0, velocity=0, inputs=0x20, mode=3, error=0):
        control, target = getattr(session, "_sim_output", (0, 0))
        session._sim_output = session._next_output(self.now, status, position, velocity, mode, inputs, error,
                                                  sent_control=control, sent_target=target)
        return session._sim_output

    def settle(self, session, **feedback):
        for _ in range(3):
            self.now += 0.125
            self.feedback(session, **feedback)

    def enable_servo(self, session):
        self.assertEqual(self.feedback(session, status=0x60), (0, 0))
        self.assertFalse(session.jog("up", 20))
        self.assertTrue(session.enable_servo())
        self.assertEqual(self.feedback(session, status=0x60), (6, 0))
        self.assertEqual(self.feedback(session, status=0x21), (7, 0))
        self.assertEqual(self.feedback(session, status=0x23), (HALT, 0))
        self.assertFalse(session.jog("up", 20))
        self.assertEqual(self.feedback(session), (HALT, 0))
        self.settle(session)
        self.assertTrue(session.snapshot()["enabled"])

    def test_probe_accepts_ethercat_source_mac_marker(self):
        source_mac = bytes.fromhex("80 ca 52 ba 3f 48")
        bus = Mock()
        bus.getsockname.return_value = ("eno0", 0x88A4, 0, 1, source_mac)
        packet_socket = MagicMock()
        packet_socket.__enter__.return_value = bus

        def receive(_size):
            sent = bus.send.call_args.args[0]
            reply = bytearray(sent)
            reply[6] |= 0x02
            struct.pack_into("<HHHH", reply, 26, 1, 0, 0, wkc)
            bus.recvfrom.side_effect = TimeoutError
            return bytes(reply), ("eno0", 0x88A4, 1, 1, bytes(reply[6:12]))

        for wkc, message in ((1, "INIT"), (0, "WKC=0")):
            with self.subTest(wkc=wkc):
                bus.recvfrom.side_effect = receive
                with patch.object(column.socket, "socket", return_value=packet_socket):
                    result = column.probe_column_bus("eno0")
                self.assertEqual(result["responding_slaves"], wkc)
                self.assertIn(message, result["message"])

    def test_windows_probe_uses_pysoem_read_only_and_reports_one_slave(self):
        slave = Mock(state=1, man=column._IDENTITY[0], id=column._IDENTITY[1], rev=column._IDENTITY[2])
        master = Mock(slaves=[slave])
        master.config_init.return_value = 1
        pysoem = Mock(Master=Mock(return_value=master))
        with (patch.dict("sys.modules", pysoem=pysoem),
              patch.object(column.sys, "platform", "win32")):
            result = column.probe_column_bus(r"\Device\NPF_{TEST}")
        self.assertEqual(result["responding_slaves"], 1)
        self.assertIn("INIT", result["message"])
        self.assertNotIn("不一致", result["message"])
        master.open.assert_called_once_with(r"\Device\NPF_{TEST}")
        master.config_init.assert_called_once_with()
        master.config_map.assert_not_called()
        master.send_processdata.assert_not_called()
        master.close.assert_called_once_with()

    def test_windows_probe_reports_npcap_open_error_without_crashing(self):
        master = Mock()
        master.open.side_effect = ConnectionError("wpcap missing")
        pysoem = Mock(Master=Mock(return_value=master))
        with (patch.dict("sys.modules", pysoem=pysoem),
              patch.object(column.sys, "platform", "win32")):
            result = column.probe_column_bus(r"\Device\NPF_{MISSING}")
        self.assertEqual(result["responding_slaves"], None)
        self.assertIn("Npcap", result["message"])
        self.assertIn("配置EtherCAT网卡.bat", result["message"])
        master.close.assert_called_once_with()

    def test_pdo_layout_matches_esi(self):
        root = ElementTree.parse(ROOT / "lifting_column_documents" / "VMMORE_drive_GSD600_EtherCAT_v1.5.xml")
        device = root.find(".//Device")
        device_type = device.find("Type")
        identity = (root.findtext("Vendor/Id"), device_type.get("ProductCode"), device_type.get("RevisionNo"))
        self.assertEqual(tuple(int(value[2:], 16) for value in identity), column._IDENTITY)
        for tag, address, expected, layout in (("RxPdo", "#x1702", column._RX_MAP, column._RX),
                                                ("TxPdo", "#x1B04", column._TX_MAP, column._TX)):
            pdo = next(pdo for pdo in device.findall(tag) if pdo.findtext("Index") == address)
            mapping = tuple((int(entry.findtext("Index")[2:], 16) << 16)
                            | (int(entry.findtext("SubIndex")) << 8) | int(entry.findtext("BitLen"))
                            for entry in pdo.findall("Entry"))
            self.assertEqual(mapping, expected)
            self.assertEqual(layout.size * 8, sum(entry & 0xff for entry in mapping))

    def test_controller_unpack_tx_accepts_field_31_byte_layout(self):
        slave = Mock()
        slave.input = struct.pack(
            "<HihibHiiii", 0x1637, 840630, 0, 4000, 3, 0, 0, 0, 0, 0
        )
        slave.sdo_read.return_value = struct.pack("<I", 0x00080001)

        self.assertEqual(
            column._unpack_tx(slave),
            (0x1637, 840630, 0, 4000, 3, 0, 0, 0, 0x00080001, 0),
        )
        slave.sdo_read.assert_called_once_with(0x60FD, 0)

    def test_controller_cached_auxiliary_feedback_avoids_per_cycle_sdo(self):
        slave = Mock()
        slave.input = struct.pack(
            "<HihibHiiii", 0x1637, 840630, 0, 4000, 3, 0, 0, 0, 0, 0
        )

        self.assertEqual(
            column._unpack_tx(slave, auxiliary=(0x00080001, 0)),
            (0x1637, 840630, 0, 4000, 3, 0, 0, 0, 0x00080001, 0),
        )
        slave.sdo_read.assert_not_called()

    def test_manual_tool_unpack_tx_accepts_field_31_byte_layout(self):
        from tests import test_ethercat_manual as manual

        slave = Mock()
        slave.input = struct.pack(
            "<HihibHiiii", 0x1637, 840630, 0, 4000, 3, 0, 0, 0, 0, 0
        )
        slave.sdo_read.return_value = struct.pack("<I", 0x00080001)

        tx = manual._unpack_tx(slave)
        self.assertEqual(tx.input_size, 31)
        self.assertEqual((tx.status, tx.position, tx.velocity, tx.mode),
                         (0x1637, 840630, 4000, 3))
        self.assertEqual(manual._format_tx_digital_inputs(slave, tx), "0x00080001")

    def test_pdo_mismatch_reports_actual_assignment_and_expected_mapping(self):
        slave = Mock()
        actual = (0x60400010, 0x60FF0020)
        with patch.object(column, "_read_array", side_effect=[actual, (0x1702,)]):
            with self.assertRaises(RuntimeError) as raised:
                column._check_pdo_layout(slave, 0x1C12, 0x1702, column._RX_MAP)
        message = str(raised.exception)
        self.assertIn("0x1C12=[0x1702]", message)
        self.assertIn("0x1702=[0x60400010, 0x60FF0020]", message)
        self.assertIn("期望 0x1702=", message)
        self.assertIn("恢复默认映射前不会进入 OP 或使能", message)

    def test_jog_interlocks_and_limit_confirmation(self):
        session = column.ColumnSession("eno0", STATION, "upper")
        self.enable_servo(session)
        self.assertFalse(session.jog("up", 21))
        self.assertTrue(session.jog("up", 20))
        self.assertEqual(self.feedback(session), (15, -20))
        self.assertEqual(self.feedback(session, status=0x00a7, velocity=-15, inputs=0x28), (HALT, 0))
        self.assertFalse(session.snapshot()["can_confirm"])
        self.settle(session, status=HALTED | 0x80, inputs=0x28)
        self.assertTrue(session.snapshot()["can_confirm"])
        self.settle(session, status=8, inputs=0x28, error=0x1234)
        self.assertFalse(session.snapshot()["can_confirm"])
        self.assertFalse(session.jog("up", 20))

    def test_mounted_column_refuses_masked_limit_inputs_before_pdo(self):
        session = column.ColumnSession("eno0", STATION, "function")
        slave = Mock()
        slave.man, slave.id, slave.rev = column._IDENTITY
        slave.sdo_read.side_effect = [struct.pack("<H", 0x40), struct.pack("<H", 3)]
        master = Mock(slaves=[slave])
        master.config_init.return_value = 1
        with (patch.dict("sys.modules", pysoem=Mock(Master=Mock(return_value=master))),
              self.assertRaisesRegex(RuntimeError, "Pn603=0")):
            session._run_master()
        self.assertEqual(slave.sdo_read.call_args.args, (0x2003, 4))
        master.config_map.assert_not_called()
        master.send_processdata.assert_not_called()
        master.close.assert_called_once()

    def test_stop_release_motion_timeout_and_bad_direction(self):
        for action in ("release", "stale_button", "wrong_direction", "mode_mismatch"):
            with self.subTest(action=action):
                session = column.ColumnSession("eno0", STATION, "function")
                self.enable_servo(session)
                self.assertTrue(session.jog("down", 20))
                self.assertEqual(self.feedback(session), (15, 20))
                if action == "release":
                    session.stop_motion()
                if action == "stale_button":
                    self.now += 0.251
                velocity = 5
                position = -1 if action == "wrong_direction" else 0
                mode = 8 if action == "mode_mismatch" else 3
                self.assertEqual(self.feedback(session, position=position, velocity=velocity, mode=mode)[1], 0)
                self.assertFalse(session.snapshot()["moving_request"])

    def test_renewed_hold_continues_past_initial_two_seconds(self):
        session = column.ColumnSession("eno0", STATION, "function")
        self.enable_servo(session)
        self.assertTrue(session.jog("down", 20))
        started_at = self.now
        for step in range(1, 13):
            self.now += 0.2
            session.renew()
            self.assertTrue(session.snapshot()["moving_request"])
            self.assertEqual(self.feedback(session, position=step * 100)[1], 20)
        self.assertGreater(self.now - started_at, 2.0)
        self.assertTrue(session.snapshot()["moving_request"])
        self.assertEqual(session.snapshot()["jog_stop_reason"], "")

    def test_expired_hold_reports_reason_without_disabling_servo(self):
        session = column.ColumnSession("eno0", STATION, "function")
        self.enable_servo(session)
        self.assertTrue(session.jog("down", 20))
        self.assertEqual(self.feedback(session), (15, 20))
        self.now += column._JOG_HEARTBEAT_S + 0.001
        self.assertEqual(self.feedback(session)[1], 0)
        state = session.snapshot()
        self.assertFalse(state["moving_request"])
        self.assertTrue(state["enabled"])
        self.assertIn("未续期", state["jog_stop_reason"])

        dialog = PopDialog({"column_snapshot": lambda: (self.now, session)})
        self.addCleanup(dialog.deleteLater)
        dialog._preview_timer.timeout.emit()
        feedback = next(label.text() for label in dialog.findChildren(QLabel)
                        if "状态字" in label.text())
        self.assertIn("点动终止原因：按住保持信号超过 250 ms 未续期", feedback)

    def test_servo_disable_stops_before_releasing_enable(self):
        session = column.ColumnSession("eno0", STATION, "function")
        self.enable_servo(session)
        self.assertTrue(session.jog("down", 20))
        self.assertEqual(self.feedback(session, velocity=20), (15, 20))
        session.disable_servo()
        self.assertEqual(self.feedback(session, status=0x27, velocity=20), (HALT, 0))
        self.assertFalse(session.enable_servo())
        self.settle(session, status=0x27)
        self.assertTrue(session.snapshot()["stopping"])
        self.assertFalse(session.jog("up", 20))
        self.assertEqual(self.feedback(session), (7, 0))
        self.assertEqual(self.feedback(session, status=0x23), (0, 0))

    def test_unconfirmed_servo_enable_expires(self):
        session = column.ColumnSession("eno0", STATION, "function")
        self.feedback(session, status=0x23)
        self.assertTrue(session.enable_servo())
        self.now += 1.01
        self.assertEqual(self.feedback(session, status=0x23), (0, 0))
        self.assertFalse(session.snapshot()["enabling"])

    def test_stop_on_close_verifies_drive_exits_enabled_state(self):
        session = column.ColumnSession("eno0", STATION, "function")
        session._exit.set()
        self.settle(session, status=0x23)
        exchange = Mock(side_effect=[(0x27, 0, 0, 0, 3, 0, 0, 0, 0x20, 0),
                                     (HALTED, 0, 0, 0, 3, 0, 0, 0, 0x20, 0),
                                     (0x23, 0, 0, 0, 3, 0, 0, 0, 0x20, 0)])
        session._cycle(exchange)
        self.assertEqual([call.args for call in exchange.call_args_list], [(0, 0), (HALT, 0), (7, 0)])

    def test_disabled_drive_with_conflicting_limits_keeps_diagnostic_feedback(self):
        settings = dict(STATION, upper_bit=1, lower_bit=0, upper_active_high=False)
        session = column.ColumnSession("eno0", settings, "lower")
        start = self.now

        def exchange(control, target):
            self.assertEqual((control, target), (0, 0))
            sample = round((self.now - start) / 0.1)
            return (0x1670, 3234829 + sample % 2, 0, (-1)**sample * 4000, 3, 0, 0, 0, 0, 0)

        def advance(_delay):
            self.now += 0.1
            if self.now - start > 1.2:
                session._exit.set()

        with patch.object(column.time, "sleep", side_effect=advance):
            session._cycle(exchange)
        self.assertGreater(self.now - start, 1.2)
        self.assertTrue(session.snapshot()["feedback"]["upper"])
        self.assertTrue(session.snapshot()["feedback"]["lower"])
        self.assertFalse(session.snapshot()["stationary"])

        dialog = PopDialog({"column_snapshot": lambda: (self.now, session)})
        self.addCleanup(dialog.deleteLater)
        self.assertTrue(any("上下限位同时触发" in label.text() for label in dialog.findChildren(QLabel)))
        buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
        self.assertFalse(buttons["伺服使能"].isEnabled())
        self.assertFalse(buttons["按住下降"].isEnabled())

    def test_halt_waits_past_legacy_timeout_for_slow_deceleration(self):
        session = column.ColumnSession("eno0", STATION, "function")
        self.enable_servo(session)
        controls = []
        started_at = self.now
        moving_until = started_at + 10.5
        base_position = 840630

        def exchange(control, target):
            controls.append((control, target))
            self.assertEqual(target, 0)
            if control == column._CONTROL_SWITCH_ON:
                return (0x0023, base_position + 42000, 0, 0, 3, 0, 0, 0, 0, 0)
            if self.now < moving_until:
                position = base_position + round((self.now - started_at) * 1000)
                return (0x1637, position, 0, 4000, 3, 0, 0, 0, 0, 0)
            return (HALTED, base_position + 42000, 0, 0, 3, 0, 0, 0, 0, 0)

        def advance(_delay):
            self.now += 0.1
            if self.now >= moving_until + 1.0:
                session._exit.set()

        with patch.object(column.time, "sleep", side_effect=advance):
            session._cycle(exchange)
        self.assertGreater(self.now - started_at, 10.0)
        self.assertNotIn(column._CONTROL_QUICK_STOP, [control for control, _ in controls])
        self.assertIn(column._CONTROL_HALT, [control for control, _ in controls])
        self.assertEqual(controls[-1], (column._CONTROL_SWITCH_ON, 0))

    def test_three_second_profile_deceleration_is_allowed_to_finish(self):
        session = column.ColumnSession("eno0", STATION, "function")
        self.enable_servo(session)
        session._exit.set()
        controls = []
        started_at = self.now
        moving_until = started_at + 3.2
        base_position = 840630

        def exchange(control, target):
            controls.append((control, target))
            self.assertEqual(target, 0)
            if control == column._CONTROL_SWITCH_ON:
                return (0x0023, base_position + 32000, 0, 0, 3, 0, 0, 0, 0, 0)
            if self.now < moving_until:
                position = base_position + round((self.now - started_at) * 1000)
            else:
                position = base_position + 32000
            return (0x1637, position, 0, 4000, 3, 0, 0, 0, 0, 0)

        def advance(_delay):
            self.now += 0.1

        with patch.object(column.time, "sleep", side_effect=advance):
            session._cycle(exchange)
        self.assertNotIn(column._CONTROL_QUICK_STOP, [control for control, _ in controls])
        self.assertIn(column._CONTROL_HALT, [control for control, _ in controls])
        self.assertEqual(controls[-1], (column._CONTROL_SWITCH_ON, 0))

    def test_zero_target_with_stuck_velocity_and_stable_position_does_not_quick_stop(self):
        session = column.ColumnSession("eno0", STATION, "function")
        self.enable_servo(session)
        controls = []

        def exchange(control, target):
            controls.append((control, target))
            if control == 7:
                return (0x0023, 3246916, 0, 4000, 3, 0, 0, 0, 0, 0)
            return (0x1637, 3246916, 0, 4000, 3, 0, 0, 0, 0, 0)

        def advance(_delay):
            self.now += 0.05
            if self.now > 6.2:
                session._exit.set()

        with patch.object(column.time, "sleep", side_effect=advance):
            session._cycle(exchange)
        self.assertTrue(all(target == 0 for _, target in controls))
        self.assertNotIn(0x000B, [control for control, _ in controls])
        self.assertEqual(controls[-1], (0x0007, 0))
        self.assertTrue(any(control == HALT for control, _ in controls))
        self.assertTrue(session.snapshot()["stationary"])

    def test_speed_can_be_entered_before_connecting(self):
        session = column.ColumnSession("eno0", STATION, "function")
        dialog = PopDialog({"column_snapshot": lambda: (self.now, session)})
        self.addCleanup(dialog.deleteLater)
        speed = dialog.findChild(QSpinBox)
        self.assertTrue(speed.isEnabled())
        self.assertEqual(speed.suffix(), " rpm")
        self.assertEqual((speed.minimum(), speed.maximum(), speed.value()), (0, STATION["max_speed"], 20))
        speed.lineEdit().setText("15")
        speed.interpretText()
        self.assertEqual(speed.value(), 15)
        self.assertFalse(session.jog_rpm("up", speed.value()))

    def test_rpm_scale_converts_verified_field_values_and_limits_jog(self):
        settings = dict(STATION, up_sign=1, max_speed=10923, limit_speed=4369,
                        raw_speed_per_rpm=10923 / 5)
        session = column.ColumnSession("eno0", settings, "function")
        self.assertEqual(session.max_speed_rpm, 5)
        self.assertEqual([session.rpm_to_raw(rpm) for rpm in (1, 2, 5)], [2185, 4369, 10923])
        self.assertAlmostEqual(session.raw_to_rpm(2185), 1.0, places=3)

        self.enable_servo(session)
        self.assertFalse(session.jog_rpm("up", 0))
        self.assertFalse(session.jog_rpm("up", 6))
        self.assertTrue(session.jog_rpm("up", 1))
        self.assertEqual(self.feedback(session), (15, 2185))

    def test_commissioned_plan_uses_rpm_ui_and_defaults_to_twenty_rpm(self):
        plan = TestPlan.load(str(ROOT / "data/plans/商服底盘分装线检测.plan"))
        settings = plan.variables["column_ethercat_station"]["value"]
        session = column.ColumnSession("eno0", settings, "function")
        dialog = PopDialog({"column_snapshot": lambda: (self.now, session)})
        self.addCleanup(dialog.deleteLater)
        speed = dialog.findChild(QSpinBox)
        self.assertEqual((speed.minimum(), speed.maximum(), speed.value()), (0, 200, 20))
        self.assertEqual(speed.suffix(), " rpm")
        self.assertIn("目标转速", [label.text() for label in dialog.findChildren(QLabel)])
        self.assertEqual(session.max_speed_rpm, 200)
        self.assertEqual(session.rpm_to_raw(200), 436920)

        for test_name, expected_rpm, expected_raw in (("upper", 60, 131076), ("lower", 200, 436920)):
            with self.subTest(test_name=test_name):
                limit_session = column.ColumnSession("eno0", settings, test_name)
                self.assertEqual(limit_session.max_speed_rpm, expected_rpm)
                self.assertEqual(limit_session.rpm_to_raw(expected_rpm), expected_raw)
                limit_dialog = PopDialog({"column_snapshot": lambda: (self.now, limit_session)})
                self.addCleanup(limit_dialog.deleteLater)
                limit_speed = limit_dialog.findChild(QSpinBox)
                self.assertEqual((limit_speed.minimum(), limit_speed.maximum(), limit_speed.value()),
                                 (0, expected_rpm, 20))

    def test_preop_takeover_checks_enable_state_not_stale_sdo_velocity(self):
        slave = Mock()
        slave.sdo_read.return_value = struct.pack("<H", 0x0670)
        status = column._read_object(slave, 0x6041, 0, "H")
        column._assert_drive_disabled(status)
        slave.sdo_read.assert_called_once_with(0x6041, 0)

        with self.assertRaisesRegex(RuntimeError, "已使能.*0x6041=0x0027"):
            column._assert_drive_disabled(0x0027)

    def test_velocity_spikes_with_stable_position_allow_servo_enable(self):
        session = column.ColumnSession("eno0", STATION, "function")
        self.feedback(session, status=0x23, position=1255039, velocity=4000)
        self.assertFalse(session.snapshot()["can_enable"])
        self.assertFalse(session.enable_servo())
        self.settle(session, status=0x23, position=1255039, velocity=-4000)
        self.assertTrue(session.snapshot()["stationary"])
        self.assertTrue(session.snapshot()["can_enable"])
        self.assertTrue(session.enable_servo())

    def test_field_disabled_status_with_velocity_spikes_allows_servo_enable(self):
        session = column.ColumnSession("eno0", STATION, "function")
        self.assertEqual(column._drive_state(0x0670), 0x40)
        self.feedback(session, status=0x0670, position=1255039, velocity=4000)
        self.assertFalse(session.snapshot()["can_enable"])
        self.settle(session, status=0x0670, position=1255039, velocity=-4000)
        self.assertTrue(session.snapshot()["stationary"])
        self.assertTrue(session.snapshot()["can_enable"])
        self.assertTrue(session.enable_servo())

    def test_field_position_jitter_is_stationary_but_double_limit_blocks_enable(self):
        plan = TestPlan.load(str(ROOT / "data/plans/商服底盘分装线检测.plan"))
        settings = dict(plan.variables["column_ethercat_station"]["value"], bench_test_without_limits=False)
        for inputs, permits_enable in ((0, True), (3, False)):
            with self.subTest(inputs=inputs):
                session = column.ColumnSession("eno0", settings, "function")
                self.assertEqual(session.snapshot()["standstill_jitter_counts"], 15)
                for position, velocity in ((3243872, 8000), (3243873, 4000), (3243872, 0),
                                           (3243873, 4000), (3243873, 8000), (3243873, 0),
                                           (3243874, 0), (3243873, 4000), (3243873, 8000),
                                           (3243872, 4000)):
                    self.now += 0.1
                    self.feedback(session, status=0x0670, position=position, velocity=velocity, inputs=inputs)
                self.assertTrue(session.snapshot()["stationary"])
                self.assertEqual(session.enable_servo(), permits_enable)

    def test_limit_warning_allows_enable_and_only_blocks_triggered_direction(self):
        plan = TestPlan.load(str(ROOT / "data/plans/商服底盘分装线检测.plan"))
        settings = dict(plan.variables["column_ethercat_station"]["value"], bench_test_without_limits=False)
        session = column.ColumnSession("eno0", settings, "function")
        position = 840630
        for _ in range(6):
            self.now += 0.05
            self.feedback(session, status=0x1EF0, position=position, velocity=0,
                          inputs=0x00000001, error=0x0033)
        state = session.snapshot()
        self.assertTrue(state["feedback"]["lower"])
        self.assertTrue(state["feedback"]["error_warning"])
        self.assertFalse(state["feedback"]["fatal_error"])
        self.assertTrue(state["can_enable"])
        self.assertTrue(session.enable_servo())

        for status, expected in ((0x60, (6, 0)), (0x21, (7, 0)), (0x23, (HALT, 0)), (HALTED, (HALT, 0))):
            self.assertEqual(
                self.feedback(session, status=status, position=position, inputs=0x00000001, error=0x0033),
                expected,
            )
        self.assertTrue(session.snapshot()["enabled"])
        dialog = PopDialog({"column_snapshot": lambda: (self.now, session)})
        self.addCleanup(dialog.deleteLater)
        buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
        self.assertTrue(buttons["按住上升"].isEnabled())
        self.assertFalse(buttons["按住下降"].isEnabled())
        self.assertFalse(session.jog("down", 20))
        self.assertTrue(session.jog("up", 20))
        self.assertEqual(
            self.feedback(session, position=position, inputs=0x00000001, error=0x0033),
            (15, 20),
        )

    def test_fatal_errors_still_block_enable(self):
        for error, status, message in (
                (0x0032, 0x1670, "AL.50 伺服紧急停止警告（EMG 为 OFF）"),
                (0x0038, 0x1670, "AL.56 EtherCAT 总线通信异常"),
                (0x1234, 0x1670, "驱动器报错 0x1234"),
                (0x0033, 0x1678, "驱动器报错 0x0033")):
            with self.subTest(error=error, status=status):
                session = column.ColumnSession("eno0", STATION, "function")
                for _ in range(6):
                    self.now += 0.05
                    self.feedback(session, status=status, position=840630, error=error)
                state = session.snapshot()
                self.assertTrue(state["feedback"]["fatal_error"])
                self.assertFalse(state["can_enable"])
                self.assertIn(message, state["message"])
                self.assertIn(message, state["enable_block_reason"])
                self.assertFalse(session.enable_servo())

    def test_unwired_bench_plan_allows_low_speed_jog_in_both_directions(self):
        plan = TestPlan.load(str(ROOT / "data/plans/商服底盘分装线检测.plan"))
        settings = dict(plan.variables["column_ethercat_station"]["value"],
                        bench_test_without_limits=True, max_speed=1, limit_speed=1)
        session = column.ColumnSession("eno0", settings, "function")
        resting_position = 3235913
        for position in (3235911, 3235914, 3235912, resting_position):
            self.now += 0.0625
            self.feedback(session, status=0x1670, position=position, velocity=8000, inputs=0)
        self.assertFalse(session.snapshot()["can_enable"])
        self.now += 0.0625
        self.feedback(session, status=0x1670, position=3235911, inputs=0)
        dialog = PopDialog({"column_snapshot": lambda: (self.now, session)})
        self.addCleanup(dialog.deleteLater)
        buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
        self.assertTrue(any("位置跨度 ≤ 3 个计数" in label.text() for label in dialog.findChildren(QLabel)))
        self.assertTrue(buttons["空载试转使能"].isEnabled())
        buttons["空载试转使能"].click()
        for status, output in ((0x1670, 6), (0x21, 7), (0x23, HALT), (HALTED, HALT)):
            self.assertEqual(self.feedback(session, status=status, position=resting_position, inputs=0), (output, 0))
        self.assertFalse(session.jog("up", 2))
        for direction, target in (("up", 1), ("down", -1)):
            self.assertTrue(session.jog(direction, 1))
            self.assertEqual(self.feedback(session, position=resting_position, inputs=0), (15, target))
            session.stop_motion()
            self.assertEqual(self.feedback(session, position=resting_position, inputs=0), (HALT, 0))
            self.settle(session, position=resting_position, inputs=0)
        self.assertTrue(session.jog("up", 1))
        self.assertEqual(self.feedback(session, position=resting_position - 16, inputs=0)[1], 1)
        self.now += column._JOG_REVERSE_CONFIRM_S + 0.001
        self.assertEqual(self.feedback(session, position=resting_position - 16, inputs=0)[1], 0)
        self.assertFalse(session.snapshot()["moving_request"])
        session._observed.update(("up", "down"))
        self.assertFalse(session.snapshot()["can_confirm"])

    def test_unwired_bench_configuration_blocks_limit_tests_and_high_speed(self):
        settings = dict(STATION, bench_test_without_limits=True, max_speed=1, limit_speed=1)
        for case in ("upper", "lower"):
            with self.subTest(case=case):
                session = column.ColumnSession("eno0", settings, case)
                self.assertIn("未接线", session.configuration_error)
                self.assertEqual(session.max_speed, 0)
                self.assertFalse(session.enable_servo())
        session = column.ColumnSession("eno0", dict(settings, max_speed=2), "function")
        self.assertIn("原始值 1", session.configuration_error)
        self.assertEqual(session.max_speed, 0)
        for invalid_jitter in (0, 4):
            with self.subTest(invalid_jitter=invalid_jitter):
                session = column.ColumnSession("eno0", dict(settings, bench_position_jitter_counts=invalid_jitter), "function")
                self.assertIn("bench_position_jitter_counts", session.configuration_error)
                self.assertFalse(session.enable_servo())

    def test_position_jitter_tolerance_still_rejects_sustained_motion(self):
        plan = TestPlan.load(str(ROOT / "data/plans/商服底盘分装线检测.plan"))
        settings = plan.variables["column_ethercat_station"]["value"]
        for bench_test in (False, True):
            with self.subTest(bench_test=bench_test):
                case_settings = dict(settings, bench_test_without_limits=bench_test)
                if bench_test:
                    case_settings.update(max_speed=1, limit_speed=1)
                session = column.ColumnSession("eno0", case_settings, "function")
                for position in range(75):
                    self.now += 0.004
                    self.feedback(session, status=0x1670, position=position, inputs=3)
                    self.assertFalse(session.snapshot()["stationary"])
                self.assertFalse(session.enable_servo())

    def test_bench_panel_explains_position_window_reset_and_enable_block(self):
        settings = dict(STATION, bench_test_without_limits=True, max_speed=1, limit_speed=1,
                        position_jitter_counts=2)
        session = column.ColumnSession("eno0", settings, "function")
        for position in (100, 103, 102):
            self.now += 0.125
            self.feedback(session, status=0x1670, position=position, inputs=0)

        state = session.snapshot()
        self.assertFalse(state["can_enable"])
        self.assertEqual(state["position_window"], {"min": 102, "max": 103, "span": 1, "duration": 0.125})
        dialog = PopDialog({"column_snapshot": lambda: (self.now, session)})
        self.addCleanup(dialog.deleteLater)
        enable = next(button for button in dialog.findChildren(QPushButton) if button.text() == "空载试转使能")
        self.assertFalse(enable.isEnabled())
        self.assertEqual(enable.toolTip(), "未确认静止。")
        feedback = next(label.text() for label in dialog.findChildren(QLabel) if "状态字 0x1670" in label.text())
        self.assertIn("跨度 1 个计数 · 连续采样 125 ms", feedback)
        self.assertIn("位置跨度 3 个计数（100～103）超过容差 2", feedback)
        self.assertIn("使能受阻：未确认静止。", feedback)
        self.now += 0.125
        self.feedback(session, status=0x1670, position=101, velocity=8000, inputs=0)
        dialog._preview_timer.timeout.emit()
        self.assertTrue(enable.isEnabled())

    def test_position_jitter_stop_requires_fresh_zero_target_samples(self):
        session = column.ColumnSession("eno0", dict(STATION, position_jitter_counts=2), "function")
        for _ in range(5):
            self.now += 0.05
            session._next_output(self.now, 0x27, 100, 0, 3, 0x20, 0, sent_target=1)
        state = session.snapshot()
        self.assertFalse(state["stationary"])
        self.assertIsNone(state["position_window"])
        self.assertIn("目标速度非零", state["position_window_reset"])
        for position in (100, 101, 102, 101, 100, 101):
            self.now += 0.05
            self.feedback(session, status=0x1670, position=position, velocity=8000)
        self.assertTrue(session.snapshot()["stationary"])
        self.now += 0.21
        state = session.snapshot()
        self.assertIsNone(state["position_window"])
        self.assertIn("未更新", state["enable_block_reason"])
        self.feedback(session, status=0x1670, position=101, velocity=8000)
        state = session.snapshot()
        self.assertFalse(state["stationary"])
        self.assertIn("采样间隔过长", state["position_window_reset"])

    def test_position_jitter_does_not_confirm_or_revoke_jog_but_reverse_travel_does(self):
        session = column.ColumnSession("eno0", dict(STATION, position_jitter_counts=2), "function")
        for _ in range(6):
            self.now += 0.05
            self.feedback(session, status=0x60)
        self.assertTrue(session.enable_servo())
        for status in (0x60, 0x21, 0x23, HALTED):
            self.feedback(session, status=status)
        self.assertTrue(session.jog("down", 20))
        for position in (0, 1, -1, 0):
            self.assertEqual(self.feedback(session, position=position, velocity=4000), (15, 20))
        self.assertNotIn("down", session._observed)
        self.assertEqual(self.feedback(session, position=3), (15, 20))
        self.assertIn("down", session._observed)
        self.assertEqual(self.feedback(session, position=4), (15, 20))
        self.assertEqual(self.feedback(session, position=1)[1], 20)
        self.now += column._JOG_REVERSE_CONFIRM_S + 0.001
        self.assertEqual(self.feedback(session, position=1)[1], 0)
        self.assertFalse(session.snapshot()["moving_request"])
        self.assertTrue(session.snapshot()["enabled"])
        self.assertIn("位置反向", session.snapshot()["jog_stop_reason"])

    def test_velocity_spikes_with_stable_position_allow_up_and_down_jog(self):
        session = column.ColumnSession("eno0", STATION, "function")
        self.feedback(session, status=0x23, position=1255039, velocity=4000)
        self.settle(session, status=0x23, position=1255039, velocity=-4000)
        self.assertTrue(session.enable_servo())
        self.assertEqual(self.feedback(session, status=0x60, position=1255039, velocity=4000), (6, 0))
        self.assertEqual(self.feedback(session, status=0x21, position=1255039, velocity=-4000), (7, 0))
        self.assertEqual(self.feedback(session, status=0x23, position=1255039, velocity=4000), (HALT, 0))
        self.feedback(session, position=1255039, velocity=-4000)

        self.assertTrue(session.jog("up", 20))
        self.assertEqual(self.feedback(session, position=1255039, velocity=4000), (15, -20))
        session.stop_motion()
        self.assertEqual(self.feedback(session, position=1255039, velocity=-4000), (HALT, 0))
        self.settle(session, position=1255039, velocity=-4000)

        self.assertTrue(session.jog("down", 20))
        self.assertEqual(self.feedback(session, position=1255039, velocity=4000), (15, 20))

    def test_velocity_noise_does_not_confirm_direction_without_position_change(self):
        session = column.ColumnSession("eno0", STATION, "function")
        self.enable_servo(session)
        self.assertTrue(session.jog("up", 20))
        self.feedback(session, position=0, velocity=-4000)
        session.stop_motion()
        self.feedback(session, position=0, velocity=0)
        self.settle(session)
        self.assertTrue(session.jog("down", 20))
        self.feedback(session, position=0, velocity=4000)
        session.stop_motion()
        self.feedback(session, position=0, velocity=0)
        self.assertFalse(session.snapshot()["can_confirm"])

    def test_real_position_change_is_not_stationary(self):
        session = column.ColumnSession("eno0", STATION, "function")
        self.feedback(session, status=0x23, position=100, velocity=0)
        self.now += 0.1
        self.feedback(session, status=0x23, position=101, velocity=0)
        self.assertFalse(session.snapshot()["stationary"])
        self.settle(session, status=0x23, position=101, velocity=4000)
        self.assertTrue(session.snapshot()["stationary"])

    def test_reverse_position_change_revokes_jog(self):
        session = column.ColumnSession("eno0", STATION, "function")
        self.enable_servo(session)
        self.assertTrue(session.jog("down", 20))
        self.assertEqual(self.feedback(session), (15, 20))
        self.assertEqual(self.feedback(session, position=-1, velocity=4000)[1], 0)
        self.assertFalse(session.snapshot()["moving_request"])

    def test_stop_on_close_accepts_velocity_spikes_with_stable_position(self):
        session = column.ColumnSession("eno0", STATION, "function")
        self.feedback(session, status=0x23, position=1255039, velocity=4000)
        self.settle(session, status=0x23, position=1255039, velocity=-4000)
        session._exit.set()
        exchange = Mock(side_effect=[(0x27, 1255039, 0, 4000, 3, 0, 0, 0, 0x20, 0),
                                     (HALTED, 1255039, 0, -4000, 3, 0, 0, 0, 0x20, 0),
                                     (0x23, 1255039, 0, -4000, 3, 0, 0, 0, 0x20, 0)])
        session._cycle(exchange)
        self.assertEqual([call.args for call in exchange.call_args_list], [(0, 0), (HALT, 0), (7, 0)])

    def test_ui_allows_enable_and_jog_with_velocity_spikes_and_stable_position(self):
        session = column.ColumnSession("eno0", STATION, "function")
        self.feedback(session, status=0x23, position=1255039, velocity=4000)
        self.settle(session, status=0x23, position=1255039, velocity=-4000)
        self.assertTrue(session.enable_servo())
        self.feedback(session, status=0x60, position=1255039, velocity=4000)
        self.feedback(session, status=0x21, position=1255039, velocity=-4000)
        self.feedback(session, status=0x23, position=1255039, velocity=4000)
        self.feedback(session, position=1255039, velocity=-4000)

        dialog = PopDialog({"column_snapshot": lambda: (self.now, session)})
        self.addCleanup(dialog.deleteLater)
        buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
        speed = dialog.findChild(QSpinBox)
        self.assertTrue(buttons["解除使能"].isEnabled())
        self.assertTrue(speed.isEnabled())
        self.assertTrue(buttons["按住上升"].isEnabled())
        self.assertTrue(buttons["按住下降"].isEnabled())

    def test_held_button_renews_through_transient_feedback_gap(self):
        session = column.ColumnSession("eno0", STATION, "function")
        self.enable_servo(session)
        self.assertTrue(session.jog("down", 20))
        dialog = PopDialog({"column_snapshot": lambda: (self.now, session)})
        self.addCleanup(dialog.deleteLater)
        up = next(button for button in dialog.findChildren(QPushButton)
                  if button.text() == "按住上升")
        dialog._column_session = session
        dialog._column_hold = up
        up.setDown(True)
        session._feedback = None
        with patch.object(dialog, "isActiveWindow", return_value=True):
            dialog._preview_timer.timeout.emit()
        self.assertTrue(session.snapshot()["moving_request"])
        up.setDown(False)
        with patch.object(dialog, "isActiveWindow", return_value=True):
            dialog._preview_timer.timeout.emit()
        self.assertFalse(session.snapshot()["moving_request"])

    def test_unconfigured_plan_opens_panel_without_motion(self):
        plan = TestPlan.load(str(ROOT / "data/plans/商服底盘分装线检测.plan"))
        plan.variables["column_ethercat_station"]["value"].update(
            commissioned=False, max_speed=0, limit_speed=0,
        )
        variables = VariableManager()
        variables.load_dict(plan.variables)
        worker = EngineWorker(plan, RuntimeContext(), variables, None)
        worker._logger = Mock()
        cases = [case for _, _, seq, case in plan.flatten_cases() if seq.block_number == "14900"]
        self.assertEqual([c.case_no for c in cases], ["1490005", "1490010", "1490015"])
        probe_called = threading.Event()
        panel_messages = []

        def probe(_interface):
            probe_called.set()
            return {"responding_slaves": 1, "message": "离线模拟"}

        def open_panel(config, preview):
            kind, get_frame = preview
            self.assertEqual(kind, "column")
            session, = get_frame()
            self.assertTrue(session.configuration_error)
            dialog = PopDialog({**config, "column_snapshot": lambda: (self.now, session)})
            self.addCleanup(dialog.deleteLater)
            buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
            self.assertTrue(buttons["连接驱动器"].isEnabled())
            for name in ("伺服使能", "按住上升", "按住下降", "检测合格"):
                self.assertFalse(buttons[name].isEnabled())
            labels = [label.text() for label in dialog.findChildren(QLabel)]
            self.assertTrue(any("只读通信检查" in text for text in labels))
            panel_messages.append("\n".join(labels))
            self.assertNotIn("等待驱动器 PDO 数据", labels)
            self.assertFalse(session.enable_servo())
            probe_called.clear()
            buttons["连接驱动器"].click()
            self.assertTrue(probe_called.wait(1))
            dialog.accept()
            self.assertEqual(dialog.result(), QDialog.Rejected)
            dialog.reject()
            return False

        with (patch.object(column, "probe_column_bus", side_effect=probe),
              patch.object(column.syslog, "info") as log_probe,
              patch.object(column.ColumnSession, "_run_master") as open_master,
              patch("app.core.engine.load_function", return_value=column.column_panel_session),
              patch.object(worker, "_request_pop", side_effect=open_panel)):
            for case in cases:
                self.assertFalse(worker._handle_pop(case)[0])
            open_master.assert_not_called()
            self.assertEqual(log_probe.call_count, len(cases))
        for message in panel_messages:
            for reason in ("column_ethercat_station", "commissioned", "max_speed", "limit_speed", "0x60FF"):
                self.assertIn(reason, message)


if __name__ == "__main__":
    unittest.main()
