"""人声一致性增量的单元测试。

覆盖：
- 数据模型向后兼容（旧 config.json 无 voice 字段）
- Mock 配音适配器（零成本链路）
- 声纹评分器的判定逻辑（拒识区）
- voice 阶段编排（speaker 解析 / 旁白兜底 / 时长只延长不缩短）
- 音轨混流（成片必须含音轨）
- CriticAgent 音色一致性聚合（声纹打分，不经 LLM）

真实 VoxCPM2 引擎不在本文件测试（需 GPU 与独立服务），见
``docs/人声一致性设计.md`` §10 验收标准。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.agents.critic_agent import CriticAgent
from app.models.enums import ShotState, TaskState, VoiceProvider
from app.models.schemas import (
    Character,
    Config,
    PipelineRunRequest,
    ScriptDocument,
    Shot,
    ShotResult,
    VideoScore,
)
from app.services.task_manager import StageName, TaskManager
from app.services.voice_adapters import VOICE_ADAPTER_REGISTRY, VoiceRef
from app.services.voice_generator import VoiceGenerator
from app.services.voice_scorer import VoiceScorer
from app.utils.ffmpeg_utils import make_mock_video, mux_audio, probe_duration


class TestVoiceModelCompat(unittest.TestCase):
    """数据模型向后兼容。"""

    def test_old_config_json_loads(self) -> None:
        """旧 config.json（无任何 voice 字段）必须能加载且取默认值。"""
        cfg = Config(**{"llm_mode": "ollama", "video_provider": "mock"})
        self.assertIs(cfg.voice_provider, VoiceProvider.MOCK)
        self.assertEqual(cfg.voice_base_url, "http://127.0.0.1:8100")
        self.assertTrue(cfg.voice_consistency_lock)
        self.assertEqual(cfg.voice_best_of_n, 4)
        self.assertEqual(cfg.voice_sim_accept, 0.65)
        self.assertEqual(cfg.voice_sim_reject, 0.55)

    def test_default_params_are_measured_best(self) -> None:
        """默认推理参数必须是实测最稳组合（cfg=1.0/ts=10），非 VoxCPM2 默认 2.0。"""
        cfg = Config()
        self.assertEqual(cfg.voice_cfg_value, 1.0)
        self.assertEqual(cfg.voice_inference_timesteps, 10)

    def test_voice_provider_registry_complete(self) -> None:
        """每个 VoiceProvider 都必须注册适配器。"""
        for provider in VoiceProvider:
            self.assertIn(provider, VOICE_ADAPTER_REGISTRY)

    def test_stage_order_voice_between_script_and_director(self) -> None:
        """voice 必须插在 script 与 director 之间（配音时长决定镜头时长）。"""
        self.assertEqual(
            StageName.ALL,
            ("story", "script", "voice", "director", "concat", "critic"),
        )


class TestVoiceRef(unittest.TestCase):
    """音色锚点。"""

    def test_empty_detection(self) -> None:
        self.assertTrue(VoiceRef().is_empty())
        self.assertFalse(VoiceRef(voice_id="x").is_empty())
        self.assertFalse(VoiceRef(ref_wav="a.wav").is_empty())
        self.assertFalse(VoiceRef(voice_card="(年轻女性)").is_empty())

    def test_resolve_from_character(self) -> None:
        """从角色定义解析音色锚点。"""
        cfg = Config()
        ch = Character(
            name="林夏",
            voice_id="4566215b",
            voice_ref_wav="a.wav",
            voice_ref_text="转写",
        )
        ref = VoiceGenerator.resolve_voice_ref(ch, cfg)
        self.assertEqual(ref.voice_id, "4566215b")
        self.assertEqual(ref.ref_wav, "a.wav")
        self.assertEqual(ref.ref_text, "转写")

    def test_narrator_uses_config_voice(self) -> None:
        """旁白（character=None）取配置的旁白音色。"""
        cfg = Config(narrator_voice_id="narr01")
        ref = VoiceGenerator.resolve_voice_ref(None, cfg)
        self.assertEqual(ref.voice_id, "narr01")


class TestMockVoiceAdapter(unittest.TestCase):
    """Mock 配音：零成本链路。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.gen = VoiceGenerator(Config())

    def test_generates_wav(self) -> None:
        out = self.gen.generate("测试台词", VoiceRef(voice_id="v1"), str(self.tmp / "a.wav"))
        self.assertTrue(Path(out).exists())
        self.assertGreater(Path(out).stat().st_size, 0)
        self.assertGreater(probe_duration(out), 0.5)

    def test_duration_scales_with_text(self) -> None:
        """时长按文本长度估算（约 4.5 字/秒）。"""
        short = self.gen.generate("短", VoiceRef(), str(self.tmp / "s.wav"))
        long = self.gen.generate("这是一句明显更长的测试台词内容", VoiceRef(), str(self.tmp / "l.wav"))
        self.assertLess(probe_duration(short), probe_duration(long))

    def test_rejects_empty_text(self) -> None:
        from app.services.voice_adapters import VoiceError

        with self.assertRaises(VoiceError):
            self.gen.generate("   ", VoiceRef(), str(self.tmp / "x.wav"))

    def test_test_connection_ok(self) -> None:
        result = self.gen.test_connection()
        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "mock")


class TestVoiceScorerJudge(unittest.TestCase):
    """声纹判定必须留拒识区，不硬判。"""

    def setUp(self) -> None:
        self.scorer = VoiceScorer()

    def test_accept_above_threshold(self) -> None:
        self.assertEqual(self.scorer.judge(0.82, 0.65, 0.55), "accept")

    def test_reject_below_threshold(self) -> None:
        self.assertEqual(self.scorer.judge(0.40, 0.65, 0.55), "reject")

    def test_retry_in_grey_zone(self) -> None:
        self.assertEqual(self.scorer.judge(0.60, 0.65, 0.55), "retry")

    def test_unknown_for_negative(self) -> None:
        """-1.0 表示无法判定（音频过短/环境缺失），不得硬判。"""
        self.assertEqual(self.scorer.judge(-1.0, 0.65, 0.55), "unknown")

    def test_missing_files_return_unknown(self) -> None:
        """音频不存在时返回 -1.0，不抛异常。"""
        sim = self.scorer.score("/nonexistent/ref.wav", "/nonexistent/test.wav")
        self.assertEqual(sim, -1.0)


class TestCriticVoiceAggregation(unittest.TestCase):
    """音色一致性由声纹聚合，不经 LLM。"""

    def test_all_unknown_marks_skipped(self) -> None:
        """全部无法判定时标记 voice_skipped，不计入总分。"""
        shots = [ShotResult(shot_id="s1", voice_sim=-1.0)]
        score, skipped = CriticAgent._aggregate_voice(shots)
        self.assertTrue(skipped)
        self.assertEqual(score, 0.0)

    def test_no_voice_marks_skipped(self) -> None:
        score, skipped = CriticAgent._aggregate_voice([])
        self.assertTrue(skipped)

    def test_high_similarity_maps_to_high_score(self) -> None:
        shots = [ShotResult(shot_id=f"s{i}", voice_sim=0.85) for i in range(3)]
        score, skipped = CriticAgent._aggregate_voice(shots)
        self.assertFalse(skipped)
        self.assertEqual(score, 10.0)

    def test_accept_threshold_maps_to_7_5(self) -> None:
        """接受阈值 0.65 映射为 7.5 分。"""
        shots = [ShotResult(shot_id="s1", voice_sim=0.65)]
        score, _ = CriticAgent._aggregate_voice(shots)
        self.assertAlmostEqual(score, 7.5, places=1)

    def test_reject_threshold_maps_to_5(self) -> None:
        """拒绝阈值 0.55 映射为 5.0 分。"""
        shots = [ShotResult(shot_id="s1", voice_sim=0.55)]
        score, _ = CriticAgent._aggregate_voice(shots)
        self.assertAlmostEqual(score, 5.0, places=1)

    def test_negative_sim_excluded(self) -> None:
        """无法判定的镜头不参与平均。"""
        shots = [
            ShotResult(shot_id="s1", voice_sim=0.85),
            ShotResult(shot_id="s2", voice_sim=-1.0),
        ]
        score, skipped = CriticAgent._aggregate_voice(shots)
        self.assertFalse(skipped)
        self.assertEqual(score, 10.0)


class TestMuxAudio(unittest.TestCase):
    """音轨混流。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.gen = VoiceGenerator(Config())

    def test_mux_produces_audio_stream(self) -> None:
        """混流后成片必须含音轨。"""
        import json

        from app.utils.ffmpeg_utils import _ffprobe_bin, _run

        vid = make_mock_video(str(self.tmp / "v.mp4"), header="S1", body_lines=["x"], duration=3)
        wav = self.gen.generate("测试台词内容", VoiceRef(), str(self.tmp / "a.wav"))
        out = mux_audio(vid, wav, str(self.tmp / "m.mp4"))

        proc = _run([
            _ffprobe_bin(), "-v", "error",
            "-show_entries", "stream=codec_type,codec_name",
            "-of", "json", out,
        ])
        streams = json.loads(proc.stdout)["streams"]
        types = {s["codec_type"] for s in streams}
        self.assertIn("video", types)
        self.assertIn("audio", types)

    def test_mux_missing_audio_raises(self) -> None:
        from app.utils.ffmpeg_utils import FFmpegError

        vid = make_mock_video(str(self.tmp / "v2.mp4"), header="S2", body_lines=["x"], duration=2)
        with self.assertRaises(FFmpegError):
            mux_audio(vid, str(self.tmp / "nope.wav"), str(self.tmp / "m2.mp4"))


class TestVoiceStage(unittest.TestCase):
    """voice 阶段编排。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = Config()
        self.mgr = TaskManager()
        self.tid = self.mgr.create_task(self.tmp, self.cfg)
        self.mgr.set_request(self.tid, PipelineRunRequest(dialogue="t"), self.cfg)

    def _script(self, shots, characters=None) -> ScriptDocument:
        return ScriptDocument(
            title="t",
            characters=characters or [Character(name="林夏", voice_id="4566215b")],
            shots=shots,
        )

    def test_generates_audio_per_shot(self) -> None:
        script = self._script([
            Shot(shot_id="shot_001", dialogue="第一句台词", speaker="林夏", duration=4, prompt="p"),
            Shot(shot_id="shot_002", dialogue="第二句台词", speaker="林夏", duration=4, prompt="p"),
        ])
        self.mgr._records[self.tid].script = script
        self.assertTrue(self.mgr._run_voice_stage(self.tid))

        status = self.mgr.get(self.tid)
        self.assertEqual(status.stages["voice"].state, TaskState.SUCCESS)
        for item in status.shots:
            self.assertIsNotNone(item.audio_path)
            self.assertTrue((self.tmp / item.audio_path).exists())
            self.assertGreater(item.audio_duration, 0)

    def test_duration_only_extends_never_shortens(self) -> None:
        """镜头时长只延长不缩短：配音短不得压缩画面。"""
        script = self._script([
            Shot(shot_id="shot_001", dialogue="短", speaker="林夏", duration=8, prompt="p"),
        ])
        self.mgr._records[self.tid].script = script
        self.mgr._run_voice_stage(self.tid)
        self.assertEqual(script.shots[0].duration, 8, "配音短于镜头时不得缩短")

    def test_duration_extends_when_speech_too_long(self) -> None:
        """配音长于镜头时必须延长（否则台词说不完）。"""
        script = self._script([
            Shot(shot_id="shot_001", dialogue="这是一句相当长的台词内容需要更多时间", speaker="林夏", duration=2, prompt="p"),
        ])
        self.mgr._records[self.tid].script = script
        self.mgr._run_voice_stage(self.tid)
        self.assertGreater(script.shots[0].duration, 2, "配音说不完时必须延长")

    def test_unknown_speaker_falls_back_to_narrator(self) -> None:
        """speaker 不在角色列表时按旁白处理，复用首个角色音色。"""
        script = self._script([
            Shot(shot_id="shot_001", dialogue="台词", speaker="不存在的角色", duration=4, prompt="p"),
        ])
        self.mgr._records[self.tid].script = script
        self.assertTrue(self.mgr._run_voice_stage(self.tid))
        status = self.mgr.get(self.tid)
        self.assertIsNotNone(status.shots[0].audio_path)

    def test_empty_dialogue_skips_voice(self) -> None:
        """无对白时跳过配音阶段。"""
        script = self._script([Shot(shot_id="shot_001", dialogue="", duration=4, prompt="p")])
        self.mgr._records[self.tid].script = script
        self.assertTrue(self.mgr._run_voice_stage(self.tid))
        status = self.mgr.get(self.tid)
        self.assertEqual(status.stages["voice"].state, TaskState.SUCCESS)
        self.assertEqual(status.shots, [])

    def test_no_voice_source_skips_fast_without_generating(self) -> None:
        """角色与配置都没有音色时，快速失败并给出指引，且不发起任何合成请求。"""
        script = self._script(
            [Shot(shot_id="shot_001", dialogue="台词", speaker="林夏", duration=4, prompt="p")],
            characters=[Character(name="林夏")],  # 无 voice_id / ref_wav / voice_card
        )
        self.mgr._records[self.tid].script = script
        with mock.patch.object(
            VoiceGenerator, "generate", side_effect=AssertionError("不应发起合成")
        ):
            self.assertTrue(
                self.mgr._run_voice_stage(self.tid),
                "缺音色时必须继续流水线（降级无声）",
            )
        status = self.mgr.get(self.tid)
        self.assertEqual(status.stages["voice"].state, TaskState.FAILED)
        self.assertIn("未配置", status.stages["voice"].detail)
        self.assertIsNone(status.shots[0].audio_path if status.shots else None)

    def test_default_voice_id_alone_is_enough(self) -> None:
        """角色无音色但配置了默认音色时，预检应放行。"""
        cfg = Config(default_voice_id="4566215b")
        tid = self.mgr.create_task(self.tmp, cfg)
        self.mgr.set_request(tid, PipelineRunRequest(dialogue="t"), cfg)
        script = self._script(
            [Shot(shot_id="shot_001", dialogue="台词", speaker="林夏", duration=4, prompt="p")],
            characters=[Character(name="林夏")],
        )
        self.mgr._records[tid].script = script
        self.assertTrue(self.mgr._run_voice_stage(tid))
        self.assertEqual(self.mgr.get(tid).stages["voice"].state, TaskState.SUCCESS)

    def test_narrator_voice_id_alone_is_enough(self) -> None:
        """仅配置旁白音色也算有来源（speaker 未命中角色时走旁白兜底）。"""
        cfg = Config(narrator_voice_id="4566215b")
        tid = self.mgr.create_task(self.tmp, cfg)
        self.mgr.set_request(tid, PipelineRunRequest(dialogue="t"), cfg)
        script = self._script(
            [Shot(shot_id="shot_001", dialogue="台词", speaker="", duration=4, prompt="p")],
            characters=[Character(name="林夏")],
        )
        self.mgr._records[tid].script = script
        self.assertTrue(self.mgr._run_voice_stage(tid))
        self.assertEqual(self.mgr.get(tid).stages["voice"].state, TaskState.SUCCESS)

    def test_has_any_voice_source_matches_fallback_chain(self) -> None:
        """预检判定与兜底链一致：三者皆空才判为无来源。"""
        bare = ScriptDocument(title="t", characters=[Character(name="林夏")], shots=[])
        self.assertFalse(self.mgr._has_any_voice_source(bare, Config()))
        self.assertTrue(
            self.mgr._has_any_voice_source(bare, Config(default_voice_id="x"))
        )
        self.assertTrue(
            self.mgr._has_any_voice_source(bare, Config(narrator_voice_id="x"))
        )
        with_char = ScriptDocument(
            title="t", characters=[Character(name="林夏", voice_id="x")], shots=[]
        )
        self.assertTrue(self.mgr._has_any_voice_source(with_char, Config()))

    def test_voice_failure_does_not_abort_pipeline(self) -> None:
        """配音全部失败时降级为无声，不终止流水线。"""
        script = self._script([
            Shot(shot_id="shot_001", dialogue="台词", speaker="林夏", duration=4, prompt="p"),
        ])
        self.mgr._records[self.tid].script = script
        with mock.patch.object(
            VoiceGenerator, "generate", side_effect=RuntimeError("配音服务不可用")
        ):
            self.assertTrue(
                self.mgr._run_voice_stage(self.tid),
                "配音失败必须继续流水线（降级无声）",
            )
        status = self.mgr.get(self.tid)
        self.assertEqual(status.stages["voice"].state, TaskState.FAILED)

    def test_mux_without_audio_returns_original(self) -> None:
        """无配音文件时返回原成片路径。"""
        script = self._script([Shot(shot_id="shot_001", dialogue="", duration=4, prompt="p")])
        self.mgr._records[self.tid].script = script
        result = self.mgr._mux_voice_track(self.tid, str(self.tmp / "final.mp4"))
        self.assertEqual(result, str(self.tmp / "final.mp4"))

    def test_director_stage_preserves_voice_fields(self) -> None:
        """进入 director 阶段时不得丢掉已生成的配音信息。

        voice 阶段在 director 之前跑过；若 director 用全新 ShotResult 覆盖，
        audio_path / voice_sim 会全部丢失，前端徽章与试听按钮就没了。
        """
        script = self._script([
            Shot(shot_id="shot_001", dialogue="台词", speaker="林夏", duration=4, prompt="p"),
        ])
        self.mgr._records[self.tid].script = script
        self.mgr.set_shots(self.tid, [
            ShotResult(
                shot_id="shot_001",
                state=ShotState.WAITING,
                audio_path="audio/shot_001.wav",
                audio_duration=3.2,
                voice_sim=0.81,
                voice_candidates=4,
                voice_speaker="林夏",
            ),
        ])

        self.mgr._init_director_stage(self.tid)

        shot = self.mgr.get(self.tid).shots[0]
        self.assertEqual(shot.audio_path, "audio/shot_001.wav", "配音路径必须保留")
        self.assertAlmostEqual(shot.voice_sim, 0.81, places=3)
        self.assertEqual(shot.voice_candidates, 4)
        self.assertEqual(shot.voice_speaker, "林夏")
        # 视频字段必须清空：分镜可能已改，旧视频不再对应当前脚本
        self.assertIsNone(shot.video_path)
        self.assertEqual(shot.state, ShotState.WAITING)

    def test_voice_inputs_changed_ignores_prompt_only_edits(self) -> None:
        """只改 prompt / camera / duration 不应触发重配（省掉几分钟的 Best-of-N）。"""
        old = self._script([
            Shot(shot_id="shot_001", dialogue="台词", speaker="林夏", duration=4, prompt="p"),
        ])
        new = old.model_copy(deep=True)
        new.shots[0].prompt = "改过的提示词"
        new.shots[0].camera = "特写"
        new.shots[0].duration = 6
        self.assertFalse(TaskManager._voice_inputs_changed(old, new))

    def test_voice_inputs_changed_detects_voice_and_dialogue(self) -> None:
        """音色锚点 / 说话人 / 台词变更必须触发重配。"""
        old = self._script([
            Shot(shot_id="shot_001", dialogue="台词", speaker="林夏", duration=4, prompt="p"),
        ])

        voice_changed = old.model_copy(deep=True)
        voice_changed.characters[0].voice_id = "3f7b81f2"
        self.assertTrue(TaskManager._voice_inputs_changed(old, voice_changed))

        dialogue_changed = old.model_copy(deep=True)
        dialogue_changed.shots[0].dialogue = "改过的台词"
        self.assertTrue(TaskManager._voice_inputs_changed(old, dialogue_changed))

        speaker_changed = old.model_copy(deep=True)
        speaker_changed.shots[0].speaker = "别人"
        self.assertTrue(TaskManager._voice_inputs_changed(old, speaker_changed))

        self.assertTrue(TaskManager._voice_inputs_changed(None, old))


if __name__ == "__main__":
    unittest.main()
