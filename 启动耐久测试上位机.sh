#!/bin/bash
# 机械臂耐久测试上位机启动脚本
cd -- "$(dirname -- "$0")" || exit 1
exec python3 ./tools/arm_endurance_gui.py "$@"
