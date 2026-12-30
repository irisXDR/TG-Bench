import unittest
from types import SimpleNamespace as Ns
from unittest.mock import AsyncMock, Mock

from resolve_group import resolve


class Chat(Ns):
    pass


class Channel(Ns):
    pass


class InputPeerChannel(Ns):
    pass


def request(method):
    return lambda **kwargs: Ns(method=method, **kwargs)


RAW = Ns(
    functions=Ns(
        messages=Ns(GetChats=request("groups"), GetPinnedDialogs=request("pinned")),
        channels=Ns(GetChannels=request("channels")),
    ),
    types=Ns(Chat=Chat, Channel=Channel, InputChannel=Ns, InputPeerChannel=InputPeerChannel),
)
SUPERGROUP = -1_000_000_000_078


class GroupResolutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_basic_group_is_verified_without_a_hash(self):
        client = Ns(invoke=AsyncMock(return_value=Ns(chats=[
            Chat(id=78, left=False, deactivated=False, migrated_to=None),
        ])))
        self.assertEqual(await resolve(client, RAW, -78, bot=True), 0)
        self.assertEqual(client.invoke.await_args.args[0].id, [78])

    async def test_bot_uses_zero_hash_for_lookup_and_keeps_returned_full_hash(self):
        client = Ns(invoke=AsyncMock(return_value=Ns(chats=[
            Channel(id=78, left=False, megagroup=True, min=False, access_hash=-432),
        ])))
        self.assertEqual(await resolve(client, RAW, SUPERGROUP, bot=True), -432)
        req = client.invoke.await_args.args[0]
        self.assertEqual((req.id[0].channel_id, req.id[0].access_hash), (78, 0))

        client.invoke.return_value.chats[0].min = True
        self.assertEqual(await resolve(client, RAW, SUPERGROUP, bot=True), 0)

    async def test_premium_resolves_archived_group_using_its_own_dialogs(self):
        async def dialogs(*, chat_list):
            if chat_list == 1:
                yield Ns(chat=Ns(id=SUPERGROUP))

        client = Ns(
            invoke=AsyncMock(side_effect=[
                Ns(chats=[]), Ns(chats=[]),
                Ns(chats=[Channel(id=78, left=False, megagroup=True, min=False, access_hash=654)]),
            ]),
            get_dialogs=Mock(side_effect=dialogs),
            resolve_peer=AsyncMock(return_value=InputPeerChannel(channel_id=78, access_hash=654)),
        )
        self.assertEqual(await resolve(client, RAW, SUPERGROUP, bot=False), 654)
        self.assertEqual([call.kwargs["chat_list"] for call in client.get_dialogs.call_args_list], [0, 1])
        self.assertEqual(client.invoke.await_args.args[0].id[0].access_hash, 654)

    async def test_inaccessible_or_wrong_group_never_resolves(self):
        client = Ns(invoke=AsyncMock(return_value=Ns(chats=[
            Channel(id=78, left=True, megagroup=True, min=False, access_hash=123),
            Channel(id=80, left=False, megagroup=True, min=False, access_hash=456),
        ])))
        with self.assertRaises(LookupError):
            await resolve(client, RAW, SUPERGROUP, bot=True)
