import os
import logging


class LoggerManager:
    """日志管理类：按 log_file 落到独立文件（logs/<log_file>）

    2026-12（D-141）：原实现所有实例共用 `getLogger("AppLogger")` 且只在第一个实例建
    handler，导致 20+ 处 `LoggerManager(log_file="xxx.log")` 全部写进第一个实例的文件
    （app.log），decisions 里按 `quota_query.log` / `usage_summary.log` / `api_key_stats.log`
    grep 的复查指标实际查不到东西。现在每个 log_file 一个独立 logger（无父级传播）。
    """

    def __init__(self, log_file="app.log"):
        self.log_dir = "logs"
        self.log_file = os.path.join("logs", log_file)
        self._ensure_log_dir()
        self.logger = self._setup_logger()

    def _ensure_log_dir(self):
        """确保日志文件夹存在"""
        if not os.path.exists(self.log_dir):
            os.makedirs(self.log_dir)

    def _setup_logger(self):
        """配置 logging 模块（每个日志文件一个 logger，互不干扰）"""
        logger_name = f"AppLogger.{os.path.basename(self.log_file)}"
        logger = logging.getLogger(logger_name)
        logger.setLevel(logging.INFO)
        # 不与父级 "AppLogger"/root 叠加，避免同一条日志被写两遍
        logger.propagate = False

        # 防止同一进程内重复添加处理器导致日志重复
        if not logger.handlers:
            file_handler = logging.FileHandler(self.log_file, encoding='utf-8')
            formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)

            # 同时在控制台输出
            console_handler = logging.StreamHandler()
            console_handler.setFormatter(formatter)
            logger.addHandler(console_handler)

        return logger

    def info(self, message):
        self.logger.info(message)

    def error(self, message):
        self.logger.error(message)

    def warning(self, message):
        self.logger.warning(message)
