"""Tests for the JSON log lines (LOG_FORMAT=json).

The log is what support reads during an incident, so its format is tested like the API:
if a field disappears, dashboards and log queries stop working.
"""
import json
import time

import pytest

import wallet_mock


@pytest.fixture
def json_logs(monkeypatch, capsys):
    """Switches the wallet to JSON logs and returns a function that reads the new log lines."""
    monkeypatch.setattr(wallet_mock, "LOG_FORMAT", "json")
    capsys.readouterr()  # forget anything printed before the test

    def read(expected=1):
        # The wallet writes the line right after it sends the answer, so it can come a moment
        # after the client already has the answer: wait up to 1 s for the expected lines.
        out = ""
        for _ in range(100):
            out += capsys.readouterr().out
            if len(out.splitlines()) >= expected:
                break
            time.sleep(0.01)
        return [json.loads(line) for line in out.splitlines()]

    return read


def test_bet_writes_one_json_line(wallet, json_logs):
    """A successful bet writes one line with who, what, the result and how long it took."""
    # Act: a 2 EUR bet
    wallet.call("/wallet/bet", {"playerId": "player-1001", "roundId": "round-1",
                                "transactionId": "round-1-bet", "amount": 2})

    # Assert: exactly one line, with the fields support searches by
    lines = json_logs()
    assert len(lines) == 1
    line = lines[0]
    assert line["level"] == "info"
    assert line["event"] == "wallet_request"
    assert line["endpoint"] == "bet"
    assert line["playerId"] == "player-1001"
    assert line["roundId"] == "round-1"
    assert line["transactionId"] == "round-1-bet"
    assert line["httpStatus"] == 200
    assert line["errorCode"] == 0
    assert line["balance"] == 98.0
    assert isinstance(line["durationMs"], int)


def test_business_error_is_logged_as_warn(wallet, json_logs):
    """A rejected bet is a warning with the business error code."""
    # Act: a 50 EUR bet for a player with 3 EUR
    wallet.call("/wallet/bet", {"playerId": "player-1002", "roundId": "round-1",
                                "transactionId": "round-1-bet", "amount": 50})

    # Assert
    line = json_logs()[0]
    assert line["level"] == "warn"
    assert line["httpStatus"] == 200
    assert line["errorCode"] == 1
    assert line["description"] == "Insufficient funds"


def test_wrong_signature_is_logged_with_the_reason(wallet, json_logs):
    """A request with a bad signature is logged with HTTP 401, the reason and the transaction."""
    # Act
    wallet.call("/wallet/bet", {"playerId": "player-1001", "roundId": "round-1",
                                "transactionId": "round-1-bet", "amount": 2}, signature="wrong")

    # Assert: the transactionId is in the line, so the failed request can be found
    line = json_logs()[0]
    assert line["level"] == "warn"
    assert line["httpStatus"] == 401
    assert line["description"] == "invalid signature"
    assert line["transactionId"] == "round-1-bet"
    assert "errorCode" not in line


def test_retry_is_noted_in_the_log(wallet, json_logs):
    """A retried bet is logged with a note that it was not charged again."""
    bet = {"playerId": "player-1001", "roundId": "round-1", "transactionId": "round-1-bet", "amount": 2}

    # Act: the same bet twice
    wallet.call("/wallet/bet", bet)
    wallet.call("/wallet/bet", bet)

    # Assert: the second line has the note, the first does not
    first, retry = json_logs(expected=2)
    assert "notes" not in first
    assert "already processed" in retry["notes"][0]
