"""GSD600 伺服电机 EtherCAT 手动正反转测试。

这是一个手动工具，不是 unittest 用例。默认探测从站身份和驱动器状态，
并读取未使能驱动器的编码器位置、实际速度和数字输入。只有显式传入
``--yes`` 才会使能电机并正反转。探测前请先退出其他 EtherCAT 主站会话。

运行前请确认：
1. EtherCAT 网线直连驱动器，本机专用网口默认为 ``eno0``；
2. 电机轴或立柱运动范围内无人、无遮挡，实体急停可用；
3. 使用 sudo（或带 CAP_NET_RAW / CAP_NET_ADMIN）运行本脚本。

示例::

    # 只探测，不使能、不运动
    sudo .venv/bin/python tests/test_ethercat_manual.py --probe

    # 零目标速度使能检查：释放抱闸并验证 CiA402 状态，不发送点动速度
    sudo .venv/bin/python tests/test_ethercat_manual.py --enable-only --yes

    # 首次带载点动只跑一个方向：使用现场已核实的低速原始值
    # 本工位实测 raw_speed_per_rpm=2184.6；5 rpm 对应 0x60FF=10923，200 rpm 对应 436920，不要用 +1 判断电机是否转动。
    sudo .venv/bin/python tests/test_ethercat_manual.py --speed 10923 --hold 1 \
        --direction positive --yes

运动测试需要显式填写已核实的 0x60FF 原始速度（--yes 与 --speed）。
轮廓速度模式按手册 §11.15 使用 Halt 和 0x6041 bit 10 确认停车，
并检查实际位置持续稳定后再反转或退出使能。
"""
import argparse
import math
import struct
import sys
import time

from contextlib import contextmanager
from dataclasses import dataclass

# GSD600 ESI v1.5 固定的 RxPDO 0x1702 / TxPDO 0x1B04 映射。
_IDENTITY = (0x00000911, 0x00000600, 0x00001000)
_RX_MAP = (0x60400010, 0x607A0020, 0x60FF0020, 0x60710010,
           0x60600008, 0x60B80010, 0x607F0020)
_TX_MAP = (0x60410010, 0x60640020, 0x60770010, 0x606C0020, 0x60610008,
           0x60B90010, 0x60BA0020, 0x60BC0020, 0x60FD0020, 0x603F0010)
# 现场驱动器曾返回该 31 字节变体：0x60BA/0x60BC 各重复一次，且不含
# 0x60FD/0x603F。不能把它误判成通信故障；关键运动反馈仍在相同的前段位置。
_TX_MAP_31 = (0x60410010, 0x60640020, 0x60770010, 0x606C0020, 0x60610008,
              0x60B90010, 0x60BA0020, 0x60BA0020, 0x60BC0020, 0x60BC0020)
_RX = struct.Struct("<HiihbHI")
_TX_29 = struct.Struct("<HihibHiiIH")
_TX_31 = struct.Struct("<HihibHiiii")
_TX_LAYOUTS = {_TX_29.size: _TX_29, _TX_31.size: _TX_31}

_PROFILE_VELOCITY = 3
_CYCLE_S = 0.004
_MAX_SPEED = 131072  # 命令行参数的原始值范围上限。实际 0x607F 等于所选速度。
_MIN_POSITION_DELTA = 10  # 运动确认所需的位置增量。
_STOP_JITTER_COUNTS = 3
_STOP_STABLE_S = 0.2
_CONTROL_HALT = 0x010F
_STATUS_HALT_COMPLETE = 0x0400

_AL_STATES = {1: "INIT", 2: "PRE-OP", 3: "BOOT", 4: "SAFE-OP", 8: "OP"}


class DriveError(RuntimeError):
    """EtherCAT 通信、驱动器状态或运动检查失败。"""


@dataclass(frozen=True)
class TxFeedback:
    """两种 TxPDO 布局统一后的反馈；后两项在 31 字节布局中需用 SDO 补读。"""

    status: int
    position: int
    torque: int
    velocity: int
    mode: int
    digital_inputs: int | None
    error_code: int | None
    input_size: int


def _log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def _drive_state(status):
    """返回 CiA402 状态机状态；Switch On Disabled 时忽略 Quick Stop 位。"""
    return 0x40 if status & 0x4F == 0x40 else status & 0x6F


def _faulted(status):
    return bool(status & 0x0008)


def _sdo_read(slave, index, subindex, attempts=3):
    """读取 SDO；对偶发 WKC/邮箱错误重试，SDO abort 不重试。"""
    last = None
    for attempt in range(attempts):
        try:
            return slave.sdo_read(index, subindex)
        except Exception as exc:  # pysoem 的异常类型由扩展模块提供
            last = exc
            if type(exc).__name__ not in {"WkcError", "MailboxError", "TimeoutError"}:
                raise
            if attempt + 1 < attempts:
                time.sleep(0.1)
    raise DriveError(
        f"SDO 0x{index:04X}:{subindex:02X} 连续读取失败：{last}"
    ) from last


def _read_object(slave, index, subindex, fmt):
    return struct.unpack("<" + fmt, _sdo_read(slave, index, subindex))[0]


def _read_array(slave, index, fmt):
    count = _read_object(slave, index, 0, "B")
    if count > 32:
        raise DriveError(f"对象 0x{index:04X} 项数异常：{count}")
    return tuple(_read_object(slave, index, sub, fmt) for sub in range(1, count + 1))


def _read_array_stable(slave, index, fmt, attempts=3):
    """连续读取数组，要求两次结果一致，避免单次 SDO 错位造成误判。"""
    previous = _read_array(slave, index, fmt)
    for _ in range(attempts - 1):
        time.sleep(0.05)
        current = _read_array(slave, index, fmt)
        if current == previous:
            return current
        previous = current
    raise DriveError(f"0x{index:04X} 连续读取结果不稳定，拒绝继续。")


def _read_supported_mapping(slave, index, supported, attempts=6):
    """重试读取 PDO 映射，直到得到已知布局，过滤偶发的 SDO 读取错位。"""
    last = None
    for _ in range(attempts):
        last = _read_array(slave, index, "I")
        if last in supported:
            return last
        time.sleep(0.05)
    expected = " 或 ".join(_format_mapping(mapping) for mapping in supported)
    raise DriveError(
        f"0x{index:04X} 未读到已知映射：实际 {_format_mapping(last or ())}，"
        f"支持 {expected}。请只读核对驱动器实际 PDO 配置。"
    )


def _read_pn_u16(slave, pn):
    """读取 0x2003(Pn600-Pn799) 参数，子索引 = Pn - 600 + 1。"""
    if not 600 <= pn <= 799:
        raise ValueError(f"只支持读取 Pn600-Pn799，收到 Pn{pn}")
    return struct.unpack("<H", _sdo_read(slave, 0x2003, pn - 600 + 1))[0]


def _hex(value):
    return f"0x{value:02X}" if isinstance(value, int) else str(value)


def _format_mapping(mapping):
    return "[" + ", ".join(f"0x{value:08X}" for value in mapping) + "]"


def _log_io_state(slave, context):
    """使能期间读取限位/抱闸相关只读状态，判断轴为何不转。"""
    def safe(read):
        try:
            return read()
        except Exception:  # noqa: BLE001 - 仅诊断展示
            return "<读取失败>"

    pn603 = safe(lambda: _read_pn_u16(slave, 603))
    di = safe(lambda: _read_pn_u16(slave, 724))
    do = safe(lambda: _read_pn_u16(slave, 726))
    alarm = safe(lambda: struct.unpack("<H", _sdo_read(slave, 0x2007, 1))[0])
    _log(
        f"  [{context}] Pn603={pn603} Pn724(DI)={_hex(di)} "
        f"Pn726(DO)={_hex(do)} Pn1200报警={alarm}"
    )


def _assign_pdos(slave, index, mapping):
    slave.sdo_write(index, 0, b"\0")
    for sub, pdo in enumerate(mapping, 1):
        slave.sdo_write(index, sub, struct.pack("<H", pdo))
    slave.sdo_write(index, 0, bytes([len(mapping)]))
    if _read_array(slave, index, "H") != mapping:
        raise DriveError(f"0x{index:04X} PDO 分配回读不一致")


def _assert_drive_disabled(status):
    if status & 0x0004:
        raise DriveError(
            f"接管已阻止：驱动器报告已使能（0x6041=0x{status:04X}）。"
            "请先在当前控制端解除使能后再运行本测试。"
        )


def _unpack_tx(slave):
    """按实际输入长度解析 TxPDO，并统一成 TxFeedback。"""
    input_size = len(slave.input)
    layout = _TX_LAYOUTS.get(input_size)
    if layout is None:
        raise DriveError(
            f"不支持的 TxPDO 输入长度 {input_size} 字节；"
            f"只支持 {sorted(_TX_LAYOUTS)} 字节的已知布局。"
        )

    values = layout.unpack(slave.input)
    if input_size == _TX_29.size:
        return TxFeedback(
            status=values[0],
            position=values[1],
            torque=values[2],
            velocity=values[3],
            mode=values[4],
            digital_inputs=values[8],
            error_code=values[9],
            input_size=input_size,
        )
    return TxFeedback(
        status=values[0],
        position=values[1],
        torque=values[2],
        velocity=values[3],
        mode=values[4],
        digital_inputs=None,
        error_code=None,
        input_size=input_size,
    )


def _tx_digital_inputs(slave, tx):
    """返回 TxPDO 中的 0x60FD；31 字节布局则用只读 SDO 补读。"""
    if tx.digital_inputs is not None:
        return tx.digital_inputs
    return _read_object(slave, 0x60FD, 0, "I")


def _format_tx_digital_inputs(slave, tx):
    try:
        return f"0x{_tx_digital_inputs(slave, tx):08X}"
    except Exception:  # noqa: BLE001 - 仅用于诊断显示
        return "<SDO读取失败>"


def _format_tx_error(tx, slave):
    error = tx.error_code
    if error is None:
        try:
            error = _read_object(slave, 0x603F, 0, "H")
        except Exception:  # noqa: BLE001 - 仅用于诊断显示
            return "<SDO读取失败>"
    return f"0x{error:04X}"


def _raise_if_faulted(tx, slave, context):
    if not (_faulted(tx.status) or tx.error_code):
        return
    error = tx.error_code
    if error is None:
        try:
            error = _read_object(slave, 0x603F, 0, "H")
        except Exception:  # noqa: BLE001 - 保留原始状态字错误
            pass
    error_text = f"0x{error:04X}" if error is not None else "<SDO读取失败>"
    raise DriveError(
        f"{context}时驱动器报警：0x6041=0x{tx.status:04X}，"
        f"错误码 0x603F={error_text}。"
    )


def _exchange(master, slave, control, velocity, speed_limit):
    """交换一次过程数据，返回 TxPDO 解析结果。"""
    slave.output = _RX.pack(
        control, 0, velocity, 0, _PROFILE_VELOCITY, 0, speed_limit
    )
    master.send_processdata()
    wkc = master.receive_processdata(2000)
    if wkc != master.expected_wkc:
        raise DriveError(
            f"过程数据工作计数异常：期望 {master.expected_wkc}，实际 {wkc}。"
        )
    return _unpack_tx(slave)


def _require_healthy(tx, slave, context):
    _raise_if_faulted(tx, slave, context)
    status = tx.status
    if _drive_state(status) != 0x27:
        raise DriveError(f"{context}时驱动器已退出使能（0x6041=0x{status:04X}）。")
    if tx.mode != _PROFILE_VELOCITY:
        raise DriveError(f"{context}时驱动器模式不是 Profile Velocity（0x6061={tx.mode}）。")


def _wait_enabled(master, slave, speed_limit, timeout=5.0):
    """执行 CiA402 使能流程，返回 Operation Enabled 时的 TxPDO。"""
    control = 0
    deadline = time.monotonic() + timeout
    last_status = 0
    while time.monotonic() < deadline:
        tx = _exchange(master, slave, control, 0, speed_limit)
        status = tx.status
        last_status = status
        _raise_if_faulted(tx, slave, "使能过程")
        state = _drive_state(status)
        if state == 0x27:
            _require_healthy(tx, slave, "使能")
            _log("伺服已使能（Operation Enabled）。")
            return tx
        if state == 0x40:
            control = 0x0006  # Shutdown
        elif state == 0x21:
            control = 0x0007  # Switch On
        elif state == 0x23:
            control = _CONTROL_HALT if tx.mode == _PROFILE_VELOCITY else 0x0007
        elif state == 0x07:
            raise DriveError("驱动器处于 Quick Stop，请检查现场状态。")
        else:
            control = 0
        time.sleep(_CYCLE_S)

    raise DriveError(
        f"驱动器未在 {timeout:.1f} 秒内使能，最后状态 0x{last_status:04X}。"
    )


def _wait_stopped(master, slave, speed_limit, timeout=3.0):
    """等待 Halt 零速反馈和连续稳定的实际位置。"""
    deadline = time.monotonic() + timeout
    stable_since = last_sample = None
    low = high = None
    tx = None
    while time.monotonic() < deadline:
        tx = _exchange(master, slave, _CONTROL_HALT, 0, speed_limit)
        _require_healthy(tx, slave, "停车")
        now = time.monotonic()
        position = tx.position
        if stable_since is None or now - last_sample > _STOP_STABLE_S:
            low = high = position
            stable_since = now
        else:
            low, high = min(low, position), max(high, position)
            if high - low > _STOP_JITTER_COUNTS:
                low = high = position
                stable_since = now
        last_sample = now
        if tx.status & _STATUS_HALT_COMPLETE and now - stable_since >= _STOP_STABLE_S:
            return tx
        time.sleep(_CYCLE_S)
    raise DriveError(f"{timeout:.1f} 秒内未确认 PV Halt 停车和位置稳定。最后反馈为 {tx}。")


def _quick_stop(master, slave, speed_limit):
    try:
        _exchange(master, slave, 0x000B, 0, speed_limit)
    except Exception:
        pass


def _disable_servo(master, slave, speed_limit, timeout=2.0):
    """按 CiA402 流程退出使能，最终回到 Switch On Disabled（0x40）。"""
    control = 0x0007
    deadline = time.monotonic() + timeout
    tx = None
    while time.monotonic() < deadline:
        tx = _exchange(master, slave, control, 0, speed_limit)
        state = _drive_state(tx.status)
        if state == 0x40:
            return tx
        if state == 0x27:
            control = 0x0007  # Disable Operation
        elif state == 0x23:
            control = 0x0006  # Shutdown
        else:
            control = 0x0000  # Disable Voltage
        time.sleep(_CYCLE_S)
    return tx


def _run_direction(master, slave, speed, hold, speed_limit, label):
    stopped = _wait_stopped(master, slave, speed_limit)
    _log(f"{label}：目标速度 0x60FF={speed:+d}（原始值），保持 {hold:.1f} 秒。")

    start = time.monotonic()
    next_report = start
    motion_check_at = start + min(1.5, max(0.5, hold * 0.75))
    start_pos = stopped.position
    tx = None
    while True:
        tx = _exchange(master, slave, 0x000F, speed, speed_limit)
        _require_healthy(tx, slave, label)
        now = time.monotonic()
        if (now >= motion_check_at or now - start >= hold) and abs(tx.position - start_pos) < _MIN_POSITION_DELTA:
            raise DriveError(
                f"{label}指令下发后位置未变化（0x6064 停留在 {start_pos}，"
                f"0x606C={tx.velocity} 可能只是噪声）。请检查限位 LSP/LSN（Pn603/接线）、"
                "抱闸是否松开、驱动器使能与机械卡阻。"
            )
        if now >= next_report:
            _log(
                f"  实际速度 0x606C {tx.velocity:+6d} · 位置 0x6064 {tx.position:+10d} · "
                f"状态 0x{tx.status:04X} · DI {_format_tx_digital_inputs(slave, tx)}"
            )
            next_report = now + 0.4
        if now - start >= hold:
            break
        time.sleep(max(0.0, _CYCLE_S - (time.monotonic() - now)))

    _log(f"{label}结束，等待停稳。")
    tx = _wait_stopped(master, slave, speed_limit)
    _log(f"  已停稳，实际速度 {tx.velocity:+d}。")


@contextmanager
def _opened_master(interface):
    try:
        import pysoem
    except ImportError as exc:
        raise DriveError(
            "未安装 pysoem，请先在项目虚拟环境中执行：pip install pysoem"
        ) from exc

    master = pysoem.Master()
    master.always_release_gil = True
    master.sdo_read_timeout = 500000
    master.sdo_write_timeout = 500000
    try:
        master.open(interface)
    except ConnectionError as exc:
        raise DriveError(
            f"PySOEM 无法打开 {interface}。请确认网线已接入正确网口，"
            "并使用 sudo（或 CAP_NET_RAW / CAP_NET_ADMIN）运行。"
        ) from exc

    try:
        yield pysoem, master
    finally:
        try:
            master.close()
        except Exception:
            pass


@contextmanager
def _configure_and_enter_op(pysoem, master, interface, use_dc, speed_limit):
    """检查从站和 PDO，必要时改映射，进入 OP；返回从站。"""
    count = master.config_init()
    if count != 1:
        raise DriveError(
            f"{interface} 上检测到 {count} 个从站，请确认专用网口只直连一台 GSD600。"
        )

    slave = master.slaves[0]
    identity = (slave.man, slave.id, slave.rev)
    if identity != _IDENTITY:
        raise DriveError(
            "从站身份与 GSD600 ESI 不符："
            + "/".join(f"0x{value:08X}" for value in identity)
        )
    _log(
        f"从站：{slave.name} · {interface} · "
        f"Vendor/Product/Rev = "
        + "/".join(f"0x{value:08X}" for value in identity)
    )

    status = _read_object(slave, 0x6041, 0, "H")
    _assert_drive_disabled(status)
    _log(f"Pre-OP 状态字 0x{status:04X}，驱动器未使能。")

    if not _read_object(slave, 0x6502, 0, "I") & (1 << 2):
        raise DriveError("驱动器未声明支持 Profile Velocity 模式。")

    if (_read_object(slave, 0x6084, 0, "I") == 0 or _read_object(slave, 0x6085, 0, "I") == 0
            or _read_object(slave, 0x605A, 0, "h") not in (2, 6)):
        raise DriveError("请核定轮廓减速度和 Quick Stop 参数。")
    if not 20 <= slave.get_watchdog("processdata") <= 500:
        raise DriveError("过程数据看门狗时间应在 20～500 ms 内。")
    original_speed_limit = _read_object(slave, 0x607F, 0, "I")
    if not 1 <= original_speed_limit <= 0x7FFFFFFF:
        raise DriveError(f"0x607F 当前值异常：{original_speed_limit}。")
    if speed_limit is None:
        # 只做零速使能检查时保留驱动器当前 0x607F，不借测试流程改动运行参数。
        speed_limit = original_speed_limit
        _log(f"零速检查将沿用当前 0x607F 最大轮廓速度 {speed_limit}。")
    elif speed_limit > original_speed_limit:
        raise DriveError(
            f"请求的 0x60FF={speed_limit} 超过驱动器当前 0x607F={original_speed_limit}，"
            "拒绝提高最大轮廓速度。"
        )
    else:
        _log(
            f"测试期间临时将 0x607F 最大轮廓速度由 {original_speed_limit} "
            f"限制为 {speed_limit}（退出时恢复）。"
        )
    _log_io_state(slave, "接管前")

    original = {}
    confirmed_mappings = {}
    dc_active = False
    entered_op = False
    try:
        for assignment, pdo, supported_mappings in (
            (0x1C12, 0x1702, (_RX_MAP,)),
            (0x1C13, 0x1B04, (_TX_MAP, _TX_MAP_31)),
        ):
            actual_mapping = _read_supported_mapping(slave, pdo, supported_mappings)
            confirmed_mappings[pdo] = actual_mapping
            previous = _read_array_stable(slave, assignment, "H")
            if previous != (pdo,):
                _log(f"临时设置 0x{assignment:04X} = 0x{pdo:04X}（退出时恢复）。")
                original[assignment] = previous
                _assign_pdos(slave, assignment, (pdo,))

        master.config_map()
        output_size = len(slave.output)
        input_size = len(slave.input)
        if output_size != _RX.size:
            raise DriveError(
                f"输出过程数据长度不符：输出 {output_size}/{_RX.size}。"
            )
        if input_size not in _TX_LAYOUTS:
            raise DriveError(
                f"输入过程数据长度不符：实际 {input_size}，"
                f"只支持 {sorted(_TX_LAYOUTS)} 字节的已知 TxPDO 布局。"
            )
        layout_name = "ESI 标准" if input_size == _TX_29.size else "现场 31 字节兼容"
        _log(f"输入过程数据实际 {input_size} 字节，使用{layout_name}布局解析。")
        if input_size == _TX_31.size:
            _log("  31 字节布局不含 0x60FD/0x603F，将用只读 SDO 补读，不修改 Pn 参数。")
        if input_size == _TX_31.size and confirmed_mappings.get(0x1B04) == _TX_MAP:
            _log(
                "  注意：0x1B04 的 SDO 回读曾返回标准 29 字节映射，"
                "但 config_map 实际分配为 31 字节；以过程数据长度为准确认解析布局。"
            )
        if master.expected_wkc <= 0:
            raise DriveError("过程数据工作计数配置异常。")

        if use_dc:
            if master.config_dc():
                slave.dc_sync(True, int(_CYCLE_S * 1e9))
                dc_active = True
                _log(f"已启用 DC 同步（{_CYCLE_S * 1000:.0f} ms）。")
            else:
                _log("未发现/未启用 DC，使用自由运行模式。")

        if master.state_check(pysoem.SAFEOP_STATE, 2000000) != pysoem.SAFEOP_STATE:
            raise DriveError("从站未进入 SAFE-OP。")
        _log("从站已进入 SAFE-OP。")

        slave.output = _RX.pack(0, 0, 0, 0, _PROFILE_VELOCITY, 0, speed_limit)
        master.send_processdata()
        master.receive_processdata(2000)

        master.state = pysoem.OP_STATE
        master.write_state()
        deadline = time.monotonic() + 2.0
        while master.state_check(pysoem.OP_STATE, 2000) != pysoem.OP_STATE:
            if time.monotonic() >= deadline:
                raise DriveError("驱动器未在 2 秒内进入 OP。")
            master.send_processdata()
            master.receive_processdata(2000)
            time.sleep(_CYCLE_S)
        entered_op = True
        _log("从站已进入 OP，开始过程数据交换。")
        yield slave
    except BaseException:
        if entered_op:
            _quick_stop(master, slave, speed_limit)
        raise
    finally:
        try:
            master.state = pysoem.PREOP_STATE
            master.write_state()
            if master.state_check(pysoem.PREOP_STATE, 500000) != pysoem.PREOP_STATE:
                _log("警告：退出时未确认从站回到 PRE-OP。")
        except Exception as exc:
            _log(f"警告：退出到 PRE-OP 失败：{exc}")
        try:
            if dc_active:
                slave.dc_sync(False, 0)
        except Exception:
            pass
        if entered_op and speed_limit != original_speed_limit:
            try:
                slave.sdo_write(0x607F, 0, struct.pack("<I", original_speed_limit))
                restored = _read_object(slave, 0x607F, 0, "I")
                if restored != original_speed_limit:
                    raise DriveError(
                        f"回读值 {restored} 与预期 {original_speed_limit} 不一致"
                    )
                _log(f"已恢复 0x607F 最大轮廓速度 {original_speed_limit}。")
            except Exception as exc:
                _log(f"警告：恢复 0x607F 失败：{exc}")
        for assignment, previous in original.items():
            try:
                _assign_pdos(slave, assignment, previous)
                _log(f"已恢复 0x{assignment:04X} PDO 分配。")
            except Exception as exc:
                _log(f"警告：恢复 0x{assignment:04X} 失败：{exc}")


def probe(interface):
    """读取诊断数据，不进入 OP 或发送使能指令。"""
    with _opened_master(interface) as (_, master):
        count = master.config_init()
        _log(f"{interface} 上检测到 {count} 个 EtherCAT 从站。")
        for index, slave in enumerate(master.slaves, 1):
            status = _read_object(slave, 0x6041, 0, "H")
            mode = _read_object(slave, 0x6061, 0, "b")
            error = _read_object(slave, 0x603F, 0, "H")
            _log(
                f"  [{index}] {slave.name} · AL {_AL_STATES.get(slave.state, slave.state)} · "
                f"Vendor/Product/Rev = 0x{slave.man:08X}/0x{slave.id:08X}/0x{slave.rev:08X} · "
                f"0x6041=0x{status:04X} · 0x6061={mode} · 0x603F=0x{error:04X}"
            )
        if count == len(master.slaves) == 1:
            slave = master.slaves[0]
            identity = (slave.man, slave.id, slave.rev)
            if identity == _IDENTITY:
                _assert_drive_disabled(status)
                _log("身份与 GSD600 ESI 一致，读取位置、速度和数字输入（SDO）。")
                for sample in range(10):
                    if sample:
                        time.sleep(0.1)
                    position = _read_object(slave, 0x6064, 0, "i")
                    velocity = _read_object(slave, 0x606C, 0, "i")
                    inputs = _read_object(slave, 0x60FD, 0, "I")
                    _log(f"  0x6064={position} · 0x606C={velocity} · 0x60FD=0x{inputs:08X}")
            else:
                _log("警告：从站身份与脚本内置 GSD600 身份不一致，请核对驱动器型号。")
        else:
            _log("尚未连接驱动器，或网口上不止一台从站。")


def run(interface, speed, hold, direction, cycles, use_dc):
    """以现场核实的原始速度运行，出现异常时交由会话发送 Quick Stop。"""
    if speed is None or not 1 <= speed <= _MAX_SPEED:
        raise DriveError(f"运动测试需要 --speed，填写核实后的 0x60FF 原始值（1～{_MAX_SPEED}）。")
    if not math.isfinite(hold) or hold <= 0:
        raise DriveError("保持时间必须是大于 0 的有限值。")
    if cycles < 1:
        raise DriveError("循环次数必须至少为 1。")

    with _opened_master(interface) as (pysoem, master):
        with _configure_and_enter_op(pysoem, master, interface, use_dc, speed) as slave:
            _wait_enabled(master, slave, speed)
            if direction == "positive":
                _run_direction(master, slave, speed, hold, speed, "正方向")
            elif direction == "negative":
                _run_direction(master, slave, -speed, hold, speed, "负方向")
            else:
                for cycle in range(1, cycles + 1):
                    _log(f"===== 第 {cycle}/{cycles} 个来回 =====")
                    _run_direction(master, slave, speed, hold, speed, "正转")
                    _run_direction(master, slave, -speed, hold, speed, "反转")
            tx = _disable_servo(master, slave, speed)
            if tx is None or _drive_state(tx.status) != 0x40:
                raise DriveError("未确认驱动器回到 Switch On Disabled。")
            _log("已退出使能。")


def run_enable_only(interface, use_dc):
    """执行零目标速度的使能检查，不发送非零 0x60FF，也不修改任何 Pn 参数。"""
    with _opened_master(interface) as (pysoem, master):
        with _configure_and_enter_op(pysoem, master, interface, use_dc, None) as slave:
            speed_limit = _read_object(slave, 0x607F, 0, "I")
            if not 1 <= speed_limit <= 0x7FFFFFFF:
                raise DriveError(f"0x607F 当前值异常：{speed_limit}。")

            _log("开始零速使能检查：0x60FF 始终为 0，不发送点动速度。")
            tx = _wait_enabled(master, slave, speed_limit)
            start_position = tx.position
            max_delta = 0
            _log_io_state(slave, "使能后")
            deadline = time.monotonic() + 3.0
            next_report = 0.0
            while time.monotonic() < deadline:
                tx = _exchange(master, slave, _CONTROL_HALT, 0, speed_limit)
                _require_healthy(tx, slave, "零速保持")
                now = time.monotonic()
                max_delta = max(max_delta, abs(tx.position - start_position))
                if now >= next_report:
                    _log(
                        f"  0x6041=0x{tx.status:04X} · 0x6060/61={_PROFILE_VELOCITY}/{tx.mode} · "
                        f"0x6064={tx.position} · 0x606C={tx.velocity} · "
                        f"0x60FD={_format_tx_digital_inputs(slave, tx)} · "
                        f"0x603F={_format_tx_error(tx, slave)}"
                    )
                    next_report = now + 0.5
                time.sleep(_CYCLE_S)

            _log_io_state(slave, "零速保持结束")
            _log(f"零速期间位置最大变化 {max_delta} 个 0x6064 计数。")
            tx = _disable_servo(master, slave, speed_limit)
            if tx is None or _drive_state(tx.status) != 0x40:
                raise DriveError("未确认驱动器回到 Switch On Disabled。")
            _log("零速使能检查完成，已安全退出使能。")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="GSD600 伺服 EtherCAT 手动正反转测试（默认只探测，不运动）。",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "-i", "--interface", default="eno0", help="连接驱动器的 EtherCAT 专用网口"
    )
    parser.add_argument(
        "--probe", action="store_true", help="仅只读探测从站，不使能也不运动"
    )
    parser.add_argument(
        "--enable-only", action="store_true",
        help="零目标速度使能检查：0x60FF 始终为 0，观察状态、限位和抱闸后自动退出使能"
    )
    parser.add_argument(
        "--yes", action="store_true", help="确认现场安全，执行使能和正反转"
    )
    parser.add_argument(
        "--speed", type=int, default=None,
        help=f"已核实的 0x60FF 目标速度绝对值（原始值，1～{_MAX_SPEED}）",
    )
    parser.add_argument(
        "--hold", type=float, default=2.0, help="每个方向保持时间（秒）"
    )
    parser.add_argument(
        "--direction", choices=("positive", "negative", "both"), default="both",
        help="运动测试方向；首次带载核查建议用 positive 或 negative 单方向"
    )
    parser.add_argument(
        "-c", "--cycles", type=int, default=1, help="正转+反转的循环次数"
    )
    parser.add_argument(
        "--no-dc", action="store_true", help="不启用 DC 分布式时钟，使用自由运行"
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.probe or not args.yes:
            if not args.probe:
                _log("安全提示：默认只做探测。确认现场安全后加 --yes 才会使能电机。")
            probe(args.interface)
            return 0
        if args.enable_only:
            _log(f"即将在 {args.interface} 上做零目标速度使能检查，不会下发点动速度。")
            _log("请确认立柱在上下限位之间，运动范围内无人、无遮挡，实体急停可用。3 秒后开始……")
            for remaining in (3, 2, 1):
                _log(f"  {remaining}")
                time.sleep(1)
            run_enable_only(args.interface, not args.no_dc)
            _log("检查完成。")
            return 0
        speed = args.speed
        if speed is None or not 1 <= speed <= _MAX_SPEED:
            raise DriveError(f"运动测试需要 --speed，填写核实后的 0x60FF 原始值（1～{_MAX_SPEED}）。")
        if args.direction == "both":
            motion_description = f"执行 {args.cycles} 个来回，目标速度为 ±{speed}"
        else:
            signed_speed = speed if args.direction == "positive" else -speed
            motion_description = f"执行单方向测试，目标速度 0x60FF={signed_speed:+d}"
        _log(f"即将在 {args.interface} 上{motion_description}，"
             f"0x607F 上限为 {speed}（原始值）。")
        _log("请确认运动范围内无人、无遮挡，急停可用。3 秒后开始……")
        for remaining in (3, 2, 1):
            _log(f"  {remaining}")
            time.sleep(1)
        run(args.interface, speed, args.hold, args.direction, args.cycles, not args.no_dc)
        _log("测试完成。")
        return 0
    except DriveError as exc:
        _log(f"失败：{exc}")
        return 1
    except KeyboardInterrupt:
        _log("已中止。")
        return 130
    except Exception as exc:
        _log(f"未预期异常：{type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
