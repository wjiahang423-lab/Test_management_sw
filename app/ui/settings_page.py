from PyQt5.QtWidgets import (QCheckBox, QDoubleSpinBox, QFormLayout, QGroupBox,
                             QHBoxLayout, QLabel, QLineEdit, QMessageBox,
                             QPushButton, QSpinBox, QVBoxLayout, QWidget)

from app.core import syslog


class SettingsPage(QWidget):
    def __init__(self, settings, apply_callback, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.apply_callback = apply_callback

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)

        grp = QGroupBox("全局基础设置")
        form = QFormLayout(grp)

        self.spin_manage_font = QSpinBox()
        self.spin_manage_font.setRange(9, 32)
        form.addRow("管理页面字体大小：", self.spin_manage_font)

        self.spin_exec_font = QSpinBox()
        self.spin_exec_font.setRange(9, 32)
        form.addRow("执行页面字体大小：", self.spin_exec_font)

        self.spin_small_font = QSpinBox()
        self.spin_small_font.setRange(8, 40)
        form.addRow("执行页小字体号(px)：", self.spin_small_font)

        self.spin_speed = QDoubleSpinBox()
        self.spin_speed.setRange(0.01, 10.0)
        self.spin_speed.setSingleStep(0.1)
        self.spin_speed.setDecimals(2)
        form.addRow("执行速度系数(延时缩放)：", self.spin_speed)

        self.edit_password = QLineEdit()
        self.edit_password.setEchoMode(QLineEdit.Password)
        form.addRow("清零统计密码：", self.edit_password)

        self.edit_station_name = QLineEdit()
        form.addRow("工位名称：", self.edit_station_name)

        form.addRow("", QLabel("产线ID / 工位ID / 产品系列ID 已移至【计划设置 → 测试结果上报（JSON）】按计划选择。"))

        self.spin_retention_days = QSpinBox()
        self.spin_retention_days.setRange(1, 365)
        self.spin_retention_days.setSuffix(" 天")
        form.addRow("报告保留天数：", self.spin_retention_days)

        self.spin_pending_days = QSpinBox()
        self.spin_pending_days.setRange(1, 365)
        self.spin_pending_days.setSuffix(" 天")
        self.spin_pending_days.setToolTip("待上报数据保留天数，超过后自动删除")
        form.addRow("待上报数据保留天数：", self.spin_pending_days)

        self.check_robot_status = QCheckBox("执行页面显示机器人状态信息（温度/电流/电压/电池）")
        self.check_robot_status.setToolTip("勾选后执行页面底部显示机器人状态栏；取消勾选则隐藏")
        form.addRow("", self.check_robot_status)

        layout.addWidget(grp)

        bat_grp = QGroupBox("机器人电量接口（ROS2）")
        bat_form = QFormLayout(bat_grp)

        self.check_battery_enabled = QCheckBox("启用机器人电量采集（执行页面显示电量）")
        bat_form.addRow("", self.check_battery_enabled)

        self.edit_battery_host = QLineEdit()
        self.edit_battery_host.setPlaceholderText("如 192.168.88.20")
        bat_form.addRow("设备地址：", self.edit_battery_host)

        self.edit_battery_user = QLineEdit()
        self.edit_battery_user.setPlaceholderText("SSH 用户，如 zioneer")
        bat_form.addRow("SSH 用户：", self.edit_battery_user)

        self.edit_battery_password = QLineEdit()
        self.edit_battery_password.setEchoMode(QLineEdit.Password)
        bat_form.addRow("SSH 密码：", self.edit_battery_password)

        self.spin_battery_port = QSpinBox()
        self.spin_battery_port.setRange(1, 65535)
        bat_form.addRow("SSH 端口：", self.spin_battery_port)

        self.edit_battery_topic = QLineEdit()
        self.edit_battery_topic.setPlaceholderText("如 /zioneer/agv/battery")
        self.edit_battery_topic.setToolTip("sensor_msgs/msg/BatteryState 话题，读取电压/电流/电量百分比")
        bat_form.addRow("电量话题：", self.edit_battery_topic)

        self.spin_battery_interval = QSpinBox()
        self.spin_battery_interval.setRange(10, 3600)
        self.spin_battery_interval.setSuffix(" 秒")
        self.spin_battery_interval.setToolTip("建议 60 秒，避免频繁登录机器人影响运控")
        bat_form.addRow("刷新间隔：", self.spin_battery_interval)

        layout.addWidget(bat_grp)

        pop_grp = QGroupBox("Pop 弹窗设置")
        pop_form = QFormLayout(pop_grp)

        self.spin_pop_width = QSpinBox()
        self.spin_pop_width.setRange(320, 1920)
        self.spin_pop_width.setSuffix(" px")
        pop_form.addRow("弹窗宽度：", self.spin_pop_width)

        self.spin_pop_height = QSpinBox()
        self.spin_pop_height.setRange(200, 1200)
        self.spin_pop_height.setSuffix(" px")
        pop_form.addRow("弹窗高度：", self.spin_pop_height)

        self.spin_pop_font = QSpinBox()
        self.spin_pop_font.setRange(12, 96)
        self.spin_pop_font.setSuffix(" px")
        pop_form.addRow("弹窗字体大小：", self.spin_pop_font)

        self.edit_pop_bg = QLineEdit()
        self.edit_pop_bg.setPlaceholderText("如 #b8c0c4")
        self.edit_pop_bg.setToolTip("Pop 弹窗背景色（十六进制颜色），比执行页面暗一点更醒目")
        pop_form.addRow("弹窗背景色：", self.edit_pop_bg)

        layout.addWidget(pop_grp)

        btn_row = QHBoxLayout()
        self.btn_save = QPushButton("保存设置")
        self.btn_apply = QPushButton("应用")
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_apply)
        btn_row.addWidget(self.btn_save)
        layout.addLayout(btn_row)
        layout.addStretch(1)

        self.spin_manage_font.setValue(self.settings.manage_font_size)
        self.spin_exec_font.setValue(self.settings.font_size)
        self.spin_small_font.setValue(self.settings.exec_small_font)
        self.spin_speed.setValue(self.settings.speed_factor)
        self.edit_password.setText(self.settings.clear_password)
        self.edit_station_name.setText(self.settings.station_name)
        self.spin_retention_days.setValue(self.settings.report_retention_days)
        self.spin_pending_days.setValue(self.settings.pending_retention_days)
        self.check_robot_status.setChecked(self.settings.show_robot_status)
        self.spin_pop_width.setValue(getattr(self.settings, "pop_width", 840))
        self.spin_pop_height.setValue(getattr(self.settings, "pop_height", 440))
        self.spin_pop_font.setValue(getattr(self.settings, "pop_font_size", 30))
        self.edit_pop_bg.setText(getattr(self.settings, "pop_bg_color", "#b8c0c4"))
        self.check_battery_enabled.setChecked(getattr(self.settings, "battery_enabled", True))
        self.edit_battery_host.setText(getattr(self.settings, "battery_host", "192.168.88.20"))
        self.edit_battery_user.setText(getattr(self.settings, "battery_user", "zioneer"))
        self.edit_battery_password.setText(getattr(self.settings, "battery_password", "123"))
        self.spin_battery_port.setValue(getattr(self.settings, "battery_ssh_port", 22))
        self.edit_battery_topic.setText(getattr(self.settings, "battery_topic", "/zioneer/agv/battery"))
        self.spin_battery_interval.setValue(getattr(self.settings, "battery_interval_s", 60))

        self.btn_apply.clicked.connect(self.apply_now)
        self.btn_save.clicked.connect(self.save_now)

    def apply_now(self):
        try:
            self.settings.update(
                font_size=self.spin_exec_font.value(),
                manage_font_size=self.spin_manage_font.value(),
                exec_small_font=self.spin_small_font.value(),
                speed_factor=self.spin_speed.value(),
                clear_password=self.edit_password.text() or "0000",
                station_name=self.edit_station_name.text().strip() or "机器人测试01工位",
                report_retention_days=self.spin_retention_days.value(),
                pending_retention_days=self.spin_pending_days.value(),
                show_robot_status=self.check_robot_status.isChecked(),
                pop_width=self.spin_pop_width.value(),
                pop_height=self.spin_pop_height.value(),
                pop_font_size=self.spin_pop_font.value(),
                pop_bg_color=self.edit_pop_bg.text().strip() or "#b8c0c4",
                battery_enabled=self.check_battery_enabled.isChecked(),
                battery_host=self.edit_battery_host.text().strip() or "192.168.88.20",
                battery_user=self.edit_battery_user.text().strip() or "zioneer",
                battery_password=self.edit_battery_password.text(),
                battery_ssh_port=self.spin_battery_port.value(),
                battery_topic=self.edit_battery_topic.text().strip() or "/zioneer/agv/battery",
                battery_interval_s=self.spin_battery_interval.value(),
            )
            if self.apply_callback:
                self.apply_callback()
            QMessageBox.information(self, "提示", "设置已保存并应用")
        except Exception as e:
            syslog.exception("保存全局设置失败")
            QMessageBox.critical(self, "错误", "保存设置失败：{}".format(e))

    def save_now(self):
        self.apply_now()
