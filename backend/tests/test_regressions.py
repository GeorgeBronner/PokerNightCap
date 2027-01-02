"""Regression tests for table freezes, lost chips, stale sockets and hand history."""
import time

import pytest

from api import ws as ws_module
from game.room import Room
from game.state import GameStage

from .test_ws import _close_leaked_websockets, create_room, join_room, recv_until  # noqa: F401

SETTINGS = {"small_blind": 10, "big_blind": 20, "starting_chips": 1000, "turn_timer_seconds": 30}


def make_room(*stacks) -> Room:
    room = Room("TEST01", SETTINGS)
    for i, chips in enumerate(stacks):
        room.add_player(f"P{i}").chips = chips
    return room


def total_chips(room: Room, *departed) -> int:
    pot = sum(p.amount for p in room.state.pots)
    return sum(p.chips for p in [*room.players, *departed]) + pot


def current(room: Room):
    return room.state.players[room.state.current_player_index]


def check_down(room: Room) -> dict:
    while room.state.stage != GameStage.SHOWDOWN:
        player = current(room)
        actions = room.get_valid_actions(player.id)["valid_actions"]
        room.apply_action(player.id, "check" if "check" in actions else "call")
    return room.resolve_showdown()


def test_removing_current_player_passes_the_turn():
    room = make_room(1000, 1000, 1000)
    room.start_hand()
    leaver = current(room)
    assert room.remove_player(leaver.id)
    assert current(room) is not leaver
    assert not current(room).is_folded


def test_removing_all_but_one_ends_the_hand_and_keeps_chips():
    room = make_room(1000, 1000, 1000)
    room.start_hand()
    first, second, _ = list(room.players)
    room.remove_player(first.id)
    room.remove_player(second.id)
    assert room.state.stage == GameStage.SHOWDOWN
    room.resolve_showdown()
    assert sum(p.chips for p in [*room.players, first, second]) == 3000


def test_blinds_that_put_everyone_all_in_run_out_the_board():
    room = make_room(5, 1000)  # heads-up: seat 0 is the dealer and small blind
    room.start_hand()
    assert room.state.stage == GameStage.SHOWDOWN
    result = room.resolve_showdown()
    assert len(result["community_cards"]) == 5
    assert sum(p.chips for p in room.players) == 1005


def test_short_big_blind_does_not_lower_the_price_of_entry():
    room = make_room(1000, 1000, 5)
    room.start_hand()
    assert room.get_valid_actions(current(room).id)["call_amount"] == 20
    check_down(room)
    assert sum(p.chips for p in room.players) == 2005


def test_start_hand_rejected_mid_hand():
    room = make_room(1000, 1000)
    room.start_hand()
    with pytest.raises(ValueError):
        room.start_hand()
    assert total_chips(room) == 2000


def test_turn_order_follows_seats_and_button_survives_dealer_leaving():
    room = make_room(1000, 1000, 1000, 1000)
    room.start_hand()
    check_down(room)
    room.start_hand()  # button now on seat 1
    dealer = room.state.players[room.state.dealer_index]
    check_down(room)
    room.remove_player(dealer.id)
    room.add_player("late")  # takes the freed seat but joins the list last
    room.start_hand()
    assert [p.seat_position for p in room.state.players] == [0, 1, 2, 3]
    assert room.state.players[room.state.dealer_index].seat_position == 2


def test_fold_when_check_is_free_loses_no_chips():
    room = make_room(30, 1000, 1000)
    room.start_hand()
    room.apply_action(current(room).id, "all_in")
    room.apply_action(current(room).id, "call")
    room.apply_action(current(room).id, "call")
    room.apply_action(current(room).id, "check")
    room.apply_action(current(room).id, "fold")
    check_down(room)
    assert sum(p.chips for p in room.players) == 2030


def test_admin_cannot_make_a_stack_negative():
    room = make_room(100, 100)
    with pytest.raises(ValueError):
        room.add_chips(room.admin_id, room.players[1].id, -101)


# ---- WebSocket ----

def start_two(client):
    admin, code, admin_id, admin_token = create_room(client)
    bob, bob_id, bob_token = join_room(client, code)
    admin.send_json({"type": "admin_start_game"})
    return code, {admin_id: (admin, admin_token), bob_id: (bob, bob_token)}, admin_id, bob_id


def test_reconnecting_player_is_prompted_with_the_same_deadline(client):
    code, players, admin_id, bob_id = start_two(client)
    actor = ws_module.room_registry[code].state.players[ws_module.room_registry[code].state.current_player_index]
    deadline = ws_module.room_registry[code].state.action_deadline
    sock, token = players[actor.id]
    sock.__exit__(None, None, None)

    with client.websocket_connect(f"/ws/{code}") as again:
        again.send_json({"type": "join_room", "room_code": code, "display_name": "", "reconnect_token": token})
        joined = again.receive_json()
        assert joined["type"] == "room_joined"
        assert len(joined["payload"]["players"]) == 2
        prompt = recv_until(again, "action_required")
        assert prompt["payload"]["deadline"] == deadline
        assert not actor.is_folded


def test_kicked_player_is_disconnected_and_hand_ends(client):
    code, players, admin_id, bob_id = start_two(client)
    admin, _ = players[admin_id]
    bob, _ = players[bob_id]
    admin.send_json({"type": "admin_kick_player", "target_player_id": bob_id})
    result = recv_until(admin, "hand_result", max_msgs=20)
    assert [w["player_id"] for w in result["payload"]["winners"]] == [admin_id]
    recv_until(bob, "player_kicked", max_msgs=20)
    assert bob.receive()["type"] == "websocket.close"


def test_hand_history_has_one_record_per_hand(client):
    code, players, admin_id, bob_id = start_two(client)
    room = ws_module.room_registry[code]
    admin, _ = players[admin_id]
    for action in ("all_in", "call"):
        actor = current(room)
        players[actor.id][0].send_json({"type": "player_action", "action": action})
        recv_until(players[actor.id][0], "player_acted", max_msgs=20)
    result = recv_until(admin, "hand_result", max_msgs=20)
    assert len(result["payload"]["community_cards"]) == 5

    for _ in range(100):
        hands = client.get(f"/api/room/{code}/history").json()["hands"]
        if hands and hands[0]["players"]:
            break
        time.sleep(0.02)
    assert len(hands) == 1
    assert len(hands[0]["community_cards"]) == 5
    assert [p["chips_start"] for p in hands[0]["players"]] == [1000, 1000]
    assert sum(p["chips_end"] for p in hands[0]["players"]) == 2000


def test_message_flood_is_rate_limited(client):
    sock, *_ = create_room(client)
    for _ in range(ws_module.RATE_LIMIT_MESSAGES + 1):
        sock.send_json({"type": "ping"})
    assert recv_until(sock, "error", max_msgs=60)["payload"]["code"] == "rate_limited"
