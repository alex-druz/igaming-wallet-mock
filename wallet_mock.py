#!/usr/bin/env python3
"""iGaming wallet mock.

A small HTTP server that plays the role of an operator's seamless wallet.
A game provider calls it to authenticate a player, read the balance,
take a bet, pay a win and refund a bet.

Run:   python3 wallet_mock.py          (stop with Ctrl+C)
URL:   http://localhost:8080
Needs: Python 3.9+ only, no extra packages.

Every /wallet/* request is a POST with a JSON body and two headers:
  X-Timestamp: current Unix time in seconds
  X-Signature: hex HMAC-SHA256 of "<timestamp>.<raw body>" with the shared secret
Full API description: docs/api.md

Logs: readable text by default. LOG_FORMAT=json prints one JSON line per request
(for Loki, CloudWatch and other log tools): python3 wallet_mock.py with LOG_FORMAT=json set.
"""
import hashlib
import hmac
import json
import math
import os
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PORT = int(os.environ.get("WALLET_PORT", "8080"))
# 127.0.0.1 = only this computer can connect. In Docker it must be 0.0.0.0 (all network interfaces),
# otherwise nothing outside the container reaches the wallet.
HOST = os.environ.get("WALLET_HOST", "127.0.0.1")
SECRET = os.environ.get("WALLET_SECRET", "test-secret")
LOG_FORMAT = os.environ.get("LOG_FORMAT", "text").lower()  # "text" for people, "json" for log tools
MAX_CLOCK_SKEW = 300  # seconds: older or future timestamps are rejected (replay protection)

# Business errors come back with HTTP 200 and a code in the "error" field,
# the way many casino wallet APIs do it.
ERRORS = {
    0: "OK",
    1: "Insufficient funds",
    2: "Player not found",
    3: "Invalid token",
    4: "Bad request parameters",
    5: "Transaction not found",
    6: "Transaction already cancelled",
}

lock = threading.Lock()

# Notes ("already processed", "no bet in round ...") collected while one request is handled.
# Each request runs in its own thread, so each thread keeps its own list.
current_request = threading.local()


def fresh_state():
    """Test data the server starts with (and returns to after /admin/reset)."""
    return {
        "players": {
            "player-1001": {"balance": 100.00, "currency": "EUR", "country": "MT"},
            "player-1002": {"balance": 3.00, "currency": "EUR", "country": "MT"},
            "player-1003": {"balance": 1000.00, "currency": "SEK", "country": "SE"},
        },
        "tokens": {"token-1001": "player-1001", "token-1002": "player-1002", "token-1003": "player-1003"},
        # transactionId -> what happened + the exact response we sent (for idempotency)
        "transactions": {},
        # roundId -> list of bet transactionIds in that round
        "rounds": {},
    }


state = fresh_state()


# ---------- helpers ----------

def log(message):
    if LOG_FORMAT == "json":
        # In JSON mode a note becomes part of the request's single log line (see log_request)
        notes = getattr(current_request, "notes", None)
        if notes is not None:
            notes.append(message.strip().removeprefix("-> "))
        return
    print(f"{datetime.now():%H:%M:%S} {message}", flush=True)


def text_log(message):
    """For lines that only the text log needs: in JSON mode the same facts are fields of the request line."""
    if LOG_FORMAT != "json":
        log(message)


def log_json(**fields):
    """Prints one log line as JSON. Empty fields are left out."""
    entry = {"time": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
             "service": "wallet", **fields}
    print(json.dumps({k: v for k, v in entry.items() if v not in (None, "", [])}), flush=True)


def log_request(path, raw_body, status, result, simulate, started, delivered):
    """The one JSON line per /wallet/* request: who, what, the result and how long it took."""
    try:
        body = json.loads(raw_body or "{}")
        body = body if isinstance(body, dict) else {}
    except ValueError:
        body = {}
    code = result.get("error")
    if status >= 500 or not delivered:
        level = "error"
    elif status >= 400 or code != 0:
        level = "warn"
    else:
        level = "info"
    log_json(
        level=level,
        event="wallet_request",
        endpoint=path.removeprefix("/wallet/"),
        playerId=body.get("playerId") or result.get("playerId"),  # authenticate sends a token, the answer has the player
        roundId=body.get("roundId"),
        transactionId=body.get("transactionId"),
        amount=body.get("amount"),
        httpStatus=status,
        errorCode=code if isinstance(code, int) else None,  # business code 0-6, only with HTTP 200
        description=result.get("description") or result.get("error"),
        balance=result.get("balance"),
        currency=result.get("currency"),
        durationMs=round((time.monotonic() - started) * 1000),
        simulate=simulate,
        clientGone=True if not delivered else None,  # the caller timed out before the answer came
        notes=current_request.notes,
    )


def reply(code, **fields):
    return {"error": code, "description": ERRORS[code], **fields}


def money(value):
    number = float(value)
    if not math.isfinite(number):  # float() also accepts "nan" and "inf"
        raise ValueError("amount must be a normal number")
    return round(number, 2)


def is_same(known, kind, p):
    """Is this a repeat of a transaction we already have, or another one with the same id?"""
    try:
        amount = money(p["amount"])
    except ValueError:
        return False
    return (known["type"], known["playerId"], known["roundId"], known["amount"]) == (
        kind, p["playerId"], p["roundId"], amount)


def has(params, *keys):
    return all(params.get(k) not in (None, "") for k in keys)


def sign(timestamp, raw_body):
    message = f"{timestamp}.{raw_body}".encode()
    return hmac.new(SECRET.encode(), message, hashlib.sha256).hexdigest()


def check_signature(headers, raw_body):
    """Returns None when the request is signed correctly, otherwise the reason."""
    timestamp = headers.get("X-Timestamp", "")
    signature = headers.get("X-Signature", "")
    if not timestamp or not signature:
        return "missing X-Timestamp or X-Signature header"
    if not timestamp.isdigit():
        return "X-Timestamp must be Unix time in seconds"
    if abs(time.time() - int(timestamp)) > MAX_CLOCK_SKEW:
        return "request expired: X-Timestamp is more than 5 minutes off"
    if not hmac.compare_digest(sign(timestamp, raw_body), signature):
        return "invalid signature"
    return None


# ---------- wallet endpoints ----------

def authenticate(p):
    if not has(p, "token"):
        return reply(4)
    player_id = state["tokens"].get(p["token"])
    if not player_id:
        return reply(3)
    player = state["players"][player_id]
    return reply(0, playerId=player_id, currency=player["currency"],
                 balance=player["balance"], country=player["country"])


def balance(p):
    player = state["players"].get(p.get("playerId", ""))
    if not player:
        return reply(2)
    return reply(0, currency=player["currency"], balance=player["balance"])


def bet(p):
    if not has(p, "playerId", "roundId", "transactionId", "amount"):
        return reply(4)
    tx_id = p["transactionId"]
    known = state["transactions"].get(tx_id)
    if known:
        if known["type"] == "cancelled-before-bet":
            log(f"   -> {tx_id} was already refunded, rejecting the late bet")
            return reply(6)
        if not is_same(known, "bet", p):
            log(f"   -> {tx_id} was used for another transaction, rejecting")
            return reply(4)
        if known["refunded"]:
            log(f"   -> {tx_id} was already refunded, rejecting the repeated bet")
            return reply(6)
        log(f"   -> {tx_id} already processed, returning the same response (no second charge)")
        return known["response"]
    player = state["players"].get(p["playerId"])
    if not player:
        return reply(2)
    try:
        amount = money(p["amount"])
    except ValueError:
        return reply(4)
    if amount <= 0:
        return reply(4)
    if player["balance"] < amount:
        return reply(1, balance=player["balance"])
    player["balance"] = money(player["balance"] - amount)
    response = reply(0, transactionId=tx_id, currency=player["currency"], balance=player["balance"])
    state["transactions"][tx_id] = {"type": "bet", "playerId": p["playerId"], "roundId": p["roundId"],
                                    "amount": amount, "refunded": False, "response": response}
    state["rounds"].setdefault(p["roundId"], []).append(tx_id)
    return response


def win(p):
    if not has(p, "playerId", "roundId", "transactionId", "amount"):
        return reply(4)
    tx_id = p["transactionId"]
    known = state["transactions"].get(tx_id)
    if known:
        if known["type"] == "cancelled-before-bet" or not is_same(known, "win", p):
            log(f"   -> {tx_id} was used for another transaction, rejecting")
            return reply(4)
        log(f"   -> {tx_id} already processed, returning the same response (no second payout)")
        return known["response"]
    player = state["players"].get(p["playerId"])
    if not player:
        return reply(2)
    bets = [state["transactions"][bet_id] for bet_id in state["rounds"].get(p["roundId"], [])]
    bets = [bet for bet in bets if bet["playerId"] == p["playerId"]]
    if not bets:
        log(f"   -> no bet in round {p['roundId']}, rejecting the win")
        return reply(5)
    if all(bet["refunded"] for bet in bets):
        log(f"   -> the bet in round {p['roundId']} was refunded, rejecting the win")
        return reply(6)
    try:
        amount = money(p["amount"])
    except ValueError:
        return reply(4)
    if amount < 0:
        return reply(4)
    player["balance"] = money(player["balance"] + amount)
    response = reply(0, transactionId=tx_id, currency=player["currency"], balance=player["balance"])
    state["transactions"][tx_id] = {"type": "win", "playerId": p["playerId"], "roundId": p["roundId"],
                                    "amount": amount, "response": response}
    return response


def refund(p):
    """Cancels a bet. transactionId is the id of the bet to refund."""
    if not has(p, "playerId", "transactionId"):
        return reply(4)
    tx_id = p["transactionId"]
    player = state["players"].get(p["playerId"])
    if not player:
        return reply(2)
    known = state["transactions"].get(tx_id)
    if known is None:
        # We never saw this bet (for example it timed out on the way to us).
        # Answer OK and remember it, so a late bet with this id is rejected.
        log(f"   -> bet {tx_id} not found: refund OK without balance change, a late bet will be rejected")
        response = reply(0, transactionId=tx_id, currency=player["currency"], balance=player["balance"])
        state["transactions"][tx_id] = {"type": "cancelled-before-bet", "playerId": p["playerId"],
                                        "amount": 0, "response": response}
        return response
    if known["playerId"] != p["playerId"]:
        log(f"   -> {tx_id} belongs to another player, rejecting the refund")
        return reply(5)
    if known["type"] == "cancelled-before-bet":
        log(f"   -> bet {tx_id} already refunded, balance unchanged")
        return known["response"]
    if known["type"] != "bet":
        return reply(4)
    if known["refunded"]:
        log(f"   -> bet {tx_id} already refunded, balance unchanged")
    else:
        player["balance"] = money(player["balance"] + known["amount"])
        known["refunded"] = True
        log(f"   -> returning {known['amount']} for bet {tx_id}")
    return reply(0, transactionId=tx_id, currency=player["currency"], balance=player["balance"])


ROUTES = {
    "/wallet/authenticate": authenticate,
    "/wallet/balance": balance,
    "/wallet/bet": bet,
    "/wallet/win": win,
    "/wallet/refund": refund,
}


# ---------- HTTP layer ----------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # we print our own, shorter log lines

    def send(self, status, body):
        """Sends the answer. Returns False when the client was already gone."""
        data = json.dumps(body, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
            return True
        except (BrokenPipeError, ConnectionResetError):
            log("   -> client already closed the connection (timeout), but the operation WAS done")
            return False

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/health"):
            return self.send(200, {"status": "ok", "endpoints": sorted(ROUTES)})
        if path == "/admin/state":
            view = {k: v for k, v in state.items() if k != "tokens"}
            view["transactions"] = {tx: {k: v for k, v in rec.items() if k != "response"}
                                    for tx, rec in state["transactions"].items()}
            return self.send(200, view)
        self.send(404, {"error": "not found"})

    def do_POST(self):
        global state
        path = urlparse(self.path).path
        raw_body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()

        if path == "/admin/reset":
            with lock:
                state = fresh_state()
            if LOG_FORMAT == "json":
                log_json(level="info", event="reset")
            else:
                log("POST /admin/reset -> state reset")
            return self.send(200, {"status": "reset"})

        if path == "/debug/signature":
            # Helper for learning: shows what the server would sign for this body.
            timestamp = self.headers.get("X-Timestamp") or str(int(time.time()))
            return self.send(200, {"timestamp": timestamp,
                                   "stringToSign": f"{timestamp}.{raw_body}",
                                   "expectedSignature": sign(timestamp, raw_body),
                                   "receivedSignature": self.headers.get("X-Signature")})

        handler = ROUTES.get(path)
        if not handler:
            return self.send(404, {"error": "not found"})

        simulate = (self.headers.get("X-Simulate") or "").lower()
        text_log(f"POST {path} {raw_body}" + (f"  [X-Simulate: {simulate}]" if simulate else ""))

        current_request.notes = []
        started = time.monotonic()
        status, result = self.process(handler, raw_body, simulate)
        delivered = self.send(status, result)
        if LOG_FORMAT == "json":
            log_request(path, raw_body, status, result, simulate, started, delivered)
        current_request.notes = None

    def process(self, handler, raw_body, simulate):
        """Checks the request, runs the wallet operation. Returns (HTTP status, JSON answer)."""
        problem = check_signature(self.headers, raw_body)
        if problem:
            text_log(f"   -> 401: {problem}")
            return 401, {"error": "unauthorized", "description": problem}

        try:
            params = json.loads(raw_body or "{}")
            if not isinstance(params, dict):
                raise ValueError
        except ValueError:
            text_log("   -> 400: body is not a JSON object")
            return 400, {"error": "bad_request", "description": "body must be a JSON object"}
        params = {k: str(v) for k, v in params.items()}

        if simulate == "error500":
            text_log("   -> 500, nothing processed")
            return 500, {"error": "internal_error"}

        with lock:
            result = handler(params)
        text_log(f"   -> error={result['error']} {result['description']}"
            + (f" balance={result['balance']}" if "balance" in result else ""))

        if simulate == "timeout":
            log("   -> processed, holding the response for 6 s")
            time.sleep(6)
        elif simulate == "slow":
            time.sleep(2)
        return 200, result


if __name__ == "__main__":
    server = ThreadingHTTPServer((HOST, PORT), Handler)  # fails here if the port is busy
    if LOG_FORMAT == "json":
        log_json(level="info", event="started", port=PORT)
    else:
        print(f"Wallet mock on http://localhost:{PORT}  (secret: {SECRET}, stop: Ctrl+C)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped")
