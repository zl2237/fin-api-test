"""出站访问策略：平台能替用户连到哪里。

平台本质上是带完整回显的出站探针（审计 SEC-12）：接口调试、测试连接、测试登录都按用户填的地址
去连，再把响应回给用户。拿到账号的人可以拿它去探内网、读云厂商的元数据服务（里面常常有临时凭证）。

口径：
- 默认拒绝：环回地址（平台自己、同机的其它服务）、未指定地址、链路本地地址（云元数据
  169.254.169.254 就在这里）、几个有固定地址的云元数据服务
- 内网网段（10/8、172.16/12、192.168/16）和公网照常放行：内网部署的被测系统、业务库都在这些网段里
- 白名单（OUTBOUND_ALLOWED_TARGETS，可选）：配了之后只放行名单里的目标（网段或域名），其余一律拒绝。
  公开实例应该配——它挡不住「名单内哪个服务可以被探」，只挡得住名单外的
- 环回可以显式放开（OUTBOUND_ALLOW_LOOPBACK）：被测服务就跑在同一台机器上的部署用。云元数据地址不在
  放开范围内

域名先解析再判：解析出来的地址里有一个不该去就不去，域名绕不过。解析不了的域名不在这里拦
（没配白名单时）：连接自己会报「域名解析失败」，比这里的提示更准。

边界：这里在「发出请求之前」按解析结果判断，连接时还会再解析一次——控制了域名解析的人理论上
可以在两次解析之间换地址（DNS 重绑定）。挡住它要把连接钉在第一次解析出的地址上，代价是改写
连接层，内网部署不值得；公开实例靠网络隔离补这一环。

策略挂在四个出口上：HTTP 会话的传输层（core/http_client.py）、数据库连接（core/db_client.py）、
企微机器人（core/wecom.py）、邮件 SMTP（services/notifier.py）。
"""
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit

import requests

from .settings import settings

# 默认不去的地址段
_REFUSED_NETWORKS = tuple(ipaddress.ip_network(net) for net in (
    "127.0.0.0/8", "::1/128",           # 环回
    "0.0.0.0/8", "::/128",              # 未指定地址（0.0.0.0 在多数系统上就是本机）
    "169.254.0.0/16", "fe80::/10",      # 链路本地：云元数据服务（169.254.169.254）在这里
    "100.100.100.200/32",               # 阿里云的元数据服务
    "fd00:ec2::254/128",                # AWS 元数据服务的 IPv6 端点
))
_LOOPBACK_NETWORKS = tuple(ipaddress.ip_network(net) for net in ("127.0.0.0/8", "::1/128"))


class OutboundBlocked(requests.exceptions.RequestException):
    """这个目标不在出站策略允许的范围内。message 是给用户看的一句话"""


def _resolve(host: str, port: int | None) -> list[tuple[str, int]]:
    """域名解析出的地址。解析不了时抛 socket.gaierror，拦不拦由调用方定"""
    infos = socket.getaddrinfo(host, port or 0, proto=socket.IPPROTO_TCP)
    resolved: list[tuple[str, int]] = []
    for info in infos:
        address = info[4]
        resolved.append((str(address[0]), int(address[1])))
    return resolved


def _address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """去掉 IPv6 的网卡标识（fe80::1%eth0）；IPv4 映射的 IPv6（::ffff:127.0.0.1）按 IPv4 判"""
    address = ipaddress.ip_address(text.split("%", 1)[0])
    mapped = address.ipv4_mapped if isinstance(address, ipaddress.IPv6Address) else None
    return mapped if mapped is not None else address


def _is_refused(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return any(address in network for network in _REFUSED_NETWORKS)


def _in_allowlist(address: ipaddress.IPv4Address | ipaddress.IPv6Address, entries: tuple[str, ...]) -> bool:
    for entry in entries:
        try:
            if "/" in entry:
                if address in ipaddress.ip_network(entry):
                    return True
            elif _address(entry) == address:
                return True
        except ValueError:
            continue          # 写坏的条目启动时就该被配置校验拦下；漏到这里也不让它把请求炸掉
    return False


@dataclass(frozen=True)
class OutboundPolicy:
    allowed_targets: tuple[str, ...] = ()      # 空 = 不设白名单，只按「默认拒绝」那一档
    allow_loopback: bool = False

    @classmethod
    def from_csv(cls, text: str) -> "OutboundPolicy":
        return cls(allowed_targets=tuple(item.strip() for item in text.split(",") if item.strip()))

    def check_url(self, url: str) -> None:
        parts = urlsplit(url)
        if not parts.hostname:
            raise OutboundBlocked(f"出站策略：地址「{url[:100]}」里没有主机名")
        try:
            port: int | None = parts.port
        except ValueError:
            port = None
        self.check(parts.hostname, port)

    def check(self, host: str, port: int | None = None) -> None:
        """这个目标可以去就返回；不可以抛 OutboundBlocked"""
        if not host:
            raise OutboundBlocked("出站策略：地址里没有主机名")
        try:
            literal = _address(host)
        except ValueError:
            literal = None
        if literal is not None:
            self._check_address(host, literal)
            return
        listed = host.lower() in {entry.lower() for entry in self.allowed_targets if "/" not in entry}
        try:
            resolved = _resolve(host, port)
        except (OSError, ValueError, TypeError, UnicodeError, OverflowError):
            resolved = []                                 # 解析不了（socket.gaierror 是 OSError 的子类）
        if not resolved:
            if self.allowed_targets and not listed:
                raise OutboundBlocked(f"出站策略：{host} 解析不出地址，也不在出站白名单里")
            return                                      # 交给连接自己去报错
        for ip, _port in resolved:
            try:
                address = _address(ip)
            except ValueError:
                raise OutboundBlocked(f"出站策略：不去 {host}（解析出的地址 {ip} 看不懂）") from None
            # 白名单里写着这个域名，只免去「白名单匹配」；默认拒绝的那一档（环回、云元数据地址）照过——
            # 不然把 localhost 写进名单就等于放开了环回
            self._check_address(host, address, shown=f"{host}（{ip}）", enforce_allowlist=not listed)

    def _check_address(self, host: str, address: ipaddress.IPv4Address | ipaddress.IPv6Address,
                       shown: str | None = None, enforce_allowlist: bool = True) -> None:
        shown = shown or host
        if _is_refused(address):
            if self.allow_loopback and any(address in network for network in _LOOPBACK_NETWORKS):
                pass
            else:
                raise OutboundBlocked(f"出站策略：不去 {shown}（环回 / 未指定 / 链路本地 / 云元数据地址）")
        if enforce_allowlist and self.allowed_targets and not _in_allowlist(address, self.allowed_targets):
            raise OutboundBlocked(f"出站策略：{shown} 不在出站白名单里（OUTBOUND_ALLOWED_TARGETS）")


policy = OutboundPolicy(allowed_targets=settings.outbound_allowed_targets,
                        allow_loopback=settings.outbound_allow_loopback)
