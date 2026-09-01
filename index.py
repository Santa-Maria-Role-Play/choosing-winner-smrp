from __future__ import annotations

import argparse
import csv
import json
import os
import random
import urllib.parse
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Iterable


DATA_DIR = Path(__file__).resolve().parent / "data"
MSK_TZ = timezone(timedelta(hours=3))


@dataclass(frozen=True)
class Ticket:
    ticket_id: int
    user_id: int


def _norm_bool(v: Any) -> bool:
    if v is None:
        return False
    s = str(v).strip().lower()
    if s in {"1", "true", "t", "yes", "y"}:
        return True
    if s in {"0", "false", "f", "no", "n", ""}:
        return False
    return False


def _norm_int(v: Any) -> int | None:
    if v is None:
        return None
    s = str(v).strip()
    if s == "" or s.lower() in {"null", "none", "nan"}:
        return None
    try:
        return int(float(s))
    except Exception:
        return None


def _parse_dt(v: Any) -> datetime | None:
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    # Example: 2025-06-14 20:18:58.208 +0300
    for fmt in ("%Y-%m-%d %H:%M:%S.%f %z", "%Y-%m-%d %H:%M:%S %z"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    return None


def _pick_latest(pattern: str, *, data_dir: Path = DATA_DIR) -> Path:
    matches = sorted(data_dir.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    if not matches:
        raise FileNotFoundError(f"No files in {data_dir} matching {pattern}")
    return matches[0]


def _read_csv_dicts(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        return [row for row in reader]


def load_tickets(path: Path) -> list[Ticket]:
    rows = _read_csv_dicts(path)
    out: list[Ticket] = []
    for r in rows:
        tid = _norm_int(r.get("id"))
        uid = _norm_int(r.get("userId") or r.get("userid") or r.get("user_id"))
        if tid is None or uid is None:
            continue
        out.append(Ticket(ticket_id=tid, user_id=uid))
    return out


def load_users_telegram_ids(path: Path) -> dict[int, str]:
    rows = _read_csv_dicts(path)
    out: dict[int, str] = {}
    for r in rows:
        uid = _norm_int(r.get("id") or r.get("userId") or r.get("userid"))
        if uid is None:
            continue
        tg = (r.get("telegramID") or r.get("telegramId") or r.get("telegram_id") or "").strip()
        if not tg or tg.lower() in {"null", "none"} or tg == "0":
            continue
        out[uid] = tg
    return out


@dataclass(frozen=True)
class Character:
    char_id: int
    user_id: int
    admin_lvl: int


def load_characters(path: Path) -> dict[int, list[Character]]:
    rows = _read_csv_dicts(path)
    by_user: dict[int, list[Character]] = {}
    for r in rows:
        cid = _norm_int(r.get("id") or r.get("characterId") or r.get("charId"))
        uid = _norm_int(r.get("userId") or r.get("userid") or r.get("user_id"))
        al = _norm_int(r.get("adminlvl") or r.get("adminLvl") or r.get("admin_level")) or 0
        if cid is None or uid is None:
            continue
        by_user.setdefault(uid, []).append(Character(char_id=cid, user_id=uid, admin_lvl=al))
    return by_user


def load_active_banned_character_ids(path: Path, *, now: datetime) -> set[int]:
    """
    punishment_history columns (based on your CSV):
      - targetID: character id
      - type: ban / mute / warn / ...
      - endTime: timestamp with timezone offset
      - isCanceled: true/false
    """
    rows = _read_csv_dicts(path)
    out: set[int] = set()
    for r in rows:
        p_type = (r.get("type") or "").strip().lower()
        if p_type != "ban":
            continue
        if _norm_bool(r.get("isCanceled")):
            continue
        target = _norm_int(r.get("targetID") or r.get("targetId") or r.get("target_id"))
        if target is None:
            continue
        end = _parse_dt(r.get("endTime"))
        if end is None:
            continue
        # compare in UTC
        if end.astimezone(timezone.utc) > now.astimezone(timezone.utc):
            out.add(target)
    return out


class TelegramApiError(RuntimeError):
    pass


class TelegramNotMember(TelegramApiError):
    """User is not a member of the target chat/channel."""


def tg_get_chat_member_status(*, token: str, chat_id: str, user_id: int, timeout_sec: float) -> str:
    """
    Uses Telegram Bot API method getChatMember.
    Returns status: creator/administrator/member/restricted/left/kicked.
    """
    q = urllib.parse.urlencode({"chat_id": chat_id, "user_id": user_id})
    url = f"https://api.telegram.org/bot{token}/getChatMember?{q}"
    try:
        with urllib.request.urlopen(url, timeout=timeout_sec) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        detail = body
        description = ""
        try:
            j = json.loads(body) if body else None
            if isinstance(j, dict):
                description = str(j.get("description") or "")
                detail = f"{j.get('error_code')} {description}".strip()
        except Exception:
            pass

        desc_l = description.lower()
        if "member not found" in desc_l or "user not found" in desc_l or "participant_id_invalid" in desc_l:
            raise TelegramNotMember(
                f"Telegram says user is not a member: {detail} (chat_id={chat_id!r}, user_id={user_id})"
            ) from e

        raise TelegramApiError(
            f"Telegram API HTTP {e.code} for getChatMember(chat_id={chat_id!r}, user_id={user_id}): {detail}"
        ) from e
    except Exception as e:
        raise TelegramApiError(
            f"Telegram API request failed for getChatMember(chat_id={chat_id!r}, user_id={user_id}): {e}"
        ) from e

    if not isinstance(payload, dict) or not payload.get("ok"):
        raise TelegramApiError(f"Telegram API error response: {payload!r}")

    result = payload.get("result") or {}
    status = (result.get("status") or "").strip()
    if not status:
        raise TelegramApiError(f"Telegram API unexpected result: {payload!r}")
    return status


def tg_is_channel_member(*, token: str, chat_id: str, user_id: int, timeout_sec: float) -> bool:
    status = tg_get_chat_member_status(
        token=token, chat_id=chat_id, user_id=user_id, timeout_sec=timeout_sec
    ).lower()
    return status in {"member", "administrator", "creator"}


@dataclass(frozen=True)
class PrizeSlot:
    place: int
    category: str
    prize: str


def _msk_now_iso() -> str:
    return datetime.now(MSK_TZ).isoformat()


def build_prize_slots() -> list[PrizeSlot]:
    slots: list[PrizeSlot] = []
    # Category A
    slots += [
        PrizeSlot(1, "A", "ПК OSiO CyberLine"),
        PrizeSlot(2, "A", "Steam Deck"),
        PrizeSlot(3, "A", "Видеокарта MSI RTX 5060 Ti 8 ГБ RTL"),
    ]

    # Category B
    for p in range(4, 9):
        slots.append(PrizeSlot(p, "B", "Игровой монитор Xiaomi Redmi G27"))
    for p in range(9, 15):
        slots.append(PrizeSlot(p, "B", "Компьютерный стол игровой для ПК с регулировкой высоты"))
    for p in range(15, 21):
        slots.append(PrizeSlot(p, "B", "Кресло компьютерное игровое геймерское Diablo"))

    # Category C
    for p in range(21, 31):
        slots.append(PrizeSlot(p, "C", "Клавиатура механическая игровая с подсветкой"))
    for p in range(31, 41):
        slots.append(PrizeSlot(p, "C", "Игровая беспроводная мышь с док-станцией"))
    for p in range(41, 51):
        slots.append(PrizeSlot(p, "C", "Игровые наушники беспроводные"))
    for p in range(51, 71):
        slots.append(PrizeSlot(p, "C", "Большой игровой коврик для мышки"))

    # Category D
    for p in range(71, 81):
        slots.append(PrizeSlot(p, "D", "Överflöd Gemera"))
    for p in range(81, 101):
        slots.append(PrizeSlot(p, "D", "Karin Tundra"))
    for p in range(101, 131):
        slots.append(PrizeSlot(p, "D", "Übermacht M5 G90"))

    # Category E
    for p in range(131, 136):
        slots.append(PrizeSlot(p, "E", "50 000 SM Coins"))
    for p in range(136, 146):
        slots.append(PrizeSlot(p, "E", "30 000 SM Coins"))
    for p in range(146, 161):
        slots.append(PrizeSlot(p, "E", "20 000 SM Coins"))
    for p in range(161, 181):
        slots.append(PrizeSlot(p, "E", "15 000 SM Coins"))
    for p in range(181, 206):
        slots.append(PrizeSlot(p, "E", "10 000 SM Coins"))
    for p in range(206, 251):
        slots.append(PrizeSlot(p, "E", "5 000 SM Coins"))

    # Category N
    for p in range(251, 301):
        slots.append(PrizeSlot(p, "N", "Santa Maria Premium Platinum 30 дн."))

    slots.sort(key=lambda s: s.place)
    return slots


def _group_by_category(slots: Iterable[PrizeSlot]) -> dict[str, list[PrizeSlot]]:
    by: dict[str, list[PrizeSlot]] = {}
    for s in slots:
        by.setdefault(s.category, []).append(s)
    for cat in by:
        by[cat].sort(key=lambda s: s.place)
    return by


def draw_winners(
    *,
    tickets: list[Ticket],
    user_to_tg: dict[int, str],
    user_to_characters: dict[int, list[Character]],
    banned_character_ids: set[int],
    seed: int | None,
    prizes: list[PrizeSlot],
    skip_categories: set[str],
    tg_check_enabled: bool,
    tg_bot_token: str,
    tg_channel: str,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    now = datetime.now(timezone.utc)

    # Pre-filter by user rules (telegramID, adminlvl, active ban)
    users_in_tickets = {t.user_id for t in tickets}

    skipped_no_tg: set[int] = set()
    skipped_admin: set[int] = set()
    skipped_ban: set[int] = set()

    eligible_users: set[int] = set()
    for uid in users_in_tickets:
        tg = user_to_tg.get(uid)
        if not tg:
            skipped_no_tg.add(uid)
            continue

        chars = user_to_characters.get(uid, [])
        if any((c.admin_lvl or 0) > 0 for c in chars):
            skipped_admin.add(uid)
            continue

        if any(c.char_id in banned_character_ids for c in chars):
            skipped_ban.add(uid)
            continue

        eligible_users.add(uid)

    eligible_tickets = [t for t in tickets if t.user_id in eligible_users]

    rng = random.Random(seed)
    remaining_tickets = eligible_tickets[:]

    winners: list[dict[str, Any]] = []
    logs: list[dict[str, Any]] = []

    def static_ids_for_user(uid: int) -> list[int]:
        return [c.char_id for c in user_to_characters.get(uid, [])]

    participants: list[dict[str, Any]] = []
    for t in eligible_tickets:
        participants.append(
            {
                "ticketId": t.ticket_id,
                "staticID": static_ids_for_user(t.user_id),
            }
        )

    # Telegram subscription check (lazy + cached; only checked when user is about to win).
    token = (tg_bot_token or "").strip()
    channel = (tg_channel or "").strip()
    if tg_check_enabled and (not token or not channel):
        raise ValueError(
            "Telegram check enabled but TG_BOT_TOKEN and/or TG_CHANNEL are not set. "
            "Set env vars or create a .env file."
        )

    tg_member_cache: dict[int, bool] = {}
    skipped_not_subscribed: set[int] = set()
    tg_timeout_sec: float = 5.0
    try:
        tg_timeout_sec = float(os.environ.get("TG_TIMEOUT_SEC", "5").strip() or "5")
    except Exception:
        tg_timeout_sec = 5.0

    def is_user_subscribed(uid: int) -> bool:
        if not tg_check_enabled:
            return True
        if uid in tg_member_cache:
            return tg_member_cache[uid]
        tg_id_raw = user_to_tg.get(uid) or ""
        tg_id = _norm_int(tg_id_raw)
        if tg_id is None:
            tg_member_cache[uid] = False
            return False
        try:
            ok = tg_is_channel_member(token=token, chat_id=channel, user_id=tg_id, timeout_sec=tg_timeout_sec)
        except TelegramNotMember:
            ok = False
        tg_member_cache[uid] = ok
        return ok

    # Important rule: a user can win only ONE prize within ONE category.
    normalized_skip = {c.strip().upper() for c in skip_categories if c and c.strip()}
    slots_to_draw = [s for s in prizes if s.category.upper() not in normalized_skip]
    # Draw from the end: last place -> first place
    slots_to_draw.sort(key=lambda s: s.place, reverse=True)

    blocked_users_by_category: dict[str, set[int]] = {}
    for slot in slots_to_draw:
        blocked_users = blocked_users_by_category.setdefault(slot.category, set())
        while True:
            # pick among tickets whose user is not blocked for this category
            eligible_idxs = [i for i, t in enumerate(remaining_tickets) if t.user_id not in blocked_users]
            if not eligible_idxs:
                logs.append(
                    {
                        "ts": _msk_now_iso(),
                        "event": "no_eligible_tickets_for_slot",
                        "place": slot.place,
                        "category": slot.category,
                        "prize": slot.prize,
                    }
                )
                break
            idx = rng.choice(eligible_idxs)
            ticket = remaining_tickets.pop(idx)

            logs.append(
                {
                    "ts": _msk_now_iso(),
                    "event": "ticket_drawn",
                    "place": slot.place,
                    "category": slot.category,
                    "prize": slot.prize,
                    "ticketId": ticket.ticket_id,
                    "staticID": static_ids_for_user(ticket.user_id),
                }
            )

            # If user isn't subscribed to Telegram channel: remove all their tickets and re-pick.
            if not is_user_subscribed(ticket.user_id):
                first_time = ticket.user_id not in skipped_not_subscribed
                skipped_not_subscribed.add(ticket.user_id)
                if first_time:
                    static_ids = static_ids_for_user(ticket.user_id)
                    print(
                        f"Skip not subscribed: place={slot.place} category={slot.category} "
                        f"staticID={static_ids}",
                        flush=True,
                    )
                    removed_count = 1 + sum(1 for t in remaining_tickets if t.user_id == ticket.user_id)
                    logs.append(
                        {
                            "ts": _msk_now_iso(),
                            "event": "skip_not_subscribed",
                            "place": slot.place,
                            "category": slot.category,
                            "prize": slot.prize,
                            "ticketId": ticket.ticket_id,
                            "staticID": static_ids_for_user(ticket.user_id),
                            "removedTicketsCount": removed_count,
                        }
                    )
                remaining_tickets = [t for t in remaining_tickets if t.user_id != ticket.user_id]
                continue

            blocked_users.add(ticket.user_id)
            chars_for_user = user_to_characters.get(ticket.user_id, [])
            winners.append(
                {
                    "place": slot.place,
                    "category": slot.category,
                    "prize": slot.prize,
                    "ticketId": ticket.ticket_id,
                    "telegramID": user_to_tg.get(ticket.user_id),
                    "staticID": [c.char_id for c in chars_for_user],
                }
            )
            logs.append(
                {
                    "ts": _msk_now_iso(),
                    "event": "winner_selected",
                    "place": slot.place,
                    "category": slot.category,
                    "prize": slot.prize,
                    "ticketId": ticket.ticket_id,
                    "staticID": static_ids_for_user(ticket.user_id),
                }
            )
            if len(winners) % 10 == 0:
                print(f"Progress: selected {len(winners)} winners...", flush=True)
            break

    winners.sort(key=lambda w: w["place"])

    def static_ids_for_users(user_ids: set[int]) -> list[int]:
        ids: set[int] = set()
        for uid in user_ids:
            for c in user_to_characters.get(uid, []):
                ids.add(c.char_id)
        return sorted(ids)

    result: dict[str, Any] = {
        "generatedAt": now.isoformat(),
        "seed": seed,
        "skippedPrizeCategories": sorted(normalized_skip),
        "stats": {
            "ticketsTotal": len(tickets),
            "usersWithTickets": len(users_in_tickets),
            "eligibleUsers": len(eligible_users),
            "eligibleTickets": len(eligible_tickets),
            "skippedNoTelegram": len(skipped_no_tg),
            "skippedAdmin": len(skipped_admin),
            "skippedActiveBan": len(skipped_ban),
            "skippedNotSubscribed": len(skipped_not_subscribed),
            "winnersCount": len(winners),
            "ticketsRemainingAfterDraw": len(remaining_tickets),
        },
        "skipped": {
            "noTelegram_staticIds": static_ids_for_users(skipped_no_tg),
            "activeBan_staticIds": static_ids_for_users(skipped_ban),
        },
        "winners": winners,
    }
    return result, logs, participants


def main() -> int:
    parser = argparse.ArgumentParser(description="Raffle winners selection from CSV exports.")
    parser.add_argument("--tickets", type=str, default="", help="Path to raffles_tickets CSV (default: latest in ./data)")
    parser.add_argument("--users", type=str, default="", help="Path to users CSV (default: latest in ./data)")
    parser.add_argument(
        "--characters", type=str, default="", help="Path to characters CSV (default: latest in ./data)"
    )
    parser.add_argument(
        "--punishments", type=str, default="", help="Path to punishment_history CSV (default: latest in ./data)"
    )
    parser.add_argument("--seed", type=int, default=None, help="Random seed for reproducible results")
    parser.add_argument("--out", type=str, default="winners.json", help="Winners JSON output path (no telegramID)")
    parser.add_argument(
        "--out-with-telegram",
        type=str,
        default="winners_with_telegram.json",
        help="Winners JSON output path (with telegramID)",
    )
    parser.add_argument("--out-logs-txt", type=str, default="raffle_logs.txt", help="Logs text output path")
    parser.add_argument(
        "--out-participants", type=str, default="participants.json", help="Participants JSON output path"
    )
    parser.add_argument(
        "--skip-categories",
        type=str,
        default="A",
        help="Comma-separated prize categories to skip (default: A)",
    )
    parser.add_argument(
        "--no-tg-check",
        action="store_true",
        help="Disable Telegram channel subscription check.",
    )

    args = parser.parse_args()

    # Load .env from project root (if present). Real env vars have priority.
    try:
        from dotenv import load_dotenv  # type: ignore

        load_dotenv(Path(__file__).resolve().parent / ".env", override=False)
    except Exception:
        # If python-dotenv isn't installed, script still works when env vars are set externally.
        pass

    tickets_path = Path(args.tickets) if args.tickets else _pick_latest("raffles_tickets_*.csv")
    users_path = Path(args.users) if args.users else _pick_latest("users_*.csv")
    characters_path = Path(args.characters) if args.characters else _pick_latest("_characters__*.csv")
    punishments_path = Path(args.punishments) if args.punishments else _pick_latest("punishment_history_*.csv")

    now = datetime.now(timezone.utc)

    tickets = load_tickets(tickets_path)
    user_to_tg = load_users_telegram_ids(users_path)
    user_to_characters = load_characters(characters_path)
    banned_character_ids = load_active_banned_character_ids(punishments_path, now=now)
    prizes = build_prize_slots()
    skip_categories = {c for c in (args.skip_categories or "").split(",") if c.strip()}
    tg_bot_token = (os.environ.get("TG_BOT_TOKEN") or "").strip()
    tg_channel = (os.environ.get("TG_CHANNEL") or "").strip()
    tg_check_enabled = not bool(args.no_tg_check)

    result, logs, participants = draw_winners(
        tickets=tickets,
        user_to_tg=user_to_tg,
        user_to_characters=user_to_characters,
        banned_character_ids=banned_character_ids,
        seed=args.seed,
        prizes=prizes,
        skip_categories=skip_categories,
        tg_check_enabled=tg_check_enabled,
        tg_bot_token=tg_bot_token,
        tg_channel=tg_channel,
    )

    # winners.json (public): without telegramID
    result_public = dict(result)
    result_public["winners"] = [{k: v for k, v in w.items() if k != "telegramID"} for w in result["winners"]]

    out_path = Path(args.out)
    out_path.write_text(json.dumps(result_public, ensure_ascii=False, indent=2), encoding="utf-8")

    # winners_with_telegram.json (private): with telegramID
    out_with_tg_path = Path(args.out_with_telegram)
    out_with_tg_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    def fmt_static_ids(v: Any) -> str:
        if isinstance(v, list):
            return "[" + ", ".join(str(x) for x in v) + "]"
        return "[]"

    def fmt_log_line(ev: dict[str, Any]) -> str:
        ts = ev.get("ts", "")
        event = ev.get("event", "")
        place = ev.get("place")
        category = ev.get("category")
        prize = ev.get("prize")
        ticket_id = ev.get("ticketId")
        static_ids = fmt_static_ids(ev.get("staticID", []))

        if event == "ticket_drawn":
            return (
                f"[{ts}] Место {place} (категория {category}): приз \"{prize}\". "
                f"Выпал билет {ticket_id}. staticID={static_ids}. Проверяем подписку..."
            )
        if event == "skip_not_subscribed":
            removed = ev.get("removedTicketsCount")
            return (
                f"[{ts}] Место {place} (категория {category}): билет {ticket_id}. "
                f"НЕ подписан(а) → пропуск. staticID={static_ids}. "
                f"Удалено билетов этого участника: {removed}. Выбираем заново."
            )
        if event == "winner_selected":
            return (
                f"[{ts}] Место {place} (категория {category}): ПОБЕДИТЕЛЬ. "
                f"Приз \"{prize}\", билет {ticket_id}. staticID={static_ids}."
            )
        if event == "no_eligible_tickets_for_slot":
            return f"[{ts}] Место {place} (категория {category}): приз \"{prize}\". Нет подходящих билетов."
        return f"[{ts}] {event}: {json.dumps(ev, ensure_ascii=False)}"

    out_logs_txt_path = Path(args.out_logs_txt)
    out_logs_txt_path.write_text("\n".join(fmt_log_line(e) for e in logs) + "\n", encoding="utf-8")

    out_participants_path = Path(args.out_participants)
    out_participants_path.write_text(json.dumps({"participants": participants}, ensure_ascii=False, indent=2), encoding="utf-8")

    stats = result["stats"]
    print(f"Tickets total: {stats['ticketsTotal']}, users with tickets: {stats['usersWithTickets']}")
    print(
        "Skipped users:"
        f" noTelegram={stats['skippedNoTelegram']}, admin={stats['skippedAdmin']}, activeBan={stats['skippedActiveBan']}, notSubscribed={stats['skippedNotSubscribed']}"
    )
    print(f"Eligible users: {stats['eligibleUsers']}, eligible tickets: {stats['eligibleTickets']}")
    print(
        f"Winners selected: {stats['winnersCount']}, winners JSON: {out_path.resolve()}, "
        f"winners+telegram JSON: {out_with_tg_path.resolve()}, "
        f"logs TXT: {out_logs_txt_path.resolve()}, "
        f"participants JSON: {out_participants_path.resolve()}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())