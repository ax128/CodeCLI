"""Standalone WeChat QR login script.

Usage:
    python -m cli_orchestrator.weixin_login [--config config/codecli.json] [--channel user_weixin]
"""
from __future__ import annotations

import argparse
import asyncio
import sys


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="WeChat QR login for CodeCLI")
    parser.add_argument("--config", default="config/codecli.json", help="Config file path")
    parser.add_argument("--channel", default="user_weixin", help="WeChat channel name in config")
    args = parser.parse_args(argv)

    from .config import load_weixin_channel_config

    try:
        wx_cfg = load_weixin_channel_config(args.channel, args.config)
    except ValueError:
        wx_cfg = {"base_url": "https://ilinkai.weixin.qq.com"}

    asyncio.run(_login(args.config, args.channel, wx_cfg.get("base_url", "")))


async def _login(config_path: str, channel_name: str, base_url: str) -> None:
    from .weixin_auth import start_login, wait_for_login, render_qr_terminal, save_credentials_to_config

    print(f"正在获取微信登录二维码 (channel: {channel_name})...")
    result = await start_login(api_base_url=base_url)
    if not result.qrcode_token:
        print(f"错误: {result.message}")
        sys.exit(1)

    print(result.message)
    render_qr_terminal(result.qrcode_url)

    def on_status(s: str) -> None:
        if s == "scaned":
            print("已扫码，等待确认...")
        elif s == "refreshed":
            print("二维码已刷新，请重新扫描。")

    print("等待扫码...")
    login = await wait_for_login(
        result.qrcode_token,
        api_base_url=base_url,
        on_status=on_status,
    )

    if not login.connected:
        print(f"登录失败: {login.message}")
        sys.exit(1)

    print(login.message)
    save_credentials_to_config(
        config_path=config_path,
        channel_name=channel_name,
        token=login.bot_token,
        account_id=login.account_id,
        base_url=login.base_url,
    )
    print(f"凭据已保存到 {config_path}")
    print(f"  account_id: {login.account_id}")
    print(f"现在可以运行: python main.py weixin:{channel_name}")


if __name__ == "__main__":
    main()
