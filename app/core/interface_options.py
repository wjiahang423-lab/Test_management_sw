"""计划设置中的产线/工位/产品系列下拉选项。

选项内容来自 ``config/interface_options.yaml``，现场可直接修改该文件，
无需改代码或重新打包。文件缺失或格式错误时回退到内置默认值。
"""
import os

from .paths import BASE_DIR, BUNDLE_DIR

# 优先读取程序目录下的可编辑配置；打包运行时回退到 _internal 内的内置配置。
CONFIG_FILES = [
    os.path.join(BASE_DIR, "config", "interface_options.yaml"),
    os.path.join(BUNDLE_DIR, "config", "interface_options.yaml"),
]

DEFAULT_OPTIONS = {
    "line_id": [
        {"label": "头部分装线", "value": 101},
        {"label": "腰部分装线", "value": 102},
        {"label": "总装", "value": 104},
        {"label": "底盘分装线", "value": 103},
    ],
    "station_id": [
        {"label": "工位1", "value": 1},
        {"label": "工位2", "value": 2},
    ],
    "series_id": [
        {"label": "质检", "value": 1},
        {"label": "小睦商服", "value": 2},
        {"label": "预留1", "value": 3},
        {"label": "预留2", "value": 4},
    ],
}


def _normalize_items(items):
    """把 YAML 列表规范为 [{label, value}]，丢弃无效项。"""
    result = []
    if not isinstance(items, list):
        return result
    for item in items:
        if isinstance(item, dict):
            label = str(item.get("label", "")).strip()
            value = item.get("value")
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            label, value = str(item[0]).strip(), item[1]
        else:
            continue
        if not label or value is None or value == "":
            continue
        result.append({"label": label, "value": value})
    return result


def load_interface_options():
    """读取下拉选项，返回 {line_id/station_id/series_id: [{label, value}]}。"""
    options = {key: [dict(item) for item in items]
               for key, items in DEFAULT_OPTIONS.items()}
    for config_file in CONFIG_FILES:
        try:
            import yaml
            with open(config_file, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            if isinstance(data, dict):
                for key in options:
                    if key in data:
                        items = _normalize_items(data[key])
                        if items:
                            options[key] = items
            break
        except Exception:
            continue
    return options
