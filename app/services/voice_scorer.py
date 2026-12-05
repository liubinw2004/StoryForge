"""声纹相似度评分器：量化「同一角色听起来是否像同一个人」。

**为什么独立成模块 + 子进程调用**：

``speechbrain`` 依赖 ``torch>=2.7.1``，而 StoryForge 主环境与 VoxCPM2 环境都
锁在 ``torch 2.5.1+cu121``。验证阶段实测：直接在 VoxCPM2 环境里
``pip install speechbrain`` 会把 torch 升到 2.14.1 并破坏 voxcpm。
因此本模块通过 :func:`score_pair` 以子进程方式调用独立环境
（默认 ``E:\\ai\\voice_verify\\.venv``），主进程只做 JSON 通信。

阈值依据见 ``docs/人声一致性设计.md`` §1.3（实测组内最低 0.712 / 组间最高 0.494）。

用法：
    scorer = VoiceScorer()
    sim = scorer.score("ref.wav", "test.wav")   # -1.0 表示无法判定
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from app.utils.logger import get_logger

__all__ = ["VoiceScorer", "DEFAULT_SCORER_PYTHON", "MIN_JUDGEABLE_SECONDS"]

_log = get_logger("voice.scorer")

#: 独立声纹环境的解释器（可用环境变量 ``VOICE_SCORER_PYTHON`` 覆盖）
DEFAULT_SCORER_PYTHON = os.environ.get(
    "VOICE_SCORER_PYTHON",
    r"E:\ai\voice_verify\.venv\Scripts\python.exe",
)

#: ECAPA-TDNN 权重目录（可用环境变量 ``VOICE_SCORER_MODEL_DIR`` 覆盖）
DEFAULT_MODEL_DIR = os.environ.get(
    "VOICE_SCORER_MODEL_DIR",
    r"E:\ai\voice_verify\pretrained\ecapa",
)

#: 短于此秒数的音频 embedding 不稳定，返回「无法判定」而非硬判
MIN_JUDGEABLE_SECONDS = 2.0

#: 子进程内联脚本：**批量**提取声纹并算余弦相似度。
#: 单次调用要加载 85MB 模型 + CPU 推理约 2 分钟，Best-of-N 逐个打分会超时；
#: 批量模式一次加载模型算完所有候选，把加载开销摊平。
_WORKER_SCRIPT = r'''
import json, os, sys
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
# 实测：本机线程越多越慢（1 线程 15s / 4 线程 42s / 16 线程 78s），
# 因为 CPU 核心正被 VoxCPM2 占用，多线程互相争抢。固定单线程最稳。
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

import numpy as np
import soundfile as sf
import torch
import torch.nn.functional as F
import torchaudio
from speechbrain.inference.speaker import EncoderClassifier
from speechbrain.utils.fetching import LocalStrategy

torch.set_num_threads(1)

MODEL_DIR, MIN_SEC = sys.argv[1], float(sys.argv[2])
PAIRS = json.loads(sys.argv[3])   # [[ref, test], ...]
TARGET_SR = 16000

def load(path):
    wav, sr = sf.read(path, dtype="float32", always_2d=True)
    wav = torch.from_numpy(wav.T)
    if wav.shape[0] > 1:
        wav = wav.mean(dim=0, keepdim=True)
    if sr != TARGET_SR:
        wav = torchaudio.functional.resample(wav, sr, TARGET_SR)
    return wav

def duration(path):
    info = sf.info(path)
    return info.frames / info.samplerate

# 先按「是否过短」分流：过短的不必进模型，省掉无效推理
results = []
need_embed = []          # 需要算 embedding 的路径（去重）
for ref, test in PAIRS:
    try:
        too_short = duration(test) < MIN_SEC or duration(ref) < MIN_SEC
    except Exception:
        results.append({"sim": -1.0, "reason": "unreadable"})
        continue
    if too_short:
        results.append({"sim": -1.0, "reason": "too_short"})
        continue
    results.append({"sim": None, "reason": "pending"})
    need_embed.extend([ref, test])

if not need_embed:
    print(json.dumps({"results": results}))
    sys.exit(0)

model = EncoderClassifier.from_hparams(
    source=MODEL_DIR, savedir=MODEL_DIR,
    run_opts={"device": "cpu"},
    local_strategy=LocalStrategy.NO_LINK,
)

# 同一路径只算一次（Best-of-N 的参考音频是同一条）
emb_cache = {}
with torch.no_grad():
    for path in dict.fromkeys(need_embed):
        try:
            emb = model.encode_batch(load(path)).squeeze()
            emb_cache[path] = F.normalize(emb, dim=-1)
        except Exception:
            emb_cache[path] = None

for index, (ref, test) in enumerate(PAIRS):
    if results[index]["reason"] != "pending":
        continue
    e1, e2 = emb_cache.get(ref), emb_cache.get(test)
    if e1 is None or e2 is None:
        results[index] = {"sim": -1.0, "reason": "embed_failed"}
        continue
    results[index] = {"sim": float(F.cosine_similarity(e1, e2, dim=-1)), "reason": "ok"}

print(json.dumps({"results": results}))
'''


class VoiceScorer:
    """ECAPA-TDNN 声纹相似度评分器（子进程隔离）。"""

    def __init__(
        self,
        python_path: str | None = None,
        model_dir: str | None = None,
    ) -> None:
        """初始化。

        Args:
            python_path: 独立声纹环境解释器路径；``None`` 用默认值。
            model_dir: ECAPA 权重目录；``None`` 用默认值。
        """
        self.python_path = python_path or DEFAULT_SCORER_PYTHON
        self.model_dir = model_dir or DEFAULT_MODEL_DIR

    # ------------------------------------------------------------------ #
    def available(self) -> bool:
        """声纹环境与权重是否就绪。"""
        return Path(self.python_path).exists() and Path(self.model_dir).exists()

    # ------------------------------------------------------------------ #
    def score(self, ref_wav: str, test_wav: str) -> float:
        """计算两段音频的声纹余弦相似度。

        Args:
            ref_wav: 参考音频（音色锚点）。
            test_wav: 待测音频（生成的配音）。

        Returns:
            相似度（0–1）。以下情况返回 ``-1.0`` 表示「无法判定」：
            声纹环境缺失、音频过短、子进程异常。
        """
        results = self.score_many([(ref_wav, test_wav)])
        return results[0] if results else -1.0

    def score_many(self, pairs: list[tuple[str, str]]) -> list[float]:
        """批量计算多对音频的声纹相似度（**一次**子进程加载模型）。

        单次打分约 2 分钟（加载 85MB 模型 + CPU 推理），Best-of-N 逐个打分
        会超时；批量模式把模型加载摊平到所有候选上。

        Args:
            pairs: ``[(参考音频, 待测音频), ...]``。

        Returns:
            与 ``pairs`` 等长的相似度列表；无法判定处为 ``-1.0``。
        """
        if not pairs:
            return []
        if not self.available():
            _log.warning(
                "声纹环境不可用（python=%s, model=%s），跳过校验",
                self.python_path, self.model_dir,
            )
            return [-1.0] * len(pairs)

        missing = [
            path
            for pair in pairs
            for path in pair
            if not Path(path).exists()
        ]
        if missing:
            _log.warning("音频不存在，跳过校验：%s", missing[0])
            return [-1.0] * len(pairs)

        # 超时按「模型加载 + 每条推理」估算，避免候选多时被误杀
        timeout = 180 + 45 * len(pairs)
        try:
            proc = subprocess.run(
                [
                    self.python_path,
                    "-c", _WORKER_SCRIPT,
                    self.model_dir,
                    str(MIN_JUDGEABLE_SECONDS),
                    json.dumps([[a, b] for a, b in pairs], ensure_ascii=False),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=0x08000000 if os.name == "nt" else 0,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            _log.warning("声纹评分子进程失败：%s", exc)
            return [-1.0] * len(pairs)

        if proc.returncode != 0:
            _log.warning("声纹评分子进程异常退出：%s", (proc.stderr or "")[-300:])
            return [-1.0] * len(pairs)

        # 取最后一行 JSON（speechbrain 可能在 stdout 打印警告）
        for line in reversed((proc.stdout or "").strip().splitlines()):
            line = line.strip()
            if not (line.startswith("{") and line.endswith("}")):
                continue
            try:
                data = json.loads(line)
            except ValueError:
                continue
            items = data.get("results")
            if not isinstance(items, list) or len(items) != len(pairs):
                continue
            sims: list[float] = []
            for item in items:
                sim = float(item.get("sim", -1.0))
                if item.get("reason") == "too_short":
                    _log.info("音频短于 %.1fs，无法判定声纹", MIN_JUDGEABLE_SECONDS)
                sims.append(sim)
            return sims

        _log.warning("声纹评分未返回有效 JSON：%s", (proc.stdout or "")[-200:])
        return [-1.0] * len(pairs)

    # ------------------------------------------------------------------ #
    def judge(self, sim: float, accept: float, reject: float) -> str:
        """把相似度映射为判定结果（留拒识区，不硬判）。

        Args:
            sim: 相似度；``-1.0`` 表示无法判定。
            accept: 接受阈值（实测建议 0.65）。
            reject: 拒绝阈值（实测建议 0.55）。

        Returns:
            ``"accept"`` / ``"reject"`` / ``"retry"`` / ``"unknown"``。
        """
        if sim < 0:
            return "unknown"
        if sim >= accept:
            return "accept"
        if sim <= reject:
            return "reject"
        return "retry"


if __name__ == "__main__":
    # 命令行自测：python voice_scorer.py ref.wav test.wav
    if len(sys.argv) < 3:
        print("用法: python voice_scorer.py <ref.wav> <test.wav>")
        raise SystemExit(2)
    scorer = VoiceScorer()
    print(f"available={scorer.available()}")
    print(f"sim={scorer.score(sys.argv[1], sys.argv[2]):.4f}")
