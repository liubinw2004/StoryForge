"""MiniMax H3 本地适配器单元测试（**绝不触发真实生成**）。

用一个本地桩 HTTP 服务模拟 ``h3_api``（``E:\\ai\\h3_api\\h3_server.py``）的两个端点：

  - ``POST /generate``  multipart：图 + 参数 → mp4 字节流（同步返回）
  - ``GET  /health``    → ``{"ok": true, "device": ..., "vram_free_gb": ...}``

覆盖：落盘、multipart 字段（prompt / aspect_ratio / megapixels / duration / steps /
seed / ref_image_size / use_turbo / timeout）、宽高比与像素档位推断、
参考图缺失、``generate`` 无参考图、HTTP 失败、超时、连接失败、``test_connection`` 分支、
注册表 / 枚举 / 配置默认值。

运行（**必须禁代理**，避免本地代理拦截 127.0.0.1）：
``env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY .venv/Scripts/python.exe -m unittest tests.test_minimax_h3_adapter -v``
"""

from __future__ import annotations

import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from app.models.enums import VideoProvider
from app.models.schemas import Config
from app.services.adapters import ADAPTER_REGISTRY, MiniMaxH3Adapter
from app.services.adapters.base import VideoError
from app.services.video_generator import VideoGenerator
from app.utils.responses import ErrorCode


# --------------------------------------------------------------------------- #
# 本地桩服务
# --------------------------------------------------------------------------- #
class _Handler(BaseHTTPRequestHandler):
    """h3_api 桩处理器；行为由类属性 ``mode`` 决定。"""

    protocol_version = "HTTP/1.1"

    mode = "ok"                       # ok | http_error | empty | health_bad | health_nonjson
    generate_calls = 0
    last_fields: dict[str, str] = {}
    last_file_count = 0

    def log_message(self, *args) -> None:  # noqa: D102 - 静默日志
        pass

    def do_GET(self) -> None:  # noqa: N802
        if self.path != "/health":
            self.send_error(404)
            return
        if self.mode == "health_bad":
            body = b'{"ok": false, "device": "cuda:0"}'
        elif self.mode == "health_nonjson":
            body = b"not json"
        else:
            body = (
                b'{"ok": true, "comfyui": "http://127.0.0.1:8188", '
                b'"device": "cuda:0 NVIDIA RTX 2000 Ada", "vram_free_gb": 14.9}'
            )
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/generate":
            self.send_error(404)
            return
        type(self).generate_calls += 1

        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length)

        # 用标准库解析 multipart，避免手写切分踩边界
        import email.parser
        import io

        content_type = self.headers.get("Content-Type", "")
        message = email.parser.BytesParser().parsebytes(
            b"Content-Type: " + content_type.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + raw
        )
        fields: dict[str, str] = {}
        file_count = 0
        for part in message.get_payload() or []:
            name = part.get_param("name", header="content-disposition")
            if name == "images":
                file_count += 1
                continue
            if name:
                payload = part.get_payload(decode=True) or b""
                fields[name] = payload.decode("utf-8", "replace").strip()
        type(self).last_fields = fields
        type(self).last_file_count = file_count

        if self.mode == "http_error":
            body = b'{"detail": "boom"}'
            self.send_response(500)
        elif self.mode == "empty":
            body = b""
            self.send_response(200)
        else:
            body = b"FAKE_MP4_BYTES"
            self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _StubServer:
    """启动/停止桩服务的小工具。"""

    def __init__(self, mode: str = "ok") -> None:
        _Handler.mode = mode
        _Handler.generate_calls = 0
        _Handler.last_fields = {}
        _Handler.last_file_count = 0
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> "_StubServer":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class MiniMaxH3AdapterTest(unittest.TestCase):
    """MiniMax H3 适配器行为测试。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.frame = self.tmp / "ref.png"
        self.frame.write_bytes(b"PNG_BYTES")
        self.out = self.tmp / "out" / "shot.mp4"

    def _cfg(self, base_url: str, **overrides) -> Config:
        data = {"video_provider": VideoProvider.MINIMAX_H3, "h3_base_url": base_url}
        data.update(overrides)
        return Config(**data)

    # ---------------- 注册与默认值 ---------------- #
    def test_registered_in_adapter_registry(self) -> None:
        self.assertIs(ADAPTER_REGISTRY[VideoProvider.MINIMAX_H3], MiniMaxH3Adapter)

    def test_provider_enum_value(self) -> None:
        self.assertEqual(VideoProvider.MINIMAX_H3.value, "minimax_h3")
        self.assertIn("H3", VideoProvider.MINIMAX_H3.label)

    def test_config_defaults(self) -> None:
        cfg = Config()
        self.assertEqual(cfg.h3_base_url, "http://127.0.0.1:8200")
        self.assertEqual(cfg.h3_steps, 20)
        self.assertEqual(cfg.h3_ref_image_size, "match")
        self.assertFalse(cfg.h3_use_turbo)
        self.assertEqual(cfg.h3_timeout, 3600)

    def test_video_generator_resolves_h3_adapter(self) -> None:
        gen = VideoGenerator(Config(video_provider=VideoProvider.MINIMAX_H3))
        self.assertIsInstance(gen._resolve_adapter(), MiniMaxH3Adapter)

    # ---------------- 正常生成 ---------------- #
    def test_generate_i2v_writes_mp4(self) -> None:
        with _StubServer() as stub:
            adapter = MiniMaxH3Adapter(self._cfg(stub.base_url))
            produced = adapter.generate_i2v(
                str(self.frame), "a dragon", 5, 42, "1280x720", str(self.out)
            )
        self.assertEqual(Path(produced), self.out)
        self.assertEqual(self.out.read_bytes(), b"FAKE_MP4_BYTES")
        self.assertEqual(_Handler.generate_calls, 1)

    def test_generate_i2v_sends_expected_fields(self) -> None:
        with _StubServer() as stub:
            adapter = MiniMaxH3Adapter(self._cfg(stub.base_url, h3_steps=8))
            adapter.generate_i2v(str(self.frame), "prompt text", 4, 7, "1280x720", str(self.out))
        fields = _Handler.last_fields
        self.assertEqual(fields["prompt"], "prompt text")
        self.assertEqual(fields["aspect_ratio"], "16:9")
        self.assertEqual(fields["duration"], "4")
        self.assertEqual(fields["steps"], "8")
        self.assertEqual(fields["seed"], "7")
        self.assertEqual(fields["ref_image_size"], "match")
        self.assertEqual(fields["use_turbo"], "false")
        self.assertEqual(fields["timeout"], "3600")
        self.assertEqual(_Handler.last_file_count, 1)

    def test_portrait_size_maps_to_9_16(self) -> None:
        with _StubServer() as stub:
            adapter = MiniMaxH3Adapter(self._cfg(stub.base_url))
            adapter.generate_i2v(str(self.frame), "p", 4, 1, "720x1280", str(self.out))
        self.assertEqual(_Handler.last_fields["aspect_ratio"], "9:16")

    def test_megapixels_never_upscaled(self) -> None:
        """像素档位不得高于目标高度对应的档位（避免显存与耗时暴涨）。"""
        adapter = MiniMaxH3Adapter(Config())
        # 官方档位对应的 16:9 高度：0.2→352 / 0.4→480 / 0.7→640 / 0.98→768
        self.assertEqual(adapter._megapixels_for(352), 0.2)
        self.assertEqual(adapter._megapixels_for(480), 0.4)
        self.assertEqual(adapter._megapixels_for(720), 0.7)
        self.assertEqual(adapter._megapixels_for(768), 0.98)
        # 1080p 需求也不超过官方最高档
        self.assertLessEqual(adapter._megapixels_for(1080), 0.98)
        # 低于最小档时回落到配置的像素数
        self.assertEqual(adapter._megapixels_for(240), Config().h3_megapixels)

    def test_turbo_flag_forwarded(self) -> None:
        with _StubServer() as stub:
            adapter = MiniMaxH3Adapter(self._cfg(stub.base_url, h3_use_turbo=True, h3_steps=4))
            adapter.generate_i2v(str(self.frame), "p", 4, 1, "1280x720", str(self.out))
        self.assertEqual(_Handler.last_fields["use_turbo"], "true")
        self.assertEqual(_Handler.last_fields["steps"], "4")

    def test_legacy_generate_delegates_to_i2v(self) -> None:
        with _StubServer() as stub:
            adapter = MiniMaxH3Adapter(self._cfg(stub.base_url))
            produced = adapter.generate(
                "p", str(self.frame), 4, "1280x720", "realistic", str(self.out)
            )
        self.assertEqual(Path(produced), self.out)
        self.assertEqual(_Handler.generate_calls, 1)

    # ---------------- 参数校验 ---------------- #
    def test_generate_requires_image_ref(self) -> None:
        adapter = MiniMaxH3Adapter(Config(video_provider=VideoProvider.MINIMAX_H3))
        with self.assertRaises(VideoError) as ctx:
            adapter.generate("p", None, 4, "1280x720", "realistic", str(self.out))
        self.assertEqual(ctx.exception.code, ErrorCode.VID_INVALID_PARAM)

    def test_generate_i2v_rejects_missing_frame_file(self) -> None:
        adapter = MiniMaxH3Adapter(Config(video_provider=VideoProvider.MINIMAX_H3))
        with self.assertRaises(VideoError) as ctx:
            adapter.generate_i2v(
                str(self.tmp / "nope.png"), "p", 4, 1, "1280x720", str(self.out)
            )
        self.assertEqual(ctx.exception.code, ErrorCode.VID_INVALID_PARAM)

    def test_generate_i2v_rejects_bad_duration(self) -> None:
        adapter = MiniMaxH3Adapter(Config(video_provider=VideoProvider.MINIMAX_H3))
        with self.assertRaises(VideoError) as ctx:
            adapter.generate_i2v(str(self.frame), "p", 0, 1, "1280x720", str(self.out))
        self.assertEqual(ctx.exception.code, ErrorCode.VID_INVALID_PARAM)

    # ---------------- 失败分支 ---------------- #
    def test_http_error_raises_generate_failed(self) -> None:
        with _StubServer(mode="http_error") as stub:
            adapter = MiniMaxH3Adapter(self._cfg(stub.base_url))
            with self.assertRaises(VideoError) as ctx:
                adapter.generate_i2v(str(self.frame), "p", 4, 1, "1280x720", str(self.out))
        self.assertEqual(ctx.exception.code, ErrorCode.VID_GENERATE_FAILED)

    def test_empty_response_raises(self) -> None:
        with _StubServer(mode="empty") as stub:
            adapter = MiniMaxH3Adapter(self._cfg(stub.base_url))
            with self.assertRaises(VideoError) as ctx:
                adapter.generate_i2v(str(self.frame), "p", 4, 1, "1280x720", str(self.out))
        self.assertEqual(ctx.exception.code, ErrorCode.VID_GENERATE_FAILED)

    def test_unreachable_service_raises_api_error(self) -> None:
        # 端口 1 必然连不上
        adapter = MiniMaxH3Adapter(self._cfg("http://127.0.0.1:1"))
        with self.assertRaises(VideoError) as ctx:
            adapter.generate_i2v(str(self.frame), "p", 4, 1, "1280x720", str(self.out))
        self.assertEqual(ctx.exception.code, ErrorCode.VID_API_ERROR)

    # ---------------- test_connection ---------------- #
    def test_connection_ok(self) -> None:
        with _StubServer() as stub:
            adapter = MiniMaxH3Adapter(self._cfg(stub.base_url))
            result = adapter.test_connection()
        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "minimax_h3")
        self.assertIn("RTX 2000", result["message"])

    def test_connection_does_not_trigger_generation(self) -> None:
        """探活必须零成本：只打 /health，绝不提交生成任务。"""
        with _StubServer() as stub:
            adapter = MiniMaxH3Adapter(self._cfg(stub.base_url))
            adapter.test_connection()
        self.assertEqual(_Handler.generate_calls, 0)

    def test_connection_unreachable(self) -> None:
        adapter = MiniMaxH3Adapter(self._cfg("http://127.0.0.1:1"))
        result = adapter.test_connection()
        self.assertFalse(result["ok"])
        self.assertIn("h3_server.py", result["message"])

    def test_connection_service_not_ready(self) -> None:
        with _StubServer(mode="health_bad") as stub:
            adapter = MiniMaxH3Adapter(self._cfg(stub.base_url))
            result = adapter.test_connection()
        self.assertFalse(result["ok"])

    def test_connection_non_json(self) -> None:
        with _StubServer(mode="health_nonjson") as stub:
            adapter = MiniMaxH3Adapter(self._cfg(stub.base_url))
            result = adapter.test_connection()
        self.assertFalse(result["ok"])

    def test_base_url_trailing_slash_stripped(self) -> None:
        adapter = MiniMaxH3Adapter(self._cfg("http://127.0.0.1:8200/"))
        self.assertEqual(adapter.base_url, "http://127.0.0.1:8200")

    def test_empty_base_url_falls_back_to_default(self) -> None:
        adapter = MiniMaxH3Adapter(self._cfg(""))
        self.assertEqual(adapter.base_url, "http://127.0.0.1:8200")


if __name__ == "__main__":
    unittest.main()
