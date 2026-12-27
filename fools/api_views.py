"""REST API for lobbies, gameplay, and lobby chat.

Gameplay delegates to :mod:`fools.services`. Lobby-scoped lines use the shared
:class:`chat.models.Chat` (``is_lobby=True``, FK to :class:`fools.models.Lobby`)
and :class:`chat.models.Message`; HTTP echoes are also pushed on the lobby
WebSocket group for the fools UI.
"""

from django.conf import settings as django_settings
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from chat.models import Message
from chat.services import (
    assert_can_send_message,
    broadcast_chat_message,
    blocked_sender_ids,
    get_lobby_chat,
    lobby_line_for_viewer,
    message_page,
    message_payload,
    page_limit,
    parse_message_id,
)
from fools.models import Game, GameDeck, GamePlayer, Lobby, LobbyPlayer
from fools.realtime import broadcast_lobby
from fools.state_cache import (
    game_state_generation,
    read_cached_game_state,
    store_cached_game_state,
)
from fools.serializers import (
    AttackSerializer,
    DefendSerializer,
    LobbyCreateSerializer,
    LobbyJoinSerializer,
    LobbyMessageSerializer,
    LobbySettingsUpdateSerializer,
    ReadySerializer,
)
from fools.bots.runner import run_bots, schedule_bots
from fools.services import (
    GameError,
    abandon_game,
    bito,
    create_lobby,
    defend,
    join_lobby,
    leave_lobby,
    pass_throw,
    play_attack,
    release_finished_seats,
    seal_attack,
    serialize_game,
    serialize_lobby,
    set_ready,
    start_game,
    surrender_game,
    update_lobby_settings,
    take_table,
    transfer_attack,
    rematch,
)


def _continue_bots(game):
    """Let seated bots answer, then return the refreshed game.

    Args:
        game: Match a person just changed, or a match that just started.

    Returns:
        The same game after bot moves, if any.
    """
    if float(getattr(django_settings, "BOT_STEP_DELAY", 0)) <= 0:
        run_bots(game)
        game.refresh_from_db()
        return game
    schedule_bots(game.id)
    return game


def _err(e: GameError):
    """Map :class:`~fools.services.GameError` to a DRF 400 response.

    Args:
        e: Domain error from the service layer.

    Returns:
        ``Response`` with ``detail`` and ``code`` keys.
    """
    return Response(
        {"detail": e.message, "code": e.code},
        status=status.HTTP_400_BAD_REQUEST,
    )


class LobbyListCreateAPI(APIView):
    """GET public waiting lobbies; POST creates a lobby for the current user."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        qs = (
            Lobby.objects.filter(status="waiting", is_private=False)
            .annotate(
                active_n=Count("players", filter=~Q(players__status="left")),
                human_n=Count(
                    "players",
                    filter=Q(players__user__is_bot=False) & ~Q(players__status="left"),
                ),
            )
            .filter(human_n__gt=0)
            .select_related("settings", "owner")
            .order_by("-created_at")
        )
        return Response([serialize_lobby(x) for x in qs])

    def post(self, request):
        ser = LobbyCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        try:
            lobby = create_lobby(
                request.user,
                d["name"],
                is_private=d["is_private"],
                password=d.get("password") or None,
                max_players=d["max_players"],
                card_count=d["card_count"],
                is_transferable=d["is_transferable"],
                neighbor_throw_only=d["neighbor_throw_only"],
                allow_jokers=d["allow_jokers"],
                fill_with_bots=d["fill_with_bots"],
                turn_time_limit=d.get("turn_time_limit"),
                share_hand_signals=d["share_hand_signals"],
            )
        except GameError as e:
            return _err(e)
        return Response(serialize_lobby(lobby), status=status.HTTP_201_CREATED)


class LobbyDetailAPI(APIView):
    """Retrieve a single lobby; private lobbies require membership (or ownership)."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, lobby_id):
        lobby = get_object_or_404(Lobby, id=lobby_id)
        if lobby.is_private:
            is_member = lobby.players.filter(user=request.user).exclude(status="left").exists()
            if not is_member and lobby.owner_id != request.user.id:
                return Response(
                    {
                        "detail": "Enter the password to join this private lobby.",
                        "code": "password_required",
                        "id": str(lobby.id),
                        "name": lobby.name,
                        "is_private": True,
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )
        return Response(serialize_lobby(lobby))


class LobbyJoinAPI(APIView):
    """Join (or idempotently re-enter) a lobby, optionally supplying a password."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, lobby_id):
        lobby = get_object_or_404(Lobby, id=lobby_id)
        if LobbyPlayer.objects.filter(lobby=lobby, user=request.user).exclude(
            status="left"
        ).exists():
            return Response(serialize_lobby(lobby))
        ser = LobbyJoinSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            join_lobby(lobby, request.user, ser.validated_data.get("password"))
        except GameError as e:
            return _err(e)
        return Response(serialize_lobby(lobby))


class LobbyLeaveAPI(APIView):
    """Mark the caller as left for this lobby."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, lobby_id):
        lobby = get_object_or_404(Lobby, id=lobby_id)
        try:
            info = leave_lobby(lobby, request.user)
        except GameError as e:
            return _err(e)
        return Response(
            {
                "detail": "left",
                "lobby_closed": info["lobby_closed"],
                "new_owner_id": info.get("new_owner_id"),
            }
        )


class LobbySettingsAPI(APIView):
    """Host-only replacement of game rules while the lobby is waiting."""

    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, lobby_id):
        """Apply the host's rules and return the lobby snapshot.

        Args:
            request: Authenticated request with the settings body.
            lobby_id: Lobby UUID.

        Returns:
            The lobby after a change, or as it already was when nothing differed.
        """
        lobby = get_object_or_404(Lobby, id=lobby_id)
        if lobby.is_private:
            is_member = lobby.players.filter(user=request.user).exclude(status="left").exists()
            if not is_member and lobby.owner_id != request.user.id:
                return Response(
                    {
                        "detail": "Enter the password to join this private lobby.",
                        "code": "password_required",
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )
        ser = LobbySettingsUpdateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            lobby = update_lobby_settings(lobby, request.user, ser.validated_data)
        except GameError as e:
            return _err(e)
        return Response(serialize_lobby(lobby))


class LobbyReadyAPI(APIView):
    """Toggle the caller's waiting/ready flag."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, lobby_id):
        lobby = get_object_or_404(Lobby, id=lobby_id)
        ser = ReadySerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            set_ready(lobby, request.user, ser.validated_data["ready"])
        except GameError as e:
            return _err(e)
        return Response(serialize_lobby(lobby))


class LobbyStartAPI(APIView):
    """Owner-only endpoint to deal the first hand and open the table."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, lobby_id):
        lobby = get_object_or_404(Lobby, id=lobby_id)
        try:
            game = start_game(lobby, request.user)
            game = _continue_bots(game)
        except GameError as e:
            return _err(e)
        return Response(serialize_game(game, request.user), status=status.HTTP_201_CREATED)


class GameRematchAPI(APIView):
    """Host of a finished match deals another game for whoever is still seated."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, game_id):
        game = get_object_or_404(Game, id=game_id)
        if not game.players.filter(user=request.user).exists():
            return Response(status=status.HTTP_403_FORBIDDEN)
        try:
            new_game = rematch(game, request.user)
            new_game = _continue_bots(new_game)
        except GameError as e:
            return _err(e)
        return Response(serialize_game(new_game, request.user), status=status.HTTP_201_CREATED)


class GameStateAPI(APIView):
    """Return masked fools JSON for the authenticated participant."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, game_id):
        game = get_object_or_404(Game.objects.only("id", "status"), id=game_id)
        if not GamePlayer.objects.filter(fools_id=game_id, user=request.user).exists():
            return Response(
                {"detail": "Not a player in this game"},
                status=status.HTTP_403_FORBIDDEN,
            )
        generation = game_state_generation(game.id)
        cached = read_cached_game_state(game.id, request.user.id, generation)
        deck_empty = (
            game.status == "in_progress"
            and not GameDeck.objects.filter(fools_id=game_id).exists()
        )
        if cached is not None and not deck_empty:
            return Response(cached)
        if deck_empty:
            release_finished_seats(game)
            generation = game_state_generation(game.id)
            cached = read_cached_game_state(game.id, request.user.id, generation)
            if cached is not None:
                return Response(cached)
        game = get_object_or_404(
            Game.objects.select_related(
                "trump_card__suit",
                "trump_card__rank",
                "lobby",
                "lobby__settings",
            ),
            id=game_id,
        )
        payload = serialize_game(game, request.user, refresh_counts=False)
        if game_state_generation(game.id) == generation:
            store_cached_game_state(game.id, request.user.id, generation, payload)
        return Response(payload)


class GameAttackAPI(APIView):
    """Attack or throw-in: play one or more cards from the actor's hand."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, game_id):
        game = get_object_or_404(Game, id=game_id)
        if not game.players.filter(user=request.user).exists():
            return Response(status=status.HTTP_403_FORBIDDEN)
        ser = AttackSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            play_attack(game, request.user, ser.validated_data["card_ids"])
            game = _continue_bots(game)
        except GameError as e:
            return _err(e)
        return Response(serialize_game(game, request.user))


class GameSealAPI(APIView):
    """Primary attacker closes the attack wave (move to defend phase)."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, game_id):
        game = get_object_or_404(Game, id=game_id)
        if not game.players.filter(user=request.user).exists():
            return Response(status=status.HTTP_403_FORBIDDEN)
        try:
            seal_attack(game, request.user)
            game = _continue_bots(game)
        except GameError as e:
            return _err(e)
        return Response(serialize_game(game, request.user))


class GameDefendAPI(APIView):
    """Defender beats a single table row with a chosen hand card."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, game_id):
        game = get_object_or_404(Game, id=game_id)
        if not game.players.filter(user=request.user).exists():
            return Response(status=status.HTTP_403_FORBIDDEN)
        ser = DefendSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        try:
            defend(game, request.user, d["table_card_id"], d["card_id"])
            game = _continue_bots(game)
        except GameError as e:
            return _err(e)
        return Response(serialize_game(game, request.user))


class GameTransferAPI(APIView):
    """Defender passes an unbeaten attack to the next seat."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, game_id):
        game = get_object_or_404(Game, id=game_id)
        if not game.players.filter(user=request.user).exists():
            return Response(status=status.HTTP_403_FORBIDDEN)
        ser = AttackSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            transfer_attack(game, request.user, ser.validated_data["card_ids"])
            game = _continue_bots(game)
        except GameError as e:
            return _err(e)
        return Response(serialize_game(game, request.user))


class GameTakeAPI(APIView):
    """Defender takes the whole table into hand and draws from stock."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, game_id):
        game = get_object_or_404(Game, id=game_id)
        if not game.players.filter(user=request.user).exists():
            return Response(status=status.HTTP_403_FORBIDDEN)
        try:
            take_table(game, request.user)
            game = _continue_bots(game)
        except GameError as e:
            return _err(e)
        return Response(serialize_game(game, request.user))


class GamePassAPI(APIView):
    """Thrower confirms they will not add more cards to the current wave."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, game_id):
        game = get_object_or_404(Game, id=game_id)
        if not game.players.filter(user=request.user).exists():
            return Response(status=status.HTTP_403_FORBIDDEN)
        try:
            pass_throw(game, request.user)
            game = _continue_bots(game)
        except GameError as e:
            return _err(e)
        return Response(serialize_game(game, request.user))


class GameLeaveAPI(APIView):
    """Forfeit the match. The caller becomes the fool and the table ends."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, game_id):
        game = get_object_or_404(Game, id=game_id)
        try:
            abandon_game(game, request.user)
        except GameError as e:
            return _err(e)
        game.refresh_from_db()
        return Response(serialize_game(game, request.user))


class GameSurrenderAPI(APIView):
    """Forfeit the match while remaining seated in the lobby."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, game_id):
        game = get_object_or_404(Game, id=game_id)
        try:
            surrender_game(game, request.user)
        except GameError as e:
            return _err(e)
        game.refresh_from_db()
        return Response(serialize_game(game, request.user))


class GameBitoAPI(APIView):
    """Successful round: discard defended cards and rotate attacker/defender."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, game_id):
        game = get_object_or_404(Game, id=game_id)
        if not game.players.filter(user=request.user).exists():
            return Response(status=status.HTTP_403_FORBIDDEN)
        try:
            bito(game, request.user)
            game = _continue_bots(game)
        except GameError as e:
            return _err(e)
        return Response(serialize_game(game, request.user))


class LobbyMessagesAPI(APIView):
    """List recent lobby chat messages or append a new one (members only)."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, lobby_id):
        lobby = get_object_or_404(Lobby, id=lobby_id)
        if not lobby.players.filter(user=request.user).exclude(status="left").exists():
            return Response(status=status.HTTP_403_FORBIDDEN)
        chat = get_lobby_chat(lobby)
        try:
            before_id = parse_message_id(request.GET.get("before"))
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        rows, has_older = message_page(
            chat,
            before_id=before_id,
            limit=page_limit(request.GET.get("limit"), default=40),
        )
        blocked = blocked_sender_ids(request.user)
        payload = [
            lobby_line_for_viewer(message, request.user, blocked_ids=blocked)
            for message in rows
        ]
        if request.GET.get("envelope") == "1":
            return Response(
                {
                    "chat_id": str(chat.pk),
                    "results": payload,
                    "has_older": has_older,
                }
            )
        return Response(payload)

    def post(self, request, lobby_id):
        lobby = get_object_or_404(Lobby, id=lobby_id)
        if not lobby.players.filter(user=request.user).exclude(status="left").exists():
            return Response(status=status.HTTP_403_FORBIDDEN)
        ser = LobbyMessageSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        chat = get_lobby_chat(lobby)
        try:
            assert_can_send_message(chat, request.user)
        except PermissionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        m = Message.objects.create(
            sender=request.user,
            chat=chat,
            content=ser.validated_data["content"],
        )
        payload = message_payload(m)
        broadcast_lobby(lobby.id, "lobby_chat", payload)
        broadcast_chat_message(m)
        return Response(payload, status=status.HTTP_201_CREATED)
