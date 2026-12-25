import json
import mimetypes
import os
import secrets
import socket
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import shogi_game


ROOT = Path(__file__).resolve().parent
CHAT_MAX_MESSAGES = 100
CHAT_MAX_NAME_LENGTH = 24
CHAT_MAX_MESSAGE_LENGTH = 500
CHAT_MESSAGES = deque(maxlen=CHAT_MAX_MESSAGES)
CHAT_NEXT_ID = 1
CHAT_LOCK = threading.Lock()
ROOM_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
ROOMS = {}
ROOMS_LOCK = threading.Lock()
DIRECTIONS = (
    (-1, -1), (-1, 0), (-1, 1),
    (0, -1),             (0, 1),
    (1, -1),  (1, 0),    (1, 1),
)


def new_board():
    board = [[None for _ in range(8)] for _ in range(8)]
    board[3][3] = board[4][4] = "W"
    board[3][4] = board[4][3] = "B"
    return board


def captures_for(board, color, row, column):
    if not (0 <= row < 8 and 0 <= column < 8) or board[row][column] is not None:
        return []
    opponent = "W" if color == "B" else "B"
    captured = []
    for row_step, column_step in DIRECTIONS:
        line = []
        current_row = row + row_step
        current_column = column + column_step
        while (
            0 <= current_row < 8
            and 0 <= current_column < 8
            and board[current_row][current_column] == opponent
        ):
            line.append((current_row, current_column))
            current_row += row_step
            current_column += column_step
        if (
            line
            and 0 <= current_row < 8
            and 0 <= current_column < 8
            and board[current_row][current_column] == color
        ):
            captured.extend(line)
    return captured


def legal_moves(board, color):
    return [
        [row, column]
        for row in range(8)
        for column in range(8)
        if captures_for(board, color, row, column)
    ]


def score(board):
    return {
        "B": sum(cell == "B" for row in board for cell in row),
        "W": sum(cell == "W" for row in board for cell in row),
    }


def create_room():
    while True:
        code = "".join(secrets.choice(ROOM_CODE_ALPHABET) for _ in range(5))
        if code not in ROOMS:
            break
    host_token = secrets.token_urlsafe(24)
    ROOMS[code] = {
        "created_at": time.time(),
        "board": new_board(),
        "turn": "B",
        "players": {"B": host_token, "W": None},
        "names": {"B": "黒", "W": "白"},
        "game_over": False,
        "message": "対戦相手の参加を待っています。",
    }
    return code, host_token


def find_player(room, token):
    for color, player_token in room["players"].items():
        if player_token == token:
            return color
    return None


def public_state(code, room, color):
    counts = score(room["board"])
    winner = None
    if room["game_over"]:
        winner = "B" if counts["B"] > counts["W"] else "W" if counts["W"] > counts["B"] else "draw"
    return {
        "room": code,
        "board": room["board"],
        "turn": room["turn"],
        "color": color,
        "scores": counts,
        "legalMoves": legal_moves(room["board"], color)
        if not room["game_over"] and room["players"]["W"] is not None and room["turn"] == color
        else [],
        "gameOver": room["game_over"],
        "winner": winner,
        "waiting": room["players"]["W"] is None,
        "message": room["message"],
    }


class GameHandler(BaseHTTPRequestHandler):
    server_version = "ArcadeServer/1.0"

    def send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length < 1 or length > 4096:
            raise ValueError("リクエストのサイズが不正です。")
        try:
            data = json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise ValueError("リクエストの形式が不正です。") from error
        if not isinstance(data, dict):
            raise ValueError("リクエストの形式が不正です。")
        return data

    def do_GET(self):
        parsed = urlsplit(self.path)
        if parsed.path == "/api/chat/messages":
            query = parse_qs(parsed.query)
            after_value = query.get("after", ["0"])[0]
            try:
                after = int(after_value)
                if after < 0:
                    raise ValueError
            except ValueError:
                self.send_json(400, {"error": "メッセージ番号が不正です。"})
                return
            with CHAT_LOCK:
                messages = [message for message in CHAT_MESSAGES if message["id"] > after]
            self.send_json(200, {"messages": messages})
            return

        if parsed.path.startswith("/api/"):
            self.send_json(404, {"error": "APIが見つかりません。"})
            return

        relative = unquote(parsed.path.lstrip("/")) or "index.html"
        requested = (ROOT / relative).resolve()
        if ROOT not in requested.parents and requested != ROOT:
            self.send_error(404)
            return
        if not requested.is_file():
            self.send_error(404)
            return

        body = requested.read_bytes()
        content_type = mimetypes.guess_type(str(requested))[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in ("application/javascript", "application/json"):
            content_type += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        try:
            data = self.read_json()
            path = urlsplit(self.path).path
            if path == "/api/chat/send":
                name = data.get("name")
                message = data.get("message")
                if not isinstance(name, str) or not isinstance(message, str):
                    self.send_json(400, {"error": "名前とメッセージを入力してください。"})
                    return

                name = " ".join(name.split())
                message = message.replace("\r\n", "\n").replace("\r", "\n")
                message = "".join(
                    character for character in message
                    if character in "\n\t" or character.isprintable()
                ).strip()
                if not name or len(name) > CHAT_MAX_NAME_LENGTH:
                    self.send_json(400, {"error": f"名前は1〜{CHAT_MAX_NAME_LENGTH}文字で入力してください。"})
                    return
                if not message or len(message) > CHAT_MAX_MESSAGE_LENGTH:
                    self.send_json(400, {"error": f"メッセージは1〜{CHAT_MAX_MESSAGE_LENGTH}文字で入力してください。"})
                    return

                global CHAT_NEXT_ID
                with CHAT_LOCK:
                    saved_message = {
                        "id": CHAT_NEXT_ID,
                        "name": name,
                        "text": message,
                        "createdAt": time.time(),
                    }
                    CHAT_NEXT_ID += 1
                    CHAT_MESSAGES.append(saved_message)
                self.send_json(201, {"message": saved_message})
                return

            if path.startswith("/api/shogi/"):
                actions = {
                    "/api/shogi/create": (shogi_game.create_game, 201),
                    "/api/shogi/join": (shogi_game.join_game, 200),
                    "/api/shogi/state": (shogi_game.get_state, 200),
                    "/api/shogi/move": (shogi_game.play_move, 200),
                    "/api/shogi/resign": (shogi_game.resign, 200),
                    "/api/shogi/rematch": (shogi_game.rematch, 200),
                }
                action = actions.get(path)
                if action is None:
                    self.send_json(404, {"error": "APIが見つかりません。"})
                    return
                try:
                    result = action[0]() if path == "/api/shogi/create" else action[0](data)
                except shogi_game.ShogiGameError as error:
                    self.send_json(error.status, {"error": str(error)})
                    return
                self.send_json(action[1], result)
                return

            with ROOMS_LOCK:
                now = time.time()
                for code, room in list(ROOMS.items()):
                    if now - room["created_at"] > 21600:
                        del ROOMS[code]

                if path == "/api/create":
                    code, token = create_room()
                    self.send_json(200, {"room": code, "token": token, "color": "B"})
                    return

                code = str(data.get("room", "")).strip().upper()
                room = ROOMS.get(code)
                if room is None:
                    self.send_json(404, {"error": "ルームが見つかりません。コードを確認してください。"})
                    return

                if path == "/api/join":
                    if room["players"]["W"] is not None:
                        self.send_json(409, {"error": "このルームは満員です。"})
                        return
                    token = secrets.token_urlsafe(24)
                    room["players"]["W"] = token
                    room["message"] = "対戦開始！黒の手番です。"
                    self.send_json(200, {"room": code, "token": token, "color": "W"})
                    return

                token = data.get("token")
                color = find_player(room, token) if isinstance(token, str) else None
                if color is None:
                    self.send_json(403, {"error": "このルームに参加していません。"})
                    return

                if path == "/api/state":
                    self.send_json(200, public_state(code, room, color))
                    return

                if path == "/api/move":
                    row, column = data.get("row"), data.get("column")
                    if room["players"]["W"] is None:
                        self.send_json(409, {"error": "対戦相手の参加を待っています。"})
                        return
                    if room["game_over"]:
                        self.send_json(409, {"error": "対局は終了しています。"})
                        return
                    if room["turn"] != color:
                        self.send_json(409, {"error": "相手の手番です。"})
                        return
                    if type(row) is not int or type(column) is not int:
                        self.send_json(400, {"error": "置く場所が不正です。"})
                        return
                    captured = captures_for(room["board"], color, row, column)
                    if not captured:
                        self.send_json(400, {"error": "そこには置けません。"})
                        return
                    room["board"][row][column] = color
                    for captured_row, captured_column in captured:
                        room["board"][captured_row][captured_column] = color

                    opponent = "W" if color == "B" else "B"
                    if legal_moves(room["board"], opponent):
                        room["turn"] = opponent
                        room["message"] = f"{'黒' if opponent == 'B' else '白'}の手番です。"
                    elif legal_moves(room["board"], color):
                        room["turn"] = color
                        room["message"] = f"{'黒' if opponent == 'B' else '白'}は置ける場所がないためパスです。続けてどうぞ。"
                    else:
                        room["game_over"] = True
                        counts = score(room["board"])
                        room["message"] = "引き分け！" if counts["B"] == counts["W"] else f"{'黒' if counts['B'] > counts['W'] else '白'}の勝ち！"
                    self.send_json(200, public_state(code, room, color))
                    return

                if path == "/api/restart":
                    if room["players"]["W"] is None:
                        self.send_json(409, {"error": "対戦相手の参加を待っています。"})
                        return
                    room["board"] = new_board()
                    room["turn"] = "B"
                    room["game_over"] = False
                    room["message"] = "新しい対局を始めました。黒の手番です。"
                    self.send_json(200, public_state(code, room, color))
                    return

                self.send_json(404, {"error": "APIが見つかりません。"})
        except ValueError as error:
            self.send_json(400, {"error": str(error)})
        except (BrokenPipeError, ConnectionResetError):
            return

    def log_message(self, format_string, *args):
        print(f"{self.address_string()} - {format_string % args}")


class OthelloServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def local_ipv4_addresses():
    try:
        results = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM)
    except socket.gaierror as error:
        print(f"ローカルIPv4アドレスを取得できませんでした: {error}", flush=True)
        return []

    addresses = {
        result[4][0]
        for result in results
        if not result[4][0].startswith(("127.", "169.254."))
    }
    return sorted(addresses)


if __name__ == "__main__":
    host = "0.0.0.0"
    port = int(os.environ.get("PORT", "8000"))
    with OthelloServer((host, port), GameHandler) as server:
        if os.environ.get("PORT"):
            print(f"サーバーをポート {port} で起動しました。公開ホスティングのURLからアクセスしてください。", flush=True)
        else:
            print(f"ゲームサーバーを起動しました: http://localhost:{port}/", flush=True)
            addresses = local_ipv4_addresses()
            if addresses:
                print("同じWi-Fiの対戦相手には、次のURLを共有してください:", flush=True)
                for address in addresses:
                    print(f"  http://{address}:{port}/othello.html", flush=True)
                    print(f"  http://{address}:{port}/chat.html", flush=True)
                    print(f"  http://{address}:{port}/shogi.html", flush=True)
            else:
                print("ローカルIPを自動取得できませんでした。`ipconfig` で確認してください。", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nサーバーを停止します。")
