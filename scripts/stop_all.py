"""StoryForge 一键停止器：关闭 SSH 隧道、配音服务、H3 视频服务与本地 Web 服务。

由纯 ASCII 的 ``stop_all.bat`` 调用（约定同 ``start_all.bat``）。

只结束**归属于本项目**的进程，判定依据双重校验（端口 + 进程身份）：

- 隧道：监听 LLM 本地端口的进程，且映像名以 ``ssh`` 开头；
- 配音服务：监听 VoxCPM2 端口的进程，且命令行包含 ``inference_server.py``；
- ComfyUI：监听 8188 的进程，且命令行包含 ``comfyui``；
- h3_api：监听 8200 的进程，且命令行包含 ``h3_server.py``；
- Web 服务：监听 8000–8029 的进程，且映像名为 ``python*``、命令行包含
  ``storyforge`` / ``launcher.py`` / ``boot_all.py`` / ``uvicorn``。

任一条件不满足都不动手，避免误杀同端口的其他程序。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

_WEB_PORTS = range(8000, 8030)  # 与 app.main 的端口探测范围一致
_OWN_MARKERS = ("storyforge", "launcher.py", "boot_all.py", "uvicorn")
_VOICE_MARKERS = ("inference_server.py",)
_DEFAULT_VOICE_PORT = 8100
_COMFY_MARKERS = ("comfyui",)
_DEFAULT_COMFY_PORT = 8188
_H3_MARKERS = ("h3_server.py",)
_DEFAULT_H3_PORT = 8200

_CREATE_NO_WINDOW = 0x08000000


def _setup_output_encoding() -> None:
    """让中文在控制台不乱码。"""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # pragma: no cover
            pass


def _run(cmd: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess:
    """执行命令（不经 shell）。"""
    kwargs: dict = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    try:
        return subprocess.run(cmd, **kwargs)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return subprocess.CompletedProcess(cmd, returncode=-1, stdout="", stderr=str(exc))


def _read_json(path: Path) -> dict:
    """读取 JSON；失败返回空字典。"""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _listening_pids(ports: list[int] | range) -> dict[int, int]:
    """返回 ``{端口: PID}``（仅 LISTENING）。"""
    wanted = {int(p) for p in ports}
    result: dict[int, int] = {}
    proc = _run(["netstat", "-ano", "-p", "TCP"], timeout=25)
    pattern = re.compile(r":(\d+)\s+\S+\s+LISTENING\s+(\d+)", re.IGNORECASE)
    for line in (proc.stdout or "").splitlines():
        match = pattern.search(line)
        if not match:
            continue
        port, pid = int(match.group(1)), int(match.group(2))
        if port in wanted and pid > 0:
            result[port] = pid
    return result


def _pid_image(pid: int) -> str:
    """返回进程映像名（小写）。"""
    proc = _run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], timeout=20)
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if line.startswith('"'):
            return line.split('","')[0].strip('"').lower()
    return ""


def _pid_cmdline(pid: int) -> str:
    """返回进程命令行（取不到返回空串）。"""
    script = (
        f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}')"
        ".CommandLine"
    )
    proc = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout=25)
    return (proc.stdout or "").strip()


def _kill(pid: int) -> bool:
    """强制结束进程树。"""
    proc = _run(["taskkill", "/PID", str(pid), "/F", "/T"], timeout=25)
    return proc.returncode == 0


def _confirm(assume_yes: bool) -> bool:
    """确认是否执行停止操作。"""
    if assume_yes:
        return True
    try:
        answer = input("即将停止上述进程，确认继续？[Y/n] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer in ("", "y", "yes")


def _llm_local_port() -> int:
    """从配置推断 LLM 本地端口（隧道入口）。"""
    tunnel = _read_json(_PROJECT_ROOT / "config" / "tunnel.json")
    if tunnel.get("local_port"):
        return int(tunnel["local_port"])
    cfg = _read_json(_PROJECT_ROOT / "config" / "config.json")
    base_url = str(cfg.get("llm_base_url") or "")
    match = re.match(r"^https?://(?:127\.0\.0\.1|localhost)(?::(\d+))?", base_url)
    return int(match.group(1)) if (match and match.group(1)) else 8080


def _voice_port() -> int:
    """从配置推断配音服务端口（VoxCPM2）。"""
    tunnel = _read_json(_PROJECT_ROOT / "config" / "tunnel.json")
    if tunnel.get("voice_port"):
        return int(tunnel["voice_port"])
    cfg = _read_json(_PROJECT_ROOT / "config" / "config.json")
    base_url = str(cfg.get("voice_base_url") or "")
    match = re.match(r"^https?://(?:127\.0\.0\.1|localhost)(?::(\d+))?", base_url)
    return int(match.group(1)) if (match and match.group(1)) else _DEFAULT_VOICE_PORT


def _tunnel_port(key: str, default: int) -> int:
    """从 ``config/tunnel.json`` 读取端口（缺失时回退默认值）。"""
    tunnel = _read_json(_PROJECT_ROOT / "config" / "tunnel.json")
    value = tunnel.get(key)
    try:
        return int(value) if value else default
    except (TypeError, ValueError):
        return default


def _collect_marked(
    targets: list[tuple[str, int, str]],
    name: str,
    port: int,
    markers: tuple[str, ...],
) -> None:
    """把「端口被监听且命令行命中标记」的进程加入待停列表（否则打印跳过原因）。"""
    pid = _listening_pids([port]).get(port)
    if pid is None:
        print(f"[{name}] 端口 {port} 无监听进程，已停止")
        return
    cmdline = _pid_cmdline(pid).lower()
    if any(marker in cmdline for marker in markers):
        targets.append((name, pid, f"127.0.0.1:{port}"))
    else:
        print(f"[{name}] 端口 {port} 被 PID {pid} 占用，非本项目服务，跳过")


def main() -> int:
    """停止隧道与 Web 服务。

    Returns:
        进程退出码（0 表示没有遗留进程）。
    """
    _setup_output_encoding()
    assume_yes = any(arg in ("-y", "--yes") for arg in sys.argv[1:])

    print("=" * 60)
    print("   StoryForge 一键停止")
    print("=" * 60)
    print()

    targets: list[tuple[str, int, str]] = []

    # --- SSH 隧道 ---
    tunnel_port = _llm_local_port()
    pid = _listening_pids([tunnel_port]).get(tunnel_port)
    if pid is None:
        print(f"[隧道] 端口 {tunnel_port} 无监听进程，已停止")
    elif _pid_image(pid).startswith("ssh"):
        targets.append(("SSH 隧道", pid, f"127.0.0.1:{tunnel_port}"))
    else:
        print(f"[隧道] 端口 {tunnel_port} 被 {_pid_image(pid)}（PID {pid}）占用，非本项目，跳过")

    # --- 配音服务（VoxCPM2） ---
    voice_port = _voice_port()
    pid = _listening_pids([voice_port]).get(voice_port)
    if pid is None:
        print(f"[配音] 端口 {voice_port} 无监听进程，已停止")
    else:
        cmdline = _pid_cmdline(pid).lower()
        if any(marker in cmdline for marker in _VOICE_MARKERS):
            targets.append(("配音服务", pid, f"127.0.0.1:{voice_port}"))
        else:
            print(f"[配音] 端口 {voice_port} 被 PID {pid} 占用，非 VoxCPM2，跳过")

    # --- H3 视频服务（ComfyUI + h3_api） ---
    _collect_marked(
        targets, "ComfyUI", _tunnel_port("comfy_port", _DEFAULT_COMFY_PORT), _COMFY_MARKERS
    )
    _collect_marked(
        targets, "h3_api", _tunnel_port("h3_port", _DEFAULT_H3_PORT), _H3_MARKERS
    )

    # --- Web 服务 ---
    listening = _listening_pids(_WEB_PORTS)
    web_found = False
    for port, pid in sorted(listening.items()):
        image = _pid_image(pid)
        if not image.startswith("python"):
            continue
        cmdline = _pid_cmdline(pid).lower()
        if not any(marker in cmdline for marker in _OWN_MARKERS):
            continue
        targets.append(("Web 服务", pid, f"端口 {port}"))
        web_found = True
    if not web_found:
        print(f"[服务] {_WEB_PORTS.start}-{_WEB_PORTS.stop - 1} 端口无 StoryForge 进程，已停止")

    if not targets:
        print()
        print("没有需要停止的进程。")
        return 0

    print()
    print("将停止以下进程：")
    for name, pid, where in targets:
        print(f"  - {name}（PID {pid}，{where}）")
    print()

    if not _confirm(assume_yes):
        print("已取消，未做任何改动。")
        return 0

    failed = 0
    for name, pid, where in targets:
        ok = _kill(pid)
        print(f"  {'[已停止]' if ok else '[失败]'} {name}（PID {pid}）")
        failed += 0 if ok else 1

    print()
    print("完成。" if failed == 0 else f"有 {failed} 个进程停止失败，可用任务管理器手动结束。")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
