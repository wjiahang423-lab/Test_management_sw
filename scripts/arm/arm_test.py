# -*- coding: utf-8 -*-
"""机械臂分装线 · 测试函数集合（Measurement 类型，全部返回数值）。

设计约定
--------
1. 所有对外函数都以 `measure_` 开头，返回值一律是 **数字**（int / float），
   不返回 bool —— 由计划里的「判定方式 + 阈值」决定 PASS/FAIL，报告里也能看到具体数值。
2. 失败分两种：
   - 硬件/通信确实失败 -> 抛异常（引擎直接判 FAIL，并在日志里带原因）；
   - 数据异常但仍可量化 -> 返回数值（例如温度超高、位置偏差大），交由阈值判定。
3. 关节编号统一 1..14：左臂 J1..J7 = 1..7，右臂 J1..J7 = 8..14
   （与 EtherCAT 从站 p1..p14 一一对应）。
4. 全部通过 SSH 命令接口执行并阻塞等待返回，见 arm_driver.py。

依赖：paramiko（requirements.txt 已含）。
"""

import importlib
import math
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import arm_driver as _arm_driver  # noqa: E402
try:
    import shared_memory as _shm  # noqa: E402
except Exception:  # 允许在缺少共享内存模块时继续使用其它用例
    _shm = None


def _reload_arm_driver_if_changed():
    """软件长时间运行时，脚本文件更新后无需重启 EOL 也能加载新驱动。"""
    try:
        mtime = os.path.getmtime(_arm_driver.__file__)
        if getattr(_arm_driver, "_loaded_mtime", None) != mtime:
            try:
                _arm_driver.driver.close()
            except Exception:
                pass
            module = importlib.reload(_arm_driver)
            module._loaded_mtime = mtime
            return module
    except Exception:
        pass
    return _arm_driver


_arm_driver = _reload_arm_driver_if_changed()
driver = _arm_driver.driver
joint_arm = _arm_driver.joint_arm
joint_index = _arm_driver.joint_index
joint_slave = _arm_driver.joint_slave
JOINT_LIMITS = _arm_driver.JOINT_LIMITS
SOFT_LIMITS = getattr(_arm_driver, "SOFT_LIMITS", JOINT_LIMITS)
TOTAL_JOINTS = _arm_driver.TOTAL_JOINTS
ENABLE_SLAVES = _arm_driver.ENABLE_SLAVES
ArmDriverError = _arm_driver.ArmDriverError
INTERFACE = _arm_driver.INTERFACE
MOTION = _arm_driver.MOTION
ROS = _arm_driver.ROS
TOPICS = _arm_driver.TOPICS
TEACH_ADKEY = _arm_driver.TEACH_ADKEY
EXPECT = _arm_driver.EXPECT
THRESHOLDS = _arm_driver.THRESHOLDS
PERFORMANCE = INTERFACE.get("performance") or {}


def _perf(key, default):
    """从 arm_interface.yaml 的 performance 段取值，缺失时用默认值。"""
    value = PERFORMANCE.get(key, default)
    return default if value is None else value


def _perf_joint(key, joint, default):
    """读取 performance.<key> 中按关节的覆盖值（支持 int/str 键）。"""
    overrides = _perf(key, {}) or {}
    if isinstance(overrides, dict):
        for name in (int(joint), str(int(joint))):
            if name in overrides:
                try:
                    return float(overrides[name])
                except Exception:
                    pass
    return default


try:
    import test_api
except ImportError:  # 允许脱离 EOL 软件单独调试
    class _StubApi(object):
        @staticmethod
        def log(msg):
            print(msg)

        @staticmethod
        def set_display_info(k, v):
            pass
    test_api = _StubApi()


# ────────────────────────────── 内部工具 ──────────────────────────────
def _log(msg):
    try:
        test_api.log(str(msg))
    except Exception:
        print(msg)


def _fmt(values, nd=4):
    return "[" + ", ".join(("%." + str(nd) + "f") % v for v in values) + "]"


def _require_slaves(minimum=None):
    if minimum is None:
        minimum = int(THRESHOLDS.get("slaves_expect") or EXPECT.get("slaves") or 15)
    n = driver.slave_count()
    _log("EtherCAT 从站数: %d" % n)
    if n < minimum:
        raise ArmDriverError("EtherCAT 从站数异常: %d < %d（检查线缆/供电/主站）" % (n, minimum))
    return n


def _display(key, value, unit=""):
    try:
        test_api.set_display_info(key, ("%s %s" % (value, unit)).strip())
    except Exception:
        pass


def _pdo_name(joint):
    """关节序号 -> 共享内存里的关节名（L1..L7 / R1..R7）。"""
    joint = int(joint)
    arm = joint_arm(joint)
    idx = joint_index(joint) + 1
    return ("L%d" if arm == "left" else "R%d") % idx


def _pdo_joint(joint):
    """从共享内存 PDO 读取单个关节的一帧原始数据（不依赖 SDO/运控动作）。"""
    if _shm is None:
        raise ArmDriverError("缺少 shared_memory.py，无法读取共享内存")
    name = _pdo_name(joint)
    stream = _shm.open_stream(driver, interval=0.05)
    try:
        frame = stream.read(timeout=5.0)
    finally:
        stream.stop()
    if not frame:
        raise ArmDriverError("读取共享内存超时（%s）" % name)
    item = (frame.get("joints") or {}).get(name)
    if not item:
        raise ArmDriverError("共享内存中无 %s 数据" % name)
    return item


def _counts_per_deg():
    return _shm.COUNTS_PER_REV * _shm.DEFAULT_GEAR_RATIO / 360.0


def _counts_to_joint_deg(name, counts):
    """PDO 位置计数 -> 关节角(°)，按该关节的编码器方向换算。"""
    deg = _shm.counts_to_deg(counts, _shm.DEFAULT_GEAR_RATIO)
    return -deg if _shm.joint_reverse(name) else deg


def _joint_deg_to_counts(name, deg):
    """关节角(°) -> PDO 位置计数，按该关节的编码器方向换算。"""
    counts = float(deg) * _counts_per_deg()
    return -counts if _shm.joint_reverse(name) else counts


def _pdo_angle(joint):
    """从共享内存 PDO 读取关节角(°)，不依赖 ROS。"""
    name = _pdo_name(joint)
    item = _pdo_joint(joint)
    return _counts_to_joint_deg(name, int(item["position"]))


# 直接走 cia402_csp_tools 的位置模式：-v 是每 2ms 的位置增量(pulses)。
# 参数在 arm_interface.yaml 的 performance 段（兼容旧 jog.csp_max_step）。
CSP_MAX_STEP = int(_perf("csp_max_step", (_arm_driver.JOG or {}).get("csp_max_step", 3000)))
CSP_INTERVAL_S = float(_perf("csp_interval_s", 0.02))


def _csp_max_step():
    try:
        return max(1, int(_perf("csp_max_step", CSP_MAX_STEP)))
    except Exception:
        return CSP_MAX_STEP


def _csp_jog_command(joint, step):
    """构造 cia402_csp_tools 指令（与「机器人手臂调试」工程同一套模板）。"""
    cfg = _arm_driver.JOG or {}
    commands = cfg.get("commands") or {}
    template = commands.get("jog") or (
        "cd {enter_dir} && echo '{sudo_password}' | sudo -S "
        "{cia402_csp_tools} -s {joint} -v {speed}")
    return template.format(
        enter_dir=cfg.get("enter_dir", "/opt/zioneer_etherkit"),
        sudo_password=cfg.get("sudo_password", "123"),
        cia402_csp_tools=cfg.get(
            "cia402_csp_tools", "/opt/zioneer_etherkit/bin/cia402_csp_tools"),
        joint=int(joint_slave(joint)), speed=int(step))


def _csp_move(joint, target_deg, speed=None, timeout=300.0,
              stop_within_deg=0.0, current_limit_pct=None,
              torque_limit_nm=0.0, start_timeout=None):
    """用 cia402_csp_tools 把关节移动到目标角度，返回 (到位角度, 峰值速度°/s)。

    不经过 ROS action：直接给驱动器发 CSP 位置增量，用共享内存 PDO 反馈
    位置/电流/力矩；到位或超限/超时后立即停止工具。
    """
    if _shm is None:
        raise ArmDriverError("缺少 shared_memory.py，无法使用 CSP 位置模式")
    joint = int(joint)
    name = _pdo_name(joint)
    if speed is None:
        speed = _perf("speed_ratio", 0.5)
    if current_limit_pct is None:
        current_limit_pct = _perf("current_limit_pct", 60.0)
    current_limit_pct = _perf_joint(
        "joint_current_limit_pct", joint, float(current_limit_pct))
    if start_timeout is None:
        start_timeout = _perf("start_timeout_s", 20.0)
    target_counts = _joint_deg_to_counts(name, float(target_deg))
    tol_deg = (float(stop_within_deg) if float(stop_within_deg or 0) > 0
               else float(_perf("default_stop_within_deg", 0.5)))
    tol_counts = tol_deg * _counts_per_deg()
    step = max(1, int(round(_csp_max_step() * float(speed))))
    idx = joint_index(joint)
    trq_ratio = _perf_joint(
        "joint_torque_limit_ratio", joint,
        float(_perf("torque_limit_ratio", 0.8)))
    trq_limit = (float(torque_limit_nm) if float(torque_limit_nm or 0) > 0
                 else trq_ratio * _shm.RATED_TORQUE[idx] * _shm.ARM_RATIO[idx])

    stream = _shm.open_stream(driver, interval=CSP_INTERVAL_S)
    channel = None
    try:
        frame = stream.read(timeout=5.0)
        if not frame:
            raise ArmDriverError("读取共享内存超时（%s）" % name)
        item = (frame.get("joints") or {}).get(name)
        if not item:
            raise ArmDriverError("共享内存中无 %s 数据" % name)
        start_counts = int(item["position"])
        delta = target_counts - start_counts
        _log("J%d CSP 目标：%.3f° → %.3f°（step=%d pulses/2ms，p%d）" % (
            joint, _counts_to_joint_deg(name, start_counts), float(target_deg),
            step, int(joint_slave(joint))))
        if abs(delta) <= tol_counts:
            angle = _counts_to_joint_deg(name, start_counts)
            _log("J%d 已在目标范围（%.3f°），跳过 CSP 运动" % (joint, angle))
            return angle, 0.0

        v = step if delta > 0 else -step
        delta_sign = 1 if delta > 0 else -1
        # 软限位硬保护：即使停止判断失效，也不允许跑出软限位 2° 以上。
        lo_deg, hi_deg = _soft_limit_deg(joint)
        lo_c = _joint_deg_to_counts(name, lo_deg)
        hi_c = _joint_deg_to_counts(name, hi_deg)
        lo_c, hi_c = min(lo_c, hi_c), max(lo_c, hi_c)
        margin_c = float(_perf("soft_limit_margin_deg", 2.0)) * _counts_per_deg()
        client = driver.connect()
        channel = client.get_transport().open_session(timeout=5.0)
        channel.exec_command(_csp_jog_command(joint, v))

        t_start = time.time()
        last_frame_t = None
        last_counts = start_counts
        peak_deg_s = 0.0
        moved = False
        while True:
            if time.time() - t_start > float(timeout):
                raise ArmDriverError("J%d CSP 运动超时（%.0fs）" % (joint, float(timeout)))
            frame = stream.read(timeout=2.0)
            if frame is None:
                continue
            # 远程流有缓冲时丢弃积压帧，始终用最新位置判断，避免读到旧位置。
            if hasattr(stream, "_buffer"):
                while True:
                    newer = stream.read(timeout=0.0)
                    if newer is None:
                        break
                    frame = newer
            item = (frame.get("joints") or {}).get(name)
            if not item:
                continue
            pos = int(item["position"])
            frame_t = float(frame.get("t") or 0.0)
            if last_frame_t is not None:
                dt = frame_t - last_frame_t
                if dt > 0:
                    spd = abs(_shm.counts_to_deg(
                        pos - last_counts, _shm.DEFAULT_GEAR_RATIO)) / dt
                    if spd > peak_deg_s:
                        peak_deg_s = spd
            last_frame_t = frame_t
            if pos != last_counts:
                moved = True
            last_counts = pos

            cur = abs(_shm.current_percent(name, item["torque_actual"]))
            trq = abs(_shm.motor_torque_nm(name, item["torque_actual"]))
            if pos < lo_c - margin_c or pos > hi_c + margin_c:
                raise ArmDriverError(
                    "J%d 位置 %.2f° 超出软限位 %.2f°～%.2f°，停止 CSP 运动"
                    % (joint, _counts_to_joint_deg(name, pos), lo_deg, hi_deg))
            # 剩余位移（沿运动方向）<= 容差，或已经越过目标，立即停止。
            # 只判断绝对值会在高速时冲过目标窗口，工具继续同向增量导致跑飞。
            if (target_counts - pos) * delta_sign <= tol_counts:
                break
            if ((current_limit_pct and cur > float(current_limit_pct)) or
                    (trq_limit > 0 and trq > trq_limit)):
                raise ArmDriverError(
                    "J%d 电流 %.1f%% 或力矩 %.1f Nm 超限，停止 CSP 运动"
                    % (joint, cur, trq))
            if not moved and (time.time() - t_start) > float(start_timeout):
                raise ArmDriverError(
                    "J%d CSP 动作未启动（%.0fs 内无位移）" % (joint, float(start_timeout)))
            time.sleep(0.01)

        angle = _counts_to_joint_deg(name, last_counts)
        _log("J%d CSP 到位：%.3f°（目标 %.3f°），峰值速度 %.2f°/s" % (
            joint, angle, float(target_deg), peak_deg_s))
        return angle, peak_deg_s
    finally:
        if channel is not None:
            try:
                channel.close()
            except Exception:
                pass
        try:
            driver.stop_motion_tools()
        except Exception:
            pass
        stream.stop()


# ────────────────────────────── 环境 / 通信 ──────────────────────────────
def measure_safety_ready():
    """前提条件：返回满足的安全条件数量（急停未触发 + 安全门关闭 + 无障碍停 = 3）。"""
    _require_slaves()
    st = driver.robot_status()
    checks = []
    for key, name in (("estop_active", "急停"), ("safety_door_open", "安全门"),
                      ("obstacle_stop", "障碍停")):
        val = st.get(key)
        if val is None:            # 该机型不上报该字段，视为满足
            checks.append(1)
            _log("%s: 未上报，按满足处理" % name)
        else:
            ok = (val is False)
            checks.append(1 if ok else 0)
            _log("%s: %s" % (name, "满足" if ok else "不满足"))
    _display("安全条件", sum(checks))
    return int(sum(checks))


def measure_arm_id(arm="left"):
    """ID 码读取：返回该臂首关节 CiA301 序列号(0x1018:4)；为 0 时回退产品码。"""
    joint = 1 if str(arm).lower().startswith("l") else 8
    sn = driver.identity(joint, "sn")
    if not sn:
        sn = driver.identity(joint, "part")
        _log("0x1018:4 序列号为 0，回退使用产品码(0x1018:2)")
    _log("%s 臂 J1 身份码: %d" % (arm, sn))
    _display("%s臂ID" % arm, sn)
    return int(sn)


def measure_nodes_online(minimum=12):
    """通信检测：返回 ROS 节点数量（字符串型节点名不计）。"""
    nodes = driver.nodes()
    _log("在线节点(%d): %s" % (len(nodes), ", ".join(nodes)))
    _display("节点数", len(nodes))
    return int(len(nodes))


def enable_all_joints():
    """后台使能全部 14 个关节（运动控制前置），返回使能关节数。

    使用独立的交互式 SSH 会话循环下发 cia402_tools 使能命令；命令执行完
    后会话保持，测试用例结束/超时不会打断它，只有计划结束或人工停止时
    才由清理回调关闭。
    """
    import arm_enable
    import importlib
    if not arm_enable.enable_is_running():
        importlib.reload(arm_enable)
    n = arm_enable.start_enable_all()
    _log("已后台使能 %d 个关节" % int(n))
    _display("使能关节数", n)
    return int(n)


def _parse_expected(expected):
    """把 0x1208 / \"0x1208,0x1237\" / [..] 统一成整数列表。"""
    if isinstance(expected, str):
        parts = [p for p in expected.replace("，", ",").replace(" ", ",").split(",") if p]
        return [int(p, 0) for p in parts]
    if isinstance(expected, (list, tuple, set)):
        return [int(v) for v in expected]
    return [int(expected)]


def _fmt_sw(value):
    return ("0x%04X" % value) if isinstance(value, int) else "ERR"


def wait_motors_status_word(expected=0x1208, timeout=120, restart_on="0x1240"):
    """等待 14 个手臂驱动的 0x6041 状态字进入 expected（可传多个值）。

    从站位置来自 arm_interface.yaml 的 jog.enable_slaves（现场为 p2..p15），
    不再用关节号 1..14 直接当从站，避免链首 FCE1100 导致读失败。

    restart_on：现场出现该状态字（默认 0x1240）时，先关闭旧主站，
    再用接口表配置的 XML 重启主站，然后继续等待。只重启一次，避免死循环。
    """
    targets = _parse_expected(expected)
    restart_values = [] if restart_on in (None, "", []) else _parse_expected(restart_on)
    slaves = list(ENABLE_SLAVES)
    timeout = float(timeout)
    deadline = time.time() + timeout
    restarted = False
    last = {}
    while time.time() < deadline:
        ready = 0
        last = {}
        for slave in slaves:
            try:
                value = int(driver.status_word_slave(slave))
            except _arm_driver.ArmOperationCancelled:
                raise
            except Exception as exc:
                value = None
                _log("p%d 状态字读取失败: %s" % (slave, exc))
            last[slave] = value
            if value in targets:
                ready += 1
        _log("状态字 %s 就绪: %d/%d；%s" % (
            "/".join("0x%04X" % v for v in targets), ready, len(slaves),
            ", ".join("p%d=%s" % (s, _fmt_sw(v)) for s, v in sorted(last.items()))))
        trigger = [s for s, v in sorted(last.items()) if v in restart_values]
        if trigger and not restarted:
            _log("检测到 p%s 状态字=%s，关闭旧主站后重启主站 ..." % (
                ",".join(str(s) for s in trigger),
                "/".join("0x%04X" % v for v in restart_values)))
            driver.restart_master()
            restarted = True
            time.sleep(2.0)
            continue
        if ready == len(slaves):
            _display("状态字就绪", len(slaves))
            return int(len(slaves))
        time.sleep(1.0)
    raise ArmDriverError(
        "等待 %d 轴状态字=%s 超时；最后状态: %s" % (
            len(slaves), "/".join("0x%04X" % v for v in targets),
            ", ".join("p%d=%s" % (s, _fmt_sw(v)) for s, v in sorted(last.items()))))


def wait_enable_ready(expected=0x1237, timeout=60):
    """等待全部手臂驱动的 0x6041 状态字等于 expected（默认 0x1237）。

    用于“使能”之后：比固定延时更准确，全部就绪返回轴数（14），
    超时则抛异常并带上每个从站的最后状态字，便于现场定位。
    """
    return wait_motors_status_word(expected=expected, timeout=timeout)


def measure_ethercat_nodes_online():
    """EtherCAT 从站在线检测：返回 `sudo ethercat slaves` 的节点数量。

    输出每行形如 `0  0:0  OP  +  EK1100 ...`：
    第 1 列节点号，第 3 列状态（OP/PREOP/SAFEOP/INIT）。
    """
    _log("执行 sudo ethercat slaves ...")
    lines = driver.slaves()
    count = 0
    state_count = {}
    for line in lines:
        parts = line.split(None, 4)
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        position = parts[0]
        state = parts[2].upper()
        name = parts[4] if len(parts) >= 5 else ""
        state_count[state] = state_count.get(state, 0) + 1
        count += 1
        _log("节点 %s: %s%s" % (position, state, ("  " + name) if name else ""))
    if not count:
        _log("ethercat slaves 原始输出:\n%s" % "\n".join(lines))
    summary = ", ".join("%s=%d" % (k, v) for k, v in sorted(state_count.items()))
    _log("EtherCAT 节点数: %d（%s）" % (count, summary))
    _display("EtherCAT节点数", "%d（%s）" % (count, summary))
    return int(count)


def probe_device():
    """自检：返回 EtherCAT 从站数量，并打印关键寄存器（用于现场核对接口）。"""
    n = driver.slave_count()
    _log("从站数: %d" % n)
    for j in (1, 8):
        _log("J%d: sw=0x%04X err=0x%04X T=%.2fC V=%.2fV trq=%.1f%% part=%d sn=%d" % (
            j, driver.status_word(j), driver.error_code(j), driver.temperature_c(j),
            driver.bus_voltage_v(j), driver.torque_percent(j),
            driver.identity(j, "part"), driver.identity(j, "sn")))
    return int(n)


# ────────────────────────────── 零位 ──────────────────────────────
def measure_joint_zero_align(joint=1, speed=0.15):
    """零位对齐：慢速运动到 0 rad，返回对齐后的关节角度(rad)。"""
    _require_slaves()
    joint = int(joint)
    _log("J%d 零位对齐：运动到 0 rad (speed=%.2f)" % (joint, float(speed)))
    driver.move_joint(joint, 0.0, speed=float(speed), timeout=150)
    time.sleep(0.3)
    arm = joint_arm(joint)
    angle = driver.joint_positions(arm)[joint_index(joint)]
    _log("J%d 对齐后角度: %.5f rad" % (joint, angle))
    _display("J%d角度" % joint, "%.4f rad" % angle)
    return float(angle)


def measure_joint_zero_align_panel(joint=1, speed=200):
    """人工点动+标零：弹出点动面板，操作员完成后返回该关节角度(rad)。"""
    joint = int(joint)
    # 重新加载 jog_panel，避免长时间运行时 sys.modules 缓存旧版面板代码。
    import importlib
    import jog_panel
    importlib.reload(jog_panel)
    show_jog_panel = jog_panel.show_jog_panel

    def _read_angle():
        arm = joint_arm(joint)
        return float(driver.joint_positions(arm)[joint_index(joint)])

    _log("J%d 人工零位对齐：打开点动/标零面板 (speed=%d)" % (joint, int(speed)))
    result = show_jog_panel(
        initial_joint=joint,
        speed=int(speed),
        read_angle=_read_angle,
        lock_joint=True,
        title="J%d 零位对齐 - 点动/标零" % joint,
    )
    if not result.get("accepted"):
        raise ArmDriverError("操作员取消 J%d 零位对齐" % joint)
    try:
        angle = _read_angle()
    except Exception as exc:
        # 只启动了 EtherCAT 主站、未启动运控/伺服节点时 joint_states 不存在。
        # 人工点动已经完成，不应因此判 FAIL；角度留空（nan）交给阈值判定。
        _log("J%d 角度读取失败（%s），跳过角度记录" % (joint, exc))
        return float("nan")
    _log("J%d 人工零位对齐后角度: %.5f rad" % (joint, angle))
    _display("J%d角度" % joint, "%.4f rad" % angle)
    return float(angle)


def measure_joint_jog_panel(joint=1, speed=200):
    """人工点动到零位（不写零）：弹出点动面板，操作员把关节移到零位后点“完成”。

    只做点动，不显示/不执行标零按钮；写零由后续 15060“关节零位写入”负责。
    不依赖 ROS joint_states，完成返回 1（计划按“等于 1”判定）。
    """
    joint = int(joint)
    # 重新加载 jog_panel，避免长时间运行时 sys.modules 缓存旧版面板代码。
    import importlib
    import jog_panel
    importlib.reload(jog_panel)
    show_jog_panel = jog_panel.show_jog_panel

    _log("J%d 人工点动到零位（不写零）：打开点动面板 (speed=%d)" % (joint, int(speed)))
    result = show_jog_panel(
        initial_joint=joint,
        speed=int(speed),
        read_angle=None,
        lock_joint=True,
        show_zero=False,
        title="J%d 点动到零位（不写零）" % joint,
    )
    if not result.get("accepted"):
        raise ArmDriverError("操作员取消 J%d 点动" % joint)
    _log("J%d 点动完成（未写零），下一步 15060 执行写零" % joint)
    _display("J%d点动" % joint, "完成")
    return 1


def measure_joint_zero_write(joint=1):
    """零位写入：把当前位姿写为零点，返回写后 0x6064 原始位置（期望接近 0）。"""
    _require_slaves()
    joint = int(joint)
    _log("J%d 零位写入 (p%d) ..." % (joint, joint_slave(joint)))
    # 计划被停止/异常时，清理后台点动工具并断开 SSH。
    try:
        driver.register_abort_cleanup()
    except Exception:
        pass
    try:
        raw = driver.zero_write(joint)
    except Exception:
        _log("J%d 零位写入失败，停止后台点动/标零工具并关闭通信" % joint)
        try:
            driver.stop_motion_tools()
        except Exception:
            pass
        try:
            driver.close()
        except Exception:
            pass
        raise
    _log("J%d 写后原始位置: %d" % (joint, raw))
    _display("J%d零点" % joint, raw)
    return int(raw)


# ────────────────────────────── 力传感器 ──────────────────────────────
def measure_force_sensor(joint=1, channel=0):
    """力传感器读数：从共享内存 PDO analog1/analog2 读取原始值。"""
    _require_slaves()
    joint = int(joint)
    item = _pdo_joint(joint)
    key = "analog1" if int(channel) == 0 else "analog2"
    value = int(item[key])
    _log("J%d 力传感器%d: %d" % (joint, int(channel), value))
    _display("J%d力%d" % (joint, int(channel)), value)
    return int(value)


def measure_force_change(arm="left", duration=3.0):
    """力传感器变化量：在 duration 秒内采样双臂 14 路共享内存 analog1，返回最大峰峰值。"""
    _require_slaves()
    if _shm is None:
        raise ArmDriverError("缺少 shared_memory.py，无法读取共享内存")
    start = time.time()
    lows, highs = {}, {}
    stream = _shm.open_stream(driver, interval=0.05)
    try:
        while time.time() - start < float(duration):
            frame = stream.read(timeout=2.0)
            if not frame:
                continue
            joints = frame.get("joints") or {}
            for j in range(1, TOTAL_JOINTS + 1):
                item = joints.get(_pdo_name(j))
                if not item:
                    continue
                v = int(item["analog1"])
                lows[j] = v if j not in lows else min(lows[j], v)
                highs[j] = v if j not in highs else max(highs[j], v)
            time.sleep(0.05)
    finally:
        stream.stop()
    span = max(highs[j] - lows[j] for j in highs) if highs else 0
    _log("力传感器峰峰值(%.1fs): %d" % (float(duration), span))
    _display("力变化", span)
    return int(span)


def measure_positive_direction(delta=0.1, speed=0.2):
    """正方向复核：双臂 14 轴各正向运动 delta rad，返回最小实际位移(rad)。"""
    _require_slaves()
    delta = float(delta)
    before = driver.joint_positions_all()
    if len(before) != TOTAL_JOINTS:
        raise ArmDriverError("读取 14 轴位置失败: %r" % (before,))
    for arm in ("left", "right"):
        joints = driver.joint_positions(arm)
        target = [v + delta for v in joints]
        _log("%s 臂正向运动 %.3f rad: %s -> %s" % (arm, delta, _fmt(joints), _fmt(target)))
        driver.send_arm_goal(arm, target, speed=float(speed), timeout=120)
    time.sleep(0.3)
    after = driver.joint_positions_all()
    moved = [after[i] - before[i] for i in range(TOTAL_JOINTS)]
    _log("各轴实际位移: %s" % _fmt(moved))
    _display("最小位移", "%.4f rad" % min(moved))
    return float(min(moved))


# ────────────────────── 运控程序（/opt/zioneer）启停 / 小角度校验 ──────────────────────
def measure_motion_control_start():
    """启动配置的运控栈；主站已在运行则跳过。返回 1。"""
    setup = MOTION.get("setup") or "/opt/zioneer/motion-control/setup.bash"
    _log("启动运控程序（%s）..." % setup)
    driver.start_motion_control()
    _display("运控程序", "已启动")
    return 1


def measure_positive_direction_small_angle(timeout=120):
    """执行「正方向小角度校验」，并记录动作前原位。返回 1。

    目标点位来自 motion_interface.yaml 的 small_angle_left/right/speed，
    直接下发双臂 action，不再经过 cit_items.xml。
    """
    _require_slaves()
    origin = driver.joint_positions_all()
    if len(origin) != TOTAL_JOINTS:
        raise ArmDriverError("读取 14 轴原位失败: %r" % (origin,))
    driver.set_motion_origin(origin)
    _log("小角度校验前原位: %s" % _fmt(origin))
    left = [float(v) for v in MOTION.get(
        "small_angle_left", [-0.3, 0.3, -0.3, -0.3, -0.3, -0.3, 0.3])]
    right = [float(v) for v in MOTION.get(
        "small_angle_right", [0.3] * ARM_JOINTS)]
    speed = float(MOTION.get("small_angle_speed", 0.05))
    _log("下发小角度目标: 左 %s 右 %s，速度 %.2f" % (
        _fmt(left), _fmt(right), speed))
    driver.send_dual_arm_goal(left, right, speed=speed, timeout=float(timeout))
    _display("小角度校验", "完成")
    return 1


def measure_motion_restore(speed=0.05, timeout=180):
    """双臂慢速回到小角度校验前记录的原位，返回最大到位误差(rad)。"""
    origin = driver.get_motion_origin()
    if len(origin) != TOTAL_JOINTS:
        raise ArmDriverError("未记录运控原位，无法恢复；请先执行小角度校验")
    driver.restore_motion_origin(speed=float(speed), timeout=float(timeout))
    time.sleep(0.5)
    after = driver.joint_positions_all()
    if len(after) != TOTAL_JOINTS:
        raise ArmDriverError("恢复后读取 14 轴位置失败: %r" % (after,))
    error = max(abs(after[i] - origin[i]) for i in range(TOTAL_JOINTS))
    _log("恢复原位误差: %.5f rad（原位 %s，当前 %s）" % (
        error, _fmt(origin), _fmt(after)))
    _display("回原位误差", "%.4f rad" % error)
    return float(error)


def measure_motion_home(timeout=180):
    """执行回零任务（motion_interface.yaml 的 home_task），返回最大关节角绝对值(rad)。"""
    task_id = str(MOTION.get("home_task", "move_dual_arm_waist_home"))
    _log("执行回零任务 %s ..." % task_id)
    ok, text = driver.run_task(task_id, timeout=float(timeout))
    if not ok:
        raise ArmDriverError("回零任务未成功：\n%s" % (text or "").strip()[-2000:])
    _log("回零动作输出: %s" % (text or "").strip()[-600:])
    time.sleep(0.5)
    after = driver.joint_positions_all()
    if len(after) != TOTAL_JOINTS:
        raise ArmDriverError("回零后读取 14 轴位置失败: %r" % (after,))
    error = max(abs(float(v)) for v in after)
    _log("回零后关节角: %s，最大绝对值 %.5f rad" % (_fmt(after), error))
    _display("回零误差", "%.4f rad" % error)
    return float(error)


def measure_motion_control_stop():
    """停止运控节点（默认保留 EtherCAT 主站）。返回 1。"""
    _log("停止运控程序（保留 EtherCAT 主站）...")
    driver.stop_motion_control()
    _display("运控程序", "已停止")
    return 1


# ────────────────────────────── 基本信息 ──────────────────────────────
def _identity_from_shm(joint, field):
    """尝试从共享内存 PDO 读取身份字段；当前固件不含该数据时抛异常。"""
    key = str(field).lower()
    key = {"pn": "part", "product": "part", "serial": "sn",
           "serial_number": "sn", "hardware": "hw",
           "software": "sw"}.get(key, key)
    item = _pdo_joint(joint)
    if key not in item or item[key] in (None, ""):
        raise ArmDriverError("共享内存无 %s 字段" % key)
    value = item[key]
    if isinstance(value, int) and key in ("part", "vendor", "sn"):
        return "0x%08X" % value
    return str(value)


def measure_identity(joint=1, field="part"):
    """读取关节身份信息（统一返回字符串）。

    先尝试共享内存 PDO（若固件把身份信息放进 TxPDO），否则回退 SDO：
    part/pn（0x1018:2）、sn（0x1018:4）、vendor（0x1018:1）格式化为
    0xXXXXXXXX；hw 读 0x1009、sw 读 0x100A（字符串）。
    """
    _require_slaves()
    joint = int(joint)
    try:
        value = _identity_from_shm(joint, field)
        _log("J%d %s = %s（共享内存）" % (joint, field, value))
    except Exception as exc:  # noqa: BLE001
        _log("J%d %s 共享内存不可用（%s），回退 SDO" % (joint, field, exc))
        value = driver.identity_str(joint, field)
    if not value:
        raise ArmDriverError("J%d %s 读取为空" % (joint, field))
    _display("J%d %s" % (joint, field), value)
    return value


def measure_identity_record(joint=1, field="part"):
    """只记录关节身份信息：读取失败或空值返回空字符串，不抛异常、不参与判定。"""
    joint = int(joint)
    try:
        _require_slaves()
    except Exception as exc:
        _log("J%d %s 读取前检查失败，记录为空：%s" % (joint, field, exc))
        return ""
    try:
        value = _identity_from_shm(joint, field)
        _log("J%d %s = %s（共享内存）" % (joint, field, value))
    except Exception:
        try:
            value = driver.identity_str(joint, field)
        except Exception as exc:
            _log("J%d %s 读取失败，记录为空：%s" % (joint, field, exc))
            return ""
    if not value:
        _log("J%d %s 读取为空" % (joint, field))
        value = ""
    _display("J%d %s" % (joint, field), value)
    return value


def measure_joint_temperature(joint=1):
    """关节温度：从共享内存 PDO 0x2403 读取，返回摄氏度（不依赖 SDO）。"""
    _require_slaves()
    joint = int(joint)
    item = _pdo_joint(joint)
    temp = _shm.temperature_c(item["temperature"])
    _log("J%d 温度: %.2f ℃" % (joint, temp))
    _display("J%d温度" % joint, "%.2f ℃" % temp)
    return float(temp)


# ─────────────── 性能测试：软限位 / 低速 / 实时卡滞保护 ───────────────
def _ensure_action_ready(auto_start=True):
    """确认运控 action 已就绪；性能测试前若运控被停止则自动拉起。"""
    action = _arm_driver.MOTION.get("action_name") or _arm_driver.ACTION
    try:
        count = driver.action_server_count(action, timeout=12)
    except Exception as exc:  # noqa: BLE001
        _log("动作服务检查失败：%s" % exc)
        count = -1
    if count > 0:
        return count
    if not auto_start:
        raise ArmDriverError("动作服务 %s 未就绪（server=%s），请先启动运控" % (action, count))
    _log("动作服务 %s 未就绪（server=%s），自动启动运控 ..." % (action, count))
    driver.start_motion_control(start_master=False)
    count = driver.action_server_count(action, timeout=15)
    if count <= 0:
        raise ArmDriverError("自动启动运控后动作服务仍不可用（server=%s）" % count)
    return count


def _soft_limit_deg(joint):
    lo, hi = SOFT_LIMITS[int(joint)]
    return math.degrees(lo), math.degrees(hi)


def _new_driver():
    return _arm_driver.ArmDriver(
        host=driver.host, port=driver.port, user=driver.user,
        password=driver.password, connect_timeout=driver.connect_timeout,
        cmd_timeout=driver.cmd_timeout)


class _MotionGuard(threading.Thread):
    """运动过程中的 PDO 监视器：电流或力矩超限就取消动作。

    位置来自共享内存 0x6064，只用于记录过程角度；
    起始角度由 ROS joint_states 提供，因此不依赖编码器零位。
    不再判断“位置不动”（卡滞），避免运控起步延迟被误判为卡滞。
    """

    def __init__(self, joint, start_angle_deg, target_deg,
                 ratio=100.0, stall_timeout=2.0, grace=3.0,
                 move_eps_deg=0.02, stall_distance_deg=1.0,
                 current_limit_pct=60.0, torque_limit_nm=0.0,
                 stop_within_deg=0.0, start_timeout=20.0,
                 limit_samples=3, interval=0.05):
        super(_MotionGuard, self).__init__(name="joint-perf-guard", daemon=True)
        self.joint = int(joint)
        self.name_text = "L%d" % self.joint if self.joint <= 7 else "R%d" % (self.joint - 7)
        self.start_angle = float(start_angle_deg)
        self.target = float(target_deg)
        self.ratio = float(ratio)
        self.stall_timeout = float(stall_timeout)
        self.grace = float(grace)
        self.move_eps_deg = float(move_eps_deg)
        self.stall_distance = float(stall_distance_deg)
        self.stop_within = float(stop_within_deg or 0)
        self.start_timeout = float(start_timeout or 0)
        self.current_limit = float(current_limit_pct or 0)
        if float(torque_limit_nm or 0) > 0:
            self.torque_limit = float(torque_limit_nm)
        else:
            # 未显式给力矩上限时，默认按该关节电机额定力矩的 80% 保护。
            idx = (self.joint - 1) % 7
            rated = (_shm.RATED_TORQUE[idx] * _shm.ARM_RATIO[idx]
                     if _shm is not None else 0.0)
            self.torque_limit = 0.8 * rated
        self.limit_samples = max(1, int(limit_samples))
        self.interval = max(0.02, float(interval))
        self.stop_event = threading.Event()
        self.ready_event = threading.Event()
        self.tripped = None
        self.reached = False
        self.moved_ever = False
        self.min_angle = None
        self.max_angle = None
        self.max_current = 0.0
        self.max_torque = 0.0
        self._stream = None
        self._error = None

    def _cancel(self):
        try:
            d = _new_driver()
            try:
                d.cancel_motion()
            finally:
                d.close()
        except Exception as exc:  # noqa: BLE001
            _log("卡滞保护：发送 cancel_goal 失败：%s" % exc)

    def _trip(self, reason):
        if self.tripped:
            return
        self.tripped = reason
        _log("!!! 性能测试保护触发：%s，立即停止动作" % reason)
        self._cancel()

    def start_monitor(self, timeout=15.0):
        """启动 PDO 流并等到第一帧；失败时抛异常（不允许无保护运动）。"""
        if _shm is None:
            raise ArmDriverError("缺少 shared_memory.py，无法启用卡滞/力矩保护")
        self.start()
        if not self.ready_event.wait(float(timeout)):
            self.stop_monitor()
            raise ArmDriverError("PDO 监视器启动超时，已拒绝无保护运动")
        if self._error:
            raise ArmDriverError("PDO 监视器启动失败：%s" % self._error)

    def run(self):
        try:
            self._stream = _shm.open_stream(driver, interval=self.interval)
            first = None
            t0 = None
            last_counts = None
            last_move = time.time()
            start_counts = None
            sign = 1.0
            sign_known = False
            bad = 0
            while not self.stop_event.is_set():
                frame = self._stream.read(timeout=2.0)
                if frame is None:
                    continue
                item = (frame.get("joints") or {}).get(self.name_text)
                if not item:
                    continue
                counts = int(item["position"])
                if first is None:
                    first = counts
                    start_counts = counts
                    last_counts = counts
                    last_move = time.time()
                    t0 = time.time()
                    self.ready_event.set()
                delta_counts = counts - start_counts
                moved = abs(_shm.counts_to_deg(counts - last_counts, self.ratio))
                if not sign_known and moved >= self.move_eps_deg:
                    # 编码器计数方向不一定与关节角方向一致；用第一次实际
                    # 运动方向推断符号，避免到位后被误判为“卡滞”。
                    target_sign = 1.0 if self.target >= self.start_angle else -1.0
                    count_sign = 1.0 if delta_counts >= 0 else -1.0
                    sign = 1.0 if count_sign == target_sign else -1.0
                    sign_known = True
                angle = self.start_angle + sign * _shm.counts_to_deg(
                    delta_counts, self.ratio)
                if moved >= self.move_eps_deg:
                    self.moved_ever = True
                    last_move = time.time()
                    last_counts = counts

                if (self.stop_within > 0 and sign_known and not self.reached
                        and abs(angle - self.target) <= self.stop_within):
                    self.reached = True
                    _log("J%d 已进入目标范围：%.2f°（目标 %.2f°±%.2f°），停止动作"
                         % (self.joint, angle, self.target, self.stop_within))
                    self._cancel()
                    break

                if (self.start_timeout > 0 and not self.moved_ever
                        and not self.tripped
                        and time.time() - t0 > self.start_timeout):
                    self._trip("动作未启动（%.0fs 内无位移，goal 可能无响应）"
                               % self.start_timeout)

                cur = abs(_shm.current_percent(self.name_text, item["torque_actual"]))
                trq = abs(_shm.motor_torque_nm(self.name_text, item["torque_actual"]))
                self.min_angle = angle if self.min_angle is None else min(self.min_angle, angle)
                self.max_angle = angle if self.max_angle is None else max(self.max_angle, angle)
                self.max_current = max(self.max_current, cur)
                self.max_torque = max(self.max_torque, trq)
                exceed = ((self.current_limit > 0 and cur > self.current_limit) or
                          (self.torque_limit > 0 and trq > self.torque_limit))
                bad = bad + 1 if exceed else 0
                if bad >= self.limit_samples:
                    self._trip("电流 %.1f%% 或力矩 %.1f Nm 连续超限" % (cur, trq))

                if self.tripped:
                    break
                time.sleep(self.interval)
        except Exception as exc:  # noqa: BLE001
            if not self.stop_event.is_set():
                self._error = str(exc)
                _log("PDO 监视器异常：%s" % exc)
            if not self.ready_event.is_set():
                self.ready_event.set()
        finally:
            try:
                if self._stream is not None:
                    self._stream.stop()
            except Exception:
                pass

    def stop_monitor(self):
        self.stop_event.set()
        self.join(timeout=6.0)
        try:
            if self._stream is not None:
                self._stream.stop()
        except Exception:
            pass


def _guarded_move(joint, target_deg, speed=None, timeout=300.0,
                  current_limit_pct=None, torque_limit_nm=0.0,
                  stall_timeout=2.0, grace=3.0, stop_within_deg=0.0,
                  start_timeout=None):
    """直接走 cia402 CSP 位置模式的关节运动；返回到位角度（度）。

    不再经过 ROS action（避免 goal 响应超时导致卡死）。stop_within_deg > 0
    时进入目标 ±该容差即停止；start_timeout 内无位移判定动作未启动。
    """
    joint = int(joint)
    angle, _ = _csp_move(
        joint, float(target_deg), speed=speed, timeout=timeout,
        stop_within_deg=stop_within_deg,
        current_limit_pct=current_limit_pct,
        torque_limit_nm=torque_limit_nm,
        start_timeout=start_timeout)
    _display("J%d角度" % joint, "%.2f°" % angle)
    return angle


def _guarded_move_retry(joint, target_deg, speed=None, timeout=300.0,
                        attempts=None, **kwargs):
    """带保护的关节运动；发送/执行失败时重试，最多 attempts 次。"""
    last_exc = None
    if attempts is None:
        attempts = _perf("retry_attempts", 3)
    attempts = max(1, int(attempts))
    for attempt in range(1, attempts + 1):
        try:
            return _guarded_move(joint, target_deg, speed=speed,
                                 timeout=timeout, **kwargs)
        except ArmDriverError as exc:
            last_exc = exc
            _log("J%d 第 %d/%d 次发送失败：%s" % (joint, attempt, attempts, exc))
            if attempt < attempts:
                time.sleep(float(_perf("retry_interval_s", 1.0)))
    raise last_exc


def measure_arm_spread(speed=None, timeout=300.0, tol_deg=None,
                       left_target_deg=None, right_target_deg=None,
                       hold_deg=None):
    """性能测试前张开手臂：左右 J2 都向正方向（唯一方向）运动到保持角度。

    J2 软限位为 0°~169.6°，左右臂同向、只有一个运动方向（0°→正向）。
    默认保持在 hold_deg（约 45°）；left_target_deg/right_target_deg 可分别
    覆盖（仍会被夹到软限位内）。发送失败最多重试 3 次。返回最大到位误差(°)。
    """
    _require_slaves()
    speed = _perf("speed_ratio", 0.5) if speed is None else speed
    tol_deg = _perf("spread_tol_deg", 1.0) if tol_deg is None else tol_deg
    hold_deg = _perf("hold_deg", 45.0) if hold_deg is None else hold_deg
    left_lo_deg, left_hi_deg = _soft_limit_deg(2)
    right_lo_deg, right_hi_deg = _soft_limit_deg(9)
    left_target = float(hold_deg)
    right_target = float(hold_deg)
    if left_target_deg not in (None, ""):
        left_target = float(left_target_deg)
    if right_target_deg not in (None, ""):
        right_target = float(right_target_deg)
    left_target = max(left_lo_deg, min(left_hi_deg, left_target))
    right_target = max(right_lo_deg, min(right_hi_deg, right_target))
    _log("张开手臂：目标左J2=%.2f°，右J2=%.2f°（容差 %.2f°）"
         % (left_target, right_target, float(tol_deg)))
    left_deg = right_deg = None
    try:
        left_deg = _pdo_angle(2)
        right_deg = _pdo_angle(9)
        _log("张开手臂：当前左J2=%.2f°，右J2=%.2f°" % (left_deg, right_deg))
    except Exception as exc:  # noqa: BLE001
        _log("张开手臂：读取当前角度失败（%s），直接发送目标" % exc)
    if left_deg is not None and abs(left_deg - left_target) <= float(tol_deg):
        _log("左J2 已在 %.2f°（目标 %.2f°±%.2f°），跳过运动"
             % (left_deg, left_target, float(tol_deg)))
    else:
        left_deg = _guarded_move_retry(2, left_target, speed=speed, timeout=timeout)
    if right_deg is not None and abs(right_deg - right_target) <= float(tol_deg):
        _log("右J2 已在 %.2f°（目标 %.2f°±%.2f°），跳过运动"
             % (right_deg, right_target, float(tol_deg)))
    else:
        right_deg = _guarded_move_retry(9, right_target, speed=speed, timeout=timeout)
    error = max(abs(left_deg - left_target), abs(right_deg - right_target))
    _log("手臂张开完成：左J2=%.2f°，右J2=%.2f°，最大误差 %.2f°"
         % (left_deg, right_deg, error))
    _display("手臂张开误差", "%.2f°" % error)
    return float(error)


def measure_move_soft_limit(joint=1, direction="pos", speed=None,
                            timeout=300.0, current_limit=None,
                            torque_limit=0.0, stall_timeout=2.0,
                            stop_within_deg=None):
    """低速运动到软限位（角度制），返回到位角度(°)。

    direction=pos/neg；运动过程中通过 PDO 共享内存实时读取位置/电流/力矩，
    电流/力矩超限时立即 cancel_goal 并抛异常；进入软限位 ±stop_within_deg
    后即停止动作并视为到位。
    """
    _require_slaves()
    joint = int(joint)
    speed = _perf("speed_ratio", 0.5) if speed is None else speed
    current_limit = (_perf("current_limit_pct", 60.0)
                     if current_limit is None else current_limit)
    stop_within_deg = (_perf("soft_limit_stop_within_deg", 0.8)
                       if stop_within_deg is None else stop_within_deg)
    lo_deg, hi_deg = _soft_limit_deg(joint)
    target = hi_deg if str(direction).lower().startswith("p") else lo_deg
    _log("J%d 目标软限位%s：%.2f°（软限位 %.2f°～%.2f°，到位容差 %.2f°）" % (
        joint, "正" if target == hi_deg else "负", target, lo_deg, hi_deg,
        float(stop_within_deg)))
    return _guarded_move_retry(
        joint, target, speed=speed, timeout=timeout,
        attempts=_perf("retry_attempts", 3),
        current_limit_pct=current_limit,
        torque_limit_nm=torque_limit,
        stall_timeout=stall_timeout,
        stop_within_deg=stop_within_deg)


def measure_soft_limit_angle_deg(joint=1):
    """读取当前关节角（角度制），用于软限位到位确认。

    直接从共享内存 PDO 位置换算，不依赖 ROS、也不控制动作。
    """
    _require_slaves()
    joint = int(joint)
    angle_deg = _pdo_angle(joint)
    _log("J%d 当前角度：%.3f°" % (joint, angle_deg))
    _display("J%d角度" % joint, "%.2f°" % angle_deg)
    return float(angle_deg)


def measure_joint_speed_deg(joint=1, delta=10.0, speed=None):
    """低速转动一小段，返回峰值速度(°/s)，直接走 cia402 CSP。"""
    _require_slaves()
    joint = int(joint)
    cur_deg = _pdo_angle(joint)
    lo_deg, hi_deg = _soft_limit_deg(joint)
    step = float(delta) if (hi_deg - cur_deg) >= (cur_deg - lo_deg) else -float(delta)
    target = max(lo_deg, min(hi_deg, cur_deg + step))
    angle, peak_deg = _csp_move(
        joint, target, speed=speed, timeout=120.0, stop_within_deg=0.1)
    _log("J%d 低速转动 %.2f°→%.2f°，峰值速度 %.3f°/s" % (
        joint, cur_deg, angle, peak_deg))
    _display("J%d速度" % joint, "%.3f°/s" % peak_deg)
    return float(peak_deg)


def measure_joint_home_deg(joint=1, speed=None, timeout=180.0):
    """低速归零，返回归零后的角度(°)，带卡滞保护。"""
    _require_slaves()
    joint = int(joint)
    return _guarded_move(joint, 0.0, speed=speed, timeout=timeout)


def measure_joint_hold_deg(joint=1, target_deg=45.0, speed=None, timeout=180.0):
    """低速运动到保持角度（默认 45°），返回到位角度(°)，带卡滞保护。"""
    _require_slaves()
    joint = int(joint)
    return _guarded_move(joint, float(target_deg), speed=speed, timeout=timeout)


# ────────────────────────────── 运动性能 ──────────────────────────────
def measure_move_limit(joint=1, direction="pos", speed=0.5, timeout=180):
    """运动到限位：返回到位后的角度(rad)。direction=pos/neg。"""
    _require_slaves()
    joint = int(joint)
    lo, hi = JOINT_LIMITS[joint]
    _log("J%d 运动到%s极限，目标 %.3f rad (speed=%.2f)" % (
        joint, "正" if str(direction).lower().startswith("p") else "负",
        hi if str(direction).lower().startswith("p") else lo, float(speed)))
    driver.move_joint_to_limit(joint, direction, speed=float(speed), timeout=float(timeout))
    time.sleep(0.3)
    arm = joint_arm(joint)
    angle = driver.joint_positions(arm)[joint_index(joint)]
    _log("J%d 到位角度: %.4f rad" % (joint, angle))
    _display("J%d角度" % joint, "%.4f rad" % angle)
    return float(angle)


def measure_limit_angle(joint=1):
    """限位角度：返回关节当前角度(rad)（用于“正/负极限角度”用例）。"""
    _require_slaves()
    joint = int(joint)
    arm = joint_arm(joint)
    angle = driver.joint_positions(arm)[joint_index(joint)]
    _log("J%d 当前角度: %.5f rad" % (joint, angle))
    _display("J%d角度" % joint, "%.4f rad" % angle)
    return float(angle)


def measure_joint_speed(joint=1, delta=0.4, speed=0.5):
    """运动速度：让关节正向运动 delta，返回过程中的峰值速度(rad/s)。"""
    _require_slaves()
    joint = int(joint)
    arm = joint_arm(joint)
    idx = joint_index(joint)
    cur = driver.joint_positions(arm)[idx]
    lo, hi = JOINT_LIMITS[joint]
    # 朝空间更大的一侧运动，避免在限位处“动不了”导致峰值速度为 0
    step = float(delta) if (hi - cur) >= (cur - lo) else -float(delta)
    target = max(lo, min(hi, cur + step))

    def _move():
        driver.move_joint(joint, target, speed=float(speed), timeout=120)

    peak = driver.peak_speed(joint, _move, sample_sec=10.0)
    _log("J%d 峰值速度: %.4f rad/s (运动 %.3f -> %.3f)" % (joint, peak, cur, target))
    _display("J%d速度" % joint, "%.4f rad/s" % peak)
    return float(peak)


def measure_joint_home(joint=1, speed=0.5):
    """归零：运动回 0 rad，返回归零后的角度(rad)。"""
    _require_slaves()
    joint = int(joint)
    driver.home_joint(joint, speed=float(speed), timeout=150)
    time.sleep(0.3)
    arm = joint_arm(joint)
    angle = driver.joint_positions(arm)[joint_index(joint)]
    _log("J%d 归零后角度: %.5f rad" % (joint, angle))
    _display("J%d角度" % joint, "%.4f rad" % angle)
    return float(angle)


def measure_move_delta(joint=1, delta=1.0, speed=0.5):
    """正方向运动 delta rad，返回实际位移(rad)。"""
    _require_slaves()
    joint = int(joint)
    arm = joint_arm(joint)
    idx = joint_index(joint)
    before = driver.joint_positions(arm)[idx]
    target = before + float(delta)
    lo, hi = JOINT_LIMITS[joint]
    target = max(lo, min(hi, target))
    driver.move_joint(joint, target, speed=float(speed), timeout=150)
    time.sleep(0.3)
    after = driver.joint_positions(arm)[idx]
    moved = after - before
    _log("J%d 位移: %.4f -> %.4f = %.4f rad" % (joint, before, after, moved))
    _display("J%d位移" % joint, "%.4f rad" % moved)
    return float(moved)


def measure_repeatability(arm="left", cycles=5, target=0.5, speed=None):
    """重复定位精度：往返 N 次，返回到达 target 时位置的峰峰值(rad)。

    直接走 cia402 CSP 位置模式，不依赖 ROS action。
    """
    _require_slaves()
    cycles = int(cycles)
    arm = str(arm).lower()
    joint = 3 if arm.startswith("l") else 10
    target_deg = math.degrees(float(target))
    points = []
    for i in range(cycles):
        _csp_move(joint, target_deg, speed=speed, timeout=120.0)
        time.sleep(0.2)
        points.append(math.radians(_pdo_angle(joint)))
        _log("%s 臂第 %d 次到位: %.5f rad" % (arm, i + 1, points[-1]))
        _csp_move(joint, 0.0, speed=speed, timeout=120.0)
        time.sleep(0.2)
    span = max(points) - min(points)
    _log("%s 臂往返 %d 次，到位峰峰值: %.5f rad" % (arm, cycles, span))
    _display("%s臂重复精度" % arm, "%.5f rad" % span)
    return float(span)


# ────────────────────────────── 交互 / 安全 ──────────────────────────────
def measure_teach_button(arm="left"):
    """示教按钮：模拟按下示教键，返回触发后的 run_mode（3 = TEACH 生效）。"""
    _require_slaves()
    is_left = str(arm).lower().startswith("l")
    keys = TEACH_ADKEY.get("left" if is_left else "right", {})
    press = int(keys.get("press", 3 if is_left else 5))
    release = int(keys.get("release", 4 if is_left else 6))
    topic = TOPICS.get("power_board", "/svc_power_manager/status")
    msg_type = ROS.get("power_board_type", "bt_task_interfaces/msg/PowerBoardStatus")
    driver.publish(topic, msg_type, "{adkey_status: %d}" % press)
    time.sleep(1.0)
    mode = driver.run_mode()
    _log("%s 臂示教按下后 run_mode=%s" % (arm, mode))
    driver.publish(topic, msg_type, "{adkey_status: %d}" % release)
    time.sleep(1.0)
    after = driver.run_mode()
    _log("%s 臂示教松开后 run_mode=%s" % (arm, after))
    _display("%s臂示教" % arm, mode)
    return int(mode)


def measure_collision_state(arm="left"):
    """碰撞急停：读取 /mc/<臂>/collision_state，返回状态数值（0 = 无碰撞）。"""
    _require_slaves()
    arm = "left" if str(arm).lower().startswith("l") else "right"
    rc, out, err = driver.mc(
        "timeout 6 ros2 topic echo %s --once"
        % TOPICS.get("collision_state", "/mc/{arm}_arm/collision_state").format(arm=arm), timeout=20)
    text = out if out.strip() else err
    value = -1          # 解析不到就当失败，避免“静默通过”
    for key in ("state", "collision", "level", "status", "collision_state"):
        m = None
        import re
        m = re.search(r"^\s*%s:\s*(-?\d+)" % key, text, re.M)
        if m:
            value = int(m.group(1))
            break
    if value < 0:
        _log("collision_state 原始内容: %s" % text.strip()[:300])
    _log("%s 臂 collision_state: %d" % (arm, value))
    _display("%s臂碰撞" % arm, value)
    return int(value)


# ────────────────────────────── 整臂动作 ──────────────────────────────
def run_dual_arm_line1(timeout=180):
    """整臂动作：执行「检测线束动作」，返回 1=成功 / 0=失败（数值型）。"""
    ok, text = driver.run_task("jiyi1/dual_arm_line1", timeout=float(timeout))
    _log("dual_arm_line1: %s" % ("成功" if ok else "失败"))
    if not ok:
        _log(text[-500:])
    _display("线束动作", "成功" if ok else "失败")
    return int(1 if ok else 0)
