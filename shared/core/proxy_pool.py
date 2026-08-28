"""代理池：从文件加载代理、轮换、故障隔离并校验整体有效期。

代理文件每行一条，支持以下形式::

    http://username:password@host:port
    host:port

空行和以 ``#`` 或 ``;`` 开头的注释会被忽略。代理池只负责选择代理，
不会在失效时回退到直连，避免调用方在不知情的情况下泄露真实出口 IP。
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

from shared.models.credential import ProxyCredential


class ProxyPoolError(RuntimeError):
    """代理池配置或运行错误的基类。"""


class ProxyPoolFileError(ProxyPoolError):
    """代理文件不存在、不可读或没有有效代理。"""


class ProxyPoolExpiredError(ProxyPoolError):
    """代理池已超过配置的有效期。"""


class ProxyPoolUnavailableError(ProxyPoolError):
    """代理池仍在有效期内，但当前没有可用代理。"""


TimestampValue = datetime | str | int | float | None


def _as_utc(value: datetime) -> datetime:
    """把 datetime 规范为 UTC；无时区值按本机时区解释。"""
    if value.tzinfo is None:
        value = value.astimezone()
    return value.astimezone(timezone.utc)


def _parse_timestamp(value: TimestampValue, *, field: str) -> datetime | None:
    """解析 ISO-8601 / Unix 时间戳配置。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, datetime):
        return _as_utc(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError(f"{field} 不是有效的 Unix 时间戳: {value!r}") from exc

    raw = str(value).strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        return _as_utc(datetime.fromisoformat(raw))
    except ValueError as exc:
        raise ValueError(
            f"{field} 不是有效的 ISO-8601 时间，例如 2026-08-09T14:21:05+08:00"
        ) from exc


def _format_local(value: datetime) -> str:
    """用本机时区输出便于阅读的时间。"""
    return value.astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def _proxy_key(proxy: ProxyCredential) -> str:
    return proxy.url


class ProxyPool:
    """线程安全的文件代理池。

    ``created_at`` 留空时使用代理文件的最后修改时间作为启用时间；
    ``expires_at`` 留空时按 ``created_at + validity_days`` 计算截止时间。
    每次 :meth:`acquire` 都会重新检查时间，因此程序长时间运行跨过截止点后
    也会立即抛出 :class:`ProxyPoolExpiredError`。
    """

    def __init__(
        self,
        file_path: str | os.PathLike[str],
        *,
        validity_days: float = 7,
        created_at: TimestampValue = None,
        expires_at: TimestampValue = None,
        max_failures: int = 2,
        cooldown_seconds: float = 60,
        logger: logging.Logger | None = None,
        now: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.file_path = Path(file_path).expanduser().resolve()
        self.validity_days = float(validity_days)
        if not math.isfinite(self.validity_days) or self.validity_days <= 0:
            raise ValueError("proxy_pool.validity_days 必须大于 0")

        self.max_failures = int(max_failures)
        if self.max_failures <= 0:
            raise ValueError("proxy_pool.max_failures 必须大于 0")

        self.cooldown_seconds = float(cooldown_seconds)
        if not math.isfinite(self.cooldown_seconds) or self.cooldown_seconds < 0:
            raise ValueError("proxy_pool.cooldown_seconds 不能小于 0")

        self.logger = logger or logging.getLogger(__name__)
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._monotonic = monotonic or time.monotonic
        self._configured_created_at = _parse_timestamp(
            created_at, field="proxy_pool.created_at"
        )
        self._configured_expires_at = _parse_timestamp(
            expires_at, field="proxy_pool.expires_at"
        )
        self._lock = threading.RLock()
        self._proxies: list[ProxyCredential] = []
        self._available: list[ProxyCredential] = []
        self._failures: dict[str, int] = {}
        self._disabled_until: dict[str, float | None] = {}
        self._leased: set[str] = set()
        self._cursor = 0
        self.created_at = datetime.now(timezone.utc)
        self.expires_at = self.created_at

        self.reload()

    def reload(self) -> None:
        """重新读取代理文件，并清空失败/冷却状态。"""
        if not self.file_path.is_file():
            raise ProxyPoolFileError(f"代理文件不存在: {self.file_path}")

        try:
            stat = self.file_path.stat()
            text = self.file_path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise ProxyPoolFileError(f"无法读取代理文件 {self.file_path}: {exc}") from exc

        proxies: list[ProxyCredential] = []
        seen: set[str] = set()
        invalid_lines: list[int] = []
        for line_number, raw_line in enumerate(text.splitlines(), start=1):
            line = raw_line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            try:
                proxy = self._parse_proxy(line)
            except ValueError:
                invalid_lines.append(line_number)
                continue
            key = _proxy_key(proxy)
            if key not in seen:
                proxies.append(proxy)
                seen.add(key)

        if not proxies:
            detail = (
                f"；无法解析的行: {', '.join(map(str, invalid_lines[:10]))}"
                if invalid_lines
                else ""
            )
            raise ProxyPoolFileError(f"代理文件中没有有效代理: {self.file_path}{detail}")

        created_at = self._configured_created_at or datetime.fromtimestamp(
            stat.st_mtime, tz=timezone.utc
        )
        expires_at = self._configured_expires_at or (
            created_at + timedelta(days=self.validity_days)
        )
        if expires_at <= created_at:
            raise ValueError("proxy_pool.expires_at 必须晚于代理池启用时间")

        with self._lock:
            self.created_at = created_at
            self.expires_at = expires_at
            self._proxies = proxies
            self._available = list(proxies)
            self._failures.clear()
            self._disabled_until.clear()
            self._leased.clear()
            self._cursor = 0
            self.ensure_valid()

        if invalid_lines:
            self.logger.warning(
                "代理文件有 %d 行格式无效，已跳过（前几行: %s）",
                len(invalid_lines),
                ", ".join(map(str, invalid_lines[:10])),
            )
        self.logger.info(
            "代理池已加载 %d 条代理，有效期至 %s",
            len(proxies),
            _format_local(self.expires_at),
        )

    def ensure_valid(self) -> None:
        """校验代理池有效期；过期时抛出带处理建议的明确异常。"""
        now = _as_utc(self._now())
        if now >= self.expires_at:
            raise ProxyPoolExpiredError(
                f"代理池已过期（{self.validity_days:g} 天有效期已结束）："
                f"截止时间 {_format_local(self.expires_at)}，"
                f"当前时间 {_format_local(now)}，代理文件 {self.file_path}。"
                "请更换新的代理文件，并更新 proxy_pool.created_at/expires_at 配置。"
            )

    # 兼容更直观的命名，便于调用方在启动时主动校验。
    check_validity = ensure_valid

    def acquire(self) -> ProxyCredential:
        """轮询取得一条可用代理；绝不回退到直连。"""
        with self._lock:
            self.ensure_valid()
            self._restore_cooled_down()
            if not self._available:
                cooling = sum(
                    1 for until in self._disabled_until.values() if until is not None
                )
                raise ProxyPoolUnavailableError(
                    "代理池当前没有可用代理："
                    f"总数 {len(self._proxies)}，冷却中 {cooling}。"
                    "请检查代理网络/账号状态或更换代理文件。"
                )

            if self._cursor >= len(self._available):
                self._cursor = 0
            proxy = self._available[self._cursor]
            self._cursor = (self._cursor + 1) % len(self._available)
            return proxy

    def acquire_lease(self) -> ProxyCredential:
        """独占取得一条代理，直到 :meth:`release_lease` 被调用。"""
        with self._lock:
            self.ensure_valid()
            self._restore_cooled_down()
            for proxy in self._available:
                key = _proxy_key(proxy)
                if key not in self._leased:
                    self._leased.add(key)
                    return proxy
            raise ProxyPoolUnavailableError(
                f"代理池当前没有可租用代理：总数 {len(self._proxies)}，"
                f"已租用 {len(self._leased)}。"
            )

    def release_lease(self, proxy: ProxyCredential) -> None:
        """释放由 :meth:`acquire_lease` 取得的代理；重复释放无副作用。"""
        with self._lock:
            self._leased.discard(_proxy_key(proxy))

    # ``get_proxy`` 是常见代理池 API 名称，保持为 acquire 的别名。
    get_proxy = acquire

    def report_success(self, proxy: ProxyCredential) -> None:
        """请求成功后清除该代理的连续失败计数。"""
        with self._lock:
            key = _proxy_key(proxy)
            if key in {_proxy_key(item) for item in self._proxies}:
                self._failures.pop(key, None)

    def report_failure(self, proxy: ProxyCredential, *, reason: str = "") -> None:
        """记录代理故障；达到阈值后临时隔离，后续请求会选下一条。"""
        with self._lock:
            key = _proxy_key(proxy)
            if key not in {_proxy_key(item) for item in self._proxies}:
                return
            count = self._failures.get(key, 0) + 1
            self._failures[key] = count
            if count < self.max_failures:
                return

            self._available = [item for item in self._available if _proxy_key(item) != key]
            self._cursor = 0
            self._disabled_until[key] = (
                self._monotonic() + self.cooldown_seconds
                if self.cooldown_seconds > 0
                else None
            )
            suffix = f"，原因: {reason[:120]}" if reason else ""
            self.logger.warning(
                "代理 %s 连续失败 %d 次，已%s%s",
                self.safe_label(proxy),
                count,
                (
                    f"冷却 {self.cooldown_seconds:g} 秒"
                    if self.cooldown_seconds > 0
                    else "从本次运行中移除"
                ),
                suffix,
            )

    def to_playwright_proxy(
        self, proxy: ProxyCredential | None = None
    ) -> dict[str, str]:
        """返回 Playwright ``proxy=`` 所需的结构。"""
        self.ensure_valid()
        selected = proxy or self.acquire()
        if not self.contains(selected):
            raise ValueError("指定的 Playwright 代理不属于当前代理池")
        result = {
            "server": f"{selected.protocol}://{selected.host}:{selected.port}",
        }
        if selected.username:
            result["username"] = selected.username
        if selected.password:
            result["password"] = selected.password
        return result

    @staticmethod
    def safe_label(proxy: ProxyCredential) -> str:
        """返回不含用户名和密码、可安全写入日志的代理标识。"""
        return f"{proxy.protocol}://{proxy.host}:{proxy.port}"

    @property
    def total_count(self) -> int:
        return len(self._proxies)

    @property
    def available_count(self) -> int:
        with self._lock:
            self._restore_cooled_down()
            return len(self._available)

    @property
    def leasable_count(self) -> int:
        with self._lock:
            self._restore_cooled_down()
            return sum(
                _proxy_key(proxy) not in self._leased for proxy in self._available
            )

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, (self.expires_at - _as_utc(self._now())).total_seconds())

    def contains(self, proxy: ProxyCredential) -> bool:
        """判断代理是否来自此池。"""
        key = _proxy_key(proxy)
        with self._lock:
            return any(_proxy_key(item) == key for item in self._proxies)

    def __len__(self) -> int:
        return self.total_count

    def _restore_cooled_down(self) -> None:
        now = self._monotonic()
        proxy_by_key = {_proxy_key(proxy): proxy for proxy in self._proxies}
        restored: list[ProxyCredential] = []
        for key, until in list(self._disabled_until.items()):
            if until is None or until > now:
                continue
            proxy = proxy_by_key.get(key)
            if proxy is not None:
                restored.append(proxy)
                self._available.append(proxy)
            self._disabled_until.pop(key, None)
            self._failures.pop(key, None)
        if restored:
            self.logger.info("%d 条代理冷却结束，已重新加入代理池", len(restored))

    @staticmethod
    def _parse_proxy(line: str) -> ProxyCredential:
        normalized = line if "://" in line else f"http://{line}"
        try:
            parsed = urlsplit(normalized)
            port = parsed.port
        except ValueError as exc:
            raise ValueError(f"代理地址格式错误: {line!r}") from exc

        protocol = parsed.scheme.lower()
        if protocol not in {"http", "https"}:
            raise ValueError(f"不支持的代理协议: {protocol!r}")
        if not parsed.hostname or port is None or not 1 <= port <= 65535:
            raise ValueError(f"代理地址缺少有效 host/port: {line!r}")
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise ValueError(f"代理地址不能包含 path/query/fragment: {line!r}")

        return ProxyCredential(
            protocol=protocol,
            username=unquote(parsed.username or ""),
            password=unquote(parsed.password or ""),
            host=parsed.hostname,
            port=port,
        )


__all__ = [
    "ProxyPool",
    "ProxyPoolError",
    "ProxyPoolExpiredError",
    "ProxyPoolFileError",
    "ProxyPoolUnavailableError",
]
