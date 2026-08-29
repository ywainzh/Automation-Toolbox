"""Connection checks for settings-page external services."""
from __future__ import annotations

import asyncio
import base64
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from apps.bitdeer.providers.captcha.icon_prompt import (
    PROBE_ANSWER,
    PROBE_CANDIDATES,
    PROBE_IMAGE,
    PROBE_ROWS,
    build_prompt,
    parse_answers,
)
from shared.utils.openai_compat import openai_v1_url

_PROXY_CHECK_URL = "https://www.gstatic.com/generate_204"
# 验证码整题预算约 65s，比这还慢的模型就算能识图也过不了题，没必要再等
_LLM_PROBE_TIMEOUT = 60
_SUCCESS_CODES = {0, 200, "0", "200", ""}
_TOKEN_KEYS = ("token", "jwt", "accessToken", "authorization")


class CheckInputError(ValueError):
    """The submitted settings are incomplete or invalid."""


def _new_session():
    for impersonate in ("chrome146", "chrome136", "chrome", "chrome116"):
        try:
            return requests.Session(impersonate=impersonate)
        except Exception:
            continue
    raise RuntimeError("无法创建 HTTP 会话")


def _required(values: dict[str, Any], key: str, label: str) -> str:
    value = str(values.get(key) or "").strip()
    if not value:
        raise CheckInputError(f"请填写{label}")
    return value


def _http_url(value: str, label: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise CheckInputError(f"{label}必须是有效的 HTTP/HTTPS 地址")
    return value.rstrip("/")


def _proxy_url(value: str) -> str:
    if "://" not in value:
        value = "http://" + value
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https", "socks4", "socks5", "socks5h"} or not parsed.hostname:
        raise CheckInputError("代理地址格式不正确")
    return value


def _json_object(response) -> dict[str, Any] | None:
    try:
        payload = response.json()
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _find_token(payload: Any) -> str | None:
    if isinstance(payload, dict):
        for key in _TOKEN_KEYS:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for value in payload.values():
            token = _find_token(value)
            if token:
                return token
    elif isinstance(payload, list):
        for value in payload:
            token = _find_token(value)
            if token:
                return token
    return None


def _model_ids(payload: dict[str, Any]) -> set[str]:
    raw = payload.get("data")
    if not isinstance(raw, list):
        raw = payload.get("models")
    if not isinstance(raw, list):
        return set()
    models: set[str] = set()
    for item in raw:
        if isinstance(item, str) and item.strip():
            models.add(item.strip())
        elif isinstance(item, dict):
            value = item.get("id") or item.get("name") or item.get("model")
            if isinstance(value, str) and value.strip():
                models.add(value.strip())
    return models


def check_proxy(values: dict[str, Any]) -> dict[str, Any]:
    proxy = _proxy_url(_required(values, "common.proxy", "代理地址"))
    session = _new_session()
    try:
        session.proxies = {"http": proxy, "https": proxy}
        response = session.get(_PROXY_CHECK_URL, timeout=12)
        status = int(response.status_code)
        if 200 <= status < 400:
            return {"ok": True, "message": f"代理连接正常（HTTP {status}）"}
        return {"ok": False, "message": f"代理服务返回异常状态（HTTP {status}）"}
    except RequestException:
        return {"ok": False, "message": "代理连接失败，请检查地址或代理服务状态"}
    except Exception:
        return {"ok": False, "message": "代理检测失败，请检查代理配置"}
    finally:
        session.close()


def _llm_credentials(values: dict[str, Any]) -> tuple[str, str]:
    api_base = _http_url(
        _required(values, "apps.bitdeer.llm.api_base", "LLM Base URL"),
        "LLM Base URL",
    )
    return api_base, _required(values, "apps.bitdeer.llm.api_key", "LLM API Key")


def _upstream_error(response, api_key: str) -> str:
    """从上游错误响应里取一句人话，避免只报一个裸状态码。"""
    payload = _json_object(response)
    detail = ""
    if payload:
        error = payload.get("error")
        if isinstance(error, dict):
            detail = str(error.get("message") or "")
        elif isinstance(error, str):
            detail = error
        detail = detail or str(payload.get("message") or "")
    detail = " ".join(detail.split())[:160]
    # 上游偶尔把请求内容回显在报错里，绝不能把 key 透出到页面
    return detail.replace(api_key, "***") if detail else ""


def check_llm(values: dict[str, Any]) -> dict[str, Any]:
    api_base, api_key = _llm_credentials(values)
    model = _required(values, "apps.bitdeer.llm.model", "模型")
    prompt = build_prompt(PROBE_ROWS, PROBE_CANDIDATES)
    image = base64.b64encode(PROBE_IMAGE.read_bytes()).decode()
    body = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + image}},
            {"type": "text", "text": prompt},
        ]}],
        "max_tokens": 400,
    }
    session = _new_session()
    started = time.monotonic()
    try:
        response = session.post(
            openai_v1_url(api_base, "chat/completions"),
            json=body,
            headers={"authorization": "Bearer " + api_key},
            timeout=_LLM_PROBE_TIMEOUT,
        )
        elapsed = time.monotonic() - started
        status = int(response.status_code)
        if status in {401, 403}:
            return {"ok": False, "message": "LLM 鉴权失败，请检查 API Key"}
        if not 200 <= status < 300:
            detail = _upstream_error(response, api_key)
            return {"ok": False,
                    "message": f"LLM 服务返回 HTTP {status}" + (f"：{detail}" if detail else "")}
        payload = _json_object(response)
        choices = (payload or {}).get("choices")
        text = ""
        if isinstance(choices, list) and choices:
            message = choices[0].get("message") if isinstance(choices[0], dict) else None
            if isinstance(message, dict) and isinstance(message.get("content"), str):
                text = message["content"]
        if not text.strip():
            return {"ok": False, "level": "bad",
                    "message": f"模型没有返回内容（{elapsed:.1f}s），该模型可能不支持图片输入"}
        answers = parse_answers(text, PROBE_ROWS)
        if not answers:
            return {"ok": False, "level": "warn",
                    "message": f"模型能应答但没按格式作答（{elapsed:.1f}s），大概率不支持识图"}
        if answers != PROBE_ANSWER:
            return {"ok": True, "level": "warn",
                    "message": f"能识图但样题答错（{elapsed:.1f}s），过验证码的成功率会偏低"}
        return {"ok": True, "level": "ok",
                "message": f"识图正常，样题答对，耗时 {elapsed:.1f}s"}
    except RequestException:
        return {"ok": False, "message": "LLM 连接失败，请检查地址或服务状态"}
    except Exception:
        return {"ok": False, "message": "LLM 检测失败，请检查连接配置"}
    finally:
        session.close()


def list_llm_models(values: dict[str, Any]) -> dict[str, Any]:
    api_base, api_key = _llm_credentials(values)
    session = _new_session()
    try:
        response = session.get(
            openai_v1_url(api_base, "models"),
            headers={"authorization": "Bearer " + api_key},
            timeout=20,
        )
        status = int(response.status_code)
        if status in {401, 403}:
            return {"ok": False, "message": "鉴权失败，请检查 API Key"}
        if not 200 <= status < 300:
            detail = _upstream_error(response, api_key)
            return {"ok": False,
                    "message": f"服务返回 HTTP {status}" + (f"：{detail}" if detail else "")}
        payload = _json_object(response)
        if payload is None:
            return {"ok": False, "message": "服务响应格式不正确"}
        models = sorted(_model_ids(payload), key=str.lower)
        if not models:
            return {"ok": False, "message": "该服务没有返回任何模型"}
        return {"ok": True, "models": models, "message": f"共 {len(models)} 个模型"}
    except RequestException:
        return {"ok": False, "message": "连接失败，请检查地址或服务状态"}
    except Exception:
        return {"ok": False, "message": "获取模型列表失败，请检查连接配置"}
    finally:
        session.close()


def check_email(values: dict[str, Any]) -> dict[str, Any]:
    base_url = _http_url(
        _required(
            values,
            "common.email_verification.cloud_mail.api_base_url",
            "Cloud Mail 地址",
        ),
        "Cloud Mail 地址",
    )
    email = _required(
        values,
        "common.email_verification.cloud_mail.admin_email",
        "管理员邮箱",
    )
    password = _required(
        values,
        "common.email_verification.cloud_mail.admin_password",
        "管理员密码",
    )
    session = _new_session()
    try:
        response = session.post(
            base_url + "/api/login",
            json={"email": email, "password": password},
            timeout=15,
        )
        status = int(response.status_code)
        if status in {401, 403}:
            return {"ok": False, "message": "Cloud Mail 登录失败，请检查管理员邮箱和密码"}
        if status != 200:
            return {"ok": False, "message": f"Cloud Mail 返回异常状态（HTTP {status}）"}
        payload = _json_object(response)
        if payload is None:
            return {"ok": False, "message": "Cloud Mail 响应格式不正确"}
        code = payload.get("code")
        if code is not None and code not in _SUCCESS_CODES:
            return {"ok": False, "message": "Cloud Mail 登录失败，请检查管理员邮箱和密码"}
        if not _find_token(payload):
            return {"ok": False, "message": "Cloud Mail 登录响应缺少访问令牌"}
        return {"ok": True, "message": "Cloud Mail 服务正常，管理员登录成功"}
    except RequestException:
        return {"ok": False, "message": "Cloud Mail 连接失败，请检查地址或服务状态"}
    except Exception:
        return {"ok": False, "message": "Cloud Mail 检测失败，请检查连接配置"}
    finally:
        session.close()


_CHECKERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "proxy": check_proxy,
    "llm": check_llm,
    "email": check_email,
}


_MODEL_LISTERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "llm": list_llm_models,
}


async def check_service(service: str, values: dict[str, Any]) -> dict[str, Any]:
    checker = _CHECKERS.get(service)
    if checker is None:
        raise CheckInputError("不支持的检测类型")
    return await asyncio.to_thread(checker, values)


async def list_service_models(service: str, values: dict[str, Any]) -> dict[str, Any]:
    lister = _MODEL_LISTERS.get(service)
    if lister is None:
        raise CheckInputError("该分组不支持获取模型列表")
    return await asyncio.to_thread(lister, values)


__all__ = [
    "CheckInputError",
    "check_email",
    "check_llm",
    "check_proxy",
    "check_service",
    "list_llm_models",
    "list_service_models",
]
