"""Unit tests for `fools.services` lobby and gameplay helpers."""

import pytest
from django.contrib.auth import get_user_model

from fools.models import (
    Card,
    CardRank,
    CardSuit,
    Game,
    GameDeck,
    GamePlayer,
    Lobby,
    LobbyPlayer,
    LobbySettings,
    PlayerHand,
    TableCard,
)
from fools.services import (
    GameError,
    PHASE_BETWEEN,
    PHASE_BUILD,
    _draw_round_after_discard,
    _maybe_finish_game,
    _table_attack_ranks,
    bito,
    create_lobby,
    defend,
    join_lobby,
    PHASE_TAKING,
    pass_throw,
    play_attack,
    release_finished_seats,
    rematch,
    set_ready,
    start_game,
    surrender_game,
    take_table,
    transfer_attack,
)

User = get_user_model()


@pytest.mark.django_db
class TestLobbyServices:
    """Tests for lobby creation, joining, and fools start preconditions."""

    def test_create_public_lobby(self, test_user):
        """A public lobby should persist with settings and owner membership."""
        lobby = create_lobby(test_user, "Room A", is_private=False)
        assert lobby.name == "Room A"
        assert not lobby.is_private
        assert LobbyPlayer.objects.filter(lobby=lobby, user=test_user).exists()

    def test_private_lobby_requires_password_on_create(self, test_user):
        """Serializer layer enforces password; service still stores hash when given."""
        lobby = create_lobby(
            test_user, "Secret", is_private=True, password="hunter2"
        )
        assert lobby.is_private
        assert lobby.password_hash

    def test_join_wrong_password(self, test_user, second_user, user_factory):
        """Joining a private lobby with a bad password raises GameError."""
        host = user_factory(username="host_x")
        lobby = create_lobby(host, "P", is_private=True, password="ok")
        with pytest.raises(GameError) as exc:
            join_lobby(lobby, test_user, password="nope")
        assert exc.value.code == "auth"

    def test_start_game_requires_owner(self, test_user, second_user, durak_deck_36):
        """Only the lobby owner may call `start_game`."""
        lobby = create_lobby(test_user, "G1", is_private=False)
        join_lobby(lobby, second_user)
        set_ready(lobby, test_user, True)
        set_ready(lobby, second_user, True)
        with pytest.raises(GameError) as exc:
            start_game(lobby, second_user)
        assert exc.value.code == "forbidden"

    def test_start_game_happy_path(self, test_user, second_user, durak_deck_36):
        """Two ready players and a seeded deck produce an in-progress `Game`."""
        lobby = create_lobby(test_user, "G2", is_private=False)
        join_lobby(lobby, second_user)
        set_ready(lobby, test_user, True)
        set_ready(lobby, second_user, True)
        game = start_game(lobby, test_user)
        assert game.status == "in_progress"
        assert game.players.count() == 2
        assert "attacker_id" in (game.runtime_state or {})
        lobby.refresh_from_db()
        assert lobby.status == "playing"

    def test_start_game_dedupes_duplicate_suit_rank_rows(self, test_user, second_user, durak_deck_36):
        """Duplicate ``Card`` rows for the same suit+rank must not appear in one shoe."""
        hearts = CardSuit.objects.get(name="Hearts")
        ace = CardRank.objects.get(value=14)
        Card.objects.create(suit=hearts, rank=ace)
        lobby = create_lobby(test_user, "G-dedupe", is_private=False)
        join_lobby(lobby, second_user)
        set_ready(lobby, test_user, True)
        set_ready(lobby, second_user, True)
        game = start_game(lobby, test_user)
        hand_ids = list(PlayerHand.objects.filter(fools=game).values_list("card_id", flat=True))
        assert len(hand_ids) == len(set(hand_ids))
        suit_rank = {
            (ph.card.suit_id, ph.card.rank_id)
            for ph in PlayerHand.objects.filter(fools=game).select_related("card")
        }
        assert len(suit_rank) == len(hand_ids)
        trump_id = game.trump_card_id
        assert trump_id not in hand_ids
        bottom = GameDeck.objects.filter(fools=game).order_by("-position").first()
        assert bottom.card_id == trump_id

    def test_start_game_auto_seeds_cards_when_missing(self, test_user, second_user, durak_deck_36):
        """If normal playing cards were removed, ``start_game`` repopulates the catalog."""
        lobby = create_lobby(test_user, "G-autoseed", is_private=False)
        join_lobby(lobby, second_user)
        set_ready(lobby, test_user, True)
        set_ready(lobby, second_user, True)
        Card.objects.filter(special_card__isnull=True).delete()
        assert Card.objects.filter(special_card__isnull=True).count() == 0
        game = start_game(lobby, test_user)
        assert game.status == "in_progress"
        assert Card.objects.filter(special_card__isnull=True).count() >= 36


@pytest.mark.django_db
def test_active_game_blocks_second_start(test_user, second_user, durak_deck_36):
    """Starting again while a game is in progress must raise GameError."""
    lobby = create_lobby(test_user, "G3", is_private=False)
    join_lobby(lobby, second_user)
    set_ready(lobby, test_user, True)
    set_ready(lobby, second_user, True)
    start_game(lobby, test_user)
    # Lobby still 'playing' but can_start_game is False — service checks active Game.
    with pytest.raises(GameError) as exc:
        start_game(lobby, test_user)
    assert exc.value.code == "state"


@pytest.mark.django_db
def test_attack_stays_in_build_for_parallel_defense(test_user, second_user, durak_deck_36):
    """Wave stays in ``build`` so the defender can beat while others still throw in."""
    lobby = create_lobby(test_user, "parallel-wave", is_private=False)
    join_lobby(lobby, second_user)
    set_ready(lobby, test_user, True)
    set_ready(lobby, second_user, True)
    game = start_game(lobby, test_user)
    rs = game.runtime_state or {}
    assert rs.get("phase") == "between"
    attacker = test_user if str(test_user.id) == rs.get("attacker_id") else second_user
    hands = PlayerHand.objects.filter(fools=game, player=attacker).select_related("card__rank")
    by_rank_value = {}
    for ph in hands:
        by_rank_value.setdefault(ph.card.rank.value, []).append(ph.card.id)
    chosen = max(by_rank_value, key=lambda v: len(by_rank_value[v]))
    card_ids = by_rank_value[chosen]
    play_attack(game, attacker, card_ids)
    game.refresh_from_db()
    assert (game.runtime_state or {}).get("phase") == PHASE_BUILD


@pytest.mark.django_db
def test_table_attack_ranks_includes_defensive_card(durak_deck_36, test_user):
    """Podkidnoy: ranks on covered cards (defense) count for matching throw-ins."""
    lobby = Lobby.objects.create(owner=test_user, name="throw-ranks", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=4, card_count=36)
    trump = Card.objects.filter(special_card__isnull=True).first()
    game = Game.objects.create(lobby=lobby, trump_card=trump, status="in_progress", runtime_state={})
    eight = Card.objects.filter(rank__value=8, special_card__isnull=True).first()
    q_cover = Card.objects.filter(rank__value=12, special_card__isnull=True).first()
    TableCard.objects.create(fools=game, attack_card=eight, defense_card=q_cover)
    allowed = _table_attack_ranks(game)
    assert 8 in allowed
    assert 12 in allowed


@pytest.mark.django_db
def test_third_player_may_throw_rank_seen_only_on_defense(durak_deck_36, user_factory):
    """Third player can throw a queen when the only queen on table is the defender's card."""
    a = user_factory(username="pod_a")
    b = user_factory(username="pod_b")
    c = user_factory(username="pod_c")
    lobby = Lobby.objects.create(owner=a, name="podkidnut", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=4, card_count=36)
    trump = Card.objects.filter(special_card__isnull=True).first()
    game = Game.objects.create(
        lobby=lobby,
        trump_card=trump,
        status="in_progress",
        runtime_state={
            "phase": PHASE_BUILD,
            "attacker_id": str(a.id),
            "defender_id": str(b.id),
        },
    )
    for seat, u in enumerate((a, b, c), start=1):
        GamePlayer.objects.create(fools=game, user=u, seat_position=seat, cards_remaining=0)
    eight = Card.objects.filter(rank__value=8, special_card__isnull=True).first()
    queens = list(Card.objects.filter(rank__value=12, special_card__isnull=True)[:2])
    q_cover, q_hand = queens[0], queens[1]
    blocked = {eight.id, q_cover.id, q_hand.id}
    filler = list(Card.objects.filter(special_card__isnull=True).exclude(id__in=blocked)[:6])
    for i, card in enumerate(filler):
        PlayerHand.objects.create(fools=game, player=b, card=card, order_in_hand=i + 1)
    GamePlayer.objects.filter(fools=game, user=b).update(cards_remaining=len(filler))
    TableCard.objects.create(fools=game, attack_card=eight, defense_card=q_cover)
    PlayerHand.objects.create(fools=game, player=c, card=q_hand, order_in_hand=1)
    GamePlayer.objects.filter(fools=game, user=c).update(cards_remaining=1)

    play_attack(game, c, [q_hand.id])
    assert TableCard.objects.filter(fools=game).count() == 2


@pytest.mark.django_db
def test_throw_eight_when_two_tens_beaten_by_eight_and_queen(durak_deck_36, user_factory):
    """Ranks from all defense cards count with multiple table rows (two attacks)."""
    a = user_factory(username="mix_a")
    b = user_factory(username="mix_b")
    c = user_factory(username="mix_c")
    lobby = Lobby.objects.create(owner=a, name="mix-throw", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=4, card_count=36)
    trump = Card.objects.filter(special_card__isnull=True).first()
    game = Game.objects.create(
        lobby=lobby,
        trump_card=trump,
        status="in_progress",
        runtime_state={
            "phase": PHASE_BUILD,
            "attacker_id": str(a.id),
            "defender_id": str(b.id),
        },
    )
    for seat, u in enumerate((a, b, c), start=1):
        GamePlayer.objects.create(fools=game, user=u, seat_position=seat, cards_remaining=0)
    tens = list(Card.objects.filter(rank__value=10, special_card__isnull=True)[:2])
    eights = list(Card.objects.filter(rank__value=8, special_card__isnull=True)[:2])
    queens = list(Card.objects.filter(rank__value=12, special_card__isnull=True)[:1])
    blocked = {tens[0].id, tens[1].id, eights[0].id, eights[1].id, queens[0].id}
    filler = list(Card.objects.filter(special_card__isnull=True).exclude(id__in=blocked)[:6])
    for i, card in enumerate(filler):
        PlayerHand.objects.create(fools=game, player=b, card=card, order_in_hand=i + 1)
    GamePlayer.objects.filter(fools=game, user=b).update(cards_remaining=len(filler))
    TableCard.objects.create(fools=game, attack_card=tens[0], defense_card=eights[0])
    TableCard.objects.create(fools=game, attack_card=tens[1], defense_card=queens[0])
    PlayerHand.objects.create(fools=game, player=c, card=eights[1], order_in_hand=1)
    GamePlayer.objects.filter(fools=game, user=c).update(cards_remaining=1)

    assert 8 in _table_attack_ranks(game)
    play_attack(game, c, [eights[1].id])
    assert TableCard.objects.filter(fools=game).count() == 3


@pytest.mark.django_db
def test_beaten_attacks_do_not_use_up_the_defenders_hand(durak_deck_36, user_factory):
    """Three beaten attacks and three cards in hand still allow another throw."""
    attacker = user_factory(username="cap_a")
    defender = user_factory(username="cap_b")
    thrower = user_factory(username="cap_c")
    lobby = Lobby.objects.create(owner=attacker, name="cap", status="playing")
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
    for seat, user in enumerate((attacker, defender, thrower), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=0)
    sixes = list(Card.objects.filter(rank__value=6, special_card__isnull=True)[:4])
    covers = list(Card.objects.filter(rank__value=7, special_card__isnull=True)[:3])
    used = {card.id for card in sixes + covers}
    held = list(Card.objects.filter(special_card__isnull=True).exclude(id__in=used)[:3])
    for attack, cover in zip(sixes[:3], covers):
        TableCard.objects.create(fools=game, attack_card=attack, defense_card=cover)
    for index, card in enumerate(held):
        PlayerHand.objects.create(fools=game, player=defender, card=card, order_in_hand=index + 1)
    PlayerHand.objects.create(fools=game, player=thrower, card=sixes[3], order_in_hand=1)

    play_attack(game, thrower, [sixes[3].id])
    assert TableCard.objects.filter(fools=game).count() == 4


@pytest.mark.django_db
def test_uncovered_attacks_still_limit_the_throw(durak_deck_36, user_factory):
    """Open attacks already fill the defender's hand, so another card is refused."""
    attacker = user_factory(username="open_a")
    defender = user_factory(username="open_b")
    thrower = user_factory(username="open_c")
    lobby = Lobby.objects.create(owner=attacker, name="open-cap", status="playing")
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
    for seat, user in enumerate((attacker, defender, thrower), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=0)
    sixes = list(Card.objects.filter(rank__value=6, special_card__isnull=True)[:4])
    used = {card.id for card in sixes}
    held = list(Card.objects.filter(special_card__isnull=True).exclude(id__in=used)[:3])
    for attack in sixes[:3]:
        TableCard.objects.create(fools=game, attack_card=attack)
    for index, card in enumerate(held):
        PlayerHand.objects.create(fools=game, player=defender, card=card, order_in_hand=index + 1)
    PlayerHand.objects.create(fools=game, player=thrower, card=sixes[3], order_in_hand=1)

    with pytest.raises(GameError) as exc:
        play_attack(game, thrower, [sixes[3].id])
    assert exc.value.code == "rules"


@pytest.mark.django_db
def test_first_bout_stops_at_five_attacking_cards(durak_deck_36, user_factory):
    """Before the first discard the sixth attacking card is refused."""
    attacker = user_factory(username="five_a")
    defender = user_factory(username="five_b")
    thrower = user_factory(username="five_c")
    lobby = Lobby.objects.create(owner=attacker, name="five-cap", status="playing")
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
    for seat, user in enumerate((attacker, defender, thrower), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=0)
    attacks = [
        Card.objects.filter(rank__value=value, special_card__isnull=True).first()
        for value in (6, 7, 8, 9, 10)
    ]
    thrown = Card.objects.filter(rank__value=6, special_card__isnull=True).exclude(
        id=attacks[0].id
    ).first()
    used = {card.id for card in attacks} | {thrown.id}
    held = list(Card.objects.filter(special_card__isnull=True).exclude(id__in=used)[:6])
    for attack in attacks:
        TableCard.objects.create(fools=game, attack_card=attack)
    for index, card in enumerate(held):
        PlayerHand.objects.create(fools=game, player=defender, card=card, order_in_hand=index + 1)
    PlayerHand.objects.create(fools=game, player=thrower, card=thrown, order_in_hand=1)

    with pytest.raises(GameError) as exc:
        play_attack(game, thrower, [thrown.id])
    assert "5" in exc.value.message

    from fools.models import DiscardPile
    spare = Card.objects.filter(special_card__isnull=True).exclude(
        id__in=used | {card.id for card in held}
    ).first()
    DiscardPile.objects.create(fools=game, card=spare)
    play_attack(game, thrower, [thrown.id])
    assert TableCard.objects.filter(fools=game).count() == 6


@pytest.mark.django_db
def test_trump_is_drawn_last(test_user, second_user, durak_deck_36):
    """The face-up trump stays at the bottom until it is the last card dealt."""
    lobby = create_lobby(test_user, "trump-bottom", is_private=False)
    join_lobby(lobby, second_user)
    set_ready(lobby, test_user, True)
    set_ready(lobby, second_user, True)
    game = start_game(lobby, test_user)
    trump_id = game.trump_card_id
    while GameDeck.objects.filter(fools=game).count() > 1:
        GameDeck.draw_card(game)
    last = GameDeck.get_top_card(game)
    assert last.card_id == trump_id
    GameDeck.draw_card(game)
    assert not GameDeck.objects.filter(fools=game, card_id=trump_id).exists()


@pytest.mark.django_db
def test_empty_hand_is_not_asked_to_attack(durak_deck_36, user_factory):
    """After the deck is gone, a player with no cards does not open the next attack."""
    finished = user_factory(username="out_a")
    nxt = user_factory(username="out_b")
    third = user_factory(username="out_c")
    lobby = Lobby.objects.create(owner=finished, name="out-seats", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=4, card_count=36)
    trump = Card.objects.filter(special_card__isnull=True).first()
    game = Game.objects.create(
        lobby=lobby,
        trump_card=trump,
        status="in_progress",
        runtime_state={
            "phase": PHASE_BETWEEN,
            "attacker_id": str(finished.id),
            "defender_id": str(nxt.id),
        },
    )
    for seat, user in enumerate((finished, nxt, third), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=0)
    held = list(Card.objects.filter(special_card__isnull=True).exclude(id=trump.id)[:4])
    for index, card in enumerate(held[:2]):
        PlayerHand.objects.create(fools=game, player=nxt, card=card, order_in_hand=index + 1)
    for index, card in enumerate(held[2:]):
        PlayerHand.objects.create(fools=game, player=third, card=card, order_in_hand=index + 1)

    release_finished_seats(game)
    game.refresh_from_db()
    assert game.runtime_state["attacker_id"] == str(nxt.id)
    assert game.runtime_state["defender_id"] == str(third.id)


@pytest.mark.django_db
def test_take_waits_until_the_attacker_is_done(durak_deck_36, user_factory):
    """A take stays on the table until the other player confirms they are done."""
    attacker = user_factory(username="take_a")
    defender = user_factory(username="take_b")
    lobby = Lobby.objects.create(owner=attacker, name="take-wait", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=2, card_count=36)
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
    for seat, user in enumerate((attacker, defender), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=0)
    attack = Card.objects.filter(rank__value=6, special_card__isnull=True).first()
    extra = Card.objects.filter(rank__value=6, special_card__isnull=True).exclude(id=attack.id).first()
    held = list(
        Card.objects.filter(special_card__isnull=True).exclude(id__in=[attack.id, extra.id, trump.id])[:3]
    )
    TableCard.objects.create(fools=game, attack_card=attack)
    PlayerHand.objects.create(fools=game, player=attacker, card=extra, order_in_hand=1)
    for index, card in enumerate(held):
        PlayerHand.objects.create(fools=game, player=defender, card=card, order_in_hand=index + 1)

    take_table(game, defender)
    game.refresh_from_db()
    assert game.runtime_state["phase"] == PHASE_TAKING
    assert TableCard.objects.filter(fools=game, attack_card=attack).exists()

    pass_throw(game, attacker)
    game.refresh_from_db()
    assert game.runtime_state["phase"] == PHASE_BETWEEN
    assert game.runtime_state["attacker_id"] == str(attacker.id)
    assert game.runtime_state["defender_id"] == str(defender.id)
    assert not TableCard.objects.filter(fools=game).exists()
    assert PlayerHand.objects.filter(fools=game, player=defender, card=attack).exists()


@pytest.mark.django_db
def test_transfer_passes_the_attack_to_the_next_player(durak_deck_36, user_factory):
    """A same-rank pass makes the next seat the defender and keeps the attacker."""
    attacker = user_factory(username="pass_a")
    defender = user_factory(username="pass_b")
    nxt = user_factory(username="pass_c")
    lobby = Lobby.objects.create(owner=attacker, name="transfer", status="playing")
    LobbySettings.objects.create(
        lobby=lobby, max_players=3, card_count=36, is_transferable=True
    )
    trump = Card.objects.filter(special_card__isnull=True, rank__value=14).first()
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
    for seat, user in enumerate((attacker, defender, nxt), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=0)
    sixes = list(Card.objects.filter(rank__value=6, special_card__isnull=True)[:3])
    filler = list(
        Card.objects.filter(special_card__isnull=True).exclude(
            id__in=[card.id for card in sixes] + [trump.id]
        )[:4]
    )
    TableCard.objects.create(fools=game, attack_card=sixes[0])
    PlayerHand.objects.create(fools=game, player=defender, card=sixes[1], order_in_hand=1)
    PlayerHand.objects.create(fools=game, player=defender, card=sixes[2], order_in_hand=2)
    for index, card in enumerate(filler[:3]):
        PlayerHand.objects.create(fools=game, player=nxt, card=card, order_in_hand=index + 1)
    PlayerHand.objects.create(fools=game, player=attacker, card=filler[3], order_in_hand=1)

    transfer_attack(game, defender, [sixes[1].id, sixes[2].id])
    game.refresh_from_db()
    assert game.runtime_state["attacker_id"] == str(attacker.id)
    assert game.runtime_state["defender_id"] == str(nxt.id)
    assert TableCard.objects.filter(fools=game).count() == 3

    with pytest.raises(GameError):
        transfer_attack(game, nxt, [filler[0].id])


@pytest.mark.django_db
def test_transfer_swaps_roles_when_only_two_play(durak_deck_36, user_factory):
    """A two-player pass makes the passer the attacker and the other the defender.

    After the pile is beaten, only the passer may end the wave.
    """
    attacker = user_factory(username="pair_a")
    defender = user_factory(username="pair_b")
    lobby = Lobby.objects.create(owner=attacker, name="transfer-pair", status="playing")
    LobbySettings.objects.create(
        lobby=lobby, max_players=2, card_count=36, is_transferable=True
    )
    trump = Card.objects.filter(
        special_card__isnull=True, rank__value=14, suit__name="Hearts"
    ).first()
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
    for seat, user in enumerate((attacker, defender), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=0)
    six_clubs = Card.objects.get(
        special_card__isnull=True, rank__value=6, suit__name="Clubs"
    )
    six_spades = Card.objects.get(
        special_card__isnull=True, rank__value=6, suit__name="Spades"
    )
    seven_clubs = Card.objects.get(
        special_card__isnull=True, rank__value=7, suit__name="Clubs"
    )
    seven_spades = Card.objects.get(
        special_card__isnull=True, rank__value=7, suit__name="Spades"
    )
    spare = list(
        Card.objects.filter(special_card__isnull=True, rank__value=9).exclude(suit__name="Hearts")[:2]
    )
    TableCard.objects.create(fools=game, attack_card=six_clubs)
    PlayerHand.objects.create(fools=game, player=defender, card=six_spades, order_in_hand=1)
    PlayerHand.objects.create(fools=game, player=defender, card=spare[0], order_in_hand=2)
    PlayerHand.objects.create(fools=game, player=attacker, card=seven_clubs, order_in_hand=1)
    PlayerHand.objects.create(fools=game, player=attacker, card=seven_spades, order_in_hand=2)
    PlayerHand.objects.create(fools=game, player=attacker, card=spare[1], order_in_hand=3)

    transfer_attack(game, defender, [six_spades.id])
    game.refresh_from_db()
    assert game.runtime_state["attacker_id"] == str(defender.id)
    assert game.runtime_state["defender_id"] == str(attacker.id)
    assert TableCard.objects.filter(fools=game).count() == 2

    rows = {
        row.attack_card_id: row
        for row in TableCard.objects.filter(fools=game)
    }
    defend(game, attacker, rows[six_clubs.id].id, seven_clubs.id)
    defend(game, attacker, rows[six_spades.id].id, seven_spades.id)
    with pytest.raises(GameError) as exc:
        bito(game, attacker)
    assert exc.value.code == "turn"
    bito(game, defender)
    game.refresh_from_db()
    assert game.runtime_state["phase"] == PHASE_BETWEEN
    assert not TableCard.objects.filter(fools=game).exists()


@pytest.mark.django_db
def test_bito_waits_until_the_other_throwers_confirm(durak_deck_36, user_factory):
    """A beaten wave stays up until every seat that may throw in has confirmed."""
    attacker = user_factory(username="bito_wait_a")
    defender = user_factory(username="bito_wait_b")
    nxt = user_factory(username="bito_wait_c")
    lobby = Lobby.objects.create(owner=attacker, name="bito-wait", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=3, card_count=36)
    trump = Card.objects.filter(special_card__isnull=True, rank__value=14).first()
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
    for seat, user in enumerate((attacker, defender, nxt), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=1)
    six = Card.objects.filter(rank__value=6, suit__name="Hearts", special_card__isnull=True).first()
    cover = Card.objects.filter(rank__value=10, suit__name="Hearts", special_card__isnull=True).first()
    throw_in = Card.objects.filter(rank__value=6, special_card__isnull=True).exclude(id=six.id).first()
    spare = list(
        Card.objects.filter(special_card__isnull=True).exclude(
            id__in=[six.id, cover.id, throw_in.id, trump.id]
        )[:2]
    )
    TableCard.objects.create(fools=game, attack_card=six, defense_card=cover)
    PlayerHand.objects.create(fools=game, player=attacker, card=spare[0], order_in_hand=1)
    PlayerHand.objects.create(fools=game, player=defender, card=spare[1], order_in_hand=1)
    PlayerHand.objects.create(fools=game, player=nxt, card=throw_in, order_in_hand=1)

    bito(game, attacker)
    game.refresh_from_db()
    passed = [str(item) for item in (game.runtime_state.get("passed_ids") or [])]
    assert TableCard.objects.filter(fools=game).exists()
    assert game.runtime_state["phase"] == PHASE_BUILD
    assert str(attacker.id) in passed
    assert str(nxt.id) not in passed

    play_attack(game, nxt, [throw_in.id])
    game.refresh_from_db()
    assert TableCard.objects.filter(fools=game).count() == 2
    assert game.runtime_state.get("passed_ids") == []


@pytest.mark.django_db
def test_last_throw_confirm_discards_a_beaten_wave(durak_deck_36, user_factory):
    """Once the attacker and the other thrower have both confirmed, the wave ends."""
    attacker = user_factory(username="bito_done_a")
    defender = user_factory(username="bito_done_b")
    nxt = user_factory(username="bito_done_c")
    lobby = Lobby.objects.create(owner=attacker, name="bito-done", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=3, card_count=36)
    trump = Card.objects.filter(special_card__isnull=True, rank__value=14).first()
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
    for seat, user in enumerate((attacker, defender, nxt), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=1)
    six = Card.objects.filter(rank__value=6, suit__name="Hearts", special_card__isnull=True).first()
    cover = Card.objects.filter(rank__value=10, suit__name="Hearts", special_card__isnull=True).first()
    spare = list(
        Card.objects.filter(special_card__isnull=True).exclude(id__in=[six.id, cover.id, trump.id])[:2]
    )
    TableCard.objects.create(fools=game, attack_card=six, defense_card=cover)
    PlayerHand.objects.create(fools=game, player=attacker, card=spare[0], order_in_hand=1)
    PlayerHand.objects.create(fools=game, player=nxt, card=spare[1], order_in_hand=1)

    bito(game, attacker)
    pass_throw(game, nxt)
    game.refresh_from_db()
    assert not TableCard.objects.filter(fools=game).exists()
    assert game.runtime_state["phase"] == PHASE_BETWEEN


@pytest.mark.django_db
def test_take_passes_the_attack_to_the_next_seat(durak_deck_36, user_factory):
    """After a take, the seat after the taker opens, and the attacker defends."""
    attacker = user_factory(username="take3_a")
    defender = user_factory(username="take3_b")
    nxt = user_factory(username="take3_c")
    lobby = Lobby.objects.create(owner=attacker, name="take-next", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=3, card_count=36)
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
    for seat, user in enumerate((attacker, defender, nxt), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=1)
    attack = Card.objects.filter(rank__value=6, special_card__isnull=True).first()
    spare = list(
        Card.objects.filter(special_card__isnull=True).exclude(id__in=[attack.id, trump.id])[:3]
    )
    TableCard.objects.create(fools=game, attack_card=attack)
    PlayerHand.objects.create(fools=game, player=attacker, card=spare[0], order_in_hand=1)
    PlayerHand.objects.create(fools=game, player=defender, card=spare[1], order_in_hand=1)
    PlayerHand.objects.create(fools=game, player=nxt, card=spare[2], order_in_hand=1)

    take_table(game, defender)
    pass_throw(game, attacker)
    pass_throw(game, nxt)
    game.refresh_from_db()
    assert game.runtime_state["attacker_id"] == str(nxt.id)
    assert game.runtime_state["defender_id"] == str(attacker.id)
    assert PlayerHand.objects.filter(fools=game, player=defender, card=attack).exists()


@pytest.mark.django_db
def test_refill_gives_the_defender_the_last_cards(durak_deck_36, user_factory):
    """Two leftover deck cards go to the attacker and the next seat, not the defender."""
    attacker = user_factory(username="draw_a")
    defender = user_factory(username="draw_b")
    nxt = user_factory(username="draw_c")
    lobby = Lobby.objects.create(owner=attacker, name="draw-order", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=3, card_count=36)
    trump = Card.objects.filter(special_card__isnull=True, rank__value=14).first()
    game = Game.objects.create(
        lobby=lobby, trump_card=trump, status="in_progress", runtime_state={}
    )
    for seat, user in enumerate((attacker, defender, nxt), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=5)
    used = [trump.id]
    hands = list(Card.objects.filter(special_card__isnull=True).exclude(id__in=used)[:17])
    for offset, user in enumerate((attacker, defender, nxt)):
        for index, card in enumerate(hands[offset * 5:(offset + 1) * 5]):
            PlayerHand.objects.create(fools=game, player=user, card=card, order_in_hand=index + 1)
            used.append(card.id)
    for position, card in enumerate(hands[15:17]):
        GameDeck.objects.create(fools=game, card=card, position=position)

    _draw_round_after_discard(game, attacker.id, defender.id)

    assert PlayerHand.objects.filter(fools=game, player=attacker).count() == 6
    assert PlayerHand.objects.filter(fools=game, player=nxt).count() == 6
    assert PlayerHand.objects.filter(fools=game, player=defender).count() == 5
    assert not GameDeck.objects.filter(fools=game).exists()


@pytest.mark.django_db
def test_empty_hands_end_the_match_with_no_fool(durak_deck_36, user_factory):
    """A last beat that empties every hand finishes the match without a fool."""
    attacker = user_factory(username="draw_end_a")
    defender = user_factory(username="draw_end_b")
    lobby = Lobby.objects.create(owner=attacker, name="draw-end", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=2, card_count=36)
    trump = Card.objects.filter(special_card__isnull=True).first()
    game = Game.objects.create(
        lobby=lobby,
        trump_card=trump,
        status="in_progress",
        runtime_state={"phase": PHASE_BETWEEN, "attacker_id": str(attacker.id)},
    )
    for seat, user in enumerate((attacker, defender), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=0)
        LobbyPlayer.objects.create(lobby=lobby, user=user, status="playing")

    _maybe_finish_game(game)
    game.refresh_from_db()
    lobby.refresh_from_db()
    assert game.status == "finished"
    assert game.loser_id is None
    assert lobby.status == "waiting"


@pytest.mark.django_db
def test_defender_cannot_take_a_fully_beaten_table(durak_deck_36, user_factory):
    """A defender who has beaten every card cannot pick the table up."""
    attacker = user_factory(username="beat_a")
    defender = user_factory(username="beat_b")
    lobby = Lobby.objects.create(owner=attacker, name="no-take", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=2, card_count=36)
    trump = Card.objects.filter(special_card__isnull=True, suit__name="Clubs").first()
    attack = Card.objects.filter(rank__value=6, suit__name="Hearts", special_card__isnull=True).first()
    defense = Card.objects.filter(rank__value=10, suit__name="Hearts", special_card__isnull=True).first()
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
    for seat, user in enumerate((attacker, defender), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=0)
    TableCard.objects.create(fools=game, attack_card=attack, defense_card=defense)

    with pytest.raises(GameError) as exc:
        take_table(game, defender)
    assert exc.value.code == "state"


@pytest.mark.django_db
def test_one_remaining_hand_is_the_fool(durak_deck_36, user_factory):
    """An empty deck and a single hand left names that player the fool."""
    holder = user_factory(username="last_holder")
    other = user_factory(username="last_out")
    lobby = Lobby.objects.create(owner=holder, name="last-hand", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=2, card_count=36)
    trump = Card.objects.filter(special_card__isnull=True).first()
    game = Game.objects.create(
        lobby=lobby,
        trump_card=trump,
        status="in_progress",
        runtime_state={"phase": PHASE_BETWEEN, "attacker_id": str(other.id)},
    )
    GamePlayer.objects.create(fools=game, user=holder, seat_position=1, cards_remaining=1)
    GamePlayer.objects.create(fools=game, user=other, seat_position=2, cards_remaining=0)
    LobbyPlayer.objects.create(lobby=lobby, user=holder, status="playing")
    LobbyPlayer.objects.create(lobby=lobby, user=other, status="playing")
    card = Card.objects.filter(special_card__isnull=True).exclude(id=trump.id).first()
    PlayerHand.objects.create(fools=game, player=holder, card=card, order_in_hand=1)

    _maybe_finish_game(game)
    game.refresh_from_db()
    lobby.refresh_from_db()
    assert game.status == "finished"
    assert game.loser_id == holder.id
    assert lobby.status == "waiting"


@pytest.mark.django_db
def test_surrender_finishes_and_keeps_the_lobby_seat(durak_deck_36, user_factory):
    """Surrender names the caller the fool and leaves them seated."""
    caller = user_factory(username="surrender_a")
    other = user_factory(username="surrender_b")
    lobby = Lobby.objects.create(owner=caller, name="surrender", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=2, card_count=36)
    trump = Card.objects.filter(special_card__isnull=True).first()
    game = Game.objects.create(lobby=lobby, trump_card=trump, status="in_progress")
    for seat, user in enumerate((caller, other), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=1)
        LobbyPlayer.objects.create(lobby=lobby, user=user, status="playing")

    surrender_game(game, caller)
    game.refresh_from_db()
    lobby.refresh_from_db()
    seat = LobbyPlayer.objects.get(lobby=lobby, user=caller)
    assert game.status == "finished"
    assert game.loser_id == caller.id
    assert seat.status != "left"
    assert lobby.status == "waiting"


@pytest.mark.django_db
def test_surrender_rejects_someone_who_is_not_seated(durak_deck_36, user_factory):
    """A user with no seat cannot end the match."""
    seated = user_factory(username="surrender_seat")
    outsider = user_factory(username="surrender_out")
    lobby = Lobby.objects.create(owner=seated, name="surrender-out", status="playing")
    LobbySettings.objects.create(lobby=lobby, max_players=2, card_count=36)
    trump = Card.objects.filter(special_card__isnull=True).first()
    game = Game.objects.create(lobby=lobby, trump_card=trump, status="in_progress")
    GamePlayer.objects.create(fools=game, user=seated, seat_position=1, cards_remaining=1)

    with pytest.raises(GameError) as exc:
        surrender_game(game, outsider)
    assert exc.value.code == "forbidden"
    game.refresh_from_db()
    assert game.status == "in_progress"


@pytest.mark.django_db
def test_surrender_of_a_finished_match_keeps_the_loser(durak_deck_36, user_factory):
    """A second surrender does not replace the player who already lost."""
    first = user_factory(username="surrender_first")
    loser = user_factory(username="surrender_loser")
    lobby = Lobby.objects.create(owner=first, name="surrender-again", status="waiting")
    LobbySettings.objects.create(lobby=lobby, max_players=2, card_count=36)
    trump = Card.objects.filter(special_card__isnull=True).first()
    game = Game.objects.create(lobby=lobby, trump_card=trump, status="finished", loser=loser)
    for seat, user in enumerate((first, loser), start=1):
        GamePlayer.objects.create(fools=game, user=user, seat_position=seat, cards_remaining=0)

    returned = surrender_game(game, first)
    returned.refresh_from_db()
    assert returned.id == game.id
    assert returned.loser_id == loser.id


def _ready_pair(owner, other):
    lobby = create_lobby(owner, "again", is_private=False, max_players=2)
    join_lobby(lobby, other)
    set_ready(lobby, owner, True)
    set_ready(lobby, other, True)
    return lobby


@pytest.mark.django_db
def test_host_can_rematch_a_finished_game(test_user, second_user, durak_deck_36):
    """The host deals a new match for whoever is still seated."""
    lobby = _ready_pair(test_user, second_user)
    game = start_game(lobby, test_user)
    game.status = "finished"
    game.save(update_fields=["status"])
    lobby.status = "waiting"
    lobby.save(update_fields=["status"])
    LobbyPlayer.objects.filter(lobby=lobby).update(status="waiting")

    new_game = rematch(game, test_user)
    game.refresh_from_db()
    assert new_game.id != game.id
    assert new_game.status == "in_progress"
    assert game.status == "finished"


@pytest.mark.django_db
def test_rematch_is_refused_for_a_player_who_is_not_the_host(test_user, second_user, durak_deck_36):
    lobby = _ready_pair(test_user, second_user)
    game = start_game(lobby, test_user)
    game.status = "finished"
    game.save(update_fields=["status"])
    lobby.status = "waiting"
    lobby.save(update_fields=["status"])
    LobbyPlayer.objects.filter(lobby=lobby).update(status="waiting")

    with pytest.raises(GameError) as exc:
        rematch(game, second_user)
    assert exc.value.code == "forbidden"
    assert Game.objects.filter(lobby=lobby).count() == 1


@pytest.mark.django_db
def test_rematch_is_refused_while_the_match_is_running(test_user, second_user, durak_deck_36):
    lobby = _ready_pair(test_user, second_user)
    game = start_game(lobby, test_user)

    with pytest.raises(GameError) as exc:
        rematch(game, test_user)
    assert exc.value.code == "state"
    assert Game.objects.filter(lobby=lobby).count() == 1
