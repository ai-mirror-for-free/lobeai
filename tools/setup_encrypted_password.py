"""
密码加密设置工具
用于生成/读取加密密钥、加密密码

密钥唯一真源：密钥文件（默认 /etc/claude-agent/encryption.key，
可由 config.yaml → security.encryption_key_file 覆盖）。

2026-11-30（D-052）：不再读 ENCRYPTION_KEY 环境变量，也不再打印 `export ...` 提示，
否则「文件 + 环境变量」两个来源会重新长出来。
"""
import os
import sys
from pathlib import Path

from tools.password_encryption import (
    encrypt_password,
    generate_encryption_key,
    key_file_path,
)


def _read_key(path: Path) -> str | None:
    try:
        key = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return key or None


def _write_key(path: Path, key: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(key + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def main():
    print("=== 密码加密设置工具 ===\n")

    path = key_file_path()
    print(f"密钥文件：{path}\n")
    existing_key = _read_key(path)

    if existing_key:
        print(f"检测到密钥文件中有密钥: {existing_key[:20]}...")
        print("\n请选择密钥来源:")
        print("1. 使用现有密钥")
        print("2. 生成新密钥（覆盖密钥文件，所有密文都要重新加密）")
        choice = input("请输入选项 (1/2): ").strip()

        if choice == "1":
            key = existing_key
        elif choice == "2":
            key = generate_encryption_key()
            _write_key(path, key)
            print(f"\n已写入新密钥: {path}（0600）")
            print("注意: 需要重新加密 .env / config.yaml 里所有密文")
        else:
            print("无效选项，退出")
            sys.exit(1)
    else:
        key = generate_encryption_key()
        _write_key(path, key)
        print(f"密钥文件不存在，已生成并写入: {path}（0600）")

    # 加密多个密码
    passwords_to_encrypt = [
        ("ADMIN_PASSWORD_ENCRYPTED", "管理后台登录密码"),
        ("DB_PASSWORD_ENCRYPTED", "数据库密码"),
        ("NEWAPI_PASSWORD_ENCRYPTED", "New API 密码"),
        ("CF_ACCESS_CLIENT_SECRET_ENCRYPTED", "Cloudflare Access Service Token Secret"),
    ]

    print("\n请输入要加密的密码（直接回车跳过）：\n")

    encrypted_results = {}

    for env_var, desc in passwords_to_encrypt:
        password = input(f"{desc}: ").strip()

        if password:
            encrypted_password = encrypt_password(password, key)
            encrypted_results[env_var] = encrypted_password
            print("  ✓ 已加密\n")

    # 显示结果
    if encrypted_results:
        print("\n" + "=" * 50)
        print("=== 加密结果（写入 .env / config.yaml 的密文）===")
        print("=" * 50)

        for env_var, encrypted_value in encrypted_results.items():
            print(f"\n{env_var}={encrypted_value}")

        # 验证解密
        from tools.password_encryption import decrypt_password

        print("\n" + "=" * 50)
        print("=== 验证解密 ===")
        print("=" * 50)

        for env_var, encrypted_value in encrypted_results.items():
            try:
                decrypt_password(encrypted_value, key)
                print(f"{env_var}: ✓ 解密成功")
            except Exception as e:  # noqa: BLE001
                print(f"{env_var}: ✗ 解密失败 - {e}")

        print("\n" + "=" * 50)
        print("=== 部署说明 ===")
        print("=" * 50)
        print("\n密钥不放 .env、不进 yaml，只在密钥文件里：")
        print(f"  {path}   # 0600，root 可读")
        print("\n把上面的 *ENCRYPTED 密文写进 .env（或 config.yaml）即可，")
        print("服务启动/调用时按需从密钥文件读 key 解密。")
        print("\n离线校验（不启动服务）：")
        print("  cd /root/lobeai && PYTHONPATH=. python -c \\")
        print("    'from tools.password_encryption import get_encryption_key;"
              " print(len(get_encryption_key()))'")
    else:
        print("\n未输入任何密码，设置取消")


if __name__ == "__main__":
    main()
