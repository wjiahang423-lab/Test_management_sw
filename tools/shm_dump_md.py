#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""读取 EtherCAT PDO 共享内存，并输出 Markdown 格式的数据表。

用法：
    # 在机器人本机上读取
    python3 tools/shm_dump_md.py --local --output shm_snapshot.md

    # 从上位机通过 SSH 读取 192.168.88.20
    python3 tools/shm_dump_md.py --output shm_snapshot.md
    python3 tools/shm_dump_md.py --host 192.168.88.20 --user zioneer --password 123

输出内容：一次采样的 14 个手臂关节 PDO 原始值与换算值，格式为 Markdown 表格。
"""

from __future__ import annotations

import argparse
import datetime
import math
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARM_DIR = os.path.join(ROOT, "scripts", "arm")
if ARM_DIR not in sys.path:
    sys.path.insert(0, ARM_DIR)

import shared_memory as shm  # noqa: E402


def read_local():
    reader = shm.PdoReader()
    try:
        return reader.read_frame()
    finally:
        reader.close()


def read_remote(args):
    import arm_driver
    driver = arm_driver.ArmDriver(host=args.host, port=args.port,
                                  user=args.user, password=args.password)
    stream = None
    try:
        driver.connect()
        stream = shm.RemotePdoStream(driver, interval=0.1)
        stream.start()
        frame = stream.read(timeout=args.timeout)
        if frame is None:
            raise RuntimeError("读取共享内存超时")
        return frame
    finally:
        if stream is not None:
            stream.stop()
        driver.close()


def build_markdown(frame, source):
    data = shm.iter_joint_data(frame)
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        "# EtherCAT PDO 共享内存采样",
        "",
        "- 采集时间：%s" % now,
        "- 数据来源：%s" % source,
        "- 共享内存：`%s`" % shm.SHM_PATH,
        "- 关节范围：左臂 L1–L7、右臂 R1–R7（从站 1–14）",
        "",
        "| 关节 | 从站 | 位置(°) | 位置(counts) | 速度(counts) | 电流(%额定) | "
        "电机力矩(Nm) | 传感器力矩(Nm) | 温度(℃) | 母线电压(V) | 状态字 | 错误码 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|",
    ]
    for name, slave in shm.JOINTS:
        item = data.get(name)
        if not item:
            lines.append("| %s | %d | - | - | - | - | - | - | - | - | - | - |"
                         % (name, slave))
            continue
        lines.append(
            "| %s | %d | %.3f | %d | %d | %.2f | %.3f | %.3f | %.2f | %.3f | 0x%04X | 0x%04X |"
            % (name, slave, item["position_deg"], item["position"],
               item["velocity"], item["current_pct"], item["motor_torque_nm"],
               item["sensor_torque_nm"], item["temperature_c"],
               item["bus_voltage_v"], item["status_word"], item["error_code"]))
    lines += [
        "",
        "## 说明",
        "",
        "- 位置(°) 默认按 `0x6064 × 360 / (262144 × 100)` 换算；界面会在启动时用 ROS "
        "当前角度标定零偏，因此绝对值以界面/报告为准。",
        "- 电流(%额定) 由 `0x6077 / 10` 得到（电流与电机力矩成正比）。",
        "- 电机力矩(Nm) = `0x6077 × 0.001 × 额定力矩 × 减速比`。",
        "- 传感器力矩(Nm) = `((0x2401 + 0x2402) / 2 − 零点) / 2250 × 量程`，"
        "右臂零点未标定时只作参考。",
        "- 温度(℃) = `0x2403 × 0.01`，母线电压(V) = `0x2404 × 0.001`。",
        "",
        "字段偏移与完整布局见 `docs/共享内存数据说明.md`。",
        "",
    ]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--local", action="store_true", help="在机器人本机直接读 /dev/shm")
    ap.add_argument("--host", default="192.168.88.20")
    ap.add_argument("--port", type=int, default=22)
    ap.add_argument("--user", default="zioneer")
    ap.add_argument("--password", default="123")
    ap.add_argument("--timeout", type=float, default=8.0)
    ap.add_argument("--output", default="", help="Markdown 输出文件；留空打印到终端")
    args = ap.parse_args()

    try:
        if args.local:
            frame = read_local()
            source = "本机 /dev/shm"
        else:
            frame = read_remote(args)
            source = "SSH %s@%s" % (args.user, args.host)
    except Exception as exc:  # noqa: BLE001
        print("读取共享内存失败：%s" % exc, file=sys.stderr)
        return 2

    text = build_markdown(frame, source)
    if args.output:
        with open(os.path.abspath(args.output), "w", encoding="utf-8") as fp:
            fp.write(text)
        print("已写入：%s" % os.path.abspath(args.output))
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
