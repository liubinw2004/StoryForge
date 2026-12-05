"""CriticAgent：对脚本质量与视频保真度进行 LLM 打分（1–10）。

- 脚本评估：4 维度（连贯性 / 可拍性 / 角色一致性 / 剧情完整度）；
- 视频评估：3 维度（画面一致性 / 对白匹配 / 风格符合度）；
- ``skip_video_eval=True`` 时仅评估脚本，报告标记 ``video_skipped=True``。
"""

from __future__ import annotations

from typing import Any

from app.agents.base_agent import BaseAgent
from app.models.schemas import (
    EvaluationReport,
    ScriptDocument,
    ScriptScore,
    ShotResult,
    VideoScore,
)
from app.services.prompt_templates import (
    critic_script_system_prompt,
    critic_script_user_prompt,
    critic_video_system_prompt,
    critic_video_user_prompt,
    shots_summary,
)

__all__ = ["CriticAgent"]


class CriticAgent(BaseAgent):
    """质量评估智能体。"""

    def __init__(self, llm) -> None:
        """初始化。

        Args:
            llm: LLM 客户端。
        """
        super().__init__(llm, name="critic_agent")

    def run(
        self,
        script: ScriptDocument,
        shots: list[ShotResult],
        skip_video: bool = False,
        *,
        task_id: str = "",
    ) -> EvaluationReport:
        """生成评估报告。

        Args:
            script: 分镜脚本。
            shots: 镜头结果列表。
            skip_video: 是否跳过视频评估。
            task_id: 任务 ID（写入报告）。

        Returns:
            :class:`EvaluationReport`。
        """
        script_json = script.model_dump_json(indent=2, ensure_ascii=False)

        script_score = self._evaluate_script(script_json)

        video_score: VideoScore | None = None
        video_skipped = False
        comment = script_score.comments.get("comment", "") or script_score.comments.get("total", "")

        if skip_video:
            video_skipped = True
            self.log.info("已按配置跳过视频评估")
        else:
            try:
                video_score = self._evaluate_video(script_json, shots)
                if video_score.comments.get("comment"):
                    comment = video_score.comments["comment"]
            except Exception as exc:  # 视频评估失败降级为「已跳过」，不影响整体报告
                video_skipped = True
                self.log.warning("视频评估失败，已降级为跳过：%s", exc)

        return EvaluationReport(
            task_id=task_id,
            script=script_score,
            video=video_score,
            video_skipped=video_skipped,
            comment=comment,
        )

    # ------------------------------------------------------------------ #
    def _evaluate_script(self, script_json: str) -> ScriptScore:
        """调用 LLM 评估脚本（4 维度）。"""
        data = self.chat_json(
            [
                {"role": "system", "content": critic_script_system_prompt()},
                {"role": "user", "content": critic_script_user_prompt(script_json)},
            ],
            temperature=0.3,
            timeout=120.0,
        )
        if not isinstance(data, dict):
            data = {}

        comments = self._as_comment_dict(data.get("comments"))
        coherence = self._clamp(data.get("coherence"))
        shootability = self._clamp(data.get("shootability"))
        character_consistency = self._clamp(data.get("character_consistency"))
        plot_completeness = self._clamp(data.get("plot_completeness"))
        total = round(
            (coherence + shootability + character_consistency + plot_completeness) / 4.0, 1
        )

        overall = str(data.get("comment") or "").strip()
        if overall:
            comments["comment"] = overall

        return ScriptScore(
            coherence=coherence,
            shootability=shootability,
            character_consistency=character_consistency,
            plot_completeness=plot_completeness,
            total=total,
            comments=comments,
        )

    def _evaluate_video(self, script_json: str, shots: list[ShotResult]) -> VideoScore:
        """调用 LLM 评估视频保真度（3 维度）+ 声纹模型算音色一致性。

        **音色一致性不让 LLM 打分**——LLM 听不到声音。它由 ``ShotResult.voice_sim``
        （声纹模型实测）聚合而来，直接注入 :class:`VideoScore`。
        """
        data = self.chat_json(
            [
                {"role": "system", "content": critic_video_system_prompt()},
                {
                    "role": "user",
                    "content": critic_video_user_prompt(script_json, shots_summary(shots)),
                },
            ],
            temperature=0.3,
            timeout=120.0,
        )
        if not isinstance(data, dict):
            data = {}

        comments = self._as_comment_dict(data.get("comments"))
        visual_consistency = self._clamp(data.get("visual_consistency"))
        dialogue_match = self._clamp(data.get("dialogue_match"))
        style_fidelity = self._clamp(data.get("style_fidelity"))

        # ---- 增量：音色一致性（声纹模型实测，非 LLM）----
        voice_consistency, voice_skipped = self._aggregate_voice(shots)
        if not voice_skipped:
            comments["voice_consistency"] = (
                f"由声纹模型实测：{len([s for s in shots if s.voice_sim > 0])} 个镜头"
                f"平均相似度 {voice_consistency / 10:.2f}"
            )

        dims = [visual_consistency, dialogue_match, style_fidelity]
        if not voice_skipped:
            dims.append(voice_consistency)
        total = round(sum(dims) / len(dims), 1)

        overall = str(data.get("comment") or "").strip()
        if overall:
            comments["comment"] = overall

        return VideoScore(
            visual_consistency=visual_consistency,
            dialogue_match=dialogue_match,
            style_fidelity=style_fidelity,
            voice_consistency=voice_consistency,
            voice_skipped=voice_skipped,
            total=total,
            comments=comments,
        )

    @staticmethod
    def _aggregate_voice(shots: list[ShotResult]) -> tuple[float, bool]:
        """把各镜声纹相似度聚合为 1–10 分。

        映射：相似度 0.65（接受阈值）→ 7.5 分，0.85 以上 → 10 分。
        ``voice_sim <= 0`` 表示「无法判定」（音频过短/环境缺失/Mock 模式），
        全部无法判定时标记 ``voice_skipped``，不计入总分。

        Args:
            shots: 镜头结果列表。

        Returns:
            ``(音色一致性评分, 是否跳过)``。
        """
        sims = [s.voice_sim for s in shots if s.voice_sim > 0]
        if not sims:
            return 0.0, True

        mean_sim = sum(sims) / len(sims)
        # 分段线性映射：0.55 → 5.0，0.65 → 7.5，0.85 → 10.0
        if mean_sim >= 0.85:
            score = 10.0
        elif mean_sim >= 0.65:
            score = 7.5 + (mean_sim - 0.65) / 0.20 * 2.5
        elif mean_sim >= 0.55:
            score = 5.0 + (mean_sim - 0.55) / 0.10 * 2.5
        else:
            score = max(1.0, mean_sim / 0.55 * 5.0)
        return round(score, 1), False

    # ------------------------------------------------------------------ #
    @staticmethod
    def _clamp(value: Any) -> float:
        """把任意输入夹取到 [1, 10] 区间并保留一位小数。"""
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = 5.0
        return round(max(1.0, min(10.0, number)), 1)

    @staticmethod
    def _as_comment_dict(value: Any) -> dict[str, str]:
        """把评语字段规范化为 ``{维度: 评语}``。"""
        if not isinstance(value, dict):
            return {}
        return {str(key): str(item) for key, item in value.items()}
