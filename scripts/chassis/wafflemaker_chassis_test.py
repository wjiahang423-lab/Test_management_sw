# -*- coding: utf-8 -*-
"""Wafflemaker 底盘自动测试脚本。

脚本通过 Wafflemaker 的状态和点云接口检测底盘，通过 SFTP 检查板端文件。
点云用例会临时开启数据采集，读取指定雷达的连续点云帧，结束后释放采集资源。
"""
from __future__ import annotations

import base64
import ipaddress
import math
import os
import secrets
import stat
import time
from contextlib import contextmanager
from urllib.parse import urlencode
from typing import Any, Dict, Iterable, Optional, Tuple

import requests


DEFAULT_IP = "192.168.88.40"
DEFAULT_PORT = 12346
DEFAULT_TIMEOUT_S = 8.0
FRONT_CAMERA_DEVICE = "angstrong_camera_front"
REAR_LIDAR_DEVICE = "robosense_lidar_sensor_rear"


class WafflemakerError(RuntimeError):
    """Wafflemaker 接口返回错误或响应内容不完整。"""


def _base_url(ip: str, port: int) -> str:
    return "http://{}:{}".format(str(ip).strip(), int(port))


def _request(
    ip: str,
    port: int,
    path: str,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    allow_missing: bool = False,
) -> Dict[str, Any]:
    url = _base_url(ip, port) + path
    try:
        response = requests.request(
            method,
            url,
            json=payload,
            timeout=max(0.5, float(timeout_s)),
            headers={"Cache-Control": "no-cache"},
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise WafflemakerError("无法连接 Wafflemaker {}：{}".format(url, exc)) from exc
    if allow_missing and response.status_code == 404:
        return {}
    try:
        data = response.json()
    except ValueError as exc:
        raise WafflemakerError("Wafflemaker 返回的不是 JSON：{}".format(url)) from exc
    if not isinstance(data, dict):
        raise WafflemakerError("{} 返回结构不是对象".format(path))
    if not 200 <= response.status_code < 300:
        message = data.get("error") or data.get("message") or response.reason
        raise WafflemakerError("{} HTTP {}：{}".format(path, response.status_code, message))
    return data


def _state(ip: str, port: int, timeout_s: float = DEFAULT_TIMEOUT_S) -> Dict[str, Any]:
    return _request(ip, port, "/api/state", timeout_s=timeout_s)


def _devices(state: Dict[str, Any]) -> Iterable[Dict[str, Any]]:
    return (state.get("runtime") or {}).get("devices") or []


def _device(state: Dict[str, Any], name: str) -> Optional[Dict[str, Any]]:
    return next((item for item in _devices(state) if item.get("name") == name), None)


def _find_sample(state: Dict[str, Any], channel: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    telemetry = state.get("telemetry") or {}
    for sample in telemetry.get("sensors") or []:
        if sample.get("sensor") != channel.get("sensor"):
            continue
        if sample.get("vid") != channel.get("vid"):
            continue
        if sample.get("pid") != channel.get("pid"):
            continue
        if sample.get("instance_id") != channel.get("instance_id"):
            continue
        stream_id = channel.get("stream_id")
        if stream_id is not None and sample.get("stream_id") != stream_id:
            continue
        return sample
    return None


def _start_acquisition(ip: str, port: int) -> Tuple[str, bool]:
    state = _state(ip, port)
    acquisition = state.get("acquisition") or {}
    if acquisition.get("enabled"):
        return "", False
    recovery_key = secrets.token_hex(24)
    result = _request(
        ip,
        port,
        "/api/acquisition",
        method="POST",
        payload={"enabled": True, "recovery_key": recovery_key},
    )
    lease = str(result.get("lease") or "")
    if not lease:
        raise WafflemakerError("开启 Wafflemaker 数据采集后未返回 lease")
    return lease, True


@contextmanager
def _acquisition(ip, port):
    """只关闭本次启动的采集，不接管浏览器的会话。"""
    lease, started = _start_acquisition(ip, port)
    try:
        yield lease
    finally:
        if started:
            _request(ip, port, "/api/acquisition", method="POST",
                     payload={"enabled": False, "lease": lease}, timeout_s=4)


def _renew_preview(ip, port, acquisition, lease, renewed_at):
    now = time.monotonic()
    interval = max(0.25, min(10, (acquisition.get("lease_seconds") or 30) / 3))
    if lease and now - renewed_at >= interval:
        _request(ip, port, "/api/acquisition/renew", method="POST", payload={"lease": lease}, timeout_s=2)
        return now
    return renewed_at


def _decode_camera_preview(values):
    """板端将 RGB 和深度缩略图都编码成 RGB24 Base64。"""
    width, height = values.get("preview_width"), values.get("preview_height")
    encoded = values.get("preview_rgb")
    if not (type(width) is int and type(height) is int and 0 < width <= 2048 and 0 < height <= 2048):
        return None
    size = width * height * 3
    if not isinstance(encoded, str) or len(encoded) != 4 * ((size + 2) // 3):
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        return None
    return (width, height, data) if len(data) == size else None


@contextmanager
def camera_preview_session(ip: str = DEFAULT_IP, port: int = DEFAULT_PORT):
    """开启前视相机预览，向弹窗提供两路缩略图；退出时释放本次采集。"""
    device = FRONT_CAMERA_DEVICE
    streams = {key: _STREAMS[key] for key in ("camera_rgb", "camera_depth")}
    with _acquisition(ip, port) as lease:
        if lease:
            _request(ip, port, "/api/camera", method="POST", timeout_s=4,
                     payload={"enabled": True, "idle_confirmed": True, "device": device, "lease": lease})
        generation = None
        frames = {}
        cursors = {}
        renewed_at = time.monotonic()

        def read_preview():
            nonlocal generation, renewed_at
            try:
                state = _state(ip, port, timeout_s=2)
                acquisition = state.get("acquisition") or {}
                if not acquisition.get("enabled") or acquisition.get("camera_device") != device:
                    frames.clear()
                    cursors.clear()
                    return {}, "前视相机预览未开启；若其他会话正在采集，请关闭后重试。"
                renewed_at = _renew_preview(ip, port, acquisition, lease, renewed_at)
                if generation != acquisition.get("generation"):
                    generation = acquisition.get("generation")
                    frames.clear()
                    cursors.clear()
                for key, sample in _stream_samples(state, streams).items():
                    stream_id = sample.get("stream_id")
                    if stream_id is None:
                        continue
                    previous_stream, since = cursors.get(key, (None, ""))
                    if stream_id != previous_stream:
                        since = ""
                        frames.pop(key, None)
                    frame = _request_sensor_frame(ip, port, "/api/camera-frame", sample, generation, since)
                    frame_id = frame.get("frame_id")
                    if not frame_id or frame.get("unchanged") or str(frame_id) == since:
                        continue
                    cursors[key] = (stream_id, str(frame_id))
                    values = frame.get("values") or {}
                    preview = _decode_camera_preview(values) if values.get("kind") == streams[key][3] else None
                    if preview is None:
                        frames.pop(key, None)
                    else:
                        frames[key] = (time.monotonic(), values.get("sequence") or frame_id, *preview)
            except WafflemakerError as exc:
                frames.clear()
                cursors.clear()
                return {}, str(exc)
            return dict(frames), ""

        yield "camera", read_preview


@contextmanager
def _point_cloud_acquisition(device, ip, port, preview_points):
    with _acquisition(ip, port) as lease:
        if lease:
            _request(ip, port, "/api/point-cloud", method="POST", timeout_s=4,
                     payload={"enabled": True, "idle_confirmed": True, "lease": lease,
                              "preview_points": int(preview_points), "device": device})
        else:
            acquisition = _state(ip, port, timeout_s=2).get("acquisition") or {}
            if not acquisition.get("enabled") or acquisition.get("device") != device:
                raise WafflemakerError("其他会话正在采集；请关闭其数据查看后重试，或在该会话开启此雷达点云")
        yield lease


@contextmanager
def point_cloud_preview_session(device: str, ip: str = DEFAULT_IP, port: int = DEFAULT_PORT,
                                preview_points: int = 2000):
    """交给弹窗读取前雷达实时帧，退出时释放本次采集租约。"""
    limit = max(1, int(preview_points))
    with _point_cloud_acquisition(device, ip, port, limit) as lease:
        generation = None
        since = ""
        renewed_at = time.monotonic()

        def read_preview():
            nonlocal generation, since, renewed_at
            try:
                state = _state(ip, port, timeout_s=2)
                acquisition = state.get("acquisition") or {}
                if not acquisition.get("enabled") or acquisition.get("device") != device:
                    return (), "等待前雷达点云采集，请检查板端采集状态。"
                renewed_at = _renew_preview(ip, port, acquisition, lease, renewed_at)
                if generation != acquisition.get("generation"):
                    generation = acquisition.get("generation")
                    since = ""
                frame = _read_cloud_frame(ip, port, state, device, generation, since)
            except WafflemakerError as exc:
                return (), str(exc)
            frame_id = frame.get("frame_id")
            if not frame_id or frame.get("unchanged") or str(frame_id) == since:
                return None
            since = str(frame_id)
            values = frame.get("values") or {}
            xyz = values.get("xyz")
            if not isinstance(xyz, list) or not xyz:
                return (), "当前帧无有效坐标，等待下一帧。"
            step = max(1, (len(xyz) + limit - 1) // limit)
            points = tuple((point[0], point[1]) for point in xyz[::step]
                           if isinstance(point, list) and len(point) == 3
                           and all(type(v) in (int, float) and math.isfinite(v) for v in point))
            if not points:
                return (), "当前帧无有效坐标，等待下一帧。"
            return points, f"帧 {frame_id} · 显示 {len(points)} 点 · 全帧 {values.get('points_count', '—')} 点"

        yield "point_cloud", read_preview


def check_server(ip: str = DEFAULT_IP, port: int = DEFAULT_PORT, include_rear_lidar: bool = True) -> dict:
    """返回服务与机型实测值；阈值由测试计划判定。"""
    try:
        state = _state(ip, port)
        runtime = state.get("runtime") or {}
        devices = list(_devices(state))
        enabled = [d for d in devices if d.get("enabled") is True]
        active = sum((d.get("service") or {}).get("ActiveState") == "active" for d in enabled)
        scoped = [d for d in enabled if include_rear_lidar or d.get("name") != REAR_LIDAR_DEVICE]
        scoped_active = sum((d.get("service") or {}).get("ActiveState") == "active" for d in scoped)
        faults = runtime.get("faults")
        return {
            "model": runtime.get("model"),
            "body_model": runtime.get("model"),
            "model_source": runtime.get("model_source"),
            "service_address": _base_url(ip, port) + "/",
            "config_path": runtime.get("config_path"),
            "service_summary": f"{active} / {len(enabled)}" if devices else None,
            "required_service_summary": f"{scoped_active} / {len(scoped)}" if devices else None,
            "device_summary": f"已启用 {len(enabled)} / 总计 {len(devices)}" if devices else None,
            "fault_count": len(faults) if isinstance(faults, list) else None,
            "active_services": active,
            "enabled_services": len(enabled),
            "runtime_errors": len(runtime.get("errors") or []),
        }
    except WafflemakerError as exc:
        return {"message": str(exc)}


def check_configuration(ip: str = DEFAULT_IP, port: int = DEFAULT_PORT,
                        device: str = "") -> dict:
    """返回设备的磁盘配置项；指定 device 时只返回该设备，避免报告混杂。"""
    requested_device = str(device or "").strip()
    try:
        result = {}
        for item in _devices(_state(ip, port)):
            name = item.get("name")
            if not name or (requested_device and name != requested_device):
                continue
            service = item.get("service") or {}
            active, substate = service.get("ActiveState"), service.get("SubState")
            result[name] = {
                **(item.get("declared") or {}),
                "device_name_readback": name,
                "service_state": f"{active} ({substate})" if active and substate else active,
            }
        return result
    except WafflemakerError as exc:
        return {"message": str(exc)}


def _interface_has_ip(adapter: Dict[str, Any]) -> bool:
    """判断网卡是否至少存在一个非空 IP 地址。"""
    addresses = []
    for key in ("ipv4", "ipv6"):
        value = adapter.get(key)
        addresses.extend(value if isinstance(value, list) else [value])
    for address in addresses:
        if not isinstance(address, str):
            continue
        try:
            parsed = ipaddress.ip_interface(address.strip())
        except ValueError:
            continue
        if not parsed.ip.is_unspecified:
            return True
    return False


def read_board_info(interface: str = "", ip: str = DEFAULT_IP, port: int = DEFAULT_PORT) -> dict:
    """读取 Wafflemaker 板端信息；指定网卡时只返回该网卡的数据。

    本函数不做 link/地址的业务判定；要读取哪些字段以及期望状态由计划配置决定。
    未指定 ``interface`` 时保留完整板端信息接口，供系统信息等旧计划兼容使用。
    """
    requested_interface = str(interface or "").strip()
    try:
        system = _state(ip, port).get("system") or {}
        interfaces = (system.get("network") or {}).get("interfaces") or []
        interface_map = {
            item["name"]: item for item in interfaces if item.get("name")
        }

        # 计划填写网卡名时，报告和界面只展示这一张网卡，避免返回所有接口。
        if requested_interface:
            adapter = interface_map.get(requested_interface)
            if adapter is None:
                return {
                    "read_ok": bool(system),
                    "interface": requested_interface,
                    "interface_found": False,
                    "has_ip": False,
                    "message": f"Wafflemaker 未返回网卡 {requested_interface}",
                }
            return {
                "read_ok": bool(system),
                "interface": requested_interface,
                "interface_found": True,
                **adapter,
                "has_ip": _interface_has_ip(adapter),
            }

        network = {
            **(system.get("network") or {}),
            "interfaces": interface_map,
        }
        return {**system, "network": network, "read_ok": bool(system)}
    except WafflemakerError as exc:
        return {"read_ok": False, "interface": requested_interface,
                "interface_found": False, "message": str(exc)}


def check_system(ip: str = DEFAULT_IP, port: int = DEFAULT_PORT) -> dict:
    """读取板端 CPU、内存、系统负载、运行时长及系统版本。"""
    info = read_board_info(ip=ip, port=port)
    if not info.get("read_ok"):
        return {"read_ok": False, "message": info.get("message", "未读取到板端系统信息")}
    system = info
    used, total = system.get("memory_used_bytes"), system.get("memory_total_bytes")
    memory_ok = isinstance(used, (int, float)) and isinstance(total, (int, float)) and 0 <= used <= total and total > 0
    return {
        **system,
        "memory_used_pct": 100 * used / total if memory_ok else None,
    }


def check_network(ip: str = DEFAULT_IP, port: int = DEFAULT_PORT) -> dict:
    """按接口名称读取板端链路状态和地址。"""
    info = read_board_info(ip=ip, port=port)
    interfaces = ((info.get("network") or {}).get("interfaces") or {})
    return {
        "read_ok": bool(info.get("read_ok") and interfaces),
        "interfaces": interfaces,
        "message": info.get("message", ""),
    }


def check_network_interface(interface: str, ip: str = DEFAULT_IP, port: int = DEFAULT_PORT) -> dict:
    """兼容旧计划：返回指定网卡的原始状态，不附加业务判定。"""
    info = read_board_info(interface=interface, ip=ip, port=port)
    if not info.get("interface_found"):
        return {"interface": interface, "has_ip": False,
                "message": info.get("message") or f"Wafflemaker 未返回网卡 {interface}"}
    keys = ("interface", "name", "link", "ipv4", "ipv6", "mac", "mtu",
            "rx_bytes", "rx_bytes_per_second", "tx_bytes", "tx_bytes_per_second",
            "speed_mbps", "has_ip")
    return {key: info.get(key) for key in keys}


def _connect_board(client, ip, ssh_port, username, ssh_password):
    password = ssh_password or os.environ.get("CHASSIS_SSH_PASSWORD") or None
    client.load_system_host_keys()
    client.connect(hostname=ip, port=ssh_port, username=username,
                   password=password, allow_agent=password is None, look_for_keys=password is None,
                   timeout=5, banner_timeout=5, auth_timeout=5, channel_timeout=5)


def _board_ssh_failure(exc, ip, ssh_port, username, operation):
    import paramiko

    if isinstance(exc, paramiko.BadHostKeyException):
        return {"message": f"{ip}:{ssh_port} 的 SSH 主机密钥与已保存记录不符，请核对板端身份"}
    if isinstance(exc, paramiko.AuthenticationException):
        message = f"板端 SSH 认证失败，请核对 {username} 的密码或密钥"
    elif isinstance(exc, paramiko.SSHException) and str(exc) == "No authentication methods available":
        message = f"板端 SSH 没有可用的认证凭据，请输入 {username} 的密码或配置 SSH 密钥"
    elif isinstance(exc, paramiko.SSHException) and str(exc).endswith("not found in known_hosts"):
        return {"message": f"请先运行 ssh -p {ssh_port} {username}@{ip}，核对板端指纹并保存 SSH 主机密钥"}
    else:
        return {"message": f"无法通过 {operation} {ip}:{ssh_port}（{exc}）"}
    return {"message": message, "password_required": True,
            "password_prompt": {"argument": "ssh_password", "title": "板端 SSH 密码"}}


def check_required_files(ip: str = DEFAULT_IP, ssh_user: str = "", ssh_port: int = 22,
                         ssh_password: Optional[str] = None) -> dict:
    """只查询板端文件属性，不读取内容；None 表示未能确认，而非不存在。"""
    paths = {"bt_navigation_manager_exists": "/etc/default/bt-navigation-manager",
             "lightning_exists": "/etc/default/lightning"}
    result = dict.fromkeys(paths)
    username = ssh_user.strip()
    if not username:
        return {**result, "message": "未配置板端 SSH 用户名，请填写计划变量 chassis_ssh_user。"}

    try:
        import paramiko
    except ImportError:
        return {**result, "message": "缺少 Paramiko，无法检查板端文件。"}

    issues = []
    try:
        with paramiko.SSHClient() as client:
            _connect_board(client, ip, ssh_port, username, ssh_password)
            with client.open_sftp() as sftp:
                sftp.get_channel().settimeout(5)
                for key, path in paths.items():
                    try:
                        mode = sftp.stat(path).st_mode
                        if mode is None:
                            issues.append(f"{path}：板端未返回文件类型")
                        else:
                            result[key] = stat.S_ISREG(mode)
                            if not result[key]:
                                issues.append(f"{path}：不是普通文件")
                    except FileNotFoundError:
                        result[key] = False
                        issues.append(f"{path}：不存在")
                    except (OSError, EOFError, paramiko.SSHException) as exc:
                        issues.append(f"{path}：无法检查（{exc}）")
    except (OSError, EOFError, paramiko.SSHException) as exc:
        failure = _board_ssh_failure(exc, ip, ssh_port, username, "SSH/SFTP 检查")
        issues.append(failure.pop("message"))
        result.update(failure)
    result["message"] = "；".join(issues) if issues else "两个板端文件均存在"
    return result


def check_wwan_connectivity(ip: str = DEFAULT_IP, ssh_user: str = "", ssh_port: int = 22,
                            target_ipv4: str = "1.1.1.1", ssh_password: Optional[str] = None) -> dict:
    """从板端通过 wwan0 探测目标 IPv4。None 表示未能完成探测。"""
    result = {"interface": "wwan0", "target_ipv4": target_ipv4, "reachable": None, "exit_code": None}
    try:
        target = ipaddress.IPv4Address(target_ipv4.strip())
    except ValueError:
        return {**result, "message": "请在计划变量 chassis_wwan_probe_ipv4 中填写有效的 IPv4 地址。"}
    result["target_ipv4"] = str(target)
    username = ssh_user.strip()
    if not username:
        return {**result, "message": "未配置板端 SSH 用户名，请填写计划变量 chassis_ssh_user。"}

    try:
        import paramiko
    except ImportError:
        return {**result, "message": "缺少 Paramiko，无法从板端执行 wwan0 探测。"}

    try:
        with paramiko.SSHClient() as client:
            _connect_board(client, ip, ssh_port, username, ssh_password)
            # 目标已转为 IPv4 字面量，接口固定为 wwan0。
            _, stdout, _ = client.exec_command(f"ping -n -I wwan0 -c 1 -w 5 {target}", timeout=7)
            channel = stdout.channel
            deadline = time.monotonic() + 7
            while not channel.exit_status_ready():
                if time.monotonic() >= deadline:
                    return {**result, "message": "等待板端 wwan0 探测结果超时。"}
                time.sleep(0.05)
            exit_code = channel.recv_exit_status()
            error = channel.recv_stderr(1024).decode("utf-8", errors="replace").strip() \
                if channel.recv_stderr_ready() else ""
    except (OSError, EOFError, paramiko.SSHException) as exc:
        return {**result, **_board_ssh_failure(exc, ip, ssh_port, username, "SSH 执行 wwan0 探测，板端")}

    if exit_code == 0:
        return {**result, "reachable": True, "exit_code": exit_code,
                "message": f"wwan0 已收到 {target} 的 ICMP 回应"}
    if exit_code == 1 and not error:
        return {**result, "reachable": False, "exit_code": exit_code,
                "message": f"wwan0 未在 5 秒内收到 {target} 的 ICMP 回应"}
    message = f"板端 wwan0 探测失败（退出码 {exit_code}）"
    if error:
        message += f"：{error}"
    return {**result, "exit_code": exit_code, "message": message}


def read_rk3588_sn(ip: str = DEFAULT_IP, ssh_user: str = "", ssh_port: int = 22,
                   ssh_password: Optional[str] = None) -> dict:
    """通过 SSH 读取板端 RK3588 设备树序列号，仅记录不判定；空字符串表示未读到。"""
    result = {"rk3588_sn": ""}
    username = ssh_user.strip()
    if not username:
        return {**result, "message": "未配置板端 SSH 用户名，请填写计划变量 chassis_ssh_user。"}

    try:
        import paramiko
    except ImportError:
        return {**result, "message": "缺少 Paramiko，无法读取板端 RK3588 SN。"}

    try:
        with paramiko.SSHClient() as client:
            _connect_board(client, ip, ssh_port, username, ssh_password)
            _, stdout, stderr = client.exec_command(
                "tr -d '\\0' < /proc/device-tree/serial-number && echo", timeout=5)
            output = stdout.read().decode("utf-8", errors="replace").strip()
            error = stderr.read().decode("utf-8", errors="replace").strip()
    except (OSError, EOFError, paramiko.SSHException) as exc:
        return {**result, **_board_ssh_failure(exc, ip, ssh_port, username, "SSH 读取 RK3588 SN，板端")}

    if not output:
        return {**result, "message": f"板端未返回 RK3588 SN{'：' + error if error else ''}"}
    return {"rk3588_sn": output, "message": f"RK3588 SN：{output}"}


# 每路配置身份独立匹配，不能用前雷达 IMU 替代后雷达 IMU。
_STREAMS = {
    "camera_rgb": (FRONT_CAMERA_DEVICE, "camera", 0, "rgb"),
    "camera_depth": (FRONT_CAMERA_DEVICE, "camera", 0, "depth"),
    "front_imu": ("robosense_lidar_sensor_front", "imu", 0, None),
    "rear_imu": (REAR_LIDAR_DEVICE, "imu", 1, None),
    "odometry": ("odometry_sensor", "odometry", 0, None),
    **{f"sonar_{i}": ("sonar_sensor", "range", i, None) for i in range(4)},
    "battery_status": ("battery_device", "battery_status", 0, None),
}


def _live(sample):
    return bool(sample) and not any(sample.get(flag) for flag in ("stale", "timed_out", "timeout"))


def _stream_samples(state, streams):
    results = {}
    if (state.get("telemetry") or {}).get("state") != "RUNNING":
        return results
    for key, (device_name, sensor, instance, kind) in streams.items():
        device = _device(state, device_name) or {}
        channel = next((c for c in device.get("channels", [])
                        if c.get("supported") is True and c.get("sensor") == sensor
                        and c.get("instance_id") == instance and (kind is None or c.get("kind") == kind)), None)
        sample = _find_sample(state, channel) if device.get("enabled") and channel else None
        if _live(sample):
            results[key] = sample
    return results


def _camera_values(values):
    result = dict(values)
    width, height = values.get("width"), values.get("height")
    if type(width) is int and type(height) is int and width > 0 and height > 0:
        result["resolution"] = f"{width}×{height}"
        invalid = values.get("invalid_pixels")
        if values.get("valid_pixels") is None and type(invalid) is int and 0 <= invalid <= width * height:
            result["valid_pixels"] = width * height - invalid
    return result


def check_selected_telemetry(streams: list, ip: str = DEFAULT_IP, port: int = DEFAULT_PORT,
                             wait_s: float = 5.0, imu_device: str = "", average_field: str = "",
                             duration_s: float = 2.0) -> dict:
    """仅读取当前用例的通道。均值统计的是 HTTP 快照，采样数单独报告。"""
    if not streams or any(key not in _STREAMS for key in streams):
        return {"message": "未配置有效的 Wafflemaker 数据通道"}
    selected = {key: _STREAMS[key] for key in streams}
    if imu_device and "front_imu" in selected:
        selected["front_imu"] = (imu_device, *_STREAMS["front_imu"][1:])
    observations = []
    try:
        with _acquisition(ip, port):
            deadline = time.monotonic() + max(1.0, float(wait_s))
            averaging_until = None
            while True:
                state = _state(ip, port, timeout_s=2)
                samples = _stream_samples(state, selected)
                now = time.monotonic()
                if average_field:
                    value = (samples.get("front_imu", {}).get("values") or {}).get(average_field)
                    if type(value) in (int, float) and math.isfinite(value):
                        if averaging_until is None:
                            averaging_until = now + max(1.0, float(duration_s))
                        observations.append(value)
                    if now >= (averaging_until if averaging_until is not None else deadline):
                        break
                elif len(samples) == len(selected) or now >= deadline:
                    break
                time.sleep(0.25)
        values = {key: sample.get("values") or {} for key, sample in samples.items()}
        for key in ("camera_rgb", "camera_depth"):
            if key in values:
                values[key] = _camera_values(values[key])
        result = {**{key: key in samples for key in selected}, "values": values}
        if average_field:
            result.update(average=math.fsum(observations) / len(observations) if len(observations) >= 2 else None,
                          observations=len(observations))
        missing = selected.keys() - samples.keys()
        if missing:
            result["message"] = "未收到有效数据流：" + "、".join(sorted(missing))
        return result
    except WafflemakerError as exc:
        return {"message": str(exc)}


def check_telemetry(ip: str = DEFAULT_IP, port: int = DEFAULT_PORT, wait_s: float = 5.0,
                    include_rear_lidar: bool = True) -> dict:
    """返回各路数据流状态，以及按实际检测结果生成的总数摘要。"""
    streams = {key: info for key, info in _STREAMS.items() if include_rear_lidar or key != "rear_imu"}
    try:
        with _acquisition(ip, port):
            deadline = time.monotonic() + max(1.0, float(wait_s))
            while True:
                state = _state(ip, port, timeout_s=2)
                samples = _stream_samples(state, streams)
                if len(samples) == len(streams) or time.monotonic() >= deadline:
                    valid_streams = len(samples)
                    telemetry = state.get("telemetry") or {}
                    observed = telemetry.get("sensors") or []
                    updating = sum(_live(sample) for sample in observed) if telemetry.get("state") == "RUNNING" else 0
                    measurements = {key: sample.get("values") or {} for key, sample in samples.items()}
                    for key in ("camera_rgb", "camera_depth"):
                        if key in measurements:
                            measurements[key] = _camera_values(measurements[key])
                    return {**{key: key in samples for key in streams},
                            "values": measurements,
                            "acquisition_state": (state.get("acquisition") or {}).get("state"),
                            "observed_streams_summary": f"{updating} / {len(observed)}",
                            "valid_streams": valid_streams,
                            "message": f"有效数据流 {valid_streams} / {len(streams)}"}
                time.sleep(0.25)
    except WafflemakerError as exc:
        return {"message": str(exc)}


def check_sonar_distance(channel: int, ip: str = DEFAULT_IP, port: int = DEFAULT_PORT,
                         wait_s: float = 5.0) -> dict:
    """读取指定超声波探头的有效测距，单位 m。"""
    key = f"sonar_{channel}"
    if key not in _STREAMS:
        return {"message": f"无效的超声波探头通道 {channel}"}
    streams = {key: _STREAMS[key]}
    try:
        with _acquisition(ip, port):
            # 文档中的通道刷新率为 2 Hz，留时间让测距刷新后再读取。
            time.sleep(1.0)
            deadline = time.monotonic() + max(0.0, float(wait_s))
            while True:
                state = _state(ip, port, timeout_s=2)
                sample = _stream_samples(state, streams).get(key) or {}
                distance = (sample.get("values") or {}).get("range")
                if type(distance) in (int, float) and math.isfinite(distance) and distance > 0:
                    return {"range_m": distance}
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.25)
    except WafflemakerError as exc:
        return {"message": str(exc)}
    return {"message": f"超声波雷达 range#{channel} 未收到有效测距数据"}


def check_motor_feedback(ip: str = DEFAULT_IP, port: int = DEFAULT_PORT, wait_s: float = 3.0) -> dict:
    """读取左右轮各自的通信反馈与故障码。"""
    try:
        with _acquisition(ip, port):
            deadline = time.monotonic() + max(1.0, float(wait_s))
            while True:
                state = _state(ip, port, timeout_s=2)
                record = next((d for d in (state.get("wheel_telemetry") or {}).get("devices", [])
                               if d.get("name") == "wheels"), {})
                if (record.get("available") is True and record.get("fresh") is True) or time.monotonic() >= deadline:
                    break
                time.sleep(0.25)
            wheels = {w.get("side"): w for w in record.get("wheels", [])}
            flags = record.get("flags") or {}
            enabled = flags.get("enabled") if record.get("fresh") is True else None
            drive_state = flags.get("drive_state")
            status = {True: "Enabled", False: "Disabled"}.get(enabled) if isinstance(enabled, bool) else None
            if record.get("fresh") is True and drive_state == 2:
                status = "Fault"
            values = {"drive_state": status}
            for side in ("left", "right"):
                wheel = wheels.get(side, {})
                fresh = record.get("fresh") is True and wheel.get("fresh") is True
                values[f"{side}_comm_ok"] = wheel.get("comm_ok") if fresh else None
                for key in ("voltage", "current", "temperature", "velocity_mps", "target_mps", "fault_code"):
                    metric = (wheel.get("metrics") or {}).get(key) or {}
                    values[f"{side}_{key}"] = metric.get("value") if fresh and metric.get("valid") is True else None
            return values
    except WafflemakerError as exc:
        return {"message": str(exc)}


def check_motion_safety(ip: str = DEFAULT_IP, port: int = DEFAULT_PORT) -> dict:
    """读取控制状态和速度限制，不发送运动指令。"""
    try:
        motion = _state(ip, port).get("motion") or {}
        return {key: motion.get(key) for key in ("available", "mode_available", "drive_mode", "manual_owned",
                                                 "limits_valid", "limits")}
    except WafflemakerError as exc:
        return {"message": str(exc)}


def record_manual_observations(observations: dict) -> dict:
    """报告人工观测，不连接控制或导航接口；空输入不冒充实测值。"""
    if not isinstance(observations, dict):
        return {"message": "人工观测参数必须是 JSON 对象"}
    values = {key: value for key, value in observations.items() if value is not None and value != ""}
    return {"observations": values, "message": "数据来源：人工录入" if values else "本次未录入人工观测"}


def _frame_stats(frame):
    values = frame.get("values") or {}
    total, valid, invalid = (values.get(k) for k in ("points_count", "valid_points", "invalid_points"))
    counts_ok = (all(type(v) is int and v >= 0 for v in (total, valid, invalid))
                 and total == valid + invalid)
    lower, upper = values.get("bounds_min"), values.get("bounds_max")
    preview_points = values.get("xyz")
    bounds_ok = (all(isinstance(b, list) and len(b) == 3 and
                     all(type(v) in (int, float) and math.isfinite(v) for v in b) for b in (lower, upper))
                 and all(lo <= hi for lo, hi in zip(lower, upper)))
    return {
        "points_count": total if counts_ok else None,
        "valid_points": valid if counts_ok else None,
        "invalid_points": invalid if counts_ok else None,
        "invalid_ratio": invalid / total if counts_ok and total > 0 else None,
        "received_preview_points": len(preview_points) if isinstance(preview_points, list) else None,
        "counts_valid": counts_ok,
        "bounds_valid": bounds_ok,
        "bounds_min": lower if bounds_ok else None,
        "bounds_max": upper if bounds_ok else None,
    }


def _cloud_summary(frames):
    summary = {"frames": len(frames)}
    if not frames:
        return summary
    for key, aggregate in (("points_count", min), ("valid_points", min), ("received_preview_points", min),
                           ("invalid_points", max), ("invalid_ratio", max)):
        values = [frame[key] for frame in frames]
        summary[key] = aggregate(values) if all(v is not None for v in values) else None
    for key in ("bounds_valid", "counts_valid"):
        summary[key] = all(frame[key] for frame in frames)
    if summary["bounds_valid"]:
        for i, axis in enumerate("xyz"):
            summary[f"{axis}_min_m"] = min(frame["bounds_min"][i] for frame in frames)
            summary[f"{axis}_max_m"] = max(frame["bounds_max"][i] for frame in frames)
            summary[f"{axis}_range_m"] = [summary[f"{axis}_min_m"], summary[f"{axis}_max_m"]]
    return summary


def _request_sensor_frame(ip, port, path, sample, generation, since):
    query = {"vid": sample["vid"], "pid": sample["pid"],
             "instance": sample["instance_id"], "stream": sample["stream_id"]}
    if generation:
        query["generation"] = generation
    if since:
        query["since"] = since
    frame = _request(ip, port, path + "?" + urlencode(query), timeout_s=2, allow_missing=True)
    return frame if _live(frame) else {}


def _read_cloud_frame(ip, port, state, device, generation, since):
    item = _device(state, device) or {}
    channel = next((c for c in item.get("channels", [])
                    if c.get("sensor") == "point_cloud" and c.get("supported")), None)
    sample = _find_sample(state, channel) if channel else None
    if not _live(sample) or sample.get("stream_id") is None:
        return {}
    return _request_sensor_frame(ip, port, "/api/cloud-frame", sample, generation, since)


def check_point_cloud(device: str, ip: str = DEFAULT_IP, port: int = DEFAULT_PORT,
                      duration_s: float = 8.0, preview_points: int = 2000) -> dict:
    """收集采样窗口内的新鲜点云帧，输出最差点数/比例供计划判定。"""
    frames = {}
    try:
        with _point_cloud_acquisition(device, ip, port, preview_points) as lease:
            deadline = time.monotonic() + max(1.0, float(duration_s))
            generation = None
            since = ""
            while time.monotonic() < deadline:
                state = _state(ip, port, timeout_s=2)
                acquisition = state.get("acquisition") or {}
                if acquisition.get("device") != device or not acquisition.get("enabled"):
                    if not lease:
                        raise WafflemakerError("点云采集已关闭或已切换雷达")
                    time.sleep(0.2)
                    continue
                current_generation = acquisition.get("generation")
                if generation != current_generation:
                    frames.clear()
                    since = ""
                    generation = current_generation
                frame = _read_cloud_frame(ip, port, state, device, generation, since)
                frame_id = frame.get("frame_id")
                if frame_id and not frame.get("unchanged"):
                    since = str(frame_id)
                    frames.setdefault(since, _frame_stats(frame))
                time.sleep(0.25)
        result = _cloud_summary(list(frames.values()))
        if not frames:
            result["message"] = f"{device} 未收到新鲜点云帧，请检查采集状态、雷达供电和网络"
        return result
    except WafflemakerError as exc:
        return {"message": str(exc)}
