import hashlib
import hmac
import json
import os
import secrets
import time
from urllib.parse import parse_qsl

from aiohttp import web
from sqlalchemy import select, desc

from .config import BOT_TOKEN
from .db import Session
from .models import AppSetting, Card, OwnedCard, User, WheelSpinHistory

MATCHES_PER_SPIN = 20
PRIZES = [
    {"type": "coins", "label": "5 000 монет", "weight": 25, "value": 5000},
    {"type": "coins", "label": "15 000 монет", "weight": 10, "value": 15000},
    {"type": "gems", "label": "10 кристаллов", "weight": 15, "value": 10},
    {"type": "gems", "label": "30 кристаллов", "weight": 5, "value": 30},
    {"type": "card_common", "label": "Обычная карточка", "weight": 20, "value": 0},
    {"type": "card_rare", "label": "Редкая карточка", "weight": 10, "value": 0},
    {"type": "card_elite", "label": "Карточка 90+ OVR", "weight": 4, "value": 0},
    {"type": "extra_spin", "label": "Ещё один спин", "weight": 4, "value": 1},
    {"type": "empty", "label": "В следующий раз повезёт!", "weight": 7, "value": 0},
]


def _setting_int(session, key, default=0):
    return session.get(AppSetting, key)


def _validate_init_data(raw):
    if not BOT_TOKEN or not raw:
        raise web.HTTPUnauthorized(text="Telegram authorization required")
    values = dict(parse_qsl(raw, keep_blank_values=True))
    received_hash = values.pop("hash", "")
    if not received_hash:
        raise web.HTTPUnauthorized(text="Invalid Telegram data")
    check_string = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        raise web.HTTPUnauthorized(text="Invalid Telegram signature")
    try:
        auth_date = int(values.get("auth_date", "0"))
        user = json.loads(values.get("user", "{}"))
        user_id = int(user["id"])
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        raise web.HTTPUnauthorized(text="Invalid Telegram user")
    if auth_date > int(time.time()) + 60 or int(time.time()) - auth_date > 86400:
        raise web.HTTPUnauthorized(text="Telegram session expired")
    return user_id


def _user_id(request):
    return _validate_init_data(request.headers.get("X-Telegram-Init-Data", ""))


async def _wheel_state(user_id):
    async with Session() as session:
        user = await session.get(User, user_id)
        if not user or user.is_banned:
            raise web.HTTPForbidden(text="Player not available")
        match_key = f"wheel_match_claimed:{user_id}"
        bonus_key = f"wheel_bonus_spins:{user_id}"
        match_setting = await session.get(AppSetting, match_key)
        bonus_setting = await session.get(AppSetting, bonus_key)
        claimed = int(match_setting.setting_value or 0) if match_setting else 0
        bonus = int(bonus_setting.setting_value or 0) if bonus_setting else 0
        earned = max(0, int(user.games or 0) // MATCHES_PER_SPIN)
        free_available = max(0, earned - claimed)
        history = (await session.scalars(
            select(WheelSpinHistory).where(WheelSpinHistory.user_id == user_id)
            .order_by(desc(WheelSpinHistory.created_at), desc(WheelSpinHistory.id)).limit(12)
        )).all()
        return {
            "spins": free_available + bonus,
            "free_spins": free_available,
            "bonus_spins": bonus,
            "games": int(user.games or 0),
            "games_progress": int(user.games or 0) % MATCHES_PER_SPIN,
            "history": [{"label": item.prize_label, "created_at": item.created_at.isoformat()} for item in history],
        }


async def wheel_state(request):
    user_id = _user_id(request)
    return web.json_response(await _wheel_state(user_id))


async def wheel_spin(request):
    user_id = _user_id(request)
    async with Session() as session:
        user = await session.scalar(select(User).where(User.id == user_id).with_for_update())
        if not user or user.is_banned:
            raise web.HTTPForbidden(text="Player not available")
        match_key = f"wheel_match_claimed:{user_id}"
        bonus_key = f"wheel_bonus_spins:{user_id}"
        match_setting = await session.get(AppSetting, match_key)
        bonus_setting = await session.get(AppSetting, bonus_key)
        claimed = int(match_setting.setting_value or 0) if match_setting else 0
        bonus = int(bonus_setting.setting_value or 0) if bonus_setting else 0
        earned = max(0, int(user.games or 0) // MATCHES_PER_SPIN)
        free_available = max(0, earned - claimed)
        if free_available:
            claimed += 1
            if match_setting:
                match_setting.setting_value = str(claimed)
            else:
                session.add(AppSetting(setting_key=match_key, setting_value=str(claimed)))
        elif bonus > 0:
            bonus -= 1
            if bonus_setting:
                bonus_setting.setting_value = str(bonus)
            else:
                session.add(AppSetting(setting_key=bonus_key, setting_value=str(bonus)))
        else:
            raise web.HTTPConflict(text="Нет доступных вращений")

        weights = [item["weight"] for item in PRIZES]
        odds_setting = await session.get(AppSetting, "wheel_prize_weights")
        if odds_setting:
            try:
                configured = json.loads(odds_setting.setting_value or "[]")
                if len(configured) == len(PRIZES) and all(isinstance(x, int) and 0 <= x <= 100 for x in configured) and sum(configured) > 0:
                    weights = configured
            except (TypeError, ValueError):
                pass
        ticket = secrets.randbelow(sum(weights))
        prize = PRIZES[-1].copy()
        for candidate, weight in zip(PRIZES, weights):
            if weight <= 0:
                continue
            ticket -= weight
            if ticket < 0:
                prize = candidate.copy()
                break
        card_id = None
        if prize["type"] in ("card_common", "card_rare", "card_elite"):
            query = select(Card).where(Card.active.is_(True), Card.source != "demo")
            if prize["type"] == "card_common":
                query = query.where(Card.rarity.in_(("Обычный", "Редкий")))
            elif prize["type"] == "card_rare":
                query = query.where(Card.rarity.in_(("Элитный", "Сверхредкий", "Эпический", "Мифический")))
            else:
                query = query.where(Card.ovr >= 90)
            cards = (await session.scalars(query)).all()
            if not cards:
                cards = (await session.scalars(
                    select(Card).where(Card.active.is_(True), Card.source != "demo")
                )).all()
            if cards:
                card = secrets.choice(cards)
                card_id = card.id
                session.add(OwnedCard(user_id=user_id, card_id=card.id, slot=""))
                prize["label"] = f"{card.player_name} · {card.ovr} OVR"
                prize["value"] = card.id
            else:
                prize = {"type": "empty", "label": "Карточки временно недоступны", "value": 0}
        elif prize["type"] == "coins":
            user.coins += int(prize["value"])
        elif prize["type"] == "gems":
            user.gems += int(prize["value"])
        elif prize["type"] == "extra_spin":
            bonus += 1
            if bonus_setting:
                bonus_setting.setting_value = str(bonus)
            else:
                session.add(AppSetting(setting_key=bonus_key, setting_value=str(bonus)))
        history = WheelSpinHistory(
            user_id=user_id, prize_type=prize["type"], prize_label=prize["label"],
            prize_value=int(prize.get("value", 0)), card_id=card_id
        )
        session.add(history)
        await session.commit()
        return web.json_response({"prize": prize["label"], "prize_type": prize["type"], "state": await _wheel_state(user_id)})


def create_wheel_app():
    app = web.Application()
    app.router.add_get("/wheel", lambda request: web.FileResponse(os.path.join(os.path.dirname(__file__), "wheel.html")))
    app.router.add_get("/api/wheel/state", wheel_state)
    app.router.add_post("/api/wheel/spin", wheel_spin)
    return app


async def start_wheel_server():
    port = int(os.getenv("PORT", "8080"))
    runner = web.AppRunner(create_wheel_app())
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    return runner
