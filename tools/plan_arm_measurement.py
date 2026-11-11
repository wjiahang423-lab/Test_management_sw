# -*- coding: utf-8 -*-
"""把《机械臂分装线》计划里的 action 用例批量改成 measurement 用例。

用法：
    python3 tools/plan_arm_measurement.py                 # 就地转换（自动备份 .bak）
    python3 tools/plan_arm_measurement.py --dry-run       # 只打印统计
    python3 tools/plan_arm_measurement.py --plan 某个.plan

转换规则：
    - type: action -> measurement
    - config: {script, function, params[], returns[]}
      script  = scripts/arm/arm_test.py
      returns = 一个数值项 + 判定方式 + 阈值（报告里能看到具体数字）
    - timeout_ms 按动作类型重设（原来的 5s 对运动类完全不够）
    - 每条用例的 description 写明测量内容与单位
"""

import argparse
import json
import os
import re
import shutil
import sys
import time

SCRIPT = "scripts/arm/arm_test.py"
# 与 scripts/arm/arm_interface.yaml 的软限位一致（来源：jiyi1.urdf，J4 左右镜像）
JOINT_LIMITS = {
    1: (-3.05, 3.05), 2: (0.0, 2.96),
    3: (-2.96, 2.96), 4: (-2.355, 0.1),
    5: (-3.03, 3.03), 6: (-0.698132, 0.698132),
    7: (-1.57, 1.57), 8: (-3.05, 3.05),
    9: (0.0, 2.96), 10: (-2.96, 2.96),
    11: (-0.1, 2.355), 12: (-3.03, 3.03),
    13: (-0.698132, 0.698132), 14: (-1.57, 1.57),
}
LOW_SPEED = 0.5
SPREAD_SPEED = 0.5
LIMIT_TOL_DEG = 1.0
HOLD_DEG = 45.0

READ_TIMEOUT = 20000
MOVE_TIMEOUT = 180000
LIMIT_TIMEOUT = 240000
REPEAT_TIMEOUT = 600000


def p(name, value, vtype="str"):
    return {"name": name, "type": vtype, "value": str(value), "source": "value"}


def r(rtype="float", judge="", threshold=""):
    return {"item": "return", "type": rtype, "bind_var": "",
            "judge": judge, "threshold": str(threshold)}


def cfg(function, params=None, returns=None, display="", desc=""):
    return {
        "display": display or desc,
        "script": SCRIPT,
        "function": function,
        "params": params or [],
        "returns": returns or [r()],
        "description": desc,
    }


def joint_of_seq(block, base):
    """基本信息/性能测试 序列：block 与关节号的线性关系。"""
    return (int(block) - int(base)) // 20 + 1


def map_case(seq, case):
    """返回 (function, params, returns, timeout_ms, fail_policy, description)。"""
    name = case.get("name", "").strip()
    block = str(seq.get("block_number", ""))
    seq_name = seq.get("name", "")

    m = re.search(r"关节\s*(\d+)", name)

    if name == "安全防护措施到位":
        return ("measure_safety_ready", [], [r("int", "等于", 3)],
                READ_TIMEOUT, "continue", "急停/安全门/障碍停 三项满足数（期望 3）")

    if name == "左机械臂ID码扫描":
        return ("measure_arm_id", [p("arm", "left")], [r("int", "大于", 0)],
                READ_TIMEOUT, "continue", "左臂 J1 CiA301 序列号")
    if name == "右机械臂ID码扫描":
        return ("measure_arm_id", [p("arm", "right")], [r("int", "大于", 0)],
                READ_TIMEOUT, "continue", "右臂 J1 CiA301 序列号")

    if name == "各节点在线检测":
        return ("measure_ethercat_nodes_online", [], [r("int", "大于", 13)],
                READ_TIMEOUT, "continue", "EtherCAT 从站在线数量（sudo ethercat slaves）")

    if m and "零位对齐" in name:
        j = int(m.group(1))
        return ("measure_joint_jog_panel", [p("joint", j), p("speed", 200, "int")],
                [r("int", "等于", 1)],
                -1, "pause", "J%d 人工点动到零位（不写零），下一步 15060 写零" % j)

    if m and "零位写入" in name:
        j = int(m.group(1))
        return ("measure_joint_zero_write", [p("joint", j)],
                [r("int", "范围内", "-200~200")],
                60000, "pause", "J%d 写零后 0x6064 原始位置" % j)

    if m and "力传感器0值" in name:
        j = int(m.group(1))
        return ("measure_force_sensor", [p("joint", j), p("channel", 0)],
                [r("int", "范围内", "2200~2800")],
                READ_TIMEOUT, "continue", "J%d 力传感器0原始值(0x2401)" % j)

    if m and "力传感器1值" in name:
        j = int(m.group(1))
        return ("measure_force_sensor", [p("joint", j), p("channel", 1)],
                [r("int", "范围内", "2200~2800")],
                READ_TIMEOUT, "continue", "J%d 力传感器1原始值(0x2402)" % j)

    if name == "正方向复核":
        return ("measure_positive_direction", [], [r("float", "大于", 0.05)],
                MOVE_TIMEOUT, "pause", "14 轴正向各 0.1rad 的最小实际位移(rad)")

    if name == "读取Part number":
        j = joint_of_seq(block, 15090)
        return ("measure_identity", [p("joint", j), p("field", "part")],
                [r("str")], READ_TIMEOUT, "continue",
                "J%d 产品码 0x1018:2（字符串）" % j)
    if name == "读取SN":
        j = joint_of_seq(block, 15090)
        return ("measure_identity", [p("joint", j), p("field", "sn")],
                [r("str")], READ_TIMEOUT, "continue",
                "J%d 序列号 0x1018:4（字符串）" % j)
    if name == "读取SW":
        j = joint_of_seq(block, 15090)
        return ("measure_identity", [p("joint", j), p("field", "sw")],
                [r("str")], READ_TIMEOUT, "continue",
                "J%d 软件版本 0x100A（字符串）" % j)
    if name == "读取HW":
        j = joint_of_seq(block, 15090)
        return ("measure_identity", [p("joint", j), p("field", "hw")],
                [r("str")], READ_TIMEOUT, "continue",
                "J%d 硬件版本 0x1009（字符串）" % j)

    if "张开手臂" in name:
        return ("measure_arm_spread",
                [p("speed", SPREAD_SPEED), p("tol_deg", 1.0), p("hold_deg", HOLD_DEG)],
                [r("float", "范围内", "0~1.0")],
                LIMIT_TIMEOUT, "pause",
                "性能测试前张开手臂：左右J2都向正向到保持角度 %.0f°；最大到位误差(°)"
                % HOLD_DEG)

    if "回到张开保持角度" in name or "保持角度" in name:
        j = int(re.search(r"关节(\d+)", name).group(1))
        return ("measure_joint_hold_deg",
                [p("joint", j), p("target_deg", HOLD_DEG), p("speed", LOW_SPEED)],
                [r("float", "范围内", "%.1f~%.1f" % (HOLD_DEG - 1.0, HOLD_DEG + 1.0))],
                180000, "pause", "J%d 极限测试后回到张开保持角度 %.0f°" % (j, HOLD_DEG))

    if m and ("运动到正软限位" in name or "运动到正极限" in name):
        j = int(m.group(1))
        import math
        hi = math.degrees(JOINT_LIMITS[j][1])
        return ("measure_move_soft_limit",
                [p("joint", j), p("direction", "pos"), p("speed", LOW_SPEED),
                 p("current_limit", 60.0), p("torque_limit", 0.0),
                 p("stall_timeout", 2.0), p("stop_within_deg", LIMIT_TOL_DEG * 0.8)],
                [r("float", "范围内", "%.2f~%.2f" % (hi - LIMIT_TOL_DEG, hi + LIMIT_TOL_DEG))],
                LIMIT_TIMEOUT, "pause",
                "J%d 低速运动到正向软限位，实时监控；到位角度(°)" % j)

    if m and ("运动到负软限位" in name or "运动到负极限" in name):
        j = int(m.group(1))
        import math
        lo = math.degrees(JOINT_LIMITS[j][0])
        return ("measure_move_soft_limit",
                [p("joint", j), p("direction", "neg"), p("speed", LOW_SPEED),
                 p("current_limit", 60.0), p("torque_limit", 0.0),
                 p("stall_timeout", 2.0), p("stop_within_deg", LIMIT_TOL_DEG * 0.8)],
                [r("float", "范围内", "%.2f~%.2f" % (lo - LIMIT_TOL_DEG, lo + LIMIT_TOL_DEG))],
                LIMIT_TIMEOUT, "pause",
                "J%d 低速运动到负向软限位，实时监控；到位角度(°)" % j)

    if "正软限位角度" in name or name == "正极限角度":
        j = joint_of_seq(block, 15100) if name == "正极限角度" else int(re.search(r"关节(\d+)", seq_name).group(1))
        import math
        hi = math.degrees(JOINT_LIMITS[j][1])
        return ("measure_soft_limit_angle_deg", [p("joint", j)],
                [r("float", "范围内", "%.2f~%.2f" % (hi - LIMIT_TOL_DEG, hi + LIMIT_TOL_DEG))],
                READ_TIMEOUT, "continue", "J%d 正软限位角度(°)" % j)

    if "负软限位角度" in name or name == "负极限角度":
        j = joint_of_seq(block, 15100) if name == "负极限角度" else int(re.search(r"关节(\d+)", seq_name).group(1))
        import math
        lo = math.degrees(JOINT_LIMITS[j][0])
        return ("measure_soft_limit_angle_deg", [p("joint", j)],
                [r("float", "范围内", "%.2f~%.2f" % (lo - LIMIT_TOL_DEG, lo + LIMIT_TOL_DEG))],
                READ_TIMEOUT, "continue", "J%d 负软限位角度(°)" % j)

    if name == "运动速度" or "低速转动速度" in name:
        j = int(re.search(r"关节(\d+)", name).group(1)) if "关节" in name else joint_of_seq(block, 15100)
        return ("measure_joint_speed_deg",
                [p("joint", j), p("delta", 10.0), p("speed", LOW_SPEED)],
                [r("float", "范围内", "1.0~25.0")],
                180000, "continue", "J%d 低速转动峰值速度(°/s)" % j)

    if m and "归零" in name:
        j = int(m.group(1))
        return ("measure_joint_home_deg",
                [p("joint", j), p("speed", LOW_SPEED)],
                [r("float", "范围内", "-1.0~1.0")],
                MOVE_TIMEOUT, "pause", "J%d 归零后角度(°)" % j)

    if m and "温度" in name:
        j = int(m.group(1))
        return ("measure_joint_temperature", [p("joint", j)],
                [r("float", "范围内", "0~75")],
                READ_TIMEOUT, "continue", "J%d 驱动器温度(℃)" % j)

    if m and "正方向运动1弧度" in name:
        j = int(m.group(1))
        return ("measure_move_delta", [p("joint", j), p("delta", 1.0)],
                [r("float", "范围内", "0.95~1.05")],
                MOVE_TIMEOUT, "pause", "J%d 实际位移(rad)" % j)

    if "重复定位精度" in name:
        arm = "left" if "左臂" in seq_name or "左臂" in name else "right"
        return ("measure_repeatability", [p("arm", arm)],
                [r("float", "小于", 0.02)],
                REPEAT_TIMEOUT, "continue", "%s 臂往返 5 次到位峰峰值(rad)" % arm)

    if "示教按钮有效" in name:
        arm = "left" if "左" in seq_name else "right"
        return ("measure_teach_button", [p("arm", arm)],
                [r("int", "等于", 3)],
                60000, "continue", "%s 臂按下示教后的 run_mode(3=TEACH)" % arm)

    if "碰撞急停检测" in name:
        arm = "left" if "左" in seq_name else "right"
        return ("measure_collision_state", [p("arm", arm)],
                [r("int", "等于", 0)],
                READ_TIMEOUT, "continue", "%s 臂 collision_state(0=无碰撞)" % arm)

    raise KeyError("未映射的用例: [%s] %s / %s" % (block, seq_name, name))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", default=os.path.expanduser("~/桌面/机械臂分装线.plan"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    path = os.path.abspath(os.path.expanduser(args.plan))
    with open(path, "r", encoding="utf-8") as fp:
        plan = json.load(fp)

    counts = {}
    errors = []
    for seq in plan.get("sequences", []):
        for case in seq.get("cases", []):
            try:
                func, params, returns, timeout, policy, desc = map_case(seq, case)
            except KeyError as exc:
                errors.append(str(exc))
                continue
            counts[func] = counts.get(func, 0) + 1
            if args.dry_run:
                continue
            case["type"] = "measurement"
            case["timeout_ms"] = int(timeout)
            case["fail_policy"] = policy
            case["description"] = desc
            case["config"] = cfg(func, params, returns, desc=desc)

    if errors:
        print("以下用例未映射，转换已中止：")
        for e in errors:
            print("  -", e)
        return 2

    print("用例映射统计：")
    for k in sorted(counts):
        print("  %-32s %d" % (k, counts[k]))
    print("  合计 %d" % sum(counts.values()))

    if args.dry_run:
        print("\n[dry-run] 未写回文件")
        return 0

    backup = path + ".bak-" + time.strftime("%Y%m%d_%H%M%S")
    shutil.copy2(path, backup)
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(plan, fp, ensure_ascii=False, indent=2)
        fp.write("\n")
    print("\n已写回：%s" % path)
    print("备份  ：%s" % backup)
    return 0


if __name__ == "__main__":
    sys.exit(main())
