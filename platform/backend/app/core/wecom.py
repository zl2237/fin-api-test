# 平台自己的企微通知客户端（批次 2 收进 app/core；不依赖仓库外的任何本地模块）
from typing import Any

import logging


from . import outbound
from .http_client import guarded_session

logger = logging.getLogger(__name__)


class WeComRobot:
    def __init__(self, webhook: str):
        self.webhook = webhook

    def send_markdown(self, title: str, content: str):
        """发送markdown消息"""
        payload: dict[str, Any] = {
            "msgtype": "markdown",
            "markdown": {
                "title": title,
                "content": content
            }
        }
        try:
            outbound.policy.check_url(self.webhook)
            resp = guarded_session().post(self.webhook, json=payload, timeout=10)
            logger.info(f"企微推送响应：{resp.text}")
            return resp.json()
        except Exception as e:
            logger.error(f"企微消息推送失败：{str(e)}")
