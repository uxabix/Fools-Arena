"""Table snapshots must not outlive a committed move."""

import pytest
from django.db import transaction
from django.urls import reverse
from rest_framework.test import APIClient

from fools.realtime import broadcast_game
from fools.state_cache import game_state_generation
from fools.tests.test_game_api import _card, _seat, _table


@pytest.mark.django_db(transaction=True)
def test_game_broadcast_waits_until_the_transaction_commits(test_user, second_user, durak_deck_36):
    """A socket ping and cache bump stay unpublished while the match row is still open."""
    game = _table(test_user, second_user)
    before = game_state_generation(game.id)

    with transaction.atomic():
        broadcast_game(game.id, "game_update", {})
        assert game_state_generation(game.id) == before

    assert game_state_generation(game.id) == before + 1


@pytest.mark.django_db(transaction=True)
def test_state_get_after_bito_sees_the_cleared_table(test_user, second_user, durak_deck_36):
    """Reload after Beaten must not keep serving the snapshot from before the wave ended."""
    game = _table(test_user, second_user, phase="build")
    _seat(game, test_user, 1, _card("Diamonds", 9))
    _seat(game, second_user, 2, _card("Clubs", 10))
    from fools.models import TableCard

    TableCard.objects.create(
        fools=game,
        attack_card=_card("Hearts", 6),
        defense_card=_card("Hearts", 7),
    )
    api = APIClient()
    api.force_login(test_user)
    before = api.get(reverse("api-fools-state", kwargs={"game_id": game.id}))
    assert before.status_code == 200
    assert before.data["table"]
    assert str(test_user.id) in before.data["runtime"]["pending_ids"]

    played = api.post(reverse("api-fools-bito", kwargs={"game_id": game.id}), {}, format="json")
    assert played.status_code == 200
    assert played.data["table"] == []

    after = api.get(reverse("api-fools-state", kwargs={"game_id": game.id}))
    assert after.status_code == 200
    assert after.data["table"] == []
    assert after.data["runtime"]["phase"] == "between"
    assert after.data["runtime"]["pending_ids"] == []
