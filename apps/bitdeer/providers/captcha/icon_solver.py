"""GeeTest4 图标点选本地求解器 v3：ddddocr 检测 + Qwen3-VL 视觉匹配。

流程：
1. ddddocr det 在主图中检测所有图标候选框；
2. 拼"每行=目标剪影+ABCD候选"的选择题对比图；
3. Qwen3-VL（Bitdeer inference API，OpenAI 兼容）逐行选答案；
4. 动态采样：第1次（原始顺序）→ 第2次（随机置换候选位置）；
   两次结果（真实框索引）一致则采用，不一致则第3次裁决（多数框索引）；
5. 返回按点击顺序的归一化中心坐标。
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

import cv2
import numpy as np

from shared.utils.openai_compat import openai_v1_url


class IconSolveError(RuntimeError):
    """图标点选求解失败。"""


class IconSolveTimeout(IconSolveError):
    """验证码解题的绝对时间预算已耗尽。"""


class LlmPermanentError(IconSolveError):
    """不可重试的 LLM 配置或协议错误。"""


def _remaining_seconds(deadline: float | None) -> float:
    return float("inf") if deadline is None else max(0.0, deadline - time.monotonic())


def _require_budget(deadline: float | None, stage: str, minimum: float = 0.05) -> float:
    remaining = _remaining_seconds(deadline)
    if remaining < minimum:
        raise IconSolveTimeout(f"解题超时：{stage} 前预算已耗尽")
    return remaining


def _run_with_llm_slot(semaphore, deadline: float | None, stage: str, call):
    """在绝对 deadline 内等待全局 LLM 槽位并执行一次调用。"""
    remaining = _require_budget(deadline, f"等待 {stage} 槽位")
    acquired = True
    if semaphore is not None:
        acquired = semaphore.acquire(timeout=None if deadline is None else remaining)
    if not acquired:
        raise IconSolveTimeout(f"解题超时：等待 {stage} 槽位超时")
    try:
        remaining = _require_budget(deadline, f"启动 {stage}")
        return call(remaining)
    finally:
        if semaphore is not None:
            semaphore.release()


def _write_decision(debug_dir: str | None, decision: dict) -> None:
    if not debug_dir:
        return
    path = Path(debug_dir)
    path.mkdir(parents=True, exist_ok=True)
    tmp = path / "decision.json.tmp"
    tmp.write_text(json.dumps(decision, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path / "decision.json")


def download_image(url: str, timeout: float = 10.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    return urllib.request.urlopen(req, timeout=timeout).read()


def _openai_vision_content(payload: object) -> str:
    try:
        content = payload["choices"][0]["message"]["content"]  # type: ignore[index]
    except (KeyError, IndexError, TypeError) as exc:
        raise LlmPermanentError("控制台 LLM 响应缺少 choices[0].message.content") from exc
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                value = item.get("text") or item.get("content")
                if isinstance(value, str):
                    parts.append(value)
        if parts:
            return "".join(parts)
    raise LlmPermanentError("控制台 LLM 响应内容格式不受支持")


def _configured_vl(image_bytes: bytes, prompt: str, *,
                   api_base: str, api_key: str, model: str,
                   timeout: float = 180.0, retries: int = 2,
                   logger: logging.Logger | None = None) -> str:
    """调用控制台配置的 OpenAI 兼容视觉模型，并进行有限重试。"""
    b64 = __import__("base64").b64encode(image_bytes).decode()
    body = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "image_url",
             "image_url": {"url": "data:image/jpeg;base64," + b64}},
            {"type": "text", "text": prompt},
        ]}],
        "max_tokens": 400,
    }
    req = urllib.request.Request(
        openai_v1_url(api_base, "chat/completions"),
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + api_key,
                 "User-Agent": "Mozilla/5.0"})
    call_deadline = time.monotonic() + max(float(timeout), 0.05)
    for attempt in range(retries + 1):
        remaining = call_deadline - time.monotonic()
        if remaining <= 0:
            raise IconSolveTimeout("控制台 LLM 调用超时")
        try:
            with urllib.request.urlopen(req, timeout=remaining) as response:
                try:
                    payload = json.load(response)
                except (TypeError, ValueError) as exc:
                    raise LlmPermanentError("控制台 LLM 返回了无效 JSON") from exc
            return _openai_vision_content(payload)
        except urllib.error.HTTPError as exc:
            retryable = exc.code in {408, 429} or 500 <= exc.code < 600
            if not retryable:
                raise LlmPermanentError(
                    f"控制台 LLM 请求被拒绝（HTTP {exc.code}），请检查 API Key 和模型"
                ) from exc
            reason = f"HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = type(exc).__name__
        if attempt >= retries:
            raise IconSolveError(f"控制台 LLM 调用失败，重试已耗尽（{reason}）")
        delay = min(0.5 * (2 ** attempt), max(0.0, call_deadline - time.monotonic()))
        if delay <= 0:
            raise IconSolveTimeout("控制台 LLM 重试前预算已耗尽")
        if logger:
            logger.warning(
                "[求解器] 控制台 LLM 暂时不可用（%s），%.1fs 后重试 %d/%d",
                reason, delay, attempt + 1, retries,
            )
        time.sleep(delay)


def _parse_answers(text: str, n: int) -> dict[int, str]:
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


def _global_vote_assignment(
    assignments: list[dict[int, int] | None],
    n: int,
    m: int,
) -> dict[int, int] | None:
    """在候选框一一约束下选择总票数最高的排列；平票返回 None。"""
    from itertools import permutations

    votes = [a for a in assignments if a and len(a) == n]
    if not votes or m < n:
        return None
    best_score = -1
    second_score = -1
    best: tuple[int, ...] | None = None
    for perm in permutations(range(m), n):
        score = sum(
            sum(a.get(row) == perm[row] for a in votes)
            for row in range(n)
        )
        if score > best_score:
            second_score = best_score
            best_score = score
            best = perm
        elif score > second_score:
            second_score = score
    # 没有明确领先的排列时拒绝乱点，让上层换题。
    if best is None or best_score <= 0 or best_score == second_score:
        return None
    return {row: best[row] for row in range(n)}


# ---- CV 主导：像素符合度（彩色像素） + 贪心互斥分配 ----
# 阈值（按 5 条实测结果调优——初始 0.40/0.10/18 过严：真实 GeeTest box patch
# 散射和颜色噪声让 diff<110 占比低，win std 也易踩低；调整到右侧实测区间边缘）
_CV_SCORE_MIN = 0.15       # 匹配主角得分不低于此值才认为 CV 高置信
_CV_MARGIN_MIN = 0.04      # 第一名与第二名的分数差下限（防止同一框撞两个提示）
_CV_STD_MIN = 8            # pixel_match 同款：纯背景跳过阈值


# ---- YOLO + Siamese：开源主流方案（WhiteZerooooo/GeetestClick） ----
# 模型文件在项目根 captcha_models/ 目录（github.com/WhiteZerooooo/GeetestClick）
_YOLO_PATH = "captcha_models/yolov8s.onnx"
_SIAMESE_PATH = "captcha_models/siamese.onnx"
_YOLO_CONF = 0.6              # YOLO 置信度下限（保持可召回 icon，防漏检）
_YOLO_IOU = 0.5               # NMS IoU 阈值
_SIAMESE_TH = 0.1             # Siamese 匹配置信度下限（GeetestClick 默认 0.1）
_YOLO_SMALL_TH = 35           # small 判定像素（≤35x35 视为 prompt/icon）

_yolo_session = None
_siamese_session = None


def _load_models():
    """懒加载 YOLO+Siamese session（不报错则不动）。"""
    global _yolo_session, _siamese_session
    if _yolo_session is not None:
        return
    try:
        import onnxruntime as rt
    except Exception as e:
        raise IconSolveError(f"onnxruntime 未安装: {e}")
    if not os.path.isfile(_YOLO_PATH):
        raise IconSolveError(f"YOLO 模型不存在: {_YOLO_PATH}")
    if not os.path.isfile(_SIAMESE_PATH):
        raise IconSolveError(f"Siamese 模型不存在: {_SIAMESE_PATH}")
    _yolo_session = rt.InferenceSession(_YOLO_PATH)
    _siamese_session = rt.InferenceSession(_SIAMESE_PATH)


def _yolo_detect_boxes(scene_bgr: np.ndarray) -> list[tuple[int, int, int, int]]:
    """YOLOv8s 检测大图上 icon 框（检测大图标，去掉 prompt/small）。"""
    if scene_bgr is None:
        return []
    H, W = scene_bgr.shape[:2]
    inp = _yolo_session.get_inputs()[0]
    iw, ih = inp.shape[2], inp.shape[3]                     # (384, 384)
    img = cv2.cvtColor(scene_bgr, cv2.COLOR_BGR2RGB)
    img = cv2.resize(img, (iw, ih))
    data = np.array(img) / 255.0
    data = np.transpose(data, (2, 0, 1))
    data = np.expand_dims(data, axis=0).astype(np.float32)

    output = _yolo_session.run(None, {inp.name: data})
    out = np.transpose(np.squeeze(output[0]))                 # (rows, 84)
    boxes, confs, class_ids = [], [], []
    xf, yf = W / iw, H / ih
    for row in out:
        cls_scores = row[4:]
        mx = np.amax(cls_scores)
        if mx < _YOLO_CONF:
            continue
        cid = np.argmax(cls_scores)
        x, y, w, h = row[0], row[1], row[2], row[3]
        left = int((x - w / 2) * xf)
        top = int((y - h / 2) * yf)
        ww = int(w * xf)
        hh = int(h * yf)
        boxes.append((left, top, left + ww, top + hh))
        confs.append(float(mx))
        class_ids.append(int(cid))

    # NMS 去重（取合并后的框中心）
    from cv2.dnn import NMSBoxes
    indices = NMSBoxes(boxes, confs, _YOLO_CONF, _YOLO_IOU)
    # NMSBoxes 返回值 cv2 版本不同：旧版 ndarray（.flatten()），新版 tuple/list of np（兼容）
    if isinstance(indices, tuple):
        flat = [int(x) for x in indices] if indices and not hasattr(indices[0], "__len__") else [int(x[0]) for x in indices]
    else:
        flat = [int(i) for i in np.array(indices).flatten()]
    result = []
    for i in flat:
        x1, y1, x2, y2 = boxes[i]
        # 过滤 small（提示/prompt，尺寸 ≤35）
        if (x2 - x1) <= _YOLO_SMALL_TH and (y2 - y1) <= _YOLO_SMALL_TH:
            continue
        result.append((x1, y1, x2, y2))
    return result


def _siamese_score(a_bgr: np.ndarray, b_bgr: np.ndarray) -> float:
    """孪生网络对两图打分 — 越接近 1 越像。"""
    def _prep(img):
        r = cv2.resize(img, (105, 105))
        x = np.array(r) / 255.0
        x = np.transpose(x, (2, 0, 1))
        return np.expand_dims(x, axis=0).astype(np.float32)

    i1, i2 = _prep(a_bgr), _prep(b_bgr)
    out = _siamese_session.run(None, {"input": i1, "input.53": i2})
    return float(1 / (1 + np.exp(-out[0][0][0])))


def _yolo_siamese_solve(scene: np.ndarray,
                        prompt_imgs: list[tuple[bytes, str]],
                        n: int,
                        log: logging.Logger | None) -> dict[int, int] | None:
    """YOLO 检测大图标框 + Siamese 每图匹配每一个 prompt，返回 {prompt_idx: box_idx}。"""
    log = log or logging.getLogger(__name__)
    try:
        _load_models()
    except IconSolveError as e:
        log.warning("[模型法] %s → 回退", e)
        return None

    # 1) YOLO 检测大图中 icon 框（排除小图 prompt）
    t_yolo = time.monotonic()
    big_boxes = _yolo_detect_boxes(scene)
    log.info("[模型法] YOLO 检测到 %d 个大图标框（耗时 %.1fs）", len(big_boxes), time.monotonic() - t_yolo)
    if len(big_boxes) < n:
        log.warning("[模型法] YOLO 检测框(%d) 少于提示(%d)，放弃", len(big_boxes), n)
        return None

    # 2) 对每个 prompt（小图 RGBA→BGR） vs 每个大 box patch 打分
    discovered = []
    for pi, (pb, _name) in enumerate(prompt_imgs):
        prgba = cv2.imdecode(np.frombuffer(pb, np.uint8), cv2.IMREAD_UNCHANGED)
        pbgr = prgba[:, :, :3] if (
            prgba is not None and prgba.ndim == 3 and prgba.shape[2] >= 3
        ) else None
        if pbgr is None or pbgr.size == 0:
            log.warning("[模型法] 提示%d 解码失败", pi)
            return None
        t_s = time.monotonic()
        best = None
        for bi, (x1, y1, x2, y2) in enumerate(big_boxes):
            patch = scene[y1:y2, x1:x2]
            if patch.size == 0:
                continue
            score = _siamese_score(pbgr, patch)
            if best is None or score > best[0]:
                best = (score, bi)
        log.info("[模型法] prompt%d 最佳匹配 box%d: %.3f（耗时 %.1fs）", pi, best[1], best[0], time.monotonic() - t_s)
        if best[0] < _SIAMESE_TH:
            log.warning("[模型法] prompt%d 最高匹配(%.3f) < %.3f，放弃", pi, best[0], _SIAMESE_TH)
            return None
        discovered.append((pi, best[1], best[0]))

    # 3) 检查是否有 box 被多个 prompt 占用（pairing 唯一约束）；不唯一则也回退（loosen）
    box_map = {}
    for pi, bi, score in discovered:
        if bi in box_map:
            log.warning("[模型法] box%d 被 %d 和 %d 两个 prompt 共用，放弃", bi, box_map[bi], pi)
            return None
        box_map[bi] = pi
    # result: prompt_idx -> box_idx（order: prompt 顺序即点击顺序）
    result = {pi: bi for pi, bi, _ in discovered}
    log.info("[模型法] 模型高置信直接采用: %s", result)
    # 附带 big_boxes 给调用方转坐标
    discovered_with_box = {
        pi: big_boxes[bi] for pi, bi, _ in discovered
    }
    return result, discovered_with_box


def _clahe_bgr(img: np.ndarray) -> np.ndarray:
    """对 BGR 图做 CLAHE 色彩均衡（抗 GeeTest 图标在主图上的色偏/亮度差）。

    BGR → Lab → 只对 L 通道 CLAHE → 回 BGR。每个 box/prompt 处理一次。
    """
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    lab[:, :, 0] = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(lab[:, :, 0])
    return cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)


def _cv_score(scene: np.ndarray, box: tuple[int, int, int, int],
              prompt_rgba: np.ndarray) -> float:
    """给 box patch vs prompt 彩色图打分（CLAHE 均衡 + 动态 diff 阈值）。

    1) BGR CLAHE 均衡抗色偏；
    2) diff 阈值随 win patch 的 std 动态调整（_patch_std*const，替换硬编码 110），
       让彩色 icon 在噪声背景上的得分更真实、纯色背景自动跳过。
    """
    x1, y1, x2, y2 = box
    win = scene[y1:y2, x1:x2]
    if win.size == 0:
        return 0.0
    # 提示提示 icon 用彩色 BGR + alpha mask（用颜色，不用剪影；pred 前 CLAHE 均衡）
    t_raw = prompt_rgba[:, :, :3]          # BGR
    ta = prompt_rgba[:, :, 3] if prompt_rgba.shape[2] == 4 else None  # JPG 无 alpha

    # CLAHE 均衡 win 和 t
    win_eq = _clahe_bgr(win)
    t_eq = _clahe_bgr(t_raw)

    th, tw = win_eq.shape[:2]
    # t_raw/alpha 需要按 prompt 原尺寸 resize 到 win 尺寸（th, tw）
    # 任何源图尺寸为 0 都直接 return（防 cv::resize inv_scale_x 报错）
    if (t_eq is None) or (tw <= 0) or (th <= 0):
        return 0.0
    win_f = win_eq.astype(np.int16)  # win 本来就是 (th,tw)，不用再 resize
    t_res = cv2.resize(t_eq, (tw, th)).astype(np.int16)
    if ta is None:
        # 无 alpha 通道用全不透明 mask（候选数少时点名图来自 bg crop，都是实像素）
        wa = np.ones((th, tw), dtype=bool)
    else:
        ta_res = cv2.resize(ta, (tw, th))
        wa = ta_res > 128
    if wa.sum() < 60:
        return 0.0

    diff = np.abs(win_f - t_res).sum(axis=2)

    # 动态阈值：随 win patch 自身色散定，比硬编码 110 更贴题目真实亮度差
    win_vals = win_f[wa]
    patch_std = float(win_vals.std())
    if patch_std < 1.0:                       # 纯色框，没有信息量 → 直接 0（防噪声误配）
        return 0.0
    dyn_thr = max(80.0, patch_std * 5.0)      # std 大→阈值加大；下限 80 保留基础匹配
    score = float((diff[wa] < dyn_thr).mean())

    # 惩罚：win 内不透明区颜色要有足够方差（纯色背景易高分但 std 低 → 跳过）
    if patch_std < _CV_STD_MIN:
        return 0.0
    return score


def _cv_solve(scene: np.ndarray, boxes: list[tuple[int, int, int, int]],
              prompt_imgs: list[tuple[bytes, str]],
              n: int, logger: logging.Logger | None) -> dict[int, int] | None:
    """CV 主导：pixel_match 打分 + mark_v3 贪心互斥分配。

    返回 {prompt_idx: box_idx}（row=prompt 顺序即点击顺序）；
    低置信或失败返回 None，让上层落到 LLM 流程。
    """
    log = logger or logging.getLogger(__name__)
    cv_relax = os.environ.get("CAPTCHA_CV_RELAX", "0").strip() not in ("0", "no", "false", "off")
    # 解码提示 RGBA
    prompts = []
    for i, (pb, _name) in enumerate(prompt_imgs):
        rgba = cv2.imdecode(np.frombuffer(pb, np.uint8), cv2.IMREAD_UNCHANGED)
        if rgba is None or rgba.ndim != 3 or rgba.shape[2] < 3:
            log.warning("[CV] 提示%d 解码失败或通道异常", i)
            return None
        prompts.append(rgba)

    m = len(boxes)
    if m < n:
        log.warning("[CV] 候选框(%d) 少于提示(%d)，CV 放弃", m, n)
        return None

    # 1) 打分：score[box_idx][prompt_idx]
    scores = np.zeros((m, n), dtype=np.float64)
    for bi, box in enumerate(boxes):
        for pi, prgba in enumerate(prompts):
            scores[bi, pi] = _cv_score(scene, box, prgba)

    # 诊断：每个 box 的打分表 + 各 prompt 的最高分 box
    for bi in range(m):
        x1,y1,x2,y2 = boxes[bi]
        line = " ".join(f"p{p}={scores[bi,p]:.3f}" for p in range(n))
        log.info("[CV] box%d bbox=(%d,%d,%d,%d) 尺寸%dx%d: %s", bi,
                 x1,y1,x2,y2, x2-x1, y2-y1, line)

    # 2) 仅保留高于阈值的候选，按分数降序贪心分配
    # 每个 box/prompt 至多用一次（比 mark_v3 的"中心距离 18px"更干净）
    # cv_relax 模式：不过滤阈值，所有候选都可达
    if cv_relax:
        candidates = [
            (float(scores[bi, pi]), bi, pi)
            for bi in range(m) for pi in range(n)
        ]
    else:
        candidates = [
            (float(scores[bi, pi]), bi, pi)
            for bi in range(m) for pi in range(n)
            if scores[bi, pi] >= _CV_SCORE_MIN
        ]
    candidates.sort(reverse=True)

    # relax 模式：抛到底——每 prompt 直接取该 prompt 上最高分 box（不管阈值/margin），
    # 只要不同 prompt 撞到不同 box 即 accept（专供测纯 CV 效果用）。
    if cv_relax:
        assigned_box = {}
        used_prompt_r = set()
        used_box_r = set()
        for score, bi, pi in candidates:
            if not candidates:
                break
            # 直接为每个 prompt 找一个 box（已闭不齐可能共存同 box 导致至停）
            if bi in used_box_r or pi in used_prompt_r:
                continue
            assigned_box[bi] = pi
            used_box_r.add(bi)
            used_prompt_r.add(pi)
            if len(used_prompt_r) == n:
                break
        if len(used_prompt_r) < n:
            log.warning("[CV-relax] 即使放开，也只分配到 %d/%d（各 prompt 均同 box）", len(used_prompt_r), n)
            return None
        result_r = {pi: bi for bi, pi in assigned_box.items()}
        log.info("[CV-relax] 放开 CV 直接采用（不饶置信）: %s", result_r)
        return result_r

    assigned_box: dict[int, int] = {}       # box_idx -> prompt_idx
    used_prompt: set[int] = set()           # prompt 已分配
    used_box: set[int] = set()              # box 已用

    for score, bi, pi in candidates:
        if bi in used_box or pi in used_prompt:
            continue
        assigned_box[bi] = pi
        used_box.add(bi)
        used_prompt.add(pi)
        if len(used_prompt) == n:
            break

    if len(used_prompt) < n:
        log.warning("[CV] 贪心分配不全：仅 %d/%d 提示分配成功，CV 低置信", len(used_prompt), n)
        return None

    # 3) 置信度：每个分配的最高分 ≥ _CV_SCORE_MIN 且与第二名差距 ≥ margin
    for bi, pi in assigned_box.items():
        first = scores[bi, pi]
        rest = [scores[bi, q] for q in range(n) if q != pi]
        second = max(rest) if rest else 0.0
        if first - second < _CV_MARGIN_MIN:
            log.warning(
                "[CV] box%d 区分度不足：prompt%d=%.3f vs 第二名=%.3f (margin=%.3f < %.3f)，CV 低置信",
                bi, pi, first, second, first - second, _CV_MARGIN_MIN)
            return None

    # 4) 返回 {prompt_idx(row，点击顺序) -> box_idx}
    result = {pi: bi for bi, pi in assigned_box.items()}
    log.info("[CV] 高置信 CV 直接采用: %s", result)
    return result


def _build_combo(scene: np.ndarray, boxes: list, perm: list[int],
                 prompt_imgs: list[tuple[bytes, str]],
                 n: int, letters: str) -> bytes:
    """拼 MCQ 对比图。

    perm[k] = 第 k 个展示位置放的 boxes 索引；字母标签按位置 A/B/C/D 标。
    返回 jpg bytes。
    """
    rows = []
    cell = 100                    # 单格边长（放大提升细节）
    pad = 10
    for i in range(n):
        rgba = cv2.imdecode(np.frombuffer(prompt_imgs[i][0], np.uint8),
                            cv2.IMREAD_UNCHANGED)
        # 保留彩色原图（alpha 合成到白底），颜色信息帮助 LLM 匹配，远比纯黑剪影稳：
        # 实测纯剪影丢失颜色导致 row→answer 顺序错乱（2538 人机失败）。
        if rgba.ndim == 3 and rgba.shape[2] == 4:
            a = rgba[:, :, 3]
            ys, xs = np.where(a > 128)
            if len(xs) > 0 and len(ys) > 0:
                crop = rgba[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
            else:
                crop = rgba
        else:
            # 3 通道（JPG）提示图当作不透明整张裁剪
            crop = rgba
        crop = cv2.resize(crop, (cell, cell), interpolation=cv2.INTER_AREA)
        # alpha 合成到白底
        if crop.shape[2] == 4:
            a = (crop[:, :, 3:4].astype(np.float32) / 255.0)
            rgb = crop[:, :, :3].astype(np.float32)
            tgt = (rgb * a + 255.0 * (1 - a)).astype(np.uint8)
        else:
            tgt = crop[:, :, :3]
        row = np.full((cell + 2 * pad, cell + 2 * pad + len(boxes) * (cell + pad), 3),
                      255, np.uint8)
        row[pad:pad + cell, pad:pad + cell] = tgt
        cv2.putText(row, "TARGET", (pad + 8, cell + 2 * pad - 3),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 0, 255), 1)
        for k, real_idx in enumerate(perm):
            x1, y1, x2, y2 = boxes[real_idx]
            crop = cv2.resize(scene[y1:y2, x1:x2], (cell, cell),
                              interpolation=cv2.INTER_AREA)
            x0 = cell + 2 * pad + k * (cell + pad)
            row[pad:pad + cell, x0:x0 + cell] = crop
            cv2.putText(row, letters[k], (x0 + cell // 2 - 8, cell + 2 * pad - 3),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)
        rows.append(row)

    sep = np.full((6, rows[0].shape[1], 3), 255, np.uint8)
    combo_parts = []
    for r in rows:
        combo_parts += [r, sep]
    combo = np.vstack(combo_parts[:-1])
    ok, buf = cv2.imencode(".jpg", combo, [cv2.IMWRITE_JPEG_QUALITY, 92])
    return buf.tobytes()


def _bbox_clip(box: tuple[float, ...], W: int, H: int) -> tuple[int, int, int, int] | None:
    """检测框越界裁剪到图内；越界太多（≥40%）或裁后过小返回 None。"""
    x1, y1, x2, y2 = (float(v) for v in box)
    bw, bh = max(x2 - x1, 1.0), max(y2 - y1, 1.0)
    cx1, cy1 = max(0, int(x1)), max(0, int(y1))
    cx2, cy2 = min(W, int(x2)), min(H, int(y2))
    if cx2 - cx1 < 12 or cy2 - cy1 < 12:
        return None
    if (cx2 - cx1) * (cy2 - cy1) < 0.6 * bw * bh:
        return None
    return (cx1, cy1, cx2, cy2)


def _detect_boxes(det, bg_bytes: bytes, W: int, H: int) -> list[tuple[int, int, int, int]]:
    boxes = det.detection(bg_bytes)
    out = []
    for b in boxes:
        if (b[2] - b[0]) <= 20 or (b[3] - b[1]) <= 20:
            continue
        clipped = _bbox_clip(b, W, H)
        if clipped:
            out.append(clipped)
    return out


def _fallback_boxes(n: int, W: int, H: int, log: logging.Logger) -> list[tuple[int, int, int, int]]:
    """ddddocr 检出不足时用几何网格兜底：n 格均分主图（3→1x3、4→2x2、5→2x3）。

    候选不够说明目标点选图较简单，网格中心通常落在图标 ~25px 点击容差内；
    总好过直接刷新浪费一题（识别由 LLM 三次投票保证）。
    """
    if n <= 3:
        cols, rows = n, 1
    else:
        cols = 2 if n == 4 else 3
        rows = 2
    cw, ch = W / cols, H / rows
    boxes = []
    for r in range(rows):
        for c in range(cols):
            if len(boxes) >= n:
                break
            boxes.append((int(c * cw), int(r * ch), int((c + 1) * cw), int((r + 1) * ch)))
    log.warning("[求解器] 网格兜底候选框 %d 格: %s", len(boxes), boxes)
    return boxes


def _fallback_prepare(boxes: list[tuple[int, int, int, int]],
                      scene: np.ndarray, prompt_imgs: list[tuple[bytes, str]],
                      n: int, W: int, H: int,
                      log: logging.Logger) -> tuple[list[tuple[int, int, int, int]],
                                                    list[tuple[bytes, str]]]:
    """候选框 < 提示数时的两条兜底：3/4 → 提示图也从 bg 取 crop + 网格兜底框；其他 → 纯网格。"""
    if len(boxes) >= n:
        return boxes, prompt_imgs
    if len(boxes) == n - 1:
        dom = np.vstack([
            scene[y1:y2, x1:x2].reshape(-1, 3).mean(axis=0)
            for _, (x1, y1, x2, y2) in enumerate(boxes)
        ]).mean(axis=0)
        prompt_crops = []
        for y1 in range(0, H - 40 + 1, 16):
            for x1 in range(0, W - 40 + 1, 16):
                patch = scene[y1:y1 + 40, x1:x1 + 40]
                if np.abs(patch.reshape(-1, 3).mean(axis=0) - dom).mean() > 25:
                    ok, buf = cv2.imencode(".jpg", patch)
                    if ok:
                        prompt_crops.append((buf.tobytes(), f"prompt_bg_{x1}_{y1}"))
                        if len(prompt_crops) >= n:
                            break
            if len(prompt_crops) >= n:
                break
        if len(prompt_crops) >= n:
            log.warning(
                "[求解器] 候选 %d/提示 %d：用 bg crop 当提示图（%d 张）+ 网格兜底框",
                len(boxes), n, len(prompt_crops))
            return _fallback_boxes(n, W, H, log), prompt_crops
        log.warning("[求解器] bg 显著区不足 %d 块，退纯网格", n)
    log.warning("[求解器] 候选 %d/提示 %d：网格兜底", len(boxes), n)
    return _fallback_boxes(n, W, H, log), prompt_imgs


def locate_icons(
    *,
    bg_bytes: bytes,
    prompt_imgs: list[tuple[bytes, str]],
    logger: logging.Logger | None = None,
    llm_api_base: str = "https://api-inference.bitdeer.ai",
    llm_api_key: str = "",
    llm_model: str = "Qwen/Qwen3-VL-235B-A22B-Instruct",
    deadline: float | None = None,
    freshness_deadline: float | None = None,
    llm_semaphore=None,
    cv_first: bool = False,
    debug_dir: str | None = None,
) -> list[tuple[float, float]]:
    """返回按点击顺序的归一化中心坐标。

    使用控制台配置的 OpenAI 兼容视觉模型完成多次置换投票。
    """
    log = logger or logging.getLogger(__name__)
    started_at = time.monotonic()
    decision: dict = {
        "status": "started",
        "failure_type": None,
        "stages": {},
        "model_mappings": [],
    }
    _require_budget(deadline, "开始识别")
    if not all(str(value or "").strip() for value in (
        llm_api_base, llm_api_key, llm_model,
    )):
        raise LlmPermanentError("控制台 LLM 配置不完整，无法识别验证码")

    scene = cv2.imdecode(np.frombuffer(bg_bytes, np.uint8), cv2.IMREAD_COLOR)
    if scene is None:
        raise IconSolveError("主图解码失败")
    H, W = scene.shape[:2]

    n = len(prompt_imgs)

    # 默认使用 LLM；CV 仅由调用方显式开启，避免并发 worker 共享环境变量。
    model_first = False
    cv_first = bool(cv_first)
    cv_relax = False

    # ---- 主理线路：YOLO+Siamese（开源主流方案，YOLO 检大 icon + Siamese 匹配） ----
    if model_first:
        try:
            model_res = _yolo_siamese_solve(scene, prompt_imgs, n, log)
        except Exception as exc:
            log.warning("[求解器] 模型法异常（落 ddddocr+LLM 兜底）: %s", exc)
            model_res = None
        if model_res:
            result, prompt_box_map = model_res
            points = []
            for row in range(n):
                x1, y1, x2, y2 = prompt_box_map[row]
                points.append(((x1 + x2) / 2 / W, (y1 + y2) / 2 / H))
                log.info("[模型法] prompt_%d -> 中心 %.3f,%.3f", row, points[-1][0], points[-1][1])
            return points

    # ddddocr 检测候选框。弹窗刚渲染时图标可能还没全部加载，框数会不足；
    #    这种情况等待 2s 后重试同一张图；仍不足则走几何网格兜底而非立即刷新。
    t_det0 = time.monotonic()
    try:
        import ddddocr
        det = ddddocr.DdddOcr(det=True, show_ad=False)
        boxes = _detect_boxes(det, bg_bytes, W, H)
    except Exception as exc:
        raise IconSolveError(f"ddddocr 检测失败: {exc}")
    n = len(prompt_imgs)
    _det_retries = 2
    while len(boxes) < n and _det_retries > 0:
        remaining = _require_budget(deadline, "候选检测重试")
        log.warning(
            "[求解器] ddddocr 仅检测到 %d 个候选框(<%d)，等待 2s 重试同一图（剩余 %d 次）",
            len(boxes), n, _det_retries)
        time.sleep(min(2.0, remaining))
        _det_retries -= 1
        try:
            boxes = _detect_boxes(det, bg_bytes, W, H)
        except Exception as exc:
            raise IconSolveError(f"ddddocr 重新检测失败: {exc}")
    log.info("[求解器] ddddocr 检测到 %d 个候选框（耗时 %.1fs）",
             len(boxes), time.monotonic() - t_det0)
    for bi, b in enumerate(boxes):
        cx = (b[0] + b[2]) / 2 / W
        cy = (b[1] + b[3]) / 2 / H
        log.debug("[求解器] 候选框%d: bbox=%s 中心归一化(%.3f,%.3f) 尺寸%dx%d",
                  bi, b, cx, cy, b[2] - b[0], b[3] - b[1])
    decision["candidate_boxes"] = [list(map(int, box)) for box in boxes]
    decision["image_size"] = {"width": W, "height": H}
    decision["stages"]["detect_seconds"] = round(time.monotonic() - t_det0, 3)
    # 候选不足说明检测结果不完整；禁止用虚构网格坐标点击，交给上层换题。
    if len(boxes) < n:
        raise IconSolveError(
            f"候选误检：仅检测到 {len(boxes)} 个候选，少于 {n} 个提示"
        )

    # 候选多于提示时取前 n*2 个（按面积排序）
    if len(boxes) > n * 2:
        boxes.sort(key=lambda b: -(b[2] - b[0]) * (b[3] - b[1]))
        boxes = boxes[:n * 2]
    m = len(boxes)
    letters = "ABCDEFGH"[:m]
    decision["candidate_boxes"] = [list(map(int, box)) for box in boxes]

    # ---- CV 主导：pixel_match 打分 + 贪心互斥分配（可开关关闭） ----
    if cv_first:
        try:
            cv_result = _cv_solve(scene, boxes, prompt_imgs, n, log)
        except Exception as exc:
            log.warning("[求解器] CV 求解异常（回退 LLM）: %s", exc)
            cv_result = None
        if cv_result:
            log.info("[求解器] CV 直接采用: %s", cv_result)
            return _points_from_boxes((H, W), boxes, cv_result, n, log)

    # 纯 CV 测试模式：cv_relax 开启时，CV 没高置信也不同意走 LLM——直接报错让上层换题
    if cv_relax:
        raise IconSolveError("纯 CV 测试模式：CV 低置信就失败换题，不走 LLM 兜底")
    # CV 低置信或关闭 → 使用控制台模型进行多次置换投票。
    log.info("[求解器] 走控制台模型识别（三次投票）: %s", llm_model)
    prompt = (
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
        "其中 row 为行号(从0起)，answer 为该行选中的候选字母。" % (
            n, m, letters, letters)
    )

    sample_seconds: list[float] = []

    def _sample(perm: list[int], label: str) -> dict[int, int] | None:
        """使用控制台模型采样一次，返回 {row: 真实框索引}。"""
        jpg = _build_combo(scene, boxes, perm, prompt_imgs, n, letters)
        sample_no = len(decision["model_mappings"]) + 1
        if debug_dir:
            Path(debug_dir).mkdir(parents=True, exist_ok=True)
            (Path(debug_dir) / f"llm_input_{sample_no}.jpg").write_bytes(jpg)
        t_llm = time.monotonic()
        try:
            text = _run_with_llm_slot(
                llm_semaphore, deadline, label,
                lambda remaining: _configured_vl(
                    jpg, prompt,
                    api_base=llm_api_base,
                    api_key=llm_api_key,
                    model=llm_model,
                    timeout=min(180.0, remaining),
                    logger=log,
                ),
            )
        except IconSolveTimeout:
            raise
        except LlmPermanentError:
            raise
        except Exception as exc:
            log.warning("[求解器] 控制台模型调用失败: %s", exc)
            return None
        elapsed = time.monotonic() - t_llm
        sample_seconds.append(elapsed)
        log.info("[求解器] %s LLM 耗时 %.1fs", label, elapsed)
        if text is None:
            return None
        ans = _parse_answers(text, n)
        log.info("[求解器] %s 原始答案: %s", label, ans)
        if len(ans) != n:
            return None
        # 字母 → 图中位置 → 真实框索引
        real: dict[int, int] = {}
        for row, letter in ans.items():
            if letter not in letters:
                log.warning("[求解器] %s 返回了不存在的候选字母 %s", label, letter)
                return None
            pos = letters.index(letter)
            real[row] = perm[pos]
        decision["model_mappings"].append({
            "label": label,
            "permutation": list(perm),
            "mapping": {str(k): v for k, v in real.items()},
            "seconds": round(time.monotonic() - t_llm, 3),
        })
        _write_decision(debug_dir, decision)
        return real

    t_total = time.monotonic()

    def _has_dup(real: dict[int, int]) -> bool:
        """真实框索引是否出现重复（全排列校验）。"""
        seen = set()
        for v in real.values():
            if v in seen:
                return True
            seen.add(v)
        return False

    # 稳定性优先：串行执行两次独立识别，仅在不一致时追加第三次裁决。
    def _make_perm(base: list[int], forbid: list) -> list[int]:
        """生成与 base/forbid 均不同的置换（m<=1 时退化为原序）。"""
        p = base[:]
        for _ in range(10):
            random.shuffle(p)
            if p != base and all(p != f for f in forbid):
                break
        return p

    perm1 = list(range(m))                                  # 第1次：原序
    perm2 = _make_perm(list(range(m)), [perm1])             # 第2次：不同于第1次
    perm3 = _make_perm(list(range(m)), [perm1, perm2])      # 第3次：不同于第1、2次
    perms = {1: perm1, 2: perm2, 3: perm3}
    # 若 m<=1 或置换未能生成足够不同，回退原序（不影响正确性，只影响"防记忆"）
    for k in (2, 3):
        if perms[k] == perms[1]:
            perms[k] = list(range(m))

    ans1 = _sample(perms[1], "第1次（原序，控制台模型）")
    _require_budget(deadline, "第二次识别")
    ans2 = _sample(perms[2], "第2次（置换，控制台模型）")
    ans3 = None
    if ans1 is None and ans2 is None:
        raise IconSolveError("LLM 三次识别全部失败")
    if ans1 is not None and ans2 is not None and not _has_dup(ans1) \
            and not _has_dup(ans2) and ans2 == ans1:
        final_idx = ans2
        log.info("[求解器] 两次结果一致且无重复框，采用(真实框索引): %s", final_idx)
    else:
        log.info("[求解器] 两次结果不一致或低质量，追加第3次全局裁决")
        if not _third_vote_has_freshness_budget(
            now=time.monotonic(),
            freshness_deadline=freshness_deadline,
            sample_seconds=sample_seconds,
        ):
            slowest = max(sample_seconds, default=0.0)
            decision.update({
                "status": "failed",
                "failure_type": "challenge_stale_before_tiebreak",
                "third_vote_skipped": True,
                "slowest_sample_seconds": round(slowest, 3),
                "freshness_remaining_seconds": (
                    None if freshness_deadline is None
                    else round(_remaining_seconds(freshness_deadline), 3)
                ),
            })
            _write_decision(debug_dir, decision)
            raise IconSolveError("题目新鲜度不足：跳过第三次裁决并刷新换题")
        _require_budget(deadline, "第三次裁决")
        ans3 = _sample(perms[3], "第3次（裁决，控制台模型）")
        final_idx = _global_vote_assignment([ans1, ans2, ans3], n, m)
        if final_idx is None:
            raise IconSolveError("LLM 全局投票无明确唯一解，刷新换题")
        log.info("[求解器] 全局投票裁决结果(真实框索引): %s", final_idx)

    log.info("[求解器] locate_icons 总耗时 %.1fs", time.monotonic() - t_total)

    # 全排列去重校验：每个真实框索引至多用一次
    used = set()
    for row in range(n):
        idx = final_idx.get(row)
        if idx is None:
            raise IconSolveError(f"第{row}行未获得答案")
        if idx in used:
            raise IconSolveError(
                f"LLM识别出现重复框索引 {idx}（行{row}），刷新换题")
        used.add(idx)

    points = _points_from_boxes((H, W), boxes, final_idx, n, log)
    decision.update({
        "status": "solved",
        "global_assignment": {str(k): v for k, v in final_idx.items()},
        "points": [[round(x, 6), round(y, 6)] for x, y in points],
        "elapsed_seconds": round(time.monotonic() - started_at, 3),
        "remaining_seconds": (
            None if deadline is None else round(_remaining_seconds(deadline), 3)
        ),
    })
    _write_decision(debug_dir, decision)
    return points


def _third_vote_has_freshness_budget(
    *,
    now: float,
    freshness_deadline: float | None,
    sample_seconds: list[float],
    submit_reserve: float = 8.0,
) -> bool:
    """预测第三次裁决能否在题目变旧前完成并留出提交时间。"""
    if freshness_deadline is None:
        return True
    observed = [float(value) for value in sample_seconds if float(value) >= 0]
    predicted_call = max(observed, default=0.0)
    return float(now) + predicted_call + max(0.0, float(submit_reserve)) <= float(
        freshness_deadline
    )


def _points_from_boxes(scene_shape: tuple[int, int],
                       boxes: list[tuple[int, int, int, int]],
                       result: dict[int, int],
                       n: int,
                       log: logging.Logger | None) -> list[tuple[float, float]]:
    """从 {prompt_idx: box_idx}（点击顺序）转归一化中心坐标。"""
    H, W = scene_shape
    points = []
    for row in range(n):
        idx = result[row]
        x1, y1, x2, y2 = boxes[idx]
        points.append(((x1 + x2) / 2 / W, (y1 + y2) / 2 / H))
        if log:
            log.info("[求解器] prompt_%d -> 框%d 中心 %.3f,%.3f",
                     row, idx, points[-1][0], points[-1][1])
    return points
