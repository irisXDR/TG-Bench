#!/usr/bin/env python3
"""TG-Bench live upload/download adapter for miniproto.

CLI: <bot|premium> <upload|download> <absolute-path> <message-id>
Environment: TG_API_ID, TG_API_HASH, TG_SESSION, TG_DC_ID, TG_ACCOUNT_ID,
TG_BENCH_CHAT_ID, TG_PEER_HASH. Never prints credentials, sessions or raw env.
"""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

CHANNEL_MARK = 1000000000000


async def phase(name: str) -> None:
    print(f"TG_BENCH_PHASE\t{name}", flush=True)
    if await asyncio.to_thread(sys.stdin.buffer.read, 1) != b"\n":
        raise RuntimeError("benchmark phase not acknowledged")


def decode_chat(marked_id):
    if marked_id > -CHANNEL_MARK:
        return "chat", -marked_id
    return "channel", -marked_id - CHANNEL_MARK


def fail_identity():
    sys.stderr.write("benchmark identity mismatch\n")
    sys.exit(3)


async def bench():
    from miniproto.client import Client
    from miniproto.config import ClientConfig
    from miniproto.raw import functions, types
    from miniproto.session.storage import InMemorySessionStorage
    from miniproto.types import Peer

    account_kind, direction, file_path, message_id = sys.argv[1], sys.argv[2], Path(sys.argv[3]), int(sys.argv[4])
    if not file_path.is_absolute():
        raise RuntimeError("path must be absolute")
    if direction == "upload" and message_id != 0:
        raise RuntimeError("message id must be zero on upload")
    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    session = os.environ["TG_SESSION"]
    dc_id = int(os.environ.get("TG_DC_ID", "2"))
    account_id = int(os.environ["TG_ACCOUNT_ID"])
    chat_id = int(os.environ["TG_BENCH_CHAT_ID"])
    peer_hash = int(os.environ.get("TG_PEER_HASH", "0"))
    kind, bare = decode_chat(chat_id)

    config = ClientConfig(api_id=api_id, api_hash=api_hash, session_storage=InMemorySessionStorage(), dc_id=dc_id)
    client = Client(config)
    await client.import_session_string(session, format="pyrogram")

    async with client:
        me = await client.get_me(refresh=True)
        expected_bot = account_kind == "bot"
        expected_premium = account_kind == "premium"
        if me.id != account_id or me.is_bot != expected_bot or me.is_premium != expected_premium:
            fail_identity()

        peer = Peer(bare, "chat" if kind == "chat" else "channel", None if kind == "chat" else peer_hash)

        if direction == "upload":
            await phase("ready")
            start = time.perf_counter()
            message = await client.send_file(peer, file_path)
            elapsed_s = time.perf_counter() - start
            await phase("done")
            out_id = int(message.id)
            if out_id <= 0:
                raise RuntimeError("missing or nonpositive message id")
            media_dc = getattr(getattr(message, "media", None), "dc_id", None)
        else:
            input_message = types.InputMessageID(id=message_id)
            if kind == "channel":
                request = functions.ChannelsGetMessages(
                    channel=types.InputChannel(channel_id=bare, access_hash=peer_hash), id=(input_message,)
                )
            else:
                request = functions.MessagesGetMessages(id=(input_message,))
            result = await client.invoke(request)
            raw_messages = list(getattr(result, "messages", ()) or ())
            target = None
            for raw in raw_messages:
                if getattr(raw, "id", None) == message_id and hasattr(raw, "media"):
                    target = raw
                    break
            if target is None:
                raise RuntimeError("looked-up message is missing")
            media = getattr(target, "media", None)
            if not isinstance(media, types.MessageMediaDocument):
                raise RuntimeError("looked-up message is not a document")
            peer_id = getattr(target, "peer_id", None)
            if kind == "chat":
                if getattr(peer_id, "chat_id", None) != bare:
                    raise RuntimeError("message peer mismatch")
            elif getattr(peer_id, "channel_id", None) != bare:
                raise RuntimeError("message peer mismatch")
            document = getattr(media, "document", None)
            media_dc = getattr(document, "dc_id", None)

            await phase("ready")
            start = time.perf_counter()
            await client.download_media(media, file_path)
            elapsed_s = time.perf_counter() - start
            await phase("done")
            out_id = message_id
            if not file_path.exists():
                raise RuntimeError("download did not produce a file")

    row = {
        "elapsed_s": elapsed_s,
        "message_id": out_id,
        "flood_waits": None,
        "media_dc": media_dc if isinstance(media_dc, int) and media_dc > 0 else None,
    }
    sys.stdout.write("TG_BENCH_RESULT\t" + json.dumps(row) + "\n")
    return 0


def main():
    if len(sys.argv) != 5 or sys.argv[1] not in ("bot", "premium") or sys.argv[2] not in ("upload", "download"):
        sys.stderr.write("usage: tgbench-miniproto <bot|premium> <upload|download> <absolute-path> <message-id>\n")
        return 2
    try:
        from miniproto import event_loop

        return event_loop.run(bench())
    except SystemExit:
        raise
    except Exception as error:
        sys.stderr.write(f"{type(error).__name__}: {error}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
