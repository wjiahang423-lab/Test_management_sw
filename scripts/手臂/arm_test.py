# -*- coding: utf-8 -*-
"""手臂测试 · 脚本层（简化版）。

用法（在本目录下执行）：
    python3 arm_test.py comm
    python3 arm_test.py read
    python3 arm_test.py read --joint 2
    python3 arm_test.py move 2 45
    python3 arm_test.py spread 45
    python3 arm_test.py limits --joints 1,2,3
    python3 arm_test.py repeat 2 10 60 --cycles 5
    python3 arm_test.py zero 2
    python3 arm_test.py all
    python3 arm_test.py stop

每个命令会自动启动 EtherCAT 主站；运动命令会自动使能 14 轴。
测试结束不会自动停主站，需要时执行 stop。
"""

import argparse
import sys

import arm_driver as drv


def open_driver(enable=False, start_master=True):
    """连接、启动主站、等待从站；enable=True 时再使能全部关节。"""
    driver = drv.ArmDriver()
    driver.connect()
    if start_master:
        driver.start_master()
        print("[通信] 从站数：%d" % driver.slave_count())
    if enable:
        driver.enable_all()
        driver.wait_enabled()
    return driver


def ensure_motion(driver, joints=None):
    driver.enable_all(joints=joints)
    driver.wait_enabled()


# ───────────────────────── 测试项 ─────────────────────────
def cmd_comm(driver, args):
    print("[通信] 主站：%s" % ("运行中" if driver.master_running() else "未运行"))
    print("[通信] 共享内存：%s" % ("存在" if driver.shared_mem_exists() else "不存在"))
    lines = driver.slaves()
    print("[通信] 从站数：%d" % len(lines))
    for line in lines:
        print("  " + line)
    ensure_motion(driver)
    print("[通信] 14 轴已使能")
    return 0


def cmd_read(driver, args):
    joint = int(getattr(args, "joint", 0) or 0)
    joints = [joint] if joint else list(range(1, drv.TOTAL_JOINTS + 1))
    for joint in joints:
        print("\nJ%d" % joint)
        print("  状态字 : %s" % drv.status_word_text(driver.status_word(joint)))
        print("  故障码 : 0x%04X" % driver.error_code(joint))
        print("  温度   : %.2f ℃" % driver.temperature_c(joint))
        print("  力矩   : %.1f %%额定" % driver.torque_percent(joint))
        print("  力传感0: %d" % driver.force_sensor(joint, 0))
        print("  力传感1: %d" % driver.force_sensor(joint, 1))
        print("  位置   : %.2f °" % driver.position_deg(joint))
        print("  速度   : %.2f °/s" % driver.velocity_deg_s(joint))
    return 0


def cmd_move(driver, args):
    driver.move_joint(args.joint, args.target, speed=args.speed, tol=args.tol)
    return 0


def cmd_spread(driver, args):
    angle = float(getattr(args, "angle", 45.0))
    speed = float(getattr(args, "speed", 0.5))
    tol = float(getattr(args, "tol", 0.5))
    print("[张开] 左J2 -> %.1f°，右J2 -> %.1f°" % (angle, angle))
    left = driver.move_joint(2, angle, speed=speed, tol=tol)
    right = driver.move_joint(9, angle, speed=speed, tol=tol)
    error = max(abs(left - angle), abs(right - angle))
    print("[张开] 完成：左 %.2f°，右 %.2f°，最大误差 %.2f°" % (left, right, error))
    return 0


def cmd_limits(driver, args):
    joints = ([int(j) for j in args.joints.split(",")]
              if args.joints else list(range(1, drv.TOTAL_JOINTS + 1)))
    for joint in joints:
        print("\n[J%d] 极限角度测试" % joint)
        hi = driver.move_to_limit(joint, "pos", speed=args.speed, margin=args.margin)
        lo = driver.move_to_limit(joint, "neg", speed=args.speed, margin=args.margin)
        print("[J%d] 正向 %.2f°，负向 %.2f°" % (joint, hi, lo))
        driver.move_joint(joint, 0, speed=args.speed)
    return 0


def cmd_repeat(driver, args):
    positions_a = []
    positions_b = []
    for i in range(args.cycles):
        driver.move_joint(args.joint, args.a, speed=args.speed, tol=args.tol)
        positions_a.append(driver.position_deg(args.joint))
        driver.move_joint(args.joint, args.b, speed=args.speed, tol=args.tol)
        positions_b.append(driver.position_deg(args.joint))
        print("[重复] 第 %d/%d 次完成" % (i + 1, args.cycles))
    error_a = max(positions_a) - min(positions_a)
    error_b = max(positions_b) - min(positions_b)
    print("[重复] A 点峰峰值 %.3f°，B 点峰峰值 %.3f°" % (error_a, error_b))
    print("[重复] 最大重复定位误差 %.3f°" % max(error_a, error_b))
    return 0


def cmd_zero(driver, args):
    joint = int(args.joint)
    ensure_motion(driver)
    print("J%d 当前角度 %.2f°" % (joint, driver.position_deg(joint)))
    print("输入：+ 正转1°  - 反转1°  p 正转5°  n 反转5°  s 显示  z 写零  q 退出")
    while True:
        try:
            action = input("> ").strip().lower()
        except EOFError:
            return 0
        if action in ("q", "quit", "exit"):
            return 0
        if action in ("+", "-", "p", "n"):
            delta = {"+": 1.0, "-": -1.0, "p": 5.0, "n": -5.0}[action]
            driver.move_delta(joint, delta, speed=0.15)
        elif action == "s":
            print("J%d 当前角度 %.2f°" % (joint, driver.position_deg(joint)))
        elif action == "z":
            driver.zero(joint)
            driver.enable(joint)
            driver.wait_enabled()
        else:
            print("无效输入")


def cmd_all(driver, args):
    cmd_comm(driver, args)
    cmd_read(driver, args)
    cmd_spread(driver, args)
    print("\n基础流程完成。极限/重复/写零请分别执行 limits / repeat / zero。")


def cmd_stop(driver, args):
    driver.disable_all()
    driver.stop_master()
    return 0


# ───────────────────────── 命令行 ─────────────────────────
def build_parser():
    parser = argparse.ArgumentParser(description="手臂测试（简化版）")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("comm", help="主站/从站/使能检查")
    read = sub.add_parser("read", help="读取状态/温度/力矩/力传感器/位置")
    read.add_argument("--joint", type=int, default=0, help="只读某个关节 1..14")

    move = sub.add_parser("move", help="单轴移动到目标角度")
    move.add_argument("joint", type=int)
    move.add_argument("target", type=float, help="目标角度（度）")
    move.add_argument("--speed", type=float, default=0.5, help="速度比例 0~1")
    move.add_argument("--tol", type=float, default=0.5, help="到位容差（度）")

    spread = sub.add_parser("spread", help="左右J2张开放平")
    spread.add_argument("angle", type=float, nargs="?", default=45.0)
    spread.add_argument("--speed", type=float, default=0.5)
    spread.add_argument("--tol", type=float, default=0.5)

    limits = sub.add_parser("limits", help="正负软限位角度测试")
    limits.add_argument("--joints", default="", help="如 1,2,3；默认全部")
    limits.add_argument("--speed", type=float, default=0.2)
    limits.add_argument("--margin", type=float, default=1.0, help="距软限位余量（度）")

    repeat = sub.add_parser("repeat", help="两点往返重复定位")
    repeat.add_argument("joint", type=int)
    repeat.add_argument("a", type=float, help="A 点角度")
    repeat.add_argument("b", type=float, help="B 点角度")
    repeat.add_argument("--cycles", type=int, default=5)
    repeat.add_argument("--speed", type=float, default=0.3)
    repeat.add_argument("--tol", type=float, default=0.3)

    zero = sub.add_parser("zero", help="人工点动后写零")
    zero.add_argument("joint", type=int)

    sub.add_parser("all", help="通信+读数+张开45°")
    sub.add_parser("stop", help="失能并停止主站")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 1

    driver = open_driver(start_master=(args.command != "stop"))
    need_enable = args.command in ("move", "spread", "limits", "repeat")
    if need_enable:
        ensure_motion(driver)

    handlers = {
        "comm": cmd_comm, "read": cmd_read, "move": cmd_move,
        "spread": cmd_spread, "limits": cmd_limits, "repeat": cmd_repeat,
        "zero": cmd_zero, "all": cmd_all, "stop": cmd_stop,
    }
    try:
        return handlers[args.command](driver, args)
    except KeyboardInterrupt:
        print("\n[中断] 已停止当前动作")
        return 130
    except drv.ArmError as exc:
        print("[失败] %s" % exc)
        return 2
    finally:
        driver.cleanup()


if __name__ == "__main__":
    sys.exit(main())
