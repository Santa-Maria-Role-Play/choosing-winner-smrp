"""Выдаёт игровые призы из winners.json через API сервера.

Машина кладётся в хранилище аккаунта с ценой 0: продать её за SM Coins
из хранилища нельзя. G90 выдаётся моделью 5series.

Рейт-лимит API общий: каждый запрос, включая отклонённый, увеличивает
счётчик. Если счётчик больше 10, сервер отвечает 500 «Try again...».
Счётчик уменьшается на 1 каждые 2 секунды. Скрипт держит паузу между
запросами и после отказа ждёт, пока счётчик стечёт, а не долбит API.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


VEHICLE_MODELS = {
    "Übermacht M5 G90": "5series",
    "Truffade Chiron": "chiron",
}

COIN_RE = re.compile(r"^(\d[\d\s]*)\s*SM Coins$", re.IGNORECASE)
PHYSICAL_CATEGORIES = {"A", "B", "C"}


def character_id_of(winner: dict[str, Any]) -> int | None:
    raw = winner.get("staticID")
    if isinstance(raw, int):
        values = [raw]
    elif isinstance(raw, list):
        values = raw
    else:
        return None
    ids = [int(value) for value in values if isinstance(value, int) and value > 0]
    if not ids:
        return None
    return min(ids)


def coin_amount(prize: str) -> int | None:
    match = COIN_RE.match(prize.strip())
    if not match:
        return None
    amount = int(match.group(1).replace(" ", ""))
    if amount < 1:
        return None
    return amount


def plan_prize(winner: dict[str, Any]) -> dict[str, Any]:
    """Один победитель -> одно действие. Сеть не трогает."""
    place = winner.get("place")
    category = str(winner.get("category") or "").strip().upper()
    prize = str(winner.get("prize") or "").strip()
    ticket_id = winner.get("ticketId")
    base = {
        "place": place,
        "category": category,
        "prize": prize,
        "ticketId": ticket_id,
        "staticID": winner.get("staticID") or [],
    }
    character_id = character_id_of(winner)

    if category in PHYSICAL_CATEGORIES:
        return {**base, "kind": "skip", "reason": "физический приз, через игровой API не выдаётся"}

    if category == "D":
        model = VEHICLE_MODELS.get(prize)
        if model is None:
            return {**base, "kind": "error", "reason": f"нет модели для приза {prize!r}"}
        if character_id is None:
            return {**base, "kind": "error", "reason": "нет staticID"}
        if ticket_id is None:
            return {**base, "kind": "error", "reason": "нет ticketId"}
        return {
            **base,
            "kind": "vehicle",
            "characterId": character_id,
            "model": model,
            "price": 0,
        }

    if category == "E":
        amount = coin_amount(prize)
        if amount is None:
            return {**base, "kind": "error", "reason": f"не разобрал сумму коинов в {prize!r}"}
        if character_id is None:
            return {**base, "kind": "error", "reason": "нет staticID"}
        if ticket_id is None:
            return {**base, "kind": "error", "reason": "нет ticketId"}
        return {**base, "kind": "coins", "characterId": character_id, "donate": amount}

    return {**base, "kind": "skip", "reason": f"категория {category or '—'} не выдаётся этим скриптом"}


def load_winners(path: Path) -> list[dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    winners = payload.get("winners") if isinstance(payload, dict) else None
    if not isinstance(winners, list):
        raise ValueError(f"{path} не содержит список winners")
    return winners


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"done": {}}
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("done"), dict):
        raise ValueError(f"{path} повреждён: нужен объект с полем done")
    return payload


def save_state(path: Path, state: dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


class ApiError(RuntimeError):
    def __init__(self, status: int, payload: Any):
        self.status = status
        self.payload = payload
        super().__init__(f"HTTP {status}: {payload}")


def is_rate_limited(status: int, payload: Any) -> bool:
    if status == 429:
        return True
    if status != 500 or not isinstance(payload, dict):
        return False
    return "try again" in str(payload.get("error") or "").lower()


def post_json(url: str, token: str, body: dict[str, Any], timeout: float) -> tuple[int, Any]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as error:
        raw = error.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            payload = {"error": raw}
        return error.code, payload


class Pace:
    """Пауза между запросами. После рейт-лимита ждёт дольше обычного интервала."""

    def __init__(self, interval: float):
        self.interval = interval
        self._next = 0.0

    def wait(self) -> None:
        delay = self._next - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self._next = time.monotonic() + self.interval

    def backoff(self, seconds: float) -> None:
        self._next = max(self._next, time.monotonic() + seconds)
        time.sleep(seconds)


def request_with_retry(
    *,
    url: str,
    token: str,
    body: dict[str, Any],
    timeout: float,
    pace: Pace,
    retries: int,
    backoff_sec: float,
) -> Any:
    last_error: ApiError | None = None
    for attempt in range(retries + 1):
        pace.wait()
        status, payload = post_json(url, token, body, timeout)
        if 200 <= status < 300:
            if isinstance(payload, dict) and payload.get("success") is False:
                raise ApiError(status, payload)
            if isinstance(payload, dict) and payload.get("applied") is False:
                raise ApiError(status, payload)
            return payload
        if is_rate_limited(status, payload) and attempt < retries:
            print(f"  рейт-лимит, жду {backoff_sec:.0f} с (попытка {attempt + 1})", flush=True)
            pace.backoff(backoff_sec)
            last_error = ApiError(status, payload)
            continue
        raise ApiError(status, payload)
    raise last_error or ApiError(0, "retries exhausted")


def action_body(action: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    place = action["place"]
    prize = action["prize"]
    ticket_id = action["ticketId"]
    if action["kind"] == "vehicle":
        return (
            "/player/give/vehicleStorage",
            {
                "character_id": action["characterId"],
                "vehicleModel": action["model"],
                "message": f"Приз розыгрыша, место {place}, билет {ticket_id}: {prize}",
            },
        )
    if action["kind"] == "coins":
        return (
            "/admin/character/give",
            {
                "characterId": action["characterId"],
                "donate": action["donate"],
                "reason": f"Приз розыгрыша, место {place}, билет {ticket_id}: {prize}",
            },
        )
    raise ValueError(f"нельзя отправить действие {action['kind']}")


def summarize(actions: list[dict[str, Any]]) -> str:
    vehicles: dict[str, int] = {}
    coins = 0
    coin_count = 0
    skipped: dict[str, int] = {}
    errors = 0
    for action in actions:
        kind = action["kind"]
        if kind == "vehicle":
            vehicles[action["model"]] = vehicles.get(action["model"], 0) + 1
        elif kind == "coins":
            coin_count += 1
            coins += action["donate"]
        elif kind == "skip":
            skipped[action["category"]] = skipped.get(action["category"], 0) + 1
        else:
            errors += 1
    vehicle_text = ", ".join(f"{model} × {count}" for model, count in sorted(vehicles.items())) or "нет"
    skip_text = ", ".join(f"{category}: {count}" for category, count in sorted(skipped.items())) or "нет"
    coins_text = f"{coins:,}".replace(",", " ")
    return (
        f"машины в хранилище (цена 0): {sum(vehicles.values())} ({vehicle_text})\n"
        f"SM Coins: {coin_count} выдач, всего {coins_text}\n"
        f"пропуск: {skip_text}\n"
        f"ошибки плана: {errors}"
    )


def run_check() -> None:
    g90 = plan_prize(
        {
            "place": 101,
            "category": "D",
            "prize": "Übermacht M5 G90",
            "ticketId": 1,
            "staticID": [30, 10],
        }
    )
    assert g90["kind"] == "vehicle" and g90["model"] == "5series" and g90["price"] == 0
    assert g90["characterId"] == 10

    chiron = plan_prize(
        {"place": 71, "category": "D", "prize": "Truffade Chiron", "ticketId": 2, "staticID": [5]}
    )
    assert chiron["model"] == "chiron" and chiron["price"] == 0

    coins = plan_prize(
        {"place": 131, "category": "E", "prize": "20 000 SM Coins", "ticketId": 3, "staticID": [7, 9]}
    )
    assert coins["kind"] == "coins" and coins["donate"] == 20000 and coins["characterId"] == 7

    physical = plan_prize(
        {"place": 4, "category": "B", "prize": "Видеокарта", "ticketId": 4, "staticID": [1]}
    )
    assert physical["kind"] == "skip"

    path, body = action_body(g90)
    assert path == "/player/give/vehicleStorage"
    assert "price" not in body and body["vehicleModel"] == "5series"
    assert is_rate_limited(500, {"error": "Try again..."})
    assert not is_rate_limited(500, {"error": "Internal server error"})
    print("check ok")


def main() -> int:
    parser = argparse.ArgumentParser(description="Выдать призы из winners.json через API сервера.")
    parser.add_argument("--winners", default="winners.json", help="JSON с победителями")
    parser.add_argument("--state", default="give_prizes_state.json", help="куда писать уже выданное")
    parser.add_argument("--apply", action="store_true", help="отправить запросы. Без флага только план")
    parser.add_argument("--check", action="store_true", help="проверить разбор призов и выйти")
    parser.add_argument("--categories", default="D,E", help="какие категории выдавать, через запятую")
    parser.add_argument("--interval", type=float, default=2.5, help="пауза между запросами, секунды")
    parser.add_argument("--backoff", type=float, default=24, help="ожидание после ответа рейт-лимита, секунды")
    parser.add_argument("--retries", type=int, default=6, help="сколько раз повторить запрос после рейт-лимита")
    parser.add_argument("--timeout", type=float, default=30, help="таймаут одного запроса, секунды")
    parser.add_argument("--limit", type=int, default=0, help="выдать не больше N призов за запуск, 0 = все")
    args = parser.parse_args()

    if args.check:
        run_check()
        return 0

    try:
        from dotenv import load_dotenv

        load_dotenv(Path(__file__).resolve().parent / ".env", override=False)
    except Exception:
        pass

    categories = {part.strip().upper() for part in args.categories.split(",") if part.strip()}
    winners_path = Path(args.winners)
    actions = [plan_prize(winner) for winner in load_winners(winners_path)]
    selected = [action for action in actions if action["category"] in categories]

    print(summarize(actions))
    print(
        f"к выдаче по категориям {', '.join(sorted(categories))}: "
        f"{sum(1 for action in selected if action['kind'] in {'vehicle', 'coins'})}"
    )

    errors = [action for action in selected if action["kind"] == "error"]
    if errors:
        for action in errors[:20]:
            print(f"  ошибка места {action['place']}: {action['reason']}")
        print(f"ошибок плана: {len(errors)}. Исправь список, выдача не запускается.")
        return 1

    payable = [action for action in selected if action["kind"] in {"vehicle", "coins"}]
    payable.sort(key=lambda action: action["place"] if isinstance(action["place"], int) else 0)
    preview = payable[: args.limit] if args.limit > 0 else payable

    if not args.apply:
        for action in preview[:8]:
            if action["kind"] == "vehicle":
                detail = f"{action['model']} в хранилище, цена 0, static {action['characterId']}"
            else:
                detail = f"{action['donate']} SM Coins, static {action['characterId']}"
            print(f"  место {action['place']} билет {action['ticketId']}: {detail}")
        if len(preview) > 8:
            print(f"  … и ещё {len(preview) - 8}")
        print("Это план. Чтобы отправить запросы, запусти с --apply.")
        return 0

    base = (os.environ.get("GAME_API_URL") or "").strip().rstrip("/")
    token = (os.environ.get("GAME_API_KEY") or "").strip()
    if not base or not token:
        print("Нужны GAME_API_URL и GAME_API_KEY в окружении или в .env")
        return 1
    if args.interval < 2:
        print("Интервал меньше 2 секунд упирается в рейт-лимит API. Поставь --interval 2.5 или больше.")
        return 1

    state_path = Path(args.state)
    state = load_state(state_path)
    done: dict[str, Any] = state["done"]

    def already_given(action: dict[str, Any]) -> bool:
        previous = done.get(str(action["ticketId"]))
        return isinstance(previous, dict) and previous.get("ok") is True

    already = sum(1 for action in payable if already_given(action))
    pending = [action for action in payable if not already_given(action)]
    if args.limit > 0:
        pending = pending[: args.limit]
    print(f"уже выдано: {already}, осталось в этом запуске: {len(pending)}")

    pace = Pace(args.interval)
    sent = 0
    failed = 0

    for action in pending:
        key = str(action["ticketId"])
        path, body = action_body(action)
        label = (
            f"место {action['place']} билет {action['ticketId']} "
            f"{action['model'] if action['kind'] == 'vehicle' else str(action['donate']) + ' coins'}"
        )
        print(f"выдаю {label}", flush=True)
        try:
            payload = request_with_retry(
                url=base + path,
                token=token,
                body=body,
                timeout=args.timeout,
                pace=pace,
                retries=args.retries,
                backoff_sec=args.backoff,
            )
        except ApiError as error:
            failed += 1
            print(f"  не выдано: {error}", flush=True)
            done[key] = {
                "ok": False,
                "place": action["place"],
                "kind": action["kind"],
                "error": str(error),
            }
            save_state(state_path, state)
            continue

        sent += 1
        done[key] = {
            "ok": True,
            "place": action["place"],
            "kind": action["kind"],
            "characterId": action["characterId"],
            "model": action.get("model"),
            "donate": action.get("donate"),
            "price": 0 if action["kind"] == "vehicle" else None,
            "response": payload,
        }
        save_state(state_path, state)

    print(f"готово: выдано {sent}, ошибок {failed}, уже было выдано раньше {already}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
