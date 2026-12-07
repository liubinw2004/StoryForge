"""StoryForge 一键启动器：远程 LLM → SSH 隧道 → 本地服务。

由纯 ASCII 的 ``start_all.bat`` 调用，与 ``start.bat`` → ``scripts/launcher.py``
的约定一致：**bat 里只放 ASCII 命令，全部中文 UX 与编排逻辑放在本文件**，
避免 cmd 的 GBK 代码页把中文按错误编码解析、破坏 bat 的分词。

职责（六步，全部幂等，可重复双击）：

1. **远端 LLM**：通过 SSH 探测 GPU 主机上 ``llama-server`` 是否在跑；不在跑则
   异步下发 ``start_llm.sh``。服务器重启后 llama.cpp 不会自启，这一步就是补上它；
2. **SSH 隧道**：把远端 ``127.0.0.1:8080`` 接到本机同端口。若端口已被一条
   **失效的旧隧道**占用（进程还在、转发已断，即"假连接"），自动清掉并重建；
3. **等待就绪**：轮询本地 ``/v1/models``，直到返回 200 且模型列表非空
   （18G 模型冷加载约 2–4 分钟，期间服务返回 503 Loading model）；
4. **配音服务**：拉起本机 VoxCPM2 推理服务（端口 8100）并等模型加载完。
   仅在 ``voice_provider=voxcpm2`` 时执行；已在跑则直接复用。
   **失败不阻断出片**，仅降级为无声成片；
5. **H3 视频服务**：拉起本机 ComfyUI（端口 8188）与 ``h3_api`` 封装服务（端口 8200）。
   仅在 ``video_provider=minimax_h3`` 时执行；已在跑则直接复用。
   **失败不阻断启动**，仅提示该 provider 暂不可用；
6. **启动服务**：交给 ``app.main.run()``，与 ``start.bat`` 完全同一条启动路径。

隧道参数默认取当前生产环境，可在 ``config/tunnel.json`` 覆盖；
配音服务与 H3 服务的 Python 环境、脚本路径、端口与等待上限同样在该文件配置。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))
try:
    os.chdir(_PROJECT_ROOT)
except OSError:
    pass

# --------------------------------------------------------------------------- #
# 默认隧道参数（config/tunnel.json 可覆盖任意字段）
# --------------------------------------------------------------------------- #
DEFAULT_TUNNEL: dict = {
    "ssh_host": "hpc.vmip.com.cn",
    "ssh_port": 29902,
    "ssh_user": "ubuntu",
    "local_port": 8080,
    "remote_host": "127.0.0.1",
    "remote_port": 8080,
    "remote_llm_script": "/workspace/llamacpp/start_llm.sh",
    # 冷启动等待上限（秒）。18G GGUF 在 TITAN Xp 上实测约 2–4 分钟。
    "ready_timeout": 420,
    # 配音服务（VoxCPM2）。voice_enabled=false 或 voice_provider 非 voxcpm2 时跳过。
    "voice_enabled": True,
    "voice_python": r"E:\VoxCPM2\voxcpm2_env\python.exe",
    "voice_server_script": r"E:\VoxCPM2\voxcpm-fluent-gui\inference_server.py",
    "voice_workdir": r"E:\VoxCPM2\voxcpm-fluent-gui",
    "voice_port": 8100,
    # 模型冷加载实测约 30–90 秒。
    "voice_ready_timeout": 240,
    # MiniMax H3 视频服务（本机 ComfyUI + h3_api 封装）。
    # video_enabled=false 或 video_provider 非 minimax_h3 时整段跳过；
    # video_force=true 则无视当前 provider 一律拉起（显存够用时想随时待命可用）。
    "video_enabled": True,
    "video_force": False,
    # ComfyUI 便携包根目录（内含 python_embeded 与 ComfyUI\main.py）
    "comfy_root": (
        "F:\\第六阶段《AI短片与AI Coding》\\ASSET\\11.MinimaxH3"
        "\\MiniMaxH3\\ComfyUI_windows_portable"
    ),
    "comfy_python": "",  # 留空则用 <comfy_root>\python_embeded\python.exe
    "comfy_main": "ComfyUI\\main.py",
    "comfy_pre_args": ["-s"],
    "comfy_extra_args": ["--windows-standalone-build"],
    "comfy_port": 8188,
    "comfy_ready_timeout": 180,
    # h3_api 封装服务（E:\ai\h3_api\h3_server.py）
    "h3_python": "",  # 留空则复用本项目 .venv（已装 fastapi/uvicorn/httpx）
    "h3_server_script": r"E:\ai\h3_api\h3_server.py",
    "h3_workdir": r"E:\ai\h3_api",
    "h3_port": 8200,
    "h3_ready_timeout": 120,
}

_CREATE_NO_WINDOW = 0x08000000


# --------------------------------------------------------------------------- #
# 终端输出
# --------------------------------------------------------------------------- #
def _setup_output_encoding() -> None:
    """让中文在交互式控制台与重定向下都不乱码。"""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # pragma: no cover - 被包装的流可能不支持
            pass


def _rule(char: str = "=", width: int = 60) -> str:
    """构造分隔线。"""
    return char * width


def _pause(message: str = "按回车键退出...") -> None:
    """等待用户回车（非交互环境不阻塞）。"""
    try:
        input(message)
    except (EOFError, KeyboardInterrupt):
        pass


def _step(index: int, total: int, text: str) -> None:
    """打印一步的开始（统一格式）。"""
    print(f"[{index}/{total}] {text}")
    sys.stdout.flush()


def _detail(text: str) -> None:
    """打印步骤内的细节行（缩进）。"""
    print(f"      {text}")
    sys.stdout.flush()


# --------------------------------------------------------------------------- #
# 配置读取
# --------------------------------------------------------------------------- #
def _read_json(path: Path) -> dict:
    """读取 JSON 文件；不存在或解析失败返回空字典。"""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _load_tunnel_config() -> dict:
    """合并 ``config/tunnel.json`` 覆盖项与默认参数。"""
    cfg = dict(DEFAULT_TUNNEL)
    override = _read_json(_PROJECT_ROOT / "config" / "tunnel.json")
    for key, value in override.items():
        if key in cfg and value not in (None, ""):
            cfg[key] = value
    return cfg


def _llm_endpoint() -> tuple[str, int, str]:
    """从 ``config/config.json`` 读取 LLM 端点。

    Returns:
        ``(mode, port, base_url)``；读不到时回退到 openai + 8080。
    """
    cfg = _read_json(_PROJECT_ROOT / "config" / "config.json")
    mode = str(cfg.get("llm_mode") or "openai").strip().lower()
    base_url = str(cfg.get("llm_base_url") or "http://127.0.0.1:8080/v1").strip()
    match = re.match(r"^https?://([^/:]+)(?::(\d+))?", base_url)
    port = int(match.group(2)) if (match and match.group(2)) else 80
    return mode, port, base_url


def _base_url_is_local(base_url: str) -> bool:
    """判断 base_url 是否指向本机回环（决定是否需要 SSH 隧道）。"""
    match = re.match(r"^https?://([^/:]+)", base_url or "")
    if not match:
        return False
    return match.group(1) in ("127.0.0.1", "localhost", "::1", "[::1]")


# --------------------------------------------------------------------------- #
# 进程 / 端口工具
# --------------------------------------------------------------------------- #
def _run(cmd: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess:
    """执行命令（不经 shell），返回 CompletedProcess。"""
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


def _port_pid(port: int) -> int | None:
    """返回监听指定 TCP 端口的进程 PID（取不到返回 None）。"""
    proc = _run(["netstat", "-ano", "-p", "TCP"], timeout=20)
    pattern = re.compile(rf":{port}\s+\S+\s+LISTENING\s+(\d+)", re.IGNORECASE)
    for line in (proc.stdout or "").splitlines():
        match = pattern.search(line)
        if match:
            return int(match.group(1))
    return None


def _pid_image(pid: int) -> str:
    """返回进程映像名（小写，如 ``ssh.exe``）；取不到返回空串。"""
    proc = _run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], timeout=20)
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith('"'):
            continue
        parts = [p.strip('"') for p in line.split('","')]
        if parts:
            return parts[0].lower()
    return ""


def _kill_pid(pid: int) -> bool:
    """强制结束进程。"""
    proc = _run(["taskkill", "/PID", str(pid), "/F", "/T"], timeout=20)
    return proc.returncode == 0


def _pid_cmdline(pid: int) -> str:
    """返回进程命令行（取不到返回空串）。"""
    script = (
        f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}')"
        ".CommandLine"
    )
    proc = _run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        timeout=25,
    )
    return (proc.stdout or "").strip()


# --------------------------------------------------------------------------- #
# 配音服务（VoxCPM2）
# --------------------------------------------------------------------------- #
def _voice_provider() -> str:
    """从 ``config/config.json`` 读取配音提供方（读不到返回空串）。"""
    cfg = _read_json(_PROJECT_ROOT / "config" / "config.json")
    return str(cfg.get("voice_provider") or "").strip().lower()


def _voice_health(port: int, timeout: float = 3.0) -> dict | None:
    """请求 VoxCPM2 的 ``/health``。

    Args:
        port: 服务端口。
        timeout: 单次请求超时。

    Returns:
        **服务已应答** → 解析后的 JSON（模型未加载完时 ``model_loaded`` 为假）；
        **服务未应答**（连接被拒/超时）→ ``None``。
    """
    url = f"http://127.0.0.1:{port}/health"
    # 显式禁用代理：本机回环流量绝不应经过系统 HTTP 代理
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            raw = resp.read()
    except (urllib.error.URLError, OSError, ValueError):
        return None
    try:
        payload = json.loads(raw.decode("utf-8", "replace")) if raw else {}
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _start_voice_service(cfg: dict) -> tuple[bool, str]:
    """以独立进程拉起 VoxCPM2 推理服务。

    Args:
        cfg: 合并后的配置。

    Returns:
        ``(是否已下发, 说明文本)``。
    """
    python_exe = str(cfg.get("voice_python") or "")
    script = str(cfg.get("voice_server_script") or "")
    workdir = str(cfg.get("voice_workdir") or "")

    if not python_exe or not Path(python_exe).is_file():
        return False, f"找不到 Python 环境：{python_exe or '(未配置)'}"
    if not script or not Path(script).is_file():
        return False, f"找不到服务脚本：{script or '(未配置)'}"
    if workdir and not Path(workdir).is_dir():
        return False, f"工作目录不存在：{workdir}"

    if os.name == "nt":
        # Windows 上用 WMI（Win32_Process.Create）拉起：子进程直接挂在 WmiPrvSE 下，
        # 不继承本进程的生命周期——双击 bat 后关掉窗口，服务照常存活。
        # （单纯 DETACHED_PROCESS 在被父进程回收时仍会被带走。）
        return _start_via_wmi(python_exe, script, workdir, tag="voice")

    kwargs: dict = {
        "cwd": workdir or None,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "start_new_session": True,
    }
    try:
        subprocess.Popen([python_exe, script], **kwargs)
    except OSError as exc:
        return False, f"启动失败：{exc}"
    return True, "已下发启动命令"


def _start_via_wmi(
    python_exe: str,
    script: str,
    workdir: str,
    *,
    pre_args: list[str] | tuple[str, ...] = (),
    extra_args: list[str] | tuple[str, ...] = (),
    tag: str = "proc",
) -> tuple[bool, str]:
    """通过 WMI 创建进程（Windows 专用，保证与调用方进程树彻底解耦）。

    Args:
        python_exe: Python 解释器路径。
        script: 服务脚本路径。
        workdir: 工作目录（空串表示不指定）。
        pre_args: 插在解释器与脚本之间的参数（如 ``-s``）。
        extra_args: 追加到命令行末尾的额外参数。
        tag: 临时 ``.ps1`` 的文件名标签，便于排查。

    Returns:
        ``(是否已下发, 说明文本)``。
    """
    parts = [f'"{python_exe}"']
    parts += [str(a) for a in pre_args]
    parts.append(f'"{script}"')
    parts += [str(a) for a in extra_args]
    command = " ".join(parts)
    arguments = f"@{{CommandLine='{command}'"
    if workdir:
        arguments += f"; CurrentDirectory='{workdir}'"
    arguments += "}"

    # 命令行内含双引号，经 powershell -Command 传递会被二次解析破坏，
    # 故落地为临时 .ps1 再执行，规避转义地狱。
    # 路径可能含中文（ComfyUI 装在中文目录下），必须带 BOM 写成 UTF-8，
    # 否则 Windows PowerShell 5.1 会按 ANSI 解码导致路径乱码、启动失败。
    ps_body = (
        "$ErrorActionPreference = 'Stop'\n"
        "$p = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
        f"-Arguments {arguments}\n"
        "if ($p.ReturnValue -ne 0) { "
        "throw \"Win32_Process.Create failed: $($p.ReturnValue)\" }\n"
        "Write-Output \"PID=$($p.ProcessId)\"\n"
    )
    tmp_ps1 = _PROJECT_ROOT / "logs" / f"_start_{tag}.ps1"
    try:
        tmp_ps1.parent.mkdir(parents=True, exist_ok=True)
        tmp_ps1.write_text(ps_body, encoding="utf-8-sig")
    except OSError as exc:
        return False, f"无法写入临时启动脚本：{exc}"

    try:
        proc = _run(
            [
                "powershell", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-File", str(tmp_ps1),
            ],
            timeout=60,
        )
    finally:
        try:
            tmp_ps1.unlink()
        except OSError:
            pass

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return False, f"WMI 启动失败：{detail[-1] if detail else '未知错误'}"
    return True, "已下发启动命令"


def _ensure_voice_service(cfg: dict, total: int) -> bool:
    """确保 VoxCPM2 可用（幂等）。

    Args:
        cfg: 合并后的配置。
        total: 总步骤数（用于打印步骤号）。

    Returns:
        ``True`` 表示配音服务就绪或**按预期跳过**（都不阻断出片）；
        ``False`` 表示服务拉不起来（调用方降级为无声成片）。
    """
    if not cfg.get("voice_enabled"):
        _detail("已按配置跳过配音服务（voice_enabled=false）")
        return True

    provider = _voice_provider()
    if provider != "voxcpm2":
        _detail(f"当前配音提供方为 {provider or '未配置'}，无需拉起 VoxCPM2")
        return True

    port = int(cfg.get("voice_port") or 8100)

    # 已在跑（且模型加载完成）→ 直接复用，绝不重复启动
    health = _voice_health(port)
    if health is not None and health.get("model_loaded"):
        _detail(f"VoxCPM2 已在运行（端口 {port}），直接复用")
        return True
    if health is not None:
        _detail(f"VoxCPM2 进程在，但模型仍在加载，继续等待 ...")

    # 端口被占但不是我们的服务 → 不动手，交给用户判断
    pid = _port_pid(port)
    if pid is not None and health is None:
        image = _pid_image(pid)
        if "python" not in image:
            _detail(f"[提示] 端口 {port} 被 {image or '未知进程'}（PID {pid}）占用，"
                    "非 VoxCPM2，跳过拉起")
            return False

    if health is None:
        _detail("VoxCPM2 未运行，正在拉起 ...")
        ok, message = _start_voice_service(cfg)
        if not ok:
            _detail(f"[提示] {message}")
            return False
        _detail(message + "（模型冷加载约 30–90 秒）")

    # 等待就绪
    timeout = int(cfg.get("voice_ready_timeout") or 240)
    deadline = time.time() + timeout
    while time.time() < deadline:
        health = _voice_health(port, timeout=5.0)
        if health is not None and health.get("model_loaded"):
            _detail("VoxCPM2 已就绪")
            return True
        time.sleep(3)

    _detail(f"[提示] 等待 {timeout} 秒后 VoxCPM2 仍未就绪")
    return False


# --------------------------------------------------------------------------- #
# H3 视频服务（ComfyUI + h3_api）
# --------------------------------------------------------------------------- #
def _video_provider() -> str:
    """从 ``config/config.json`` 读取视频提供方（读不到返回空串）。"""
    cfg = _read_json(_PROJECT_ROOT / "config" / "config.json")
    return str(cfg.get("video_provider") or "").strip().lower()


def _http_json(url: str, timeout: float = 3.0) -> tuple[int, dict] | None:
    """请求一个 JSON 端点（显式禁用代理）。

    Args:
        url: 完整 URL。
        timeout: 单次请求超时。

    Returns:
        ``(HTTP 状态码, 解析后的 JSON)``；**连接被拒/超时** 返回 ``None``。
        非 JSON 响应体按空字典处理。
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    raw = b""
    status = 200
    try:
        with opener.open(url, timeout=timeout) as resp:
            raw = resp.read()
            status = int(getattr(resp, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            raw = exc.read()
        except Exception:
            raw = b""
    except (urllib.error.URLError, OSError, ValueError):
        return None
    try:
        payload = json.loads(raw.decode("utf-8", "replace")) if raw else {}
    except ValueError:
        payload = {}
    return status, (payload if isinstance(payload, dict) else {})


def _comfy_ready(port: int) -> bool:
    """ComfyUI 是否已应答（``/system_stats`` 返回 200）。"""
    result = _http_json(f"http://127.0.0.1:{port}/system_stats", timeout=5.0)
    return result is not None and result[0] == 200


def _h3_ready(port: int) -> bool:
    """h3_api 是否就绪（``/health`` 返回 200 且 ``ok`` 为真）。

    Note:
        ComfyUI 未起来时 h3_api 会回 503「ComfyUI 不可达」，此时进程其实是活的，
        但不能算就绪——继续等或让上层给出提示。
    """
    result = _http_json(f"http://127.0.0.1:{port}/health", timeout=5.0)
    if result is None:
        return False
    status, payload = result
    return status == 200 and bool(payload.get("ok"))


def _comfy_paths(cfg: dict) -> tuple[str, str, str]:
    """解析 ComfyUI 的解释器、入口脚本与工作目录。

    Returns:
        ``(python_exe, main_script, workdir)``；配置缺失时相应字段为空串。
    """
    root = str(cfg.get("comfy_root") or "").rstrip("\\/")
    if not root or not Path(root).is_dir():
        return "", "", root
    python_exe = str(cfg.get("comfy_python") or "") or str(
        Path(root) / "python_embeded" / "python.exe"
    )
    main_rel = str(cfg.get("comfy_main") or "ComfyUI\\main.py")
    main_script = str(Path(root) / main_rel)
    return python_exe, main_script, root


def _start_comfy(cfg: dict) -> tuple[bool, str]:
    """以独立进程拉起 ComfyUI（等价于双击 ``run_nvidia_gpu.bat``）。"""
    python_exe, main_script, workdir = _comfy_paths(cfg)
    if not workdir or not Path(workdir).is_dir():
        return False, f"找不到 ComfyUI 目录：{workdir or '(未配置 comfy_root)'}"
    if not python_exe or not Path(python_exe).is_file():
        return False, f"找不到 ComfyUI 的 Python：{python_exe or '(未配置)'}"
    if not Path(main_script).is_file():
        return False, f"找不到 ComfyUI 入口：{main_script}"

    extra = [str(a) for a in (cfg.get("comfy_extra_args") or [])]
    pre = [str(a) for a in (cfg.get("comfy_pre_args") or [])]

    if os.name == "nt":
        return _start_via_wmi(
            python_exe, main_script, workdir,
            pre_args=pre, extra_args=extra, tag="comfy",
        )

    try:
        subprocess.Popen(
            [python_exe, *pre, main_script, *extra],
            cwd=workdir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return False, f"启动失败：{exc}"
    return True, "已下发启动命令"


def _start_h3_api(cfg: dict) -> tuple[bool, str]:
    """以独立进程拉起 ``h3_api`` 封装服务。"""
    script = str(cfg.get("h3_server_script") or "")
    workdir = str(cfg.get("h3_workdir") or "")
    python_exe = str(cfg.get("h3_python") or "") or sys.executable

    if not script or not Path(script).is_file():
        return False, f"找不到 h3_api 脚本：{script or '(未配置 h3_server_script)'}"
    if not Path(python_exe).is_file():
        return False, f"找不到 h3_api 的 Python：{python_exe}"
    if workdir and not Path(workdir).is_dir():
        return False, f"工作目录不存在：{workdir}"

    if os.name == "nt":
        return _start_via_wmi(python_exe, script, workdir, tag="h3api")

    try:
        subprocess.Popen(
            [python_exe, script],
            cwd=workdir or None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return False, f"启动失败：{exc}"
    return True, "已下发启动命令"


def _wait_http(ready, port: int, timeout: int, label: str) -> bool:
    """轮询 ``ready(port)`` 直到为真或超时。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if ready(port):
            return True
        time.sleep(3)
    _detail(f"[提示] 等待 {timeout} 秒后 {label} 仍未就绪")
    return False


def _ensure_comfy(cfg: dict) -> bool:
    """确保 ComfyUI 可用（幂等）。

    Returns:
        ``True`` 表示 ComfyUI 已应答；``False`` 表示拉不起来或超时。
    """
    port = int(cfg.get("comfy_port") or 8188)

    if _comfy_ready(port):
        _detail(f"ComfyUI 已在运行（端口 {port}），直接复用")
        return True

    pid = _port_pid(port)
    if pid is not None:
        image = _pid_image(pid)
        cmdline = _pid_cmdline(pid).lower()
        if "python" not in image or "comfyui" not in cmdline:
            _detail(f"[提示] 端口 {port} 被 {image or '未知进程'}（PID {pid}）占用，"
                    "非 ComfyUI，跳过拉起")
            return False
        _detail(f"ComfyUI 进程在（PID {pid}），仍在启动中，继续等待 ...")
    else:
        _detail("ComfyUI 未运行，正在拉起 ...")
        ok, message = _start_comfy(cfg)
        if not ok:
            _detail(f"[提示] {message}")
            return False
        _detail(message + "（首次加载插件与模型索引约 20–60 秒）")

    timeout = int(cfg.get("comfy_ready_timeout") or 180)
    if not _wait_http(_comfy_ready, port, timeout, "ComfyUI"):
        return False
    _detail("ComfyUI 已就绪")
    return True


def _ensure_h3_api(cfg: dict) -> bool:
    """确保 ``h3_api`` 封装服务可用（幂等）。

    Returns:
        ``True`` 表示 ``/health`` 已返回 ``ok``；``False`` 表示不可用。
    """
    port = int(cfg.get("h3_port") or 8200)

    if _h3_ready(port):
        _detail(f"h3_api 已在运行（端口 {port}），直接复用")
        return True

    pid = _port_pid(port)
    if pid is not None:
        image = _pid_image(pid)
        cmdline = _pid_cmdline(pid).lower()
        if "python" not in image or "h3_server.py" not in cmdline:
            _detail(f"[提示] 端口 {port} 被 {image or '未知进程'}（PID {pid}）占用，"
                    "非 h3_api，跳过拉起")
            return False
        _detail(f"h3_api 进程在（PID {pid}），仍未就绪，继续等待 ...")
    else:
        _detail("h3_api 未运行，正在拉起 ...")
        ok, message = _start_h3_api(cfg)
        if not ok:
            _detail(f"[提示] {message}")
            return False
        _detail(message)

    timeout = int(cfg.get("h3_ready_timeout") or 120)
    if not _wait_http(_h3_ready, port, timeout, "h3_api"):
        return False
    _detail("h3_api 已就绪")
    return True


def _ensure_h3_service(cfg: dict) -> bool:
    """确保 MiniMax H3 链路可用（ComfyUI → h3_api，幂等）。

    Returns:
        ``True`` 表示 H3 已就绪或**按预期跳过**；
        ``False`` 表示拉不起来（调用方只提示，不阻断启动）。
    """
    if not cfg.get("video_enabled"):
        _detail("已按配置跳过 H3 服务（video_enabled=false）")
        return True

    provider = _video_provider()
    if provider != "minimax_h3" and not cfg.get("video_force"):
        _detail(f"当前视频提供方为 {provider or '未配置'}，无需拉起 MiniMax H3")
        _detail("（想让它常驻待命，可把 config/tunnel.json 的 video_force 设为 true）")
        return True

    comfy_ok = _ensure_comfy(cfg)
    if not comfy_ok:
        _detail("ComfyUI 不可用，MiniMax H3 无法出片（可在前端改用其他视频提供方）")
        return False

    return _ensure_h3_api(cfg)


# --------------------------------------------------------------------------- #
# 探测：本地 LLM 是否就绪
# --------------------------------------------------------------------------- #
def _local_models(port: int, timeout: float = 3.0) -> list[str] | None:
    """请求本机 ``/v1/models``。

    Args:
        port: 本机端口。
        timeout: 单次请求超时。

    Returns:
        **隧道通** → 模型名列表（模型仍在加载时为空列表）；
        **隧道不通**（连接被拒/无响应）→ ``None``。

    Note:
        HTTP 503「Loading model」也算隧道通——服务端已经应答了，只是模型没加载完。
        把 503 误判成"隧道断开"会导致刚启动的隧道被反复清理重建。
    """
    url = f"http://127.0.0.1:{port}/v1/models"
    # 显式禁用代理：本机回环流量绝不应经过系统 HTTP 代理
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    raw = b""
    try:
        with opener.open(url, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        # 有 HTTP 响应 = 隧道通；503 表示模型加载中
        try:
            raw = exc.read()
        except Exception:
            raw = b""
    except (urllib.error.URLError, OSError, ValueError):
        return None

    try:
        payload = json.loads(raw.decode("utf-8", "replace")) if raw else {}
    except ValueError:
        return []
    items = payload.get("data") or payload.get("models") or []
    names: list[str] = []
    for item in items:
        if isinstance(item, dict):
            name = item.get("id") or item.get("name")
            if name:
                names.append(str(name))
    return names


# --------------------------------------------------------------------------- #
# 第一步：远端 LLM 服务
# --------------------------------------------------------------------------- #
def _ssh_base(cfg: dict) -> list[str]:
    """构造 ssh 公共参数（BatchMode 保证绝不卡在密码输入）。"""
    return [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
        "-o", "StrictHostKeyChecking=accept-new",
        "-p", str(cfg["ssh_port"]),
        f"{cfg['ssh_user']}@{cfg['ssh_host']}",
    ]


def _ssh_target(cfg: dict) -> list[str]:
    """构造「不含 ssh 可执行文件」的参数段，便于插入额外选项。"""
    return _ssh_base(cfg)[1:]


def _remote_llm_state(cfg: dict) -> str:
    """探测远端 llama-server 状态。

    Returns:
        ``"running"`` / ``"stopped"`` / ``"unreachable"``。
    """
    proc = _run(
        _ssh_base(cfg) + ["pgrep -f llama-server >/dev/null && echo RUNNING || echo STOPPED"],
        timeout=30,
    )
    out = (proc.stdout or "").strip()
    if "RUNNING" in out:
        return "running"
    if "STOPPED" in out:
        return "stopped"
    return "unreachable"


def _start_remote_llm(cfg: dict) -> bool:
    """异步下发远端启动脚本（立即返回，不等模型加载完）。"""
    script = cfg["remote_llm_script"]
    # nohup + 全量重定向 + ssh -n：让 ssh 会话秒退，不阻塞本机
    remote_cmd = f"nohup bash {script} > /tmp/storyforge_llm_boot.log 2>&1 < /dev/null &"
    proc = _run(["ssh", "-n"] + _ssh_target(cfg) + [remote_cmd], timeout=45)
    return proc.returncode == 0


def _tail_remote_log(cfg: dict, lines: int = 8) -> str:
    """取远端 llama 日志尾部，便于排障。"""
    proc = _run(
        _ssh_base(cfg) + [f"tail -n {lines} /workspace/llamacpp/server.log 2>/dev/null"],
        timeout=25,
    )
    return (proc.stdout or "").strip()


# --------------------------------------------------------------------------- #
# 第二步：SSH 隧道
# --------------------------------------------------------------------------- #
def _build_tunnel(cfg: dict, local_port: int) -> tuple[bool, str]:
    """启动**常驻**隧道进程并等待端口就绪。

    Args:
        cfg: 隧道参数。
        local_port: 本机监听端口。

    Returns:
        ``(是否成功, 失败原因)``。

    Note:
        不用 ``ssh -f``：Windows 上 ``-f`` 的守护化进程挂在创建它的隐藏控制台上，
        父进程一退出就跟着收到 CTRL_CLOSE_EVENT 而被结束（表现为"隧道建好后又断了"）。
        改用 ``DETACHED_PROCESS`` 启动前台 ``ssh -N``，彻底脱离控制台后常驻。
    """
    log_path = _PROJECT_ROOT / "logs" / "tunnel.err"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ssh",
        "-N",
        "-o", "BatchMode=yes",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-L", f"{local_port}:{cfg['remote_host']}:{cfg['remote_port']}",
        "-p", str(cfg["ssh_port"]),
        f"{cfg['ssh_user']}@{cfg['ssh_host']}",
    ]

    flags = 0
    if os.name == "nt":
        # DETACHED_PROCESS 无控制台 + CREATE_NEW_PROCESS_GROUP 独立进程组，
        # 父进程（本脚本 / cmd 窗口）退出后隧道不受影响。
        # 额外尝试 CREATE_BREAKAWAY_FROM_JOB：在 IDE 终端、任务计划等 Job 环境
        # 下，不脱离就会随 Job 一起被回收；该标志不被允许时自动退回。
        flags = 0x00000008 | 0x00000200
        breakaway = 0x01000000
    else:
        breakaway = 0

    log_file = open(log_path, "wb")
    proc = None
    for extra in ([breakaway, 0] if breakaway else [0]):
        try:
            proc = subprocess.Popen(  # noqa: S603 - 固定参数，不经 shell
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=log_file,
                creationflags=flags | extra,
                close_fds=True,
            )
            break
        except OSError as exc:
            if extra == 0:
                log_file.close()
                return False, f"无法启动 ssh：{exc}"
    # 句柄已被子进程继承，父进程侧可以立即关闭
    try:
        log_file.close()
    except Exception:
        pass
    if proc is None:  # pragma: no cover - 兜底，正常不会走到
        return False, "无法启动 ssh"

    # 最多等 15 秒确认端口可用
    for _ in range(30):
        if _local_models(local_port) is not None:
            return True, ""
        if proc.poll() is not None:
            break
        time.sleep(0.5)

    reason = ""
    try:
        reason = log_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    if not reason:
        reason = "ssh 进程已退出（认证失败、端口冲突或服务器不可达）"
    return False, reason


def _ensure_tunnel(cfg: dict, local_port: int, total: int) -> bool:
    """确保隧道可用；必要时清理失效的旧隧道并重建。

    Returns:
        隧道是否可用。
    """
    _step(2, total, f"建立 SSH 隧道 127.0.0.1:{local_port} → {cfg['ssh_host']}:{cfg['remote_port']}")

    if _local_models(local_port) is not None:
        _detail("隧道已在工作，跳过")
        return True

    pid = _port_pid(local_port)
    if pid:
        image = _pid_image(pid)
        if image.startswith("ssh"):
            # 本次故障的典型形态：ssh.exe 还活着、端口还在监听，但转发已断
            _detail(f"检测到失效的旧隧道（ssh.exe PID {pid}），正在清理 ...")
            _kill_pid(pid)
            time.sleep(1.5)
        else:
            _detail(f"[错误] 端口 {local_port} 被 {image or '未知进程'}（PID {pid}）占用")
            _detail(f"       请先关闭该程序，或改用其他端口（config/tunnel.json 的 local_port）")
            return False

    proc_ok, reason = _build_tunnel(cfg, local_port)
    if not proc_ok:
        _detail("[错误] 隧道建立失败：")
        for line in reason.splitlines()[:4]:
            _detail(f"       {line}")
        _detail("       排查：确认已配置免密登录（ssh-copy-id），或先手动运行 start_tunnel.bat")
        return False

    _detail("隧道已建立（后台常驻，可用 stop_all.bat 关闭）")
    return True


# --------------------------------------------------------------------------- #
# 第三步：等待模型就绪
# --------------------------------------------------------------------------- #
def _wait_ready(port: int, timeout: int, total: int) -> list[str] | None:
    """轮询本地 ``/v1/models`` 直到返回模型列表。

    Returns:
        模型名列表；超时返回 ``None``。
    """
    _step(3, total, "等待模型加载完成 ...")
    started = time.time()
    dots = 0
    while True:
        names = _local_models(port)
        if names:
            elapsed = int(time.time() - started)
            if dots:
                print()
            _detail(f"就绪（用时 {elapsed} 秒，模型：{', '.join(names)}）")
            return names
        if time.time() - started > timeout:
            if dots:
                print()
            return None
        # 加载中：每 3 秒一个点，每 30 个点换行并标注已等待时长
        print(".", end="", flush=True)
        dots += 1
        if dots % 30 == 0:
            print(f"  {int(time.time() - started)}s", flush=True)
        time.sleep(3)


# --------------------------------------------------------------------------- #
# 第四步：启动服务
# --------------------------------------------------------------------------- #
def _launch_app() -> int:
    """调用与 ``start.bat`` 完全相同的启动路径。"""
    try:
        os.environ.setdefault("STORYFORGE_NO_BROWSER", "0")
        from app.main import run

        run()
        return 0
    except KeyboardInterrupt:
        print()
        print("已按 Ctrl+C，StoryForge 服务已停止。")
        return 0
    except Exception as exc:  # noqa: BLE001 - 兜底展示，避免窗口闪退
        print()
        print(_rule("!"))
        print("[错误] StoryForge 启动失败。")
        print(f"       原因：{exc}")
        print("       排查建议：")
        print("         1) 确认本机 8000-8029 端口未被全部占用；")
        print(r"         2) 查看 logs\app.log 的详细堆栈；")
        print("         3) 重新双击 start_all.bat。")
        print(_rule("!"))
        return 1


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def main() -> int:
    """一键启动主流程。

    Returns:
        进程退出码（0 成功 / 非 0 失败）。

    Note:
        支持 ``--check``：只把 LLM 与隧道拉通、完成自检，**不启动** Web 服务
        （用于排查"到底是模型连不上，还是应用起不来"）。
    """
    _setup_output_encoding()
    check_only = "--check" in sys.argv[1:]

    print(_rule())
    print("   StoryForge 一键启动")
    print("   远程 LLM → SSH 隧道 → 配音服务 → H3 视频服务 → 本地服务")
    print(_rule())
    print()

    mode, local_port, base_url = _llm_endpoint()
    tunnel_cfg = _load_tunnel_config()
    total = 6

    needs_tunnel = mode == "openai" and _base_url_is_local(base_url)
    if needs_tunnel and tunnel_cfg["local_port"] != local_port:
        tunnel_cfg["local_port"] = local_port

    if not needs_tunnel:
        print(f"[提示] 当前 LLM 模式为 {mode}（{base_url}），无需远程隧道，直接启动服务。")
        print()
        # 配音服务与 H3 服务都与 LLM 无关，这里也要拉起
        _step(1, total, "检查配音服务（VoxCPM2）")
        if not _ensure_voice_service(tunnel_cfg, total):
            _detail("配音服务不可用，成片将无声（不影响出片）")
        print()
        _step(2, total, "检查 MiniMax H3 视频服务（ComfyUI + h3_api）")
        if not _ensure_h3_service(tunnel_cfg):
            _detail("H3 服务不可用，如需使用请在前端改回可用的视频提供方")
        print()
        if check_only:
            print("自检通过（--check 模式，未启动 Web 服务）。")
            return 0
        return _launch_app()

    ssh_exe = shutil.which("ssh")
    if not ssh_exe:
        print("[错误] 未找到 ssh 命令，无法建立隧道。")
        print("       请安装「OpenSSH 客户端」：设置 → 应用 → 可选功能 → 添加功能。")
        print()
        _pause()
        return 1

    # ---------------- 第 1 步：远端 LLM ----------------
    _step(1, total, f"检查远程 LLM 服务（{tunnel_cfg['ssh_host']}）")
    state = _remote_llm_state(tunnel_cfg)
    if state == "unreachable":
        _detail("[错误] 无法通过 SSH 连接服务器，请检查网络或免密登录配置")
        _detail(f"       手动测试：ssh -p {tunnel_cfg['ssh_port']} "
                f"{tunnel_cfg['ssh_user']}@{tunnel_cfg['ssh_host']}")
        print()
        _pause()
        return 1
    if state == "running":
        _detail("llama-server 已在运行")
    else:
        _detail("llama-server 未运行，正在下发启动命令 ...")
        if not _start_remote_llm(tunnel_cfg):
            _detail("[错误] 启动命令下发失败，请检查远端脚本路径：")
            _detail(f"       {tunnel_cfg['remote_llm_script']}")
            print()
            _pause()
            return 1
        _detail("已下发（18G 模型冷加载约 2–4 分钟）")

    # ---------------- 第 2 步：隧道 ----------------
    if not _ensure_tunnel(tunnel_cfg, local_port, total):
        print()
        _pause()
        return 1

    # ---------------- 第 3 步：等模型 ----------------
    names = _wait_ready(local_port, int(tunnel_cfg["ready_timeout"]), total)
    if names is None:
        _detail(f"[错误] 等待超时（{tunnel_cfg['ready_timeout']} 秒），模型仍未就绪")
        tail = _tail_remote_log(tunnel_cfg)
        if tail:
            _detail("远端日志尾部：")
            for line in tail.splitlines()[-6:]:
                _detail(f"  {line}")
        _detail("可检查显存是否被占满：ssh 到服务器执行 nvidia-smi")
        print()
        _pause()
        return 1

    # ---------------- 第 4 步：配音服务 ----------------
    # 与 LLM 链路无关：失败只降级为无声成片，绝不阻断出片，故不 return。
    _step(4, total, "检查配音服务（VoxCPM2）")
    if not _ensure_voice_service(tunnel_cfg, total):
        _detail("配音服务不可用，成片将无声（不影响出片）")

    # ---------------- 第 5 步：H3 视频服务 ----------------
    # 同样与 LLM 无关：失败只提示，绝不阻断启动。
    _step(5, total, "检查 MiniMax H3 视频服务（ComfyUI + h3_api）")
    if not _ensure_h3_service(tunnel_cfg):
        _detail("H3 服务不可用，如需使用请在前端改回可用的视频提供方")

    # ---------------- 第 6 步：服务 ----------------
    _step(6, total, "启动 StoryForge 服务")
    if check_only:
        _detail("自检通过（--check 模式，未启动 Web 服务）")
        print()
        return 0
    _detail("环境就绪，正在拉起 Web 服务（浏览器将自动打开）")
    print()
    return _launch_app()


if __name__ == "__main__":
    sys.exit(main())
