"""服务概览相关数据结构（对应 /services/overview）。"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class DatacenterSharedService:
    """datacenter_shared 服务详情。"""

    proxy_amount: int
    proxy_username: str
    proxy_password: str
    expiration_time: int
    proxy_id: str
    countries: dict = field(default_factory=dict)
    maxips: int = 0


@dataclass
class ServiceOverview:
    """子账户服务概览（overview 的 data 字段解析）。"""

    account_id: str
    email: str
    is_trial: bool
    key: str                       # 子账户 API 密钥
    max_connections: int
    bandwidth: int
    bandwidth_used: int
    bandwidth_period_end: int
    services: dict = field(default_factory=dict)   # {service_type: DatacenterSharedService}
    account_type: str = ""

    @property
    def datacenter_shared(self) -> DatacenterSharedService | None:
        """便捷访问 datacenter_shared 服务。"""
        return self.services.get("datacenter_shared")
