"""出站访问策略（审计 SEC-12）：平台能替用户连到哪里。

平台本质上是带完整回显的出站探针：接口调试、测试连接、测试登录都按用户填的地址去连，再把响应
回给用户。拿到账号的人可以拿它去探内网、读云厂商的元数据服务（里面常常有临时凭证）。

口径：默认拒绝环回、未指定地址、链路本地（云元数据 169.254.169.254 在这里）和几个有固定地址的
云元数据服务；内网网段照常放行（内网部署的被测系统、业务库都在那里）；可选白名单，配了之后只放行
名单里的目标。策略挂在四个出口上：HTTP 会话的传输层、数据库连接、企微机器人、邮件 SMTP。
"""
import socket

import pytest
import requests

from app import models
from app.core import outbound
from app.core.db_client import DBClient
from app.core.exceptions import DBQueryError
from app.core.http_client import HttpClient
from app.core.outbound import OutboundBlocked, OutboundPolicy

REFUSED = [
    "127.0.0.1", "127.8.8.8", "::1",                      # 环回：平台自己、同机的其它服务
    "0.0.0.0", "::",                                       # 未指定地址
    "169.254.169.254", "169.254.0.7", "fe80::1",           # 链路本地：云元数据服务在这里
    "100.100.100.200",                                    # 阿里云的元数据服务
    "fd00:ec2::254",                                      # AWS 元数据服务的 IPv6 端点
]
ALLOWED = ["10.1.2.3", "192.168.1.106", "172.16.5.5", "172.31.255.254", "8.8.8.8", "114.114.114.114",
           "2400:3200::1"]


class TestRefusedByDefault:
    @pytest.mark.parametrize("host", REFUSED)
    def test_loopback_and_metadata_addresses(self, host):
        with pytest.raises(OutboundBlocked) as caught:
            OutboundPolicy().check(host, 80)

        assert "出站策略" in str(caught.value) and host in str(caught.value)

    @pytest.mark.parametrize("host", ALLOWED)
    def test_everything_else(self, host):
        OutboundPolicy().check(host, 80)

    @pytest.mark.parametrize("url", [
        "http://127.0.0.1:8001/api/health", "http://localhost/x", "http://169.254.169.254/latest/meta-data/",
        "http://[::1]:8000/", "https://0.0.0.0/", "http://100.100.100.200/latest/meta-data/",
    ])
    def test_urls(self, url):
        with pytest.raises(OutboundBlocked):
            OutboundPolicy().check_url(url)

    @pytest.mark.parametrize("url", ["http://10.0.0.8:8080/api", "https://8.8.8.8/", "http://[2400:3200::1]/x"])
    def test_allowed_urls(self, url):
        OutboundPolicy().check_url(url)

    @pytest.mark.parametrize("host", ["::ffff:127.0.0.1", "::ffff:169.254.169.254"])
    def test_ipv4_mapped_ipv6_spellings(self, host):
        """IPv4 映射的 IPv6 写法（::ffff:127.0.0.1）：按里面的 IPv4 判"""
        with pytest.raises(OutboundBlocked):
            OutboundPolicy().check(host, 80)

    def test_a_url_without_a_host(self):
        with pytest.raises(OutboundBlocked) as caught:
            OutboundPolicy().check_url("file:///etc/passwd")

        assert "地址" in str(caught.value)

    def test_loopback_can_be_explicitly_allowed_but_metadata_stays_refused(self):
        """同机上就跑着被测服务的部署可以放开环回；云元数据地址不在放开范围内"""
        policy = OutboundPolicy(allow_loopback=True)

        policy.check("127.0.0.1", 8001)
        with pytest.raises(OutboundBlocked):
            policy.check("169.254.169.254", 80)


def _resolving_to(*addresses):
    """让域名解析固定返回这些地址（不碰真实 DNS）"""
    return lambda host, port: [(ip, 0) for ip in addresses]


class TestNames:
    def test_a_name_that_resolves_to_a_refused_address(self, monkeypatch):
        monkeypatch.setattr(outbound, "_resolve", _resolving_to("169.254.169.254"))

        with pytest.raises(OutboundBlocked) as caught:
            OutboundPolicy().check("metadata.google.internal", 80)

        assert "metadata.google.internal" in str(caught.value) and "169.254.169.254" in str(caught.value)

    def test_one_refused_address_among_several_is_enough(self, monkeypatch):
        """域名不能用来绕：解析出一串地址时，有一个不该去就不去"""
        monkeypatch.setattr(outbound, "_resolve", _resolving_to("10.0.0.1", "10.0.0.2", "127.0.0.1"))

        with pytest.raises(OutboundBlocked):
            OutboundPolicy().check("sut.example.internal", 80)

    def test_a_name_that_resolves_to_allowed_addresses(self, monkeypatch):
        monkeypatch.setattr(outbound, "_resolve", _resolving_to("10.0.0.1", "10.0.0.2"))

        OutboundPolicy().check("sut.example.internal", 80)

    def test_a_name_that_does_not_resolve_is_left_to_the_connection_to_report(self, monkeypatch):
        """没配白名单时，解析不了的域名不在这里拦：连接自己会报「域名解析失败」，比我们的提示更准"""
        def nothing(host, port):
            raise socket.gaierror(8, "nodename nor servname provided")

        monkeypatch.setattr(outbound, "_resolve", nothing)

        OutboundPolicy().check("no-such-host.invalid", 80)


class TestAllowlist:
    POLICY = OutboundPolicy(allowed_targets=("10.20.0.0/16", "api.example.com"))

    def test_an_address_inside_the_list(self):
        self.POLICY.check("10.20.3.4", 443)

    def test_an_address_outside_the_list(self):
        """配了白名单，其余的一律不去——哪怕是公网地址、哪怕是内网网段"""
        for host in ("10.21.0.1", "8.8.8.8", "192.168.1.1"):
            with pytest.raises(OutboundBlocked) as caught:
                self.POLICY.check(host, 443)
            assert "白名单" in str(caught.value)

    def test_a_name_in_the_list(self):
        self.POLICY.check("api.example.com", 443)

    def test_a_name_not_in_the_list_whose_addresses_are(self, monkeypatch):
        monkeypatch.setattr(outbound, "_resolve", _resolving_to("10.20.0.9"))

        self.POLICY.check("sut.example.internal", 443)

    def test_a_name_not_in_the_list_that_does_not_resolve(self, monkeypatch):
        """配了白名单时解析不了就不去（连接也不会成功）"""
        def nothing(host, port):
            raise socket.gaierror(8, "nodename nor servname provided")

        monkeypatch.setattr(outbound, "_resolve", nothing)

        with pytest.raises(OutboundBlocked):
            self.POLICY.check("no-such-host.invalid", 443)

    def test_a_listed_name_is_still_resolved_and_a_refused_address_is_refused(self, monkeypatch):
        """名单里写着域名只免去「白名单匹配」；解析出来的地址照样要过默认拒绝那一档——不然一个指向
        云元数据地址的域名写进名单，等于直接放它进去"""
        monkeypatch.setattr(outbound, "_resolve", _resolving_to("169.254.169.254"))

        with pytest.raises(OutboundBlocked):
            OutboundPolicy(allowed_targets=("10.20.0.0/16", "sut.example.com")).check("sut.example.com", 80)

    def test_localhost_in_the_list_does_not_open_loopback(self, monkeypatch):
        monkeypatch.setattr(outbound, "_resolve", _resolving_to("127.0.0.1"))

        with pytest.raises(OutboundBlocked):
            OutboundPolicy(allowed_targets=("localhost",)).check("localhost", 6379)

    def test_a_listed_name_that_resolves_to_an_unlisted_address_is_allowed(self, monkeypatch):
        monkeypatch.setattr(outbound, "_resolve", _resolving_to("8.8.8.8"))

        OutboundPolicy(allowed_targets=("sut.example.com",)).check("sut.example.com", 443)

    def test_a_malformed_entry_does_not_blow_up_every_request(self, monkeypatch):
        """写坏的条目启动时就该被配置校验拦下；漏到这里也不让它把请求炸掉"""
        monkeypatch.setattr(outbound, "_resolve", _resolving_to("10.0.0.1"))

        with pytest.raises(OutboundBlocked) as caught:
            OutboundPolicy(allowed_targets=("10.0.0.0/8;192.168.0.0/16",)).check("10.0.0.1", 80)
        assert "白名单" in str(caught.value)

    def test_the_list_does_not_open_the_refused_addresses(self):
        with pytest.raises(OutboundBlocked):
            OutboundPolicy(allowed_targets=("0.0.0.0/0",)).check("169.254.169.254", 80)

    def test_the_list_is_parsed_from_settings(self):
        policy = OutboundPolicy.from_csv(" 10.20.0.0/16 , api.example.com, , ")

        assert policy.allowed_targets == ("10.20.0.0/16", "api.example.com")
        policy.check("api.example.com", 443)
        with pytest.raises(OutboundBlocked):
            policy.check("10.21.0.1", 443)


# ==================== 四个出口 ====================
def _stub_transport(monkeypatch, responses):
    """把传输层换成桩：记下要发的地址，按顺序回给定的响应（不发任何请求）"""
    sent = []

    def fake_send(self, request, **kwargs):
        sent.append(request.url)
        status, headers = responses.pop(0) if responses else (200, {})
        response = requests.Response()
        response.status_code = status
        response.headers.update(headers)
        response._content = b"{}"
        response.request = request
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
    return sent


@pytest.fixture()
def strict(monkeypatch):
    """进程里的策略换成默认口径（不放开环回、不设白名单）"""
    policy = OutboundPolicy()
    monkeypatch.setattr(outbound, "policy", policy)
    return policy


class TestHttpExit:
    @pytest.mark.parametrize("url", ["http://127.0.0.1:8001/api/health", "http://169.254.169.254/latest/meta-data/"])
    def test_refused_before_anything_is_sent(self, strict, monkeypatch, url):
        sent = _stub_transport(monkeypatch, [])
        client = HttpClient()

        with pytest.raises(OutboundBlocked):
            client.get(url)

        assert sent == []

    def test_requests_through_the_base_url_are_covered_too(self, strict, monkeypatch):
        sent = _stub_transport(monkeypatch, [])

        with pytest.raises(OutboundBlocked):
            HttpClient("http://127.0.0.1:8001").get("/api/health")

        assert sent == []

    def test_requests_sent_directly_on_the_session(self, strict, monkeypatch):
        """登录和验证码经 requests.Session 直发，不走 HttpClient 的 _request"""
        sent = _stub_transport(monkeypatch, [])
        client = HttpClient()

        with pytest.raises(OutboundBlocked):
            client.session.post("http://169.254.169.254/latest/meta-data/", json={})
        with pytest.raises(OutboundBlocked):
            client.session.get("http://[::1]/captcha")

        assert sent == []

    def test_allowed_addresses_reach_the_transport(self, strict, monkeypatch):
        sent = _stub_transport(monkeypatch, [(200, {})])

        HttpClient("http://10.0.0.8:8080").get("/api/users")

        assert sent == ["http://10.0.0.8:8080/api/users"]

    def test_a_redirect_to_a_refused_address_is_not_followed(self, strict, monkeypatch):
        sent = _stub_transport(monkeypatch, [(302, {"Location": "http://127.0.0.1:8001/secret"})])

        with pytest.raises(OutboundBlocked):
            HttpClient("http://10.0.0.8").get("/login")

        assert sent == ["http://10.0.0.8/login"]


class TestThroughTheApi:
    def test_test_db_to_loopback_tells_the_user_why(self, app_client, strict, monkeypatch):
        """"测试连接"填了环回地址：连接还没发起就被拦下，提示说的是出站策略，不是一句含糊的「连接失败」"""
        import pymysql

        connects = []
        monkeypatch.setattr(pymysql, "connect", lambda **kw: connects.append(kw))
        with app_client.factory() as db:
            env = models.Environment(name="本机库", base_url="http://sut", db_config={
                "host": "127.0.0.1", "port": 3306, "user": "u", "password": "p", "database": "d"})
            db.add(env)
            db.commit()
            env_id = env.id

        response = app_client.client.post(f"/api/environments/{env_id}/test-db")

        assert response.status_code == 200
        assert response.json()["ok"] is False
        assert "出站策略" in response.json()["message"]
        assert connects == []


class TestDatabaseExit:
    def test_a_refused_host_never_reaches_the_driver(self, strict, monkeypatch):
        import pymysql

        connects = []
        monkeypatch.setattr(pymysql, "connect", lambda **kw: connects.append(kw))
        client = DBClient("127.0.0.1", 3306, "root", "pw", "db")

        with pytest.raises(DBQueryError) as caught:
            client.connect()

        assert connects == []
        assert "出站策略" in str(caught.value)

    def test_an_allowed_host_reaches_the_driver(self, strict, monkeypatch):
        import pymysql

        connects = []
        monkeypatch.setattr(pymysql, "connect", lambda **kw: connects.append(kw) or object())
        client = DBClient("10.0.0.8", 3306, "root", "pw", "db")

        client.connect()

        assert [kw["host"] for kw in connects] == ["10.0.0.8"]


class TestWecomRedirect:
    def test_a_redirect_to_a_refused_address_is_not_followed(self, strict, monkeypatch):
        """企微机器人地址任何成员都能改。对方回 302 指向环回 / 云元数据地址时不能跟着去——
        requests 默认跟随重定向，所以它也要走挂了策略的会话"""
        from app.core.wecom import WeComRobot

        sent = _stub_transport(monkeypatch, [(302, {"Location": "http://169.254.169.254/latest/meta-data/"})])

        WeComRobot("http://10.0.0.8/hook").send_markdown("标题", "内容")     # 失败只记日志

        assert sent == ["http://10.0.0.8/hook"]


class TestNotificationExits:
    def test_a_wecom_robot_pointing_at_metadata_sends_nothing(self, strict, monkeypatch):
        from app.core.wecom import WeComRobot

        posts = []
        monkeypatch.setattr(requests, "post", lambda *a, **kw: posts.append(a))

        WeComRobot("http://169.254.169.254/latest/").send_markdown("标题", "内容")   # 失败只记日志

        assert posts == []

    def test_an_smtp_server_on_loopback_is_not_contacted(self, strict, monkeypatch):
        import smtplib

        from app.services import notifier

        made = []
        monkeypatch.setattr(smtplib, "SMTP", lambda host, port, timeout=None: made.append((host, port)))
        monkeypatch.setattr(smtplib, "SMTP_SSL", lambda host, port, timeout=None: made.append((host, port)))
        config = {"smtp_host": "127.0.0.1", "smtp_port": 465, "from_addr": "a@b.com",
                  "recipients": ["x@y.com"]}

        with pytest.raises(OutboundBlocked):
            notifier._send_email(config, "主题", "内容", success_event=False)   # 分发时会吞掉、只记日志

        assert made == []
