import os
import psycopg2
from dotenv import load_dotenv
from tools.LoggerManager import LoggerManager
from tools.password_encryption import get_decrypted_password
from tools.ConfigManager import get_env, get_config

class DatabaseManager:
    """管理 PostgreSQL 数据库的操作类

    默认连接只读默认 DB_* env。多 NewAPI 实例 (如 LOCAL 副本) 需调用方显式传
    db_host/db_port/db_user/db_password override;本类不自动读 DB_*_LOCAL env
    (否则会污染同进程内所有 NewApiDatabaseManager() 调用, 例如 ActivationCodeManager)。
    """

    def __init__(self, env_path=".env", db_name=None,
                 db_host=None, db_port=None, db_user=None, db_password=None):
        load_dotenv(env_path)
        # 默认 env, 任一字段可被显式参数 override
        self.host = db_host or get_env("DB_HOST", "localhost")
        self.port = db_port or get_env("DB_PORT", "5432")
        self.user = db_user or get_env("DB_USERNAME")
        # 密码: 显式传入的 password 直接用 (不二次解密); 否则用默认密文 env
        if db_password is not None:
            self.password = db_password
        else:
            self.password = get_decrypted_password("DB_PASSWORD_ENCRYPTED")
        self.dbname = db_name or get_config("database.db_name", "oneapi")
        self.conn = None
        self.logger = LoggerManager()

    def connect(self):
        """建立数据库连接"""
        try:
            self.conn = psycopg2.connect(
                host=self.host,
                port=self.port,
                user=self.user,
                password=self.password,
                dbname=self.dbname,
                # 必须设：否则地址不可达时会卡在 TCP 超时，把 FastAPI 事件循环堵死
                connect_timeout=8,
            )
            self.logger.info("数据库连接成功")
        except Exception as e:
            self.logger.error(f"连接数据库失败: {e}")
            self.conn = None

    def disconnect(self):
        """关闭数据库连接"""
        if self.conn:
            self.conn.close()
            self.logger.info("数据库连接已关闭")

    def execute_query(self, sql, params=None):
        """执行查询语句 (SELECT)"""
        if not self.conn:
            self.connect()
            if not self.conn:
                return None

        try:
            with self.conn.cursor() as cur:
                cur.execute(sql, params)
                results = cur.fetchall()
                return results
        except Exception as e:
            self.logger.error(f"查询执行失败: {e}")
            return None

    def execute_command(self, sql, params=None):
        """执行更新语句 (INSERT, UPDATE, DELETE)"""
        if not self.conn:
            self.connect()
            if not self.conn:
                return False

        try:
            with self.conn.cursor() as cur:
                cur.execute(sql, params)
                self.conn.commit()
                self.logger.info("命令执行成功")
                return True
        except Exception as e:
            self.logger.error(f"命令执行失败: {e}")
            self.conn.rollback()
            return False
        

class NewApiDatabaseManager(DatabaseManager):
    """管理 new-api 数据库的操作类

    默认连默认 NewAPI 的 oneapi 库。LOCAL 副本需调用方显式传 db_host 等 override,
    不自动读 DB_*_LOCAL env (原因见 DatabaseManager docstring)。
    """
    def __init__(self, env_path=".env", db_name=None,
                 db_host=None, db_port=None, db_user=None, db_password=None):
        super().__init__(
            env_path, db_name,
            db_host=db_host, db_port=db_port,
            db_user=db_user, db_password=db_password,
        )


class ActivationDatabaseManager(DatabaseManager):
    """lobeai 自建业务库（激活码 / 门户用户表）管理器

    2026-12-13 起 `activation_codes` / `activation_code_revocations` /
    `users_center` 从 new-api 的 oneapi 库迁到独立库 `lobeai`
    （deploy/decisions/decisions.md D-111）。

    - 库名读 `activation_db.db_name`（缺省 "lobeai"）；
    - host/port/user/password 继续复用 `database.*` 与 `DB_*` env（同一 PG 实例）；
    - 与 `NewApiDatabaseManager` 分开的**唯一**理由：这些表是我们自己的营收凭证，
      不能被 new-api 的库级备份/重建/版本升级连带影响。

    调用方一律显式构造本类，不要再用 `NewApiDatabaseManager()` 查激活码表——
    A 端切换后 oneapi 里那几张表会被删，查错连接会直接报 relation does not exist。
    """
    def __init__(self, env_path=".env", db_name=None,
                 db_host=None, db_port=None, db_user=None, db_password=None):
        super().__init__(
            env_path,
            db_name or get_config("activation_db.db_name", "lobeai"),
            db_host=db_host, db_port=db_port,
            db_user=db_user, db_password=db_password,
        )
