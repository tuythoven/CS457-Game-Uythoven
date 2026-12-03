#!/usr/bin/env python3
"""Sprint 5 TCP Trivia Game Server with Stateful Reconnection."""

import argparse
import copy
import json
import random
import selectors
import socket
import sys
import time

GRACE_PERIOD_SECONDS = 60
sel = selectors.DefaultSelector()
active_rooms = {}  # room_id -> GameRoom
waiting_lobby = []  # list of (conn, player_id, buf_holder) tuples
lobby_buffers = {}  # fileno -> buf_holder


class GameRoom:
    """Manages 2-player match state with grace-period reconnection."""

    def __init__(self, p1_sock, p2_sock, room_id, questions, max_rounds):
        self.room_id = room_id
        self.max_rounds = max_rounds
        self.questions_template = questions

        self.sockets = [p1_sock, p2_sock]
        self.buffers = {0: "", 1: ""}
        self.player_ids = {0: None, 1: None}
        self.status = {0: "CONNECTED", 1: "CONNECTED"}
        self.disconnected_at = {0: None, 1: None}

        # Keyed by slot (0 or 1) so state persists across socket replacements
        self.player_questions = {0: [], 1: []}
        self.q_indices = {0: 0, 1: 0}
        self.current_questions = {0: None, 1: None}
        self.scores = {}

        self.active_idx = 0
        self.turns_played = 0
        self.current_turn_multiplier = 1
        self.game_started = False
        self.game_ended = False

        for slot in (0, 1):
            qs = copy.deepcopy(questions)
            random.shuffle(qs)
            self.player_questions[slot] = qs

    def register_socket(self, slot, sock):
        sock.setblocking(False)
        self.sockets[slot] = sock
        self.buffers[slot] = ""
        sel.register(sock, selectors.EVENT_READ, data=("room", self, slot))

    def unregister_socket(self, slot):
        sock = self.sockets[slot]
        if sock is not None:
            try:
                sel.unregister(sock)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
            self.sockets[slot] = None

    def send_to_slot(self, slot, message_dict):
        if self.status.get(slot) != "CONNECTED":
            return
        sock = self.sockets[slot]
        if sock is None:
            return
        payload = (json.dumps(message_dict) + "\n").encode("utf-8")
        try:
            sock.sendall(payload)
        except (ConnectionResetError, BrokenPipeError, OSError) as e:
            print(f"[!] Send failed to slot {slot}: {e}", file=sys.stderr)
            self.handle_disconnect(slot, "send_error")

    def handle_read(self, slot, sock):
        try:
            data = sock.recv(4096)
            if not data:
                # TCP EOF: abrupt close or terminal exit without DISCONNECT frame
                self.handle_disconnect(slot, "transport_drop")
                return

            self.buffers[slot] += data.decode("utf-8")
            while "\n" in self.buffers[slot]:
                line, self.buffers[slot] = self.buffers[slot].split("\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                self.process_message(slot, msg)

        except (ConnectionResetError, BrokenPipeError, TimeoutError, OSError) as e:
            print(f"[!] Socket read error on slot {slot}: {e}", file=sys.stderr)
            self.handle_disconnect(slot, "socket_error")

    def set_initial_player_id(self, slot, player_id):
        self.player_ids[slot] = player_id
        if (
            self.player_ids[0] is not None
            and self.player_ids[1] is not None
            and not self.game_started
        ):
            self.game_started = True
            self.scores = {
                self.player_ids[0]: 0,
                self.player_ids[1]: 0,
            }
            start_msg = {
                "msg_type": "GAME_START",
                "room_id": self.room_id,
                "players": [self.player_ids[0], self.player_ids[1]],
                "total_rounds": self.max_rounds,
                "timestamp": int(time.time()),
            }
            self.send_to_slot(0, start_msg)
            self.send_to_slot(1, start_msg)
            self.prompt_active_player()

    def attach_reconnecting_player(self, slot, new_sock, player_id):
        """Rebinds a reconnected socket to an existing slot and sends STATE_RESUME to both players."""
        self.unregister_socket(slot)
        self.status[slot] = "CONNECTED"
        self.disconnected_at[slot] = None
        self.register_socket(slot, new_sock)

        print(
            f"[+] Player '{player_id}' reconnected to {self.room_id} (slot {slot})."
            " Sending STATE_RESUME to both players."
        )

        other_slot = 1 - slot
        now_ts = int(time.time())
        active_name = self.player_ids[self.active_idx]
        q = self.current_questions.get(self.active_idx)

        self.send_to_slot(
            other_slot,
            {
                "msg_type": "PLAYER_RECONNECTED",
                "player_id": player_id,
                "room_id": self.room_id,
                "timestamp": now_ts,
            },
        )

        for target_slot in (slot, other_slot):
            if self.status.get(target_slot) != "CONNECTED":
                continue

            is_my_turn = self.active_idx == target_slot
            if q:
                q_payload = {
                    "question_id": q["question_id"],
                    "prompt": (
                        q["prompt"]
                        if is_my_turn
                        else f"[Opponent's Turn] Waiting for {active_name} to answer..."
                    ),
                    "options": q["options"] if is_my_turn else [],
                }
            else:
                q_payload = {
                    "question_id": 0,
                    "prompt": "Resuming match...",
                    "options": [],
                }

            resume_msg = {
                "msg_type": "STATE_RESUME",
                "room_id": self.room_id,
                "round": self.turns_played + 1,
                "scores": self.scores,
                "active_player": active_name,
                "is_my_turn": is_my_turn,
                "next_question": q_payload,
                "timestamp": now_ts,
            }
            self.send_to_slot(target_slot, resume_msg)

    def process_message(self, slot, msg):
        if self.game_ended:
            return

        msg_type = msg.get("msg_type")

        if msg_type == "MOVE":
            if slot != self.active_idx:
                self.send_to_slot(
                    slot,
                    {
                        "msg_type": "ERROR",
                        "error_code": 4002,
                        "message": "Out of turn move received. Wait for your turn!",
                        "timestamp": int(time.time()),
                    },
                )
                return

            payload = msg.get("payload", {})
            choice = payload.get("choice")
            if choice not in [0, 1, 2, 3]:
                self.send_to_slot(
                    slot,
                    {
                        "msg_type": "ERROR",
                        "error_code": 4001,
                        "message": "Invalid answer index. Must choose between 0 and 3",
                        "timestamp": int(time.time()),
                    },
                )
                choice = -1

            q = self.current_questions.get(slot)
            active_name = self.player_ids[slot]
            points_earned = 100 * self.current_turn_multiplier
            is_correct = bool(q and choice == q.get("answer"))

            if is_correct:
                self.scores[active_name] = self.scores.get(active_name, 0) + points_earned

            correctness_str = (
                f"Correct! (+{points_earned} pts)" if is_correct else "Incorrect."
            )
            notification = (
                f"[Result] {active_name} answered choice [{choice}] — {correctness_str}"
            )

            self.turns_played += 1
            if self.turns_played >= self.max_rounds:
                self.end_game(notification)
            else:
                self.active_idx = 1 - self.active_idx
                self.prompt_active_player(notification)

        elif msg_type == "DISCONNECT":
            self.end_game(
                f"Player {self.player_ids.get(slot)} quit intentionally.",
                forfeit_slot=slot,
            )

    def prompt_active_player(self, notification=None):
        active_slot = self.active_idx
        waiting_slot = 1 - active_slot
        active_name = self.player_ids[active_slot]

        q_list = self.player_questions[active_slot]
        q_idx = self.q_indices[active_slot]
        q = q_list[q_idx % len(q_list)]
        self.q_indices[active_slot] += 1
        self.current_questions[active_slot] = q

        is_double_points = random.random() < 0.3
        self.current_turn_multiplier = 2 if is_double_points else 1

        prefix = f"{notification}\n" if notification else ""
        bonus_banner = (
            "🔥 *** DOUBLE POINTS TURN! (200 PTS) *** 🔥\n"
            if is_double_points
            else ""
        )

        self.send_to_slot(
            active_slot,
            {
                "msg_type": "STATE_UPDATE",
                "round": self.turns_played + 1,
                "scores": self.scores,
                "is_my_turn": True,
                "next_question": {
                    "question_id": q["question_id"],
                    "prompt": f"{prefix}{bonus_banner}[Your Turn] {q['prompt']}",
                    "options": q["options"],
                },
                "timestamp": int(time.time()),
            },
        )

        waiting_extra = ""
        if self.status[waiting_slot] == "TEMPORARILY_DISCONNECTED":
            waiting_extra = (
                f" ({self.player_ids[waiting_slot]} is TEMPORARILY_DISCONNECTED;"
                " awaiting reconnect)"
            )

        self.send_to_slot(
            waiting_slot,
            {
                "msg_type": "STATE_UPDATE",
                "round": self.turns_played + 1,
                "scores": self.scores,
                "is_my_turn": False,
                "next_question": {
                    "question_id": 0,
                    "prompt": (
                        f"{prefix}[Opponent's Turn] Waiting for {active_name} to"
                        f" answer their question...{waiting_extra}"
                    ),
                    "options": [],
                },
                "timestamp": int(time.time()),
            },
        )

    def handle_disconnect(self, slot, reason):
        if self.game_ended or self.status.get(slot) == "TEMPORARILY_DISCONNECTED":
            return

        player_name = self.player_ids.get(slot) or f"Player{slot + 1}"
        other_slot = 1 - slot

        self.unregister_socket(slot)
        self.status[slot] = "TEMPORARILY_DISCONNECTED"
        self.disconnected_at[slot] = time.monotonic()

        print(
            f"[!] {player_name} (slot {slot}) marked TEMPORARILY_DISCONNECTED"
            f" ({reason}). Preserving state in {self.room_id} for"
            f" {GRACE_PERIOD_SECONDS}s."
        )

        self.send_to_slot(
            other_slot,
            {
                "msg_type": "PLAYER_DISCONNECTED",
                "player_id": player_name,
                "grace_seconds": GRACE_PERIOD_SECONDS,
                "message": (
                    f"{player_name} disconnected ({reason}). State preserved for"
                    f" {GRACE_PERIOD_SECONDS}s."
                ),
                "timestamp": int(time.time()),
            },
        )

    def check_grace_timeout(self, now):
        if self.game_ended:
            return
        for slot in (0, 1):
            if (
                self.status.get(slot) == "TEMPORARILY_DISCONNECTED"
                and self.disconnected_at[slot] is not None
                and (now - self.disconnected_at[slot]) >= GRACE_PERIOD_SECONDS
            ):
                print(
                    f"[!] Grace window expired for {self.player_ids.get(slot)}"
                    f" in {self.room_id}."
                )
                self.end_game(
                    f"Grace period ({GRACE_PERIOD_SECONDS}s) expired for"
                    f" {self.player_ids.get(slot)}.",
                    forfeit_slot=slot,
                )
                break

    def end_game(self, notification=None, forfeit_slot=None):
        if self.game_ended:
            return
        self.game_ended = True

        if forfeit_slot is not None:
            winner_slot = 1 - forfeit_slot
            winner = self.player_ids.get(winner_slot) or "Opponent"
            outcome = "WIN"
        else:
            winner = max(self.scores, key=self.scores.get) if self.scores else "None"
            outcome = "DRAW" if len(set(self.scores.values())) <= 1 else "WIN"
            if outcome == "DRAW":
                winner = "None (Tie)"

        prefix = f"{notification}\n" if notification else ""
        game_over_msg = {
            "msg_type": "GAME_OVER",
            "outcome": outcome,
            "winner": winner,
            "final_scores": self.scores,
            "message": f"{prefix}Match completed!",
            "timestamp": int(time.time()),
        }
        self.send_to_slot(0, game_over_msg)
        self.send_to_slot(1, game_over_msg)
        self.cleanup()

    def cleanup(self):
        self.unregister_socket(0)
        self.unregister_socket(1)
        active_rooms.pop(self.room_id, None)


def find_disconnected_room_for_player(player_id):
    for room in active_rooms.values():
        if room.game_ended:
            continue
        for slot in (0, 1):
            if (
                room.player_ids.get(slot) == player_id
                and room.status.get(slot) == "TEMPORARILY_DISCONNECTED"
            ):
                return room, slot
    return None, None


def remove_from_lobby(sock):
    global waiting_lobby, lobby_buffers
    try:
        sel.unregister(sock)
    except Exception:
        pass
    try:
        lobby_buffers.pop(sock.fileno(), None)
    except Exception:
        pass
    waiting_lobby = [entry for entry in waiting_lobby if entry[0] is not sock]


def handle_lobby_read(sock, buf_holder, questions, max_rounds, next_room_num):
    global waiting_lobby
    try:
        data = sock.recv(4096)
        if not data:
            remove_from_lobby(sock)
            sock.close()
            return next_room_num

        buf_holder[0] += data.decode("utf-8")
        while "\n" in buf_holder[0]:
            line, buf_holder[0] = buf_holder[0].split("\n", 1)
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue

            if msg.get("msg_type") == "CONNECT":
                player_id = msg.get("player_id", "Anonymous")
                room, slot = find_disconnected_room_for_player(player_id)
                if room is not None:
                    remove_from_lobby(sock)
                    room.attach_reconnecting_player(slot, sock, player_id)
                    return next_room_num

                # New player in lobby: match 2 players into a room
                waiting_lobby.append((sock, player_id, buf_holder))
                if len(waiting_lobby) >= 2:
                    s1, id1, b1 = waiting_lobby.pop(0)
                    s2, id2, b2 = waiting_lobby.pop(0)
                    try:
                        sel.unregister(s1)
                    except Exception:
                        pass
                    try:
                        sel.unregister(s2)
                    except Exception:
                        pass
                    for s_matched in (s1, s2):
                        try:
                            lobby_buffers.pop(s_matched.fileno(), None)
                        except Exception:
                            pass

                    room_id = f"room_{next_room_num:02d}"
                    next_room_num += 1
                    room = GameRoom(s1, s2, room_id, questions, max_rounds)
                    active_rooms[room_id] = room
                    room.register_socket(0, s1)
                    room.register_socket(1, s2)
                    room.buffers[0] = b1[0]
                    room.buffers[1] = b2[0]
                    print(f"[+] Matched '{id1}' and '{id2}' into {room_id}.")
                    room.set_initial_player_id(0, id1)
                    room.set_initial_player_id(1, id2)
                else:
                    try:
                        wait_msg = (
                            json.dumps({
                                "msg_type": "LOBBY_WAIT",
                                "message": "Waiting in lobby for other player...",
                                "timestamp": int(time.time()),
                            })
                            + "\n"
                        )
                        sock.sendall(wait_msg.encode("utf-8"))
                    except Exception:
                        pass
    except (ConnectionResetError, BrokenPipeError, OSError):
        remove_from_lobby(sock)
        sock.close()

    return next_room_num


def load_questions_from_file(filepath="questions.json"):
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[ERROR] Failed to load questions: {e}", file=sys.stderr)
        sys.exit(1)


def main():
    global lobby_buffers
    parser = argparse.ArgumentParser(description="TCP Trivia Server")
    parser.add_argument(
        "-p", "--port", default=8080, type=int, help="Listening port (1024-65535)"
    )
    parser.add_argument(
        "-q", "--questions", default="questions.json", help="Questions JSON file"
    )
    parser.add_argument(
        "-r",
        "--rounds",
        type=int,
        default=10,
        help="Total number of game turns (default: 10)",
    )
    args = parser.parse_args()

    questions = load_questions_from_file(args.questions)
    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server_sock.bind(("0.0.0.0", args.port))
    server_sock.listen(100)
    server_sock.setblocking(False)

    sel.register(server_sock, selectors.EVENT_READ, data=("listener", None, None))
    print(
        f"[+] Trivia Server listening on 0.0.0.0:{args.port} (Rounds: {args.rounds},"
        f" Grace: {GRACE_PERIOD_SECONDS}s)..."
    )

    room_counter = 1
    lobby_buffers = {}

    try:
        while True:
            events = sel.select(timeout=1.0)
            now = time.monotonic()

            for room in list(active_rooms.values()):
                room.check_grace_timeout(now)

            for key, mask in events:
                kind, obj, slot = key.data
                if kind == "listener":
                    conn, addr = key.fileobj.accept()
                    conn.setblocking(False)
                    buf_holder = [""]
                    lobby_buffers[conn.fileno()] = buf_holder
                    sel.register(
                        conn,
                        selectors.EVENT_READ,
                        data=("lobby", buf_holder, None),
                    )
                elif kind == "lobby":
                    if mask & selectors.EVENT_READ:
                        room_counter = handle_lobby_read(
                            key.fileobj, obj, questions, args.rounds, room_counter
                        )
                elif kind == "room":
                    if mask & selectors.EVENT_READ:
                        obj.handle_read(slot, key.fileobj)
    except KeyboardInterrupt:
        print("\n[!] Server shutting down...")
    finally:
        sel.close()
        server_sock.close()


if __name__ == "__main__":
    main()
