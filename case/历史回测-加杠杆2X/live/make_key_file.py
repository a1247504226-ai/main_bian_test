#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成主网凭据文件（.env.subaccount），权限 600，**不打印密钥内容**。

主网真实下单用的 API Key 必须来自受保护的文件，不能写进 config.json、不能进 git。
本脚本交互式读取 Key/Secret，写入目标文件并设权限 600。

用法：
    python3 make_key_file.py                    # 默认写 ./.env.subaccount
    python3 make_key_file.py /path/to/.env.subaccount
"""
import os
import stat
import sys

TEMPLATE = """# 主网真实下单凭据 —— 请勿提交进 git
# 生成方式：python3 make_key_file.py
# 权限：600（仅属主可读写）
BINANCE_API_KEY={key}
BINANCE_API_SECRET={secret}
"""


def _ask(prompt):
    try:
        import getpass
        return getpass.getpass(prompt).strip()
    except Exception:
        return input(prompt).strip()


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.abspath(__file__)), ".env.subaccount")
    if os.path.exists(path):
        ans = _ask(f"{path} 已存在，覆盖？输入 y 确认: ")
        if ans.strip().lower() != "y":
            print("已取消，未改动。")
            return 1

    print("请输入**币安 U 本位合约 API** 的 Key 与 Secret。")
    print("（主网 Key 与测试网 Key 不同，别混用；仅交易权限，不要开提现权限）")
    key = _ask("API Key    : ")
    secret = _ask("API Secret : ")
    if not key or not secret:
        print("[错误] Key / Secret 不能为空。")
        return 1

    with open(path, "w", encoding="utf-8") as f:
        f.write(TEMPLATE.format(key=key, secret=secret))
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)      # 600
    except OSError:
        pass
    # 只回显掩码，不回显完整密钥
    masked = key[:4] + "*" * max(0, len(key) - 8) + key[-4:] if len(key) > 8 else "****"
    print(f"已写入 {path}（权限 600）")
    print(f"Key 掩码: {masked}")
    print("接着在 config.json 的 exchange 段设置：")
    print('    "key_file": "%s"' % path)
    print('    "testnet": false, "allow_mainnet": true, "enabled": true')
    return 0


if __name__ == "__main__":
    sys.exit(main())
