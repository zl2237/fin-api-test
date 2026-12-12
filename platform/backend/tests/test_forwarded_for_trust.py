"""公开实例信任哪些代理转来的来源地址（render.yaml 的 FORWARDED_ALLOW_IPS）。

登录限速按来源地址数。Render 的代理和应用不在同一台机器上，uvicorn 默认只信 127.0.0.1，
不配的话所有人共用一个名额。配成 `*`（全信）取的是 X-Forwarded-For 最左边一节——那是客户端
自己写的，每个请求换一个假地址就多一份名额，限速等于没有。配网段的话取的是最右边那个
不在名单里的地址，客户端伪造不了。

这里直接拿 uvicorn 的中间件、按 render.yaml 里写的名单跑，配置和文档不会各说各话。
"""
import asyncio
import re
from pathlib import Path

import pytest
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

RENDER_YAML = Path(__file__).resolve().parents[3] / "render.yaml"


def trusted_from_render() -> str:
    text = RENDER_YAML.read_text(encoding="utf-8")
    (value,) = re.findall(r'^\s*- key: FORWARDED_ALLOW_IPS[^\n]*\n(?:\s*#[^\n]*\n)*\s*value: "([^"]+)"',
                          text, re.MULTILINE)
    return value


def source_address_seen_by_the_app(trusted: str, peer: str, forwarded: str | None):
    """按这份信任名单跑 uvicorn 的中间件：应用看到的来源地址（host, port）"""
    headers = [(b"x-forwarded-proto", b"https")]
    if forwarded is not None:
        headers.append((b"x-forwarded-for", forwarded.encode()))
    scope = {"type": "http", "method": "GET", "path": "/", "headers": headers, "client": (peer, 50000)}
    seen = {}

    async def app(inner_scope, receive, send):
        seen["client"] = inner_scope["client"]

    asyncio.run(ProxyHeadersMiddleware(app, trusted_hosts=trusted)(scope, None, None))
    return seen["client"][0]


class TestThePublicInstanceTrustsProxyNetworksNotEveryone:
    def test_the_configured_value_is_a_list_of_private_networks(self):
        value = trusted_from_render()
        assert "*" not in value
        assert all("/" in network for network in value.split(","))

    def test_a_request_through_the_platform_proxy_carries_the_real_client_address(self):
        trusted = trusted_from_render()
        proxy = trusted.split(",")[0].split("/")[0]            # 网段里的第一个地址，当代理用

        seen = source_address_seen_by_the_app(trusted, proxy, "6.6.6.6, 203.0.113.7")

        assert seen == "203.0.113.7"                            # 最右边那一节：代理追加的真实地址

    def test_a_forged_header_cannot_create_a_new_quota_entry(self):
        trusted = trusted_from_render()
        proxy = trusted.split(",")[0].split("/")[0]

        seen = source_address_seen_by_the_app(trusted, proxy, "6.6.6.6, 203.0.113.7")

        assert seen != "6.6.6.6"

    @pytest.mark.parametrize("forwarded", ["6.6.6.6", "6.6.6.6, 8.8.8.8"])
    def test_a_request_that_did_not_come_through_a_trusted_proxy_keeps_its_peer_address(self, forwarded):
        """代理不在名单里（等于没配）：看到的是代理自己的地址，不采信请求头里的任何一节"""
        seen = source_address_seen_by_the_app(trusted_from_render(), "203.0.113.200", forwarded)

        assert seen == "203.0.113.200"

    def test_why_not_trust_everyone(self):
        """对照：配成 `*` 时客户端自己带的地址被当成来源——这正是不能用 `*` 的原因"""
        seen = source_address_seen_by_the_app("*", "10.0.0.1", "6.6.6.6, 203.0.113.7")

        assert seen == "6.6.6.6"
