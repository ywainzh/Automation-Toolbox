"""Bitdeer 自动注册入口。

用法::

    .\\venv\\Scripts\\python.exe main.py --count 3

流程：Cloud Mail 新建邮箱 → 浏览器发码 → Cloud Mail 收码 → API 注册。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import secrets
import string
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import yaml

from shared.core.proxy import proxy_has_session_slot, render_proxy_session
from shared.utils.logger import get_logger
from shared.utils.progress import RunProgress

logger = get_logger("main")
_ACCOUNT_WRITE_LOCK = threading.Lock()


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


def _validate_solver_runtime(cfg: dict) -> None:
    """Fail before opening a browser when captcha dependencies are incomplete."""
    if importlib.util.find_spec("ddddocr") is None:
        raise ValueError(
            "缺少 Bitdeer 验证码依赖 ddddocr，请重新安装 requirements.txt"
        )
    required = {
        "llm.api_base": "LLM Base URL",
        "llm.api_key": "LLM API Key",
        "llm.model": "LLM 模型",
    }
    missing = []
    for path, label in required.items():
        value = _deep_get(cfg, path, "")
        if path == "llm.api_key":
            value = os.environ.get("LLM_API_KEY", str(value or ""))
        if not str(value or "").strip():
            missing.append(label)
    if missing:
        raise ValueError("Bitdeer 验证码配置不完整，请填写：" + "、".join(missing))


def _generate_password(cfg: dict) -> str:
    min_len = int(_deep_get(cfg, "password.min_length", 16))
    include_special = bool(_deep_get(cfg, "password.include_special", True))
    lower, upper, digits = string.ascii_lowercase, string.ascii_uppercase, string.digits
    special = "!@#$%^&*?" if include_special else ""
    pool = lower + upper + digits + special
    chars = [secrets.choice(c) for c in (lower, upper, digits)]
    if special:
        chars.append(secrets.choice(special))
    chars += [secrets.choice(pool) for _ in range(max(min_len - len(chars), 0))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def _create_proxy_pool(config_path: str, cfg: dict):
    """在主线程创建一次代理池；禁用或未配置文件时返回 None。"""
    if not bool(_deep_get(cfg, "proxy_pool.enabled", False)):
        return None
    raw = str(_deep_get(cfg, "proxy_pool.file", "")).strip()
    if not raw:
        return None
    from shared.core.proxy_pool import ProxyPool

    base_dir = os.path.dirname(os.path.abspath(config_path))
    path = raw if os.path.isabs(raw) else os.path.join(base_dir, raw)
    return ProxyPool(
        path,
        validity_days=int(_deep_get(cfg, "proxy_pool.validity_days", 7)),
        created_at=str(_deep_get(cfg, "proxy_pool.created_at", "") or ""),
        expires_at=str(_deep_get(cfg, "proxy_pool.expires_at", "") or ""),
        max_failures=int(_deep_get(cfg, "proxy_pool.max_failures", 2)),
        cooldown_seconds=float(_deep_get(cfg, "proxy_pool.cooldown_seconds", 60)),
    )


def _build_components(
    config_path: str,
    cfg: dict,
    *,
    proxy_override: str | None = None,
    llm_semaphore: threading.BoundedSemaphore | None = None,
    run_id: str = "",
    task_id: str = "",
):
    """按配置组装：API 客户端、代理池、邮箱服务、浏览器、注册流程。"""
    from apps.bitdeer.api.bitdeer import BitdeerAccountApi
    from shared.core.client import ApiClient
    from shared.core.cloud_mail_http import CloudMailHttpClient
    from apps.bitdeer.providers.captcha.camoufox_sign_up import BitdeerSignUpBrowser, SIGN_UP_URL
    from apps.bitdeer.providers.email_code import extract_bitdeer_verification_code
    from shared.providers.email_verification.cloud_mail import CloudMailProvider
    from apps.bitdeer.services.register_flow import RegisterFlow

    effective_proxy = (
        str(proxy_override).strip()
        if proxy_override is not None
        else str(_deep_get(cfg, "proxy", "") or "").strip()
    )
    # proxy_override 已是渲染好的地址；这里兜住未走 override 的调用方，
    # 保证 {session} 占位符绝不会原样发给网关（无占位符时原样返回）。
    effective_proxy = render_proxy_session(effective_proxy, task_id or "default")
    # 通道只保留任务序号：run_id 每行重复一遍毫无信息量（整份日志本来就属于同一次运行），
    # 定位代码位置改由格式里的 filename:lineno 承担。
    task_logger = get_logger(task_id or "task")

    client = ApiClient(
        base_url="https://account-api.bitdeer.com",
        impersonate=str(_deep_get(cfg, "impersonate", "chrome146")),
        timeout=float(_deep_get(cfg, "timeout", 60)),
        retries=int(_deep_get(cfg, "retries", 3)),
        backoff=float(_deep_get(cfg, "backoff", 1.0)),
        proxy=effective_proxy,
        logger=task_logger,
    )

    cm_cfg = lambda key, default: _deep_get(cfg, f"email_verification.cloud_mail.{key}", default)
    base_dir = os.path.dirname(os.path.abspath(config_path))
    referral_id = str(_deep_get(cfg, "flow.referral_id", "") or "")
    mail_http = CloudMailHttpClient(
        base_url=str(cm_cfg("api_base_url", "")),
        admin_email=str(cm_cfg("admin_email", "")),
        admin_password=str(cm_cfg("admin_password", "")),
        timeout=float(cm_cfg("timeout", 30)),
        retries=int(cm_cfg("retries", 3)),
        backoff=float(cm_cfg("backoff", 1.0)),
        impersonate=str(cm_cfg("impersonate", "chrome146")),
        proxy=effective_proxy,
        logger=task_logger,
    )
    provider = CloudMailProvider(
        http_client=mail_http,
        poll_interval=float(_deep_get(cfg, "email_verification.poll_interval", 5)),
        task_label="Bitdeer",
        code_extractor=extract_bitdeer_verification_code,
        logger=task_logger,
    )

    browser = BitdeerSignUpBrowser(
        proxy=effective_proxy,
        llm_api_base=str(_deep_get(cfg, "llm.api_base", "https://api-inference.bitdeer.ai")),
        llm_api_key=os.environ.get("LLM_API_KEY",
            str(_deep_get(cfg, "llm.api_key", ""))),
        llm_model=str(_deep_get(cfg, "llm.model", "Qwen/Qwen3-VL-235B-A22B-Instruct")),
        headless=bool(_deep_get(cfg, "browser.headless", False)),
        sign_up_url=SIGN_UP_URL,
        timeout=float(_deep_get(cfg, "browser.timeout", 180)),
        window_size=str(_deep_get(cfg, "browser.window_size", "1280,900")),
        auto_fill=bool(_deep_get(cfg, "browser.auto_fill", True)),
        solve_timeout=float(_deep_get(cfg, "captcha.solve_timeout", 90)),
        challenge_freshness_timeout=float(
            _deep_get(cfg, "captcha.challenge_freshness_timeout", 70)
        ),
        cv_first=bool(_deep_get(cfg, "captcha.cv_first", False)),
        llm_semaphore=llm_semaphore,
        debug_root=os.path.join(
            os.path.dirname(os.path.abspath(config_path)),
            "logs", "debug", run_id or "single", task_id or "task_1",
        ),
        logger=task_logger,
    )

    flow = RegisterFlow(
        api=BitdeerAccountApi(client, referral_id=referral_id),
        browser=browser,
        code_provider=provider,
        code_timeout=float(_deep_get(cfg, "email_verification.timeout", 30)),
        logger=task_logger,
    )
    return flow, provider, client


def _build_cloud_provider(cfg: dict, *, proxy: str = "", logger=None):
    """构建本轮注册使用的 Cloud Mail provider。"""
    from shared.core.cloud_mail_http import CloudMailHttpClient
    from shared.providers.email_verification.cloud_mail import CloudMailProvider
    from apps.bitdeer.providers.email_code import extract_bitdeer_verification_code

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
        task_label="Bitdeer",
        code_extractor=extract_bitdeer_verification_code,
        logger=logger,
    )


def _create_cloud_email(*, cloud_provider, available_domains: list[str], logger) -> str:
    """通过设置页配置的 Cloud Mail 为本轮注册创建一个新邮箱。"""
    from shared.utils.email_name import create_cloud_email

    return create_cloud_email(
        cloud_provider=cloud_provider,
        available_domains=available_domains,
        logger=logger,
    )


def _save_account(account, output_dir: str) -> None:
    # 多 worker 同时完成注册时，两个文件必须作为一个临界区追加。
    with _ACCOUNT_WRITE_LOCK:
        os.makedirs(output_dir, exist_ok=True)
        day = datetime.now().strftime("%m%d")
        out_dir = os.path.join(output_dir, day)
        os.makedirs(out_dir, exist_ok=True)
        line = json.dumps(account.to_dict(), ensure_ascii=False)
        with open(os.path.join(out_dir, "accounts.jsonl"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
        with open(os.path.join(out_dir, "accounts.txt"), "a", encoding="utf-8") as f:
            if account.api_key:
                f.write(f"{account.email}----{account.password}----{account.api_key}\n")
            else:
                f.write(f"{account.email}----{account.password}\n")
    logger.info("结果已写入 %s", out_dir)


def _import_to_sub2api(account, cfg: dict, *, proxy_override: str | None = None) -> None:
    """注册拿到 api_key 后，导入到 sub2api 的 apikey 账号。

    流程：创建账号 → 绑 bitdeer 组 → 同步上游模型 → 写 model_mapping。
    任一步失败只记录警告，不影响注册主流程（账号已注册成功并落盘）。
    """
    if not bool(_deep_get(cfg, "sub2api_account.enabled", False)):
        return
    if not account.api_key:
        logger.warning("sub2api 导入跳过: 未拿到 api_key")
        return
    base_url = str(_deep_get(cfg, "sub2api.base_url", "") or "")
    api_key = str(_deep_get(cfg, "sub2api.api_key", "") or "")
    if not base_url or not api_key:
        logger.warning("sub2api 导入跳过: sub2api.base_url/api_key 未配置")
        return
    from apps.bitdeer.services.sub2api_account_importer import Sub2ApiAccountImporter
    prefix = str(_deep_get(cfg, "sub2api_account.account_name_prefix", "")) or ""
    name = f"{prefix}{account.email}"
    importer = Sub2ApiAccountImporter(
        base_url=base_url,
        api_key=api_key,
        group_name=str(_deep_get(cfg, "sub2api_account.group_name", "bitdeer")),
        concurrency=int(_deep_get(cfg, "sub2api_account.concurrency", 10)),
        timeout=float(_deep_get(cfg, "sub2api.timeout", 60)),
        proxy=render_proxy_session(
            str(proxy_override).strip() if proxy_override is not None
            else str(_deep_get(cfg, "proxy", "") or ""),
            "sub2api",
        ),
    )
    try:
        importer.import_account(name=name, api_key=account.api_key)
    except Exception as exc:
        logger.warning("sub2api 账号导入失败 %s: %s", account.email, exc)
    finally:
        importer.close()


def _validate_run_options(count: int, concurrency: int) -> tuple[int, int]:
    """校验并归一化批量运行参数。"""
    count = int(count)
    concurrency = int(concurrency)
    if count <= 0:
        raise ValueError("运行次数必须大于 0")
    if concurrency <= 0:
        raise ValueError("并发数必须大于 0")
    return count, min(count, concurrency)


def _effective_registration_concurrency(
    requested: int,
    *,
    proxy_pool=None,
    fixed_proxy: str = "",
    allow_shared_egress: bool = False,
) -> int:
    """按出口隔离策略计算实际注册并发。"""
    requested = int(requested)
    if requested <= 0:
        raise ValueError("并发数必须大于 0")
    if proxy_pool is not None:
        return max(1, min(requested, int(proxy_pool.available_count)))
    if proxy_has_session_slot(fixed_proxy):
        # 粘性会话网关：每个任务用各自的 session 名，出口互不相同。
        return requested
    if requested > 1 and not allow_shared_egress:
        return 1
    return requested


def _run_jobs(count: int, concurrency: int, worker) -> list[bool]:
    """以受控并发执行 worker(index)，返回按任务序号排列的成功标记。"""
    count, concurrency = _validate_run_options(count, concurrency)
    results = [False] * count
    progress = RunProgress(total=count)

    def tracked(index: int) -> bool:
        # 每个子任务的启动/结束都上报一次，Web 终端标题栏据此显示计数。
        progress.mark_started()
        try:
            ok = bool(worker(index))
        except Exception:
            progress.mark_finished(False)
            raise
        progress.mark_finished(ok)
        return ok

    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="register") as executor:
        futures = {executor.submit(tracked, index): index for index in range(1, count + 1)}
        for future in as_completed(futures):
            index = futures[future]
            try:
                results[index - 1] = bool(future.result())
            except Exception as exc:
                logger.error("第 %d 个并发任务异常: %s", index, exc)
    return results


def _run_one_registration(
    index: int,
    *,
    args,
    config_path: str,
    cfg: dict,
    available_domains: list[str],
    proxy_pool=None,
    llm_semaphore: threading.BoundedSemaphore | None = None,
    run_id: str = "",
) -> bool:
    """执行单次完整注册；所有网络/浏览器组件都在 worker 内独立创建。"""
    flow = provider = client = None
    email = ""
    leased_proxy = None
    proxy_url: str | None = None
    try:
        if proxy_pool is not None:
            leased_proxy = proxy_pool.acquire_lease()
            proxy_url = leased_proxy.url
        else:
            configured_proxy = str(_deep_get(cfg, "proxy", "") or "")
            if proxy_has_session_slot(configured_proxy):
                # 会话名带随机后缀：同一任务全程锁定一个出口 IP，
                # 不同任务、不同轮次都拿到互不相同的 IP。
                session = f"t{index}_{uuid.uuid4().hex[:6]}"
                proxy_url = render_proxy_session(configured_proxy, session)
                logger.info("并发任务 %d 使用代理会话 %s", index, session)
        build_kwargs = {}
        if proxy_url is not None:
            build_kwargs["proxy_override"] = proxy_url
        if llm_semaphore is not None:
            build_kwargs["llm_semaphore"] = llm_semaphore
        if run_id:
            build_kwargs.update(run_id=run_id, task_id=f"task_{index}")
        flow, provider, client = _build_components(config_path, cfg, **build_kwargs)
        email = _create_cloud_email(
            cloud_provider=provider,
            available_domains=available_domains,
            logger=logger,
        )
        logger.info("第 %d 个任务使用新邮箱: %s", index, email)

        password = args.password or _generate_password(cfg)
        logger.info("---- 并发任务 %d: %s ----", index, email)
        account = flow.run(email=email, password=password)
        _save_account(account, str(_deep_get(cfg, "output.dir", "output")))
        _import_to_sub2api(account, cfg, proxy_override=proxy_url)
        return True
    except Exception as exc:
        logger.error("并发任务 %d 注册失败 %s: %s", index, email or "<未创建邮箱>", exc)
        return False
    finally:
        # flow.run 的 with 块负责浏览器生命周期；这里负责关闭各 worker 的 HTTP Session。
        if client is not None:
            try:
                client.close()
            except Exception as exc:
                logger.warning("并发任务 %d 关闭 Bitdeer 客户端失败: %s", index, exc)
        mail_clients = []
        if provider is not None:
            for candidate in (provider,):
                http_client = getattr(candidate, "http_client", None) if candidate is not None else None
                if http_client is not None and http_client is not client and http_client not in mail_clients:
                    mail_clients.append(http_client)
        for mail_http in mail_clients:
            try:
                mail_http.close()
            except Exception as exc:
                logger.warning("并发任务 %d 关闭邮箱客户端失败: %s", index, exc)
        if leased_proxy is not None and proxy_pool is not None:
            proxy_pool.release_lease(leased_proxy)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bitdeer 自动注册")
    parser.add_argument("--count", type=int, default=DEFAULT_RUN_COUNT, help="连续注册数量")
    parser.add_argument("--concurrency", type=int, default=DEFAULT_RUN_CONCURRENCY,
                        help="同时运行的注册任务数")
    parser.add_argument("--llm-concurrency", type=int, default=DEFAULT_LLM_CONCURRENCY,
                        help="所有任务共享的最大 LLM 调用数")
    parser.add_argument("--allow-shared-egress", action="store_true",
                        help="允许多个注册任务共享直连或固定代理出口")
    parser.add_argument("--password", type=str, default="", help="指定密码")
    parser.add_argument("--config", type=str, default="config.yaml")
    args = parser.parse_args(argv)

    try:
        args.count, args.concurrency = _validate_run_options(args.count, args.concurrency)
    except ValueError as exc:
        parser.error(str(exc))
    if args.llm_concurrency <= 0:
        parser.error("--llm-concurrency 必须大于 0")

    config_path = os.path.abspath(args.config)
    cfg = _load_config(config_path)
    try:
        _validate_solver_runtime(cfg)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1

    # 候选域名（每次注册随机选一个，与新英文名拼成新邮箱）
    available_domains = list(_deep_get(cfg, "email_verification.cloud_mail.available_domains", []) or [])
    if not available_domains:
        logger.error("email_verification.cloud_mail.available_domains 未配置，无法创建邮箱")
        return 1
    proxy_pool = _create_proxy_pool(config_path, cfg)
    requested_concurrency = args.concurrency
    args.concurrency = _effective_registration_concurrency(
        requested_concurrency,
        proxy_pool=proxy_pool,
        fixed_proxy=str(_deep_get(cfg, "proxy", "") or ""),
        allow_shared_egress=args.allow_shared_egress,
    )
    if args.concurrency < requested_concurrency:
        if proxy_pool is None:
            logger.warning(
                "未配置独立代理出口，注册并发已从 %d 自动降为 1；"
                "若代理是粘性会话网关，可在用户名中写入 {session} 占位符；"
                "或显式传 --allow-shared-egress 接受共享出口",
                requested_concurrency,
            )
        else:
            logger.warning(
                "代理数量不足，注册并发已从 %d 限制为 %d",
                requested_concurrency, args.concurrency,
            )
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:8]
    llm_semaphore = threading.BoundedSemaphore(args.llm_concurrency)
    logger.info(
        "运行 %s：计划 %d 次，注册并发 %d，LLM 并发 %d",
        run_id, args.count, args.concurrency, args.llm_concurrency,
    )
    results = [False] * args.count
    try:
        results = _run_jobs(
            args.count,
            args.concurrency,
            lambda index: _run_one_registration(
                index,
                args=args,
                config_path=config_path,
                cfg=cfg,
                available_domains=available_domains,
                proxy_pool=proxy_pool,
                llm_semaphore=llm_semaphore,
                run_id=run_id,
            ),
        )
    finally:
        # 清理 logs/debug 下超过 1 天的截图缓存与空目录（账号结果 output/ 不动）
        try:
            from apps.bitdeer.utils.cleanup import run_daily_cleanup
            summary = run_daily_cleanup(base_dir=os.path.dirname(os.path.abspath(config_path)) or ".",
                                        logger=logger)
            if summary["files_removed"]:
                logger.info("已清理 %d 个过期缓存文件（logs/debug）",
                            summary["files_removed"])
        except Exception as exc:
            logger.warning("清理缓存失败: %s", exc)

    ok = sum(results)
    fail = len(results) - ok
    logger.info("==== 完成: 成功 %d, 失败 %d ====", ok, fail)
    return 0 if fail == 0 else 1


# 直接修改这里即可调整默认批量运行参数；命令行参数会临时覆盖它们。
# 例如 DEFAULT_RUN_COUNT = 10、DEFAULT_RUN_CONCURRENCY = 3。
DEFAULT_RUN_COUNT = 1          # 总共执行多少次完整注册任务
DEFAULT_RUN_CONCURRENCY = 3   # 最多同时运行多少个注册任务（共享出口时可能自动降为 1）
DEFAULT_LLM_CONCURRENCY = 2   # 最多同时调用多少个 LLM 识图请求，不是注册任务数量


if __name__ == "__main__":
    raise SystemExit(main())

