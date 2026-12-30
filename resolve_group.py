"""Resolve group capabilities with each account before the timed benchmark."""

import asyncio
import os
import sys


def channel_hash(chats, channel_id, channel_type, *, bot):
    for chat in chats:
        if (isinstance(chat, channel_type) and chat.id == channel_id
                and chat.megagroup and not chat.left):
            if chat.access_hash and not chat.min:
                return chat.access_hash
            if bot:
                # MTProto documents zero as the fallback for bots without a full hash.
                return 0
    return None


async def resolve(client, raw, chat_id, bot):
    if chat_id > -1_000_000_000_000:
        bare = -chat_id
        result = await client.invoke(raw.functions.messages.GetChats(id=[bare]))
        for chat in result.chats:
            if (isinstance(chat, raw.types.Chat) and chat.id == bare
                    and not chat.left and not chat.deactivated and chat.migrated_to is None):
                return 0
        raise LookupError("basic group is unavailable")

    bare = -chat_id - 1_000_000_000_000
    if bot:
        result = await client.invoke(raw.functions.channels.GetChannels(
            id=[raw.types.InputChannel(channel_id=bare, access_hash=0)],
        ))
        value = channel_hash(result.chats, bare, raw.types.Channel, bot=True)
        if value is not None:
            return value
        raise LookupError("supergroup is unavailable to the bot")

    # The user must resolve its own hash; a bot's hash is not transferable.
    for folder in (0, 1):
        pinned = await client.invoke(raw.functions.messages.GetPinnedDialogs(folder_id=folder))
        value = channel_hash(pinned.chats, bare, raw.types.Channel, bot=False)
        if value is not None:
            return value
    for folder in (0, 1):
        async for dialog in client.get_dialogs(chat_list=folder):
            if dialog.chat.id == chat_id:
                peer = await client.resolve_peer(chat_id)
                if (isinstance(peer, raw.types.InputPeerChannel) and peer.channel_id == bare
                        and peer.access_hash):
                    # Check the resolved type and membership before using the capability.
                    result = await client.invoke(raw.functions.channels.GetChannels(
                        id=[raw.types.InputChannel(channel_id=bare, access_hash=peer.access_hash)],
                    ))
                    value = channel_hash(result.chats, bare, raw.types.Channel, bot=False)
                    if value is not None:
                        return value
                break
    raise LookupError("supergroup not found in the Premium account's dialogs")


async def main(mode):
    from pyrogram import Client, raw

    bot = mode == "bot"
    async with Client(
        "tg-bench-resolver", api_id=int(os.environ["TG_API_ID"]), api_hash=os.environ["TG_API_HASH"],
        session_string=os.environ["TG_SESSION"], in_memory=True, no_updates=True,
    ) as client:
        me = await client.get_me()
        if (me.id != int(os.environ["TG_ACCOUNT_ID"]) or bool(me.is_bot) != bot
                or (not bot and not me.is_premium)):
            raise LookupError("benchmark identity mismatch")
        peer_hash = await resolve(client, raw, int(os.environ["TG_BENCH_CHAT_ID"]), bot)
    print(f"TG_BENCH_PEER\t{peer_hash}", flush=True)


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2 or sys.argv[1] not in ("bot", "premium"):
            sys.exit(2)
        asyncio.run(main(sys.argv[1]))
    except Exception:
        # An RPC failure may contain private group or session data.
        print("Benchmark group resolution failed.", file=sys.stderr)
        sys.exit(1)
