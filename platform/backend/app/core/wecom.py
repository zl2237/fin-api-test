# 来自仓库根目录的共享模块（重构路线图批次 2：拆仓后平台与遗留 pytest 框架各留一份，互不依赖）
from typing import Any

import logging

import requests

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
            resp = requests.post(self.webhook, json=payload, timeout=10)
            logger.info(f"企微推送响应：{resp.text}")
            return resp.json()
        except Exception as e:
            logger.error(f"企微消息推送失败：{str(e)}")
