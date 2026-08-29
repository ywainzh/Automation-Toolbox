"""图标点选题面的 prompt 与答案解析。

单独成模块是为了让 Web 设置页的 LLM 检测能复用与真实求解**完全相同**的提示词和
解析规则，而不必 import `icon_solver`（后者会连带拉起 cv2/numpy）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

LETTERS = "ABCDEFGH"

# 设置页 LLM 检测用的样题：真实跑出来过、且验证码服务端判过对的一道 4x4 图标点选题。
# 用真图而不是造一张纯色图——早先用 8x8 的假图探测，模型直接回 HTTP 400，
# 会把「能识图的模型」误判成不支持。
PROBE_IMAGE = Path(__file__).with_name("probe_sample.jpg")
PROBE_ROWS = 4
PROBE_CANDIDATES = 4
PROBE_ANSWER = {0: "D", 1: "C", 2: "B", 3: "A"}

_PROMPT = (
    "这是 GeeTest 图标点选验证码的匹配题。图中有%d行，"
    "每行【左侧】是 TARGET 彩色提示图标，"
    "【右侧】是%d个从大图中裁出的彩色候选小图(分别标字母 %s)。\n"
    "任务：在每行右侧候选中，找出与该行 TARGET **形状和颜色都一致**的同一个图标。"
    "提示图标和它在主图中的本体是同一个图形，可能只是缩放/轻微旋转/光照略有差异，"
    "但轮廓、内部纹路、配色应当相同。\n"
    "硬性规则：\n"
    "1. 形状是首要判据，颜色次之——两个图必须轮廓一致才算匹配，不要仅因颜色相近就选；\n"
    "2. 每行的答案必须互不相同——字母 %s 在一题里最多出现一次（每封只对应一个真图标，避免重复选中同一候选）；\n"
    "3. 若某行看起来都不完美匹配，仍选「最接近」的一个，但绝不能与其他行重复；\n"
    "4. 只输出严格 JSON 数组，不要 markdown、解释文字或重复字母。\n"
    "输出格式：[{\"row\":0,\"answer\":\"A\"},{\"row\":1,\"answer\":\"B\"},...]\n"
    "其中 row 为行号(从0起)，answer 为该行选中的候选字母。"
)


def build_prompt(n: int, m: int) -> str:
    """n 行提示、m 个候选的题面提示词。"""
    letters = LETTERS[:m]
    return _PROMPT % (n, m, letters, letters)


def parse_answers(text: str, n: int) -> dict[int, str]:
    """解析 LLM 输出，返回 {row: 字母}。"""
    # 优先解析完整 JSON，兼容模型包裹的 markdown code fence；不再静默覆盖
    # 重复 row，避免一个不完整回答被误认为完整答案。
    payload = None
    match = re.search(r"\[[\s\S]*\]", text or "")
    if match:
        try:
            payload = json.loads(match.group(0))
        except (TypeError, ValueError):
            payload = None
    if not isinstance(payload, list):
        return {}

    answers: dict[int, str] = {}
    used_letters: set[str] = set()
    for item in payload:
        if not isinstance(item, dict):
            return {}
        row = item.get("row")
        answer = item.get("answer")
        if (isinstance(row, bool) or not isinstance(row, int)
                or not 0 <= row < n
                or not isinstance(answer, str)
                or not re.fullmatch(r"[A-H]", answer)):
            return {}
        if row in answers or answer in used_letters:
            return {}
        answers[row] = answer
        used_letters.add(answer)
    if len(answers) != n or set(answers) != set(range(n)):
        return {}
    return answers
