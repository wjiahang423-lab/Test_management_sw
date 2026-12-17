#!/bin/bash
set -eu

if [[ ${1:-} == --help ]]; then
    printf '用法：%s [--no-ethercat] [程序参数...]\n' "$0"
    printf '%s\n' '默认通过 sudo 获取 EtherCAT 原始网口权限。加 --no-ethercat 可直接启动软件。'
    printf '%s\n' '从没有交互终端的桌面程序启动时，会打开独立终端用于 sudo 授权。'
    exit 0
fi

if (( EUID == 0 )); then
    printf '%s\n' '请在当前桌面用户的终端直接运行此脚本，由脚本处理 EtherCAT 授权。' >&2
    exit 1
fi

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
project_python="$PWD/.venv/bin/python"
if [[ ! -x "$project_python" ]]; then
    printf '找不到项目虚拟环境的 Python：%s\n' "$project_python" >&2
    exit 1
fi

if [[ ${1:-} == --no-ethercat ]]; then
    shift
    exec "$project_python" "$PWD/main.py" "$@"
fi

if [[ ! -x /usr/bin/sudo || ! -x /usr/bin/setpriv ]]; then
    printf '%s\n' 'EtherCAT 启动需要 sudo 和 setpriv（util-linux）。可用 --no-ethercat 直接启动软件。' >&2
    exit 1
fi

# sudo 从控制终端读取密码。Code Runner 的输出面板没有控制终端。
if ! ( : </dev/tty ) 2>/dev/null; then
    if [[ -z ${TMS_LAUNCHED_IN_TERMINAL:-} && -n ${DISPLAY:-}${WAYLAND_DISPLAY:-} ]]; then
        launcher="$PWD/${BASH_SOURCE[0]##*/}"
        terminal_command=(/usr/bin/env TMS_LAUNCHED_IN_TERMINAL=1 /bin/bash "$launcher" "$@")
        if command -v x-terminal-emulator >/dev/null 2>&1; then
            printf '%s\n' '请在新打开的终端输入 sudo 密码。'
            exec x-terminal-emulator -e "${terminal_command[@]}"
        fi
        if command -v gnome-terminal >/dev/null 2>&1; then
            printf '%s\n' '请在新打开的终端输入 sudo 密码。'
            exec gnome-terminal --wait -- "${terminal_command[@]}"
        fi
    fi
    printf '%s\n' '无法打开交互终端。请在 VS Code 中启用 Code Runner: Run In Terminal，再运行此脚本。' >&2
    exit 1
fi

# 以桌面用户运行。PySOEM 打开原始网口并设置网口标志需要这两项权限。
desktop_user=$(id -un)
exec /usr/bin/sudo -u root \
    --preserve-env=DISPLAY,WAYLAND_DISPLAY,XAUTHORITY,XDG_RUNTIME_DIR,XDG_SESSION_TYPE,DBUS_SESSION_BUS_ADDRESS,QT_QPA_PLATFORM \
    -- /usr/bin/setpriv --reuid "$(id -u)" --regid "$(id -g)" --init-groups \
    --inh-caps=-all,+net_raw,+net_admin --ambient-caps=+net_raw,+net_admin \
    -- /usr/bin/env HOME="$HOME" USER="$desktop_user" LOGNAME="$desktop_user" \
    "$project_python" "$PWD/main.py" "$@"
