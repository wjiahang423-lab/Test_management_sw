# -*- coding: utf-8 -*-
"""EtherCAT PDO 共享内存读取与换算。

支持两种使用方式：

1. 本机读取（脚本直接跑在机器人上）：
       reader = PdoReader("/dev/shm/pdo_shared_mem")
       frame = reader.read_frame()

2. 远程读取（上位机通过 SSH 调用机器人上的 remote_pdo_stream.py）：
       stream = RemotePdoStream(driver, interval=0.1)
       stream.start()
       frame = stream.read(timeout=3.0)
       stream.stop()

数据布局见 docs/共享内存数据说明.md。
"""

from __future__ import annotations

import json
import math
import mmap
import os
import shlex
import socket
import struct
import time
import uuid
import base64


def _load_shm_config():
    """从 arm_interface.yaml 的 shared_memory 段读取 PDO 接口。"""
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "arm_interface.yaml")
    try:
        import yaml
        with open(path, "r", encoding="utf-8") as fp:
            data = yaml.safe_load(fp) or {}
        cfg = data.get("shared_memory")
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


_SHM_CFG = _load_shm_config()

DOF = int(_SHM_CFG.get("dof", 7))
COUNTS_PER_REV = float(_SHM_CFG.get("counts_per_rev", 262144))
DEFAULT_GEAR_RATIO = float(_SHM_CFG.get("default_gear_ratio", 100.0))
SHM_PATH = str(_SHM_CFG.get("path", "/dev/shm/pdo_shared_mem"))
REMOTE_SCRIPT_PATH = str(_SHM_CFG.get("remote_script_path", "/tmp/arm_pdo_stream.py"))
TX_OFFSET_IN_SLAVE = int(_SHM_CFG.get("tx_offset_in_slave", 72))

_FIELD_DEFAULTS = {
    "position": {"offset": 0, "type": "int32"},
    "velocity": {"offset": 4, "type": "int32"},
    "torque_actual": {"offset": 12, "type": "int16"},
    "status_word": {"offset": 14, "type": "uint16"},
    "analog1": {"offset": 16, "type": "int16"},
    "analog2": {"offset": 18, "type": "int16"},
    "error_code": {"offset": 22, "type": "uint16"},
    "speed_given": {"offset": 24, "type": "int32"},
    "temperature": {"offset": 32, "type": "uint16"},
    "bus_voltage": {"offset": 34, "type": "uint16"},
    "current_input": {"offset": 40, "type": "int16"},
}
_RAW_FIELDS = _SHM_CFG.get("tx_fields") or _FIELD_DEFAULTS
TX_FIELDS = {}
FIELD_TYPES = {}
FIELD_TX_OFFSETS = {}
for _name, _spec in _RAW_FIELDS.items():
    if isinstance(_spec, dict):
        TX_FIELDS[_name] = int(_spec.get("offset", 0))
        FIELD_TYPES[_name] = str(_spec.get("type", "int16"))
        FIELD_TX_OFFSETS[_name] = int(_spec.get("tx_offset", TX_OFFSET_IN_SLAVE))
    else:
        TX_FIELDS[_name] = int(_spec)
        FIELD_TYPES[_name] = "int16"
        FIELD_TX_OFFSETS[_name] = TX_OFFSET_IN_SLAVE
INT32_FIELDS = tuple(n for n, t in FIELD_TYPES.items() if t == "int32")
UINT16_FIELDS = tuple(n for n, t in FIELD_TYPES.items() if t == "uint16")

_DEFAULT_JOINTS = [(("L%d" % j), j) for j in range(1, DOF + 1)] + \
                  [(("R%d" % j), DOF + j) for j in range(1, DOF + 1)]
_JOINT_CFG = _SHM_CFG.get("joints")
if isinstance(_JOINT_CFG, dict) and _JOINT_CFG:
    JOINTS = [(str(name), int(slave)) for name, slave in _JOINT_CFG.items()]
else:
    JOINTS = _DEFAULT_JOINTS
JOINT_NAMES = [name for name, _slave in JOINTS]
SLAVE_BY_NAME = dict(JOINTS)
INDEX_BY_NAME = {name: i % DOF for i, (name, _slave) in enumerate(JOINTS)}

# 与设备出厂参数一致（可在界面/调用处覆盖）
TORQUE_SENSOR_RANGE = list(_SHM_CFG.get(
    "torque_sensor_range", [210.0, 210.0, 70.0, 70.0, 25.0, 25.0, 25.0]))
TORQUE_ADC_DIVISOR = float(_SHM_CFG.get("torque_adc_divisor", 2250.0))
RATED_TORQUE = list(_SHM_CFG.get(
    "rated_torque", [2.0, 2.0, 0.45, 0.45, 0.2, 0.2, 0.2]))
ARM_RATIO = list(_SHM_CFG.get("arm_ratio", [100.0] * DOF))
LEFT_ARM_REVERSE = list(_SHM_CFG.get("left_reverse", [0, 0, 0, 1, 0, 1, 1]))
RIGHT_ARM_REVERSE = list(_SHM_CFG.get("right_reverse", [0, 1, 0, 0, 0, 0, 0]))

_LAYOUT_DEFAULTS = [
    {"min_size": 22 * 512, "slave_size": 512, "slave_max": 22},
    {"min_size": 17 * 256, "slave_size": 256, "slave_max": 17},
]
LAYOUTS = []
for _item in (_SHM_CFG.get("layouts") or _LAYOUT_DEFAULTS):
    try:
        LAYOUTS.append((int(_item["min_size"]), int(_item["slave_size"]),
                        int(_item["slave_max"])))
    except Exception:
        pass
if not LAYOUTS:
    LAYOUTS = [(it["min_size"], it["slave_size"], it["slave_max"])
               for it in _LAYOUT_DEFAULTS]


def remote_config():
    """给机器人端 remote_pdo_stream.py 的接口配置（JSON 可序列化）。"""
    return {
        "dof": DOF,
        "tx_offset_in_slave": TX_OFFSET_IN_SLAVE,
        "fields": {n: {"offset": TX_FIELDS[n], "type": FIELD_TYPES[n],
                       "tx_offset": FIELD_TX_OFFSETS.get(n, TX_OFFSET_IN_SLAVE)}
                   for n in TX_FIELDS},
        "joints": [[n, s] for n, s in JOINTS],
        "layouts": [[m, s, x] for m, s, x in LAYOUTS],
    }


def detect_layout(size):
    for min_size, slave_size, slave_max in LAYOUTS:
        if size >= min_size:
            return slave_size, slave_max
    raise ValueError("共享内存太小：%d 字节（期望至少 %d）" % (
        size, min(m for m, _s, _x in LAYOUTS)))


class PdoReader(object):
    """本机只读 mmap 读取器。"""

    def __init__(self, path=SHM_PATH):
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
        if name in INT32_FIELDS:
            fmt = "<i"
        elif name in UINT16_FIELDS:
            fmt = "<H"
        else:
            fmt = "<h"
        return struct.unpack_from(fmt, self._mm, offset)[0]

    def read_joint(self, slave):
        return {name: self._read(slave, name) for name in TX_FIELDS}

    def read_frame(self):
        return {"t": time.time(),
                "joints": {name: self.read_joint(slave) for name, slave in JOINTS}}

    def close(self):
        try:
            self._mm.close()
        finally:
            os.close(self._fd)


def _embedded_remote_source():
    """remote_pdo_stream.py 不存在时的兜底源码（打包后也能用）。"""
    return r'''#!/usr/bin/env python3
import argparse, base64, json, mmap, os, signal, struct, sys, time
DOF=7; TXO=72
F={"position":0,"velocity":4,"torque_actual":12,"status_word":14,"analog1":16,
   "analog2":18,"error_code":22,"speed_given":24,"temperature":32,
   "bus_voltage":34,"current_input":40}
T={"position":"int32","velocity":"int32","speed_given":"int32",
   "status_word":"uint16","error_code":"uint16","temperature":"uint16","bus_voltage":"uint16"}
X={}
J=[("L%d"%i,i) for i in range(1,8)]+[("R%d"%i,7+i) for i in range(1,8)]
L=[[22*512,512,22],[17*256,256,17]]
def apply(c):
    global DOF,TXO,F,T,X,J,L
    if not isinstance(c,dict): return
    DOF=int(c.get("dof",DOF)); TXO=int(c.get("tx_offset_in_slave",TXO))
    fs=c.get("fields")
    if isinstance(fs,dict) and fs:
        F={}; T={}; X={}
        for n,s in fs.items():
            if isinstance(s,dict):
                F[n]=int(s.get("offset",0)); T[n]=str(s.get("type","int16"))
                X[n]=int(s.get("tx_offset",TXO))
            else:
                F[n]=int(s); T[n]="int16"; X[n]=TXO
    js=c.get("joints")
    if isinstance(js,list) and js: J=[(str(n),int(s)) for n,s in js]
    ls=c.get("layouts")
    if isinstance(ls,list) and ls: L=[[int(m),int(s),int(x)] for m,s,x in ls]
def layout(n):
    for m,s,x in L:
        if n>=m: return s,x
    raise ValueError("shm too small: %d"%n)
def main():
    ap=argparse.ArgumentParser(); ap.add_argument("--path",default="/dev/shm/pdo_shared_mem")
    ap.add_argument("--interval",type=float,default=0.1); ap.add_argument("--once",action="store_true")
    ap.add_argument("--tag",default=""); ap.add_argument("--config-json",default=""); a=ap.parse_args()
    if a.config_json:
        try: apply(json.loads(base64.b64decode(a.config_json).decode("utf-8")))
        except Exception as e:
            print(json.dumps({"error":"bad config: %s"%e})); return 4
    if not os.path.exists(a.path):
        print(json.dumps({"error":"shm missing: %s"%a.path})); return 2
    size=os.path.getsize(a.path); ss,sm=layout(size)
    fd=os.open(a.path,os.O_RDONLY); mm=mmap.mmap(fd,size,mmap.MAP_SHARED,mmap.PROT_READ)
    def rd(sl,n):
        o=sl*ss+X.get(n,TXO)+F[n]; t=T.get(n,"int16")
        f="<i" if t=="int32" else ("<H" if t=="uint16" else "<h")
        return struct.unpack_from(f,mm,o)[0]
    stop=False
    def h(*_): 
        nonlocal stop; stop=True
    signal.signal(signal.SIGINT,h); signal.signal(signal.SIGTERM,h)
    try:
        while not stop:
            fr={"t":time.time(),"joints":{n:{k:rd(s,k) for k in F} for n,s in J}}
            sys.stdout.write(json.dumps(fr,separators=(",",":"))+"\n"); sys.stdout.flush()
            if a.once: return 0
            time.sleep(max(0.0,a.interval))
    finally:
        mm.close(); os.close(fd)
    return 0
if __name__=="__main__": sys.exit(main())
'''


def _local_source_path():
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, "remote_pdo_stream.py")


def remote_source():
    path = _local_source_path()
    try:
        with open(path, "r", encoding="utf-8") as fp:
            return fp.read()
    except Exception:
        return _embedded_remote_source()


class RemotePdoStream(object):
    """通过 SSH 在机器人上持续读取共享内存，本地按行消费 JSON。"""

    def __init__(self, driver, interval=0.1, path=SHM_PATH, read_timeout=5.0):
        self.driver = driver
        self.interval = max(0.01, float(interval))
        self.path = path
        self.read_timeout = float(read_timeout)
        self.tag = "pdo-" + uuid.uuid4().hex[:10]
        self._channel = None
        self._buffer = ""
        self._started = False

    # ── 生命周期 ──────────────────────────────────────────────────────────
    def _upload(self):
        sftp = self.driver.connect().open_sftp()
        try:
            data = remote_source()
            with sftp.open(REMOTE_SCRIPT_PATH, "w") as fp:
                fp.write(data)
        finally:
            sftp.close()

    def start(self):
        self._upload()
        client = self.driver.connect()
        channel = client.get_transport().open_session(timeout=self.read_timeout)
        channel.settimeout(self.read_timeout)
        config = base64.b64encode(json.dumps(
            remote_config(), separators=(",", ":")).encode("utf-8")).decode("ascii")
        cmd = ("python3 -u %s --path %s --interval %.3f --tag %s --config-json %s" % (
            shlex.quote(REMOTE_SCRIPT_PATH), shlex.quote(self.path),
            self.interval, shlex.quote(self.tag), shlex.quote(config)))
        channel.exec_command(cmd)
        self._channel = channel
        self._started = True
        self._buffer = ""
        return self

    def read(self, timeout=None):
        """读取一帧；超时返回 None，远端错误抛 RuntimeError。"""
        if self._channel is None:
            raise RuntimeError("PDO 流未启动")
        timeout = self.read_timeout if timeout is None else float(timeout)
        deadline = time.time() + timeout
        self._channel.settimeout(0.2)
        while True:
            while "\n" in self._buffer:
                line, self._buffer = self._buffer.split("\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    frame = json.loads(line)
                except Exception:
                    continue
                if isinstance(frame, dict) and frame.get("error"):
                    raise RuntimeError(frame["error"])
                return frame
            if time.time() >= deadline:
                return None
            try:
                chunk = self._channel.recv(65536)
            except socket.timeout:
                continue
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError("读取 PDO 流失败：%s" % exc)
            if not chunk:
                raise RuntimeError("PDO 流已结束（远端进程退出）")
            self._buffer += chunk.decode("utf-8", "replace")

    def stop(self):
        self._started = False
        channel = self._channel
        self._channel = None
        if channel is not None:
            try:
                channel.close()
            except Exception:
                pass
        try:
            self.driver.run(
                "pkill -f %s 2>/dev/null || true"
                % shlex.quote("arm_pdo_stream.py --tag %s" % self.tag), timeout=6)
        except Exception:
            pass

    @property
    def started(self):
        return self._started


def open_stream(driver, interval=0.1):
    """优先本机 shm，其次远程 SSH 流。"""
    if os.path.exists(SHM_PATH):
        try:
            return _LocalStreamAdapter(PdoReader(SHM_PATH), interval)
        except Exception:
            pass
    stream = RemotePdoStream(driver, interval=interval)
    stream.start()
    return stream


class _LocalStreamAdapter(object):
    """让本机 PdoReader 与 RemotePdoStream 接口一致。"""

    def __init__(self, reader, interval=0.1):
        self.reader = reader
        self.interval = interval
        self._last = time.time()

    def read(self, timeout=None):
        wait = self.interval - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()
        return self.reader.read_frame()

    def stop(self):
        try:
            self.reader.close()
        except Exception:
            pass


# ────────────────────────────── 换算 ──────────────────────────────
def joint_index(name):
    return INDEX_BY_NAME[str(name)]


def joint_arm(name):
    return "left" if str(name).upper().startswith("L") else "right"


def joint_reverse(name):
    reverse = LEFT_ARM_REVERSE if joint_arm(name) == "left" else RIGHT_ARM_REVERSE
    return int(reverse[joint_index(name)])


def counts_to_deg(counts, gear_ratio=DEFAULT_GEAR_RATIO):
    return float(counts) * 360.0 / (COUNTS_PER_REV * float(gear_ratio))


def counts_to_rad(counts, gear_ratio=DEFAULT_GEAR_RATIO):
    return math.radians(counts_to_deg(counts, gear_ratio))


def motor_torque_nm(name, torque_actual, rated_torque=None, ratio=None,
                    reverse=None):
    """0x6077（额定力矩千分比）→ 关节侧 Nm。"""
    rated = rated_torque or RATED_TORQUE
    ratios = ratio or ARM_RATIO
    idx = joint_index(name)
    value = float(torque_actual) * 0.001 * float(rated[idx]) * float(ratios[idx])
    rev = joint_reverse(name) if reverse is None else int(reverse[idx])
    return -value if rev else value


def current_percent(name, torque_actual, reverse=None):
    """电流与力矩成正比；0x6077/10 即额定电流百分比。"""
    idx = joint_index(name)
    value = float(torque_actual) / 10.0
    rev = joint_reverse(name) if reverse is None else int(reverse[idx])
    return -value if rev else value


def sensor_torque_nm(name, analog1, analog2, zero=0.0, torque_range=None,
                     divisor=TORQUE_ADC_DIVISOR, reverse=None):
    """两路力矩传感器电压 → Nm，与设备 conversions.cpp 一致。"""
    idx = joint_index(name)
    ranges = torque_range or TORQUE_SENSOR_RANGE
    avg = (float(analog1) + float(analog2)) * 0.5
    value = (avg - float(zero)) / float(divisor) * float(ranges[idx])
    rev = joint_reverse(name) if reverse is None else int(reverse[idx])
    return -value if rev else value


def temperature_c(raw):
    return float(raw) * 0.01


def bus_voltage_v(raw):
    return float(raw) * 0.001


def read_torque_zero_file(text):
    """解析 /etc/servo/config/torque_sensor_zero.yaml 的文本。

    返回长度 14 的列表；格式异常时返回全 0。
    """
    values = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" in line and not line.lstrip().startswith("-"):
            line = line.split(":", 1)[1].strip()
        for token in line.replace(",", " ").split():
            try:
                values.append(float(token))
            except ValueError:
                pass
    if len(values) < 2 * DOF:
        return [0.0] * (2 * DOF)
    return values[:2 * DOF]


def iter_joint_data(frame, gear_ratio=DEFAULT_GEAR_RATIO, zero=None,
                    calibrated=None):
    """把一帧原始 PDO 转成界面/文件用的 14 路数据。

    calibrated: {name: (offset_deg, sign)}，由界面在启动时用 ROS 角度标定。
    返回 {name: {raw..., "position_deg", "current_pct", "motor_torque_nm",
                 "sensor_torque_nm", "temperature_c", "bus_voltage_v"}}
    """
    zeros = zero or [0.0] * (2 * DOF)
    result = {}
    for name, _slave in JOINTS:
        raw = (frame.get("joints") or {}).get(name)
        if not raw:
            continue
        idx = joint_index(name)
        offset_deg, sign = (calibrated or {}).get(name, (0.0, 1.0))
        pos_deg = sign * counts_to_deg(raw["position"], gear_ratio) + offset_deg
        item = dict(raw)
        item["position_deg"] = pos_deg
        item["position_rad"] = math.radians(pos_deg)
        item["current_pct"] = current_percent(name, raw["torque_actual"])
        item["motor_torque_nm"] = motor_torque_nm(name, raw["torque_actual"])
        zero_index = idx if str(name).upper().startswith("L") else DOF + idx
        item["sensor_torque_nm"] = sensor_torque_nm(
            name, raw["analog1"], raw["analog2"], zeros[zero_index])
        item["temperature_c"] = temperature_c(raw["temperature"])
        item["bus_voltage_v"] = bus_voltage_v(raw["bus_voltage"])
        result[name] = item
    return result


def calibrate_positions(frame, angles_deg, gear_ratio=DEFAULT_GEAR_RATIO):
    """用 ROS 当前角度标定 PDO 位置的零偏与方向。

    angles_deg: 长度 14 的当前关节角（度），顺序 L1..L7,R1..R7。
    返回 {name: (offset_deg, sign)}，sign 默认 +1。
    """
    calibrated = {}
    for i, (name, _slave) in enumerate(JOINTS):
        raw = (frame.get("joints") or {}).get(name)
        if not raw or i >= len(angles_deg):
            continue
        offset = float(angles_deg[i]) - counts_to_deg(raw["position"], gear_ratio)
        calibrated[name] = (offset, 1.0)
    return calibrated
