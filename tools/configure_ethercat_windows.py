#!/usr/bin/env python3
"""列出 Windows Npcap 网卡并更新商服底盘计划的 EtherCAT 接口。"""
from __future__ import annotations

import argparse
import datetime as _datetime
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any, Iterable


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PLAN = ROOT / "data" / "plans" / "商服底盘分装线检测.plan"
VARIABLE_NAME = "column_ethercat_interface"


def _adapter_text(value: Any) -> str:
    if isinstance(value, bytes):
        for encoding in ("utf-8", "gbk", "mbcs"):
            try:
                return value.decode(encoding)
            except (LookupError, UnicodeDecodeError):
                continue
        return value.decode("utf-8", errors="replace")
    return str(value)


def find_adapters() -> list[dict[str, str]]:
    """返回 [{'name': NPF 设备名, 'description': 描述}]。"""
    try:
        import pysoem
    except Exception as exc:  # noqa: BLE001 - 直接给操作员可执行提示
        raise RuntimeError(f"无法导入 pysoem：{exc}") from exc

    try:
        adapters = pysoem.find_adapters()
    except Exception as exc:  # noqa: BLE001 - Npcap 未安装时异常类型随版本变化
        raise RuntimeError(
            "无法枚举网卡。请先安装 Npcap，安装时勾选“Install Npcap in WinPcap API-compatible Mode”。"
            f"原始错误：{exc}"
        ) from exc

    result = []
    for adapter in adapters or ():
        name = _adapter_text(getattr(adapter, "name", "")).strip()
        description = _adapter_text(getattr(adapter, "desc", "")).strip()
        if name:
            result.append({"name": name, "description": description or "（无描述）"})
    return result


def print_adapters(adapters: Iterable[dict[str, str]]) -> None:
    items = list(adapters)
    print("\n可用网卡：")
    for number, adapter in enumerate(items, 1):
        print(f"  [{number}] {adapter['description']}")
        print(f"      {adapter['name']}")
    if not items:
        print("  未找到网卡。请确认 Npcap 已安装且 EtherCAT 网卡已连接。")


def load_plan(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise RuntimeError(f"计划文件不存在：{path}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"计划文件不是有效 JSON：{path}（第 {exc.lineno} 行）") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"计划文件顶层必须是 JSON 对象：{path}")
    return data


def current_interface(plan: dict[str, Any]) -> str:
    variables = plan.get("variables")
    if not isinstance(variables, dict):
        raise RuntimeError("计划中没有 variables 对象。")
    item = variables.get(VARIABLE_NAME)
    if not isinstance(item, dict):
        raise RuntimeError(f"计划变量中缺少 {VARIABLE_NAME}。")
    return str(item.get("value", ""))


def update_plan_interface(path: Path, interface: str) -> Path | None:
    """原子更新接口；修改前创建同目录时间戳备份，返回备份路径。"""
    interface = str(interface).strip()
    if not interface:
        raise RuntimeError("网卡接口名不能为空。")
    if "\x00" in interface:
        raise RuntimeError("网卡接口名包含非法字符。")

    plan = load_plan(path)
    old_interface = current_interface(plan)
    if old_interface == interface:
        return None

    stamp = _datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup = path.with_name(f"{path.name}.bak-{stamp}")
    shutil.copy2(path, backup)

    plan["variables"][VARIABLE_NAME]["value"] = interface
    payload = json.dumps(plan, ensure_ascii=False, indent=2) + "\n"
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=str(path.parent),
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as temp:
            temp_name = temp.name
            temp.write(payload)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp_name, path)
    finally:
        if temp_name and os.path.exists(temp_name):
            os.unlink(temp_name)
    return backup


def _prompt_interface(adapters: list[dict[str, str]]) -> str:
    print_adapters(adapters)
    print("\n输入网卡编号，或直接粘贴 \\Device\\NPF_{...} 接口名；回车取消。")
    answer = input("请选择：").strip().strip('"')
    if not answer:
        return ""
    if answer.isdigit():
        number = int(answer)
        if not 1 <= number <= len(adapters):
            raise RuntimeError(f"编号超出范围：{answer}")
        return adapters[number - 1]["name"]
    return answer


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="列出 Windows EtherCAT 网卡，并更新商服底盘计划中的 column_ethercat_interface。",
    )
    parser.add_argument("--plan", type=Path, default=DEFAULT_PLAN, help="要更新的 .plan 文件")
    parser.add_argument("--list", action="store_true", help="只列出网卡，不修改计划")
    parser.add_argument("--interface", help="直接指定网卡接口名，不弹出选择提示")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    plan_path = args.plan.expanduser().resolve()

    try:
        if args.interface:
            interface = args.interface.strip().strip('"')
            if not interface:
                raise RuntimeError("--interface 不能为空。")
        else:
            adapters = find_adapters()
            print(f"计划：{plan_path}")
            print(f"当前 EtherCAT 网卡：{current_interface(load_plan(plan_path)) or '（空）'}")
            if args.list:
                print_adapters(adapters)
                return 0
            interface = _prompt_interface(adapters)
            if not interface:
                print("已取消，未修改计划。")
                return 0

        backup = update_plan_interface(plan_path, interface)
        updated = load_plan(plan_path)
        print(f"\n已更新计划：{plan_path}")
        print(f"EtherCAT 网卡：{current_interface(updated)}")
        if backup:
            print(f"修改前备份：{backup}")
        else:
            print("配置未变化，无需备份。")
        print("请关闭并重新打开该计划，再连接驱动器。")
        return 0
    except (RuntimeError, OSError) as exc:
        print(f"\n失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
