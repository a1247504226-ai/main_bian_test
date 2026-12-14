## 频道 ID
#CHANNEL_ID = -1001976446916

import asyncio
from datetime import timezone, timedelta

from telethon import TelegramClient
from telethon.errors import FloodWaitError


# ============================================================
# Telegram 配置
# ============================================================

API_ID = 30069682
API_HASH = "0d169b2953d6fddb1c79a264f910df50"

# 必须和之前登录成功的 session 一致
SESSION_NAME = "telegram_monitor"

# 代理
PROXY_HOST = "127.0.0.1"
PROXY_PORT = 7897

# 频道 ID
CHANNEL_ID = -1001976446916

# 获取最近 10000 条
MESSAGE_LIMIT = 10000

# 输出文件
OUTPUT_FILE = "telegram_history1_10000.txt"


# ============================================================
# Telegram Client
# ============================================================

client = TelegramClient(
    SESSION_NAME,
    API_ID,
    API_HASH,

    proxy={
        "proxy_type": "http",
        "addr": PROXY_HOST,
        "port": PROXY_PORT,
    },

    connection_retries=5,
    retry_delay=3,
    timeout=20,
    auto_reconnect=True,

    # 不需要接收实时更新
    receive_updates=False,
)


# ============================================================
# UTC -> 上海时间
# ============================================================

SHANGHAI_TZ = timezone(timedelta(hours=8))


def to_shanghai(dt):

    if not dt:
        return ""

    return dt.astimezone(SHANGHAI_TZ).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


# ============================================================
# 获取历史消息
# ============================================================

async def get_history():

    print("=" * 70)
    print("开始获取 Telegram 历史消息")
    print("=" * 70)

    entity = await client.get_entity(CHANNEL_ID)

    channel_name = getattr(
        entity,
        "title",
        "未知频道"
    )

    print(f"频道：{channel_name}")
    print(f"数量：{MESSAGE_LIMIT}")
    print()

    # --------------------------------------------------------
    # 第一步：按默认顺序（最新 -> 最旧）抓最近 MESSAGE_LIMIT 条
    # 只保留 id / 时间 / 正文，避免把整个 Message 对象留在内存
    # --------------------------------------------------------

    records = []

    async for message in client.iter_messages(
        entity,
        limit=MESSAGE_LIMIT
    ):

        text = (message.message or "").strip()

        if not text:
            continue

        # 2026-12-10：提取 Telegram 引用/回复消息上下文。
        # reply_to 是 MessageReplyHeader：reply_to_msg_id / quote_text。
        # 被引用消息的原文稍后从「本批消息的 id→text 映射」里查，
        # 绝大多数引用都指向本批内的消息，零额外网络请求。
        _rt = getattr(message, "reply_to", None)
        _reply_id = getattr(_rt, "reply_to_msg_id", None) if _rt else None
        _quote = (getattr(_rt, "quote_text", None) or "").strip() if _rt else ""
        records.append(
            (message.id, message.date, text, _reply_id, _quote)
        )

        if len(records) % 100 == 0:
            print(f"已抓取：{len(records)} 条")

    # --------------------------------------------------------
    # 第二步：翻转为 旧 -> 新
    # --------------------------------------------------------

    records.reverse()

    # --------------------------------------------------------
    # 第三步：写入，每行前面带时间戳
    # --------------------------------------------------------

    # 先建立本批消息的 id → 正文映射，用于还原引用原文（零额外请求）
    id_to_text = {rid: rtext for rid, _date, rtext, _rq, _qt in records}
    missing_refs = set()

    with open(
        OUTPUT_FILE,
        "w",
        encoding="utf-8"
    ) as f:

        for message_id, date, text, reply_id, quote in records:

            stamp = to_shanghai(date)

            f.write("=" * 70 + "\n")

            for line in text.splitlines():

                f.write(f"[{stamp}] {line}\n")

            # 2026-12-10：引用信息单独一行，放在正文之后。
            # 格式：<!--REF reply_id|quote_text|ref_text -->
            # 回放会先剥掉这一行再解析正文，避免引用里的币名/方向污染信号。
            if reply_id:
                ref_text = id_to_text.get(reply_id, "")
                if not ref_text:
                    missing_refs.add(reply_id)
                # 转义：原文里的换行/竖线会被当成字段分隔，先替换掉
                _q = quote.replace("|", "｜").replace("\n", " ")
                _r = ref_text.replace("|", "｜").replace("\n", " ")
                f.write(
                    f"<!--REF {reply_id}|{_q}|{_r} -->\n"
                )

            f.write("\n")

    if missing_refs:
        print(f"提示：{len(missing_refs)} 条引用指向本批以外的消息，原文留空"
              f"（quote_text 仍保留）")

    print()
    print("=" * 70)
    print("历史消息获取完成")
    print("=" * 70)

    print(f"频道：{channel_name}")
    print(f"实际保存：{len(records)} 条")
    print(f"文件：{OUTPUT_FILE}")


# ============================================================
# Main
# ============================================================

async def main():

    try:

        print("正在连接 Telegram...")

        await client.start()

        print("Telegram 连接成功")
        print()

        await get_history()

    except FloodWaitError as e:

        print(
            f"Telegram 请求频繁，需要等待 {e.seconds} 秒"
        )

    except Exception as e:

        print()
        print("=" * 70)
        print("❌ 程序异常")
        print("=" * 70)

        print(
            f"错误类型：{type(e).__name__}"
        )

        print(
            f"错误：{e}"
        )

    finally:

        await client.disconnect()

        print()
        print("Telegram 已断开")


# ============================================================
# 使用 Telethon 自己的 Event Loop
# ============================================================

if __name__ == "__main__":

    client.loop.run_until_complete(main())
