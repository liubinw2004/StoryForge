"""配音服务：业务层唯一入口，按配置路由到具体适配器。

结构照 ``app/services/video_generator.py`` 抄——上层（voice 阶段编排）只依赖本类，
不感知底层适配器差异。
"""

from __future__ import annotations

from pathlib import Path

from app.models.enums import VoiceProvider
from app.models.schemas import Character, Config
from app.services.voice_adapters import (
    VOICE_ADAPTER_REGISTRY,
    VoiceError,
    VoiceGeneratorInterface,
    VoiceRef,
)
from app.utils.logger import get_logger
from app.utils.responses import ErrorCode

__all__ = ["VoiceGenerator", "VoiceError", "VoiceRef"]

_log = get_logger("voice")


class VoiceGenerator:
    """配音统一入口。"""

    def __init__(self, cfg: Config) -> None:
        """初始化。

        Args:
            cfg: 全局配置，用于决定使用哪个适配器。
        """
        self.cfg = cfg

    # ------------------------------------------------------------------ #
    def _resolve_adapter(self) -> VoiceGeneratorInterface:
        """按 ``cfg.voice_provider`` 解析出适配器实例。

        Returns:
            适配器实例。

        Raises:
            VoiceError: 未注册对应提供方。
        """
        provider: VoiceProvider = self.cfg.voice_provider
        adapter_cls = VOICE_ADAPTER_REGISTRY.get(provider)
        if adapter_cls is None:
            raise VoiceError(
                ErrorCode.VOICE_ADAPTER_MISSING,
                f"未找到配音提供方 {provider} 对应的适配器，请检查配置",
            )
        return adapter_cls(self.cfg)

    # ------------------------------------------------------------------ #
    @staticmethod
    def resolve_voice_ref(character: Character | None, cfg: Config) -> VoiceRef:
        """从角色定义解析音色锚点。

        Args:
            character: 角色定义；``None`` 表示旁白。
            cfg: 全局配置（旁白音色兜底用）。

        Returns:
            音色锚点。旁白未配置时返回空锚点（交由适配器报错或走默认）。
        """
        if character is None:
            # 旁白：优先用配置的旁白音色，否则留空由上层兜底
            return VoiceRef(voice_id=cfg.narrator_voice_id)
        return VoiceRef(
            voice_id=character.voice_id,
            ref_wav=character.voice_ref_wav,
            ref_text=character.voice_ref_text,
            voice_card=character.voice_card,
        )

    # ------------------------------------------------------------------ #
    def generate(
        self,
        text: str,
        voice_ref: VoiceRef,
        out_wav: str,
    ) -> str:
        """合成单条配音。

        Args:
            text: 待合成文本（不含角色名前缀）。
            voice_ref: 音色锚点。
            out_wav: 输出 wav 路径。

        Returns:
            落盘后的绝对路径。

        Raises:
            VoiceError: 参数非法或合成失败。
        """
        adapter = self._resolve_adapter()
        return adapter.generate(text, voice_ref, out_wav)

    def test_connection(self) -> dict:
        """测试当前配音适配器可用性。

        Returns:
            ``{"ok": bool, "provider": str, "message": str}``
        """
        try:
            return self._resolve_adapter().test_connection()
        except VoiceError as exc:
            return {
                "ok": False,
                "provider": self.cfg.voice_provider.value,
                "message": exc.message,
            }

    def list_voices(self) -> list[dict]:
        """列出当前适配器已注册的音色。

        Returns:
            音色信息列表；适配器不支持或服务不可用时返回空列表。
        """
        try:
            adapter = self._resolve_adapter()
        except VoiceError:
            return []
        lister = getattr(adapter, "list_voices", None)
        if not callable(lister):
            return []
        try:
            return lister() or []
        except Exception as exc:  # noqa: BLE001 - 列表失败不应中断调用方
            _log.warning("音色列表获取失败：%s", exc)
            return []

    def resolve_ref_wav(self, voice_id: str) -> tuple[str, str]:
        """按音色 ID 补齐参考音频与其转写。

        Args:
            voice_id: 音色 ID。

        Returns:
            ``(参考音频路径, 转写文本)``；适配器不支持或查不到时返回 ``("", "")``。
        """
        try:
            adapter = self._resolve_adapter()
        except VoiceError:
            return "", ""
        resolver = getattr(adapter, "resolve_ref_wav", None)
        if not callable(resolver):
            return "", ""
        try:
            return resolver(voice_id) or ("", "")
        except Exception as exc:  # noqa: BLE001 - 补齐失败不应中断配音
            _log.warning("参考音频补齐失败（%s）：%s", voice_id, exc)
            return "", ""

    # ------------------------------------------------------------------ #
    @staticmethod
    def probe_duration(wav_path: str) -> float:
        """读取音频时长（秒）。探测失败返回 ``0.0``。

        Args:
            wav_path: 音频文件路径。

        Returns:
            时长（秒）。
        """
        from app.utils.ffmpeg_utils import probe_duration

        try:
            return probe_duration(wav_path)
        except Exception as exc:  # noqa: BLE001 - 探测失败不应中断流水线
            _log.warning("音频时长探测失败 %s：%s", Path(wav_path).name, exc)
            return 0.0
