"""VoxCPM2 配音适配器：本地零样本音色克隆。

通过 HTTP 调用 ``E:\\VoxCPM2\\voxcpm-fluent-gui\\inference_server.py``
（FastAPI，默认端口 **8100**，避开 StoryForge Web 的 8000）。

实测依据（见 ``docs/人声一致性设计.md`` §1.2）：

- ``generate()`` **无 seed 参数**（voxcpm 2.0.2）→ 一致性靠音色锚定 + Best-of-N；
- ``trim_silence_vad=True`` 对参考音频相似度 **+0.031**、最低值 **+0.084**
  → 本适配器默认开启（需服务端暴露该参数）；
- 最稳参数组合 ``cfg_value=1.0`` / ``inference_timesteps=10``（极差 0.024），
  而非 VoxCPM2 默认的 2.0/10。
"""

from __future__ import annotations

import json
import shutil
import urllib.error
import urllib.request
from pathlib import Path

from app.models.enums import VoiceProvider
from app.services.voice_adapters.base import (
    VoiceError,
    VoiceGeneratorInterface,
    VoiceRef,
)
from app.utils.logger import get_logger
from app.utils.responses import ErrorCode

__all__ = ["VoxCPM2VoiceAdapter"]

_log = get_logger("voice.voxcpm2")

#: 单次合成超时（秒）。无并发实测约 40 秒；Best-of-N 期间 CPU 还要跑声纹
#: 推理（本机单线程约 15 秒/段），资源争抢时可能慢 4 倍，故留足余量。
_TIMEOUT = 420

#: 探测超时（秒）
_PROBE_TIMEOUT = 8

#: 显式禁用代理的 opener：本机回环流量绝不应经过系统 HTTP 代理
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _resolve_existing(path: str) -> str:
    """把可能已失效的绝对路径解析成实际存在的文件。

    VoxCPM2 的 ``voices_db.json`` 记录的是入库时的绝对路径，机器换盘符或
    迁移目录后会整条失效（例如记录 ``H:\\VoxCPM2\\...`` 而实际在 ``E:\\``）。
    这里按「原路径 → 逐盘符替换根目录」顺序探测。

    Args:
        path: 记录的绝对路径。

    Returns:
        实际存在的路径；都找不到时返回空串。
    """
    if not path:
        return ""
    if Path(path).exists():
        return path
    # Windows 绝对路径：把盘符换成其它盘再试（只换盘符，保留其余部分）
    if len(path) > 2 and path[1] == ":":
        tail = path[2:]
        for drive in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            candidate = f"{drive}:{tail}"
            if Path(candidate).exists():
                return candidate
    return ""


class VoxCPM2VoiceAdapter(VoiceGeneratorInterface):
    """VoxCPM2 HTTP 客户端。"""

    name = VoiceProvider.VOXCPM2

    # ------------------------------------------------------------------ #
    def _url(self, path: str) -> str:
        """拼出完整接口地址。"""
        return f"{self.cfg.voice_base_url.rstrip('/')}{path}"

    def _post(self, path: str, payload: dict, *, timeout: int = _TIMEOUT) -> dict:
        """POST JSON 并解析响应。

        Raises:
            VoiceError: 连接失败、HTTP 错误或响应非 JSON。
        """
        req = urllib.request.Request(
            self._url(path),
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with _opener.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            raise VoiceError(
                ErrorCode.VOICE_API_ERROR,
                f"VoxCPM2 服务返回 HTTP {exc.code}：{exc.reason}",
            ) from exc
        except urllib.error.URLError as exc:
            raise VoiceError(
                ErrorCode.VOICE_NOT_CONFIGURED,
                f"无法连接 VoxCPM2 服务（{self.cfg.voice_base_url}）：{exc.reason}。"
                "请确认服务已启动：python inference_server.py",
            ) from exc
        except (OSError, ValueError) as exc:
            raise VoiceError(
                ErrorCode.VOICE_API_ERROR,
                f"VoxCPM2 响应解析失败：{exc}",
            ) from exc

    # ------------------------------------------------------------------ #
    def generate(self, text: str, voice_ref: VoiceRef, out_wav: str) -> str:
        """合成一条配音。

        音色来源按优先级：``voice_id`` > ``ref_wav``+``ref_text`` > ``voice_card``。

        Args:
            text: 待合成文本。
            voice_ref: 音色锚点。
            out_wav: 输出 wav 路径。

        Returns:
            落盘后的绝对路径。

        Raises:
            VoiceError: 参数非法、连接失败或合成失败。
        """
        self._validate_params(text, out_wav)

        if voice_ref.is_empty():
            raise VoiceError(
                ErrorCode.VOICE_REF_MISSING,
                "未提供音色锚点：请为角色配置 voice_id 或参考音频",
            )

        # Voice Design 语法：音色描述放在 text 开头的括号里
        target = text.strip()
        if voice_ref.voice_card and not (voice_ref.voice_id or voice_ref.ref_wav):
            target = f"{voice_ref.voice_card}{target}"

        payload: dict = {
            "text": target,
            "cfg_value": self.cfg.voice_cfg_value,
            "inference_timesteps": self.cfg.voice_inference_timesteps,
            "denoise_enabled": False,
            "normalize_text": True,
            # 增量：服务端需支持；不支持时会被忽略（老服务返回 422 时自动降级）
            "trim_silence_vad": True,
        }
        if voice_ref.voice_id:
            payload["voice_id"] = voice_ref.voice_id
        if voice_ref.ref_wav:
            payload["reference_wav_path"] = voice_ref.ref_wav
        if voice_ref.ref_wav and voice_ref.ref_text:
            # Ultimate Cloning：同一段音频同时作为参考与续写
            payload["prompt_wav_path"] = voice_ref.ref_wav
            payload["prompt_text"] = voice_ref.ref_text

        result = self._post("/generate", payload)

        if not result.get("success"):
            raise VoiceError(
                ErrorCode.VOICE_GENERATE_FAILED,
                f"VoxCPM2 合成失败：{result.get('error') or '未知错误'}",
            )

        src = result.get("audio_path")
        if not src or not Path(src).exists():
            raise VoiceError(
                ErrorCode.VOICE_GENERATE_FAILED,
                f"VoxCPM2 未返回有效音频路径：{src!r}",
            )

        out_path = Path(out_wav)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, out_path)

        _log.info(
            "voxcpm2 voice: %s (%.2fs, voice=%s) -> %s",
            text[:20],
            result.get("duration") or 0.0,
            voice_ref.voice_id or voice_ref.ref_wav or "design",
            out_path.name,
        )
        return str(out_path)

    # ------------------------------------------------------------------ #
    def test_connection(self) -> dict:
        """探测服务健康度与模型加载状态。

        Returns:
            ``{"ok": bool, "provider": str, "message": str}``
        """
        try:
            with _opener.open(self._url("/health"), timeout=_PROBE_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return {
                "ok": False,
                "provider": self.name.value,
                "message": (
                    f"无法连接 VoxCPM2 服务（{self.cfg.voice_base_url}）：{exc}。"
                    "请先启动：E:\\VoxCPM2\\voxcpm2_env\\python.exe "
                    "E:\\VoxCPM2\\voxcpm-fluent-gui\\inference_server.py"
                ),
            }

        loaded = bool(data.get("model_loaded"))
        return {
            "ok": loaded,
            "provider": self.name.value,
            "message": (
                "VoxCPM2 服务就绪，模型已加载"
                if loaded
                else "VoxCPM2 服务在线但模型仍在加载（约需 60 秒）"
            ),
        }

    def list_voices(self) -> list[dict]:
        """列出服务端已注册的音色。

        Returns:
            音色信息列表；服务不可用时返回空列表。
        """
        try:
            with _opener.open(self._url("/list_voices"), timeout=_PROBE_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except (urllib.error.URLError, OSError, ValueError):
            return []
        return data if isinstance(data, list) else []

    def resolve_ref_wav(self, voice_id: str) -> tuple[str, str]:
        """按 ``voice_id`` 从音色库补齐参考音频与其转写。

        只给 ``voice_id`` 时声纹无从比对、Best-of-N 也会退化成单候选。
        音色库里的 ``preview.wav`` 正是该音色的参考音频，据此补齐后
        声纹校验与 Best-of-N 才能真正生效。

        Args:
            voice_id: 音色 ID（voice_cache 目录名）。

        Returns:
            ``(参考音频路径, 转写文本)``；查不到时返回 ``("", "")``。
        """
        if not voice_id:
            return "", ""
        for item in self.list_voices():
            if not isinstance(item, dict) or str(item.get("id")) != voice_id:
                continue
            files = item.get("files") or {}
            preview = str(files.get("preview") or "")
            resolved = _resolve_existing(preview)
            if resolved:
                return resolved, str(item.get("prompt_text") or "")
            break
        return "", ""
