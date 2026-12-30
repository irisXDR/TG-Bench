"""Create a bot session in memory before any benchmark timings."""

import asyncio
import os
import sys


async def export_bot_session(client, token):
    already_authorized = await client.connect()
    try:
        if already_authorized:
            raise RuntimeError("expected a fresh in-memory session")
        bot = await client.sign_in_bot(token)
        if not bot.is_bot or bot.id != int(token.split(":", 1)[0]):
            raise RuntimeError("benchmark bot identity mismatch")
        return await client.export_session_string()
    finally:
        await client.disconnect()


async def main():
    from pyrogram import Client

    client = Client(
        "tg-bench-bot", api_id=int(os.environ["TG_API_ID"]), api_hash=os.environ["TG_API_HASH"],
        in_memory=True, no_updates=True,
    )
    session = await export_bot_session(client, sys.stdin.read())
    print(f"TG_BENCH_BOT_SESSION\t{session}", flush=True)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        print("Benchmark bot sign-in failed.", file=sys.stderr)
        sys.exit(1)
