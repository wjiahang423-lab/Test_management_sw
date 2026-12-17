import time

from PyQt5.QtCore import QEvent, QPointF, QRect, Qt, QTimer, QUrl
from PyQt5.QtGui import QColor, QImage, QPainter, QPen, QPolygonF
from PyQt5.QtWidgets import (QDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                             QSizePolicy, QSpinBox, QVBoxLayout, QWidget)

try:
    from PyQt5.QtWebEngineCore import QWebEngineUrlRequestInterceptor
    from PyQt5.QtWebEngineWidgets import QWebEnginePage, QWebEngineProfile, QWebEngineView
except ImportError:
    QWebEngineView = None
else:
    class _ReadOnlyPreview(QWebEngineUrlRequestInterceptor):
        def interceptRequest(self, request):
            if request.requestMethod() not in (b"GET", b"HEAD"):
                request.block(True)

try:
    from app.core.settings_manager import settings_manager
except Exception:
    settings_manager = None

POP_DEFAULT_WIDTH = 840
POP_DEFAULT_HEIGHT = 440
POP_DEFAULT_FONT = 30
POP_DEFAULT_BG = "#b8c0c4"
_DEFAULT_COLUMN_RPM = 20

# Interactive Wafflemaker pages are reused between popups so their device
# selection, manual-mode controls, scroll position and JavaScript state survive
# closing the dialog. Read-only previews deliberately do not use this cache.
_INTERACTIVE_PREVIEW_CACHE = {}

# Wafflemaker is a single-page workbench. Opening the root URL always starts on
# the home page, so interactive test popups activate its existing device-control
# view after the page has loaded. The control page contains the manual-mode and
# joystick controls; no separate URL route is available.
_WAFFLEMAKER_CONTROL_SCRIPT = r"""
(() => {
  const button = document.getElementById("nav-control") ||
    Array.from(document.querySelectorAll("button, a"))
      .find((item) => item.textContent.trim() === "设备控制");
  if (!button) return -1;
  if (button.getAttribute("aria-current") !== "page") button.click();
  const page = document.getElementById("page-control");
  return page && !page.hidden ? 1 : 0;
})()
"""


def _pop_setting(name, default):
    value = getattr(settings_manager, name, default) if settings_manager is not None else default
    return value if value not in (None, "") else default


class _PointCloudPlot(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.points = ()
        self.setMinimumHeight(260)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#101820"))
        center_x, center_y = self.width() / 2, self.height() / 2
        margin = 30
        painter.setPen(QColor("#8094a5"))
        painter.drawLine(QPointF(margin, center_y), QPointF(self.width() - margin, center_y))
        painter.drawLine(QPointF(center_x, margin), QPointF(center_x, self.height() - margin))
        painter.drawText(QPointF(self.width() - 44, center_y - 6), "X (m)")
        painter.drawText(QPointF(center_x + 6, margin), "Y (m)")
        if self.points:
            extent = max(1.0, max(max(abs(x), abs(y)) for x, y in self.points))
            radius = min(center_x, center_y) - margin
            positions = QPolygonF([QPointF(center_x + (x / extent) * radius,
                                           center_y - (y / extent) * radius)
                                   for x, y in self.points])
            painter.setPen(QPen(QColor("#71e3ea"), 2))
            painter.drawPoints(positions)
            painter.setPen(QColor("#b5c9d7"))
            painter.drawText(QPointF(12, self.height() - 12), f"显示范围 ±{extent:.1f} m")
        painter.end()


class _CameraImage(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.frame = None
        self.image = QImage()
        self.setMinimumSize(220, 150)

    def set_frame(self, frame):
        if self.frame is frame:
            return
        self.frame = frame
        if frame is None:
            self.image = QImage()
        else:
            _, _, width, height, data = frame
            self.image = QImage(data, width, height, width * 3, QImage.Format_RGB888).copy()
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#101820"))
        if not self.image.isNull():
            size = self.image.size().scaled(self.size(), Qt.KeepAspectRatio)
            target = QRect((self.width() - size.width()) // 2, (self.height() - size.height()) // 2,
                           size.width(), size.height())
            painter.drawImage(target, self.image)
        else:
            painter.setPen(QColor("#b5c9d7"))
            painter.drawText(self.rect(), Qt.AlignCenter, "暂无实时画面")
        painter.end()


class PopDialog(QDialog):
    """Runtime human-interaction dialog with two buttons returning True/False."""

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self._preview = None
        self._preview_profile = None
        self._preview_interceptor = None
        self._preview_cache_key = None
        self._preview_signals = ()
        self._preview_timer = None
        self._column_session = None
        self._column_hold = None
        self._column_accept = False
        self._column_panel = False
        self._password_edit = None
        self._password_callback = config.get("password_callback")
        self.setWindowTitle(str(config.get("title", "提示")))
        self.setModal(True)

        width = int(_pop_setting("pop_width", POP_DEFAULT_WIDTH))
        height = int(_pop_setting("pop_height", POP_DEFAULT_HEIGHT))
        font_px = int(_pop_setting("pop_font_size", POP_DEFAULT_FONT))
        bg_color = str(_pop_setting("pop_bg_color", POP_DEFAULT_BG))
        btn_font_px = max(12, int(round(font_px * 28 / 30.0)))

        self.setMinimumSize(width, height)
        self.resize(width, height)
        self.setStyleSheet(
            "QDialog {{ background-color: {0}; }}".format(bg_color))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(max(12, font_px // 2))

        title_text = str(config.get("title", "")).strip()
        if title_text:
            title = QLabel(title_text)
            title.setAlignment(Qt.AlignCenter)
            title.setStyleSheet(
                "font-size: {}px; font-weight: bold; color: #000000;"
                "background: transparent;".format(font_px + 4))
            layout.addWidget(title)

        preview_url = config.get("preview_url")
        interactive_preview = bool(preview_url and config.get("allow_web_interaction"))
        point_cloud_snapshot = config.get("point_cloud_snapshot")
        camera_snapshot = config.get("camera_snapshot")
        column_snapshot = config.get("column_snapshot")
        has_preview = bool(preview_url or point_cloud_snapshot or camera_snapshot or column_snapshot)
        content_text = str(config.get("content", ""))
        content = QLabel(content_text)
        self._content_label = content
        if interactive_preview:
            # Device-control pages need almost all of the dialog height. Keep
            # their prompt on one line and let long content remain available
            # as a tooltip instead of wrapping over the embedded controls.
            content.setText(" ".join(line.strip() for line in content_text.splitlines() if line.strip()))
            content.setToolTip(content_text)
            content.setWordWrap(False)
            content.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        else:
            content.setWordWrap(True)
        content.setAlignment(Qt.AlignCenter)
        content.setTextInteractionFlags(Qt.TextSelectableByMouse)
        if interactive_preview:
            content.setStyleSheet(
                "font-size: {}px; font-weight: bold; color: #000000;"
                "padding: 2px 8px; background: transparent;".format(min(font_px, 17)))
        else:
            content.setStyleSheet(
                "font-size: {}px; font-weight: bold; color: #000000;"
                "padding: 12px; background: transparent;".format(min(font_px, 19) if has_preview else font_px))
        layout.addWidget(content, 0 if has_preview else 1)
        if self._password_callback is not None:
            self._password_edit = QLineEdit(self)
            self._password_edit.setEchoMode(QLineEdit.Password)
            self._password_edit.setPlaceholderText("请输入密码")
            self._password_edit.returnPressed.connect(self._on_true)
            layout.addWidget(self._password_edit)

        btn_true_text = str(config.get("btn_true", "确认"))
        btn_false_text = str(config.get("btn_false", "取消"))

        btn_layout = QHBoxLayout()
        btn_layout.addStretch(1)
        self.btn_true = QPushButton(btn_true_text)
        self.btn_true.setMinimumHeight(max(44, int(round(btn_font_px * 2.2))))
        self.btn_true.setStyleSheet(
            "background:#1e8449;color:white;font-weight:bold;"
            "padding:12px 44px;border:none;border-radius:8px;"
            "font-size:{}px;".format(btn_font_px))
        self.btn_false = QPushButton(btn_false_text)
        self.btn_false.setMinimumHeight(max(44, int(round(btn_font_px * 2.2))))
        self.btn_false.setStyleSheet(
            "background:#5d6d7e;color:white;font-weight:bold;"
            "padding:12px 44px;border:none;border-radius:8px;"
            "font-size:{}px;".format(btn_font_px))
        btn_layout.addWidget(self.btn_true)
        btn_layout.addSpacing(max(16, font_px))
        btn_layout.addWidget(self.btn_false)
        btn_layout.addStretch(1)
        if column_snapshot:
            self._setup_column(layout, column_snapshot)
        elif point_cloud_snapshot:
            self._setup_point_cloud(layout, point_cloud_snapshot)
        elif camera_snapshot:
            self._setup_camera(layout, camera_snapshot)
        elif preview_url:
            self._setup_preview(layout, preview_url, bool(config.get("allow_web_interaction")))
        is_stopped = config.get("stop_requested")
        if is_stopped is not None:
            self._stop_timer = QTimer(self)
            self._stop_timer.timeout.connect(lambda: self.reject() if is_stopped() else None)
            self._stop_timer.start(100)
        layout.addLayout(btn_layout)

        self.btn_true.clicked.connect(self._on_true)
        self.btn_false.clicked.connect(self._on_false)
        if self._password_edit is not None:
            self.btn_true.setEnabled(False)
            self._password_edit.textChanged.connect(lambda text: self.btn_true.setEnabled(bool(text)))
            self._password_edit.setFocus()

    def _start_preview_timer(self, refresh):
        self._preview_timer = QTimer(self)
        self._preview_timer.timeout.connect(refresh)
        refresh()
        self._preview_timer.start(100)

    def _setup_column(self, layout, snapshot):
        self._column_panel = True
        self.resize(max(self.width(), 840), max(self.height(), 490))
        connection = QLabel("正在读取 EtherCAT 网口…", self)
        feedback = QLabel(self)
        for label in (connection, feedback):
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            layout.addWidget(label)

        controls = QHBoxLayout()
        connect = QPushButton("连接驱动器", self)
        enable = QPushButton("伺服使能", self)
        speed = QSpinBox(self)
        speed.setButtonSymbols(QSpinBox.UpDownArrows)
        speed.setMinimumWidth(130)
        speed.setKeyboardTracking(False)
        speed.setSuffix(" rpm")
        up = QPushButton("按住上升", self)
        down = QPushButton("按住下降", self)
        stop = QPushButton("停止", self)
        controls.addWidget(connect)
        controls.addWidget(enable)
        controls.addWidget(QLabel("目标转速", self))
        controls.addWidget(speed)
        layout.addLayout(controls)

        motion_controls = QHBoxLayout()
        for button in (up, down, stop):
            motion_controls.addWidget(button)
        layout.addLayout(motion_controls)
        for button in (connect, enable, up, down, stop, self.btn_true, self.btn_false):
            button.setAutoDefault(False)
            style = button.styleSheet()
            button.setStyleSheet(
                (f"QPushButton {{ {style} }} " if style else "")
                + "QPushButton:disabled { background-color: #d9dee0; color: #5c656a; }"
            )
        for button, direction in ((up, "上升"), (down, "下降")):
            button.setToolTip(
                f"按住期间持续{direction}点动；松开按钮、窗口失焦或保持信号中断超过 250 ms 时停止。"
            )

        def connect_drive():
            if self._column_session is not None:
                connect.setEnabled(False)
                self._column_session.connect()

        def toggle_servo():
            session = self._column_session
            if session is None:
                return
            state = session.snapshot()
            if state["enabling"] or state["enabled"]:
                self._stop_column_motion()
                session.disable_servo()
            else:
                session.enable_servo()

        def start(direction, button):
            speed.interpretText()
            if self._column_session is not None and self._column_session.jog_rpm(direction, speed.value()):
                self._column_hold = button
                self._column_accept = False
                self.btn_true.setEnabled(False)

        connect.clicked.connect(connect_drive)
        enable.clicked.connect(toggle_servo)
        up.pressed.connect(lambda: start("up", up))
        down.pressed.connect(lambda: start("down", down))
        up.released.connect(self._stop_column_motion)
        down.released.connect(self._stop_column_motion)
        stop.clicked.connect(self._stop_column_motion)

        def refresh():
            current = snapshot()
            if current is not None and self._column_session is None:
                self._column_session = current[1]
                limit = self._column_session.max_speed_rpm
                speed.setRange(0, limit)
                speed.setValue(min(_DEFAULT_COLUMN_RPM, limit) if limit else 0)
                speed.setToolTip(
                    f"可输入 0～{limit} rpm；输入 0 时不启动点动。"
                    f"程序会按 {self._column_session.raw_speed_per_rpm:g} 原始值/rpm 自动换算为 0x60FF。"
                )
            session = self._column_session
            state = session.snapshot() if session else {}
            drive = state.get("feedback")
            configuration_error = session.configuration_error if session else ""
            bench_test = session is not None and session.bench_test
            if self._column_hold is not None:
                if self._column_hold.isDown() and self.isActiveWindow():
                    # Keep renewing while the button is held; transient feedback gaps
                    # must not cancel the request. The backend watchdog remains active.
                    if session is not None:
                        session.renew()
                else:
                    self._stop_column_motion()
            enabled = state.get("enabled", False)
            enabling = state.get("enabling", False)
            enable_block_reason = state.get("enable_block_reason", "") if not (enabled or enabling) else ""
            connect.setEnabled(state.get("can_connect", False))
            enable_text = "空载试转使能" if bench_test else "伺服使能"
            enable.setText("取消使能" if enabling else "解除使能" if enabled else enable_text)
            enable.setEnabled(enabled or enabling or state.get("can_enable", False))
            if session:
                connect.setToolTip("仅检查通信" if configuration_error else "连接 EtherCAT 并读取 PDO")
                enable.setToolTip(configuration_error or enable_block_reason)
                bench_notice = "\n拆机空载试转 · 上下限位未接线 · 仅验证电机正反转" if bench_test else ""
                connection.setText(f"网口 {session.interface} · {state['message']}{bench_notice}")
            busy = self._column_hold is not None or state.get("moving_request")
            if drive:
                upper = "未接线" if bench_test else "触发" if drive["upper"] else "未触发"
                lower = "未接线" if bench_test else "触发" if drive["lower"] else "未触发"
                limit_state = ("上下限位同时触发" if drive["upper"] and drive["lower"]
                               else f"上限位 {upper} · 下限位 {lower}")
                stationary = state.get("stationary", False)
                deadband = state.get("velocity_deadband", 0)
                jitter = state.get("standstill_jitter_counts", 0)
                if enabling:
                    servo = "使能中"
                elif drive["status"] & 4:
                    servo = "已使能" if enabled else "退出使能中"
                else:
                    servo = "待使能"
                motion = "静止" if stationary else "未确认静止"
                stable_s = state["position_stable_required"]
                if jitter:
                    stationary_rule = f"静止要求零目标速度，位置跨度 ≤ {jitter} 个计数，持续至少 {stable_s:g} 秒。"
                    window = state["position_window"]
                    if window is not None:
                        stationary_rule += (f"\n当前零目标位置 {window['min']}～{window['max']} · 跨度 {window['span']} 个计数"
                                            f" · 连续采样 {int(window['duration'] * 1000)} ms")
                    reset_reason = state["position_window_reset"]
                    if not stationary and reset_reason:
                        stationary_rule += f"\n最近一次重计：{reset_reason}"
                else:
                    stationary_rule = (f"静止判定：0x6064 位置连续稳定 {stable_s:g} 秒，"
                                       f"或 0x606C 实际速度进入死区 ±{deadband}。")
                if state.get("velocity_feedback_stuck"):
                    stationary_rule += "\n0x606C 非零，0x6064 位置窗口稳定。"
                if drive["halt"]:
                    halt_feedback = "驱动已报告零速" if drive["status"] & 0x0400 else "等待驱动报告零速"
                    stationary_rule += f"\nHalt 已下发 · {halt_feedback}（状态字 bit 10）"
                if drive.get("fatal_error"):
                    warning = " · 驱动故障"
                elif drive.get("error_warning"):
                    warning = " · 限位警告，仅限制对应方向"
                elif drive["status"] & 0x0080:
                    warning = " · 驱动警告"
                else:
                    warning = ""
                enable_warning = f"\n使能受阻：{enable_block_reason}" if enable_block_reason else ""
                jog_stop_reason = state.get("jog_stop_reason", "")
                jog_stop = f"\n点动终止原因：{jog_stop_reason}" if jog_stop_reason else ""
                target_rpm = session.raw_to_rpm(drive["target_velocity"])
                feedback.setText(f"伺服{servo} · 0x60FF 目标速度 {drive['target_velocity']}"
                                 f"（约 {target_rpm:.1f} rpm） · "
                                 f"0x606C 实际速度 {drive['velocity']}（{motion}） · "
                                 f"0x6064 位置 {drive['position']} · 模式 {drive['mode']}\n"
                                 f"{limit_state} · 状态字 0x{drive['status']:04X} · "
                                 f"数字输入 0x{drive['inputs']:08X} · 错误码 0x{drive['error']:04X}{warning}\n"
                                 f"{stationary_rule}"
                                 f"{jog_stop}"
                                 f"{enable_warning}")
            elif configuration_error:
                feedback.setText(f"当前为只读通信检查。{configuration_error}")
            elif state.get("connecting"):
                feedback.setText(enable_block_reason or "等待驱动器 PDO 数据。")
            else:
                feedback.clear()
            ready = bool(enabled and drive and state.get("stationary", False) and not drive.get("fatal_error")
                         and not drive["status"] & 8 and not (drive["upper"] and drive["lower"]))
            speed.setEnabled(bool(session and not configuration_error and not busy
                                  and (drive is None or state.get("stationary", False))))
            for button, limit in ((up, "upper"), (down, "lower")):
                # 按住期间保持本按钮可用，以接收 release 信号。
                button.setEnabled(button is self._column_hold or bool(ready and not busy and not drive[limit]))
            stop.setEnabled(bool(enabled or busy))
            self._column_accept = bool(state.get("can_confirm") and not busy)
            self.btn_true.setEnabled(self._column_accept)

        self._start_preview_timer(refresh)

    def _stop_column_motion(self):
        self._column_hold = None
        if self._column_session is not None:
            self._column_session.stop_motion()

    def changeEvent(self, event):
        if event.type() == QEvent.ActivationChange and not self.isActiveWindow():
            self._stop_column_motion()
        super().changeEvent(event)

    def _setup_camera(self, layout, snapshot):
        self.resize(max(self.width(), 1000), max(self.height(), 540))
        panels = QHBoxLayout()
        views = {}
        for key, title in (("camera_rgb", "RGB 彩色"), ("camera_depth", "深度预览")):
            panel = QVBoxLayout()
            image = _CameraImage(self)
            caption = QLabel(title, self)
            caption.setAlignment(Qt.AlignCenter)
            caption.setTextFormat(Qt.PlainText)
            panel.addWidget(image, 1)
            panel.addWidget(caption)
            panels.addLayout(panel, 1)
            views[key] = (image, caption, title)
        layout.addLayout(panels, 1)
        status = QLabel(self)
        status.setTextFormat(Qt.PlainText)
        status.setWordWrap(True)
        layout.addWidget(status)

        def refresh():
            current = snapshot()
            frames, message = current[1:] if current is not None else ({}, "")
            now = time.monotonic()
            for key, (image, caption, title) in views.items():
                frame = frames.get(key)
                if frame is None or now - frame[0] >= 3:
                    image.set_frame(None)
                    caption.setText(f"{title} · 等待新帧")
                else:
                    image.set_frame(frame)
                    caption.setText(f"{title} · 帧 {frame[1]} · {frame[2]}×{frame[3]}")
            ready = all(not image.image.isNull() for image, _, _ in views.values())
            self.btn_true.setEnabled(ready)
            status.setText(message or ("" if ready else "正在等待两路相机画面…"))

        self._start_preview_timer(refresh)

    def _setup_point_cloud(self, layout, snapshot):
        self.resize(max(self.width(), 900), max(self.height(), 650))
        plot = _PointCloudPlot(self)
        status = QLabel(self)
        status.setTextFormat(Qt.PlainText)
        status.setWordWrap(True)
        layout.addWidget(plot, 1)
        layout.addWidget(status)

        def refresh():
            current = snapshot()
            points = ()
            message = "正在等待前雷达点云…"
            if current is not None:
                received_at, points, message = current
                if points and time.monotonic() - received_at >= 3:
                    points = ()
                    message = "点云超过 3 秒未更新，正在等待新帧。"
            if plot.points is not points:
                plot.points = points
                plot.update()
            status.setText(message)
            self.btn_true.setEnabled(bool(points))

        self._start_preview_timer(refresh)

    def _setup_preview(self, layout, preview_url, interactive=False):
        self.resize(max(self.width(), 1100), max(self.height(), 740))
        self.btn_true.setEnabled(False)
        url = QUrl(preview_url, QUrl.StrictMode)
        status = QLabel()
        status.setAlignment(Qt.AlignCenter)
        layout.addWidget(status)
        if not url.isValid() or url.scheme() not in ("http", "https") or not url.host():
            status.setText("实时预览地址无效，请检查计划配置。")
            return
        if QWebEngineView is None:
            status.setText("当前环境缺少 PyQtWebEngine，无法显示实时预览。")
            return

        cached = None
        if interactive:
            self._preview_cache_key = url.toString()
            cached = _INTERACTIVE_PREVIEW_CACHE.get(self._preview_cache_key)
        view = cached["view"] if cached is not None else QWebEngineView(self)
        if cached is not None:
            view.setParent(self)
            view.show()
        elif interactive:
            _INTERACTIVE_PREVIEW_CACHE[self._preview_cache_key] = {
                "view": view,
                "loaded": False,
            }
        self._preview = view
        if not interactive:
            # Read-only previews must not change chassis state. Interactive pages
            # are explicitly opted in by the test plan for human-control cases.
            self._preview_profile = QWebEngineProfile(self)
            self._preview_interceptor = _ReadOnlyPreview(self._preview_profile)
            self._preview_profile.setUrlRequestInterceptor(self._preview_interceptor)
            view.setPage(QWebEnginePage(self._preview_profile, view))
        view.setContextMenuPolicy(Qt.NoContextMenu)
        layout.addWidget(view, 1)
        reload_button = QPushButton("重新加载预览")
        reload_button.clicked.connect(lambda: view.load(url))
        layout.addWidget(reload_button, alignment=Qt.AlignRight)

        def finish_control_page():
            if self._preview is not view:
                return
            if interactive:
                _INTERACTIVE_PREVIEW_CACHE[self._preview_cache_key]["loaded"] = True
            self.btn_true.setEnabled(True)
            status.setText("")

        def activate_control_page(attempt=0):
            def activated(result):
                if self._preview is not view:
                    return
                # -1 means this is not a Wafflemaker page, 1 means its control
                # view is visible. Retry briefly for pages whose navigation hook
                # is still being initialized.
                if result in (-1, 1):
                    finish_control_page()
                elif attempt < 3:
                    QTimer.singleShot(150, lambda: activate_control_page(attempt + 1))
                else:
                    # Keep the buttons usable so the operator can click
                    # "设备控制" manually if a future board UI changes its DOM.
                    finish_control_page()
                    status.setText("未能自动打开设备控制页，请手动点击“设备控制”。")

            page = view.page()
            if page is None:
                finish_control_page()
            else:
                page.runJavaScript(_WAFFLEMAKER_CONTROL_SCRIPT, activated)

        def started():
            self.btn_true.setEnabled(False)
            status.setText("正在连接预览页面…")

        def loaded(ok):
            if self._preview is not view:
                return
            if not ok:
                if interactive:
                    _INTERACTIVE_PREVIEW_CACHE[self._preview_cache_key]["loaded"] = False
                self.btn_true.setEnabled(False)
                status.setText("预览页面加载失败。请检查板端连接后重试。")
                return
            if interactive:
                _INTERACTIVE_PREVIEW_CACHE[self._preview_cache_key]["loaded"] = False
                status.setText("正在打开设备控制页面…")
                activate_control_page()
            else:
                self.btn_true.setEnabled(True)
                status.setText("")

        self._preview_signals = ((view.loadStarted, started), (view.loadFinished, loaded))
        for signal, callback in self._preview_signals:
            signal.connect(callback)
        if cached is not None and cached["loaded"]:
            self.btn_true.setEnabled(True)
            status.setText("")
        else:
            view.load(url)

    def done(self, result):
        if result == QDialog.Accepted and self._column_panel:
            if not (self._column_session and self._column_accept and self._column_session.snapshot()["can_confirm"]):
                return
        self._stop_column_motion()
        if self._password_edit is not None:
            self._password_edit.clear()
        timer = getattr(self, "_stop_timer", None)
        if timer is not None:
            timer.stop()
        if self._preview_timer is not None:
            self._preview_timer.stop()
        view, self._preview = self._preview, None
        if view is not None:
            for signal, callback in self._preview_signals:
                try:
                    signal.disconnect(callback)
                except (RuntimeError, TypeError):
                    pass
            self._preview_signals = ()
            if self._preview_cache_key is not None:
                view.hide()
                view.setParent(None)
            else:
                view.stop()
                view.setUrl(QUrl("about:blank"))
                view.deleteLater()
        super().done(result)

    def _on_true(self):
        if self._password_edit is not None:
            password = self._password_edit.text()
            if not password:
                return
            self._password_callback(password)
        self.done(QDialog.Accepted)

    def _on_false(self):
        self.done(QDialog.Rejected)
