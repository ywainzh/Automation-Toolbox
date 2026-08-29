"""入口：CLI 解析 + 依赖组装 + 执行注册流程 + 输出结果。

用法示例::

    python main.py --password 'Xx123456!@#xyz' --turnstile-token '1.LVfh...'
    python main.py --count 5   # 每轮通过 Cloud Mail 新建邮箱

依赖按 config.yaml 组装；邮箱统一由 Cloud Mail 新建并取码。
"""

from __future__ import annotations

import argparse
import os
import secrets
import shutil
import string
import sys
import time
from datetime import date, datetime, timedelta

import yaml

from shared.core.proxy import safe_proxy_label
from shared.utils.logger import get_logger

PROXYSCRAPE_API_BASE_URL = "https://dashboard.proxyscrape.com/v2"
PROXYSCRAPE_SIGN_UP_URL = "https://dashboard.proxyscrape.com/v2/sign-up"


def _load_config(path: str) -> dict:
    """读取 YAML 配置。"""
    if not os.path.isfile(path):
        raise FileNotFoundError(
            f"配置文件不存在: {path}（可复制 config.example.yaml）"
        )
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _deep_get(cfg: dict, key: str, default=None):
    """按 a.b.c 路径取值。"""
    cur = cfg
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def _proxy_of(cfg: dict) -> str:
    """读取顶层默认代理配置（如 http://127.0.0.1:7897）。

    节点池(proxy_pool)存在时由 ApiClient 优先于该值；本函数只负责把
    配置里显式指定的默认本地代理传给各 HTTP 客户端与 Turnstile 浏览器。
    """
    return str(_deep_get(cfg, "proxy", "") or "").strip()


def _now() -> datetime:
    """本地当前时间（输出按本地日期归档）。"""
    return datetime.now()


# 一天的时长（用 timedelta 便于按天做保留期比较）
_DAY = timedelta(days=1)


def _rmtree(path: str) -> None:
    """删除目录树（内部辅助，便于测试替换）。"""
    shutil.rmtree(path)


def _generate_email(cfg: dict) -> str:
    """按配置生成邮箱: {prefix}{随机数}@{domain}。"""
    prefix = _deep_get(cfg, "email.prefix", "user")
    domain = _deep_get(cfg, "email.domain", "")
    if not domain:
        raise ValueError("config.email.domain 不能为空")
    return f"{prefix}{secrets.randbelow(10 ** 6):06d}@{domain}"


def _generate_password(cfg: dict) -> str:
    """生成满足复杂度要求的随机密码。"""
    min_len = int(_deep_get(cfg, "password.min_length", 16))
    include_special = bool(_deep_get(cfg, "password.include_special", True))

    lower = string.ascii_lowercase
    upper = string.ascii_uppercase
    digits = string.digits
    special = "!@#$%^&*?" if include_special else ""
    pool = lower + upper + digits + special
    if not pool:
        raise ValueError("密码字符池为空")

    # 保证每种字符至少一个
    chars = [secrets.choice(c) for c in (lower, upper, digits)]
    if special:
        chars.append(secrets.choice(special))
    chars += [secrets.choice(pool) for _ in range(max(min_len - len(chars), 0))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def _build_proxy_pool(
        cfg: dict,
        *,
        config_path: str,
        file_override: str = "",
        logger=None,
):
    """按配置创建代理池；相对路径以配置文件所在目录为基准。"""
    from shared.core.proxy_pool import ProxyPool

    # 缺省关闭：配置里没写 proxy_pool 时不该自作主张启用，否则会绕过运行参数
    # 里的「启用代理」开关（池一旦启用就逐请求覆盖 session 级代理）。
    enabled = bool(_deep_get(cfg, "proxy_pool.enabled", False))
    if not enabled:
        if logger:
            # 「代理池」是轮换池，跟设置页的固定代理是两回事。只说池关了会让人
            # 误以为代理没生效，所以这里必须把实际在用的那个代理一起报出来。
            fixed = _proxy_of(cfg)
            logger.info(
                "代理池未启用；%s",
                f"全程使用设置页配置的固定代理 {safe_proxy_label(fixed)}"
                if fixed
                else "且未配置固定代理，将本机直连",
            )
        return None

    raw_path = str(file_override or _deep_get(cfg, "proxy_pool.file", "")).strip()
    if not raw_path:
        raise ValueError(
            "config.proxy_pool.file 不能为空；请填写 ProxyScrape 代理文件路径"
        )
    expanded_path = os.path.expandvars(os.path.expanduser(raw_path))
    if not os.path.isabs(expanded_path):
        expanded_path = os.path.join(
            os.path.dirname(os.path.abspath(config_path)), expanded_path
        )

    return ProxyPool(
        expanded_path,
        validity_days=float(_deep_get(cfg, "proxy_pool.validity_days", 7)),
        created_at=_deep_get(cfg, "proxy_pool.created_at", None),
        expires_at=_deep_get(cfg, "proxy_pool.expires_at", None),
        max_failures=int(_deep_get(cfg, "proxy_pool.max_failures", 2)),
        cooldown_seconds=float(
            _deep_get(cfg, "proxy_pool.cooldown_seconds", 60)
        ),
        logger=logger,
    )


def _build_cloud_client(cfg: dict, *, logger):
    """按 config.email_verification.cloud_mail 构建 Cloud Mail HTTP 客户端。

    凭据缺失时抛 ValueError（由上层给出指引，但不打印密码/token）。
    """
    from shared.core.cloud_mail_http import CloudMailHttpClient

    return CloudMailHttpClient(
        base_url=_deep_get(
            cfg, "email_verification.cloud_mail.api_base_url", ""
        ),
        admin_email=_deep_get(
            cfg, "email_verification.cloud_mail.admin_email", ""
        ),
        admin_password=_deep_get(
            cfg, "email_verification.cloud_mail.admin_password", ""
        ),
        timeout=float(
            _deep_get(cfg, "email_verification.cloud_mail.timeout", 30)
        ),
        retries=int(
            _deep_get(cfg, "email_verification.cloud_mail.retries", 3)
        ),
        backoff=float(
            _deep_get(cfg, "email_verification.cloud_mail.backoff", 1.0)
        ),
        impersonate=_deep_get(
            cfg, "email_verification.cloud_mail.impersonate", "chrome146"
        ),
        login_cooldown=float(
            _deep_get(cfg, "email_verification.cloud_mail.login_cooldown", 5.0)
        ),
        proxy=_proxy_of(cfg),
        logger=logger,
    )


def _build_cloud_domains(cfg: dict) -> set[str]:
    """读取可用域名列表（小写去重），用于邮箱归属路由兜底。"""
    domains = _deep_get(
        cfg, "email_verification.cloud_mail.available_domains", []
    ) or []
    return {str(d).strip().lower() for d in domains if str(d).strip()}


def _create_cloud_email(cfg: dict, cloud_provider, *, prefix: str, logger) -> str:
    """通过设置页配置的 Cloud Mail 为本轮注册创建一个新邮箱。"""
    domains = sorted(_build_cloud_domains(cfg))
    if not domains:
        raise RuntimeError("Cloud Mail 可用域名未配置")
    for attempt in range(1, 4):
        local_part = f"{prefix}{secrets.randbelow(10 ** 6):06d}"
        try:
            account = cloud_provider.create_account(local_part, domains[0])
            logger.info("Cloud Mail 已新建本轮邮箱: %s", account.email)
            return account.email
        except Exception as exc:
            logger.warning("Cloud Mail 新建邮箱失败（第 %d/3 次）: %s", attempt, exc)
    raise RuntimeError("Cloud Mail 连续新建邮箱失败（已重试 3 次）")


def _build_turnstile_provider(cfg: dict, cli_token: str, *, proxy_pool=None):
    """按 config.turnstile.provider 构建 Turnstile 提供者。"""
    from apps.proxyscrape.providers.turnstile.browser import ManualBrowserTurnstileProvider
    from apps.proxyscrape.providers.turnstile.camoufox_provider import (
        ManualCamoufoxTurnstileProvider,
    )
    from apps.proxyscrape.providers.turnstile.drission import ManualDrissionTurnstileProvider
    from apps.proxyscrape.providers.turnstile.mock import MockTurnstileProvider

    provider = _deep_get(cfg, "turnstile.provider", "mock")
    if cli_token:
        provider = "mock"
    if provider == "browser_manual":
        engine = str(_deep_get(cfg, "turnstile.browser.engine", "drission"))
        if engine == "camoufox":
            return ManualCamoufoxTurnstileProvider(
                sign_up_url=PROXYSCRAPE_SIGN_UP_URL,
                timeout=float(_deep_get(cfg, "turnstile.browser.timeout", 120)),
                window_size=_deep_get(
                    cfg, "turnstile.browser.window_size", "1280,900"
                ),
                headless=bool(
                    _deep_get(cfg, "turnstile.browser.headless", False)
                ),
                block_nonessential=bool(
                    _deep_get(cfg, "turnstile.browser.block_nonessential", True)
                ),
                auto_click=bool(
                    _deep_get(cfg, "turnstile.browser.auto_click", True)
                ),
                click_interval=float(
                    _deep_get(cfg, "turnstile.browser.click_interval", 2.0)
                ),
                proxy_attempts=int(
                    _deep_get(cfg, "turnstile.browser.proxy_attempts", 3)
                ),
                proxy_pool=proxy_pool,
                proxy=_proxy_of(cfg),
            )
        if engine == "drission":
            return ManualDrissionTurnstileProvider(
                sign_up_url=PROXYSCRAPE_SIGN_UP_URL,
                timeout=float(_deep_get(cfg, "turnstile.browser.timeout", 120)),
                window_size=_deep_get(
                    cfg, "turnstile.browser.window_size", "1280,900"
                ),
                browser_path=_deep_get(
                    cfg,
                    "turnstile.browser.executable_path",
                    "C:/Program Files/Google/Chrome/Application/chrome.exe",
                ),
                minimum_browser_major=int(
                    _deep_get(cfg, "turnstile.browser.minimum_browser_major", 150)
                ),
                block_nonessential=bool(
                    _deep_get(cfg, "turnstile.browser.block_nonessential", True)
                ),
                auto_click=bool(
                    _deep_get(cfg, "turnstile.browser.auto_click", True)
                ),
                click_interval=float(
                    _deep_get(cfg, "turnstile.browser.click_interval", 2.0)
                ),
                proxy_attempts=int(
                    _deep_get(cfg, "turnstile.browser.proxy_attempts", 3)
                ),
                proxy_pool=proxy_pool,
                proxy=_proxy_of(cfg),
            )
        return ManualBrowserTurnstileProvider(
            sign_up_url=PROXYSCRAPE_SIGN_UP_URL,
            headless=bool(_deep_get(cfg, "turnstile.browser.headless", False)),
            timeout=float(_deep_get(cfg, "turnstile.browser.timeout", 120)),
            window_size=_deep_get(cfg, "turnstile.browser.window_size", "1280,900"),
            user_data_dir=_deep_get(cfg, "turnstile.browser.user_data_dir", ""),
            executable_path=_deep_get(
                cfg, "turnstile.browser.executable_path", ""
            ),
            block_nonessential=bool(
                _deep_get(cfg, "turnstile.browser.block_nonessential", True)
            ),
            proxy_attempts=int(
                _deep_get(cfg, "turnstile.browser.proxy_attempts", 3)
            ),
            proxy_pool=proxy_pool,
            proxy=_proxy_of(cfg),
        )
    if provider == "mock":
        return MockTurnstileProvider(
            cli_token or _deep_get(cfg, "turnstile.manual_token", "")
        )
    raise ValueError(
        f"不支持的 Turnstile provider: {provider!r}；"
        "可选值为 browser_manual 或 mock"
    )


def _build_cloud_provider(cfg: dict):
    """按 config.email_verification.cloud_mail 构建 CloudMailProvider。

    构造失败（凭据缺失/域名空）抛 ValueError，由上层给出指引。
    """
    from shared.providers.email_verification.cloud_mail import CloudMailProvider

    client = _build_cloud_client(cfg, logger=None)
    return CloudMailProvider(
        http_client=client,
        poll_interval=float(_deep_get(cfg, "email_verification.poll_interval", 5)),
        task_label="ProxyScrape",
    )


def _build_sub2api_uploader(cfg: dict, *, logger=None):
    """按 config.sub2api 构建 Sub2API 上传器；未启用或配置缺失时返回 None。"""
    from shared.services.sub2api_uploader import Sub2ApiUploader

    enabled = bool(_deep_get(cfg, "sub2api.enabled", False))
    if not enabled:
        return None
    base_url = str(_deep_get(cfg, "sub2api.base_url", "")).strip()
    api_key = str(_deep_get(cfg, "sub2api.api_key", "")).strip()
    if not base_url or not api_key:
        logger.warning("sub2api 已启用但 base_url/api_key 未配置，跳过节点上传")
        return None
    return Sub2ApiUploader(
        base_url=base_url,
        api_key=api_key,
        timeout=float(_deep_get(cfg, "sub2api.timeout", 60)),
        poll_interval=float(_deep_get(cfg, "sub2api.poll_interval", 5)),
        proxy=_proxy_of(cfg),
        logger=logger,
    )


def _upload_and_wait(uploader, file_path: str, email: str, cfg: dict, *, logger) -> dict:
    """上传节点文件到 Sub2API 并轮询导入任务直至结束。

    来源名称含账号标识（邮箱前缀）和时间戳，便于追踪；日志只记录
    任务 ID、来源名称和汇总数量，不含密钥或代理账号密码。
    """
    from shared.services.sub2api_uploader import Sub2ApiUploadError

    source_name = f"{email.split('@')[0]}-{int(time.time())}"
    expires = int(_deep_get(cfg, "sub2api.expires_in_days", 7) or 7)
    poll_timeout = float(_deep_get(cfg, "sub2api.poll_timeout", 900) or 0)

    logger.info("===== 上传节点文件到 Sub2API 开始 =====")
    job = uploader.upload_proxy_file(
        file_path,
        source_name=source_name,
        expires_in_days=expires or None,
    )
    try:
        result = uploader.wait_import_job(
            job.get("id"), timeout=poll_timeout or None
        )
    except Sub2ApiUploadError:
        raise
    except Exception as e:
        raise Sub2ApiUploadError(f"等待导入任务异常: {e}") from e
    logger.info("===== 节点上传/导入流程完成 =====")
    return result


def _write_output(result, output_base: str, *, now=None) -> str:
    """把代理列表导出为 txt 文件，返回文件路径。

    按当天日期落在 ``<output_base>/<MMDD>`` 子目录（如 8/15 -> ``0815``），
    便于按天归档；返回的路径供 Sub2API 上传使用。

    文件名用邮箱前缀区分（原始名简短），内容每行一条原始格式
    ``http://user:pass@ip:port``（与 ProxyScrape 官方导出一致）。
    """
    day = (_now() if now is None else now).strftime("%m%d")
    output_dir = os.path.join(output_base, day)
    os.makedirs(output_dir, exist_ok=True)
    email_prefix = result.registration.user.email.split("@")[0]
    path = os.path.join(output_dir, f"{email_prefix}_proxies_http.txt")
    lines = [p.url for p in result.proxies]
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + ("\n" if lines else ""))
    return path


def _prune_old_output_dirs(output_base: str, retention_days: int, *, now=None, logger=None) -> int:
    """删除 output_base 下超过保留天数的日期子目录，返回删除数。

    - 只识别 ``MMDD``（4 位数字）命名的目录，其余目录不动；
    - 无年份只按天：``MMDD`` 取「今年/去年中离今天最近的日期」，
      跨年（12 月 → 1 月）时能正确回落到去年；
    - 判断粒度到天：今天是 8/15、保留 7 天，则 ``0808`` 及更早删除；
    - ``retention_days`` <= 0 表示不清理（保留全部）。
    """
    if retention_days <= 0 or not os.path.isdir(output_base):
        return 0
    today = _now() if now is None else now
    if hasattr(today, "date"):
        cutoff = today.date() - _DAY * retention_days
    else:  # 已经传了 date
        cutoff = today - _DAY * retention_days
    removed = 0
    try:
        names = sorted(os.listdir(output_base))
    except OSError:
        return 0
    for name in names:
        if len(name) != 4 or not name.isdigit():
            continue
        folder_date = _parse_mmdd(name, today)
        if folder_date is None or folder_date >= cutoff:
            continue
        path = os.path.join(output_base, name)
        if not os.path.isdir(path):
            continue
        try:
            _rmtree(path)
            removed += 1
            (logger or get_logger(__name__)).info(
                "清理超期输出目录 %s（%s 早于 %d 天）", path, name, retention_days
            )
        except OSError as e:
            (logger or get_logger(__name__)).warning(
                "清理输出目录失败 %s: %s", path, e
            )
    return removed


def _parse_mmdd(name: str, today) -> object | None:
    """把 MMDD 解析为 date；出现跨年时正确回落到实际年份。

    - 今年的日期在今天或更早 -> 就是今年（最近 7 天内的目录会命中）；
    - 今年的日期在今天 *之后*（未来）-> 只可能是去年的同月同日
      （如 1 月初看到 `1231` 属于去年 12 月 31 日，8 月看到 `1225` 属于
      去年 12 月 25 日）。
    """
    try:
        month, day = int(name[:2]), int(name[2:])
        today_date = today.date() if isinstance(today, datetime) else today
        this_year = today_date.year
        this_year_date = date(this_year, month, day)
    except ValueError:
        return None
    if this_year_date > today_date:
        try:
            return date(this_year - 1, month, day)
        except ValueError:
            return None
    return this_year_date


def _print_summary(result) -> None:
    """控制台打印注册产物摘要。"""
    dc = result.overview.datacenter_shared
    lines = [
        "===== 注册成功 =====",
        f"邮箱        : {result.registration.user.email}",
        f"用户 ID     : {result.registration.user.id}",
        f"子账户 ID   : {result.account_id}",
        f"账户密钥    : {result.overview.key}",
        f"试用状态    : {'试用' if result.overview.is_trial else '正式'}",
        f"代理账号    : {dc.proxy_username if dc else ''}",
        f"代理密码    : {dc.proxy_password if dc else ''}",
        f"代理数量    : {dc.proxy_amount if dc else 0}",
        f"最大连接    : {result.overview.max_connections}",
        f"带宽额度    : {result.overview.bandwidth} bytes",
        f"代理列表    : {len(result.proxies)} 条",
        "",
        "===== 代理样例 =====",
    ]
    for p in result.proxies[:5]:
        lines.append(f"  {p.url}")
    if len(result.proxies) > 5:
        lines.append(f"  ... 共 {len(result.proxies)} 条")
    print("\n".join(lines))


def main(
        argv: list[str] | None = None,
        *,
        count: int | None = None,
) -> int:
    """运行注册流程。

    :param count: 注册次数；未指定时读命令行 --count（默认 1）。
        调用方（如文件末尾的 ``if __name__ == "__main__"`` 处）可直接传
        该参数，便于不改命令行即可调整次数。
    """
    parser = argparse.ArgumentParser(description="ProxyScrape 自动注册")
    parser.add_argument("--config", default="config.yaml", help="配置文件路径")
    parser.add_argument("--password", help="注册密码（默认按 config 生成）")
    parser.add_argument(
        "--count",
        type=int,
        default=None,
        help="注册次数（默认用 main(count=...) 参数；两者都未指定时为 1）",
    )
    parser.add_argument("--turnstile-token", help="手动传入 Turnstile token")
    parser.add_argument(
        "--proxy-file",
        help="代理文件路径（覆盖 config.proxy_pool.file）",
    )
    args = parser.parse_args(argv)

    # 优先级：命令行 --count > main(count=...) 参数 > 1
    run_count = args.count if args.count is not None else count
    count = max(1, int(run_count if run_count is not None else 1))

    logger = get_logger("main")
    cfg = _load_config(args.config)


    # 每次注册的密码：--password 指定则 N 轮共用；否则每轮单独生成
    fixed_password = args.password or ""
    if not fixed_password:
        logger.info("每轮自动生成密码（可用 --password 指定）")

    from apps.proxyscrape.api.account import AccountApi
    from apps.proxyscrape.api.auth import AuthApi
    from shared.core.client import ApiClient
    from apps.proxyscrape.services.register_flow import RegisterFlow

    proxy_pool = _build_proxy_pool(
        cfg,
        config_path=args.config,
        file_override=args.proxy_file or "",
        logger=logger,
    )
    cloud_provider = _build_cloud_provider(cfg)
    code_provider = cloud_provider
    turnstile_provider = _build_turnstile_provider(
        cfg, args.turnstile_token, proxy_pool=proxy_pool
    )

    sub2api = _build_sub2api_uploader(cfg, logger=logger)

    successes = 0
    failures = 0
    failed_emails: list[str] = []
    output_dir = _deep_get(cfg, "output.dir", "output")
    output_retention_days = int(
        _deep_get(cfg, "output.retention_days", 7)
    )

    for i in range(1, count + 1):
        logger.info("===== 第 %d/%d 次注册开始 =====", i, count)
        client = None
        email = ""
        try:
            client = ApiClient(
                base_url=PROXYSCRAPE_API_BASE_URL,
                impersonate=_deep_get(cfg, "impersonate", "chrome146"),
                timeout=float(_deep_get(cfg, "timeout", 60)),
                retries=int(_deep_get(cfg, "retries", 3)),
                backoff=float(_deep_get(cfg, "backoff", 1.0)),
                proxy_pool=proxy_pool,
                proxy=_proxy_of(cfg),
                logger=logger,
            )

            email = _create_cloud_email(
                cfg,
                cloud_provider,
                prefix=_deep_get(cfg, "email.prefix", "user"),
                logger=logger,
            )

            password = fixed_password or _generate_password(cfg)
            flow = RegisterFlow(
                client=client,
                auth=AuthApi(client),
                account=AccountApi(client),
                turnstile=turnstile_provider,
                code_provider=code_provider,
                reset_code_if_needed=bool(
                    _deep_get(cfg, "flow.reset_code_if_needed", True)
                ),
                code_timeout=float(
                    _deep_get(cfg, "email_verification.timeout", 120)
                ),
                logger=logger,
            )
            result = flow.run(email=email, password=password)
            successes += 1
            _print_summary(result)
            path = ""
            if output_dir:
                path = _write_output(result, output_dir)
                logger.info("结果已保存: %s", path)

            # 节点文件上传 Sub2API 并等待导入任务结束（独立流程，失败不影响注册成功）
            if sub2api is not None and path:
                try:
                    _upload_and_wait(
                        sub2api,
                        path,
                        email,
                        cfg,
                        logger=logger,
                    )
                except Exception as e:
                    logger.warning("节点上传/导入流程失败（注册已成功）: %s", e)
        except Exception as e:
            failures += 1
            failed_emails.append(email)
            logger.error("第 %d/%d 次注册失败: %s", i, count, e)
        finally:
            if client is not None:
                client.close()

        # 注册一个后随机等待 5-20s，避免过快连续注册被风控
        if i < count:
            delay = secrets.randbelow(16) + 5
            logger.info("===== 随机等待 %ds 后进行第 %d/%d 次注册 =====", delay, i + 1, count)
            time.sleep(delay)

    if sub2api is not None:
        sub2api.close()
    cloud_http = getattr(cloud_provider, "http_client", None)
    if cloud_http is not None:
        cloud_http.close()

    logger.info(
        "===== 全部完成：成功 %d，失败 %d（共 %d 次）=====",
        successes,
        failures,
        count,
    )
    if failed_emails:
        logger.info("失败邮箱: %s", ", ".join(failed_emails))

    # 收尾：清理超过保留天数的日期输出目录，只保留最近 N 天账户信息
    if output_dir:
        removed = _prune_old_output_dirs(
            output_dir, output_retention_days, logger=logger
        )
        if removed:
            logger.info("已清理 %d 个超过 %d 天的输出目录", removed, output_retention_days)

    return 0 if failures == 0 else 1


if __name__ == "__main__":
    # 在这里手动修改注册次数；命令行 --count 可覆盖此值
    count = 1
    sys.exit(main(count=count))

