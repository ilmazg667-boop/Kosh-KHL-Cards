import html

from aiogram import F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select, func

from .db import Session
from .config import ADMIN_IDS
from .models import User, Arena, ArenaBuilding, ArenaMatchIncome, AppSetting, EconomyLedger

ARENA_BUILD_COST = 125000
REGULAR_PRICE_MIN = 5
VIP_PRICE_MIN = 20

BUILDINGS = {
    "main": ("Основное здание", "🏢", [0, 0, 125000, 250000, 500000, 1000000, 1750000, 3000000, 4500000, 6500000, 9000000]),
    "stands": ("Трибуны", "🏟", [0, 0, 75000, 150000, 300000, 500000, 900000, 1500000, 2500000, 4000000, 6000000]),
    "ice": ("Ледовая площадка", "🧊", [0, 0, 50000, 100000, 200000, 350000, 600000, 1000000, 1600000, 2500000, 3750000]),
    "scoreboard": ("Табло и LED", "📺", [0, 75000, 125000, 225000, 400000, 650000, 1050000, 1650000, 2500000, 3750000, 5000000]),
    "lighting": ("Освещение", "💡", [0, 60000, 110000, 200000, 350000, 575000, 900000, 1400000, 2100000, 3100000, 4250000]),
    "locker": ("Раздевалки", "🚪", [0, 50000, 100000, 175000, 300000, 475000, 750000, 1150000, 1700000, 2500000, 3500000]),
    "vip": ("VIP-зоны", "💎", [0, 150000, 275000, 450000, 725000, 1100000, 1650000, 2400000, 3400000, 4600000, 6000000]),
    "shops": ("Магазины", "🛍", [0, 100000, 175000, 300000, 475000, 725000, 1050000, 1500000, 2100000, 2850000, 3750000]),
    "fan_zone": ("Фан-зона", "🎌", [0, 75000, 140000, 240000, 390000, 600000, 900000, 1300000, 1800000, 2450000, 3250000]),
    "parking": ("Парковка", "🅿️", [0, 75000, 140000, 240000, 390000, 600000, 900000, 1300000, 1800000, 2450000, 3250000]),
}
INITIAL_LEVELS = {"main": 1, "stands": 1, "ice": 1}


def arena_stats(rows):
    levels = {row.building_key: int(row.level or 0) for row in rows}
    core = levels.get("main", 1)
    regular_capacity = 1500 + max(0, levels.get("stands", 1) - 1) * 1500
    vip_capacity = levels.get("vip", 0) * 100
    prestige = min(100, 10 + core * 2 + levels.get("stands", 1) * 2 + levels.get("ice", 1) * 2
                   + levels.get("scoreboard", 0) * 3 + levels.get("lighting", 0) * 3
                   + levels.get("locker", 0) + levels.get("vip", 0) * 3
                   + levels.get("shops", 0) + levels.get("fan_zone", 0) * 2 + levels.get("parking", 0))
    comfort = min(100, 10 + levels.get("lighting", 0) * 8 + levels.get("locker", 0) * 5
                  + levels.get("scoreboard", 0) * 4 + levels.get("vip", 0) * 4 + levels.get("parking", 0) * 3)
    return {"levels": levels, "core": core, "regular_capacity": regular_capacity,
            "vip_capacity": vip_capacity, "capacity": regular_capacity + vip_capacity,
            "prestige": prestige, "comfort": comfort}


def _price_factor(price, minimum, maximum):
    if maximum <= minimum:
        return 1.0
    return max(0.35, min(1.25, 1.25 - (price - minimum) / (maximum - minimum) * 0.75))


def calculate_arena_income(arena, rows, mode, income_divisor=5):
    stats = arena_stats(rows)
    levels = stats["levels"]
    regular_max = 15 + stats["core"] * 5
    vip_max = 40 + stats["core"] * 10
    regular_price = max(REGULAR_PRICE_MIN, min(regular_max, int(arena.regular_ticket_price or 15)))
    vip_price = max(VIP_PRICE_MIN, min(vip_max, int(arena.vip_ticket_price or 40)))
    demand = 300 + stats["prestige"] * 15 + stats["comfort"] * 8 + levels.get("stands", 1) * 30
    event_factor = 1.15 if mode in ("tournament", "cup", "cup_bot") else 1.0
    regular_attendance = min(stats["regular_capacity"], int(demand * event_factor * _price_factor(regular_price, REGULAR_PRICE_MIN, regular_max)))
    vip_attendance = min(stats["vip_capacity"], int(stats["vip_capacity"] * 0.60 * event_factor * _price_factor(vip_price, VIP_PRICE_MIN, vip_max)))
    # Ticket income is divided by five: the arena remains a modest side-income source.
    regular_revenue = regular_attendance * regular_price // max(1, income_divisor)
    vip_revenue = vip_attendance * vip_price // max(1, income_divisor)
    shop_revenue = (regular_attendance + vip_attendance) * levels.get("shops", 0) // (10 * max(1, income_divisor))
    return {
        "amount": regular_revenue + vip_revenue + shop_revenue,
        "regular_attendance": regular_attendance, "vip_attendance": vip_attendance,
        "regular_revenue": regular_revenue, "vip_revenue": vip_revenue,
        "shop_revenue": shop_revenue, "stats": stats,
    }


async def settle_arena_match(session, match):
    """Credit a personal arena once, inside the match settlement transaction."""
    if not match or match.mode not in ("pve", "bot", "pvp", "ranked", "clan", "tournament", "cup", "cup_bot", "event"):
        return None
    if await session.scalar(select(ArenaMatchIncome.id).where(ArenaMatchIncome.match_id == match.id)):
        return None
    arena = await session.scalar(select(Arena).where(Arena.owner_id == match.home_user_id))
    if not arena:
        return None
    rows = (await session.scalars(select(ArenaBuilding).where(ArenaBuilding.owner_id == arena.owner_id))).all()
    divisor_setting = await session.get(AppSetting, 'arena_income_divisor')
    try:
        income_divisor = max(3, min(10, int(divisor_setting.setting_value))) if divisor_setting else 5
    except (TypeError, ValueError):
        income_divisor = 5
    result = calculate_arena_income(arena, rows, match.mode, income_divisor)
    if result["amount"] <= 0:
        return None
    owner = await session.get(User, arena.owner_id)
    if not owner:
        return None
    owner.coins = int(owner.coins or 0) + result["amount"]
    session.add(EconomyLedger(user_id=owner.id, currency="coins", amount=result["amount"],
                              reason="arena_home_match", reference_id=match.id))
    session.add(ArenaMatchIncome(
        match_id=match.id, owner_id=owner.id, amount=result["amount"],
        regular_attendance=result["regular_attendance"], vip_attendance=result["vip_attendance"],
        regular_revenue=result["regular_revenue"], vip_revenue=result["vip_revenue"],
        shop_revenue=result["shop_revenue"],
    ))
    return result


async def _arena(session, owner_id):
    return await session.scalar(select(Arena).where(Arena.owner_id == owner_id))


async def _rows(session, owner_id):
    return (await session.scalars(select(ArenaBuilding).where(ArenaBuilding.owner_id == owner_id))).all()


async def _config_int(session, key, default, minimum, maximum):
    setting = await session.get(AppSetting, key)
    try:
        value = int(setting.setting_value) if setting else default
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def _arena_text(arena, rows, owner_view, total_income=0, matches_count=0):
    stats = arena_stats(rows)
    p = stats["prestige"]
    rarity = "Уникальная" if p >= 81 else "Легендарная" if p >= 61 else "Эпическая" if p >= 41 else "Редкая" if p >= 21 else "Обычная"
    lines = [
        f"🏟 <b>{html.escape(arena.name)}</b>",
        f"🏷 {rarity} · основное здание {stats['core']}/10",
        f"🪑 Обычные места: <b>{stats['regular_capacity']:,}</b>".replace(",", " "),
        f"💎 VIP-места: <b>{stats['vip_capacity']:,}</b>".replace(",", " "),
        f"👥 Всего мест: <b>{stats['capacity']:,}</b>".replace(",", " "),
        f"⭐ Престиж: <b>{p}/100</b> · комфорт: <b>{stats['comfort']}/100</b>",
        f"🎟 Билеты: обычный <b>{arena.regular_ticket_price}</b> 🪙 · VIP <b>{arena.vip_ticket_price}</b> 🪙",
    ]
    if owner_view:
        lines.append(f"\n💰 Заработано на арене: <b>{total_income:,}</b> 🪙".replace(",", " "))
        lines.append(f"🏒 Домашних матчей с доходом: <b>{matches_count}</b>")
        lines.append("<i>Без матча арена не приносит монет.</i>")
    return "\n".join(lines)


def register_arena_handlers(dp):
    async def show(target, owner_id, owner_view=True):
        async with Session() as session:
            arena = await _arena(session, owner_id)
            build_cost = await _config_int(session, 'arena_build_cost', ARENA_BUILD_COST, 50000, 5000000)
            if not arena:
                if not owner_view:
                    await target.answer("У этого игрока пока нет личной арены.")
                    return
                kb = InlineKeyboardBuilder()
                kb.button(text=f"🏗 Построить арену · {build_cost:,} 🪙".replace(",", " "), callback_data="arena:create")
                kb.button(text="⬅️ В профиль", callback_data="player:profile")
                kb.adjust(1)
                await target.answer(
                    "🏟 <b>ЛИЧНАЯ АРЕНА</b>\n\nУ вас пока нет арены. Постройте базовую арену вместимостью 1 500 мест.\n"
                    f"Стоимость: <b>{build_cost:,}</b> 🪙.\nДоход будет начисляться только за подходящие домашние матчи.".replace(",", " "),
                    reply_markup=kb.as_markup(), parse_mode="HTML")
                return
            rows = await _rows(session, owner_id)
            total_income = await session.scalar(select(func.coalesce(func.sum(ArenaMatchIncome.amount), 0)).where(ArenaMatchIncome.owner_id == owner_id)) or 0
            matches_count = await session.scalar(select(func.count(ArenaMatchIncome.id)).where(ArenaMatchIncome.owner_id == owner_id)) or 0
            kb = InlineKeyboardBuilder()
            if owner_view:
                kb.button(text="🏗 Строительство и улучшения", callback_data="arena:buildings")
                kb.button(text="🎟 Цены на билеты", callback_data="arena:prices")
                kb.button(text="✏️ Название арены", callback_data="arena:rename")
                kb.button(text="🎨 Стиль и цвета", callback_data="arena:style")
            kb.button(text="🏆 Рейтинг арен", callback_data="arena:leaderboard")
            kb.button(text="⬅️ В профиль", callback_data="player:profile")
            kb.adjust(1)
            await target.answer(_arena_text(arena, rows, owner_view, total_income, matches_count), reply_markup=kb.as_markup(), parse_mode="HTML")

    @dp.callback_query(F.data == "arena:open")
    async def arena_open(c: CallbackQuery):
        await c.answer()
        await show(c.message, c.from_user.id, True)

    @dp.callback_query(F.data == "arena:create")
    async def arena_create(c: CallbackQuery):
        async with Session() as session:
            user = await session.get(User, c.from_user.id)
            if not user:
                await c.answer("Сначала откройте /start.", show_alert=True)
                return
            if await _arena(session, user.id):
                await c.answer("У вас уже есть арена.", show_alert=True)
                return
            build_cost = await _config_int(session, 'arena_build_cost', ARENA_BUILD_COST, 50000, 5000000)
            if int(user.coins or 0) < build_cost:
                await c.answer(f"Нужно {build_cost:,} монет, у вас {user.coins:,}.".replace(",", " "), show_alert=True)
                return
            user.coins -= build_cost
            arena = Arena(owner_id=user.id, name=f"Арена {user.team_name or user.first_name or user.id}",
                          regular_ticket_price=15, vip_ticket_price=40, shape="classic")
            session.add(arena)
            await session.flush()
            for key in BUILDINGS:
                session.add(ArenaBuilding(owner_id=user.id, building_key=key, level=INITIAL_LEVELS.get(key, 0)))
            session.add(EconomyLedger(user_id=user.id, currency="coins", amount=-build_cost,
                                      reason="arena_construction", reference_id=arena.id))
            await session.commit()
        await c.answer("Арена построена!")
        await show(c.message, c.from_user.id, True)

    @dp.callback_query(F.data == "arena:buildings")
    async def arena_buildings(c: CallbackQuery):
        async with Session() as session:
            if not await _arena(session, c.from_user.id):
                await c.answer("Сначала постройте арену.", show_alert=True)
                return
            rows = await _rows(session, c.from_user.id)
            stats = arena_stats(rows)
            kb = InlineKeyboardBuilder()
            for key, (name, emoji, costs) in BUILDINGS.items():
                level = stats["levels"].get(key, 0)
                label = f"{emoji} {name} · MAX" if level >= 10 else f"{emoji} {name} · {level} → {level + 1} ({costs[level + 1]:,})".replace(",", " ")
                kb.button(text=label, callback_data=f"arena:upgrade:{key}")
            kb.button(text="⬅️ К арене", callback_data="arena:open")
            kb.adjust(1)
            await c.message.answer(
                "🏗 <b>СТРОИТЕЛЬСТВО И УЛУЧШЕНИЯ</b>\n\n"
                f"Основное здание: <b>{stats['core']}/10</b>.\n"
                "Для улучшения объекта его новый уровень не может быть выше уровня основного здания.\n"
                "VIP-зоны требуют трибуны 3 уровня; магазины и фан-зона — основное здание 2 уровня; парковка — 3 уровень.",
                reply_markup=kb.as_markup(), parse_mode="HTML")
        await c.answer()

    @dp.callback_query(F.data.startswith("arena:upgrade:"))
    async def arena_upgrade(c: CallbackQuery):
        key = c.data.split(":")[-1]
        if key not in BUILDINGS:
            await c.answer("Неизвестный объект.", show_alert=True)
            return
        async with Session() as session:
            user = await session.get(User, c.from_user.id)
            arena = await _arena(session, c.from_user.id)
            if not user or not arena:
                await c.answer("Сначала постройте арену.", show_alert=True)
                return
            rows = await _rows(session, c.from_user.id)
            stats = arena_stats(rows)
            level = stats["levels"].get(key, 0)
            target = level + 1
            if target > 10:
                await c.answer("Объект уже максимального уровня.", show_alert=True)
                return
            if key != "main" and target > stats["core"]:
                await c.answer(f"Сначала улучшите основное здание до {target} уровня.", show_alert=True)
                return
            if key == "vip" and stats["levels"].get("stands", 1) < 3:
                await c.answer("Для VIP-зоны нужны трибуны 3 уровня.", show_alert=True)
                return
            if key in ("shops", "fan_zone") and stats["core"] < 2:
                await c.answer("Нужно основное здание 2 уровня.", show_alert=True)
                return
            if key == "parking" and stats["core"] < 3:
                await c.answer("Нужно основное здание 3 уровня.", show_alert=True)
                return
            cost = BUILDINGS[key][2][target]
            if int(user.coins or 0) < cost:
                await c.answer(f"Нужно {cost:,} монет, у вас {user.coins:,}.".replace(",", " "), show_alert=True)
                return
            building = next((row for row in rows if row.building_key == key), None)
            if building is None:
                building = ArenaBuilding(owner_id=user.id, building_key=key, level=0)
                session.add(building)
            user.coins -= cost
            building.level = target
            session.add(EconomyLedger(user_id=user.id, currency="coins", amount=-cost,
                                      reason="arena_upgrade", reference_id=arena.id))
            await session.commit()
        await arena_buildings(c)

    @dp.callback_query(F.data == "arena:prices")
    async def arena_prices(c: CallbackQuery):
        async with Session() as session:
            arena = await _arena(session, c.from_user.id)
            if not arena:
                await c.answer("Сначала постройте арену.", show_alert=True)
                return
            stats = arena_stats(await _rows(session, c.from_user.id))
            kb = InlineKeyboardBuilder()
            kb.button(text="🎟 Изменить обычный билет", callback_data="arena:setprice:regular")
            kb.button(text="💎 Изменить VIP-билет", callback_data="arena:setprice:vip")
            kb.button(text="⬅️ К арене", callback_data="arena:open")
            kb.adjust(1)
            await c.message.answer(
                "🎟 <b>ЦЕНЫ НА БИЛЕТЫ</b>\n\n"
                f"Обычный: <b>{arena.regular_ticket_price}</b> 🪙 (от {REGULAR_PRICE_MIN} до {15 + stats['core'] * 5})\n"
                f"VIP: <b>{arena.vip_ticket_price}</b> 🪙 (от {VIP_PRICE_MIN} до {40 + stats['core'] * 10})\n"
                "Повышенная цена уменьшает спрос.",
                reply_markup=kb.as_markup(), parse_mode="HTML")
        await c.answer()

    @dp.callback_query(F.data.startswith("arena:setprice:"))
    async def arena_setprice(c: CallbackQuery):
        kind = c.data.split(":")[-1]
        if kind not in ("regular", "vip"):
            await c.answer("Неизвестный тип билета.", show_alert=True)
            return
        async with Session() as session:
            key = f"arena_input:{c.from_user.id}"
            state = await session.get(AppSetting, key)
            if state:
                state.setting_value = f"ticket_{kind}"
            else:
                session.add(AppSetting(setting_key=key, setting_value=f"ticket_{kind}"))
            await session.commit()
        await c.message.answer("Отправьте новую цену билета числом.")
        await c.answer()

    @dp.callback_query(F.data == "arena:rename")
    async def arena_rename(c: CallbackQuery):
        async with Session() as session:
            if not await _arena(session, c.from_user.id):
                await c.answer("Сначала постройте арену.", show_alert=True)
                return
            key = f"arena_input:{c.from_user.id}"
            state = await session.get(AppSetting, key)
            if state:
                state.setting_value = "name"
            else:
                session.add(AppSetting(setting_key=key, setting_value="name"))
            await session.commit()
        await c.message.answer("Отправьте новое название арены (3–40 символов).")
        await c.answer()

    async def arena_text_pending(message: Message):
        if not message.text or message.text.startswith("/"):
            return False
        async with Session() as session:
            state = await session.get(AppSetting, f"arena_input:{message.from_user.id}")
            return bool(state and state.setting_value)

    @dp.message(arena_text_pending)
    async def arena_text_input(m: Message):
        value = (m.text or "").strip()
        async with Session() as session:
            key = f"arena_input:{m.from_user.id}"
            state = await session.get(AppSetting, key)
            if not state:
                return
            mode = state.setting_value
            if mode.startswith('admin_') and m.from_user.id not in ADMIN_IDS:
                await session.delete(state)
                await session.commit()
                await m.answer('Недостаточно прав.')
                return
            arena = None if mode.startswith('admin_') else await _arena(session, m.from_user.id)
            if not mode.startswith('admin_') and not arena:
                await session.delete(state)
                await session.commit()
                await m.answer("Арена не найдена. Откройте раздел заново.")
                return
            if mode == "name":
                if not 3 <= len(value) <= 40:
                    await m.answer("Название должно содержать от 3 до 40 символов.")
                    return
                arena.name = value
                response = "Название арены обновлено."
            elif mode in ("admin_build_cost", "admin_income_divisor"):
                try:
                    setting_value = int(value)
                except ValueError:
                    await m.answer("Введите целое число.")
                    return
                if mode == "admin_build_cost":
                    if not 50000 <= setting_value <= 5000000:
                        await m.answer("Стоимость строительства должна быть от 50 000 до 5 000 000.")
                        return
                    setting_key = "arena_build_cost"
                else:
                    if not 3 <= setting_value <= 10:
                        await m.answer("Делитель дохода должен быть от 3 до 10. Сейчас базовое значение — 5.")
                        return
                    setting_key = "arena_income_divisor"
                config = await session.get(AppSetting, setting_key)
                if config:
                    config.setting_value = str(setting_value)
                else:
                    session.add(AppSetting(setting_key=setting_key, setting_value=str(setting_value)))
                response = "Настройка экономики арены сохранена."
            else:
                try:
                    price = int(value)
                except ValueError:
                    await m.answer("Введите целое число.")
                    return
                stats = arena_stats(await _rows(session, m.from_user.id))
                low, high = ((REGULAR_PRICE_MIN, 15 + stats["core"] * 5) if mode == "ticket_regular"
                             else (VIP_PRICE_MIN, 40 + stats["core"] * 10))
                if not low <= price <= high:
                    await m.answer(f"Цена должна быть от {low} до {high} монет.")
                    return
                if mode == "ticket_regular":
                    arena.regular_ticket_price = price
                elif mode == "ticket_vip":
                    arena.vip_ticket_price = price
                else:
                    await m.answer("Неизвестный режим ввода.")
                    await session.delete(state)
                    await session.commit()
                    return
                response = "Цена билета сохранена."
            await session.delete(state)
            await session.commit()
        await m.answer(f"✅ {response}")
        if mode.startswith("admin_"):
            await m.answer("Настройки применены. Откройте /arena_admin для проверки.")
        else:
            await show(m, m.from_user.id, True)

    @dp.callback_query(F.data == "arena:leaderboard")
    async def arena_leaderboard(c: CallbackQuery):
        async with Session() as session:
            arenas = (await session.scalars(select(Arena).order_by(Arena.created_at.asc()).limit(100))).all()
            ranking = []
            for arena in arenas:
                stats = arena_stats(await _rows(session, arena.owner_id))
                ranking.append((stats["prestige"], stats["capacity"], arena.name))
            ranking.sort(reverse=True)
            lines = ["🏆 <b>РЕЙТИНГ АРЕН</b>"]
            if not ranking:
                lines.append("Пока никто не построил арену.")
            for place, (prestige, capacity, name) in enumerate(ranking[:10], 1):
                lines.append(f"{place}. <b>{html.escape(name)}</b> — престиж {prestige}, мест {capacity:,}".replace(",", " "))
            kb = InlineKeyboardBuilder()
            kb.button(text="⬅️ К арене", callback_data="arena:open")
            await c.message.answer("\n".join(lines), reply_markup=kb.as_markup(), parse_mode="HTML")
        await c.answer()



    @dp.callback_query(F.data == "arena:style")
    async def arena_style(c: CallbackQuery):
        kb = InlineKeyboardBuilder()
        kb.button(text="Овальная форма", callback_data="arena:shape:oval")
        kb.button(text="Прямоугольная форма", callback_data="arena:shape:rect")
        kb.button(text="Классическая форма", callback_data="arena:shape:classic")
        kb.button(text="🔵 Сине-белая", callback_data="arena:color:blue")
        kb.button(text="🔴 Красно-чёрная", callback_data="arena:color:red")
        kb.button(text="🟢 Зелёно-белая", callback_data="arena:color:green")
        kb.button(text="🟡 Чёрно-золотая", callback_data="arena:color:gold")
        kb.button(text="⬅️ К арене", callback_data="arena:open")
        kb.adjust(1)
        await c.message.answer("🎨 <b>ОФОРМЛЕНИЕ АРЕНЫ</b>\nВыберите форму и цветовую схему.", reply_markup=kb.as_markup(), parse_mode="HTML")
        await c.answer()

    @dp.callback_query(F.data.startswith("arena:shape:"))
    async def arena_shape(c: CallbackQuery):
        shape = c.data.split(":")[-1]
        if shape not in ("oval", "rect", "classic"):
            await c.answer("Неизвестная форма.", show_alert=True)
            return
        async with Session() as session:
            arena = await _arena(session, c.from_user.id)
            if not arena:
                await c.answer("Сначала постройте арену.", show_alert=True)
                return
            arena.shape = shape
            await session.commit()
        await c.answer("Форма арены сохранена.")
        await show(c.message, c.from_user.id, True)

    @dp.callback_query(F.data.startswith("arena:color:"))
    async def arena_color(c: CallbackQuery):
        palette = {
            "blue": ("#1565C0", "#FFFFFF"),
            "red": ("#C62828", "#111111"),
            "green": ("#2E7D32", "#FFFFFF"),
            "gold": ("#111111", "#D4AF37"),
        }
        key = c.data.split(":")[-1]
        if key not in palette:
            await c.answer("Неизвестная цветовая схема.", show_alert=True)
            return
        async with Session() as session:
            arena = await _arena(session, c.from_user.id)
            if not arena:
                await c.answer("Сначала постройте арену.", show_alert=True)
                return
            arena.primary_color, arena.secondary_color = palette[key]
            await session.commit()
        await c.answer("Цветовая схема сохранена.")
        await show(c.message, c.from_user.id, True)



    @dp.message(Command("arena_admin"))
    async def arena_admin(m: Message):
        if m.from_user.id not in ADMIN_IDS:
            return
        async with Session() as session:
            count = await session.scalar(select(func.count(Arena.id))) or 0
            total_paid = await session.scalar(select(func.coalesce(func.sum(ArenaMatchIncome.amount), 0))) or 0
            matches_paid = await session.scalar(select(func.count(ArenaMatchIncome.id))) or 0
            build_cost = await _config_int(session, "arena_build_cost", ARENA_BUILD_COST, 50000, 5000000)
            divisor = await _config_int(session, "arena_income_divisor", 5, 3, 10)
            kb = InlineKeyboardBuilder()
            kb.button(text="Изменить цену строительства", callback_data="arena:admin:buildcost")
            kb.button(text="Изменить делитель дохода", callback_data="arena:admin:divisor")
            kb.adjust(1)
            await m.answer(
                "🛠 <b>АДМИН-ПАНЕЛЬ АРЕН</b>\n\n"
                f"Построено арен: <b>{count}</b>\n"
                f"Выплачено дохода: <b>{total_paid:,}</b> 🪙\n"
                f"Матчей с выплатой: <b>{matches_paid}</b>\n"
                f"Цена строительства: <b>{build_cost:,}</b> 🪙\n"
                f"Делитель дохода: <b>{divisor}</b> (5 = доход в пять раз ниже исходной формулы).".replace(",", " "),
                reply_markup=kb.as_markup(), parse_mode="HTML")
    
    @dp.callback_query(F.data.startswith("arena:admin:"))
    async def arena_admin_setting(c: CallbackQuery):
        if c.from_user.id not in ADMIN_IDS:
            await c.answer("Недостаточно прав.", show_alert=True)
            return
        key = c.data.split(":")[-1]
        mode = {"buildcost": "admin_build_cost", "divisor": "admin_income_divisor"}.get(key)
        if not mode:
            await c.answer("Неизвестная настройка.", show_alert=True)
            return
        async with Session() as session:
            state_key = f"arena_input:{c.from_user.id}"
            state = await session.get(AppSetting, state_key)
            if state:
                state.setting_value = mode
            else:
                session.add(AppSetting(setting_key=state_key, setting_value=mode))
            await session.commit()
        prompt = "Введите новую стоимость строительства (50 000–5 000 000)." if key == "buildcost" else "Введите делитель дохода от 3 до 10. Значение 5 сохраняет снижение дохода в пять раз."
        await c.message.answer(prompt)
        await c.answer()

    @dp.message(Command("arena"))
    async def arena_command(m: Message):
        parts = (m.text or "").split(maxsplit=1)
        owner_id = m.from_user.id
        if len(parts) > 1:
            try:
                owner_id = int(parts[1])
            except ValueError:
                await m.answer("Использование: /arena или /arena TELEGRAM_ID")
                return
        await show(m, owner_id, owner_id == m.from_user.id)
