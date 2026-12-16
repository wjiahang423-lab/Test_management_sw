"""
SN扫描脚本 - 前置步骤

用于在每次测试开始前扫描SN码。
扫描到SN码后返回，继续执行后续测试步骤。
包含PyQt小页面等待用户输入SN码。
功能：原生窗口图标设置为白底蓝字EOL（代码生成，无需图片）
"""

import sys
from PyQt5.QtCore import Qt, pyqtSignal, pyqtSlot, QObject, QMetaObject, QThread, QTimer
from PyQt5.QtGui import QIcon, QPixmap, QPainter, QFont, QColor
from PyQt5.QtWidgets import (
    QApplication, QDialog, QVBoxLayout, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QSpacerItem, QSizePolicy,
    QMenuBar, QMenu, QAction          # QAction 在此处导入
)


def _normalize_rule(start_letter="", sn_length=0, max_length=0):
    """规范化 SN 校验规则：起始字母、精确长度、最大长度。"""
    start_letter = str(start_letter or "").strip()
    sn_length = max(0, _toint(sn_length, 0))
    max_length = max(0, _toint(max_length, 0))
    return start_letter, sn_length, max_length


def _validate_sn(sn, start_letter="", sn_length=0, max_length=0):
    """按规则校验 SN，返回 (是否通过, 错误信息)。"""
    sn = str(sn or "").strip()
    if not sn:
        return False, "未输入SN码"
    if start_letter:
        if not sn.upper().startswith(start_letter.upper()):
            return False, "SN码必须以“{}”开头（当前: {}）".format(start_letter, sn)
    if sn_length > 0 and len(sn) != sn_length:
        return False, "SN码长度必须为 {} 位（当前 {} 位）".format(sn_length, len(sn))
    if max_length > 0 and len(sn) > max_length:
        return False, "SN码长度不能超过 {} 位（当前 {} 位）".format(max_length, len(sn))
    return True, ""


class _SNRunner(QObject):
    """在 GUI 线程创建并运行 SN 输入对话框（跨线程安全桥接）。"""

    def __init__(self, prompt, auto_confirm=False, close_timeout_s=0,
                 start_letter="", sn_length=0, max_length=0):
        super().__init__()
        self.prompt = prompt
        self.auto_confirm = auto_confirm
        self.close_timeout_s = close_timeout_s
        self.start_letter = start_letter
        self.sn_length = sn_length
        self.max_length = max_length
        self.sn = ""
        self.accepted = False

    @pyqtSlot()
    def run(self):
        dlg = SNInputDialog(prompt=self.prompt, auto_confirm=self.auto_confirm,
                            close_timeout_s=self.close_timeout_s,
                            start_letter=self.start_letter,
                            sn_length=self.sn_length,
                            max_length=self.max_length)
        self.accepted = False
        if dlg.exec_() == QDialog.Accepted:
            self.sn = dlg.get_sn()
            self.accepted = True


def create_eol_icon() -> QIcon:
    """生成白底蓝字 EOL 图标，用于窗口标题栏图标"""
    size = 64
    pix = QPixmap(size, size)
    pix.fill(QColor("white"))

    painter = QPainter(pix)
    font = QFont()
    font.setPointSize(26)
    font.setBold(True)
    painter.setFont(font)
    painter.setPen(QColor("#0055cc"))
    painter.drawText(pix.rect(), Qt.AlignCenter, "EOL")
    painter.end()
    return QIcon(pix)


class SNInputDialog(QDialog):
    """SN码输入对话框"""

    sn_received = pyqtSignal(str)
    abort_requested = pyqtSignal()

    def __init__(self, parent=None, prompt="请扫描或输入SN码:", auto_confirm=False,
                 close_timeout_s=0, start_letter="", sn_length=0, max_length=0):
        super().__init__(parent)
        self.setWindowTitle("SN码扫描")
        self.setFixedSize(820, 580)          # 高度略增以容纳菜单栏
        self.setWindowIcon(create_eol_icon())

        self._sn = ""
        self._aborted = False
        self._auto_confirm = auto_confirm
        self._close_timeout_s = max(0, int(close_timeout_s or 0))
        self._left_s = self._close_timeout_s
        self._start_letter, self._sn_length, self._max_length = _normalize_rule(
            start_letter, sn_length, max_length)
        self._build_ui(prompt)

    def set_max_windowsize(self, size):
        self.setFixedSize(size)

    def _build_ui(self, prompt: str) -> None:
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(25, 10, 25, 20)
        main_layout.setSpacing(12)

        # ----- 菜单栏（新增） -----
        menu_bar = QMenuBar(self)
        menu_bar.setStyleSheet("QMenuBar { background-color: transparent; }")
        menu = menu_bar.addMenu("操作")
        abort_action = QAction("中止测试", self)
        abort_action.triggered.connect(self._on_abort)
        menu.addAction(abort_action)
        main_layout.addWidget(menu_bar)

        # 上方弹性占位
        main_layout.addSpacerItem(QSpacerItem(20, 20, QSizePolicy.Minimum, QSizePolicy.Expanding))

        prompt_label = QLabel(prompt)
        prompt_label.setStyleSheet("font-size: 15px; font-weight: bold;")
        main_layout.addWidget(prompt_label)

        rule_hint = self._rule_hint()
        if rule_hint:
            hint_label = QLabel(rule_hint)
            hint_label.setStyleSheet("color: #555555; font-size: 13px;")
            main_layout.addWidget(hint_label)

        self._sn_input = QLineEdit()
        self._sn_input.setPlaceholderText("请扫描SN码或手动输入后按回车...")
        self._sn_input.setStyleSheet("font-size: 28px; padding: 12px;")
        self._sn_input.setFixedHeight(80)
        self._sn_input.setStyleSheet("font-size: 14px; padding: 6px;")
        main_layout.addWidget(self._sn_input)

        # 扫码状态 / 倒计时提示
        self._status_label = QLabel("")
        self._status_label.setStyleSheet("color: #C0392B; font-size: 13px;")
        main_layout.addWidget(self._status_label)

        # 自动确认：扫码内容输入完成后自动点击“确认”（相当于按页面确认按钮）
        if self._auto_confirm:
            self._auto_timer = QTimer(self)
            self._auto_timer.setSingleShot(True)
            self._auto_timer.timeout.connect(self._on_submit)
            self._sn_input.textChanged.connect(self._schedule_auto)

        # 超时自动关闭：扫码等待超过 xx 秒仍未读到，则自动关闭按“取消”处理
        if self._close_timeout_s > 0:
            self._countdown = QTimer(self)
            self._countdown.timeout.connect(self._tick)
            self._countdown.start(1000)
            self._update_countdown_label()

        # 中间弹性间距
        main_layout.addSpacerItem(QSpacerItem(20, 30, QSizePolicy.Minimum, QSizePolicy.Expanding))

        # 按钮布局：仅确认按钮居中
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        self._btn_submit = QPushButton("确认")
        self._btn_submit.setFixedSize(130, 48)
        self._btn_submit.setStyleSheet("font-size:14px;")
        self._btn_submit.clicked.connect(self._on_submit)
        self._btn_submit.setDefault(True)          # 设为默认按钮，回车触发
        btn_row.addWidget(self._btn_submit)

        btn_row.addStretch(1)
        main_layout.addLayout(btn_row)

        # 下方少量占位
        main_layout.addSpacerItem(QSpacerItem(20, 10, QSizePolicy.Minimum, QSizePolicy.Minimum))

        # 初始焦点置于输入框，方便直接扫描
        self._sn_input.setFocus()

    def _rule_hint(self) -> str:
        parts = []
        if self._start_letter:
            parts.append("以“{}”开头".format(self._start_letter))
        if self._sn_length > 0:
            parts.append("长度为 {} 位".format(self._sn_length))
        elif self._max_length > 0:
            parts.append("长度不超过 {} 位".format(self._max_length))
        return "规则：" + "，".join(parts) if parts else ""

    def _on_submit(self) -> None:
        """提交SN码，并按规则校验"""
        sn = self._sn_input.text().strip()
        ok, msg = _validate_sn(sn, self._start_letter, self._sn_length, self._max_length)
        if not ok:
            self._status_label.setText(msg)
            return
        self._sn = sn
        self.sn_received.emit(sn)
        self.accept()

    def _schedule_auto(self) -> None:
        """扫码枪把条码敲入输入框后，文字停止变化约0.4秒即自动点“确认”。"""
        if not self._sn_input.text().strip():
            return
        try:
            self._auto_timer.start(400)
        except Exception:
            pass

    def _tick(self) -> None:
        self._left_s -= 1
        self._update_countdown_label()
        if self._left_s <= 0:
            try:
                self._countdown.stop()
            except Exception:
                pass
            self._status_label.setText("扫码等待超时")
            self.reject()

    def _update_countdown_label(self) -> None:
        if self._close_timeout_s > 0:
            self._status_label.setText("等待扫码：剩余 {} 秒（扫码成功后自动确认）".format(max(self._left_s, 0)))

    def _on_abort(self) -> None:
        """中止测试"""
        self._aborted = True
        self.abort_requested.emit()
        self.reject()

    def was_aborted(self) -> bool:
        return self._aborted

    def get_sn(self) -> str:
        return self._sn

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape:
            self._sn_input.clear()
        else:
            super().keyPressEvent(event)


class SNScanner:
    """SN扫描器，等待用户输入SN码"""

    def __init__(self):
        self._dialog = None
        self._app = None

    def get_sn_sync(self, prompt="请扫描或输入SN码:", auto_confirm=False, close_timeout_s=0,
                    start_letter="", sn_length=0, max_length=0) -> str:
        app = QApplication.instance()
        if app is None:
            app = QApplication(sys.argv)
            self._app = app

        main_thread = app.thread()
        if QThread.currentThread() is main_thread:
            # 已在 GUI 线程：直接显示对话框
            dialog = SNInputDialog(prompt=prompt, auto_confirm=auto_confirm,
                                   close_timeout_s=close_timeout_s,
                                   start_letter=start_letter,
                                   sn_length=sn_length,
                                   max_length=max_length)
            self._dialog = dialog
            if dialog.exec_() == QDialog.Accepted:
                return dialog.get_sn()
            return ""

        # 引擎工作线程：把对话框委托到 GUI 线程执行（避免跨线程创建 Qt 窗口导致崩溃）
        runner = _SNRunner(prompt, auto_confirm=auto_confirm,
                           close_timeout_s=close_timeout_s,
                           start_letter=start_letter,
                           sn_length=sn_length,
                           max_length=max_length)
        runner.moveToThread(main_thread)
        QMetaObject.invokeMethod(runner, "run", Qt.BlockingQueuedConnection)
        self._dialog = runner
        return runner.sn if runner.accepted else ""

    def set_max_windowsize(self, size):
        if self._dialog:
            self._dialog.set_max_windowsize(size)


_scanner = SNScanner()


def _toint(value, default=0):
    try:
        return int(float(str(value)))
    except Exception:
        return default


def scan_sn(params: dict = None, **kwargs) -> dict:

    p = dict(params or {})
    p.update(kwargs)
    _scanner = SNScanner()
    _scanner.set_max_windowsize((800, 600))  # 设置SN扫描对话框的最大尺寸

    prompt = p.get("prompt", "请扫描或输入SN码:")

    # 软件触发参数：soft_trigger=True 时先发 SCNTRG1 让扫码枪自动出光扫描
    soft_trigger = str(p.get("soft_trigger", "false")).lower() in ("true", "1", "yes", "on")
    # 扫码成功自动点“确认”，对话框自动关闭
    auto_confirm = str(p.get("auto_confirm", "true" if soft_trigger else "false")).lower() \
        in ("true", "1", "yes", "on")
    # 扫码等待超时秒数（0 = 不限时，等用户操作）
    close_timeout_s = _toint(p.get("scan_timeout_s", 0), 0)

    # SN 规则：起始字母 / 精确长度 / 最大长度
    start_letter, sn_length, max_length = _normalize_rule(
        p.get("start_letter", ""),
        p.get("sn_length", p.get("length", 0)),
        p.get("max_length", 0),
    )

    if soft_trigger:
        try:
            import nls_trigger
            ok, msg = nls_trigger.fire()
            if not ok:
                return {"sn": "", "success": False, "message": "软件触发扫码失败: {}".format(msg)}
            print("[SN扫描] 已软件触发扫码枪（SCNTRG1），等待扫码...", flush=True)
        except Exception as e:
            return {"sn": "", "success": False, "message": "软件触发扫码异常: {}".format(e)}

    print(f"\n{'='*50}")
    print(f"[SN扫描] {prompt}")
    print(f"{'='*50}")

    show_dialog = p.get("_show_sn_dialog")
    if show_dialog is not None:
        try:
            sn = show_dialog(prompt)
        except Exception as e:
            return {"sn": "", "success": False, "message": f"SN扫描出错: {str(e)}"}
    else:
        try:
            sn = _scanner.get_sn_sync(prompt, auto_confirm=auto_confirm,
                                      close_timeout_s=close_timeout_s,
                                      start_letter=start_letter,
                                      sn_length=sn_length,
                                      max_length=max_length)
            # 设置sn到面板
            set_sn_to_Panel(sn)
        except Exception as e:
            return {"sn": "", "success": False, "message": f"SN扫描出错: {str(e)}"}

    if not sn:
        return {"sn": "", "success": False, "message": "未输入SN码"}

    ok, msg = _validate_sn(sn, start_letter, sn_length, max_length)
    if not ok:
        print(f"[SN扫描] 规则校验失败: {msg}")
        return {"sn": "", "success": False, "message": msg}

    print(f"[SN扫描] 扫描成功: {sn}")
    return {"sn": sn, "success": True, "message": f"SN码: {sn}"}


def scan_sn_for_loop(params: dict = None) -> dict:
    return scan_sn(params)

# 状态栏显示的内容
def report_robot_status(temperature=25.5, current=1.2, voltage=12.3, battery=87):
    set_robot_temperature(temperature)
    set_robot_current(current)
    set_robot_voltage(voltage)
    set_robot_battery(battery)
    return {"ok": True}

def scan(params: dict = None, start_letter: str = "", sn_length: int = 0,
         max_length: int = 0, **kwargs) -> dict:
    """带规则的 SN 扫描。

    示例：
        scan(start_letter="A", sn_length=12)      # 必须以 A 开头且正好 12 位
        scan(start_letter="A", max_length=20)     # 必须以 A 开头且不超过 20 位
        scan({"start_letter": "B", "sn_length": 10})
    """
    p = dict(params or {})
    p.update(kwargs)
    if start_letter:
        p["start_letter"] = start_letter
    if sn_length:
        p["sn_length"] = sn_length
    if max_length:
        p["max_length"] = max_length
    return scan_sn(p)


scan_loop = scan_sn_for_loop


# 增加测试查重 和跳站查询 ，查询原理 将SN扫描之后交给后端，后端来判断是否重复，是否跳站，返回结果给前端，前端根据结果来决定是否继续测试
database_url = "http://backend.example.com/check_sn"  # 后端API地址

def check_sn_in_database(sn):
    # 这里应该调用后端API来检查SN是否在数据库中
    import requests
    try:
        response = requests.post(database_url, json={"sn": sn})
        if response.status_code == 200:
            data = response.json()
            return data.get("exists", False), data.get("message", "")
        else:
            return False, "后端服务错误"
    except Exception as e:  

        return False, f"请求后端服务失败: {str(e)}"

if __name__ == "__main__":
    app = QApplication(sys.argv)
    result = scan_sn()
    print(f"结果: {result}")