"""Lobby and table chat hide a blocked player's text from the person who blocked them."""

import json

import pytest
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.urls import reverse

from accounts.models import Block
from chat.models import Chat, Message
from chat.services import BLOCKED_PLAYER_MESSAGE, get_lobby_chat
from fools.services import create_lobby, join_lobby
from Fools_Arena.routing import websocket_application


def _lobby_with_line(host, guest, text="secret table talk"):
    lobby = create_lobby(host, "Block chat", is_private=False, max_players=4)
    join_lobby(lobby, guest)
    chat = get_lobby_chat(lobby)
    message = Message.objects.create(sender=guest, chat=chat, content=text)
    return lobby, chat, message


def _communicator(path, user):
    communicator = WebsocketCommunicator(websocket_application, path)
    communicator.scope["user"] = user
    return communicator


@pytest.mark.django_db
def test_blocker_sees_a_system_line_and_others_see_the_text(
    api_client, test_user, second_user
):
    """The stored text stays. Only the reader who blocked the sender sees the notice."""
    lobby, chat, message = _lobby_with_line(test_user, second_user)
    Block.objects.create(blocker=test_user, blocked=second_user)

    api_client.force_login(test_user)
    hidden = api_client.get(reverse("api-lobby-messages", args=[lobby.id]))
    assert hidden.status_code == 200
    assert hidden.data[0]["content"] == BLOCKED_PLAYER_MESSAGE
    assert hidden.data[0]["kind"] == Message.KIND_SYSTEM
    assert "secret table talk" not in str(hidden.data)

    api_client.force_login(second_user)
    visible = api_client.get(reverse("api-lobby-messages", args=[lobby.id]))
    assert visible.data[0]["content"] == "secret table talk"
    assert visible.data[0]["kind"] == Message.KIND_USER

    message.refresh_from_db()
    assert message.content == "secret table talk"
    assert message.kind == Message.KIND_USER
    assert chat.is_lobby is True


@pytest.mark.django_db
def test_block_is_one_way_and_does_not_stop_lobby_posts(
    api_client, test_user, second_user
):
    """The blocked player still posts, and still sees the other person's lines."""
    lobby, _chat, _message = _lobby_with_line(test_user, second_user, "from guest")
    Block.objects.create(blocker=test_user, blocked=second_user)
    Message.objects.create(
        sender=test_user,
        chat=get_lobby_chat(lobby),
        content="from host",
    )

    api_client.force_login(second_user)
    posted = api_client.post(
        reverse("api-lobby-messages", args=[lobby.id]),
        {"content": "still allowed"},
        format="json",
    )
    assert posted.status_code == 201
    assert posted.data["content"] == "still allowed"

    history = api_client.get(reverse("api-lobby-messages", args=[lobby.id]))
    texts = [row["content"] for row in history.data]
    assert "from host" in texts
    assert "from guest" in texts
    assert "still allowed" in texts


@pytest.mark.django_db
def test_system_notice_from_a_blocked_player_stays_visible(
    api_client, test_user, second_user
):
    """A settings notice is not rewritten just because its author is blocked."""
    lobby, chat, _message = _lobby_with_line(test_user, second_user)
    Block.objects.create(blocker=test_user, blocked=second_user)
    Message.objects.create(
        sender=second_user,
        chat=chat,
        content="player2 changed the game settings.",
        kind=Message.KIND_SYSTEM,
    )

    api_client.force_login(test_user)
    history = api_client.get(reverse("api-lobby-messages", args=[lobby.id]))
    notice = [row for row in history.data if row["kind"] == Message.KIND_SYSTEM]
    assert any(row["content"] == "player2 changed the game settings." for row in notice)


@pytest.mark.django_db
def test_lobby_chat_page_hides_the_blocked_text(client, test_user, second_user):
    """The room page does not print the blocked line before the socket connects."""
    _lobby, chat, _message = _lobby_with_line(test_user, second_user)
    Block.objects.create(blocker=test_user, blocked=second_user)
    client.force_login(test_user)

    response = client.get(reverse("chat:room", args=[chat.id]))
    body = response.content.decode()
    log = body.split('id="chat-log"', 1)[1].split('id="chat-jump"', 1)[0]
    assert response.status_code == 200
    assert BLOCKED_PLAYER_MESSAGE in log
    assert "secret table talk" not in log


@pytest.mark.django_db
def test_group_chat_still_shows_a_blocked_player(api_client, test_user, second_user):
    """Shared chats that are not the lobby chat keep showing the original text."""
    chat = Chat.objects.create(name="Group", is_group=True)
    chat.add_participant(test_user)
    chat.add_participant(second_user)
    Message.objects.create(sender=second_user, chat=chat, content="group line")
    Block.objects.create(blocker=test_user, blocked=second_user)

    api_client.force_login(test_user)
    response = api_client.get(reverse("chat-messages", kwargs={"chat_id": str(chat.id)}))
    assert response.status_code == 200
    assert response.data[0]["content"] == "group line"


@pytest.mark.django_db(transaction=True)
def test_lobby_socket_hides_a_live_line_from_the_blocker(test_user, second_user):
    """The table and lobby socket replace the line only for the reader who blocked."""
    lobby, _chat, message = _lobby_with_line(test_user, second_user)
    Block.objects.create(blocker=test_user, blocked=second_user)
    payload = {
        "id": str(message.id),
        "sender_id": str(second_user.id),
        "sender": second_user.username,
        "username": second_user.username,
        "content": "secret table talk",
        "sent_at": message.sent_at.isoformat(),
        "kind": Message.KIND_USER,
    }

    async def receive(user):
        communicator = _communicator(f"/ws/lobbies/{lobby.id}/", user)
        connected, _code = await communicator.connect()
        await get_channel_layer().group_send(
            f"lobby_{lobby.id}",
            {
                "type": "fools.event",
                "message": {"event": "lobby_chat", "payload": payload},
            },
        )
        event = await communicator.receive_json_from()
        await communicator.disconnect()
        return connected, event

    connected, hidden = async_to_sync(receive)(test_user)
    assert connected is True
    assert hidden["payload"]["content"] == BLOCKED_PLAYER_MESSAGE
    assert hidden["payload"]["kind"] == Message.KIND_SYSTEM

    _connected, visible = async_to_sync(receive)(second_user)
    assert visible["payload"]["content"] == "secret table talk"


@pytest.mark.django_db(transaction=True)
def test_lobby_chat_socket_hides_history_from_the_blocker(test_user, second_user):
    """Opening the lobby chat socket does not send the blocked text."""
    _lobby, chat, _message = _lobby_with_line(test_user, second_user)
    Block.objects.create(blocker=test_user, blocked=second_user)

    async def history():
        communicator = _communicator(f"/ws/chat/{chat.id}/", test_user)
        connected, _code = await communicator.connect()
        payload = json.loads(await communicator.receive_from())
        await communicator.disconnect()
        return connected, payload

    connected, payload = async_to_sync(history)()
    assert connected is True
    assert payload["messages"][0]["content"] == BLOCKED_PLAYER_MESSAGE
    assert "secret table talk" not in json.dumps(payload)
