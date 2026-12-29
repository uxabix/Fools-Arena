"""Bots: lowest-card strategy, seating, and a primitive transfer."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from fools.bots.actions import PlayCards, TakeCards, TransferAttack
from fools.bots.lowest import LowestCardStrategy
from fools.bots.runner import build_bot_state, run_bots
from fools.bots.state import BotState, CardView, TableRow
from fools.models import Card, Game, GamePlayer, Lobby, LobbyPlayer, LobbySettings
from fools.services import (
    GameError,
    create_lobby,
    abandon_game,
    join_lobby,
    leave_lobby,
    serialize_game,
    set_ready,
    start_game,
    transfer_attack,
)


def _card(rank, trump=False):
    return CardView(id=uuid4(), suit_id=uuid4(), rank=rank, is_trump=trump)


def _state(role, hand, table, transferable=False, can_transfer=False):
    return BotState(
        actor_id=uuid4(),
        role=role,
        hand=tuple(hand),
        table=tuple(table),
        transferable=transferable,
        next_can_take_transfer=can_transfer,
        throw_limit=1,
    )


class TestLowestCardStrategy:
    """The default strategy spends the cheapest card the rule allows."""

    def test_opens_with_the_lowest_non_trump(self):
        """A six is played before a trump ace."""
        low = _card(6)
        trump = _card(14, trump=True)
        action = LowestCardStrategy().choose(_state("open", [trump, low], []))
        assert isinstance(action, PlayCards)
        assert action.card_ids == (low.id,)

    def test_transfers_when_the_rule_allows_it(self):
        """A same-rank non-trump is passed on instead of beating."""
        attack = _card(10)
        match = _card(10)
        beater = _card(11)
        row = TableRow(id=uuid4(), attack=attack, defended=False)
        action = LowestCardStrategy().choose(
            _state("defend", [beater, match], [row], transferable=True, can_transfer=True)
        )
        assert isinstance(action, TransferAttack)
        assert action.card_id == match.id

    def test_does_not_transfer_when_the_rule_is_off(self):
        """Without the rule, the same hand beats the attack."""
        attack = CardView(id=uuid4(), suit_id=uuid4(), rank=10, is_trump=False)
        match = CardView(id=uuid4(), suit_id=attack.suit_id, rank=10, is_trump=False)
        beater = CardView(id=uuid4(), suit_id=attack.suit_id, rank=11, is_trump=False)
        row = TableRow(id=uuid4(), attack=attack, defended=False)
        action = LowestCardStrategy().choose(
            _state("defend", [beater, match], [row], transferable=False, can_transfer=True)
        )
        assert action.card_id == beater.id

    def test_throws_a_card_matching_the_beaten_rank(self):
        """A throw may match the defense card. An open row has no defense."""
        attack = _card(6)
        beaten = _card(10)
        cover = _card(11)
        matching = _card(11)
        other = _card(7)
        open_row = TableRow(id=uuid4(), attack=attack, defended=False)
        beaten_row = TableRow(
            id=uuid4(), attack=beaten, defended=True, defense=cover
        )
        action = LowestCardStrategy().choose(
            _state("throw", [other, matching], [open_row, beaten_row])
        )
        assert isinstance(action, PlayCards)
        assert action.card_ids == (matching.id,)

    def test_takes_when_nothing_beats_the_attack(self):
        """No legal cover and no transfer means the bot picks the table up."""
        attack = _card(14, trump=True)
        low = _card(6)
        row = TableRow(id=uuid4(), attack=attack, defended=False)
        action = LowestCardStrategy().choose(_state("defend", [low], [row]))
        assert isinstance(action, TakeCards)


@pytest.mark.django_db
class TestBotSeating:
    """Empty chairs become ready bots when the lobby asks for them."""

    def test_start_fills_seats_and_bots_may_open(self, test_user, durak_deck_36):
        """One ready owner plus the setting produces a full table."""
        lobby = create_lobby(
            test_user,
            "Bots",
            is_private=False,
            max_players=2,
            fill_with_bots=True,
        )
        set_ready(lobby, test_user, True)
        assert lobby.can_start_game() is True
        game = start_game(lobby, test_user)
        assert game.players.count() == 2
        assert GamePlayer.objects.filter(fools=game, user__is_bot=True).count() == 1
        run_bots(game)
        game.refresh_from_db()
        assert game.status == "in_progress"

    def test_transfer_is_rejected_when_the_lobby_disallows_it(
        self, test_user, second_user, durak_deck_36
    ):
        """The service refuses a pass when transfer was not turned on."""
        lobby = create_lobby(test_user, "No pass", is_private=False, is_transferable=False)
        from fools.services import join_lobby

        join_lobby(lobby, second_user)
        set_ready(lobby, test_user, True)
        set_ready(lobby, second_user, True)
        game = start_game(lobby, test_user)
        with pytest.raises(GameError) as exc:
            transfer_attack(game, second_user, [game.trump_card_id])
        assert exc.value.code == "rules"


@pytest.mark.django_db
def test_bot_does_not_end_the_wave_while_a_person_can_throw(durak_deck_36, user_factory):
    """A beaten wave stays open when a person still holds a matching card."""
    from fools.models import Card, Game, GamePlayer, Lobby, LobbySettings, PlayerHand, TableCard
    from fools.services import PHASE_BUILD

    attacker = user_factory(username="wave_bot", is_bot=True)
    defender = user_factory(username="wave_def", is_bot=True)
    human = user_factory(username="wave_human")
    lobby = Lobby.objects.create(owner=human, name="wave-wait", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=4, card_count=36)
    trump = Card.objects.filter(special_card__isnull=True).first()
    game = Game.objects.create(
        lobby=lobby,
        trump_card=trump,
        status="in_progress",
        runtime_state={
            "phase": PHASE_BUILD,
            "attacker_id": str(attacker.id),
            "defender_id": str(defender.id),
        },
    )
    for seat, user in enumerate((attacker, defender, human), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=0)
    sixes = list(Card.objects.filter(rank__value=6, special_card__isnull=True)[:2])
    cover = Card.objects.filter(rank__value=10, special_card__isnull=True).first()
    filler = list(
        Card.objects.filter(special_card__isnull=True).exclude(
            id__in=[sixes[0].id, sixes[1].id, cover.id]
        )[:3]
    )
    TableCard.objects.create(fools=game, attack_card=sixes[0], defense_card=cover)
    PlayerHand.objects.create(fools=game, player=human, card=sixes[1], order_in_hand=1)
    for index, card in enumerate(filler):
        PlayerHand.objects.create(fools=game, player=defender, card=card, order_in_hand=index + 1)

    state = build_bot_state(game)
    assert state is None


@pytest.mark.django_db
def test_bot_throws_the_defense_rank_while_a_row_is_open(durak_deck_36, user_factory):
    """Taking still offers a throw on a beaten rank, and an open row stays empty."""
    from fools.models import PlayerHand, TableCard
    from fools.services import PHASE_TAKING

    attacker = user_factory(username="throw_bot", is_bot=True)
    defender = user_factory(username="throw_human")
    lobby = Lobby.objects.create(owner=defender, name="throw-rank", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=2, card_count=36)
    trump = Card.objects.get(
        special_card__isnull=True, rank__value=14, suit__name="Hearts"
    )
    game = Game.objects.create(
        lobby=lobby,
        trump_card=trump,
        status="in_progress",
        runtime_state={
            "phase": PHASE_TAKING,
            "attacker_id": str(attacker.id),
            "defender_id": str(defender.id),
            "passed_ids": [],
        },
    )
    for seat, user in enumerate((attacker, defender), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=1)
    six_clubs = Card.objects.get(
        special_card__isnull=True, rank__value=6, suit__name="Clubs"
    )
    six_spades = Card.objects.get(
        special_card__isnull=True, rank__value=6, suit__name="Spades"
    )
    ten_diamonds = Card.objects.get(
        special_card__isnull=True, rank__value=10, suit__name="Diamonds"
    )
    ten_clubs = Card.objects.get(
        special_card__isnull=True, rank__value=10, suit__name="Clubs"
    )
    filler = list(
        Card.objects.filter(special_card__isnull=True, rank__value=9).exclude(
            suit__name="Hearts"
        )[:2]
    )
    TableCard.objects.create(fools=game, attack_card=six_clubs)
    TableCard.objects.create(
        fools=game, attack_card=six_spades, defense_card=ten_diamonds
    )
    PlayerHand.objects.create(fools=game, player=attacker, card=ten_clubs, order_in_hand=1)
    for index, card in enumerate(filler):
        PlayerHand.objects.create(
            fools=game, player=defender, card=card, order_in_hand=index + 1
        )

    state = build_bot_state(game)
    assert state is not None
    assert state.role == "throw"
    defenses = [row.defense for row in state.table]
    assert sum(card is None for card in defenses) == 1
    beaten = next(card for card in defenses if card is not None)
    assert beaten.id == ten_diamonds.id
    assert beaten.rank == 10
    action = LowestCardStrategy().choose(state)
    assert isinstance(action, PlayCards)
    assert action.card_ids == (ten_clubs.id,)


@pytest.mark.django_db
def test_start_reuses_bots_stuck_without_a_human(test_user, durak_deck_36):
    """A table with only bots does not block the next game from filling seats."""
    from fools.bots.seating import ensure_bot_pool

    bots = ensure_bot_pool()
    ghost = Lobby.objects.create(owner=bots[0], name="ghost-bots", status="playing")
    LobbySettings.objects.create(lobby=ghost, max_players=4, card_count=36, fill_with_bots=True)
    trump = Card.objects.filter(special_card__isnull=True).first()
    game = Game.objects.create(lobby=ghost, trump_card=trump, status="in_progress")
    for seat, bot in enumerate(bots, start=1):
        LobbyPlayer.objects.create(lobby=ghost, user=bot, status="playing")
        GamePlayer.objects.create(fools=game, user=bot, seat_position=seat, cards_remaining=6)

    lobby = create_lobby(test_user, "with-bots", is_private=False, max_players=2, fill_with_bots=True)
    set_ready(lobby, test_user, True)
    started = start_game(lobby, test_user)
    assert started.players.filter(user__is_bot=True).exists()
    snapshot = serialize_game(started, test_user)
    humans = [row for row in snapshot["players"] if row["user_id"] == str(test_user.id)]
    bots = [row for row in snapshot["players"] if row["user_id"] != str(test_user.id)]
    assert humans and humans[0]["is_bot"] is False
    assert bots and all(row["is_bot"] is True for row in bots)
    ghost.refresh_from_db()
    assert ghost.status == "closed"


@pytest.mark.django_db
def test_finished_match_frees_bot_seats(test_user, durak_deck_36):
    """After the deal, bots leave the lobby so humans can ready up again."""
    from fools.models import GameDeck, PlayerHand
    from fools.services import release_finished_seats, rematch

    lobby = create_lobby(
        test_user,
        "after-bots",
        is_private=False,
        max_players=2,
        fill_with_bots=True,
    )
    set_ready(lobby, test_user, True)
    game = start_game(lobby, test_user)
    assert lobby.players.filter(user__is_bot=True).exclude(status="left").exists()

    PlayerHand.objects.filter(fools=game).delete()
    GameDeck.objects.filter(fools=game).delete()
    release_finished_seats(game)

    lobby.refresh_from_db()
    game.refresh_from_db()
    assert game.status == "finished"
    assert lobby.status == "waiting"
    assert not lobby.players.filter(user__is_bot=True).exclude(status="left").exists()
    assert lobby.players.filter(user=test_user, status="waiting").exists()

    again = rematch(game, test_user)
    assert again.status == "in_progress"
    assert again.players.filter(user__is_bot=True).exists()


@pytest.mark.django_db
def test_create_lobby_refuses_a_short_deck(test_user):
    """The service rejects a table the opening deal cannot cover."""
    with pytest.raises(GameError) as exc:
        create_lobby(test_user, "short-deck", is_private=False, max_players=5, card_count=24)
    assert exc.value.code == "config"


@pytest.mark.django_db
def test_last_human_leaving_closes_the_lobby(test_user, durak_deck_36):
    """Bots do not keep a lobby or its match after the last human leaves."""
    lobby = create_lobby(
        test_user,
        "solo-bots",
        is_private=False,
        max_players=2,
        fill_with_bots=True,
    )
    set_ready(lobby, test_user, True)
    game = start_game(lobby, test_user)
    assert game.status == "in_progress"

    leave_lobby(lobby, test_user)
    lobby.refresh_from_db()
    game.refresh_from_db()
    assert lobby.status == "closed"
    assert game.status == "finished"
    assert game.loser_id == test_user.id
    assert not lobby.players.exclude(status="left").exists()


@pytest.mark.django_db
def test_bots_wait_until_every_human_is_ready(test_user, second_user, durak_deck_36):
    """A waiting human blocks the deal. Bots do not take that person's seat."""
    lobby = create_lobby(
        test_user,
        "wait-for-both",
        is_private=False,
        max_players=4,
        fill_with_bots=True,
    )
    join_lobby(lobby, second_user)
    set_ready(lobby, test_user, True)
    assert lobby.can_start_game() is False
    with pytest.raises(GameError) as exc:
        start_game(lobby, test_user)
    assert exc.value.code == "precondition"
    assert lobby.players.filter(user=second_user, status="waiting").exists()
    assert not lobby.players.filter(user__is_bot=True).exclude(status="left").exists()

    set_ready(lobby, second_user, True)
    assert lobby.can_start_game() is True
    game = start_game(lobby, test_user)
    assert game.players.filter(user__is_bot=False).count() == 2
    assert game.players.filter(user__is_bot=True).count() == 2


@pytest.mark.django_db
def test_set_ready_refuses_a_lobby_that_is_not_waiting(test_user, second_user, durak_deck_36):
    """Ready cannot be toggled once the lobby is already playing."""
    lobby = create_lobby(test_user, "no-ready", is_private=False, max_players=2)
    join_lobby(lobby, second_user)
    set_ready(lobby, test_user, True)
    set_ready(lobby, second_user, True)
    start_game(lobby, test_user)
    with pytest.raises(GameError) as exc:
        set_ready(lobby, second_user, False)
    assert exc.value.code == "state"
    assert lobby.players.get(user=second_user).status == "playing"


@pytest.mark.django_db
def test_owner_passes_to_the_earliest_human(test_user, user_factory):
    """The next host is who sat down first, not whose name comes first."""
    early = user_factory(username="zzz_early")
    late = user_factory(username="aaa_late")
    lobby = create_lobby(test_user, "succession", is_private=False, max_players=4)
    join_lobby(lobby, early)
    join_lobby(lobby, late)
    now = timezone.now()
    LobbyPlayer.objects.filter(lobby=lobby, user=early).update(joined_at=now - timedelta(minutes=5))
    LobbyPlayer.objects.filter(lobby=lobby, user=late).update(joined_at=now)
    leave_lobby(lobby, test_user)
    lobby.refresh_from_db()
    assert lobby.owner_id == early.id


@pytest.mark.django_db
def test_leaving_the_match_drops_the_last_human(test_user, durak_deck_36):
    """Forfeiting a bot table closes the lobby instead of keeping the human in it."""
    lobby = create_lobby(
        test_user,
        "bot-table",
        is_private=False,
        max_players=2,
        fill_with_bots=True,
    )
    set_ready(lobby, test_user, True)
    game = start_game(lobby, test_user)
    abandon_game(game, test_user)
    lobby.refresh_from_db()
    assert lobby.status == "closed"
    assert not lobby.players.filter(user=test_user).exclude(status="left").exists()


@pytest.mark.django_db
def test_leaving_the_match_removes_you_while_others_stay(test_user, second_user, durak_deck_36):
    """Leaving the table drops that player even when another human remains."""
    from fools.services import join_lobby

    lobby = create_lobby(test_user, "stay-behind", is_private=False, max_players=3)
    join_lobby(lobby, second_user)
    set_ready(lobby, test_user, True)
    set_ready(lobby, second_user, True)
    game = start_game(lobby, test_user)
    abandon_game(game, test_user)
    lobby.refresh_from_db()
    assert lobby.status == "waiting"
    assert lobby.owner_id == second_user.id
    assert not lobby.players.filter(user=test_user).exclude(status="left").exists()
    assert lobby.players.filter(user=second_user).exclude(status="left").exists()


def _playing_card(suit, value):
    return Card.objects.get(
        special_card__isnull=True, suit__name=suit, rank__value=value
    )


@pytest.mark.django_db
def test_bot_defender_beats_with_the_lowest_card(durak_deck_36, user_factory):
    """The runner plays the strategy: the cheaper of two legal covers hits the row."""
    from fools.models import PlayerHand, TableCard

    attacker = user_factory(username="beat_human")
    defender = user_factory(username="beat_bot", is_bot=True)
    lobby = Lobby.objects.create(owner=attacker, name="bot-beat", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=2, card_count=36)
    game = Game.objects.create(
        lobby=lobby,
        trump_card=_playing_card("Spades", 14),
        status="in_progress",
        runtime_state={
            "phase": "build",
            "attacker_id": str(attacker.id),
            "defender_id": str(defender.id),
        },
    )
    for seat, user in enumerate((attacker, defender), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=1)
    six = _playing_card("Hearts", 6)
    eight = _playing_card("Hearts", 8)
    ten = _playing_card("Hearts", 10)
    spare = _playing_card("Diamonds", 9)
    row = TableCard.objects.create(fools=game, attack_card=six)
    PlayerHand.objects.create(fools=game, player=defender, card=ten, order_in_hand=1)
    PlayerHand.objects.create(fools=game, player=defender, card=eight, order_in_hand=2)
    PlayerHand.objects.create(fools=game, player=attacker, card=spare, order_in_hand=1)

    run_bots(game)
    row.refresh_from_db()
    assert row.defense_card_id == eight.id
    assert PlayerHand.objects.filter(fools=game, player=defender, card=ten).exists()


@pytest.mark.django_db
def test_bot_defender_takes_when_nothing_beats(durak_deck_36, user_factory):
    """A hand that cannot cover the attack declares a take and leaves the table for the human."""
    from fools.models import PlayerHand, TableCard

    attacker = user_factory(username="take_human")
    defender = user_factory(username="take_bot", is_bot=True)
    lobby = Lobby.objects.create(owner=attacker, name="bot-take", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=2, card_count=36)
    game = Game.objects.create(
        lobby=lobby,
        trump_card=_playing_card("Spades", 14),
        status="in_progress",
        runtime_state={
            "phase": "build",
            "attacker_id": str(attacker.id),
            "defender_id": str(defender.id),
        },
    )
    for seat, user in enumerate((attacker, defender), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=1)
    six = _playing_card("Hearts", 6)
    useless = _playing_card("Diamonds", 7)
    spare = _playing_card("Clubs", 9)
    TableCard.objects.create(fools=game, attack_card=six)
    PlayerHand.objects.create(fools=game, player=defender, card=useless, order_in_hand=1)
    PlayerHand.objects.create(fools=game, player=attacker, card=spare, order_in_hand=1)

    run_bots(game)
    game.refresh_from_db()
    assert game.runtime_state["phase"] == "taking"
    assert TableCard.objects.filter(fools=game, attack_card=six).exists()
    assert PlayerHand.objects.filter(fools=game, player=defender, card=useless).exists()


@pytest.mark.django_db
def test_bot_attacker_calls_bito_when_nobody_else_can_throw(durak_deck_36, user_factory):
    """A fully beaten wave ends once no person holds a rank that is already on the table."""
    from fools.models import TableCard

    attacker = user_factory(username="bito_bot", is_bot=True)
    defender = user_factory(username="bito_human")
    lobby = Lobby.objects.create(owner=defender, name="bot-bito", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=2, card_count=36)
    game = Game.objects.create(
        lobby=lobby,
        trump_card=_playing_card("Spades", 14),
        status="in_progress",
        runtime_state={
            "phase": "build",
            "attacker_id": str(attacker.id),
            "defender_id": str(defender.id),
        },
    )
    for seat, user in enumerate((attacker, defender), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=1)
    from fools.models import PlayerHand

    TableCard.objects.create(
        fools=game,
        attack_card=_playing_card("Hearts", 6),
        defense_card=_playing_card("Hearts", 8),
    )
    PlayerHand.objects.create(
        fools=game, player=attacker, card=_playing_card("Clubs", 9), order_in_hand=1
    )
    PlayerHand.objects.create(
        fools=game, player=defender, card=_playing_card("Diamonds", 10), order_in_hand=1
    )

    run_bots(game)
    game.refresh_from_db()
    assert not TableCard.objects.filter(fools=game).exists()
    assert game.runtime_state["attacker_id"] == str(defender.id)
    assert game.runtime_state["defender_id"] == str(attacker.id)
    assert game.status == "in_progress"


@pytest.mark.django_db
def test_run_bots_leaves_a_beaten_wave_for_the_human(durak_deck_36, user_factory):
    """run_bots does not call bito while a person can still throw the shown rank."""
    from fools.models import PlayerHand, TableCard

    attacker = user_factory(username="wait_bot", is_bot=True)
    defender = user_factory(username="wait_def", is_bot=True)
    human = user_factory(username="wait_human")
    lobby = Lobby.objects.create(owner=human, name="bot-wait", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=3, card_count=36)
    game = Game.objects.create(
        lobby=lobby,
        trump_card=_playing_card("Spades", 14),
        status="in_progress",
        runtime_state={
            "phase": "build",
            "attacker_id": str(attacker.id),
            "defender_id": str(defender.id),
        },
    )
    for seat, user in enumerate((attacker, defender, human), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=1)
    six = _playing_card("Hearts", 6)
    TableCard.objects.create(
        fools=game, attack_card=six, defense_card=_playing_card("Hearts", 10)
    )
    PlayerHand.objects.create(
        fools=game, player=human, card=_playing_card("Diamonds", 6), order_in_hand=1
    )
    PlayerHand.objects.create(
        fools=game, player=defender, card=_playing_card("Clubs", 9), order_in_hand=1
    )

    run_bots(game)
    game.refresh_from_db()
    assert game.runtime_state["phase"] == "build"
    assert TableCard.objects.filter(fools=game, attack_card=six).exists()


@pytest.mark.django_db
def test_cancel_bots_drops_a_pending_tick(durak_deck_36, user_factory):
    """A bito scheduled before cancel does not close the wave."""
    from fools.bots.runner import _bito_after_window, _tokens, cancel_bots
    from fools.models import PlayerHand, TableCard

    attacker = user_factory(username="cancel_bot", is_bot=True)
    defender = user_factory(username="cancel_human")
    lobby = Lobby.objects.create(owner=defender, name="bot-cancel", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=2, card_count=36)
    game = Game.objects.create(
        lobby=lobby,
        trump_card=_playing_card("Spades", 14),
        status="in_progress",
        runtime_state={
            "phase": "build",
            "attacker_id": str(attacker.id),
            "defender_id": str(defender.id),
        },
    )
    for seat, user in enumerate((attacker, defender), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=1)
    six = _playing_card("Hearts", 6)
    TableCard.objects.create(
        fools=game, attack_card=six, defense_card=_playing_card("Hearts", 8)
    )
    PlayerHand.objects.create(
        fools=game, player=attacker, card=_playing_card("Clubs", 9), order_in_hand=1
    )
    PlayerHand.objects.create(
        fools=game, player=defender, card=_playing_card("Diamonds", 10), order_in_hand=1
    )
    _tokens[str(game.id)] = 5
    cancel_bots(game.id)
    assert _bito_after_window(game, 5) is False
    game.refresh_from_db()
    assert TableCard.objects.filter(fools=game, attack_card=six).exists()
    assert game.runtime_state["attacker_id"] == str(attacker.id)


@pytest.mark.django_db
def test_bot_seating_skips_case_insensitive_collisions():
    """Bot creation skips legacy human rows that differ only by case."""
    from django.contrib.auth import get_user_model
    from fools.bots.seating import _new_bot, ensure_bot_pool

    User = get_user_model()
    # Simulate legacy rows created before bot-name reservation.
    User.objects.bulk_create([
        User(username="bot_1", email=None, is_bot=False, is_active=True),
        User(username="bot_9", email=None, is_bot=False, is_active=True),
    ])

    pool = ensure_bot_pool()
    assert all(bot.is_bot for bot in pool)
    assert "Bot_1" not in {bot.username for bot in pool}
    assert len(pool) == 7

    # Fill Bot_8..Bot_N: with 7 bots already in DB, _new_bot starts at 8,
    # skips Bot_8 (exists) and bot_9 (case-insensitive collision), and creates Bot_10.
    extra = _new_bot()
    assert extra.is_bot is True
    assert extra.username == "Bot_10"

