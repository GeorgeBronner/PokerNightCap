import asyncio
import json
import logging
import time
from collections import deque
from datetime import UTC, datetime
from typing import Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from game.room import Room, generate_room_code
from game.state import GameStage
from schemas import messages as msg


def _first_error(e: ValidationError) -> str:
    """Render the first validation error as a short human-readable string."""
    err = e.errors()[0]
    loc = ".".join(str(part) for part in err["loc"])
    return f"{loc}: {err['msg']}" if loc else err["msg"]


logger = logging.getLogger(__name__)

router = APIRouter()

# In-memory singleton registry: room_code -> Room
room_registry: dict[str, Room] = {}

# connection map: player_id -> WebSocket
_connections: dict[str, WebSocket] = {}

# Pending auto-fold timers: player_id -> asyncio.Task
_timer_tasks: dict[str, asyncio.Task] = {}

# Reconnect grace tasks: player_id -> asyncio.Task
_reconnect_tasks: dict[str, asyncio.Task] = {}

RECONNECT_GRACE_SECONDS = 60

# Abuse limits: the server is public and has no accounts
MAX_ROOMS = 200
JOIN_TIMEOUT_SECONDS = 30
RATE_LIMIT_MESSAGES = 40
RATE_LIMIT_WINDOW_SECONDS = 5

# room_code -> lock that keeps history writes in the order they happened
_db_locks: dict[str, asyncio.Lock] = {}
# Strong references so fire-and-forget tasks are not garbage collected
_background_tasks: set[asyncio.Task] = set()


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def _public_players(room: Room) -> list[dict]:
    return [p.to_dict() for p in room.players]


class ConnectionManager:
    def connect(self, websocket: WebSocket, player_id: str) -> None:
        _connections[player_id] = websocket

    def disconnect(self, player_id: str) -> None:
        _connections.pop(player_id, None)

    async def send(self, player_id: str, data: dict) -> None:
        ws = _connections.get(player_id)
        if ws:
            try:
                await ws.send_json(data)
            except Exception:
                pass

    async def broadcast(self, room_code: str, data: dict, exclude_player_id: Optional[str] = None) -> None:
        room = room_registry.get(room_code)
        if not room:
            return
        for player in room.players:
            if player.id == exclude_player_id:
                continue
            if player.is_connected:
                await self.send(player.id, data)


manager = ConnectionManager()


async def broadcast_system_message(room_code: str, room: Room, text: str) -> None:
    """Send a system line to every player's Hand Log and persist it to the DB
    so admin actions (chip adjustments, setting changes) leave a record."""
    timestamp = datetime.now(UTC).isoformat()
    await manager.broadcast(
        room_code,
        msg.chat_message_out("System", text, is_system=True, timestamp=timestamp),
    )
    _spawn(persist_chat(room_code, room, "System", text, is_system=True))


# -------------------------
# WebSocket endpoint
# -------------------------

@router.websocket("/ws/{room_code}")
async def websocket_endpoint(websocket: WebSocket, room_code: str):
    await websocket.accept()
    player_id: Optional[str] = None
    current_room_code: Optional[str] = None

    try:
        # First message must be join_room or create_room
        raw = await asyncio.wait_for(websocket.receive_text(), JOIN_TIMEOUT_SECONDS)
        data = json.loads(raw)
        msg_type = data.get("type")

        if msg_type == "create_room":
            player_id, current_room_code = await handle_create_room(websocket, data)
        elif msg_type == "join_room":
            player_id, current_room_code = await handle_join_room(websocket, data, room_code)
        else:
            await websocket.send_json(msg.error("invalid_message", "First message must be create_room or join_room"))
            await websocket.close()
            return

        if player_id is None:
            return

        # Main message loop — a malformed message gets an error reply instead
        # of tearing down the connection mid-hand.
        recent: deque[float] = deque(maxlen=RATE_LIMIT_MESSAGES)
        while True:
            raw = await websocket.receive_text()

            # A kicked or expired player's socket must not keep playing
            room = room_registry.get(current_room_code)
            if not room or not room.get_player(player_id):
                await websocket.close()
                return

            now = time.monotonic()
            if len(recent) == RATE_LIMIT_MESSAGES and now - recent[0] < RATE_LIMIT_WINDOW_SECONDS:
                await websocket.send_json(msg.error("rate_limited", "Slow down"))
                continue
            recent.append(now)

            try:
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise ValueError("Message must be a JSON object")
                await dispatch(websocket, player_id, current_room_code, data)
            except WebSocketDisconnect:
                raise
            except Exception as e:
                await websocket.send_json(msg.error("invalid_message", str(e)))

    except (WebSocketDisconnect, TimeoutError):
        pass
    except Exception as e:
        logger.warning("WebSocket session failed", exc_info=True)
        try:
            await websocket.send_json(msg.error("internal_error", str(e)))
        except Exception:
            pass
    finally:
        if player_id and current_room_code:
            await on_disconnect(player_id, current_room_code, websocket)


async def handle_create_room(websocket: WebSocket, data: dict):
    try:
        parsed = msg.CreateRoomMsg.model_validate(data)
    except ValidationError as e:
        await websocket.send_json(msg.error("invalid_message", _first_error(e)))
        return None, None

    display_name = parsed.display_name.strip()
    if not display_name:
        await websocket.send_json(msg.error("invalid_name", "Display name required"))
        return None, None

    if len(room_registry) >= MAX_ROOMS:
        await websocket.send_json(msg.error("server_full", "Too many open tables. Try again later."))
        return None, None

    settings = parsed.settings.model_dump()
    room_code = generate_room_code(set(room_registry.keys()))
    room = Room(room_code, settings)
    room_registry[room_code] = room

    # Create DB game session
    try:
        from db.database import get_session
        from db.models import GameSession
        async with get_session() as session:
            gs = GameSession(room_code=room_code, settings=settings)
            session.add(gs)
    except Exception:
        logger.exception("Failed to save game session")

    player = room.add_player(display_name)
    manager.connect(websocket, player.id)
    state = room.public_state_dict(for_player_id=player.id)
    await websocket.send_json(
        msg.room_joined(
            player_id=player.id,
            reconnect_token=player.reconnect_token,
            room_state=state,
        )
    )
    return player.id, room_code


async def handle_join_room(websocket: WebSocket, data: dict, url_room_code: str):
    try:
        parsed = msg.JoinRoomMsg.model_validate(
            {**data, "room_code": data.get("room_code") or url_room_code}
        )
    except ValidationError as e:
        await websocket.send_json(msg.error("invalid_message", _first_error(e)))
        return None, None

    room_code = parsed.room_code.upper()
    display_name = parsed.display_name.strip()
    reconnect_token = parsed.reconnect_token

    room = room_registry.get(room_code)
    if not room:
        await websocket.send_json(msg.error("room_not_found", f"Room {room_code} not found"))
        return None, None

    # Reconnect path
    if reconnect_token:
        admin_before = room.admin_id
        player = room.reconnect_player(reconnect_token)
        if player:
            manager.connect(websocket, player.id)
            # Cancel pending removal task
            task = _reconnect_tasks.pop(player.id, None)
            if task:
                task.cancel()
            state = room.public_state_dict(for_player_id=player.id)
            await websocket.send_json(
                msg.room_joined(
                    player_id=player.id,
                    reconnect_token=player.reconnect_token,
                    room_state=state,
                )
            )
            if room.admin_id != admin_before:
                await manager.broadcast(room_code, msg.admin_changed(room.admin_id), exclude_player_id=player.id)
            await manager.broadcast(room_code, msg.player_joined(player.to_dict()), exclude_player_id=player.id)
            # If it was their turn, send action_required again
            await maybe_send_action_required(room, player.id)
            return player.id, room_code

    # New join
    if not display_name:
        await websocket.send_json(msg.error("invalid_name", "Display name required"))
        return None, None

    try:
        player = room.add_player(display_name)
    except ValueError as e:
        await websocket.send_json(msg.error("join_failed", str(e)))
        return None, None

    manager.connect(websocket, player.id)
    state = room.public_state_dict(for_player_id=player.id)
    await websocket.send_json(
        msg.room_joined(
            player_id=player.id,
            reconnect_token=player.reconnect_token,
            room_state=state,
        )
    )
    await manager.broadcast(room_code, msg.player_joined(player.to_dict()), exclude_player_id=player.id)
    return player.id, room_code


async def on_disconnect(player_id: str, room_code: str, websocket: Optional[WebSocket] = None) -> None:
    # Ignore stale closes: if the player already reconnected on a newer
    # socket, this event is for the old one and must not mark them offline
    # (or clobber the new connection in the registry).
    if websocket is not None and _connections.get(player_id) is not websocket:
        return
    manager.disconnect(player_id)
    room = room_registry.get(room_code)
    if not room:
        return

    room.mark_disconnected(player_id)
    old_admin = room.admin_id

    # Re-elect admin immediately when the admin goes offline; mark_disconnected
    # does not change admin_id itself so we must do it here.
    if old_admin == player_id:
        new_admin = room._elect_admin()
        room.admin_id = new_admin.id if new_admin else None

    await manager.broadcast(room_code, msg.player_left(player_id, room.admin_id))

    if room.admin_id != old_admin:
        await manager.broadcast(room_code, msg.admin_changed(room.admin_id))

    # Grace period — remove if not reconnected within 60s. Until then their
    # turns run on the normal timer, so a refresh does not cost them the hand.
    async def remove_after_grace():
        await asyncio.sleep(RECONNECT_GRACE_SECONDS)
        # An all-in player has nothing left to decide; let them see the hand out
        while (p := room.get_player(player_id)) and p.is_all_in and room.hand_in_progress():
            await asyncio.sleep(1)
        if p and not p.is_connected:
            await remove_from_table(room, room_code, player_id)
            if not room.players:
                room_registry.pop(room_code, None)
                _db_locks.pop(room_code, None)

    previous = _reconnect_tasks.pop(player_id, None)
    if previous:
        previous.cancel()
    _reconnect_tasks[player_id] = asyncio.create_task(remove_after_grace())


async def remove_from_table(room: Room, room_code: str, player_id: str, kicked: bool = False) -> None:
    """Take a player out of the room, and out of any hand they are part of."""
    player = room.get_player(player_id)
    if not player:
        return
    pre_stage = room.state.stage.value if room.state else None
    waiting_on = _current_player(room)
    hand_changed = room.remove_player(player_id)
    task = _timer_tasks.pop(player_id, None)
    if task:
        task.cancel()

    if kicked:
        await manager.broadcast(room_code, msg.player_kicked(player_id))
    else:
        await manager.broadcast(room_code, msg.player_left(player_id, room.admin_id, removed=True))

    if hand_changed:
        _spawn(persist_action(room_code, room, room.state.hand_number, player.display_name, pre_stage, "fold", 0))
        pot_total = sum(p.amount for p in room.state.pots)
        await manager.broadcast(
            room_code, msg.player_acted(player_id, "fold", 0, pot_total, _public_players(room))
        )
        # Folding a bystander leaves the current turn (and its clock) alone
        if waiting_on and _current_player(room) is waiting_on and room.state.stage.value == pre_stage:
            return
        await after_action(room, room_code, pre_stage)


# -------------------------
# Message dispatch
# -------------------------

async def dispatch(websocket: WebSocket, player_id: str, room_code: str, data: dict) -> None:
    msg_type = data.get("type")
    handlers = {
        "player_action": handle_player_action,
        "chat_message": handle_chat,
        "admin_start_game": handle_admin_start_game,
        "deal_next_hand": handle_deal_next_hand,
        "admin_add_chips": handle_admin_add_chips,
        "admin_transfer": handle_admin_transfer,
        "admin_kick_player": handle_admin_kick_player,
        "admin_update_settings": handle_admin_update_settings,
        "ping": handle_ping,
    }
    handler = handlers.get(msg_type)
    if handler:
        await handler(websocket, player_id, room_code, data)
    else:
        await websocket.send_json(msg.error("unknown_type", f"Unknown message type: {msg_type}"))


# -------------------------
# Handlers
# -------------------------

async def handle_player_action(websocket: WebSocket, player_id: str, room_code: str, data: dict) -> None:
    room = room_registry.get(room_code)
    if not room:
        return

    try:
        parsed = msg.PlayerActionMsg.model_validate(data)
    except ValidationError as e:
        await websocket.send_json(msg.error("invalid_action", _first_error(e)))
        return

    try:
        await perform_action(room, room_code, player_id, parsed.action, parsed.amount)
    except (ValueError, PermissionError) as e:
        await websocket.send_json(msg.error("invalid_action", str(e)))


async def perform_action(room: Room, room_code: str, player_id: str, action: str, amount: int = 0) -> None:
    """Apply a betting action (from a player or the turn timer) and move the hand on."""
    pre_stage = room.state.stage.value if room.state else None
    result = room.apply_action(player_id, action, amount)

    # Cancel the pending auto-act timer only once the action succeeded —
    # a rejected action must not disarm the timeout (stall prevention).
    task = _timer_tasks.pop(player_id, None)
    if task and task is not asyncio.current_task():
        task.cancel()

    # Captured now: the hand may have moved on by the time this is written
    _spawn(persist_action(
        room_code, room, room.state.hand_number, room.get_player(player_id).display_name,
        pre_stage, action, result["amount"],
    ))

    await manager.broadcast(
        room_code,
        msg.player_acted(player_id, action, result["amount"], result["pot_total"], _public_players(room)),
    )
    await after_action(room, room_code, pre_stage)


async def after_action(room: Room, room_code: str, pre_stage: Optional[str] = None) -> None:
    """Handle post-action: check for showdown, next turn, or stage change."""
    state = room.state
    if not state:
        return

    if state.stage == GameStage.SHOWDOWN:
        result = room.resolve_showdown()
        _spawn(persist_hand_result(room_code, room, state.hand_number, result))
        await manager.broadcast(
            room_code,
            msg.hand_result(
                result["winners"], result["pots"], result["player_hands"], result["chips_delta"],
                result["community_cards"], _public_players(room),
            ),
        )
        return

    if state.stage == GameStage.HAND_OVER:
        return

    # Only broadcast stage_changed when the stage actually advanced
    if pre_stage is not None and state.stage.value != pre_stage:
        await manager.broadcast(
            room_code,
            msg.stage_changed(state.stage.value, [c.to_dict() for c in state.community_cards]),
        )

    # Send action_required to current player
    await send_action_required(room, room_code)


def _current_player(room: Room):
    """Whoever the table is waiting on, or None."""
    state = room.state
    if not state or state.stage in (GameStage.WAITING, GameStage.HAND_OVER, GameStage.SHOWDOWN):
        return None
    if not 0 <= state.current_player_index < len(state.players):
        return None
    current = state.players[state.current_player_index]
    return None if current.is_folded or current.is_all_in else current


def _action_required_msg(room: Room, player_id: str) -> dict:
    valid = room.get_valid_actions(player_id)
    return msg.action_required(
        player_id=player_id,
        valid_actions=valid.get("valid_actions", []),
        min_raise=valid.get("min_raise", 0),
        call_amount=valid.get("call_amount", 0),
        time_limit_seconds=room.state.turn_timer_seconds,
        deadline=room.state.action_deadline,
        max_raise=valid.get("max_raise", 0),
    )


async def send_action_required(room: Room, room_code: str) -> None:
    """Start the current player's turn: prompt them and arm the turn timer."""
    current = _current_player(room)
    if not current:
        return

    state = room.state
    deadline = time.time() + state.turn_timer_seconds
    state.action_deadline = deadline

    # Arm the timer before any await so this turn can never be left without one
    task = _timer_tasks.pop(current.id, None)
    if task and task is not asyncio.current_task():
        task.cancel()

    async def auto_act_on_timeout():
        await asyncio.sleep(state.turn_timer_seconds + 2)  # +2s buffer
        # Do nothing if that turn is already over
        if room.state is not state or state.action_deadline != deadline or _current_player(room) is not current:
            return
        try:
            # Check when free to do so; only fold if facing a bet
            valid_now = room.get_valid_actions(current.id).get("valid_actions", [])
            await perform_action(room, room_code, current.id, "check" if "check" in valid_now else "fold")
        except Exception:
            logger.exception("Turn timer failed")

    _timer_tasks[current.id] = asyncio.create_task(auto_act_on_timeout())

    await manager.send(current.id, _action_required_msg(room, current.id))

    # Also broadcast to all (so other players know whose turn it is)
    await manager.broadcast(
        room_code,
        {
            "type": "turn_changed",
            "payload": {
                "player_id": current.id,
                "deadline": deadline,
            },
        },
        exclude_player_id=current.id,
    )


async def maybe_send_action_required(room: Room, player_id: str) -> None:
    """Re-prompt a reconnecting player, keeping the original deadline."""
    current = _current_player(room)
    if current and current.id == player_id:
        await manager.send(player_id, _action_required_msg(room, player_id))


async def _start_hand(room: Room, room_code: str, websocket: WebSocket) -> None:
    """Deal a new hand and notify all players. Shared by admin start and the
    everyone-can-click "deal next hand" flow."""
    try:
        state = room.start_hand()
    except ValueError as e:
        await websocket.send_json(msg.error("start_failed", str(e)))
        return

    players = state.players
    n = len(players)
    dealer_seat = players[state.dealer_index].seat_position
    sb_idx = (state.dealer_index + 1) % n if n > 2 else state.dealer_index
    bb_idx = (state.dealer_index + 2) % n if n > 2 else (state.dealer_index + 1) % n

    await manager.broadcast(
        room_code,
        msg.hand_started(
            state.hand_number,
            dealer_seat,
            players[sb_idx].seat_position,
            players[bb_idx].seat_position,
            player_ids=[p.id for p in players],
            players=_public_players(room),
            pot_total=sum(p.amount for p in state.pots),
        ),
    )

    # Send private hole cards to each player
    for p in players:
        await manager.send(p.id, msg.hole_cards_dealt([c.to_dict() for c in p.hole_cards]))

    # Prompt the first player, or show the result if the blinds put everyone all-in
    await after_action(room, room_code, GameStage.PRE_FLOP.value)


async def handle_admin_start_game(websocket: WebSocket, player_id: str, room_code: str, data: dict) -> None:
    room = room_registry.get(room_code)
    if not room:
        return
    if room.admin_id != player_id:
        await websocket.send_json(msg.error("not_admin", "Only admin can start the game"))
        return
    await _start_hand(room, room_code, websocket)


async def handle_deal_next_hand(websocket: WebSocket, player_id: str, room_code: str, data: dict) -> None:
    """Any player may deal the next hand once the previous one is over."""
    room = room_registry.get(room_code)
    if not room:
        return
    # Ignore if a hand is already in progress (guards against double-clicks /
    # two players clicking at once — start_hand runs before the next await).
    if room.hand_in_progress():
        return
    await _start_hand(room, room_code, websocket)


async def handle_chat(websocket: WebSocket, player_id: str, room_code: str, data: dict) -> None:
    room = room_registry.get(room_code)
    if not room:
        return
    player = room.get_player(player_id)
    if not player:
        return

    try:
        parsed = msg.ChatMessageInMsg.model_validate(data)
    except ValidationError:
        return

    message = parsed.message.strip()[:200]
    if not message:
        return

    timestamp = datetime.now(UTC).isoformat()
    await manager.broadcast(
        room_code,
        msg.chat_message_out(player.display_name, message, is_system=False, timestamp=timestamp),
    )

    _spawn(persist_chat(room_code, room, player.display_name, message, is_system=False))


async def handle_admin_add_chips(websocket: WebSocket, player_id: str, room_code: str, data: dict) -> None:
    room = room_registry.get(room_code)
    if not room:
        return
    try:
        parsed = msg.AdminAddChipsMsg.model_validate(data)
    except ValidationError as e:
        await websocket.send_json(msg.error("chips_failed", _first_error(e)))
        return
    try:
        target = room.add_chips(player_id, parsed.target_player_id, parsed.amount)
        await manager.broadcast(room_code, msg.chips_updated(target.id, target.chips, "admin_add"))
        admin = room.get_player(player_id)
        admin_name = admin.display_name if admin else "Admin"
        verb = "added" if parsed.amount >= 0 else "removed"
        prep = "to" if parsed.amount >= 0 else "from"
        await broadcast_system_message(
            room_code, room,
            f"{admin_name} {verb} ${abs(parsed.amount):,} {prep} {target.display_name} — stack now ${target.chips:,}.",
        )
    except (ValueError, PermissionError) as e:
        await websocket.send_json(msg.error("chips_failed", str(e)))


async def handle_admin_transfer(websocket: WebSocket, player_id: str, room_code: str, data: dict) -> None:
    room = room_registry.get(room_code)
    if not room:
        return
    try:
        parsed = msg.AdminTransferMsg.model_validate(data)
    except ValidationError as e:
        await websocket.send_json(msg.error("transfer_failed", _first_error(e)))
        return
    try:
        room.transfer_admin(player_id, parsed.target_player_id)
        await manager.broadcast(room_code, msg.admin_changed(room.admin_id))
    except (ValueError, PermissionError) as e:
        await websocket.send_json(msg.error("transfer_failed", str(e)))


async def handle_admin_kick_player(websocket: WebSocket, player_id: str, room_code: str, data: dict) -> None:
    room = room_registry.get(room_code)
    if not room:
        return
    try:
        parsed = msg.AdminKickPlayerMsg.model_validate(data)
    except ValidationError as e:
        await websocket.send_json(msg.error("kick_failed", _first_error(e)))
        return
    target = room.get_player(parsed.target_player_id)
    try:
        room.check_can_kick(player_id, parsed.target_player_id)
    except (ValueError, PermissionError) as e:
        await websocket.send_json(msg.error("kick_failed", str(e)))
        return

    # Tell the kicked player first, then cut their connection
    await manager.send(target.id, msg.player_kicked(target.id))
    kicked_socket = _connections.pop(target.id, None)
    await remove_from_table(room, room_code, target.id, kicked=True)
    admin = room.get_player(player_id)
    admin_name = admin.display_name if admin else "Admin"
    await broadcast_system_message(
        room_code, room,
        f"{target.display_name} was kicked from the table by {admin_name} (had ${target.chips:,}).",
    )
    if kicked_socket:
        try:
            await kicked_socket.close()
        except Exception:
            pass  # already gone


async def handle_admin_update_settings(websocket: WebSocket, player_id: str, room_code: str, data: dict) -> None:
    room = room_registry.get(room_code)
    if not room:
        return
    incoming = data.get("settings") or {}
    if not isinstance(incoming, dict):
        await websocket.send_json(msg.error("settings_failed", "settings must be an object"))
        return
    # Merge onto current room settings so partial updates validate as a whole
    # (e.g. raising small_blind above the existing big_blind is rejected).
    merged = {
        "small_blind": room.small_blind,
        "big_blind": room.big_blind,
        "starting_chips": room.starting_chips,
        "turn_timer_seconds": room.turn_timer_seconds,
        **incoming,
    }
    try:
        settings = msg.GameSettings.model_validate(merged)
    except ValidationError as e:
        await websocket.send_json(msg.error("settings_failed", _first_error(e)))
        return
    try:
        result = room.update_settings(player_id, settings.model_dump())
    except (ValueError, PermissionError) as e:
        await websocket.send_json(msg.error("settings_failed", str(e)))
        return

    await manager.broadcast(room_code, {"type": "settings_updated", "payload": settings.model_dump()})

    changes = result["changes"]
    if not changes:
        return
    admin = room.get_player(player_id)
    admin_name = admin.display_name if admin else "Admin"
    if {"small_blind", "big_blind"} & changes.keys():
        await broadcast_system_message(
            room_code, room,
            f"{admin_name} set blinds to ${room.small_blind}/${room.big_blind} (takes effect next hand).",
        )
    if "starting_chips" in changes:
        if result["stacks_reset"]:
            await broadcast_system_message(
                room_code, room,
                f"{admin_name} set starting chips to ${room.starting_chips:,} — all stacks updated.",
            )
            # Stacks changed: push a full state refresh so every client shows
            # the new chip counts.
            await manager.broadcast(room_code, msg.room_state(room.public_state_dict()))
        else:
            await broadcast_system_message(
                room_code, room,
                f"{admin_name} set starting chips to ${room.starting_chips:,} for players joining from now on.",
            )
    if "turn_timer_seconds" in changes:
        await broadcast_system_message(
            room_code, room,
            f"{admin_name} set the turn timer to {room.turn_timer_seconds}s (takes effect next hand).",
        )


async def handle_ping(websocket: WebSocket, player_id: str, room_code: str, data: dict) -> None:
    await websocket.send_json(msg.pong())


# -------------------------
# DB persistence helpers (fire-and-forget)
#
# Callers pass values captured at the time of the event. Each write holds the
# room's lock, so they land in order and each hand gets exactly one record.
# -------------------------

def _db_lock(room_code: str) -> asyncio.Lock:
    return _db_locks.setdefault(room_code, asyncio.Lock())


async def _game_session_id(session, room_code: str) -> Optional[int]:
    from db.models import GameSession
    from sqlalchemy import select

    result = await session.execute(select(GameSession.id).where(GameSession.room_code == room_code))
    return result.scalar_one_or_none()


async def _hand_record(session, game_session_id: int, hand_number: int):
    from db.models import HandRecord
    from sqlalchemy import select

    result = await session.execute(
        select(HandRecord).where(
            HandRecord.game_session_id == game_session_id,
            HandRecord.hand_number == hand_number,
        )
    )
    hand = result.scalar_one_or_none()
    if not hand:
        hand = HandRecord(game_session_id=game_session_id, hand_number=hand_number, community_cards=[], pot_total=0)
        session.add(hand)
        await session.flush()
    return hand


async def persist_action(
    room_code: str, room: Room, hand_number: int, name: str, stage: str, action: str, amount: int,
) -> None:
    try:
        from db.database import get_session
        from db.models import ActionRecord

        async with _db_lock(room_code), get_session() as session:
            gs_id = await _game_session_id(session, room_code)
            if gs_id is None:
                return
            hand = await _hand_record(session, gs_id, hand_number)
            session.add(ActionRecord(
                hand_record_id=hand.id,
                player_display_name=name,
                stage=stage,
                action_type=action,
                amount=amount,
            ))
    except Exception:
        logger.exception("Failed to save action")


async def persist_hand_result(room_code: str, room: Room, hand_number: int, result: dict) -> None:
    try:
        from db.database import get_session
        from db.models import PlayerHandRecord

        async with _db_lock(room_code), get_session() as session:
            gs_id = await _game_session_id(session, room_code)
            if gs_id is None:
                return
            hand = await _hand_record(session, gs_id, hand_number)
            hand.community_cards = result["community_cards"]
            hand.pot_total = sum(w["amount"] for w in result["winners"])
            hand.ended_at = datetime.now(UTC)
            for record in result["player_records"]:
                session.add(PlayerHandRecord(hand_record_id=hand.id, **record))
    except Exception:
        logger.exception("Failed to save hand result")


async def persist_chat(room_code: str, room: Room, sender_name: str, message: str, is_system: bool) -> None:
    hand_num = room.state.hand_number if room.state else None
    try:
        from db.database import get_session
        from db.models import ChatMessage

        async with _db_lock(room_code), get_session() as session:
            gs_id = await _game_session_id(session, room_code)
            if gs_id is not None:
                session.add(ChatMessage(
                    game_session_id=gs_id,
                    hand_number=hand_num,
                    sender_name=sender_name,
                    message=message,
                    is_system=is_system,
                ))
    except Exception:
        logger.exception("Failed to save chat message")
