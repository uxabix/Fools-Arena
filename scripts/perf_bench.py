"""Standalone performance bench for a locally running Django-Durak server.

Run ``python scripts/perf_bench.py`` with the Docker Compose stack running.
The first run installs ``aiohttp`` into the ignored ``.venv/perf-bench`` and
creates eight temporary local users via the running ``web`` container. Those
users and the game created by the bench remain in the database.

Examples::

    python scripts/perf_bench.py
    python scripts/perf_bench.py --player alice:secret --player bob:secret
    python scripts/perf_bench.py --base-url http://127.0.0.1:8000 \
        --game-id 00000000-0000-0000-0000-000000000000 \
        --player alice:secret --player bob:secret --markdown
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import math
import os
import secrets
import shutil
import statistics
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import urlopen
from uuid import UUID

try:
    import aiohttp
    from yarl import URL
except ModuleNotFoundError:
    aiohttp = None
    URL = None


REST_SEQUENTIAL_REQUESTS = 100
REST_PARALLEL_REQUESTS = 50
HAND_SORTS = (
    "suit-left",
    "suit-right",
    "rank-ltr",
    "rank-rtl",
    "dealt",
    "dealt-rev",
)
CSRF_COOKIE_NAME = "csrftoken"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_SERVICE = "web"
DEFAULT_PLAYER_COUNT = 8
CREATE_USERS_CODE = """
import json
import sys
from django.contrib.auth import get_user_model
from django.db import transaction

payload = json.loads(sys.stdin.read())
User = get_user_model()
with transaction.atomic():
    usernames = []
    for item in payload:
        user = User.objects.create_user(
            username=item["username"], password=item["password"]
        )
        usernames.append(user.username)
print(json.dumps(usernames))
"""


class BenchError(Exception):
    """An actionable setup or protocol error encountered by the bench."""


class PlayerClient:
    """One authenticated user with its own HTTP session and cookies."""

    def __init__(self, base_url: str, username: str, password: str, timeout: float):
        if aiohttp is None:
            raise BenchError(
                "HTTP/WebSocket requires aiohttp. Install it with "
                "python -m pip install aiohttp."
            )
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.timeout = timeout
        self.user_id: str | None = None
        self.session = aiohttp.ClientSession(
            cookie_jar=aiohttp.CookieJar(unsafe=True),
            timeout=aiohttp.ClientTimeout(total=timeout),
        )

    def url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def csrf_token(self) -> str | None:
        cookie = self.session.cookie_jar.filter_cookies(URL(self.base_url)).get(
            CSRF_COOKIE_NAME
        )
        return cookie.value if cookie else None

    async def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, Any]:
        headers = {"Accept": "application/json"}
        if method.upper() not in {"GET", "HEAD", "OPTIONS"}:
            token = self.csrf_token()
            if token:
                headers["X-CSRFToken"] = token
            parsed_url = urlsplit(self.base_url)
            headers["Origin"] = f"{parsed_url.scheme}://{parsed_url.netloc}"
        async with self.session.request(
            method,
            self.url(path),
            json=payload,
            headers=headers,
        ) as response:
            raw = await response.text()
            try:
                body = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                body = {"detail": raw[:500]} if raw else None
            return response.status, body

    async def login(self) -> None:
        try:
            async with self.session.get(self.url("/accounts/login/")) as response:
                await response.read()
            if not self.csrf_token():
                raise BenchError(
                    f"Could not get a CSRF cookie for {self.username}. "
                    f"Check that /accounts/login/ is reachable and the CSRF cookie name."
                )
            status_code, body = await self.request(
                "POST",
                "/api/accounts/auth/login/",
                {"username": self.username, "password": self.password},
            )
            if status_code != 200:
                raise BenchError(
                    f"Login failed for {self.username} "
                    f"(HTTP {status_code}): {_detail(body)}"
                )
            status_code, profile = await self.request(
                "GET", "/api/accounts/auth/profile/"
            )
            if status_code != 200 or not isinstance(profile, dict) or "id" not in profile:
                raise BenchError(
                    f"Could not load the profile for {self.username} "
                    f"(HTTP {status_code}): {_detail(profile)}"
                )
            self.user_id = str(profile["id"])
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise BenchError(f"Connection error while logging in {self.username}: {exc}") from exc

    async def close(self) -> None:
        await self.session.close()


def _detail(body: Any) -> str:
    if isinstance(body, dict):
        return str(body.get("detail") or body.get("code") or body)[:300]
    return str(body)[:300]


def _parse_player(value: str) -> tuple[str, str]:
    username, separator, password = value.partition(":")
    if not separator or not username or not password:
        raise argparse.ArgumentTypeError(
            "expected USERNAME:PASSWORD (the password may contain colons)"
        )
    return username, password


def _ensure_aiohttp_or_reexec() -> int:
    """Install the one optional dependency into an ignored venv and relaunch."""
    if aiohttp is not None:
        return 0

    venv_dir = PROJECT_ROOT / ".venv" / "perf-bench"
    python_path = (
        venv_dir / "Scripts" / "python.exe"
        if os.name == "nt"
        else venv_dir / "bin" / "python"
    )
    if not python_path.is_file():
        created = subprocess.run(
            [sys.executable, "-m", "venv", str(venv_dir)],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if created.returncode:
            detail = (created.stderr or created.stdout).strip()
            raise BenchError(
                "Could not prepare .venv/perf-bench. Check the "
                f"Python/venv installation. {detail}"
            )

    has_aiohttp = subprocess.run(
        [str(python_path), "-c", "import aiohttp"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if has_aiohttp.returncode:
        installed = subprocess.run(
            [
                str(python_path),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-input",
                "aiohttp",
            ],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if installed.returncode:
            detail = (installed.stderr or installed.stdout).strip()
            raise BenchError(
                "Could not install aiohttp into .venv/perf-bench automatically. "
                "Check PyPI access or install it manually with "
                "python -m pip install aiohttp. "
                f"{detail[-1200:]}"
            )

    return subprocess.run(
        [str(python_path), str(Path(__file__).resolve()), *sys.argv[1:]],
        cwd=PROJECT_ROOT,
        check=False,
    ).returncode


def _require_local_base_url(base_url: str) -> None:
    hostname = (urlsplit(base_url).hostname or "").lower()
    is_local = hostname == "localhost"
    if not is_local:
        try:
            is_local = ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            is_local = False
    if not is_local:
        raise BenchError(
            "Automatic test-user setup is allowed only for a local address "
            "(localhost/127.0.0.1/::1). Pass --player for any other server."
        )


def _check_local_server(base_url: str) -> None:
    try:
        with urlopen(f"{base_url}/accounts/login/", timeout=5) as response:
            if response.status >= 400:
                raise BenchError(
                    f"The local server returned HTTP {response.status} on "
                    "the login page. Make sure Docker Compose is running."
                )
    except URLError as exc:
        raise BenchError(
            f"Could not connect to {base_url}. Start Docker Compose first "
            f"(Daphne on port 8000): {exc}"
        ) from exc


def _create_local_players() -> list[tuple[str, str]]:
    docker = shutil.which("docker")
    if not docker:
        raise BenchError(
            "The docker command was not found in PATH. Install and start Docker Desktop "
            "and Docker Compose."
        )

    players = [
        (f"perfbench_{secrets.token_hex(8)}", secrets.token_urlsafe(32))
        for _ in range(DEFAULT_PLAYER_COUNT)
    ]
    payload = json.dumps(
        [{"username": username, "password": password} for username, password in players]
    )
    command = [
        docker,
        "compose",
        "exec",
        "-T",
        COMPOSE_SERVICE,
        "python",
        "manage.py",
        "shell",
        "-c",
        CREATE_USERS_CODE,
    ]
    try:
        result = subprocess.run(
            command,
            cwd=PROJECT_ROOT,
            input=payload,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise BenchError(
            "Creating test users in Docker exceeded 60 seconds. "
            "Check the web and PostgreSQL containers."
        ) from exc
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise BenchError(
            f"Could not create test users through Docker "
            f"Compose (service {COMPOSE_SERVICE}). Make sure the web container "
            f"is running, migrations are applied, and the database is reachable. {detail[-1500:]}"
        )

    try:
        created_usernames = json.loads(result.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        raise BenchError(
            "The web container did not confirm user creation. "
            f"Response: {result.stdout[-500:]}"
        ) from exc
    expected_usernames = [username for username, _ in players]
    if created_usernames != expected_usernames:
        raise BenchError(
            "The web container returned unexpected names for the created users."
        )
    return players


def _percentile(samples: list[float], percentile: float) -> float | None:
    if not samples:
        return None
    ordered = sorted(samples)
    index = max(0, math.ceil(percentile * len(ordered)) - 1)
    return ordered[index]


def _timing_summary(samples: list[float]) -> dict[str, float | int | None]:
    if not samples:
        return {
            "count": 0,
            "mean_ms": None,
            "median_ms": None,
            "p95_ms": None,
            "min_ms": None,
            "max_ms": None,
        }
    return {
        "count": len(samples),
        "mean_ms": statistics.fmean(samples),
        "median_ms": statistics.median(samples),
        "p95_ms": _percentile(samples, 0.95),
        "min_ms": min(samples),
        "max_ms": max(samples),
    }


async def _create_game(clients: list[PlayerClient]) -> str:
    lobby_payload = {
        "name": f"Perf bench {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
        "is_private": False,
        "max_players": len(clients),
        "card_count": 52,
        "is_transferable": False,
        "neighbor_throw_only": False,
        "allow_jokers": False,
        "fill_with_bots": False,
        "share_hand_signals": True,
    }
    status_code, lobby = await clients[0].request(
        "POST", "/api/fools/lobbies/", lobby_payload
    )
    if status_code != 201 or not isinstance(lobby, dict) or not lobby.get("id"):
        raise BenchError(
            f"Could not create the test lobby (HTTP {status_code}): {_detail(lobby)}"
        )
    lobby_id = str(lobby["id"])

    for client in clients[1:]:
        status_code, body = await client.request(
            "POST", f"/api/fools/lobbies/{lobby_id}/join/", {}
        )
        if status_code not in {200, 201}:
            raise BenchError(
                f"Could not add {client.username} to the test lobby "
                f"(HTTP {status_code}): {_detail(body)}"
            )

    for client in clients:
        status_code, body = await client.request(
            "POST", f"/api/fools/lobbies/{lobby_id}/ready/", {"ready": True}
        )
        if status_code != 200:
            raise BenchError(
                f"Could not mark {client.username} ready "
                f"(HTTP {status_code}): {_detail(body)}"
            )

    status_code, game = await clients[0].request(
        "POST", f"/api/fools/lobbies/{lobby_id}/start/", {}
    )
    if status_code != 201 or not isinstance(game, dict) or not game.get("id"):
        raise BenchError(
            f"Could not start the test game (HTTP {status_code}): "
            f"{_detail(game)}"
        )
    return str(game["id"])


async def _load_states(
    clients: list[PlayerClient], game_id: str
) -> dict[str, dict[str, Any]]:
    async def load(client: PlayerClient) -> tuple[str, int, Any]:
        status_code, body = await client.request("GET", f"/api/fools/games/{game_id}/")
        return client.user_id or client.username, status_code, body

    results = await asyncio.gather(*(load(client) for client in clients))
    states: dict[str, dict[str, Any]] = {}
    for user_id, status_code, body in results:
        if status_code != 200 or not isinstance(body, dict):
            raise BenchError(
                f"Could not read the game state for participant {user_id} "
                f"(HTTP {status_code}): {_detail(body)}. Make sure every "
                f"given user is seated in the game."
            )
        states[user_id] = body
    return states


async def _run_rest_bench(
    clients: list[PlayerClient], game_id: str
) -> dict[str, Any]:
    path = f"/api/fools/games/{game_id}/"

    async def timed_get(client: PlayerClient) -> tuple[int | None, float, str | None]:
        started = time.perf_counter()
        try:
            status_code, _ = await client.request("GET", path)
            return status_code, (time.perf_counter() - started) * 1000, None
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            return None, (time.perf_counter() - started) * 1000, str(exc)

    sequential = []
    for index in range(REST_SEQUENTIAL_REQUESTS):
        sequential.append(await timed_get(clients[index % len(clients)]))

    parallel_started = time.perf_counter()
    parallel = await asyncio.gather(
        *(
            timed_get(clients[index % len(clients)])
            for index in range(REST_PARALLEL_REQUESTS)
        )
    )
    parallel_wall_ms = (time.perf_counter() - parallel_started) * 1000

    def summarize(results: list[tuple[int | None, float, str | None]]) -> dict[str, Any]:
        statuses = Counter(str(status_code) if status_code is not None else "network error"
                           for status_code, _, _ in results)
        errors = [error for _, _, error in results if error]
        return {
            "requested": len(results),
            "successful": sum(1 for status_code, _, _ in results if status_code == 200),
            "failed": sum(1 for status_code, _, _ in results if status_code != 200),
            "status_counts": dict(statuses),
            "timing": _timing_summary([elapsed for _, elapsed, _ in results]),
            "errors": errors[:5],
        }

    return {
        "sequential": summarize(sequential),
        "parallel": {
            **summarize(parallel),
            "wall_ms": parallel_wall_ms,
            "clients": len(clients),
        },
    }


async def _receive_matching_signal(
    socket: aiohttp.ClientWebSocketResponse,
    expected: dict[str, Any],
    started_ns: int,
    timeout: float,
) -> float:
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError("timed out waiting for hand_signal")
        message = await asyncio.wait_for(socket.receive_json(), timeout=remaining)
        if message == expected:
            return (time.perf_counter_ns() - started_ns) / 1_000_000


async def _initial_ws_message(
    socket: aiohttp.ClientWebSocketResponse,
) -> Any:
    try:
        return await asyncio.wait_for(socket.receive_json(), timeout=0.15)
    except asyncio.TimeoutError:
        return None


async def _run_websocket_bench(
    clients: list[PlayerClient],
    states: dict[str, dict[str, Any]],
    game_id: str,
    timeout: float,
) -> dict[str, Any]:
    sockets: list[aiohttp.ClientWebSocketResponse] = []
    errors: list[str] = []
    delays: list[float] = []
    round_trips: list[float] = []
    expected_deliveries = len(clients) * len(clients)
    try:
        for client in clients:
            parsed = urlsplit(client.url(f"/ws/games/{game_id}/"))
            ws_scheme = "wss" if parsed.scheme == "https" else "ws"
            ws_url = urlunsplit(
                (ws_scheme, parsed.netloc, parsed.path, parsed.query, parsed.fragment)
            )
            sockets.append(await client.session.ws_connect(ws_url))

        initial = await asyncio.gather(*(_initial_ws_message(socket) for socket in sockets))
        latest_by_user: dict[str, dict[str, Any]] = {}
        for message in initial:
            if not isinstance(message, dict) or message.get("event") != "hand_signals":
                continue
            payload = message.get("payload") or {}
            for signal in payload.get("signals", []):
                if isinstance(signal, dict) and signal.get("user_id") is not None:
                    latest_by_user[str(signal["user_id"])] = signal

        for actor_index, (client, socket) in enumerate(zip(clients, sockets)):
            user_id = client.user_id or ""
            state = states.get(user_id, {})
            player = next(
                (
                    row
                    for row in state.get("players", [])
                    if str(row.get("user_id")) == user_id
                ),
                None,
            )
            hand = player.get("hand") if isinstance(player, dict) else None
            if not isinstance(hand, list) or not hand:
                errors.append(f"{client.username}: no readable hand for hand_signal")
                continue

            old_signal = latest_by_user.get(user_id, {})
            sort = next(
                (candidate for candidate in HAND_SORTS if candidate != old_signal.get("sort")),
                HAND_SORTS[actor_index % len(HAND_SORTS)],
            )
            selected = [actor_index % len(hand)]
            signal_payload = {"user_id": user_id, "sort": sort, "selected": selected}
            expected = {"event": "hand_signal", "payload": signal_payload}
            started_ns = time.perf_counter_ns()
            receivers = [
                asyncio.create_task(
                    _receive_matching_signal(peer_socket, expected, started_ns, timeout)
                )
                for peer_socket in sockets
            ]
            await asyncio.sleep(0)
            try:
                await socket.send_json(
                    {
                        "action": "hand_signal",
                        "sort": sort,
                        "selected": selected,
                    }
                )
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                errors.append(f"{client.username}: send failed: {exc}")
                for task in receivers:
                    task.cancel()
                await asyncio.gather(*receivers, return_exceptions=True)
                continue

            arrivals = await asyncio.gather(*receivers, return_exceptions=True)
            for peer, arrival in zip(clients, arrivals):
                if isinstance(arrival, BaseException):
                    errors.append(f"{client.username} → {peer.username}: {arrival}")
                else:
                    delays.append(arrival)
            if any(isinstance(arrival, BaseException) for arrival in arrivals):
                continue
            round_trips.append(max(arrivals))

        return {
            "participants": len(clients),
            "expected_deliveries": expected_deliveries,
            "received_deliveries": len(delays),
            "broadcast_latency": _timing_summary(delays),
            "last_participant_latency": _timing_summary(round_trips),
            "errors": errors[:20],
        }
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        errors.append(f"WebSocket connection error: {exc}")
        return {
            "participants": len(clients),
            "expected_deliveries": expected_deliveries,
            "received_deliveries": len(delays),
            "broadcast_latency": _timing_summary(delays),
            "last_participant_latency": _timing_summary(round_trips),
            "errors": errors[:20],
        }
    finally:
        await asyncio.gather(*(socket.close() for socket in sockets), return_exceptions=True)


def _aggregate_state(
    clients: list[PlayerClient], states: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    first = next(iter(states.values()))
    hands: dict[str, set[str]] = {}
    for client in clients:
        user_id = client.user_id or ""
        state = states[user_id]
        player = next(
            (row for row in state.get("players", []) if str(row.get("user_id")) == user_id),
            None,
        )
        own_hand = player.get("hand") if isinstance(player, dict) else None
        if not isinstance(own_hand, list):
            raise BenchError(f"Could not read the hand of {client.username}.")
        hands[user_id] = {str(card.get("id")) for card in own_hand if card.get("id")}
    return {
        "status": first.get("status"),
        "runtime": first.get("runtime") or {},
        "table": first.get("table") or [],
        "hands": hands,
        "deck_remaining": first.get("deck_remaining"),
        "discard_count": first.get("discard_count"),
    }


def _card_total(snapshot: dict[str, Any]) -> int:
    on_table = sum(
        1 + (1 if row.get("defense") else 0) for row in snapshot["table"]
    )
    return (
        sum(len(hand) for hand in snapshot["hands"].values())
        + on_table
        + int(snapshot["deck_remaining"] or 0)
        + int(snapshot["discard_count"] or 0)
    )


async def _run_concurrency_check(
    clients: list[PlayerClient],
    game_id: str,
    before_states: dict[str, dict[str, Any]],
    conflict_count: int,
    timeout: float,
) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        before = _aggregate_state(clients, before_states)
    except BenchError as exc:
        return {"passed": False, "reason": str(exc), "requests": 0}

    runtime = before["runtime"]
    phase = runtime.get("phase")
    if before["status"] != "in_progress" or phase not in {
        "between", "build", "defend", "taking"
    }:
        return {
            "passed": False,
            "reason": f"The conflicting attack needs an active game phase; got phase={phase!r}.",
            "requests": 0,
        }
    if phase == "between" and before["table"]:
        return {
            "passed": False,
            "reason": "Phase between must have an empty table.",
            "requests": 0,
        }

    attacker_id = str(runtime.get("attacker_id") or "")
    actor = next((client for client in clients if client.user_id == attacker_id), None)
    if actor is None:
        return {
            "passed": False,
            "reason": "The attacker_id user is not among the given --player accounts.",
            "requests": 0,
        }
    actor_state = before_states[attacker_id]
    actor_row = next(
        (row for row in actor_state.get("players", []) if str(row.get("user_id")) == attacker_id),
        None,
    )
    hand = actor_row.get("hand") if isinstance(actor_row, dict) else None
    if not isinstance(hand, list) or len(hand) <= 1:
        return {
            "passed": False,
            "reason": "The attacker must have a readable hand of at least two cards.",
            "requests": 0,
        }

    chosen_card: dict[str, Any] | None = None
    if phase == "between":
        chosen_card = hand[0]
    else:
        table_ranks = {
            card.get("value")
            for row in before["table"]
            for card in (row.get("attack") or {},)
            if card.get("value") is not None
        }
        chosen_card = next(
            (card for card in hand if card.get("value") in table_ranks), None
        )
    if not chosen_card or not chosen_card.get("id"):
        return {
            "passed": False,
            "reason": "No legal attacker card was found for the current table.",
            "requests": 0,
        }

    payload = {"card_ids": [str(chosen_card["id"])]}
    gate = asyncio.Event()

    async def conflicting_request() -> tuple[int | None, float, str | None]:
        await gate.wait()
        request_started = time.perf_counter()
        try:
            status_code, body = await actor.request(
                "POST", f"/api/fools/games/{game_id}/attack/", payload
            )
            diagnostic = (
                f"HTTP {status_code}: {_detail(body)}"
                if status_code not in {200, 400}
                else None
            )
            return (
                status_code,
                (time.perf_counter() - request_started) * 1000,
                diagnostic,
            )
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            return None, (time.perf_counter() - request_started) * 1000, str(exc)

    tasks = [asyncio.create_task(conflicting_request()) for _ in range(conflict_count)]
    gate.set()
    outcomes = await asyncio.gather(*tasks)
    elapsed_ms = (time.perf_counter() - started) * 1000

    try:
        after_states = await _load_states(clients, game_id)
        after = _aggregate_state(clients, after_states)
        state_checks = _check_game_state_after_conflict(
            before, after, attacker_id, str(chosen_card["id"]), phase
        )
    except (BenchError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
        after = None
        state_checks = {"consistent": False, "reason": str(exc)}

    statuses = Counter(
        str(status_code) if status_code is not None else "network error"
        for status_code, _, _ in outcomes
    )
    network_errors = [error for _, _, error in outcomes if error]
    accepted = sum(1 for status_code, _, _ in outcomes if status_code == 200)
    rejected = sum(1 for status_code, _, _ in outcomes if status_code == 400)
    passed = (
        accepted == 1
        and rejected == conflict_count - 1
        and not network_errors
        and state_checks.get("consistent", False)
    )
    return {
        "passed": passed,
        "requests": conflict_count,
        "accepted_200": accepted,
        "rejected_400": rejected,
        "status_counts": dict(statuses),
        "elapsed_ms": elapsed_ms,
        "request_latency": _timing_summary([elapsed for _, elapsed, _ in outcomes]),
        "state_checks": state_checks,
        "errors": network_errors[:5],
    }


def _check_game_state_after_conflict(
    before: dict[str, Any],
    after: dict[str, Any],
    attacker_id: str,
    card_id: str,
    phase: str,
) -> dict[str, Any]:
    before_rows = {str(row.get("id")): row for row in before["table"]}
    after_rows = {str(row.get("id")): row for row in after["table"]}
    added_ids = set(after_rows) - set(before_rows)
    expected_phase = "build" if phase == "between" else phase
    checks = {
        "game_active": after["status"] == "in_progress",
        "one_table_row_added": len(added_ids) == 1,
        "previous_table_unchanged": all(
            after_rows.get(row_id) == row for row_id, row in before_rows.items()
        ),
        "attacking_card_on_table": any(
            str(after_rows[row_id].get("attack", {}).get("id")) == card_id
            and after_rows[row_id].get("defense") is None
            for row_id in added_ids
        ),
        "attacker_card_removed_once": (
            card_id in before["hands"].get(attacker_id, set())
            and card_id not in after["hands"].get(attacker_id, set())
            and len(before["hands"].get(attacker_id, set()))
            == len(after["hands"].get(attacker_id, set())) + 1
        ),
        "other_hands_unchanged": all(
            before["hands"].get(user_id) == after["hands"].get(user_id)
            for user_id in before["hands"]
            if user_id != attacker_id
        ),
        "deck_and_discard_unchanged": (
            before["deck_remaining"] == after["deck_remaining"]
            and before["discard_count"] == after["discard_count"]
        ),
        "phase_consistent": after["runtime"].get("phase") == expected_phase,
        "card_conservation": _card_total(before) == _card_total(after),
    }
    return {"consistent": all(checks.values()), "checks": checks}


def _format_ms(value: float | int | None) -> str:
    return "—" if value is None else f"{value:.2f} ms"


def _format_timing(timing: dict[str, Any]) -> str:
    return (
        f"count {timing['count']}; mean {_format_ms(timing['mean_ms'])}; "
        f"median {_format_ms(timing['median_ms'])}; p95 {_format_ms(timing['p95_ms'])}; "
        f"min {_format_ms(timing['min_ms'])}; max {_format_ms(timing['max_ms'])}"
    )


def _format_table(rows: list[list[str]]) -> str:
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    border = "+-" + "-+-".join("-" * width for width in widths) + "-+"
    lines = [border]
    for row_index, row in enumerate(rows):
        lines.append("| " + " | ".join(value.ljust(widths[i]) for i, value in enumerate(row)) + " |")
        if row_index == 0:
            lines.append(border)
    lines.append(border)
    return "\n".join(lines)


def _make_output_table(report: dict[str, Any]) -> str:
    rest = report["rest"]
    websocket = report["websocket"]
    concurrency = report["concurrency"]
    sequential = rest["sequential"]
    parallel = rest["parallel"]
    broadcast = websocket["broadcast_latency"]
    round_trip = websocket["last_participant_latency"]
    rows = [
        ["Scenario", "Metric", "Result"],
        ["REST API", "Sequential GET (100)",
         f"requested {sequential['requested']}; HTTP 200 {sequential['successful']}; "
         f"failed {sequential['failed']}; statuses {sequential['status_counts']}"],
        ["REST API", "Sequential GET latency", _format_timing(sequential["timing"])],
        ["REST API", "Parallel GET (50)",
         f"requested {parallel['requested']}; HTTP 200 {parallel['successful']}; "
         f"failed {parallel['failed']}; statuses {parallel['status_counts']}"],
        ["REST API", "Parallel GET latency", _format_timing(parallel["timing"])],
        ["REST API", "Parallel GET total time", _format_ms(parallel["wall_ms"])],
        ["WebSocket", "Deliveries", f"{websocket['received_deliveries']}/{websocket['expected_deliveries']}"],
        ["WebSocket", "Per-delivery latency", _format_timing(broadcast)],
        ["WebSocket", "Until last participant", _format_timing(round_trip)],
        ["Concurrency", "Requests", f"{concurrency.get('requests', 0)}"],
        ["Concurrency", "HTTP 200 / HTTP 400",
         f"{concurrency.get('accepted_200', 0)} / {concurrency.get('rejected_400', 0)}"],
        ["Concurrency", "Status codes", str(concurrency.get("status_counts") or "—")],
        ["Concurrency", "Request latency", _format_timing(concurrency.get("request_latency", _timing_summary([])))],
        ["Concurrency", "Total elapsed", _format_ms(concurrency.get("elapsed_ms"))],
        ["Concurrency", "State check", "PASSED" if concurrency.get("passed") else "FAILED"],
    ]
    return _format_table(rows)


def _make_markdown(report: dict[str, Any]) -> str:
    rest = report["rest"]
    websocket = report["websocket"]
    concurrency = report["concurrency"]
    sequential = rest["sequential"]
    parallel = rest["parallel"]
    broadcast = websocket["broadcast_latency"]
    last = websocket["last_participant_latency"]
    lines = [
        "### Wyniki testu wydajności Django-Durak",
        "",
        f"- Data pomiaru (UTC): {report['timestamp_utc']}",
        f"- Identyfikator gry: `{report['game_id']}`",
        f"- Liczba klientów: {report['players']}",
        "",
        "| Scenariusz | Pomiar | Wynik |",
        "|---|---|---:|",
        f"| REST API | 100 kolejnych żądań: średnia / p95 | "
        f"{_format_ms(sequential['timing']['mean_ms'])} / {_format_ms(sequential['timing']['p95_ms'])}; "
        f"{sequential['successful']}/{sequential['requested']} HTTP 200 |",
        f"| REST API | 50 równoległych żądań: średnia / p95 | "
        f"{_format_ms(parallel['timing']['mean_ms'])} / {_format_ms(parallel['timing']['p95_ms'])}; "
        f"{parallel['successful']}/{parallel['requested']} HTTP 200; "
        f"czas całkowity {_format_ms(parallel['wall_ms'])} |",
        f"| WebSocket | Broadcast: średnia / p95 | "
        f"{_format_ms(broadcast['mean_ms'])} / {_format_ms(broadcast['p95_ms'])}; "
        f"{websocket['received_deliveries']}/{websocket['expected_deliveries']} dostarczeń |",
        f"| WebSocket | Czas do ostatniego uczestnika: średnia / p95 | "
        f"{_format_ms(last['mean_ms'])} / {_format_ms(last['p95_ms'])} |",
        f"| Konkurencyjność | HTTP 200 / HTTP 400 | "
        f"{concurrency.get('accepted_200', 0)} / {concurrency.get('rejected_400', 0)} |",
        f"| Konkurencyjność | Kody odpowiedzi | "
        f"`{concurrency.get('status_counts') or '—'}` |",
        f"| Konkurencyjność | Weryfikacja stanu gry | "
        f"{'ZALICZONA' if concurrency.get('passed') else 'NIEZALICZONA'} |",
    ]
    if report.get("warning"):
        lines.extend(["", f"> Uwaga: {report['warning']}"])
    if concurrency.get("state_checks", {}).get("checks"):
        lines.extend(
            [
                "",
                "Weryfikacja spójności: "
                + ", ".join(
                    f"`{key}`={'OK' if value else 'BŁĄD'}"
                    for key, value in concurrency["state_checks"]["checks"].items()
                ),
            ]
        )
    return "\n".join(lines)


def _print_output(report: dict[str, Any], output_format: str) -> None:
    if output_format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif output_format == "markdown":
        print(_make_markdown(report))
    else:
        print(_make_output_table(report))
        print(f"\nGame: {report['game_id']} | players: {report['players']}")
        if report.get("warning"):
            print(f"Note: {report['warning']}")
        for error in report["websocket"].get("errors", []):
            print(f"WebSocket: {error}")
        for error in report["concurrency"].get("errors", []):
            print(f"Concurrency: {error}")
        for scenario_name in ("sequential", "parallel"):
            for error in report["rest"][scenario_name].get("errors", []):
                print(f"REST {scenario_name}: {error}")
        if report["concurrency"].get("reason"):
            print(f"Concurrency: {report['concurrency']['reason']}")
        checks = report["concurrency"].get("state_checks", {}).get("checks", {})
        if checks:
            print("State consistency: " + ", ".join(
                f"{name}={'OK' if passed else 'FAIL'}" for name, passed in checks.items()
            ))


async def _run(args: argparse.Namespace) -> tuple[dict[str, Any], bool]:
    clients: list[PlayerClient] = []
    try:
        for username, password in args.player:
            client = PlayerClient(args.base_url, username, password, args.timeout)
            clients.append(client)
            await client.login()

        if args.game_id:
            game_id = args.game_id
            game_created = False
        else:
            game_id = await _create_game(clients)
            game_created = True

        states = await _load_states(clients, game_id)
        rest = await _run_rest_bench(clients, game_id)
        websocket = await _run_websocket_bench(
            clients, states, game_id, args.timeout
        )
        concurrency = await _run_concurrency_check(
            clients, game_id, states, args.conflicts, args.timeout
        )
        warnings = []
        if args.generated_players:
            usernames = ", ".join(username for username, _ in args.player)
            warnings.append(
                f"Created test users {usernames}; they and the game remain "
                "in the database. Passwords for these temporary accounts are not stored."
            )
        if game_created:
            warnings.append(
                "The script created a new game. Participants may have been removed from other "
                "active lobbies; the test game is not deleted automatically."
            )
        warning = " ".join(warnings) or None
        report = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "base_url": args.base_url,
            "game_id": game_id,
            "game_created": game_created,
            "players": len(clients),
            "warning": warning,
            "rest": rest,
            "websocket": websocket,
            "concurrency": concurrency,
        }
        rest_ok = all(
            scenario["successful"] == scenario["requested"]
            for scenario in rest.values()
        )
        websocket_ok = (
            websocket["received_deliveries"] == websocket["expected_deliveries"]
            and not websocket["errors"]
        )
        return report, rest_ok and websocket_ok and concurrency["passed"]
    finally:
        await asyncio.gather(*(client.close() for client in clients), return_exceptions=True)


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Local benchmark of the Django-Durak REST API, WebSocket, and concurrent moves. "
            "Without --player it creates eight temporary users in the local "
            "Docker Compose stack; without --game-id it creates a new game."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="HTTP(S) address of Daphne")
    parser.add_argument(
        "--player",
        action="append",
        default=[],
        type=_parse_player,
        metavar="USERNAME:PASSWORD",
        help="Participant account; pass this 2 to 8 times",
    )
    parser.add_argument("--game-id", help="Use an existing active game")
    parser.add_argument("--timeout", type=float, default=10.0, help="Request timeout in seconds")
    parser.add_argument(
        "--conflicts", type=int, default=8, help="Number of identical conflicting moves"
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--markdown", action="store_true", help="Print a Polish Markdown table")
    output.add_argument("--json", action="store_true", help="Print JSON")
    args = parser.parse_args()
    if args.player and not 2 <= len(args.player) <= 8:
        parser.error("pass between 2 and 8 --player arguments")
    if not args.player and args.game_id:
        parser.error("--game-id cannot be used without --player")
    if args.timeout <= 0:
        parser.error("--timeout must be greater than zero")
    if not 2 <= args.conflicts <= 100:
        parser.error("--conflicts must be between 2 and 100")
    if len({username for username, _ in args.player}) != len(args.player):
        parser.error("each --player username must be unique")
    if args.game_id:
        try:
            args.game_id = str(UUID(args.game_id))
        except ValueError:
            parser.error("--game-id must be a valid UUID")
    base = urlsplit(args.base_url)
    if base.scheme not in {"http", "https"} or not base.netloc:
        parser.error("--base-url must be an http:// or https:// address")
    args.base_url = args.base_url.rstrip("/")
    args.output_format = "json" if args.json else "markdown" if args.markdown else "table"
    args.generated_players = not args.player
    return args


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    args = _arguments()
    try:
        if aiohttp is None:
            return _ensure_aiohttp_or_reexec()
        if args.generated_players:
            _require_local_base_url(args.base_url)
            _check_local_server(args.base_url)
            args.player = _create_local_players()
        report, passed = asyncio.run(_run(args))
    except BenchError as exc:
        print(f"Benchmark error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted by user.", file=sys.stderr)
        return 130
    _print_output(report, args.output_format)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
