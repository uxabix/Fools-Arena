"""Per-viewer cache of the masked table snapshot.

A GET of the match state is safe to reuse until the table changes. Each
payload is stored under the viewer id, so one player never receives another
player's hand. A table broadcast bumps the generation and the next GET
rebuilds the snapshot from the database. If the cache cannot be reached,
the caller builds the snapshot as usual.
"""

from __future__ import annotations

import logging

from django.core.cache import cache

logger = logging.getLogger(__name__)

_GEN_TTL = 60 * 60 * 24
_STATE_TTL = 60


def _gen_key(game_id) -> str:
    return f"fools-game-state-gen:{game_id}"


def _state_key(game_id, user_id, generation: int) -> str:
    return f"fools-game-state:{game_id}:{user_id}:{generation}"


def game_state_generation(game_id) -> int:
    """Return the current cache generation for ``game_id``.

    A missing key means generation 0. A cache error also returns 0 so the
    caller can skip the cache and read the database.
    """
    try:
        value = cache.get(_gen_key(game_id))
    except Exception:
        logger.warning("Game state cache generation read failed game=%s", game_id)
        return 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def bump_game_state_cache(game_id) -> None:
    """Advance the generation so later GETs rebuild the table snapshot."""
    key = _gen_key(game_id)
    try:
        try:
            cache.incr(key)
        except ValueError:
            cache.set(key, 1, timeout=_GEN_TTL)
    except Exception:
        logger.warning("Game state cache generation bump failed game=%s", game_id)


def read_cached_game_state(game_id, user_id, generation: int):
    """Return a cached snapshot for this viewer, or ``None`` on a miss."""
    try:
        payload = cache.get(_state_key(game_id, user_id, generation))
    except Exception:
        logger.warning(
            "Game state cache read failed game=%s user=%s",
            game_id,
            user_id,
        )
        return None
    return payload if isinstance(payload, dict) else None


def store_cached_game_state(game_id, user_id, generation: int, payload: dict) -> None:
    """Remember ``payload`` for this viewer until the generation changes."""
    try:
        cache.set(
            _state_key(game_id, user_id, generation),
            payload,
            timeout=_STATE_TTL,
        )
    except Exception:
        logger.warning(
            "Game state cache write failed game=%s user=%s",
            game_id,
            user_id,
        )
