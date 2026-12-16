# -*- coding: utf-8 -*-
"""整机测试 · 头部 / 腰部（cia402 直接位置接口）。

手臂测试使用 ROS 运控接口；手臂测试结束后停止运控（保留 EtherCAT 主站），
头部/腰部改为直接调用 `cia402_csp_tools -s <轴号> -v <增量>`，位置/电流
通过 `ethercat upload -p <物理从站> 0x6064 / 0x6041 / 0x6077` 读取。

轴号与物理从站来自 arm_interface.yaml 的 whole_machine 段：
    腰部：pitch=15(p16), yaw=16(p17)
    头部：pitch=18(p19), yaw=19(p20)
角度输入统一为「度」，内部按 counts_per_rad 换算成脉冲。
"""

import math
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "arm"))

import arm_driver as _arm_driver  # noqa: E402
try:
    import shared_memory as _shm  # noqa: E402
except Exception:
    _shm = None

try:
    import test_api
except ImportError:
    class _StubApi(object):
        @staticmethod
        def log(msg):
            print(msg)

        @staticmethod
        def set_display_info(key, value):
            pass

    test_api = _StubApi()


driver = _arm_driver.driver
INTERFACE = _arm_driver.INTERFACE
WHOLE = INTERFACE.get("whole_machine") or {}
JOG = _arm_driver.JOG or {}
DEG2RAD = math.pi / 180.0

HEAD_LIMIT_RAD = {"yaw": math.radians(90.0),
                  "pitch_pos": math.radians(30.0),
                  "pitch_neg": math.radians(-50.0)}
HEAD_LIMIT_DEG = {"yaw": (-90.0, 90.0), "pitch": (-50.0, 30.0)}
MAX_HEAD_TEST_DEG = 95.0
MAX_WAIST_TEST_DEG = 10.0

WAIST_COUNTS_PER_RAD = 131072.0 * 101.0 / (2.0 * math.pi)
HEAD_COUNTS_PER_RAD = 524288.0 / (2.0 * math.pi)


def _log(message):
    try:
        test_api.log(str(message))
    except Exception:
        print(message)


def _display(key, value):
    try:
        test_api.set_display_info(key, str(value))
    except Exception:
        pass


def _normalise_axis(axis):
    text = str(axis).strip().lower()
    if text in ("yaw", "偏航", "左右", "左转", "右转"):
        return "yaw"
    if text in ("pitch", "俯仰", "抬头", "低头", "上下"):
        return "pitch"
    raise ValueError("未知轴向: %s（可选 yaw / pitch）" % axis)


def _part_cfg(part):
    return WHOLE.get(part) or {}


def _axis_meta(part, axis):
    """返回 (逻辑轴号, 物理从站, counts/rad, reverse)。"""
    axis = _normalise_axis(axis)
    cfg = _part_cfg(part)
    axes = cfg.get("axes") or {}
    physical = cfg.get("physical") or {}
    reverse = cfg.get("reverse") or {}
    if axis not in axes:
        raise ValueError("%s 未配置 %s 轴号" % (part, axis))
    axis_no = int(axes[axis])
    phys = int(physical.get(axis, axis_no + 1))
    cpr = float(cfg.get("counts_per_rad",
                         HEAD_COUNTS_PER_RAD if part == "head"
                         else WAIST_COUNTS_PER_RAD))
    rev = int(reverse.get(axis, 0))
    return axis_no, phys, cpr, rev


def _read_sdo(phys, index, dtype="int32"):
    return int(driver.sdo_slave(int(phys), int(index), dtype=dtype))


def _pdo_name(part, axis):
    axis = _normalise_axis(axis)
    return "H1" if axis == "pitch" else "H2"


def _read_counts(part, axis, stream=None):
    """腰部走 SDO（p16/p17）；头部 18/19 走共享内存 PDO（ethercat upload 访问不到）。"""
    if part == "head":
        if _shm is None:
            raise _arm_driver.ArmDriverError("缺少 shared_memory.py，无法读取头部位置")
        name = _pdo_name(part, axis)
        frame = None
        if stream is not None:
            frame = stream.read(timeout=2.0)
            # 丢弃积压帧，始终用最新实际位置判断停止点
            if hasattr(stream, "_buffer"):
                while True:
                    newer = stream.read(timeout=0.0)
                    if newer is None:
                        break
                    frame = newer
        if frame is None:
            s = _shm.open_stream(driver, interval=0.05)
            try:
                frame = s.read(timeout=5.0)
            finally:
                s.stop()
        item = (frame.get("joints") or {}).get(name) if frame else None
        if not item:
            raise _arm_driver.ArmDriverError("共享内存中无头部 %s 数据" % name)
        # 头部 TxPDO 布局与手臂不同：head_position 位于从站块内偏移 19，
        # 不带手臂的 72 字节 TxPDO 头（tx_offset=0），现场直接 CSP 已验证
        return int(item.get("head_position", item["position"]))
    _axis_no, phys, _cpr, _rev = _axis_meta(part, axis)
    return _read_sdo(phys, 0x6064, "int32")


def _counts_to_deg(part, axis, counts):
    _axis_no, _phys, cpr, rev = _axis_meta(part, axis)
    deg = float(counts) / cpr / DEG2RAD
    return -deg if rev else deg


def _deg_to_counts(part, axis, deg):
    _axis_no, _phys, cpr, rev = _axis_meta(part, axis)
    counts = float(deg) * DEG2RAD * cpr
    return -counts if rev else counts


def _csp_jog_command(axis_no, step):
    template = (JOG.get("commands") or {}).get("jog") or (
        "cd {enter_dir} && echo '{sudo_password}' | sudo -S "
        "{cia402_csp_tools} -s {joint} -v {speed}")
    return template.format(
        enter_dir=JOG.get("enter_dir", "/opt/zioneer_etherkit"),
        sudo_password=JOG.get("sudo_password", "123"),
        cia402_csp_tools=JOG.get(
            "cia402_csp_tools", "/opt/zioneer_etherkit/bin/cia402_csp_tools"),
        joint=int(axis_no), speed=int(step))


def _enable_jog_command(axis_no):
    template = (JOG.get("commands") or {}).get("enable") or (
        "cd {enter_dir} && echo '{sudo_password}' | sudo -S "
        "{cia402_tools} -s {joint} -m {enable_mode}")
    return template.format(
        enter_dir=JOG.get("enter_dir", "/opt/zioneer_etherkit"),
        sudo_password=JOG.get("sudo_password", "123"),
        cia402_tools=JOG.get(
            "cia402_tools", "/opt/zioneer_etherkit/bin/cia402_tools"),
        joint=int(axis_no), enable_mode=JOG.get("enable_mode", 8))


def _ensure_axis_enabled(part, axis):
    """若驱动未处于 Operation Enabled，则用 cia402_tools -m 8 使能。"""
    axis_no, phys, _cpr, _rev = _axis_meta(part, axis)
    try:
        status = _read_sdo(phys, 0x6041, "uint16")
    except Exception:
        status = 0
    if (status & 0x6F) == 0x27:
        return
    _log("[%s] %s 轴使能（status=0x%04X，axis=%d）"
         % (part, axis, status, int(axis_no)))
    rc, out, err = driver.run(_enable_jog_command(axis_no), timeout=30)
    if rc != 0:
        _log("[%s] %s 轴使能命令返回 %s：%s"
             % (part, axis, rc, (err or out).strip()[:160]))
    time.sleep(1.0)
    try:
        after = _read_sdo(phys, 0x6041, "uint16")
        _log("[%s] %s 使能后状态字 0x%04X" % (part, axis, after))
    except Exception as exc:
        _log("[%s] %s 使能后状态字读取失败：%s" % (part, axis, exc))


def _move_axis(part, axis, target_deg, speed=0.5, timeout=120.0,
               stop_within_deg=None):
    """用 cia402_csp_tools 把单个头部/腰部轴移动到目标角度。

    返回 (到位角度°, 起始角度°, 峰值速度°/s)。
    """
    axis_no, phys, cpr, _rev = _axis_meta(part, axis)
    cfg = _part_cfg(part)
    target_counts = _deg_to_counts(part, axis, target_deg)
    tol_deg = (float(stop_within_deg) if stop_within_deg is not None
               else float(cfg.get("stop_within_deg", 0.3)))
    tol_counts = tol_deg * DEG2RAD * cpr
    stream = None
    if part == "head" and _shm is not None:
        stream = _shm.open_stream(driver, interval=0.05)
    start_counts = _read_counts(part, axis, stream)
    start_deg = _counts_to_deg(part, axis, start_counts)
    delta = target_counts - start_counts
    _log("[%s] %s 直接CSP：%.3f° → %.3f°（axis=%d, p%d）"
         % (part, axis, start_deg, float(target_deg), axis_no, phys))
    if abs(delta) <= tol_counts:
        if stream is not None:
            stream.stop()
        return start_deg, start_deg, 0.0

    # 腰部 TC600E 必须处于 Operation Enabled 才能接受 CSP 目标；
    # 未使能时先自动使能一次，仍失败再给出明确原因，避免白等 120 秒。
    if part == "waist":
        try:
            status = _read_sdo(phys, 0x6041, "uint16")
        except Exception as exc:
            raise _arm_driver.ArmDriverError(
                "[腰部] %s 状态字读取失败：%s" % (axis, exc))
        if (status & 0x6F) != 0x27:
            _ensure_axis_enabled(part, axis)
            try:
                status = _read_sdo(phys, 0x6041, "uint16")
            except Exception as exc:
                raise _arm_driver.ArmDriverError(
                    "[腰部] %s 使能后状态字读取失败：%s" % (axis, exc))
        if (status & 0x6F) != 0x27:
            raise _arm_driver.ArmDriverError(
                "[腰部] %s 驱动未使能（status=0x%04X，需 Operation Enabled 0x0027）；"
                "请先使能/清故障再测试" % (axis, status))

    max_deg_s = max(0.5, float(cfg.get("max_speed_deg_s", 10.0)) * float(speed))
    step = max(1, int(round(max_deg_s * DEG2RAD * cpr * 0.002)))
    delta_sign = 1 if delta > 0 else -1
    v = step if delta > 0 else -step

    client = driver.connect()
    channel = client.get_transport().open_session(timeout=5.0)
    channel.exec_command(_csp_jog_command(axis_no, v))
    t_start = time.time()
    start_timeout = float(cfg.get("start_timeout_s", 10.0))
    last_counts = start_counts
    last_t = time.time()
    peak_deg_s = 0.0
    moved = False
    last_log = 0.0
    try:
        while True:
            if time.time() - t_start > float(timeout):
                raise _arm_driver.ArmDriverError(
                    "[%s] %s 直接CSP 运动超时（%.0fs，位置 %.3f°→%.3f°）"
                    % (part, axis, float(timeout), start_deg,
                       _counts_to_deg(part, axis, last_counts)))
            time.sleep(0.05)
            try:
                pos = _read_counts(part, axis, stream)
            except Exception:
                continue
            now = time.time()
            if pos != last_counts:
                moved = True
            if now > last_t:
                peak_deg_s = max(
                    peak_deg_s,
                    abs(pos - last_counts) / cpr / DEG2RAD / (now - last_t))
            last_counts, last_t = pos, now
            if now - last_log >= 0.5:
                _log("[%s] %s 位置 %.3f°（目标 %.3f°）"
                     % (part, axis, _counts_to_deg(part, axis, pos),
                        float(target_deg)))
                last_log = now
            if not moved and (time.time() - t_start) > start_timeout:
                raise _arm_driver.ArmDriverError(
                    "[%s] %s 动作未启动（%.0fs 内位置无变化：%.3f°；"
                    "检查驱动是否 Fault / 模式是否 CSP / 位置反馈是否有效）"
                    % (part, axis, start_timeout,
                       _counts_to_deg(part, axis, last_counts)))
            if part != "head":
                try:
                    cur = abs(_read_sdo(phys, 0x6077, "int16")) / 10.0
                except Exception:
                    cur = 0.0
                limit = float(cfg.get("current_limit_pct", 60.0))
                if limit > 0 and cur > limit:
                    raise _arm_driver.ArmDriverError(
                        "[%s] %s 电流 %.1f%% 超限，停止直接CSP"
                        % (part, axis, cur))
            # 沿运动方向剩余量 <= 容差，或已越过目标
            if (target_counts - pos) * delta_sign <= tol_counts:
                break
        return (_counts_to_deg(part, axis, last_counts), start_deg, peak_deg_s)
    finally:
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
        try:
            channel.close()
        except Exception:
            pass
        try:
            driver.stop_motion_tools()
        except Exception:
            pass


def _check_angle_deg(angle_deg, limit, max_test, label):
    angle = float(angle_deg)
    if not math.isfinite(angle):
        raise ValueError("%s 角度必须是有限数值" % label)
    if abs(angle) > abs(float(max_test)):
        raise ValueError("%s 角度 %.2f° 超过测试安全上限 %.2f°"
                         % (label, angle, max_test))
    low, high = limit
    if angle < low or angle > high:
        raise ValueError("%s 角度 %.2f° 超出机械限位 [%.2f, %.2f]"
                         % (label, angle, low, high))
    return angle


def measure_start_master(timeout=90.0):
    driver.start_master_only(timeout=float(timeout))
    _log("[主站] EtherCAT 主站已就绪")
    _display("EtherCAT主站", "已启动")
    return 1


def measure_stop_master(timeout=15.0):
    driver.stop_master_only(timeout=float(timeout))
    _log("[主站] EtherCAT 主站已停止")
    _display("EtherCAT主站", "已停止")
    return 1


# ────────────────────────────── 头部 ──────────────────────────────
def measure_head_position():
    yaw = _counts_to_deg("head", "yaw", _read_counts("head", "yaw"))
    pitch = _counts_to_deg("head", "pitch", _read_counts("head", "pitch"))
    result = {
        "yaw_rad": yaw * DEG2RAD, "pitch_rad": pitch * DEG2RAD,
        "yaw_deg": yaw, "pitch_deg": pitch,
    }
    _log("[头部] 当前 yaw=%.4f rad (%.2f°), pitch=%.4f rad (%.2f°)"
         % (yaw * DEG2RAD, yaw, pitch * DEG2RAD, pitch))
    return result


def measure_head_move(axis="pitch", angle_deg=20.0, direction=1, speed=0.5,
                      settle_s=1.0, timeout=60.0):
    axis = _normalise_axis(axis)
    sign = 1.0 if float(direction) >= 0 else -1.0
    angle = _check_angle_deg(sign * float(angle_deg), HEAD_LIMIT_DEG[axis],
                             MAX_HEAD_TEST_DEG, "头部 %s" % axis)
    actual_deg, _start, _peak = _move_axis(
        "head", axis, angle, speed=speed, timeout=timeout)
    time.sleep(max(0.0, float(settle_s)))
    actual_deg = _counts_to_deg("head", axis, _read_counts("head", axis))
    error = (actual_deg - angle) * DEG2RAD
    result = {
        "axis": axis,
        "target_deg": angle,
        "target_rad": angle * DEG2RAD,
        "actual_deg": actual_deg,
        "actual_rad": actual_deg * DEG2RAD,
        "error_rad": error,
        "error_deg": error / DEG2RAD,
        "pulse_equiv": _deg_to_counts("head", axis, angle),
    }
    _log("[头部] %s 目标 %.2f°，实际 %.2f°，误差 %.4f rad"
         % (axis, angle, actual_deg, error))
    _display("头部%s误差" % axis, "%.2f°" % result["error_deg"])
    return result


def measure_head_limit(axis="yaw", direction=1, speed=0.5,
                       settle_s=2.0, timeout=90.0, angle_deg=None):
    """头部极限测试：目标角度优先取计划里的 angle_deg（带符号，单位°）。

    未填 angle_deg 时回退到脚本内的默认极限：
    yaw ±90°；pitch 正向 +30°、负向 -50°。
    """
    axis = _normalise_axis(axis)
    sign = 1.0 if float(direction) >= 0 else -1.0
    if angle_deg not in (None, ""):
        target_deg = float(angle_deg)
        # 计划里如果只填正数，仍按 direction 决定方向
        if sign < 0 and target_deg > 0:
            target_deg = -target_deg
        elif sign > 0 and target_deg < 0:
            target_deg = -target_deg
    else:
        if axis == "yaw":
            target = HEAD_LIMIT_RAD["yaw"] * sign
        else:
            target = (HEAD_LIMIT_RAD["pitch_pos"] if sign > 0
                      else HEAD_LIMIT_RAD["pitch_neg"])
        target_deg = target / DEG2RAD
    target_deg = _check_angle_deg(
        target_deg, (-MAX_HEAD_TEST_DEG, MAX_HEAD_TEST_DEG),
        MAX_HEAD_TEST_DEG, "头部 %s 极限" % axis)
    target = target_deg * DEG2RAD
    _move_axis("head", axis, target_deg, speed=speed, timeout=timeout)
    time.sleep(max(0.0, float(settle_s)))
    actual_deg = _counts_to_deg("head", axis, _read_counts("head", axis))
    error = (actual_deg - target_deg) * DEG2RAD
    result = {
        "axis": axis,
        "target_rad": target,
        "target_deg": target_deg,
        "actual_rad": actual_deg * DEG2RAD,
        "actual_deg": actual_deg,
        "error_rad": error,
        "error_deg": error / DEG2RAD,
        "pulse_equiv": _deg_to_counts("head", axis, target_deg),
    }
    _log("[头部] %s 极限目标 %.2f°，实际 %.2f°，误差 %.4f rad"
         % (axis, target_deg, actual_deg, error))
    _display("头部%s极限误差" % axis, "%.4f rad" % error)
    return result


def measure_head_axis_home(axis="yaw", speed=0.5, settle_s=1.0, timeout=60.0,
                           target_deg=0.0):
    """头部单个轴回目标角度（默认 0°），用于左右极限 / 俯仰极限测试后。"""
    axis = _normalise_axis(axis)
    _move_axis("head", axis, float(target_deg), speed=speed, timeout=timeout)
    time.sleep(max(0.0, float(settle_s)))
    deg = _counts_to_deg("head", axis, _read_counts("head", axis))
    _log("[头部] %s 回0：%.3f°" % (axis, deg))
    _display("头部%s回0" % axis, "%.2f°" % deg)
    return {"axis": axis, "angle_deg": deg, "angle_rad": deg * DEG2RAD}


def measure_head_home(speed=0.5, settle_s=1.5, timeout=60.0):
    _move_axis("head", "pitch", 0.0, speed=speed, timeout=timeout)
    _move_axis("head", "yaw", 0.0, speed=speed, timeout=timeout)
    time.sleep(max(0.0, float(settle_s)))
    yaw = _counts_to_deg("head", "yaw", _read_counts("head", "yaw"))
    pitch = _counts_to_deg("head", "pitch", _read_counts("head", "pitch"))
    max_abs = max(abs(yaw), abs(pitch)) * DEG2RAD
    result = {
        "yaw_rad": yaw * DEG2RAD, "pitch_rad": pitch * DEG2RAD,
        "max_abs_rad": max_abs, "max_abs_deg": max_abs / DEG2RAD,
    }
    _log("[头部] 回原位后 yaw=%.4f°, pitch=%.4f°，最大偏差 %.4f rad"
         % (yaw, pitch, max_abs))
    _display("头部回零偏差", "%.4f rad" % max_abs)
    return result


# ────────────────────────────── 腰部 ──────────────────────────────
def measure_waist_position():
    yaw = _counts_to_deg("waist", "yaw", _read_counts("waist", "yaw"))
    pitch = _counts_to_deg("waist", "pitch", _read_counts("waist", "pitch"))
    result = {
        "yaw_rad": yaw * DEG2RAD, "pitch_rad": pitch * DEG2RAD,
        "yaw_deg": yaw, "pitch_deg": pitch,
    }
    _log("[腰部] 当前 yaw=%.4f rad (%.2f°), pitch=%.4f rad (%.2f°)"
         % (yaw * DEG2RAD, yaw, pitch * DEG2RAD, pitch))
    return result


def measure_waist_move(axis="yaw", angle_deg=5.0, direction=1, speed=0.3,
                       settle_s=1.0, timeout=120.0):
    axis = _normalise_axis(axis)
    sign = 1.0 if float(direction) >= 0 else -1.0
    angle = _check_angle_deg(sign * float(angle_deg),
                             (-MAX_WAIST_TEST_DEG, MAX_WAIST_TEST_DEG),
                             MAX_WAIST_TEST_DEG, "腰部 %s" % axis)
    _move_axis("waist", axis, angle, speed=speed, timeout=timeout)
    time.sleep(max(0.0, float(settle_s)))
    actual_deg = _counts_to_deg("waist", axis, _read_counts("waist", axis))
    error = (actual_deg - angle) * DEG2RAD
    result = {
        "axis": axis,
        "target_deg": angle,
        "target_rad": angle * DEG2RAD,
        "actual_deg": actual_deg,
        "actual_rad": actual_deg * DEG2RAD,
        "error_rad": error,
        "error_deg": error / DEG2RAD,
        "pulse_equiv": _deg_to_counts("waist", axis, angle),
    }
    _log("[腰部] %s 目标 %.2f°，实际 %.2f°，误差 %.4f rad"
         % (axis, angle, actual_deg, error))
    _display("腰部%s误差" % axis, "%.2f°" % result["error_deg"])
    return result


def measure_waist_home(speed=0.3, settle_s=1.5, timeout=120.0):
    _move_axis("waist", "pitch", 0.0, speed=speed, timeout=timeout)
    _move_axis("waist", "yaw", 0.0, speed=speed, timeout=timeout)
    time.sleep(max(0.0, float(settle_s)))
    yaw = _counts_to_deg("waist", "yaw", _read_counts("waist", "yaw"))
    pitch = _counts_to_deg("waist", "pitch", _read_counts("waist", "pitch"))
    max_abs = max(abs(yaw), abs(pitch)) * DEG2RAD
    result = {
        "yaw_rad": yaw * DEG2RAD, "pitch_rad": pitch * DEG2RAD,
        "max_abs_rad": max_abs, "max_abs_deg": max_abs / DEG2RAD,
    }
    _log("[腰部] 回零后 yaw=%.4f°, pitch=%.4f°，最大偏差 %.4f rad"
         % (yaw, pitch, max_abs))
    _display("腰部回零偏差", "%.4f rad" % max_abs)
    return result


def measure_waist_pulse_value(angle_deg=5.0):
    angle = float(angle_deg)
    if abs(angle) > MAX_WAIST_TEST_DEG:
        raise ValueError("腰部换算角度 %.2f° 超过安全上限 %.2f°"
                         % (angle, MAX_WAIST_TEST_DEG))
    _axis_no, _phys, cpr, _rev = _axis_meta("waist", "yaw")
    counts = angle * DEG2RAD * cpr
    _log("[腰部] %.2f° = %.4f rad = %.0f counts（131072×101 counts/rev）"
         % (angle, angle * DEG2RAD, counts))
    return {"angle_deg": angle, "angle_rad": angle * DEG2RAD, "counts": counts}


def measure_head_pulse_value(angle_deg=20.0):
    angle = float(angle_deg)
    if abs(angle) > MAX_HEAD_TEST_DEG:
        raise ValueError("头部换算角度 %.2f° 超过安全上限 %.2f°"
                         % (angle, MAX_HEAD_TEST_DEG))
    _axis_no, _phys, cpr, _rev = _axis_meta("head", "pitch")
    counts = angle * DEG2RAD * cpr
    _log("[头部] %.2f° = %.4f rad = %.0f counts（524288 counts/rev）"
         % (angle, angle * DEG2RAD, counts))
    return {"angle_deg": angle, "angle_rad": angle * DEG2RAD, "counts": counts}
