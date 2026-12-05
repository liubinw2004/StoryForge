"""配音适配器注册表：provider → 适配器类。

与视频适配器注册表（``app/services/adapters/__init__.py``）结构完全一致，
便于后续扩展更多 TTS 引擎（只需加一个类 + 一行注册）。
"""

from __future__ import annotations

from app.models.enums import VoiceProvider
from app.services.voice_adapters.base import (
    VoiceError,
    VoiceGeneratorInterface,
    VoiceRef,
)
from app.services.voice_adapters.mock_voice_adapter import MockVoiceAdapter
from app.services.voice_adapters.voxcpm2_voice_adapter import VoxCPM2VoiceAdapter

__all__ = [
    "VoiceError",
    "VoiceRef",
    "VoiceGeneratorInterface",
    "MockVoiceAdapter",
    "VoxCPM2VoiceAdapter",
    "VOICE_ADAPTER_REGISTRY",
]

#: 配音适配器注册表：按 :class:`VoiceProvider` 路由到具体实现类。
VOICE_ADAPTER_REGISTRY: dict[VoiceProvider, type[VoiceGeneratorInterface]] = {
    VoiceProvider.MOCK: MockVoiceAdapter,
    VoiceProvider.VOXCPM2: VoxCPM2VoiceAdapter,
}
