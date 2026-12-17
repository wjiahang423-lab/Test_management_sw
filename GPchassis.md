# 检测项汇总

|序号|检测模块|分组|检测项|当前值/状态|状态判定|单位/备注|
|---|---|---|---|---|---|---|
|1|首页概览|顶部卡片|当前机型|luban|—|/run/mecha/roadie/bindings|
|2|首页概览|顶部卡片|服务运行|7 / 7|正常|共配置 7 项设备|
|3|首页概览|顶部卡片|正在更新的数据|9 / 9|正常|实时遥测数据流|
|4|首页概览|顶部卡片|最近两分钟告警|22|需关注|存在异常或错误，请检查|
|5|机身信息|设备标识|当前机型|luban|—||
|6|机身信息|设备标识|机型来源|/run/mecha/roadie/bindings|—||
|7|机身信息|设备标识|服务地址|http://192.168.88.40:12346/|已连接|板端已连接|
|8|机身信息|设备标识|配置文件|/opt/mecha/share/hal_component_configuration/luban.yaml|—||
|9|机身信息|设备标识|设备数量|已启用 7 / 总计 7|正常||
|10|机身信息|设备标识|数据查看状态|已开启 (RUNNING)|正常||
|11|系统运行状态|资源负载|CPU 使用率|26.7%|正常|系统状态：正常|
|12|系统运行状态|资源负载|CPU 核心|8|正常||
|13|系统运行状态|资源负载|内存使用|1.0 GiB / 7.7 GiB (13.1%)|正常||
|14|系统运行状态|资源负载|系统负载 (1/5/15m)|3.73 / 0.91 / 0.30|正常||
|15|系统运行状态|资源负载|运行时间|0 分 28 秒|—||
|16|系统运行状态|资源负载|主机名|rockchip|—||
|17|系统运行状态|资源负载|操作系统|Ubuntu 22.04.5 LTS|—||
|18|系统运行状态|资源负载|内核版本|6.1.99|—||
|19|设备控制|底盘控制模式|底盘控制模式|手动模式（已接管）|已接管|可切到手动模式 / 恢复自动模式 / 急停(Space)|
|20|设备控制|实时控制指令|目标线速度 (v)|0.00 m/s|—||
|21|设备控制|实时控制指令|目标角速度 (w)|0.00 rad/s|—||
|22|设备控制|实时控制指令|前进速度上限|0.25 m/s|—||
|23|设备控制|实时控制指令|转向速度上限|0.50 rad/s|—||
|24|设备控制|运动学与安全限制|最大线速度|1.50 m/s|—||
|25|设备控制|运动学与安全限制|最大角速度|6.34 rad/s|—||
|26|设备控制|运动学与安全限制|轮缘速度上限|1.50 m/s|—||
|27|设备控制|运动学与安全限制|轮距 (Track Width)|0.473 m|—||
|28|设备控制|运动学与安全限制|HAL 命令超时|500 ms|—||
|29|设备控制|运动学与安全限制|输入保活窗口|300 ms|—||
|30|前视深度相机|设备状态|设备标识|angstrong_camera_front|active (running)|PID 1452；重启次数 0|
|31|前视深度相机|配置参数|driver_name|AngstrongCameraDriver|—|instance_id=0；ir=off；pid=1100；point_cloud=false；vid=8888|
|32|前视深度相机|配置参数|彩色流 (RGB)|640×360@30|—||
|33|前视深度相机|配置参数|深度流 (Depth)|640×480@30；depth_output=640×360|—||
|34|前视深度相机|彩色图像 (RGB)|分辨率|640×360|—|预览 160×90；格式 RGB24；帧序号 #2798|
|35|前视深度相机|彩色图像 (RGB)|有效像素|230400|正常|无效像素 0|
|36|前视深度相机|深度图像 (Depth)|分辨率|640×360|—|预览 160×90；格式 Y16；帧序号 #2798|
|37|前视深度相机|深度图像 (Depth)|有效像素|38492|正常|无效像素 191908|
|38|前视深度相机|数据通道|camera(depth)#0 · all_zero|False|正常更新|1.9 Hz / 426 ms|
|39|前视深度相机|数据通道|camera(depth)#0 · bytes_per_pixel|2|正常更新|1.9 Hz / 426 ms|
|40|前视深度相机|数据通道|camera(depth)#0 · height|360|正常更新|1.9 Hz / 426 ms|
|41|前视深度相机|数据通道|camera(depth)#0 · invalid_pixels|191908|正常更新|1.9 Hz / 426 ms|
|42|前视深度相机|数据通道|camera(depth)#0 · pixel_format|Y16|正常更新|1.9 Hz / 426 ms|
|43|前视深度相机|数据通道|camera(depth)#0 · preview_height|90|正常更新|1.9 Hz / 426 ms|
|44|前向激光雷达|设备状态|设备标识|robosense_lidar_sensor_front|active (running)|PID 1420；重启次数 0|
|45|前向激光雷达|配置参数|driver_name|RoboSenseLidarDriver|—|host_address=0.0.0.0；imu_port=6688；instance_id=0；max_points=90000；msop_port=6699；pid=1003；trust_lidar_clock=true；vid=8888|
|46|前向激光雷达|配置参数|difop_port|7788|—||
|47|前向激光雷达|3D 点云预览|HAL 帧点数|39535|正常|有效点 39535；无效点 0；接收采样点 39535|
|48|前向激光雷达|3D 点云预览|点云范围 X|[-9.81, 6.09] m|—||
|49|前向激光雷达|3D 点云预览|点云范围 Y|[-5.26, 25.83] m|—||
|50|前向激光雷达|3D 点云预览|点云范围 Z|[-0.03, 13.20] m|—||
|51|前向激光雷达|IMU 数据通道|imu#0 · angular_velocity_x|0.00239684503|正常更新|2.0 Hz / 279 ms|
|52|前向激光雷达|IMU 数据通道|imu#0 · angular_velocity_y|-0.00506000593|正常更新|2.0 Hz / 279 ms|
|53|前向激光雷达|IMU 数据通道|imu#0 · angular_velocity_z|-0.00239684503|正常更新|2.0 Hz / 279 ms|
|54|前向激光雷达|IMU 数据通道|imu#0 · linear_acceleration_x|3.574543|正常更新|2.0 Hz / 279 ms|
|55|前向激光雷达|IMU 数据通道|imu#0 · linear_acceleration_y|-0.00359130255|正常更新|2.0 Hz / 279 ms|
|56|前向激光雷达|IMU 数据通道|imu#0 · linear_acceleration_z||正常更新|2.0 Hz / 279 ms；截图数值被截断|
|57|轮式里程计|设备状态|设备标识|odometry_sensor|active (running)|PID 1504；重启次数 0|
|58|轮式里程计|配置参数|driver_name|ZlacOdometrySensorDriver|—|can_bus=can0；instance_id=0；left_reversed=true；node_id=1；pid=1002；poll_interval_ms=20；right_reversed=false；sdo_timeout_ms=10；vid=8888；wheel_radius=0.0985|
|59|轮式里程计|数据通道|odometry#0 · left_relative_distance|0.000113322829|正常更新|2.0 Hz / 286 ms|
|60|轮式里程计|数据通道|odometry#0 · left_velocity|0.00515744789|正常更新|2.0 Hz / 286 ms|
|61|轮式里程计|数据通道|odometry#0 · right_relative_distance|7.55485526e-05|正常更新|2.0 Hz / 286 ms|
|62|轮式里程计|数据通道|odometry#0 · right_velocity|0.00309446873|正常更新|2.0 Hz / 286 ms|
|63|建图导航|连接状态|服务地址 / 端口|192.168.88.10 : 50051|已连接|MechaViz 1.1.134；模式：手动；电量 64%|
|64|建图导航|连接状态|手柄控制|零速保持（会话未释放）|会话未释放|可释放遥控|
|65|建图导航|机器人状态|机器人|rockchip|正常|已连接 / 手动；健康状态：正常；底盘节点已就绪|
|66|建图导航|定位信息|定位位姿|暂不可用|暂不可用||
|67|建图导航|定位信息|定位地图|77 块瓦片|—|分辨率 0.02 米/格；版本 1|
|68|建图导航|地图与任务|当前地图|123|—|坐标系 map；结束建图并保存成功（succeeded，task_id=123）|
|69|底盘电机驱动|设备状态|设备标识|wheels|active (running)|PID 1514；重启次数 0|
|70|底盘电机驱动|配置参数|driver_name|ZlacChassisDriver|—|can_bus=can0；device_name=mecha_wheels；instance_id=0；left_reversed=true；max_velocity=1.5；node_id=1；pid=ff01；right_reversed=false；speed_resolution=1；track_width=0.4731；vid=8888；wheel_radius=0.0985|
|71|底盘电机驱动|配置参数|控制时序|accel_time_ms=10；decel_time_ms=10；cmd_timeout_ms=500|—|auto_reset_alarm=true|
|72|底盘电机驱动|电机状态与轮端遥测|驱动状态|Disabled|未使能|使能：未使能；急停：正常；看门狗：正常；数据延迟 524 ms|
|73|底盘电机驱动|左轮 (Left)|通信|正常|正常|母线电压 53.8 V；电流：无效；温度 20.9 ℃；实际线速度 -0.000 m/s；目标线速度 0.000 m/s；故障码 0|
|74|底盘电机驱动|右轮 (Right)|通信|正常|正常|母线电压 53.8 V；电流：无效；温度 19.6 ℃；实际线速度 0.000 m/s；目标线速度 0.000 m/s；故障码 0|
|75|电池管理 BMS|设备状态|设备标识|battery_device|active (running)|PID 1484；重启次数 0|
|76|电池管理 BMS|配置参数|driver_name|BatterySensorDriver|—|can_bus=can0；instance_id=0；node_id=17；pid=100a；vid=8888|
|77|电池管理 BMS|数据通道|battery_status#0 · battery_voltage|53|正常更新|0.4 Hz / 1069 ms|
|78|电池管理 BMS|数据通道|battery_status#0 · current|-1.20019531|正常更新|0.4 Hz / 1069 ms|
|79|电池管理 BMS|数据通道|battery_status#0 · flow|3|正常更新|0.4 Hz / 1069 ms|
|80|电池管理 BMS|数据通道|battery_status#0 · fully_charged|False|正常更新|0.4 Hz / 1069 ms|
|81|电池管理 BMS|数据通道|battery_status#0 · fully_charged_valid|False|正常更新|0.4 Hz / 1069 ms|
|82|电池管理 BMS|数据通道|battery_status#0 · pack_voltage|0|正常更新|0.4 Hz / 1069 ms；截图数值部分可见|
|83|超声波雷达|设备状态|设备标识|sonar_sensor|active (running)|PID 1472；重启次数 0|
|84|超声波雷达|配置参数|driver_name|SonarSensorDriver|—|can_bus=can0；device_count=4；instance_id=0；pid=1001；vid=8888|
|85|超声波雷达|测距通道|range#0 · range|0.125|正常更新|2.0 Hz / 148 ms；单位 m|
|86|超声波雷达|测距通道|range#1 · range|0.125|正常更新|2.0 Hz / 148 ms；单位 m|
|87|超声波雷达|测距通道|range#2 · range|0.182000011|正常更新|2.0 Hz / 147 ms；单位 m|
|88|超声波雷达|测距通道|range#3 · range|0.0860000029|正常更新|2.0 Hz / 96 ms；单位 m|
|89|板端网络信息|网卡接口|dummy0|down|down|MAC ca:0f:1d:c7:4f:39；IPv4 -；接收 0 B (0 B/s)；发送 0 B (0 B/s)|
|90|板端网络信息|网卡接口|eth0|up|up|IPv4 192.168.88.40；MAC b6:94:99:e3:c2:cc；接收 1.2 GiB (2.8 MiB/s)；发送 101.2 MiB (39.8 KiB/s)|
|91|板端网络信息|网卡接口|eth1|up|up|IPv4 192.168.89.40；MAC fa:08:21:23:3a:fa；接收 60 B (0 B/s)；发送 126 B (0 B/s)|
|92|板端网络信息|网卡接口|lo|unknown|unknown|IPv4 127.0.0.1；MAC 00:00:00:00:00:00；接收 355.9 MiB (831.5 KiB/s)；发送 355.9 MiB (831.5 KiB/s)|
|93|板端网络信息|网卡接口|wlan0|up|up|IPv4 10.5.39.19；MAC ec:1a:c3:05:b4:15；接收 46 B (0 B/s)；发送 1.2 KiB (13 B/s)|
|94|板端网络信息|网卡接口|wwan0|unknown|unknown|IPv4 10.13.225.111；MAC 56:bd:d5:6e:4f:22；接收 468 B (0 B/s)；发送 1.1 KiB (0 B/s)|
