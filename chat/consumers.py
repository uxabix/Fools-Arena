import json

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser

from .models import Chat, ChatParticipant, Message
from .services import (
    assert_can_send_message,
    blocked_sender_ids,
    broadcast_chat_message,
    hide_blocked_lobby_line,
    lobby_line_for_viewer,
    message_public,
)

User = get_user_model()


class ChatConsumer(AsyncWebsocketConsumer):

    async def connect(self):
        self.user = self.scope["user"]
        self.chat_id = self.scope["url_route"]["kwargs"]["chat_id"]

        if isinstance(self.user, AnonymousUser):
            await self.close(code=4401)
            return

        # Check if user has access to the chat
        if not await self.user_can_access_chat():
            await self.close(code=403)  # Forbidden
            return

        self.lobby_chat = await self.chat_is_lobby()
        self.room_group_name = f"chat_{self.chat_id}"

        await self.channel_layer.group_add(
            self.room_group_name,
            self.channel_name
        )
        await self.accept()

        # Send last messages to the client
        last_messages = await self.get_last_messages()
        await self.send(text_data=json.dumps({
            "type": "last_messages",
            "messages": last_messages
        }))

    async def disconnect(self, close_code):
        await self.channel_layer.group_discard(
            self.room_group_name,
            self.channel_name
        )

    async def receive(self, text_data):
        data = json.loads(text_data)
        content = data.get("message", "").strip()

        if content:
            message, error = await self.create_message(content)
            if error:
                await self.send(
                    text_data=json.dumps({"type": "error", "detail": error})
                )
                return
            if message is None:
                return
            await self.broadcast_created(message)

    async def chat_message(self, event):
        message = event["message"]
        if self.lobby_chat:
            message = await self.visible_lobby_line(message)
        await self.send(text_data=json.dumps(message))

    @database_sync_to_async
    def user_can_access_chat(self):
        try:
            chat = Chat.objects.get(id=self.chat_id)
        except Chat.DoesNotExist:
            return False
        return ChatParticipant.objects.filter(chat=chat, user=self.user).exists()

    @database_sync_to_async
    def chat_is_lobby(self):
        """Return whether this socket is the shared lobby and table chat."""
        return Chat.objects.filter(id=self.chat_id, is_lobby=True).exists()

    @database_sync_to_async
    def visible_lobby_line(self, payload):
        """Replace a blocked sender's live line for this socket's user."""
        return hide_blocked_lobby_line(payload, self.user)

    @database_sync_to_async
    def create_message(self, content):
        """Create a persisted message, enforcing DM block rules.

        Returns:
            tuple: ``(Message | None, str | None)`` — message instance and optional
            error detail when creation is denied or fails validation.
        """
        chat = Chat.objects.get(id=self.chat_id)
        try:
            assert_can_send_message(chat, self.user)
        except PermissionError as exc:
            return None, str(exc)

        content = (content or "").strip()
        if not content:
            return None, "Message cannot be empty."
        if len(content) > 10000:
            return None, "Message exceeds maximum length."

        return Message.objects.create(sender=self.user, chat=chat, content=content), None

    @database_sync_to_async
    def broadcast_created(self, message):
        """Fan a row out on the chat group. Failures are logged, not raised."""
        broadcast_chat_message(message)

    @database_sync_to_async
    def get_last_messages(self, limit=50):
        chat = Chat.objects.get(id=self.chat_id)
        messages = list(
            chat.messages.select_related("sender").order_by("-sent_at")[:limit]
        )
        messages.reverse()
        if not chat.is_lobby:
            return [message_public(message) for message in messages]
        blocked = blocked_sender_ids(self.user)
        return [
            lobby_line_for_viewer(message, self.user, blocked_ids=blocked)
            for message in messages
        ]
