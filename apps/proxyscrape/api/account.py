"""登录后的账户与代理相关端点。"""

from __future__ import annotations

from apps.proxyscrape.api.base import ApiEndpoint
from shared.core.headers import REFERER_SIGN_UP
from shared.models.account import AccountSummary
from shared.models.credential import ProxyCredential, ProxyListResult
from shared.models.overview import DatacenterSharedService, ServiceOverview


class AccountApi(ApiEndpoint):
    """子账户服务与代理接口（均需 Bearer 鉴权）。"""

    def get_overview(self, *, account_id: str, token: str) -> ServiceOverview:
        """GET /v2/v4/account/{account_id}/services/overview

        返回子账户服务概览：密钥、代理账号密码、额度、流量等。
        """
        self.client.set_token(token)
        data = self.client.request_json(
            "GET",
            f"/v4/account/{account_id}/services/overview",
            referer=REFERER_SIGN_UP,
        )
        status = data.get("status") if isinstance(data, dict) else None
        raw = data.get("data") if isinstance(data, dict) else None
        if status != "valid" or not isinstance(raw, dict):
            raise RuntimeError(f"获取服务概览失败: {data}")

        services_raw = raw.get("services", {})
        services = {}
        for key, svc in services_raw.items():
            if isinstance(svc, dict):
                services[key] = DatacenterSharedService(
                    proxy_amount=svc.get("proxy_amount", 0),
                    proxy_username=svc.get("proxy_username", ""),
                    proxy_password=svc.get("proxy_password", ""),
                    expiration_time=svc.get("expiration_time", 0),
                    proxy_id=svc.get("proxy_id", ""),
                    countries=svc.get("countries", {}),
                    maxips=svc.get("maxips", 0),
                )

        return ServiceOverview(
            account_id=raw.get("id", account_id),
            email=raw.get("email", ""),
            is_trial=bool(raw.get("is_trial", False)),
            key=raw.get("key", ""),
            max_connections=raw.get("max_connections", 0),
            bandwidth=raw.get("bandwidth", 0),
            bandwidth_used=raw.get("bandwidth_used", 0),
            bandwidth_period_end=raw.get("bandwidth_period_end", 0),
            services=services,
            account_type=data.get("account_type", ""),
        )

    def get_accounts_summary(self, *, token: str) -> list[AccountSummary]:
        """GET /v2/v4/account/accounts-summary

        返回所有子账户摘要（类型、有效期、代理数等）。
        """
        self.client.set_token(token)
        data = self.client.request_json(
            "GET",
            "/v4/account/accounts-summary",
            referer=REFERER_SIGN_UP,
        )
        accounts = (
            data.get("data", {}).get("accounts", [])
            if isinstance(data, dict) and isinstance(data.get("data"), dict)
            else []
        )
        result = [
            AccountSummary(
                id=a.get("id", ""),
                type=a.get("type", ""),
                label=a.get("label", ""),
                status=a.get("status", ""),
                days_remaining=a.get("days_remaining", 0),
                expiry=a.get("expiry", 0),
                proxy_amount=a.get("proxy_amount", 0),
                has_auth=bool(a.get("has_auth", False)),
            )
            for a in accounts
            if isinstance(a, dict)
        ]
        self.logger.info("账户摘要: %d 个子账户", len(result))
        return result

    def get_proxy_credentials(
        self,
        *,
        account_id: str,
        token: str,
        protocol: str = "http",
    ) -> list[ProxyCredential]:
        """GET .../datacenter_shared/proxy-list?type=getproxies&protocol=...

        响应为纯文本，每行 ``http://user:pass@ip:port``。
        """
        self.client.set_token(token)
        params = {
            "type": "getproxies",
            "protocol": protocol,
            "format": "credentials",
            "credential_format": "3",
        }
        text = self.client.request_text(
            "GET",
            f"/v4/account/{account_id}/datacenter_shared/proxy-list",
            params=params,
            referer=REFERER_SIGN_UP,
        )
        proxies: list[ProxyCredential] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                proxies.append(ProxyCredential.from_url(line))
            except ValueError:
                self.logger.warning("跳过无法解析的代理行: %s", line[:80])
        self.logger.info("拉取到 %d 条代理凭据", len(proxies))
        return proxies

    def get_proxy_list(
        self,
        *,
        account_id: str,
        token: str,
        start: int = 0,
        length: int = 100,
    ) -> ProxyListResult:
        """GET .../datacenter_shared/proxy-list?type=displayproxies

        返回代理明细（ip:port、协议、状态、国家），含总数。
        """
        self.client.set_token(token)
        params = {
            "format": "json",
            "type": "displayproxies",
            "protocol": "http",
            "start": start,
            "length": length,
        }
        data = self.client.request_json(
            "GET",
            f"/v4/account/{account_id}/datacenter_shared/proxy-list",
            params=params,
            referer=REFERER_SIGN_UP,
        )
        if not isinstance(data, dict):
            raise RuntimeError(f"代理列表响应格式异常: {data}")
        return ProxyListResult(
            rows=[tuple(row) for row in data.get("data", []) if isinstance(row, list)],
            records_total=data.get("recordsTotal", 0),
            records_filtered=data.get("recordsFiltered", 0),
        )
