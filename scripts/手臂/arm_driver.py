# -*- coding: utf-8 -*-
"""手臂测试 · 驱动层（简化版）。

只做底层动作：SSH、EtherCAT 主站、使能、SDO 读数、CSP 点动/移动、写零。
测试流程全部放在 arm_test.py，本文件不判断 PASS/FAIL。

设备：192.168.88.20（zioneer / 123）
关节：1..7 = 左臂 J1..J7，8..14 = 右臂 J1..J7
逻辑轴号（cia402_tools -s）= 1..14
物理从站（ethercat upload -p）= 2..15（链首有 2 个 FCE1100）
"""

from __future__ import annotations

import re
import shlex
import time

import paramiko

HOST = "192.168.88.20"
PORT = 22
USER = "zioneer"
PASSWORD = "123"
SUDO_PASSWORD = "123"

ENTER_DIR = "/opt/zioneer_etherkit"
CIA402_TOOLS = ENTER_DIR + "/bin/cia402_tools"
CSP_TOOLS = ENTER_DIR + "/bin/cia402_csp_tools"
ETHERKIT_BIN = ENTER_DIR + "/bin/zioneer_etherkit"
ETHERKIT_ENI = ENTER_DIR + "/etc/etherkit/QUALITY_INSPECTION.xml"
SHM_PATH = "/dev/shm/pdo_shared_mem"
MASTER_LOG = "/tmp/arm_master.log"

TOTAL_JOINTS = 14
ENABLE_MODE = 8
READY_STATUS_WORDS = (0x1208, 0x1237)

COUNTS_PER_REV = 262144.0
GEAR_RATIO = 100.0
COUNTS_PER_DEG = COUNTS_PER_REV * GEAR_RATIO / 360.0

# 每 2ms 的位置增量（100% 速度），实际速度按 speed 比例缩放。
CSP_MAX_STEP = 3000

# 每关节方向：1 表示编码器计数方向与关节正方向相反。
REVERSE = {
    1: 0, 2: 0, 3: 0, 4: 1, 5: 0, 6: 1, 7: 1,
    8: 0, 9: 1, 10: 0, 11: 0, 12: 0, 13: 0, 14: 0,
}

# 软限位（度），来源 arm_interface.yaml / URDF。
SOFT_LIMITS = {
    1: (-174.75, 174.75), 2: (0.0, 169.6), 3: (-169.6, 169.6),
    4: (-134.93, 5.73), 5: (-173.61, 173.61), 6: (-40.0, 40.0),
    7: (-89.95, 89.95), 8: (-174.75, 174.75), 9: (0.0, 169.6),
    10: (-169.6, 169.6), 11: (-5.73, 134.93), 12: (-173.61, 173.61),
    13: (-40.0, 40.0), 14: (-89.95, 89.95),
}


class ArmError(RuntimeError):
    """底层命令失败。"""


def sdo_slave(joint):
    """关节号 1..14 -> ethercat upload 的物理从站位置 2..15。"""
    joint = int(joint)
    if not 1 <= joint <= TOTAL_JOINTS:
        raise ArmError("关节号必须在 1..%d" % TOTAL_JOINTS)
    return joint + 1


def clamp_deg(joint, deg):
    lo, hi = SOFT_LIMITS[int(joint)]
    return max(lo, min(hi, float(deg)))


def status_word_text(value):
    if value is None:
        return "读取失败"
    return "0x%04X" % int(value)


class ArmDriver(object):
    """一个 SSH 连接对应一个驱动实例，用完调用 close()。"""

    def __init__(self, host=HOST, port=PORT, user=USER,
                 password=PASSWORD, sudo_password=SUDO_PASSWORD, timeout=6.0):
        self.host = host
        self.port = int(port)
        self.user = user
        self.password = password
        self.sudo_password = sudo_password
        self.timeout = float(timeout)
        self.client = None

    # ────────────────────────── SSH ──────────────────────────
    def connect(self):
        if self.client is not None:
            return self.client
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            hostname=self.host, port=self.port, username=self.user,
            password=self.password, timeout=self.timeout,
            banner_timeout=self.timeout, auth_timeout=self.timeout,
            look_for_keys=False, allow_agent=False,
        )
        self.client = client
        return client

    def close(self):
        if self.client is not None:
            try:
                self.client.close()
            finally:
                self.client = None

    def run(self, command, timeout=30.0):
        client = self.connect()
        stdin, stdout, stderr = client.exec_command(command, timeout=float(timeout))
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        rc = stdout.channel.recv_exit_status()
        return rc, out, err

    def sudo(self, command, timeout=30.0):
        """非交互 sudo：密码从 stdin 传入，复合命令交给 bash -c。"""
        return self.run(
            "echo %s | sudo -S -p '' bash -c %s" % (
                shlex.quote(self.sudo_password), shlex.quote(command)),
            timeout=timeout)

    # ─────────────────────── EtherCAT 主站 ───────────────────────
    def master_running(self):
        rc, out, err = self.run("pgrep -af '[z]ioneer_etherkit' 2>/dev/null || true")
        return bool(out.strip())

    def start_master(self, timeout=60.0):
        """后台启动 zioneer_etherkit，等到共享内存和从站 OP。"""
        if self.master_running():
            print("[主站] 已在运行")
            return
        inner = (
            "cd %s && setsid nohup %s -n %s >%s 2>&1 </dev/null &" % (
                shlex.quote(ENTER_DIR), shlex.quote(ETHERKIT_BIN),
                shlex.quote(ETHERKIT_ENI), shlex.quote(MASTER_LOG)))
        print("[主站] 启动 %s" % ETHERKIT_BIN)
        self.sudo(inner, timeout=20)
        deadline = time.time() + float(timeout)
        while time.time() < deadline:
            if self.master_running() and self.shared_mem_exists():
                print("[主站] 已启动，等待从站 OP ...")
                self.wait_slaves_op(minimum=15, timeout=float(timeout))
                return
            time.sleep(1.0)
        rc, out, err = self.run("tail -n 30 %s 2>/dev/null" % shlex.quote(MASTER_LOG))
        raise ArmError("主站启动超时：%s" % (out + err).strip()[-500:])

    def stop_master(self):
        self.sudo("pkill -INT -f '[z]ioneer_etherkit' 2>/dev/null || true")
        time.sleep(1.5)
        if self.master_running():
            self.sudo("pkill -TERM -f '[z]ioneer_etherkit' 2>/dev/null || true")
            time.sleep(1.0)
        if self.master_running():
            self.sudo("pkill -KILL -f '[z]ioneer_etherkit' 2>/dev/null || true")
        print("[主站] 已停止")

    def shared_mem_exists(self):
        rc, out, err = self.run("test -e %s && echo YES || echo NO" % shlex.quote(SHM_PATH))
        return "YES" in (out + err)

    # ───────────────────────── 从站状态 ─────────────────────────
    def slaves(self):
        rc, out, err = self.sudo("ethercat slaves", timeout=15)
        if rc != 0:
            return []
        return [ln.strip() for ln in out.splitlines() if ln.strip()]

    def slave_count(self):
        return len(self.slaves())

    def wait_slaves_op(self, minimum=15, timeout=60.0):
        deadline = time.time() + float(timeout)
        last = 0
        while time.time() < deadline:
            lines = self.slaves()
            total = len(lines)
            op = 0
            for line in lines:
                parts = line.split()
                if len(parts) >= 3 and parts[2].upper() == "OP":
                    op += 1
            last = op
            if total >= int(minimum) and op >= total:
                print("[主站] 从站 OP：%d/%d" % (op, total))
                return op
            time.sleep(1.0)
        print("[主站] 从站未全部 OP：%d 个 OP" % last)
        return last

    # ───────────────────────── 使能 / 失能 ─────────────────────────
    def enable(self, joint, timeout=30.0):
        cmd = "cd %s && %s -s %d -m %d" % (
            shlex.quote(ENTER_DIR), shlex.quote(CIA402_TOOLS),
            int(joint), ENABLE_MODE)
        rc, out, err = self.sudo(cmd, timeout=timeout)
        if rc != 0:
            raise ArmError("J%d 使能失败：%s" % (int(joint), (out + err).strip()[-300:]))

    def enable_all(self, joints=None, timeout=120.0):
        joints = joints or list(range(1, TOTAL_JOINTS + 1))
        print("[使能] J%s ..." % ",J".join(str(j) for j in joints))
        for joint in joints:
            self.enable(joint, timeout=timeout)
        return len(joints)

    def disable_all(self, timeout=30.0):
        cmd = "cd %s && %s -s -1 -d" % (
            shlex.quote(ENTER_DIR), shlex.quote(CIA402_TOOLS))
        self.sudo(cmd, timeout=timeout)
        print("[使能] 已全部失能")

    def status_word(self, joint):
        return self._sdo(joint, 0x6041, "uint16")

    def wait_enabled(self, expected=READY_STATUS_WORDS, timeout=60.0):
        expected = tuple(int(v) for v in expected)
        deadline = time.time() + float(timeout)
        last = {}
        while time.time() < deadline:
            ready = 0
            last = {}
            for joint in range(1, TOTAL_JOINTS + 1):
                try:
                    value = self.status_word(joint)
                except ArmError:
                    value = None
                last[joint] = value
                if value in expected:
                    ready += 1
            print("[使能] 状态字就绪 %d/%d" % (ready, TOTAL_JOINTS))
            if ready == TOTAL_JOINTS:
                return ready
            time.sleep(2.0)
        detail = ", ".join("J%d=%s" % (j, status_word_text(v)) for j, v in last.items())
        raise ArmError("等待使能超时：%s" % detail)

    # ───────────────────────── SDO 读取 ─────────────────────────
    def _sdo(self, joint, index, dtype, sub=0, timeout=12.0):
        cmd = "ethercat upload -p %d -t %s 0x%04X %d" % (
            sdo_slave(joint), dtype, int(index), int(sub))
        rc, out, err = self.sudo(cmd, timeout=timeout)
        text = (out + "\n" + err).strip()
        match = re.search(r"0x[0-9a-fA-F]+\s+(-?\d+)", text)
        if not match:
            raise ArmError("读 0x%04X (J%d) 失败：%s" % (
                int(index), int(joint), text[-200:]))
        return int(match.group(1))

    def error_code(self, joint):
        return self._sdo(joint, 0x603F, "uint16")

    def position_raw(self, joint):
        return self._sdo(joint, 0x6064, "int32")

    def velocity_raw(self, joint):
        return self._sdo(joint, 0x606C, "int32")

    def torque_percent(self, joint):
        return self._sdo(joint, 0x6077, "int16") / 10.0

    def temperature_c(self, joint):
        return self._sdo(joint, 0x2403, "uint16") * 0.01

    def force_sensor(self, joint, channel=0):
        index = 0x2401 if int(channel) == 0 else 0x2402
        return self._sdo(joint, index, "int16")

    def position_deg(self, joint):
        deg = self.position_raw(joint) / COUNTS_PER_DEG
        return -deg if REVERSE[int(joint)] else deg

    def velocity_deg_s(self, joint):
        deg = self.velocity_raw(joint) / COUNTS_PER_DEG
        return -deg if REVERSE[int(joint)] else deg

    # ───────────────────────── 运动 ─────────────────────────
    def _stop_tools(self):
        self.sudo("pkill -INT -f '[c]ia402_csp_tools' 2>/dev/null || true", timeout=10)
        time.sleep(0.1)

    def jog(self, joint, step, duration=0.2, timeout=15.0):
        """CSP 点动：step 为每 2ms 的位置增量，持续 duration 秒后停止。"""
        cmd = "cd %s && timeout -s INT -k 1 %s %s -s %d -v %d" % (
            shlex.quote(ENTER_DIR), ("%.3f" % float(duration)),
            shlex.quote(CSP_TOOLS), int(joint), int(step))
        self.sudo(cmd, timeout=float(duration) + float(timeout))
        self._stop_tools()

    def move_joint(self, joint, target_deg, speed=0.5, tol=0.5,
                   timeout=120.0):
        """分段点动到目标角度，每段结束后用 0x6064 校正。"""
        joint = int(joint)
        target = clamp_deg(joint, target_deg)
        step = max(1, int(CSP_MAX_STEP * float(speed)))
        deg_per_s = step * 500.0 / COUNTS_PER_DEG
        sign = -1 if REVERSE[joint] else 1
        start = time.time()
        current = self.position_deg(joint)
        while time.time() - start < float(timeout):
            current = self.position_deg(joint)
            error = target - current
            if abs(error) <= float(tol):
                print("[运动] J%d 到位 %.2f°（目标 %.2f°）" % (joint, current, target))
                return current
            duration = min(0.5, max(0.05, abs(error) / max(deg_per_s, 0.1)))
            self.jog(joint, sign * step if error > 0 else -sign * step, duration)
            time.sleep(0.15)
        raise ArmError("J%d 运动超时，当前 %.2f°，目标 %.2f°" % (joint, current, target))

    def move_delta(self, joint, delta_deg, speed=0.2, tol=0.3):
        return self.move_joint(joint, self.position_deg(joint) + float(delta_deg),
                               speed=speed, tol=tol)

    def move_to_limit(self, joint, direction="pos", speed=0.2,
                      margin=1.0, timeout=120.0):
        lo, hi = SOFT_LIMITS[int(joint)]
        target = (hi - margin) if str(direction).lower().startswith("p") else (lo + margin)
        return self.move_joint(joint, target, speed=speed, tol=0.5, timeout=timeout)

    def zero(self, joint, timeout=30.0):
        """把当前位置写为零位。"""
        self._stop_tools()
        cmd = "cd %s && %s -s %d -z" % (
            shlex.quote(ENTER_DIR), shlex.quote(CIA402_TOOLS), int(joint))
        rc, out, err = self.sudo(cmd, timeout=timeout)
        self._stop_tools()
        time.sleep(1.0)
        if rc != 0:
            raise ArmError("J%d 写零失败：%s" % (int(joint), (out + err).strip()[-300:]))
        value = self.position_raw(joint)
        print("[写零] J%d 已完成，0x6064 = %d" % (int(joint), value))
        return value

    # ───────────────────────── 清理 ─────────────────────────
    def cleanup(self):
        try:
            self._stop_tools()
        finally:
            self.close()
