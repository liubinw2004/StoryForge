"""TaskManager：内存任务表 + 后台线程 + 三套状态机（任务/阶段/镜头）。

- 任务表用 ``threading.RLock`` 保护读写；
- 长流水线在后台线程中执行（由路由层启动 ``threading.Thread(daemon=True)``）；
- 单镜头失败不阻断流程；仅当**全部镜头失败**时任务级才置 failed；
- 增量：新增 ``story`` 阶段（置于最前）与剪辑导出（``export_edit_plan``）。
"""

from __future__ import annotations

import json
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from app.agents.critic_agent import CriticAgent
from app.agents.director_agent import DirectorAgent
from app.agents.script_agent import ScriptAgent
from app.agents.story_agent import StoryAgent
from app.models.enums import ShotState, TaskState
from app.models.schemas import (
    ClipEdit,
    Config,
    ConfirmScriptRequest,
    EvaluationReport,
    ExportRequest,
    PipelineRunRequest,
    ScriptDocument,
    ShotResult,
    StageStatus,
    StoryDocument,
    TaskStatus,
)
from app.services.first_frame_chain import FirstFrameChain
from app.services.llm_client import build_llm_client
from app.services.video_generator import VideoGenerator
from app.services.voice_generator import VoiceGenerator, VoiceRef
from app.services.voice_scorer import VoiceScorer
from app.utils.ffmpeg_utils import concat_videos, export_from_edl, probe_duration
from app.utils.logger import format_task_log, get_logger
from app.utils.paths import Paths
from app.utils.responses import ErrorCode, err_msg

__all__ = ["TaskManager", "StageName", "NormalizedClip"]

_log = get_logger("task")


class StageName:
    """流水线阶段名常量。"""

    STORY = "story"
    SCRIPT = "script"
    VOICE = "voice"          # 增量：逐镜配音 + 声纹校验
    DIRECTOR = "director"
    CONCAT = "concat"
    CRITIC = "critic"

    ALL: tuple[str, ...] = ("story", "script", "voice", "director", "concat", "critic")


class NormalizedClip(NamedTuple):
    """归一化后的单个可导出片段（增量：新增第 5 位 ``clip_id``）。

    字段顺序刻意保持 ``(shot_id, video_path, start, end, clip_id)``：
    **前 4 位与旧 4 元组逐字一致**，护既有 ``result[0][0..3]`` 按位断言
    （见 ``tests/test_clip_normalize.py``）。
    """

    shot_id: str              # 关联镜头 ID（对应 ``ShotResult.shot_id``）
    video_path: str           # 相对任务目录的源片段路径
    start: float              # 裁剪起点（秒）
    end: float | None         # 裁剪终点（秒）；None = 整段不裁剪
    clip_id: str | None       # 有效 id 的显式部分（split 段唯一）；缺省 None


@dataclass
class _TaskRecord:
    """任务内部记录（不对外暴露绝对路径）。"""

    task_id: str
    directory: Path
    config: Config
    request: PipelineRunRequest | None = None
    story: StoryDocument | None = None
    script: ScriptDocument | None = None
    report: EvaluationReport | None = None
    shots: list[ShotResult] = field(default_factory=list)
    chain: FirstFrameChain | None = None   # 串行首帧链编排器（director 阶段内）


class TaskManager:
    """任务管理器（单进程内存实现，进程重启后任务表清空）。"""

    def __init__(self) -> None:
        """初始化空任务表。"""
        self._records: dict[str, _TaskRecord] = {}
        self._status: dict[str, TaskStatus] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    def create_task(self, directory: str | Path, config: Config | None = None) -> str:
        """创建任务并初始化状态机。

        Args:
            directory: 任务输出目录（绝对路径）。
            config: 任务使用的配置快照。

        Returns:
            新任务 ID。
        """
        task_id = uuid.uuid4().hex[:12]
        abs_dir = Path(directory).resolve()
        with self._lock:
            self._records[task_id] = _TaskRecord(
                task_id=task_id,
                directory=abs_dir,
                config=config or Config(),
            )
            self._status[task_id] = TaskStatus(
                task_id=task_id,
                state=TaskState.PENDING,
                output_dir=Paths.to_rel_outputs(abs_dir),
                stages={name: StageStatus(name=name) for name in StageName.ALL},
                shots=[],
                logs=[],
                started_at=time.time(),
            )
        return task_id

    def import_storyboard(
        self,
        task_id: str,
        story: StoryDocument | None,
        script: ScriptDocument,
        request: PipelineRunRequest,
    ) -> None:
        """直接导入外部分镜脚本并进入首帧链待命（供 /api/pipeline/import 使用）。

        与 run_pipeline 的区别：**不调用 LLM、不配音、不校验时长**，直接把现成的
        story/script 落到任务记录里，然后进入 director 阶段等待上传初始图。
        适用于用户已在外部写好分镜、只需 StoryForge 承载首帧链的场景。
        """
        record = self._records.get(task_id)
        if record is None:
            return
        out_dir = record.directory
        with self._lock:
            record.request = request
            if story is not None:
                record.story = story
                self._write_json(out_dir / "story.json", story.model_dump(mode="json"))
            record.script = script
            self._write_json(out_dir / "script.json", script.model_dump(mode="json"))
            self.set_state(task_id, TaskState.RUNNING)

        if story is not None:
            self.update_stage(
                task_id, StageName.STORY, TaskState.SUCCESS,
                f"外部导入：共 {len(story.beats)} 个情节点",
            )
            self.append_log(task_id, f"已导入剧情《{story.title}》（共 {len(story.beats)} 个情节点）")
        self.update_stage(
            task_id, StageName.SCRIPT, TaskState.SUCCESS,
            f"外部导入：共 {len(script.shots)} 个镜头",
        )
        self.update_stage(task_id, StageName.VOICE, TaskState.SUCCESS, "外部导入，未配音")
        self.append_log(task_id, f"已导入分镜《{script.title}》，共 {len(script.shots)} 个镜头")
        self._init_director_stage(task_id)

    def set_request(self, task_id: str, request: PipelineRunRequest, config: Config) -> None:
        """记录任务的请求参数与配置快照。"""
        with self._lock:
            record = self._records.get(task_id)
            if record is not None:
                record.request = request
                record.config = config

    def exists(self, task_id: str) -> bool:
        """任务是否存在。"""
        with self._lock:
            return task_id in self._records

    # ------------------------------------------------------------------ #
    # 读取
    # ------------------------------------------------------------------ #
    def get(self, task_id: str) -> TaskStatus | None:
        """返回任务状态深拷贝（供 API 序列化）。"""
        with self._lock:
            status = self._status.get(task_id)
            return status.model_copy(deep=True) if status else None

    def get_output_dir(self, task_id: str) -> Path | None:
        """返回任务的输出目录绝对路径。"""
        with self._lock:
            record = self._records.get(task_id)
            return record.directory if record else None

    def get_script(self, task_id: str) -> ScriptDocument | None:
        """返回任务脚本（未生成则为 None）。"""
        with self._lock:
            record = self._records.get(task_id)
            return record.script.model_copy(deep=True) if record and record.script else None

    def get_story(self, task_id: str) -> StoryDocument | None:
        """返回任务补全后的剧情（未生成/已跳过则为 None）。"""
        with self._lock:
            record = self._records.get(task_id)
            return record.story.model_copy(deep=True) if record and record.story else None

    def get_report(self, task_id: str) -> EvaluationReport | None:
        """返回任务评估报告（未生成为 None）。"""
        with self._lock:
            record = self._records.get(task_id)
            return record.report.model_copy(deep=True) if record and record.report else None

    def get_config(self, task_id: str) -> Config | None:
        """返回任务配置快照。"""
        with self._lock:
            record = self._records.get(task_id)
            return record.config.model_copy(deep=True) if record else None

    # ------------------------------------------------------------------ #
    # 状态更新
    # ------------------------------------------------------------------ #
    def set_state(self, task_id: str, state: TaskState, error: str | None = None) -> None:
        """更新任务级状态。"""
        with self._lock:
            status = self._status.get(task_id)
            if status is None:
                return
            status.state = state
            if error is not None:
                status.error = error
            if state.is_terminal:
                status.finished_at = time.time()

    def update_stage(
        self,
        task_id: str,
        stage: str,
        state: TaskState,
        detail: str = "",
        elapsed: float | None = None,
    ) -> None:
        """更新阶段级状态。

        Args:
            task_id: 任务 ID。
            stage: 阶段名（script/director/concat/critic）。
            state: 阶段状态。
            detail: 阶段说明（如 ``shot_003/006``）。
            elapsed: 阶段耗时；为 None 时保留原值。
        """
        with self._lock:
            status = self._status.get(task_id)
            if status is None:
                return
            stage_status = status.stages.get(stage) or StageStatus(name=stage)
            stage_status.state = state
            if detail:
                stage_status.detail = detail
            if elapsed is not None:
                stage_status.elapsed = round(elapsed, 2)
            status.stages[stage] = stage_status

    def set_shots(self, task_id: str, shots: list[ShotResult]) -> None:
        """整体替换镜头列表（DirectorAgent 启动前初始化为 waiting）。"""
        with self._lock:
            status = self._status.get(task_id)
            record = self._records.get(task_id)
            if status is None or record is None:
                return
            status.shots = [shot.model_copy(deep=True) for shot in shots]
            record.shots = [shot.model_copy(deep=True) for shot in shots]

    def update_shot(self, task_id: str, shot: ShotResult) -> None:
        """按 ``shot_id`` 更新或追加单个镜头状态。"""
        with self._lock:
            status = self._status.get(task_id)
            record = self._records.get(task_id)
            if status is None or record is None:
                return
            for index, existing in enumerate(status.shots):
                if existing.shot_id == shot.shot_id:
                    status.shots[index] = shot.model_copy(deep=True)
                    break
            else:
                status.shots.append(shot.model_copy(deep=True))

            for index, existing in enumerate(record.shots):
                if existing.shot_id == shot.shot_id:
                    record.shots[index] = shot.model_copy(deep=True)
                    break
            else:
                record.shots.append(shot.model_copy(deep=True))

    def append_log(self, task_id: str, message: str) -> None:
        """追加一条供前端展示的日志行。"""
        line = format_task_log(message)
        with self._lock:
            status = self._status.get(task_id)
            if status is None:
                return
            status.logs.append(line)
            if len(status.logs) > 500:
                del status.logs[: len(status.logs) - 500]

    # ------------------------------------------------------------------ #
    # 落盘工具
    # ------------------------------------------------------------------ #
    @staticmethod
    def _write_json(path: Path, payload: dict) -> None:
        """以 UTF-8 写出 JSON 文件。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _fail(self, task_id: str, message: str) -> None:
        """把任务置为失败并记录日志。"""
        self.append_log(task_id, message)
        self.set_state(task_id, TaskState.FAILED, message)

    # ------------------------------------------------------------------ #
    # 核心流水线
    # ------------------------------------------------------------------ #
    def run_pipeline(self, task_id: str, request: PipelineRunRequest, config: Config) -> None:
        """在后台线程中执行完整流水线：story → script → director → concat → critic。

        Args:
            task_id: 任务 ID。
            request: 运行请求参数。
            config: 配置快照。
        """
        record = self._records.get(task_id)
        if record is None:
            return
        out_dir = record.directory
        self.set_request(task_id, request, config)

        try:
            self.set_state(task_id, TaskState.RUNNING)
            self.append_log(task_id, "任务开始，正在补全故事情节…")
            llm = build_llm_client(config)

            # ---------------- 阶段 1：StoryAgent（剧情补全） ---------------- #
            self.update_stage(task_id, StageName.STORY, TaskState.RUNNING, "调用 LLM 补全剧情")
            started = time.perf_counter()
            story: StoryDocument | None = None
            try:
                if request.story is not None:
                    story = request.story
                elif request.skip_story:
                    story = None
                else:
                    story = StoryAgent(llm).run(request.dialogue, request.style)
            except Exception as exc:
                elapsed = time.perf_counter() - started
                self.update_stage(task_id, StageName.STORY, TaskState.FAILED, str(exc), elapsed)
                _log.error("[pipeline:%s] 剧情补全失败：%s", task_id, exc)
                self._fail(task_id, f"剧情补全失败：{exc}")
                return

            elapsed = time.perf_counter() - started
            record.story = story
            if story is not None:
                self.update_stage(
                    task_id,
                    StageName.STORY,
                    TaskState.SUCCESS,
                    f"共 {len(story.beats)} 个情节点",
                    elapsed,
                )
                self._write_json(out_dir / "story.json", story.model_dump(mode="json"))
                self.append_log(
                    task_id, f"已补全剧情《{story.title}》，共 {len(story.beats)} 个情节点"
                )
            else:
                self.update_stage(task_id, StageName.STORY, TaskState.SUCCESS, "已跳过", elapsed)
                self.append_log(task_id, "已跳过剧情补全，直接生成脚本")

            # ---------------- 阶段 2：ScriptAgent ---------------- #
            self.update_stage(task_id, StageName.SCRIPT, TaskState.RUNNING, "调用 LLM 生成脚本")
            started = time.perf_counter()
            try:
                script = ScriptAgent(llm).run(
                    story or request.dialogue,
                    request.style,
                    request.shot_count,
                    request.shot_duration,
                )
            except Exception as exc:
                elapsed = time.perf_counter() - started
                self.update_stage(task_id, StageName.SCRIPT, TaskState.FAILED, str(exc), elapsed)
                _log.error("[pipeline:%s] 脚本生成失败：%s", task_id, exc)
                self._fail(task_id, f"脚本生成失败：{exc}")
                return

            elapsed = time.perf_counter() - started
            record.script = script
            self.update_stage(
                task_id,
                StageName.SCRIPT,
                TaskState.SUCCESS,
                f"共 {len(script.shots)} 个镜头",
                elapsed,
            )
            self._write_json(out_dir / "script.json", script.model_dump(mode="json"))
            self.append_log(task_id, f"已生成脚本《{script.title}》，共 {len(script.shots)} 个镜头")

            # ---------------- 阶段 3：voice（逐镜配音 + 声纹校验） ---------------- #
            # 必须在 director 之前：配音时长决定镜头时长，避免「台词说不完」。
            if not self._run_voice_stage(task_id):
                return

            # ---------------- 人工确认门（review=true 时挂起等待确认） ---------------- #
            if request.review:
                self.set_state(task_id, TaskState.AWAITING_REVIEW)
                self.append_log(task_id, "脚本已生成，等待人工确认分镜后再生成视频")
                return

            # ---------------- 阶段 4：director（等待初始图 + 逐段确认） ---------------- #
            self._init_director_stage(task_id)
        except Exception as exc:  # 兜底：任何未预期异常都不让后台线程静默死亡
            _log.exception("[pipeline:%s] 任务异常", task_id)
            self._fail(task_id, f"任务异常：{exc}")

    # ------------------------------------------------------------------ #
    # 阶段 3：配音（人声一致性增量）
    # ------------------------------------------------------------------ #
    def _run_voice_stage(self, task_id: str) -> bool:
        """逐镜配音并做声纹校验。

        流程：按 ``shot.speaker`` 查角色音色锚点 → 生成 N 个候选（Best-of-N）
        → 声纹打分选最像的 → 低于拒绝阈值则整批重生成一次。

        **失败不终止任务**：配音是增强项，失败时降级为「无声视频」继续流水线，
        并在日志与 ``record`` 中标注，避免因配音服务不可用而无法出片。

        Args:
            task_id: 任务 ID。

        Returns:
            ``True`` 继续后续阶段；``False`` 任务已终止。
        """
        record = self._records.get(task_id)
        if record is None or record.script is None:
            return True

        script = record.script
        config = record.config
        out_dir = record.directory
        shots = [s for s in script.shots if s.dialogue and s.dialogue.strip()]
        total = len(script.shots)

        self.update_stage(
            task_id, StageName.VOICE, TaskState.RUNNING, f"配音中（0/{total}）"
        )

        if not shots:
            self.update_stage(task_id, StageName.VOICE, TaskState.SUCCESS, "无对白，跳过", 0.0)
            self.append_log(task_id, "脚本无对白，跳过配音阶段")
            return True

        # 预检：没有任何音色来源时，逐镜必然全部失败并静默降级为无声成片，
        # 用户往往等到成片没声音才发现。此处提前拦下并给出可操作的指引。
        # 不终止任务——voice 阶段在确认门之前，用户仍可在确认区为角色分配音色后重配。
        if not self._has_any_voice_source(script, config):
            hint = (
                "未配置任何音色：请在「配音配置」中选择默认音色或旁白音色，"
                "或在分镜确认区为每个角色分配音色后重新配音"
            )
            _log.warning("[pipeline:%s] 跳过配音：%s", task_id, hint)
            self.update_stage(
                task_id, StageName.VOICE, TaskState.FAILED, "未配置音色（降级无声）", 0.0
            )
            self.append_log(task_id, f"配音已跳过，成片将无声：{hint}")
            return True

        started = time.perf_counter()
        gen = VoiceGenerator(config)
        scorer = VoiceScorer() if config.voice_consistency_lock else None
        # Mock 模式无从校验声纹，跳过打分（voice_sim 恒 1.0）
        if scorer is not None and config.voice_provider.value == "mock":
            scorer = None

        audio_dir = out_dir / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        char_map = {c.name: c for c in script.characters}

        results: dict[str, dict] = {}
        for index, shot in enumerate(script.shots, 1):
            self.update_stage(
                task_id, StageName.VOICE, TaskState.RUNNING,
                f"配音中（{index}/{total}）",
            )
            if not shot.dialogue or not shot.dialogue.strip():
                continue

            character = char_map.get(shot.speaker) if shot.speaker else None
            voice_ref = VoiceGenerator.resolve_voice_ref(character, config)

            # 兜底链：角色未分配音色 → 默认音色 → 首个角色。
            # LLM 生成的角色不带 voice_id，不兜底的话 VoxCPM2 会报 VOICE_REF_MISSING。
            if voice_ref.is_empty():
                if config.default_voice_id:
                    voice_ref = VoiceRef(voice_id=config.default_voice_id)
                    who = shot.speaker or "旁白"
                    self.append_log(
                        task_id, f"{shot.shot_id} {who} 未分配音色，使用默认音色"
                    )
                elif script.characters:
                    voice_ref = VoiceGenerator.resolve_voice_ref(script.characters[0], config)
                    who = shot.speaker or "旁白"
                    self.append_log(
                        task_id, f"{shot.shot_id} {who} 未配置音色，复用首个角色音色"
                    )

            # 只有 voice_id 时声纹无从比对、Best-of-N 会退化成单候选；
            # 从音色库补出 preview.wav 作为参考音频，让校验与择优真正生效。
            if voice_ref.voice_id and not voice_ref.ref_wav:
                ref_wav, ref_text = gen.resolve_ref_wav(voice_ref.voice_id)
                if ref_wav:
                    voice_ref = VoiceRef(
                        voice_id=voice_ref.voice_id,
                        ref_wav=ref_wav,
                        ref_text=ref_text,
                        voice_card=voice_ref.voice_card,
                    )

            try:
                info = self._voice_one_shot(
                    gen, scorer, shot, voice_ref, audio_dir, config
                )
            except Exception as exc:  # noqa: BLE001 - 配音失败不应中断出片
                _log.warning("[pipeline:%s] %s 配音失败：%s", task_id, shot.shot_id, exc)
                self.append_log(task_id, f"{shot.shot_id} 配音失败（跳过）：{exc}")
                continue

            results[shot.shot_id] = info
            self.append_log(
                task_id,
                f"{shot.shot_id} 配音完成（{info['duration']:.1f}s，"
                f"声纹 {info['sim']:.2f}，候选 {info['candidates']}）",
            )

        # 写回 ShotResult，并按配音时长修正镜头时长
        self._apply_voice_results(task_id, script, results)

        elapsed = time.perf_counter() - started
        ok_count = len(results)
        if ok_count == 0:
            self.update_stage(
                task_id, StageName.VOICE, TaskState.FAILED, "全部失败（降级无声）", elapsed
            )
            self.append_log(task_id, "配音全部失败，成片将无声（不影响出片）")
            return True

        self.update_stage(
            task_id, StageName.VOICE, TaskState.SUCCESS,
            f"{ok_count}/{len(shots)} 镜已配音", elapsed,
        )
        return True

    @staticmethod
    def _has_any_voice_source(script, config) -> bool:
        """是否存在至少一个可用的音色锚点来源。

        兜底链与 :meth:`_run_voice_stage` 中的实际解析保持一致：
        角色自身音色 → 默认音色 → 首个角色音色（旁白另看 ``narrator_voice_id``）。
        任一环节能给出非空锚点即视为有来源。

        Args:
            script: 脚本（含角色表）。
            config: 全局配置。

        Returns:
            ``True`` 表示至少有一条配音能拿到音色锚点。
        """
        if config.default_voice_id or config.narrator_voice_id:
            return True
        return any(
            not VoiceGenerator.resolve_voice_ref(character, config).is_empty()
            for character in script.characters
        )

    def _voice_one_shot(
        self,
        gen: VoiceGenerator,
        scorer: VoiceScorer | None,
        shot,
        voice_ref: VoiceRef,
        audio_dir,
        config,
    ) -> dict:
        """单镜配音：Best-of-N 生成 + 声纹择优 + 必要时重生成。

        Args:
            gen: 配音门面。
            scorer: 声纹评分器；``None`` 表示跳过校验。
            shot: 镜头定义。
            voice_ref: 音色锚点。
            audio_dir: 音频输出目录。
            config: 全局配置。

        Returns:
            含 ``path`` / ``duration`` / ``sim`` / ``candidates`` 的字典。

        Raises:
            Exception: 配音适配器抛出的错误。
        """
        n = config.voice_best_of_n
        # 无声纹校验时生成 1 个即可（Best-of-N 失去意义）
        rounds = 1 if scorer is None or not voice_ref.ref_wav else n
        # 至少跑 1 轮；首轮全被拒时再补 1 轮
        max_rounds = 2 if rounds > 1 else 1

        best: tuple[float, str] | None = None
        total_candidates = 0

        for round_index in range(max_rounds):
            # 先把这一轮候选全部生成，再一次性批量打分：
            # 声纹打分单次要加载 85MB 模型（约 2 分钟），逐个打分会超时。
            paths: list[str] = []
            for cand in range(rounds):
                out_wav = audio_dir / f"{shot.shot_id}_r{round_index}_{cand}.wav"
                paths.append(gen.generate(shot.dialogue, voice_ref, str(out_wav)))
                total_candidates += 1

            if scorer is None:
                # Mock 模式 / 关闭校验：无从打分，直接采纳第一个候选
                best = (1.0, paths[0])
                break

            sims = scorer.score_many([(voice_ref.ref_wav, p) for p in paths])

            # 全都无法判定（过短/环境缺失）：不参与择优，直接采纳第一个
            if all(s < 0 for s in sims):
                best = (-1.0, paths[0])
                break

            for sim, path in zip(sims, paths):
                if sim < 0:
                    continue
                if best is None or sim > best[0]:
                    best = (sim, path)

            if best is None:
                continue
            verdict = scorer.judge(best[0], config.voice_sim_accept, config.voice_sim_reject)
            if verdict != "reject":
                break
            _log.info(
                "%s 声纹 %.3f 低于拒绝阈值 %.2f，重生成一批",
                shot.shot_id, best[0], config.voice_sim_reject,
            )

        if best is None:
            raise RuntimeError("未生成任何候选音频")

        sim, path = best
        # 择优后的音频重命名为稳定文件名，便于下游引用
        final = audio_dir / f"{shot.shot_id}.wav"
        if Path(path) != final:
            Path(path).replace(final)

        return {
            "path": str(final),
            "duration": VoiceGenerator.probe_duration(str(final)),
            "sim": sim,
            "candidates": total_candidates,
        }

    def _apply_voice_results(
        self, task_id: str, script, results: dict[str, dict]
    ) -> None:
        """把配音结果写回 ``record.shots``，并按配音时长修正镜头时长。

        镜头时长修正原则：配音时长向上取整并 +1 秒余量，下限 2 秒、上限 10 秒
        （与 ``Config.shot_duration`` 的取值范围一致）。
        """
        record = self._records.get(task_id)
        if record is None:
            return

        shots = self.get(task_id).shots if self.get(task_id) else []
        if not shots:
            shots = [
                ShotResult(shot_id=s.shot_id, state=ShotState.WAITING)
                for s in script.shots
            ]

        shot_map = {s.shot_id: s for s in script.shots}
        for item in shots:
            info = results.get(item.shot_id)
            if not info:
                continue
            item.audio_path = self._rel_path(record.directory, info["path"])
            item.audio_duration = info["duration"]
            item.voice_sim = info["sim"]
            item.voice_candidates = info["candidates"]
            item.voice_speaker = shot_map[item.shot_id].speaker if item.shot_id in shot_map else ""

            # 按配音时长修正镜头时长（voice 在 director 之前，此处修正才生效）
            # 原则：**只延长、不缩短**。LLM 原定时长已考虑画面节奏，
            # 因配音短就压缩会让镜头一闪而过；只有配音说不完时才必须延长。
            if info["duration"] > 0:
                needed = min(10, max(2, int(info["duration"]) + 1))
                src = shot_map.get(item.shot_id)
                if src is not None and needed > src.duration:
                    _log.info(
                        "%s 镜头时长 %ds -> %ds（配音 %.1fs 说不完，延长）",
                        item.shot_id, src.duration, needed, info["duration"],
                    )
                    src.duration = needed

        self.set_shots(task_id, shots)

    @staticmethod
    def _rel_path(base, path: str) -> str:
        """把绝对路径转为任务相对正斜杠路径。"""
        try:
            return Path(path).resolve().relative_to(Path(base).resolve()).as_posix()
        except (ValueError, OSError):
            return Path(path).name

    # ------------------------------------------------------------------ #
    def _mux_voice_track(self, task_id: str, final_path: str) -> str:
        """把各镜配音按顺序拼成一条音轨，混入成片。

        **失败不终止任务**：混流失败时保留无声成片，仅记日志。

        Args:
            task_id: 任务 ID。
            final_path: 已拼接好的无声成片路径。

        Returns:
            带音轨的成片路径；未配音或失败时返回原路径。
        """
        record = self._records.get(task_id)
        if record is None:
            return final_path
        out_dir = record.directory

        status = self.get(task_id)
        shots = status.shots if status else []
        # 按脚本镜头顺序取配音，保证与画面顺序一致
        order = [s.shot_id for s in record.script.shots] if record.script else []
        audio_map = {s.shot_id: s.audio_path for s in shots if s.audio_path}
        ordered = [audio_map[sid] for sid in order if sid in audio_map]

        if not ordered:
            self.append_log(task_id, "无配音文件，成片保持无声")
            return final_path

        audio_paths = [str(out_dir / p) for p in ordered]
        missing = [p for p in audio_paths if not Path(p).exists()]
        if missing:
            self.append_log(task_id, f"{len(missing)} 个配音文件缺失，成片保持无声")
            return final_path

        try:
            from app.utils.ffmpeg_utils import mux_audio

            # 先把各镜配音拼成一条总音轨
            merged = out_dir / "voice_track.wav"
            self._concat_audio(audio_paths, str(merged))

            muxed = out_dir / "final_video_with_voice.mp4"
            result = mux_audio(final_path, str(merged), str(muxed))
        except Exception as exc:  # noqa: BLE001 - 混流失败不应中断出片
            _log.warning("[pipeline:%s] 音轨混流失败：%s", task_id, exc)
            self.append_log(task_id, f"音轨混流失败，成片保持无声：{exc}")
            return final_path

        self.append_log(
            task_id, f"已混入 {len(audio_paths)} 段配音 -> final_video_with_voice.mp4"
        )
        return result

    def _concat_audio(self, audio_paths: list[str], out_wav: str) -> str:
        """用 concat demuxer 把多段配音拼成一条音轨（无损）。

        Args:
            audio_paths: 音频路径列表（按顺序）。
            out_wav: 输出路径。

        Returns:
            落盘后的绝对路径。

        Raises:
            FFmpegError: 拼接失败。
        """
        import tempfile

        from app.utils.ffmpeg_utils import FFmpegError, _require_ffmpeg, _run
        from app.utils.responses import ErrorCode

        if not audio_paths:
            raise FFmpegError(ErrorCode.FFM_CONCAT_FAILED, "没有可拼接的配音")

        out_abs = str(Path(out_wav).resolve())
        Path(out_abs).parent.mkdir(parents=True, exist_ok=True)
        exe = _require_ffmpeg()

        workdir = tempfile.mkdtemp(prefix="storyforge_audio_")
        try:
            list_file = Path(workdir) / "audio_list.txt"
            lines = []
            for path in audio_paths:
                safe = str(Path(path).resolve()).replace("\\", "/").replace("'", "'\\''")
                lines.append(f"file '{safe}'")
            list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

            proc = _run(
                [exe, "-y", "-hide_banner", "-loglevel", "error",
                 "-f", "concat", "-safe", "0", "-i", str(list_file),
                 "-c", "copy", out_abs],
                timeout=300,
            )
            if proc.returncode != 0 or not Path(out_abs).exists():
                detail = (proc.stderr or proc.stdout or "").strip()[-300:]
                raise FFmpegError(ErrorCode.FFM_CONCAT_FAILED, f"配音拼接失败：{detail}")
            return out_abs
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    # ------------------------------------------------------------------ #
    # 阶段 3：导演（串行首帧链：等待初始图 → 逐段确认 → 收尾）
    # ------------------------------------------------------------------ #
    def _init_director_stage(self, task_id: str) -> None:
        """进入 director 阶段：置 RUNNING、初始化 ``record.shots`` 为段列表，等待上传初始图。

        本方法**不生成任何视频**——真正的逐段生成由 ``start_chain`` 落盘初始图后，
        由 :class:`FirstFrameChain` 逐段提交 / 接受驱动。
        """
        record = self._records.get(task_id)
        if record is None or record.script is None:
            return
        script = record.script
        total = len(script.shots)
        # 保留已生成的配音信息：voice 阶段在 director 之前跑过，
        # 直接用全新 ShotResult 覆盖会把 audio_path / voice_sim 全丢掉。
        existing = {s.shot_id: s for s in (self.get(task_id).shots if self.get(task_id) else [])}
        rebuilt: list[ShotResult] = []
        for shot in script.shots:
            prev = existing.get(shot.shot_id)
            if prev is not None:
                # 视频字段也要清：分镜可能已改，旧视频不再对应当前脚本
                prev.video_path = None
                prev.frame_path = None
                prev.error = None
                prev.state = ShotState.WAITING
                rebuilt.append(prev)
            else:
                rebuilt.append(ShotResult(shot_id=shot.shot_id, state=ShotState.WAITING))
        self.set_shots(task_id, rebuilt)
        self.update_stage(
            task_id, StageName.DIRECTOR, TaskState.RUNNING, f"等待上传初始图（共 {total} 段）"
        )
        self.append_log(task_id, "脚本已就绪，请上传初始图开始逐段生成")

    def _build_chain(self, task_id: str) -> FirstFrameChain | None:
        """按任务记录构建（或复用）串行首帧链编排器。"""
        with self._lock:
            record = self._records.get(task_id)
            if record is None or record.script is None:
                return None
            if record.chain is None:
                director = DirectorAgent(
                    build_llm_client(record.config), VideoGenerator(record.config)
                )
                record.chain = FirstFrameChain(
                    task_id=task_id,
                    output_dir=record.directory,
                    config=record.config,
                    script=record.script,
                    video_generator=VideoGenerator(record.config),
                    director=director,
                    on_log=lambda message: self.append_log(task_id, message),
                )
            return record.chain

    # ------------------------------------------------------------------ #
    # 串行首帧链（chain）对外接口
    # ------------------------------------------------------------------ #
    def start_chain(self, task_id: str, initial_frame_bytes: bytes) -> dict:
        """落盘初始图并启动链（自动提交段 1）。"""
        chain = self._build_chain(task_id)
        if chain is None:
            raise KeyError(err_msg(ErrorCode.TASK_NOT_FOUND, f"任务 {task_id} 不存在"))
        return chain.start(initial_frame_bytes)

    def get_chain(self, task_id: str) -> dict:
        """返回链状态（未初始化时返回空段列表）。"""
        chain = self._build_chain(task_id)
        if chain is None:
            return {"segments": [], "current_index": 0}
        return chain.get_state()

    def get_segment(self, task_id: str, index: int) -> dict:
        """返回单段详情。"""
        chain = self._build_chain(task_id)
        if chain is None:
            raise KeyError(err_msg(ErrorCode.TASK_NOT_FOUND, f"任务 {task_id} 不存在"))
        return chain.get_segment(index)

    def submit_segment(
        self,
        task_id: str,
        index: int,
        prompt: str | None = None,
        seed: int | None = None,
    ) -> dict:
        """显式提交某段（幂等；断点续跑用）。"""
        chain = self._build_chain(task_id)
        if chain is None:
            raise KeyError(err_msg(ErrorCode.TASK_NOT_FOUND, f"任务 {task_id} 不存在"))
        return chain.submit_segment(index, prompt, seed)

    def accept_segment(self, task_id: str, index: int) -> dict:
        """接受本段 → 自动提交下一段；最后一段触发 ``_finalize_chain``。"""
        chain = self._build_chain(task_id)
        if chain is None:
            raise KeyError(err_msg(ErrorCode.TASK_NOT_FOUND, f"任务 {task_id} 不存在"))
        state = chain.accept_segment(index)
        if chain.all_accepted():
            thread = threading.Thread(
                target=self._finalize_chain,
                args=(task_id,),
                daemon=True,
                name=f"storyforge-finalize-{task_id}",
            )
            thread.start()
        return state

    def regenerate_segment(
        self, task_id: str, index: int, prompt: str | None = None
    ) -> dict:
        """重生成某段（自动换随机 seed）。"""
        chain = self._build_chain(task_id)
        if chain is None:
            raise KeyError(err_msg(ErrorCode.TASK_NOT_FOUND, f"任务 {task_id} 不存在"))
        return chain.regenerate_segment(index, prompt)

    # ------------------------------------------------------------------ #
    # 收尾：director SUCCESS → concat → critic
    # ------------------------------------------------------------------ #
    def _finalize_chain(self, task_id: str) -> None:
        """首帧链全部接受后，复用既有 concat/critic 逻辑收尾成片。"""
        record = self._records.get(task_id)
        if record is None:
            return
        chain = record.chain
        if chain is None:
            return
        script = record.script
        config = record.config
        request = record.request
        out_dir = record.directory
        if request is None or script is None:
            return

        state = chain.get_state()
        segments = state.get("segments", [])
        accepted = [s for s in segments if s.get("state") == "accepted"]
        self._sync_shots_from_chain(task_id, segments)

        self.update_stage(
            task_id,
            StageName.DIRECTOR,
            TaskState.SUCCESS if accepted else TaskState.FAILED,
            f"{len(accepted)}/{len(segments)} 段成功",
        )
        self.append_log(task_id, f"首帧链完成：接受 {len(accepted)}/{len(segments)} 段")

        if not accepted:
            self._fail(task_id, "没有已接受的片段，任务终止")
            return

        # ---------------- 阶段 4：FFmpeg 拼接 ---------------- #
        self.update_stage(task_id, StageName.CONCAT, TaskState.RUNNING, "FFmpeg 拼接中")
        started = time.perf_counter()
        segment_paths = [str(out_dir / s["video_path"]) for s in accepted if s.get("video_path")]
        try:
            final_path = concat_videos(segment_paths, str(out_dir / "final_video.mp4"))
        except Exception as exc:
            elapsed = time.perf_counter() - started
            self.update_stage(task_id, StageName.CONCAT, TaskState.FAILED, str(exc), elapsed)
            self._fail(task_id, f"视频拼接失败：{exc}")
            return

        elapsed = time.perf_counter() - started
        duration = probe_duration(final_path)
        self.update_stage(
            task_id, StageName.CONCAT, TaskState.SUCCESS, Path(final_path).name, elapsed
        )
        self.append_log(task_id, f"视频拼接完成：final_video.mp4（约 {duration:.1f}s）")

        # ---------------- 阶段 4b：音轨混流（人声一致性增量） ---------------- #
        # 刻意放在 concat 之后单独执行：既有测试用 `lambda p, o: o` mock 了
        # concat_videos（两位置参数），改它的调用签名会让这些测试失败。
        final_path = self._mux_voice_track(task_id, final_path)

        # ---------------- 阶段 5：CriticAgent ---------------- #
        shots = self.get(task_id).shots if self.get(task_id) else []
        self.update_stage(task_id, StageName.CRITIC, TaskState.RUNNING, "质量评估中")
        started = time.perf_counter()
        try:
            report = CriticAgent(build_llm_client(config)).run(
                script, shots, request.skip_video_eval, task_id=task_id
            )
        except Exception as exc:
            elapsed = time.perf_counter() - started
            self.update_stage(task_id, StageName.CRITIC, TaskState.FAILED, str(exc), elapsed)
            self.append_log(task_id, f"评估失败（不影响已生成成片）：{exc}")
        else:
            elapsed = time.perf_counter() - started
            record.report = report
            self.update_stage(task_id, StageName.CRITIC, TaskState.SUCCESS, "报告已生成", elapsed)
            self._write_json(
                out_dir / "evaluation_report.json", report.model_dump(mode="json")
            )
            self.append_log(task_id, "评估报告已生成")

        self.set_state(task_id, TaskState.SUCCESS)
        self.append_log(task_id, "任务全部完成")

    def _sync_shots_from_chain(self, task_id: str, segments: list[dict]) -> None:
        """把链的段状态映射回 ``record.shots``（供剪辑区 / 评估报告展示）。"""
        record = self._records.get(task_id)
        if record is None or record.script is None:
            return
        shots: list[ShotResult] = []
        for seg in segments:
            index = seg.get("index", 0)
            shot = (
                record.script.shots[index - 1]
                if 0 < index <= len(record.script.shots)
                else None
            )
            shot_id = shot.shot_id if shot is not None else f"segment_{index:03d}"
            state = seg.get("state")
            if state == "accepted":
                mapped_state = ShotState.SUCCESS
            elif state == "failed":
                mapped_state = ShotState.FAILED
            else:
                mapped_state = ShotState.WAITING
            shots.append(
                ShotResult(
                    shot_id=shot_id,
                    state=mapped_state,
                    video_path=seg.get("video_path"),
                    frame_path=seg.get("tail_frame_path"),
                    error=seg.get("error"),
                )
            )
        self.set_shots(task_id, shots)

    # ------------------------------------------------------------------ #
    # 分镜确认（人审门）与原地续跑
    # ------------------------------------------------------------------ #
    @staticmethod
    def _validate_script(script: ScriptDocument) -> None:
        """校验人工编辑后的分镜脚本（对齐 PRD §2.5 / AC10 / AC11）。

        校验不通过时抛出携带 ``CFG_INVALID`` 的 :class:`KeyError`；**调用方需在
        状态迁移之前调用**，从而保证校验失败时任务仍停留在 ``awaiting_review``。

        Args:
            script: 待校验的脚本。

        Raises:
            KeyError: ``shot.duration`` 越界（须 2–10 秒）或 ``shot.prompt`` 为空。
        """
        for index, shot in enumerate(script.shots, start=1):
            label = shot.shot_id or f"shot_{index:03d}"
            # 放宽上限：MiniMax H3 单段原生支持 4–15 秒，允许 15 秒分镜通过人工确认。
            if shot.duration < 2 or shot.duration > 15:
                raise KeyError(
                    err_msg(ErrorCode.CFG_INVALID, f"{label} 的时长须为 2–15 秒")
                )
            if not shot.prompt.strip():
                raise KeyError(
                    err_msg(ErrorCode.CFG_INVALID, f"{label} 的分镜提示词不能为空")
                )

    def confirm_script(
        self,
        task_id: str,
        request: ConfirmScriptRequest,
    ) -> tuple[str, bool]:
        """确认分镜并**原地续跑**同一 ``task_id``（D3）。

        判定（对齐设计 §2.2）：
        - ``story`` 提供且与 ``record.story`` **不等** → ``rerun_script=True``
          （忽略本次 ``shots`` 编辑，用新剧情重跑 ``ScriptAgent``）；
        - 否则若 ``script`` 提供 → 校验通过后采用该脚本、``rerun_script=False``；
        - 否则用现有脚本、``rerun_script=False``。

        并发安全（R10）：状态迁移 ``awaiting_review → running`` 在 ``RLock`` 内
        **原子**完成，后到的重复确认将看到 ``running`` 并返回 ``TASK_STATE_INVALID``。

        Args:
            task_id: 任务 ID。
            request: 确认请求（``story`` / ``script`` 均可选）。

        Returns:
            ``(state, rerun_script)``，``state`` 恒为 ``"running"``（续跑已启动）。

        Raises:
            KeyError: 任务不存在（``TASK_NOT_FOUND``）、非待确认状态
                （``TASK_STATE_INVALID``）或脚本校验失败（``CFG_INVALID``）。
        """
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                raise KeyError(err_msg(ErrorCode.TASK_NOT_FOUND, f"任务 {task_id} 不存在"))
            status = self._status.get(task_id)
            if status is None or status.state != TaskState.AWAITING_REVIEW:
                raise KeyError(
                    err_msg(ErrorCode.TASK_STATE_INVALID, "任务不在待确认状态")
                )

            new_story = request.story if request is not None else None
            rerun_script = new_story is not None and new_story != record.story

            # 音色相关变更（角色音色锚点 / 镜头说话人与台词）→ 需重跑配音。
            # voice 阶段在确认门之前已跑过，用户在确认区改音色后必须重配，否则成片音轨是旧的。
            rerun_voice = False
            if not rerun_script and request is not None and request.script is not None:
                rerun_voice = self._voice_inputs_changed(record.script, request.script)

            # —— 先校验后落盘：任何 CFG_INVALID 都不改变任务状态 —— #
            if not rerun_script and request is not None and request.script is not None:
                self._validate_script(request.script)

            out_dir = record.directory
            if rerun_script:
                story = new_story.model_copy(deep=True)
                record.story = story
                self._write_json(out_dir / "story.json", story.model_dump(mode="json"))
            elif request is not None and request.script is not None:
                script = request.script.model_copy(deep=True)
                record.script = script
                self._write_json(out_dir / "script.json", script.model_dump(mode="json"))

            config = record.config
            request_snapshot = record.request
            # —— 原子状态迁移：awaiting_review → running —— #
            self.set_state(task_id, TaskState.RUNNING)

        thread = threading.Thread(
            target=self.resume_after_review,
            args=(task_id, request_snapshot, config, rerun_script, rerun_voice),
            daemon=True,
            name=f"storyforge-resume-{task_id}",
        )
        thread.start()
        return TaskState.RUNNING.value, rerun_script

    @staticmethod
    def _voice_inputs_changed(old, new) -> bool:
        """判定两次脚本之间「影响配音结果」的输入是否变化。

        只比对配音真正消费的字段，避免用户只改 ``prompt`` / ``camera`` / ``duration``
        时白白重跑 Best-of-N（那要花几分钟）。

        Args:
            old: 原脚本（可能为 ``None``）。
            new: 人工编辑后的脚本。

        Returns:
            有变更返回 ``True``。
        """
        if old is None:
            return True

        def voice_key(char) -> tuple:
            return (
                getattr(char, "voice_id", ""),
                getattr(char, "voice_ref_wav", ""),
                getattr(char, "voice_ref_text", ""),
                getattr(char, "voice_card", ""),
            )

        old_chars = {c.name: voice_key(c) for c in old.characters}
        new_chars = {c.name: voice_key(c) for c in new.characters}
        if old_chars != new_chars:
            return True

        def shot_key(shot) -> tuple:
            return (shot.shot_id, shot.speaker or "", shot.dialogue or "")

        old_shots = {s.shot_id: shot_key(s) for s in old.shots}
        new_shots = {s.shot_id: shot_key(s) for s in new.shots}
        return old_shots != new_shots

    def resume_after_review(
        self,
        task_id: str,
        request: PipelineRunRequest | None,
        config: Config,
        rerun_script: bool,
        rerun_voice: bool = False,
    ) -> None:
        """确认后在后台线程原地续跑（``story`` 变更时先重跑脚本，再走 3–5 阶段）。

        Args:
            task_id: 任务 ID。
            request: 首跑的运行请求快照（提供风格 / 镜头数 / 时长等参数）。
            config: 配置快照。
            rerun_script: 是否需要按新剧情重跑 ``ScriptAgent``。
            rerun_voice: 是否需要重跑配音（音色锚点 / 说话人 / 台词变更）。
        """
        record = self._records.get(task_id)
        if record is None or request is None:
            return
        out_dir = record.directory
        try:
            llm = build_llm_client(config)
            if rerun_script:
                self.update_stage(
                    task_id, StageName.SCRIPT, TaskState.RUNNING, "剧情已修改，重跑脚本"
                )
                started = time.perf_counter()
                try:
                    script = ScriptAgent(llm).run(
                        record.story or request.dialogue,
                        request.style,
                        request.shot_count,
                        request.shot_duration,
                    )
                except Exception as exc:
                    elapsed = time.perf_counter() - started
                    self.update_stage(
                        task_id, StageName.SCRIPT, TaskState.FAILED, str(exc), elapsed
                    )
                    _log.error("[pipeline:%s] 重跑脚本失败：%s", task_id, exc)
                    self._fail(task_id, f"脚本生成失败：{exc}")
                    return

                elapsed = time.perf_counter() - started
                record.script = script
                self.update_stage(
                    task_id,
                    StageName.SCRIPT,
                    TaskState.SUCCESS,
                    f"共 {len(script.shots)} 个镜头",
                    elapsed,
                )
                self._write_json(out_dir / "script.json", script.model_dump(mode="json"))
                self.append_log(
                    task_id,
                    f"已按修改后的剧情重跑脚本《{script.title}》，共 {len(script.shots)} 个镜头",
                )
            else:
                self.append_log(task_id, "已确认分镜，开始生成视频")

            # 脚本重跑后台词已变，配音必须重做；音色锚点/说话人变更时也要重做。
            # 注意：此处不可无条件调用 _run_voice_stage——配音已在确认门前跑过，
            # 重复执行会浪费 Best-of-N 的生成开销。
            if rerun_script or rerun_voice:
                if not rerun_script:
                    self.append_log(task_id, "检测到音色或台词变更，重新配音")
                if not self._run_voice_stage(task_id):
                    return

            self._init_director_stage(task_id)
        except Exception as exc:  # 兜底：续跑线程不得静默死亡
            _log.exception("[pipeline:%s] 确认续跑异常", task_id)
            self._fail(task_id, f"任务异常：{exc}")

    # ------------------------------------------------------------------ #
    # 剪辑导出
    # ------------------------------------------------------------------ #
    @staticmethod
    def _normalize_clips(
        clips: list[ClipEdit],
        shots: list[ShotResult],
    ) -> list[NormalizedClip]:
        """把前端 EDL 归一化为可导出的片段列表（纯函数）。

        规则（对齐设计 §3）：
        - 仅保留**成功且有 video_path** 的镜头；片段引用缺失/失败镜头一律丢弃；
        - **有效 id = ``clip_id or shot_id``**：缺省 ``clip_id`` 时退化为旧 ``shot_id``
          语义（逐字兼容）；同一有效 id 去重（保留首个）；
        - split 支持：同一 ``shot_id`` 的多段（``clip_id`` 互异）均保留；
        - 顺序：若任一 clip 提供了 ``order``，先按 ``(order is None, order)`` 稳定排序，
          再取数组顺序；**未被任一 clip（含禁用）引用的可用镜头**按其原始顺序**追加**
          到末尾（宽容），覆盖判据为 ``covered_shot_ids``（shot 维度、只记一次，
          避免 split 场景产生幽灵片段）；
        - ``start < 0`` 钳制为 0；``end is None`` 取真实时长；``end > duration`` 收敛到
          ``duration``；``end <= start``、``start >= duration``、``duration <= 0`` 一律
          回退**该段整段**（不裁剪）。

        Args:
            clips: 有序剪辑指令列表。
            shots: 任务镜头结果列表。

        Returns:
            ``list[NormalizedClip]``；``end`` 为 ``None`` 表示整段不裁剪。
            返回值前 4 位与旧 4 元组逐字一致（护既有按位断言）。
        """
        available: dict[str, ShotResult] = {
            shot.shot_id: shot
            for shot in shots
            if shot.state == ShotState.SUCCESS and shot.video_path
        }

        ordered = list(clips)
        if any(clip.order is not None for clip in ordered):
            ordered.sort(key=lambda c: (c.order is None, c.order if c.order is not None else 0))

        result: list[NormalizedClip] = []
        seen_clip_ids: set[str] = set()
        covered_shot_ids: set[str] = set()
        for clip in ordered:
            shot_id = clip.shot_id
            eff_id = clip.clip_id or shot_id
            if not shot_id or shot_id not in available:
                continue
            if eff_id in seen_clip_ids:
                continue
            seen_clip_ids.add(eff_id)
            covered_shot_ids.add(shot_id)  # 命中即「已覆盖」（含禁用）→ 不再被追加
            if not clip.enabled:
                continue
            shot = available[shot_id]

            duration = max(0.0, float(shot.duration or 0.0))
            if duration <= 0.0:
                # 时长探测失败：整段、不裁剪（探测失败不丢片、不阻断导出）
                result.append(NormalizedClip(shot_id, str(shot.video_path), 0.0, None, clip.clip_id))
                continue

            start = float(clip.start or 0.0)
            if start < 0.0:
                start = 0.0
            end = clip.end
            end = duration if end is None else float(end)
            if end > duration:
                end = duration
            if start >= duration or end <= start:
                # 无效裁剪 → 回退整段
                start, end = 0.0, duration
            result.append(NormalizedClip(shot_id, str(shot.video_path), start, end, clip.clip_id))

        # 未被任一 clip 引用的可用镜头：按原始顺序追加（enabled=True、不裁剪）
        for shot in shots:
            if shot.shot_id in covered_shot_ids:
                continue
            if shot.state != ShotState.SUCCESS or not shot.video_path:
                continue
            covered_shot_ids.add(shot.shot_id)
            duration = max(0.0, float(shot.duration or 0.0))
            result.append(
                NormalizedClip(
                    shot.shot_id,
                    str(shot.video_path),
                    0.0,
                    duration if duration > 0.0 else None,
                    None,
                )
            )
        return result

    def export_edit_plan(
        self,
        task_id: str,
        request: ExportRequest,
    ) -> tuple[str, str, int, float]:
        """按 EDL 裁剪并拼接为新成片，同时落盘配对命名并落盘剪辑方案。

        产物（同一时间戳配对命名，避免多次导出互相覆盖）：
        - 成片：``outputs/<ts>/exports/export_<YYYYMMDD_HHMMSS>.mp4``
        - 方案：``outputs/<ts>/exports/edit_plan_<同一个 YYYYMMDD_HHMMSS>.json``

        Args:
            task_id: 任务 ID。
            request: 导出请求（有序剪辑方案）。

        Returns:
            ``(export_path, edit_plan_path, clip_count, total_duration)``，
            其中两个路径均为**任务相对正斜杠路径**。

        Raises:
            KeyError: 任务不存在、脚本/成功镜头缺失或无可导出片段（携带错误码）。
            FFmpegError: 裁剪/拼接失败。
        """
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                raise KeyError(err_msg(ErrorCode.TASK_NOT_FOUND, f"任务 {task_id} 不存在"))
            if record.script is None:
                raise KeyError(err_msg(ErrorCode.TASK_FAILED, "脚本尚未生成，无法导出剪辑"))
            shots = [shot.model_copy(deep=True) for shot in record.shots]
            out_dir = record.directory

        clips = request.clips if request else []
        normalized = self._normalize_clips(clips, shots)
        if not normalized:
            raise KeyError(err_msg(ErrorCode.SYS_BAD_REQUEST, "没有可导出的片段"))

        exports_dir = out_dir / "exports"
        exports_dir.mkdir(parents=True, exist_ok=True)

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        export_abs = exports_dir / f"export_{stamp}.mp4"
        index = 1
        while export_abs.exists():
            export_abs = exports_dir / f"export_{stamp}_{index}.mp4"
            index += 1

        # 配对命名：edit_plan_<与成片完全相同的后缀>.json
        plan_stamp = export_abs.stem[len("export_"):]
        plan_abs = exports_dir / f"edit_plan_{plan_stamp}.json"

        clip_inputs = [
            (str(out_dir / video_path), start, end)
            for (_shot_id, video_path, start, end, _clip_id) in normalized
        ]

        export_from_edl(clip_inputs, str(export_abs))

        expected_duration = 0.0
        plan_clips: list[dict] = []
        for shot_id, video_path, start, end, clip_id in normalized:
            if start <= 0.0 and end is None:
                segment = probe_duration(str(out_dir / video_path))
            else:
                segment = max(0.0, float(end) - float(start))
            expected_duration += segment
            plan_clips.append(
                {
                    "shot_id": shot_id,
                    "clip_id": clip_id,
                    "source": video_path.replace("\\", "/"),
                    "start": round(start, 3),
                    "end": round(end, 3) if end is not None else None,
                    "duration": round(segment, 3),
                }
            )

        plan = {
            "task_id": task_id,
            "export_file": export_abs.name,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "clip_count": len(normalized),
            "clips": plan_clips,
        }
        self._write_json(plan_abs, plan)

        actual_duration = probe_duration(str(export_abs))
        total_duration = actual_duration if actual_duration > 0.0 else expected_duration

        export_rel = export_abs.relative_to(out_dir).as_posix()
        plan_rel = plan_abs.relative_to(out_dir).as_posix()
        self.append_log(
            task_id,
            f"已导出剪辑成片：{export_rel}（{len(normalized)} 个片段，约 {total_duration:.1f}s）",
        )
        return export_rel, plan_rel, len(normalized), round(float(total_duration), 3)

    # ------------------------------------------------------------------ #
    # 剪辑方案草稿（供前端刷新后恢复）
    # ------------------------------------------------------------------ #
    DRAFT_NAME = "edit_plan_draft.json"

    def _draft_path(self, task_id: str) -> Path | None:
        """返回任务目录下的剪辑草稿文件绝对路径（任务不存在则 None）。"""
        with self._lock:
            record = self._records.get(task_id)
            return record.directory / self.DRAFT_NAME if record else None

    def save_edit_draft(self, task_id: str, request: ExportRequest) -> int:
        """落盘前端当前的剪辑方案草稿（用于刷新后恢复）。

        与 :meth:`export_edit_plan` 的区别：**不触发任何 FFmpeg 操作**，仅记录
        用户的剪辑意图（顺序 / 起止 / 启停），因此可以随每次编辑高频调用。

        Args:
            task_id: 任务 ID。
            request: 剪辑方案（EDL）。

        Returns:
            落盘的片段数。

        Raises:
            KeyError: 任务不存在（携带 ``TASK_NOT_FOUND``）。
        """
        path = self._draft_path(task_id)
        if path is None:
            raise KeyError(err_msg(ErrorCode.TASK_NOT_FOUND, f"任务 {task_id} 不存在"))

        clips = request.clips if request else []
        payload = {
            "task_id": task_id,
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "clip_count": len(clips),
            "clips": [clip.model_dump(mode="json") for clip in clips],
        }
        self._write_json(path, payload)
        return len(clips)

    def get_edit_draft(self, task_id: str) -> list[dict]:
        """读取剪辑方案草稿。

        **刻意不抛异常**：草稿属于体验优化，缺失或损坏时静默返回空列表，
        由前端退回「原始顺序、全启用、不裁剪」，绝不影响主流程。

        Args:
            task_id: 任务 ID。

        Returns:
            剪辑指令字典列表；无草稿/任务不存在/文件损坏时返回 ``[]``。
        """
        path = self._draft_path(task_id)
        if path is None or not path.exists():
            return []
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _log.warning("剪辑草稿读取失败，已忽略：%s", path)
            return []
        clips = payload.get("clips") if isinstance(payload, dict) else None
        return clips if isinstance(clips, list) else []
