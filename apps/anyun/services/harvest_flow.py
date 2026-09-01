"""AnyunVPN 单轮拉取流程：注册一台虚拟设备并收齐它名下的节点链接。

一轮 = 一台设备：``deviceLogin`` 拿 token → ``nodeList`` 列节点 →
逐个 ``connect`` 换订阅链接。每台设备拿到的链接凭据互不相同，所以
多轮之间不去重。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime

from apps.anyun.api.anyun import AnyunApiError, AnyunClient

_LOGGER = logging.getLogger(__name__)


@dataclass
class HarvestedNode:
    id: object
    name: str
    region: str
    links: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "region": self.region, "links": list(self.links)}


@dataclass
class DeviceAccount:
    """一台虚拟设备的完整产物；``token`` 全量只写进产物文件，不进日志。"""

    device_uid: str
    token: str
    device_name: str
    os_version: str
    device_type: str
    created_at: str
    nodes: list[HarvestedNode] = field(default_factory=list)

    @property
    def links(self) -> list[str]:
        return [link for node in self.nodes for link in node.links]

    def to_dict(self) -> dict:
        return {
            "created_at": self.created_at,
            "device_uid": self.device_uid,
            "token": self.token,
            "device_name": self.device_name,
            "os_version": self.os_version,
            "device_type": self.device_type,
            "node_count": len(self.nodes),
            "link_count": len(self.links),
            "nodes": [node.to_dict() for node in self.nodes],
        }


class HarvestFlow:
    def __init__(self, client: AnyunClient, *, logger: logging.Logger | None = None) -> None:
        self.client = client
        self.log = logger or _LOGGER

    def run(self) -> DeviceAccount:
        self.client.device_login()
        nodes = self.client.node_list()
        if not nodes:
            raise AnyunApiError("节点列表为空")
        self.log.info("获取到 %d 个节点", len(nodes))

        harvested: list[HarvestedNode] = []
        for node in nodes:
            node_id = node.get("id")
            name = str(node.get("nodeName") or node_id)
            try:
                links = self.client.connect(node_id)
            except AnyunApiError as exc:
                # 单个节点换不到链接不该毁掉整轮，其余节点照常收
                self.log.warning("节点 %s (id=%s) 获取链接失败: %s", name, node_id, exc)
                continue
            if not links:
                self.log.warning("节点 %s (id=%s) 没有返回链接", name, node_id)
                continue
            harvested.append(
                HarvestedNode(id=node_id, name=name, region=str(node.get("region") or ""), links=links)
            )
            self.log.info("节点 %s 获取到 %d 条链接", name, len(links))

        if not harvested:
            raise AnyunApiError(f"{len(nodes)} 个节点全部换不到链接")

        account = DeviceAccount(
            device_uid=self.client.device_uid,
            token=self.client.token,
            device_name=self.client.device_name,
            os_version=self.client.os_version,
            device_type=self.client.device_type,
            created_at=datetime.now().isoformat(timespec="seconds"),
            nodes=harvested,
        )
        self.log.info("本轮收齐 %d 个节点 / %d 条链接", len(harvested), len(account.links))
        return account


__all__ = ["DeviceAccount", "HarvestFlow", "HarvestedNode"]
