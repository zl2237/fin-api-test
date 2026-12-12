# 平台自己的业务库客户端（批次 2 收进 app/core；不依赖仓库外的任何本地模块）
import logging

import pymysql
from pymysql.cursors import DictCursor
from .exceptions import DBQueryError
from . import outbound

logger = logging.getLogger(__name__)

# 连接与读写超时（秒）。pymysql 默认 connect_timeout=10、读写不超时：
# 被测业务库一旦慢查询 / 锁等待 / 网络黑洞，执行线程会永久阻塞在 cursor.execute 上，
# 「终止」只在节点边界生效，也就终止不了。这里的目的是把「无限」变成「有界」，
# 所以读写上限取得宽（单个测试 SQL 跑几分钟仍可接受）；做成环境可配排在契约类型化那批。
CONNECT_TIMEOUT_SECONDS = 10
READ_TIMEOUT_SECONDS = 300
WRITE_TIMEOUT_SECONDS = 300


class DBClient:
    def __init__(self, host, port, user, password, database):
        """
        MySQL数据库客户端
        :param host: 数据库地址
        :param port: 端口
        :param user: 账号
        :param password: 密码
        :param database: 库名
        """
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.database = database
        self.conn = None

    def _ping_alive(self) -> bool:
        """
        心跳检测连接是否存活
        :return: True 存活 / False 已断开
        """
        if self.conn is None or not self.conn.open:
            return False
        try:
            # ping 探测，检查TCP连接有效性
            self.conn.ping(reconnect=False)
            return True
        except Exception:
            return False

    def connect(self):
        """
        【增强版】连接保活入口
        连接不存在 / 连接失效 → 重建连接
        """
        # 连接存在且存活，直接返回
        if self._ping_alive():
            return

        # 旧连接失效，先关闭
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass

        # 创建新连接
        try:
            outbound.policy.check(self.host, self.port)      # 环回 / 云元数据地址 / 白名单外：不去
            self.conn = pymysql.connect(
                host=self.host,
                port=self.port,
                user=self.user,
                password=self.password,
                database=self.database,
                cursorclass=DictCursor,
                autocommit=True,
                connect_timeout=CONNECT_TIMEOUT_SECONDS,
                read_timeout=READ_TIMEOUT_SECONDS,
                write_timeout=WRITE_TIMEOUT_SECONDS,
            )
            logger.info("数据库连接创建成功")
        except Exception as e:
            raise DBQueryError(sql="数据库连接", args=(), error_msg=str(e)) from e

    def query(self, sql: str, args=None):
        """
        查询多条记录
        :param sql: 查询sql
        :param args: sql占位参数
        :return: list[dict]
        """
        self.connect()
        assert self.conn is not None  # connect() 保证已建连或抛异常，收窄 None 分支
        # 无参数时必须传 None：pymysql 对非 None 的 args 会做 sql % args 格式化，
        # 字面量 %（如 LIKE '%'）会被误当占位符报 not enough arguments for format string
        eff_args = args or None
        logger.info(f"执行SQL查询:\n{sql}, args:{eff_args}")
        try:
            with self.conn.cursor() as cur:
                cur.execute(sql, eff_args)
                return cur.fetchall()
        except Exception as e:
            raise DBQueryError(sql=sql, args=tuple(args or ()), error_msg=str(e)) from e

    def query_one(self, sql: str, args=None):
        """
        查询单条记录
        :param sql: 查询sql
        :param args: sql占位参数
        :return: dict / None
        """
        rows = self.query(sql, args)
        return rows[0] if rows else None

    def execute(self, sql: str, args=None):
        """
        执行增删改语句
        :param sql: DML语句
        :param args: sql占位参数
        :return: 影响行数
        """
        self.connect()
        assert self.conn is not None  # connect() 保证已建连或抛异常，收窄 None 分支
        eff_args = args or None  # 同 query：字面量 % 防误格式化
        logger.info(f"执行SQL:\n{sql}, args:{eff_args}")
        try:
            with self.conn.cursor() as cur:
                return cur.execute(sql, eff_args)
        except Exception as e:
            raise DBQueryError(sql=sql, args=tuple(args or ()), error_msg=str(e)) from e

    def close(self):
        """关闭数据库连接"""
        if self.conn and self.conn.open:
            try:
                self.conn.close()
            except Exception:
                pass

    def __enter__(self):
        """支持with上下文进入"""
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """支持with上下文退出，自动关闭"""
        self.close()
