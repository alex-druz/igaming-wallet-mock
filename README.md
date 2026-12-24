# igaming-wallet-mock

A mock **seamless wallet API** for practising iGaming integration testing.

In a seamless wallet integration the player's money stays with the casino operator.
The game provider calls the operator's wallet on every step of a game round:
authenticate the player, take the bet, pay the win, refund the bet if something went wrong.
This project is a small version of that wallet, so the tricky parts can be tested on a laptop:
signed requests, retries, timeouts and refunds.

[![tests](https://github.com/alex-druz/igaming-wallet-mock/actions/workflows/tests.yml/badge.svg)](https://github.com/alex-druz/igaming-wallet-mock/actions/workflows/tests.yml)
![Python](https://img.shields.io/badge/Python-3.9+-3776AB?logo=python&logoColor=white)
![No dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)

## Why I built it

I wanted a small wallet of my own to learn on. Building it myself helps me understand the technical
details of game integrations better, and the important errors that any wallet API has to handle: timeouts, duplicate requests, refunds that arrive before the bet.
Understanding them helps me catch these errors before they reach production.
The scenarios are common failures of any payment-like API. I designed them myself and built the code with
an AI coding assistant.

## Quick start

```bash
python3 wallet_mock.py
```

In a second terminal tab, play one round (authenticate → bet → retry → win):

```bash
python3 examples/play_round.py
```

The server terminal shows every request and what the wallet did with it.

### With Docker

```bash
docker build -t igaming-wallet-mock .
docker run --rm -p 8080:8080 igaming-wallet-mock
```

The same wallet on the same port, now in a container: it listens on all interfaces (`WALLET_HOST=0.0.0.0`),
writes JSON logs (see [Logs](#logs)) and runs as a non-root user. `docker ps` shows it as `healthy` once
`/health` answers. Settings can be changed at start, for example `-e LOG_FORMAT=text` for readable logs.

## What it covers

| Topic | How |
|---|---|
| **Request signing** | HMAC-SHA256 of `timestamp.body` in the `X-Signature` header |
| **Replay protection** | Requests with a timestamp older than 5 minutes are rejected |
| **Idempotency** | The same `transactionId` is processed only once; retries return the first response |
| **Refunds** | Refund twice, refund before the bet, late bet or win after a refund, refund for another player |
| **Failure simulation** | `X-Simulate: timeout`, `slow` or `error500` |
| **Structured logs** | `LOG_FORMAT=json`: one JSON line per request, ready for Loki or CloudWatch |
| **Docker** | A small image with a health check; CI builds it and plays a round against the container |
| **Debugging** | `/debug/signature` shows what the server signs; `/admin/state` shows all balances and transactions |

Full API description: [docs/api.md](docs/api.md)

## Logs

By default the server prints short lines for people. For log tools (Loki, CloudWatch, Elasticsearch)
start it with JSON logs:

```bash
LOG_FORMAT=json python3 wallet_mock.py
```

Every `/wallet/*` request becomes **one JSON line**: who, what, the result and how long it took.
A bet that timed out on the provider's side looks like this:

```json
{"time": "2026-12-08T07:27:52.483Z", "service": "wallet", "level": "error", "event": "wallet_request",
 "endpoint": "bet", "playerId": "player-1001", "roundId": "r6", "transactionId": "t6", "amount": "1",
 "httpStatus": 200, "errorCode": 0, "description": "OK", "balance": 105.0, "currency": "EUR",
 "durationMs": 6008, "simulate": "timeout", "clientGone": true,
 "notes": ["processed, holding the response for 6 s",
           "client already closed the connection (timeout), but the operation WAS done"]}
```

| Field | Meaning |
|---|---|
| `level` | `info` all good, `warn` business error (`errorCode` 1-6) or HTTP 4xx, `error` HTTP 5xx or the caller gave up |
| `endpoint` | `authenticate`, `balance`, `bet`, `win`, `refund` |
| `playerId`, `roundId`, `transactionId` | what support searches by when a player complains |
| `httpStatus`, `errorCode`, `description` | the result: HTTP status and the wallet's own error code |
| `durationMs` | time from receiving the request to sending the answer |
| `clientGone` | the caller closed the connection before the answer came: the money moved, the provider does not know |
| `notes` | what else happened: a retry that was not charged again, a win without a bet, a late bet |

Fields without a value are left out. The format is checked by tests in
[`tests/test_logs.py`](tests/test_logs.py): log queries and dashboards depend on it.

## Example: a bet with curl

```bash
BODY='{"playerId": "player-1001", "roundId": "round-1", "transactionId": "round-1-bet", "amount": 2}'
TS=$(date +%s)
SIG=$(printf '%s.%s' "$TS" "$BODY" | openssl dgst -sha256 -hmac "test-secret" | awk '{print $NF}')

curl -s http://localhost:8080/wallet/bet \
  -H "Content-Type: application/json" \
  -H "X-Timestamp: $TS" \
  -H "X-Signature: $SIG" \
  -d "$BODY"
```

Run it twice: the second call returns the same balance, because the bet with `round-1-bet` was already taken.

## Running the tests

The tests start the wallet on their own, so no server needs to be running.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
pytest -v
```

Covered so far (20 tests):

- **Bets:** a bet takes money, a retried bet is not charged twice, a bet without enough money is rejected,
  so are a used `transactionId` with another amount and an amount that is not a number
- **Wins:** a win pays the amount, a win without a bet in the round is rejected
- **Refunds:** a refund twice returns the money once, a refund before the bet blocks the late bet, a refund
  with another player's id is rejected, a bet or a win that comes after the refund moves no money
- **Security:** a wrong signature and an expired timestamp are rejected
- **Timeout:** a bet that timed out is still taken, and a retry does not charge again
- **JSON logs:** one line per request with the right fields; business errors and bad signatures are
  warnings; a retry is noted

The timeout test waits for the 6-second delay, so the full run takes about 7 seconds.

## Project structure

```
wallet_mock.py         the server (Python standard library only)
Dockerfile             the container image: JSON logs, health check, non-root user
examples/play_round.py one game round as a provider would play it
docs/api.md            API description, error codes, rules worth testing
tests/conftest.py      starts the wallet for the tests and signs requests
tests/test_wallet.py   the API tests
tests/test_logs.py     the JSON log format
```

## Roadmap

- [x] Seamless wallet: authenticate, balance, bet, win, refund
- [x] HMAC signature with replay protection
- [x] Idempotency and refund edge cases
- [x] Timeout / slow / 500 simulation
- [x] Automated tests with pytest: bet, retry, insufficient funds, wrong signature
- [x] More tests: win, refund edge cases, expired timestamp, timeout
- [x] Postman collection with signing in a pre-request script: [api-testing-postman](https://github.com/alex-druz/api-testing-postman)
- [x] Playwright API tests in TypeScript: [playwright-tests](https://github.com/alex-druz/playwright-tests)
- [x] Structured JSON logs (`LOG_FORMAT=json`)
- [x] Dockerfile with a health check, built and checked in CI
- [x] Logs in Loki and Grafana, dashboard and incident write-ups: [wallet-monitoring](https://github.com/alex-druz/wallet-monitoring)
- [x] Plays operator A for an integration adapter in TypeScript: [wallet-adapter](https://github.com/alex-druz/wallet-adapter)
- [x] Same `transactionId` with a different amount is rejected
- [x] A refund must belong to the player who made the bet; no win after a refund
- [ ] Balance transfer model (money moved into the provider's wallet)

## Note

All players, tokens and data here are made up. This is a personal learning project. The design is
my own, built on widely known patterns (signed requests, idempotency, retries). It does not show how any employer's
or operator's system works, and contains no code, documentation or data from one.
