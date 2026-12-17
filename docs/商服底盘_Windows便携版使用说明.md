# 商服底盘分装线检测 — Windows 便携版

## 1. 包内已包含

- Windows x64 嵌入式 Python 3.12
- PyQt5 / PyQtWebEngine
- requests / Paramiko / python-can / zlgcan
- pysoem 1.1.14（Windows x64）
- 当前 `scripts/chassis/ethercat_column_test.py`
- 当前 `data/plans/商服底盘分装线检测.plan`
- EtherCAT 网卡配置工具
- 商服底盘检测导入表、规范维护表和读取参数表
- `lifting_column_documents/` 中的立柱、伺服和 EtherCAT 配置资料

目标电脑不需要安装 Python，但 EtherCAT 通信需要先安装 **Npcap**。

## 2. 第一次部署

1. 将 ZIP 解压到普通可写目录，例如 `D:\EOL_商服底盘`。不要放在 `C:\Program Files` 下。
2. 安装 Npcap。安装时必须勾选：
   - `Install Npcap in WinPcap API-compatible Mode`
3. 将 EtherCAT 立柱驱动器的网线接到 Windows 电脑的专用物理网卡。
   - 建议这块网卡不要配置普通办公网络或网关。
   - 建议使用 USB 千兆/2.5G 网卡时先确认 Npcap 能识别它。
4. 双击 `配置EtherCAT网卡.bat`。
5. 根据物理网口选择编号。程序会显示类似下面的 Windows 接口名：
   ```text
   \Device\NPF_{XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX}
   ```
6. 工具会更新：
   ```text
   data/plans/商服底盘分装线检测.plan
   → variables.column_ethercat_interface
   ```
   修改前会在同目录创建 `.bak-时间` 备份。
7. 双击 `启动商服底盘检测.bat`，在软件中打开 `data/plans/商服底盘分装线检测.plan`。
   如果计划已经打开，请关闭后重新打开，使新的网卡名生效。

## 3. 命令行更新网卡

在包目录打开 `cmd.exe`：

```bat
配置EtherCAT网卡.bat --list
```

直接写入已知接口名：

```bat
配置EtherCAT网卡.bat --interface "\Device\NPF_{XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX}"
```

指定其他计划：

```bat
配置EtherCAT网卡.bat --plan "D:\EOL_商服底盘\data\plans\商服底盘分装线检测.plan"
```

## 4. 网卡识别失败

依次检查：

1. Npcap 是否安装，是否勾选 WinPcap API 兼容模式。
2. 设备管理器是否能看见 USB/PCIe 网卡。
3. `配置EtherCAT网卡.bat --list` 是否列出该网卡。
4. 网线是否直连立柱驱动器，网口指示灯是否亮。
5. 是否误选了 Wi-Fi、蓝牙或普通办公网卡。
6. 重新运行配置工具后再重新打开计划。

## 5. 测试前安全检查

1. 确认实体急停可用，运动范围内无人、无遮挡。
2. 确认上、下限位开关接线和触发方向正确。
3. 先做只读通信检查，再低速试运行。
4. 普通功能检测界面默认 20 rpm、上限 200 rpm；上限位检测默认 20 rpm、上限 60 rpm；下限位检测默认 20 rpm、上限 200 rpm。
5. 保持 `bench_test_without_limits=false`，装机状态不得屏蔽行程限位。
6. 不要通过本程序修改驱动器 Pn 参数、PDO 映射或限位极性。

## 6. Windows 与 Linux 网卡名的区别

- Linux 常见：`eno0`、`enp3s0`
- Windows：`\Device\NPF_{GUID}`

因此不能把 Linux 的 `eno0` 直接带到 Windows。配置工具每次修改计划前都会备份，不需要手工编辑 JSON。

## 7. 数据位置

- 计划：`data/plans/`
- 日志：`data/logs/`
- 报告：`data/reports/`
- 用户：`data/users.json`

升级程序时保留整个 `data/` 目录即可保留现场计划和报告。
