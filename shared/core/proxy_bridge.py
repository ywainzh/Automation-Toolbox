"""把带认证的上游代理桥接为仅监听回环地址的本地 HTTP 代理。

浏览器只连接 ``127.0.0.1``，本模块通过 pproxy 将 HTTP/CONNECT 流量原样
转发到池内上游代理并完成认证。它不签发证书、不解密 HTTPS、不修改 DNS
或响应内容，且上游不可用时不会回退到直连。
"""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
from typing import Any

from shared.models.credential import ProxyCredential


class ProxyBridgeError(RuntimeError):
    """本地代理桥启动或停止失败。"""


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _build_upstream_uri(proxy: ProxyCredential) -> str:
    uri = f"{proxy.protocol}://{proxy.host}:{proxy.port}"
    if proxy.username or proxy.password:
        uri += f"#{proxy.username}:{proxy.password}"
    return uri


class AuthenticatedProxyBridge:
    """在后台事件循环中运行的单上游 pproxy 桥。"""

    def __init__(
        self,
        proxy: ProxyCredential,
        *,
        startup_timeout: float = 10.0,
        logger: logging.Logger | None = None,
    ) -> None:
        self.proxy = proxy
        self.host = "127.0.0.1"
        self.port = _free_loopback_port()
        self.startup_timeout = float(startup_timeout)
        if self.startup_timeout <= 0:
            raise ValueError("代理桥启动超时必须大于 0 秒")
        self.logger = logger or logging.getLogger(__name__)

        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._handler: Any | None = None
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None

    @property
    def url(self) -> str:
        """Chrome 使用的无认证回环代理地址。"""
        return f"http://{self.host}:{self.port}"

    @property
    def running(self) -> bool:
        return bool(
            self._thread is not None
            and self._thread.is_alive()
            and self._handler is not None
        )

    def start(self) -> "AuthenticatedProxyBridge":
        if self.running:
            return self
        if self._thread is not None:
            raise ProxyBridgeError("代理桥实例不能在停止后重复启动")

        self._thread = threading.Thread(
            target=self._thread_main,
            name=f"proxy-bridge-{self.port}",
            daemon=True,
        )
        self._thread.start()
        if not self._ready.wait(self.startup_timeout):
            self.stop()
            raise ProxyBridgeError(
                f"本地代理桥在 {self.startup_timeout:g}s 内未启动"
            )
        if self._startup_error is not None:
            error = self._startup_error
            self.stop()
            raise ProxyBridgeError(f"启动本地代理桥失败: {error}") from error
        # 只打印上游 host:port：账号密码在 proxy.username/password 里，绝不入日志。
        self.logger.info(
            "本地代理认证桥已启动: %s:%s -> 上游 %s:%s",
            self.host, self.port, self.proxy.host, self.proxy.port,
        )
        return self

    def stop(self) -> None:
        loop, handler, thread = self._loop, self._handler, self._thread
        if loop is not None and handler is not None and loop.is_running():

            async def shutdown() -> None:
                handler.close()
                await handler.wait_closed()
                loop.stop()

            loop.call_soon_threadsafe(lambda: loop.create_task(shutdown()))
        elif loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)

        if thread is not None and thread.is_alive():
            thread.join(timeout=10)
            if thread.is_alive():
                raise ProxyBridgeError("停止本地代理桥超时")
        self._handler = None
        self._loop = None
        if thread is not None:
            self.logger.info("本地代理认证桥已停止")

    def __enter__(self) -> "AuthenticatedProxyBridge":
        return self.start()

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.stop()

    def _thread_main(self) -> None:
        try:
            import pproxy

            if hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
                asyncio.set_event_loop_policy(
                    asyncio.WindowsSelectorEventLoopPolicy()
                )
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            server = pproxy.Server(f"http://{self.host}:{self.port}")
            upstream = pproxy.Connection(_build_upstream_uri(self.proxy))
            args = {
                "rserver": [upstream],
                # pproxy 的 verbose 可能包含带认证的上游 URI，因此静默处理。
                "verbose": lambda *args, **kwargs: None,
            }
            self._handler = loop.run_until_complete(server.start_server(args))
            self._ready.set()
            loop.run_forever()
        except BaseException as exc:
            self._startup_error = exc
            self._ready.set()
        finally:
            loop = self._loop
            if loop is not None and not loop.is_closed():
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
                loop.close()


__all__ = ["AuthenticatedProxyBridge", "ProxyBridgeError"]
