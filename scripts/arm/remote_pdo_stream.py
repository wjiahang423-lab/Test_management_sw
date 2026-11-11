#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在机器人本体上读取 EtherCAT PDO 共享内存，并按行输出 JSON。

该脚本由本地上位机通过 SSH 调用，不依赖 ROS / rclpy，只读 mmap。
PDO 布局、字段偏移、关节映射都由上位机通过 `--config-json`（base64 JSON）
传入，来源是 scripts/arm/arm_interface.yaml 的 shared_memory 段；
未传时使用内置默认值（22×512 / 17×256 两种布局）。

输出示例：

  {"t": 1762480000.123, "joints": {"L1": {"position": 123, ...}, ...}}
"""

from __future__ import annotations

import argparse
import base64
import json
import mmap
import os
import signal
import struct
import sys
import time

DOF = 7
TX_OFFSET_IN_SLAVE = 72
TX_FIELDS = {
    "position": 0,
    "velocity": 4,
    "torque_actual": 12,
    "status_word": 14,
    "analog1": 16,
    "analog2": 18,
    "error_code": 22,
    "speed_given": 24,
    "temperature": 32,
    "bus_voltage": 34,
    "current_input": 40,
}
FIELD_TYPES = {
    "position": "int32",
    "velocity": "int32",
    "torque_actual": "int16",
    "status_word": "uint16",
    "analog1": "int16",
    "analog2": "int16",
    "error_code": "uint16",
    "speed_given": "int32",
    "temperature": "uint16",
    "bus_voltage": "uint16",
    "current_input": "int16",
}
FIELD_TX_OFFSETS = {}
JOINTS = (
    [("L%d" % j, j) for j in range(1, DOF + 1)]
    + [("R%d" % j, DOF + j) for j in range(1, DOF + 1)]
)
LAYOUTS = [(22 * 512, 512, 22), (17 * 256, 256, 17)]

_DEFAULT_PATH = "/dev/shm/pdo_shared_mem"


def apply_config(cfg):
    """用上位机传入的接口配置覆盖内置默认值。"""
    global DOF, TX_OFFSET_IN_SLAVE, TX_FIELDS, FIELD_TYPES, FIELD_TX_OFFSETS, JOINTS, LAYOUTS
    if not isinstance(cfg, dict):
        return
    DOF = int(cfg.get("dof", DOF))
    TX_OFFSET_IN_SLAVE = int(cfg.get("tx_offset_in_slave", TX_OFFSET_IN_SLAVE))
    fields = cfg.get("fields")
    if isinstance(fields, dict) and fields:
        TX_FIELDS, FIELD_TYPES, FIELD_TX_OFFSETS = {}, {}, {}
        for name, spec in fields.items():
            if isinstance(spec, dict):
                TX_FIELDS[name] = int(spec.get("offset", 0))
                FIELD_TYPES[name] = str(spec.get("type", "int16"))
                FIELD_TX_OFFSETS[name] = int(
                    spec.get("tx_offset", TX_OFFSET_IN_SLAVE))
            else:
                TX_FIELDS[name] = int(spec)
                FIELD_TYPES[name] = "int16"
                FIELD_TX_OFFSETS[name] = TX_OFFSET_IN_SLAVE
    joints = cfg.get("joints")
    if isinstance(joints, list) and joints:
        JOINTS = [(str(name), int(slave)) for name, slave in joints]
    layouts = cfg.get("layouts")
    if isinstance(layouts, list) and layouts:
        LAYOUTS = [(int(m), int(s), int(x)) for m, s, x in layouts]


def detect_layout(size):
    """返回 (slave_size, slave_max)。"""
    for min_size, slave_size, slave_max in LAYOUTS:
        if size >= min_size:
            return slave_size, slave_max
    raise ValueError("共享内存太小：%d 字节（期望至少 %d）" % (
        size, min(m for m, _s, _x in LAYOUTS)))


class PdoReader(object):
    def __init__(self, path=_DEFAULT_PATH):
        self.path = path
        if not os.path.exists(path):
            raise FileNotFoundError(
                "共享内存不存在：%s（EtherCAT 主站是否已启动？）" % path)
        self.size = os.path.getsize(path)
        self.slave_size, self.slave_max = detect_layout(self.size)
        self._fd = os.open(path, os.O_RDONLY)
        self._mm = mmap.mmap(self._fd, self.size, mmap.MAP_SHARED, mmap.PROT_READ)

    def _read(self, slave, name):
        offset = (slave * self.slave_size
                  + FIELD_TX_OFFSETS.get(name, TX_OFFSET_IN_SLAVE)
                  + TX_FIELDS[name])
        kind = FIELD_TYPES.get(name, "int16")
        if kind == "int32":
            fmt = "<i"
        elif kind == "uint16":
            fmt = "<H"
        else:
            fmt = "<h"
        return struct.unpack_from(fmt, self._mm, offset)[0]

    def read_joint(self, slave):
        return {name: self._read(slave, name) for name in TX_FIELDS}

    def read_frame(self):
        return {
            "t": time.time(),
            "joints": {name: self.read_joint(slave) for name, slave in JOINTS},
        }

    def close(self):
        try:
            self._mm.close()
        finally:
            os.close(self._fd)


def _sleep(seconds):
    try:
        time.sleep(max(0.0, float(seconds)))
    except Exception:
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--path", default=_DEFAULT_PATH)
    ap.add_argument("--interval", type=float, default=0.1,
                    help="采样周期（秒），默认 0.1")
    ap.add_argument("--once", action="store_true", help="只输出一帧后退出")
    ap.add_argument("--tag", default="", help="进程匹配标签，便于远端停止")
    ap.add_argument("--config-json", default="",
                    help="base64 编码的 shared_memory 配置")
    args = ap.parse_args()

    if args.config_json:
        try:
            apply_config(json.loads(
                base64.b64decode(args.config_json).decode("utf-8")))
        except Exception as exc:  # noqa: BLE001
            sys.stdout.write(json.dumps(
                {"error": "配置解析失败: %s" % exc}, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            return 4

    stop = {"flag": False}

    def _on_signal(signum, frame):  # noqa: ARG001
        stop["flag"] = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _on_signal)
        except Exception:
            pass

    try:
        reader = PdoReader(args.path)
    except Exception as exc:  # noqa: BLE001
        sys.stdout.write(json.dumps({"error": str(exc)}, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return 2

    try:
        while not stop["flag"]:
            try:
                frame = reader.read_frame()
                sys.stdout.write(json.dumps(frame, ensure_ascii=False,
                                            separators=(",", ":")) + "\n")
                sys.stdout.flush()
            except Exception as exc:  # noqa: BLE001
                sys.stdout.write(json.dumps({"error": str(exc)},
                                            ensure_ascii=False) + "\n")
                sys.stdout.flush()
                if args.once:
                    return 3
            if args.once:
                return 0
            _sleep(args.interval)
    finally:
        reader.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
