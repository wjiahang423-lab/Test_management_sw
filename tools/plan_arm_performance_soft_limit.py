#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把计划里的「关节N 性能测试」改成软限位 / 低速 / 卡滞保护版本。

用法：
    python3 tools/plan_arm_performance_soft_limit.py --dry-run
    python3 tools/plan_arm_performance_soft_limit.py
    python3 tools/plan_arm_performance_soft_limit.py --plan data/plans/整机测试.plan

改动内容（每个关节 7 条用例）：
    1. 运动到正软限位（低速 + 实时监控）   measure_move_soft_limit
    2. 正软限位角度(°)                    measure_soft_limit_angle_deg
    3. 运动到负软限位（低速 + 实时监控）   measure_move_soft_limit
    4. 负软限位角度(°)                    measure_soft_limit_angle_deg
    5. 低速转动速度(°/s)                  measure_joint_speed_deg
    6. 归零(°)                            measure_joint_home_deg
    7. 温度(℃)                            measure_joint_temperature

软限位从 scripts/arm/arm_interface.yaml 读取（弧度），脚本自动换算成角度。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import time
import uuid

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INTERFACE = os.path.join(ROOT, "scripts", "arm", "arm_interface.yaml")
SCRIPT = "scripts/arm/arm_test.py"
DEFAULT_PLAN = os.path.join(ROOT, "data", "plans", "机械臂分装线.plan")

# 低速比例：0.5 ≈ 关节最大速度的 50%
LOW_SPEED = 0.5
# 张开手臂同样使用 50% 速度
SPREAD_SPEED = 0.5
LIMIT_TOL_DEG = 1.0
HOME_TOL_DEG = 1.0
HOLD_DEG = 45.0
SPEED_MIN_DEG_S = 1.0
SPEED_MAX_DEG_S = 25.0


def new_id():
    return uuid.uuid4().hex[:12]


def p(name, value):
    return {"name": name, "type": "str", "value": str(value), "source": "value"}


def r(judge, threshold, rtype="float"):
    return {"item": "return", "type": rtype, "bind_var": "",
            "judge": judge, "threshold": str(threshold)}


def cfg(function, params, returns, desc):
    return {"display": desc, "script": SCRIPT, "function": function,
            "params": params, "returns": returns, "description": desc}


def case(block, no, name, function, params, returns, timeout_ms, policy, desc):
    return {
        "id": new_id(),
        "case_no": "%s%02d" % (block, no),
        "name": name,
        "type": "measurement",
        "timeout_ms": int(timeout_ms),
        "retry": 0,
        "fail_policy": policy,
        "skip": False,
        "description": desc,
        "config": cfg(function, params, returns, desc),
    }


def load_soft_limits():
    with open(INTERFACE, "r", encoding="utf-8") as fp:
        data = yaml.safe_load(fp) or {}
    joints = data.get("joints") or {}
    raw = joints.get("soft_limits") or {}
    result = {}
    for arm, start in (("left", 1), ("right", 8)):
        values = raw.get(arm) or []
        for i, pair in enumerate(values):
            result[start + i] = (float(pair[0]), float(pair[1]))
    if len(result) < 14:
        # 没有 soft_limits 时退回 limits
        result = {}
        for item in joints.get("limits") or []:
            result[int(item["joint"])] = (float(item["low"]), float(item["high"]))
    return result


def build_cases(joint, block, limits):
    lo_rad, hi_rad = limits[joint]
    lo_deg, hi_deg = math.degrees(lo_rad), math.degrees(hi_rad)
    rng_pos = "%.2f~%.2f" % (hi_deg - LIMIT_TOL_DEG, hi_deg + LIMIT_TOL_DEG)
    rng_neg = "%.2f~%.2f" % (lo_deg - LIMIT_TOL_DEG, lo_deg + LIMIT_TOL_DEG)
    base = int(block)
    if joint in (2, 9):
        end_case = case(base, 30, "关节%d 回到张开保持角度(45°)" % joint,
                        "measure_joint_hold_deg",
                        [p("joint", joint), p("target_deg", HOLD_DEG),
                         p("speed", LOW_SPEED)],
                        [r("范围内", "%.1f~%.1f" % (HOLD_DEG - HOME_TOL_DEG,
                                                   HOLD_DEG + HOME_TOL_DEG))],
                        180000, "pause",
                        "J%d 极限角度测试后回到张开保持角度 %.0f°" % (joint, HOLD_DEG))
    else:
        end_case = case(base, 30, "关节%d 归零" % joint,
                        "measure_joint_home_deg",
                        [p("joint", joint), p("speed", LOW_SPEED)],
                        [r("范围内", "%.1f~%.1f" % (-HOME_TOL_DEG, HOME_TOL_DEG))],
                        180000, "pause", "J%d 低速归零后的角度(°)" % joint)
    return [
        case(base, 3, "张开手臂（左右J2都向正向到45°）",
             "measure_arm_spread",
             [p("speed", SPREAD_SPEED), p("tol_deg", 1.0), p("hold_deg", HOLD_DEG)],
             [r("范围内", "0~1.0")], 300000, "pause",
             "性能测试前先张开双臂：左右J2都向正向到保持角度 %.0f°；返回最大到位误差(°)"
             % HOLD_DEG),
        case(base, 5, "关节%d 运动到正软限位（低速+卡滞保护）" % joint,
             "measure_move_soft_limit",
             [p("joint", joint), p("direction", "pos"),
              p("speed", LOW_SPEED), p("current_limit", 60.0),
              p("torque_limit", 0.0), p("stall_timeout", 2.0),
              p("stop_within_deg", LIMIT_TOL_DEG * 0.8)],
             [r("范围内", rng_pos)], 300000, "pause",
             "J%d 低速运动到正向软限位，实时监控位置/电流/力矩；到位角度(°)" % joint),
        case(base, 10, "正软限位角度(°)",
             "measure_soft_limit_angle_deg", [p("joint", joint)],
             [r("范围内", rng_pos)], 20000, "continue",
             "J%d 正向软限位角度(°)，期望 %.2f°" % (joint, hi_deg)),
        case(base, 15, "关节%d 运动到负软限位（低速+卡滞保护）" % joint,
             "measure_move_soft_limit",
             [p("joint", joint), p("direction", "neg"),
              p("speed", LOW_SPEED), p("current_limit", 60.0),
              p("torque_limit", 0.0), p("stall_timeout", 2.0),
              p("stop_within_deg", LIMIT_TOL_DEG * 0.8)],
             [r("范围内", rng_neg)], 300000, "pause",
             "J%d 低速运动到负向软限位，实时监控位置/电流/力矩；到位角度(°)" % joint),
        case(base, 20, "负软限位角度(°)",
             "measure_soft_limit_angle_deg", [p("joint", joint)],
             [r("范围内", rng_neg)], 20000, "continue",
             "J%d 负向软限位角度(°)，期望 %.2f°" % (joint, lo_deg)),
        case(base, 25, "关节%d 低速转动速度" % joint,
             "measure_joint_speed_deg",
             [p("joint", joint), p("delta", 10.0), p("speed", LOW_SPEED)],
             [r("范围内", "%.1f~%.1f" % (SPEED_MIN_DEG_S, SPEED_MAX_DEG_S))],
             180000, "pause",
             "J%d 低速转动峰值速度(°/s)，应大于 0 且明显低于最大速度" % joint),
        end_case,
        case(base, 35, "关节%d 温度" % joint,
             "measure_joint_temperature", [p("joint", joint)],
             [r("范围内", "0~75")], 20000, "continue",
             "J%d 驱动器温度(℃)" % joint),
    ]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", default=DEFAULT_PLAN)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-backup", action="store_true")
    args = ap.parse_args()

    limits = load_soft_limits()
    if len(limits) < 14:
        raise SystemExit("软限位配置不足 14 轴：%r" % limits)

    path = os.path.abspath(os.path.expanduser(args.plan))
    with open(path, "r", encoding="utf-8") as fp:
        plan = json.load(fp)

    changed = 0
    for seq in plan.get("sequences", []):
        name = str(seq.get("name", ""))
        if "性能测试" not in name:
            continue
        digits = "".join(ch for ch in name.split("性能测试")[0] if ch.isdigit())
        if not digits:
            continue
        joint = int(digits)
        if joint not in limits:
            continue
        block = str(seq.get("block_number") or (15100 + (joint - 1) * 20))
        seq["cases"] = build_cases(joint, block, limits)
        changed += 1
        print("更新 %s（block %s，%d 条用例，软限位 %.2f°～%.2f°）" % (
            name, block, len(seq["cases"]),
            math.degrees(limits[joint][0]), math.degrees(limits[joint][1])))

    if not changed:
        raise SystemExit("没有找到「关节N 性能测试」序列：%s" % path)
    if args.dry_run:
        print("dry-run：未写入 %s" % path)
        return 0

    if not args.no_backup:
        backup = "%s.bak-%s" % (path, time.strftime("%Y%m%d_%H%M%S"))
        shutil.copy2(path, backup)
        print("已备份：%s" % backup)
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(plan, fp, ensure_ascii=False, indent=2)
    print("已写入：%s（%d 个性能测试序列）" % (path, changed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
