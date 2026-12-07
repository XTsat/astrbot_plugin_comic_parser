"""下载失败归类：把底层网络异常翻成「哪一步坏了 + 下一步做什么」。

`BaseChannel.wrap_failure` 是各渠道失败的统一出口。原先无论遇到什么异常都回同一句
「多半是图床限流或网络不通」——用户照着开代理后经常还是失败，因为真实原因可能是
域名已经失效、站点 5xx、或当前这条代理本身连不上。这里按异常族与 HTTP 状态码各给
一句可行动的提示，认不出来的仍退回原来那句通用文案。

判定一律走鸭子类型（`status` / `response.status_code` / 异常类名），**不在导入期
依赖 aiohttp / httpx / requests**：这些库在渠道里都是惰性 import 的，缺一个也不该
让插件起不来。
"""

from __future__ import annotations

import asyncio
import errno
import socket
import ssl
from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass(frozen=True)
class FailureHint:
    """一次失败的可读结论：`reason` 说明发生了什么，`action` 是用户能照做的一步。"""

    reason: str
    action: str


# 各类库的异常名。httpx / requests 的异常族太散，且都不保证安装，只能按名字认
_TIMEOUT_NAMES = frozenset(
    {"TimeoutException", "ReadTimeout", "ConnectTimeout", "WriteTimeout", "PoolTimeout"}
)
_PROXY_NAMES = frozenset(
    {"ProxyError", "ProxyConnectionError", "ProxyTimeout", "InvalidProxyURL"}
)
_DNS_NAMES = frozenset({"gaierror", "ClientConnectorDNSError"})
_SSL_NAMES = frozenset(
    {
        "SSLError",
        "SSLCertVerificationError",
        "ClientConnectorCertificateError",
        "CertificateError",
    }
)
_CONNECT_NAMES = frozenset(
    {
        "ClientConnectorError",
        "ClientConnectionError",
        "ClientOSError",
        "ConnectionError",
        "ConnectError",
        "NewConnectionError",
        "ConnectionRefusedError",
        "ConnectionResetError",
        "ConnectionAbortedError",
    }
)
# 传输中途断掉：连接已经建起来，是响应体没传完（或站点把连接掐了）。
# 和「连不上站点」分开说——前者重发一次多半就好，后者才要换线路。
_BROKEN_STREAM_NAMES = frozenset(
    {
        "ClientPayloadError",
        "ContentLengthError",
        "ServerDisconnectedError",
        "RemoteProtocolError",
    }
)
# 网络不可达类的 errno：与「连上了但被重置」分开说，前者是线路/域名问题
_ROUTE_ERRNOS = frozenset(
    {
        errno.ENETUNREACH,
        errno.EHOSTUNREACH,
        errno.ECONNREFUSED,
        errno.ECONNRESET,
        errno.EHOSTDOWN,
    }
)


def _status(exc: BaseException) -> int | None:
    """取 HTTP 状态码：aiohttp 直接挂在异常上，httpx / requests 挂在 `response` 上。"""
    for owner in (exc, getattr(exc, "response", None)):
        if owner is None:
            continue
        for attr in ("status", "status_code"):
            value = getattr(owner, attr, None)
            if isinstance(value, int) and 100 <= value <= 599:
                return value
    return None


def _host(exc: BaseException) -> str:
    """取这次请求的主机名，让用户能核对「是不是这个域名没了」。

    取不到就返回空串：宁愿少一句，也不拼出半个域名。
    """
    for owner in (exc, getattr(exc, "request", None), getattr(exc, "response", None)):
        if owner is None:
            continue
        host = getattr(owner, "host", None)
        if isinstance(host, str) and host:
            return host.split(":")[0]
        url = getattr(owner, "url", None)
        if url is None:
            continue
        name = urlparse(str(url)).hostname
        if name:
            return name
    return ""


def _reason(text: str, host: str) -> str:
    return f"{text}（{host}）" if host else text


def _switch_line(proxy_in_use: bool) -> str:
    """「换一条路」：已经在用代理说明这条不通，直连才让用户先去开代理。"""
    if proxy_in_use:
        return "换一条代理线路后重发一次命令"
    return "该渠道还没走代理，开启该渠道的代理后重发一次命令"


def _rate_limited(proxy_in_use: bool) -> str:
    if proxy_in_use:
        return "等几分钟再试；一直限流就换一条代理线路"
    return "等几分钟再试；一直限流就在渠道配置里开启代理，换个出口 IP"


def classify_failure(exc: BaseException, *, proxy_in_use: bool) -> FailureHint | None:
    """把异常收敛成一句可行动的结论；认不出来时返回 None，由调用方用通用文案兜底。

    ``proxy_in_use`` 只影响「下一步」：这一趟已经在走代理时，再叫用户「开启代理」
    等于让他把同一个失败重放一遍。
    """
    name = type(exc).__name__
    status = _status(exc)
    host = _host(exc)

    if status is not None:
        where = f"{host} 返回 HTTP {status}" if host else f"HTTP {status}"
        if status == 429:
            return FailureHint(f"站点限流（{where}）", _rate_limited(proxy_in_use))
        if status == 509:
            return FailureHint(
                f"图片配额用尽（{where}）", "等配额恢复后再下：通常要几十分钟到一天"
            )
        if status in (401, 403, 407, 451):
            return FailureHint(
                f"被站点风控或代理拦下（{where}）", _switch_line(proxy_in_use)
            )
        if status in (404, 410):
            return FailureHint(
                f"地址已失效（{where}）", "确认作品还在；一直这样请在渠道配置里换个域名"
            )
        if status >= 500:
            return FailureHint(
                f"站点服务器出错（{where}）", "过几分钟再试：站点维护时只能等"
            )
        return FailureHint(f"请求被站点拒绝（{where}）", _switch_line(proxy_in_use))

    os_error = getattr(exc, "os_error", None)
    if (
        name in _DNS_NAMES
        or isinstance(exc, socket.gaierror)
        or isinstance(os_error, socket.gaierror)
    ):
        return FailureHint(
            _reason("域名解析不了", host),
            "检查站点域名是否还有效：域名换了就在渠道配置里改",
        )

    if name in _PROXY_NAMES:
        return FailureHint("代理连不上", "检查代理地址是否还有效，或换一条线路后重试")

    if name in _SSL_NAMES or isinstance(os_error, ssl.SSLError):
        return FailureHint(
            _reason("证书校验失败", host),
            "检查系统时间；经代理时换一条线路后重试",
        )

    if (
        name in _TIMEOUT_NAMES
        or isinstance(exc, (asyncio.TimeoutError, TimeoutError, socket.timeout))
    ):
        return FailureHint(
            _reason("请求超时，站点没在限时内回完", host),
            _switch_line(proxy_in_use),
        )

    if name in _BROKEN_STREAM_NAMES:
        return FailureHint(
            _reason("传到一半连接断了（图片没收全）", host),
            "重发一次命令即可：已经下好的页会跳过，只补缺的那几张",
        )

    if name in _CONNECT_NAMES:
        return FailureHint(
            _reason("连不上站点", host),
            _switch_line(proxy_in_use) + "；也可能是站点暂时挂了，过一会儿再看",
        )

    if isinstance(exc, OSError):
        if exc.errno == errno.ENOSPC:
            return FailureHint(
                "磁盘空间不足", "清理临时目录，或把保存目录换到空间更大的盘"
            )
        if exc.errno in _ROUTE_ERRNOS:
            return FailureHint(
                _reason("网络不可达", host), _switch_line(proxy_in_use)
            )

    return None
