"""GSD600 行程限位(Pn603)配置工具（默认只读，写入需 --yes）。

现场现象“驱动器已使能、轴却不转”的一个常见原因是：速度模式把 DI2/DI3
配成了 LSP/LSN 限位输入(Pn634=3 / Pn635=4)，但台架没有接行程开关，
LSP/LSN 恒为 OFF，驱动器立即停止并伺服锁定（GSD600 手册 3.3.5）。

拆机空载台架（无行程开关）可把 Pn603 设为 3（LSP/LSN 内部自动 ON）；
实机则应保持 Pn603=0 并接好真实的行程开关。

注意：
- Pn603 为“重启生效”，写入后必须给驱动器重新上电才会生效；
- Pn603=3 会屏蔽行程限位保护，仅限台架空载使用，装机前务必恢复为 0；
- 手册把 0x2003(Pn600-Pn799) 标为读/写，但本 ESI 标为 ro。若此处写入
  返回 SDO abort，请改用驱动器面板或厂家 Eservo 软件修改。

示例::

    # 只读查看
    sudo .venv/bin/python tests/test_ethercat_set_limits.py --interface eno0

    # 台架空载：写入 Pn603=3（需 --yes），随后手动给驱动器重新上电
    sudo .venv/bin/python tests/test_ethercat_set_limits.py --interface eno0 --pn603 3 --yes
"""
import argparse
import struct
import sys
import time

_IDENTITY = (0x00000911, 0x00000600, 0x00001000)

# 0x2003 数组：子索引 = Pn 号 - 600 + 1（与手册的“04h=Pn603”一致）。
_PN_BASE = 600
_PN_SUB = 0x2003

# 与限位/使能相关的上下文，便于对照判读。
_PN_CONTEXT = {
    "Pn600 SON 自动ON": 600,
    "Pn601 EMG 自动ON": 601,
    "Pn603 行程末端自动ON": 603,
    "Pn634 DI2 功能(速度模式)": 634,
    "Pn635 DI3 功能(速度模式)": 635,
    "Pn646 DO0 功能(速度模式)": 646,
}

_DI_FUNCTIONS = {3: "LSP(正向限位)", 4: "LSN(反向限位)", 39: "ECAT_TP1", 40: "ECAT_TP2"}
_DO_FUNCTIONS = {4: "MBR(抱闸互锁)"}

_PN603_MEANING = {
    0: "全否：依赖外部 DI2/DI3，未接线时 LSP/LSN 为 OFF",
    1: "仅 LSP 内部自动 ON",
    2: "仅 LSN 内部自动 ON",
    3: "LSP/LSN 全 ON（屏蔽限位，台架空载用）",
}


def _log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def _sub_of(pn):
    return pn - _PN_BASE + 1


def _read_u16(slave, index, sub):
    return struct.unpack("<H", slave.sdo_read(index, sub))[0]


def _write_u16(slave, index, sub, value):
    slave.sdo_write(index, sub, struct.pack("<H", value))


def _show(slave):
    for name, pn in _PN_CONTEXT.items():
        sub = _sub_of(pn)
        try:
            value = _read_u16(slave, _PN_SUB, sub)
        except Exception as exc:  # noqa: BLE001 - 逐项容错，展示原始错误
            value = f"<读取失败: {exc}>"
        extra = ""
        if isinstance(value, int):
            if pn == 634:
                extra = f"  → {_DI_FUNCTIONS.get(value, '未知')}"
            elif pn == 635:
                extra = f"  → {_DI_FUNCTIONS.get(value, '未知')}"
            elif pn == 646:
                extra = f"  → {_DO_FUNCTIONS.get(value, '未知')}"
            elif pn == 603:
                extra = f"  → {_PN603_MEANING.get(value, '未知')}"
        _log(f"  {name} (0x{_PN_SUB:04X}.{sub:02X}): {value}{extra}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="GSD600 行程限位(Pn603)配置工具（默认只读，写入需 --yes）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("-i", "--interface", default="eno0", help="EtherCAT 专用网口")
    parser.add_argument(
        "--pn603", type=int, choices=(0, 1, 2, 3),
        help="写入 Pn603 的值（重启生效，需 --yes）：0=全否 1=仅LSP 2=仅LSN 3=全部自动ON",
    )
    parser.add_argument(
        "--yes", action="store_true", help="确认写入驱动器参数（Pn603=3 会屏蔽行程限位保护）"
    )
    args = parser.parse_args(argv)

    if args.pn603 is not None and not args.yes:
        _log("拒绝写入：修改驱动器参数需要显式 --yes 确认。")
        return 2

    try:
        import pysoem
    except ImportError:
        _log("未安装 pysoem，请先在项目虚拟环境中执行：pip install pysoem")
        return 1

    master = pysoem.Master()
    master.always_release_gil = True
    master.sdo_read_timeout = 500000
    master.sdo_write_timeout = 500000
    try:
        master.open(args.interface)
    except ConnectionError:
        _log(f"无法打开 {args.interface}。请确认网线已接、使用 sudo 运行。")
        return 1

    try:
        count = master.config_init()
        if count != 1:
            _log(f"{args.interface} 上检测到 {count} 个从站，请确认专用网口只直连一台 GSD600。")
            return 1
        slave = master.slaves[0]
        identity = (slave.man, slave.id, slave.rev)
        if identity != _IDENTITY:
            _log("从站身份与 GSD600 不符：" + "/".join(f"0x{v:08X}" for v in identity))
            return 1

        _log(f"从站：{slave.name} · {args.interface}")
        _show(slave)

        if args.pn603 is None:
            _log("只读模式，未写入。台架空载(无行程开关)可加 --pn603 3 --yes，写入后须重新上电。")
            return 0

        sub = _sub_of(603)
        before = _read_u16(slave, _PN_SUB, sub)
        _log(f"写入 Pn603：{before} → {args.pn603}（重启生效）……")
        try:
            _write_u16(slave, _PN_SUB, sub, args.pn603)
        except Exception as exc:  # noqa: BLE001 - 展示 SDO 错误
            _log(f"写入失败：{exc}")
            _log("这可能是因为该 EtherCAT 固件把 Pn 参数设为只读；"
                 "请改用驱动器面板或厂家 Eservo 软件修改 Pn603。")
            return 1

        time.sleep(0.2)
        after = _read_u16(slave, _PN_SUB, sub)
        if after != args.pn603:
            _log(f"写入后回读不一致：Pn603={after}。请重试或改用面板修改。")
            return 1

        _log(f"写入成功：Pn603={after}。请给驱动器断电重启后再运行手动测试。")
        if args.pn603 == 3:
            _log("⚠️ Pn603=3 已屏蔽行程限位保护，仅限台架空载；"
                 "装机前请恢复 Pn603=0 并接好真实行程开关。")
        return 0
    except Exception as exc:  # noqa: BLE001 - 顶层保护
        _log(f"未预期异常：{type(exc).__name__}: {exc}")
        return 1
    finally:
        try:
            master.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
