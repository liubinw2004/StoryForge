"""MiniMax H3 视频适配器（本地 ComfyUI，参考图生视频）。

与 :class:`RunningHubAdapter` 的差异：本适配器**不上云、零调用成本**，而是对接本机
``h3_api`` 服务（``E:\\ai\\h3_api\\h3_server.py``，默认 ``http://127.0.0.1:8200``），
由后者驱动本机 ComfyUI（8188）上的 MiniMax H3 ``ref2va`` 工作流。

对外仍是标准「上传首帧 → 提交 → 轮询 → 落盘」四步，只是全部落在本机：

  1) 读首帧图字节；
  2) ``POST {BASE}/generate``（multipart）提交图 + 提示词 + 参数；
  3) 服务端内部轮询 ComfyUI，**响应即 mp4 字节流**（同步等待，无需本适配器再轮询）；
  4) 写入 ``out_path``。

因此 :meth:`generate_i2v` 是一次长耗时同步调用（实测 864x480/136 帧/20 步约 9 分钟），
超时由 ``h3_timeout`` 控制。

零新增第三方依赖：仅用项目已装的 ``httpx``。
"""

from __future__ import annotations

import mimetypes
import random
from pathlib import Path

import httpx

from app.models.enums import VideoProvider
from app.services.adapters.base import VideoError, VideoGeneratorInterface
from app.utils.logger import get_logger
from app.utils.responses import ErrorCode

__all__ = ["MiniMaxH3Adapter"]

_log = get_logger("video")

#: 默认 h3_api 服务地址（与 ``E:\\ai\\h3_api\\h3_server.py`` 的默认端口一致）。
DEFAULT_BASE_URL = "http://127.0.0.1:8200"

#: 健康检查与参数校验用的短超时（秒）。生成请求单独用 ``h3_timeout``。
_HEALTH_TIMEOUT_SEC = 15.0

#: H3 服务的宽高比与像素数对照表（官方 Size Settings Reference，multiple=32）。
#: StoryForge 的 ``Resolution`` 只有 720p/1080p 两档，映射到最接近的官方档位。
_MEGAPIXELS_BY_HEIGHT: tuple[tuple[int, float], ...] = (
    (768, 0.98),
    (640, 0.7),
    (480, 0.4),
    (352, 0.2),
)


class MiniMaxH3Adapter(VideoGeneratorInterface):
    """MiniMax H3 本地适配器：调用本机 ``h3_api`` 生成视频。"""

    name = VideoProvider.MINIMAX_H3

    # ------------------------------------------------------------------ #
    # 配置
    # ------------------------------------------------------------------ #
    @property
    def base_url(self) -> str:
        """h3_api 服务地址（去掉尾部斜杠）。"""
        return (self.cfg.h3_base_url or DEFAULT_BASE_URL).rstrip("/")

    @property
    def timeout(self) -> float:
        """单段生成超时（秒）。"""
        return float(self.cfg.h3_timeout)

    def _megapixels_for(self, height: int) -> float:
        """按目标高度挑一个不高于它的官方像素档位。

        H3 的分辨率由「宽高比 + 像素数」决定，不能直接指定宽高。这里取**不超过**
        目标高度的最高档位，避免放大导致显存与耗时暴涨。
        """
        for table_height, megapixels in _MEGAPIXELS_BY_HEIGHT:
            if height >= table_height:
                return megapixels
        return self.cfg.h3_megapixels

    # ------------------------------------------------------------------ #
    # 生成
    # ------------------------------------------------------------------ #
    def generate(
        self,
        prompt: str,
        image_ref: str | None,
        duration: int,
        size: str,
        style: str,
        out_path: str,
    ) -> str:
        """旧「生成单个镜头」入口：H3 必须有参考图，等价于带随机种子的 :meth:`generate_i2v`。

        Args:
            prompt: 提示词。
            image_ref: 参考图本地路径（必填）。
            duration: 时长（秒）。
            size: 尺寸字符串（用于推断宽高比与像素档位）。
            style: 风格（忽略，风格由提示词承载）。
            out_path: 输出 mp4 绝对路径。

        Returns:
            落盘后的绝对路径。

        Raises:
            VideoError: 参数非法 / 服务不可达 / 生成失败。
        """
        if not image_ref:
            raise VideoError(
                ErrorCode.VID_INVALID_PARAM,
                "MiniMax H3 需要参考图（image_ref 不能为空）",
            )
        seed = random.randint(0, 2_147_483_647)
        return self.generate_i2v(str(image_ref), prompt, duration, seed, size, out_path)

    def generate_i2v(
        self,
        first_frame: str,
        prompt: str,
        duration: int,
        seed: int,
        size: str,
        out_path: str,
    ) -> str:
        """把首帧图作为参考图提交给本机 h3_api，等待并落盘 mp4。

        Args:
            first_frame: 参考图本地路径（必填）。
            prompt: 提示词。
            duration: 时长（秒，正整数）。
            seed: 随机种子（整数）。
            size: 尺寸字符串，用于推断宽高比与像素档位。
            out_path: 输出 mp4 绝对路径。

        Returns:
            落盘后的绝对路径。

        Raises:
            VideoError: 参数非法（``VID_INVALID_PARAM``）、服务不可达或拒绝（``VID_API_ERROR``）、
                生成失败/超时（``VID_GENERATE_FAILED``）。
        """
        width, height = self._validate_params(duration, size, out_path)

        frame_path = Path(first_frame)
        if not frame_path.is_file():
            raise VideoError(
                ErrorCode.VID_INVALID_PARAM, f"参考图不存在：{first_frame}"
            )

        aspect_ratio = "16:9" if width >= height else "9:16"
        megapixels = self._megapixels_for(height)

        mime = mimetypes.guess_type(frame_path.name)[0] or "image/png"
        files = [("images", (frame_path.name, frame_path.read_bytes(), mime))]
        data = {
            "prompt": prompt,
            "aspect_ratio": aspect_ratio,
            "megapixels": str(megapixels),
            "duration": str(int(duration)),
            "steps": str(int(self.cfg.h3_steps)),
            "seed": str(int(seed)),
            "ref_image_size": self.cfg.h3_ref_image_size,
            "use_turbo": str(bool(self.cfg.h3_use_turbo)).lower(),
            "timeout": str(int(self.timeout)),
        }

        _log.info(
            "MiniMax H3 生成中：aspect=%s megapixels=%s duration=%ss steps=%s seed=%s",
            aspect_ratio,
            megapixels,
            duration,
            self.cfg.h3_steps,
            seed,
        )

        try:
            # 回环地址不走系统代理；生成是长耗时同步调用，超时取配置值
            with httpx.Client(
                timeout=httpx.Timeout(self.timeout + 60.0), trust_env=False
            ) as client:
                response = client.post(
                    f"{self.base_url}/generate", files=files, data=data
                )
        except httpx.TimeoutException as exc:
            raise VideoError(
                ErrorCode.VID_GENERATE_FAILED,
                f"MiniMax H3 生成超时（超过 {self.timeout:.0f} 秒）：{exc}",
            ) from exc
        except httpx.HTTPError as exc:
            raise VideoError(
                ErrorCode.VID_API_ERROR,
                f"无法连接 MiniMax H3 服务（{self.base_url}）：{exc}",
            ) from exc

        if response.status_code != 200:
            raise VideoError(
                ErrorCode.VID_GENERATE_FAILED,
                f"MiniMax H3 生成失败（HTTP {response.status_code}）：{response.text[:500]}",
            )
        if not response.content:
            raise VideoError(ErrorCode.VID_GENERATE_FAILED, "MiniMax H3 返回了空响应")

        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_bytes(response.content)
        return out_path

    # ------------------------------------------------------------------ #
    # 探活
    # ------------------------------------------------------------------ #
    def test_connection(self) -> dict:
        """零成本探针：只调 ``/health``，**绝不触发真实生成**（本地跑一次要数分钟）。

        Returns:
            ``{"ok": bool, "provider": str, "message": str}``
        """
        url = f"{self.base_url}/health"
        try:
            response = httpx.get(url, timeout=_HEALTH_TIMEOUT_SEC, trust_env=False)
        except httpx.HTTPError as exc:
            return {
                "ok": False,
                "provider": self.name.value,
                "message": (
                    f"无法连接 MiniMax H3 服务（{url}）：{exc}。"
                    "请先启动 E:\\ai\\h3_api\\h3_server.py"
                ),
            }

        if response.status_code != 200:
            return {
                "ok": False,
                "provider": self.name.value,
                "message": f"MiniMax H3 服务返回 HTTP {response.status_code}（{url}）",
            }

        try:
            payload = response.json()
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "provider": self.name.value,
                "message": f"MiniMax H3 健康检查返回非 JSON：{exc}",
            }

        if not payload.get("ok"):
            return {
                "ok": False,
                "provider": self.name.value,
                "message": f"MiniMax H3 服务未就绪：{payload}",
            }

        vram_free = payload.get("vram_free_gb")
        detail = f"设备 {payload.get('device') or '未知'}"
        if vram_free is not None:
            detail += f"，可用显存 {vram_free} GB"
        return {
            "ok": True,
            "provider": self.name.value,
            "message": f"MiniMax H3 就绪（{detail}）",
        }
