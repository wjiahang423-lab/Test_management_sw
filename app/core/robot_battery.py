"""机器人电量采集（读取 192.168.88.20 上的 ROS2 电量话题）。

现场机器人由 RK3588（192.168.88.20）发布：

    /zioneer/agv/battery   sensor_msgs/msg/BatteryState

本模块通过 SSH 在该设备上执行一次 ``ros2 topic echo --once``，解析
voltage / current / percentage，再交给界面显示。默认 60 秒刷新一次，
避免频繁登录设备影响运控。
"""
import re
import threading

import paramiko
from PyQt5.QtCore import QObject, pyqtSignal

from app.core import syslog

_ROS_SETUP = "/opt/ros/humble/setup.bash"

_FIELD_RE = {
    "voltage": re.compile(r"^\s*voltage:\s*([-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)\s*$", re.M),
    "current": re.compile(r"^\s*current:\s*([-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)\s*$", re.M),
    "percentage": re.compile(r"^\s*percentage:\s*([-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)\s*$", re.M),
}


def _to_float(text):
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    if value != value:  # NaN
        return None
    return value


def parse_battery_yaml(text):
    """从 ``ros2 topic echo`` 的 YAML 输出中解析电量字段。"""
    result = {"percent": None, "voltage": None, "current": None, "error": ""}
    for key, regex in _FIELD_RE.items():
        match = regex.search(text or "")
        if match:
            value = _to_float(match.group(1))
            result["percent" if key == "percentage" else key] = value
    if result["percent"] is None:
        result["error"] = "未解析到 percentage 字段"
    return result


def read_battery_once(host, user, password, port=22, topic="/zioneer/agv/battery",
                      ssh_timeout=5.0, command_timeout=12.0):
    """SSH 到机器人执行一次 ``ros2 topic echo --once`` 并返回电量字典。"""
    echo_timeout = max(3, int(command_timeout) - 3)
    command = "bash -lc 'source {} && timeout {} ros2 topic echo {} --once'".format(
        _ROS_SETUP, echo_timeout, topic)
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(host, port=int(port), username=user, password=password,
                       timeout=ssh_timeout, banner_timeout=ssh_timeout,
                       auth_timeout=ssh_timeout)
        _stdin, stdout, stderr = client.exec_command(command, timeout=command_timeout)
        out_text = stdout.read().decode("utf-8", errors="replace")
        err_text = stderr.read().decode("utf-8", errors="replace")
    finally:
        try:
            client.close()
        except Exception:
            pass
    data = parse_battery_yaml(out_text)
    if data["percent"] is None and err_text.strip():
        data["error"] = err_text.strip().splitlines()[-1]
    return data


class RobotBatteryMonitor(QObject):
    """后台线程定时读取机器人电量，结果通过信号回到界面线程。"""

    updated = pyqtSignal(dict)

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self._stop_event = threading.Event()
        self._thread = None
        self._config_key = None

    # ---------- 配置 ----------
    def _config(self):
        s = self.settings
        return {
            "enabled": bool(getattr(s, "battery_enabled", True)),
            "host": str(getattr(s, "battery_host", "192.168.88.20")),
            "user": str(getattr(s, "battery_user", "zioneer")),
            "password": str(getattr(s, "battery_password", "123")),
            "port": int(getattr(s, "battery_ssh_port", 22)),
            "topic": str(getattr(s, "battery_topic", "/zioneer/agv/battery")),
            "interval": max(10, int(getattr(s, "battery_interval_s", 60))),
        }

    def apply_settings(self):
        """按当前设置启动/重启采集；配置未变化时不重复重启。"""
        cfg = self._config()
        key = tuple(cfg.items())
        if key == self._config_key and self._thread is not None and self._thread.is_alive():
            return
        self.stop()
        self._config_key = key
        if not cfg["enabled"]:
            return
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(cfg, self._stop_event),
                                        name="robot-battery", daemon=True)
        self._thread.start()

    def stop(self):
        try:
            if self._thread is not None:
                self._stop_event.set()
                self._thread.join(timeout=1.0)
        except Exception:
            pass
        self._thread = None

    def _run(self, cfg, stop_event):
        while not stop_event.is_set():
            try:
                data = read_battery_once(cfg["host"], cfg["user"], cfg["password"],
                                         port=cfg["port"], topic=cfg["topic"])
            except Exception as exc:
                data = {"percent": None, "voltage": None, "current": None,
                        "error": str(exc)}
            if stop_event.is_set():
                return
            if data.get("percent") is None and data.get("error"):
                syslog.warn("读取机器人电量失败（{}）：{}".format(cfg["host"], data["error"]))
            self.updated.emit(data)
            stop_event.wait(cfg["interval"])
