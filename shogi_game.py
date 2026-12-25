import secrets
import threading
import time

import shogi


ROOM_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
ROOMS = {}
ROOMS_LOCK = threading.Lock()
ROOM_TTL_SECONDS = 21600
COLOR_TO_SIDE = {"B": shogi.BLACK, "W": shogi.WHITE}
SIDE_TO_COLOR = {shogi.BLACK: "B", shogi.WHITE: "W"}


class ShogiGameError(Exception):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def _expire_rooms(now):
    for code, room in list(ROOMS.items()):
        if now - room["created_at"] > ROOM_TTL_SECONDS:
            del ROOMS[code]


def _find_room(code):
    room = ROOMS.get(code)
    if room is None:
        raise ShogiGameError("対局ルームが見つかりません。コードを確認してください。", 404)
    return room


def _find_player(room, token):
    if not isinstance(token, str):
        raise ShogiGameError("この対局ルームに参加していません。", 403)
    for color, player_token in room["players"].items():
        if player_token == token:
            return color
    raise ShogiGameError("この対局ルームに参加していません。", 403)


def _color_name(color):
    return "先手" if color == "B" else "後手"


def _opponent(color):
    return "W" if color == "B" else "B"


def _board_data(board):
    return [
        [
            board.piece_at(shogi.SQUARES[rank * 9 + file]).symbol()
            if board.piece_at(shogi.SQUARES[rank * 9 + file])
            else None
            for file in range(9)
        ]
        for rank in range(9)
    ]


def _hands_data(board):
    return {
        color: {
            shogi.PIECE_SYMBOLS[piece_type].upper(): count
            for piece_type, count in board.pieces_in_hand[side].items()
        }
        for color, side in COLOR_TO_SIDE.items()
    }


def _game_result(room):
    board = room["board"]
    if board.is_checkmate():
        winner = SIDE_TO_COLOR[shogi.WHITE if board.turn == shogi.BLACK else shogi.BLACK]
        return winner, f"{_color_name(winner)}の勝ち！詰みです。"

    if board.is_stalemate():
        winner = _opponent(SIDE_TO_COLOR[board.turn])
        return winner, f"{_color_name(winner)}の勝ち！相手に指せる手がありません。"

    if board.is_fourfold_repetition():
        current_hash = board.zobrist_hash()
        occurrences = [
            index
            for index, position in enumerate(room["history"])
            if position["hash"] == current_hash
        ]
        if len(occurrences) >= 4:
            first_repetition = occurrences[-4]
            repeated_moves = room["history"][first_repetition + 1:]
            for color in ("B", "W"):
                checking_moves = [
                    move for move in repeated_moves
                    if move["mover"] == color
                ]
                if checking_moves and all(move["gave_check"] for move in checking_moves):
                    winner = _opponent(color)
                    return winner, f"連続王手の千日手により、{_color_name(color)}の負けです。"
        return "draw", "千日手です。引き分けになりました。"

    return None, ""


def _public_state(code, room, color):
    board = room["board"]
    turn = SIDE_TO_COLOR[board.turn]
    return {
        "room": code,
        "board": _board_data(board),
        "hands": _hands_data(board),
        "turn": turn,
        "color": color,
        "legalMoves": [
            move.usi() for move in board.legal_moves
        ] if not room["game_over"] and room["players"]["W"] is not None and turn == color else [],
        "check": board.is_check(),
        "moveNumber": board.move_number,
        "gameOver": room["game_over"],
        "winner": room["winner"],
        "waiting": room["players"]["W"] is None,
        "message": room["message"],
    }


def create_game():
    with ROOMS_LOCK:
        _expire_rooms(time.time())
        while True:
            code = "".join(secrets.choice(ROOM_CODE_ALPHABET) for _ in range(5))
            if code not in ROOMS:
                break
        token = secrets.token_urlsafe(24)
        board = shogi.Board()
        ROOMS[code] = {
            "created_at": time.time(),
            "board": board,
            "history": [{"hash": board.zobrist_hash(), "mover": None, "gave_check": False}],
            "players": {"B": token, "W": None},
            "game_over": False,
            "winner": None,
            "message": "対戦相手の参加を待っています。招待コードを共有してください。",
        }
        return {"room": code, "token": token, "color": "B"}


def join_game(data):
    code = str(data.get("room", "")).strip().upper()
    with ROOMS_LOCK:
        _expire_rooms(time.time())
        room = _find_room(code)
        if room["players"]["W"] is not None:
            raise ShogiGameError("この対局ルームは満員です。", 409)
        token = secrets.token_urlsafe(24)
        room["players"]["W"] = token
        room["message"] = "対局開始です。先手の手番です。"
        return {"room": code, "token": token, "color": "W"}


def get_state(data):
    code = str(data.get("room", "")).strip().upper()
    with ROOMS_LOCK:
        _expire_rooms(time.time())
        room = _find_room(code)
        color = _find_player(room, data.get("token"))
        return _public_state(code, room, color)


def play_move(data):
    code = str(data.get("room", "")).strip().upper()
    move_usi = data.get("move")
    if not isinstance(move_usi, str) or not 4 <= len(move_usi) <= 5:
        raise ShogiGameError("指し手の形式が正しくありません。", 400)
    try:
        move = shogi.Move.from_usi(move_usi)
    except (ValueError, KeyError, IndexError):
        raise ShogiGameError("指し手の形式が正しくありません。", 400)

    with ROOMS_LOCK:
        _expire_rooms(time.time())
        room = _find_room(code)
        color = _find_player(room, data.get("token"))
        board = room["board"]
        if room["players"]["W"] is None:
            raise ShogiGameError("対戦相手の参加を待っています。", 409)
        if room["game_over"]:
            raise ShogiGameError("対局は終了しています。", 409)
        if SIDE_TO_COLOR[board.turn] != color:
            raise ShogiGameError("相手の手番です。", 409)
        if move not in board.legal_moves:
            raise ShogiGameError("その指し手はできません。", 400)

        board.push(move)
        room["history"].append({
            "hash": board.zobrist_hash(),
            "mover": color,
            "gave_check": board.is_check(),
        })
        winner, result_message = _game_result(room)
        if winner is not None:
            room["game_over"] = True
            room["winner"] = winner
            room["message"] = result_message
        elif board.is_check():
            room["message"] = f"王手！{_color_name(SIDE_TO_COLOR[board.turn])}の手番です。"
        else:
            room["message"] = f"{_color_name(SIDE_TO_COLOR[board.turn])}の手番です。"
        return _public_state(code, room, color)


def resign(data):
    code = str(data.get("room", "")).strip().upper()
    with ROOMS_LOCK:
        _expire_rooms(time.time())
        room = _find_room(code)
        color = _find_player(room, data.get("token"))
        if room["players"]["W"] is None:
            raise ShogiGameError("対戦相手の参加を待っています。", 409)
        if room["game_over"]:
            raise ShogiGameError("対局は終了しています。", 409)
        winner = _opponent(color)
        room["game_over"] = True
        room["winner"] = winner
        room["message"] = f"{_color_name(color)}が投了しました。{_color_name(winner)}の勝ちです。"
        return _public_state(code, room, color)


def rematch(data):
    code = str(data.get("room", "")).strip().upper()
    with ROOMS_LOCK:
        _expire_rooms(time.time())
        room = _find_room(code)
        color = _find_player(room, data.get("token"))
        if room["players"]["W"] is None:
            raise ShogiGameError("対戦相手の参加を待っています。", 409)
        if not room["game_over"]:
            raise ShogiGameError("対局が終わってから再戦できます。", 409)
        board = shogi.Board()
        room["board"] = board
        room["history"] = [{"hash": board.zobrist_hash(), "mover": None, "gave_check": False}]
        room["game_over"] = False
        room["winner"] = None
        room["message"] = "再戦を始めました。先手の手番です。"
        return _public_state(code, room, color)
