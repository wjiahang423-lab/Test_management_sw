"""VMMORE GSD600 伺服电机 EtherCAT 详细诊断工具。

读取驱动器关键参数、抱闸状态、错误日志，帮助排查电机不转动的问题。

运行方式：
    sudo .venv/bin/python tests/test_ethercat_diagnose.py --interface eno0
"""
import argparse
import struct
import sys
import time
from contextlib import contextmanager

# GSD600 身份
_IDENTITY = (0x00000911, 0x00000600, 0x00001000)
_AL_STATES = {1: "INIT", 2: "PRE-OP", 3: "BOOT", 4: "SAFE-OP", 8: "OP"}
# GSD600 ESI v1.5 的 0x1702 / 0x1B04 固定映射。
_RX_MAP = (0x60400010, 0x607A0020, 0x60FF0020, 0x60710010, 0x60600008, 0x60B80010, 0x607F0020)
_TX_MAP = (0x60410010, 0x60640020, 0x60770010, 0x606C0020, 0x60610008, 0x60B90010,
           0x60BA0020, 0x60BC0020, 0x60FD0020, 0x603F0010)
_TX_MAP_31 = (0x60410010, 0x60640020, 0x60770010, 0x606C0020, 0x60610008, 0x60B90010,
              0x60BA0020, 0x60BA0020, 0x60BC0020, 0x60BC0020)

_STATUS_BITS = {
    0x0001: "RTSO(Ready)",
    0x0002: "SwitchedOn",
    0x0004: "OperationEnabled",
    0x0008: "Fault",
    0x0010: "VoltageEnabled",
    0x0020: "QuickStop",
    0x0040: "SwitchOnDisabled",
    0x0080: "Warning",
    0x0200: "Remote",
    0x0400: "TargetReached(CSP)",
    0x0800: "InternalLimitActive",
    0x1000: "SetpointAck(CSP)",
}
_AL_WARNINGS = {
    50: "AL.50 伺服紧急停止警告（EMG 为 OFF）",
    51: "AL.51 行程限警告（LSP/LSN 信号为 OFF）",
    56: "AL.56 EtherCAT 总线通信异常",
    57: "AL.57 反向行程限警告（LSN 反限位信号触发）",
}


class DiagnoseError(RuntimeError):
    """诊断异常。"""


def _log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def _read_object(slave, index, subindex, fmt):
    """读取 SDO 对象，返回解包后的值。"""
    try:
        data = slave.sdo_read(index, subindex)
        return struct.unpack("<" + fmt, data)[0]
    except Exception as exc:
        return f"<读取失败: {exc}>"


def _read_string(slave, index, subindex):
    """读取字符串对象。"""
    try:
        data = slave.sdo_read(index, subindex)
        return data.decode("utf-8", errors="ignore").rstrip("\x00")
    except Exception as exc:
        return f"<读取失败: {exc}>"


def _read_array(slave, index, fmt):
    """读取数组对象（0 子索引为数量）。"""
    try:
        count = _read_object(slave, index, 0, "B")
        if isinstance(count, str) or count > 32:
            return []
        return [_read_object(slave, index, sub, fmt) for sub in range(1, count + 1)]
    except Exception:
        return []


def _read_raw(slave, index, subindex):
    """按实际返回长度解码 SDO，Pn 参数可能是 1/2/4 字节。"""
    try:
        data = slave.sdo_read(index, subindex)
    except Exception as exc:
        return f"<读取失败: {exc}>"
    if len(data) == 1:
        return data[0]
    if len(data) == 2:
        return struct.unpack("<H", data)[0]
    if len(data) == 4:
        return struct.unpack("<I", data)[0]
    return int.from_bytes(data, "little")


def _cia402_state(status):
    """按 CiA 402 状态字掩码返回可读状态。"""
    if status & 0x4F == 0:
        return "NotReadyToSwitchOn"
    if status & 0x4F == 0x40:
        return "SwitchOnDisabled"
    if status & 0x6F == 0x21:
        return "ReadyToSwitchOn"
    if status & 0x6F == 0x23:
        return "SwitchedOn"
    if status & 0x6F == 0x27:
        return "OperationEnabled"
    if status & 0x6F == 0x07:
        return "QuickStopActive"
    if status & 0x4F == 0x0F:
        return "FaultReactionActive"
    if status & 0x4F == 0x08:
        return "Fault"
    return "Unknown"


def _format_digital_inputs(inputs):
    """按 GSD600 手册 §5.5.2 解析 0x60FD，不把低 8 位误当成 DI0～DI7。"""
    lines = [
        f"  LSN  (bit 0):  {'1' if inputs & (1 << 0) else '0'}",
        f"  LSP  (bit 1):  {'1' if inputs & (1 << 1) else '0'}",
        f"  Home (bit 2):  {'1' if inputs & (1 << 2) else '0'}",
    ]
    states = "".join("1" if inputs & (1 << (16 + bit)) else "0" for bit in range(16))
    lines.append(f"  DI0～DI15 (bit16～31): {states}")
    high = [f"DI{bit}" for bit in range(16) if inputs & (1 << (16 + bit))]
    lines.append(f"  DI 为 1 的端子: {', '.join(high) if high else '无'}")
    lines.append("  注: 这里是经过 Pn727/Pn902/Pn903/Pn904 极性处理后的逻辑位；"
                 "不能仅凭一次读数判断开关是否被压住。")
    return lines


# GSD600 把 Pn 参数做成 0x2000/0x2002/0x2003 数组，子索引通常为「参数号 - 基址 + 1」，
# 但 ESI 的 SubItem 顺序与参数号不完全一致，这里同时准备两种定位方式，按数组长度选择。
_PN_ARRAY_FIRST = {0x2000: 0, 0x2002: 400, 0x2003: 600}
_PN_ARRAY_ORDER = {
    0x2000: [0, 3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 14, 15, 16, 19, 20, 21, 27, 29, 32],
    0x2002: [400, 401, 402, 403, 404, 405, 407, 408, 409, 411, 412, 413, 414, 415, 416, 417,
             418, 419, 420, 421, 422, 423, 424, 425, 426, 427, 428, 429, 430, 431, 432, 433,
             434, 435, 440, 441, 442, 449, 450, 452, 454],
    0x2003: [600, 601, 602, 603, 604, 605, 606, 607, 608, 609, 610, 611, 612, 613, 614, 615,
             624, 625, 626, 627, 632, 633, 634, 635, 636, 637, 646, 647, 648, 649, 654, 655,
             656, 657, 658, 659, 668, 669, 670, 671, 706, 707, 708, 720, 721, 722, 723, 724,
             725, 726, 727, 728, 729, 732, 733, 754, 755, 756, 757, 758, 759, 760, 761, 762,
             763, 764, 765, 766, 767, 768, 769, 770, 771, 772, 773, 774, 775, 776, 777, 778,
             779, 780, 781, 782, 783],
}
_PN_PARAMS = {
    0x2000: {
        "Pn005: LSP/LSN 报警使能": 5,
        "Pn006: MBR=OFF 后断电延时": 6,
        "Pn007: 正转点动速度": 7,
        "Pn008: 反转点动速度": 8,
    },
    0x2002: {
        "Pn400: 零速范围": 400,
        "Pn401: 正转转矩限制": 401,
        "Pn402: 反转转矩限制": 402,
        "Pn418: 速度停止时伺服锁定": 418,
        "Pn419: 速度模式加减速类型": 419,
        "Pn420: 速度模式加速时间1": 420,
        "Pn421: 速度模式减速时间1": 421,
    },
    0x2003: {
        "Pn600: SON 使能选择": 600,
        "Pn601: EMG 使能选择": 601,
        "Pn602: TL 使能选择": 602,
        "Pn603: 行程末端自动ON(LSP/LSN)": 603,
        "Pn604: 到限位停止方式": 604,
        "Pn605: 主电状态选择": 605,
        "Pn606: MBR 信号方式": 606,
        "Pn612: DI2 功能(位置模式)": 612,
        "Pn613: DI3 功能(位置模式)": 613,
        "Pn624: DO0 功能(位置模式)": 624,
        "Pn632: DI0 功能(速度模式)": 632,
        "Pn633: DI1 功能(速度模式)": 633,
        "Pn634: DI2 功能(速度模式)": 634,
        "Pn635: DI3 功能(速度模式)": 635,
        "Pn636: DI4 功能(速度模式)": 636,
        "Pn637: DI5 功能(速度模式)": 637,
        "Pn646: DO0 功能(速度模式)": 646,
        "Pn647: DO1 功能(速度模式)": 647,
        "Pn648: DO2 功能(速度模式)": 648,
        "Pn649: DO3 功能(速度模式)": 649,
        "Pn708: DO 端子极性": 708,
        "Pn724: DI 端口状态 DI0-DI5": 724,
        "Pn725: DI 端口状态 PL1/PL2": 725,
        "Pn726: DO 端口状态 DO0-DO3": 726,
        "Pn727: DI 端子极性": 727,
    },
}


# GSD600 速度模式 DI/DO 功能码 → 名称（手册 3.3.5 / 11.10.3）。
_DI_FUNCTIONS = {
    0: "BUS_IN", 1: "EMG", 2: "SON", 3: "LSP(正向限位)", 4: "LSN(反向限位)",
    5: "RES", 6: "STAB2", 7: "TL", 8: "TL1", 10: "ST1", 11: "ST2",
    12: "CDP", 13: "LOP", 14: "SP1", 15: "SP2", 16: "SP3",
    39: "ECAT_TP1", 40: "ECAT_TP2", 41: "ECAT_HS",
}
_DO_FUNCTIONS = {
    0: "BUS_OUT", 1: "RD", 2: "ALM", 3: "SA", 4: "MBR(抱闸互锁)",
    5: "TLC", 6: "WNG", 7: "BWNG", 8: "ZSP", 9: "CDPS", 10: "ARE",
}


def _dump_motion_parameters(slave, mode=None, digital_inputs=None):
    """只读打印与「使能了但不转」相关的 Pn 参数，并给出限位/抱闸判读。"""
    _log(f"\n--- 🔧 运动相关 Pn 参数（只读）---")
    values = {}
    for index, params in _PN_PARAMS.items():
        count = _read_object(slave, index, 0, "B")
        number_based = isinstance(count, int) and count > 100
        position = {param: pos for pos, param in
                    enumerate(_PN_ARRAY_ORDER.get(index, []), start=1)}
        _log(f"0x{index:04X} 数组长度={count} · 子索引定位={'参数号映射' if number_based else 'ESI 顺序'}")
        for name, param in params.items():
            sub = (param - _PN_ARRAY_FIRST[index] + 1) if number_based else position.get(param)
            if sub is None:
                continue
            value = _read_raw(slave, index, sub)
            values[param] = value
            _log(f"  {name} (0x{index:04X}.{sub:02X}): {value}")

    # EtherCAT 专属极性配置：§5.5.2 有定义，但 0x2004 对象表标为「保留」，
    # 是否可读取决于固件；读不到就以 Eservo / 驱动器厂家为准。
    _log("  0x2004 极性配置（手册 §5.5.2；对象表标保留，读取失败属正常）：")
    for sub, label in (
        (0x67, "Pn902: 运动模式 DI 功能极性"),
        (0x68, "Pn903: 0x60FD 低 16 位极性"),
        (0x69, "Pn904: 0x60FD 高 16 位极性"),
    ):
        value = _read_raw(slave, 0x2004, sub)
        if isinstance(value, int):
            _log(f"    {label} (0x2004.{sub:02X}): {value}")
        else:
            _log(f"    {label} (0x2004.{sub:02X}): 不可读（对象表标保留，请在 Eservo 中核对）")

    # 按当前模式选择生效的 DI2/DI3 与 DO0 功能参数。
    if mode == 8:
        di2_pn, di3_pn, do0_pn, mode_label = 612, 613, 624, "位置模式"
    elif mode == 3:
        di2_pn, di3_pn, do0_pn, mode_label = 634, 635, 646, "速度模式"
    else:
        di2_pn = di3_pn = do0_pn = None
        mode_label = f"模式 {mode}"
    if di2_pn is not None:
        for pn, label in ((di2_pn, "DI2"), (di3_pn, "DI3")):
            code = values.get(pn)
            if isinstance(code, int):
                _log(f"  解读 {mode_label} {label} (Pn{pn}) 功能码 {code} → {_DI_FUNCTIONS.get(code, '未知')}")
        code = values.get(do0_pn)
        if isinstance(code, int):
            _log(f"  解读 {mode_label} DO0 (Pn{do0_pn}) 功能码 {code} → {_DO_FUNCTIONS.get(code, '未知')}")
            if code != 4:
                _log(f"  ⚠️ {mode_label} DO0 不是 MBR(4)：当前模式使能后 DO0 不会按抱闸互锁输出，"
                     "应重点核对抱闸接线/功能配置。")
            else:
                _log(f"  ✓ {mode_label} DO0 已配置为 MBR(4)，使能后应观察 DO0/Pn726 bit0 是否释放抱闸。")

    # 0x60FD 实时限位电平：bit0=LSN，bit1=LSP，bit2=Home。
    if isinstance(digital_inputs, int):
        lsn = (digital_inputs >> 0) & 1
        lsp = (digital_inputs >> 1) & 1
        _log(f"  0x60FD 实时限位：LSN={lsn} LSP={lsp}（1=ON，0=OFF）")
        if lsp == 0 or lsn == 0:
            _log(f"  ⚠️ 至少一路限位为 OFF：LSP={lsp}、LSN={lsn}；"
                 "手册 §3.3.5 要求运行时 LSP/LSN 均为 ON，否则伺服立即停止并锁定。")

    _log("  手册要点：『运行时应使 LSP/LSN 为 ON，否则伺服电机将立即停止并处于伺服锁定状态』(3.3.5)。")
    _log("        Pn603 行程末端自动 ON 选择：[0]=全否(依赖外部 DI)，[1]=仅 LSP，[2]=仅 LSN，[3]=LSP/LSN 全 ON(屏蔽限位)。")

    # 限位判读：当前模式下 DI2/DI3 若被配成 LSP/LSN，而 LSP/LSN 为 OFF，会立即停并锁定。
    pn603 = values.get(603)
    di_state = values.get(724)
    di2_code = values.get(di2_pn) if di2_pn else None
    di3_code = values.get(di3_pn) if di3_pn else None
    if di2_code in (3, 4) or di3_code in (3, 4):
        _log("  ⚠️ 当前模式 DI2/DI3 已配置为 LSP/LSN 限位输入。")
        if pn603 == 0:
            extra = f"（Pn724 原始端口=0x{di_state:02X}）" if isinstance(di_state, int) else ""
            _log(f"     Pn603=0 → 未内部自动 ON，LSP/LSN 取外部 DI2/DI3 电平{extra}。")
            _log("     ⇒ 实机必须接好并触发行程开关；若 LSP/LSN 长时间 OFF，会触发 AL.51/AL.57。")
            _log("     拆机空载(无行程开关)才可临时把 Pn603 设为 3；装机禁止屏蔽限位。")
        else:
            _log(f"     Pn603={pn603} → 已内部自动 ON（屏蔽）相应限位，此项不构成阻挡。")
    else:
        _log("  当前模式 DI2/DI3 未配置为 LSP/LSN，限位输入不构成阻挡。")

    # 报警/警告代码：Pn1200 与 0x603F 都按 AL.xx 编号解读。
    _log(f"\n--- 🚨 报警/警告代码（只读）---")
    current = _read_raw(slave, 0x2007, 1)
    if isinstance(current, int) and current in _AL_WARNINGS:
        _log(f"Pn1200 当前报警代码 (0x2007.01): {current} → {_AL_WARNINGS[current]}")
    else:
        _log(f"Pn1200 当前报警代码 (0x2007.01): {current}")
    history = [(sub, _read_raw(slave, 0x2007, sub)) for sub in range(2, 17)]
    history = [(sub, value) for sub, value in history if value not in (0, "0", None)]
    if history:
        for sub, value in history:
            name = _AL_WARNINGS.get(value) if isinstance(value, int) else None
            suffix = f" → {name}" if name else ""
            _log(f"  历史报警 (0x2007.{sub:02X}): {value}{suffix}")
    else:
        _log("  无历史报警记录。")
    _log("  对照：AL.50=急停警告，AL.51=行程限警告，AL.56=EtherCAT 通信异常，AL.57=反向行程限警告。")


# 轮廓速度(PV)相关对象；其中 0x6084/0x6085/0x605A 是立柱测试点动前的硬性前提。
_PROFILE_OBJECTS = [
    (0x6060, 0, "b", "0x6060 模式设置"),
    (0x6061, 0, "b", "0x6061 模式显示"),
    (0x6081, 0, "I", "0x6081 轮廓速度"),
    (0x6083, 0, "I", "0x6083 轮廓加速度"),
    (0x6084, 0, "I", "0x6084 轮廓减速度"),
    (0x6085, 0, "I", "0x6085 快速停止减速度"),
    (0x605A, 0, "h", "0x605A 快速停止选项码"),
    (0x607F, 0, "I", "0x607F 最大轮廓速度"),
    (0x607E, 0, "b", "0x607E 极性"),
]


def _dump_velocity_profile(slave):
    """只读打印 Profile Velocity 轮廓参数，并核对立柱测试的点动前提。"""
    _log(f"\n--- ⚙️ 轮廓速度(PV)相关对象（只读）---")
    values = {}
    for index, sub, fmt, name in _PROFILE_OBJECTS:
        value = _read_object(slave, index, sub, fmt)
        values[index] = value
        if isinstance(value, int):
            _log(f"  {name}: {value} (0x{value:X})")
        else:
            _log(f"  {name}: {value}")

    decel, qs, qsa = values.get(0x6084), values.get(0x6085), values.get(0x605A)
    if decel == 0 or qs == 0:
        _log("  ⚠️ 0x6084/0x6085=0：ethercat_column_test.py 会因此拒绝点动；"
             "驱动器可能因加减速未核定而起步异常。请在驱动器中核定轮廓加/减速。")
    if qsa not in (2, 6):
        _log(f"  ⚠️ 0x605A={qsa}（不在 2/6）：与立柱测试要求不符，请核定 Quick Stop 选项码。")


def _read_pdo_snapshot(slave, index, fmt):
    count = _read_object(slave, index, 0, "B")
    if not isinstance(count, int) or count > 32:
        return count, ()
    return count, tuple(_read_object(slave, index, sub, fmt) for sub in range(1, count + 1))


def _format_pdo_values(values, width):
    return "[" + ", ".join(
        f"0x{value:0{width}X}" if isinstance(value, int) else str(value)
        for value in values
    ) + "]"


def _dump_pdo_mapping(slave):
    """只读打印 PDO 分配和固定映射，确认主站布局与驱动器一致。"""
    _log("\n--- EtherCAT PDO 映射（只读）---")
    pairs = (
        ("0x1C12 RxPDO 分配", 0x1C12, "0x1702 RxPDO 映射", 0x1702, (_RX_MAP,)),
        ("0x1C13 TxPDO 分配", 0x1C13, "0x1B04 TxPDO 映射", 0x1B04, (_TX_MAP, _TX_MAP_31)),
    )
    for assignment_name, assignment, pdo_name, pdo, supported in pairs:
        assignment_count, assignment_values = _read_pdo_snapshot(slave, assignment, "H")
        pdo_count, pdo_values = _read_pdo_snapshot(slave, pdo, "I")
        _log(f"  {assignment_name}: {assignment_count} 项 "
             f"{_format_pdo_values(assignment_values, 4)}")
        _log(f"  {pdo_name}: {pdo_count} 项 {_format_pdo_values(pdo_values, 8)}")
        if assignment_values != (pdo,):
            _log(f"  ⚠️ 当前未分配 {pdo_name.split()[0]}；ethercat_column_test.py 会先尝试临时分配。")
        if pdo_values not in supported:
            expected = " 或 ".join(_format_pdo_values(mapping, 8) for mapping in supported)
            _log(f"  ⚠️ 映射不属于已知布局；支持 {expected}。")
            _log("     请核对驱动器固件、ESI 版本和 Eservo 中的 PDO 配置，不要盲目改写映射。")
        elif len(supported) > 1 and pdo_values == _TX_MAP_31:
            _log("  ✓ 与现场 31 字节变体一致（0x60BA/0x60BC 重复，不含 0x60FD/0x603F）。")
        else:
            _log("  ✓ 固定映射与 ESI v1.5 一致。")

        if pdo == 0x1B04:
            time.sleep(0.05)
            repeat_count, repeat_values = _read_pdo_snapshot(slave, pdo, "I")
            if (repeat_count, repeat_values) != (pdo_count, pdo_values):
                _log(f"  ⚠️ 二次读取结果不稳定：{repeat_count} 项 "
                     f"{_format_pdo_values(repeat_values, 8)}")
            else:
                _log("  ✓ 二次读取结果与首次一致。")


@contextmanager
def _opened_master(interface):
    try:
        import pysoem
    except ImportError as exc:
        raise DiagnoseError(
            "未安装 pysoem，请先执行：pip install pysoem"
        ) from exc

    master = pysoem.Master()
    master.always_release_gil = True
    master.sdo_read_timeout = 500000  # 增加超时，有些参数读取较慢
    master.sdo_write_timeout = 500000
    try:
        master.open(interface)
    except ConnectionError as exc:
        raise DiagnoseError(
            f"无法打开 {interface}。请确认网线已接、使用 sudo 运行。"
        ) from exc

    try:
        yield pysoem, master
    finally:
        try:
            master.close()
        except Exception:
            pass


def diagnose_slave(slave, verbose=False):
    """诊断单个从站，读取关键参数。"""
    _log(f"\n{'='*60}")
    _log(f"从站：{slave.name}")
    _log(f"{'='*60}")

    # 基本身份
    identity = (slave.man, slave.id, slave.rev)
    _log(f"Vendor ID:   0x{slave.man:08X}")
    _log(f"Product ID:  0x{slave.id:08X}")
    _log(f"Revision:    0x{slave.rev:08X}")
    _log(f"AL State:    {_AL_STATES.get(slave.state, f'Unknown({slave.state})')}")

    if identity != _IDENTITY:
        _log(f"⚠️  警告：从站身份与 GSD600 不一致")
        return

    _log(f"✓ 从站身份与 GSD600 一致")

    # CoE 对象字典基本信息
    _log(f"\n--- 设备信息 ---")
    device_name = _read_string(slave, 0x1008, 0)
    hw_version = _read_string(slave, 0x1009, 0)
    sw_version = _read_string(slave, 0x100A, 0)
    _log(f"设备名称:    {device_name}")
    _log(f"硬件版本:    {hw_version}")
    _log(f"软件版本:    {sw_version}")

    # CiA402 核心状态
    _log(f"\n--- CiA402 状态 ---")
    status = _read_object(slave, 0x6041, 0, "H")
    control = _read_object(slave, 0x6040, 0, "H")
    mode_display = _read_object(slave, 0x6061, 0, "b")
    mode_set = _read_object(slave, 0x6060, 0, "b")
    error_code = _read_object(slave, 0x603F, 0, "H")
    error_reg = _read_object(slave, 0x1001, 0, "B")

    if isinstance(status, int):
        _log(f"状态字 (0x6041):        0x{status:04X}")
        state_bits = [name for bit, name in _STATUS_BITS.items() if status & bit]
        _log(f"  位解析: {' | '.join(state_bits) if state_bits else '无'}")
        _log(f"  CiA402 状态: {_cia402_state(status)}")
        if not status & 0x0004:
            _log("  ⚠️ 未进入 OperationEnabled：主站尚未完成使能序列，电机不会转。")
    else:
        _log(f"状态字 (0x6041):        {status}")

    _log(f"控制字 (0x6040):        0x{control:04X}" if isinstance(control, int) else f"控制字: {control}")
    mode_label = {3: "Profile Velocity", 8: "Cyclic Sync Position"}.get(mode_display, "")
    _log(f"模式显示 (0x6061):      {mode_display} {f'({mode_label})' if mode_label else ''}")
    _log(f"模式设置 (0x6060):      {mode_set}")
    if mode_display != 3:
        _log("  ⚠️ 立柱 EtherCAT 点动脚本使用 Profile Velocity 模式 3；"
             "当前不是 3 时，脚本会在使能前拒绝点动，需先确认驱动器能切到模式 3。")
    if isinstance(error_code, int):
        _log(f"错误码 (0x603F):        0x{error_code:04X} ({error_code})")
        if error_code in _AL_WARNINGS:
            _log(f"  ⚠️ {_AL_WARNINGS[error_code]}")
    else:
        _log(f"错误码 (0x603F):        {error_code}")
    _log(f"错误寄存器 (0x1001):    0x{error_reg:02X}" if isinstance(error_reg, int) else f"错误寄存器: {error_reg}")

    # 位置和速度
    _log(f"\n--- 位置与速度 ---")
    actual_pos = _read_object(slave, 0x6064, 0, "i")
    actual_vel = _read_object(slave, 0x606C, 0, "i")
    target_pos = _read_object(slave, 0x607A, 0, "i")
    target_vel = _read_object(slave, 0x60FF, 0, "i")
    _log(f"实际位置 (0x6064):      {actual_pos}")
    _log(f"实际速度 (0x606C):      {actual_vel}")
    _log(f"目标位置 (0x607A):      {target_pos}")
    _log(f"目标速度 (0x60FF):      {target_vel}")

    # 速度单位和编码器
    _log(f"\n--- 速度单位与编码器 ---")
    vel_encoder_factor = _read_array(slave, 0x6093, "I")
    vel_encoder_divisor = _read_array(slave, 0x6094, "I")
    if vel_encoder_factor and vel_encoder_divisor:
        _log(f"速度编码器因子 (0x6093):   {vel_encoder_factor}")
        _log(f"速度编码器除数 (0x6094):   {vel_encoder_divisor}")
        if len(vel_encoder_factor) >= 1 and len(vel_encoder_divisor) >= 1:
            factor = vel_encoder_factor[0] if vel_encoder_factor[0] != '<读取失败' else 1
            divisor = vel_encoder_divisor[0] if vel_encoder_divisor[0] != '<读取失败' else 1
            if isinstance(factor, int) and isinstance(divisor, int) and divisor != 0:
                _log(f"  → 换算关系: 0x60FF=1 对应 {factor}/{divisor} = {factor/divisor:.6f} 编码器单位/周期")
    else:
        _log(f"速度编码器因子/除数读取失败或为空")

    pos_encoder_resolution = _read_array(slave, 0x608F, "I")
    if pos_encoder_resolution and len(pos_encoder_resolution) >= 2:
        _log(f"位置编码器分辨率 (0x608F): {pos_encoder_resolution[0]}/{pos_encoder_resolution[1]}")

    # 电机和驱动器参数
    _log(f"\n--- 电机参数 ---")
    motor_type = _read_object(slave, 0x6402, 0, "H")
    motor_rated_current = _read_object(slave, 0x6075, 0, "I")
    motor_rated_torque = _read_object(slave, 0x6076, 0, "I")
    _log(f"电机类型 (0x6402):       {motor_type}")
    _log(f"额定电流 (0x6075):       {motor_rated_current}")
    _log(f"额定转矩 (0x6076):       {motor_rated_torque}")

    # 🔥 抱闸状态：0x60B8~0x60BA 是触摸探针，不是抱闸；GSD600 抱闸由 DO0 的 MBR 功能输出。
    _log(f"\n--- 🔥 抱闸/制动器状态 ---")
    _log("  说明：0x60B8~0x60BA 是触摸探针，并非抱闸；GSD600 抱闸由 DO0 的 MBR 功能控制。")
    for index, sub, fmt, desc in (
        (0x60B8, 0, "H", "触摸探针功能(非抱闸)"),
        (0x60B9, 0, "H", "触摸探针状态(非抱闸)"),
        (0x60BA, 0, "i", "触摸探针1正边沿(非抱闸)"),
    ):
        value = _read_object(slave, index, sub, fmt)
        if isinstance(value, int):
            _log(f"  {desc} (0x{index:04X}.{sub:02X}): 0x{value:04X} ({value})")

    pn624 = _read_raw(slave, 0x2003, 0x19)  # 位置模式 DO0 功能
    pn646 = _read_raw(slave, 0x2003, 0x2F)  # 速度模式 DO0 功能
    pn726 = _read_raw(slave, 0x2003, 0x7F)  # DO 输出状态
    pn708 = _read_raw(slave, 0x2003, 0x6D)  # DO 端子极性
    if isinstance(pn624, int):
        _log(f"  位置模式 DO0 (Pn624): {pn624} → {_DO_FUNCTIONS.get(pn624, '未知')}")
    if isinstance(pn646, int):
        _log(f"  速度模式 DO0 (Pn646): {pn646} → {_DO_FUNCTIONS.get(pn646, '未知')}")
    if isinstance(pn726, int):
        _log(f"  DO 输出状态 (Pn726): 0x{pn726:02X} (bit0=DO0/MBR)")
    if isinstance(pn708, int):
        _log(f"  DO 端子极性 (Pn708): {pn708} (bit0=1 表示 DO0 取反)")
    _log("  ⚠️ 未使能时无法判断抱闸是否释放：需使能后观察 DO0/Pn726 bit0 与机械抱闸动作。")

    # 支持的控制模式
    _log(f"\n--- 支持的控制模式 ---")
    supported_modes = _read_object(slave, 0x6502, 0, "I")
    if isinstance(supported_modes, int):
        _log(f"0x6502 = 0x{supported_modes:08X}")
        # 0x6502 的键是「模式号」，但 0x6502 的每一个 bit 是「该模式是否支持」；
        # 两者的编号并不相同（例如 pv 模式号 3 对应 bit 2，csp 模式号 8 对应 bit 7）。
        mode_names = {
            0: "Profile Position",
            2: "Profile Velocity",
            3: "Profile Torque",
            5: "Homing",
            6: "Interpolated Position",
            7: "Cyclic Sync Position",
            8: "Cyclic Sync Velocity",
            9: "Cyclic Sync Torque",
        }
        for bit, name in mode_names.items():
            if supported_modes & (1 << bit):
                _log(f"  ✓ 支持 {name} (bit {bit})")
    else:
        _log(f"支持的模式: {supported_modes}")

    # 数字输入输出：0x60FD 的 bit0=LSN、bit1=LSP、bit2=Home、bit16~31=DI0~DI15。
    _log(f"\n--- 数字 I/O ---")
    digital_inputs = _read_object(slave, 0x60FD, 0, "I")
    if isinstance(digital_inputs, int):
        _log(f"数字输入 (0x60FD):      0x{digital_inputs:08X}")
        for line in _format_digital_inputs(digital_inputs):
            _log(line)
    else:
        _log(f"数字输入: {digital_inputs}")

    digital_outputs = _read_object(slave, 0x60FE, 1, "I")
    _log(f"数字输出 (0x60FE.1):    {digital_outputs}")

    _dump_motion_parameters(slave, mode=mode_display, digital_inputs=digital_inputs)
    _dump_velocity_profile(slave)
    _dump_pdo_mapping(slave)

    # 诊断对象
    if verbose:
        _log(f"\n--- 诊断历史（详细模式）---")
        diag_objects = [
            (0x10F3, "诊断历史"),
            (0x1003, "预定义错误字段"),
        ]
        for index, desc in diag_objects:
            count = _read_object(slave, index, 0, "B")
            if isinstance(count, int) and 0 < count <= 8:
                _log(f"{desc} (0x{index:04X}): {count} 条记录")
                for sub in range(1, min(count + 1, 9)):
                    value = _read_object(slave, index, sub, "I")
                    if isinstance(value, int):
                        _log(f"  [{sub}] 0x{value:08X}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="VMMORE GSD600 EtherCAT 诊断工具",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "-i", "--interface", default="eno0",
        help="EtherCAT 网口"
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="显示详细诊断信息（包括错误历史）"
    )
    args = parser.parse_args(argv)

    try:
        with _opened_master(args.interface) as (pysoem, master):
            count = master.config_init()
            _log(f"在 {args.interface} 上检测到 {count} 个 EtherCAT 从站")

            if count == 0:
                _log("未检测到从站，请检查网线连接和网口配置")
                return 1

            for slave in master.slaves:
                diagnose_slave(slave, args.verbose)

            _log(f"\n{'='*60}")
            _log("诊断建议（按顺序）：")
            _log("1. 先看 0x6041 是否为 OperationEnabled；不是则主站还没完成使能，电机不会转。")
            _log("2. 0x603F/Pn1200 非 0 时先消报警；AL.57=反向限位、AL.51=行程限、AL.50=急停。")
            _log("3. 实机必须接好并触发上下限位；0x60FD 的 LSN=bit0、LSP=bit1 均为 1 才允许运行。")
            _log("4. 手工触发上下限位，记录触发前后 0x60FD/Pn724/Pn612/Pn613/Pn727/Pn902~904，核对极性与接线。")
            _log("5. 立柱点动要求模式 3(Profile Velocity)；CSP(8) 下本工具对应的点动逻辑不生效。")
            _log("6. 使能后看 DO0/MBR 是否释放抱闸（Pn726 bit0、Pn646/Pn624 功能码）。")
            _log("7. 0x606C 有速度但 0x6064 不变，优先怀疑抱闸未释放或机械卡阻。")
            _log("安全检查：已装机带负载时，AL.57 与限位逻辑确认前不要点动/提速，禁止把 Pn603 设为 1/2/3 屏蔽限位。")
            _log(f"{'='*60}")

            return 0

    except DiagnoseError as exc:
        _log(f"失败：{exc}")
        return 1
    except KeyboardInterrupt:
        _log("已中止")
        return 130
    except Exception as exc:
        _log(f"未预期异常：{type(exc).__name__}: {exc}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
