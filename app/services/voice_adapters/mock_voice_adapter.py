"""Mock 配音适配器：FFmpeg 合成占位音轨，零成本。

设计意图与 ``MockAdapter``（视频）一致——**保证没有 GPU / 不花钱也能跑通全流程**。
音轨内容是极低音量的正弦波，时长按文本长度估算（约 4.5 字/秒），
用于验证「voice 阶段 → 音轨混流 → 成片有声」整条链路。

注意：Mock 模式**不做声纹校验**（无从校验），``voice_sim`` 恒为 ``1.0``，
由上层标注「Mock 跳过声纹校验」。
"""

from __future__ import annotations

from pathlib import Path

from app.models.enums import VoiceProvider
from app.services.voice_adapters.base import (
    VoiceError,
    VoiceGeneratorInterface,
    VoiceRef,
)
from app.utils.ffmpeg_utils import FFmpegError, make_mock_audio
from app.utils.logger import get_logger
from app.utils.responses import ErrorCode

__all__ = ["MockVoiceAdapter"]

_log = get_logger("voice.mock")


class MockVoiceAdapter(VoiceGeneratorInterface):
    """FFmpeg 正弦波占位音轨。"""

    name = VoiceProvider.MOCK

    def generate(self, text: str, voice_ref: VoiceRef, out_wav: str) -> str:
        """合成占位音轨。

        Args:
            text: 待合成文本（仅用于估算时长）。
            voice_ref: 音色锚点（Mock 模式下忽略）。
            out_wav: 输出 wav 路径。

        Returns:
            落盘后的绝对路径。

        Raises:
            VoiceError: 参数非法或 FFmpeg 执行失败。
        """
        self._validate_params(text, out_wav)

        # 音高按音色 ID 派生，让不同角色的占位音轨"听起来不同"，
        # 便于人工确认多角色链路没串音（真实适配器无此需求）
        frequency = 440
        if voice_ref.voice_id:
            frequency = 300 + (sum(ord(c) for c in voice_ref.voice_id) % 300)

        try:
            path = make_mock_audio(text, out_wav, frequency=frequency)
        except FFmpegError as exc:
            # FFmpeg 缺失/执行失败统一转为配音错误，便于上层统一处理
            raise VoiceError(
                ErrorCode.VOICE_GENERATE_FAILED,
                f"Mock 配音失败：{exc.message}",
            ) from exc

        _log.info("mock voice: %s (%dHz) -> %s", text[:20], frequency, Path(path).name)
        return path

    def test_connection(self) -> dict:
        """Mock 恒可用。"""
        return {
            "ok": True,
            "provider": self.name.value,
            "message": "模拟配音可用（FFmpeg 正弦波占位音轨，零成本）",
        }
