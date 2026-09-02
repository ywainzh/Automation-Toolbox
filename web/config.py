"""Web app configuration helpers and app discovery."""
from __future__ import annotations

import copy
import os
import tempfile
import uuid
from urllib.parse import urlparse
from pathlib import Path
from typing import Any

import yaml

from tools.config_utils import DEFAULT_CONFIG_PATH, load_yaml

ROOT = Path(__file__).resolve().parents[1]
APPS_DIR = ROOT / "apps"
LOG_DIR = ROOT / "data" / "logs" / "jobs"
ARTIFACT_JOBS_DIR = ROOT / "data" / "artifacts" / "jobs"
_SECRET_KEY_PARTS = ("key", "password", "token", "secret")


def load_config() -> dict[str, Any]:
    return validate_config(load_yaml(DEFAULT_CONFIG_PATH))


def validate_config(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("配置顶层必须是对象")
    server = data.get("server", {}) or {}
    common = data.get("common", {}) or {}
    apps = data.get("apps", {}) or {}
    if not isinstance(server, dict) or not isinstance(common, dict) or not isinstance(apps, dict):
        raise ValueError("server、common、apps 必须是对象")
    host = str(server.get("host", "127.0.0.1") or "127.0.0.1").strip()
    if not host:
        raise ValueError("server.host 不能为空")
    try:
        port = int(server.get("port", 8000))
    except (TypeError, ValueError) as exc:
        raise ValueError("server.port 必须是整数") from exc
    if not 1 <= port <= 65535:
        raise ValueError("server.port 必须在 1-65535 范围内")
    tasks = common.get("tasks", {}) or {}
    try:
        max_running = int(tasks.get("max_global_running", 1))
    except (TypeError, ValueError) as exc:
        raise ValueError("common.tasks.max_global_running 必须是整数") from exc
    if max_running < 1:
        raise ValueError("common.tasks.max_global_running 必须大于 0")
    for app_id, app_cfg in apps.items():
        if not isinstance(app_cfg, dict):
            raise ValueError(f"apps.{app_id} 必须是对象")
    return data


def get_server_config(cfg: dict[str, Any]) -> tuple[str, int, str]:
    server = cfg.get("server", {}) or {}
    host = str(server.get("host", "127.0.0.1") or "127.0.0.1")
    port = int(server.get("port", 8000) or 8000)
    python = str(server.get("python", "") or "")
    return host, port, python


def get_max_global_running(cfg: dict[str, Any]) -> int:
    return int((cfg.get("common", {}) or {}).get("tasks", {}).get("max_global_running", 1) or 1)


def discover_apps() -> list[dict[str, Any]]:
    apps: list[dict[str, Any]] = []
    if not APPS_DIR.exists():
        return apps
    for path in sorted(APPS_DIR.glob("*/app.yaml")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            data["id"] = str(data.get("id") or path.parent.name)
            data["dir"] = str(path.parent)
            apps.append(data)
        except Exception:
            continue
    apps.sort(key=lambda item: (int(item.get("order") or 99), item["id"]))
    return apps


def get_app(app_id: str) -> dict[str, Any] | None:
    for app in discover_apps():
        if app.get("id") == app_id:
            return app
    return None


def resolve_app_preferences(app: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    resolved = copy.deepcopy(app)
    missing = object()
    for field in resolved.get("fields", []):
        path = str(field.get("preference_path") or "").strip()
        if not path:
            continue
        value = get_path(cfg, path, missing)
        if value is missing:
            continue
        field["default"] = _as_bool(value) if field.get("type") == "boolean" else value
    return resolved


def update_task_preference(
    app_id: str,
    field_name: str,
    value: Any,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    app = get_app(app_id)
    if not app:
        raise ValueError("任务不存在")
    field = next(
        (item for item in app.get("fields", []) if item.get("name") == field_name),
        None,
    )
    path = str((field or {}).get("preference_path") or "").strip()
    if not field or not path:
        raise ValueError("该运行参数不支持自动保存")
    if field.get("type") == "boolean":
        if not isinstance(value, bool):
            raise ValueError("开关值必须是布尔值")
    elif field.get("type") in {"integer", "number"}:
        if isinstance(value, bool):
            raise ValueError("数值格式不正确")
        try:
            value = int(value) if field.get("type") == "integer" else float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("数值格式不正确") from exc
        if field.get("min") is not None and value < field["min"]:
            raise ValueError(f"数值不能小于 {field['min']}")
        if field.get("max") is not None and value > field["max"]:
            raise ValueError(f"数值不能大于 {field['max']}")
    elif field.get("type") == "text":
        if not isinstance(value, str):
            raise ValueError("文本格式不正确")
    else:
        raise ValueError("暂不支持保存该类型的运行参数")
    updated = copy.deepcopy(cfg)
    set_path(updated, path, value)
    return validate_config(updated)


def build_command(app_id: str, fields: dict[str, Any], cfg: dict[str, Any]) -> list[str]:
    app = get_app(app_id)
    if not app:
        raise ValueError(f"未知任务: {app_id}")
    _, _, python = get_server_config(cfg)
    python = python or __import__("sys").executable
    entry = ROOT / str(app.get("entrypoint", f"run_{app_id}.py"))
    cmd = [python, str(entry), "--config", str(DEFAULT_CONFIG_PATH)]
    known = {str(f.get("name")): f for f in app.get("fields", []) if f.get("name")}
    unknown = set(fields) - set(known)
    if unknown:
        raise ValueError(f"不支持的运行参数: {', '.join(sorted(unknown))}")
    for field in app.get("fields", []):
        name = field.get("name")
        if name is None or name not in fields:
            continue
        value = fields[name]
        field_type = field.get("type", "text")
        if field_type in {"integer", "number"} and value not in (None, ""):
            try:
                number = int(value) if field_type == "integer" else float(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{field.get('label', name)}必须是数字") from exc
            if field.get("min") is not None and number < field["min"]:
                raise ValueError(f"{field.get('label', name)}不能小于 {field['min']}")
            if field.get("max") is not None and number > field["max"]:
                raise ValueError(f"{field.get('label', name)}不能大于 {field['max']}")
        if field.get("type") == "boolean":
            enabled = _as_bool(value)
            if enabled:
                for requirement in field.get("requires_config", []):
                    required_path = str(requirement["path"])
                    if not str(get_path(cfg, required_path, "") or "").strip():
                        label = str(requirement.get("label") or required_path)
                        raise ValueError(f"启用{field.get('label', name)}前，请先在设置中填写{label}")
                cmd.append(str(field.get("flag") or f"--{name.replace('_', '-') }"))
            elif field.get("false_flag"):
                cmd.append(str(field["false_flag"]))
        else:
            text = "" if value is None else str(value).strip()
            if field.get("required") and not text:
                raise ValueError(f"{field.get('label', name)}不能为空")
            if text:
                cmd.extend([str(field.get("flag") or f"--{name.replace('_', '-') }"), text])
    return cmd


def job_id() -> str:
    return uuid.uuid4().hex[:12]


def log_path_for(job_id: str) -> Path:
    return LOG_DIR / f"{job_id}.log"


def artifact_path_for(job_id: str) -> Path:
    return ARTIFACT_JOBS_DIR / job_id


def job_has_artifacts(job_id: str) -> bool:
    root = artifact_path_for(job_id)
    return root.is_dir() and any(path.is_file() for path in root.rglob("*"))


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).lower() in {"1", "true", "yes", "on"}


def _contains_secret_key(key: str) -> bool:
    lowered = key.lower()
    return any(part in lowered for part in _SECRET_KEY_PARTS)


def redact(data: Any, keep_sentinel: str = "__KEEP__") -> Any:
    """Redact secret-like string values without printing them."""
    if isinstance(data, dict):
        out = {}
        for k, v in data.items():
            if isinstance(v, str) and _contains_secret_key(str(k)) and v:
                out[k] = keep_sentinel
            else:
                out[k] = redact(v, keep_sentinel)
        return out
    if isinstance(data, list):
        return [redact(v, keep_sentinel) for v in data]
    return data


def merge_saved_secrets(new_data: Any, old_data: Any, keep_sentinel: str = "__KEEP__") -> Any:
    """Preserve existing secrets when user submits the redacted sentinel or blank."""
    if isinstance(new_data, dict):
        out = copy.deepcopy(new_data)
        old_dict = old_data if isinstance(old_data, dict) else {}
        for k, v in new_data.items():
            if isinstance(v, str) and _contains_secret_key(str(k)):
                old = old_dict.get(k) if isinstance(old_dict, dict) else old_dict.get(k)
                if v == keep_sentinel or v == "":
                    out[k] = old if isinstance(old, (str, int, float, bool, type(None))) else ""
                continue
            out[k] = merge_saved_secrets(v, old_dict.get(k), keep_sentinel)
        return out
    if isinstance(new_data, list):
        old_list = old_data if isinstance(old_data, list) else []
        return [
            merge_saved_secrets(v, old_list[i] if i < len(old_list) else None, keep_sentinel)
            for i, v in enumerate(new_data)
        ]
    return new_data


def write_config(data: dict[str, Any]) -> None:
    validate_config(data)
    DEFAULT_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="config.", suffix=".yaml", dir=str(DEFAULT_CONFIG_PATH.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)
        os.replace(tmp_name, DEFAULT_CONFIG_PATH)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def setting_sections() -> list[dict[str, Any]]:
    """设置页的两级信息结构，只暴露需要人工维护的连接配置。"""
    return [
        {
            "id": "general",
            "label": "通用配置",
            "description": "管理任务共用的网络与外部服务连接。",
            "groups": [
                {
                    "title": "基础设置",
                    "description": "所有自动化任务共用的请求参数。",
                    "fields": [
                        {"path": "common.timeout", "label": "请求超时（秒）", "type": "integer", "min": 1},
                        {"path": "common.tasks.max_global_running", "label": "同时运行任务数", "type": "integer", "min": 1, "max": 10},
                    ],
                },
                {
                    "title": "代理设置",
                    "check": "proxy",
                    "description": (
                        "不使用固定代理时保持为空。"
                        "粘性会话网关可在用户名里写 {session} 占位符（如 "
                        "http://User.{session}:PASSWORD@gateway:2260），"
                        "每个并发任务会替换成不同会话名，各自锁定一个出口 IP，"
                        "并发不再被降为 1。"
                    ),
                    "fields": [
                        {"path": "common.proxy", "label": "代理地址", "type": "text", "placeholder": "http://127.0.0.1:7897"},
                    ],
                },
                {
                    "title": "Sub2API 设置",
                    "description": "供任务按次保存节点或导入账号。",
                    "fields": [
                        {"path": "common.sub2api.base_url", "label": "Sub2API 地址", "type": "url", "placeholder": "https://sub2api.example.com"},
                        {"path": "common.sub2api.api_key", "label": "Sub2API 管理密钥", "type": "text"},
                    ],
                },
                {
                    "title": "LLM 设置",
                    "check": "llm",
                    "description": "Bitdeer 验证码识别使用的模型服务连接。",
                    "fields": [
                        {"path": "apps.bitdeer.llm.api_base", "label": "Base URL", "type": "url", "placeholder": "https://api.example.com"},
                        {"path": "apps.bitdeer.llm.api_key", "label": "API Key", "type": "text"},
                        {"path": "apps.bitdeer.llm.model", "label": "模型", "type": "text", "models": "llm", "placeholder": "Qwen/Qwen3-VL-32B-Instruct"},
                    ],
                },
            ],
        },
        {
            "id": "email",
            "label": "邮箱服务",
            "description": "管理 Cloud Mail 连接与可用域名。",
            "groups": [
                {
                    "title": "Cloud Mail",
                    "check": "email",
                    "description": "用于创建注册邮箱并获取验证码。",
                    "fields": [
                        {"path": "common.email_verification.cloud_mail.api_base_url", "label": "Cloud Mail 地址", "type": "url", "placeholder": "https://mail.example.com"},
                        {"path": "common.email_verification.cloud_mail.admin_email", "label": "管理员邮箱", "type": "text"},
                        {"path": "common.email_verification.cloud_mail.admin_password", "label": "管理员密码", "type": "text"},
                        {"path": "common.email_verification.cloud_mail.available_domains", "label": "可用域名", "type": "string_list", "placeholder": "example.com\nmail.example.com", "wide": True},
                    ],
                },
            ],
        },
    ]


def setting_fields() -> list[dict[str, Any]]:
    return [
        field
        for section in setting_sections()
        for group in section["groups"]
        for field in group["fields"]
    ]


def format_config_value(cfg: dict[str, Any], field: dict[str, Any]) -> str:
    value = get_path(cfg, str(field["path"]), [] if field.get("type") == "string_list" else "")
    if field.get("type") == "string_list":
        return "\n".join(str(item) for item in (value or [])) if isinstance(value, list) else str(value or "")
    return str(value or "")


def get_path(data: dict[str, Any], path: str, default: Any = "") -> Any:
    cur: Any = data
    for part in path.split("."):
        if not isinstance(cur, dict):
            return default
        cur = cur.get(part, default)
    return cur


def set_path(data: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = data
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value


def config_from_form(form: Any, current: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(current)
    for field in setting_fields():
        path, typ = field["path"], field["type"]
        raw = form.get(path)
        if typ == "boolean":
            value = _as_bool(raw)
        elif typ == "integer":
            if raw in (None, ""):
                fallback = {"server.port": 8000, "common.timeout": 60, "common.retries": 3,
                            "common.tasks.max_global_running": 1,
                            "apps.bitdeer.browser.timeout": 180,
                            "apps.bitdeer.defaults.count": 30,
                            "apps.bitdeer.defaults.concurrency": 3,
                            "apps.bitdeer.defaults.llm_concurrency": 2}.get(path, 1 if field.get("min") == 1 else 0)
                value = get_path(current, path, fallback)
                if value in (None, ""):
                    value = 0
                try:
                    value = int(value)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"{field['label']}必须是整数") from exc
                if field.get("min") is not None and value < field["min"]:
                    raise ValueError(f"{field['label']}不能小于 {field['min']}")
                continue
            try:
                value = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{field['label']}必须是整数") from exc
            if field.get("min") is not None and value < field["min"]:
                raise ValueError(f"{field['label']}不能小于 {field['min']}")
            if field.get("max") is not None and value > field["max"]:
                raise ValueError(f"{field['label']}不能大于 {field['max']}")
        elif typ == "string_list":
            if raw is None:
                current_value = get_path(current, path, [])
                value = copy.deepcopy(current_value if isinstance(current_value, list) else [])
            else:
                value = [line.strip() for line in str(raw).replace(",", "\n").splitlines() if line.strip()]
                for domain in value:
                    if "://" in domain or any(char.isspace() for char in domain):
                        raise ValueError(f"{field['label']}中的域名格式不正确: {domain}")
        else:
            value = get_path(current, path, "") if raw is None else str(raw).strip()
            if typ == "url" and value:
                parsed = urlparse(str(value))
                if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                    raise ValueError(f"{field['label']}必须是有效的 HTTP/HTTPS 地址")
        set_path(result, path, value)
    return validate_config(result)
