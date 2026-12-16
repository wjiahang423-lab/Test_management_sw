#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""机械臂耐久测试上位机（PyQt5）。

功能：
  1. 一键完成「启动 EtherCAT 主站 → 伺服使能 → 启动运控」；
  2. 通过 ROS action 让双臂按 A/B 点位低速往复，速度比例可设  wangbo:目前已经改成读取 指定路径里面的YAML
  3. 每秒采集一次共享内存 PDO（位置/电流/力矩/温度/电压），保存为 txt；
  4. 界面实时显示 14 轴数据，可按软限位/电流/力矩/温度/电压阈值报红；
  5. 支持运行时长、倒计时停止、立即停止；
  6. 单独的「指令发送」页，可在 192.168.88.20 上执行 ROS/Shell 命令。

启动：
    python3 tools/arm_endurance_gui.py
    QT_QPA_PLATFORM=offscreen python3 tools/arm_endurance_gui.py --check-gui
"""

from __future__ import annotations

import datetime
import json
import logging
import math
import os
import re
import sys
import threading
import time
import traceback
from logging.handlers import RotatingFileHandler

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARM_DIR = os.path.join(ROOT, "scripts", "arm")
if ARM_DIR not in sys.path:
    sys.path.insert(0, ARM_DIR)

from PyQt5 import QtCore, QtGui, QtWidgets  # noqa: E402

import arm_driver  # noqa: E402
import arm_test  # noqa: E402
import shared_memory  # noqa: E402

from endurance_ui import (  # noqa: E402
    EnduranceUiMixin, ThresholdDialog, UI_CONFIG, META_MOVE_REL_DIR,
    META_MOVE_DISPLAY)

Qt = QtCore.Qt
# 打包后数据/log 放到可执行文件旁边，避免写入 PyInstaller 临时目录。
APP_ROOT = (os.path.dirname(os.path.abspath(sys.executable))
            if getattr(sys, "frozen", False) else ROOT)
DATA_DIR = os.path.join(APP_ROOT, "data", "endurance_gui")
THRESHOLD_FILE = os.path.join(DATA_DIR, "thresholds.json")
STALL_FILE = os.path.join(DATA_DIR, "stall.json")
LOG_FILE = os.path.join(DATA_DIR, "gui.log")
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except OSError:
    pass

ACTION_LOCATION_ARMS = {1: "left", 2: "right"}
ACTION_ARM_LABELS = {"left": "左", "right": "右"}
ACTION_FILE_MARK = "__ARM_ENDURANCE_ACTION_FILE__"

LOGGER = logging.getLogger("arm_endurance_gui")

# 默认跑合点位（rad）：来源 mc_task_manager jiyi1 左臂往返轨迹，右臂镜像
WAYPOINTS_LEFT = [
    [0.10, 0.20, 0.00, -1.57, 0.00, 0.00, 0.00],
    [-0.56, 0.87, -0.76, -0.83, 0.62, 0.56, 0.56],
]
WAYPOINTS_RIGHT = [
    [-0.10, 0.20, 0.00, 1.57, 0.00, 0.00, 0.00],
    [0.56, 0.87, 0.76, 0.83, -0.62, 0.56, 0.56],
]

DEFAULT_THRESHOLDS = {
    "enabled": True,
    "position_soft": True,
    "current_min_pct": -60.0,
    "current_max_pct": 60.0,
    "torque_min_pct": -80.0,
    "torque_max_pct": 80.0,
    "temp_min": -20.0,
    "temp_max": 75.0,
    "voltage_min": 44.0,
    "voltage_max": 52.0,
}

DEFAULT_STALL = dict(UI_CONFIG.get("stall", {
    "enabled": True,
    "timeout_s": 3.0,
    "move_deg": 0.03,
}))
DEFAULT_SPEED = float(UI_CONFIG["defaults"]["speed"])

# 已到位但动作结果迟迟不返回时的看门狗（防止 action client 挂死阻塞耐久循环）
ACTION_REACHED_TOL_DEG = 0.5
ACTION_REACHED_WAIT_S = 5.0

SOFT_LIMITS_DEG = {
    joint: (math.degrees(lo), math.degrees(hi))
    for joint, (lo, hi) in getattr(arm_driver, "SOFT_LIMITS",
                                   arm_driver.JOINT_LIMITS).items()
}
RATED_MOTOR_NM = [r * ratio for r, ratio in
                  zip(shared_memory.RATED_TORQUE, shared_memory.ARM_RATIO)]


def _setup_logging():
    if LOGGER.handlers:
        return
    try:
        handler = RotatingFileHandler(LOG_FILE, maxBytes=4 * 1024 * 1024,
                                      backupCount=3, encoding="utf-8")
    except Exception:
        handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False


def _load_thresholds():
    data = dict(DEFAULT_THRESHOLDS)
    try:
        with open(THRESHOLD_FILE, "r", encoding="utf-8") as fp:
            saved = json.load(fp)
        if isinstance(saved, dict):
            for key in data:
                if key not in saved:
                    continue
                if key in ("enabled", "position_soft"):
                    data[key] = bool(saved[key])
                else:
                    try:
                        data[key] = float(saved[key])
                    except (TypeError, ValueError):
                        pass
    except Exception:
        pass
    return data


def _save_thresholds(data):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(THRESHOLD_FILE, "w", encoding="utf-8") as fp:
            json.dump(data, fp, ensure_ascii=False, indent=2)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("保存阈值失败：%s", exc)


def _load_stall_settings():
    data = dict(DEFAULT_STALL)
    try:
        with open(STALL_FILE, "r", encoding="utf-8") as fp:
            saved = json.load(fp)
        if isinstance(saved, dict):
            if "enabled" in saved:
                data["enabled"] = bool(saved["enabled"])
            data["timeout_s"] = min(120.0, max(0.2, float(saved.get(
                "timeout_s", data["timeout_s"]))))
            data["move_deg"] = min(90.0, max(0.001, float(saved.get(
                "move_deg", data["move_deg"]))))
    except Exception:
        pass
    return data


def _save_stall_settings(data):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(STALL_FILE, "w", encoding="utf-8") as fp:
            json.dump(data, fp, ensure_ascii=False, indent=2)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("保存卡滞设置失败：%s", exc)


def _joint_number(name):
    return shared_memory.SLAVE_BY_NAME[name]


def _soft_range(name):
    return SOFT_LIMITS_DEG.get(_joint_number(name), (-180.0, 180.0))


def _check_item(item, name, th):
    """返回超限字段列表：position/current/torque/temp/voltage。"""
    if not th.get("enabled", True):
        return []
    red = []
    if th.get("position_soft", True):
        lo, hi = _soft_range(name)
        if not lo <= item["position_deg"] <= hi:
            red.append("position")
    if not th["current_min_pct"] <= item["current_pct"] <= th["current_max_pct"]:
        red.append("current")
    rated = RATED_MOTOR_NM[shared_memory.joint_index(name)] or 1.0
    torque_pct = item["motor_torque_nm"] / rated * 100.0
    if not th["torque_min_pct"] <= torque_pct <= th["torque_max_pct"]:
        red.append("torque")
    if not th["temp_min"] <= item["temperature_c"] <= th["temp_max"]:
        red.append("temp")
    if not th["voltage_min"] <= item["bus_voltage_v"] <= th["voltage_max"]:
        red.append("voltage")
    return red


def _meta_move_list_command():
    """列出并输出机器人上 meta_move 目录内的全部 YAML。"""
    return ('for f in "$HOME/%s"/*.yaml; do [ -f "$f" ] || continue; '
            'echo; echo "%s$f"; cat "$f"; done'
            % (META_MOVE_REL_DIR, ACTION_FILE_MARK))


def _split_action_output(text):
    """把带文件标记的 shell 输出拆成 [(path, yaml_text), ...]。"""
    files = []
    path = None
    lines = []
    for line in (text or "").splitlines():
        if line.startswith(ACTION_FILE_MARK):
            if path is not None:
                files.append((path, "\n".join(lines)))
            path = line[len(ACTION_FILE_MARK):].strip()
            lines = []
        elif path is not None:
            lines.append(line)
    if path is not None:
        files.append((path, "\n".join(lines)))
    return files


def _repair_yaml_flow_indent(text):
    """修复 `goals:` 后的 flow 序列与 key 同缩进导致的 YAML 语法错误。"""
    lines = text.splitlines()
    repaired = list(lines)
    changed = False
    i = 0
    while i < len(lines):
        match = re.match(r"^(\s*)([A-Za-z_][\w-]*):\s*(?:#.*)?$", lines[i])
        if not match:
            i += 1
            continue
        key_indent = len(match.group(1))
        j = i + 1
        while j < len(lines) and (not lines[j].strip() or
                                  lines[j].lstrip().startswith("#")):
            j += 1
        if j >= len(lines):
            break
        stripped = lines[j].lstrip()
        if not stripped.startswith(("[", "{")):
            i += 1
            continue
        value_indent = len(lines[j]) - len(stripped)
        if value_indent > key_indent:
            i += 1
            continue
        depth = 0
        started = False
        in_single = in_double = False
        escape = False
        end = j
        for k in range(j, len(lines)):
            for char in lines[k]:
                if in_single:
                    if char == "'":
                        in_single = False
                    continue
                if in_double:
                    if escape:
                        escape = False
                    elif char == "\\":
                        escape = True
                    elif char == '"':
                        in_double = False
                    continue
                if char == "'":
                    in_single = True
                elif char == '"':
                    in_double = True
                elif char in "[{":
                    depth += 1
                    started = True
                elif char in "]}":
                    depth -= 1
            end = k
            if started and depth <= 0:
                break
        pad = key_indent + 2 - value_indent
        if pad > 0:
            for k in range(j, end + 1):
                if repaired[k].strip():
                    repaired[k] = " " * pad + repaired[k]
            changed = True
        i = end + 1
    return "\n".join(repaired) if changed else text


def _yaml_error_text(exc):
    text = str(exc).strip()
    return text.splitlines()[0] if text else type(exc).__name__


def _load_action_yaml(text):
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        repaired = _repair_yaml_flow_indent(text)
        if repaired != text:
            try:
                return yaml.safe_load(repaired)
            except yaml.YAMLError:
                pass
        raise ValueError("YAML 格式错误：%s" % _yaml_error_text(exc))


def _joint_values(values, label):
    if not isinstance(values, (list, tuple)) or len(values) != arm_driver.ARM_JOINTS:
        raise ValueError("%s 必须是 %d 个关节角" % (label, arm_driver.ARM_JOINTS))
    result = []
    for value in values:
        if (isinstance(value, bool) or
                not isinstance(value, (int, float)) or
                not math.isfinite(float(value))):
            raise ValueError("%s 含非数值" % label)
        result.append(float(value))
    return result


def _parse_action_yaml(path, text):
    """解析 MetaMove YAML，返回 {file,path,arm,location,goals,move_type}。"""
    data = _load_action_yaml(text)
    if not isinstance(data, dict):
        raise ValueError("不是 YAML 对象")
    request = data.get("request")
    if not isinstance(request, dict):
        raise ValueError("缺少 request")
    try:
        location = int(request.get("component_location"))
    except (TypeError, ValueError):
        raise ValueError("component_location 不是整数")
    arm = ACTION_LOCATION_ARMS.get(location)
    if arm is None:
        raise ValueError("component_location=%s 不是左/右臂动作" % location)

    move_type = str(request.get("move_type", "") or "")
    raw_goals = request.get("goals")
    if raw_goals is not None:
        if not isinstance(raw_goals, (list, tuple)) or not raw_goals:
            raise ValueError("goals 为空")
        if isinstance(raw_goals[0], (int, float)):
            raw_goals = [raw_goals]
        goals = [_joint_values(wp, "goals[%d]" % i)
                 for i, wp in enumerate(raw_goals)]
    elif "goal" in request:
        raw_goal = request.get("goal")
        if (move_type == "end_effector_pose_in_cartesian_space" or
                (isinstance(raw_goal, (list, tuple)) and len(raw_goal) == 6)):
            raise ValueError("笛卡尔位姿动作需要 IK，无法直接关节执行")
        goals = [_joint_values(raw_goal, "goal")]
    else:
        raise ValueError("缺少 goal/goals")

    return {
        "file": os.path.basename(path),
        "path": path,
        "arm": arm,
        "location": location,
        "move_type": move_type,
        "goals": goals,
        "goal": goals[0],
    }


class RuntimeState(object):
    def __init__(self):
        self.stop_event = threading.Event()
        self.lock = threading.RLock()
        self.motion_active = False
        self.motion_started_at = 0.0
        self.motion_target = None
        self.motion_seq = 0
        self.cycle = 0
        self.calibrated = {}
        self.torque_zero = [0.0] * (2 * shared_memory.DOF)
        self.cancel_requested = False
        self.stall_reported = False
        self.stop_reason = ""
        self.action_reached_abort = False
        self.action_cancel_event = threading.Event()

    def set_motion(self, active):
        with self.lock:
            self.motion_active = bool(active)
            if active:
                self.motion_started_at = time.time()

    def start_motion(self, left, right):
        with self.lock:
            self.motion_active = True
            self.motion_started_at = time.time()
            self.motion_target = (list(left), list(right))
            self.motion_seq += 1
            self.action_reached_abort = False
            self.action_cancel_event.clear()

    def finish_motion(self):
        with self.lock:
            self.motion_active = False
            self.motion_target = None

    def next_cycle(self):
        with self.lock:
            self.cycle += 1
            return self.cycle


class ActionLoadThread(QtCore.QThread):
    loaded = QtCore.pyqtSignal(list, list)
    failed = QtCore.pyqtSignal(str)

    def __init__(self, driver, parent=None):
        super(ActionLoadThread, self).__init__(parent)
        self.driver = driver

    def cancel(self):
        try:
            self.driver.request_cancel()
        except Exception:
            pass

    def run(self):
        try:
            rc, out, err = self.driver.run(_meta_move_list_command(), timeout=20)
            if rc != 0:
                raise arm_driver.ArmDriverError(
                    (err or out).strip() or "读取动作目录失败")
            actions = []
            skipped = []
            for path, text in _split_action_output(out):
                try:
                    actions.append(_parse_action_yaml(path, text))
                except Exception as exc:  # noqa: BLE001
                    skipped.append("%s（%s）" % (os.path.basename(path), exc))
            actions.sort(key=lambda item: (item["arm"], item["file"]))
            self.loaded.emit(actions, skipped)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))
        finally:
            self.driver.close()


class SampleThread(QtCore.QThread):
    log = QtCore.pyqtSignal(str)
    sample = QtCore.pyqtSignal(object)
    file_ready = QtCore.pyqtSignal(str)
    stall = QtCore.pyqtSignal(str)
    failed = QtCore.pyqtSignal(str)
    stopped = QtCore.pyqtSignal()

    def __init__(self, driver, thresholds, state, interval=0.1,
                 stall_settings=None, parent=None):
        super(SampleThread, self).__init__(parent)
        self.driver = driver
        self.thresholds = dict(thresholds)
        self.state = state
        self.interval = max(0.05, float(interval))
        self.stall_settings = dict(stall_settings or DEFAULT_STALL)
        self._stop = threading.Event()
        self._stream = None
        self._file = None
        self._file_path = ""
        self._last_log = 0.0
        self._last_seq = -1
        self._best_remaining = None
        self._stall_cal_warned = False
        self._reached_seq = -1
        self._reached_since = None
        self._last_move_time = time.time()
        self._sample_no = 0
        self._last_emit = 0.0
        self._errors = 0
        self._started = time.time()

    def stop(self):
        self._stop.set()

    def set_stall_settings(self, settings):
        self.stall_settings = dict(settings or DEFAULT_STALL)

    def _open_file(self):
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        self._file_path = os.path.join(DATA_DIR, "endurance_%s.txt" % stamp)
        self._file = open(self._file_path, "a", encoding="utf-8")
        self._file.write("# 机械臂耐久测试数据\n")
        self._file.write("# 开始时间: %s\n"
                         % datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        self._file.write("# 采样周期: 1.0 s\n")
        self._file.write("# 关节: L1..L7, R1..R7\n")
        self._file.flush()
        self.file_ready.emit(self._file_path)

    def _close_file(self):
        if self._file is not None:
            try:
                self._file.flush()
                self._file.close()
            except Exception:
                pass
            self._file = None

    def _open_stream(self):
        self._stream = shared_memory.open_stream(self.driver, interval=self.interval)

    def _cancel_motion(self):
        try:
            d = arm_driver.ArmDriver(
                host=self.driver.host, port=self.driver.port,
                user=self.driver.user, password=self.driver.password,
                connect_timeout=self.driver.connect_timeout,
                cmd_timeout=self.driver.cmd_timeout)
            try:
                d.cancel_motion()
            finally:
                d.close()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("动作取消失败：%s", exc)
        finally:
            self.state.action_cancel_event.set()

    def _check_action_completion(self, data):
        """到位后 action client 长时间不返回时，取消该 goal 让循环继续。"""
        if not data:
            return
        now = time.time()
        positions = {name: float(item["position_deg"])
                     for name, item in data.items()}
        with self.state.lock:
            active = self.state.motion_active
            target = self.state.motion_target
            seq = int(self.state.motion_seq)
            calibrated = bool(self.state.calibrated)
            reported = self.state.stall_reported
            already = self.state.action_reached_abort
        if not active or not target or not calibrated or reported:
            self._reached_since = None
            return
        if seq != self._reached_seq:
            self._reached_seq = seq
            self._reached_since = None
        remaining = self._stall_remaining(target, positions)
        worst = max(remaining.values()) if remaining else 0.0
        if worst > ACTION_REACHED_TOL_DEG:
            self._reached_since = None
            return
        if self._reached_since is None:
            self._reached_since = now
            return
        if already or now - self._reached_since < ACTION_REACHED_WAIT_S:
            return
        with self.state.lock:
            if self.state.action_reached_abort:
                return
            self.state.action_reached_abort = True
            self.state.action_cancel_event.clear()
        self.log.emit("目标位已到达，但动作结果 %.0f 秒未返回，"
                      "取消当前 goal 并继续" % ACTION_REACHED_WAIT_S)
        LOGGER.warning("动作到位后未返回结果，主动取消 goal")
        threading.Thread(target=self._cancel_motion, daemon=True).start()

    @staticmethod
    def _stall_remaining(target, positions):
        remaining = {}
        for index, (name, _slave) in enumerate(shared_memory.JOINTS):
            target_rad = target[0][index] if index < 7 else target[1][index - 7]
            target_deg = math.degrees(float(target_rad))
            remaining[name] = abs(target_deg - positions.get(name, target_deg))
        return remaining

    def _check_stall(self, data):
        """目标位仍有明显距离、但误差长时间不下降时才判定卡滞。

        目标位与当前位置接近（已到位/保持动作）时不判定，避免假卡滞；
        振动导致的微小位置抖动不会误判为“有进展”。
        """
        if not data:
            return
        try:
            now = time.time()
            positions = {name: float(item["position_deg"])
                         for name, item in data.items()}
            settings = self.stall_settings
            with self.state.lock:
                enabled = bool(settings.get("enabled", True))
                active = self.state.motion_active
                target = self.state.motion_target
                seq = int(self.state.motion_seq)
                started = float(self.state.motion_started_at)
                reported = self.state.stall_reported
                calibrated = bool(self.state.calibrated)
            if not enabled or not active or reported or not target:
                self._last_seq = seq
                self._best_remaining = None
                return
            if not calibrated:
                self._last_seq = seq
                self._best_remaining = None
                if not self._stall_cal_warned:
                    self._stall_cal_warned = True
                    self.log.emit("位置零点未标定，卡滞保护暂不判定")
                return
            if seq != self._last_seq:
                self._last_seq = seq
                self._last_move_time = now
                self._best_remaining = None

            move_deg = max(0.001, float(settings.get("move_deg", 0.03)))
            timeout_s = max(0.2, float(settings.get("timeout_s", 3.0)))
            remaining = self._stall_remaining(target, positions)
            # 目标附近 0.5° 内视为已到位，避免末端残差造成假卡滞。
            moving = [name for name, value in remaining.items()
                      if value > max(move_deg, 0.5)]
            if not moving:
                self._last_move_time = now
                self._best_remaining = 0.0
                return

            worst = max(remaining[name] for name in moving)
            if self._best_remaining is None:
                self._best_remaining = worst
                self._last_move_time = now
                return
            if worst < self._best_remaining - move_deg:
                # 目标误差已明显下降，视为有进展；振动不会触发此分支。
                self._best_remaining = worst
                self._last_move_time = now
                return

            quiet = now - max(self._last_move_time, started)
            if quiet <= timeout_s:
                return
            with self.state.lock:
                if self.state.stall_reported:
                    return
                self.state.stall_reported = True
                self.state.stop_event.set()
                self.state.stop_reason = "卡滞保护"
            reason = (
                "卡滞保护：仍有 %d 个关节偏离目标，最大偏差 %.2f°，"
                "%.1f 秒内未下降超过 %.3f°（疑似卡滞或目标位无法到达），已停止"
                % (len(moving), worst, quiet, move_deg))
            LOGGER.warning(reason)
            self.stall.emit(reason)
            threading.Thread(target=self._cancel_motion, daemon=True).start()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("卡滞判定异常（已忽略本次判定）：%s", exc)

    def _write_sample(self, data, red_map):
        if self._file is None:
            self._open_file()
        ts = datetime.datetime.now().strftime("%Y/%m/%d %H:%M:%S:%f")[:-3]
        with self.state.lock:
            cycle = self.state.cycle
        for name, _slave in shared_memory.JOINTS:
            item = data.get(name)
            if not item:
                continue
            red = red_map.get(name, [])
            record = {
                "节点地址": shared_memory.SLAVE_BY_NAME[name],
                "关节": name,
                "循环次数": cycle,
                "data": {
                    "温度(m℃)": item["temperature"],
                    "母线电压(mV)": item["bus_voltage"],
                    "转矩(Nm)": round(item["sensor_torque_nm"], 4),
                    "当前速度(rpm)": item["speed_given"],
                    "错误码": item["error_code"],
                    "状态字": item["status_word"],
                    "力矩电压1(mV)": item["analog1"],
                    "力矩电压2(mV)": item["analog2"],
                    "电流环输入": item["current_input"],
                    "电机转矩反馈(Nm)": round(item["motor_torque_nm"], 3),
                    "电流(%额定)": round(item["current_pct"], 2),
                    "当前位置(度)": round(item["position_deg"], 3),
                    "阈值状态": ("超限:" + ",".join(red)) if red else "OK",
                },
            }
            self._file.write("%s %s\n" % (ts, json.dumps(record, ensure_ascii=False)))
        self._file.flush()

    def run(self):
        self._started = time.time()
        try:
            self._open_file()
            while not self._stop.is_set():
                try:
                    if self._stream is None:
                        self._open_stream()
                    frame = self._stream.read(timeout=3.0)
                    if frame is None:
                        continue
                    with self.state.lock:
                        calibrated = dict(self.state.calibrated)
                        zeros = list(self.state.torque_zero)
                    data = shared_memory.iter_joint_data(
                        frame, zero=zeros, calibrated=calibrated)
                    self._errors = 0
                    red_map = {}
                    for name, item in data.items():
                        try:
                            red_map[name] = _check_item(item, name, self.thresholds)
                        except Exception as exc:  # noqa: BLE001
                            red_map[name] = []
                            if time.time() - self._last_log > 3.0:
                                self._last_log = time.time()
                                self.log.emit("阈值判定异常（忽略该关节）：%s" % exc)
                    self._check_action_completion(data)
                    self._check_stall(data)

                    now = time.time()
                    if now - self._last_emit >= 1.0:
                        self._last_emit = now
                        self._sample_no += 1
                        try:
                            self._write_sample(data, red_map)
                        except Exception as exc:  # noqa: BLE001
                            LOGGER.warning("写入数据文件失败：%s", exc)
                            self.log.emit("写入数据文件失败，已重建文件：%s" % exc)
                            self._close_file()
                        self.sample.emit({
                            "ts": datetime.datetime.now().strftime("%H:%M:%S"),
                            "no": self._sample_no,
                            "data": data,
                            "red": red_map,
                        })
                except Exception as exc:  # noqa: BLE001
                    self._errors += 1
                    LOGGER.warning("PDO 采集异常(%d)：%s", self._errors, exc)
                    if time.time() - self._last_log > 3.0:
                        self._last_log = time.time()
                        self.log.emit("采集异常，正在重连：%s" % exc)
                    try:
                        if self._stream is not None:
                            self._stream.stop()
                    except Exception:
                        pass
                    self._stream = None
                    if (self._errors >= 8 and
                            time.time() - self._started > 120.0):
                        self.failed.emit("共享内存连续读取失败：%s" % exc)
                        break
                    self._stop.wait(2.0)
        except Exception:  # noqa: BLE001
            self.failed.emit(traceback.format_exc())
        finally:
            self._close_file()
            try:
                if self._stream is not None:
                    self._stream.stop()
            except Exception:
                pass
            self.stopped.emit()


class MotionThread(QtCore.QThread):
    log = QtCore.pyqtSignal(str)
    status = QtCore.pyqtSignal(str)
    ready = QtCore.pyqtSignal(object)
    error = QtCore.pyqtSignal(str)
    done = QtCore.pyqtSignal(str)

    def __init__(self, driver, state, options, parent=None):
        super(MotionThread, self).__init__(parent)
        self.driver = driver
        self.state = state
        self.options = dict(options)
        self._initial_deg = []

    def _cancel(self):
        with self.state.lock:
            if self.state.cancel_requested:
                return
            self.state.cancel_requested = True
        try:
            d = arm_driver.ArmDriver(
                host=self.driver.host, port=self.driver.port,
                user=self.driver.user, password=self.driver.password,
                connect_timeout=self.driver.connect_timeout,
                cmd_timeout=self.driver.cmd_timeout)
            try:
                d.cancel_motion()
            finally:
                d.close()
        except Exception as exc:  # noqa: BLE001
            self.log.emit("取消动作失败：%s" % exc)

    def _sleep(self, seconds):
        end = time.time() + float(seconds)
        while time.time() < end and not self.state.stop_event.is_set():
            time.sleep(min(0.2, end - time.time()))

    def _finish_reached_abort(self):
        """等待到位后的取消动作结束，避免误取消下一个 goal。"""
        if not self.state.action_cancel_event.wait(30.0):
            self.log.emit("到位后取消动作等待超时，继续下一个目标")
            return
        self.log.emit("目标位已到达但动作结果未返回，已取消当前 goal，继续循环")

    def _calibrate(self, positions):
        angles_deg = [math.degrees(float(v)) for v in positions]
        self._initial_deg = angles_deg
        try:
            stream = shared_memory.open_stream(self.driver, interval=0.1)
            try:
                frame = stream.read(timeout=6.0)
            finally:
                stream.stop()
            if frame:
                with self.state.lock:
                    self.state.calibrated = shared_memory.calibrate_positions(
                        frame, angles_deg)
                self.log.emit("已用 ROS 当前角度标定共享内存位置零点")
        except Exception as exc:  # noqa: BLE001
            self.log.emit("位置零点标定失败（角度按编码器原值显示）：%s" % exc)
        self.ready.emit(angles_deg)
        time.sleep(1.0)

    def _check_waypoints(self, left_points, right_points):
        for start, points in ((1, left_points), (8, right_points)):
            for wp in points:
                for i, value in enumerate(wp):
                    lo, hi = arm_driver.JOINT_LIMITS[start + i]
                    if not lo <= float(value) <= hi:
                        raise arm_driver.ArmDriverError(
                            "点位超出软限位：J%d=%.3f rad（允许 %.3f～%.3f）"
                            % (start + i, float(value), lo, hi))

    def run(self):
        reason = "正常结束"
        ok = False
        try:
            self.status.emit("连接机器人 ...")
            self.driver.connect()
            try:
                rc, out, err = self.driver.run(
                    "cat /etc/servo/config/torque_sensor_zero.yaml 2>/dev/null",
                    timeout=8)
                if rc == 0 and out.strip():
                    with self.state.lock:
                        self.state.torque_zero = shared_memory.read_torque_zero_file(out)
                    self.log.emit("已读取力矩传感器零点标定")
            except Exception as exc:  # noqa: BLE001
                self.log.emit("读取力矩零点失败（按 0 处理）：%s" % exc)
            if self.options.get("start_master", True):
                self.status.emit("启动 EtherCAT 主站 ...")
                self.driver.start_master_only()
                self.log.emit("EtherCAT 主站已就绪")
            if self.options.get("enable", True):
                self.status.emit("伺服使能 ...")
                import arm_enable
                arm_enable.stop_enable_all()
                n = arm_enable.start_enable_all()
                self.log.emit("已下发 %d 轴使能，等待 0x1237 ..." % n)
                ready = arm_test.wait_enable_ready(expected="0x1237", timeout=90)
                self.log.emit("使能就绪：%d 轴 0x1237" % ready)
            if self.options.get("start_motion", True):
                self.status.emit("启动运控 ...")
                self.driver.start_motion_control(start_master=False)
                self.log.emit("运控启动完成")
            else:
                servers = self.driver.action_server_count(
                    arm_driver.ACTION, timeout=15)
                self.log.emit("动作服务 server=%s" % servers)
                if servers <= 0:
                    raise arm_driver.ArmDriverError(
                        "动作服务 %s 未就绪，请先启动运控" % arm_driver.ACTION)

            positions = self.driver.joint_positions_all()
            if len(positions) != 14:
                raise arm_driver.ArmDriverError(
                    "读取 14 轴位置失败：%r" % (positions,))
            self._calibrate(positions)
            action = self.options.get("action")
            send_arm = None
            if action:
                left_start = [float(v) for v in positions[:7]]
                right_start = [float(v) for v in positions[7:]]
                goals = [list(g) for g in action.get("goals") or
                         [action["goal"]]]
                send_arm = action["arm"]
                start_pose = left_start if send_arm == "left" else right_start
                base = 1 if send_arm == "left" else 8
                start_ok = all(
                    arm_driver.JOINT_LIMITS[base + i][0] <= value <=
                    arm_driver.JOINT_LIMITS[base + i][1]
                    for i, value in enumerate(start_pose))
                moving_points = ([start_pose] if start_ok else []) + goals
                if send_arm == "left":
                    left_points = moving_points
                    right_points = [right_start] * len(moving_points)
                    check_left, check_right = goals, []
                else:
                    left_points = [left_start] * len(moving_points)
                    right_points = moving_points
                    check_left, check_right = [], goals
                action_label = "%s（%s臂，%d 段）" % (
                    action["file"], ACTION_ARM_LABELS[send_arm], len(goals))
                cycle_text = "按动作轨迹循环"
                if not start_ok:
                    self.log.emit("当前%s臂起始位超出软限位，"
                                  "动作序列不插入起始位" % ACTION_ARM_LABELS[send_arm])
            else:
                left_points = WAYPOINTS_LEFT
                right_points = WAYPOINTS_RIGHT
                check_left, check_right = WAYPOINTS_LEFT, WAYPOINTS_RIGHT
                action_label = "内置 A/B 点位"
                cycle_text = "在起始位与目标位之间往复"
            # 只校验要下发的目标点位；当前起始位即使超出软限位也允许保持。
            self._check_waypoints(check_left, check_right)
            self.status.emit("运行中")
            speed = float(self.options.get("speed", DEFAULT_SPEED))
            dwell = float(self.options.get("dwell", 1.0))
            self.log.emit("开始耐久测试：%s，速度比例 %.2f，停留 %.1f s，%s"
                          % (action_label, speed, dwell, cycle_text))

            index = 0
            while not self.state.stop_event.is_set():
                left = list(left_points[index])
                right = list(right_points[index])
                self.state.start_motion(left, right)
                reached_abort = False
                try:
                    if send_arm == "left":
                        self.driver.send_arm_goal(
                            "left", left, speed=speed, timeout=180.0)
                    elif send_arm == "right":
                        self.driver.send_arm_goal(
                            "right", right, speed=speed, timeout=180.0)
                    else:
                        self.driver.send_dual_arm_goal(
                            left, right, speed=speed, timeout=180.0)
                except Exception:  # noqa: BLE001
                    with self.state.lock:
                        reached_abort = self.state.action_reached_abort
                        self.state.action_reached_abort = False
                    if reached_abort:
                        self._finish_reached_abort()
                    elif self.state.stop_event.is_set():
                        break
                    else:
                        raise
                else:
                    with self.state.lock:
                        reached_abort = self.state.action_reached_abort
                        self.state.action_reached_abort = False
                    if reached_abort:
                        self._finish_reached_abort()
                finally:
                    self.state.finish_motion()
                cycle = self.state.next_cycle()
                self.log.emit("完成第 %d 个循环（点位 %d/%d）" % (
                    cycle, index + 1, len(left_points)))
                index = (index + 1) % len(left_points)
                self._sleep(dwell)
            reason = "已停止"
            ok = True
        except Exception as exc:  # noqa: BLE001
            reason = "异常：%s" % exc
            self.error.emit(traceback.format_exc())
            self._cancel()
        finally:
            with self.state.lock:
                self.state.motion_active = False
                self.state.motion_target = None
                stop_reason = self.state.stop_reason
            self.status.emit("收尾 ...")
            # 仅倒计时正常结束时回起始位；手动停止/卡滞/异常时不擅自再动。
            if (self.options.get("return_home", True) and
                    stop_reason == "倒计时结束" and
                    not self.state.stall_reported and self._initial_deg):
                left = [math.radians(v) for v in self._initial_deg[:7]]
                right = [math.radians(v) for v in self._initial_deg[7:]]
                left_ok = all(
                    arm_driver.JOINT_LIMITS[1 + i][0] <= value <=
                    arm_driver.JOINT_LIMITS[1 + i][1]
                    for i, value in enumerate(left))
                right_ok = all(
                    arm_driver.JOINT_LIMITS[8 + i][0] <= value <=
                    arm_driver.JOINT_LIMITS[8 + i][1]
                    for i, value in enumerate(right))
                self.state.start_motion(left, right)
                try:
                    if left_ok and right_ok:
                        self.log.emit("返回起始位 ...")
                        self.driver.send_dual_arm_goal(
                            left, right, speed=0.05, timeout=180.0)
                    elif left_ok:
                        self.log.emit("返回左臂起始位 ...")
                        self.driver.send_arm_goal(
                            "left", left, speed=0.05, timeout=180.0)
                    elif right_ok:
                        self.log.emit("返回右臂起始位 ...")
                        self.driver.send_arm_goal(
                            "right", right, speed=0.05, timeout=180.0)
                    else:
                        self.log.emit("起始位超出软限位，跳过返回起始位")
                except Exception as exc:  # noqa: BLE001
                    self.log.emit("返回起始位失败：%s" % exc)
                finally:
                    self.state.finish_motion()
            if self.options.get("stop_motion", False):
                try:
                    self.driver.stop_motion_control(stop_master=False, force=True)
                    self.log.emit("运控已停止")
                except Exception as exc:  # noqa: BLE001
                    self.log.emit("停止运控失败：%s" % exc)
            if self.options.get("stop_master", False):
                try:
                    self.driver.stop_master_only()
                    self.log.emit("EtherCAT 主站已停止")
                except Exception as exc:  # noqa: BLE001
                    self.log.emit("停止主站失败：%s" % exc)
            try:
                self.driver.close()
            except Exception:
                pass
            self.done.emit(reason if not ok else "已停止")


class CommandThread(QtCore.QThread):
    output = QtCore.pyqtSignal(str)
    error = QtCore.pyqtSignal(str)

    def __init__(self, driver, command, use_mc, timeout=60.0, parent=None):
        super(CommandThread, self).__init__(parent)
        self.driver = driver
        self.command = command
        self.use_mc = use_mc
        self.timeout = float(timeout)

    def run(self):
        try:
            if self.use_mc:
                rc, out, err = self.driver.mc(self.command, timeout=self.timeout)
            else:
                rc, out, err = self.driver.run(self.command, timeout=self.timeout)
            text = "rc=%d\n--- stdout ---\n%s\n--- stderr ---\n%s" % (
                rc, out, err)
            self.output.emit(text.strip())
        except Exception:  # noqa: BLE001
            self.error.emit(traceback.format_exc())
        finally:
            self.driver.close()


class MainWindow(EnduranceUiMixin, QtWidgets.QMainWindow):
    def __init__(self):
        super(MainWindow, self).__init__()
        _setup_logging()
        self.setWindowTitle(str(UI_CONFIG["window"]["title"]))
        self.resize(int(UI_CONFIG["window"]["width"]),
                    int(UI_CONFIG["window"]["height"]))
        self.thresholds = _load_thresholds()
        self.stall_settings = _load_stall_settings()
        self.state = RuntimeState()
        self.running = False
        self.motion_thread = None
        self.sample_thread = None
        self.command_thread = None
        self.action_thread = None
        self.actions = []
        self.motion_driver = None
        self.sample_driver = None
        self.command_driver = None
        self._remaining = 0
        self._countdown_total = 0
        self._start_time = 0
        self._last_file = ""
        self._latest_payload = None
        self._stopping = False
        self._warning_box = None

        self._build_ui()
        self._apply_threshold_summary()
        self._apply_stall_summary()

        self.timers = QtCore.QTimer(self)
        self.timers.setInterval(1000)
        self.timers.timeout.connect(self._on_tick)

        old_hook = sys.excepthook

        def _hook(exc_type, value, tb):
            text = "".join(traceback.format_exception(exc_type, value, tb))
            LOGGER.error("界面异常：\n%s", text)
            try:
                self._append_log("!!! 界面异常：%s" % value)
            except Exception:
                pass
            old_hook(exc_type, value, tb)

        sys.excepthook = _hook

    # ── 日志/状态 ─────────────────────────────────────────────────────────
    def _append_log(self, text):
        stamp = datetime.datetime.now().strftime("%H:%M:%S")
        self.log_view.appendPlainText("[%s] %s" % (stamp, text))
        LOGGER.info(text)

    def _set_status(self, text, color="#333"):
        self.status_label.setText(text)
        self.status_label.setStyleSheet("font-weight:bold;color:%s;" % color)

    def _apply_threshold_summary(self):
        th = self.thresholds
        if not th.get("enabled", True):
            text = "阈值：未启用"
        else:
            text = ("阈值：电流 %.0f～%.0f%%，力矩 %.0f～%.0f%%，"
                    "温度 %.0f～%.0f℃，电压 %.1f～%.1fV，角度按软限位"
                    % (th["current_min_pct"], th["current_max_pct"],
                       th["torque_min_pct"], th["torque_max_pct"],
                       th["temp_min"], th["temp_max"],
                       th["voltage_min"], th["voltage_max"]))
        self.btn_threshold.setToolTip(text)

    def _apply_stall_summary(self, status="", color="#666"):
        settings = self.stall_settings
        if not settings.get("enabled", True):
            base = "卡滞保护：未启用"
        else:
            base = ("卡滞保护：目标误差 %.1f 秒内未下降超过 %.3f° 时自动停止"
                    % (settings["timeout_s"], settings["move_deg"]))
        text = ("%s\n%s" % (status, base)) if status else base
        self.lbl_stall_status.setText(text)
        self.lbl_stall_status.setStyleSheet("color:%s;" % color)

    def _on_stall_settings_changed(self, *_args):
        try:
            self.stall_settings = {
                "enabled": self.chk_stall.isChecked(),
                "timeout_s": max(0.2, float(self.spin_stall_timeout.value())),
                "move_deg": max(0.001, float(self.spin_stall_move.value())),
            }
            _save_stall_settings(self.stall_settings)
            if self.sample_thread is not None:
                self.sample_thread.set_stall_settings(self.stall_settings)
            self._apply_stall_summary()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("更新卡滞设置失败：%s", exc)

    def _edit_thresholds(self):
        dlg = ThresholdDialog(self.thresholds, self)
        if dlg.exec_() == QtWidgets.QDialog.Accepted:
            self.thresholds = dlg.values()
            _save_thresholds(self.thresholds)
            self._apply_threshold_summary()
            if self.sample_thread is not None:
                self.sample_thread.thresholds = dict(self.thresholds)
            self._append_log("阈值已更新")

    def _open_data_dir(self):
        QtGui.QDesktopServices.openUrl(
            QtCore.QUrl.fromLocalFile(os.path.abspath(DATA_DIR)))

    def _export_markdown(self):
        payload = self._latest_payload
        if not payload:
            QtWidgets.QMessageBox.information(self, "提示", "还没有采集到数据")
            return
        data = payload.get("data") or {}
        red_map = payload.get("red") or {}
        label_map = {"position": "角度", "current": "电流", "torque": "力矩",
                     "temp": "温度", "voltage": "电压"}
        lines = [
            "# 耐久测试共享内存采样",
            "",
            "- 采样时间：%s" % payload.get("ts", ""),
            "- 样本序号：%s" % payload.get("no", ""),
            "- 数据文件：`%s`" % (self._last_file or "-"),
            "",
            "| 关节 | 位置(°) | 软限位(°) | 电流(%额定) | 力矩(Nm) | "
            "力矩(%额定) | 温度(℃) | 母线(V) | 阈值状态 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for name, _slave in shared_memory.JOINTS:
            item = data.get(name)
            if not item:
                continue
            lo, hi = _soft_range(name)
            rated = RATED_MOTOR_NM[shared_memory.joint_index(name)] or 1.0
            red = red_map.get(name, [])
            status = "OK" if not red else "超限:" + ",".join(
                label_map.get(f, f) for f in red)
            lines.append(
                "| %s | %.3f | %.1f～%.1f | %.2f | %.3f | %.1f | %.2f | %.3f | %s |"
                % (name, item["position_deg"], lo, hi, item["current_pct"],
                   item["motor_torque_nm"], item["motor_torque_nm"] / rated * 100.0,
                   item["temperature_c"], item["bus_voltage_v"], status))
        lines += ["", "字段换算见 `docs/共享内存数据说明.md`。", ""]
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(DATA_DIR, "shm_%s.md" % stamp)
        try:
            with open(path, "w", encoding="utf-8") as fp:
                fp.write("\n".join(lines))
        except Exception as exc:  # noqa: BLE001
            QtWidgets.QMessageBox.critical(self, "导出失败", str(exc))
            return
        self._append_log("已导出 Markdown：%s" % path)
        QtWidgets.QMessageBox.information(self, "导出完成", path)

    # ── 动作选择 ──────────────────────────────────────────────────────────
    def _on_action_changed(self, _index):
        action = self.combo_action.currentData()
        if not action:
            self.lbl_action_info.setText(
                "使用内置 A/B 点位：左臂/右臂按原硬编码轨迹往复。")
            return
        goals = action.get("goals") or [action["goal"]]
        goal = ", ".join("%.3f" % v for v in goals[0])
        self.lbl_action_info.setText(
            "%s · %s臂 · %s · %d 段 · 首段=[%s] rad" % (
                action["path"], ACTION_ARM_LABELS[action["arm"]],
                action.get("move_type") or "joint", len(goals), goal))

    def _refresh_actions(self):
        if self.running:
            self._append_log("测试运行中，暂不刷新动作列表")
            return
        if self.action_thread is not None:
            return
        self.btn_refresh_actions.setEnabled(False)
        self.lbl_action_info.setText("正在从机器人读取动作列表 ...")
        driver = arm_driver.ArmDriver(**self._driver_kwargs())
        self.action_thread = ActionLoadThread(driver, self)
        self.action_thread.loaded.connect(self._on_actions_loaded)
        self.action_thread.failed.connect(self._on_actions_failed)
        self.action_thread.finished.connect(self._on_actions_thread_finished)
        self.action_thread.start()

    def _on_actions_loaded(self, actions, skipped):
        selected = self.combo_action.currentData()
        selected_file = selected.get("file") if selected else None
        self.actions = list(actions)
        self.combo_action.blockSignals(True)
        try:
            self.combo_action.clear()
            self.combo_action.addItem(
                "内置 A/B 点位（默认，左右臂按内置轨迹往复）", None)
            for action in self.actions:
                self.combo_action.addItem(
                    "%s  [%s臂, %d段]" % (
                        action["file"], ACTION_ARM_LABELS[action["arm"]],
                        len(action.get("goals") or [action.get("goal")])),
                    action)
            if selected_file:
                for i in range(1, self.combo_action.count()):
                    item = self.combo_action.itemData(i)
                    if item and item.get("file") == selected_file:
                        self.combo_action.setCurrentIndex(i)
                        break
        finally:
            self.combo_action.blockSignals(False)
        self._on_action_changed(self.combo_action.currentIndex())
        if self.actions:
            self._append_log("已读取 %d 个 MetaMove 动作" % len(self.actions))
        else:
            self._append_log("动作目录中没有可用的左右臂 MetaMove YAML")
            self.lbl_action_info.setText(
                "没有读取到可用的左右臂动作。目录：%s/。" % META_MOVE_DISPLAY)
        for item in skipped:
            self._append_log("已跳过动作 %s" % item)

    def _on_actions_failed(self, text):
        self._append_log("读取动作列表失败：%s" % text)
        self.lbl_action_info.setText("读取动作列表失败：%s" % text)

    def _on_actions_thread_finished(self):
        if self.action_thread is not None:
            self.action_thread.deleteLater()
            self.action_thread = None
        self.btn_refresh_actions.setEnabled(not self.running)

    # ── 启动/停止 ─────────────────────────────────────────────────────────
    def _driver_kwargs(self):
        return {
            "host": self.ed_host.text().strip() or "192.168.88.20",
            "port": int(self.spin_port.value()),
            "user": self.ed_user.text().strip() or "zioneer",
            "password": self.ed_password.text(),
        }

    def _confirm_safety(self):
        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Warning)
        box.setWindowTitle("安全确认")
        box.setText("即将启动机械臂耐久测试。\n\n"
                    "请确认机械臂周围无人、无障碍物，急停按钮在手边。\n"
                    "测试将以低速往复运动，并实时监控位置/电流/力矩。")
        box.setStandardButtons(QtWidgets.QMessageBox.Ok |
                               QtWidgets.QMessageBox.Cancel)
        box.setDefaultButton(QtWidgets.QMessageBox.Cancel)
        return box.exec_() == QtWidgets.QMessageBox.Ok

    def _start_test(self):
        if self.running:
            QtWidgets.QMessageBox.information(self, "提示", "测试已在运行")
            return
        if (self.sample_thread is not None and self.sample_thread.isRunning()) or (
                self.motion_thread is not None and self.motion_thread.isRunning()):
            QtWidgets.QMessageBox.information(
                self, "提示", "上一轮线程正在退出，请稍候再开始")
            return
        self._on_stall_settings_changed()
        if not self._confirm_safety():
            return
        self.state = RuntimeState()
        self.thresholds = _load_thresholds()
        kwargs = self._driver_kwargs()
        self.motion_driver = arm_driver.ArmDriver(**kwargs)
        self.sample_driver = arm_driver.ArmDriver(**kwargs)
        options = {
            "start_master": self.chk_master.isChecked(),
            "enable": self.chk_enable.isChecked(),
            "start_motion": self.chk_motion.isChecked(),
            "speed": float(self.spin_speed.value()),
            "dwell": float(self.spin_dwell.value()),
            "return_home": self.chk_return_home.isChecked(),
            "stop_motion": self.chk_stop_motion.isChecked(),
            "stop_master": self.chk_stop_master.isChecked(),
            "action": self.combo_action.currentData(),
        }

        self.sample_thread = SampleThread(
            self.sample_driver, self.thresholds, self.state,
            stall_settings=self.stall_settings)
        self.sample_thread.log.connect(self._append_log)
        self.sample_thread.sample.connect(self._on_sample)
        self.sample_thread.file_ready.connect(self._on_file_ready)
        self.sample_thread.stall.connect(self._on_stall)
        self.sample_thread.failed.connect(self._on_sample_failed)
        self.sample_thread.stopped.connect(self._on_sample_stopped)
        self.sample_thread.finished.connect(self._on_sample_thread_finished)

        self.motion_thread = MotionThread(
            self.motion_driver, self.state, options)
        self.motion_thread.log.connect(self._append_log)
        self.motion_thread.status.connect(
            lambda text: self._set_status(text, "#1565c0"))
        self.motion_thread.ready.connect(self._on_ready)
        self.motion_thread.error.connect(
            lambda text: self._append_log("!!! 运动线程异常：\n" + text))
        self.motion_thread.done.connect(self._on_motion_done)
        self.motion_thread.finished.connect(self._on_motion_thread_finished)

        self.running = True
        self._stopping = False
        self._start_time = time.time()
        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.btn_countdown.setEnabled(False)
        self.btn_refresh_actions.setEnabled(False)
        self.combo_action.setEnabled(False)
        self._append_log("开始耐久测试")
        self._set_status("启动中 ...", "#1565c0")

        self._duration_min = float(self.spin_duration.value())
        self._remaining = 0
        self._countdown_total = 0
        self._update_countdown_label()
        self.motion_thread.start()

    def _request_stop(self, reason, cancel=True, force=False):
        if not self.running or (self._stopping and not force):
            return
        cancel = bool(cancel or force)
        self._stopping = True
        self._append_log("停止请求：%s%s" % (
            reason, "（等待当前动作完成后回起始位）" if not cancel else ""))
        self._set_status("停止中 ...", "#c62828")
        with self.state.lock:
            self.state.cancel_requested = cancel
            self.state.stop_reason = reason
        self.state.stop_event.set()
        # 倒计时等待当前动作完成时仍保留“停止”按钮，允许操作员强制取消。
        self.btn_stop.setEnabled(not cancel)
        if not cancel:
            # 倒计时结束不打断当前动作，避免取消服务误伤随后的回起始位动作。
            return
        kwargs = self._driver_kwargs()

        def _cancel():
            try:
                d = arm_driver.ArmDriver(**kwargs)
                try:
                    d.cancel_motion()
                finally:
                    d.close()
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("停止时取消动作失败：%s", exc)

        threading.Thread(target=_cancel, daemon=True).start()

    def _start_countdown(self):
        if not self.running:
            QtWidgets.QMessageBox.information(self, "提示", "请先开始测试")
            return
        self._remaining = int(float(self.spin_countdown.value()) * 60)
        self._countdown_total = self._remaining
        self._update_countdown_label()
        self._append_log("倒计时停止：%d 分钟后停止" % (self._remaining // 60 or 1))

    def _show_nonmodal_warning(self, title, text):
        """非模态提示，避免阻塞主界面/卡死页面。"""
        try:
            box = QtWidgets.QMessageBox(
                QtWidgets.QMessageBox.Warning, title, text,
                QtWidgets.QMessageBox.Ok, self)
            box.setWindowModality(Qt.NonModal)
            box.setAttribute(Qt.WA_DeleteOnClose)
            box.show()
            self._warning_box = box
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("显示提示失败：%s", exc)

    def _on_stall(self, reason):
        self._append_log("!!! %s" % reason)
        self._set_status("卡滞保护已触发", "#c62828")
        self._apply_stall_summary(status="已触发", color="#c62828")
        self._show_nonmodal_warning("卡滞保护", reason)

    def _on_sample_failed(self, text):
        self._append_log("!!! 采集失败：%s" % text)
        self._set_status("采集中断", "#c62828")
        self._request_stop("采集中断", force=True)

    def _on_file_ready(self, path):
        self._last_file = path
        self.file_label.setText("数据文件：%s" % os.path.basename(path))
        self._append_log("数据写入：%s" % path)

    def _on_ready(self, angles_deg):
        self._append_log("起始角度(°)：" + ", ".join("%.2f" % v for v in angles_deg))
        if self.state.stop_event.is_set():
            return
        if self.sample_thread is not None and not self.sample_thread.isRunning():
            self.sample_thread.start()
        if self.stall_settings.get("enabled", True):
            self._apply_stall_summary(status="监控中", color="#2e7d32")
        self._start_time = time.time()
        minutes = float(getattr(self, "_duration_min", 0.0) or 0.0)
        if minutes > 0:
            self._remaining = int(minutes * 60)
            self._countdown_total = self._remaining
        self._update_countdown_label()
        self.btn_countdown.setEnabled(True)
        self.timers.start()

    def _on_motion_done(self, reason):
        self._append_log("运动线程结束：%s" % reason)
        if self.sample_thread is not None:
            self.sample_thread.stop()
        self.timers.stop()
        self.running = False
        self._stopping = False
        self.btn_stop.setEnabled(False)
        self.btn_countdown.setEnabled(False)
        self.btn_refresh_actions.setEnabled(True)
        self.combo_action.setEnabled(True)
        self._set_status("已停止", "#333")
        if self.state.stall_reported:
            self._apply_stall_summary(status="已触发", color="#c62828")
        else:
            self._apply_stall_summary()
        # 采集线程可能还在退出；等 finished 再允许下一轮，避免覆盖运行中的 QThread。
        if self.sample_thread is None or not self.sample_thread.isRunning():
            self.btn_start.setEnabled(True)
        else:
            self.btn_start.setEnabled(False)

    def _on_motion_thread_finished(self):
        thread = self.sender()
        if thread is self.motion_thread:
            self.motion_thread = None
            thread.deleteLater()

    def _on_sample_thread_finished(self):
        thread = self.sender()
        if thread is self.sample_thread:
            self.sample_thread = None
            thread.deleteLater()
        if not self.running:
            self.btn_start.setEnabled(True)

    def _on_sample_stopped(self):
        # 采集线程的 finished 信号负责最终清理和恢复按钮。
        pass

    def _on_tick(self):
        elapsed = int(time.time() - self._start_time) if self.running else 0
        if self._remaining > 0:
            self._remaining -= 1
            self._update_countdown_label()
            if self._remaining <= 0:
                self._request_stop("倒计时结束", cancel=False)
        else:
            self.countdown_label.setText("已运行 %02d:%02d:%02d" % (
                elapsed // 3600, (elapsed % 3600) // 60, elapsed % 60))

    def _update_countdown_label(self):
        if self._remaining > 0:
            self.countdown_label.setText("剩余 %02d:%02d:%02d" % (
                self._remaining // 3600, (self._remaining % 3600) // 60,
                self._remaining % 60))
        else:
            self.countdown_label.setText("剩余：不限")

    # ── 数据显示 ──────────────────────────────────────────────────────────
    def _on_sample(self, payload):
        if not isinstance(payload, dict):
            return
        self._latest_payload = payload
        data = payload.get("data") or {}
        red_map = payload.get("red") or {}
        self.table.setUpdatesEnabled(False)
        try:
            self._update_table(data, red_map)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("刷新数据表失败：%s", exc)
        finally:
            self.table.setUpdatesEnabled(True)
        if self.state.stall_reported:
            return
        total_red = sum(1 for v in red_map.values() if v)
        if total_red:
            self._set_status("运行中 · %d 个关节超限" % total_red, "#c62828")
        elif self.running:
            self._set_status("运行中", "#2e7d32")

    def _update_table(self, data, red_map):
        for row, (name, _slave) in enumerate(shared_memory.JOINTS):
            item = data.get(name)
            if not item:
                continue
            red = red_map.get(name, [])
            rated = RATED_MOTOR_NM[shared_memory.joint_index(name)] or 1.0
            values = [
                ("%.3f" % item["position_deg"]),
                None,
                ("%.2f" % item["current_pct"]),
                ("%.3f" % item["motor_torque_nm"]),
                ("%.1f" % (item["motor_torque_nm"] / rated * 100.0)),
                ("%.2f" % item["temperature_c"]),
                ("%.3f" % item["bus_voltage_v"]),
                ("OK" if not red else "超限:" + ",".join(red)),
            ]
            for col, text in enumerate(values, start=1):
                if text is None:
                    continue
                cell = self.table.item(row, col)
                if cell is None:
                    cell = QtWidgets.QTableWidgetItem()
                    self.table.setItem(row, col, cell)
                cell.setText(text)
            color_cols = {
                "position": (1,), "current": (3,), "torque": (4, 5),
                "temp": (6,), "voltage": (7,),
            }
            for col in range(9):
                self.table.item(row, col).setBackground(
                    QtGui.QBrush(QtGui.QColor("white")))
            for field in red:
                for col in color_cols.get(field, ()):
                    self.table.item(row, col).setBackground(
                        QtGui.QBrush(QtGui.QColor(255, 205, 210)))
            if red:
                self.table.item(row, 8).setBackground(
                    QtGui.QBrush(QtGui.QColor(255, 205, 210)))

    # ── 指令发送 ──────────────────────────────────────────────────────────
    def _run_command(self):
        if self.command_thread is not None:
            QtWidgets.QMessageBox.information(self, "提示", "已有命令在执行")
            return
        command = self.cmd_edit.toPlainText().strip()
        if not command:
            return
        kwargs = self._driver_kwargs()
        self.command_driver = arm_driver.ArmDriver(**kwargs)
        self.command_thread = CommandThread(
            self.command_driver, command, self.chk_mc_env.isChecked(),
            timeout=float(self.spin_cmd_timeout.value()))
        self.command_thread.output.connect(self._on_command_output)
        self.command_thread.error.connect(
            lambda text: self._on_command_output("!!! 命令异常：\n" + text))
        self.command_thread.finished.connect(self._on_command_done)
        self._on_command_output(">>> " + command)
        self.command_thread.start()

    def _stop_command(self):
        if self.command_driver is not None:
            self.command_driver.request_cancel()
            self._on_command_output("已请求停止当前命令")

    def _on_command_output(self, text):
        self.cmd_output.appendPlainText(text)

    def _on_command_done(self):
        if self.command_thread is not None:
            self.command_thread.deleteLater()
            self.command_thread = None
        self.command_driver = None

    # ── 关闭 ──────────────────────────────────────────────────────────────
    def _wait_thread(self, thread, name, timeout_ms):
        if thread is None:
            return
        if not thread.wait(timeout_ms):
            LOGGER.warning("%s 未在 %.1f 秒内退出，强制终止", name, timeout_ms / 1000.0)
            try:
                thread.terminate()
                thread.wait(1000)
            except Exception:
                pass

    def closeEvent(self, event):
        if self.running:
            ret = QtWidgets.QMessageBox.question(
                self, "退出", "测试仍在运行，是否停止并退出？",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
                QtWidgets.QMessageBox.No)
            if ret != QtWidgets.QMessageBox.Yes:
                event.ignore()
                return
        # 退出时强制收尾，避免留下 servo/robot_app 进程。
        self.chk_stop_motion.setChecked(True)
        self.chk_stop_master.setChecked(True)
        if self.motion_thread is not None:
            self.motion_thread.options["stop_motion"] = True
            self.motion_thread.options["stop_master"] = True
        if self.running:
            self._request_stop("退出程序", force=True)
        if self.motion_thread is not None:
            self._wait_thread(self.motion_thread, "运动线程", 8000)
        if self.sample_thread is not None:
            self.sample_thread.stop()
            self._wait_thread(self.sample_thread, "采集线程", 5000)
        if self.action_thread is not None:
            self.action_thread.cancel()
            self._wait_thread(self.action_thread, "动作读取线程", 5000)
        if self.command_driver is not None:
            self.command_driver.request_cancel()
        if self.command_thread is not None:
            self._wait_thread(self.command_thread, "命令线程", 5000)
        event.accept()


def main():
    app = QtWidgets.QApplication(sys.argv)
    app.setStyle("Fusion")
    try:
        win = MainWindow()
        win.showFullScreen() if "--fullscreen" in sys.argv else win.show()
    except Exception:  # noqa: BLE001
        LOGGER.exception("界面初始化失败")
        traceback.print_exc()
        QtWidgets.QMessageBox.critical(
            None, "启动失败", "界面初始化失败：\n%s" % traceback.format_exc())
        return 1
        
    if "--check-gui" in sys.argv:
        QtCore.QTimer.singleShot(300, app.quit)
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
