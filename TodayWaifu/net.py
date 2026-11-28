"""TodayWaifu 的直连请求入口。

本插件的图源（QQ 头像、图库 API、表情包后端）都在国内，走系统代理只会被拐进失效端口
并抛 ``WinError 10061``（线上日志里头像与图库请求大量失败即由此而来），因此统一用不带
代理的 opener 发起请求。HTTP 错误仍按 ``urlopen`` 的原语义抛给调用方处理。
"""

from __future__ import annotations

from http.client import HTTPResponse
from urllib.request import Request, ProxyHandler, build_opener
from urllib.response import addinfourl

_NO_PROXY_OPENER = build_opener(ProxyHandler({}))


def _open_direct(request: Request, timeout: float) -> HTTPResponse | addinfourl | None:
    """忽略系统代理发起请求；非 http 响应返回 None。"""
    response = _NO_PROXY_OPENER.open(request, timeout=timeout)
    if isinstance(response, (HTTPResponse, addinfourl)):
        return response
    return None
