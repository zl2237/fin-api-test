"""业务错误（带 HTTP 语义的异常）。

现状是各处直接 `raise HTTPException(400, "字符串")`，「请求有误」「状态冲突」「前置条件
不满足」混在同一个 400 里（安全与质量审计 REL-14）。本模块是统一错误模型的起点：
路由层与数据访问层抛这里的异常，路由层按 status_code 转成 HTTP 响应。
完整的 `{code, message, details}` 响应结构与全局处理器见重构路线图批次 1、批次 6。
"""


class AppError(Exception):
    """业务规则不满足。message 面向用户，可直接作为接口的 detail。"""

    status_code: int = 400

    def __init__(self, message: str):
        super().__init__(message)

    @property
    def message(self) -> str:
        return str(self.args[0]) if self.args else ""


class ResourceInUseError(AppError):
    """要删除的对象仍被其它数据引用：先移走引用再删。

    与参数校验失败（400）区分开——调用方（前端、脚本）需要知道「东西被占用」
    而不是「请求写错了」。"""
    status_code = 409
