"""邮箱池：从邮箱服务拉取的邮箱清单 + 注册状态持久化。

与 ``core/proxy_pool.py`` 对称：线程安全、原子写、绝不静默回退。区别是
代理池从文件读入，邮箱池初始由邮箱服务接口全量拉取、随后落盘维护。

状态迁移::

    unused ──acquire──▶ in_progress（内存态，防同次双取）
    in_progress ──注册成功──▶ used（永久跳过）
    in_progress ──注册失败──▶ failed(fc=1)（可重试）
    failed ──再次 acquire──▶ in_progress
    failed(fc≥max_failures) ──▶ skipped（永久跳过）

``used`` / ``skipped`` 永不返回。``failed`` 允许重试：大量失败发生在
register 之前（Turnstile/网络），此时邮箱未被 ProxyScrape 侧占用。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from shared.models.mail import EmailAccount

_POOL_VERSION = 1
_STATUS_UNUSED = "unused"
_STATUS_IN_PROGRESS = "in_progress"
_STATUS_USED = "used"
_STATUS_FAILED = "failed"
_STATUS_SKIPPED = "skipped"

# 邮箱来源标识：微软邮箱服务 / Cloud Mail 邮箱服务
_SOURCE_MICROSOFT = "microsoft"
_SOURCE_CLOUD = "cloud_mail"
# 取用时的来源优先级：微软邮箱服务优先，Cloud Mail 作为备用
_DEFAULT_SOURCES = (_SOURCE_MICROSOFT, _SOURCE_CLOUD)


class EmailPoolError(RuntimeError):
    """邮箱池配置或运行错误。"""


class EmailPoolEmptyError(EmailPoolError):
    """池中没有可用于注册的邮箱（全部 used/skipped 或为空）。"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class EmailPool:
    """JSON 持久化的邮箱池，记录每邮箱的注册状态。"""

    def __init__(
        self,
        file_path: str | os.PathLike[str],
        *,
        max_failures: int = 2,
        logger: logging.Logger | None = None,
    ) -> None:
        self.file_path = Path(file_path).expanduser().resolve()
        self.max_failures = int(max_failures)
        if self.max_failures <= 0:
            raise ValueError("邮箱池 max_failures 必须大于 0")
        self.logger = logger or logging.getLogger(__name__)
        self._lock = threading.RLock()
        self._entries: dict[str, dict] = {}
        self._loaded = False

    # ---- 持久化 ----

    def load(self) -> None:
        """从文件加载邮箱池；文件不存在视为空池。"""
        with self._lock:
            self._entries.clear()
            if not self.file_path.is_file():
                self._loaded = True
                return
            raw = self.file_path.read_text(encoding="utf-8").strip()
            if not raw:
                # 空文件（0 字节或仅空白）视为空池，不报错
                self._loaded = True
                return
            try:
                data = json.loads(raw)
            except (OSError, ValueError) as exc:
                raise EmailPoolError(
                    f"无法读取邮箱池文件 {self.file_path}: {exc}"
                ) from exc
            entries = data.get("emails") if isinstance(data, dict) else None
            if not isinstance(entries, list):
                raise EmailPoolError(
                    f"邮箱池文件结构无效: {self.file_path}（缺少 emails 数组）"
                )
            for entry in entries:
                if not isinstance(entry, dict) or not entry.get("email"):
                    continue
                email = str(entry["email"]).strip().lower()
                if email:
                    # 兼容旧记录：无 source 视为微软邮箱
                    entry.setdefault("source", _SOURCE_MICROSOFT)
                    self._entries[email] = entry
            self._loaded = True

    def save(self) -> None:
        """原子写：先写临时文件再替换，避免写坏现有文件。"""
        with self._lock:
            if not self._loaded:
                self.load()
            self.file_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": _POOL_VERSION,
                "updated_at": _now_iso(),
                "emails": list(self._entries.values()),
            }
            fd, tmp = tempfile.mkstemp(
                dir=str(self.file_path.parent),
                prefix=self.file_path.name + ".",
                suffix=".tmp",
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, indent=2)
                os.replace(tmp, self.file_path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    # ---- 数据 ----

    def upsert_accounts(
        self, accounts: list[EmailAccount], *, source: str = _SOURCE_MICROSOFT
    ) -> int:
        """合并邮箱服务拉取的账号；已存在则保留状态，返回新增数。

        :param source: 邮箱来源标识（microsoft / cloud_mail），新记录写入。
        """
        source = source or _SOURCE_MICROSOFT
        with self._lock:
            added = 0
            for acc in accounts:
                email = acc.email.strip().lower()
                if not email:
                    continue
                if email not in self._entries:
                    self._entries[email] = {
                        "email": email,
                        "primary": acc.primary_account,
                        "source": source,
                        "status": _STATUS_UNUSED,
                        "failure_count": 0,
                        "created_at": _now_iso(),
                        "used_at": None,
                        "last_error": "",
                    }
                    added += 1
            return added

    def acquire(
        self, prefer_sources: tuple[str, ...] | None = None
    ) -> str:
        """取一个未用邮箱（优先 unused，其次 failed<max）；无可用抛异常。

        :param prefer_sources: 来源优先级元组；None 用默认
            ``(microsoft, cloud_mail)``。默认行为对单来源池不变。
        """
        email, _ = self.acquire_entry(prefer_sources=prefer_sources)
        return email

    def acquire_entry(
        self, prefer_sources: tuple[str, ...] | None = None
    ) -> tuple[str, str]:
        """取邮箱并返回 ``(email, source)``；无可用抛 ``EmailPoolEmptyError``。

        按 ``prefer_sources`` 顺序遍历来源，每个来源内优先 unused、其次
        failed(<max_failures)。
        """
        sources = prefer_sources or _DEFAULT_SOURCES
        with self._lock:
            # 第一遍：优先 unused（按来源优先级）
            for source in sources:
                for email, entry in self._entries.items():
                    if (
                        entry.get("source", _SOURCE_MICROSOFT) == source
                        and entry.get("status") == _STATUS_UNUSED
                    ):
                        entry["status"] = _STATUS_IN_PROGRESS
                        return email, source
            # 第二遍：failed（未达阈值）
            for source in sources:
                for email, entry in self._entries.items():
                    if (
                        entry.get("source", _SOURCE_MICROSOFT) == source
                        and entry.get("status") == _STATUS_FAILED
                        and int(entry.get("failure_count", 0)) < self.max_failures
                    ):
                        entry["status"] = _STATUS_IN_PROGRESS
                        return email, source
            counts = {
                s: sum(
                    1
                    for e in self._entries.values()
                    if e.get("status") == s
                )
                for s in (_STATUS_USED, _STATUS_SKIPPED, _STATUS_FAILED)
            }
            by_source = self._counts_by_source_locked()
            src_desc = "，".join(
                f"{k}: {v['total']}个/{v['unused']}未用"
                for k, v in sorted(by_source.items())
            )
            raise EmailPoolEmptyError(
                f"邮箱池没有可用邮箱（共 {len(self._entries)} 个："
                f"used {counts.get(_STATUS_USED, 0)}，"
                f"skipped {counts.get(_STATUS_SKIPPED, 0)}，"
                f"failed {counts.get(_STATUS_FAILED, 0)}"
                f"{'；来源 ' + src_desc if src_desc else ''}）。"
                "请配置 email_verification.microsoft.force_refresh: true "
                "重新拉取，或检查邮箱账号状态。"
            )

    def mark_used(self, email: str, *, password: str = "") -> None:
        """注册成功：标记 used，永久跳过，并保存该邮箱的注册密码。"""
        with self._lock:
            entry = self._entries.get(email.strip().lower())
            if entry is None:
                return
            entry["status"] = _STATUS_USED
            entry["used_at"] = _now_iso()
            entry["last_error"] = ""
            if password:
                entry["password"] = password

    def mark_failed(self, email: str, *, reason: str = "") -> None:
        """注册失败：累计失败次数，达阈值转 skipped。"""
        with self._lock:
            entry = self._entries.get(email.strip().lower())
            if entry is None:
                return
            count = int(entry.get("failure_count", 0)) + 1
            entry["failure_count"] = count
            entry["last_error"] = str(reason)[:500]
            if count >= self.max_failures:
                entry["status"] = _STATUS_SKIPPED
            else:
                entry["status"] = _STATUS_FAILED

    # ---- 查询 ----

    @property
    def total_count(self) -> int:
        with self._lock:
            return len(self._entries)

    @property
    def unused_count(self) -> int:
        return self._count(_STATUS_UNUSED)

    @property
    def used_count(self) -> int:
        return self._count(_STATUS_USED)

    @property
    def skipped_count(self) -> int:
        return self._count(_STATUS_SKIPPED)

    @property
    def failed_count(self) -> int:
        return self._count(_STATUS_FAILED)

    def status(self, email: str) -> str | None:
        with self._lock:
            entry = self._entries.get(email.strip().lower())
            return entry.get("status") if entry else None

    def source_of(self, email: str) -> str | None:
        """返回指定邮箱的来源标识；未知邮箱或旧记录返回默认值。"""
        with self._lock:
            entry = self._entries.get(email.strip().lower())
            return (
                entry.get("source", _SOURCE_MICROSOFT)
                if entry else None
            )

    def unused_by_source(self, source: str) -> int:
        """统计指定来源中状态为 unused 的邮箱数。"""
        source = source or _SOURCE_MICROSOFT
        with self._lock:
            return sum(
                1
                for e in self._entries.values()
                if e.get("source", _SOURCE_MICROSOFT) == source
                and e.get("status") == _STATUS_UNUSED
            )

    def has_source(self, source: str) -> bool:
        """池中是否存在指定来源的记录。"""
        source = source or _SOURCE_MICROSOFT
        with self._lock:
            return any(
                e.get("source", _SOURCE_MICROSOFT) == source
                for e in self._entries.values()
            )

    def counts_by_source(self) -> dict[str, dict]:
        """按来源统计邮箱池数量，返回 ``{source: {total, unused}}``。"""
        with self._lock:
            return self._counts_by_source_locked()

    def _counts_by_source_locked(self) -> dict[str, dict]:
        counts: dict[str, dict] = {}
        for e in self._entries.values():
            src = e.get("source", _SOURCE_MICROSOFT)
            stat = counts.setdefault(src, {"total": 0, "unused": 0})
            stat["total"] += 1
            if e.get("status") == _STATUS_UNUSED:
                stat["unused"] += 1
        return counts

    def _count(self, status: str) -> int:
        with self._lock:
            return sum(
                1 for e in self._entries.values() if e.get("status") == status
            )


__all__ = [
    "EmailPool",
    "EmailPoolError",
    "EmailPoolEmptyError",
]
