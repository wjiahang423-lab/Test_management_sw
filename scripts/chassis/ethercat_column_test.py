"""商服立柱 GSD600 EtherCAT 点动与通信检查。"""
import math
import secrets
import socket
import struct
import sys
import threading
import time
from contextlib import contextmanager

from app.core import syslog


_ETHERTYPE = 0x88A4
_BROADCAST_READ = 0x07
_AL_STATUS_REGISTER = 0x0130
_AL_READ_SIZE = 6  # 0x0130 状态字至 0x0135 状态码
_PACKET_HEADER_SIZE = 16  # 以太网头 14 字节，EtherCAT 帧头 2 字节
_DATAGRAM_HEADER = struct.Struct("<BBHHHH")
_DATAGRAM_SIZE = _DATAGRAM_HEADER.size + _AL_READ_SIZE + 2
_AL_STATES = {1: "INIT", 2: "PRE-OP", 3: "BOOT", 4: "SAFE-OP", 8: "OP"}

# GSD600 ESI v1.5 的 0x1702 / 0x1B04 固定映射，写入 OP 前核对实际映射。
_IDENTITY = (0x00000911, 0x00000600, 0x00001000)
_RX_MAP = (0x60400010, 0x607A0020, 0x60FF0020, 0x60710010, 0x60600008, 0x60B80010, 0x607F0020)
_TX_MAP = (0x60410010, 0x60640020, 0x60770010, 0x606C0020, 0x60610008, 0x60B90010,
           0x60BA0020, 0x60BC0020, 0x60FD0020, 0x603F0010)
_TX_MAP_31 = (0x60410010, 0x60640020, 0x60770010, 0x606C0020, 0x60610008, 0x60B90010,
              0x60BA0020, 0x60BA0020, 0x60BC0020, 0x60BC0020)
_RX = struct.Struct("<HiihbHI")
_TX_29 = struct.Struct("<HihibHiiIH")
_TX_31 = struct.Struct("<HihibHiiii")
_TX = _TX_29  # 兼容仅检查 ESI 标准映射的既有离线测试。
_TX_LAYOUTS = {_TX_29.size: _TX_29, _TX_31.size: _TX_31}
_PROFILE_VELOCITY = 3
_CYCLE_S = 0.004
_AUX_SDO_READ_INTERVAL_S = 0.05
_AUX_SDO_STALE_S = 0.2
_DEFAULT_RAW_SPEED_PER_RPM = 10923 / 5
_DEFAULT_VELOCITY_DEADBAND = 10
_MAX_POSITION_JITTER_COUNTS = 15
_MAX_BENCH_POSITION_JITTER_COUNTS = 3
_POSITION_STABLE_S = 0.2
_STOP_CONFIRM_S = 1.0
_JOG_INITIAL_COMMAND_S = 2.0
_JOG_HEARTBEAT_S = 0.25
_JOG_REVERSE_CONFIRM_S = 0.1
# 0x60FF 是 CiA 402 的有符号目标速度，不是实际速度；物理单位由 GSD600 参数定义。
# 本工位只接受已核实的原始值，不能把 RPM 直接填入 max_speed；停稳以 0x6064 为准。
_OPERATION_ENABLED = 0x27
_CONTROL_SHUTDOWN = 0x0006
_CONTROL_SWITCH_ON = 0x0007
_CONTROL_QUICK_STOP = 0x000B
_CONTROL_ENABLE_OPERATION = 0x000F
_CONTROL_HALT = _CONTROL_ENABLE_OPERATION | 0x0100
_STATUS_HALT_COMPLETE = 0x0400  # §11.15.2: Bit 10 means zero speed while Halt is active.
_STATUS_ZERO_SPEED = 0x1000
_LIMIT_WARNING_CODES = frozenset((0x0033, 0x0039))  # AL.51 行程限、AL.57 反向行程限
_FATAL_DRIVE_ERROR_NAMES = {
    0x0032: "AL.50 伺服紧急停止警告（EMG 为 OFF）",
    0x0038: "AL.56 EtherCAT 总线通信异常",
}
_BUS_LOCK = threading.Lock()


def _drive_state(status):
    # CiA402 ignores the Quick Stop bit in Switch On Disabled.
    return 0x40 if status & 0x4f == 0x40 else status & 0x6f


def _is_limit_warning(error, status):
    """AL.51/AL.57 是方向性限位警告，不是 CiA402 Fault。"""
    return error in _LIMIT_WARNING_CODES and not status & 0x0008


def _is_fatal_drive_error(error, status):
    return bool(error and not _is_limit_warning(error, status))


def _drive_error_message(error, status):
    if not error:
        return ""
    if _is_limit_warning(error, status):
        name = "AL.51 行程限警告" if error == 0x0033 else "AL.57 反向行程限警告"
        return f"{name} 0x{error:04X}（仅限制已触发限位方向）"
    name = _FATAL_DRIVE_ERROR_NAMES.get(error)
    return f"{name} 0x{error:04X}" if name else f"驱动器报错 0x{error:04X}"


def _probe_column_bus_windows(interface: str, result: dict) -> dict:
    """通过 PySOEM/Npcap 只读探测 Windows 网卡，不进入 OP 或发送过程数据。"""
    try:
        import pysoem
    except Exception as exc:  # noqa: BLE001 - 将缺包转换为现场可读提示
        return {**result, "message": f"Windows EtherCAT 探测需要 pysoem：{exc}"}

    master = pysoem.Master()
    try:
        try:
            master.open(interface)
            count = master.config_init()
        except PermissionError:
            return {**result, "message": (
                f"{interface} 访问被拒绝。请安装 Npcap（勾选 WinPcap API 兼容模式），"
                "并确认当前用户有权访问该网卡。"
            )}
        except Exception as exc:  # noqa: BLE001 - pysoem/Npcap 异常类型随版本变化
            return {**result, "message": (
                f"无法通过 {interface} 探测 EtherCAT：{exc}。"
                "请先安装 Npcap 并勾选 WinPcap API 兼容模式，"
                "再运行“配置EtherCAT网卡.bat”选择专用网卡。"
            )}

        if not isinstance(count, int) or count <= 0:
            return {**result, "responding_slaves": 0,
                    "message": f"{interface} 未收到 EtherCAT 从站应答。"}
        slaves = list(getattr(master, "slaves", ()) or ())
        if len(slaves) != count:
            return {**result, "responding_slaves": count,
                    "message": f"收到 {count} 个从站应答，但主站只枚举到 {len(slaves)} 个。"}
        if count > 1:
            return {**result, "responding_slaves": count,
                    "message": f"收到 {count} 个从站应答，请确认其中哪个是立柱驱动器。"}

        slave = slaves[0]
        state_value = getattr(slave, "state", None)
        state = _AL_STATES.get(state_value, f"未知({state_value})")
        identity = tuple(getattr(slave, key, None) for key in ("man", "id", "rev"))
        identity_note = ""
        if all(isinstance(value, int) for value in identity) and identity != _IDENTITY:
            identity_note = " · 从站身份与 GSD600 ESI 不一致"
        return {**result, "responding_slaves": count,
                "message": f"收到 1 个从站应答 · {state} · AL 状态 {state_value}{identity_note}"}
    finally:
        try:
            master.close()
        except Exception:
            pass


def probe_column_bus(interface: str) -> dict:
    """读取 AL 状态和响应从站数量，不初始化从站或发送过程数据。"""
    result = {"interface": interface, "responding_slaves": None, "message": ""}
    if not interface or not interface.strip():
        return {**result, "message": "请设置连接立柱驱动器的本机 EtherCAT 网卡。"}
    if sys.platform.startswith("win"):
        return _probe_column_bus_windows(interface, result)
    if not sys.platform.startswith("linux"):
        return {**result, "message": "当前 EtherCAT 只读探测仅支持 Linux AF_PACKET 和 Windows PySOEM/Npcap。"}

    try:
        with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(_ETHERTYPE)) as bus:
            bus.bind((interface, _ETHERTYPE))
            source_mac = bus.getsockname()[4]
            index = secrets.randbelow(256)
            ether_type = struct.pack("!H", _ETHERTYPE)
            ethernet_header = b"\xff" * 6 + source_mac + ether_type
            # EtherCAT slave controllers may set the source MAC's local bit.
            marked_source_mac = bytes([source_mac[0] | 0x02]) + source_mac[1:]
            frame_header = struct.pack("<H", 0x1000 | _DATAGRAM_SIZE)
            datagram = _DATAGRAM_HEADER.pack(_BROADCAST_READ, index, 0, _AL_STATUS_REGISTER, _AL_READ_SIZE, 0)
            bus.send(ethernet_header + frame_header + datagram + bytes(_AL_READ_SIZE + 2))
            deadline = time.monotonic() + 0.5
            while (remaining := deadline - time.monotonic()) > 0:
                bus.settimeout(remaining)
                reply, address = bus.recvfrom(1518)
                if (address[2] == socket.PACKET_OUTGOING or len(reply) < _PACKET_HEADER_SIZE + _DATAGRAM_SIZE
                        or reply[6:12] not in (source_mac, marked_source_mac)
                        or reply[12:16] != ether_type + frame_header):
                    continue
                command, reply_index, _, register, length, _ = _DATAGRAM_HEADER.unpack_from(reply, _PACKET_HEADER_SIZE)
                if (command, reply_index, register, length & 0x7ff) != (
                        _BROADCAST_READ, index, _AL_STATUS_REGISTER, _AL_READ_SIZE):
                    continue
                status, _, status_code, count = struct.unpack_from(
                    "<HHHH", reply, _PACKET_HEADER_SIZE + _DATAGRAM_HEADER.size)
                if count == 1:
                    state = _AL_STATES.get(status & 0x0f, "未知")
                    return {**result, "responding_slaves": count,
                            "message": f"收到 1 个从站应答 · {state} · AL 状态 0x{status:04X} · 状态码 0x{status_code:04X}"}
                if count > 1:
                    return {**result, "responding_slaves": count,
                            "message": f"收到 {count} 个从站应答，请确认其中哪个是立柱驱动器。"}
                return {**result, "responding_slaves": 0,
                        "message": f"{interface} 收到 EtherCAT 回包，但工作计数 WKC=0，未有从站确认 AL 状态读取。"}
    except PermissionError:
        return {**result, "message": f"{interface} 原始网口访问被拒绝。请为测试程序授予 CAP_NET_RAW 后重试。"}
    except TimeoutError:
        pass
    except OSError as exc:
        return {**result, "message": f"无法通过 {interface} 探测 EtherCAT：{exc}"}
    return {**result, "responding_slaves": 0, "message": f"{interface} 未收到 EtherCAT 从站应答。"}


def _read_object(slave, index, subindex, fmt):
    return struct.unpack("<" + fmt, slave.sdo_read(index, subindex))[0]


def _read_array(slave, index, fmt):
    count = _read_object(slave, index, 0, "B")
    if count > 32:
        raise RuntimeError(f"对象 0x{index:04X} 项数异常：{count}")
    return tuple(_read_object(slave, index, sub, fmt) for sub in range(1, count + 1))


def _format_pdo_map(mapping, width=8):
    return "[" + ", ".join(f"0x{entry:0{width}X}" for entry in mapping) + "]"


def _check_pdo_layout(slave, assignment, pdo, supported):
    """核对固定 PDO 和当前分配；支持现场返回的 29/31 字节已知映射。"""
    if supported and isinstance(supported[0], int):
        supported = (supported,)
    actual = None
    attempts = 6 if len(supported) > 1 else 1
    for _ in range(attempts):
        actual = _read_array(slave, pdo, "I")
        if actual in supported:
            break
        time.sleep(0.05)
    else:
        try:
            assigned = _format_pdo_map(_read_array(slave, assignment, "H"), width=4)
        except Exception as exc:
            assigned = f"<读取失败: {exc}>"
        expected = " 或 ".join(_format_pdo_map(mapping) for mapping in supported)
        expected_label = (f"期望 0x{pdo:04X}={expected}" if len(supported) == 1
                          else f"支持 0x{pdo:04X}={expected}")
        raise RuntimeError(
            f"0x{pdo:04X} 实际 PDO 映射不属于已知布局。"
            f"当前 0x{assignment:04X}={assigned}，0x{pdo:04X}={_format_pdo_map(actual)}；"
            f"{expected_label}。"
            "请核对 PDO 分配、固件/ESI 版本和 Eservo 配置；恢复默认映射前不会进入 OP 或使能。"
        )
    return _read_array(slave, assignment, "H")


def _assert_drive_disabled(status):
    if status & 0x0004:
        raise RuntimeError(f"接管已阻止：驱动器报告已使能（0x6041=0x{status:04X}）。请先在当前控制端解除使能。")


def _unpack_tx(slave, auxiliary=None):
    """解析 29/31 字节 TxPDO；31 字节布局可传入缓存或通过只读 SDO 补读。"""
    layout = _TX_LAYOUTS.get(len(slave.input))
    if layout is None:
        raise RuntimeError(
            f"不支持的 TxPDO 输入长度 {len(slave.input)}；只支持 {sorted(_TX_LAYOUTS)} 字节。"
        )
    values = layout.unpack(slave.input)
    if layout is _TX_29:
        return values

    status, position, torque, velocity, mode = values[0:5]
    if auxiliary is None:
        inputs = _read_object(slave, 0x60FD, 0, "I")
        error = _read_object(slave, 0x603F, 0, "H") if status & 0x0008 else 0
    else:
        inputs, error = auxiliary
    return status, position, torque, velocity, mode, 0, 0, 0, inputs, error


def _assign_pdos(slave, index, mapping):
    slave.sdo_write(index, 0, b"\0")
    for sub, pdo in enumerate(mapping, 1):
        slave.sdo_write(index, sub, struct.pack("<H", pdo))
    slave.sdo_write(index, 0, bytes([len(mapping)]))
    actual = _read_array(slave, index, "H")
    if actual != mapping:
        raise RuntimeError(
            f"0x{index:04X} PDO 分配回读不一致："
            f"期望 {_format_pdo_map(mapping, width=4)}，实际 {_format_pdo_map(actual, width=4)}。"
        )


def _validate_station(settings, test):
    if not isinstance(settings, dict):
        return "立柱工位参数必须是 JSON 对象。"
    errors = []
    if settings.get("commissioned") is not True:
        errors.append("核对升降方向、限位接线、实体急停、断联停车及抱闸后，将 commissioned 设为 true。")
    max_speed, limit_speed = (settings.get(key) for key in ("max_speed", "limit_speed"))
    if (type(max_speed) is not int or type(limit_speed) is not int
            or not 1 <= limit_speed <= max_speed <= 0x7fffffff):
        errors.append("请按已核实的 0x60FF 原始单位（不是 RPM）填写 max_speed（普通点动上限）"
                      "和 limit_speed（限位测试上限），两者须为正整数，且 limit_speed 不得大于 max_speed。")
    lower_limit_speed = settings.get("lower_limit_speed", limit_speed)
    if test == "lower" and (type(lower_limit_speed) is not int or not 1 <= lower_limit_speed <= max_speed):
        errors.append("lower_limit_speed（下限位测试上限）必须使用已核实的 0x60FF 原始值，"
                      "且为不超过 max_speed 的正整数。")
    raw_speed_per_rpm = settings.get("raw_speed_per_rpm", _DEFAULT_RAW_SPEED_PER_RPM)
    if (isinstance(raw_speed_per_rpm, bool) or not isinstance(raw_speed_per_rpm, (int, float))
            or not math.isfinite(raw_speed_per_rpm) or raw_speed_per_rpm <= 0):
        errors.append("raw_speed_per_rpm 必须是大于 0 的有限数值，用于把界面 rpm 换算成 0x60FF 原始值。")
    velocity_deadband = settings.get("velocity_deadband", _DEFAULT_VELOCITY_DEADBAND)
    if type(velocity_deadband) is not int or not 0 <= velocity_deadband <= 0x7fffffff:
        errors.append("velocity_deadband 必须是 0x606C 原始单位下的非负整数。")
    position_jitter = settings.get("position_jitter_counts", 0)
    if type(position_jitter) is not int or not 0 <= position_jitter <= _MAX_POSITION_JITTER_COUNTS:
        errors.append(f"position_jitter_counts 必须是 0～{_MAX_POSITION_JITTER_COUNTS} 的整数，单位为 0x6064 计数。")
    bench_test = settings.get("bench_test_without_limits", False)
    if type(bench_test) is not bool:
        errors.append("bench_test_without_limits 必须是布尔值。")
    elif bench_test:
        if "bench_position_jitter_counts" in settings:
            bench_position_jitter = settings["bench_position_jitter_counts"]
            if type(bench_position_jitter) is not int or not 1 <= bench_position_jitter <= _MAX_BENCH_POSITION_JITTER_COUNTS:
                errors.append(f"bench_position_jitter_counts 必须是 1～{_MAX_BENCH_POSITION_JITTER_COUNTS} 的整数，"
                              "单位为 0x6064 计数。")
        if test != "function":
            errors.append("上下限位未接线，仅可检查通信。接好并核对限位后退出空载试转模式。")
        if max_speed != 1 or limit_speed != 1:
            errors.append("拆机空载试转的 max_speed 和 limit_speed 须设为 0x60FF 原始值 1。")
    if errors:
        return "点动未开放。请在计划变量 column_ethercat_station 中完成以下设置：\n" + "\n".join(errors)
    up_sign = settings.get("up_sign")
    if type(up_sign) is not int or up_sign not in (-1, 1):
        return "请配置立柱上升对应的速度符号（+1 或 -1）。"
    for name in ("upper", "lower"):
        bit = settings.get(f"{name}_bit")
        if type(bit) is not int or not 0 <= bit < 32 or type(settings.get(f"{name}_active_high")) is not bool:
            return "请配置上下限位在 0x60FD 中的位号及有效电平。"
    if settings["upper_bit"] == settings["lower_bit"]:
        return "上下限位需使用不同的输入位。"
    return ""


class ColumnSession:
    """PDO 线程负责主站和输出，UI 提交连接、使能和点动请求。"""

    def __init__(self, interface, settings, test):
        self.interface = interface
        self.settings = settings
        self.test = test
        self.configuration_error = _validate_station(settings, test)
        self.bench_test = not self.configuration_error and settings.get("bench_test_without_limits", False)
        if self.configuration_error:
            self.max_speed = 0
        elif test == "function":
            self.max_speed = settings["max_speed"]
        elif test == "lower":
            self.max_speed = settings.get("lower_limit_speed", settings["limit_speed"])
        else:
            self.max_speed = settings["limit_speed"]
        configured_scale = (settings.get("raw_speed_per_rpm", _DEFAULT_RAW_SPEED_PER_RPM)
                            if isinstance(settings, dict) else _DEFAULT_RAW_SPEED_PER_RPM)
        self.raw_speed_per_rpm = (float(configured_scale)
                                  if not self.configuration_error else 0.0)
        self.max_speed_rpm = (int(round(self.max_speed / self.raw_speed_per_rpm))
                              if self.raw_speed_per_rpm else 0)
        while self.max_speed_rpm > 0 and self.rpm_to_raw(self.max_speed_rpm) > self.max_speed:
            self.max_speed_rpm -= 1
        configured_deadband = settings.get("velocity_deadband") if isinstance(settings, dict) else None
        self._configured_velocity_deadband = configured_deadband
        self.velocity_deadband = (_DEFAULT_VELOCITY_DEADBAND if configured_deadband is None
                                  else configured_deadband)
        self.position_jitter_counts = 0 if self.configuration_error else settings.get("position_jitter_counts", 0)
        self.standstill_jitter_counts = self.position_jitter_counts
        if self.bench_test:
            self.standstill_jitter_counts = settings.get("bench_position_jitter_counts", self.position_jitter_counts)
        self._lock = threading.Lock()
        self._exit = threading.Event()
        self._connect = threading.Event()
        self._enable_deadline = None
        self._enabled = False
        self._request = None
        self._feedback = None
        self._observed = set()
        self._position_min = self._position_max = None
        self._position_sample_at = None
        self._position_stable_since = None
        self._position_changed_at = None
        self._position_window_reset = ""
        self._stop_before_disable = False
        self._jog_start_position = None
        self._jog_started_at = None
        self._jog_peak_progress = 0
        self._jog_reverse_since = None
        self._jog_stop_reason = ""
        self._fault = ""
        self._message = "点击「连接驱动器」检查 EtherCAT 通信。"
        self._worker = threading.Thread(target=self._run, name="GSD600-EtherCAT", daemon=True)

    def snapshot(self):
        with self._lock:
            feedback = self._feedback
            now = time.monotonic()
            enable_block_reason = self._enable_block_reason(feedback, now)
            if feedback and now - feedback["at"] > 0.2:
                feedback = None
            stationary = bool(feedback and self._is_stationary(
                feedback["status"], feedback["velocity"], now))
            velocity_feedback_stuck = bool(
                feedback and stationary and self.standstill_jitter_counts
                and abs(feedback["velocity"]) > self.velocity_deadband)
            position_window = None
            if feedback and self.standstill_jitter_counts and self._position_stable_since is not None:
                position_window = {
                    "min": self._position_min, "max": self._position_max,
                    "span": self._position_max - self._position_min,
                    "duration": self._position_sample_at - self._position_stable_since,
                }
            observed = {"up", "down"} <= self._observed if self.test == "function" else self.test in self._observed
            return {"message": self._fault or self._message, "feedback": feedback,
                    "connecting": self._connect.is_set() and not self._fault, "moving_request": bool(self._request),
                    "can_connect": not (self._connect.is_set() or self._fault or self._exit.is_set()),
                    "can_enable": not enable_block_reason,
                    "enable_block_reason": enable_block_reason,
                    "enabling": self._enable_deadline is not None,
                    "enabled": bool(feedback and self._enabled and _drive_state(feedback["status"]) == 0x27),
                    "stationary": stationary,
                    "stopping": bool(feedback and self._stop_before_disable
                                      and _drive_state(feedback["status"]) == _OPERATION_ENABLED
                                      and not stationary),
                    "velocity_feedback_stuck": velocity_feedback_stuck,
                    "velocity_deadband": self.velocity_deadband,
                    "standstill_jitter_counts": self.standstill_jitter_counts,
                    "position_stable_required": _POSITION_STABLE_S,
                    "position_window": position_window,
                    "position_window_reset": self._position_window_reset if feedback else "",
                    "jog_stop_reason": self._jog_stop_reason,
                    "can_confirm": bool(not self.bench_test and feedback and stationary and self._position_is_stable(now)
                                        and observed and not self._request
                                        and not self._fault and not feedback["error"] and not feedback["status"] & 8)}

    def connect(self):
        with self._lock:
            if not (self._connect.is_set() or self._fault or self._exit.is_set()):
                self._message = "正在检查 EtherCAT 通信。"
                self._connect.set()

    def _enable_block_reason(self, feedback, now):
        if self.configuration_error:
            return "工位配置尚未开放点动。"
        if self._exit.is_set() or self._fault:
            return "EtherCAT 会话已停止。"
        if self._stop_before_disable:
            return "正在停车并退出使能。"
        if self._enable_deadline is not None or self._enabled:
            return "已提交使能请求。"
        if feedback is None:
            return "等待驱动器 PDO 数据。"
        if now - feedback["at"] > 0.2:
            return "PDO 反馈超过 200 ms 未更新。"
        if _is_fatal_drive_error(feedback["error"], feedback["status"]):
            return f"{_drive_error_message(feedback['error'], feedback['status'])}。"
        if feedback["mode"] != _PROFILE_VELOCITY:
            return f"驱动器实际模式为 {feedback['mode']}，需进入模式 {_PROFILE_VELOCITY}。"
        if feedback["upper"] and feedback["lower"]:
            return "限位输入冲突，请核对接线、输入位和有效电平。"
        if _drive_state(feedback["status"]) not in (0x40, 0x21, 0x23):
            return f"状态字 0x{feedback['status']:04X} 对应的驱动状态不允许使能。"
        if not self._is_stationary(feedback["status"], feedback["velocity"], now):
            return "未确认静止。"
        return ""

    def _observe_position(self, now, position, target=0):
        tolerance = self.standstill_jitter_counts
        if target:
            # 0x60FF 非零期间的位置窗口不能用于停车确认，必须等待零目标后的新样本。
            self._position_stable_since = None
            self._position_window_reset = "上一周期下发的 0x60FF 目标速度非零。"
        elif self._position_sample_at is not None and now - self._position_sample_at > _POSITION_STABLE_S:
            self._position_stable_since = None
            self._position_window_reset = "两次 PDO 位置采样间隔过长。"
        self._position_sample_at = now
        if self._position_stable_since is None:
            self._position_min = self._position_max = position
            if not target:
                self._position_stable_since = now
            return
        low = min(self._position_min, position)
        high = max(self._position_max, position)
        if high - low > tolerance:
            if tolerance:
                self._position_window_reset = f"位置跨度 {high - low} 个计数（{low}～{high}）超过容差 {tolerance}。"
            self._position_min = self._position_max = position
            self._position_stable_since = now
            self._position_changed_at = now
        else:
            self._position_min, self._position_max = low, high

    def _position_is_stable(self, now=None):
        if self._position_stable_since is None or self._position_sample_at is None:
            return False
        elapsed = self._position_sample_at - self._position_stable_since
        if now is not None:
            elapsed = min(elapsed, now - self._position_stable_since)
        return elapsed >= _POSITION_STABLE_S

    def _is_stationary(self, status, velocity, now=None):
        """在 PV 使能状态下，确认已发送 Halt、驱动已停且位置稳定。"""
        if _drive_state(status) == _OPERATION_ENABLED:
            return bool(self._feedback and self._feedback["mode"] == _PROFILE_VELOCITY
                        and self._feedback["halt"] and status & _STATUS_HALT_COMPLETE
                        and self._position_is_stable(now))
        if self._position_is_stable(now):
            return True
        if self.standstill_jitter_counts:
            # 现场空载电机的 0x606C 可能持续为 ±4000；配置位置容差后只信位置。
            return False
        now = time.monotonic() if now is None else now
        if (self._position_changed_at is not None
                and now - self._position_changed_at < _POSITION_STABLE_S):
            return False
        return bool(self._feedback and self._feedback["mode"] == _PROFILE_VELOCITY and status & _STATUS_ZERO_SPEED
                    or abs(velocity) <= self.velocity_deadband)

    def rpm_to_raw(self, rpm):
        """把界面转速换算成 0x60FF 有符号目标速度的绝对值。"""
        if not self.raw_speed_per_rpm:
            return 0
        return int(round(float(rpm) * self.raw_speed_per_rpm))

    def raw_to_rpm(self, raw):
        """把 0x60FF 原始值换算成界面显示转速。"""
        return abs(raw) / self.raw_speed_per_rpm if self.raw_speed_per_rpm else 0.0

    def jog_rpm(self, direction, rpm):
        """按界面 rpm 输入点动，内部换算为已核实的 0x60FF 原始值。"""
        if type(rpm) is not int or not 1 <= rpm <= self.max_speed_rpm:
            return False
        raw_speed = self.rpm_to_raw(rpm)
        if not 1 <= raw_speed <= self.max_speed:
            return False
        return self.jog(direction, raw_speed)

    def enable_servo(self):
        with self._lock:
            now = time.monotonic()
            if self._enable_block_reason(self._feedback, now):
                return False
            self._enable_deadline = now + 1.0
            self._jog_stop_reason = ""
            self._jog_reverse_since = None
            return True

    def disable_servo(self):
        with self._lock:
            self._enable_deadline = None
            self._enabled = False
            self._request = None
            self._stop_before_disable = True

    def jog(self, direction, speed):
        with self._lock:
            now = time.monotonic()
            feedback = self._feedback
            limit = "upper" if direction == "up" else "lower"
            if (direction not in ("up", "down") or type(speed) is not int or not 1 <= speed <= self.max_speed
                    or not feedback or not self._is_stationary(feedback["status"], feedback["velocity"], now)
                    or now - feedback["at"] > 0.2
                    or not self._enabled or self._request or self._fault or self._exit.is_set()
                    or feedback[limit] or (feedback["upper"] and feedback["lower"])
                    or _is_fatal_drive_error(feedback["error"], feedback["status"])
                    or feedback["mode"] != _PROFILE_VELOCITY
                    or _drive_state(feedback["status"]) != 0x27):
                return False
            self._request = (direction, speed, now + _JOG_INITIAL_COMMAND_S, now + _JOG_HEARTBEAT_S)
            self._jog_start_position = feedback["position"]
            self._jog_started_at = now
            self._jog_peak_progress = 0
            self._jog_reverse_since = None
            self._jog_stop_reason = ""
            return True

    def renew(self):
        with self._lock:
            if self._request:
                direction, speed, deadline, expires = self._request
                now = time.monotonic()
                if now < min(deadline, expires):
                    # UI 按住期间每 100 ms 续期一次。续期同时延长最长保持时间，
                    # 因而“按住”可以持续点动；一旦 UI 卡顿或按钮状态丢失，
                    # 250 ms 内没有心跳仍会停车。
                    self._request = (direction, speed, now + _JOG_INITIAL_COMMAND_S,
                                     now + _JOG_HEARTBEAT_S)

    def stop_motion(self):
        with self._lock:
            if self._request is not None:
                self._request = None
                self._jog_reverse_since = None
                self._jog_stop_reason = ""

    def _run(self):
        while not self._exit.is_set():
            if not self._connect.wait(0.1) or self._exit.is_set():
                continue
            probe = probe_column_bus(self.interface)
            single_slave = probe.get("responding_slaves") == 1
            log = syslog.info if single_slave else syslog.warn
            log(f"立柱 EtherCAT 探测（{self.interface}）{probe['message']}")
            with self._lock:
                self._message = probe["message"]
                if self.configuration_error or not single_slave:
                    self._connect.clear()
                    continue
            break
        if self._exit.is_set():
            return
        if not _BUS_LOCK.acquire(blocking=False):
            with self._lock:
                self._fault = "已有立柱 EtherCAT 会话在运行。"
            return
        try:
            self._run_master()
        except Exception as exc:
            syslog.exception(f"立柱 EtherCAT 会话停止（{self.interface}）")
            with self._lock:
                self._fault = f"EtherCAT 停止：{exc}"
        finally:
            with self._lock:
                self._enable_deadline = None
                self._enabled = False
                self._request = None
                self._feedback = None
            _BUS_LOCK.release()

    def _run_master(self):
        import pysoem

        master = pysoem.Master()
        master.always_release_gil = True
        master.sdo_read_timeout = 200000
        master.sdo_write_timeout = 200000
        try:
            master.open(self.interface)
        except ConnectionError as exc:
            if sys.platform.startswith("win"):
                hint = (
                    f"PySOEM 无法打开 {self.interface}。请安装 Npcap（勾选 WinPcap API 兼容模式），"
                    "并运行“配置EtherCAT网卡.bat”重新选择直连驱动器的专用网卡。"
                )
            else:
                hint = (
                    f"PySOEM 无法打开 {self.interface}。请检查专用网口，并通过 run_test.sh 重新启动软件，"
                    "授予 CAP_NET_RAW 和 CAP_NET_ADMIN。"
                )
            raise ConnectionError(hint) from exc
        slave = None
        original = {}
        dc_active = False
        try:
            if master.config_init() != 1 or len(master.slaves) != 1:
                raise RuntimeError("请在专用网口直连一台立柱驱动器。")
            slave = master.slaves[0]
            identity = (slave.man, slave.id, slave.rev)
            if identity != _IDENTITY:
                raise RuntimeError("从站身份与 GSD600 ESI 不符：" + "/".join(f"0x{v:08X}" for v in identity))
            status = _read_object(slave, 0x6041, 0, "H")
            _assert_drive_disabled(status)
            if not self.bench_test and _read_object(slave, 0x2003, 0x04, "H") != 0:
                raise RuntimeError("装机检测要求 Pn603=0（外部行程限位参与保护），请核对驱动器配置并重启驱动器。")
            if not _read_object(slave, 0x6502, 0, "I") & (1 << 2):
                raise RuntimeError("驱动器未声明支持 Profile Velocity 模式。")
            if (_read_object(slave, 0x6084, 0, "I") == 0 or _read_object(slave, 0x6085, 0, "I") == 0
                    or _read_object(slave, 0x605A, 0, "h") not in (2, 6)):
                raise RuntimeError("请在驱动器中核定减速及 Quick Stop 参数。")
            if not 20 <= slave.get_watchdog("processdata") <= 500:
                raise RuntimeError("过程数据看门狗时间应在 20～500 ms 内，请核定驱动器设置。")
            if self._exit.is_set():
                return
            for assignment, pdo, supported in (
                    (0x1C12, 0x1702, (_RX_MAP,)),
                    (0x1C13, 0x1B04, (_TX_MAP, _TX_MAP_31))):
                previous = _check_pdo_layout(slave, assignment, pdo, supported)
                if previous != (pdo,):
                    original[assignment] = previous
                    _assign_pdos(slave, assignment, (pdo,))
            master.config_map()
            output_size = len(slave.output)
            input_size = len(slave.input)
            expected_wkc = master.expected_wkc
            if output_size != _RX.size or input_size not in _TX_LAYOUTS or expected_wkc <= 0:
                raise RuntimeError(
                    "过程数据布局与已核对的 PDO 不符："
                    f"输出 {output_size}/{_RX.size} 字节，输入 {input_size} 字节"
                    f"（支持 {sorted(_TX_LAYOUTS)}），expected_wkc={expected_wkc}。"
                    "请只读核对 PDO 分配和 Eservo 配置后重试。"
                )
            auxiliary = None
            auxiliary_read_at = 0.0

            def refresh_auxiliary(status, force=False):
                """低频补读 31 字节布局缺失的 0x60FD/0x603F，避免每个 PDO 周期占用邮箱。"""
                nonlocal auxiliary, auxiliary_read_at
                if len(slave.input) != _TX_31.size:
                    return None
                now = time.monotonic()
                if not force and auxiliary is not None and now - auxiliary_read_at < _AUX_SDO_READ_INTERVAL_S:
                    return auxiliary
                try:
                    inputs = _read_object(slave, 0x60FD, 0, "I")
                    error = _read_object(slave, 0x603F, 0, "H") if status & 0x0008 else 0
                except Exception as exc:  # noqa: BLE001 - 转成可诊断的会话错误
                    if auxiliary is None or now - auxiliary_read_at > _AUX_SDO_STALE_S:
                        raise RuntimeError(
                            "31 字节 TxPDO 布局的 0x60FD/0x603F SDO 补读失败或超过 200 ms 未更新。"
                        ) from exc
                    return auxiliary
                auxiliary = (inputs, error)
                auxiliary_read_at = time.monotonic()
                return auxiliary

            if len(slave.input) == _TX_31.size:
                refresh_auxiliary(0, force=True)
                syslog.info(
                    f"现场 TxPDO 为 {_TX_31.size} 字节布局；"
                    f"0x60FD/0x603F 以 {_AUX_SDO_READ_INTERVAL_S * 1000:.0f} ms 周期只读 SDO 缓存补读。"
                )
            if not master.config_dc():
                raise RuntimeError("未发现 ESI 所声明的 DC 同步能力。")
            slave.dc_sync(True, int(_CYCLE_S * 1e9))
            dc_active = True
            if master.state_check(pysoem.SAFEOP_STATE, 2000000) != pysoem.SAFEOP_STATE:
                raise RuntimeError("从站未进入 SAFE-OP。")

            def exchange(control, velocity):
                slave.output = _RX.pack(control, 0, velocity, 0, _PROFILE_VELOCITY, 0, self.max_speed)
                master.send_processdata()
                if master.receive_processdata(2000) != master.expected_wkc:
                    raise RuntimeError("过程数据工作计数异常，已撤销点动请求。")
                status_hint = struct.unpack_from("<H", slave.input)[0]
                return _unpack_tx(slave, auxiliary=refresh_auxiliary(status_hint))

            slave.output = _RX.pack(0, 0, 0, 0, _PROFILE_VELOCITY, 0, self.max_speed)
            master.send_processdata()
            master.receive_processdata(2000)
            if self._exit.is_set():
                return
            master.state = pysoem.OP_STATE
            master.write_state()
            deadline = time.monotonic() + 2
            while master.state_check(pysoem.OP_STATE, 2000) != pysoem.OP_STATE:
                if self._exit.is_set():
                    return
                if time.monotonic() >= deadline:
                    raise RuntimeError("驱动器未进入 OP。")
                master.send_processdata()
                master.receive_processdata(2000)
                self._exit.wait(_CYCLE_S)
            try:
                self._cycle(exchange)
            except Exception:
                # 通信异常时停车指令只做尽力发送，断联由驱动器看门狗处理。
                try:
                    exchange(_CONTROL_QUICK_STOP, 0)
                except Exception:
                    pass
                raise
        finally:
            try:
                if slave is not None and (original or dc_active):
                    master.state = pysoem.PREOP_STATE
                    master.write_state()
                    if master.state_check(pysoem.PREOP_STATE, 500000) != pysoem.PREOP_STATE:
                        raise RuntimeError("退出时未确认 PRE-OP，请检查驱动器状态。")
                    if dc_active:
                        slave.dc_sync(False, 0)
                    for assignment, previous in original.items():
                        _assign_pdos(slave, assignment, previous)
            finally:
                master.close()

    def _cycle(self, exchange):
        control, target = 0, 0
        enable_attempted = False
        while True:
            start = time.monotonic()
            with self._lock:
                if (self._exit.is_set() or not self._request or start >= min(self._request[2:])) and target:
                    target = 0
                    control = _CONTROL_HALT
                enable_pending = (self._enable_deadline is not None and start < self._enable_deadline
                                  and not self._exit.is_set())
                if not enable_pending and self._feedback and _drive_state(self._feedback["status"]) != _OPERATION_ENABLED:
                    control = 0

            sent_control, sent_target = control, target
            status, position, _, velocity, mode, _, _, _, inputs, error = exchange(sent_control, sent_target)
            enable_attempted = (enable_attempted or sent_control in (_CONTROL_ENABLE_OPERATION, _CONTROL_HALT)
                                or bool(status & 4))
            with self._lock:
                control, target = self._next_output(start, status, position, velocity, mode, inputs, error,
                                                    sent_target=sent_target, sent_control=sent_control)

            closing = self._exit.is_set()
            if closing and not enable_attempted:
                return
            stationary = self._is_stationary(status, velocity, start)
            if closing:
                stationary = stationary and self._position_is_stable(start)
            if closing and stationary:
                if status & 4:
                    self._stop_and_disable(exchange)
                return
            time.sleep(max(0.0, _CYCLE_S - (time.monotonic() - start)))

    def _stop_and_disable(self, exchange):
        """撤销 0x60FF 后发送 Switch On，并确认驱动器已退出 Operation Enabled。"""
        deadline = time.monotonic() + _STOP_CONFIRM_S
        while True:
            status, position, _, velocity, _, _, _, _, _, _ = exchange(_CONTROL_SWITCH_ON, 0)
            observed_at = time.monotonic()
            with self._lock:
                self._observe_position(observed_at, position)
            if not status & 4:
                return
            if observed_at >= deadline:
                raise RuntimeError(
                    f"退出时未在 {_STOP_CONFIRM_S:.0f} 秒内确认驱动退出 Operation Enabled。"
                    f"最后反馈 0x6041=0x{status:04X}，0x6064={position}，0x606C={velocity}。"
                )
            time.sleep(_CYCLE_S)

    def _next_output(self, now, status, position, velocity, mode, inputs, error, *, sent_target=0, sent_control=0):
        if self.bench_test:
            limits = {"upper": False, "lower": False}
        else:
            limits = {name: bool(inputs & (1 << self.settings[f"{name}_bit"])) == self.settings[f"{name}_active_high"]
                      for name in ("upper", "lower")}
        previous = self._feedback
        self._observe_position(now, position, sent_target)
        limit_warning = _is_limit_warning(error, status)
        fatal_error = _is_fatal_drive_error(error, status)
        self._feedback = dict(at=now, status=status, position=position, velocity=velocity,
                              target_velocity=sent_target, halt=sent_control == _CONTROL_HALT and not sent_target,
                              mode=mode, inputs=inputs, error=error, error_warning=limit_warning,
                              fatal_error=fatal_error, **limits)
        state = _drive_state(status)
        stationary = self._is_stationary(status, velocity, now)
        self._message = _drive_error_message(error, status) or "GSD600 已连接"
        healthy = not (self._exit.is_set() or fatal_error or all(limits.values()) or mode != _PROFILE_VELOCITY)
        if not healthy or state != _OPERATION_ENABLED:
            self._enabled = False
        if state != _OPERATION_ENABLED:
            self._stop_before_disable = False

        if self._enable_deadline is not None:
            if (not healthy or now >= self._enable_deadline
                    or (state != _OPERATION_ENABLED and not stationary)
                    or state not in (0x40, 0x21, 0x23, _OPERATION_ENABLED)):
                self._enable_deadline = None
            elif state == _OPERATION_ENABLED:
                self._enable_deadline = None
                self._enabled = True
            else:
                return {0x40: _CONTROL_SHUTDOWN, 0x21: _CONTROL_SWITCH_ON,
                        0x23: _CONTROL_HALT}[state], 0

        if self._request:
            direction, speed, deadline, expires = self._request
            limit = "upper" if direction == "up" else "lower"
            sign = self.settings["up_sign"] * (1 if direction == "up" else -1)
            stop_reason = ""
            reverse_delta = 0
            if (previous and not fatal_error and not all(limits.values())
                    and sent_target * sign > 0 and not previous[limit] and limits[limit]
                    and now < min(deadline, expires)):
                self._observed.add(limit)
            if self._enabled and now < min(deadline, expires):
                progress = (position - self._jog_start_position) * sign
                self._jog_peak_progress = max(self._jog_peak_progress, progress)
                reverse_delta = self._jog_peak_progress - progress
                if reverse_delta > self.position_jitter_counts:
                    if self.position_jitter_counts == 0:
                        stop_reason = (f"位置反向 {reverse_delta} 个计数"
                                       f"（容差 {self.position_jitter_counts}）")
                    elif self._jog_reverse_since is None:
                        self._jog_reverse_since = now
                    elif now - self._jog_reverse_since >= _JOG_REVERSE_CONFIRM_S:
                        stop_reason = (
                            f"位置反向 {reverse_delta} 个计数，超过容差 {self.position_jitter_counts}，"
                            f"并持续 {_JOG_REVERSE_CONFIRM_S * 1000:.0f} ms"
                        )
                else:
                    self._jog_reverse_since = None
                if progress > self.position_jitter_counts:
                    self._observed.add(direction)

            if not stop_reason:
                if fatal_error:
                    stop_reason = f"驱动器报错 0x{error:04X}"
                elif all(limits.values()):
                    stop_reason = "上下限位同时触发"
                elif mode != _PROFILE_VELOCITY:
                    stop_reason = f"驱动器控制模式变为 {mode}"
                elif not self._enabled or state != _OPERATION_ENABLED:
                    stop_reason = f"驱动器退出 Operation Enabled（0x6041=0x{status:04X}）"
                elif limits[limit]:
                    stop_reason = f"{'上限位' if direction == 'up' else '下限位'}触发"
                elif now >= expires:
                    stop_reason = f"按住保持信号超过 {_JOG_HEARTBEAT_S * 1000:.0f} ms 未续期"
                elif now >= deadline:
                    stop_reason = f"点动达到 {_JOG_INITIAL_COMMAND_S:g} 秒上限且未续期"

            if stop_reason:
                elapsed = now - self._jog_started_at if self._jog_started_at is not None else 0.0
                position_delta = position - self._jog_start_position
                self._jog_stop_reason = (
                    f"{stop_reason}；本次点动 {elapsed:.2f} 秒，位置变化 {position_delta:+d} 个计数。"
                )
                self._request = None
                self._jog_reverse_since = None
            else:
                return _CONTROL_ENABLE_OPERATION, sign * speed

        if state == _OPERATION_ENABLED:
            # 模式错误且仍在运动时才请求 Quick Stop；正常停车不能仅凭 0x606C 非零触发。
            if not stationary and mode != _PROFILE_VELOCITY:
                return _CONTROL_QUICK_STOP, 0
            # §11.15 PV Halt 按 0x6084 减速，停稳后才能撤销使能。
            if not stationary:
                return _CONTROL_HALT, 0
            if self._stop_before_disable:
                self._stop_before_disable = False
                return _CONTROL_SWITCH_ON, 0
            return (_CONTROL_HALT if self._enabled else _CONTROL_SWITCH_ON), 0
        return 0, 0


@contextmanager
def column_panel_session(interface: str, settings: dict, test: str):
    """提供弹窗会话，在计划继续前完成退出与停车检查。"""
    session = ColumnSession(interface, settings, test)
    session._worker.start()
    try:
        yield "column", lambda: (session,)
    finally:
        session._exit.set()
        session.stop_motion()
        session._worker.join()
        if session._fault:
            raise RuntimeError(session._fault)
