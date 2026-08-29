"""Grok 自动注册入口。

用法::

    .\\venv\\Scripts\\python.exe run_grok.py --count 3

流程：Cloud Mail 新建邮箱 → 浏览器走完 accounts.x.ai 注册页 → Cloud Mail 收码
→ 过 Turnstile → 抓 ``sso`` cookie 落盘。

串行执行：整条流程由一个 Camoufox 实例驱动，并发跑会共享同一出口 IP，反而更
容易触发风控。
"""

from __future__ import annotations

import argparse
import json
import os
import random
from datetime import datetime

import yaml

from apps.grok.utils.profile import generate_email_local_part, generate_password
from shared.utils.logger import get_logger

logger = get_logger("grok")


def _load_config(path: str) -> dict:
    if not os.path.isfile(path):
        raise FileNotFoundError(f"配置文件不存在: {path}（可复制 config.example.yaml）")
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _deep_get(cfg: dict, key: str, default=None):
    cur = cfg
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def _build_cloud_provider(cfg: dict, *, proxy: str = "", logger=None):
    """构建本轮注册使用的 Cloud Mail provider。"""
    from apps.grok.providers.email_code import extract_grok_verification_code
    from shared.core.cloud_mail_http import CloudMailHttpClient
    from shared.providers.email_verification.cloud_mail import CloudMailProvider

    cm = lambda key, default: _deep_get(cfg, f"email_verification.cloud_mail.{key}", default)
    client = CloudMailHttpClient(
        base_url=str(cm("api_base_url", "")),
        admin_email=str(cm("admin_email", "")),
        admin_password=str(cm("admin_password", "")),
        timeout=float(cm("timeout", 30)),
        retries=int(cm("retries", 3)),
        backoff=float(cm("backoff", 1.0)),
        impersonate=str(cm("impersonate", "chrome146")),
        login_cooldown=float(cm("login_cooldown", 5.0)),
        proxy=proxy,
        logger=logger,
    )
    return CloudMailProvider(
        http_client=client,
        poll_interval=float(_deep_get(cfg, "email_verification.poll_interval", 5)),
        task_label="Grok",
        code_extractor=extract_grok_verification_code,
        logger=logger,
    )


def _create_cloud_email(*, cloud_provider, available_domains: list[str], logger) -> str:
    """通过设置页配置的 Cloud Mail 为本轮注册创建一个新邮箱。"""
    if cloud_provider is None or not available_domains:
        raise RuntimeError("Cloud Mail 可用域名未配置")
    for attempt in range(1, 4):
        try:
            account = cloud_provider.create_account(
                generate_email_local_part(), random.choice(available_domains)
            )
            logger.info("Cloud Mail 已新建本轮邮箱: %s", account.email)
            return account.email
        except Exception as exc:
            logger.warning("Cloud Mail 新建邮箱失败（第 %d/3 次）: %s", attempt, exc)
    raise RuntimeError("Cloud Mail 连续新建邮箱失败（已重试 3 次）")


def _build_flow(cfg: dict, *, provider, proxy: str, task_logger):
    from apps.grok.providers.signup_browser import SIGNUP_URL, GrokSignUpBrowser
    from apps.grok.services.register_flow import RegisterFlow

    browser = GrokSignUpBrowser(
        signup_url=str(_deep_get(cfg, "browser.signup_url", SIGNUP_URL)),
        headless=bool(_deep_get(cfg, "browser.headless", False)),
        window_size=str(_deep_get(cfg, "browser.window_size", "1280,900")),
        proxy=proxy,
        step_timeout=float(_deep_get(cfg, "browser.step_timeout", 60)),
        profile_timeout=float(_deep_get(cfg, "browser.profile_timeout", 45)),
        sso_timeout=float(_deep_get(cfg, "browser.sso_timeout", 45)),
        logger=task_logger,
    )
    return RegisterFlow(
        browser=browser,
        code_provider=provider,
        code_timeout=float(_deep_get(cfg, "email_verification.timeout", 120)),
        resend_after=float(_deep_get(cfg, "email_verification.resend_after", 60)),
        logger=task_logger,
    )


def _save_account(account, output_dir: str) -> None:
    os.makedirs(output_dir, exist_ok=True)
    out_dir = os.path.join(output_dir, datetime.now().strftime("%m%d"))
    os.makedirs(out_dir, exist_ok=True)
    line = json.dumps(account.to_dict(), ensure_ascii=False)
    with open(os.path.join(out_dir, "accounts.jsonl"), "a", encoding="utf-8") as f:
        f.write(line + "\n")
    with open(os.path.join(out_dir, "accounts.txt"), "a", encoding="utf-8") as f:
        f.write(account.to_line() + "\n")
    logger.info("结果已写入 %s", out_dir)


def _exchange_token(account, cfg: dict, *, proxy: str, task_logger) -> None:
    """用 sso 换 OAuth token 并回写进 account。

    换不到只记录警告：注册本身已经成功，sso 会照常落盘，后续可手工补换。
    """
    if not bool(_deep_get(cfg, "sub2api_account.enabled", False)):
        return
    from apps.grok.services.xai_oauth import XaiOAuthError, sso_to_token

    try:
        token = sso_to_token(account.sso, proxy=proxy, logger=task_logger)
    except XaiOAuthError as exc:
        task_logger.warning("sso 换取 OAuth token 失败 %s: %s", account.email, exc)
        return
    account.access_token = str(token.get("access_token") or "")
    account.refresh_token = str(token.get("refresh_token") or "")
    account.id_token = str(token.get("id_token") or "")
    try:
        account.expires_in = int(token.get("expires_in") or 0)
    except (TypeError, ValueError):
        account.expires_in = 0


def _import_to_sub2api(account, cfg: dict, *, proxy: str) -> None:
    """把换到的 OAuth token 导入 sub2api 的 Grok 分组。

    与 bitdeer 走的接口不同：这里是整包「导入数据」而非逐个创建账号。
    任一步失败只记录警告，不影响注册结果（账号已注册成功并落盘）。
    """
    if not bool(_deep_get(cfg, "sub2api_account.enabled", False)):
        return
    if not account.access_token:
        logger.warning("sub2api 导入跳过 %s: 未换到 access_token", account.email)
        return
    base_url = str(_deep_get(cfg, "sub2api.base_url", "") or "")
    api_key = str(_deep_get(cfg, "sub2api.api_key", "") or "")
    if not base_url or not api_key:
        logger.warning("sub2api 导入跳过: sub2api.base_url/api_key 未配置")
        return

    from apps.grok.services.sub2api_importer import Sub2ApiGrokImporter

    prefix = str(_deep_get(cfg, "sub2api_account.account_name_prefix", "") or "")
    importer = None
    try:
        importer = Sub2ApiGrokImporter(
            base_url=base_url,
            api_key=api_key,
            group_name=str(_deep_get(cfg, "sub2api_account.group_name", "Grok")),
            concurrency=int(_deep_get(cfg, "sub2api_account.concurrency", 10)),
            timeout=float(_deep_get(cfg, "sub2api.timeout", 60)),
            proxy=proxy,
        )
        importer.import_account(
            account.token_payload(),
            name=f"{prefix}{account.email}",
            email=account.email,
        )
    except Exception as exc:
        logger.warning("sub2api 账号导入失败 %s: %s", account.email, exc)
    finally:
        if importer is not None:
            importer.close()


def _run_one_registration(index: int, *, args, cfg: dict, available_domains: list[str]) -> bool:
    """执行单次完整注册；网络/浏览器组件都在本次调用内独立创建与释放。"""
    task_logger = get_logger(f"task_{index}")
    proxy = str(_deep_get(cfg, "proxy", "") or "").strip()
    provider = None
    email = ""
    try:
        provider = _build_cloud_provider(cfg, proxy=proxy, logger=task_logger)
        email = _create_cloud_email(
            cloud_provider=provider,
            available_domains=available_domains,
            logger=task_logger,
        )
        password = args.password or generate_password(
            min_length=int(_deep_get(cfg, "password.min_length", 16)),
            include_special=bool(_deep_get(cfg, "password.include_special", True)),
        )
        logger.info("---- 任务 %d: %s ----", index, email)
        flow = _build_flow(cfg, provider=provider, proxy=proxy, task_logger=task_logger)
        account = flow.run(email=email, password=password)
        # 先换 token 再落盘：导入失败时 accounts.jsonl 里已有完整 token 可手工补导
        _exchange_token(account, cfg, proxy=proxy, task_logger=task_logger)
        _save_account(account, str(_deep_get(cfg, "output.dir", "output")))
        _import_to_sub2api(account, cfg, proxy=proxy)
        return True
    except Exception as exc:
        logger.error("任务 %d 注册失败 %s: %s", index, email or "<未创建邮箱>", exc)
        return False
    finally:
        # flow.run 的 with 块负责浏览器生命周期；这里只关本次的邮箱 HTTP Session。
        http_client = getattr(provider, "http_client", None)
        if http_client is not None:
            try:
                http_client.close()
            except Exception as exc:
                task_logger.warning("关闭邮箱客户端失败: %s", exc)


def main(argv: list[str] | None = None, *, count: int = 1) -> int:
    parser = argparse.ArgumentParser(description="Grok 自动注册")
    parser.add_argument("--count", type=int, default=count, help="连续注册数量")
    parser.add_argument("--password", type=str, default="", help="指定密码")
    parser.add_argument("--config", type=str, default="config.yaml")
    args = parser.parse_args(argv)
    if args.count <= 0:
        parser.error("运行次数必须大于 0")

    cfg = _load_config(os.path.abspath(args.config))
    available_domains = list(
        _deep_get(cfg, "email_verification.cloud_mail.available_domains", []) or []
    )
    if not available_domains:
        logger.error("email_verification.cloud_mail.available_domains 未配置，无法创建邮箱")
        return 1

    logger.info("计划注册 %d 个账号（串行）", args.count)
    results = [
        _run_one_registration(
            index, args=args, cfg=cfg, available_domains=available_domains
        )
        for index in range(1, args.count + 1)
    ]
    ok = sum(results)
    fail = len(results) - ok
    logger.info("==== 完成: 成功 %d, 失败 %d ====", ok, fail)
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
