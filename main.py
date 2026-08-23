"""入口：CLI 解析 + 依赖组装 + 执行注册流程 + 输出结果。

用法示例::

    python main.py --email test@0222999.xyz --password 'Xx123456!@#xyz' \
        --turnstile-token '1.LVfh...' --verify-code 1cf623a317
    python main.py --count 5   # 从邮箱池连续注册 5 个账号

依赖按 config.yaml 组装；--turnstile-token / --verify-code 可覆盖 mock 配置。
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

from utils.logger import get_logger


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
    from core.proxy_pool import ProxyPool

    enabled = bool(_deep_get(cfg, "proxy_pool.enabled", True))
    if not enabled:
        if logger:
            logger.info("代理池已禁用；将为每个客户端使用默认代理配置")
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


def _build_email_pool(cfg: dict, *, config_path: str, logger=None):
    """仅当使用 microsoft / auto / cloud_mail 邮箱服务时返回邮箱池；否则返回 None。

    邮箱池文件路径相对配置文件所在目录展开（同 proxy_pool 的处理方式）。
    auto 模式与微软共用同一个池文件（两种来源混存，source 区分）。
    """
    from core.email_pool import EmailPool

    provider = _deep_get(cfg, "email_verification.provider", "mock")
    if provider not in ("microsoft", "auto", "cloud_mail"):
        return None

    raw_path = str(
        _deep_get(cfg, "email_verification.microsoft.pool_file", "data/email_pool.json")
    ).strip()
    expanded_path = os.path.expandvars(os.path.expanduser(raw_path))
    if not os.path.isabs(expanded_path):
        expanded_path = os.path.join(
            os.path.dirname(os.path.abspath(config_path)), expanded_path
        )
    return EmailPool(
        expanded_path,
        max_failures=int(
            _deep_get(cfg, "email_verification.microsoft.max_failures", 2)
        ),
        logger=logger,
    )


def _build_cloud_client(cfg: dict, *, logger):
    """按 config.email_verification.cloud_mail 构建 Cloud Mail HTTP 客户端。

    凭据缺失时抛 ValueError（由上层给出指引，但不打印密码/token）。
    """
    from core.cloud_mail_http import CloudMailHttpClient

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


def _should_refresh(cfg: dict, section: str, *, pool, source: str) -> bool:
    """判断指定来源是否达到重新拉取条件。

    每个来源各自独立判断：force_refresh / fetch_on_start 且该源为空 /
    未用数低于 min_unused。
    """
    force_refresh = bool(_deep_get(cfg, f"email_verification.{section}.force_refresh", False))
    fetch_on_start = bool(_deep_get(cfg, f"email_verification.{section}.fetch_on_start", True))
    min_unused = int(_deep_get(cfg, f"email_verification.{section}.min_unused", 20))
    return (
        force_refresh
        or (fetch_on_start and not pool.has_source(source))
        or pool.unused_by_source(source) < min_unused
    )


def _claim_cloud_account(cfg, cloud_provider, pool, *, prefix: str, logger) -> str:
    """列表用尽后新建一个 Cloud Mail 邮箱，写入池并取用。

    新建失败换随机名重试 ≤3 次；仍失败抛异常（由上层计入该轮失败）。
    成功返回的邮箱已被标记为 in_progress（本次注册用）。
    """
    domains = sorted(_build_cloud_domains(cfg))
    if not domains:
        raise RuntimeError(
            "Cloud Mail 已启用但 available_domains 为空；请在 config 中配置域名"
        )
    domain = domains[0]
    for attempt in range(1, 4):
        local_part = f"{prefix}{secrets.randbelow(10 ** 6):06d}"
        try:
            acc = cloud_provider.create_account(local_part, domain)
        except Exception as e:
            logger.warning(
                "Cloud Mail 新建邮箱失败（第 %d 次）: %s", attempt, e
            )
            continue
        pool.upsert_accounts([acc], source="cloud_mail")
        pool.save()
        logger.info("Cloud Mail 新建邮箱已入池: %s", acc.email)
        # 取用新建邮箱（标记 in_progress），供本次注册使用
        email, _source = pool.acquire_entry(prefer_sources=("cloud_mail",))
        logger.info("从邮箱池取用新建邮箱: %s", email)
        return email
    raise RuntimeError("Cloud Mail 连续新建邮箱失败（已重试 3 次）")


def _acquire_email(cfg, pool, providers, *, config_path: str, prefix: str, logger) -> str:
    """从邮箱池取一个未用邮箱；必要时先向各邮箱源全量拉取并落盘。

    - 微软邮箱优先，Cloud Mail 备用（来源优先级见 email_pool）；
    - 每个启用来源独立判断是否重新拉取；
    - 微软/Cloud 列表都用尽后，若 Cloud 启用则自动新建邮箱补充。

    ``providers`` 形如 ``{"microsoft": Provider|None, "cloud": Provider|None}``，
    由 main 组装传入，便于测试注入 Fake。
    """
    from core.email_pool import EmailPoolEmptyError

    pool.load()

    cloud_enabled = providers.get("cloud") is not None
    ms_enabled = providers.get("microsoft") is not None

    # 微软来源刷新
    if ms_enabled and _should_refresh(
        cfg, "microsoft", pool=pool, source="microsoft"
    ):
        logger.info("正在从微软邮箱服务全量拉取邮箱账号...")
        accounts = providers["microsoft"].fetch_accounts()
        added = pool.upsert_accounts(accounts, source="microsoft")
        pool.save()
        logger.info(
            "微软邮箱池现有 %d 个（本次新增 %d），未用 %d 个",
            pool.total_count, added, pool.unused_count,
        )

    # Cloud Mail 来源刷新（拉取列表）
    if cloud_enabled and _should_refresh(
        cfg, "cloud_mail", pool=pool, source="cloud_mail"
    ):
        logger.info("正在从 Cloud Mail 全量拉取邮箱账号...")
        accounts = providers["cloud"].fetch_accounts()
        added = pool.upsert_accounts(accounts, source="cloud_mail")
        pool.save()
        logger.info(
            "Cloud Mail 邮箱池现有 %d 个（本次新增 %d），未用 %d 个",
            pool.total_count, added, pool.unused_count,
        )

    # 先取一个（微软优先，Cloud 备用）
    try:
        email, _source = pool.acquire_entry()
        logger.info("从邮箱池取用邮箱: %s", email)
        return email
    except EmailPoolEmptyError:
        pass

    # 池空：Cloud 启用时新建补充（列表用尽兜底）
    if cloud_enabled:
        return _claim_cloud_account(
            cfg,
            providers["cloud"],
            pool,
            prefix=prefix,
            logger=logger,
        )

    # 都没有可用 -> 明确报错，不静默回退随机生成
    raise EmailPoolEmptyError(
        "邮箱池与 Cloud Mail 新建均无可用邮箱，请检查邮箱账号状态"
    )


def _build_turnstile_provider(cfg: dict, cli_token: str, *, proxy_pool=None):
    """按 config.turnstile.provider 构建 Turnstile 提供者。"""
    from providers.turnstile.browser import ManualBrowserTurnstileProvider
    from providers.turnstile.camoufox_provider import (
        ManualCamoufoxTurnstileProvider,
    )
    from providers.turnstile.drission import ManualDrissionTurnstileProvider
    from providers.turnstile.mock import MockTurnstileProvider

    provider = _deep_get(cfg, "turnstile.provider", "mock")
    if cli_token:
        provider = "mock"
    if provider == "browser_manual":
        engine = str(_deep_get(cfg, "turnstile.browser.engine", "drission"))
        if engine == "camoufox":
            return ManualCamoufoxTurnstileProvider(
                sign_up_url=_deep_get(
                    cfg, "turnstile.browser.sign_up_url",
                    "https://dashboard.proxyscrape.com/v2/sign-up",
                ),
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
                sign_up_url=_deep_get(
                    cfg, "turnstile.browser.sign_up_url",
                    "https://dashboard.proxyscrape.com/v2/sign-up",
                ),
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
            sign_up_url=_deep_get(
                cfg, "turnstile.browser.sign_up_url",
                "https://dashboard.proxyscrape.com/v2/sign-up",
            ),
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
    from providers.email_verification.cloud_mail import CloudMailProvider

    client = _build_cloud_client(cfg, logger=None)
    return CloudMailProvider(
        http_client=client,
        poll_interval=float(_deep_get(cfg, "email_verification.poll_interval", 5)),
    )


def _build_microsoft_provider(cfg: dict):
    """按 config.email_verification.microsoft 构建 MicrosoftMailProvider。"""
    from core.mail_http import MailHttpClient
    from providers.email_verification.microsoft import MicrosoftMailProvider

    client = MailHttpClient(
        base_url=_deep_get(
            cfg,
            "email_verification.microsoft.base_url",
            "https://mail.0222999.xyz",
        ),
        api_key=_deep_get(
            cfg, "email_verification.microsoft.api_key", ""
        ),
        timeout=float(_deep_get(cfg, "email_verification.microsoft.timeout", 30)),
        retries=int(_deep_get(cfg, "email_verification.microsoft.retries", 3)),
        backoff=float(_deep_get(cfg, "email_verification.microsoft.backoff", 1.0)),
        impersonate=_deep_get(
            cfg, "email_verification.microsoft.impersonate", "chrome146"
        ),
        proxy=_proxy_of(cfg),
    )
    return MicrosoftMailProvider(
        http_client=client,
        poll_interval=float(_deep_get(cfg, "email_verification.poll_interval", 5)),
        subject_filter=bool(
            _deep_get(cfg, "email_verification.microsoft.subject_filter", True)
        ),
    )


def _build_code_provider(cfg: dict, cli_code: str, *, pool=None):
    """按 config.email_verification.provider 构建验证码提供者。

    - ``microsoft``：只用微软邮箱服务；
    - ``cloud_mail``：只用 Cloud Mail（列表优先，新建兜底）；
    - ``auto``：微软优先、Cloud Mail 备用，按邮箱归属自动路由。
    """
    from providers.email_verification.http import HTTPVerificationCodeProvider
    from providers.email_verification.microsoft import MicrosoftMailProvider
    from providers.email_verification.mock import MockVerificationCodeProvider

    provider = _deep_get(cfg, "email_verification.provider", "mock")
    if cli_code:
        provider = "mock"
    if provider == "http":
        return HTTPVerificationCodeProvider(
            url=_deep_get(cfg, "email_verification.http.url", ""),
            api_key=_deep_get(cfg, "email_verification.http.api_key", ""),
        )
    if provider == "microsoft":
        return _build_microsoft_provider(cfg)
    if provider == "cloud_mail":
        return _build_cloud_provider(cfg)
    if provider == "auto":
        from providers.email_verification.cloud_mail import CloudMailProvider
        from providers.email_verification.multi_source import MultiSourceCodeProvider

        cloud = _build_cloud_provider(cfg)
        try:
            ms = _build_microsoft_provider(cfg)
        except Exception:
            ms = None
        return MultiSourceCodeProvider(
            microsoft=ms,
            cloud=cloud,
            cloud_domains=_build_cloud_domains(cfg),
            pool=pool,
        )
    return MockVerificationCodeProvider(
        manual_code=cli_code or _deep_get(cfg, "email_verification.manual_code", ""),
        code_file=_deep_get(cfg, "email_verification.code_file", ""),
        poll_interval=float(_deep_get(cfg, "email_verification.poll_interval", 5)),
    )


def _build_sub2api_uploader(cfg: dict, *, logger=None):
    """按 config.sub2api 构建 Sub2API 上传器；未启用或配置缺失时返回 None。"""
    from services.sub2api_uploader import Sub2ApiUploader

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
    from services.sub2api_uploader import Sub2ApiUploadError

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
    parser.add_argument("--email", help="注册邮箱（默认按 config 生成或从邮箱池取）")
    parser.add_argument("--password", help="注册密码（默认按 config 生成）")
    parser.add_argument(
        "--count",
        type=int,
        default=None,
        help="注册次数（默认用 main(count=...) 参数；两者都未指定时为 1）",
    )
    parser.add_argument("--turnstile-token", help="手动传入 Turnstile token")
    parser.add_argument("--verify-code", help="手动传入邮箱验证码")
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

    if args.email and count > 1:
        logger.warning("--email 与 --count>1 同时使用：将用同一邮箱注册 %d 次", count)

    from api.account import AccountApi
    from api.auth import AuthApi
    from core.client import ApiClient
    from services.register_flow import RegisterFlow

    proxy_pool = _build_proxy_pool(
        cfg,
        config_path=args.config,
        file_override=args.proxy_file or "",
        logger=logger,
    )
    email_pool = None
    if not args.email:
        email_pool = _build_email_pool(
            cfg, config_path=args.config, logger=logger
        )
    # 验证码 provider：auto 模式需要邮箱池做来源路由
    code_provider = _build_code_provider(cfg, args.verify_code, pool=email_pool)

    # 各邮箱源 provider bundle（供 _acquire_email 拉列表/新建邮箱）
    providers: dict[str, object] = {"microsoft": None, "cloud": None}
    provider_mode = _deep_get(cfg, "email_verification.provider", "mock")
    if email_pool is not None:
        if provider_mode in ("microsoft", "auto"):
            try:
                providers["microsoft"] = _build_microsoft_provider(cfg)
            except Exception as e:
                logger.warning("微软邮箱服务配置不可用，跳过: %s", e)
        if provider_mode in ("cloud_mail", "auto"):
            try:
                providers["cloud"] = _build_cloud_provider(cfg)
            except Exception as e:
                logger.warning("Cloud Mail 配置不可用，跳过: %s", e)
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
        email = args.email or ""
        try:
            client = ApiClient(
                base_url=_deep_get(
                    cfg, "base_url", "https://dashboard.proxyscrape.com/v2"
                ),
                impersonate=_deep_get(cfg, "impersonate", "chrome146"),
                timeout=float(_deep_get(cfg, "timeout", 60)),
                retries=int(_deep_get(cfg, "retries", 3)),
                backoff=float(_deep_get(cfg, "backoff", 1.0)),
                proxy_pool=proxy_pool,
                proxy=_proxy_of(cfg),
                logger=logger,
            )

            # 邮箱来源：--email 优先；否则用邮箱池；否则随机生成
            if not email:
                if email_pool is not None:
                    email = _acquire_email(
                        cfg,
                        email_pool,
                        providers,
                        config_path=args.config,
                        prefix=_deep_get(cfg, "email.prefix", "user"),
                        logger=logger,
                    )
                else:
                    email = _generate_email(cfg)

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
            if email_pool is not None:
                email_pool.mark_used(email, password=password)
                email_pool.save()
                logger.info("邮箱已标记为已使用: %s", email)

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
            if email_pool is not None and email:
                email_pool.mark_failed(email, reason=str(e))
                email_pool.save()
                logger.info("邮箱已标记为失败: %s", email)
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
