"""代理凭据与代理列表数据结构。"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import quote, unquote, urlsplit


@dataclass
class ProxyCredential:
    """一条带凭据的代理。"""

    protocol: str
    username: str
    password: str
    host: str
    port: int

    @property
    def url(self) -> str:
        """完整代理 URL。"""
        host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        auth = ""
        if self.username or self.password:
            auth = (
                f"{quote(self.username, safe='')}:{quote(self.password, safe='')}@"
            )
        return f"{self.protocol}://{auth}{host}:{self.port}"

    @classmethod
    def from_url(cls, url: str) -> "ProxyCredential":
        """从 ``http://user:pass@ip:port``（或 ``ip:port``）解析。"""
        raw = url.strip()
        normalized = raw if "://" in raw else f"http://{raw}"
        try:
            parsed = urlsplit(normalized)
            port = parsed.port
        except ValueError as exc:
            raise ValueError(f"无法解析代理行: {url!r}") from exc
        protocol = parsed.scheme.lower()
        if (
            protocol not in {"http", "https"}
            or not parsed.hostname
            or port is None
            or not 1 <= port <= 65535
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(f"无法解析代理行: {url!r}")
        return cls(
            protocol=protocol,
            username=unquote(parsed.username or ""),
            password=unquote(parsed.password or ""),
            host=parsed.hostname,
            port=port,
        )

    def to_dict(self) -> dict:
        """序列化为 dict（供输出/落盘）。"""
        return {
            "protocol": self.protocol,
            "username": self.username,
            "password": self.password,
            "host": self.host,
            "port": self.port,
            "url": self.url,
        }


@dataclass
class ProxyListResult:
    """displayproxies 接口返回的代理列表（含状态/国家）。"""

    rows: list[tuple] = field(default_factory=list)   # [(ip:port, protocol, status, country)]
    records_total: int = 0
    records_filtered: int = 0
