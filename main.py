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
import string
import sys
import time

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
            logger.warning("代理池已被显式禁用，网络请求将不会使用代理")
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
    """仅当使用 microsoft 邮箱服务时返回邮箱池；否则返回 None。

    邮箱池文件路径相对配置文件所在目录展开（同 proxy_pool 的处理方式）。
    """
    from core.email_pool import EmailPool

    provider = _deep_get(cfg, "email_verification.provider", "mock")
    if provider != "microsoft":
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


def _acquire_email(cfg, pool, code_provider, *, config_path: str, logger) -> str:
    """从邮箱池取一个未用邮箱；必要时先向邮箱服务全量拉取并落盘。

    触发重新拉取的条件（任一满足）：
    - ``force_refresh``：每次启动强制全量刷新
    - ``fetch_on_start`` 且池文件首次创建（拉取前为空）
    - 未用邮箱数低于 ``min_unused``

    池为空时抛出带指引的明确错误，不静默回退到随机生成。
    """
    from providers.email_verification.microsoft import MicrosoftMailProvider

    pool.load()
    force_refresh = bool(
        _deep_get(cfg, "email_verification.microsoft.force_refresh", False)
    )
    fetch_on_start = bool(
        _deep_get(cfg, "email_verification.microsoft.fetch_on_start", True)
    )
    min_unused = int(
        _deep_get(cfg, "email_verification.microsoft.min_unused", 20)
    )

    should_refresh = force_refresh or (
            fetch_on_start and pool.total_count == 0
    ) or pool.unused_count < min_unused

    if should_refresh:
        if not isinstance(code_provider, MicrosoftMailProvider):
            raise RuntimeError(
                "邮箱池需要刷新，但验证码 provider 不是 MicrosoftMailProvider"
            )
        logger.info("正在从邮箱服务全量拉取邮箱账号...")
        accounts = code_provider.fetch_accounts()
        added = pool.upsert_accounts(accounts)
        pool.save()
        logger.info(
            "邮箱池现有 %d 个（本次新增 %d），未用 %d 个",
            pool.total_count,
            added,
            pool.unused_count,
        )

    email = pool.acquire()
    logger.info("从邮箱池取用邮箱: %s", email)
    return email


def _build_turnstile_provider(cfg: dict, cli_token: str, *, proxy_pool=None):
    """按 config.turnstile.provider 构建 Turnstile 提供者。"""
    from providers.turnstile.browser import ManualBrowserTurnstileProvider
    from providers.turnstile.drission import ManualDrissionTurnstileProvider
    from providers.turnstile.mock import MockTurnstileProvider

    provider = _deep_get(cfg, "turnstile.provider", "mock")
    if cli_token:
        provider = "mock"
    if provider == "browser_manual":
        engine = str(_deep_get(cfg, "turnstile.browser.engine", "drission"))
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
        )
    if provider == "mock":
        return MockTurnstileProvider(
            cli_token or _deep_get(cfg, "turnstile.manual_token", "")
        )
    raise ValueError(
        f"不支持的 Turnstile provider: {provider!r}；"
        "可选值为 browser_manual 或 mock"
    )


def _build_code_provider(cfg: dict, cli_code: str):
    """按 config.email_verification.provider 构建验证码提供者。"""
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
        from core.mail_http import MailHttpClient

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
        )
        return MicrosoftMailProvider(
            http_client=client,
            poll_interval=float(_deep_get(cfg, "email_verification.poll_interval", 5)),
            subject_filter=bool(
                _deep_get(cfg, "email_verification.microsoft.subject_filter", True)
            ),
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


def _write_output(result, output_dir: str) -> str:
    """把代理列表导出为 txt 文件，返回文件路径。

    文件名用邮箱前缀区分（原始名简短），内容每行一条原始格式
    ``http://user:pass@ip:port``（与 ProxyScrape 官方导出一致）。
    """
    os.makedirs(output_dir, exist_ok=True)
    email_prefix = result.registration.user.email.split("@")[0]
    path = os.path.join(output_dir, f"{email_prefix}_proxies_http.txt")
    lines = [p.url for p in result.proxies]
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + ("\n" if lines else ""))
    return path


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
    code_provider = _build_code_provider(cfg, args.verify_code)
    turnstile_provider = _build_turnstile_provider(
        cfg, args.turnstile_token, proxy_pool=proxy_pool
    )

    email_pool = None
    if not args.email:
        email_pool = _build_email_pool(
            cfg, config_path=args.config, logger=logger
        )
    sub2api = _build_sub2api_uploader(cfg, logger=logger)

    successes = 0
    failures = 0
    failed_emails: list[str] = []
    output_dir = _deep_get(cfg, "output.dir", "output")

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
                logger=logger,
            )

            # 邮箱来源：--email 优先；否则用邮箱池；否则随机生成
            if not email:
                if email_pool is not None:
                    email = _acquire_email(
                        cfg,
                        email_pool,
                        code_provider,
                        config_path=args.config,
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
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    # 在这里手动修改注册次数；命令行 --count 可覆盖此值
    count = 3
    sys.exit(main(count=count))
