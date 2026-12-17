#!/usr/bin/env python3
"""用现有 Windows 便携运行时重建商服底盘 Windows x64 发布包。"""
from __future__ import annotations

import argparse
import datetime as _datetime
import json
from pathlib import Path
import shutil
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
RUNTIME_TEMPLATE = DIST / ".windows-build" / "EOL_Windows_x64" / "runtime"
PLAN_NAME = "商服底盘分装线检测.plan"
CHASSIS_DOCUMENTS = (
    "商服底盘分装线检测_导入表.md",
    "高配底盘检测规范数据维护.xlsx",
    "高配底盘读取参数.xlsx",
)

IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store", "Thumbs.db")

EOL_BAT = r'''@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "PATH=%CD%\runtime\packages\PyQt5\Qt5\bin;%PATH%"
"%CD%\runtime\python.exe" -B "%CD%\main.py"
set "EOL_EXIT_CODE=%ERRORLEVEL%"
if not "%EOL_EXIT_CODE%"=="0" pause
popd
exit /b %EOL_EXIT_CODE%
'''

README = '''EOL 测试管理软件 — 商服底盘 Windows x64 便携版

第一次使用：
1. 解压到普通可写目录，例如 D:\\EOL_商服底盘。
2. 安装 Npcap，勾选 Install Npcap in WinPcap API-compatible Mode。
3. 双击 配置EtherCAT网卡.bat，选择直连立柱驱动器的物理网卡。
4. 双击 启动商服底盘检测.bat。
5. 在软件中打开 data/plans/商服底盘分装线检测.plan。
   如果计划已经打开，请关闭后重新打开。

命令行配置 EtherCAT 网卡：
  配置EtherCAT网卡.bat --list
  配置EtherCAT网卡.bat --interface "\\Device\\NPF_{GUID}"

详细步骤见 docs/商服底盘_Windows便携版使用说明.md。
本包自带 Windows x64 Python 3.12、PyQt5、PySOEM 等运行库，目标电脑无需安装 Python。
EtherCAT 必需的 Npcap 驱动需在目标电脑单独安装，本包不附带其安装器。
'''


def copy_tree(source: Path, target: Path) -> None:
    if not source.exists():
        raise RuntimeError(f"缺少打包源目录：{source}")
    shutil.copytree(source, target, ignore=IGNORE)


def write_text(path: Path, text: str, *, crlf: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\r\n" if crlf else "\n")


def write_runtime_pth(runtime: Path) -> None:
    """嵌入式 Python 有 ._pth 时不会把 main.py 所在目录加入 sys.path，
    必须显式加入 ".."（发布包根目录），否则会报 No module named 'app'。"""
    pths = sorted(runtime.glob("python3*._pth"))
    if not pths:
        raise RuntimeError("Windows 运行时缺少 python3*._pth")
    zip_name = pths[0].stem + ".zip"
    text = "\n".join((zip_name, ".", "packages", "..", "import site", ""))
    write_text(pths[0], text, crlf=True)


def validate(package: Path) -> None:
    plan_path = package / "data" / "plans" / PLAN_NAME
    plan = json.loads(plan_path.read_text(encoding="utf-8-sig"))
    interface = plan.get("variables", {}).get("column_ethercat_interface", {}).get("value")
    if not interface:
        raise RuntimeError("发布计划缺少 column_ethercat_interface")
    required = (
        package / "runtime" / "python.exe",
        package / "runtime" / "packages" / "pysoem" / "pysoem.cp312-win_amd64.pyd",
        package / "scripts" / "chassis" / "ethercat_column_test.py",
        package / "scripts" / "chassis" / "wafflemaker_chassis_test.py",
        package / "tools" / "configure_ethercat_windows.py",
        package / "lifting_column_documents" / "VMMORE_drive_GSD600_EtherCAT_v1.5.xml",
        package / "docs" / "商服底盘_Windows便携版使用说明.md",
        *(package / name for name in CHASSIS_DOCUMENTS),
        package / "配置EtherCAT网卡.bat",
        package / "启动商服底盘检测.bat",
    )
    missing = [str(path.relative_to(package)) for path in required if not path.exists()]
    if missing:
        raise RuntimeError("发布包缺少文件：" + ", ".join(missing))
    leaked = [str(path.relative_to(package)) for base in ("logs", "reports")
              for path in (package / "data" / base).rglob("*") if path.is_file()]
    if leaked:
        raise RuntimeError("发布包包含现场日志或报告：" + ", ".join(leaked[:5]))
    print(f"验证通过：EtherCAT 接口={interface}，计划={PLAN_NAME}")


def build(output: Path) -> Path:
    if output.exists():
        raise RuntimeError(f"输出目录已存在，请换一个名称或先移走：{output}")
    if not RUNTIME_TEMPLATE.is_dir():
        raise RuntimeError(f"缺少 Windows 运行时模板：{RUNTIME_TEMPLATE}")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.mkdir()

    print(f"复制 Windows 运行时：{RUNTIME_TEMPLATE}")
    shutil.copytree(RUNTIME_TEMPLATE, output / "runtime", ignore=IGNORE)
    write_runtime_pth(output / "runtime")
    for name in ("app", "UI", "scripts", "assets", "config", "library", "docs", "tools"):
        print(f"复制 {name}/")
        copy_tree(ROOT / name, output / name)
    print("复制 lifting_column_documents/")
    copy_tree(ROOT / "lifting_column_documents", output / "lifting_column_documents")
    for name in CHASSIS_DOCUMENTS:
        print(f"复制 {name}")
        shutil.copy2(ROOT / name, output / name)

    shutil.copy2(ROOT / "main.py", output / "main.py")
    shutil.copy2(ROOT / "requirements.txt", output / "requirements.txt")
    shutil.copy2(ROOT / "GPchassis.md", output / "GPchassis.md")
    for name in ("配置EtherCAT网卡.bat", "启动商服底盘检测.bat"):
        shutil.copy2(ROOT / name, output / name)
    write_text(output / "EOL.bat", EOL_BAT, crlf=True)
    write_text(output / "使用说明.txt", README, crlf=True)

    plans = output / "data" / "plans"
    plans.mkdir(parents=True)
    for plan in sorted((ROOT / "data" / "plans").glob("*.plan")):
        shutil.copy2(plan, plans / plan.name)
    copy_tree(ROOT / "data" / "images", output / "data" / "images")
    for name in ("users.json", "settings.json", "variables.json"):
        source = ROOT / "data" / name
        if source.exists():
            shutil.copy2(source, output / "data" / name)
    for name in ("logs", "reports", "pending_uploads", "ext_packages"):
        (output / "data" / name).mkdir(parents=True, exist_ok=True)

    validate(output)
    print(f"发布目录：{output}")
    print(f"目录大小：{sum(p.stat().st_size for p in output.rglob('*') if p.is_file()) / 1024 / 1024:.1f} MiB")
    return output


def make_zip(package: Path) -> Path:
    archive = package.with_suffix(".zip")
    if archive.exists():
        raise RuntimeError(f"压缩包已存在：{archive}")
    print(f"生成压缩包：{archive}")
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(package.rglob("*")):
            if path.is_file():
                zf.write(path, Path(package.name) / path.relative_to(package))
    with zipfile.ZipFile(archive) as zf:
        bad = zf.testzip()
        if bad:
            raise RuntimeError(f"压缩包自检失败：{bad}")
    print(f"压缩包：{archive}（{archive.stat().st_size / 1024 / 1024:.1f} MiB）")
    return archive


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path,
                        default=DIST / f"EOL_Chassis_Windows_x64_{_datetime.date.today():%Y%m%d}")
    parser.add_argument("--no-zip", action="store_true")
    args = parser.parse_args(argv)
    try:
        package = build(args.output.resolve())
        if not args.no_zip:
            make_zip(package)
    except (RuntimeError, OSError, json.JSONDecodeError) as exc:
        print(f"打包失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
