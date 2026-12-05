"""配音适配器抽象基类。

所有适配器对外输出必须统一为 **48kHz 单声道 WAV**，确保下游 FFmpeg 混流环节
对 Mock 与真实适配器**完全无差异化代码**（对齐视频适配器的设计原则，
见 ``docs/ARCHITECTURE.md`` §8 R9）。

设计依据见 ``docs/人声一致性设计.md``。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.models.enums import VoiceProvider
from app.models.schemas import Config
from app.utils.responses import ErrorCode, err_msg

__all__ = ["VoiceError", "VoiceRef", "VoiceGeneratorInterface"]


class VoiceError(Exception):
    """配音异常，携带 ``VOICE_*`` 错误码。"""

    def __init__(self, code: str, message: str) -> None:
        """初始化异常。

        Args:
            code: 错误码（:class:`app.utils.responses.ErrorCode`）。
            message: 中文可读信息。
        """
        self.code = code
        self.message = message
        super().__init__(err_msg(code, message))


@dataclass(frozen=True)
class VoiceRef:
    """音色锚点：跨镜头、跨任务保持不变的那一份"角色声音"。

    三种来源按优先级：
    1. ``voice_id`` —— 预计算特征缓存（continuation 模式，最快）；
    2. ``ref_wav`` + ``ref_text`` —— Ultimate Cloning（实测最像，需开 VAD）；
    3. ``voice_card`` —— 自然语言描述，Voice Design（无参考音频时兜底）。

    Attributes:
        voice_id: 音色 ID（voice_cache 目录名）。
        ref_wav: 参考音频路径。
        ref_text: 参考音频的精确转写（与 ``ref_wav`` 必须成对）。
        voice_card: 音色描述，如 ``"(年轻女性，温柔甜美)"``。
    """

    voice_id: str = ""
    ref_wav: str = ""
    ref_text: str = ""
    voice_card: str = ""

    def is_empty(self) -> bool:
        """是否未提供任何音色来源。"""
        return not (self.voice_id or self.ref_wav or self.voice_card)


class VoiceGeneratorInterface(ABC):
    """配音适配器统一接口。"""

    name: VoiceProvider

    def __init__(self, cfg: Config) -> None:
        """初始化。

        Args:
            cfg: 全局配置（提供 base_url / 推理参数 / 阈值等）。
        """
        self.cfg = cfg

    @abstractmethod
    def generate(self, text: str, voice_ref: VoiceRef, out_wav: str) -> str:
        """合成一条配音，返回落盘后的绝对路径。

        Args:
            text: 要朗读的文本（不含角色名前缀）。
            voice_ref: 音色锚点。
            out_wav: 输出 wav 绝对路径（48kHz 单声道）。

        Returns:
            落盘后的绝对路径。

        Raises:
            VoiceError: 参数非法或合成失败。
        """

    @abstractmethod
    def test_connection(self) -> dict:
        """测试适配器可用性。

        Returns:
            ``{"ok": bool, "provider": str, "message": str}``
        """

    # ------------------------------------------------------------------ #
    # 公共参数校验工具
    # ------------------------------------------------------------------ #
    def _validate_params(self, text: str, out_wav: str) -> None:
        """校验通用参数。

        Args:
            text: 待合成文本。
            out_wav: 输出路径。

        Raises:
            VoiceError: 参数非法。
        """
        if not out_wav:
            raise VoiceError(ErrorCode.VOICE_INVALID_PARAM, "输出路径不能为空")
        if not text or not text.strip():
            raise VoiceError(ErrorCode.VOICE_INVALID_PARAM, "合成文本不能为空")
