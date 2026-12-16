# -*- coding: utf-8 -*-
"""机械臂耐久测试上位机 · UI 页面与界面配置。

本文件只负责界面布局、窗口标题栏和阈值对话框；
通信、线程、运动控制等在 arm_endurance_gui.py 中。

界面默认值来自 config/endurance_ui.yaml；设备/ROS/关节限位仍由
scripts/arm/arm_interface.yaml 提供。
"""

from __future__ import annotations

import math
import os
import sys

import yaml
from PyQt5 import QtCore, QtWidgets

import arm_driver
import shared_memory

Qt = QtCore.Qt

_DEFAULT_CONFIG = {
    "window": {
        "title": "机械臂耐久测试上位机",
        "width": 1280,
        "height": 820,
    },
    "remote": {
        "meta_move_dir": ("/opt/zioneer/motion-control/mc_meta_tasks/"
                          "share/mc_meta_tasks/config/meta_move/jiyi1"),
    },
    "defaults": {
        "speed": 0.30,
        "dwell": 1.0,
        "duration_min": 0.0,
        "countdown_min": 30.0,
    },
    "startup": {
        # 主站/运控由机器人 systemd 服务自启动时保持 false。
        "start_master": False,
        "start_motion": False,
    },
    "stall": {
        "enabled": True,
        "timeout_s": 3.0,
        "move_deg": 0.03,
    },
    "command": {
        "default": "ros2 topic echo /mc/robot_status --once",
        "timeout_s": 60,
    },
}


def _deep_update(base, extra):
    if not isinstance(extra, dict):
        return base
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_update(base[key], value)
        else:
            base[key] = value
    return base


def _config_candidates():
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    candidates = [os.path.join(root, "config", "endurance_ui.yaml")]
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            candidates.insert(
                0, os.path.join(meipass, "config", "endurance_ui.yaml"))
        candidates.insert(
            0, os.path.join(os.path.dirname(os.path.abspath(sys.executable)),
                            "config", "endurance_ui.yaml"))
    return candidates


def load_ui_config():
    config = {}
    _deep_update(config, _DEFAULT_CONFIG)
    for path in _config_candidates():
        try:
            with open(path, "r", encoding="utf-8") as fp:
                data = yaml.safe_load(fp)
        except FileNotFoundError:
            continue
        except Exception:
            continue
        if isinstance(data, dict):
            _deep_update(config, data)
        break
    return config


UI_CONFIG = load_ui_config()
META_MOVE_REL_DIR = str(UI_CONFIG["remote"]["meta_move_dir"])
META_MOVE_DISPLAY = (META_MOVE_REL_DIR if META_MOVE_REL_DIR.startswith("/")
                     else "~/" + META_MOVE_REL_DIR.lstrip("/"))

SOFT_LIMITS_DEG = {
    joint: (math.degrees(lo), math.degrees(hi))
    for joint, (lo, hi) in getattr(
        arm_driver, "SOFT_LIMITS", arm_driver.JOINT_LIMITS).items()
}


def _ui_soft_range(name):
    slave = shared_memory.SLAVE_BY_NAME[name]
    return SOFT_LIMITS_DEG.get(slave, (-180.0, 180.0))


class ThresholdDialog(QtWidgets.QDialog):
    def __init__(self, thresholds, parent=None):
        super(ThresholdDialog, self).__init__(parent)
        self.setWindowTitle("阈值设置")
        self.setMinimumWidth(420)
        layout = QtWidgets.QVBoxLayout(self)
        self.chk_enabled = QtWidgets.QCheckBox("启用阈值判定（取消则全部不报红）")
        self.chk_enabled.setChecked(bool(thresholds.get("enabled", True)))
        layout.addWidget(self.chk_enabled)
        self.chk_position = QtWidgets.QCheckBox("角度按关节软限位检查")
        self.chk_position.setChecked(bool(thresholds.get("position_soft", True)))
        layout.addWidget(self.chk_position)

        form = QtWidgets.QFormLayout()
        self.spins = {}

        def pair(key, label, lo, hi, suffix, decimals=1):
            row = QtWidgets.QHBoxLayout()
            a = QtWidgets.QDoubleSpinBox()
            b = QtWidgets.QDoubleSpinBox()
            for spin, value in ((a, lo), (b, hi)):
                spin.setRange(-100000.0, 100000.0)
                spin.setDecimals(decimals)
                spin.setSuffix(suffix)
                spin.setValue(float(value))
            row.addWidget(a)
            row.addWidget(QtWidgets.QLabel("～"))
            row.addWidget(b)
            form.addRow(label, row)
            self.spins[key] = (a, b)

        pair("current", "电流(%额定)", thresholds["current_min_pct"],
             thresholds["current_max_pct"], " %", 1)
        pair("torque", "力矩(%额定)", thresholds["torque_min_pct"],
             thresholds["torque_max_pct"], " %", 1)
        pair("temp", "温度(℃)", thresholds["temp_min"],
             thresholds["temp_max"], " ℃", 1)
        pair("voltage", "母线电压(V)", thresholds["voltage_min"],
             thresholds["voltage_max"], " V", 2)
        layout.addLayout(form)

        note = QtWidgets.QLabel(
            "角度阈值为每个关节的软限位；电流/力矩按该关节额定值折算百分比。\n"
            "某项不需要检查时，把上下限设得很宽即可。")
        note.setWordWrap(True)
        note.setStyleSheet("color: #666;")
        layout.addWidget(note)

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self):
        return {
            "enabled": self.chk_enabled.isChecked(),
            "position_soft": self.chk_position.isChecked(),
            "current_min_pct": self.spins["current"][0].value(),
            "current_max_pct": self.spins["current"][1].value(),
            "torque_min_pct": self.spins["torque"][0].value(),
            "torque_max_pct": self.spins["torque"][1].value(),
            "temp_min": self.spins["temp"][0].value(),
            "temp_max": self.spins["temp"][1].value(),
            "voltage_min": self.spins["voltage"][0].value(),
            "voltage_max": self.spins["voltage"][1].value(),
        }


class WindowDragBar(QtWidgets.QWidget):
    """自定义可拖动标题栏；双击最大化/还原。"""

    def __init__(self, window, parent=None):
        super(WindowDragBar, self).__init__(parent)
        self.window_ref = window
        self._drag_offset = None
        self.setFixedHeight(26)
        self.setCursor(Qt.SizeAllCursor)
        self.setToolTip("拖动移动窗口；双击最大化/还原")
        self.setStyleSheet(
            "WindowDragBar{background:#eef2f7;border-bottom:1px solid #ccd6e0;}")
        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        title = QtWidgets.QLabel(str(UI_CONFIG["window"]["title"]))
        title.setStyleSheet("font-weight:bold;color:#333;background:transparent;")
        layout.addWidget(title)
        layout.addStretch(1)
        hint = QtWidgets.QLabel("拖动移动 · 双击最大化/还原")
        hint.setStyleSheet("color:#777;font-size:11px;background:transparent;")
        layout.addWidget(hint)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_offset = (event.globalPos() -
                                 self.window_ref.frameGeometry().topLeft())
            event.accept()
            return
        super(WindowDragBar, self).mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and event.buttons() & Qt.LeftButton:
            if self.window_ref.isMaximized():
                self.window_ref.showNormal()
                self._drag_offset = QtCore.QPoint(
                    self.window_ref.width() // 2, event.pos().y())
            self.window_ref.move(event.globalPos() - self._drag_offset)
            event.accept()
            return
        super(WindowDragBar, self).mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_offset = None
        super(WindowDragBar, self).mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.window_ref._toggle_maximize()
            event.accept()
            return
        super(WindowDragBar, self).mouseDoubleClickEvent(event)


class EnduranceUiMixin(object):
    """MainWindow 的界面构建部分。"""

    def _build_ui(self):
        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        root = QtWidgets.QVBoxLayout(central)
        root.addWidget(WindowDragBar(self))

        self.tabs = QtWidgets.QTabWidget()
        root.addWidget(self.tabs, 1)
        self.tabs.addTab(self._build_endurance_tab(), "耐久测试")
        self.tabs.addTab(self._build_command_tab(), "指令发送")

        self.status_label = QtWidgets.QLabel("未连接")
        self.status_label.setStyleSheet("font-weight: bold;")
        self.file_label = QtWidgets.QLabel("数据文件：—")
        self.file_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.countdown_label = QtWidgets.QLabel("剩余：—")
        self.countdown_label.setStyleSheet("font-size: 16px; font-weight: bold;")
        bar = QtWidgets.QStatusBar()
        bar.addWidget(self.status_label, 1)
        bar.addWidget(self.countdown_label)
        bar.addPermanentWidget(self.file_label)
        self.setStatusBar(bar)

    def _toggle_maximize(self):
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def _build_endurance_tab(self):
        cfg = UI_CONFIG
        defaults = cfg["defaults"]
        page = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(page)

        top = QtWidgets.QHBoxLayout()
        layout.addLayout(top)
        left_host = QtWidgets.QWidget()
        left = QtWidgets.QVBoxLayout(left_host)
        left.setContentsMargins(0, 0, 0, 0)
        left_scroll = QtWidgets.QScrollArea()
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        left_scroll.setWidget(left_host)
        right = QtWidgets.QVBoxLayout()
        top.addWidget(left_scroll, 1)
        top.addLayout(right, 2)

        # 连接与启动（设备默认值来自 arm_interface.yaml）
        box = QtWidgets.QGroupBox("连接与启动")
        grid = QtWidgets.QGridLayout(box)
        self.ed_host = QtWidgets.QLineEdit(arm_driver.DEFAULT_HOST)
        self.spin_port = QtWidgets.QSpinBox()
        self.spin_port.setRange(1, 65535)
        self.spin_port.setValue(arm_driver.DEFAULT_PORT)
        self.ed_user = QtWidgets.QLineEdit(arm_driver.DEFAULT_USER)
        self.ed_password = QtWidgets.QLineEdit(arm_driver.DEFAULT_PASSWORD)
        self.ed_password.setEchoMode(QtWidgets.QLineEdit.Password)
        grid.addWidget(QtWidgets.QLabel("主机"), 0, 0)
        grid.addWidget(self.ed_host, 0, 1)
        grid.addWidget(QtWidgets.QLabel("端口"), 1, 0)
        grid.addWidget(self.spin_port, 1, 1)
        grid.addWidget(QtWidgets.QLabel("用户"), 2, 0)
        grid.addWidget(self.ed_user, 2, 1)
        grid.addWidget(QtWidgets.QLabel("密码"), 3, 0)
        grid.addWidget(self.ed_password, 3, 1)
        self.chk_master = QtWidgets.QCheckBox(
            "启动 EtherCAT 主站（当前版本已自启动，默认不启动）")
        self.chk_enable = QtWidgets.QCheckBox("伺服使能")
        self.chk_motion = QtWidgets.QCheckBox(
            "启动运控（当前版本由 systemd 自启动，默认不启动）")
        startup = cfg.get("startup", {})
        self.chk_master.setChecked(bool(startup.get("start_master", False)))
        self.chk_enable.setChecked(True)
        self.chk_motion.setChecked(bool(startup.get("start_motion", False)))
        grid.addWidget(self.chk_master, 4, 0, 1, 2)
        grid.addWidget(self.chk_enable, 5, 0, 1, 2)
        grid.addWidget(self.chk_motion, 6, 0, 1, 2)
        self.chk_return_home = QtWidgets.QCheckBox("正常结束后回到起始位")
        self.chk_return_home.setChecked(True)
        self.chk_stop_motion = QtWidgets.QCheckBox("停止后关闭运控")
        self.chk_stop_master = QtWidgets.QCheckBox("停止后关闭 EtherCAT 主站")
        grid.addWidget(self.chk_return_home, 7, 0, 1, 2)
        grid.addWidget(self.chk_stop_motion, 8, 0, 1, 2)
        grid.addWidget(self.chk_stop_master, 9, 0, 1, 2)
        left.addWidget(box)

        # 运行参数
        box2 = QtWidgets.QGroupBox("运行参数")
        form = QtWidgets.QFormLayout(box2)
        self.spin_speed = QtWidgets.QDoubleSpinBox()
        self.spin_speed.setRange(0.01, 1.0)
        self.spin_speed.setSingleStep(0.01)
        self.spin_speed.setDecimals(2)
        self.spin_speed.setValue(float(defaults["speed"]))
        self.spin_speed.setSuffix("  比例")
        form.addRow("低速速度", self.spin_speed)
        self.spin_dwell = QtWidgets.QDoubleSpinBox()
        self.spin_dwell.setRange(0.0, 3600.0)
        self.spin_dwell.setValue(float(defaults["dwell"]))
        self.spin_dwell.setSuffix(" s")
        form.addRow("点位停留", self.spin_dwell)
        self.spin_duration = QtWidgets.QDoubleSpinBox()
        self.spin_duration.setRange(0.0, 100000.0)
        self.spin_duration.setDecimals(1)
        self.spin_duration.setValue(float(defaults["duration_min"]))
        self.spin_duration.setSuffix(" 分钟（0=不限）")
        form.addRow("运行时长", self.spin_duration)
        self.spin_countdown = QtWidgets.QDoubleSpinBox()
        self.spin_countdown.setRange(0.1, 100000.0)
        self.spin_countdown.setDecimals(1)
        self.spin_countdown.setValue(float(defaults["countdown_min"]))
        self.spin_countdown.setSuffix(" 分钟")
        form.addRow("倒计时停止", self.spin_countdown)
        speed = float(defaults["speed"])
        note = QtWidgets.QLabel(
            "速度比例 %.2f ≈ 关节最大速度的 %.0f%%" % (speed, speed * 100.0))
        note.setStyleSheet("color: #666;")
        form.addRow(note)
        left.addWidget(box2)

        # 卡滞保护
        box_stall = QtWidgets.QGroupBox("卡滞保护")
        form_stall = QtWidgets.QFormLayout(box_stall)
        self.chk_stall = QtWidgets.QCheckBox("启用卡滞保护（无位移自动停止）")
        self.chk_stall.setChecked(bool(self.stall_settings.get("enabled", True)))
        form_stall.addRow(self.chk_stall)
        self.spin_stall_timeout = QtWidgets.QDoubleSpinBox()
        self.spin_stall_timeout.setRange(0.2, 120.0)
        self.spin_stall_timeout.setSingleStep(0.5)
        self.spin_stall_timeout.setDecimals(1)
        self.spin_stall_timeout.setValue(
            float(self.stall_settings.get("timeout_s", 3.0)))
        self.spin_stall_timeout.setSuffix(" s")
        form_stall.addRow("无位移判定时间", self.spin_stall_timeout)
        self.spin_stall_move = QtWidgets.QDoubleSpinBox()
        self.spin_stall_move.setRange(0.001, 90.0)
        self.spin_stall_move.setSingleStep(0.01)
        self.spin_stall_move.setDecimals(3)
        self.spin_stall_move.setValue(
            float(self.stall_settings.get("move_deg", 0.03)))
        self.spin_stall_move.setSuffix(" °")
        form_stall.addRow("判定位移", self.spin_stall_move)
        self.lbl_stall_status = QtWidgets.QLabel()
        self.lbl_stall_status.setWordWrap(True)
        form_stall.addRow(self.lbl_stall_status)
        self.chk_stall.toggled.connect(self._on_stall_settings_changed)
        self.spin_stall_timeout.valueChanged.connect(
            self._on_stall_settings_changed)
        self.spin_stall_move.valueChanged.connect(
            self._on_stall_settings_changed)
        left.addWidget(box_stall)

        # 动作选择
        box_act = QtWidgets.QGroupBox("动作选择（MetaMove YAML）")
        form_act = QtWidgets.QFormLayout(box_act)
        self.combo_action = QtWidgets.QComboBox()
        self.combo_action.addItem(
            "内置 A/B 点位（默认，左右臂按内置轨迹往复）", None)
        self.combo_action.currentIndexChanged.connect(self._on_action_changed)
        self.btn_refresh_actions = QtWidgets.QPushButton("读取动作列表")
        self.btn_refresh_actions.clicked.connect(self._refresh_actions)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(self.combo_action, 1)
        row.addWidget(self.btn_refresh_actions)
        form_act.addRow("耐久动作", row)
        self.lbl_action_info = QtWidgets.QLabel(
            "未读取动作列表。点击“读取动作列表”从机器人 "
            "%s/ 读取。" % META_MOVE_DISPLAY)
        self.lbl_action_info.setWordWrap(True)
        self.lbl_action_info.setStyleSheet("color: #666;")
        form_act.addRow(self.lbl_action_info)
        left.addWidget(box_act)

        # 操作按钮
        box3 = QtWidgets.QGroupBox("操作")
        v = QtWidgets.QVBoxLayout(box3)
        self.btn_start = QtWidgets.QPushButton("一键启动并开始耐久")
        self.btn_start.setMinimumHeight(44)
        self.btn_start.clicked.connect(self._start_test)
        self.btn_stop = QtWidgets.QPushButton("停止测试")
        self.btn_stop.setMinimumHeight(40)
        self.btn_stop.setStyleSheet(
            "background:#c62828;color:white;font-weight:bold;")
        self.btn_stop.clicked.connect(
            lambda: self._request_stop("手动停止", force=True))
        self.btn_countdown = QtWidgets.QPushButton("开始倒计时停止")
        self.btn_countdown.clicked.connect(self._start_countdown)
        self.btn_threshold = QtWidgets.QPushButton("阈值设置 ...")
        self.btn_threshold.clicked.connect(self._edit_thresholds)
        self.btn_export_md = QtWidgets.QPushButton("导出当前数据 Markdown")
        self.btn_export_md.clicked.connect(self._export_markdown)
        self.btn_open_dir = QtWidgets.QPushButton("打开数据目录")
        self.btn_open_dir.clicked.connect(self._open_data_dir)
        v.addWidget(self.btn_start)
        v.addWidget(self.btn_stop)
        v.addWidget(self.btn_countdown)
        v.addWidget(self.btn_threshold)
        v.addWidget(self.btn_export_md)
        v.addWidget(self.btn_open_dir)
        self.btn_stop.setEnabled(False)
        self.btn_countdown.setEnabled(False)
        left.addWidget(box3)
        left.addStretch(1)

        # 数据表
        box4 = QtWidgets.QGroupBox("实时数据（每秒刷新，超限标红）")
        v4 = QtWidgets.QVBoxLayout(box4)
        self.table = QtWidgets.QTableWidget(14, 9)
        self.table.setHorizontalHeaderLabels([
            "关节", "位置(°)", "软限位(°)", "电流(%额定)",
            "力矩(Nm)", "力矩(%额定)", "温度(℃)", "母线(V)", "状态"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.NoSelection)
        self.table.horizontalHeader().setStretchLastSection(True)
        for row, (name, _slave) in enumerate(shared_memory.JOINTS):
            self.table.setItem(row, 0, QtWidgets.QTableWidgetItem(name))
            lo, hi = _ui_soft_range(name)
            self.table.setItem(row, 2, QtWidgets.QTableWidgetItem(
                "%.1f～%.1f" % (lo, hi)))
            for col in range(9):
                if self.table.item(row, col) is None:
                    self.table.setItem(row, col, QtWidgets.QTableWidgetItem("—"))
        self.table.resizeColumnsToContents()
        v4.addWidget(self.table)
        right.addWidget(box4, 1)

        # 日志
        box5 = QtWidgets.QGroupBox("运行日志")
        v5 = QtWidgets.QVBoxLayout(box5)
        self.log_view = QtWidgets.QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        v5.addWidget(self.log_view)
        right.addWidget(box5, 1)
        return page

    def _build_command_tab(self):
        cfg = UI_CONFIG["command"]
        page = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(page)
        box = QtWidgets.QGroupBox(
            "在 %s 上执行指令" % arm_driver.DEFAULT_HOST)
        v = QtWidgets.QVBoxLayout(box)
        self.cmd_edit = QtWidgets.QPlainTextEdit(str(cfg["default"]))
        self.cmd_edit.setMaximumHeight(100)
        v.addWidget(self.cmd_edit)
        row = QtWidgets.QHBoxLayout()
        self.chk_mc_env = QtWidgets.QCheckBox("运控 ROS 环境")
        self.chk_mc_env.setChecked(True)
        self.spin_cmd_timeout = QtWidgets.QSpinBox()
        self.spin_cmd_timeout.setRange(1, 3600)
        self.spin_cmd_timeout.setValue(int(cfg["timeout_s"]))
        self.spin_cmd_timeout.setSuffix(" s")
        btn_run = QtWidgets.QPushButton("执行")
        btn_run.clicked.connect(self._run_command)
        btn_stop = QtWidgets.QPushButton("停止当前命令")
        btn_stop.clicked.connect(self._stop_command)
        row.addWidget(self.chk_mc_env)
        row.addWidget(QtWidgets.QLabel("超时"))
        row.addWidget(self.spin_cmd_timeout)
        row.addStretch(1)
        row.addWidget(btn_run)
        row.addWidget(btn_stop)
        v.addLayout(row)

        quick = QtWidgets.QHBoxLayout()
        for label, cmd in (
                ("运控状态", "timeout 8 ros2 topic echo /mc/robot_status --once"),
                ("动作服务", "timeout 8 ros2 action info %s" % arm_driver.ACTION),
                ("主站进程", "pgrep -af '[z]ioneer_etherkit' || true"),
                ("运控进程", "pgrep -af 'robot_app|hw_controller_manager|servo_motor' || true")):
            b = QtWidgets.QPushButton(label)
            b.clicked.connect(lambda _=False, c=cmd: self.cmd_edit.setPlainText(c))
            quick.addWidget(b)
        quick.addStretch(1)
        v.addLayout(quick)

        self.cmd_output = QtWidgets.QPlainTextEdit()
        self.cmd_output.setReadOnly(True)
        self.cmd_output.setMaximumBlockCount(4000)
        v.addWidget(self.cmd_output, 1)
        layout.addWidget(box, 1)
        return page
