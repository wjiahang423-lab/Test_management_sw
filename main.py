#!/usr/bin/env python3
import datetime
import faulthandler
import os
import signal
import sys
import threading
import traceback


def _reexec_in_project_venv():
    """Re-launch main.py with the project's .venv interpreter.

    Editors and shells often start this file with the system ``python3`` (for
    example via the ``#!/usr/bin/env python3`` shebang).  When the project has
    a ``.venv``, switch to it so the dependencies installed there are used.
    Frozen (PyInstaller) builds and machines without ``.venv`` are unaffected.
    """
    if getattr(sys, "frozen", False) or os.environ.get("_TMS_VENV_REEXEC"):
        return
    base_dir = os.path.dirname(os.path.abspath(__file__))
    venv_dir = os.path.join(base_dir, ".venv")
    venv_python = os.path.join(venv_dir, "bin", "python")
    if not os.access(venv_python, os.X_OK):
        return
    if os.path.realpath(sys.prefix) == os.path.realpath(venv_dir):
        return
    os.environ["_TMS_VENV_REEXEC"] = "1"
    os.execv(venv_python, [venv_python, os.path.abspath(__file__)] + sys.argv[1:])


_reexec_in_project_venv()


_SNAP_GTK_ENV_VARS = (
    "GSETTINGS_SCHEMA_DIR",
    "GTK_PATH",
    "GTK_EXE_PREFIX",
    "GTK_IM_MODULE_FILE",
    "GDK_PIXBUF_MODULE_FILE",
    "GDK_PIXBUF_MODULEDIR",
)


def _contains_snap_path(value):
    """Return True when a PATH-style environment value points into Snap."""
    return any("/snap/" in part for part in str(value).split(os.pathsep) if part)


def _sanitize_snap_gtk_environment():
    """Do not mix VS Code Snap's GTK/GSettings runtime with system PyQt5.

    VS Code distributed as a Snap injects variables such as
    GSETTINGS_SCHEMA_DIR and GTK_PATH into integrated terminals.  A native
    system Python/PyQt5 launched there can then load the Snap's newer GNOME
    schemas while using the system GTK 3.  GTK aborts with a fatal
    GLib-GIO-ERROR when the xsettings schema no longer exposes the legacy
    ``antialiasing`` key.  Removing only inherited Snap GUI paths keeps normal
    desktop launches unchanged.
    """
    snap_values = [os.environ.get(name, "") for name in _SNAP_GTK_ENV_VARS]
    snap_values.extend((os.environ.get("XDG_DATA_DIRS", ""),
                        os.environ.get("XDG_CONFIG_DIRS", "")))
    snap_values.append(os.environ.get("SNAP", ""))
    if not any(_contains_snap_path(value) for value in snap_values):
        return

    for name in _SNAP_GTK_ENV_VARS:
        value = os.environ.get(name, "")
        if _contains_snap_path(value):
            os.environ.pop(name, None)

    # VS Code records the desktop's original search paths.  Prefer those; if
    # unavailable, just strip Snap entries from the current values.
    for current, original in (
        ("XDG_DATA_DIRS", "XDG_DATA_DIRS_VSCODE_SNAP_ORIG"),
        ("XDG_CONFIG_DIRS", "XDG_CONFIG_DIRS_VSCODE_SNAP_ORIG"),
    ):
        original_value = os.environ.get(original, "")
        if original_value:
            os.environ[current] = original_value
            continue
        current_value = os.environ.get(current, "")
        if current_value:
            parts = [part for part in current_value.split(os.pathsep)
                     if part and not _contains_snap_path(part)]
            if parts:
                os.environ[current] = os.pathsep.join(parts)
            else:
                os.environ.pop(current, None)


# Must run before PyQt/GTK initializes its platform theme.
_sanitize_snap_gtk_environment()


def _setup_windows_qt_paths():
    """Windows 便携版：显式指定 Qt 插件/DLL 目录，避免找不到 windows 平台插件。"""
    if sys.platform != "win32":
        return
    try:
        import importlib.util
        spec = importlib.util.find_spec("PyQt5")
        if not spec or not spec.submodule_search_locations:
            return
        qt5 = os.path.join(list(spec.submodule_search_locations)[0], "Qt5")
        bin_dir = os.path.join(qt5, "bin")
        plugins = os.path.join(qt5, "plugins")
        if os.path.isdir(bin_dir):
            os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")
            try:
                os.add_dll_directory(bin_dir)
            except (AttributeError, OSError):
                pass
        if os.path.isdir(plugins):
            os.environ.setdefault("QT_PLUGIN_PATH", plugins)
            os.environ.setdefault("QT_QPA_PLATFORM_PLUGIN_PATH",
                                  os.path.join(plugins, "platforms"))
    except Exception as exc:
        sys.stderr.write("设置 Qt 路径失败：{}\n".format(exc))


_setup_windows_qt_paths()

from PyQt5.QtCore import qInstallMessageHandler
from PyQt5.QtWidgets import QApplication, QMessageBox

from app.core import paths as _paths
from app.main_flow import bootstrap
from app.core import syslog

# 无论从何处启动（桌面图标/systemd 等），统一以程序目录为工作目录，
# 使计划里相对路径的脚本、以及 ZLG 驱动的相对库路径都能正确解析。
try:
    os.chdir(_paths.BASE_DIR)
except Exception:
    pass

CRASH_MARKER = os.path.join(_paths.LOGS_DIR, ".prev_crash")


def _qt_message_handler(mode, context, message):
    """Route Qt warnings (e.g. from the C++ runtime) into the system log."""
    try:
        # 同时输出到控制台：Windows 下双击 bat 启动时，平台插件加载失败等
        # 致命错误只写日志会表现为“无窗口直接退出”，无法定位。
        text = str(message)
        if sys.stderr is not None and (int(mode) >= 2 or "plugin" in text.lower()):
            sys.stderr.write("[Qt] {}\n".format(text))
            sys.stderr.flush()
    except Exception:
        pass
    try:
        if "unexpected" in str(message).lower() or "error" in str(message).lower() \
                or "invalid" in str(message).lower() or "assert" in str(message).lower():
            syslog.error("[Qt] {}".format(message))
        else:
            syslog.warn("[Qt] {}".format(message))
    except Exception:
        pass


def _write_crash_marker():
    """Write a marker so an abnormal exit is visible on next startup."""
    try:
        os.makedirs(_paths.LOGS_DIR, exist_ok=True)
        with open(CRASH_MARKER, "w", encoding="utf-8") as f:
            f.write(datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    except Exception:
        pass


def _clear_crash_marker():
    try:
        os.remove(CRASH_MARKER)
    except Exception:
        pass


def _read_crash_marker():
    try:
        with open(CRASH_MARKER, "r", encoding="utf-8") as f:
            text = f.read().strip()
            f.close()
        if text:
            os.remove(CRASH_MARKER)
        return text
    except Exception:
        return ""


def _install_fault_handlers():
    """Native crashes (SIGSEGV/abort/...) still dump the Python stack to a file."""
    try:
        
        os.makedirs(_paths.LOGS_DIR, exist_ok=True)
        path = os.path.join(_paths.LOGS_DIR,
                            "crash_{}.txt".format(datetime.datetime.now().strftime("%Y%m%d_%H%M%S")))
        f = open(path, "w", encoding="utf-8")
        if hasattr(faulthandler, "register"):
            for name in ("SIGSEGV", "SIGABRT", "SIGBUS", "SIGILL", "SIGFPE"):
                sig = getattr(signal, name, None)
                if sig is not None:
                    faulthandler.register(sig, file=f)
        else:
            # Windows 没有 faulthandler.register，用 enable 捕获原生崩溃
            faulthandler.enable(file=f)
    except Exception:
        pass


def _install_hooks():
    """Install global error handlers so a bug never flashes the app to exit."""
    def _excepthook(exc_type, exc_value, exc_tb):
        syslog.log_exception_hook(exc_type, exc_value, exc_tb)
        try:
            if sys.stderr is not None:
                traceback.print_exception(exc_type, exc_value, exc_tb)
        except Exception:
            pass

    sys.excepthook = _excepthook

    def _thread_hook(args):
        try:
            syslog.exception(
                "线程异常（{}）".format(args.thread.name if args.thread else "?"),
                (args.exc_type, args.exc_value, args.exc_traceback))
        except Exception:
            pass

    try:
        threading.excepthook = _thread_hook
    except AttributeError:
        pass
    try:
        qInstallMessageHandler(_qt_message_handler)
    except Exception:
        pass


def main():
    _install_hooks()
    _install_fault_handlers()
    app = QApplication(sys.argv)
    app.setApplicationName("TestManagement")
    app.setStyle("Fusion")
    # 正常退出(QMessageBox 确认后)清除标记；任何崩溃/异常退出都会留下标记，
    # 下次启动时弹窗告知“上次运行异常退出”，绝不静默闪退。
    prev_crash = _read_crash_marker()
    _write_crash_marker()
    app.aboutToQuit.connect(_clear_crash_marker)
    try:
        win = bootstrap(app)
    except Exception as e:
        syslog.exception("启动失败")
        try:
            traceback.print_exc()
        except Exception:
            pass
        _clear_crash_marker()
        QMessageBox.critical(None, "错误", "程序启动失败：{}\n\n详情请查看 data/logs/ 下的系统日志".format(e))
        sys.exit(1)
    if win is None:
        sys.exit(0)
    win.show()
    if prev_crash:
        QMessageBox.warning(
            win, "上次运行异常退出",
            "检测到上次程序非正常退出（时间：{}）。\n\n"
            "请检查 data/logs/ 目录下的系统日志与 crash_*.txt 文件，确认原因后再继续使用。".format(prev_crash))
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
