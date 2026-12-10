"""
密码加密/解密工具模块
使用 Fernet 对称加密保护敏感信息

密钥唯一真源：`/etc/claude-agent/encryption.key`
（路径可由 config.yaml → security.encryption_key_file 覆盖；
 dev 在 config_dev.yaml 指向本地文件，见该文件注释）

为什么不再读 ENCRYPTION_KEY 环境变量（2026-11-30 收敛，见 D-052）：
  1) 线上 lobeai 原先是 tmux pane 里手工 export 的**运行时状态**，不是配置：
     换 pane / 重启 tmux / 手工脚本都可能没有它，丢了只会在某条日志里留一行
     「无法获取加密密钥」——2026-11-30 14:36 已实证一次 gotify 通知静默丢失。
  2) /proc/<pid>/environ 只是启动快照，排障时甚至无法确认有没有注入。
  3) 环境变量会被每个子进程继承、出现在 /proc 里，泄露面比 0600 文件大。
  4) 同一把 key 的其它消费方（claude_agent systemd、scripts/run_cron.sh、
     scripts/cf_purge.py）都以该文件为真源，收敛后只剩一个来源、一处轮换点。

注意：本函数是 lobeai 侧唯一取 key 的入口。激活码 HMAC（ActivationCodeManager）、
口令/netapi 凭据（password_encryption 各函数）、gotify app_token（GotifyClient）都必须走这里，
不要各自读环境变量。
"""
import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from tools.ConfigManager import get_config

# 线上唯一真源（root:root 0600，由部署脚本/管理员放置）
DEFAULT_KEY_FILE = "/etc/claude-agent/encryption.key"


def key_file_path() -> Path:
    """密钥文件路径：config.yaml → security.encryption_key_file（缺省用 DEFAULT_KEY_FILE）"""
    return Path(str(get_config("security.encryption_key_file", DEFAULT_KEY_FILE) or DEFAULT_KEY_FILE))


def generate_encryption_key() -> str:
    """
    生成新的加密密钥
    :return: 加密密钥字符串
    """
    key = Fernet.generate_key()
    return key.decode()


def _key_help(path: Path) -> str:
    return (
        f"无法获取加密密钥：文件 {path} 不存在或不可读。\n"
        "这是本项目的唯一密钥来源（ENCRYPTION_KEY 环境变量已废弃，不再读取）。\n"
        "线上：确认 /etc/claude-agent/encryption.key 存在且 0600（root 可读）。\n"
        "本地 dev：在 config_dev.yaml → security.encryption_key_file 指向本地密钥文件，\n"
        "         没有就先生成一把（必须与线上同一把，否则密文解不开）：\n"
        f"  python -c \"from cryptography.fernet import Fernet;"
        f" print(Fernet.generate_key().decode())\" > {path} && chmod 600 {path}"
    )


def get_encryption_key() -> str:
    """
    获取加密密钥（只从密钥文件读，不再读环境变量）

    Returns:
        加密密钥（44 字符 base64 的 Fernet key）

    Raises:
        Exception: 文件缺失 / 不可读 / 内容非法
    """
    path = key_file_path()
    try:
        key = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise Exception(_key_help(path)) from None
    except OSError as e:  # 权限/路径错误
        raise Exception(f"无法读取加密密钥文件 {path}：{e}\n" + _key_help(path)) from None

    if not key:
        raise Exception(f"加密密钥文件 {path} 是空的。\n" + _key_help(path))

    # 早失败：非法密钥在 Fernet() 里才报错，错误信息对排障没帮助
    try:
        Fernet(key.encode())
    except (ValueError, TypeError) as e:
        raise Exception(
            f"加密密钥文件 {path} 内容不是合法的 Fernet 密钥（应为 44 字符 base64）：{e}"
        ) from None

    return key


def encrypt_password(password: str, key: str = None) -> str:
    """
    加密密码
    :param password: 明文密码
    :param key: 加密密钥（可选，默认从密钥文件读取）
    :return: 加密后的密码
    """
    if key is None:
        key = get_encryption_key()

    fernet = Fernet(key.encode())
    encrypted = fernet.encrypt(password.encode())
    return encrypted.decode()


def decrypt_password(encrypted_password: str, key: str = None) -> str:
    """
    解密密码
    :param encrypted_password: 加密的密码
    :param key: 加密密钥（可选，默认从密钥文件读取）
    :return: 明文密码
    """
    if key is None:
        key = get_encryption_key()

    fernet = Fernet(key.encode())
    try:
        decrypted = fernet.decrypt(encrypted_password.encode())
        return decrypted.decode()
    except InvalidToken:
        raise Exception("解密失败：密钥不正确或密码已损坏")


# 便捷函数：从环境变量读密文、用密钥文件里的 key 解密
def get_decrypted_password(env_var_name: str) -> str:
    """
    从环境变量读取密文并解密

    .env 由 tools.ConfigManager 在导入时 load_dotenv 加载，这里不再自己加载
    （2026-11-30 D-052：移除了 load_dotenv 依赖，避免「文件 + 环境变量」双来源）。
    :param env_var_name: 环境变量名（密文所在变量，如 DB_PASSWORD_ENCRYPTED）
    :return: 解密后的明文密码
    """
    encrypted_password = os.environ.get(env_var_name)

    if not encrypted_password:
        raise Exception(f"环境变量 {env_var_name} 未设置")

    return decrypt_password(encrypted_password)
