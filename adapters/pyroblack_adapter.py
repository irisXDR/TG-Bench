"""TG-Bench PyroBlack adapter. CLI: <bot|premium> <upload|download> <abs-path> <message-id>."""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

from pyrogram import Client, raw


async def phase(name: str) -> None:
    print(f"TG_BENCH_PHASE\t{name}", flush=True)
    if await asyncio.to_thread(sys.stdin.buffer.read, 1) != b"\n":
        raise RuntimeError("benchmark phase not acknowledged")


def usage() -> None:
    print("usage: <bot|premium> <upload|download> <absolute-path> <message-id>", file=sys.stderr)
    sys.exit(2)


def identity_mismatch() -> None:
    print("benchmark identity mismatch", file=sys.stderr)
    sys.exit(3)


def env_int(name: str) -> int:
    raw_value = os.environ.get(name)
    if raw_value is None:
        raise RuntimeError(f"missing {name}")
    return int(raw_value)


class BenchClient(Client):
    bench_chat_id: int = 0
    bench_basic: bool = True
    bench_bare: int = 0
    bench_peer_hash: int = 0

    async def resolve_peer(self, peer_id):
        if isinstance(peer_id, int) and peer_id == self.bench_chat_id:
            if self.bench_basic:
                return raw.types.InputPeerChat(chat_id=self.bench_bare)
            return raw.types.InputPeerChannel(
                channel_id=self.bench_bare, access_hash=self.bench_peer_hash
            )
        return await super().resolve_peer(peer_id)


async def run() -> None:
    args = sys.argv[1:]
    if len(args) != 4:
        usage()
    mode, direction = args[0], args[1]
    if mode not in ("bot", "premium") or direction not in ("upload", "download"):
        usage()
    path = Path(args[2])
    if not path.is_absolute():
        raise RuntimeError("path must be absolute")
    message_id = int(args[3])
    if direction == "upload" and message_id != 0:
        raise RuntimeError("message id must be zero on upload")

    api_id = env_int("TG_API_ID")
    api_hash = os.environ.get("TG_API_HASH")
    if not api_hash:
        raise RuntimeError("missing TG_API_HASH")
    session_string = os.environ.get("TG_SESSION")
    if not session_string:
        raise RuntimeError("missing TG_SESSION")
    account_id = env_int("TG_ACCOUNT_ID")
    chat_id = env_int("TG_BENCH_CHAT_ID")
    peer_hash = env_int("TG_PEER_HASH")

    basic = chat_id > -1_000_000_000_000
    bare = -chat_id if basic else -chat_id - 1_000_000_000_000

    async with BenchClient(
        "tg-bench",
        api_id=api_id,
        api_hash=api_hash,
        session_string=session_string,
        in_memory=True,
        no_updates=True,
    ) as client:
        client.bench_chat_id = chat_id
        client.bench_basic = basic
        client.bench_bare = bare
        client.bench_peer_hash = peer_hash

        me = await client.get_me()
        if me.id != account_id or bool(me.is_bot) != (mode == "bot"):
            identity_mismatch()
        if mode == "premium" and not me.is_premium:
            identity_mismatch()

        if direction == "upload":
            await phase("ready")
            start = time.monotonic()
            message = await client.send_document(chat_id, str(path), disable_notification=True)
            elapsed_s = time.monotonic() - start
            await phase("done")
            if message is None or message.id is None or message.id <= 0:
                raise RuntimeError("missing message id")
        else:
            message = await client.get_messages(chat_id, message_id, replies=0)
            if message is None or getattr(message, "id", None) != message_id:
                raise RuntimeError("message not found")
            if message.chat is None or message.chat.id != chat_id:
                raise RuntimeError("message peer mismatch")
            if message.document is None:
                raise RuntimeError("message media is not a document")
            await phase("ready")
            start = time.monotonic()
            saved = await client.download_media(message, file_name=str(path))
            elapsed_s = time.monotonic() - start
            await phase("done")
            if saved is None:
                raise RuntimeError("download returned no file")

        row = {
            "elapsed_s": elapsed_s,
            "message_id": message.id,
            "flood_waits": None,
            "media_dc": None,
        }
        print("TG_BENCH_RESULT\t" + json.dumps(row))


def main() -> None:
    try:
        asyncio.run(run())
    except SystemExit:
        raise
    except Exception as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
