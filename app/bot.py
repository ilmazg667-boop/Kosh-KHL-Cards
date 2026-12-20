import asyncio, csv, os, random, shlex, html, time, hashlib, secrets, json
from types import SimpleNamespace
import aiohttp
from datetime import date, datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand, BufferedInputFile, LabeledPrice
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select, desc, func, or_, delete, text
from sqlalchemy.exc import IntegrityError
from .config import BOT_TOKEN, ADMIN_IDS, BATTLEPASS_PREMIUM_PRICE
from .db import Session, init_db, Base
from .models import (User, Card, OwnedCard, Match, MatchQueue, MarketListing, Auction, AuctionBid, ReferralInvite, ChemistryProgress,
    TradeOffer, Clan, ClanMember, AppSetting, DailyTournament, TournamentEntry, TournamentPrizeConfig, ClanTournamentEntry, WeeklyClanTournament, WeeklyClanTournamentEntry, KhlCup, KhlCupEntry, KhlCupMatch, BattlePassProgress,
    QuestProgress, Season, AuditLog, EconomyLedger, PromoCode, PromoRedemption, SupportMessage, GuessPhotoPlayer, GuessPhotoSession, GuessPhotoGroupSession, EventProgress, AdminQuest, AdminQuestProgress, PackConfig, TelegramStarPayment)
from .seed import seed_cards
from .game import PACKS, POSITIONS, RARITIES, RARITY_RANGES, PVE_REWARDS, LEAGUES, team_power, league_for_rating, adjust_pack_odds, rarity_for_ovr, rarity_pick
from .worker import run_worker, prepare_match, process_match, update_admin_quest_match
from .team_art import render_team_art_image
from io import BytesIO
from .image_fetch import PublicResolver, download_card_image
from .services import (get_or_create_user, lineup, claim_daily, open_pack, equip_card,
    start_pve_match, start_pvp_queue, create_market_listing, buy_market_listing,
    create_trade, resolve_trade, set_trade_card, set_trade_currency, confirm_trade, submit_auction_card, place_bid,
    create_clan, join_clan, ensure_daily_tournament, ensure_daily_tournament_participants, ensure_season, progress_after_match,
    claim_quest, claim_bp_reward, bp_level_from_xp, bp_xp_required, ensure_bp_xp_curve, BP_MAX_XP, import_cards, import_chemistry, audit, now, season_key, save_pack_config,
    create_clan_invite, resolve_clan_invite, leave_clan, set_clan_role, transfer_clan_owner, kick_clan_member, auto_best_lineup)

def keyboard():
    kb=InlineKeyboardBuilder()
    items=[
        ('🏒 Моя команда','team'),('⚔️ Матчи','matches'),
        ('🃏 Карточки','cards'),('📦 Паки','packs'),
        ('🏪 Рынок','market'),('🔨 Аукционы','auctions'),
        ('🏆 Топы','tops'),('🎉 Ивенты','events'),('🎁 Ежедневная награда','daily'),
        ('⚔️ Турнир','tournament'),('🏆 Соревнования','competitions'),('🛡 Кланы','clans'),
        ('🔁 Обмены','trades'),('🎟 Battle Pass','battlepass'),
        ('👤 Профиль','profile'),('🏅 Достижения','achievements'),('🎟 Промокоды','promo'),('💳 Донат','donate'),
        ('💬 Сообщения игрокам','messages'),('✉️ Написать админу','support'),('🐞 Сообщить о баге','bug'),('❔ Помощь','help')
    ]
    for label,key in items: kb.button(text=label,callback_data=f'player:{key}')
    kb.adjust(2,2,2,2,2,2,2,2,2,2,2,1)
    return kb.as_markup()
MOSCOW=ZoneInfo('Europe/Moscow')

async def show_matchmaking_countdown(bot,chat_id,message_id,user_id):
    """Update the countdown every five seconds; leave it untouched after zero."""
    try:
        for remaining in (30,25,20,15,10,5):
            async with Session() as s:
                queue=await s.get(MatchQueue,user_id)
                if not queue:
                    match=await s.scalar(select(Match).where(
                        or_(Match.home_user_id==user_id,Match.away_user_id==user_id),
                        Match.status.in_(['queued','preparing','running'])
                    ).order_by(Match.id.desc()))
                    text=(f'✅ Соперник найден! Матч #{match.id} готовится к началу.' if match
                          else '❌ Поиск соперника отменён.')
                    try: await bot.edit_message_text(text,chat_id=chat_id,message_id=message_id)
                    except Exception: pass
                    return
                if queue.bot_offer_sent:
                    return
            try:
                await bot.edit_message_text(
                    f'🔎 Ищем соперника из вашей лиги…\n⏳ До предложения сыграть с ботом: <b>{remaining}</b> сек.',
                    chat_id=chat_id,message_id=message_id,parse_mode='HTML'
                )
            except Exception:
                pass
            await asyncio.sleep(5)

        # Do not edit the countdown message after the 30-second sequence.
        # The worker sends the bot offer as a separate Telegram message.
    except Exception:
        import logging
        logging.getLogger('kosh.bot').exception('Matchmaking countdown failed for user=%s',user_id)

def format_msk(value, naive_is_utc=True):
    if not value: return '—'
    if value.tzinfo is None:
        value=value.replace(tzinfo=timezone.utc if naive_is_utc else MOSCOW)
    return value.astimezone(MOSCOW).strftime('%d.%m.%Y %H:%M:%S')

def auction_duration(value):
    import re
    raw=str(value or '').strip().lower().replace(' ', '')
    if raw.isdigit():
        minutes=int(raw)*60
    else:
        match=re.fullmatch(r'(?:(\d+)ч)?(?:(\d+)м)?',raw)
        if not match or not any(match.groups()):
            raise ValueError('Укажите срок как 2ч, 90м или 1ч30м.')
        minutes=int(match.group(1) or 0)*60+int(match.group(2) or 0)
    if minutes<1 or minutes>43200:
        raise ValueError('Срок должен быть от 1 минуты до 720 часов.')
    return minutes

def auction_countdown(value):
    if value.tzinfo is None:
        value=value.replace(tzinfo=timezone.utc)
    seconds=max(0,int((value-datetime.now(timezone.utc)).total_seconds()))
    days,seconds=divmod(seconds,86400)
    hours,seconds=divmod(seconds,3600)
    minutes,seconds=divmod(seconds,60)
    parts=[]
    if days: parts.append(f'{days}д')
    if hours or days: parts.append(f'{hours}ч')
    if minutes or hours or days: parts.append(f'{minutes}м')
    parts.append(f'{seconds}с')
    return ' '.join(parts)

def admin(uid): return uid in ADMIN_IDS

async def notify_auction_players(bot, owner_id, auction_id, player_name, ovr, start_price, ends_at):
    """Send new-auction announcements to registered players except the card owner."""
    async with Session() as session:
        player_ids=(await session.scalars(select(User.id).where(User.id != owner_id, User.is_banned.is_(False)))).all()
    message=(f'🔨 <b>НАЧАЛСЯ НОВЫЙ АУКЦИОН!</b>\n'
             f'🃏 {html.escape(player_name)} · {ovr} OVR\n'
             f'🆔 Аукцион: #{auction_id}\n'
             f'💰 Стартовая цена: {start_price:,} 🪙\n'
             f'⏳ Завершение: {format_msk(ends_at)} МСК\n'
             f'Откройте /auctions, чтобы посмотреть лот и сделать ставку.')
    sent=0
    for player_id in player_ids:
        try:
            await bot.send_message(player_id,message,parse_mode='HTML')
            sent+=1
        except Exception:
            pass
        if sent and sent % 25 == 0:
            await asyncio.sleep(1)


_LINEUP_STATS_CACHE = {}
_TEAM_PLACEHOLDER_CACHE = {}
_CARD_PLACEHOLDER_FILE_ID = None
_CARD_PLACEHOLDER_LOADED = False
_BOT_USERNAME_CACHE = None

TELEGRAM_POST_URL='https://t.me/bullet_kings_forms/40'
_TELEGRAM_POST_PHOTO_BYTES=None

async def telegram_post_photo():
    global _TELEGRAM_POST_PHOTO_BYTES
    if _TELEGRAM_POST_PHOTO_BYTES:
        return _TELEGRAM_POST_PHOTO_BYTES
    import aiohttp, re
    page_url='https://t.me/s/bullet_kings_forms/40?single'
    timeout=aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout,headers={'User-Agent':'Mozilla/5.0'}) as session:
        async with session.get(page_url) as response:
            response.raise_for_status()
            page=await response.text()
        marker='data-post="bullet_kings_forms/40"'
        pos=page.find(marker)
        if pos < 0:
            raise RuntimeError('Публикация #40 не найдена в публичной ленте Telegram')
        # Start exactly at post #40: looking backwards can accidentally
        # select a photo from post #39 or the channel header.
        next_marker=page.find('data-post="bullet_kings_forms/41"',pos+len(marker))
        block=page[pos:next_marker if next_marker>0 else pos+30000]
        match=re.search(r"""tgme_widget_message_photo_wrap[^>]*?style="[^"]*?background-image\s*:\s*url\(['"]?(https?://[^'")]+)""",block,re.I)
        if not match:
            match=re.search(r"""<img[^>]+class="[^"]*tgme_widget_message_photo[^"]*"[^>]+src="(https?://[^"]+)""",block,re.I)
        if not match:
            raise RuntimeError('В публикации #40 не найдено фото')
        photo_url=match.group(1).replace('&amp;','&')
        async with session.get(photo_url) as response:
            response.raise_for_status()
            data=await response.read()
    if not data:
        raise RuntimeError('Telegram вернул пустой файл изображения')
    _TELEGRAM_POST_PHOTO_BYTES=data
    return data

async def send_main_menu(m, caption, reply_markup):
    try:
        from aiogram.types import BufferedInputFile
        photo_bytes=await telegram_post_photo()
        await m.answer_photo(photo=BufferedInputFile(photo_bytes,filename='main-menu.jpg'),caption=caption,reply_markup=reply_markup,parse_mode='HTML')
    except Exception as e:
        print(f'Не удалось получить фото главного меню из Telegram: {e}')
        await m.answer(caption,reply_markup=reply_markup,parse_mode='HTML')

async def send_section_photo(m, url, caption, reply_markup=None, parse_mode=None):
    # Use the image explicitly assigned to this section; never reuse the main-menu artwork.
    try:
        from aiogram.types import BufferedInputFile
        if url == TELEGRAM_POST_URL:
            photo=BufferedInputFile(await telegram_post_photo(),filename='section.jpg')
        else:
            photo=url
        if len(str(caption))<=1024:
            await m.answer_photo(photo=photo,caption=caption,reply_markup=reply_markup,parse_mode=parse_mode)
        else:
            await m.answer_photo(photo=photo,caption='🏒 KOSH KHL CARDS')
            await m.answer(caption,reply_markup=reply_markup,parse_mode=parse_mode)
    except Exception as e:
        print(f'Не удалось показать фото раздела: {e}')
        await m.answer(caption,reply_markup=reply_markup,parse_mode=parse_mode)

PHOTO_GOALIE='https://images.pexels.com/photos/6468596/pexels-photo-6468596.jpeg'
PHOTO_GAME='https://images.pexels.com/photos/8974638/pexels-photo-8974638.jpeg'
PHOTO_TRAINING='https://images.pexels.com/photos/6847600/pexels-photo-6847600.jpeg'

RARITY_EMOJI = {
    'Обычный':'⚪', 'Редкий':'🔵', 'Элитный':'🟢', 'Сверхредкий':'🟣',
    'Эпический':'🟠', 'Мифический':'🔴', 'Легендарный':'🟡',
    'Хроматический':'🌈', 'Легенда':'💎', 'Икона':'👑'
}
def rarity_label(value):
    return f"{RARITY_EMOJI.get(value, '🏷️')} {value}"

def pack_keyboard():
    kb=InlineKeyboardBuilder()
    for name,d in PACKS.items(): kb.button(text=f"{name} · {d['price']} {'🪙' if d['currency']=='coins' else '💎'}",callback_data=f'packview:{list(PACKS).index(name)}')
    kb.adjust(1); return kb.as_markup()

def pve_keyboard():
    kb=InlineKeyboardBuilder()
    kb.button(text='🏆 Рейтинговый матч',callback_data='pvp_start')
    kb.button(text='🤝 Матч по ID',callback_data='friendly_id_start')
    kb.adjust(1); return kb.as_markup()

async def active_user(session,tg):
    u,_=await get_or_create_user(session,tg)
    if u.is_banned:
        if u.ban_until is not None:
            until=u.ban_until.replace(tzinfo=timezone.utc) if u.ban_until.tzinfo is None else u.ban_until
            # The worker sends the expiry notice and clears the ban. Do not
            # clear it here, or an interaction could suppress that notice.
            if until <= now():
                return u
        reason=f' Причина: {html.escape(u.ban_reason)}.' if u.ban_reason else ''
        expiry=f' До: {format_msk(u.ban_until)} МСК.' if u.ban_until else ' Бан бессрочный.'
        raise ValueError('Ваш аккаунт заблокирован.'+reason+expiry)
    return u

async def owned_card_text(session,oc):
    c=await session.get(Card,oc.card_id)
    return f'#{oc.id} {c.player_name} · {c.position} · {c.ovr} OVR · {rarity_label(c.rarity)}'

async def answer_card_photo(message, card, caption, reply_markup=None, session=None):
    """Send Telegram file_ids directly; only read placeholder setting once per process."""
    global _CARD_PLACEHOLDER_FILE_ID, _CARD_PLACEHOLDER_LOADED
    image_url=str(card.image_url or '').strip()
    if image_url.startswith(('https://','http://')):
        try:
            await message.answer_photo(photo=image_url,caption=caption,reply_markup=reply_markup,parse_mode='HTML')
            return
        except Exception as e:
            print(f'Не удалось показать изображение карточки {card.id}: {e}')
    elif image_url:
        # Cache the converted Telegram photo file_id in AppSetting. The source
        # upload is a Telegram document, so its original file_id cannot be used
        # with sendPhoto; after the first conversion, future opens are instant.
        telegram_file_id = image_url.split(':', 1)[1] if image_url.startswith('tgfile:') else image_url
        cache_key = 'card_photo_cache:' + hashlib.sha256(telegram_file_id.encode('utf-8')).hexdigest()
        cached_photo_id = None
        cache_setting = await session.get(AppSetting, cache_key) if session is not None else None
        if cache_setting and cache_setting.setting_value:
            cached_photo_id = cache_setting.setting_value
        if cached_photo_id:
            try:
                await message.answer_photo(photo=cached_photo_id,caption=caption,reply_markup=reply_markup,parse_mode='HTML')
                return
            except Exception as cache_error:
                print(f'Кэш фото карточки {card.id} недействителен, пересоздаю: {cache_error}')
                if session is not None:
                    await session.delete(cache_setting)
                    await session.commit()
        try:
            await message.answer_photo(photo=telegram_file_id,caption=caption,reply_markup=reply_markup,parse_mode='HTML')
            return
        except Exception as e:
            print(f'Не удалось отправить Telegram-фото карточки {card.id}: {e}')
            # First-time conversion of a Telegram document into a reusable photo.
            try:
                from aiogram.types import BufferedInputFile
                telegram_file = await message.bot.get_file(telegram_file_id)
                downloaded = await message.bot.download_file(telegram_file.file_path)
                image_bytes = downloaded.read() if hasattr(downloaded, 'read') else downloaded
                sent = await message.answer_photo(
                    photo=BufferedInputFile(image_bytes, filename=f'card-{card.id}.jpg'),
                    caption=caption, reply_markup=reply_markup, parse_mode='HTML'
                )
                sent_photos = getattr(sent, 'photo', None) or []
                if sent_photos and session is not None:
                    setting = AppSetting(setting_key=cache_key, setting_value=sent_photos[-1].file_id)
                    session.add(setting)
                    await session.commit()
                return
            except Exception as download_error:
                print(f'Не удалось скачать и отправить документ карточки {card.id}: {download_error}')
    if not _CARD_PLACEHOLDER_LOADED and session is not None:
        try:
            setting=await session.get(AppSetting,'team_card_placeholder')
            value=str(setting.setting_value or '') if setting else ''
            _CARD_PLACEHOLDER_FILE_ID=value.split(':',1)[1] if value.startswith('tgfile:') else None
            _CARD_PLACEHOLDER_LOADED=True
        except Exception as e:
            print(f'Не удалось прочитать настройку заглушки: {e}')
    if _CARD_PLACEHOLDER_FILE_ID:
        try:
            await message.answer_photo(photo=_CARD_PLACEHOLDER_FILE_ID,caption=caption,reply_markup=reply_markup,parse_mode='HTML')
            return
        except Exception as e:
            print(f'Не удалось отправить заглушку карточки: {e}')
    await message.answer(caption,reply_markup=reply_markup,parse_mode='HTML')

async def send_team_art(target, session, uid, bot=None, replace_message=False, team_name='Моя команда'):
    from aiogram.types import BufferedInputFile
    from .game import chemistry, chemistry_level, chemistry_bonus_percent, record_chemistry_progress
    rows=await lineup(session,uid)
    cards=[card for _,card in rows]
    strength=team_power(cards)
    ch=await chemistry(session,cards)
    await record_chemistry_progress(session,uid,ch)
    await session.commit()
    stats=await lineup_player_stats(session,cards)
    stat_lines=[]
    for _,card in rows:
        st=stats.get(card.player_key,{'games':0,'goals':0,'assists':0})
        stat_lines.append(f"• {html.escape(card.player_name)} — ⭐ {int(card.ovr or 0)} OVR · 🏒 {st['games']} матч. · ⚡ {st['goals']}+{st['assists']}")

    api_bot = bot or getattr(target, 'bot', None)
    placeholder_setting = await session.get(AppSetting, 'team_card_placeholder')
    placeholder_id = str(placeholder_setting.setting_value or '') if placeholder_setting else ''
    # Keep Telegram's file_id for the last rendered lineup in the database.
    # Reopening an unchanged team reuses Telegram's stored photo instead of
    # downloading six card images and rendering/uploading the same PNG again.
    fingerprint_source = repr((
        str(team_name or 'Моя команда'), strength, ch, chemistry_level(ch), chemistry_bonus_percent(ch), placeholder_id,
        tuple((card.id, card.position, card.player_name, card.ovr, str(card.image_url or '')) for _, card in rows),
    ))
    fingerprint = hashlib.sha256(fingerprint_source.encode('utf-8')).hexdigest()
    cache_key = f'team_art_photo:{uid}'
    cache_setting = await session.get(AppSetting, cache_key)
    cached_fingerprint, cached_file_id = ('', '')
    if cache_setting and cache_setting.setting_value:
        cached_fingerprint, _, cached_file_id = cache_setting.setting_value.partition('|')
    use_cached_photo = bool(cached_fingerprint == fingerprint and cached_file_id)
    photo = cached_file_id if use_cached_photo else None

    if not use_cached_photo:
        # Download card art only when this user's lineup image has changed.
        http_cards = [card for _, card in rows if str(card.image_url or '').strip().startswith(('https://', 'http://'))]
        http_images = {}
        if http_cards:
            try:
                timeout = aiohttp.ClientTimeout(total=8, connect=3, sock_read=5)
                connector = aiohttp.TCPConnector(
                    resolver=PublicResolver(), limit=6, limit_per_host=3, ttl_dns_cache=60,
                )
                async with aiohttp.ClientSession(timeout=timeout, connector=connector, trust_env=False) as http:
                    semaphore = asyncio.Semaphore(3)
                    async def download(card):
                        async with semaphore:
                            try:
                                data = await download_card_image(http, card.image_url)
                                return card.id, data
                            except Exception as e:
                                print(f'Не удалось загрузить фото игрока {card.id}: {e}')
                                return card.id, None
                    downloaded = await asyncio.gather(*(download(card) for card in http_cards))
                    http_images = {card_id: data for card_id, data in downloaded if data}
            except Exception as e:
                print(f'Ошибка HTTP-загрузчика фото состава: {e}')

        render_rows = []
        for _, card in rows:
            image_data = http_images.get(card.id)
            image_url = str(card.image_url or '').strip()
            if image_data is None and api_bot is not None and image_url.startswith('tgfile:'):
                try:
                    telegram_file = await api_bot.get_file(image_url.split(':', 1)[1])
                    downloaded = await api_bot.download_file(telegram_file.file_path)
                    image_data = downloaded.read() if hasattr(downloaded, 'read') else downloaded
                except Exception as e:
                    print(f'Не удалось загрузить Telegram-фото игрока {card.id}: {e}')
            render_rows.append((image_data, card))

        placeholder_image_bytes = None
        if api_bot is not None and placeholder_id.startswith('tgfile:'):
            try:
                file_id = placeholder_id.split(':', 1)[1]
                cached_placeholder = _TEAM_PLACEHOLDER_CACHE.get(file_id)
                if cached_placeholder:
                    placeholder_image_bytes = cached_placeholder
                else:
                    telegram_file = await api_bot.get_file(file_id)
                    downloaded = await api_bot.download_file(telegram_file.file_path)
                    placeholder_image_bytes = downloaded.read() if hasattr(downloaded, 'read') else downloaded
                    if placeholder_image_bytes:
                        _TEAM_PLACEHOLDER_CACHE.clear()
                        _TEAM_PLACEHOLDER_CACHE[file_id] = placeholder_image_bytes
            except Exception as e:
                print(f'Не удалось загрузить заглушку состава: {e}')

        image_bytes = render_team_art_image(
            render_rows, strength, ch, team_name, placeholder_image_bytes=placeholder_image_bytes
        )
        photo = BufferedInputFile(image_bytes, filename='kosh-team.png')

    caption = (f'🏒 <b>{html.escape(team_name or "Моя команда")}</b>\n'
               f'🤝 <b>Сыгранность: {ch}/40 · {chemistry_level(ch)}</b>\n'
               f'⚡ Бонус к эффективности в матчах: <b>+{chemistry_bonus_percent(ch)}%</b>\n\n'
               f'📊 <b>Статистика игроков за все завершённые матчи:</b>\n'
               + ('\n'.join(stat_lines) if stat_lines else 'Пока нет игроков в составе.')
               + '\n\nСыгранность учитывает реальные совместные матчи из подтверждённой базы и совпадение клуба.')
    sent_message = None
    if api_bot is not None:
        if getattr(target, 'photo', None):
            try:
                from aiogram.types import InputMediaPhoto
                media = InputMediaPhoto(media=photo, caption=caption, parse_mode='HTML')
                sent_message = await api_bot.edit_message_media(
                    chat_id=uid, message_id=target.message_id, media=media, reply_markup=team_keyboard()
                )
            except Exception as e:
                print(f'Не удалось обновить фото состава на месте, отправляю новое: {e}')
        if sent_message is None:
            sent_message = await api_bot.send_photo(
                uid, photo=photo, caption=caption, reply_markup=team_keyboard(), parse_mode='HTML'
            )
    else:
        sent_message = await target.answer_photo(
            photo=photo, caption=caption, reply_markup=team_keyboard(), parse_mode='HTML'
        )

    # Telegram returns a reusable file_id after the first successful upload.
    # Persist it so the next open/edit can send the already stored image instantly.
    if not use_cached_photo and sent_message is not None:
        try:
            photo_sizes = getattr(sent_message, 'photo', None) or []
            if photo_sizes:
                file_id = photo_sizes[-1].file_id
                setting = await session.get(AppSetting, cache_key)
                value = f'{fingerprint}|{file_id}'
                if setting:
                    setting.setting_value = value
                else:
                    session.add(AppSetting(setting_key=cache_key, setting_value=value))
                await session.commit()
        except Exception as e:
            print(f'Не удалось сохранить Telegram file_id состава: {e}')
    return sent_message

async def lineup_player_stats(session, cards):
    """Career goals, assists and appearances for the players in the current lineup."""
    keys={c.player_key for c in cards if c.player_key}
    stats={key:{'games':0,'goals':0,'assists':0} for key in keys}
    if not keys:
        return stats
    # A full player reset may retain Advent matches for event progress. Those
    # pre-reset matches must not contribute to post-reset career statistics.
    reset_setting=await session.get(AppSetting,'career_stats_reset_at')
    reset_at=None
    if reset_setting and reset_setting.setting_value:
        try:
            reset_at=datetime.fromisoformat(reset_setting.setting_value)
        except (TypeError,ValueError):
            reset_at=None
    cache_key=(tuple(sorted(keys)),reset_setting.setting_value if reset_setting else '')
    cached=_LINEUP_STATS_CACHE.get(cache_key)
    now_mono=time.monotonic()
    if cached and now_mono-cached[0] < 60:
        return {key:value.copy() for key,value in cached[1].items()}
    # Restrict card lookup to the current players' historical card versions and
    # fetch only the match columns needed for the career-stat calculation.
    relevant_cards=(await session.scalars(select(Card).where(Card.player_key.in_(keys)))).all()
    card_by_id={c.id:c for c in relevant_cards}
    match_query=select(Match.home_card_ids,Match.away_card_ids,Match.home_goals,Match.away_goals).where(
        Match.status=='completed'
    )
    if reset_at is not None:
        match_query=match_query.where(Match.finished_at>=reset_at)
    matches=(await session.execute(match_query)).all()
    for home_card_ids,away_card_ids,home_goals,away_goals in matches:
        home_roster=[card_by_id[cid] for cid in (home_card_ids or []) if cid in card_by_id]
        away_roster=[card_by_id[cid] for cid in (away_card_ids or []) if cid in card_by_id]
        home_names={c.player_name:c.player_key for c in home_roster if c.player_key in keys}
        away_names={c.player_name:c.player_key for c in away_roster if c.player_key in keys}
        appeared={key for key in home_names.values()} | {key for key in away_names.values()}
        for key in appeared:
            stats[key]['games']+=1
        for goals, roster_names in ((home_goals or [],home_names),(away_goals or [],away_names)):
            for goal in goals:
                scorer=str(goal.get('scorer') or '').rsplit(' · ',1)[0]
                key=roster_names.get(scorer)
                if key:
                    stats[key]['goals']+=1
                for field in ('assist','assist2'):
                    helper=str(goal.get(field) or '').rsplit(' · ',1)[0]
                    key=roster_names.get(helper)
                    if key:
                        stats[key]['assists']+=1
    _LINEUP_STATS_CACHE[cache_key]=(now_mono,{key:value.copy() for key,value in stats.items()})
    if len(_LINEUP_STATS_CACHE)>256:
        oldest=sorted(_LINEUP_STATS_CACHE.items(),key=lambda item:item[1][0])[:64]
        for old_key,_ in oldest:
            _LINEUP_STATS_CACHE.pop(old_key,None)
    return stats


async def render_team(session,uid):
    rows=await lineup(session,uid); mapping={c.position:(o,c) for o,c in rows}
    lines=['🏒 МОЯ КОМАНДА']
    for pos in POSITIONS:
        item=mapping.get(pos)
        lines.append(f"{pos}: {item[1].player_name} · {item[1].ovr} OVR" if item else f'{pos}: —')
    cards=[c for _,c in rows]
    lines.append(f'\n💪 Сила состава: {team_power(cards)} OVR')
    from .game import chemistry
    ch=await chemistry(session,cards); lines.append(f'🤝 Сыгранность: {ch}/40')
    lines.append('\nДобавить или снять карточку можно кнопками ниже.')
    return '\n'.join(lines)

def team_keyboard():
    kb=InlineKeyboardBuilder()
    # Team name action gets its own full-width row.
    kb.button(text='✏️ ИЗМЕНИТЬ НАЗВАНИЕ КОМАНДЫ',callback_data='teamrename:start')
    kb.button(text='⚡ СДЕЛАТЬ ЛУЧШИЙ СОСТАВ',callback_data='team:auto')
    for pos in POSITIONS:
        # Add/remove actions for each position stay side by side.
        kb.button(text=f'➕ Поставить {pos}',callback_data=f'team:choose:{pos}')
        kb.button(text=f'➖ Убрать {pos}',callback_data=f'team:remove:{pos}')
    kb.button(text='⬅️ Главное меню',callback_data='player:home')
    kb.adjust(1, 1, *([2] * len(POSITIONS)), 1)
    return kb.as_markup()

def collection_keyboard(cards, session):
    return None

async def profile_text(u):
    import html
    player_name=html.escape(str(u.first_name or u.id))
    return (f'👤 Профиль · {player_name}\n'
            f'🆔 ID игрока: <code>{u.id}</code>  ← нажмите и удерживайте, чтобы скопировать\n'
            f'🪙 {u.coins} монет · 💎 {u.gems} алмазов · 💠 {u.kosh_coins} KOSH COINS\n'
            f'🏆 {league_for_rating(u.rating)} · ⭐ {u.rating} рейтинга\n'
            f'📊 Матчи: {u.games} · Победы/поражения: {u.wins}/{u.losses}\n'
            f'📈 Лучший рейтинг сезона: {u.lifetime_rating}')

async def get_match_for_user(session,uid):
    return await session.scalar(select(Match).where(or_(Match.home_user_id==uid,Match.away_user_id==uid),Match.status!='paired').order_by(Match.id.desc()))

_MENU_PHOTO_MESSAGES = {}
_card_upload_states = {}
_CARD_UPLOAD_LEAGUES_CACHE = {'at': 0.0, 'values': []}

async def get_card_upload_leagues(session):
    now = time.monotonic()
    if now - _CARD_UPLOAD_LEAGUES_CACHE['at'] > 60:
        values = (await session.scalars(
            select(Card.league).where(Card.active.is_(True)).distinct().order_by(Card.league)
        )).all()
        _CARD_UPLOAD_LEAGUES_CACHE['values'] = list(values)
        _CARD_UPLOAD_LEAGUES_CACHE['at'] = now
    return list(_CARD_UPLOAD_LEAGUES_CACHE['values'])

async def main():
    if not BOT_TOKEN: raise RuntimeError('Укажите BOT_TOKEN в файле .env')
    await init_db()
    async with Session() as s:
        await seed_cards(s); await ensure_season(s); await ensure_daily_tournament_participants(s); await s.commit()
    bot=Bot(BOT_TOKEN); dp=Dispatcher()

    SUBSCRIPTION_CHANNEL='@kosh_KhL'
    SUBSCRIPTION_URL='https://t.me/kosh_KhL'

    def subscription_keyboard():
        kb=InlineKeyboardBuilder()
        kb.button(text='📢 Подписаться на канал',url=SUBSCRIPTION_URL)
        kb.button(text='🔄 Проверить подписку',callback_data='subcheck:verify')
        kb.adjust(1)
        return kb.as_markup()

    async def has_channel_subscription(user_id):
        member=await bot.get_chat_member(SUBSCRIPTION_CHANNEL,user_id)
        status=getattr(member.status,'value',member.status)
        return status in ('member','administrator','creator') or (status=='restricted' and bool(getattr(member,'is_member',False)))

    async def subscription_guard(handler,event,data):
        user=getattr(event,'from_user',None)
        if not user or admin(user.id):
            return await handler(event,data)
        if isinstance(event,CallbackQuery) and event.data=='subcheck:verify':
            return await handler(event,data)
        try:
            subscribed=await has_channel_subscription(user.id)
        except Exception as exc:
            print(f'Не удалось проверить подписку пользователя {user.id}: {exc}')
            subscribed=False
        if subscribed:
            return await handler(event,data)
        notice=('🔒 <b>Доступ к Kosh KHL Cards закрыт</b>\n\n'
                'Чтобы пользоваться ботом, подпишитесь на наш Telegram-канал '
                '<a href="https://t.me/kosh_KhL">Kosh KHL</a>, затем нажмите «Проверить подписку».')
        if isinstance(event,Message):
            await event.answer(notice,reply_markup=subscription_keyboard(),parse_mode='HTML')
        elif isinstance(event,CallbackQuery):
            await event.answer('Сначала подпишитесь на канал Kosh KHL.',show_alert=True)
            if event.message:
                await event.message.answer(notice,reply_markup=subscription_keyboard(),parse_mode='HTML')
        return None

    dp.message.outer_middleware(subscription_guard)
    dp.callback_query.outer_middleware(subscription_guard)
    await bot.set_my_commands([BotCommand(command='start',description='Открыть главное меню'),BotCommand(command='team',description='Моя команда'),BotCommand(command='cards',description='Моя коллекция'),BotCommand(command='play',description='Играть'),BotCommand(command='market',description='Рынок карточек'),BotCommand(command='auctions',description='Аукционы'),BotCommand(command='daily',description='Ежедневная награда'),BotCommand(command='tournament',description='Ежедневный турнир'),BotCommand(command='clan',description='Кланы'),BotCommand(command='ranked',description='Рейтинговая лига'),BotCommand(command='trades',description='Обмены карточками'),BotCommand(command='promo',description='Активировать промокод'),BotCommand(command='help',description='Помощь')])

    @dp.callback_query(F.data=='subcheck:verify')
    async def verify_channel_subscription(c:CallbackQuery):
        try:
            subscribed=await has_channel_subscription(c.from_user.id)
        except Exception as exc:
            print(f'Не удалось повторно проверить подписку пользователя {c.from_user.id}: {exc}')
            await c.answer('Не удалось проверить подписку. Попробуйте ещё раз позже.',show_alert=True)
            return
        if not subscribed:
            await c.answer('Подписка не найдена. Подпишитесь на канал и повторите проверку.',show_alert=True)
            return
        await c.answer('Подписка подтверждена!')
        await c.message.answer('✅ Подписка подтверждена! Теперь можно пользоваться ботом. Нажмите /start, чтобы открыть главное меню.')

    @dp.message(Command('start'))
    async def start(m:Message):
        await m.answer('Меню обновлено: теперь управление через кнопки ниже.',reply_markup=ReplyKeyboardRemove())
        async with Session() as s:
            u,new=await get_or_create_user(s,m.from_user)
            payload=(m.text or '').partition(' ')[2].strip()
            referral_status=None
            referral_inviter_id=None
            referral_notice=None
            if payload.startswith('ref_'):
                try:
                    inviter_id=int(payload[4:])
                except ValueError:
                    inviter_id=0
                if inviter_id>0:
                    if not new:
                        referral_status='❌ Реферал не засчитан: вы уже играли в Kosh KHL Cards. Реферальная ссылка действует только для новых игроков.'
                    else:
                        inviter=await s.get(User,inviter_id)
                        existing_ref=await s.get(ReferralInvite,m.from_user.id)
                        if not inviter:
                            referral_status='❌ Реферал не засчитан: ссылка недействительна.'
                        elif existing_ref:
                            referral_status='❌ Реферал не засчитан: ваш аккаунт уже привязан к другой реферальной ссылке.'
                        else:
                            s.add(ReferralInvite(invitee_id=m.from_user.id,inviter_id=inviter_id,matches_count=0,reward_claimed=False))
                            referral_inviter_id=inviter_id
                            referral_status='✅ Реферал засчитан! Проведите 5 полностью завершённых матчей, и вы получите 2 случайные карточки OVR 75+. Пригласивший получит свою награду после выполнения вами условия.'
                            referral_notice=(f'🏒 По вашей реферальной ссылке пришёл новый игрок: '
                                f'<b>{html.escape(m.from_user.full_name)}</b> (ID <code>{m.from_user.id}</code>).\n'
                                f'Реферал засчитан. Когда игрок завершит 5 матчей, вы получите 10 000 🪙, 25 💎 и бесплатный пак.')
            await ensure_daily_tournament_participants(s)
            await s.commit()
            if u.is_banned:
                until=u.ban_until.replace(tzinfo=timezone.utc) if u.ban_until and u.ban_until.tzinfo is None else u.ban_until
                if not (until and until <= now()):
                    reason=f'\nПричина: {html.escape(u.ban_reason)}' if u.ban_reason else ''
                    expiry=f'\nДо: {format_msk(u.ban_until)} МСК' if u.ban_until else '\nБлокировка бессрочная'
                    await m.answer('🚫 Ваш аккаунт заблокирован.'+reason+expiry); return
            if referral_status:
                await m.answer(referral_status)
            if referral_notice and referral_inviter_id:
                try:
                    await m.bot.send_message(referral_inviter_id,referral_notice,parse_mode='HTML')
                except Exception:
                    pass
            welcome='Добро пожаловать в Kosh KHL Cards!\nСтартовый набор: 20 💎 · 5000 🪙 · команда из 6 карточек.' if new else 'С возвращением в Kosh KHL Cards!'
            await send_main_menu(m,f'🏒 KOSH KHL CARDS\n\n{welcome}\n\nВыберите раздел в меню.',reply_markup=keyboard())


    support_steps={}
    player_message_steps={}
    donation_amount_steps={}
    donation_promo_steps={}
    donation_pending_orders={}
    team_name_steps=set()
    @dp.callback_query(F.data=='teamrename:start')
    async def team_rename_start(c:CallbackQuery):
        team_name_steps.add(c.from_user.id)
        await c.message.answer('✏️ Отправьте новое название команды (от 2 до 40 символов). Для отмены отправьте /cancelname.')
        await c.answer()

    @dp.message(Command('cancelname'))
    async def team_rename_cancel(m:Message):
        team_name_steps.discard(m.from_user.id)
        await m.answer('Изменение названия отменено.')

    @dp.message(lambda m: m.from_user.id in team_name_steps)
    async def team_rename_save(m:Message):
        # A reply to another message is ordinary chat, not a rename submission.
        if m.reply_to_message:
            await m.answer('Чтобы изменить название команды, отправьте его отдельным сообщением, не ответом на другое сообщение. Для отмены отправьте /cancelname.')
            return
        name=(m.text or '').strip()
        if not 2 <= len(name) <= 40:
            await m.answer('Название должно содержать от 2 до 40 символов. Отправьте другое название или /cancelname.')
            return
        if name.startswith('/'):
            await m.answer('Название не должно начинаться с команды. Отправьте название или /cancelname.')
            return
        async with Session() as s:
            try:
                u=await active_user(s,m.from_user)
                u.team_name=name
                await s.commit()
                team_name_steps.discard(m.from_user.id)
                await m.answer(f'✅ Название команды изменено на «{html.escape(name)}».')
                await send_team_art(m,s,m.from_user.id,team_name=name)
            except ValueError as e:
                team_name_steps.discard(m.from_user.id)
                await m.answer(str(e))

    async def player_messages_start(m):
        if getattr(getattr(m,'chat',None),'type','private')!='private':
            await m.answer('💬 Личные сообщения игрокам отправляются через личный чат с ботом.')
            return
        player_message_steps[m.from_user.id]={'step':'target'}
        await m.answer('💬 <b>СООБЩЕНИЕ ИГРОКУ</b>\n\nВведите Telegram ID игрока, которому хотите написать. Его можно посмотреть в профиле.\n\nДля отмены: /cancelchat',parse_mode='HTML')

    @dp.message(Command('message'))
    async def player_messages_command(m:Message):
        await player_messages_start(m)

    @dp.message(Command('cancelchat'))
    async def player_messages_cancel(m:Message):
        player_message_steps.pop(m.from_user.id,None)
        await m.answer('Отправка сообщения игроку отменена.')

    @dp.callback_query(F.data.startswith('playermsg:reply:'))
    async def player_message_reply(c:CallbackQuery):
        try:
            target_id=int(c.data.rsplit(':',1)[1])
        except (ValueError,IndexError):
            await c.answer('Не удалось определить отправителя.',show_alert=True)
            return
        if target_id==c.from_user.id:
            await c.answer('Нельзя написать самому себе.',show_alert=True)
            return
        async with Session() as s:
            target=await s.get(User,target_id)
            sender=await s.get(User,c.from_user.id)
            if not target or target.is_banned or not sender or sender.is_banned:
                await c.answer('Игрок недоступен.',show_alert=True)
                return
        player_message_steps[c.from_user.id]={'step':'body','target_id':target_id}
        await c.answer()
        await c.message.answer(f'✉️ Напишите ответ игроку с ID <code>{target_id}</code>. Для отмены: /cancelchat',parse_mode='HTML')

    @dp.message(lambda m: m.from_user and m.chat.type=='private' and m.from_user.id in player_message_steps and bool(m.text))
    async def player_message_input(m:Message):
        state=player_message_steps.get(m.from_user.id)
        if not state:
            return
        value=(m.text or '').strip()
        if value.startswith('/cancelchat'):
            player_message_steps.pop(m.from_user.id,None)
            await m.answer('Отправка сообщения отменена.')
            return
        if state.get('step')=='target':
            if not value.isdigit():
                await m.answer('Введите числовой Telegram ID игрока или /cancelchat.')
                return
            target_id=int(value)
            if target_id==m.from_user.id:
                await m.answer('Нельзя отправить сообщение самому себе. Введите другой ID или /cancelchat.')
                return
            async with Session() as s:
                target=await s.get(User,target_id)
                sender=await s.get(User,m.from_user.id)
                if not sender or sender.is_banned:
                    player_message_steps.pop(m.from_user.id,None)
                    await m.answer('Ваш аккаунт недоступен для отправки сообщений.')
                    return
                if not target or target.is_banned:
                    await m.answer('Игрок с таким ID не найден или недоступен. Проверьте ID и попробуйте ещё раз.')
                    return
            state.update({'step':'body','target_id':target_id})
            await m.answer(f'✅ Игрок найден. Теперь напишите сообщение для ID <code>{target_id}</code> одним сообщением (до 1000 символов). Для отмены: /cancelchat',parse_mode='HTML')
            return
        if state.get('step')!='body':
            player_message_steps.pop(m.from_user.id,None)
            return
        if not value or value.startswith('/'):
            await m.answer('Отправьте текст сообщения (не команду) или /cancelchat.')
            return
        if len(value)>1000:
            await m.answer('Сообщение слишком длинное. Максимум — 1000 символов. Сократите текст или отправьте /cancelchat.')
            return
        target_id=int(state['target_id'])
        async with Session() as s:
            sender=await s.get(User,m.from_user.id)
            target=await s.get(User,target_id)
            if not sender or sender.is_banned or not target or target.is_banned:
                player_message_steps.pop(m.from_user.id,None)
                await m.answer('Отправитель или получатель недоступен. Начните заново командой /message.')
                return
            sender_name=html.escape(sender.team_name or sender.first_name or str(sender.id))
        kb=InlineKeyboardBuilder()
        kb.button(text='↩️ Ответить',callback_data=f'playermsg:reply:{m.from_user.id}')
        kb.adjust(1)
        try:
            await m.bot.send_message(
                target_id,
                f'💬 <b>НОВОЕ СООБЩЕНИЕ ОТ ИГРОКА</b>\n'
                f'👤 {sender_name}\n🆔 ID отправителя: <code>{m.from_user.id}</code>\n\n'
                f'{html.escape(value)}',
                parse_mode='HTML',reply_markup=kb.as_markup()
            )
        except Exception as e:
            print(f'Не удалось доставить сообщение игроку {target_id}: {type(e).__name__}: {e}')
            await m.answer('❌ Не удалось доставить сообщение. Возможно, получатель не запускал бота или заблокировал его. Проверьте ID.')
            return
        player_message_steps.pop(m.from_user.id,None)
        await m.answer('✅ Сообщение доставлено игроку. Он сможет ответить вам кнопкой «Ответить».')

    @dp.message(F.text=='✉️ Написать админу')
    async def support_start(m:Message):
        kb=InlineKeyboardBuilder()
        for label,key in [('💡 Предложение','suggestion'),('⚠️ Жалоба','complaint'),('💬 Обращение','request')]:
            kb.button(text=label,callback_data=f'support_type:{key}')
        kb.adjust(1)
        await m.answer('Выберите тип сообщения:',reply_markup=kb.as_markup())

    async def bug_report_start(m:Message):
        support_steps[m.from_user.id]={'category':'bug','step':'body'}
        await m.answer('🐞 Опишите найденную ошибку одним сообщением. По возможности укажите, что вы делали и что ожидали увидеть. Не отправляйте пароли или коды. Для отмены отправьте /cancelmessage.')

    @dp.callback_query(F.data.startswith('support_type:'))
    async def support_choose_type(c:CallbackQuery):
        category=c.data.split(':',1)[1]
        if category not in ('suggestion','complaint','request'):
            await c.answer('Неизвестный тип.',show_alert=True); return
        support_steps[c.from_user.id]={'category':category,'step':'body'}
        await c.message.answer('Напишите сообщение администратору одним сообщением. Для отмены отправьте /cancelmessage.')
        await c.answer()

    @dp.message(Command('cancelmessage'))
    async def support_cancel(m:Message):
        support_steps.pop(m.from_user.id,None)
        await m.answer('Отправка сообщения отменена.')

    @dp.message(lambda m: m.from_user.id in support_steps and support_steps[m.from_user.id].get('step')=='body')
    async def support_body(m:Message):
        body=(m.text or '').strip()
        if not body or len(body)>3000:
            await m.answer('Сообщение должно содержать текст и быть не длиннее 3000 символов.'); return
        support_steps[m.from_user.id]={'category':support_steps[m.from_user.id]['category'],'body':body,'step':'privacy'}
        kb=InlineKeyboardBuilder()
        kb.button(text='🙈 Анонимно',callback_data='support_privacy:1')
        kb.button(text='👤 С именем',callback_data='support_privacy:0')
        kb.button(text='❌ Отмена',callback_data='support_abort')
        kb.adjust(1)
        await m.answer('Как отправить сообщение администратору?',reply_markup=kb.as_markup())

    @dp.callback_query(F.data=='support_abort')
    async def support_abort(c:CallbackQuery):
        support_steps.pop(c.from_user.id,None)
        await c.message.answer('Отправка отменена.')
        await c.answer()

    @dp.callback_query(F.data.startswith('support_privacy:'))
    async def support_submit(c:CallbackQuery):
        state=support_steps.get(c.from_user.id)
        if not state or state.get('step')!='privacy':
            await c.answer('Начните отправку заново.',show_alert=True); return
        anonymous=c.data.endswith(':1')
        labels={'suggestion':'Предложение','complaint':'Жалоба','request':'Обращение','bug':'Ошибка / баг'}
        async with Session() as s:
            item=SupportMessage(user_id=c.from_user.id,category=state['category'],body=state['body'],anonymous=anonymous)
            s.add(item); await s.commit(); await s.refresh(item)
        support_steps.pop(c.from_user.id,None)
        sender='Анонимный игрок' if anonymous else f'{c.from_user.full_name} · ID {c.from_user.id}'
        notice=f'📩 Новое сообщение #{item.id}\nТип: {labels[state["category"]]}\nОт: {sender}\n\n{state["body"]}'
        delivered=0
        for admin_id in ADMIN_IDS:
            kb=InlineKeyboardBuilder()
            kb.button(text='📨 Открыть и ответить',callback_data=f'adm:message:{item.id}')
            if not anonymous:
                kb.button(text='👤 Открыть профиль игрока',url=f'tg://user?id={c.from_user.id}')
            try:
                await c.bot.send_message(admin_id,notice,reply_markup=kb.as_markup())
                delivered+=1
            except Exception:
                pass
        if delivered:
            await c.message.answer(f'✅ Сообщение сохранено и отправлено администрации. Уведомлений доставлено: {delivered}. Спасибо!')
            await c.answer('Отправлено!')
        else:
            await c.message.answer('⚠️ Сообщение сохранено, но уведомление администрации не доставлено. Администраторы смогут найти его в /admin → Сообщения.')
            await c.answer('Сохранено без уведомления.',show_alert=True)

    @dp.message(Command('id'))
    async def show_player_id(m:Message):
        await m.answer(f'🆔 Ваш Telegram ID: {m.from_user.id}')

    @dp.message(Command('help'))
    @dp.message(F.text=='❔ Помощь')
    async def help_cmd(m):
        await m.answer('Команды игрока:\n/equip ID POS — поставить карточку в состав\n/pve — матчи против AI\n/pvp — обычный PvP поиск\n/ranked — рейтинговый поиск\n/challenge ID [ставка] — вызов игрока\n/cancelchallenge — отменить исходящий вызов\n/sell ID PRICE — выставить на рынок\n/buy ID — купить лот\n/trades — обмены карточками через кнопки\n/auction_submit ID — передать карточку администрации\n/bid AUCTION_ID AMOUNT — ставка\n/tournament — ежедневный турнир\n/clan create НАЗВАНИЕ | /clan join ID | /clan invite USER_ID | /clan role USER_ID admin|member | /clan transfer USER_ID | /clan kick USER_ID | /clan leave | /clanbattle — недельная клановая битва\n/bp — Battle Pass с 10 страницами уровней\n/match — статус и текущая трансляция\n/leaderboard — рейтинг игроков\n/promo КОД — активировать промокод.')

    def donation_main_keyboard():
        kb=InlineKeyboardBuilder()
        kb.button(text='💎 Пополнить баланс',callback_data='donate:replenish')
        kb.button(text='🔥 Специальные предложения',callback_data='donate:offers')
        kb.button(text='📜 Как работает донат',callback_data='donate:info')
        kb.button(text='⬅️ Главное меню',callback_data='player:home')
        kb.adjust(1)
        return kb.as_markup()

    def donation_replenish_keyboard():
        kb=InlineKeyboardBuilder()
        kb.button(text='💠 KOSH COINS',callback_data='donate:currency:kosh')
        kb.button(text='💎 Алмазы',callback_data='donate:currency:gems')
        kb.button(text='🪙 Монеты',callback_data='donate:currency:coins')
        kb.button(text='⬅️ Назад',callback_data='donate:main')
        kb.adjust(1)
        return kb.as_markup()

    @dp.message(Command('donate'))
    async def donation_command(m:Message):
        await m.answer(
            '💳 <b>ДОНАТ-ЦЕНТР KOSH</b>\nВыберите, что хотите сделать: пополнить одну из валют или посмотреть специальные наборы.',
            reply_markup=donation_main_keyboard(),parse_mode='HTML')

    @dp.callback_query(F.data == 'donate:main')
    async def donation_main(c):
        # This handler is also called by the main player-menu dispatcher,
        # which supplies a lightweight message proxy rather than CallbackQuery.
        target=c.message if hasattr(c,'message') else c
        await target.answer(
            '💳 <b>ДОНАТ-ЦЕНТР KOSH</b>\nВыберите, что хотите сделать: пополнить одну из валют или посмотреть специальные наборы.',
            reply_markup=donation_main_keyboard(),parse_mode='HTML')
        if hasattr(c,'answer') and hasattr(c,'message'):
            await c.answer()

    @dp.callback_query(F.data == 'donate:replenish')
    async def donation_replenish(c:CallbackQuery):
        await c.message.answer(
            '💎 <b>ПОПОЛНЕНИЕ БАЛАНСА</b>\nВыберите валюту для пополнения. Обычные монеты, алмазы и премиальная валюта KOSH COINS отображаются отдельно.',
            reply_markup=donation_replenish_keyboard(),parse_mode='HTML')
        await c.answer()

    DONATION_LABELS={'kosh':'KOSH COINS','gems':'Алмазы','coins':'Игровые монеты'}
    DONATION_LIMITS={'kosh':100000,'gems':1000000,'coins':100000000}

    def donation_price_kopecks(kind, amount):
        if kind=='kosh':
            return amount*100
        if kind=='gems':
            return amount*25
        if kind=='coins':
            # 0.50 RUB per 1,000 coins; round up to the nearest kopeck.
            return (amount*50+999)//1000
        raise ValueError('Неизвестная валюта.')

    def format_rubles(kopecks):
        return f'{kopecks//100:,}'.replace(',',' ') + f',{kopecks%100:02d} ₽'

    @dp.callback_query(F.data.startswith('donate:currency:'))
    async def donation_currency(c:CallbackQuery):
        kind=c.data.rsplit(':',1)[1]
        if kind not in DONATION_LABELS:
            await c.answer('Неизвестная валюта.',show_alert=True); return
        donation_amount_steps[c.from_user.id]=kind
        donation_pending_orders.pop(c.from_user.id,None)
        kb=InlineKeyboardBuilder()
        kb.button(text='❌ Отмена',callback_data='donate:amount:cancel')
        await c.message.answer(
            f'🏦 <b>ПОПОЛНЕНИЕ ЧЕРЕЗ СБП</b>\n'
            f'Вы выбрали: <b>{DONATION_LABELS[kind]}</b>.\n'
            f'Напишите одним сообщением, сколько хотите получить. Можно ввести любое целое число от 1 до {DONATION_LIMITS[kind]:,}.\n\n'
            f'<i>Тариф: 1 KOSH COIN — 1 ₽; 1 алмаз — 0,25 ₽; 1 000 игровых монет — 0,50 ₽.</i>'.replace(',',' '),
            reply_markup=kb.as_markup(),parse_mode='HTML')
        await c.answer()

    @dp.callback_query(F.data=='donate:amount:cancel')
    async def donation_amount_cancel(c:CallbackQuery):
        donation_amount_steps.pop(c.from_user.id,None)
        donation_promo_steps.pop(c.from_user.id,None)
        donation_pending_orders.pop(c.from_user.id,None)
        await c.message.answer('Ввод количества отменён.',reply_markup=donation_replenish_keyboard())
        await c.answer()

    @dp.message(lambda m: m.from_user.id in donation_amount_steps)
    async def donation_amount_input(m:Message):
        kind=donation_amount_steps.get(m.from_user.id)
        raw=(m.text or '').strip().replace(' ','').replace('\u00a0','')
        if not raw.isdigit():
            await m.answer('Введите только целое положительное число. Например: 250. Для отмены нажмите кнопку отмены.')
            return
        amount=int(raw)
        if amount<1 or amount>DONATION_LIMITS[kind]:
            await m.answer(f'Количество должно быть от 1 до {DONATION_LIMITS[kind]:,}.'.replace(',',' '))
            return
        price=donation_price_kopecks(kind,amount)
        amount_display=f'{amount:,}'.replace(',',' ')
        donation_amount_steps.pop(m.from_user.id,None)
        donation_pending_orders[m.from_user.id]={'kind':kind,'amount':amount,'price_kopecks':price,'promo_code':''}
        donation_promo_steps[m.from_user.id]=True
        kb=InlineKeyboardBuilder()
        kb.button(text='⏭ Без промокода',callback_data='donate:promo:skip')
        kb.button(text='❌ Отмена',callback_data='donate:amount:cancel')
        kb.adjust(1)
        await m.answer('🎟 Если у вас есть промокод, отправьте его сейчас одним сообщением. Если промокода нет — нажмите «Без промокода».',reply_markup=kb.as_markup())

    @dp.callback_query(F.data=='donate:promo:skip')
    async def donation_promo_skip(c:CallbackQuery):
        if not donation_promo_steps.pop(c.from_user.id,None):
            await c.answer('Шаг оформления не найден.',show_alert=True); return
        await send_donation_order_preview(c.message,c.from_user.id)
        await c.answer()

    async def send_donation_order_preview(message,user_id):
        pending=donation_pending_orders.get(user_id)
        if not pending:
            await message.answer('Заказ не найден. Начните оформление заново.'); return
        kind=pending['kind']; amount=pending['amount']; price=pending['price_kopecks']
        promo_code=pending.get('promo_code','')
        promo_line=''
        if promo_code:
            async with Session() as s:
                promo=await s.scalar(select(PromoCode).where(PromoCode.code==promo_code))
                if promo and promo.active and (not promo.max_uses or promo.uses_count<promo.max_uses):
                    promo_line=(f'\n🎁 Промокод: <b>{html.escape(promo.code)}</b>'
                        f'\nБонусы после оплаты: {promo.reward_kosh_coins} KOSH COINS · {promo.reward_coins} 🪙 · {promo.reward_gems} 💎 · {promo.reward_xp} XP'
                        + (f' · +{promo.topup_bonus_percent}% к пополнению ({(amount*promo.topup_bonus_percent)//100} {DONATION_LABELS[kind]})' if promo.topup_bonus_percent else '')
                        + (' · Premium' if promo.reward_premium else '')
                        + (f' · карточек: {len(promo.reward_card_ids or [])}' if promo.reward_card_ids else ''))
                else:
                    pending['promo_code']=''
                    promo_line='\nПромокод недействителен или лимит активаций исчерпан — он удалён из заказа.'
        amount_display=f'{amount:,}'.replace(',',' ')
        kb=InlineKeyboardBuilder()
        kb.button(text='✅ Подтвердить заявку',callback_data='donate:sbp:confirm')
        kb.button(text='✏️ Изменить количество',callback_data=f'donate:currency:{kind}')
        kb.button(text='❌ Отмена',callback_data='donate:amount:cancel')
        kb.adjust(1)
        await message.answer(
            f'🧾 <b>ПРОВЕРЬТЕ ЗАКАЗ</b>\n'
            f'Валюта: <b>{DONATION_LABELS[kind]}</b>\n'
            f'Количество: <b>{amount_display}</b>\n'
            f'К оплате через СБП: <b>{format_rubles(price)}</b>'
            f'{promo_line}\n\nПодтвердить отправку заявки главному администратору?',
            reply_markup=kb.as_markup(),parse_mode='HTML')

    @dp.message(lambda m: m.from_user.id in donation_promo_steps)
    async def donation_promo_input(m:Message):
        code=(m.text or '').strip().upper()
        if not code or len(code)>40:
            await m.answer('Введите корректный промокод (до 40 символов) или нажмите «Без промокода».'); return
        async with Session() as s:
            promo=await s.scalar(select(PromoCode).where(PromoCode.code==code))
            if not promo or not promo.active or (promo.max_uses and promo.uses_count>=promo.max_uses):
                await m.answer('❌ Промокод не найден, отключён или лимит активаций исчерпан. Попробуйте другой или нажмите «Без промокода».'); return
            used=await s.scalar(select(PromoRedemption.id).where(PromoRedemption.promo_code==code,PromoRedemption.user_id==m.from_user.id))
            if used:
                await m.answer('Вы уже использовали этот промокод. Введите другой или нажмите «Без промокода».'); return
        pending=donation_pending_orders.get(m.from_user.id)
        if not pending:
            donation_promo_steps.pop(m.from_user.id,None)
            await m.answer('Заказ устарел. Начните оформление заново.'); return
        pending['promo_code']=code
        donation_promo_steps.pop(m.from_user.id,None)
        await send_donation_order_preview(m,m.from_user.id)

    @dp.callback_query(F.data=='donate:sbp:confirm')
    async def confirm_sbp_donation_order(c:CallbackQuery):
        pending=donation_pending_orders.pop(c.from_user.id,None)
        if not pending:
            await c.answer('Заказ не найден. Начните оформление заново.',show_alert=True); return
        kind=pending['kind']; amount=pending['amount']; price=pending['price_kopecks']
        promo_code=pending.get('promo_code','')
        amount_display=f'{amount:,}'.replace(',',' ')
        user_label=html.escape(c.from_user.full_name or 'Без имени')
        username=(f'@{c.from_user.username}' if c.from_user.username else 'не указан')
        promo_info=None
        async with Session() as s:
            user=await s.get(User,c.from_user.id)
            nickname=(user.team_name if user and user.team_name and user.team_name!='Моя команда'
                      else (user.first_name if user and user.first_name else c.from_user.first_name or 'Не указан'))
            nickname=html.escape(nickname)
            promo=None
            if promo_code:
                promo=await s.scalar(select(PromoCode).where(PromoCode.code==promo_code).with_for_update())
                used=await s.scalar(select(PromoRedemption.id).where(PromoRedemption.promo_code==promo_code,PromoRedemption.user_id==c.from_user.id))
                if not promo or not promo.active or (promo.max_uses and promo.uses_count>=promo.max_uses) or used:
                    await c.answer('Промокод уже недоступен. Вернитесь и оформите заказ без него.',show_alert=True); return
                promo.uses_count+=1
                if promo.max_uses and promo.uses_count>=promo.max_uses:
                    promo.active=False; promo.closed_at=now()
                bonus_amount=(amount*promo.topup_bonus_percent)//100
                promo_info={'coins':promo.reward_coins,'gems':promo.reward_gems,'kosh':promo.reward_kosh_coins,'xp':promo.reward_xp,
                    'premium':promo.reward_premium,'cards':len(promo.reward_card_ids or []),
                    'percent':promo.topup_bonus_percent,'topup_bonus':bonus_amount,'kind':kind}
                s.add(PromoRedemption(promo_code=promo_code,user_id=c.from_user.id,coins_awarded=promo.reward_coins,
                    gems_awarded=promo.reward_gems,kosh_coins_awarded=promo.reward_kosh_coins,xp_awarded=promo.reward_xp,
                    premium_awarded=promo.reward_premium,topup_bonus_percent=promo.topup_bonus_percent,
                    topup_bonus_amount=bonus_amount,topup_bonus_currency=kind))
            bonus=(f'\nПромокод: {promo_code}\nБонус к выдаче после оплаты: {promo.reward_kosh_coins} KOSH COINS, {promo.reward_coins} игровых монет, {promo.reward_gems} алмазов, {promo.reward_xp} XP, +{promo.topup_bonus_percent}% ({(amount*promo.topup_bonus_percent)//100} {DONATION_LABELS[kind]}), Premium: {"да" if promo.reward_premium else "нет"}, карточек: {len(promo.reward_card_ids or [])}' if promo else '')
            body=(f'Валюта: {DONATION_LABELS[kind]}\nКоличество: {amount}\nСумма: {format_rubles(price)}\nОплата: СБП{bonus}\n'
                  f'Ник: {nickname}\nUsername: {username}\nTelegram ID: {c.from_user.id}')
            order=SupportMessage(user_id=c.from_user.id,category='donation_order',body=body,anonymous=False)
            s.add(order)
            await s.commit()
            await s.refresh(order)
        admin_text=(
            f'🧾 <b>НОВАЯ ЗАЯВКА НА ДОНАТ #{order.id}</b>\n'
            f'💳 Способ оплаты: <b>СБП</b>\n'
            f'📦 Что нужно: <b>{DONATION_LABELS[kind]}</b>\n'
            f'🔢 Количество: <b>{amount_display}</b>\n'
            f'💰 Сумма к оплате: <b>{format_rubles(price)}</b>\n'
            f'👤 Ник: <b>{nickname}</b>\n'
            f'🔗 Username: {html.escape(username)}\n'
            f'🆔 Telegram ID: <code>{c.from_user.id}</code>\n'
            f'Имя профиля Telegram: {user_label}\n'
            +(f'🎟 Промокод: <b>{html.escape(promo_code)}</b>\n🎁 Бонусы после оплаты: {promo_info["kosh"]} KOSH COINS · {promo_info["coins"]} 🪙 · {promo_info["gems"]} 💎 · {promo_info["xp"]} XP · карточек: {promo_info["cards"]}\n📈 Бонус к пополнению: +{promo_info["percent"]}% = {promo_info["topup_bonus"]} {DONATION_LABELS[kind]}\n' if promo_info else '')
        )
        admin_kb=InlineKeyboardBuilder()
        admin_kb.button(text='💸 Оплата получена — выдать',callback_data=f'donate:issue:{order.id}')
        admin_kb.button(text='👤 Открыть профиль игрока',url=f'tg://user?id={c.from_user.id}')
        admin_kb.adjust(1)
        delivered=False
        try:
            await c.bot.send_message(1205576607,admin_text,parse_mode='HTML',reply_markup=admin_kb.as_markup())
            delivered=True
        except Exception:
            import logging
            logging.getLogger('kosh.bot').exception('Failed to notify superadmin about donation order %s',order.id)
        if delivered:
            await c.message.answer(
                f'✅ <b>Заявка #{order.id} отправлена!</b>\n'
                f'Вы заказали: {amount_display} {DONATION_LABELS[kind]}.\n'
                f'Сумма к оплате: <b>{format_rubles(price)}</b>.\n'
                f'Главный администратор получил заявку и свяжется с вами для оплаты через СБП.'+(f'\nПромокод {html.escape(promo_code)} учтён. Бонус будет выдан после оплаты.' if promo else ''),
                parse_mode='HTML',reply_markup=donation_replenish_keyboard())
            await c.answer('Заявка отправлена!')
        else:
            await c.message.answer(
                f'⚠️ Заявка #{order.id} сохранена на сумму {format_rubles(price)}, но уведомление администратору не доставлено. Напишите в поддержку и укажите номер заявки.',
                reply_markup=donation_replenish_keyboard())
            await c.answer('Заявка сохранена без уведомления.',show_alert=True)

    @dp.callback_query(F.data.startswith('donate:issue:'))
    async def issue_donation_order(c:CallbackQuery):
        if not admin(c.from_user.id):
            await c.answer('Нет доступа.',show_alert=True)
            return
        try:
            order_id=int(c.data.rsplit(':',1)[1])
        except (ValueError,IndexError):
            await c.answer('Некорректный номер заявки.',show_alert=True)
            return

        awarded=[]
        target_user_id=0
        async with Session() as s:
            order=await s.scalar(select(SupportMessage).where(
                SupportMessage.id==order_id,
                SupportMessage.category=='donation_order'
            ).with_for_update())
            if not order:
                await c.answer('Заявка не найдена.',show_alert=True)
                return
            if order.status=='answered':
                await c.answer('Эта заявка уже выдана.',show_alert=True)
                return

            values={}
            for line in (order.body or '').splitlines():
                key,sep,value=line.partition(':')
                if sep:
                    values[key.strip().lower()]=value.strip()
            kind_label=values.get('валюта','')
            kind=next((k for k,v in DONATION_LABELS.items() if v==kind_label),None)
            try:
                amount=int(values.get('количество','').replace(' ','').replace(',',''))
            except ValueError:
                amount=0
            if kind not in DONATION_LABELS or amount<1:
                await c.answer('Не удалось разобрать валюту или количество в заявке.',show_alert=True)
                return

            user=await s.scalar(select(User).where(User.id==order.user_id).with_for_update())
            if not user:
                await c.answer('Игрок не найден в базе.',show_alert=True)
                return
            target_user_id=user.id
            if kind=='kosh':
                user.kosh_coins+=amount
                awarded.append(f'{amount:,} KOSH COINS'.replace(',',' '))
            elif kind=='gems':
                user.gems+=amount
                awarded.append(f'{amount:,} алмазов'.replace(',',' '))
            else:
                user.coins+=amount
                awarded.append(f'{amount:,} игровых монет'.replace(',',' '))

            promo_code=values.get('промокод','')
            if promo_code:
                redemption=await s.scalar(select(PromoRedemption).where(
                    PromoRedemption.promo_code==promo_code,
                    PromoRedemption.user_id==user.id
                ).with_for_update())
                if redemption:
                    if redemption.topup_bonus_amount:
                        if redemption.topup_bonus_currency==kind:
                            bonus=redemption.topup_bonus_amount
                            if kind=='kosh': user.kosh_coins+=bonus
                            elif kind=='gems': user.gems+=bonus
                            else: user.coins+=bonus
                            awarded.append(f'+{bonus:,} бонусных {DONATION_LABELS[kind]}'.replace(',',' '))
                    user.coins+=redemption.coins_awarded
                    user.gems+=redemption.gems_awarded
                    user.kosh_coins+=redemption.kosh_coins_awarded
                    if redemption.coins_awarded: awarded.append(f'{redemption.coins_awarded} бонусных монет')
                    if redemption.gems_awarded: awarded.append(f'{redemption.gems_awarded} бонусных алмазов')
                    if redemption.kosh_coins_awarded: awarded.append(f'{redemption.kosh_coins_awarded} бонусных KOSH COINS')
                    promo=await s.get(PromoCode,promo_code)
                    if promo:
                        card_names=[]
                        for card_id in (promo.reward_card_ids or []):
                            card=await s.get(Card,card_id)
                            if card:
                                s.add(OwnedCard(user_id=user.id,card_id=card.id,slot=''))
                                card_names.append(f'{card.player_name} · {card.ovr} OVR')
                        if card_names:
                            awarded.append('карточки: '+', '.join(card_names))
                    if redemption.xp_awarded or redemption.premium_awarded:
                        bp=await s.scalar(select(BattlePassProgress).where(
                            BattlePassProgress.user_id==user.id,
                            BattlePassProgress.season==season_key()
                        ).with_for_update())
                        if not bp:
                            bp=BattlePassProgress(user_id=user.id,season=season_key(),xp=0,premium=False,
                                claimed_free=[],claimed_premium=[],xp_curve=True)
                            s.add(bp)
                        ensure_bp_xp_curve(bp)
                        bp.xp=min(BP_MAX_XP,bp.xp+redemption.xp_awarded)
                        if redemption.premium_awarded:
                            bp.premium=True
                        if redemption.xp_awarded: awarded.append(f'{redemption.xp_awarded} XP')
                        if redemption.premium_awarded: awarded.append('Premium Battle Pass')

            order.status='answered'
            order.admin_reply='Выдано администратором '+str(c.from_user.id)
            await s.commit()

        delivery_text='🎉 Оплата подтверждена! Вам выдано: '+', '.join(awarded)+'.'
        try:
            await c.bot.send_message(target_user_id,delivery_text)
            await c.answer('Награда автоматически выдана игроку!')
        except Exception:
            await c.answer('Награда начислена, но уведомление игроку не доставлено.',show_alert=True)
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await c.message.answer(
            f'✅ Заявка #{order_id} обработана. Игроку начислено: '+', '.join(awarded)+'.',
            parse_mode='HTML'
        )

    @dp.callback_query(F.data.startswith('donate:payment:'))
    async def donation_payment_info(c:CallbackQuery):
        await c.answer('Покупка за Stars отключена.',show_alert=True)

    # Персональный магазин скидок: два периода в сутки, три предложения на период.
    # Список и уже показанные за день предложения хранятся отдельно для каждого игрока.
    def discount_offer_catalog():
        offers = [
            {'key':'coin_s','kind':'regular','title':'🪙 Маленький монетный набор','size':'Маленький','old':24,'price':15,'coins':15000,'gems':0,'packs':[]},
            {'key':'coin_m','kind':'regular','title':'🪙 Средний монетный набор','size':'Средний','old':68,'price':45,'coins':60000,'gems':0,'packs':[]},
            {'key':'coin_l','kind':'regular','title':'🪙 Большой монетный набор','size':'Большой','old':165,'price':113,'coins':200000,'gems':0,'packs':[]},
            {'key':'coin_g','kind':'regular','title':'🪙 Гигантский монетный набор','size':'Гигантский','old':315,'price':225,'coins':500000,'gems':0,'packs':[]},
            {'key':'gem_s','kind':'regular','title':'💎 Маленький кристальный набор','size':'Маленький','old':24,'price':15,'coins':0,'gems':150,'packs':[]},
            {'key':'gem_m','kind':'regular','title':'💎 Средний кристальный набор','size':'Средний','old':68,'price':45,'coins':0,'gems':600,'packs':[]},
            {'key':'gem_l','kind':'regular','title':'💎 Большой кристальный набор','size':'Большой','old':165,'price':113,'coins':0,'gems':2000,'packs':[]},
            {'key':'gem_g','kind':'regular','title':'💎 Гигантский кристальный набор','size':'Гигантский','old':315,'price':225,'coins':0,'gems':5000,'packs':[]},
            {'key':'pack_s','kind':'regular','title':'📦 Маленький набор паков','size':'Маленький','old':30,'price':18,'coins':0,'gems':0,'packs':['Обычный','Обычный','Премиум']},
            {'key':'pack_m','kind':'regular','title':'📦 Средний набор паков','size':'Средний','old':83,'price':53,'coins':0,'gems':0,'packs':['Премиум','Премиум','Премиум']},
            {'key':'pack_l','kind':'regular','title':'📦 Большой набор паков','size':'Большой','old':195,'price':135,'coins':0,'gems':0,'packs':['Элитный','Элитный','Мифический']},
            {'key':'pack_g','kind':'regular','title':'📦 Гигантский набор паков','size':'Гигантский','old':390,'price':285,'coins':0,'gems':0,'packs':['Хроматический','Хроматический','Хроматический','Легендарный']},
            {'key':'mix_s','kind':'regular','title':'🎁 Маленький сборник','size':'Маленький','old':36,'price':23,'coins':10000,'gems':100,'packs':['Обычный']},
            {'key':'mix_m','kind':'regular','title':'🎁 Средний сборник','size':'Средний','old':105,'price':68,'coins':40000,'gems':400,'packs':['Премиум','Премиум']},
            {'key':'mix_l','kind':'regular','title':'🎁 Большой сборник','size':'Большой','old':240,'price':165,'coins':100000,'gems':1000,'packs':['Элитный','Элитный']},
            {'key':'mix_g','kind':'regular','title':'🎁 Гигантский сборник','size':'Гигантский','old':510,'price':360,'coins':250000,'gems':2500,'packs':['Хроматический','Хроматический','Хроматический','Легендарный']},
            {'key':'secret_a','kind':'secret','title':'🎁 Секретный сундук коллекционера','size':'Секретный','old':150,'price':98,'coins':30000,'gems':500,'packs':['Элитный','Мифический']},
            {'key':'secret_b','kind':'secret','title':'🎁 Секретный кристальный тайник','size':'Секретный','old':128,'price':83,'coins':15000,'gems':1200,'packs':['Премиум']},
            {'key':'secret_c','kind':'secret','title':'🎁 Секретный запас чемпиона','size':'Секретный','old':270,'price':180,'coins':100000,'gems':700,'packs':['Элитный','Элитный','Легендарный']},
            {'key':'secret_d','kind':'secret','title':'🎁 Секретный набор легенды','size':'Секретный','old':450,'price':300,'coins':50000,'gems':2000,'packs':['Хроматический','Легендарный']},
            {'key':'super_a','kind':'super','title':'🔥 Суперскидка: мешок монет','size':'Суперскидка дня','old':135,'price':68,'coins':150000,'gems':0,'packs':['Премиум']},
            {'key':'super_b','kind':'super','title':'🔥 Суперскидка: кристальный сундук','size':'Суперскидка дня','old':180,'price':90,'coins':0,'gems':1800,'packs':['Элитный']},
            {'key':'super_c','kind':'super','title':'🔥 Суперскидка: карточный арсенал','size':'Суперскидка дня','old':270,'price':135,'coins':25000,'gems':300,'packs':['Элитный','Мифический','Легендарный']},
            {'key':'super_d','kind':'super','title':'🔥 Суперскидка: сокровища KOSH','size':'Суперскидка дня','old':540,'price':270,'coins':200000,'gems':2000,'packs':['Хроматический','Хроматический','Легендарный']}
        ]
        return {item['key']:item for item in offers}

    async def get_discount_shop(session, user_id, commit=True):
        today=datetime.now(MOSCOW).date().isoformat()
        slot=0 if datetime.now(MOSCOW).hour<12 else 1
        period=f'{today}:{slot}'
        setting=await session.get(AppSetting,f'discount_shop:{user_id}')
        state={}
        if setting and setting.setting_value:
            try: state=json.loads(setting.setting_value)
            except Exception: state={}
        seen=list(state.get('seen',[])) if state.get('date')==today else []
        if state.get('period')!=period or not state.get('offers'):
            catalog=discount_offer_catalog()
            def pick(kind):
                available=[key for key,item in catalog.items() if item['kind']==kind and key not in seen]
                if not available:
                    available=[key for key,item in catalog.items() if item['kind']==kind]
                key=random.choice(available)
                seen.append(key)
                return key
            selected=[pick('super'),pick('secret'),pick('regular')]
            random.shuffle(selected)
            state={'date':today,'period':period,'seen':seen,'offers':selected,'purchased':[]}
            payload=json.dumps(state,ensure_ascii=False)
            if setting:
                setting.setting_value=payload
            else:
                session.add(AppSetting(setting_key=f'discount_shop:{user_id}',setting_value=payload))
            if commit:
                await session.commit()
        return state,discount_offer_catalog()

    def discount_offer_description(item):
        parts=[]
        if item['coins']: parts.append(f"🪙 {item['coins']:,} монет".replace(',',' '))
        if item['gems']: parts.append(f"💎 {item['gems']:,} алмазов".replace(',',' '))
        if item['packs']: parts.append('📦 '+', '.join(item['packs']))
        return '\n'.join(parts) or 'Набор'

    @dp.callback_query(F.data == 'donate:offers')
    async def donation_offers(c:CallbackQuery):
        async with Session() as s:
            state,catalog=await get_discount_shop(s,c.from_user.id)
            user=await s.get(User,c.from_user.id)
            balance=int(user.kosh_coins or 0) if user else 0
        kb=InlineKeyboardBuilder()
        for key in state['offers']:
            item=catalog[key]
            label=f"{item['title']} · {item['price']} KOSH"
            kb.button(text=label[:60],callback_data=f"dshop:view:{key}")
        kb.button(text='⬅️ Назад',callback_data='donate:main')
        kb.adjust(1)
        await c.message.answer(
            f"🔥 <b>ПЕРСОНАЛЬНЫЕ СКИДКИ</b>\nУ вас 3 предложения на ближайшие 12 часов. Следующее обновление — в {'12:00' if datetime.now(MOSCOW).hour<12 else '00:00'} МСК.\n\n💠 Ваш баланс: <b>{balance} KOSH COINS</b>\nСостав и скидки индивидуальны для каждого игрока. Секретный набор и суперскидка входят в тройку.",
            reply_markup=kb.as_markup(),parse_mode='HTML')
        await c.answer()

    @dp.callback_query(F.data.startswith('dshop:view:'))
    async def discount_offer_view(c:CallbackQuery):
        key=c.data.rsplit(':',1)[1]
        async with Session() as s:
            state,catalog=await get_discount_shop(s,c.from_user.id)
            item=catalog.get(key)
            available=key in state.get('offers',[]) and key not in state.get('purchased',[])
        if not item or not available:
            await c.answer('Это предложение уже недоступно. Откройте актуальные скидки.',show_alert=True); return
        kb=InlineKeyboardBuilder()
        kb.button(text=f"🛒 Купить за {item['price']} KOSH",callback_data=f'dshop:buy:{key}')
        kb.button(text='⬅️ К предложениям',callback_data='donate:offers')
        kb.adjust(1)
        description=('🎁 Состав секретный: внутри гарантированно есть игровые награды. Откроется после покупки.' if item['kind']=='secret' else discount_offer_description(item))
        await c.message.answer(
            f"<b>{item['title']}</b>\n{description}\n\nСтарая цена: <s>{item['old']} KOSH</s>\n🔥 Цена со скидкой: <b>{item['price']} KOSH COINS</b>",
            reply_markup=kb.as_markup(),parse_mode='HTML')
        await c.answer()

    @dp.callback_query(F.data.startswith('dshop:buy:'))
    async def discount_offer_buy(c:CallbackQuery):
        key=c.data.rsplit(':',1)[1]
        catalog=discount_offer_catalog()
        item=catalog.get(key)
        if not item:
            await c.answer('Набор не найден.',show_alert=True); return
        awarded=[]
        try:
            async with Session() as s:
                user=await s.scalar(select(User).where(User.id==c.from_user.id).with_for_update())
                if not user:
                    raise ValueError('Профиль игрока не найден.')
                state,unused=await get_discount_shop(s,c.from_user.id,commit=False)
                if key not in state.get('offers',[]) or key in state.get('purchased',[]):
                    raise ValueError('Это предложение уже куплено или больше не действует.')
                if int(user.kosh_coins or 0)<item['price']:
                    raise ValueError(f"Недостаточно KOSH COINS. Нужно {item['price']}, у вас {user.kosh_coins}.")
                # Prepare all pack cards before charging, so an unavailable rarity never costs currency.
                pack_cards=[]
                for pack_name in item['packs']:
                    cfg=await s.get(PackConfig,pack_name)
                    odds=PACKS[pack_name]['odds'] if pack_name=='Обычный' or not cfg else cfg.odds
                    rarity=rarity_pick(adjust_pack_odds(pack_name,odds))
                    card=await s.scalar(select(Card).where(
                        Card.active.is_(True),Card.source!='demo',Card.rarity==rarity
                    ).order_by(func.random()).limit(1))
                    if not card:
                        raise ValueError(f"Для пака «{pack_name}» пока нет карточек выпавшей редкости. Покупка не списана, попробуйте позже.")
                    pack_cards.append((pack_name,card))
                user.kosh_coins-=item['price']
                user.coins+=item['coins']
                user.gems+=item['gems']
                for pack_name,card in pack_cards:
                    s.add(OwnedCard(user_id=user.id,card_id=card.id,slot=''))
                    awarded.append(f"{pack_name}: {html.escape(card.player_name)} ({card.rarity})")
                s.add(EconomyLedger(user_id=user.id,currency='kosh_coins',amount=-item['price'],reason='discount_offer',reference_id=0))
                if item['coins']:
                    s.add(EconomyLedger(user_id=user.id,currency='coins',amount=item['coins'],reason='discount_offer',reference_id=0))
                if item['gems']:
                    s.add(EconomyLedger(user_id=user.id,currency='gems',amount=item['gems'],reason='discount_offer',reference_id=0))
                state.setdefault('purchased',[]).append(key)
                setting=await s.get(AppSetting,f'discount_shop:{c.from_user.id}')
                if setting: setting.setting_value=json.dumps(state,ensure_ascii=False)
                await s.commit()
                balance=user.kosh_coins
        except ValueError as exc:
            await c.answer(str(exc)[:190],show_alert=True); return
        summary=discount_offer_description(item)
        pack_summary='\n'.join(awarded) if awarded else ''
        await c.message.answer(
            f"✅ <b>Набор куплен!</b>\n{summary}\n💠 Списано: {item['price']} KOSH COINS\n💠 Остаток: {balance} KOSH COINS"+(f"\n\nПолученные карточки:\n{pack_summary}" if pack_summary else ''),
            parse_mode='HTML')
        await c.answer('Покупка успешна!')

    @dp.callback_query(F.data == 'donate:info')
    async def donation_info(c:CallbackQuery):
        await c.message.answer(
            '📋 <b>ИСТОРИЯ ОБНОВЛЕНИЙ — ДОНАТ</b>\n\n'
            '<b>💳 Пополнение через СБП</b>\n'
            '• Можно оформить заявку на KOSH COINS, алмазы или игровые монеты.\n'
            '• В заявке указываются выбранная валюта и количество.\n'
            '• Главному администратору приходит заявка с ником, username и Telegram ID игрока.\n'
            '• После связи с администратором и подтверждения оплаты награда начисляется на игровой аккаунт.\n\n'
            '<b>💠 KOSH COINS</b>\n'
            '• Премиальная валюта для специальных предложений.\n'
            '• Базовый курс пополнения: 1 KOSH COIN = 1 ₽.\n\n'
            '<b>🔥 Специальные предложения</b>\n'
            '• Каждые 12 часов доступны 3 персональных предложения: обычное, секретное и суперскидка.\n'
            '• В магазине есть наборы монет, алмазов, паков и смешанные сборники разных размеров.\n'
            '• Цены предложений увеличены на 50%, состав наград сохранён.\n'
            '• Покупка наборов списывает KOSH COINS; награды выдаются после успешной покупки.\n\n'
            '<b>🎟 Промокоды на пополнение</b>\n'
            '• Администратор может создавать промокоды с процентным бонусом.\n'
            '• Бонус добавляется к выбранной валюте и начисляется после подтверждения оплаты.\n\n'
            '<i>Оплата через СБП обрабатывается вручную администратором. Автоматического приёма платежей сейчас нет.</i>',
            reply_markup=donation_main_keyboard(),parse_mode='HTML')
        await c.answer()

    @dp.message(Command('balance'))
    @dp.message(lambda m: m.text and m.text.strip().casefold()=='баланс')
    @dp.message(F.text=='🪙 Баланс')
    async def balance(m):
        async with Session() as s:
            try: u=await active_user(s,m.from_user)
            except ValueError as e: await m.answer(str(e)); return
            await m.answer(f'🪙 Монеты: {u.coins}\n💎 Алмазы: {u.gems}\n💠 KOSH COINS: {u.kosh_coins}')

    async def render_player_profile(target, user, session, own_profile=True):
        stats=await achievement_stats(session,user)
        custom_name=await session.get(AppSetting,f'profile_name:{user.id}')
        display_name=str(custom_name.setting_value or '').strip() if custom_name else ''
        stats_setting=await session.get(AppSetting,f'profile_show_stats:{user.id}')
        achievements_setting=await session.get(AppSetting,f'profile_show_achievements:{user.id}')
        medals_setting=await session.get(AppSetting,f'player_medals:{user.id}')
        try:
            medals=json.loads(medals_setting.setting_value or '[]') if medals_setting else []
        except (TypeError,ValueError):
            medals=[]
        claimed_rows=(await session.scalars(select(QuestProgress).where(
            QuestProgress.user_id==user.id,
            QuestProgress.period_key=='all',
            QuestProgress.quest_key.like('achievement_%'),
            QuestProgress.claimed.is_(True)
        ))).all()
        claimed_count=len(claimed_rows)
        total_achievements=len(ACHIEVEMENTS)
        shown_name=display_name or str(user.first_name or user.id)
        if user.username:
            shown_name+=f' (@{user.username})'
        lines=[
            '👤 <b>ПРОФИЛЬ ИГРОКА</b>',
            f'🏒 Имя: <b>{html.escape(shown_name)}</b>',
            f'🆔 ID игрока: <code>{user.id}</code>',
            f'🏆 Лига: <b>{html.escape(str(league_for_rating(user.rating)))}</b>',
            f'⭐ Рейтинг: <b>{int(user.rating or 0)}</b>',
            f'🎮 Матчи: <b>{int(user.games or 0)}</b>',
            f'🏅 Победы: <b>{int(user.wins or 0)}</b>',
            f'📈 Процент побед: <b>{(int(user.wins or 0)*100//int(user.games or 1)) if int(user.games or 0)>0 else 0}%</b>',
        ]
        lines.append('\n🏅 <b>МЕДАЛИ</b>')
        if medals:
            for medal in medals[-20:]:
                if not isinstance(medal,dict):
                    continue
                emoji=html.escape(str(medal.get('emoji') or '🏅'))
                medal_name=html.escape(str(medal.get('name') or 'Медаль'))
                description=html.escape(str(medal.get('description') or ''))
                lines.append(f'{emoji} <b>{medal_name}</b>'+(f' — {description}' if description else ''))
        else:
            lines.append('Пока нет полученных медалей.')
        if not achievements_setting or achievements_setting.setting_value!='0':
            lines.append(f'\n🎖 Достижения получены: <b>{claimed_count}/{total_achievements}</b>')
        if not stats_setting or stats_setting.setting_value!='0':
            lines.extend([
                f'🃏 Карточки в коллекции: <b>{stats.get("cards",0)}</b>',
                f'🥅 Заброшено голов: <b>{stats.get("goals",0)}</b>',
                f'🤝 Лучшая сыгранность: <b>{stats.get("chemistry",0)}</b>',
            ])
        if own_profile:
            kb=InlineKeyboardBuilder()
            kb.button(text='🎨 Оформление профиля',callback_data='profile:customize')
            kb.button(text='🏒 Рефералы',callback_data='profile:referrals')
            kb.adjust(1)
            await target.answer('\n'.join(lines),reply_markup=kb.as_markup(),parse_mode='HTML')
        else:
            await target.answer('\n'.join(lines),parse_mode='HTML')

    async def profile_edit_pending(message:Message):
        async with Session() as session:
            state=await session.get(AppSetting,f'profile_edit_state:{message.from_user.id}')
            return bool(state and state.setting_value)

    @dp.message(profile_edit_pending)
    async def profile_edit_input(m:Message):
        # A stale profile-edit state must not swallow contest registration messages.
        if (m.text or '').strip().casefold()=='участвую':
            async with Session() as s:
                state=await s.get(AppSetting,f'profile_edit_state:{m.from_user.id}')
                if state:
                    await s.delete(state)
                active=(await s.scalars(select(AppSetting).where(
                    AppSetting.setting_key.like('contest_history:%')
                ).order_by(desc(AppSetting.setting_key)).limit(50))).all()
                current=None
                for row in active:
                    try: data=json.loads(row.setting_value or '{}')
                    except Exception: continue
                    try: ends=datetime.fromisoformat(data.get('ends_at',''))
                    except Exception: continue
                    if ends.tzinfo is None: ends=ends.replace(tzinfo=timezone.utc)
                    if data.get('status')=='active' and ends>now():
                        current=row
                        break
                if not current:
                    await s.commit()
                    await m.answer('Сейчас нет открытых конкурсов. Следите за объявлениями!')
                    return
                data=json.loads(current.setting_value or '{}')
                if m.from_user.id in [int(x) for x in data.get('participants',[])]:
                    await s.commit()
                    await m.answer('Вы уже участвуете в конкурсе!')
                    return
                user=await s.get(User,m.from_user.id)
                if not user:
                    await s.commit()
                    await m.answer('Сначала нажмите /start, чтобы зарегистрироваться.')
                    return
                if user.is_banned:
                    await s.commit()
                    await m.answer('Заблокированные аккаунты не могут участвовать в конкурсах.')
                    return
                data.setdefault('participants',[]).append(m.from_user.id)
                current.setting_value=json.dumps(data,ensure_ascii=False)
                await s.commit()
                count=len(data['participants'])
            await m.answer(f'✅ Вы участвуете в конкурсе!\nУчастников сейчас: {count}. Удачи! 🎉')
            return
        async with Session() as s:
            try: u=await active_user(s,m.from_user)
            except ValueError as e: await m.answer(str(e)); return
            state=await s.get(AppSetting,f'profile_edit_state:{m.from_user.id}')
            mode=state.setting_value if state else ''
            if mode=='name':
                value=' '.join((m.text or '').split()).strip()
                if not value or len(value)>24:
                    await m.answer('Ник должен содержать от 1 до 24 символов. Отправьте другой вариант.')
                    return
                setting=await s.get(AppSetting,f'profile_name:{m.from_user.id}')
                if setting is None: s.add(AppSetting(setting_key=f'profile_name:{m.from_user.id}',setting_value=value))
                else: setting.setting_value=value
            elif mode=='photo':
                photos=m.photo or []
                if not photos:
                    await m.answer('Отправьте изображение как фото, не как файл.')
                    return
                setting=await s.get(AppSetting,f'profile_photo:{m.from_user.id}')
                if setting is None: s.add(AppSetting(setting_key=f'profile_photo:{m.from_user.id}',setting_value=photos[-1].file_id))
                else: setting.setting_value=photos[-1].file_id
            else:
                await m.answer('Не удалось определить действие. Откройте оформление профиля ещё раз.')
                return
            await s.delete(state)
            await s.commit()
            await m.answer('✅ Изменения сохранены.')
            await render_player_profile(m,u,s)

    @dp.message(F.text=='👤 Профиль')
    async def profile(m):
        async with Session() as s:
            try: u=await active_user(s,m.from_user)
            except ValueError as e: await m.answer(str(e)); return
            await render_player_profile(m,u,s)

    @dp.message(Command('profile','prof'))
    @dp.message(lambda m: m.reply_to_message and (m.text or '').strip().casefold() in ('проф','профиль','/проф','/профиль'))
    async def public_profile(m:Message):
        target_id=None
        if m.reply_to_message and m.reply_to_message.from_user:
            target_id=m.reply_to_message.from_user.id
        else:
            parts=(m.text or '').split(maxsplit=1)
            if len(parts)>1:
                try: target_id=int(parts[1].strip())
                except ValueError:
                    await m.answer('Укажите Telegram ID игрока или ответьте командой /prof на его сообщение.')
                    return
        if not target_id:
            await m.answer('Чтобы посмотреть профиль, ответьте на сообщение игрока командой /prof или /проф. Также можно написать /profile ID.')
            return
        async with Session() as s:
            user=await s.get(User,target_id)
            if not user:
                await m.answer('Игрок ещё не зарегистрирован в Kosh KHL Cards.')
                return
            await render_player_profile(m,user,s,own_profile=(target_id==m.from_user.id))

    @dp.callback_query(F.data=='profile:customize')
    async def profile_customize(c:CallbackQuery):
        async with Session() as s:
            try: u=await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            name=await s.get(AppSetting,f'profile_name:{u.id}')
            photo=await s.get(AppSetting,f'profile_photo:{u.id}')
            stats=await s.get(AppSetting,f'profile_show_stats:{u.id}')
            achievements=await s.get(AppSetting,f'profile_show_achievements:{u.id}')
            kb=InlineKeyboardBuilder()
            kb.button(text='✏️ Изменить ник',callback_data='profile:edit:name')
            kb.button(text='📷 Изменить фото',callback_data='profile:edit:photo')
            kb.button(text='🖼️ Выбрать рамку',callback_data='profile:frames')
            kb.button(text=('🙈 Скрыть статистику' if not stats or stats.setting_value!='0' else '👁 Показать статистику'),callback_data='profile:toggle:stats')
            kb.button(text=('🙈 Скрыть достижения' if not achievements or achievements.setting_value!='0' else '👁 Показать достижения'),callback_data='profile:toggle:achievements')
            kb.button(text='⬅️ В профиль',callback_data='player:profile')
            kb.adjust(1)
            await c.message.answer(
                '🎨 <b>ОФОРМЛЕНИЕ ПРОФИЛЯ</b>\n\n'
                f'Ник: <b>{html.escape((name.setting_value if name else "") or u.first_name or str(u.id))}</b>\n'
                f'Фото: {"установлено" if photo and photo.setting_value else "не установлено"}\n'
                f'Статистика: {"скрыта" if stats and stats.setting_value=="0" else "показывается"}\n'
                f'Достижения: {"скрыты" if achievements and achievements.setting_value=="0" else "показываются"}\n\n'
                'Настройки меняют только отображение профиля. Игровые показатели и полученные награды нельзя подменить вручную.',
                parse_mode='HTML',reply_markup=kb.as_markup())
        await c.answer()

    @dp.callback_query(F.data.startswith('profile:edit:'))
    async def profile_edit_start(c:CallbackQuery):
        mode=c.data.split(':',2)[2]
        if mode not in ('name','photo'):
            await c.answer('Неизвестное действие.',show_alert=True); return
        async with Session() as s:
            try: await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            key=f'profile_edit_state:{c.from_user.id}'
            state=await s.get(AppSetting,key)
            if state is None: s.add(AppSetting(setting_key=key,setting_value=mode))
            else: state.setting_value=mode
            await s.commit()
        await c.message.answer('Отправьте новый ник (до 24 символов).' if mode=='name' else 'Отправьте новое фото профиля одним изображением.')
        await c.answer()

    @dp.callback_query(F.data.startswith('profile:toggle:'))
    async def profile_toggle(c:CallbackQuery):
        mode=c.data.split(':',2)[2]
        if mode not in ('stats','achievements'):
            await c.answer('Неизвестная настройка.',show_alert=True); return
        async with Session() as s:
            try: await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            key=f'profile_show_{mode}:{c.from_user.id}'
            setting=await s.get(AppSetting,key)
            current=setting.setting_value if setting else '1'
            value='0' if current!='0' else '1'
            if setting is None: s.add(AppSetting(setting_key=key,setting_value=value))
            else: setting.setting_value=value
            await s.commit()
        await profile_customize(c)

    @dp.callback_query(F.data=='profile:frames')
    async def profile_frames(c:CallbackQuery):
        async with Session() as s:
            try: await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            setting=await s.get(AppSetting,f'profile_frames:{c.from_user.id}')
            try: unlocked=set(json.loads(setting.setting_value or '[]')) if setting else {'classic'}
            except (TypeError,ValueError): unlocked={'classic'}
            unlocked.add('classic')
            selected=await s.get(AppSetting,f'profile_frame:{c.from_user.id}')
            selected_id=selected.setting_value if selected and selected.setting_value in unlocked else 'classic'
            lines=['🖼️ <b>РАМКИ ПРОФИЛЯ</b>','━━━━━━━━━━━━━━','Выберите оформление профиля. Новые рамки открываются за достижения.']
            kb=InlineKeyboardBuilder()
            for frame_id,frame in PROFILE_FRAMES.items():
                status='✅ Активна' if frame_id==selected_id else ('🔓 Доступна' if frame_id in unlocked else '🔒 Закрыта')
                lines.append(f"\n{frame['top']}\n<b>{html.escape(frame['name'])}</b> — {status}\n{frame['description']}\n{frame['bottom']}")
                if frame_id in unlocked and frame_id!=selected_id:
                    kb.button(text=f"Выбрать: {frame['name']}",callback_data=f'profileframe:set:{frame_id}')
            kb.adjust(1)
            kb.button(text='⬅️ В профиль',callback_data='player:profile')
            await c.message.answer('\n'.join(lines),parse_mode='HTML',reply_markup=kb.as_markup())
        await c.answer()

    @dp.callback_query(F.data.startswith('profileframe:set:'))
    async def profile_frame_set(c:CallbackQuery):
        frame_id=c.data.split(':',2)[2]
        if frame_id not in PROFILE_FRAMES:
            await c.answer('Рамка не найдена.',show_alert=True); return
        async with Session() as s:
            try: await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            setting=await s.get(AppSetting,f'profile_frames:{c.from_user.id}')
            try: unlocked=set(json.loads(setting.setting_value or '[]')) if setting else {'classic'}
            except (TypeError,ValueError): unlocked={'classic'}
            unlocked.add('classic')
            if frame_id not in unlocked:
                await c.answer('Эта рамка ещё не открыта. Выполните соответствующее достижение.',show_alert=True); return
            selected=await s.get(AppSetting,f'profile_frame:{c.from_user.id}')
            if selected is None:
                s.add(AppSetting(setting_key=f'profile_frame:{c.from_user.id}',setting_value=frame_id))
            else:
                selected.setting_value=frame_id
            await s.commit()
        await c.answer('Рамка профиля установлена!')
        await c.message.answer(f"🖼️ Установлена рамка «{html.escape(PROFILE_FRAMES[frame_id]['name'])}». Откройте профиль, чтобы увидеть оформление.")

    @dp.callback_query(F.data=='profile:referrals')
    async def profile_referrals(c:CallbackQuery):
        async with Session() as s:
            try: await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            total=await s.scalar(select(func.count(ReferralInvite.invitee_id)).where(ReferralInvite.inviter_id==c.from_user.id)) or 0
            completed=await s.scalar(select(func.count(ReferralInvite.invitee_id)).where(ReferralInvite.inviter_id==c.from_user.id,ReferralInvite.reward_claimed.is_(True))) or 0
            pending=total-completed
            global _BOT_USERNAME_CACHE
            bot_username=_BOT_USERNAME_CACHE
            if not bot_username:
                bot_info=await c.bot.get_me()
                bot_username=bot_info.username
                _BOT_USERNAME_CACHE=bot_username
            link=f'https://t.me/{bot_username}?start=ref_{c.from_user.id}'
            text_value=(f'🏒 <b>Реферальная программа Kosh KHL Cards</b>\n\n'
                f'🔗 Ваша ссылка:\n<code>{link}</code>\n\n'
                f'👥 Приглашено игроков: <b>{total}</b>\n'
                f'🏒 Завершили 5 матчей: <b>{completed}</b>\n'
                f'⏳ Ещё играют: <b>{pending}</b>\n'
                f'🎁 Наград получено: <b>{completed}</b>\n\n'
                f'За каждого друга, который завершит 5 матчей, вы получите 10 000 🪙, 25 💎 и один бесплатный пак.\n'
                f'Друг получит 2 случайные карточки OVR 75+.')
            kb=InlineKeyboardBuilder(); kb.button(text='📋 Поделиться ссылкой',url=f'https://t.me/share/url?url={link}&text=Заходи%20в%20Kosh%20KHL%20Cards!'); kb.button(text='⬅️ Назад в профиль',callback_data='player:profile'); kb.adjust(1)
            await c.message.answer(text_value,parse_mode='HTML',reply_markup=kb.as_markup())
        await c.answer()

    @dp.message(Command('team'))
    @dp.message(F.text=='🏒 Моя команда')
    async def team(m):
        async with Session() as s:
            try: u=await active_user(s,m.from_user)
            except ValueError as e: await m.answer(str(e)); return
            await send_team_art(m,s,m.from_user.id,team_name=u.team_name)

    @dp.callback_query(F.data.regexp(r'^team:(?:remove|choose):'))
    async def team_action(c:CallbackQuery):
        _,action,pos=c.data.split(':',2)
        if pos not in POSITIONS: await c.answer('Позиция не найдена.',show_alert=True); return
        async with Session() as s:
            try: u=await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            if action=='remove':
                oc=await s.scalar(select(OwnedCard).where(OwnedCard.user_id==c.from_user.id,OwnedCard.slot==pos).with_for_update())
                if not oc: await c.answer('На этой позиции уже нет карточки.',show_alert=True); return
                if oc.locked: await c.answer('Карточка заблокирована торговой операцией.',show_alert=True); return
                oc.slot=''; await s.commit()
                await send_team_art(c.message,s,c.from_user.id,bot=c.bot,replace_message=True,team_name=u.team_name)
            elif action=='choose':
                rows=(await s.execute(select(OwnedCard,Card).join(Card,Card.id==OwnedCard.card_id).where(OwnedCard.user_id==c.from_user.id,OwnedCard.locked.is_(False),Card.position==pos).order_by(OwnedCard.id.desc()).limit(200))).all()
                # Show each hockey player only once, even when the collection has
                # multiple owned copies or card editions. Prefer the strongest
                # available copy, keeping its own OwnedCard ID for equip actions.
                unique_rows={}
                for oc,card in rows:
                    identity=('key',str(card.player_key or '').strip().casefold())
                    if not identity[1]:
                        identity=('name',' '.join(str(card.player_name or '').casefold().split()))
                    current=unique_rows.get(identity)
                    if current is None or (int(card.ovr or 0),int(oc.id))>(int(current[1].ovr or 0),int(current[0].id)):
                        unique_rows[identity]=(oc,card)
                rows=sorted(unique_rows.values(),key=lambda pair:(-int(pair[1].ovr or 0),pair[1].player_name.casefold()))
                kb=InlineKeyboardBuilder(); count=0
                for oc,card in rows:
                    kb.button(text=f'{card.player_name} · {card.ovr} OVR'+(f' · сейчас {oc.slot}' if oc.slot else ''),callback_data=f'teamequip:{oc.id}:{pos}'); count+=1
                kb.button(text='⬅️ Назад к команде',callback_data='player:team'); kb.adjust(1)
                prompt=f'Выберите карточку на позицию {pos}:' if count else f'Нет доступных карточек на позицию {pos}. Откройте паки или снимите блокировку с карточки.'
                try:
                    if c.message.photo:
                        await c.message.edit_caption(caption=prompt,reply_markup=kb.as_markup())
                    else:
                        await c.message.edit_text(prompt,reply_markup=kb.as_markup())
                except Exception:
                    await c.message.answer(prompt,reply_markup=kb.as_markup())
        await c.answer()

    @dp.callback_query(F.data=='team:auto')
    async def team_auto_best(c:CallbackQuery):
        async with Session() as s:
            try:
                u=await active_user(s,c.from_user)
                changed=await auto_best_lineup(s,c.from_user.id)
                await send_team_art(c.message,s,c.from_user.id,bot=c.bot,replace_message=True,team_name=u.team_name)
            except ValueError as e:
                await c.answer(str(e),show_alert=True); return
        await c.answer('Лучший состав выставлен.' if changed else 'Состав уже оптимален.')

    @dp.callback_query(F.data.startswith('teamequip:'))
    async def team_equip_selected(c:CallbackQuery):
        try: _,oid,pos=c.data.split(':',2); oid=int(oid)
        except ValueError: await c.answer('Карточка не найдена.',show_alert=True); return
        async with Session() as s:
            try:
                u=await active_user(s,c.from_user); card=await equip_card(s,c.from_user.id,oid,pos)
                # Send a fresh lineup photo after equipping; Telegram may keep the
                # previous media cached when editing the old team message in place.
                await send_team_art(c.message,s,c.from_user.id,bot=c.bot,replace_message=False,team_name=u.team_name)
                try:
                    await c.message.delete()
                except Exception as e:
                    print(f'Не удалось удалить старое фото состава: {e}')
            except ValueError as e: await c.answer(str(e),show_alert=True); return
        await c.answer('Состав обновлён.')

    @dp.message(Command('equip'))
    async def equip(m):
        try: _,oid,slot=m.text.split(); oid=int(oid); slot=slot.upper()
        except: await m.answer('Формат: /equip ID LW|C|RW|LD|RD|G'); return
        async with Session() as s:
            try:
                await active_user(s,m.from_user); c=await equip_card(s,m.from_user.id,oid,slot)
                await m.answer(f'✅ {c.player_name} установлен на позицию {slot}.\n\n'+await render_team(s,m.from_user.id))
            except ValueError as e: await m.answer(str(e))

    async def render_collection(target, uid, league=None, position=None, rarity=None, page=0):
        async with Session() as s:
            u=await s.get(User,uid)
            if not u:
                await target.answer('Аккаунт недоступен.'); return
            if u.is_banned:
                until=u.ban_until.replace(tzinfo=timezone.utc) if u.ban_until and u.ban_until.tzinfo is None else u.ban_until
                if not (until and until <= now()):
                    await target.answer('Аккаунт заблокирован.'); return
            conditions=[OwnedCard.user_id==uid]
            if league: conditions.append(Card.league==league)
            if position: conditions.append(Card.position==position)
            if rarity: conditions.append(Card.rarity==rarity)
            query=select(OwnedCard,Card).join(Card,Card.id==OwnedCard.card_id).where(*conditions)
            rows=(await s.execute(query.order_by(OwnedCard.id.desc()))).all()
            # Show identical editions as one collection entry with a quantity,
            # while retaining individual OwnedCard rows for lineup/market actions.
            grouped={}
            for owned,card in rows:
                entry=grouped.setdefault(card.id,{'card':card,'owned':[]})
                entry['owned'].append(owned)
            entries=list(grouped.values())
            total=len(entries)
            cards=entries[page*8:(page+1)*8]
            active=[]
            if league: active.append(f'лига: {league}')
            if position: active.append(f'позиция: {position}')
            if rarity: active.append(f'редкость: {rarity_label(rarity)}')
            total_copies=sum(len(entry['owned']) for entry in entries)
            lines=[f'🃏 МОИ КАРТОЧКИ · {", ".join(active) if active else "все карточки"} · стр. {page+1} · видов: {total} · всего копий: {total_copies}']
            kb=InlineKeyboardBuilder()
            for entry in cards:
                card=entry['card']; owned_list=entry['owned']
                # Prefer an unequipped copy for actions; never hide a duplicate count.
                oc=next((item for item in owned_list if not item.slot and not item.locked),
                        next((item for item in owned_list if not item.locked),owned_list[0]))
                quantity=len(owned_list)
                lines.append(f'\n{card.player_name} · {card.position} · {card.ovr} OVR · {rarity_label(card.rarity)}'+(f' · ×{quantity}' if quantity>1 else '')+(f' · Состав: {oc.slot}' if oc.slot else '')+(' · 🔒 занята' if oc.locked else ''))
                if not oc.locked: kb.button(text=f'🃏 {card.player_name} · {card.ovr}'+(f' ×{quantity}' if quantity>1 else ''),callback_data=f'cardmenu:{oc.id}')
            kb.button(text='🔎 Фильтр',callback_data='collection:filter')
            if page>0: kb.button(text='⬅️ Назад',callback_data=f'collection:page:{page-1}')
            if (page+1)*8<total: kb.button(text='Вперёд ➡️',callback_data=f'collection:page:{page+1}')
            kb.button(text='⬅️ Главное меню',callback_data='player:home'); kb.adjust(1)
            await target.answer('\n'.join(lines),reply_markup=kb.as_markup())

    async def render_collection_filters(target, uid, group=None):
        async with Session() as s:
            kb=InlineKeyboardBuilder()
            if group is None:
                kb.button(text='🏒 Лиги',callback_data='collection:group:l')
                kb.button(text='📍 Позиции',callback_data='collection:group:p')
                kb.button(text='💎 Редкости',callback_data='collection:group:r')
                title='🔎 ФИЛЬТР КАРТОЧЕК\nВыбери тип фильтра:'
            elif group=='l':
                values=list((await s.scalars(select(Card.league).join(OwnedCard,OwnedCard.card_id==Card.id).where(OwnedCard.user_id==uid,Card.league!='').distinct().order_by(Card.league))).all())
                for i,value in enumerate(values): kb.button(text=value,callback_data=f'collection:pick:l:{i}')
                title='🏒 ВЫБЕРИ ЛИГУ:'
            elif group=='p':
                values=list((await s.scalars(select(Card.position).join(OwnedCard,OwnedCard.card_id==Card.id).where(OwnedCard.user_id==uid).distinct().order_by(Card.position))).all())
                for i,value in enumerate(values): kb.button(text=value,callback_data=f'collection:pick:p:{i}')
                title='📍 ВЫБЕРИ ПОЗИЦИЮ:'
            elif group=='r':
                values=list((await s.scalars(select(Card.rarity).join(OwnedCard,OwnedCard.card_id==Card.id).where(OwnedCard.user_id==uid).distinct().order_by(Card.rarity))).all())
                for i,value in enumerate(values): kb.button(text=rarity_label(value),callback_data=f'collection:pick:r:{i}')
                title='💎 ВЫБЕРИ РЕДКОСТЬ:'
            else:
                title='Фильтр не найден.'
            if group is not None:
                kb.button(text='⬅️ К типам фильтра',callback_data='collection:filter')
            kb.button(text='♻️ Сбросить фильтры',callback_data='collection:clear')
            kb.button(text='⬅️ К карточкам',callback_data='collection:page:0')
            kb.adjust(1)
            await target.answer(title,reply_markup=kb.as_markup())

    @dp.message(Command('cards'))
    @dp.message(F.text=='🃏 Карточки')
    async def collection(m):
        await render_collection(m,m.from_user.id)

    @dp.callback_query(F.data.startswith('collection:'))
    async def collection_filter(c:CallbackQuery):
        parts=c.data.split(':')
        from types import SimpleNamespace
        async def edit_collection(text, **kwargs):
            try: return await c.message.edit_text(text, **kwargs)
            except Exception: return await c.message.answer(text, **kwargs)
        if parts[1]=='filter':
            await render_collection_filters(SimpleNamespace(answer=edit_collection),c.from_user.id)
        elif parts[1]=='clear':
            await render_collection(SimpleNamespace(answer=edit_collection),c.from_user.id)
        elif parts[1]=='page':
            try: page=max(0,int(parts[2]))
            except (ValueError,IndexError): page=0
            await render_collection(SimpleNamespace(answer=edit_collection),c.from_user.id,page=page)
        elif parts[1]=='group':
            group=parts[2] if len(parts)>2 else None
            await render_collection_filters(SimpleNamespace(answer=edit_collection),c.from_user.id,group)
        elif parts[1]=='pick':
            try:
                kind=parts[2]; index=int(parts[3])
                async with Session() as s:
                    if kind=='l':
                        values=list((await s.scalars(select(Card.league).join(OwnedCard,OwnedCard.card_id==Card.id).where(OwnedCard.user_id==c.from_user.id,Card.league!='').distinct().order_by(Card.league))).all())
                        await render_collection(SimpleNamespace(answer=edit_collection),c.from_user.id,league=values[index])
                    elif kind=='p':
                        values=list((await s.scalars(select(Card.position).join(OwnedCard,OwnedCard.card_id==Card.id).where(OwnedCard.user_id==c.from_user.id).distinct().order_by(Card.position))).all())
                        await render_collection(SimpleNamespace(answer=edit_collection),c.from_user.id,position=values[index])
                    elif kind=='r':
                        values=list((await s.scalars(select(Card.rarity).join(OwnedCard,OwnedCard.card_id==Card.id).where(OwnedCard.user_id==c.from_user.id).distinct().order_by(Card.rarity))).all())
                        await render_collection(SimpleNamespace(answer=edit_collection),c.from_user.id,rarity=values[index])
                    else: raise ValueError()
            except (ValueError,IndexError):
                await c.answer('Фильтр не найден.',show_alert=True); return
        await c.answer()

    @dp.callback_query(F.data.startswith('cardmenu:'))
    async def card_menu(c:CallbackQuery):
        try: oid=int(c.data.split(':',1)[1])
        except ValueError: await c.answer('Карточка не найдена.',show_alert=True); return
        async with Session() as s:
            oc=await s.get(OwnedCard,oid)
            if not oc or oc.user_id!=c.from_user.id: await c.answer('Карточка не принадлежит вам.',show_alert=True); return
            card=await s.get(Card,oc.card_id)
            kb=InlineKeyboardBuilder()
            if not oc.locked:
                kb.button(text=f'🏒 Поставить на {card.position}',callback_data=f'teamequip:{oc.id}:{card.position}')
                if oc.slot: kb.button(text='➖ Снять из состава',callback_data=f'team:remove:{oc.slot}')
                if not oc.slot:
                    kb.button(text='🏪 Выставить на рынок',callback_data=f'marketcard:{oc.id}')
                    kb.button(text=f'💰 Продать за {card.ovr*50} 🪙',callback_data=f'cardsellhalf:{oc.id}')
                kb.button(text='🔨 Передать на аукцион',callback_data=f'auctioncard:{oc.id}')
            kb.button(text='⬅️ К коллекции',callback_data='player:cards'); kb.adjust(1)
            caption=(f'🏒 <b>{html.escape(card.player_name)}</b>\n⭐ {card.ovr} OVR · {card.position} · {rarity_label(card.rarity)}'
                f'\n🌍 {html.escape(card.country or "—")} · 🏆 {html.escape(card.league or "—")}'
                +(f'\n🏒 Клуб: {html.escape(card.club or "—")}' if card.league not in ('Завершил карьеру','Завершили карьеру') else '')
                +(f'\n📅 Сезон: {html.escape(card.season)}' if card.season else '')
                +'\n'+('В составе: '+oc.slot if oc.slot else 'Не в составе')
                +('\n🔒 Карточка заблокирована.' if oc.locked else ''))
            await answer_card_photo(c.message,card,caption,reply_markup=kb.as_markup(),session=s)
        await c.answer()

    @dp.message(Command('card'))
    async def card_details(m):
        try: owned_id=int(m.text.split()[1])
        except: await m.answer('Формат: /card OWNED_CARD_ID'); return
        async with Session() as s:
            oc=await s.get(OwnedCard,owned_id)
            if not oc or oc.user_id!=m.from_user.id: await m.answer('Карточка не найдена.'); return
            c=await s.get(Card,oc.card_id)
            caption=f'🏒 {c.player_name}\n{c.ovr} OVR · {c.position} · {rarity_label(c.rarity)}\n{c.country} · '+(f'{c.league}' if c.league in ('Завершил карьеру','Завершили карьеру') else f'{c.club} · {c.league}')+f'\nСезон: {c.season or "—"} · ID: #{oc.id}'
            await m.answer(caption)

    async def render_pack_carousel(target, index, uid, edit=False):
        from .models import PackConfig
        names=list(PACKS)
        index=max(0,min(index,len(names)-1))
        name=names[index]; base=PACKS[name]
        async with Session() as s:
            user=await s.get(User,uid)
            cfg=await s.get(PackConfig,name)
            d={'price':base['price'],'currency':base['currency'],'odds':(base['odds'] if name=='Обычный' else cfg.odds)} if cfg else base
            balance=f'🪙 Монеты: <b>{user.coins}</b> · 💎 Алмазы: <b>{user.gems}</b>' if user else ''
        currency='🪙' if d['currency']=='coins' else '💎'
        shown_odds=adjust_pack_odds(name, d['odds'])
        odds='\n'.join(f'  {rarity_label(r)} — <b>{p}%</b>' for r,p in shown_odds)
        caption=(
            f'📦 <b>{name.upper()} ПАК</b>\n'
            f'━━━━━━━━━━━━━━\n'
            f'{balance}\n💰 Цена: <b>{d["price"]} {currency}</b>\n\n'
            f'🎲 <b>Шансы выпадения</b>\n{odds}\n\n'
            f'Пак {index+1} из {len(names)}'
        )
        kb=InlineKeyboardBuilder()
        kb.button(text=f'🎁 Открыть за {d["price"]} {currency}',callback_data=f'packbuy:{name}')
        nav=[]
        if index>0: nav.append(InlineKeyboardButton(text='⬅️ Предыдущий',callback_data=f'packview:{index-1}'))
        if index<len(names)-1: nav.append(InlineKeyboardButton(text='Следующий ➡️',callback_data=f'packview:{index+1}'))
        if nav: kb.row(*nav)
        if edit:
            await target.edit_text(caption,reply_markup=kb.as_markup(),parse_mode='HTML')
        else:
            await target.answer(caption,reply_markup=kb.as_markup(),parse_mode='HTML')

    @dp.message(F.text=='📦 Паки')
    async def packs(m):
        await render_pack_carousel(m,0,m.from_user.id)

    @dp.callback_query(F.data.startswith('packview:'))
    async def pack_view(c:CallbackQuery):
        try: index=int(c.data.split(':',1)[1])
        except ValueError: await c.answer('Пак не найден.',show_alert=True); return
        await render_pack_carousel(c.message,index,c.from_user.id,edit=True)
        await c.answer()

    def pack_reveal_text(card, oc, stage):
        fields=[
            ('🌍 Страна',card.country or '—'),
            ('🏆 Лига',card.league or '—'),
            *([('🏒 Команда',card.club or '—')] if card.league not in ('Завершил карьеру','Завершили карьеру') else []),
            ('📍 Позиция',card.position),
            ('⭐ Рейтинг',f'{card.ovr} OVR'),
            ('💎 Редкость',rarity_label(card.rarity)),
            ('🎉 Игрок',card.player_name)
        ]
        lines=['🎁 <b>ОТКРЫТИЕ ПАКА</b>','━━━━━━━━━━━━━━']
        for i,(label,value) in enumerate(fields):
            lines.append(f'{label}: <b>{html.escape(str(value))}</b>' if i<=stage else f'{label}: <tg-spoiler>Скрыто</tg-spoiler>')
        lines.append(f'\nШаг {min(stage+1,len(fields))} из {len(fields)}')
        if stage>=len(fields)-1:
            lines.append(f'\n🆔 Карточка #{oc.id} добавлена в коллекцию!')
        else:
            lines.append('\nОткрывайте характеристики по одной.')
        return '\n'.join(lines)

    def reveal_keyboard(oc_id, stage):
        kb=InlineKeyboardBuilder()
        if stage<6: kb.button(text='✨ Открыть дальше',callback_data=f'reveal:{oc_id}:{stage+1}')
        else: kb.button(text='🃏 Перейти в коллекцию',callback_data='player:cards')
        kb.adjust(1)
        return kb.as_markup()

    @dp.callback_query(F.data.startswith('packbuy:'))
    async def buy_pack(c:CallbackQuery):
        name=c.data.split(':',1)[1]
        async with Session() as s:
            try:
                u=await active_user(s,c.from_user)
                oc,card=await open_pack(s,u,name)
                await update_admin_quest_match(s,c.bot,u.id,False,0,trigger='pack')
                if now().month==12:
                    ep=await s.get(EventProgress,(u.id,str(now().year)))
                    if ep is None:
                        ep=EventProgress(user_id=u.id,event_key=str(now().year),snowflakes=0,packs_opened=1,opened_days=[],paid_days=[],claimed_achievements=[])
                        s.add(ep)
                    else: ep.packs_opened=int(ep.packs_opened or 0)+1
                    pack_day_key=f'advent_packs:{u.id}:{now().year}:{now().astimezone(MOSCOW).day}'
                    pack_day=await s.get(AppSetting,pack_day_key)
                    if pack_day is None:
                        s.add(AppSetting(setting_key=pack_day_key,setting_value='1'))
                    else:
                        pack_day.setting_value=str(int(pack_day.setting_value or 0)+1)
                    await s.commit()
                else:
                    await s.commit()
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            oc_id=oc.id
            reveal=pack_reveal_text(card,oc,0)
            await c.message.answer(reveal,reply_markup=reveal_keyboard(oc_id,0),parse_mode='HTML')
        await c.answer('Пак открыт!')

    @dp.callback_query(F.data.startswith('reveal:'))
    async def reveal_next(c:CallbackQuery):
        try: _,raw_id,raw_stage=c.data.split(':',2); oc_id=int(raw_id); stage=int(raw_stage)
        except ValueError: await c.answer('Этап открытия не найден.',show_alert=True); return
        if not 1<=stage<=6: await c.answer('Все характеристики уже открыты.'); return
        async with Session() as s:
            oc=await s.get(OwnedCard,oc_id)
            if not oc or oc.user_id!=c.from_user.id:
                await c.answer('Эта карточка вам не принадлежит.',show_alert=True); return
            card=await s.get(Card,oc.card_id)
            if not card: await c.answer('Карточка не найдена.',show_alert=True); return
            reveal=pack_reveal_text(card,oc,stage)
        await c.message.edit_text(reveal,reply_markup=None if stage>=6 else reveal_keyboard(oc_id,stage),parse_mode='HTML')
        if stage>=6:
            caption=(f'🎉 <b>{html.escape(card.player_name)}</b>\n⭐ {card.ovr} OVR · {card.position} · {rarity_label(card.rarity)}'
                f'\n🌍 {html.escape(card.country or "—")} · 🏆 {html.escape(card.league or "—")}'
                +(f'\n🏒 Клуб: {html.escape(card.club or "—")}' if card.league not in ('Завершил карьеру','Завершили карьеру') else '')
                +'\n🃏 Карточка добавлена в коллекцию!')
            await answer_card_photo(c.message,card,caption,reply_markup=reveal_keyboard(oc_id,stage),session=s)
        await c.answer()

    @dp.message(Command('play'))
    @dp.message(F.text=='🎮 Играть')
    async def play(m):
        await matches(m)

    async def matches(m):
        async with Session() as s:
            try: u=await active_user(s,m.from_user)
            except ValueError as e: await m.answer(str(e)); return
            queue=await s.get(MatchQueue,u.id)
            cancellable=await s.scalar(select(Match).where(
                or_(Match.home_user_id==u.id,Match.away_user_id==u.id),
                Match.status.in_(['challenge','queued'])
            ).order_by(Match.id.desc()))
            caption='🏒 МАТЧИ\n\nВыберите режим:'
            kb=InlineKeyboardBuilder()
            kb.button(text='🏆 Рейтинговый матч',callback_data='pvp_start')
            kb.button(text='🤝 Матч по ID',callback_data='friendly_id_start')
            if queue or cancellable:
                kb.button(text='❌ Отменить поиск / зависший матч',callback_data='match_cancel_menu')
            elif await s.scalar(select(Match.id).where(
                or_(Match.home_user_id==u.id,Match.away_user_id==u.id),
                Match.status.in_(['preparing','running'])
            )):
                caption+='\n\n🏒 Матч уже начался или готовится. Отмена недоступна.'
            kb.adjust(1)
        await send_section_photo(m,PHOTO_GAME,caption,reply_markup=kb.as_markup())

    @dp.callback_query(F.data=='match_cancel_menu')
    async def match_cancel_menu(c:CallbackQuery):
        async with Session() as s:
            queue=await s.get(MatchQueue,c.from_user.id)
            match=await s.scalar(select(Match).where(
                or_(Match.home_user_id==c.from_user.id,Match.away_user_id==c.from_user.id),
                Match.status.in_(['challenge','queued'])
            ).order_by(Match.id.desc()).with_for_update())
            if not queue and not match:
                running=await s.scalar(select(Match.id).where(
                    or_(Match.home_user_id==c.from_user.id,Match.away_user_id==c.from_user.id),
                    Match.status.in_(['preparing','running'])
                ))
                await c.answer('Матч уже начался — отмена недоступна.' if running else 'Активного поиска или ожидающего матча нет.',show_alert=True)
                return
            label=(f'поиск соперника' if queue else f'матч #{match.id} · {match.status}')
            kb=InlineKeyboardBuilder()
            kb.button(text='⚠️ Да, отменить',callback_data='match_cancel_confirm')
            kb.button(text='↩️ Назад',callback_data='match_cancel_back')
            kb.adjust(1)
        await c.message.answer(f'Отменить {label}? Если матч ожидает запуска, он будет закрыт, а зарезервированные ставки возвращены.',reply_markup=kb.as_markup())
        await c.answer()

    @dp.callback_query(F.data=='match_cancel_back')
    async def match_cancel_back(c:CallbackQuery):
        try: await c.message.edit_reply_markup(reply_markup=None)
        except Exception: pass
        await c.answer('Отмена не выполнена.')

    @dp.callback_query(F.data=='match_cancel_confirm')
    async def match_cancel_confirm(c:CallbackQuery):
        opponent_id=None
        async with Session() as s:
            queue=await s.get(MatchQueue,c.from_user.id,with_for_update=True)
            match=await s.scalar(select(Match).where(
                or_(Match.home_user_id==c.from_user.id,Match.away_user_id==c.from_user.id),
                Match.status.in_(['challenge','queued'])
            ).order_by(Match.id.desc()).with_for_update())
            if queue:
                await s.delete(queue)
            if match:
                # The worker changes queued -> preparing before sending lineups.
                # Lock and re-check status so a running/preparing match cannot be cancelled.
                if match.status not in ('challenge','queued'):
                    await c.answer('Матч уже начался — отмена недоступна.',show_alert=True)
                    return
                home=await s.scalar(select(User).where(User.id==match.home_user_id).with_for_update())
                away=await s.scalar(select(User).where(User.id==match.away_user_id).with_for_update()) if match.away_user_id else None
                if match.bet and home:
                    home.coins+=match.bet
                if match.bet and match.status=='queued' and away:
                    away.coins+=match.bet
                opponent_id=match.away_user_id if match.home_user_id==c.from_user.id else match.home_user_id
                match.status='cancelled'
            if not queue and not match:
                await c.answer('Поиск или матч уже завершён.',show_alert=True)
                return
            await s.commit()
            refund=(match.bet if match and match.bet else 0)
            mid=match.id if match else None
        try: await c.message.edit_text(
            (f'❌ Матч #{mid} отменён. Зарезервированные ставки возвращены.' if match else '❌ Поиск соперника отменён. Матч не создавался.')
        )
        except Exception: pass
        if opponent_id:
            try: await c.bot.send_message(opponent_id,f'❌ Матч #{mid} отменён игроком. Зарезервированная ставка возвращена.')
            except Exception: pass
        await c.answer('Отменено.')

    friendly_steps={}
    @dp.callback_query(F.data=='friendly_id_start')
    async def friendly_id_prompt(c:CallbackQuery):
        friendly_steps[c.from_user.id]={'stage':'id'}
        kb=InlineKeyboardBuilder()
        kb.button(text='❌ Отмена',callback_data='friendly_id_cancel')
        await c.message.answer(
            'Введите Telegram ID соперника для товарищеского матча. Следующим сообщением можно будет указать ставку монетами (0 — без ставки).',
            reply_markup=kb.as_markup()
        )
        await c.answer()

    @dp.callback_query(F.data=='friendly_id_cancel')
    async def friendly_id_cancel(c:CallbackQuery):
        if c.from_user.id in friendly_steps:
            friendly_steps.pop(c.from_user.id,None)
            if c.message:
                try:
                    await c.message.edit_text('❌ Создание вызова отменено. Матч не создавался.')
                except Exception:
                    await c.message.answer('❌ Создание вызова отменено. Матч не создавался.')
            await c.answer('Отменено.')
            return
        await c.answer('Сейчас нет активного ввода ID или ставки.',show_alert=True)

    @dp.message(lambda m: m.from_user.id in friendly_steps and not (m.text or '').startswith('/'))
    async def friendly_id_submit(m:Message):
        state=friendly_steps.get(m.from_user.id) or {}
        raw=(m.text or '').strip()
        if state.get('stage')=='id':
            if not raw.isdigit():
                await m.answer('ID должен состоять только из цифр. Попробуйте ещё раз или отправьте /cancelchallenge.')
                return
            target=int(raw)
            if target==m.from_user.id:
                await m.answer('Нельзя вызвать самого себя. Введите ID другого игрока.')
                return
            state.update(stage='bet',target=target)
            friendly_steps[m.from_user.id]=state
            await m.answer('Введите размер ставки в монетах с каждого игрока. Отправьте 0, если хотите сыграть без ставки.')
            return
        if state.get('stage')!='bet':
            friendly_steps.pop(m.from_user.id,None)
            await m.answer('Состояние создания матча сброшено. Начните заново в разделе «Матчи».')
            return
        if not raw.isdigit():
            await m.answer('Ставка должна быть целым числом от 0 до 1 000 000 монет.')
            return
        bet=int(raw)
        if bet<0 or bet>1_000_000:
            await m.answer('Ставка должна быть от 0 до 1 000 000 монет.')
            return
        target=int(state['target'])
        friendly_steps.pop(m.from_user.id,None)
        async with Session() as s:
            try:
                u=await active_user(s,m.from_user)
                u=await s.scalar(select(User).where(User.id==u.id).with_for_update())
                target_user=await s.get(User,target)
                if not target_user or target_user.is_banned: raise ValueError('Игрок не найден или заблокирован.')
                if u.coins<bet: raise ValueError('Недостаточно монет для выбранной ставки.')
                rows=await lineup(s,u.id); cards=[x for _,x in rows]
                if len(rows)!=6 or {x.position for x in cards}!=set(POSITIONS):
                    raise ValueError('Сначала соберите полный состав из шести разных позиций.')
                active_match=await s.scalar(select(Match.id).where(
                    or_(Match.home_user_id==u.id,Match.away_user_id==u.id),
                    Match.status.in_(['queued','preparing','running','challenge'])
                ))
                if active_match:
                    raise ValueError(f'У вас уже есть активный матч #{active_match}. Завершите его или дождитесь результата.')
                # Starting a direct challenge replaces the caller's matchmaking
                # search; otherwise a leftover queue row falsely blocks the challenge.
                own_queue=await s.get(MatchQueue,u.id,with_for_update=True)
                if own_queue:
                    await s.delete(own_queue)
                target_match=await s.scalar(select(Match.id).where(
                    or_(Match.home_user_id==target,Match.away_user_id==target),
                    Match.status.in_(['queued','preparing','running','challenge'])
                ))
                target_queue=await s.get(MatchQueue,target)
                if target_match:
                    raise ValueError(f'У выбранного игрока уже есть активный матч #{target_match}.')
                if target_queue:
                    raise ValueError('Выбранный игрок сейчас ищет соперника. Пусть он завершит или отменит поиск.')
                from .game import team_power
                u.coins-=bet
                match=Match(mode='challenge',status='challenge',home_user_id=u.id,away_user_id=target,
                    home_name=u.first_name or str(u.id),away_name=target_user.first_name or str(target),
                    home_power=team_power(cards),home_goalie=next(x.ovr for x in cards if x.position=='G'),bet=bet)
                s.add(match); await s.commit(); await s.refresh(match)
                kb=InlineKeyboardBuilder()
                kb.button(text='✅ Принять матч',callback_data=f'chacc:{match.id}')
                kb.button(text='❌ Отклонить',callback_data=f'chdec:{match.id}')
                kb.adjust(1)
                try:
                    await m.bot.send_message(
                        target,
                        f'🏒 Товарищеский вызов от {u.first_name or u.id}. Матч #{match.id}.\n'
                        f'💰 Ставка: {bet:,} 🪙 с каждого игрока.' if bet else
                        f'🏒 Товарищеский вызов от {u.first_name or u.id}. Матч #{match.id}, без ставки.',
                        reply_markup=kb.as_markup()
                    )
                except Exception:
                    u.coins+=bet
                    match.status='delivery_failed'
                    await s.commit()
                    await m.answer('Не удалось доставить вызов. Ставка возвращена. Убедитесь, что соперник запускал бота.')
                    return
                await m.answer(
                    f'Вызов отправлен игроку {target}. '
                    f'Ваша ставка {bet:,} 🪙 зарезервирована.' if bet else
                    f'Вызов отправлен игроку {target}. Матч без ставки. Ожидаем подтверждения.'
                )
            except ValueError as e:
                await m.answer(str(e))

    @dp.callback_query(F.data=='pve_start')
    async def pve_from_menu(c:CallbackQuery):
        async with Session() as s:
            try:
                u=await active_user(s,c.from_user)
                league=league_for_rating(u.rating)
                match=await start_pve_match(s,u,league)
                await c.message.answer(
                    f'🤖 Матч против бота запущен! Соперник: {league}. '
                    f'Награда за победу — {match.reward} 🪙, за поражение — половина. '
                    f'ID матча #{match.id}. /match'
                )
            except ValueError as e:
                await c.answer(str(e),show_alert=True); return
        await c.answer()

    @dp.callback_query(F.data.startswith('pve_after_timeout:'))
    async def pve_after_timeout(c:CallbackQuery):
        try: mid=int(c.data.split(':',1)[1])
        except ValueError:
            await c.answer('Некорректный номер поиска.',show_alert=True); return
        async with Session() as s:
            mt=await s.get(MatchQueue,c.from_user.id)
            if not mt:
                await c.answer('Поиск уже завершён или отменён — соперник мог найтись.',show_alert=True); return
            await s.delete(mt)
            await s.commit()
            try:
                u=await active_user(s,c.from_user)
                league=league_for_rating(u.rating)
                match=await start_pve_match(s,u,league)
            except ValueError as e:
                await c.answer(str(e),show_alert=True); return
        await c.message.edit_text('🔎 Поиск соперника отменён.')
        await c.message.answer(
            f'🤖 Матч против бота запущен! Соперник: {league}. '
            f'Награда за победу — {match.reward} 🪙, за поражение — половина. '
            f'ID матча #{match.id}. /match'
        )
        await c.answer('Поиск отменён, запускаю матч с ботом.')

    @dp.callback_query(F.data=='pvp_start')
    async def queue_from_menu(c:CallbackQuery):
        ranked=True
        async with Session() as s:
            try:
                u=await active_user(s,c.from_user)
                match=await start_pvp_queue(s,u,ranked)
                if isinstance(match,Match):
                    await c.bot.send_message(match.home_user_id,f'✅ Соперник найден! Матч #{match.id}: {match.home_name} — {u.first_name or u.id}. Матч начинается.')
                    await c.message.answer(f'✅ Соперник найден! Матч #{match.id} начинается.')
                else:
                    kb=InlineKeyboardBuilder(); kb.button(text='❌ Отменить поиск',callback_data=f'match_cancel:{u.id}')
                    status_msg=await c.message.answer('🔎 Ищем соперника в вашей лиге. Номер матча появится только после старта игры.',reply_markup=kb.as_markup())
                    async def countdown():
                        for left in (25,20,15,10,5,0):
                            await asyncio.sleep(5)
                            async with Session() as check:
                                current=await check.get(MatchQueue,u.id)
                                if not current: return
                                try:
                                    await status_msg.edit_text(f'🔎 Ищем соперника в вашей лиге: {left} сек.\nНомер матча появится после старта игры.',reply_markup=kb.as_markup())
                                except Exception: pass
                        # The 30-second fallback is triggered here as well as by the worker,
                        # so the offer still appears if the worker polling loop is delayed.
                        async with Session() as check:
                            current=await check.get(MatchQueue,u.id,with_for_update=True)
                            if not current or current.mode not in ('pvp','ranked') or current.bot_offer_sent:
                                return
                            current.bot_offer_sent=True
                            await check.commit()
                        offer_kb=InlineKeyboardBuilder()
                        offer_kb.button(text='🎮 Играть с ботом',callback_data='matchbot:start')
                        await c.bot.send_message(
                            u.id,
                            '🔎 Не удалось найти соперника за 30 секунд. Поиск можно продолжить или сыграть с ботом.',
                            reply_markup=offer_kb.as_markup()
                        )
                    asyncio.create_task(countdown())
            except ValueError as e: await c.answer(str(e),show_alert=True); return
        await c.answer()

        # Legacy ranked button now redirects to the unified regular match queue.
    @dp.callback_query(F.data=='ranked_start')
    async def ranked_queue_from_menu(c:CallbackQuery):
        await queue_from_menu(c)

    @dp.callback_query(F.data.startswith('pve:'))
    async def legacy_pve_redirect(c:CallbackQuery):
        await queue_from_menu(c)

    @dp.message(Command('pvp'))
    async def pvp(m):
        async with Session() as s:
            try:
                u=await active_user(s,m.from_user); match=await start_pvp_queue(s,u,False)
                search_message=await m.answer('🔎 Поиск соперника запущен…\n⏳ До предложения сыграть с ботом: <b>30</b> сек.',parse_mode='HTML')
                asyncio.create_task(show_matchmaking_countdown(m.bot,search_message.chat.id,search_message.message_id,u.id))
            except ValueError as e: await m.answer(str(e))

    @dp.message(Command('ranked'))
    async def ranked(m):
        async with Session() as s:
            try:
                u=await active_user(s,m.from_user); match=await start_pvp_queue(s,u,True)
                search_message=await m.answer(f'🏆 Поиск рейтингового соперника запущен. Лига: {league_for_rating(u.rating)} · рейтинг {u.rating}.\n⏳ До предложения сыграть с ботом: <b>30</b> сек.',parse_mode='HTML')
                asyncio.create_task(show_matchmaking_countdown(m.bot,search_message.chat.id,search_message.message_id,u.id))
            except ValueError as e: await m.answer(str(e))

    @dp.message(Command('challenge'))
    async def challenge(m):
        try:
            parts=m.text.split(); target=int(parts[1]); bet=int(parts[2]) if len(parts)>2 else 0
            if bet<0 or bet>1_000_000: raise ValueError()
        except: await m.answer('Формат: /challenge USER_ID [ставка_в_монетах]'); return
        async with Session() as s:
            try:
                u=await active_user(s,m.from_user); target_user=await s.get(User,target)
                if not target_user or target_user.is_banned: raise ValueError('Игрок не найден или заблокирован.')
                if target==u.id: raise ValueError('Нельзя вызвать самого себя.')
                u=await s.scalar(select(User).where(User.id==u.id).with_for_update())
                if u.coins<bet: raise ValueError('Недостаточно монет для ставки.')
                rows=await lineup(s,u.id); cards=[c for _,c in rows]
                if len(rows)!=6 or {c.position for _,c in rows}!=set(POSITIONS): raise ValueError('Сначала соберите полный состав из шести разных позиций.')
                active=await s.scalar(select(Match.id).where(or_(Match.home_user_id==u.id,Match.away_user_id==u.id),Match.status.in_(['queued','running','challenge']))) or await s.get(MatchQueue,u.id)
                target_active=await s.scalar(select(Match.id).where(or_(Match.home_user_id==target,Match.away_user_id==target),Match.status.in_(['queued','running','challenge']))) or await s.get(MatchQueue,target)
                if active: raise ValueError('У вас уже есть активный матч.')
                if target_active: raise ValueError('У выбранного игрока уже есть активный матч.')
                from .game import team_power
                u.coins-=bet
                match=Match(mode='challenge',status='challenge',home_user_id=u.id,away_user_id=target,
                    home_name=u.first_name or str(u.id),away_name=target_user.first_name or str(target),
                    home_power=team_power(cards),home_goalie=next(c.ovr for c in cards if c.position=='G'),bet=bet)
                s.add(match); await s.commit(); await s.refresh(match)
                kb=InlineKeyboardBuilder(); kb.button(text='✅ Принять вызов',callback_data=f'chacc:{match.id}'); kb.button(text='❌ Отклонить',callback_data=f'chdec:{match.id}'); kb.adjust(1)
                try:
                    await m.bot.send_message(target,f'🏒 Вас вызывают на матч!\nИгрок: {u.first_name or u.id}\nСтавка: {bet} 🪙 с каждого. Матч #{match.id}',reply_markup=kb.as_markup())
                except Exception:
                    u.coins+=bet; match.status='delivery_failed'; await s.commit()
                    await m.answer('Не удалось доставить вызов игроку. Ставка возвращена; проверьте ID и убедитесь, что игрок запускал бота.')
                    return
                await m.answer(f'Вызов отправлен игроку {target}. Ваша ставка зарезервирована.')
            except ValueError as e: await m.answer(str(e))

    @dp.callback_query(F.data.startswith('chacc:'))
    async def challenge_accept(c:CallbackQuery):
        mid=int(c.data.split(':')[1])
        async with Session() as s:
            m=await s.scalar(select(Match).where(Match.id==mid).with_for_update())
            if not m or m.status!='challenge' or m.away_user_id!=c.from_user.id: await c.answer('Вызов уже недоступен.',show_alert=True); return
            try: u=await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            active=await s.scalar(select(Match.id).where(or_(Match.home_user_id==u.id,Match.away_user_id==u.id),Match.id!=mid,Match.status.in_(['queued','running','challenge']))) or await s.get(MatchQueue,u.id)
            if active: await c.answer('У вас уже есть другой активный матч.',show_alert=True); return
            u=await s.scalar(select(User).where(User.id==u.id).with_for_update())
            if u.coins<m.bet: await c.answer('Недостаточно монет для ставки.',show_alert=True); return
            rows=await lineup(s,u.id); cards=[x for _,x in rows]
            if len(rows)!=6 or {x.position for _,x in rows}!=set(POSITIONS): await c.answer('Сначала соберите полный состав из шести разных позиций.',show_alert=True); return
            from .game import team_power
            u.coins-=m.bet
            m.away_power=team_power(cards)
            m.away_goalie=next(x.ovr for x in cards)
            m.status='queued'
            await s.commit()
            await c.answer('Матч запускается!')
            await c.message.answer(
                f'✅ Вызов #{mid} принят. Подготавливаем составы и запускаем матч.\n'
                f'💰 Ставка: {m.bet:,} 🪙 с каждого.' if m.bet else
                f'✅ Вызов #{mid} принят. Подготавливаем составы и запускаем матч без ставки.'
            )
            try:
                await c.bot.send_message(
                    m.home_user_id,
                    f'✅ Игрок принял ваш вызов. Матч #{mid} запускается.\n'
                    f'💰 Ставка: {m.bet:,} 🪙 с каждого.' if m.bet else
                    f'✅ Игрок принял ваш вызов. Матч #{mid} запускается без ставки.'
                )
            except Exception:
                pass
        # The challenge becomes queued only after acceptance. Explicitly start
        # processing now instead of relying solely on the periodic worker poll.
        asyncio.create_task(process_match(mid,c.bot),name=f'challenge-match-{mid}')

    @dp.callback_query(F.data.startswith('chdec:'))
    async def challenge_decline(c:CallbackQuery):
        mid=int(c.data.split(':')[1])
        async with Session() as s:
            m=await s.scalar(select(Match).where(Match.id==mid).with_for_update())
            if not m or m.status!='challenge' or m.away_user_id!=c.from_user.id: await c.answer('Вызов уже недоступен.',show_alert=True); return
            u=await s.scalar(select(User).where(User.id==m.home_user_id).with_for_update()); u.coins+=m.bet; m.status='declined'; await s.commit()
            await c.bot.send_message(m.home_user_id,'Игрок отклонил вызов. Зарезервированная ставка возвращена.')
        await c.answer('Вызов отклонён.')

    @dp.message(Command('cancelchallenge'))
    async def cancel_challenge(m):
        if m.from_user.id in friendly_steps:
            friendly_steps.pop(m.from_user.id,None); await m.answer('Создание вызова отменено.'); return
        async with Session() as s:
            row=await s.scalar(select(Match).where(Match.home_user_id==m.from_user.id,Match.status=='challenge').order_by(Match.id.desc()).with_for_update())
            if not row: await m.answer('Активного исходящего вызова нет.'); return
            owner=await s.scalar(select(User).where(User.id==m.from_user.id).with_for_update())
            owner.coins+=row.bet; row.status='cancelled'; await s.commit()
            try: await m.bot.send_message(row.away_user_id,f'Вызов #{row.id} отменён отправителем.')
            except Exception: pass
            await m.answer(f'Вызов #{row.id} отменён. Ставка {row.bet} 🪙 возвращена.')


    @dp.callback_query(F.data == 'matchbot:start')
    async def matchbot_start_button(c:CallbackQuery):
        async with Session() as s:
            queue=await s.get(MatchQueue,c.from_user.id,with_for_update=True)
            if not queue or queue.mode not in ('pvp','ranked'):
                await c.answer('Поиск уже завершён или отменён.',show_alert=True)
                return
            active=await s.scalar(select(Match.id).where(
                or_(Match.home_user_id==c.from_user.id,Match.away_user_id==c.from_user.id),
                Match.status.in_(['queued','challenge','running'])
            ))
            if active:
                await s.delete(queue)
                await s.commit()
                await c.answer('У вас уже начался другой матч.',show_alert=True)
                return
            match=Match(mode='bot',status='queued',home_user_id=c.from_user.id,away_user_id=0,
                home_name=queue.home_name,away_name=f'Клуб КХЛ · {queue.league}',
                home_power=queue.home_power,away_power=queue.home_power,
                home_goalie=queue.home_goalie,away_goalie=queue.home_power,league=queue.league)
            s.add(match)
            await s.delete(queue)
            await s.commit()
            await s.refresh(match)
            match_id=match.id
        await c.answer('Матч с ботом создан!')
        try:
            await c.message.edit_text(f'🤖 Соперник не найден — вы выбрали игру с ботом. Начинается матч #{match_id}!')
        except Exception:
            pass
        # Start the full simulation here; prepare_match() alone only sends lineups.
        await process_match(match_id,c.bot)

    @dp.callback_query(F.data.startswith('match_cancel:'))
    async def match_cancel_button(c:CallbackQuery):
        try: mid=int(c.data.split(':',1)[1])
        except ValueError: await c.answer('Некорректный номер матча.',show_alert=True); return
        async with Session() as s:
            mt=await s.get(MatchQueue,c.from_user.id)
            if not mt:
                await c.answer('Этот поиск уже завершён или отменён.',show_alert=True); return
            await s.delete(mt); await s.commit()
        await c.message.edit_text('❌ Поиск отменён. Матч не создавался.')
        await c.answer('Поиск отменён.')

    @dp.message(Command('startmatch'))
    @dp.message(F.text.casefold() == 'старт')
    async def start_match_now(m):
        async with Session() as s:
            mt=await s.scalar(select(Match).where(
                or_(Match.home_user_id==m.from_user.id,Match.away_user_id==m.from_user.id),
                Match.status.in_(['queued','running'])
            ).order_by(Match.id.desc()))
            if not mt:
                await m.answer('Нет ожидающего матча. Сначала запустите поиск соперника через /pvp.')
                return
            mid=mt.id
            status=mt.status
        if status in ('queued','running'):
            await m.answer(f'🚨 Запускаю или возобновляю трансляцию матча #{mid}.')
            await process_match(mid,m.bot)

    @dp.message(Command('match'))
    async def match_status(m):
        async with Session() as s:
            try: await active_user(s,m.from_user)
            except ValueError as e: await m.answer(str(e)); return
            queue=await s.get(MatchQueue,m.from_user.id)
            if queue:
                await m.answer(f'🔎 Поиск соперника продолжается в лиге {queue.league}. Номер матча появится после начала игры.')
                return
            mt=await get_match_for_user(s,m.from_user.id)
            if not mt: await m.answer('Матчей пока нет.'); return
            if mt.status=='challenge': await m.answer(f'⏳ Ожидается ответ на вызов #{mt.id}.'); return
            if mt.status in ('queued','running'):
                events=mt.events or []; recent=events[max(0,mt.event_index-5):mt.event_index]
                await m.answer(f'🏒 Матч #{mt.id} · статус: {mt.status}\nСчёт: {mt.home_score}:{mt.away_score}\nМинута: {mt.minute}\n'+'\n'.join(e['text'] for e in recent))
            elif mt.status=='completed':
                await m.answer(f'🏁 Матч #{mt.id}: {mt.home_name} {mt.home_score}:{mt.away_score} {mt.away_name}\nRating Δ: {mt.rating_change}\n'+ '\n'.join(e['text'] for e in (mt.events or [])[-5:]))
            else: await m.answer(f'Последний матч #{mt.id}: {mt.status}.')

    @dp.message(Command('cancelmatch'))
    async def cancel_match(m):
        async with Session() as s:
            mt=await s.get(MatchQueue,m.from_user.id)
            if not mt: await m.answer('Активного поиска нет.'); return
            await s.delete(mt); await s.commit(); await m.answer('Поиск отменён. Матч не создавался.')

    @dp.message(Command('sell'))
    async def sell(m):
        try: _,oid,price=m.text.split(); oid=int(oid); price=int(price)
        except: await m.answer('Формат: /sell OWNED_CARD_ID PRICE'); return
        async with Session() as s:
            try:
                await active_user(s,m.from_user); listing=await create_market_listing(s,m.from_user.id,oid,price)
                await m.answer(f'🏪 Лот #{listing.id} выставлен за {price} 🪙.');
            except ValueError as e: await m.answer(str(e))

    @dp.message(Command('delist'))
    async def delist(m):
        try: lid=int(m.text.split()[1])
        except: await m.answer('Формат: /delist LISTING_ID'); return
        async with Session() as s:
            listing=await s.scalar(select(MarketListing).where(MarketListing.id==lid).with_for_update())
            if not listing or listing.seller_id!=m.from_user.id or listing.status!='active': await m.answer('Лот недоступен.'); return
            oc=await s.get(OwnedCard,listing.owned_card_id)
            if oc: oc.locked=False
            listing.status='cancelled'; await s.commit(); await m.answer('Лот снят с рынка.')

    @dp.message(Command('trade_cancel'))
    async def trade_cancel(m):
        try: oid=int(m.text.split()[1])
        except: await m.answer('Формат: /trade_cancel OFFER_ID'); return
        async with Session() as s:
            offer=await s.scalar(select(TradeOffer).where(TradeOffer.id==oid).with_for_update())
            if not offer or offer.sender_id!=m.from_user.id or offer.status!='pending': await m.answer('Предложение недоступно.'); return
            for cid in offer.give_card_ids+offer.receive_card_ids:
                oc=await s.get(OwnedCard,cid)
                if oc: oc.locked=False
            offer.status='cancelled'; await s.commit(); await m.answer('Предложение отменено.')

    market_steps={}
    def market_keyboard():
        kb=InlineKeyboardBuilder()
        kb.button(text='🛍 Смотреть лоты',callback_data='market:current')
        kb.button(text='➕ Выставить карточку',callback_data='market:sell')
        kb.button(text='📦 Мои лоты',callback_data='market:mine')
        kb.button(text='⬅️ Главное меню',callback_data='player:home')
        kb.adjust(1); return kb.as_markup()

    @dp.message(F.text=='🏪 Рынок')
    @dp.message(Command('market'))
    async def market(m):
        await m.answer('🏪 РЫНОК КАРТОЧЕК\nВыберите действие:',reply_markup=market_keyboard())

    async def render_market_sell(message,s,uid,page=0,league=None,pos=None,rarity=None):
        cond=[OwnedCard.user_id==uid,OwnedCard.slot=='',OwnedCard.locked.is_(False)]
        if league: cond.append(Card.league==league)
        if pos: cond.append(Card.position==pos)
        if rarity: cond.append(Card.rarity==rarity)
        total=await s.scalar(select(func.count(OwnedCard.id)).join(Card,Card.id==OwnedCard.card_id).where(*cond)) or 0
        page_size=8; pages=max(1,(total+page_size-1)//page_size); page=min(max(0,page),pages-1)
        rows=(await s.execute(select(OwnedCard.id,Card.player_name,Card.ovr,Card.position)
            .join(Card,Card.id==OwnedCard.card_id).where(*cond)
            .order_by(OwnedCard.id.desc()).offset(page*page_size).limit(page_size))).all()
        kb=InlineKeyboardBuilder()
        for oid,name,ovr,position in rows:
            kb.button(text=f'{name} · {ovr} OVR · {position}',callback_data=f'marketcard:{oid}')
        if page>0: kb.button(text='⬅️ Предыдущая',callback_data=f'market:sell:{page-1}:{league or "-"}:{pos or "-"}:{rarity or "-"}')
        if (page+1)*page_size<total: kb.button(text='Следующая ➡️',callback_data=f'market:sell:{page+1}:{league or "-"}:{pos or "-"}:{rarity or "-"}')
        kb.button(text='🔎 Фильтр',callback_data=f'market:sellfilters:{league or "-"}:{pos or "-"}:{rarity or "-"}')
        kb.button(text='⬅️ Назад',callback_data='market:home'); kb.adjust(1)
        filters=f'{league or "все лиги"} · {pos or "все позиции"} · {rarity_label(rarity) if rarity else "все редкости"}'
        title=f'Выберите карточку для выставления · {page+1}/{pages}\nФильтры: {filters}\n'
        await message.edit_text(title+('\n'.join(f'{name} · {ovr} OVR · {position}' for _,name,ovr,position in rows) if rows else 'Нет свободных карточек по этим фильтрам.'),reply_markup=kb.as_markup())

    @dp.callback_query(F.data.startswith('market:'))
    async def market_menu_action(c:CallbackQuery):
        action=c.data.split(':',1)[1]
        async with Session() as s:
            try: await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            if action=='sell' or action.startswith('sell:'):
                parts=action.split(':')
                try: page=max(0,int(parts[1])) if len(parts)>1 else 0
                except ValueError: page=0
                vals=[None if x=='-' else x for x in parts[2:5]]
                vals=(vals+[None,None,None])[:3]
                await render_market_sell(c.message,s,c.from_user.id,page,*vals)
            elif action.startswith('sellfilters:'):
                vals=[None if x=='-' else x for x in action.split(':')[1:4]]
                vals=(vals+[None,None,None])[:3]
                kb=InlineKeyboardBuilder()
                for kind,label in [('league','🏒 Лиги'),('position','📍 Позиции'),('rarity','🏷️ Редкости')]:
                    kb.button(text=label,callback_data=f'market:sellfilter:{kind}:{vals[0] or "-"}:{vals[1] or "-"}:{vals[2] or "-"}')
                kb.button(text='♻️ Сбросить фильтры',callback_data='market:sell:0:-:-:-')
                kb.button(text='⬅️ К карточкам',callback_data=f'market:sell:0:{vals[0] or "-"}:{vals[1] or "-"}:{vals[2] or "-"}'); kb.adjust(1)
                await c.message.edit_text('🔎 ФИЛЬТР КАРТОЧЕК ДЛЯ РЫНКА',reply_markup=kb.as_markup())
            elif action.startswith('sellfilter:'):
                parts=action.split(':'); kind=parts[1]
                vals=[None if x=='-' else x for x in parts[2:5]]
                vals=(vals+[None,None,None])[:3]
                col={'league':Card.league,'position':Card.position,'rarity':Card.rarity}.get(kind)
                if col is None: await c.answer('Фильтр не найден.',show_alert=True); return
                cond=[OwnedCard.user_id==c.from_user.id,OwnedCard.slot=='',OwnedCard.locked.is_(False)]
                query=select(col).join(OwnedCard,OwnedCard.card_id==Card.id).where(*cond,col.is_not(None))
                if kind!='league': query=query.where(col!='')
                options=list((await s.scalars(query.distinct().order_by(col))).all())
                kb=InlineKeyboardBuilder()
                for value in options:
                    f={'league':vals[0],'position':vals[1],'rarity':vals[2]}; f[kind]=value
                    kb.button(text=rarity_label(value) if kind=='rarity' else str(value),
                        callback_data=f'market:sell:0:{f["league"] or "-"}:{f["position"] or "-"}:{f["rarity"] or "-"}')
                kb.button(text='⬅️ К фильтрам',callback_data=f'market:sellfilters:{vals[0] or "-"}:{vals[1] or "-"}:{vals[2] or "-"}'); kb.adjust(1)
                await c.message.edit_text('Выберите значение фильтра:',reply_markup=kb.as_markup())
            elif action.startswith('current'):
                try: page=max(0,int(action.split(':',1)[1])) if ':' in action else 0
                except ValueError: page=0
                page_size=5
                total=await s.scalar(select(func.count(MarketListing.id)).where(MarketListing.status=='active')) or 0
                pages=max(1,(total+page_size-1)//page_size)
                page=min(page,pages-1)
                listings=(await s.scalars(select(MarketListing).where(MarketListing.status=='active').order_by(desc(MarketListing.created_at),desc(MarketListing.id)).offset(page*page_size).limit(page_size))).all()
                lines=[f'🏪 АКТИВНЫЕ ЛОТЫ · Страница {page+1}/{pages}']; kb=InlineKeyboardBuilder(); count=0
                for listing in listings:
                    oc=await s.get(OwnedCard,listing.owned_card_id); card=await s.get(Card,oc.card_id) if oc else None
                    seller=await s.get(User,listing.seller_id)
                    if card:
                        lines.append(f'\n{card.player_name} · {card.ovr} OVR · {rarity_label(card.rarity)}\nПродавец: {seller.first_name or seller.id if seller else "игрок"}\nЦена: {listing.price} 🪙')
                        kb.button(text=f'🃏 {card.player_name} · {card.ovr} OVR · {listing.price} 🪙',callback_data=f'marketlot:{listing.id}:{page}'); count+=1
                if not count: lines.append('\nПока нет активных лотов.')
                if page>0: kb.button(text='⬅️ Предыдущая',callback_data=f'market:current:{page-1}')
                if page+1<pages: kb.button(text='Следующая ➡️',callback_data=f'market:current:{page+1}')
                kb.button(text='⬅️ Назад',callback_data='market:home'); kb.adjust(1)
                try: await c.message.edit_text('\n'.join(lines),reply_markup=kb.as_markup(),parse_mode='HTML')
                except Exception: await c.message.answer('\n'.join(lines),reply_markup=kb.as_markup(),parse_mode='HTML')
            elif action=='mine':
                listings=(await s.scalars(select(MarketListing).where(MarketListing.seller_id==c.from_user.id,MarketListing.status=='active').order_by(desc(MarketListing.created_at)))).all()
                kb=InlineKeyboardBuilder(); lines=['📦 МОИ ЛОТЫ']
                for listing in listings:
                    oc=await s.get(OwnedCard,listing.owned_card_id); card=await s.get(Card,oc.card_id) if oc else None
                    if card:
                        lines.append(f'\n{card.player_name} · {card.ovr} OVR · {listing.price} 🪙')
                        kb.button(text=f'❌ Снять · {card.player_name}',callback_data=f'marketdelist:{listing.id}')
                if not listings: lines.append('\nУ вас нет активных лотов.')
                kb.button(text='⬅️ Назад',callback_data='market:home'); kb.adjust(1)
                await c.message.answer('\n'.join(lines),reply_markup=kb.as_markup())
            elif action=='home':
                await c.message.answer('🏪 РЫНОК КАРТОЧЕК\nВыберите действие:',reply_markup=market_keyboard())
        await c.answer()

    @dp.callback_query(F.data.startswith('marketcard:'))
    async def market_card_selected(c:CallbackQuery):
        try: oid=int(c.data.split(':',1)[1])
        except ValueError: await c.answer('Карточка не найдена.',show_alert=True); return
        async with Session() as s:
            oc=await s.get(OwnedCard,oid); card=await s.get(Card,oc.card_id) if oc else None
            if not oc or oc.user_id!=c.from_user.id or oc.slot or oc.locked or not card:
                await c.answer('Эта карточка больше недоступна.',show_alert=True); return
            market_steps[c.from_user.id]={'owned_id':oid}
        await c.message.answer(f'Вы выбрали {card.player_name} · {card.ovr} OVR.\nВведите цену в монетах одним числом. Для отмены /cancelmarket.')
        await c.answer()

    @dp.message(lambda m: m.from_user.id in market_steps and not (m.text or '').startswith('/'))
    async def market_price_input(m:Message):
        try: price=int((m.text or '').strip())
        except ValueError: await m.answer('Введите цену целым числом или /cancelmarket для отмены.'); return
        state=market_steps.get(m.from_user.id,{})
        async with Session() as s:
            try:
                await active_user(s,m.from_user)
                listing=await create_market_listing(s,m.from_user.id,state['owned_id'],price)
                market_steps.pop(m.from_user.id,None)
                await m.answer(f'✅ Карточка выставлена на рынок за {price} 🪙.')
            except (ValueError,KeyError) as e: await m.answer(str(e))

    @dp.callback_query(F.data.startswith('cardsellhalf:'))
    async def card_sell_half(c:CallbackQuery):
        try: oid=int(c.data.split(':',1)[1])
        except ValueError:
            await c.answer('Карточка не найдена.',show_alert=True); return
        async with Session() as s:
            oc=await s.scalar(select(OwnedCard).where(OwnedCard.id==oid).with_for_update())
            if not oc or oc.user_id!=c.from_user.id or oc.slot or oc.locked:
                await c.answer('Можно продать только свободную незаблокированную карточку.',show_alert=True); return
            card=await s.get(Card,oc.card_id)
            user=await s.scalar(select(User).where(User.id==c.from_user.id).with_for_update())
            if not card or not user:
                await c.answer('Карточка или игрок не найдены.',show_alert=True); return
            payout=card.ovr*50
            user.coins+=payout
            await s.delete(oc)
            await s.commit()
        await c.message.answer(f'💰 Карточка {card.player_name} · {card.ovr} OVR продана за половину рейтинга: {payout} 🪙.')
        await c.answer('Продано!')

    @dp.callback_query(F.data.startswith('marketlot:'))
    async def market_lot_detail(c:CallbackQuery):
        try:
            _,raw_id,raw_page=c.data.split(':',2); lid=int(raw_id); page=max(0,int(raw_page))
        except ValueError:
            await c.answer('Лот не найден.',show_alert=True); return
        async with Session() as s:
            listing=await s.get(MarketListing,lid)
            if not listing or listing.status!='active':
                await c.answer('Лот уже недоступен.',show_alert=True); return
            oc=await s.get(OwnedCard,listing.owned_card_id)
            card=await s.get(Card,oc.card_id) if oc else None
            seller=await s.get(User,listing.seller_id)
            if not card:
                await c.answer('Карточка не найдена.',show_alert=True); return
            caption=(f'🏪 <b>КАРТОЧКА НА РЫНКЕ</b>\n🏒 <b>{html.escape(card.player_name)}</b>'
                f'\n⭐ {card.ovr} OVR · {card.position} · {rarity_label(card.rarity)}'
                f'\n🌍 {html.escape(card.country or "—")} · 🏆 {html.escape(card.league or "—")}'
                +(f'\n🏒 Клуб: {html.escape(card.club or "—")}' if card.league not in ('Завершил карьеру','Завершили карьеру') else '')
                +f'\n👤 Продавец: {html.escape((seller.first_name or str(seller.id)) if seller else "Игрок")}'
                +f'\n💰 Цена: <b>{listing.price} 🪙</b>')
            kb=InlineKeyboardBuilder()
            kb.button(text=f'🛒 Купить за {listing.price} 🪙',callback_data=f'marketbuy:{listing.id}')
            kb.button(text='⬅️ Назад к лотам',callback_data=f'market:current:{page}')
            kb.adjust(1)
            await answer_card_photo(c.message,card,caption,reply_markup=kb.as_markup(),session=s)
        await c.answer()

    @dp.callback_query(F.data.startswith('marketbuy:'))
    async def market_buy_button(c:CallbackQuery):
        try: lid=int(c.data.split(':',1)[1])
        except ValueError: await c.answer('Лот не найден.',show_alert=True); return
        async with Session() as s:
            try:
                user=await active_user(s,c.from_user)
                listing=await s.get(MarketListing,lid)
                if not listing or listing.status!='active': raise ValueError('Лот уже недоступен.')
                seller_id=listing.seller_id; paid=listing.price
                oc=await buy_market_listing(s,user,lid); card=await s.get(Card,oc.card_id)
                await c.message.answer(f'✅ Покупка успешна!\nКарточка: {card.player_name} · {card.ovr} OVR.\nСписано: {paid} 🪙. Карточка добавлена в коллекцию.')
                try:
                    await c.bot.send_message(seller_id,f'🎉 Вашу карточку купили!\n{card.player_name} · {card.ovr} OVR продана за {paid} 🪙. Монеты зачислены на ваш баланс.')
                except Exception: pass
            except ValueError as e: await c.answer(str(e),show_alert=True); return
        await c.answer('Покупка успешна.')

    @dp.callback_query(F.data.startswith('marketdelist:'))
    async def market_delist_button(c:CallbackQuery):
        lid=int(c.data.split(':',1)[1])
        async with Session() as s:
            listing=await s.scalar(select(MarketListing).where(MarketListing.id==lid,MarketListing.seller_id==c.from_user.id,MarketListing.status=='active').with_for_update())
            if not listing: await c.answer('Лот уже недоступен.',show_alert=True); return
            oc=await s.get(OwnedCard,listing.owned_card_id)
            if oc: oc.locked=False
            listing.status='cancelled'; await s.commit()
        await c.message.answer('Лот снят с рынка.'); await c.answer()

    @dp.message(Command('cancelmarket'))
    async def market_cancel(m:Message):
        market_steps.pop(m.from_user.id,None); await m.answer('Выставление карточки отменено.')

    @dp.message(Command('buy'))
    async def buy(m):
        try: lid=int(m.text.split()[1])
        except: await m.answer('Формат: /buy LISTING_ID'); return
        async with Session() as s:
            try:
                u=await active_user(s,m.from_user)
                listing=await s.get(MarketListing,lid)
                if not listing or listing.status!='active': raise ValueError('Лот уже недоступен.')
                seller_id=listing.seller_id; paid=listing.price
                oc=await buy_market_listing(s,u,lid)
                card=await s.get(Card,oc.card_id)
                await m.answer(f'✅ Покупка успешна!\n{card.player_name} · {card.ovr} OVR. Карточка #{oc.id}.\nСписано: {paid} 🪙.')
                try: await m.bot.send_message(seller_id,f'🎉 Вашу карточку купили!\n{card.player_name} · {card.ovr} OVR продана за {paid} 🪙. Монеты зачислены на ваш баланс.')
                except Exception: pass
            except ValueError as e: await m.answer(str(e))
    trade_target_steps={}
    trade_input_steps={}
    def trade_keyboard(oid):
        kb=InlineKeyboardBuilder(); kb.button(text='✅ Принять приглашение',callback_data=f'tradeyes:{oid}'); kb.button(text='❌ Отклонить',callback_data=f'tradeno:{oid}'); kb.adjust(1); return kb.as_markup()
    def trade_edit_keyboard(oid):
        kb=InlineKeyboardBuilder()
        kb.button(text='➕ Добавить карточку',callback_data=f'trade:card:{oid}')
        kb.button(text='🪙 Указать монеты',callback_data=f'trade:coins:{oid}')
        kb.button(text='💎 Указать алмазы',callback_data=f'trade:gems:{oid}')
        kb.button(text='🔒 Подтвердить обмен',callback_data=f'trade:confirm:{oid}')
        kb.button(text='❌ Отменить обмен',callback_data=f'trade:cancel:{oid}'); kb.adjust(1); return kb.as_markup()
    async def trade_text(s,o,uid):
        users=(await s.scalars(select(User).where(User.id.in_([o.sender_id,o.receiver_id])))).all()
        user_by_id={u.id:u for u in users}
        a=user_by_id.get(o.sender_id); b=user_by_id.get(o.receiver_id)
        me=a if uid==o.sender_id else b; other=b if uid==o.sender_id else a
        p='sender' if uid==o.sender_id else 'receiver'; q='receiver' if p=='sender' else 'sender'
        n=lambda u: (u.first_name or ('@'+u.username if u.username else f'Игрок {u.id}')) if u else 'Игрок'
        left=max(0,int(((o.expires_at.replace(tzinfo=o.expires_at.tzinfo or timezone.utc) if o.expires_at else now())-now().astimezone(timezone.utc)).total_seconds()))
        give_ids=list(o.give_card_ids or []); receive_ids=list(o.receive_card_ids or [])
        ids=give_ids+receive_ids
        cards_by_owned={}
        if ids:
            rows=(await s.execute(select(OwnedCard.id,Card.player_name,Card.ovr,Card.position)
                .join(Card,Card.id==OwnedCard.card_id).where(OwnedCard.id.in_(ids)))).all()
            cards_by_owned={row.id:row for row in rows}
        lines=[f'🔁 ОБМЕН #{o.id}',f'👤 Вы: {n(me)}',f'🤝 Партнёр: {n(other)}',f'⏳ Осталось: {left//60}:{left%60:02d}']
        for label,card_ids in ((n(me),give_ids if p=='sender' else receive_ids),(n(other),receive_ids if p=='sender' else give_ids)):
            lines.append(f'🃏 Карточки {label}:')
            for cid in card_ids:
                card=cards_by_owned.get(cid)
                if card: lines.append(f' • {card.player_name} · {card.ovr} OVR · {card.position}')
            if not card_ids: lines.append(' • —')
        lines.extend([f'🪙 {n(me)}: {getattr(o,p+"_coins")} монет · {getattr(o,p+"_gems")} 💎',f'🪙 {n(other)}: {getattr(o,q+"_coins")} монет · {getattr(o,q+"_gems")} 💎',
          f'🔐 Подтверждение {n(me)}: {"✅" if getattr(o,p+"_confirmed") else "⌛"}',f'🔐 Подтверждение {n(other)}: {"✅" if getattr(o,q+"_confirmed") else "⌛"}'])
        return '\n'.join(lines)
    async def refresh_trade(bot_obj,s,o):
        for uid,mid in ((o.sender_id,o.sender_message_id),(o.receiver_id,o.receiver_message_id)):
            if mid:
                try: await bot_obj.edit_message_text(await trade_text(s,o,uid),chat_id=uid,message_id=mid,reply_markup=trade_edit_keyboard(o.id))
                except Exception: pass
    async def render_trade_cards(message,s,o,uid,page=0,league=None,pos=None,rarity=None):
        cond=[OwnedCard.user_id==uid,OwnedCard.locked.is_(False),OwnedCard.slot=='']
        if league: cond.append(Card.league==league)
        if pos: cond.append(Card.position==pos)
        if rarity: cond.append(Card.rarity==rarity)
        total=await s.scalar(select(func.count(OwnedCard.id)).join(Card,Card.id==OwnedCard.card_id).where(*cond)) or 0
        rows=(await s.execute(select(OwnedCard.id,Card.player_name,Card.position,Card.ovr,Card.rarity)
            .join(Card,Card.id==OwnedCard.card_id).where(*cond)
            .order_by(OwnedCard.id.desc()).offset(page*12).limit(12))).all()
        kb=InlineKeyboardBuilder(); lines=[f'🃏 ВЫБОР КАРТОЧКИ · стр. {page+1} · всего {total}',f'Фильтры: {league or "все лиги"} · {pos or "все позиции"} · {rarity_label(rarity) if rarity else "все редкости"}']
        for oc_id,player_name,position,ovr,rarity_value in rows:
            lines.append(f'{player_name} · {position} · {ovr} OVR · {rarity_label(rarity_value)}')
            kb.button(text=f'➕ {player_name} · {ovr}',callback_data=f'trade:pick:{o.id}:{oc_id}')
        kb.button(text='🔎 Фильтр',callback_data=f'trade:filters:{o.id}')
        if page: kb.button(text='⬅️ Назад',callback_data=f'trade:cards:{o.id}:{page-1}:{league or "-"}:{pos or "-"}:{rarity or "-"}')
        if (page+1)*12<total: kb.button(text='Вперёд ➡️',callback_data=f'trade:cards:{o.id}:{page+1}:{league or "-"}:{pos or "-"}:{rarity or "-"}')
        kb.button(text='⬅️ К обмену',callback_data=f'trade:open:{o.id}'); kb.adjust(1)
        await message.edit_text('\n'.join(lines),reply_markup=kb.as_markup())
    @dp.message(Command('trade'))
    async def trade(m):
        trade_target_steps[m.from_user.id]=True; await m.answer('Отправьте Telegram ID игрока. После принятия приглашения карточки выбираются кнопками.')
    @dp.message(lambda m: m.from_user and m.from_user.id in trade_target_steps and m.text and not m.text.startswith('/'))
    async def trade_target_input(m):
        trade_target_steps.pop(m.from_user.id,None)
        try: target=int(m.text.strip())
        except ValueError: await m.answer('Введите числовой Telegram ID.'); return
        async with Session() as s:
            try:
                await active_user(s,m.from_user); o=await create_trade(s,m.from_user.id,target)
                try: invite=await m.bot.send_message(target,f'🤝 Игрок {m.from_user.full_name} предлагает обмен. На принятие — 10 минут.',reply_markup=trade_keyboard(o.id))
                except Exception: o.status='cancelled'; await s.commit(); await m.answer('Не удалось доставить приглашение.'); return
                o.receiver_message_id=invite.message_id
                ack=await m.answer(f'Приглашение отправлено игроку {target}. Ожидаем ответа.')
                o.sender_message_id=ack.message_id
                await s.commit()
            except ValueError as e: await m.answer(str(e))
    @dp.callback_query(F.data.startswith(('tradeyes:','tradeno:')))
    async def trade_response(c:CallbackQuery):
        accept=c.data.startswith('tradeyes:'); oid=int(c.data.split(':')[1])
        async with Session() as s:
            try:
                await active_user(s,c.from_user); o=await resolve_trade(s,oid,c.from_user.id,accept)
                if accept:
                    o.receiver_message_id=c.message.message_id
                    try: await c.message.edit_text(await trade_text(s,o,o.receiver_id),reply_markup=trade_edit_keyboard(oid))
                    except Exception: pass
                    try:
                        await c.bot.edit_message_text(await trade_text(s,o,o.sender_id),chat_id=o.sender_id,message_id=o.sender_message_id,reply_markup=trade_edit_keyboard(oid))
                    except Exception:
                        sent=await c.bot.send_message(o.sender_id,await trade_text(s,o,o.sender_id),reply_markup=trade_edit_keyboard(oid))
                        o.sender_message_id=sent.message_id
                    await s.commit()
                else:
                    try: await c.message.edit_text('❌ Приглашение отклонено.')
                    except Exception: pass
                    for uid,mid in ((o.sender_id,o.sender_message_id),(o.receiver_id,o.receiver_message_id)):
                        if mid:
                            try: await c.bot.edit_message_text('❌ Обмен отклонён.',chat_id=uid,message_id=mid)
                            except Exception: pass
            except ValueError as e: await c.answer(str(e),show_alert=True); return
        await c.answer()
    @dp.callback_query(F.data.startswith('trade:'))
    async def trade_menu_action(c:CallbackQuery):
        p=c.data.split(':'); action=p[1]
        async with Session() as s:
            try: await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            if action=='players':
                trade_target_steps[c.from_user.id]=True
                await c.message.edit_text('Введите Telegram ID игрока, которому отправить приглашение.')
            elif action in ('incoming','outgoing'):
                incoming=action=='incoming'; col=TradeOffer.receiver_id if incoming else TradeOffer.sender_id
                rows=(await s.scalars(select(TradeOffer).where(col==c.from_user.id).order_by(TradeOffer.id.desc()).limit(20))).all()
                player_ids={o.sender_id if incoming else o.receiver_id for o in rows}
                users=(await s.scalars(select(User).where(User.id.in_(player_ids)))).all() if player_ids else []
                users_by_id={u.id:u for u in users}
                lines=['📨 ВХОДЯЩИЕ ОТ ИГРОКОВ' if incoming else '📤 ИСХОДЯЩИЕ К ИГРОКАМ']; kb=InlineKeyboardBuilder()
                for o in rows:
                    pid=o.sender_id if incoming else o.receiver_id; u=users_by_id.get(pid); nick=(u.first_name or ('@'+u.username if u.username else f'Игрок {pid}')) if u else f'Игрок {pid}'
                    lines.append(f'\n👤 {nick} · '+('⏳ ожидает' if o.status=='pending' else '🔁 идёт обмен' if o.status=='negotiating' else '✅ завершён' if o.status=='accepted' else 'закрыт'))
                    if o.status=='pending' and incoming:
                        kb.button(text=f'✅ Принять · {nick}',callback_data=f'tradeyes:{o.id}'); kb.button(text=f'❌ Отклонить · {nick}',callback_data=f'tradeno:{o.id}')
                    elif o.status=='negotiating': kb.button(text=f'🔁 Открыть · {nick}',callback_data=f'trade:open:{o.id}')
                    elif o.status=='pending': kb.button(text=f'❌ Отменить · {nick}',callback_data=f'trade:cancel:{o.id}')
                kb.button(text='⬅️ Назад',callback_data='player:trades'); kb.adjust(1)
                await c.message.edit_text('\n'.join(lines),reply_markup=kb.as_markup())
            else:
                oid=int(p[2]); o=await s.get(TradeOffer,oid)
                if not o or c.from_user.id not in (o.sender_id,o.receiver_id) or (o.status!='negotiating' and not (action=='cancel' and o.status in ('pending','negotiating'))):
                    await c.answer('Обмен недоступен или время истекло.',show_alert=True); return
                if action=='card':
                    await render_trade_cards(c.message,s,o,c.from_user.id)
                elif action=='filters':
                    kb=InlineKeyboardBuilder()
                    for k,label in [('league','🏒 Лиги'),('position','📍 Позиции'),('rarity','🏷️ Редкости')]: kb.button(text=label,callback_data=f'trade:filter:{oid}:{k}')
                    kb.button(text='♻️ Сбросить',callback_data=f'trade:cards:{oid}:0:-:-:-'); kb.button(text='⬅️ К обмену',callback_data=f'trade:open:{oid}'); kb.adjust(1)
                    await c.message.edit_text('🔎 ФИЛЬТР КАРТОЧЕК',reply_markup=kb.as_markup())
                elif action=='filter':
                    kind=p[3]
                    col={'league':Card.league,'position':Card.position,'rarity':Card.rarity}[kind]
                    cond=[OwnedCard.user_id==c.from_user.id,OwnedCard.slot=='',OwnedCard.locked.is_(False)]
                    vals=list((await s.scalars(select(col).join(OwnedCard,OwnedCard.card_id==Card.id).where(*cond,col!='' if kind=='league' else col.is_not(None)).distinct().order_by(col))).all())
                    kb=InlineKeyboardBuilder()
                    for i,v in enumerate(vals): kb.button(text=rarity_label(v) if kind=='rarity' else v,callback_data=f'trade:filtervalue:{oid}:{kind}:{i}')
                    kb.button(text='⬅️ К фильтрам',callback_data=f'trade:filters:{oid}'); kb.adjust(1)
                    await c.message.edit_text('Выберите значение фильтра:',reply_markup=kb.as_markup())
                elif action=='filtervalue':
                    kind=p[3]; idx=int(p[4]); col={'league':Card.league,'position':Card.position,'rarity':Card.rarity}[kind]
                    cond=[OwnedCard.user_id==c.from_user.id,OwnedCard.slot=='',OwnedCard.locked.is_(False)]
                    vals=list((await s.scalars(select(col).join(OwnedCard,OwnedCard.card_id==Card.id).where(*cond,col!='' if kind=='league' else col.is_not(None)).distinct().order_by(col))).all())
                    if idx>=len(vals): await c.answer('Фильтр не найден.',show_alert=True); return
                    f={'league':None,'position':None,'rarity':None}; f[kind]=vals[idx]
                    await render_trade_cards(c.message,s,o,c.from_user.id,0,f['league'],f['position'],f['rarity'])
                elif action=='cards':
                    page=int(p[3]); vals=[None if x=='-' else x for x in p[4:7]]
                    await render_trade_cards(c.message,s,o,c.from_user.id,page,*vals)
                elif action=='pick':
                    await set_trade_card(s,oid,c.from_user.id,int(p[3])); o=await s.get(TradeOffer,oid); await refresh_trade(c.bot,s,o)
                elif action in ('coins','gems'):
                    trade_input_steps[c.from_user.id]=(oid,action); await c.message.edit_text('Введите количество монет:' if action=='coins' else 'Введите количество алмазов:')
                elif action=='confirm':
                    snapshot={}
                    for uid,ids in ((o.sender_id,o.give_card_ids),(o.receiver_id,o.receive_card_ids)):
                        u=await s.get(User,uid); names=[]
                        for cid in ids:
                            oc=await s.get(OwnedCard,cid); card=await s.get(Card,oc.card_id) if oc else None
                            if card: names.append(f'{card.player_name} ({card.ovr} OVR)')
                        snapshot[uid]=(u.first_name or '@'+u.username or f'Игрок {uid}',names)
                    done=await confirm_trade(s,oid,c.from_user.id); o=await s.get(TradeOffer,oid)
                    if done:
                        a,ac=snapshot[o.sender_id]; b,bc=snapshot[o.receiver_id]
                        summary=f'✅ ОБМЕН ЗАВЕРШЁН\n👤 {a} получил: {", ".join(bc) if bc else "ничего"}\n👤 {b} получил: {", ".join(ac) if ac else "ничего"}\n🪙 {a} получил {o.receiver_coins} монет и {o.receiver_gems} 💎\n🪙 {b} получил {o.sender_coins} монет и {o.sender_gems} 💎'
                        for uid,mid in ((o.sender_id,o.sender_message_id),(o.receiver_id,o.receiver_message_id)):
                            try: await c.bot.edit_message_text(summary,chat_id=uid,message_id=mid)
                            except Exception: pass
                    else: await refresh_trade(c.bot,s,o)
                elif action=='cancel':
                    for cid in (o.give_card_ids or [])+(o.receive_card_ids or []):
                        oc=await s.get(OwnedCard,cid)
                        if oc: oc.locked=False
                    o.status='cancelled'; await s.commit()
                    for uid,mid in ((o.sender_id,o.sender_message_id),(o.receiver_id,o.receiver_message_id)):
                        if mid:
                            try: await c.bot.edit_message_text('❌ Обмен отменён.',chat_id=uid,message_id=mid)
                            except Exception: pass
                elif action=='open':
                    if c.from_user.id==o.sender_id: o.sender_message_id=c.message.message_id
                    else: o.receiver_message_id=c.message.message_id
                    await s.commit()
                    await c.message.edit_text(await trade_text(s,o,c.from_user.id),reply_markup=trade_edit_keyboard(oid))
            await c.answer()
    @dp.message(lambda m: m.from_user and m.from_user.id in trade_input_steps and m.text and not m.text.startswith('/'))
    async def trade_value_input(m):
        oid,kind=trade_input_steps.pop(m.from_user.id)
        try: value=int(m.text.strip())
        except ValueError: await m.answer('Введите целое неотрицательное число.'); return
        async with Session() as s:
            try:
                await set_trade_currency(s,oid,m.from_user.id,kind,value); o=await s.get(TradeOffer,oid); await refresh_trade(m.bot,s,o)
            except ValueError as e: await m.answer(str(e))
    @dp.message(Command('trades'))
    @dp.message(F.text=='🔁 Обмены')
    async def trade_menu(m):
        kb=InlineKeyboardBuilder(); kb.button(text='🤝 Предложить обмен по Telegram ID',callback_data='trade:players')
        kb.button(text='📨 Входящие приглашения',callback_data='trade:incoming'); kb.button(text='📤 Исходящие приглашения',callback_data='trade:outgoing')
        kb.button(text='⬅️ Главное меню',callback_data='player:home'); kb.adjust(1)
        await m.answer('🔁 ОБМЕНЫ\nНа принятие приглашения даётся 10 минут, на согласование условий — 15 минут.',reply_markup=kb.as_markup())
    @dp.message(Command('auction_submit'))
    async def auction_submit(m):
        try: oid=int(m.text.split()[1])
        except: await m.answer('Формат: /auction_submit OWNED_CARD_ID'); return
        async with Session() as s:
            try:
                await active_user(s,m.from_user); a=await submit_auction_card(s,m.from_user.id,oid)
                await m.answer(f'🔨 Карточка передана администрации. Заявка #{a.id}. После проверки администратор сможет запустить аукцион.')
                for aid in ADMIN_IDS:
                    try: await m.bot.send_message(aid,f'Новая заявка на аукцион #{a.id} от игрока {m.from_user.id}. /auction_queue')
                    except Exception: pass
            except ValueError as e: await m.answer(str(e))

    auction_steps={}
    def auction_menu_keyboard():
        kb=InlineKeyboardBuilder()
        kb.button(text='➕ Начать аукцион',callback_data='auctionmenu:start')
        kb.button(text='🔥 Текущие аукционы',callback_data='auctionmenu:current')
        kb.button(text='📌 Мои аукционы',callback_data='auctionmenu:end')
        kb.button(text='📚 История аукционов',callback_data='auctionmenu:history')
        kb.button(text='⬅️ Главное меню',callback_data='player:home')
        kb.adjust(1); return kb.as_markup()

    @dp.message(F.text=='🔨 Аукционы')
    @dp.message(Command('auctions'))
    async def auctions(m):
        await m.answer('🔨 АУКЦИОНЫ\nВыберите действие. Для выставления карточки она выбирается из вашей коллекции — вводить ID не нужно.',reply_markup=auction_menu_keyboard())

    auction_filters = {}
    auction_filter_options = {}

    def auction_filter_keyboard(user_id):
        f=auction_filters.get(user_id,{})
        kb=InlineKeyboardBuilder()
        for field,label in [('league','🏆 Лига'),('position','📍 Позиция'),('rarity','💎 Редкость'),('club','🏒 Клуб'),('country','🌍 Страна'),('season','📅 Сезон')]:
            current=f.get(field)
            kb.button(text=f'{label}: {current}' if current else label,callback_data=f'auctionfilter:open:{field}')
        kb.button(text='⭐ Сортировка: рейтинг ↑' if f.get('sort')=='ovr_asc' else '⭐ Сортировка: рейтинг ↓' if f.get('sort')=='ovr_desc' else '⭐ Сортировка: рейтинг',callback_data='auctionfilter:sort:ovr')
        kb.button(text='🔤 Сортировка: А–Я' if f.get('sort')=='name_asc' else '🔤 Сортировка: Я–А' if f.get('sort')=='name_desc' else '🔤 Сортировка: алфавит',callback_data='auctionfilter:sort:name')
        kb.button(text='↕️ Сбросить фильтры',callback_data='auctionfilter:reset')
        kb.button(text='⬅️ К карточкам',callback_data='auctionmenu:start:0')
        kb.adjust(1)
        return kb.as_markup()

    @dp.callback_query(F.data.startswith('auctionfilter:'))
    async def auction_filter_action(c:CallbackQuery):
        parts=c.data.split(':')
        uid=c.from_user.id
        f=auction_filters.setdefault(uid,{})
        if parts[1]=='reset':
            auction_filters[uid]={}
            await c.answer('Фильтры сброшены.')
            await c.message.answer('Фильтры карточек сброшены.',reply_markup=auction_filter_keyboard(uid))
            return
        if parts[1]=='sort':
            key='ovr' if parts[2]=='ovr' else 'name'
            if key=='ovr': f['sort']='ovr_desc' if f.get('sort')!='ovr_desc' else 'ovr_asc'
            else: f['sort']='name_asc' if f.get('sort')!='name_asc' else 'name_desc'
            await c.answer()
            await c.message.answer('Сортировка изменена.',reply_markup=auction_filter_keyboard(uid))
            return
        if parts[1]=='open' and len(parts)>2:
            field=parts[2]
            allowed={'league':Card.league,'position':Card.position,'rarity':Card.rarity,'club':Card.club,'country':Card.country,'season':Card.season}
            column=allowed.get(field)
            if column is None:
                await c.answer('Неизвестный фильтр.',show_alert=True); return
            async with Session() as s:
                values=(await s.execute(select(column).join(OwnedCard,OwnedCard.card_id==Card.id).where(OwnedCard.user_id==uid,OwnedCard.locked.is_(False),column.is_not(None),column!='').distinct().order_by(column))).scalars().all()
            values=[str(v) for v in values]
            auction_filter_options[(uid,field)]=values
            kb=InlineKeyboardBuilder()
            for idx,value in enumerate(values):
                kb.button(text=value[:55],callback_data=f'auctionfilter:set:{field}:{idx}')
            kb.button(text='Убрать этот фильтр',callback_data=f'auctionfilter:clear:{field}')
            kb.button(text='⬅️ Назад к фильтрам',callback_data='auctionfilter:panel')
            kb.adjust(1)
            await c.answer()
            await c.message.answer(f'Выберите значение фильтра «{field}»: ' if values else 'Нет доступных значений для этого фильтра.',reply_markup=kb.as_markup())
            return
        if parts[1]=='set' and len(parts)>3:
            field=parts[2]
            values=auction_filter_options.get((uid,field),[])
            try: value=values[int(parts[3])]
            except (ValueError,IndexError): await c.answer('Значение фильтра устарело. Откройте фильтр заново.',show_alert=True); return
            f[field]=value
            await c.answer('Фильтр применён.')
            await c.message.answer(f'Установлен фильтр: {value}',reply_markup=auction_filter_keyboard(uid))
            return
        if parts[1]=='clear' and len(parts)>2:
            f.pop(parts[2],None)
            await c.answer('Фильтр убран.')
            await c.message.answer('Фильтр убран.',reply_markup=auction_filter_keyboard(uid))
            return
        if parts[1]=='panel':
            await c.answer()
            await c.message.answer('⚙️ Фильтры карточек',reply_markup=auction_filter_keyboard(uid))
            return
        await c.answer()

    @dp.callback_query(F.data.startswith('auctionmenu:'))
    async def auction_menu_action(c:CallbackQuery):
        action=c.data.split(':',1)[1]
        # Acknowledge the tap immediately; database reads and photo rendering follow.
        await c.answer()
        async with Session() as s:
            await active_user(s,c.from_user)
            if action.startswith('start'):
                try: page=max(0,int(action.split(':')[1])) if len(action.split(':'))>1 else 0
                except ValueError: page=0
                page_size=8
                f=auction_filters.setdefault(c.from_user.id,{})
                cond=[OwnedCard.user_id==c.from_user.id,OwnedCard.locked.is_(False)]
                for field,column in [('league',Card.league),('position',Card.position),('rarity',Card.rarity),('club',Card.club),('country',Card.country),('season',Card.season)]:
                    if f.get(field): cond.append(column==f[field])
                sort=f.get('sort','newest')
                order_by={'ovr_asc':(Card.ovr.asc(),Card.player_name.asc()),'ovr_desc':(Card.ovr.desc(),Card.player_name.asc()),'name_asc':(Card.player_name.asc(),Card.ovr.desc()),'name_desc':(Card.player_name.desc(),Card.ovr.desc())}.get(sort,(OwnedCard.id.desc(),))
                total=await s.scalar(select(func.count(OwnedCard.id)).join(Card,Card.id==OwnedCard.card_id).where(*cond)) or 0
                pages=max(1,(total+page_size-1)//page_size); page=min(page,pages-1)
                card_rows=(await s.execute(select(OwnedCard,Card).join(Card,Card.id==OwnedCard.card_id).where(*cond).order_by(*order_by).offset(page*page_size).limit(page_size))).all()
                kb=InlineKeyboardBuilder()
                for oc,card in card_rows:
                    kb.button(text=f'{card.player_name} · {card.ovr} OVR · {card.position}'+(f' · в составе {oc.slot}' if oc.slot else ''),callback_data=f'auctioncard:{oc.id}')
                if page>0: kb.button(text='⬅️ Предыдущая',callback_data=f'auctionmenu:start:{page-1}')
                if page+1<pages: kb.button(text='Следующая ➡️',callback_data=f'auctionmenu:start:{page+1}')
                kb.button(text='⚙️ Фильтры и сортировка',callback_data='auctionfilter:panel')
                kb.button(text='⬅️ Назад',callback_data='auctionmenu:home'); kb.adjust(1)
                active=[f'{k}: {v}' for k,v in f.items() if k!='sort']
                sort_label={'ovr_asc':'рейтинг ↑','ovr_desc':'рейтинг ↓','name_asc':'А–Я','name_desc':'Я–А'}.get(sort,'сначала новые')
                summary=('\\nФильтры: '+', '.join(active) if active else '')+'\\nСортировка: '+sort_label
                await c.message.answer((f'Шаг 1 из 2. Выберите карточку · страница {page+1}/{pages}.'+summary+'\\nЕсли карточка стоит в составе, позиция освободится автоматически.') if card_rows else 'По выбранным условиям карточек нет. Измените фильтры или сбросьте их.',reply_markup=kb.as_markup())
            elif action.startswith('detail:'):
                try: aid=int(action.split(':',1)[1])
                except ValueError: await c.answer('Аукцион не найден.',show_alert=True); return
                a=await s.get(Auction,aid)
                if not a or a.status!='active':
                    await c.answer('Этот аукцион уже завершён или недоступен.',show_alert=True); return
                oc=await s.get(OwnedCard,a.owned_card_id); card=await s.get(Card,oc.card_id) if oc else None
                if not card:
                    await c.answer('Карточка не найдена.',show_alert=True); return
                end_text=format_msk(a.ends_at,naive_is_utc=True)
                current_bid=a.highest_bid or a.start_price
                detail_text=(
                    f'🔨 АУКЦИОН · {card.player_name}\n\n'
                    f'🏒 КАРТОЧКА\n👤 Игрок: {card.player_name}\n⭐ Рейтинг: {card.ovr} OVR\n'
                    f'📍 Позиция: {card.position}\n🏷️ Редкость: {rarity_label(card.rarity)}\n🏒 Клуб: {card.club}\n'
                    f'🌍 Страна: {card.country}\n🏆 Лига: {card.league}'
                    +(f'\n📅 Сезон: {card.season}' if card.season else '')
                    +f'\n\n💰 ТЕКУЩАЯ СТАВКА: {current_bid} 🪙\n📈 Шаг ставки: {a.bid_step} 🪙'
                    +f'\n🗓 Окончание: {end_text[:5]} {end_text[11:16]} МСК'
                    +f'\n⏳ Осталось: {auction_countdown(a.ends_at)}'
                )
                kb=InlineKeyboardBuilder()
                kb.button(text='💰 Сделать ставку',callback_data=f'auctionbid:{a.id}')
                kb.button(text='🔄 Обновить время',callback_data=f'auctionmenu:detail:{a.id}')
                kb.button(text='⬅️ К списку аукционов',callback_data='auctionmenu:current')
                kb.adjust(1)
                await answer_card_photo(c.message,card,html.escape(detail_text),reply_markup=kb.as_markup(),session=s)
            elif action.startswith('current'):
                parts=action.split(':')
                refresh='refresh' in parts
                try: page=max(0,int(next((part for part in parts[1:] if part!='refresh'),0)))
                except (ValueError,StopIteration): page=0
                page_size=5
                total=await s.scalar(select(func.count(Auction.id)).where(Auction.status=='active')) or 0
                pages=max(1,(total+page_size-1)//page_size)
                page=min(page,pages-1)
                rows=(await s.execute(
                    select(Auction,Card).join(OwnedCard,OwnedCard.id==Auction.owned_card_id)
                    .join(Card,Card.id==OwnedCard.card_id)
                    .where(Auction.status=='active').order_by(Auction.ends_at,Auction.id)
                    .offset(page*page_size).limit(page_size)
                )).all()
                lines=[f'🔥 ТЕКУЩИЕ АУКЦИОНЫ · Страница {page+1}/{pages}','Выберите игрока, чтобы посмотреть карточку и условия аукциона:']; kb=InlineKeyboardBuilder()
                count=0
                for a,card in rows:
                    lines.append(f'• {card.player_name}')
                    kb.button(text=card.player_name[:60],callback_data=f'auctionmenu:detail:{a.id}')
                    count+=1
                if not count: lines.append('\nПока нет активных аукционов.')
                if page>0: kb.button(text='⬅️ Предыдущая',callback_data=f'auctionmenu:current:{page-1}')
                if page+1<pages: kb.button(text='Следующая ➡️',callback_data=f'auctionmenu:current:{page+1}')
                kb.button(text='🔄 Обновить список',callback_data=f'auctionmenu:current:{page}:refresh')
                kb.button(text='⬅️ Назад',callback_data='auctionmenu:home'); kb.adjust(1)
                text_value='\n'.join(lines)
                if refresh:
                    try: await c.message.edit_text(text_value,reply_markup=kb.as_markup())
                    except Exception: await c.message.answer(text_value,reply_markup=kb.as_markup())
                else:
                    await c.message.answer(text_value,reply_markup=kb.as_markup())
            elif action=='end':
                rows=(await s.execute(
                    select(Auction,Card).join(OwnedCard,OwnedCard.id==Auction.owned_card_id)
                    .join(Card,Card.id==OwnedCard.card_id)
                    .where(Auction.owner_id==c.from_user.id,Auction.status.in_(['submitted','active']))
                    .order_by(Auction.created_at.desc())
                )).all()
                kb=InlineKeyboardBuilder(); lines=['📌 ВАШИ АУКЦИОНЫ']
                for a,card in rows:
                    lines.append(f'{card.player_name} · {card.ovr} OVR · {("на проверке" if a.status=="submitted" else "идёт до "+format_msk(a.ends_at,naive_is_utc=True)[0:5]+" "+format_msk(a.ends_at,naive_is_utc=True)[11:16]+" МСК")}')
                if not rows: lines.append('У вас нет активных аукционов.')
                lines.append('После запуска аукцион нельзя отменить — дождитесь автоматического завершения.')
                kb.button(text='⬅️ Назад',callback_data='auctionmenu:home'); kb.adjust(1)
                await c.message.answer('\n'.join(lines),reply_markup=kb.as_markup())
            elif action=='history':
                rows=(await s.execute(
                    select(Auction,Card).join(OwnedCard,OwnedCard.id==Auction.owned_card_id)
                    .join(Card,Card.id==OwnedCard.card_id)
                    .where(Auction.owner_id==c.from_user.id,Auction.status.in_(['completed','cancelled','expired']))
                    .order_by(Auction.created_at.desc()).limit(15)
                )).all()
                lines=['📚 ВАША ИСТОРИЯ АУКЦИОНОВ']
                for a,card in rows:
                    lines.append(f'{card.player_name} · {card.ovr} OVR · {a.status} · итог {a.highest_bid} 🪙')
                if len(lines)==1: lines.append('Завершённых аукционов пока нет.')
                await c.message.answer('\n'.join(lines),reply_markup=auction_menu_keyboard())
            elif action=='home':
                await c.message.answer('🔨 АУКЦИОНЫ — выберите действие:',reply_markup=auction_menu_keyboard())
        await c.answer()

    @dp.callback_query(F.data.startswith('auctioncard:'))
    async def auction_card_selected(c:CallbackQuery):
        try: oid=int(c.data.split(':',1)[1])
        except ValueError: await c.answer('Карточка не найдена.',show_alert=True); return
        async with Session() as s:
            try:
                await active_user(s,c.from_user)
                a=await submit_auction_card(s,c.from_user.id,oid)
                oc=await s.get(OwnedCard,oid); card=await s.get(Card,oc.card_id)
                await c.message.answer(f'✅ {card.player_name} передан на проверку администрации. После одобрения аукцион появится в текущих.')
                for admin_id in ADMIN_IDS:
                    try: await c.bot.send_message(admin_id,f'Новая заявка на аукцион: {card.player_name} · {card.ovr} OVR. Откройте /admin → Аукционы.')
                    except Exception: pass
            except ValueError as e: await c.answer(str(e),show_alert=True); return
        await c.answer('Заявка отправлена.')

    @dp.callback_query(F.data.startswith('auctionbid:'))
    async def auction_bid_start(c:CallbackQuery):
        aid=int(c.data.split(':',1)[1])
        async with Session() as s:
            a=await s.get(Auction,aid)
            if not a or a.status!='active': await c.answer('Аукцион уже недоступен.',show_alert=True); return
            oc=await s.get(OwnedCard,a.owned_card_id); card=await s.get(Card,oc.card_id) if oc else None
            minimum=a.start_price if not a.highest_bid else a.highest_bid+a.bid_step
        auction_steps[c.from_user.id]={'step':'bid','auction_id':aid}
        await c.message.answer(f'Шаг 1 из 1. Введите ставку для {card.player_name if card else "карточки"} (минимум {minimum} 🪙).')
        await c.answer()

    @dp.message(lambda m: m.from_user.id in auction_steps and auction_steps[m.from_user.id].get('step')=='bid' and not (m.text or '').startswith('/'))
    async def auction_bid_amount(m:Message):
        state=auction_steps.get(m.from_user.id,{})
        try: amount=int((m.text or '').strip())
        except ValueError: await m.answer('Введите сумму целым числом. Для отмены отправьте /cancelauction.'); return
        async with Session() as s:
            try:
                u=await active_user(s,m.from_user)
                before=await s.get(Auction,state['auction_id'])
                previous_bidder=before.winner_id if before else 0
                previous_amount=before.highest_bid if before else 0
                oc=await s.get(OwnedCard,before.owned_card_id) if before else None
                card=await s.get(Card,oc.card_id) if oc else None
                player_name=card.player_name if card else 'карточку'
                a=await place_bid(s,u,state['auction_id'],amount)
                auction_steps.pop(m.from_user.id,None)
                await m.answer(f'✅ Ставка {amount:,} 🪙 принята. Деньги зарезервированы.'.replace(',',' '))
                if previous_bidder and previous_bidder!=u.id:
                    notice=(f'🔨 <b>ВАШУ СТАВКУ ПЕРЕБИЛИ!</b>\n'
                            f'Аукцион #{a.id} · {player_name}\n'
                            f'Ваша ставка: {previous_amount:,} 🪙\n'
                            f'Новая ставка: <b>{amount:,} 🪙</b>\n'
                            f'💰 Зарезервированные за вашу ставку монеты возвращены на баланс.').replace(',',' ')
                    try: await m.bot.send_message(previous_bidder,notice,parse_mode='HTML')
                    except Exception: pass
            except (ValueError,KeyError) as e: await m.answer(str(e))

    @dp.callback_query(F.data.startswith('auctionstop:'))
    async def auction_stop(c:CallbackQuery):
        await c.answer('После запуска аукцион нельзя отменить. Дождитесь его автоматического завершения.',show_alert=True)

    @dp.message(Command('cancelauction'))
    async def cancel_auction_input(m:Message):
        auction_steps.pop(m.from_user.id,None); await m.answer('Действие с аукционом отменено.')

    @dp.message(Command('bid'))
    async def bid(m):
        try: _,aid,amount=m.text.split(); aid=int(aid); amount=int(amount)
        except: await m.answer('Формат: /bid AUCTION_ID AMOUNT'); return
        async with Session() as s:
            try:
                u=await active_user(s,m.from_user)
                before=await s.get(Auction,aid)
                previous_bidder=before.winner_id if before else 0
                a=await place_bid(s,u,aid,amount)
                if previous_bidder and previous_bidder!=u.id:
                    try: await m.bot.send_message(previous_bidder,f'🔨 Вашу ставку на аукционе #{aid} перебили. Зарезервированные монеты возвращены.')
                    except Exception: pass
                await m.answer(f'✅ Ставка {amount} 🪙 принята. Деньги зарезервированы до завершения аукциона.')
            except ValueError as e: await m.answer(str(e))

    def tournament_keyboard():
        kb=InlineKeyboardBuilder()
        kb.button(text='🏆 Таблица турнира',callback_data='tournament:table')
        kb.button(text='🏆 Играть рейтинговый матч',callback_data='pvp_start')
        kb.button(text='⬅️ Главное меню',callback_data='player:home')
        kb.adjust(1); return kb.as_markup()

    @dp.message(Command('tournament'))
    @dp.message(F.text=='⚔️ Турнир')
    async def tournament(m):
        async with Session() as s:
            t=await s.scalar(select(DailyTournament).where(DailyTournament.status=='open').order_by(DailyTournament.id.desc()))
            if not t:
                await m.answer('🏆 Текущий турнир пока не создан. Пишите админу.')
                return
            await m.answer(f'⚔️ {t.title or "ТУРНИР"}\n🟢 Турнир идёт\nВсе игроки бота участвуют автоматически — отдельная регистрация не нужна. Очки начисляются за сыгранные матчи. Победа — 2 очка, поражение в OT/буллетах — 1. Призы получают места 1–5.\nЗавершение: по решению администратора.',reply_markup=tournament_keyboard())


    CLUB_BATTLE_KHL_CLUBS=[
        'Авангард','Автомобилист','Адмирал','Ак Барс','Амур','Барыс','Витязь',
        'Динамо Минск','Динамо Москва','Куньлунь Ред Стар','Лада','Локомотив',
        'Металлург','Нефтехимик','Салават Юлаев','Северсталь','Сибирь','СКА',
        'Сочи','Спартак','Торпедо','Трактор','ЦСКА'
    ]
    CLUB_BATTLE_NHL_CLUBS=[
        'Анахайм Дакс','Бостон Брюинз','Баффало Сейбрз','Калгари Флэймз','Каролина Харрикейнз',
        'Чикаго Блэкхокс','Колорадо Эвеланш','Коламбус Блю Джекетс','Даллас Старз',
        'Детройт Ред Уингз','Эдмонтон Ойлерз','Флорида Пантерз','Лос-Анджелес Кингз',
        'Миннесота Уайлд','Монреаль Канадиенс','Нэшвилл Предаторз','Нью-Джерси Девилз',
        'Нью-Йорк Айлендерс','Нью-Йорк Рейнджерс','Оттава Сенаторз','Филадельфия Флайерз',
        'Питтсбург Пингвинз','Сан-Хосе Шаркс','Сиэтл Кракен','Сент-Луис Блюз',
        'Тампа-Бэй Лайтнинг','Торонто Мэйпл Лифс','Юта Маммот','Ванкувер Кэнакс',
        'Вегас Голден Найтс','Вашингтон Кэпиталз','Виннипег Джетс'
    ]

    def _club_battle_assign(data, user_ids):
        clubs=data.setdefault('clubs',{})
        participants=data.setdefault('participants',{})
        khl=data.setdefault('khl_clubs',list(CLUB_BATTLE_KHL_CLUBS))
        nhl=data.setdefault('nhl_clubs',list(CLUB_BATTLE_NHL_CLUBS))
        for uid in user_ids:
            uid=str(uid)
            if uid in participants: continue
            # Fill every KHL club to five before a single NHL club is opened.
            target_league='KHL'
            available=[name for name in khl if len(clubs.get(name,{}).get('members',[]))<5]
            if not available:
                target_league='NHL'
                available=[name for name in nhl if len(clubs.get(name,{}).get('members',[]))<5]
            if not available:
                participants[uid]={'club':'','points':0,'wins':0,'goals':0,'games':0,'win_streak':0,'daily_bonus_dates':[]}
                continue
            minimum=min(len(clubs.get(name,{}).get('members',[])) for name in available)
            candidates=[name for name in available if len(clubs.get(name,{}).get('members',[]))==minimum]
            club_name=random.choice(candidates)
            club=clubs.setdefault(club_name,{'league':target_league,'members':[],'points':0})
            club['members'].append(int(uid))
            participants[uid]={'club':club_name,'points':0,'wins':0,'goals':0,'games':0,'win_streak':0,'daily_bonus_dates':[]}

    async def ensure_club_battle(session, user_id=None):
        setting=await session.get(AppSetting,'club_battle_current')
        data={}
        if setting and setting.setting_value:
            try: data=json.loads(setting.setting_value)
            except Exception: data={}
        current=now().astimezone(MOSCOW)
        # Registration remains open until an administrator explicitly starts the battle.
        # The worker owns event expiry and prize settlement; player views never settle rewards.
        # Player entry never starts an event: only an administrator can open registration.
        if user_id is not None and data.get('status')=='registration':
            data.setdefault('registrations',[])
            if int(user_id) not in data['registrations']:
                data['registrations'].append(int(user_id))
        payload=json.dumps(data,ensure_ascii=False)
        if setting: setting.setting_value=payload
        else: session.add(AppSetting(setting_key='club_battle_current',setting_value=payload))
        await session.flush()
        return data

    async def start_club_battle(data, user_ids, current):
        data['participants']={}
        data['clubs']={}
        data['captain_votes']={}
        data['captains']={}
        data['matches']=[]
        data['processed_matches']=[]
        data['daily_points']={}
        _club_battle_assign(data,user_ids)
        data['status']='active'
        data['started_at']=current.isoformat()
        data['ends_at']=(current+timedelta(days=7)).isoformat()
        data['ended_at']=None
        data['participation_rewards_paid']=False

    def _club_battle_captain(data, club_name):
        votes=data.get('captain_votes',{}).get(club_name,{})
        if not votes: return data.get('captains',{}).get(club_name)
        counts={}
        for candidate in votes.values(): counts[str(candidate)]=counts.get(str(candidate),0)+1
        highest=max(counts.values())
        tied={int(uid) for uid,count in counts.items() if count==highest}
        club=data.get('clubs',{}).get(club_name,{})
        return min(tied,key=lambda uid:(0 if uid in club.get('members',[]) else 1,uid))

    async def club_battle_home(c, callback_message=''):
        async with Session() as s:
            try: await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            data=await ensure_club_battle(s,c.from_user.id)
            await s.commit()
            status=data.get('status')
            if status!='active':
                if status=='registration':
                    regs=data.get('registrations',[])
                    text_value=('🌍 <b>БИТВА КЛУБОВ</b>\n🟢 Регистрация открыта!\n'
                        f'Уже записалось: <b>{len(regs)}</b> игроков.\n'
                        'Когда администратор нажмёт «Начать битву», игроки распределятся по клубам: сначала КХЛ, затем НХЛ.')
                    kb=InlineKeyboardBuilder()
                    if c.from_user.id not in regs:
                        kb.button(text='✅ Зарегистрироваться',callback_data='clubbattle:join')
                    else:
                        kb.button(text='❌ Отменить регистрацию',callback_data='clubbattle:leave')
                    kb.button(text='🔄 Обновить',callback_data='clubbattle:home')
                    kb.button(text='⬅️ Соревнования',callback_data='player:competitions')
                    kb.adjust(1)
                    await c.message.answer(text_value,parse_mode='HTML',reply_markup=kb.as_markup())
                elif status=='registration_closed':
                    await c.message.answer(
                        '🌍 <b>БИТВА КЛУБОВ</b>\n🔒 Регистрация закрыта.\n⏳ Ожидаем, когда администратор нажмёт «Начать битву».\n'
                        '\n<b>ОЧКИ ЗА МАТЧИ</b>\n'
                        'Победа в основное время — 10 очков (в последний день — 15); победа в ОТ/буллитах — 7; поражение в ОТ/буллитах — 3; каждый гол — +1.\n'
                        'Первый сыгранный матч за день — +15 очков. Серия из 3 побед подряд — +10.\n'
                        '\n<b>НАГРАДА ЗА УЧАСТИЕ</b>\nНаграды после 7 дней: 1-е место — 20 000 🪙 + 100 💎 + легендарный пак; 2-е — 15 000 🪙 + 75 💎 + элитный пак; 3-е — 10 000 🪙 + 50 💎 + хроматический пак; 4–5-е — 6 000 🪙 + 30 💎 + премиум-пак; остальные — 3 000 🪙 + 15 💎 + редкий пак. Топ-3 игроков по личным очкам дополнительно получат 10 000 / 6 000 / 4 000 🪙.\n'
                        '\nТаблица клубов появится после старта битвы.',
                        parse_mode='HTML'
                    )
                elif status=='active':
                    await c.message.answer('🌍 Битва клубов уже началась.')
                elif status=='completed':
                    await c.message.answer('🌍 <b>БИТВА КЛУБОВ</b>\n🏁 Событие завершено. Следующую регистрацию откроет администратор.',parse_mode='HTML')
                else:
                    await c.message.answer('🌍 <b>БИТВА КЛУБОВ</b>\n🔒 Регистрация закрыта.\n⏳ Ожидайте, когда администратор откроет регистрацию.',parse_mode='HTML')
                await c.answer(callback_message); return
            uid=str(c.from_user.id)
            participant=data.get('participants',{}).get(uid,{})
            club_name=participant.get('club') or ''
            if not club_name:
                await c.message.answer('🌍 <b>БИТВА КЛУБОВ</b>\nВсе места заняты: лимит события — 5 игроков в каждом клубе КХЛ и НХЛ.',parse_mode='HTML')
                await c.answer(callback_message); return
            club=data.get('clubs',{}).get(club_name,{})
            members=club.get('members',[])
            captain_id=_club_battle_captain(data,club_name)
            votes=data.get('captain_votes',{}).get(club_name,{})
            lines=['🌍 <b>БИТВА КЛУБОВ</b>',f'🗓 Событие: <b>{html.escape(data["week_key"])}</b>',
                f'🏒 Ваша команда: <b>{html.escape(club_name)}</b> · {"КХЛ" if club.get("league")=="KHL" else "НХЛ"}',
                f'👥 Состав: <b>{len(members)}/5</b>',f'👑 Капитан: <code>{captain_id or "пока не выбран"}</code>',
                f'⭐ Ваш вклад: <b>{participant.get("points",0)}</b> очков · {participant.get("games",0)} матч. · {participant.get("wins",0)} побед',
                '', '<b>ОЧКИ ЗА МАТЧИ</b>',
                'Победа в основное время — 10 очков (в последний день — 15); победа в ОТ/буллитах — 7; поражение в ОТ/буллитах — 3; каждый гол — +1.',
                'Каждый день первый сыгранный матч даёт +15 очков. Серия из 3 побед подряд — +10.',
                '', '<b>НАГРАДЫ</b>',
                'Награды по месту клуба: 1-е — 20 000 🪙 + 100 💎 + легендарный пак; 2-е — 15 000 🪙 + 75 💎 + элитный пак; 3-е — 10 000 🪙 + 50 💎 + хроматический пак; 4–5-е — 6 000 🪙 + 30 💎 + премиум-пак; остальные — 3 000 🪙 + 15 💎 + редкий пак. Топ-3 игроков дополнительно получат 10 000 / 6 000 / 4 000 🪙.',
                '', '<b>РЕЙТИНГ КЛУБОВ</b>']
            ranked=sorted(data.get('clubs',{}).items(),key=lambda item:(-int(item[1].get('points',0)),item[0]))
            for place,(name,record) in enumerate(ranked[:10],1):
                lines.append(f'{place}. {html.escape(name)} — <b>{record.get("points",0)}</b> очк. · {len(record.get("members",[]))}/5')
            if not ranked: lines.append('Результатов пока нет.')
            lines += ['', '<b>ГОЛОСОВАНИЕ ЗА КАПИТАНА</b>',f'Голосов: {len(votes)}/{len(members)}']
            kb=InlineKeyboardBuilder()
            for member_id in members:
                player=await s.get(User,int(member_id))
                label=(player.first_name or player.username or str(member_id)) if player else str(member_id)
                count=sum(1 for candidate in votes.values() if int(candidate)==int(member_id))
                kb.button(text=f'🗳 {label[:22]} · {count}',callback_data=f'clubbattle:vote:{data["week_key"]}:{member_id}')
            kb.button(text='🔄 Обновить',callback_data='clubbattle:home')
            kb.button(text='⬅️ Соревнования',callback_data='player:competitions')
            kb.adjust(1)
            await c.message.answer('\n'.join(lines)[:3900],parse_mode='HTML',reply_markup=kb.as_markup())
        await c.answer(callback_message)

    @dp.callback_query(F.data=='clubbattle:home')
    async def club_battle_home_callback(c:CallbackQuery):
        await club_battle_home(c)

    @dp.callback_query(F.data=='clubbattle:join')
    async def club_battle_join(c:CallbackQuery):
        async with Session() as s:
            try: await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            data=await ensure_club_battle(s,c.from_user.id)
            if data.get('status')!='registration':
                await c.answer('🔒 Регистрация закрыта.',show_alert=True); return
            regs=data.setdefault('registrations',[])
            if c.from_user.id not in regs: regs.append(c.from_user.id)
            setting=await s.get(AppSetting,'club_battle_current')
            setting.setting_value=json.dumps(data,ensure_ascii=False)
            await s.commit()
        await club_battle_home(c,'Вы записаны на Битву клубов!')

    @dp.callback_query(F.data=='clubbattle:leave')
    async def club_battle_leave(c:CallbackQuery):
        async with Session() as s:
            data=await ensure_club_battle(s)
            if data.get('status')!='registration':
                await c.answer('🔒 Регистрация закрыта.',show_alert=True); return
            data['registrations']=[int(uid) for uid in data.get('registrations',[]) if int(uid)!=c.from_user.id]
            setting=await s.get(AppSetting,'club_battle_current')
            setting.setting_value=json.dumps(data,ensure_ascii=False)
            await s.commit()
        await club_battle_home(c,'Регистрация отменена.')

    @dp.callback_query(F.data.startswith('clubbattle:vote:'))
    async def club_battle_vote(c:CallbackQuery):
        try: _,_,week_key,candidate_raw=c.data.split(':',3); candidate=int(candidate_raw)
        except Exception:
            await c.answer('Некорректное голосование.',show_alert=True); return
        async with Session() as s:
            data=await ensure_club_battle(s,c.from_user.id)
            if data.get('week_key')!=week_key or data.get('status')!='active':
                await c.answer('Голосование за этот сезон уже закрыто.',show_alert=True); return
            voter=data.get('participants',{}).get(str(c.from_user.id),{})
            target=data.get('participants',{}).get(str(candidate),{})
            if not voter.get('club') or voter.get('club')!=target.get('club'):
                await c.answer('Голосовать можно только за участника своего клуба.',show_alert=True); return
            votes=data.setdefault('captain_votes',{}).setdefault(voter['club'],{})
            votes[str(c.from_user.id)]=candidate
            captain=_club_battle_captain(data,voter['club'])
            data.setdefault('captains',{})[voter['club']]=captain
            setting=await s.get(AppSetting,'club_battle_current')
            setting.setting_value=json.dumps(data,ensure_ascii=False)
            await s.commit()
        await club_battle_home(c,'Ваш голос учтён!')

    DIVISIONS=['Дивизион Кошелева','Дивизион Семёнова','Дивизион Сафонова','Дивизион Зарипова']

    async def allstar_state(s):
        row=await s.get(AppSetting,'allstar_current')
        if not row:
            row=AppSetting(setting_key='allstar_current',setting_value=json.dumps({'status':'closed','nominations':{},'votes':{}},ensure_ascii=False)); s.add(row); await s.flush()
        try: return row,json.loads(row.setting_value or '{}')
        except Exception: return row,{'status':'closed','nominations':{},'votes':{}}

    async def allstar_owned_stats(s,owned_rows):
        cards={oc.id:(oc,card) for oc,card in owned_rows}
        stats={oid:{'matches':0,'goals':0,'assists':0} for oid in cards}
        matches=(await s.scalars(select(Match).where(Match.status=='completed'))).all()
        for match in matches:
            roster=set(int(x) for x in (match.home_card_ids or [])+(match.away_card_ids or []))
            for oid,(oc,card) in cards.items():
                if card.id in roster: stats[oid]['matches']+=1
            for goal in (match.home_goals or [])+(match.away_goals or []):
                for oid,(oc,card) in cards.items():
                    label=f'{card.player_name} · {card.ovr} OVR'
                    if goal.get('scorer')==label: stats[oid]['goals']+=1
                    if goal.get('assist')==label or goal.get('assist2')==label: stats[oid]['assists']+=1
        for st in stats.values():
            st['points']=st['goals']+st['assists']; st['ppg']=st['points']/st['matches'] if st['matches'] else 0
        return stats

    async def allstar_show(target,uid):
        async with Session() as s:
            row,d=await allstar_state(s); status=d.get('status')
            kb=InlineKeyboardBuilder()
            if status=='nomination':
                kb.button(text='🃏 Выдвинуть кандидатов по позициям',callback_data='allstar:nominate:0')
                deadline_text=format_msk(_allstar_dt(d.get('nomination_ends_at')))+' МСК' if d.get('nomination_ends_at') else 'не задано'
                body='🟢 Открыт выпуск кандидатов. Выберите двух лучших по OVR автоматически и ещё двух по личному выбору.\n⏰ Выдвижение завершится: <b>'+deadline_text+'</b>.'
            elif status=='voting':
                used=d.get('votes',{}).get(str(uid),[])
                kb.button(text='🗳 Голосовать',callback_data='allstar:candidates:0')
                deadline_text=format_msk(_allstar_dt(d.get('voting_ends_at')))+' МСК' if d.get('voting_ends_at') else 'не задано'
                body=f'🗳 Голосование открыто. Ваши голоса: {len(used)}/6 (по одному на позицию).\n⏰ Голосование завершится: <b>{deadline_text}</b>.'
            elif status=='admin_selection':
                body='🧑‍⚖️ Голосование закрыто. Администратор формирует составы; этап продлится 24 часа.'
            elif status=='admin_selection_expired':
                body='⌛ Время на формирование составов истекло. Плей-офф в этом выпуске не состоялся.'
            elif status=='voting_closed':
                body='🔒 Голосование закрыто. Организатор утверждает ещё 12 участников по статистике.'
            elif status in ('selected','teams','playoffs','completed'):
                body='🏒 Состав Матча всех звёзд и результаты будут опубликованы здесь.'
            else: body='Следующий выпуск кандидатов откроется в рамках ежемесячного события.'
            kb.button(text='🔄 Обновить',callback_data='allstar:home'); kb.button(text='⬅️ Соревнования',callback_data='player:competitions'); kb.adjust(1)
            await target.answer('⭐ <b>МАТЧ ВСЕХ ЗВЁЗД</b>\n'+body,parse_mode='HTML',reply_markup=kb.as_markup())

    @dp.callback_query(F.data=='allstar:home')
    async def allstar_home_cb(c): await allstar_show(c.message,c.from_user.id); await c.answer()
    @dp.message(F.text=='⭐ Матч всех звёзд')
    async def allstar_home_msg(m): await allstar_show(m,m.from_user.id)

    ALLSTAR_POSITIONS={'LW':'Левый нападающий','C':'Центральный нападающий','RW':'Правый нападающий','LD':'Левый защитник','RD':'Правый защитник','G':'Вратарь'}

    async def allstar_nomination_view(c, pos='LW', page=0):
        async with Session() as s:
            row,d=await allstar_state(s)
            if d.get('status')!='nomination':
                await c.answer('Выдвижение закрыто.',show_alert=True); return
            rows=(await s.execute(select(OwnedCard,Card).join(Card,Card.id==OwnedCard.card_id).where(OwnedCard.user_id==c.from_user.id,Card.position==pos).order_by(Card.ovr.desc(),Card.player_name))).all()
            unique=[]; seen=set()
            for oc,card in rows:
                if card.id not in seen: seen.add(card.id); unique.append((oc,card))
            rec=d.setdefault('nominations',{}).setdefault(str(c.from_user.id),{'by_position':{}})
            chosen=rec.setdefault('by_position',{})
            kb=InlineKeyboardBuilder()
            for code,label in ALLSTAR_POSITIONS.items():
                mark='✅' if chosen.get(code) else '▫️'
                kb.button(text=f'{mark} {code}',callback_data=f'allstar:nominate:{code}:0')
            page_size=8
            for oc,card in unique[page*page_size:(page+1)*page_size]:
                selected=int(chosen[pos])==oc.id if chosen.get(pos) else False
                kb.button(text=('✅ ' if selected else '▫️ ')+f'{card.player_name[:20]} · {card.position} · {card.ovr} OVR',callback_data=f'allstar:pick:{pos}:{oc.id}:{page}')
            if page: kb.button(text='⬅️',callback_data=f'allstar:nominate:{pos}:{page-1}')
            if (page+1)*page_size<len(unique): kb.button(text='➡️',callback_data=f'allstar:nominate:{pos}:{page+1}')
            kb.button(text='✅ Сохранить выдвижение',callback_data='allstar:submit')
            kb.adjust(3,*([1]*min(page_size,len(unique[page*page_size:(page+1)*page_size]))),2,1)
            summary=' · '.join(f'{code}: '+('выбран' if chosen.get(code) else 'не выбран') for code in ALLSTAR_POSITIONS)
            await c.message.answer(f'⭐ <b>ВЫДВИЖЕНИЕ КАНДИДАТОВ</b>\nПозиция: <b>{ALLSTAR_POSITIONS[pos]} ({pos})</b>\n{summary}\nВыберите по одному своему хоккеисту на каждую из шести позиций.\nПриём до: <b>{format_msk(_allstar_dt(d.get("nomination_ends_at")))} МСК</b>.',parse_mode='HTML',reply_markup=kb.as_markup())
        await c.answer()

    @dp.callback_query(F.data.startswith('allstar:nominate:'))
    async def allstar_nominate(c):
        parts=c.data.split(':')
        pos=parts[2] if len(parts)>2 and parts[2] in ALLSTAR_POSITIONS else 'LW'
        page=max(0,int(parts[3])) if len(parts)>3 else 0
        await allstar_nomination_view(c,pos,page)

    @dp.callback_query(F.data.startswith('allstar:pick:'))
    async def allstar_pick(c):
        _,_,pos,oid,page=c.data.split(':'); oid=int(oid); page=int(page)
        if pos not in ALLSTAR_POSITIONS:
            await c.answer('Неизвестная позиция.',show_alert=True); return
        async with Session() as s:
            row,d=await allstar_state(s); oc=await s.get(OwnedCard,oid); card=await s.get(Card,oc.card_id) if oc else None
            if d.get('status')!='nomination' or not oc or oc.user_id!=c.from_user.id or not card or card.position!=pos:
                await c.answer('Карточка недоступна или не соответствует позиции.',show_alert=True); return
            rec=d.setdefault('nominations',{}).setdefault(str(c.from_user.id),{'by_position':{}})
            chosen=rec.setdefault('by_position',{})
            if int(chosen.get(pos) or 0)==oid: chosen.pop(pos,None)
            else: chosen[pos]=oid
            row.setting_value=json.dumps(d,ensure_ascii=False); await s.commit()
        await c.answer('Выбор обновлён.')
        await allstar_nomination_view(c,pos,page)

    @dp.callback_query(F.data=='allstar:submit')
    async def allstar_submit(c):
        async with Session() as s:
            row,d=await allstar_state(s)
            if d.get('status')!='nomination': await c.answer('Выдвижение закрыто.',show_alert=True); return
            rec=d.setdefault('nominations',{}).setdefault(str(c.from_user.id),{'by_position':{}})
            selected=rec.get('by_position',{})
            if any(not selected.get(pos) for pos in ALLSTAR_POSITIONS):
                missing=', '.join(pos for pos in ALLSTAR_POSITIONS if not selected.get(pos))
                await c.answer(f'Выберите по одному кандидату на все позиции. Не выбраны: {missing}',show_alert=True); return
            valid={}
            for pos in ALLSTAR_POSITIONS:
                oc=await s.get(OwnedCard,int(selected[pos]))
                card=await s.get(Card,oc.card_id) if oc else None
                if not oc or oc.user_id!=c.from_user.id or not card or card.position!=pos:
                    await c.answer(f'Кандидат на позицию {pos} недоступен. Выберите его заново.',show_alert=True); return
                valid[pos]=oc.id
            rec['by_position']=valid
            rec['popular']=list(valid.values()); rec['cards']=list(valid.values())
            rec['submitted_at']=now().isoformat()
            row.setting_value=json.dumps(d,ensure_ascii=False); await s.commit()
        await c.message.answer('✅ Выдвижение принято: по одному кандидату на каждую из шести позиций.'); await c.answer('Готово!')

    @dp.callback_query(F.data.startswith('allstar:candidates:'))
    async def allstar_candidates(c):
        parts=c.data.split(':'); pos=parts[2] if len(parts)>2 and parts[2] in ALLSTAR_POSITIONS else 'LW'; page=max(0,int(parts[3])) if len(parts)>3 else 0
        async with Session() as s:
            row,d=await allstar_state(s)
            if d.get('status')!='voting': await c.answer('Голосование закрыто.',show_alert=True); return
            owners={}
            for uid,rec in d.get('nominations',{}).items():
                bypos=rec.get('by_position') or {}
                if bypos:
                    if bypos.get(pos): owners[int(bypos[pos])]=int(uid)
                else:
                    for oid in rec.get('popular',rec.get('cards',[])):
                        oc=await s.get(OwnedCard,int(oid)); card=await s.get(Card,oc.card_id) if oc else None
                        if card and card.position==pos: owners[int(oid)]=int(uid)
            items=[]
            for oid,uid in owners.items():
                oc=await s.get(OwnedCard,oid); card=await s.get(Card,oc.card_id) if oc else None
                if oc and card: items.append((oc,card,uid))
            items.sort(key=lambda x:(-x[1].ovr,x[1].player_name))
            used=set(int(x) for x in d.get('votes',{}).get(str(c.from_user.id),[]))
            voted_pos=set()
            for oid in used:
                oc=await s.get(OwnedCard,oid); card=await s.get(Card,oc.card_id) if oc else None
                if card: voted_pos.add(card.position)
            kb=InlineKeyboardBuilder()
            for code,label in ALLSTAR_POSITIONS.items():
                kb.button(text=f'{"✅" if code in voted_pos else "▫️"} {code}',callback_data=f'allstar:candidates:{code}:0')
            page_size=8
            for oc,card,uid in items[page*page_size:(page+1)*page_size]:
                kb.button(text=('🗳 ' if oc.id in used else '▫️ ')+f'{card.player_name[:20]} · {card.position} · {card.ovr} OVR',callback_data=f'allstar:detail:{oc.id}:{pos}:{page}')
            if page: kb.button(text='⬅️',callback_data=f'allstar:candidates:{pos}:{page-1}')
            if (page+1)*page_size<len(items): kb.button(text='➡️',callback_data=f'allstar:candidates:{pos}:{page+1}')
            kb.adjust(3,*([1]*min(page_size,len(items[page*page_size:(page+1)*page_size]))),2)
            await c.message.answer(f'🗳 <b>ГОЛОСОВАНИЕ</b> · {ALLSTAR_POSITIONS[pos]} ({pos})\nВаши голоса: {len(used)}/6 · по одному на позицию\n⏰ До: <b>{format_msk(_allstar_dt(d.get("voting_ends_at")))} МСК</b>',parse_mode='HTML',reply_markup=kb.as_markup())
        await c.answer()

    @dp.callback_query(F.data.startswith('allstar:detail:'))
    async def allstar_detail(c):
        _,_,cid,pos,page=c.data.split(':'); cid=int(cid); page=int(page)
        async with Session() as s:
            row,d=await allstar_state(s); oc=await s.get(OwnedCard,cid); card=await s.get(Card,oc.card_id) if oc else None
            if d.get('status')!='voting' or not card or card.position!=pos: await c.answer('Кандидат недоступен.',show_alert=True); return
            owner=await s.get(User,oc.user_id); used=[int(x) for x in d.get('votes',{}).get(str(c.from_user.id),[])]
            voted_same=False
            for oid in used:
                other=await s.get(OwnedCard,oid); other_card=await s.get(Card,other.card_id) if other else None
                if other_card and other_card.position==pos and oid!=cid: voted_same=True
            count=sum(1 for vals in d.get('votes',{}).values() if cid in [int(x) for x in vals])
            stats=(await allstar_owned_stats(s,[(oc,card)]))[cid]
            nick=(owner.team_name or owner.first_name or str(owner.id)) if owner else 'Неизвестен'
            uname='@'+owner.username.lstrip('@') if owner and owner.username else (f'ID {owner.id}' if owner else '—')
            kb=InlineKeyboardBuilder()
            if cid not in used and not voted_same and len(used)<6: kb.button(text='🗳 Отдать голос за позицию '+pos,callback_data=f'allstar:vote:{cid}:{pos}:{page}')
            kb.button(text='⬅️ К кандидатам',callback_data=f'allstar:candidates:{pos}:{page}'); kb.adjust(1)
            await c.message.answer(f'🏒 <b>{html.escape(card.player_name)}</b> · {card.ovr} OVR · {card.position}\nПозиция: {ALLSTAR_POSITIONS[pos]}\nКлуб: {html.escape(card.club)}\nВладелец: {html.escape(nick)} ({html.escape(uname)})\nМатчи: {stats["matches"]} · Голы: {stats["goals"]} · Передачи: {stats["assists"]} · Очки: {stats["points"]} · ОЗИ: {stats["ppg"]:.2f}\nГолосов: {count}\nВаши голоса: {len(used)}/6',parse_mode='HTML',reply_markup=kb.as_markup())
        await c.answer()

    @dp.callback_query(F.data.startswith('allstar:vote:'))
    async def allstar_vote(c):
        _,_,cid,pos,page=c.data.split(':'); cid=int(cid); page=int(page)
        async with Session() as s:
            row,d=await allstar_state(s)
            if d.get('status')!='voting': await c.answer('Голосование закрыто.',show_alert=True); return
            nominated=set()
            for rec in d.get('nominations',{}).values():
                bypos=rec.get('by_position') or {}
                nominated.update(int(x) for x in (bypos.values() if bypos else rec.get('cards',[])))
            oc=await s.get(OwnedCard,cid); card=await s.get(Card,oc.card_id) if oc else None
            used=list(dict.fromkeys(int(x) for x in d.setdefault('votes',{}).get(str(c.from_user.id),[])))
            if cid not in nominated or not card or card.position!=pos or cid in used or len(used)>=6:
                await c.answer('Голос недоступен.',show_alert=True); return
            for oid in used:
                other=await s.get(OwnedCard,oid); other_card=await s.get(Card,other.card_id) if other else None
                if other_card and other_card.position==pos:
                    await c.answer(f'Вы уже проголосовали за позицию {pos}.',show_alert=True); return
            used.append(cid); d['votes'][str(c.from_user.id)]=used; row.setting_value=json.dumps(d,ensure_ascii=False); await s.commit()
        await c.answer('Голос учтён!'); await allstar_show(c.message,c.from_user.id)

    async def allstar_broadcast(message):
        async with Session() as s: users=(await s.scalars(select(User.id).where(User.is_banned.is_(False)))).all()
        sent=0
        for uid in users:
            try: await bot.send_message(uid,message,parse_mode='HTML',reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='⭐ Открыть Матч всех звёзд',callback_data='allstar:home')]])); sent+=1
            except Exception: pass
        return sent

    @dp.message(Command('allstar_open_nomination'))
    async def allstar_open_nomination(m):
        if not admin(m.from_user.id): return
        async with Session() as s:
            row,d=await allstar_state(s)
            if d.get('status') in ('nomination','voting','admin_selection','playoffs'): await m.answer('Матч всех звёзд уже открыт.'); return
            d={'status':'nomination','nominations':{},'votes':{},'statistical_candidates':await _allstar_rating_pool(s),'month':now().astimezone(MOSCOW).strftime('%Y-%m'),'opened_at':now().isoformat(),'nomination_started_at':now().isoformat(),'nomination_ends_at':(now()+timedelta(hours=24)).isoformat()}
            row.setting_value=json.dumps(d,ensure_ascii=False); await s.commit()
        sent=await allstar_broadcast('⭐ <b>ОТКРЫТ ВЫПУСК КАНДИДАТОВ МАТЧА ВСЕХ ЗВЁЗД!</b>\nВыдвижение завершится: <b>'+format_msk(now()+timedelta(hours=24))+' МСК</b>.\nДве карточки с наивысшим OVR автоматически попадут на отдельный отбор администратору; ещё две выберите для голосования игроков. Откройте «Соревнования» → «Матч всех звёзд».')
        await m.answer(f'Выдвижение открыто. Уведомления отправлены: {sent}.')
    @dp.message(Command('allstar_open_vote'))
    async def allstar_open_vote_disabled(m):
        if admin(m.from_user.id):
            await m.answer('Голосование открывается автоматически сразу после завершения 24-часового набора кандидатов.')

    @dp.message(Command('allstar_status'))
    async def allstar_status(m):
        if not admin(m.from_user.id): return
        async with Session() as s:
            row,d=await allstar_state(s); n=len(d.get('nominations',{})); votes=d.get('votes',{})
            totals={}
            for vals in votes.values():
                for cid in vals: totals[int(cid)]=totals.get(int(cid),0)+1
            lines=[f'Статус: {d.get("status")}','Выдвинули игроков: '+str(n),'Кандидатов: '+str(len({int(x) for rec in d.get('nominations',{}).values() for x in rec.get('cards',[])})),'Проголосовало: '+str(len(votes))]
            for cid,count in sorted(totals.items(),key=lambda x:(-x[1],x[0]))[:24]:
                oc=await s.get(OwnedCard,cid); card=await s.get(Card,oc.card_id) if oc else None
                if card: lines.append(f'{card.player_name} — {count}')
        await m.answer('⭐ <b>МАТЧ ВСЕХ ЗВЁЗД</b>\n'+'\n'.join(lines),parse_mode='HTML')

    async def allstar_admin_home(target):
        async with Session() as s:
            row,d=await allstar_state(s)
            status=d.get('status','closed')
            kb=InlineKeyboardBuilder()
            if status not in ('nomination','voting','admin_selection','playoffs'):
                kb.button(text='🟢 Открыть набор на 24 часа',callback_data='allstaradm:open')
            else:
                kb.button(text='⛔ Отменить текущий цикл',callback_data='allstaradm:cancel')
                kb.button(text='🔄 Отменить и начать заново',callback_data='allstaradm:restart')
            if status in ('voting','admin_selection'):
                kb.button(text='🗳 Игроки народного голосования',callback_data='allstaradm:popular')
            if status=='admin_selection':
                required_stats=max(0,24-len(set(int(x) for x in d.get('popular_winners',[]))))
                selected_stats=len(set(int(x) for x in d.get('statistical_picks',[])))
                kb.button(text=f'📊 Добрать игроков по статистике ({selected_stats}/{required_stats})',callback_data='allstaradm:stats:0')
                if selected_stats==required_stats: kb.button(text='🏒 Распределить дивизионы',callback_data='allstaradm:teams:0')
            kb.button(text='📈 Статистика Матчей всех звёзд',callback_data='allstaradm:statistics:0')
            kb.button(text='📚 История матчей звёзд',callback_data='allstaradm:history:0')
            kb.button(text='🔄 Обновить',callback_data='allstaradm:home')
            kb.button(text='⬅️ Админ-панель',callback_data='adm:home'); kb.adjust(1)
            deadlines={'nomination':d.get('nomination_ends_at'),'voting':d.get('voting_ends_at'),'admin_selection':d.get('admin_deadline')}
            deadline=deadlines.get(status)
            left=''
            if deadline:
                try: left=f"\nОсталось: {max(0,int((_allstar_dt(deadline)-now()).total_seconds()//60))} мин."
                except Exception: pass
            deadline_label=f"{format_msk(_allstar_dt(deadline),naive_is_utc=False)} МСК" if deadline else ''
            await target.answer(f'⭐ <b>МАТЧ ВСЕХ ЗВЁЗД</b>\nСтатус: <b>{status}</b>'+ (f'\nДедлайн: {deadline_label}' if deadline_label else '')+left,parse_mode='HTML',reply_markup=kb.as_markup())

    def _allstar_dt(value):
        try:
            dt=datetime.fromisoformat(value)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception: return now()

    async def _allstar_rating_pool(s):
        # Build a private admin pool from the two highest-OVR distinct cards
        # owned by every registered player, whether or not they nominate.
        rows=(await s.execute(select(OwnedCard,Card).join(Card,Card.id==OwnedCard.card_id).order_by(OwnedCard.user_id,Card.ovr.desc(),Card.player_name,Card.id))).all()
        counts={}; seen={}; ids=[]
        for owned,card in rows:
            if card.id in seen.setdefault(owned.user_id,set()): continue
            seen[owned.user_id].add(card.id)
            if counts.get(owned.user_id,0)<2:
                ids.append(owned.id); counts[owned.user_id]=counts.get(owned.user_id,0)+1
        return ids

    async def _allstar_archive_admin_event(s,d):
        if not d.get('opened_at'): return
        setting=await s.get(AppSetting,'allstar_history')
        try: history=json.loads(setting.setting_value or '[]') if setting else []
        except Exception: history=[]
        key=d.get('opened_at')
        if any(item.get('event_key')==key for item in history): return
        snapshot=json.loads(json.dumps(d,ensure_ascii=False)); snapshot['event_key']=key
        history.append(snapshot)
        if setting is None:
            setting=AppSetting(setting_key='allstar_history',setting_value='[]'); s.add(setting)
        setting.setting_value=json.dumps(history[-50:],ensure_ascii=False)

    async def _allstar_stat_list(s,d):
        # Admin-only candidates include top-rated cards from every player,
        # even players who did not submit a public nomination.
        ids={int(x) for x in d.get('statistical_candidates',[])}
        for rec in d.get('nominations',{}).values():
            automatic=rec.get('statistical_cards')
            if automatic is None:
                # Backward compatibility for an event opened before this update:
                # the old `cards` list contained both automatic and personal picks.
                personal={int(x) for x in rec.get('popular',[])}
                automatic=[x for x in rec.get('cards',[]) if int(x) not in personal]
            ids.update(int(x) for x in automatic)
        popular={int(x) for x in d.get('popular_winners',[])}
        popular_card_ids=set()
        for oid in popular:
            oc=await s.get(OwnedCard,oid); card=await s.get(Card,oc.card_id) if oc else None
            if card: popular_card_ids.add(card.id)
        cards={}; seen_card_ids=set()
        for oid in ids:
            oc=await s.get(OwnedCard,oid); card=await s.get(Card,oc.card_id) if oc else None
            if oc and card and card.id not in popular_card_ids and card.id not in seen_card_ids:
                cards[oid]=(oc,card); seen_card_ids.add(card.id)
        stats={oid:{'matches':0,'goals':0,'assists':0} for oid in cards}
        matches=(await s.scalars(select(Match).where(Match.status=='completed'))).all()
        for match in matches:
            roster=set(int(x) for x in (match.home_card_ids or [])+(match.away_card_ids or []))
            for oid,(oc,card) in cards.items():
                if card.id in roster: stats[oid]['matches']+=1
            for goal in (match.home_goals or [])+(match.away_goals or []):
                for oid,(oc,card) in cards.items():
                    label=f'{card.player_name} · {card.ovr} OVR'
                    if goal.get('scorer')==label: stats[oid]['goals']+=1
                    if goal.get('assist')==label or goal.get('assist2')==label: stats[oid]['assists']+=1
        result=[]
        for oid,(oc,card) in cards.items():
            st=stats[oid]; st['points']=st['goals']+st['assists']; st['ppg']=st['points']/st['matches'] if st['matches'] else 0
            result.append((oid,card,st))
        result.sort(key=lambda x:(-x[2]['points'],-x[2]['ppg'],-x[2]['goals'],-x[2]['assists'],-x[2]['matches'],-x[1].ovr,x[1].player_name))
        return result

    @dp.callback_query(F.data=='allstaradm:home')
    async def allstar_admin_home_cb(c):
        if not admin(c.from_user.id): await c.answer('⛔ Нет доступа.',show_alert=True); return
        await allstar_admin_home(c.message); await c.answer()

    async def _allstar_history_rows(s):
        setting=await s.get(AppSetting,'allstar_history')
        try: history=json.loads(setting.setting_value or '[]') if setting else []
        except Exception: history=[]
        _,current=await allstar_state(s)
        if current.get('opened_at') and current.get('status') in ('completed','admin_selection_expired','cancelled'):
            key=current.get('opened_at')
            if not any(x.get('event_key')==key for x in history):
                history.append({**current,'event_key':key})
        return sorted(history,key=lambda x:x.get('opened_at',''),reverse=True)

    @dp.callback_query(F.data.startswith('allstaradm:statistics:'))
    async def allstar_admin_statistics(c):
        if not admin(c.from_user.id): await c.answer('⛔ Нет доступа.',show_alert=True); return
        page=max(0,int(c.data.rsplit(':',1)[1]))
        async with Session() as s:
            history=await _allstar_history_rows(s)
            _,current=await allstar_state(s)
            events=list(history)
            if current.get('opened_at') and not any(x.get('event_key')==current.get('opened_at') for x in events):
                events.insert(0,current)
            nominations=sum(len(x.get('nominations',{})) for x in events)
            voters=sum(len(x.get('votes',{})) for x in events)
            votes=sum(len(v) for x in events for v in x.get('votes',{}).values())
            matches=[]
            for event in events:
                date_label=event.get('month') or event.get('opened_at','')[:10] or 'Без даты'
                for idx,game in enumerate(event.get('semifinals') or []):
                    matches.append((date_label,f'Полуфинал {idx+1}',game))
                for key,stage in [('third_place','Матч за 3-е место'),('final','Финал')]:
                    game=event.get(key)
                    if game: matches.append((date_label,stage,game))
            lines=[
                '📈 <b>СТАТИСТИКА МАТЧЕЙ ВСЕХ ЗВЁЗД</b>',
                f'Выпусков сохранено: <b>{len(events)}</b>',
                f'Всего отдельных матчей: <b>{len(matches)}</b>',
                f'Игроков выдвигали: <b>{nominations}</b> · проголосовало: <b>{voters}</b>',
                f'Голосов отдано: <b>{votes}</b>',
                '',
                '<b>СТАТИСТИКА ПО КАЖДОМУ МАТЧУ</b>'
            ]
            total_pages=max(1,(len(matches)+4)//5)
            if not matches:
                lines.append('Завершённых матчей пока нет.')
            for date_label,stage,game in matches[page*5:page*5+5]:
                home=game.get('home','Команда 1'); away=game.get('away','Команда 2')
                hs=game.get('home_score',0); aws=game.get('away_score',0)
                lines.extend([
                    '',
                    f'⭐ <b>{html.escape(date_label)} · {html.escape(stage)}</b>',
                    f'<b>{html.escape(home)}</b> {hs}:{aws} <b>{html.escape(away)}</b>',
                    f'Победитель: <b>{html.escape(str(game.get("winner") or "—"))}</b>'
                ])
                if game.get('overtime') or game.get('shootout'):
                    lines.append('Результат определён в овертайме/буллитах.')
                goals=(game.get('home_goals') or [])+(game.get('away_goals') or [])
                if goals:
                    lines.append('<u>Голы и передачи:</u>')
                    for goal_no,goal in enumerate(goals,1):
                        scorer=goal.get('scorer') or 'Автор не указан'
                        assists=[x for x in (goal.get('assist'),goal.get('assist2')) if x]
                        line=f'{goal_no}. {html.escape(str(scorer))}'
                        if assists: line+=' · передачи: '+', '.join(html.escape(str(x)) for x in assists)
                        lines.append(line)
                else:
                    lines.append('Детальная статистика голов в архиве этого матча отсутствует.')
            kb=InlineKeyboardBuilder()
            if page: kb.button(text='⬅️',callback_data=f'allstaradm:statistics:{page-1}')
            if (page+1)*5<len(matches): kb.button(text='➡️',callback_data=f'allstaradm:statistics:{page+1}')
            kb.button(text='📚 К истории матчей',callback_data=f'allstaradm:history:0')
            kb.button(text='⬅️ К управлению',callback_data='allstaradm:home'); kb.adjust(2,1,1)
            lines.append(f'\nСтраница {page+1}/{total_pages}. Каждый матч показан отдельным блоком.')
            await c.message.answer('\n'.join(lines),parse_mode='HTML',reply_markup=kb.as_markup())
        await c.answer()

    async def _allstar_match_rows(s):
        events=await _allstar_history_rows(s)
        _,current=await allstar_state(s)
        if current.get('opened_at') and current.get('status') in ('completed','admin_selection_expired'):
            if not any(x.get('event_key')==current.get('opened_at') for x in events):
                events.insert(0,{**current,'event_key':current.get('opened_at')})
        matches=[]
        for event in events:
            date_label=event.get('month') or event.get('opened_at','')[:10] or 'Без даты'
            for idx,game in enumerate(event.get('semifinals') or []):
                matches.append({'event':event,'game':game,'stage':f'Полуфинал {idx+1}','date':date_label})
            for key,stage in [('third_place','Матч за 3-е место'),('final','Финал')]:
                game=event.get(key)
                if game: matches.append({'event':event,'game':game,'stage':stage,'date':date_label})
        return matches

    @dp.callback_query(F.data.startswith('allstaradm:history:'))
    async def allstar_admin_history(c):
        if not admin(c.from_user.id): await c.answer('⛔ Нет доступа.',show_alert=True); return
        page=max(0,int(c.data.rsplit(':',1)[1]))
        async with Session() as s:
            matches=await _allstar_match_rows(s)
            kb=InlineKeyboardBuilder()
            for idx,item in enumerate(matches[page*10:page*10+10],start=page*10):
                game=item['game']
                label=f"{item['date']} · {item['stage']}: {game.get('home','')} {game.get('home_score',0)}:{game.get('away_score',0)} {game.get('away','')}"
                kb.button(text=label[:64],callback_data=f'allstaradm:historyview:{idx}')
            if page: kb.button(text='⬅️',callback_data=f'allstaradm:history:{page-1}')
            if (page+1)*10<len(matches): kb.button(text='➡️',callback_data=f'allstaradm:history:{page+1}')
            kb.button(text='⬅️ К управлению',callback_data='allstaradm:home'); kb.adjust(1)
            await c.message.answer(f'📚 <b>ИСТОРИЯ МАТЧЕЙ ВСЕХ ЗВЁЗД</b>\nВсего отдельных матчей: <b>{len(matches)}</b>. Выберите конкретный матч.',parse_mode='HTML',reply_markup=kb.as_markup())
        await c.answer()

    @dp.callback_query(F.data.startswith('allstaradm:historyview:'))
    async def allstar_admin_history_view(c):
        if not admin(c.from_user.id): await c.answer('⛔ Нет доступа.',show_alert=True); return
        idx=int(c.data.rsplit(':',1)[1])
        async with Session() as s:
            matches=await _allstar_match_rows(s)
            if idx<0 or idx>=len(matches): await c.answer('Матч не найден.',show_alert=True); return
            item=matches[idx]; event=item['event']; game=item['game']
            date_label=item['date']; stage=item['stage']
            home=game.get('home',''); away=game.get('away','')
            lines=[f"⭐ <b>{html.escape(stage.upper())} · {html.escape(date_label)}</b>",
                   f"<b>{html.escape(home)}</b> {game.get('home_score',0)} : {game.get('away_score',0)} <b>{html.escape(away)}</b>"]
            if game.get('overtime') or game.get('shootout'): lines.append('Результат определён в овертайме/буллитах.')
            lines.append(f"Победитель: <b>{html.escape(game.get('winner','—'))}</b>")
            teams=event.get('teams') or {}
            for division in (home,away):
                ids=teams.get(division,[])
                lines.append(f"\n<b>Состав · {html.escape(division)}</b>")
                if not ids:
                    lines.append('Состав в архиве не найден.')
                for oid in ids:
                    oc=await s.get(OwnedCard,int(oid)); card=await s.get(Card,oc.card_id) if oc else None
                    owner=await s.get(User,oc.user_id) if oc else None
                    if card:
                        owner_label='@'+owner.username.lstrip('@') if owner and owner.username else (owner.team_name if owner else '—')
                        lines.append(f"• {html.escape(card.player_name)} ({card.position}, {card.ovr} OVR) — {html.escape(owner_label)}")
            kb=InlineKeyboardBuilder(); kb.button(text='⬅️ К истории',callback_data=f'allstaradm:history:{idx//10}'); kb.button(text='⬅️ К управлению',callback_data='allstaradm:home'); kb.adjust(1)
            await c.message.answer('\n'.join(lines),parse_mode='HTML',reply_markup=kb.as_markup())
        await c.answer()

    @dp.callback_query(F.data=='allstaradm:cancel')
    async def allstar_admin_cancel(c):
        if not admin(c.from_user.id): await c.answer('⛔ Нет доступа.',show_alert=True); return
        async with Session() as s:
            row,d=await allstar_state(s)
            if d.get('status') not in ('nomination','voting','admin_selection','playoffs'):
                await c.answer('Активного цикла нет.',show_alert=True); return
            d['status']='cancelled'; d['cancelled_at']=now().isoformat()
            await _allstar_archive_admin_event(s,d)
            row.setting_value=json.dumps(d,ensure_ascii=False); await s.commit()
        sent=await allstar_broadcast('⛔ <b>ТЕКУЩИЙ ЦИКЛ МАТЧА ВСЕХ ЗВЁЗД ОТМЕНЁН АДМИНИСТРАТОРОМ.</b>')
        await c.answer('Цикл отменён.')
        await c.message.answer(f'⛔ Цикл отменён. Уведомления отправлены: {sent}.')
        await allstar_admin_home(c.message)

    @dp.callback_query(F.data=='allstaradm:restart')
    async def allstar_admin_restart(c):
        if not admin(c.from_user.id): await c.answer('⛔ Нет доступа.',show_alert=True); return
        async with Session() as s:
            row,d=await allstar_state(s)
            if d.get('status') in ('nomination','voting','admin_selection','playoffs'):
                d['status']='cancelled'; d['cancelled_at']=now().isoformat()
                await _allstar_archive_admin_event(s,d)
            started=now()
            d={'status':'nomination','nominations':{},'votes':{},
               'statistical_candidates':await _allstar_rating_pool(s),
               'month':started.astimezone(MOSCOW).strftime('%Y-%m'),
               'opened_at':started.isoformat(),'nomination_started_at':started.isoformat(),
               'nomination_ends_at':(started+timedelta(hours=24)).isoformat()}
            row.setting_value=json.dumps(d,ensure_ascii=False); await s.commit()
        sent=await allstar_broadcast('🔄 <b>МАТЧ ВСЕХ ЗВЁЗД НАЧАТ ЗАНОВО!</b>\nПредыдущий цикл отменён. Выдвижение новых кандидатов открыто на 24 часа. Две карточки с наивысшим OVR каждого игрока попадут в закрытую группу администратора; ещё две можно выдвинуть в народное голосование.')
        await c.answer('Цикл перезапущен.')
        await c.message.answer(f'🔄 Новый цикл открыт на 24 часа. Администраторская группа рейтинговых игроков собрана для {len(d.get("statistical_candidates",[]))} карточек. Уведомления: {sent}.')
        await allstar_admin_home(c.message)

    @dp.callback_query(F.data=='allstaradm:open')
    async def allstar_admin_open(c):
        if not admin(c.from_user.id): await c.answer('⛔ Нет доступа.',show_alert=True); return
        async with Session() as s:
            row,d=await allstar_state(s)
            if d.get('status') in ('nomination','voting','admin_selection','playoffs'):
                await c.answer('Событие уже запущено.',show_alert=True); return
            d={'status':'nomination','nominations':{},'votes':{},'statistical_candidates':await _allstar_rating_pool(s),'opened_at':now().isoformat(),
               'nomination_started_at':now().isoformat(),'nomination_ends_at':(now()+timedelta(hours=24)).isoformat(),
               'month':now().astimezone(MOSCOW).strftime('%Y-%m')}
            row.setting_value=json.dumps(d,ensure_ascii=False); await s.commit()
        sent=await allstar_broadcast('⭐ <b>ОТКРЫТ НАБОР КАНДИДАТОВ МАТЧА ВСЕХ ЗВЁЗД!</b>\nВыдвижение завершится: <b>'+format_msk(now()+timedelta(hours=24))+' МСК</b>.\nДве карточки с наивысшим OVR автоматически попадут на отдельный отбор администратору; ещё две выберите для голосования игроков.')
        await c.answer('Набор открыт на 24 часа.')
        await c.message.answer(f'🟢 Набор открыт. Уведомления отправлены: {sent}.'); await allstar_admin_home(c.message)

    @dp.callback_query(F.data=='allstaradm:popular')
    async def allstar_admin_popular(c):
        if not admin(c.from_user.id): await c.answer('⛔ Нет доступа.',show_alert=True); return
        async with Session() as s:
            _,d=await allstar_state(s)
            status=d.get('status')
            totals={}
            for voter_ids in d.get('votes',{}).values():
                for cid in voter_ids:
                    key=int(cid)
                    totals[key]=totals.get(key,0)+1
            if status=='admin_selection':
                ids=[int(x) for x in d.get('popular_winners',[])]
                title='🏅 <b>12 ПОБЕДИТЕЛЕЙ НАРОДНОГО ГОЛОСОВАНИЯ</b>'
            elif status=='voting':
                candidate_ids=[]
                for rec in d.get('nominations',{}).values():
                    # Only personal nominations belong to public voting.
                    # The highest-rated cards are kept in statistical_cards
                    # and must never leak into this list.
                    personal=rec.get('popular')
                    if personal is None:
                        personal=rec.get('cards',[])
                    statistical={int(x) for x in rec.get('statistical_cards',[])}
                    candidate_ids.extend(int(x) for x in personal if int(x) not in statistical)
                ids=list(dict.fromkeys(candidate_ids))
                ids.sort(key=lambda oid:(-totals.get(oid,0),oid))
                title='🗳 <b>КАНДИДАТЫ НАРОДНОГО ГОЛОСОВАНИЯ</b>'
            else:
                ids=[]
                title='🗳 <b>НАРОДНОЕ ГОЛОСОВАНИЕ</b>'
            lines=[title,f'Карточек в списке: <b>{len(ids)}</b>',
                   f'Голосов отдано: <b>{sum(totals.values())}</b>','']
            for place,oid in enumerate(ids,1):
                owned=await s.get(OwnedCard,oid)
                card=await s.get(Card,owned.card_id) if owned else None
                owner=await s.get(User,owned.user_id) if owned else None
                if not card:
                    lines.append(f'{place}. Карточка #{oid} — недоступна · {totals.get(oid,0)} голосов')
                    continue
                owner_name=('@'+owner.username.lstrip('@') if owner and owner.username
                            else ((owner.team_name or owner.first_name) if owner else 'владелец не найден'))
                lines.append(f'{place}. <b>{html.escape(card.player_name)}</b> · {card.position} · {card.ovr} OVR')
                lines.append(f'   Владелец: {html.escape(owner_name)} · Голосов: <b>{totals.get(oid,0)}</b>')
            if not ids:
                lines.append('Список пока пуст: игроки ещё не выдвинули карточки или голосование не запущено.')
            kb=InlineKeyboardBuilder()
            kb.button(text='⬅️ К управлению',callback_data='allstaradm:home')
            kb.adjust(1)
            await c.message.answer('\n'.join(lines),parse_mode='HTML',reply_markup=kb.as_markup())
        await c.answer()

    @dp.callback_query(F.data.startswith('allstaradm:stats:'))
    async def allstar_admin_stats(c):
        if not admin(c.from_user.id): await c.answer('⛔ Нет доступа.',show_alert=True); return
        page=max(0,int(c.data.rsplit(':',1)[1]))
        async with Session() as s:
            row,d=await allstar_state(s)
            if d.get('status')!='admin_selection': await c.answer('Этап составов закрыт.',show_alert=True); return
            items=await _allstar_stat_list(s,d); chosen=set(int(x) for x in d.get('statistical_picks',[]))
            required_stats=max(0,24-len(set(int(x) for x in d.get('popular_winners',[]))))
            kb=InlineKeyboardBuilder()
            page_size=12
            page_items=items[page*page_size:page*page_size+page_size]
            stat_lines=[]
            for oid,card,st in page_items:
                mark='✅' if oid in chosen else '▫️'
                name=html.escape(card.player_name)
                position=html.escape(str(card.position or '—'))
                stat_lines.append(
                    f"{mark} <b>{name}</b> · {position}\n"
                    f"   М {st['matches']} | Г {st['goals']} | П {st['assists']} | "
                    f"О {st['points']} | ОЗИ {st['ppg']:.2f}"
                )
                label=f"{mark} {card.player_name[:20]}"
                kb.button(text=label[:60],callback_data=f'allstaradm:statpick:{oid}:{page}')
            if page: kb.button(text='⬅️ Назад',callback_data=f'allstaradm:stats:{page-1}')
            if (page+1)*page_size<len(items): kb.button(text='Далее ➡️',callback_data=f'allstaradm:stats:{page+1}')
            kb.button(text='⬅️ К управлению',callback_data='allstaradm:home')
            kb.adjust(2)
            page_count=max(1,(len(items)+page_size-1)//page_size)
            body=(f'📊 <b>ДОБОР ИГРОКОВ ПО СТАТИСТИКЕ</b>\n'
                  f'Выбрано: <b>{len(chosen)}/{required_stats}</b> · Страница {page+1}/{page_count}\n'
                  f'М — матчи · Г — голы · П — передачи · О — очки · ОЗИ — очки за игру\n\n'
                  + '\n\n'.join(stat_lines))
            try:
                await c.message.edit_text(body,parse_mode='HTML',reply_markup=kb.as_markup())
            except Exception:
                await c.message.answer(body,parse_mode='HTML',reply_markup=kb.as_markup())
        await c.answer()

    @dp.callback_query(F.data.startswith('allstaradm:statpick:'))
    async def allstar_admin_statpick(c):
        if not admin(c.from_user.id): await c.answer('⛔ Нет доступа.',show_alert=True); return
        _,_,oid,page=c.data.split(':'); oid=int(oid); page=int(page)
        async with Session() as s:
            row,d=await allstar_state(s)
            items=await _allstar_stat_list(s,d)
            if d.get('status')!='admin_selection' or oid not in {x[0] for x in items}: await c.answer('Кандидат недоступен.',show_alert=True); return
            chosen=list(dict.fromkeys(int(x) for x in d.get('statistical_picks',[])))
            required_stats=max(0,24-len(set(int(x) for x in d.get('popular_winners',[]))))
            if oid in chosen: chosen.remove(oid)
            elif len(chosen)<required_stats: chosen.append(oid)
            else: await c.answer(f'Нужно добрать только {required_stats} игроков по статистике.',show_alert=True); return
            d['statistical_picks']=chosen; row.setting_value=json.dumps(d,ensure_ascii=False); await s.commit()
        await allstar_admin_stats(c,page)

    @dp.callback_query(F.data.startswith('allstaradm:teams:'))
    async def allstar_admin_teams(c, acknowledge=True):
        if not admin(c.from_user.id): await c.answer('⛔ Нет доступа.',show_alert=True); return
        if acknowledge: await c.answer()
        page=max(0,int(c.data.rsplit(':',1)[1]))
        async with Session() as s:
            row,d=await allstar_state(s)
            if d.get('status')!='admin_selection':
                await c.answer('Этап составов закрыт.',show_alert=True); return
            # Remove stale/deleted owned-card references from vote winners, then
            # top up the statistical selection so the division picker always has 24 real cards.
            valid_popular=[]
            popular_card_ids=set()
            for oid in dict.fromkeys(int(x) for x in d.get('popular_winners',[])):
                oc=await s.get(OwnedCard,oid)
                card=await s.get(Card,oc.card_id) if oc else None
                if card and card.id not in popular_card_ids:
                    valid_popular.append(oid)
                    popular_card_ids.add(card.id)
            picks=[]
            picked_card_ids=set(popular_card_ids)
            for oid in dict.fromkeys(int(x) for x in d.get('statistical_picks',[])):
                oc=await s.get(OwnedCard,oid)
                card=await s.get(Card,oc.card_id) if oc else None
                if card and card.id not in picked_card_ids:
                    picks.append(oid)
                    picked_card_ids.add(card.id)
            required_stats=max(0,24-len(valid_popular))
            if len(picks)<required_stats:
                for oid,card,st in await _allstar_stat_list(s,{**d,'popular_winners':valid_popular}):
                    if card.id in picked_card_ids: continue
                    picks.append(oid)
                    picked_card_ids.add(card.id)
                    if len(picks)>=required_stats: break
            if len(valid_popular)+len(picks)<24:
                await c.answer(f'Не хватает действительных карточек: найдено {len(valid_popular)+len(picks)} из 24. Обновите список кандидатов.',show_alert=True); return
            d['popular_winners']=valid_popular
            d['statistical_picks']=picks[:required_stats]
            row.setting_value=json.dumps(d,ensure_ascii=False)
            await s.commit()
            ids=valid_popular+d['statistical_picks']
            if len(ids)!=24: await c.answer(f'Нужно 24 разных карточки. Сейчас: {len(ids)}.',show_alert=True); return
            teams=d.setdefault('teams',{name:[] for name in DIVISIONS})
            for name in DIVISIONS: teams.setdefault(name,[])
            # Build the display list from existing cards first, so missing/deleted
            # records cannot leave a short page in the middle of the picker.
            players=[]
            for oid in ids:
                oc=await s.get(OwnedCard,oid)
                card=await s.get(Card,oc.card_id) if oc else None
                if card: players.append((oid,card))
            page_size=4
            page_count=max(1,(len(players)+page_size-1)//page_size)
            page=min(page,page_count-1)
            kb=InlineKeyboardBuilder()
            page_players=players[page*page_size:(page+1)*page_size]
            for oid,card in page_players:
                current=next((i for i,name in enumerate(DIVISIONS) if oid in teams[name]),-1)
                kb.button(text=f'🏒 {card.player_name[:18]} · {DIVISIONS[current].replace("Дивизион ","") if current>=0 else "не распределён"}',callback_data=f'allstaradm:noop:{oid}')
                for idx,name in enumerate(DIVISIONS):
                    kb.button(text=f'{idx+1} · {name.replace("Дивизион ","")}',callback_data=f'allstaradm:assign:{oid}:{idx}:{page}')
            if page: kb.button(text='⬅️ Назад',callback_data=f'allstaradm:teams:{page-1}')
            if page+1<page_count: kb.button(text='Далее ➡️',callback_data=f'allstaradm:teams:{page+1}')
            counts=' · '.join(f'{i+1}: {len(teams[name])}/6' for i,name in enumerate(DIVISIONS))
            kb.button(text='✅ Утвердить составы и начать плей-офф',callback_data='allstaradm:finalize')
            kb.button(text='⬅️ К управлению',callback_data='allstaradm:home')
            row_sizes=[]
            for _ in page_players: row_sizes.extend((1,4))
            row_sizes.extend((1,1,1,1))
            kb.adjust(*row_sizes)
            text=f'🏒 <b>РАСПРЕДЕЛЕНИЕ ПО ДИВИЗИОНАМ</b>\n{counts}\nНажмите номер дивизиона под карточкой. В каждой команде должно быть по 6 игроков.\nСтраница {page+1}/{page_count}'
            await c.message.edit_text(text,parse_mode='HTML',reply_markup=kb.as_markup())

    @dp.callback_query(F.data.startswith('allstaradm:assign:'))
    async def allstar_admin_assign(c):
        if not admin(c.from_user.id): await c.answer('⛔ Нет доступа.',show_alert=True); return
        await c.answer('Обновляю состав…')
        _,_,oid,idx,page=c.data.split(':'); oid=int(oid); idx=int(idx); page=int(page)
        if idx not in range(4): await c.answer('Неверный дивизион.',show_alert=True); return
        async with Session() as s:
            row,d=await allstar_state(s)
            ids={int(x) for x in d.get('popular_winners',[])+d.get('statistical_picks',[])}
            if d.get('status')!='admin_selection' or oid not in ids: await c.answer('Карточка недоступна.',show_alert=True); return
            teams=d.setdefault('teams',{name:[] for name in DIVISIONS})
            for name in DIVISIONS: teams.setdefault(name,[])
            target=DIVISIONS[idx]
            if oid in teams[target]: teams[target].remove(oid)
            else:
                if len(teams[target])>=6: await c.answer('В дивизионе уже 6 игроков.',show_alert=True); return
                for name in DIVISIONS:
                    if oid in teams[name]: teams[name].remove(oid)
                teams[target].append(oid)
            row.setting_value=json.dumps(d,ensure_ascii=False); await s.commit()
        await allstar_admin_teams(c,page,False)

    @dp.callback_query(F.data.startswith('allstaradm:noop:'))
    async def allstar_admin_noop(c): await c.answer('Выберите один из четырёх дивизионов.')

    @dp.callback_query(F.data=='allstaradm:finalize')
    async def allstar_admin_finalize(c):
        if not admin(c.from_user.id): await c.answer('⛔ Нет доступа.',show_alert=True); return
        async with Session() as s:
            row,d=await allstar_state(s); teams=d.get('teams',{})
            required_stats=max(0,24-len(set(int(x) for x in d.get('popular_winners',[]))))
            selected_stats=set(int(x) for x in d.get('statistical_picks',[]))
            popular_winners=set(int(x) for x in d.get('popular_winners',[]))
            if d.get('status')!='admin_selection' or len(selected_stats)!=required_stats or len(popular_winners|selected_stats)!=24 or any(len(teams.get(name,[]))!=6 for name in DIVISIONS):
                await c.answer(f'Нужно собрать 24 разных карточки: {len(popular_winners)} из голосования и {required_stats} по статистике, затем распределить по 6 в каждый дивизион.',show_alert=True); return
            for division in DIVISIONS:
                positions=set()
                for oid in teams.get(division,[]):
                    oc=await s.get(OwnedCard,int(oid)); card=await s.get(Card,oc.card_id) if oc else None
                    if card: positions.add(card.position)
                if positions!={'LW','C','RW','LD','RD','G'}:
                    await c.answer(f'В составе «{division}» должны быть все 6 позиций: LW, C, RW, LD, RD, G.',show_alert=True); return
            d['status']='playoffs'; d['playoff_stage']='semifinals'
            d['semifinal_pairs']=[[DIVISIONS[0],DIVISIONS[1]],[DIVISIONS[2],DIVISIONS[3]]]
            d['teams_confirmed_at']=now().isoformat()
            row.setting_value=json.dumps(d,ensure_ascii=False); await s.commit()
        async with Session() as s:
            row,d=await allstar_state(s)
            teams=d.get('teams',{})
            lines=['⭐ <b>СОСТАВЫ МАТЧА ВСЕХ ЗВЁЗД УТВЕРЖДЕНЫ!</b>']
            for name in DIVISIONS:
                lines.append(f'\n<b>{name}</b>')
                for oid in teams.get(name,[]):
                    oc=await s.get(OwnedCard,int(oid)); card=await s.get(Card,oc.card_id) if oc else None
                    owner=await s.get(User,oc.user_id) if oc else None
                    if card:
                        nick=(owner.team_name or owner.first_name or f'Игрок {owner.id}') if owner else 'Игрок'
                        uname='@'+owner.username.lstrip('@') if owner and owner.username else (f'ID {owner.id}' if owner else '—')
                        lines.append(f'• {html.escape(card.player_name)} ({html.escape(nick)} · {html.escape(uname)})')
        sent=await allstar_broadcast('\n'.join(lines)+'\n\n🏒 Начинается плей-офф: два полуфинала, матч за третье место и финал. Конкурсов нет.')
        await c.answer('Составы утверждены.')
        await c.message.answer(f'🏒 Составы готовы. Уведомления отправлены: {sent}. Полуфиналы запущены.')

    async def competitions(m):
        kb=InlineKeyboardBuilder()
        kb.button(text='🏆 Кубок КХЛ',callback_data='player:cup')
        kb.button(text='🌍 Битва клубов',callback_data='clubbattle:home')
        kb.button(text='⭐ Матч всех звёзд',callback_data='allstar:home')
        kb.button(text='⬅️ Главное меню',callback_data='player:home')
        kb.adjust(1)
        await m.answer('🏆 <b>СОРЕВНОВАНИЯ</b>\nВыберите соревнование:',parse_mode='HTML',reply_markup=kb.as_markup())


    @dp.message(Command('khlcup'))
    @dp.message(F.text=='🏆 Кубок КХЛ')
    async def khl_cup(m):
        current=now().astimezone(MOSCOW)
        monday=current.date()-timedelta(days=current.weekday())
        registration_open=current.weekday()==6 and (current.hour,current.minute)>=(19,0) and (current.hour,current.minute)<(23,0)
        target_date=current.date()+timedelta(days=1) if registration_open else monday
        iso=target_date.isocalendar()
        season_key_value=f'{iso.year}-W{iso.week:02d}'
        async with Session() as s:
            try: await active_user(s,m.from_user)
            except ValueError as e: await m.answer(str(e)); return
            cup=await s.scalar(select(KhlCup).where(KhlCup.day_key==season_key_value))
            if cup is None and registration_open:
                cup=KhlCup(day_key=season_key_value,status='registration')
                s.add(cup); await s.commit(); await s.refresh(cup)
            count=await s.scalar(select(func.count(KhlCupEntry.id)).where(KhlCupEntry.cup_id==cup.id)) if cup else 0
            registered=bool(cup and await s.scalar(select(KhlCupEntry.id).where(
                KhlCupEntry.cup_id==cup.id,KhlCupEntry.user_id==m.from_user.id)))
            entries=(await s.scalars(select(KhlCupEntry).where(KhlCupEntry.cup_id==cup.id).order_by(
                KhlCupEntry.points.desc(),KhlCupEntry.wins.desc(),KhlCupEntry.goals.desc(),KhlCupEntry.user_id
            ))).all() if cup else []
            history=(await s.scalars(select(KhlCup).where(KhlCup.status=='completed',KhlCup.champion_id>0,KhlCup.day_key.like('%-W%'))
                .order_by(KhlCup.day_key.desc()).limit(5))).all()
            lines=[
                '🏆 <b>КУБОК КХЛ</b>',
                'Регистрация: воскресенье, 19:00–23:00 МСК',
                'Матчи: понедельник–суббота, 10:10, 13:10, 16:10 и 19:10 МСК. Плей-офф — воскресенье.',
                '🏒 Плей-офф: серии до 4 побед, максимум 7 матчей в каждой паре.',
                'Очки: победа — 2, поражение в овертайме — 1.',
                '',
                '<b>🎁 НАГРАДЫ:</b>',
                '🥇 15 000 🪙 + 100 💎 + 3 легендарных пака',
                '🥈 10 000 🪙 + 70 💎 + 2 легендарных пака',
                '🥉 3–4: 6 000 🪙 + 50 💎 + хроматический пак',
                '🏅 5–8: 4 000 🪙 + 30 💎 + элитный пак',
                '🎖 9–16: 2 000 🪙 + 15 💎 + премиум-пак',
                '🎴 Паки открываются автоматически, карточки поступают в коллекцию.',
                ''
            ]
            if cup:
                status_labels={'registration':('🟢 Регистрация открыта' if registration_open else '🔒 Регистрация закрыта'),
                    'closed':'🔒 Регистрация закрыта, сезон скоро начнётся',
                    'running':'⚔️ Идёт регулярный этап','playoffs':'🏆 Идёт плей-офф','completed':'🏁 Сезон завершён'}
                lines.append(status_labels.get(cup.status,'⏳ Ожидание'))
                if not registration_open and cup.status in ('registration','closed'):
                    lines.append('📅 Расписание матчей будет опубликовано в 08:00 МСК.')
                lines.append(f'👥 Участников: <b>{count}</b>')
                if cup.status=='registration':
                    lines.append('Записывайтесь до 23:00 воскресенья. Нужно минимум 2 участника.')
                if cup.champion_id:
                    champion=await s.get(User,cup.champion_id)
                    champion_nick=(champion.team_name or champion.first_name or f'Игрок {cup.champion_id}') if champion else str(cup.champion_id)
                    champion_label=f'{champion_nick} (@{champion.username.lstrip("@")})' if champion and champion.username else champion_nick
                    lines.append(f'\n🥇 Чемпион недели: <b>{html.escape(champion_label)}</b>')
            else:
                lines.append('🔒 Регистрация закрыта.')
                lines.append('📅 Расписание матчей будет опубликовано в 08:00 МСК.')
                lines.append('Следующая регистрация откроется в воскресенье в 19:00 МСК.')
            if history:
                lines.append('\n<b>История чемпионов:</b>')
                for old in history:
                    champ=await s.get(User,old.champion_id)
                    name=(champ.first_name or champ.team_name) if champ else f'Игрок {old.champion_id}'
                    lines.append(f'• {old.day_key}: {html.escape(name)}')
            kb=InlineKeyboardBuilder()
            if cup and cup.status=='registration' and registration_open:
                kb.button(text=('❌ Отменить регистрацию' if registered else '✅ Зарегистрироваться'),callback_data=('khlcup:leave' if registered else 'khlcup:join'))
            if cup and cup.status in ('running','playoffs'):
                kb.button(text='📋 Регулярка',callback_data='khlview:regular')
                kb.button(text='🏆 Плей-офф',callback_data='khlview:playoff')
                kb.button(text='📊 Выходы в плей-офф',callback_data='khlview:conditions')
            kb.button(text='⬅️ Главное меню',callback_data='player:home')
            kb.adjust(1)
        await m.answer('\n'.join(lines),parse_mode='HTML',reply_markup=kb.as_markup())

    @dp.callback_query(F.data.startswith('khlview:'))
    async def khl_cup_view(c:CallbackQuery):
        view=c.data.split(':',1)[1]
        if view not in ('regular','playoff','conditions'):
            await c.answer('Раздел не найден.',show_alert=True); return
        current=now().astimezone(MOSCOW)
        monday=current.date()-timedelta(days=current.weekday())
        registration_open=current.weekday()==6 and (current.hour,current.minute)>=(19,0) and (current.hour,current.minute)<(23,0)
        target_date=current.date()+timedelta(days=1) if registration_open else monday
        iso=target_date.isocalendar()
        key=f'{iso.year}-W{iso.week:02d}'
        async with Session() as s:
            cup=await s.scalar(select(KhlCup).where(KhlCup.day_key==key))
            if not cup or cup.status not in ('running','playoffs'):
                await c.answer('Сейчас активный Кубок КХЛ не проводится.',show_alert=True); return
            entries=(await s.scalars(select(KhlCupEntry).where(KhlCupEntry.cup_id==cup.id).order_by(
                KhlCupEntry.points.desc(),KhlCupEntry.wins.desc(),KhlCupEntry.goals.desc(),KhlCupEntry.user_id
            ))).all()
            stage='playoff'
            games=(await s.scalars(select(KhlCupMatch).where(
                KhlCupMatch.cup_id==cup.id,KhlCupMatch.stage==stage
            ).order_by(KhlCupMatch.round_no,KhlCupMatch.match_index))).all() if view=='playoff' else []
            if view=='regular':
                lines=['📋 <b>КУБОК КХЛ · РЕГУЛЯРНЫЙ ЭТАП</b>','']
                if entries:
                    lines.append('<b>ТУРНИРНАЯ ТАБЛИЦА</b>')
                    for place,e in enumerate(entries,1):
                        u=await s.get(User,e.user_id)
                        name=(u.team_name or u.first_name or f'Игрок {e.user_id}') if u else f'Игрок {e.user_id}'
                        if u and u.username: name+=f' (@{u.username.lstrip("@")})'
                        lines.append(f'{place}. {html.escape(name)} — {e.points} очк. · {e.games} матч. · {e.wins} побед · {e.goals} голов')

            elif view=='conditions':
                lines=['📊 <b>КУБОК КХЛ · УСЛОВИЯ ВЫХОДА В ПЛЕЙ-ОФФ</b>','',
                       f'В плей-офф проходят первые {int(cup.playoff_size or 8)} игроков.']
                league_rows=(await s.scalars(select(KhlCupMatch).where(
                    KhlCupMatch.cup_id==cup.id,
                    KhlCupMatch.stage=='league',
                    KhlCupMatch.status!='completed'
                ))).all()
                remaining={entry.user_id:0 for entry in entries}
                for pending in league_rows:
                    if pending.home_user_id in remaining:
                        remaining[pending.home_user_id]+=1
                    if pending.away_user_id in remaining:
                        remaining[pending.away_user_id]+=1
                ceiling={entry.user_id:int(entry.points or 0)+2*remaining[entry.user_id] for entry in entries}
                for entry in entries:
                    uid=entry.user_id
                    player=await s.get(User,uid)
                    raw_team=(player.team_name or '').strip() if player else ''
                    raw_first=(player.first_name or '').strip() if player else ''
                    # Точка и дефис могут быть настоящими никами игрока — не подменяем их.
                    player_name=raw_team or raw_first or f'Игрок {uid}'
                    username=f' (@{player.username.lstrip("@")})' if player and player.username else ''
                    label=html.escape(player_name+username)
                    current_points=int(entry.points or 0)
                    max_points=ceiling[uid]
                    playoff_size=int(cup.playoff_size or 8)
                    if cup.status=='playoffs' or not league_rows:
                        place=next((i for i,candidate in enumerate(entries,1) if candidate.user_id==uid),len(entries)+1)
                        if place<=playoff_size:
                            lines.append(f'✅ <b>{label}</b> — вышел в плей-офф (место {place}, {current_points} очков).')
                        else:
                            lines.append(f'❌ <b>{label}</b> — не вышел в плей-офф (место {place}, {current_points} очков).')
                        continue
                    ahead_now=sum(1 for other in entries if other.user_id!=uid and int(other.points or 0)>max_points)
                    possible_ahead=sum(1 for other in entries if other.user_id!=uid and ceiling[other.user_id]>=current_points)
                    if ahead_now>=playoff_size:
                        lines.append(f'❌ <b>{label}</b> — не выходит в плей-офф: математически потерял шансы (максимум {max_points} очков).')
                        continue
                    if possible_ahead<playoff_size:
                        lines.append(f'✅ <b>{label}</b> — уже гарантировал выход в плей-офф.')
                        continue
                    own_games=[game for game in league_rows if uid in (game.home_user_id,game.away_user_id)]
                    if not own_games:
                        lines.append(f'🟡 <b>{label}</b> — сохраняет шансы; следите за результатами конкурентов.')
                        continue
                    rival_names=[]
                    for game in own_games:
                        opponent_id=game.away_user_id if game.home_user_id==uid else game.home_user_id
                        opponent=next((candidate for candidate in entries if candidate.user_id==opponent_id),None)
                        if opponent and int(opponent.points or 0)>=current_points and ceiling[opponent_id]>=current_points:
                            opponent_user=await s.get(User,opponent_id)
                            if opponent_user:
                                opponent_name=opponent_user.team_name or opponent_user.first_name or f'Игрок {opponent_id}'
                                opponent_tag=f' (@{opponent_user.username.lstrip("@")})' if opponent_user.username else ''
                                rival_names.append(html.escape(opponent_name+opponent_tag))
                    condition=f'нужно выиграть оставшиеся {len(own_games)} матч(а/ей) (максимум {max_points} очков)'
                    if rival_names:
                        condition+='; важные матчи против: '+', '.join(dict.fromkeys(rival_names))
                    lines.append(f'🟡 <b>{label}</b> — ещё может выйти: {condition}.')
            else:
                lines=['🏆 <b>КУБОК КХЛ · ПЛЕЙ-ОФФ</b>','Серии до 4 побед, максимум 7 матчей.','']
                lines.append('<b>СЕРИИ И РЕЗУЛЬТАТЫ</b>')
            if games:
                if view=='playoff':
                    grouped={}
                    for game in games:
                        grouped.setdefault((game.round_no,game.match_index//10),[]).append(game)
                    first_round_no=100 if int(cup.playoff_size or 8)<=8 else 101
                    for (round_no,series_no),series_games in sorted(grouped.items()):
                        first=series_games[0]
                        home=await s.get(User,first.home_user_id)
                        away=await s.get(User,first.away_user_id) if first.away_user_id else None
                        hn=(home.team_name or home.first_name) if home else f'Игрок {first.home_user_id}'
                        an=(away.team_name or away.first_name) if away else ('Проход по сетке' if not first.away_user_id else f'Игрок {first.away_user_id}')
                        if home and home.username:
                            hn+=f' (@{home.username.lstrip("@")})'
                        if away and away.username:
                            an+=f' (@{away.username.lstrip("@")})'
                        home_wins=sum(1 for g in series_games if g.status=='completed' and g.winner_id==first.home_user_id)
                        away_wins=sum(1 for g in series_games if g.status=='completed' and g.winner_id==first.away_user_id and first.away_user_id)
                        display_round=max(1,int(first.round_no)-first_round_no+1)
                        if first.away_user_id:
                            lines.append(f'• Раунд {display_round}: <b>{html.escape(hn)} — {html.escape(an)}</b> · <b>{home_wins}:{away_wins}</b>')
                        else:
                            lines.append(f'• Раунд {display_round}: <b>{html.escape(hn)}</b> — проходит автоматически')
                else:
                    for game in games:
                        home=await s.get(User,game.home_user_id)
                        away=await s.get(User,game.away_user_id) if game.away_user_id else None
                        hn=(home.team_name or home.first_name) if home else f'Игрок {game.home_user_id}'
                        an=(away.team_name or away.first_name) if away else ('Бай' if not game.away_user_id else f'Игрок {game.away_user_id}')
                        when=format_msk(game.scheduled_at,naive_is_utc=False)
                        result=''
                        if game.match_id:
                            match=await s.get(Match,game.match_id)
                            if match and match.status=='completed':
                                result=f' — <b>{match.home_score}:{match.away_score}</b>'
                            else: result=' — ⏳ матч идёт'
                        else: result=' — ⏳ ожидает начала'
                        lines.append(f'• {when}: {html.escape(hn)} — {html.escape(an)}{result}')
            elif view=='playoff' and not games:
                lines.append('Серии ещё не сформированы.')
        kb=InlineKeyboardBuilder()
        kb.button(text='⬅️ К Кубку КХЛ',callback_data='player:cup')
        kb.adjust(1)
        await c.message.answer('\n'.join(lines)[:3900],parse_mode='HTML',reply_markup=kb.as_markup())
        await c.answer()

    @dp.callback_query(F.data.startswith('khlcup:'))
    async def khl_cup_action(c:CallbackQuery):
        action=c.data.split(':',1)[1]
        current=now().astimezone(MOSCOW)
        if current.weekday()!=6 or (current.hour,current.minute)<(19,0) or (current.hour,current.minute)>=(23,0):
            await c.answer('Регистрация доступна по воскресеньям с 19:00 до 23:00 МСК.',show_alert=True)
            return
        async with Session() as s:
            try: await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            next_monday=current.date()+timedelta(days=1)
            iso=next_monday.isocalendar()
            key=f'{iso.year}-W{iso.week:02d}'
            cup=await s.scalar(select(KhlCup).where(KhlCup.day_key==key).with_for_update())
            if cup is None:
                cup=KhlCup(day_key=key,status='registration')
                s.add(cup); await s.flush()
            if cup.status!='registration':
                await c.answer('Регистрация на этот сезон уже закрыта.',show_alert=True); return
            entry=await s.scalar(select(KhlCupEntry).where(KhlCupEntry.cup_id==cup.id,KhlCupEntry.user_id==c.from_user.id).with_for_update())
            if action=='join':
                roster=await lineup(s,c.from_user.id)
                if len(roster)!=6 or {card.position for _,card in roster}!=set(POSITIONS):
                    await c.answer('Для участия нужен полный состав из шести позиций.',show_alert=True); return
                if entry:
                    await c.answer('Вы уже зарегистрированы.',show_alert=True); return
                s.add(KhlCupEntry(cup_id=cup.id,user_id=c.from_user.id))
                await s.commit()
                await c.answer('Вы зарегистрированы на недельный Кубок КХЛ!')
            elif action=='leave':
                if not entry:
                    await c.answer('Вы не зарегистрированы.',show_alert=True); return
                await s.delete(entry); await s.commit()
                await c.answer('Регистрация отменена.')
            else:
                await c.answer('Неизвестное действие.',show_alert=True); return
        try: await khl_cup(SimpleNamespace(from_user=c.from_user,answer=c.message.answer))
        except Exception:
            try: await c.message.answer('🏆 Статус Кубка обновлён. Откройте раздел «Кубок КХЛ» ещё раз.')
            except Exception: pass

    @dp.callback_query(F.data.startswith('tournament:'))
    async def tournament_action(c:CallbackQuery):
        action=c.data.split(':',1)[1]
        async with Session() as s:
            try: await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            if action=='table':
                t=await s.scalar(select(DailyTournament).where(DailyTournament.status=='open').order_by(DailyTournament.id.desc()))
                if not t:
                    await c.message.answer('🏆 Текущий турнир пока не создан. Пишите админу.')
                    await c.answer(); return
                rows=(await s.scalars(select(TournamentEntry).where(TournamentEntry.tournament_id==t.id,TournamentEntry.games>0).order_by(desc(TournamentEntry.points),desc(TournamentEntry.wins),desc(TournamentEntry.goals),TournamentEntry.user_id).limit(10))).all()
                lines=[f'🏆 {t.title or "ТУРНИР"}',f'Статус: {"🟢 идёт" if t.status=="open" else "🔴 завершён"}','']
                defaults={1:(10000,20),2:(7000,15),3:(5000,10),4:(3000,7),5:(2000,5)}
                prizes={}
                for place,(coins,gems) in defaults.items():
                    cfg=await s.get(TournamentPrizeConfig,place)
                    prizes[place]=(cfg.coins,cfg.gems) if cfg else (coins,gems)
                for i,row in enumerate(rows,1):
                    user=await s.get(User,row.user_id)
                    lines.append(f'{i}. {user.first_name or "Игрок" if user else "Игрок"} — {row.points} очк. · Матчи: {row.games} · {row.wins} побед · {row.goals} голов')
                if len(rows)==0: lines.append('Пока нет участников.')
                elif rows:
                    lead=rows[0]
                    lines.append(f'\n🥇 Первое место: {lead.points} очков, {lead.wins} побед и {lead.goals} голов. Сначала сравниваются очки, затем победы, затем голы.')
                lines.extend(['','🎁 ПРИЗЫ ТОП-5:'])
                for place,(coins,gems) in prizes.items(): lines.append(f'{place}. {coins} 🪙 + {gems} 💎')
                await c.message.answer('\n'.join(lines),reply_markup=tournament_keyboard())
        await c.answer()

    clan_steps={}
    clan_invite_steps=set()
    def clan_keyboard(is_member=False):
        kb=InlineKeyboardBuilder()
        if is_member:
            kb.button(text='⚔️ Недельная битва',callback_data='clanmenu:battle')
            kb.button(text='👥 Участники клана',callback_data='clanmenu:members')
            kb.button(text='🏆 Рейтинг кланов',callback_data='clanmenu:top')
            kb.button(text='👥 Пригласить игрока',callback_data='clanmenu:invite')
            kb.button(text='🚪 Покинуть клан',callback_data='clanmenu:leave')
        else:
            kb.button(text='➕ Создать клан',callback_data='clanmenu:create')
            kb.button(text='🔎 Найти клан и вступить',callback_data='clanmenu:join')
        kb.button(text='⬅️ Главное меню',callback_data='player:home')
        kb.adjust(1); return kb.as_markup()

    @dp.message(Command('clan'))
    @dp.message(F.text=='🛡 Кланы')
    async def clan(m):
        parts=(m.text or '').split(maxsplit=2)
        async with Session() as s:
            try: await active_user(s,m.from_user)
            except ValueError as e: await m.answer(str(e)); return
            if len(parts)>=3 and parts[1].lower()=='create':
                try: cl=await create_clan(s,m.from_user.id,parts[2]); await m.answer(f'🎉 <b>КЛАН СОЗДАН!</b>\n🛡 <b>{html.escape(cl.name)}</b>\n🆔 ID клана: <code>{cl.id}</code>\nТеперь собирайте состав и участвуйте в битвах!',parse_mode='HTML',reply_markup=clan_keyboard(True))
                except ValueError as e: await m.answer(str(e))
                return
            if len(parts)>=3 and parts[1].lower()=='invite':
                try:
                    inv=await create_clan_invite(s,m.from_user.id,int(parts[2]))
                    kb=InlineKeyboardBuilder(); kb.button(text='✅ Принять',callback_data=f'clanyes:{inv.id}'); kb.button(text='❌ Отклонить',callback_data=f'clanno:{inv.id}'); kb.adjust(2)
                    try:
                        await m.bot.send_message(int(parts[2]),'🛡 <b>ПРИГЛАШЕНИЕ В КЛАН</b>\nПримите или отклоните приглашение:',parse_mode='HTML',reply_markup=kb.as_markup())
                    except Exception:
                        inv.status='delivery_failed'; await s.commit()
                        await m.answer('⚠️ <b>Не удалось отправить приглашение.</b>\nИгрок должен сначала открыть бота и нажать /start.',parse_mode='HTML')
                        return
                    await m.answer('📨 Приглашение отправлено!')
                except ValueError as e: await m.answer(str(e))
                return
            if len(parts)>=3 and parts[1].lower()=='kick':
                try:
                    await kick_clan_member(s,m.from_user.id,int(parts[2]))
                    await m.answer('🚪 Игрок исключён из клана.')
                except (ValueError,TypeError) as e: await m.answer(str(e))
                return
            if len(parts)>=2 and parts[1].lower()=='leave':
                try: await leave_clan(s,m.from_user.id); await m.answer('👋 Вы покинули клан. Будем рады видеть вас снова!')
                except ValueError as e: await m.answer(str(e))
                return
            if len(parts)>=3 and parts[1].lower()=='transfer':
                try:
                    cl=await transfer_clan_owner(s,m.from_user.id,int(parts[2]))
                    await m.answer(f'👑 <b>Владелец клана «{html.escape(cl.name)}» успешно изменён.</b>',parse_mode='HTML')
                except ValueError as e: await m.answer(str(e))
                return
            if len(parts)>=4 and parts[1].lower()=='role':
                try: await set_clan_role(s,m.from_user.id,int(parts[2]),parts[3].lower()); await m.answer('✅ Роль участника успешно обновлена.')
                except ValueError as e: await m.answer(str(e))
                return
            if len(parts)>=3 and parts[1].lower()=='join':
                try: cl=await join_clan(s,m.from_user.id,int(parts[2])); await m.answer(f'🎉 <b>Вы вступили в клан «{html.escape(cl.name)}»!</b>',parse_mode='HTML',reply_markup=clan_keyboard(True))
                except (ValueError,TypeError) as e: await m.answer(str(e))
                return
            mem=await s.scalar(select(ClanMember).where(ClanMember.user_id==m.from_user.id))
            if mem:
                cl=await s.get(Clan,mem.clan_id); count=await s.scalar(select(func.count(ClanMember.id)).where(ClanMember.clan_id==cl.id))
                members_rating=await s.scalar(select(func.coalesce(func.sum(User.rating),0)).select_from(ClanMember).join(User,User.id==ClanMember.user_id).where(ClanMember.clan_id==cl.id)) or 0
                await m.answer(f'🛡 <b>{html.escape(cl.name)}</b>\n━━━━━━━━━━━━━━\n{clan_role_label(mem.role)}\n👥 <b>Состав:</b> {count}/25\n⚔️ <b>Очки рейтинговых матчей:</b> {cl.points:,}\n⭐ <b>Сумма рейтинга игроков:</b> {members_rating:,}\n━━━━━━━━━━━━━━\n<i>Выберите раздел управления кланом:</i>'.replace(',',' '),parse_mode='HTML',reply_markup=clan_keyboard(True))
            else:
                top=(await s.scalars(select(Clan).order_by(desc(Clan.points)).limit(10))).all()
                await m.answer('🛡 <b>КЛАНОВАЯ СИСТЕМА</b>\n━━━━━━━━━━━━━━\n🤝 Объединяйтесь с другими игроками.\n⚔️ Сражайтесь за очки в недельной битве.\n🏆 Поднимайтесь в рейтинге и получайте награды.\n\n<i>Создайте собственный клан или вступите в уже существующий.</i>',parse_mode='HTML',reply_markup=clan_keyboard(False))

    def clan_role_label(role):
        return {'owner':'👑 Владелец','admin':'🛡 Администратор','member':'👤 Участник'}.get(role,'👤 Участник')

    async def weekly_clan_battle_text(session):
        today=now().date()
        iso=today.isocalendar()
        week_key=f'{iso.year}-W{iso.week:02d}'
        tournament=await session.scalar(select(WeeklyClanTournament).where(WeeklyClanTournament.week_key==week_key))
        if not tournament:
            tournament=WeeklyClanTournament(week_key=week_key,status='open')
            session.add(tournament)
            await session.commit()
            await session.refresh(tournament)
        week_start=date.fromisocalendar(iso.year,iso.week,1)
        week_end=date.fromisocalendar(iso.year,iso.week,7)
        rows=(await session.scalars(
            select(WeeklyClanTournamentEntry)
            .where(WeeklyClanTournamentEntry.tournament_id==tournament.id)
            .order_by(desc(WeeklyClanTournamentEntry.points),desc(WeeklyClanTournamentEntry.wins),
                      desc(WeeklyClanTournamentEntry.goals),WeeklyClanTournamentEntry.clan_id)
            .limit(10)
        )).all()
        prizes={
            1:'30 000 🪙 + 60 💎 + премиум-пак каждому участнику',
            2:'20 000 🪙 + 40 💎 каждому участнику',
            3:'15 000 🪙 + 30 💎 каждому участнику',
            4:'10 000 🪙 + 20 💎 каждому участнику',
            5:'5 000 🪙 + 10 💎 каждому участнику',
        }
        lines=[
            '⚔️ <b>НЕДЕЛЬНАЯ БИТВА КЛАНОВ</b>',
            f'🗓 <b>Неделя:</b> {week_start.strftime("%d.%m.%Y")} — {week_end.strftime("%d.%m.%Y")}',
            '📌 Результаты матчей участников автоматически приносят очки их кланам.',
            '',
            '🏆 <b>НАГРАДЫ ЛУЧШИМ КЛАНАМ</b>',
        ]
        for place,reward in prizes.items():
            medal={1:'🥇',2:'🥈',3:'🥉'}.get(place,f'{place}.')
            lines.append(f'{medal} {reward}')
        lines.extend(['','📊 <b>ТЕКУЩИЙ РЕЙТИНГ</b>'])
        medals={1:'🥇',2:'🥈',3:'🥉'}
        for place,row in enumerate(rows,1):
            clan_obj=await session.get(Clan,row.clan_id)
            if clan_obj:
                mark=medals.get(place,f'{place}.')
                lines.append(
                    f'{mark} <b>{html.escape(clan_obj.name)}</b>\n'
                    f'   ⚔️ {row.points:,} очков · 🏅 {row.wins} побед · 🥅 {row.goals} голов'.replace(',',' ')
                )
        if not rows:
            lines.append('Пока нет результатов. Сыграйте матч — результат участника поможет вашему клану подняться в рейтинге!')
        else:
            lead=rows[0]
            lines.extend(['',f'👑 <b>Лидер недели:</b> {lead.points:,} очков · {lead.wins} побед · {lead.goals} голов'.replace(',',' ')])
        lines.extend(['','💡 <i>Награды распределяются между участниками клана после завершения недели.</i>'])
        return '\n'.join(lines)

    def clan_battle_keyboard():
        kb=InlineKeyboardBuilder()
        kb.button(text='⚔️ Найти матч',callback_data='pvp_start')
        kb.button(text='👥 Состав клана',callback_data='clanmenu:members')
        kb.button(text='⬅️ В меню клана',callback_data='player:clans')
        kb.adjust(1)
        return kb.as_markup()

    @dp.callback_query(F.data.startswith('clanmenu:'))
    async def clan_menu_action(c:CallbackQuery):
        action=c.data.split(':',1)[1]
        async with Session() as s:
            try: await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            member=await s.scalar(select(ClanMember).where(ClanMember.user_id==c.from_user.id))
            if action=='create':
                if member: await c.answer('Вы уже состоите в клане.',show_alert=True); return
                clan_steps[c.from_user.id]='create'
                await c.message.answer('✍️ <b>СОЗДАНИЕ КЛАНА</b>\nОтправьте название длиной от 3 до 30 символов.\nДля отмены используйте /cancelclan.',parse_mode='HTML')
            elif action=='join':
                if member: await c.answer('Вы уже состоите в клане.',show_alert=True); return
                clans=(await s.execute(
                    select(Clan,func.coalesce(func.sum(User.rating),0).label('members_rating'))
                    .outerjoin(ClanMember,ClanMember.clan_id==Clan.id)
                    .outerjoin(User,User.id==ClanMember.user_id)
                    .group_by(Clan.id)
                    .order_by(desc(Clan.points),desc(func.coalesce(func.sum(User.rating),0)),Clan.created_at,Clan.id)
                    .limit(20)
                )).all()
                kb=InlineKeyboardBuilder()
                for cl,members_rating in clans: kb.button(text=f'🛡 {cl.name} · {cl.points} очк. · ⭐ {members_rating}',callback_data=f'clanjoin:{cl.id}')
                kb.button(text='⬅️ Назад',callback_data='player:clans'); kb.adjust(1)
                await c.message.answer('🔎 <b>ВЫБОР КЛАНА</b>\nНажмите на клан, в который хотите вступить:',parse_mode='HTML',reply_markup=kb.as_markup())
            elif action=='leave':
                try: await leave_clan(s,c.from_user.id); await c.message.answer('👋 Вы покинули клан. Теперь можно создать свой или выбрать новый.',reply_markup=clan_keyboard(False))
                except ValueError as e: await c.answer(str(e),show_alert=True); return
            elif action=='members':
                if not member: await c.answer('Сначала вступите в клан.',show_alert=True); return
                clan_obj=await s.get(Clan,member.clan_id)
                rows=(await s.execute(select(ClanMember,User).join(User,User.id==ClanMember.user_id).where(ClanMember.clan_id==member.clan_id))).all()
                role_names={'owner':'👑 Владелец','admin':'🛡 Администратор','member':'👤 Участник'}
                rows.sort(key=lambda pair:(0 if pair[0].role=='owner' else 1 if pair[0].role=='admin' else 2,-(pair[1].rating or 0)))
                lines=[f'👥 <b>СОСТАВ КЛАНА «{html.escape(clan_obj.name)}»</b>',f'👤 Участники: {len(rows)}/25','━━━━━━━━━━━━━━']
                for idx,(mem,user) in enumerate(rows,1):
                    display=(user.first_name or user.username or f'Игрок {user.id}').replace('<','').replace('>','')
                    lines.append(f'{idx}. {role_names.get(mem.role,"👤 Участник")} · <b>{html.escape(display)}</b> · ⭐ {user.rating or 0}')
                lines.append('')
                lines.extend(['','🛠 <b>УПРАВЛЕНИЕ СОСТАВОМ</b>','<code>/clan role ID admin</code> — назначить администратора','<code>/clan role ID member</code> — снять роль администратора','<code>/clan kick ID</code> — исключить участника'])
                await c.message.answer('\n'.join(lines),parse_mode='HTML')
            elif action=='top':
                clans=(await s.execute(
                    select(Clan,func.coalesce(func.sum(User.rating),0).label('members_rating'))
                    .outerjoin(ClanMember,ClanMember.clan_id==Clan.id)
                    .outerjoin(User,User.id==ClanMember.user_id)
                    .group_by(Clan.id)
                    .order_by(desc(Clan.points),desc(func.coalesce(func.sum(User.rating),0)),Clan.created_at,Clan.id)
                    .limit(15)
                )).all()
                lines=['🏆 <b>РЕЙТИНГ КЛАНОВ</b>','<i>Очки рейтинговых матчей, затем сумма рейтинга всех участников.</i>','━━━━━━━━━━━━━━']
                for idx,(cl,members_rating) in enumerate(clans,1):
                    count=await s.scalar(select(func.count(ClanMember.id)).where(ClanMember.clan_id==cl.id))
                    lines.append(f'{idx}. 🛡 <b>{html.escape(cl.name)}</b>\n   ⚔️ {cl.points or 0} очков · ⭐ {members_rating or 0} · 👥 {count}/25')
                if not clans: lines.append('Пока нет созданных кланов.')
                await c.message.answer('\n'.join(lines),parse_mode='HTML')
            elif action=='battle':
                if not member: await c.answer('Сначала вступите в клан.',show_alert=True); return
                await c.message.answer(await weekly_clan_battle_text(s),parse_mode='HTML',reply_markup=clan_battle_keyboard())
            elif action=='invite':
                if not member: await c.answer('Сначала вступите в клан.',show_alert=True); return
                if member.role not in ('owner','admin'): await c.answer('Приглашать могут владелец и администратор клана.',show_alert=True); return
                clan_invite_steps.add(c.from_user.id)
                await c.message.answer('📨 <b>ПРИГЛАШЕНИЕ В КЛАН</b>\nОтправьте числовой Telegram ID игрока.\nДля отмены — /cancelclan.',parse_mode='HTML')
        await c.answer()

    @dp.callback_query(F.data.startswith('clanjoin:'))
    async def clan_join_button(c:CallbackQuery):
        cid=int(c.data.split(':',1)[1])
        async with Session() as s:
            try:
                await active_user(s,c.from_user); cl=await join_clan(s,c.from_user.id,cid)
                await c.message.answer(f'🎉 <b>ДОБРО ПОЖАЛОВАТЬ В КЛАН!</b>\n🛡 {html.escape(cl.name)}',parse_mode='HTML',reply_markup=clan_keyboard(True))
            except ValueError as e: await c.answer(str(e),show_alert=True); return
        await c.answer()

    @dp.callback_query(F.data.startswith('claninvite:'))
    async def clan_invite_button(c:CallbackQuery):
        target=int(c.data.split(':',1)[1])
        async with Session() as s:
            try:
                await active_user(s,c.from_user); inv=await create_clan_invite(s,c.from_user.id,target)
                kb=InlineKeyboardBuilder(); kb.button(text='✅ Принять',callback_data=f'clanyes:{inv.id}'); kb.button(text='❌ Отклонить',callback_data=f'clanno:{inv.id}'); kb.adjust(2)
                await c.bot.send_message(target,'🛡 <b>ПРИГЛАШЕНИЕ В КЛАН</b>\nПримите или отклоните приглашение:',parse_mode='HTML',reply_markup=kb.as_markup())
                await c.message.answer('✅ Приглашение отправлено!')
            except Exception as e: await c.answer(str(e),show_alert=True); return
        await c.answer()

    @dp.message(Command('cancelclan'))
    async def clan_cancel(m:Message):
        clan_steps.pop(m.from_user.id,None)
        clan_invite_steps.discard(m.from_user.id)
        await m.answer('↩️ Действие с кланом отменено.')

    @dp.message(lambda m: m.from_user.id in clan_invite_steps and not (m.text or '').startswith('/'))
    async def clan_invite_input(m:Message):
        raw=(m.text or '').strip()
        try:
            target=int(raw)
            if target<=0: raise ValueError
        except ValueError:
            await m.answer('⚠️ Введите корректный числовой Telegram ID.\nДля отмены — /cancelclan.')
            return
        async with Session() as s:
            try:
                inv=await create_clan_invite(s,m.from_user.id,target)
                kb=InlineKeyboardBuilder()
                kb.button(text='✅ Принять',callback_data=f'clanyes:{inv.id}')
                kb.button(text='❌ Отклонить',callback_data=f'clanno:{inv.id}')
                kb.adjust(2)
                try:
                    await m.bot.send_message(target,'🛡 <b>ПРИГЛАШЕНИЕ В КЛАН</b>\nПримите или отклоните приглашение:',parse_mode='HTML',reply_markup=kb.as_markup())
                except Exception:
                    inv.status='delivery_failed'
                    await s.commit()
                    await m.answer('Не удалось доставить приглашение. Игрок должен хотя бы один раз запустить бота (/start).')
                    clan_invite_steps.discard(m.from_user.id)
                    return
                clan_invite_steps.discard(m.from_user.id)
                await m.answer(f'📨 Приглашение отправлено игроку <code>{target}</code>.',parse_mode='HTML')
            except ValueError as e:
                await m.answer(str(e))

    @dp.message(lambda m: m.from_user.id in clan_steps and not (m.text or '').startswith('/'))
    async def clan_create_input(m:Message):
        name=(m.text or '').strip()
        if not name or len(name)<3 or len(name)>30: await m.answer('⚠️ Название клана должно содержать от 3 до 30 символов.'); return
        async with Session() as s:
            try:
                cl=await create_clan(s,m.from_user.id,name)
                clan_steps.pop(m.from_user.id,None)
                await m.answer(f'🎉 <b>КЛАН СОЗДАН!</b>\n🛡 <b>{html.escape(cl.name)}</b>\nТеперь вы его владелец.',parse_mode='HTML',reply_markup=clan_keyboard(True))
            except ValueError as e: await m.answer(str(e))

    @dp.callback_query(F.data.startswith(('clanyes:','clanno:')))
    async def clan_invite_response(c:CallbackQuery):
        accept=c.data.startswith('clanyes:'); iid=int(c.data.split(':')[1])
        async with Session() as s:
            try:
                await active_user(s,c.from_user)
                inv=await resolve_clan_invite(s,iid,c.from_user.id,accept)
                clan_obj=await s.get(Clan,inv.clan_id)
                await c.message.answer((f'🎉 <b>Вы вступили в клан «{html.escape(clan_obj.name)}»!</b>' if accept else '✉️ Приглашение отклонено.'),parse_mode='HTML',reply_markup=clan_keyboard(True) if accept else None)
                try: await c.bot.send_message(inv.inviter_id,f'📣 <b>ОТВЕТ НА ПРИГЛАШЕНИЕ</b>\nИгрок <b>{html.escape(c.from_user.full_name)}</b> '+('вступил в ваш клан. 🎉' if accept else 'отклонил приглашение.'),parse_mode='HTML')
                except Exception: pass
            except ValueError as e: await c.answer(str(e),show_alert=True); return
        await c.answer()

    @dp.message(Command('clanbattle'))
    async def clanbattle(m):
        async with Session() as s:
            try:
                u=await active_user(s,m.from_user)
                member=await s.scalar(select(ClanMember).where(ClanMember.user_id==u.id))
                if not member: await m.answer('🛡 Сначала вступите в клан, чтобы открыть недельную битву.'); return
                await m.answer(await weekly_clan_battle_text(s),parse_mode='HTML',reply_markup=clan_battle_keyboard())
            except ValueError as e: await m.answer(str(e))

    @dp.message(Command('bp'))
    @dp.message(F.text=='🎟 Battle Pass')
    async def battlepass(m):
        parts=m.text.split()
        async with Session() as s:
            try: u=await active_user(s,m.from_user)
            except ValueError as e: await m.answer(str(e)); return
            u=await s.scalar(select(User).where(User.id==u.id).with_for_update())
            bp=await s.scalar(select(BattlePassProgress).where(BattlePassProgress.user_id==u.id,BattlePassProgress.season==season_key()).with_for_update())
            if not bp:
                bp=BattlePassProgress(user_id=u.id,season=season_key(),xp_curve=True); s.add(bp); await s.commit()
            ensure_bp_xp_curve(bp)
            if len(parts)>1 and parts[1].lower()=='premium':
                if bp.premium: await m.answer('Premium уже активирован.'); return
                if u.gems<BATTLEPASS_PREMIUM_PRICE: await m.answer(f'Нужно {BATTLEPASS_PREMIUM_PRICE} 💎 для Premium-линии.'); return
                u.gems-=BATTLEPASS_PREMIUM_PRICE; bp.premium=True; await s.commit(); await m.answer(f'✅ Premium-линия активирована за {BATTLEPASS_PREMIUM_PRICE} 💎.'); return
            if len(parts)>2 and parts[1].lower() in ('claim','premium_claim'):
                try:
                    reward=await claim_bp_reward(s,u.id,int(parts[2]),parts[1].lower()=='premium_claim')
                    await m.answer(f'🎁 Получена награда: {reward}.')
                except ValueError as e: await m.answer(str(e))
                return
            level=bp_level_from_xp(bp.xp)
            page=1
            if len(parts)>2 and parts[1].lower()=='page':
                try: page=max(1,min(10,int(parts[2])))
                except ValueError: page=1
            start_level=(page-1)*10+1; end_level=min(page*10,100)
            kb=InlineKeyboardBuilder()
            claimed_free=set(bp.claimed_free or []); claimed_premium=set(bp.claimed_premium or [])
            level_xp=bp.xp-bp_xp_required(level)
            next_cost=0 if level>=100 else bp_xp_required(level+1)-bp_xp_required(level)
            remaining=max(0,next_cost-level_xp)
            lines=[f'🎟 BATTLE PASS · сезон {bp.season}',f'Уровень: {level}/100 · XP: {bp.xp} · до следующего уровня: {remaining} XP',f'Страница {page}/10 · уровни {start_level}–{end_level}','']
            for tier in range(start_level,end_level+1):
                free_reward='🏒 Семён Кошелев · 95 OVR' if tier==100 else ('📦 Пак «Обычный»' if tier%10==0 else f'{500+tier*100:,} 🪙'.replace(',',' '))
                premium_reward='🏒 Семён Кошелев · 99 OVR' if tier==100 else ('🎴 Бонусная карточка' if tier%10==0 else ('📦 Пак «Премиум»' if tier%5==0 else f'{5+tier//5} 💎'))
                free_state='✅ получено' if tier in claimed_free else ('🟢 доступно' if tier<=level else '🔒 закрыто')
                premium_state='✅ получено' if tier in claimed_premium else ('🟢 доступно' if tier<=level and bp.premium else '🔒 закрыто')
                tier_xp=bp_xp_required(tier)-bp_xp_required(tier-1)
                lines.append(f'Ур. {tier} · нужно {tier_xp} XP: Free — {free_reward} ({free_state}); Premium — {premium_reward} ({premium_state})')
                if tier<=level and tier not in claimed_free: kb.button(text=f'🎁 Free · ур. {tier}',callback_data=f'bp:one:free:{tier}')
                if tier<=level and bp.premium and tier not in claimed_premium: kb.button(text=f'💎 Premium · ур. {tier}',callback_data=f'bp:one:premium:{tier}')
            if page>1: kb.button(text='⬅️ Страница '+str(page-1),callback_data=f'bp:page:{page-1}')
            if page<10: kb.button(text='➡️ Страница '+str(page+1),callback_data=f'bp:page:{page+1}')
            kb.button(text='📋 Задания',callback_data='bp:quests')
            if not bp.premium: kb.button(text=f'💎 Активировать Premium · {BATTLEPASS_PREMIUM_PRICE}',callback_data='bp:premium')
            free_ready_count=sum(1 for tier in range(start_level,min(end_level,level)+1) if tier not in claimed_free)
            premium_ready_count=sum(1 for tier in range(start_level,min(end_level,level)+1) if tier not in claimed_premium)
            if free_ready_count>1: kb.button(text='🎁 Забрать Free за эту страницу',callback_data=f'bp:claim:free:{page}')
            if bp.premium and premium_ready_count>1: kb.button(text='💎 Забрать Premium за эту страницу',callback_data=f'bp:claim:premium:{page}')
            kb.button(text='⬅️ Главное меню',callback_data='player:home'); kb.adjust(1)
            await m.answer('\n'.join(lines)+'\n\nЗа победу начисляется 200 XP, за поражение — 50 XP. XP для каждого уровня указано рядом с его номером. За задания начисляется от 200 до 1 500 XP.',reply_markup=kb.as_markup())

    @dp.callback_query(F.data.startswith('bp:'))
    async def battlepass_button(c:CallbackQuery):
        _,action,*rest=c.data.split(':')
        async with Session() as s:
            try:
                u=await active_user(s,c.from_user)
                if action=='quests':
                    from types import SimpleNamespace
                    async def edit_quests(text, **kwargs):
                        try: return await c.message.edit_text(text, **kwargs)
                        except Exception: return await c.message.answer(text, **kwargs)
                    await quest(SimpleNamespace(from_user=c.from_user,text='/quest',answer=edit_quests))
                elif action=='page':
                    from types import SimpleNamespace
                    async def edit_page(text, **kwargs):
                        try: return await c.message.edit_text(text, **kwargs)
                        except Exception: return await c.message.answer(text, **kwargs)
                    await battlepass(SimpleNamespace(from_user=c.from_user,text=f'/bp page {rest[0]}',answer=edit_page))
                elif action=='one':
                    premium=rest[0]=='premium'; tier=int(rest[1])
                    reward=await claim_bp_reward(s,u.id,tier,premium)
                    await c.message.answer(f'🎁 Награда уровня {tier}: {reward}.')
                elif action=='premium':
                    u=await s.scalar(select(User).where(User.id==u.id).with_for_update())
                    bp=await s.scalar(select(BattlePassProgress).where(BattlePassProgress.user_id==u.id,BattlePassProgress.season==season_key()).with_for_update())
                    if not bp: bp=BattlePassProgress(user_id=u.id,season=season_key(),xp_curve=True); s.add(bp)
                    ensure_bp_xp_curve(bp)
                    if bp.premium: await c.answer('Premium уже активирован.',show_alert=True); return
                    if u.gems<BATTLEPASS_PREMIUM_PRICE: await c.answer(f'Нужно {BATTLEPASS_PREMIUM_PRICE} 💎.',show_alert=True); return
                    u.gems-=BATTLEPASS_PREMIUM_PRICE; bp.premium=True; await s.commit()
                    await c.message.answer('✅ Premium-линия активирована.')
                elif action=='claim':
                    premium=rest[0]=='premium'
                    page=max(1,min(10,int(rest[1]))) if len(rest)>1 else 1
                    bp=await s.scalar(select(BattlePassProgress).where(BattlePassProgress.user_id==u.id,BattlePassProgress.season==season_key()).with_for_update())
                    if bp: ensure_bp_xp_curve(bp)
                    current=bp_level_from_xp(bp.xp) if bp else 0
                    claimed=set(bp.claimed_premium if premium and bp else (bp.claimed_free if bp else []))
                    count=0; rewards=[]
                    for tier in range((page-1)*10+1,min(page*10,current)+1):
                        if tier in claimed: continue
                        try:
                            reward=await claim_bp_reward(s,u.id,tier,premium)
                            rewards.append(f'{tier}: {reward}'); count+=1
                        except ValueError: continue
                    await c.message.answer('🎁 Получено наград: '+str(count)+('.\n'+'\n'.join(rewards[:10]) if rewards else '. На этой странице новых наград нет.'))
            except ValueError as e: await c.answer(str(e),show_alert=True); return
        await c.answer()

    @dp.message(Command('quest'))
    @dp.message(F.text=='📋 Задания')
    async def quest(m):
        parts=(m.text or '').split()
        async with Session() as s:
            try: await active_user(s,m.from_user)
            except ValueError as e: await m.answer(str(e)); return
            if len(parts)==3 and parts[1]=='claim':
                try:
                    coins,gems,xp=await claim_quest(s,m.from_user.id,parts[2]); await m.answer(f'✅ Награда: {coins} 🪙 · {gems} 💎 · {xp} XP Battle Pass.')
                except ValueError as e: await m.answer(str(e))
                return
            today=now().date().isoformat(); week=f'{now().date().isocalendar().year}-W{now().date().isocalendar().week}'; month=now().strftime('%Y-%m'); season=season_key()
            groups=[
                ('📅 ЕЖЕДНЕВНЫЕ',[( 'play3',today,5,'Сыграть 5 матчей'),('win1',today,3,'Выиграть 3 матча'),('score5goals',today,10,'Забить 10 голов')]),
                ('🗓 ЕЖЕНЕДЕЛЬНЫЕ',[( 'play20',week,35,'Сыграть 35 матчей'),('win10',week,20,'Выиграть 20 матчей')]),
                ('🗓 ЕЖЕМЕСЯЧНЫЕ',[( 'play60month',month,100,'Сыграть 100 матчей за месяц'),('win20month',month,40,'Выиграть 40 матчей за месяц')]),
                ('🏆 СЕЗОННЫЕ',[( 'play200',season,200,'Сыграть 200 матчей'),('win100',season,100,'Одержать 100 побед'),('reach_khl_v2',season,1,'Достичь КХЛ'),('open100packs',season,100,'Открыть 100 паков')])
            ]
            rewards={'play3':(2000,3,200),'win1':(3000,5,250),'score5goals':(4000,6,300),'play20':(10000,12,400),'win10':(15000,18,500),'play60month':(30000,30,700),'win20month':(40000,40,800),'play200':(75000,60,1200),'win100':(100000,80,1500),'reach_khl_v2':(25000,25,600),'open100packs':(50000,50,1000)}
            lines=['📋 ЗАДАНИЯ']
            kb=InlineKeyboardBuilder()
            for heading,items in groups:
                lines.extend(['', '━━━━━━━━━━━━', heading])
                for key,period,need,title in items:
                    q=await s.scalar(select(QuestProgress).where(QuestProgress.user_id==m.from_user.id,QuestProgress.quest_key==key,QuestProgress.period_key==period))
                    value=q.progress if q else 0
                    completed=value>=need
                    status='✅ Награда получена' if q and q.claimed else ('☑️ Выполнено — заберите награду' if completed else '🔄 В процессе')
                    coins,gems,xp=rewards[key]
                    lines.append(f'{"✅" if q and q.claimed else "☑️" if completed else "▫️"} {title}: {value}/{need}\n   🎁 {coins:,} 🪙 + {gems} 💎 + {xp:,} XP · {status}'.replace(',',' '))
                    if completed and not (q and q.claimed): kb.button(text=f'🎁 Забрать · {title}',callback_data=f'questclaim:{key}')
            kb.button(text='🎟 К Battle Pass',callback_data='player:battlepass'); kb.adjust(1)
            await m.answer('\n'.join(lines),reply_markup=kb.as_markup())

    @dp.callback_query(F.data.startswith('questclaim:'))
    async def quest_claim_button(c:CallbackQuery):
        key=c.data.split(':',1)[1]
        async with Session() as s:
            try:
                await active_user(s,c.from_user); coins,gems,xp=await claim_quest(s,c.from_user.id,key)
                await c.message.answer(f'✅ Награда: {coins} 🪙 · {gems} 💎 · {xp} XP Battle Pass.')
            except ValueError as e: await c.answer(str(e),show_alert=True); return
        await c.answer()

    PROFILE_FRAMES = {
        'classic': {'name':'Классическая','top':'╭──────────────╮','bottom':'╰──────────────╯','description':'Стандартное оформление профиля.'},
        'veteran': {'name':'Железный ветеран','top':'╔══════════════╗','bottom':'╚══════════════╝','description':'Открывается за 1 000 сыгранных матчей.'},
        'champion': {'name':'Корона чемпиона','top':'♛━━━━━━━━━━━━♛','bottom':'♛━━━━━━━━━━━━♛','description':'Открывается за 500 побед.'},
        'sniper': {'name':'Снайперская точность','top':'🎯━━━━━━━━━━━━🎯','bottom':'🎯━━━━━━━━━━━━🎯','description':'Открывается за 1 500 заброшенных шайб.'},
        'collector': {'name':'Мастер коллекции','top':'💎━━━━━━━━━━━━💎','bottom':'💎━━━━━━━━━━━━💎','description':'Открывается за 500 карточек в коллекции.'},
        'chemistry': {'name':'Химия победы','top':'🤝━━━━━━━━━━━━🤝','bottom':'🤝━━━━━━━━━━━━🤝','description':'Открывается за 50 побед с сыгранностью от 32/40.'},
        'winter_champion': {'name':'Зимнее чудо','top':'❄️════════════❄️','bottom':'❄️════════════❄️','description':'Эксклюзивная рамка за полное прохождение адвент-календаря.'},
    }
    ACHIEVEMENT_FRAME_REWARDS = {
        'frame_veteran':'veteran',
        'frame_champion':'champion',
        'frame_sniper':'sniper',
        'frame_collector':'collector',
        'frame_chemistry':'chemistry',
    }

    ACHIEVEMENTS = [
        ('first_match','🏒 Закалённый боец','Сыграть 20 матчей','games',20,5000,8,'matches'),
        ('games_10','🏒 Опытный хоккеист','Сыграть 100 матчей','games',100,18000,18,'matches'),
        ('games_50','🏒 Ветеран лиги','Сыграть 300 матчей','games',300,55000,40,'matches'),
        ('games_100','🏒 Легенда арены','Сыграть 750 матчей','games',750,120000,90,'matches'),
        ('goals_1','🥅 Меткий снайпер','Забить 20 голов','goals',20,5000,8,'goals'),
        ('goals_10','🥅 Главный бомбардир','Забить 100 голов','goals',100,18000,18,'goals'),
        ('goals_50','🔥 Машина голов','Забить 300 голов','goals',300,55000,40,'goals'),
        ('goals_100','🚀 Легенда атаки','Забить 750 голов','goals',750,120000,90,'goals'),
        ('first_win','🥇 Боец за победу','Одержать 15 побед','wins',15,7000,10,'wins'),
        ('wins_10','🥇 Победитель лиги','Одержать 75 побед','wins',75,30000,28,'wins'),
        ('wins_50','🏆 Абсолютный чемпион','Одержать 250 побед','wins',250,100000,75,'wins'),
        ('cards_10','🃏 Серьёзная коллекция','Собрать 50 карточек','cards',50,12000,12,'cards'),
        ('cards_30','🃏 Энциклопедия хоккея','Собрать 150 карточек','cards',150,40000,35,'cards'),
        ('cards_60','💎 Коллекционер мирового уровня','Собрать 350 карточек','cards',350,100000,75,'cards'),
        ('rating_1000','⭐ Звезда высшей лиги','Достичь рейтинга 2500','rating',2500,25000,22,'rating'),
        ('rating_3000','👑 Икона хоккея','Достичь рейтинга 6000','rating',6000,100000,75,'rating'),
        ('chemistry_10','🤝 Командная связь','Достичь сыгранности 10','chemistry',10,12000,10,'chemistry'),
        ('chemistry_20','🏒 Сыгранный коллектив','Достичь сыгранности 20','chemistry',20,30000,25,'chemistry'),
        ('chemistry_40','🔥 Идеальное взаимопонимание','Достичь сыгранности 40','chemistry',40,75000,60,'chemistry'),
        ('chem_matches_16','🤝 Командная практика','Сыграть 10 матчей с сыгранностью от 16/40','chem_matches_16',10,12000,10,'chemistry'),
        ('chem_matches_24','🏒 Слаженная команда','Сыграть 25 матчей с сыгранностью от 24/40','chem_matches_24',25,30000,25,'chemistry'),
        ('chem_matches_32','🔥 На одной волне','Сыграть 50 матчей с сыгранностью от 32/40','chem_matches_32',50,65000,50,'chemistry'),
        ('chem_wins_16','🥅 Победа сообща','Одержать 5 побед с сыгранностью от 16/40','chem_wins_16',5,15000,12,'chemistry'),
        ('chem_wins_24','🏆 Сила сыгранности','Одержать 15 побед с сыгранностью от 24/40','chem_wins_24',15,40000,35,'chemistry'),
        ('chem_wins_32','👑 Непобедимая связка','Одержать 30 побед с сыгранностью от 32/40','chem_wins_32',30,80000,70,'chemistry'),
        ('frame_veteran','🛡️ Железный ветеран','Сыграть 1 000 завершённых матчей','games',1000,15000,12,'frames'),
        ('frame_champion','👑 Корона чемпиона','Одержать 500 побед','wins',500,18000,15,'frames'),
        ('frame_sniper','🎯 Снайперская точность','Забить 1 500 голов','goals',1500,18000,15,'frames'),
        ('frame_collector','💎 Мастер коллекции','Собрать 500 карточек','cards',500,20000,18,'frames'),
        ('frame_chemistry','🤝 Химия победы','Одержать 50 побед с сыгранностью от 32/40','chem_wins_32',50,20000,18,'frames'),
        ('ot_win_1','⏱️ Король овертайма','Выиграть 10 матчей в овертайме','overtime_wins',10,12000,10,'overtime'),
        ('ot_win_2','🔥 Властелин дополнительного времени','Выиграть 50 матчей в овертайме','overtime_wins',50,35000,30,'overtime'),
        ('ot_win_3','⚡ Гроза овертаймов','Выиграть 75 матчей в овертайме','overtime_wins',75,60000,50,'overtime'),
        ('ot_win_4','👑 Абсолютный мастер овертайма','Выиграть 150 матчей в овертайме','overtime_wins',150,110000,90,'overtime'),
        ('shootout_1','🥅 Мастер буллитов','Выиграть 10 матчей по буллитам','shootout_wins',10,15000,12,'shootouts'),
        ('shootout_2','👑 Легенда буллитов','Выиграть 40 матчей по буллитам','shootout_wins',40,45000,35,'shootouts'),
        ('shootout_3','🎯 Безупречный буллитчик','Выиграть 80 матчей по буллитам','shootout_wins',80,75000,60,'shootouts'),
        ('shootout_4','💎 Король серии буллитов','Выиграть 120 матчей по буллитам','shootout_wins',120,110000,90,'shootouts'),
        ('chem_master_matches_1','🤝 Стальная сыгранность','Сыграть 100 матчей с сыгранностью от 32/40','chem_matches_32',100,70000,55,'chemistry_mastery'),
        ('chem_master_matches_2','🔥 Команда-монолит','Сыграть 200 матчей с сыгранностью от 32/40','chem_matches_32',200,130000,100,'chemistry_mastery'),
        ('chem_master_wins_1','🏆 Победная химия','Одержать 75 побед с сыгранностью от 32/40','chem_wins_32',75,90000,70,'chemistry_mastery'),
        ('chem_master_wins_2','👑 Легендарная связка','Одержать 100 побед с сыгранностью от 32/40','chem_wins_32',100,150000,120,'chemistry_mastery'),
        ('record_games','🏟️ Неутомимый марафонец','Сыграть 1 500 матчей','games',1500,180000,120,'records'),
        ('record_wins','🏆 Величайший победитель','Одержать 1 000 побед','wins',1000,200000,150,'records'),
        ('record_goals','🚀 Космический снайпер','Забить 2 500 голов','goals',2500,180000,120,'records'),
        ('record_cards','💎 Мега-коллекционер','Собрать 750 карточек','cards',750,160000,100,'records'),
    ]
    ACHIEVEMENT_GROUPS = {
        'matches':('🏒 Матчи','Количество сыгранных матчей'),
        'goals':('🥅 Голы','Заброшенные шайбы во всех завершённых матчах'),
        'wins':('🏆 Победы','Количество одержанных побед'),
        'cards':('🃏 Карточки','Размер вашей коллекции'),
        'rating':('⭐ Рейтинг','Ваш текущий рейтинг сезона'),
        'chemistry':('🤝 Сыгранность','Максимальная сыгранность, достигнутая вашим составом'),
        'frames':('🖼️ Рамки профиля','Особые косметические рамки, открываемые за сложные достижения'),
        'overtime':('⏱️ Короли овертайма','Победы в дополнительное время'),
        'shootouts':('🎯 Мастера буллитов','Победы в сериях послематчевых бросков'),
        'chemistry_mastery':('🤝 Легендарная сыгранность','Долгий путь к идеальной командной химии'),
        'records':('🏅 Великие рекорды','Самые высокие достижения в карьере хоккеиста'),
    }

    async def achievement_stats(session, user):
        owned_count=await session.scalar(select(func.count(OwnedCard.id)).where(OwnedCard.user_id==user.id)) or 0
        matches=(await session.scalars(select(Match).where(Match.status=='completed',or_(Match.home_user_id==user.id,Match.away_user_id==user.id)))).all()
        goals=sum((len(match.home_goals or []) if match.home_user_id==user.id else 0)+(len(match.away_goals or []) if match.away_user_id==user.id else 0) for match in matches)
        chemistry_progress=await session.get(ChemistryProgress,user.id)
        match_counts=chemistry_progress.match_counts or {} if chemistry_progress else {}
        win_counts=chemistry_progress.win_counts or {} if chemistry_progress else {}
        stats={'games':int(user.games or 0),'wins':int(user.wins or 0),'rating':int(user.rating or 0),'cards':int(owned_count),'goals':goals,'chemistry':int(chemistry_progress.best_score or 0) if chemistry_progress else 0}
        for threshold in (16,24,32):
            stats[f'chem_matches_{threshold}']=int(match_counts.get(str(threshold),0) or 0)
            stats[f'chem_wins_{threshold}']=int(win_counts.get(str(threshold),0) or 0)
        stats['overtime_wins']=sum(1 for match in matches if match.overtime and ((match.home_user_id==user.id and match.home_score>match.away_score) or (match.away_user_id==user.id and match.away_score>match.home_score)))
        stats['shootout_wins']=sum(1 for match in matches if match.shootout and ((match.home_user_id==user.id and match.home_score>match.away_score) or (match.away_user_id==user.id and match.away_score>match.home_score)))
        return stats

    async def achievement_global_counts(session):
        counts={}
        goal_totals={}
        matches=(await session.scalars(select(Match).where(Match.status=='completed'))).all()
        for match in matches:
            if match.home_user_id: goal_totals[match.home_user_id]=goal_totals.get(match.home_user_id,0)+len(match.home_goals or [])
            if match.away_user_id: goal_totals[match.away_user_id]=goal_totals.get(match.away_user_id,0)+len(match.away_goals or [])
        active_ids=set((await session.scalars(select(User.id).where(User.is_banned.is_(False)))).all())
        for key,title,description,stat,goal,coins,gems,group in ACHIEVEMENTS:
            if stat in ('games','wins','rating'):
                column={'games':User.games,'wins':User.wins,'rating':User.rating}[stat]
                counts[key]=int(await session.scalar(select(func.count(User.id)).where(User.is_banned.is_(False),column>=goal)) or 0)
            elif stat=='cards':
                card_counts=select(OwnedCard.user_id.label('uid'),func.count(OwnedCard.id).label('total')).group_by(OwnedCard.user_id).subquery()
                counts[key]=int(await session.scalar(select(func.count(card_counts.c.uid)).join(User,User.id==card_counts.c.uid).where(User.is_banned.is_(False),card_counts.c.total>=goal)) or 0)
            elif stat=='chemistry':
                counts[key]=int(await session.scalar(select(func.count(ChemistryProgress.user_id)).join(User,User.id==ChemistryProgress.user_id).where(User.is_banned.is_(False),ChemistryProgress.best_score>=goal)) or 0)
            elif stat in ('overtime_wins','shootout_wins'):
                flag=Match.overtime if stat=='overtime_wins' else Match.shootout
                rows=(await session.scalars(select(Match).where(Match.status=='completed',flag.is_(True)))).all()
                totals={}
                for match in rows:
                    winner=match.home_user_id if match.home_score>match.away_score else match.away_user_id if match.away_score>match.home_score else 0
                    if winner: totals[winner]=totals.get(winner,0)+1
                counts[key]=sum(1 for uid,total in totals.items() if total>=goal and uid in active_ids)
            elif stat.startswith('chem_matches_') or stat.startswith('chem_wins_'):
                field='match_counts' if stat.startswith('chem_matches_') else 'win_counts'
                threshold=stat.rsplit('_',1)[-1]
                rows=(await session.scalars(select(ChemistryProgress).join(User,User.id==ChemistryProgress.user_id).where(User.is_banned.is_(False)))).all()
                counts[key]=sum(1 for row in rows if int((getattr(row,field) or {}).get(threshold,0) or 0)>=goal)
            else:
                counts[key]=sum(1 for uid,total in goal_totals.items() if uid in active_ids and total>=goal)
        return counts

    async def achievements(m):
        async with Session() as s:
            try: u=await active_user(s,m.from_user)
            except ValueError as e: await m.answer(str(e)); return
            stats=await achievement_stats(s,u)
            claimed_rows=(await s.scalars(select(QuestProgress).where(QuestProgress.user_id==u.id,QuestProgress.period_key=='all',QuestProgress.quest_key.like('achievement_%'),QuestProgress.claimed.is_(True)))).all()
            claimed_keys={row.quest_key.removeprefix('achievement_') for row in claimed_rows}
            ready_count=sum(1 for item in ACHIEVEMENTS if stats[item[3]]>=item[4] and item[0] not in claimed_keys)
            total_achievements=len(ACHIEVEMENTS)
            lines=[
                '🏆 <b>Меню достижений:</b>',
                'Достижения — это цели и задачи игры,',
                'выполнив которые, можно получать',
                'различные бонусы!',
                '',
                f'✅ Получено достижений: <b>{len(claimed_keys)} / {total_achievements}</b>',
                '',
                'Выбери, какие достижения ты',
                'хочешь посмотреть:'
            ]
            kb=InlineKeyboardBuilder()
            # Keep the bulk-claim action in its own first row above all categories.
            if ready_count: kb.button(text=f'🎁 Забрать все награды ({ready_count})',callback_data='achievementclaim:all')
            for group,(title,description) in ACHIEVEMENT_GROUPS.items():
                kb.button(text=title,callback_data=f'achievementnav:cat:{group}')
            kb.adjust(1,2)
            await m.answer('\n'.join(lines),parse_mode='HTML',reply_markup=kb.as_markup())

    @dp.callback_query(F.data.startswith('achievementnav:'))
    async def achievement_navigation(c:CallbackQuery):
        parts=c.data.split(':')
        if len(parts)<2 or len(parts)>3:
            await c.answer('Некорректный запрос.',show_alert=True); return
        mode=parts[1]
        value=parts[2] if len(parts)==3 else ''
        async with Session() as s:
            try: u=await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            stats=await achievement_stats(s,u)
            if mode=='categories':
                claimed_rows=(await s.scalars(select(QuestProgress).where(QuestProgress.user_id==u.id,QuestProgress.period_key=='all',QuestProgress.quest_key.like('achievement_%'),QuestProgress.claimed.is_(True)))).all()
                claimed_keys={row.quest_key.removeprefix('achievement_') for row in claimed_rows}
                ready_count=sum(1 for item in ACHIEVEMENTS if stats[item[3]]>=item[4] and item[0] not in claimed_keys)
                total_achievements=len(ACHIEVEMENTS)
                lines=[
                    '🏆 <b>Меню достижений:</b>',
                    'Достижения — это цели и задачи игры,',
                    'выполнив которые, можно получать',
                    'различные бонусы!',
                    '',
                    f'✅ Получено достижений: <b>{len(claimed_keys)} / {total_achievements}</b>',
                    '',
                    'Выбери, какие достижения ты',
                    'хочешь посмотреть:'
                ]
                kb=InlineKeyboardBuilder()
                for group,(title,description) in ACHIEVEMENT_GROUPS.items():
                    kb.button(text=title,callback_data=f'achievementnav:cat:{group}')
                if ready_count: kb.button(text=f'🎁 Забрать награды всех квестов ({ready_count})',callback_data='achievementclaim:all')
                kb.adjust(2)
                await c.message.edit_text('\n'.join(lines),parse_mode='HTML',reply_markup=kb.as_markup())
                await c.answer()
                return
            if mode=='cat':
                if value not in ACHIEVEMENT_GROUPS:
                    await c.answer('Категория не найдена.',show_alert=True); return
                items=[a for a in ACHIEVEMENTS if a[7]==value]
                if not items:
                    await c.answer('В этой категории пока нет достижений.',show_alert=True); return
                # Open the first achievement immediately; players browse the rest with arrows.
                value=items[0][0]
                mode='page'
            if mode=='page':
                item=next((a for a in ACHIEVEMENTS if a[0]==value),None)
                if not item:
                    await c.answer('Достижение не найдено.',show_alert=True); return
                key,title,description,stat,goal,coins,gems,group=item
                items=[a for a in ACHIEVEMENTS if a[7]==group]
                index=next(i for i,a in enumerate(items) if a[0]==key)
                current=min(goal,stats[stat]); pct=min(100,int(current/goal*100))
                bar='🟩'*(pct//10)+'⬜'*(10-pct//10)
                global_counts=await achievement_global_counts(s)
                q=await s.scalar(select(QuestProgress).where(QuestProgress.user_id==u.id,QuestProgress.quest_key=='achievement_'+key,QuestProgress.period_key=='all'))
                # A reward flag alone must not make an incomplete achievement look completed.
                # Keep the claim recorded (to prevent duplicate payouts), but show it as received
                # only while the live progress still satisfies the goal.
                claimed=bool(q and q.claimed and current>=goal)
                group_title=ACHIEVEMENT_GROUPS[group][0]
                frame_reward=ACHIEVEMENT_FRAME_REWARDS.get(key)
                reward_line=f'🎁 Награда: <b>{coins:,}</b> 🪙 · <b>{gems}</b> 💎'.replace(',',' ')
                if frame_reward: reward_line+=f"\n🖼️ Рамка профиля: <b>{html.escape(PROFILE_FRAMES[frame_reward]['name'])}</b>"
                lines=[f'<b>{group_title} · {index+1}/{len(items)}</b>',f'<b>{title}</b>','━━━━━━━━━━━━━━',description,f'\n{bar}',f'<b>{pct}%</b> · {current}/{goal}',f'👥 Выполнили игроки: <b>{global_counts.get(key,0)}</b>',reward_line,('✅ Награда уже получена' if claimed else ('🎉 Цель выполнена! Заберите награду.' if current>=goal else '🔒 Продолжайте играть!'))]
                kb=InlineKeyboardBuilder()
                if current>=goal and not claimed: kb.button(text='🎁 Забрать награду',callback_data=f'achievementclaim:{key}')
                nav=[]
                if index>0: nav.append(InlineKeyboardButton(text='⬅️ Предыдущее',callback_data=f'achievementnav:page:{items[index-1][0]}'))
                if index<len(items)-1: nav.append(InlineKeyboardButton(text='Следующее ➡️',callback_data=f'achievementnav:page:{items[index+1][0]}'))
                if nav: kb.row(*nav)
                kb.button(text='📂 К категориям',callback_data='achievementnav:categories')
                kb.adjust(1)
                try:
                    await c.message.edit_text('\n'.join(lines),parse_mode='HTML',reply_markup=kb.as_markup())
                except Exception as edit_error:
                    print(f'Не удалось обновить страницу достижения: {edit_error}')
                    await c.answer('Не удалось обновить страницу. Попробуйте ещё раз.',show_alert=True)
                    return
            else:
                await c.answer('Неизвестный раздел.',show_alert=True); return
        await c.answer()

    @dp.callback_query(F.data.startswith('achievementclaim:'))
    async def achievement_claim(c:CallbackQuery):
        key=c.data.split(':',1)[1]
        if key=='all':
            async with Session() as s:
                try: await active_user(s,c.from_user)
                except ValueError as e: await c.answer(str(e),show_alert=True); return
                u=await s.scalar(select(User).where(User.id==c.from_user.id).with_for_update())
                if u is None: await c.answer('Игрок не найден.',show_alert=True); return
                stats=await achievement_stats(s,u)
                claimed_rows=(await s.scalars(select(QuestProgress).where(QuestProgress.user_id==u.id,QuestProgress.period_key=='all',QuestProgress.quest_key.like('achievement_%'),QuestProgress.claimed.is_(True)))).all()
                claimed_keys={row.quest_key.removeprefix('achievement_') for row in claimed_rows}
                earned=[]
                coins_total=gems_total=0
                unlocked=set()
                for quest in ACHIEVEMENTS:
                    qkey,qtitle,qdescription,qstat,qgoal,qcoins,qgems,qgroup=quest
                    if stats[qstat]<qgoal or qkey in claimed_keys: continue
                    q=await s.scalar(select(QuestProgress).where(QuestProgress.user_id==u.id,QuestProgress.quest_key=='achievement_'+qkey,QuestProgress.period_key=='all').with_for_update())
                    if q is not None and q.claimed: continue
                    if q is None:
                        s.add(QuestProgress(user_id=u.id,quest_key='achievement_'+qkey,period_key='all',progress=qgoal,claimed=True))
                    else:
                        q.progress=qgoal; q.claimed=True
                    coins_total+=qcoins; gems_total+=qgems
                    frame_id=ACHIEVEMENT_FRAME_REWARDS.get(qkey)
                    if frame_id: unlocked.add(frame_id)
                    earned.append((qtitle,qdescription,qcoins,qgems,frame_id))
                if not earned:
                    await c.answer('Нет новых выполненных достижений для получения награды.',show_alert=True); return
                u.coins=(u.coins or 0)+coins_total
                u.gems=(u.gems or 0)+gems_total
                if unlocked:
                    frames_setting=await s.get(AppSetting,f'profile_frames:{u.id}')
                    try: current_frames=set(json.loads(frames_setting.setting_value or '[]')) if frames_setting else {'classic'}
                    except (TypeError,ValueError): current_frames={'classic'}
                    current_frames.update(('classic',*unlocked))
                    encoded=json.dumps(sorted(current_frames),ensure_ascii=False)
                    if frames_setting is None: s.add(AppSetting(setting_key=f'profile_frames:{u.id}',setting_value=encoded))
                    else: frames_setting.setting_value=encoded
                await s.commit()
            await c.answer(f'Получено наград: {len(earned)}')
            details=[]
            for qtitle,qdescription,qcoins,qgems,frame_id in earned:
                line=f'🏅 <b>{html.escape(qtitle)}</b>\n🎁 Награда: +{qcoins:,} 🪙 · +{qgems} 💎'.replace(',',' ')
                if frame_id: line+=f"\n🖼️ Рамка: {html.escape(PROFILE_FRAMES[frame_id]['name'])}"
                details.append(line)
            details.append(f'\n💰 Всего начислено: <b>+{coins_total:,}</b> 🪙 · <b>+{gems_total}</b> 💎'.replace(',',' '))
            try: await c.message.answer('🎉 <b>НАГРАДЫ ЗА ДОСТИЖЕНИЯ ПОЛУЧЕНЫ!</b>\n\n'+'\n\n'.join(details),parse_mode='HTML')
            except Exception: pass
            return
        item=next((a for a in ACHIEVEMENTS if a[0]==key),None)
        if item is None:
            await c.answer('Достижение не найдено.',show_alert=True)
            return
        _,title,description,stat,goal,coins,gems,group=item
        async with Session() as s:
            try:
                await active_user(s,c.from_user)
            except ValueError as e:
                await c.answer(str(e),show_alert=True)
                return
            # Lock the player row to prevent concurrent duplicate claims.
            u=await s.scalar(select(User).where(User.id==c.from_user.id).with_for_update())
            if u is None:
                await c.answer('Игрок не найден.',show_alert=True)
                return
            current=(await achievement_stats(s,u))[stat]
            if current<goal:
                await c.answer(f'Цель ещё не выполнена: {min(current,goal)}/{goal}.',show_alert=True)
                return
            q=await s.scalar(select(QuestProgress).where(
                QuestProgress.user_id==u.id,
                QuestProgress.quest_key=='achievement_'+key,
                QuestProgress.period_key=='all'
            ).with_for_update())
            if q is not None and q.claimed:
                await c.answer('Эта награда уже была получена.',show_alert=True)
                return
            if q is None:
                q=QuestProgress(user_id=u.id,quest_key='achievement_'+key,period_key='all',progress=goal,claimed=True)
                s.add(q)
            else:
                q.progress=goal
                q.claimed=True
            u.coins=(u.coins or 0)+coins
            u.gems=(u.gems or 0)+gems
            frame_id=ACHIEVEMENT_FRAME_REWARDS.get(key)
            if frame_id:
                frames_setting=await s.get(AppSetting,f'profile_frames:{u.id}')
                try: unlocked=set(json.loads(frames_setting.setting_value or '[]')) if frames_setting else {'classic'}
                except (TypeError,ValueError): unlocked={'classic'}
                unlocked.update(('classic',frame_id))
                encoded=json.dumps(sorted(unlocked),ensure_ascii=False)
                if frames_setting is None:
                    s.add(AppSetting(setting_key=f'profile_frames:{u.id}',setting_value=encoded))
                else:
                    frames_setting.setting_value=encoded
            await s.commit()
        await c.answer('Награда успешно получена!')
        try:
            await c.message.answer(
                (f'🏅 <b>{html.escape(title)}</b>\n\n🎉 Награда зачислена: <b>+{coins:,}</b> 🪙 и <b>+{gems}</b> 💎'.replace(',',' ')
                 + (f"\n🖼️ Открыта рамка профиля: <b>{html.escape(PROFILE_FRAMES[frame_id]['name'])}</b>" if frame_id else '')),
                parse_mode='HTML'
            )
        except Exception:
            pass

    @dp.message(Command('daily'))
    @dp.message(F.text=='🎁 Ежедневная награда')
    @dp.message(lambda m: m.chat.type=='private' and (m.text or '').strip().casefold() in {'еб','бонус'})
    async def daily(m):
        async with Session() as s:
            try: u=await active_user(s,m.from_user)
            except ValueError as e: await m.answer(str(e)); return
            reward=await claim_daily(s,u)
            if reward is None: await m.answer('🎁 Вы уже забрали ежедневную награду. Возвращайтесь завтра!')
            else:
                coins,gems,bonus,reward_name=reward
                text=f'🎁 <b>{reward_name}</b>\n\n🪙 +{coins:,} монет'.replace(',',' ')
                if gems:
                    gem_word = 'кристалл' if gems % 10 == 1 and gems % 100 != 11 else 'кристалла' if 2 <= gems % 10 <= 4 and not 12 <= gems % 100 <= 14 else 'кристаллов'
                    text += f'\n💎 +{gems} {gem_word}'
                if bonus: text+='\n\n✨ Редкая удача! Вам выпал ежедневный джекпот!'
                text+='\n\nЗаглядывайте завтра — вас ждёт новый случайный набор наград!'
                await m.answer(text,parse_mode='HTML')

    @dp.message(lambda m: m.text and m.text.strip().casefold() in ('рейтинг','мой рейтинг','мой рейтинг игрока'))
    async def my_rating(m):
        async with Session() as s:
            try:
                u=await active_user(s,m.from_user)
            except ValueError as e:
                await m.answer(str(e)); return
            rating=int(u.rating or 0)
            games=int(u.games or 0)
            wins=int(u.wins or 0)
            position=int(await s.scalar(select(func.count(User.id)).where(User.rating>rating)) or 0)+1
            win_rate=wins*100//games if games else 0
            await m.answer(
                '⭐ <b>ВАШ РЕЙТИНГ</b>\n'
                f'🏆 Лига: <b>{html.escape(str(league_for_rating(rating)))}</b>\n'
                f'⭐ Текущий рейтинг сезона: <b>{rating}</b>\n'
                f'📈 Лучший рейтинг: <b>{int(u.lifetime_rating or 0)}</b>\n'
                f'🏅 Место в рейтинге: <b>#{position}</b>\n'
                f'🎮 Матчей сыграно: <b>{games}</b>\n'
                f'🏆 Побед: <b>{wins}</b>\n'
                f'📊 Процент побед: <b>{win_rate}%</b>',
                parse_mode='HTML'
            )

    @dp.message(F.text=='🏆 Рейтинг')
    @dp.message(Command('leaderboard'))
    async def leaderboard(m):
        async with Session() as s:
            rows=(await s.scalars(select(User).order_by(desc(User.rating),desc(User.wins)).limit(15))).all()
            lines=['🏆 <b>РЕЙТИНГ СЕЗОНА</b>','━━━━━━━━━━━━━━','Топ игроков по рейтингу и победам:']
            if rows:
                medals={1:'🥇',2:'🥈',3:'🥉'}
                lines.extend(f'{medals.get(i, f"{i}.")} <b>{u.first_name or u.id}</b> — ⭐ {u.rating} · {league_for_rating(u.rating)}' for i,u in enumerate(rows,1))
            else:
                lines.append('Пока нет игроков в рейтинге. Сыграй первый матч!')
            await m.answer('\n'.join(lines),parse_mode='HTML')

    def tops_keyboard():
        kb=InlineKeyboardBuilder()
        kb.button(text='🛡 Топ кланов',callback_data='tops:clans')
        kb.button(text='🪙 Топ монет',callback_data='tops:coins')
        kb.button(text='💎 Топ кристаллов',callback_data='tops:gems')
        kb.button(text='⭐ Топ рейтинга',callback_data='tops:rating')
        kb.button(text='⬅️ Главное меню',callback_data='player:home')
        kb.adjust(2,2,1)
        return kb.as_markup()

    @dp.message(F.text=='🏆 Топы')
    async def tops(m):
        async with Session() as s:
            try: await active_user(s,m.from_user)
            except ValueError as e: await m.answer(str(e)); return
        await m.answer('🏆 <b>ТОПЫ ИГРОКОВ И КЛАНОВ</b>\nВыберите рейтинг:',parse_mode='HTML',reply_markup=tops_keyboard())

    @dp.callback_query(F.data.startswith('tops:'))
    async def tops_category(c:CallbackQuery):
        category=c.data.split(':',1)[1]
        async with Session() as s:
            try: await active_user(s,c.from_user)
            except ValueError as e: await c.answer(str(e),show_alert=True); return
            medals={1:'🥇',2:'🥈',3:'🥉'}
            lines=[]
            if category=='clans':
                rows=(await s.execute(
                    select(Clan,func.coalesce(func.sum(User.rating),0).label('members_rating'))
                    .outerjoin(ClanMember,ClanMember.clan_id==Clan.id)
                    .outerjoin(User,User.id==ClanMember.user_id)
                    .group_by(Clan.id)
                    .order_by(desc(Clan.points),desc(func.coalesce(func.sum(User.rating),0)),Clan.created_at,Clan.id)
                    .limit(15)
                )).all()
                lines=['🛡 <b>ТОП КЛАНОВ</b>','Сортировка: очки рейтинговых матчей, затем сумма рейтинга всех участников.','']
                for i,(cl,members_rating) in enumerate(rows,1):
                    count=await s.scalar(select(func.count(ClanMember.id)).where(ClanMember.clan_id==cl.id)) or 0
                    lines.append(f'{medals.get(i,str(i)+".")} <b>{html.escape(cl.name)}</b> — ⚔️ {cl.points or 0} очк. · ⭐ {members_rating or 0} · 👥 {count}/25')
            elif category in ('coins','gems','rating'):
                column={'coins':User.coins,'gems':User.gems,'rating':User.rating}[category]
                rows=(await s.scalars(select(User).where(User.is_banned.is_(False)).order_by(desc(column),desc(User.rating),User.id).limit(15))).all()
                title={'coins':'🪙 ТОП ПО МОНЕТАМ','gems':'💎 ТОП ПО КРИСТАЛЛАМ','rating':'⭐ ТОП ПО РЕЙТИНГУ'}[category]
                lines=[f'<b>{title}</b>','']
                for i,u in enumerate(rows,1):
                    name=html.escape((u.first_name or u.username or f'Игрок {u.id}').strip())
                    value={'coins':f'{u.coins:,}'.replace(',',' '),'gems':f'{u.gems:,}'.replace(',',' '),'rating':f'{u.rating} · {league_for_rating(u.rating)}'}[category]
                    icon={'coins':'🪙','gems':'💎','rating':'⭐'}[category]
                    lines.append(f'{medals.get(i,str(i)+".")} <b>{name}</b> — {icon} {value}')
            else:
                await c.answer('Неизвестный рейтинг.',show_alert=True); return
            if len(lines)<=3: lines.append('Пока здесь нет участников.')
            await c.message.answer('\n'.join(lines),parse_mode='HTML',reply_markup=tops_keyboard())
        await c.answer()

    @dp.message(Command('season'))
    async def season(m):
        async with Session() as s:
            ss=await ensure_season(s); await m.answer(f'🗓 Сезон {ss.season_key}\nНачало МСК: {ss.starts_at:%d.%m.%Y %H:%M}\nКонец МСК: {ss.ends_at:%d.%m.%Y %H:%M}\nПосле сезона рейтинг сбрасывается до 0, статистика сохраняется.')


    @dp.message(Command('myid'))
    async def myid(m):
        await m.answer(f'Ваш Telegram ID: {m.from_user.id}')

    admin_steps={}
    admin_auction_steps={}
    _broadcast_drafts={}
    def admin_keyboard():
        kb=InlineKeyboardBuilder()
        for label,data in [('👥 Игроки','adm:group:players'),('🎁 Выдача наград','adm:group:rewards'),('💰 Экономика','adm:group:economy'),('🏆 Соревнования','adm:group:competitions'),('🛠 Контент и паки','adm:group:content'),('📚 История и статистика','adm:group:history'),('⚙️ Настройки','adm:group:settings'),('📢 Рассылка','adm:broadcast'),('📩 Сообщения игроков','adm:messages'),('📖 Все команды','adm:help')]:
            kb.button(text=label,callback_data=data)
        kb.adjust(2)
        return kb.as_markup()
    RESET_SUPERADMIN_ID=1205576607
    # Keep Telegram accounts and static game/admin content; all player progress/history is wiped.
    RESET_PRESERVED_TABLES={'users','event_progress','cards','pack_configs','tournament_prize_configs',
        'seasons','promo_codes','audit_logs','admin_quests','app_settings','guess_photo_players'}

    async def reset_all_player_progress(session, actor_id):
        # Remove player-owned records in FK-safe order, then erase the complete match history.
        from sqlalchemy import delete, select
        for table in reversed(Base.metadata.sorted_tables):
            if table.name in RESET_PRESERVED_TABLES or table.name == 'matches':
                continue
            await session.execute(delete(table))
        await session.execute(delete(Match))

        # Reset gameplay/economy while preserving account identity, Advent progress,
        # daily claim state, registration date and bans.
        await session.execute(User.__table__.update().values(
            team_name='Моя команда', coins=5000, gems=20, rating=0, lifetime_rating=0,
            wins=0, losses=0, games=0
        ))

        # Give every player a complete weakest starter lineup immediately after the wipe.
        starter_cards=[]
        for position in POSITIONS:
            card=await session.scalar(select(Card).where(
                Card.active.is_(True), Card.source!='demo', Card.position==position
            ).order_by(Card.ovr.asc(), Card.id.asc()).limit(1))
            if card:
                starter_cards.append((position,card.id))
        if starter_cards:
            user_ids=(await session.scalars(select(User.id))).all()
            session.add_all(
                OwnedCard(user_id=user_id,card_id=card_id,slot=position)
                for user_id in user_ids
                for position,card_id in starter_cards
            )

        # Promo codes remain available for reuse after the reset.
        await session.execute(PromoCode.__table__.update().values(uses_count=0))

        # Delete completed contest history, but keep active contest definitions running.
        contest_rows=(await session.scalars(select(AppSetting).where(
            AppSetting.setting_key.like('contest_history:%')
        ))).all()
        for row in contest_rows:
            try:
                payload=json.loads(row.setting_value or '{}')
                if not isinstance(payload,dict):
                    await session.delete(row)
                    continue
                if payload.get('status') == 'active':
                    payload['participants']=[]
                    payload['winners']=[]
                    row.setting_value=json.dumps(payload,ensure_ascii=False)
                else:
                    await session.delete(row)
            except (TypeError, ValueError):
                await session.delete(row)

        # Remove per-player profile/customization flags and rendered lineup caches.
        await session.execute(delete(AppSetting).where(or_(
            AppSetting.setting_key.like('profile_name:%'),
            AppSetting.setting_key.like('profile_photo:%'),
            AppSetting.setting_key.like('profile_frame:%'),
            AppSetting.setting_key.like('profile_frames:%'),
            AppSetting.setting_key.like('profile_show_%:%'),
            AppSetting.setting_key.like('profile_edit_state:%'),
            AppSetting.setting_key.like('secret_koshelev_%:%'),
            AppSetting.setting_key.like('profile_template_upload_pending:%'),
            AppSetting.setting_key.like('team_art_photo:%')
        )))
        _LINEUP_STATS_CACHE.clear()
        _TEAM_PLACEHOLDER_CACHE.clear()

        session.add(AuditLog(actor_id=actor_id,action='reset_all_players',target_id=0,
            details='Удалена история матчей и игровой прогресс; аккаунты, EventProgress и каталог сохранены'))

    @dp.message(Command('resetplayers'))
    async def reset_players_command(m:Message):
        if m.from_user.id != RESET_SUPERADMIN_ID:
            return
        kb=InlineKeyboardBuilder()
        kb.button(text='🧹 Да, полностью очистить игроков',callback_data='superreset:confirm')
        kb.button(text='❌ Отмена',callback_data='superreset:cancel')
        kb.adjust(1)
        await m.answer(
            '⚠️ <b>ПОЛНЫЙ СБРОС ИГРОКОВ</b>\n\n'
            'Аккаунты Telegram, имена, даты регистрации и баны сохранятся. Будут удалены '
            'ВСЯ история матчей без исключений, статистика игроков, коллекции карточек, '
            'старые составы (взамен каждый игрок получит самый слабый стартовый состав), '
            'валюты сверх стартового баланса, рейтинг, рынок, аукционы, обмены, кланы, '
            'турнирная статистика, задания и Battle Pass.\n\n'
            '🎄 Прогресс Адвент-календаря, открытые дни, снежинки и полученные награды сохранятся.\n\n'
            'Каталог карточек, игровые настройки и промокоды останутся. Завершённая история конкурсов удалится; '
            'активные конкурсы сохранятся, но списки участников и победителей очистятся.\n\n'
            'Это необратимая очистка игровой истории и прогресса.',
            reply_markup=kb.as_markup(),parse_mode='HTML')

    @dp.callback_query(F.data.startswith('superreset:'))
    async def superadmin_reset_callback(c:CallbackQuery):
        if c.from_user.id != RESET_SUPERADMIN_ID:
            await c.answer('⛔ Нет доступа.',show_alert=True)
            return
        action=c.data.split(':',1)[1]
        if action=='cancel':
            await c.message.edit_text('Сброс отменён.')
            await c.answer()
            return
        if action!='confirm':
            await c.answer('Неизвестное действие.',show_alert=True)
            return
        try:
            async with Session() as session:
                await reset_all_player_progress(session,c.from_user.id)
                await session.commit()
        except Exception as e:
            print(f'Ошибка полного сброса игровых данных: {e}')
            await c.answer('Ошибка сброса. Данные не подтверждены как удалённые.',show_alert=True)
            return
        await c.message.edit_text(
            '✅ Полный сброс выполнен: вся история матчей и игровой прогресс удалены. '
            'Аккаунты и прогресс Адвент-календаря сохранены; каждый игрок получил самый слабый стартовый состав.')
        await c.answer('Полный сброс выполнен.')

    def admin_back_keyboard():
        kb=InlineKeyboardBuilder()
        kb.button(text='⬅️ Назад в админ-меню',callback_data='adm:home')
        return kb.as_markup()

    async def profile_template_upload_pending(message:Message):
        if not message.from_user or not admin(message.from_user.id):
            return False
        async with Session() as session:
            state=await session.get(AppSetting,f'profile_template_upload_pending:{message.from_user.id}')
            return bool(state and state.setting_value=='1')

    @dp.message(Command('profile_template_upload'))
    async def profile_template_upload_start(m:Message):
        if not admin(m.from_user.id):
            await m.answer('Эта команда доступна только администратору.')
            return
        async with Session() as session:
            key=f'profile_template_upload_pending:{m.from_user.id}'
            state=await session.get(AppSetting,key)
            if state is None:
                session.add(AppSetting(setting_key=key,setting_value='1'))
            else:
                state.setting_value='1'
            await session.commit()
        await m.answer(
            '🖼️ <b>Загрузка шаблона профиля</b>\n'
            'Теперь отправьте сюда нужную картинку именно как фото (не как файл). '
            'Она сохранится как общий шаблон оформления профилей.\n'
            'Для отмены отправьте /profile_template_cancel.',
            parse_mode='HTML'
        )

    @dp.message(Command('profile_template_cancel'))
    async def profile_template_upload_cancel(m:Message):
        if not admin(m.from_user.id):
            return
        async with Session() as session:
            key=f'profile_template_upload_pending:{m.from_user.id}'
            state=await session.get(AppSetting,key)
            if state is not None:
                await session.delete(state)
                await session.commit()
        await m.answer('Загрузка шаблона отменена.')

    @dp.message(profile_template_upload_pending, F.photo)
    async def profile_template_upload_save(m:Message):
        if not admin(m.from_user.id):
            return
        photo_id=m.photo[-1].file_id
        async with Session() as session:
            key='profile_template_file_id'
            setting=await session.get(AppSetting,key)
            if setting is None:
                session.add(AppSetting(setting_key=key,setting_value=photo_id))
            else:
                setting.setting_value=photo_id
            pending=await session.get(AppSetting,f'profile_template_upload_pending:{m.from_user.id}')
            if pending is not None:
                await session.delete(pending)
            await session.commit()
        await m.answer(
            '✅ Шаблон профиля принят и сохранён.\n'
            'Telegram file_id записан в настройки бота; теперь его можно использовать '
            'для сборки персональных карточек игроков.'
        )

    @dp.message(Command('profile_template_status'))
    async def profile_template_status(m:Message):
        if not admin(m.from_user.id):
            return
        async with Session() as session:
            setting=await session.get(AppSetting,'profile_template_file_id')
        await m.answer('✅ Шаблон загружен.' if setting and setting.setting_value else 'Шаблон ещё не загружен. Используйте /profile_template_upload.')

    @dp.message(Command('guessphoto_add'))
    async def guessphoto_add(m:Message):
        if not admin(m.from_user.id): return
        admin_steps[m.from_user.id]={'kind':'guessphoto_add','step':'name'}
        await m.answer('Отправьте имя и фамилию хоккеиста текстом. Затем загрузите фотографию как фото. Для отмены: /canceladmin')

    @dp.message(Command('guessphoto_on'))
    async def guessphoto_on(m:Message):
        if not admin(m.from_user.id): return
        async with Session() as s:
            count=await s.scalar(select(func.count(GuessPhotoPlayer.id)).where(GuessPhotoPlayer.active.is_(True))) or 0
            if not count:
                await m.answer('Сначала добавьте хотя бы одного игрока: /guessphoto_add.'); return
            setting=await s.get(AppSetting,'guessphoto_enabled')
            if setting: setting.setting_value='1'
            else: s.add(AppSetting(setting_key='guessphoto_enabled',setting_value='1'))
            await audit(s,m.from_user.id,'guessphoto_enabled',0,'on')
            await s.commit()
        await m.answer('Режим включён. Игроки могут начать командой /guessphoto.')

    @dp.message(Command('guessphoto_off'))
    async def guessphoto_off(m:Message):
        if not admin(m.from_user.id): return
        async with Session() as s:
            setting=await s.get(AppSetting,'guessphoto_enabled')
            if setting: setting.setting_value='0'
            else: s.add(AppSetting(setting_key='guessphoto_enabled',setting_value='0'))
            await audit(s,m.from_user.id,'guessphoto_enabled',0,'off')
            await s.commit()
        await m.answer('Режим выключен.')

    @dp.message(Command('guessphoto_stats'))
    async def guessphoto_stats(m:Message):
        if not admin(m.from_user.id): return
        async with Session() as s:
            total=await s.scalar(select(func.count(GuessPhotoPlayer.id))) or 0
            active=await s.scalar(select(func.count(GuessPhotoPlayer.id)).where(GuessPhotoPlayer.active.is_(True))) or 0
            setting=await s.get(AppSetting,'guessphoto_enabled')
            enabled=bool(setting and setting.setting_value=='1')
        await m.answer('Загадок: '+str(total)+'\nАктивных: '+str(active)+'\nРежим: '+('включён' if enabled else 'выключен'))

    @dp.message(Command('adminfinish'))
    async def admin_finish_match(m:Message):
        if not m.from_user or not admin(m.from_user.id):
            return
        parts=(m.text or '').split()
        if len(parts)!=2 or not parts[1].isdigit():
            await m.answer('Использование: <code>/adminfinish НОМЕР_МАТЧА</code>\nМатч будет закрыт без наград, изменения рейтинга и статистики. Ставки вернутся игрокам.',parse_mode='HTML')
            return
        match_id=int(parts[1])
        async with Session() as s:
            match=await s.scalar(select(Match).where(Match.id==match_id).with_for_update())
            if not match:
                await m.answer(f'Матч #{match_id} не найден.')
                return
            if match.status not in ('challenge','queued','preparing','running'):
                await m.answer(f'Матч #{match_id} нельзя завершить этой командой: статус «{match.status}».')
                return
            home=await s.get(User,match.home_user_id)
            away=await s.get(User,match.away_user_id) if match.away_user_id else None
            refunded=0
            if match.bet and home:
                home.coins+=int(match.bet)
                refunded+=int(match.bet)
                if match.status!='challenge' and away:
                    away.coins+=int(match.bet)
                    refunded+=int(match.bet)
            match.status='cancelled'
            match.rating_change=0
            match.finished_at=now()
            match.result_sent=True
            await s.commit()
            home_id=match.home_user_id
            away_id=match.away_user_id
            mode=match.mode
        note=f'Матч #{match_id} закрыт администрацией без результата. Награды и изменение рейтинга не начислялись. Возвращено ставок: {refunded} монет.'
        for uid in dict.fromkeys((home_id,away_id)):
            if not uid:
                continue
            try:
                await m.bot.send_message(uid,'🛑 '+note)
            except Exception:
                pass
        await m.answer(f'✅ Матч #{match_id} закрыт без наград и изменения рейтинга. Возвращено монет: {refunded}.')

    @dp.message(Command('admin'))
    async def admin_help(m):
        if not admin(m.from_user.id):
            await m.answer(f'⛔ Нет доступа. Ваш Telegram ID: {m.from_user.id}. Добавьте его в ADMIN_IDS в Railway Variables.')
            return
        await m.answer('🛡 ПАНЕЛЬ АДМИНИСТРАТОРА\nВыберите действие. Кнопки запускают пошаговый ввод.',reply_markup=admin_keyboard())

    async def load_medal_catalog(session):
        setting=await session.get(AppSetting,'medal_catalog')
        try: catalog=json.loads(setting.setting_value or '[]') if setting else []
        except (TypeError,ValueError): catalog=[]
        if not isinstance(catalog,list): catalog=[]
        known={str(x.get('id')) for x in catalog if isinstance(x,dict) and x.get('id')}
        rows=(await session.scalars(select(AppSetting).where(AppSetting.setting_key.like('player_medals:%')))).all()
        changed=False
        for row in rows:
            try: owned=json.loads(row.setting_value or '[]')
            except (TypeError,ValueError): continue
            if not isinstance(owned,list): continue
            for medal in owned:
                if not isinstance(medal,dict) or not medal.get('id'): continue
                medal_id=str(medal['id'])
                if medal_id in known: continue
                migrated={k:v for k,v in medal.items() if k in ('id','name','emoji','description','awarded_by','awarded_at')}
                migrated.update({'coins':0,'gems':0,'created_by':medal.get('awarded_by',0),'created_at':medal.get('awarded_at','')})
                catalog.append(migrated); known.add(medal_id); changed=True
        if changed:
            if setting is None: session.add(AppSetting(setting_key='medal_catalog',setting_value=json.dumps(catalog,ensure_ascii=False)))
            else: setting.setting_value=json.dumps(catalog,ensure_ascii=False)
        return catalog

    async def run_admin_broadcast(bot,admin_id,recipients=None,message_text=None,copy_source=None):
        """Deliver admin announcements outside the callback handler."""
        sent=failed=0
        if copy_source:
            source_chat_id,source_message_id=copy_source
            last_id=0
            while True:
                async with Session() as s:
                    ids=(await s.scalars(
                        select(User.id).where(User.id>last_id,User.is_banned.is_(False))
                        .order_by(User.id).limit(500)
                    )).all()
                if not ids: break
                for uid in ids:
                    try:
                        await bot.copy_message(chat_id=uid,from_chat_id=source_chat_id,message_id=source_message_id)
                        sent+=1
                    except Exception:
                        failed+=1
                    await asyncio.sleep(0.05)
                last_id=ids[-1]
        else:
            for uid in recipients or []:
                try:
                    await bot.send_message(uid,message_text,parse_mode='HTML')
                    sent+=1
                except Exception:
                    failed+=1
                await asyncio.sleep(0.05)
        if copy_source:
            _broadcast_drafts.pop(admin_id,None)
            async with Session() as s:
                await audit(s,admin_id,'broadcast',0,f'sent={sent}; failed={failed}')
                await s.commit()
        try:
            await bot.send_message(admin_id,f'Рассылка завершена. Доставлено: {sent}. Не доставлено: {failed}.')
        except Exception:
            print(f'Не удалось отправить отчёт о рассылке администратору {admin_id}.')

    @dp.callback_query(F.data.startswith('adm:'))
    async def admin_menu_callback(c:CallbackQuery):
        if not admin(c.from_user.id):
            await c.answer('⛔ Нет доступа',show_alert=True); return
        action=c.data.split(':')
        if action[1]=='group':
            group=action[2] if len(action)>2 else 'home'
            menus={
                'players':[('👥 Список игроков','adm:players:0'),('🚫 Управление банами','adm:bans')],
                'rewards':[('🪙 Выдать монеты','adm:wiz:givecoins'),('💎 Выдать кристаллы','adm:wiz:givegems'),('💠 Выдать KOSH COINS','adm:wiz:givekoshcoins'),('🏅 Медали','adm:group:medals'),('🃏 Выдать карточку','adm:wiz:givecard'),('🎟 Premium Pass','adm:wiz:givepremium'),('⭐ Уровни Pass','adm:wiz:givebpxp')],
                'medals':[('🏅 Создать медаль','adm:medal_create'),('🎖 Наградить медалью','adm:medal_award'),('🗑 Удалить медаль','adm:medal_delete'),('🚫 Удалить медаль у одного','adm:medal_manage')],
                'economy':[('🌍 Установить баланс всем','adm:setall:menu'),('📊 Статистика экономики','adm:stats')],
                'competitions':[('🏆 Управление турниром','adm:tournaments'),('🟢 Открыть регистрацию Битвы клубов','adm:club_battle:open'),('🔒 Закрыть регистрацию','adm:club_battle:close'),('🚀 Начать битву','adm:club_battle:start'),('⭐ Матч всех звёзд','allstaradm:home'),('📋 Админ-задания','adm:adminquests'),('🎉 Конкурсы','adm:contests')],
                'content':[('🛠 Карточки и паки','adm:cards'),('🎟 Промокоды','adm:promos'),('🔨 Аукционы','adm:auctions')],
                'history':[('🏒 История матчей','adm:match_history'),('🔁 История обменов','adm:trade_history'),('📚 История Кубка КХЛ','adm:cup_history:list'),('🌍 История Битв клубов','adm:club_battle_history:list'),('📊 Общая статистика','adm:stats')],
                'settings':[('🌍 Установить баланс всем','adm:setall:menu'),('📖 Все команды','adm:help')]
            }
            labels={'players':'👥 ИГРОКИ','rewards':'🎁 ВЫДАЧА НАГРАД','economy':'💰 ЭКОНОМИКА','competitions':'🏆 СОРЕВНОВАНИЯ','content':'🛠 КОНТЕНТ И ПАКИ','history':'📚 ИСТОРИЯ И СТАТИСТИКА','settings':'⚙️ НАСТРОЙКИ','medals':'🏅 МЕДАЛИ'}
            if group not in menus:
                await c.answer('Раздел не найден.',show_alert=True); return
            kb=InlineKeyboardBuilder()
            for label,target in menus[group]: kb.button(text=label,callback_data=target)
            kb.button(text='⬅️ В админ-панель',callback_data='adm:home'); kb.adjust(1)
            await c.message.answer(f'<b>{labels[group]}</b>\nВыберите действие:',parse_mode='HTML',reply_markup=kb.as_markup())

        elif action[1]=='adminquests':
            sub=action[2] if len(action)>2 else 'list'
            if sub=='new':
                admin_steps[c.from_user.id]={'kind':'adminquest','step':'title','data':{}}
                await c.message.answer('📋 Введите короткое название задания (до 160 символов). Для отмены — /canceladmin.')
            elif sub=='list':
                if admin_steps.get(c.from_user.id,{}).get('kind')=='adminquest': admin_steps.pop(c.from_user.id,None)
                async with Session() as s:
                    quests=(await s.scalars(select(AdminQuest).order_by(AdminQuest.id.desc()).limit(30))).all()
                kb=InlineKeyboardBuilder()
                kb.button(text='➕ Создать задание',callback_data='adm:adminquests:new')
                for q in quests:
                    status={'active':'🟢 активно','pending':'🟡 ожидает выдачи','completed':'🏁 закрыто'}.get(q.status,q.status)
                    kb.button(text=f'#{q.id} · {q.title[:35]} · {status}',callback_data=f'admq:info:{q.id}')
                kb.button(text='⬅️ Назад',callback_data='adm:home'); kb.adjust(1)
                await c.message.answer('📋 <b>АДМИН-ЗАДАНИЯ</b>\nСоздавайте задания и отслеживайте выполнение:',parse_mode='HTML',reply_markup=kb.as_markup())

        elif action[1]=='club_battle':
            sub=action[2] if len(action)>2 else 'status'
            async with Session() as s:
                data=await ensure_club_battle(s)
                if sub=='open':
                    if data.get('status') in ('registration','active'):
                        await c.answer('Регистрация уже открыта или битва уже идёт.',show_alert=True); return
                    current=now().astimezone(MOSCOW)
                    iso=current.date().isocalendar()
                    data={'week_key':f'{iso.year}-W{iso.week:02d}','status':'registration',
                        'registration_started_at':current.isoformat(),
                        'registration_ends_at':None,
                        'registrations':[],'participants':{},'clubs':{},
                        'khl_clubs':list(CLUB_BATTLE_KHL_CLUBS),'nhl_clubs':list(CLUB_BATTLE_NHL_CLUBS),
                        'captain_votes':{},'captains':{},'matches':[],'processed_matches':[],
                        'daily_points':[],'participation_rewards_paid':False}
                    setting=await s.get(AppSetting,'club_battle_current')
                    setting.setting_value=json.dumps(data,ensure_ascii=False)
                    await s.commit()
                    await c.message.answer('🟢 <b>Регистрация на Битву клубов открыта!</b>\nРассылка игрокам отправляется.',parse_mode='HTML')
                    recipients=(await s.scalars(select(User.id).where(User.is_banned.is_(False)).order_by(User.id))).all()
                    announcement=(
                        '🌍 <b>ОТКРЫТА РЕГИСТРАЦИЯ НА БИТВУ КЛУБОВ!</b>\n\n'
                        'Хочешь представлять клуб КХЛ или НХЛ и привести его к победе? Присоединяйся!\n\n'
                        '<b>Как зарегистрироваться:</b>\n'
                        '1. Открой главное меню бота.\n'
                        '2. Нажми «🏆 Соревнования».\n'
                        '3. Выбери «🌍 Битва клубов».\n'
                        '4. Нажми «✅ Зарегистрироваться».\n\n'
                        'До закрытия регистрации можно отменить участие и зарегистрироваться снова. '
                        'После закрытия администратор запустит битву, а участники будут распределены по клубам: '
                        'сначала заполняются команды КХЛ, затем НХЛ. В каждом клубе не более 5 игроков.\n\n'
                        '🏒 Битва продлится 7 дней. Набирай очки за матчи и помоги своему клубу занять первое место!'
                    )
                    asyncio.create_task(run_admin_broadcast(c.bot,c.from_user.id,recipients=recipients,message_text=announcement))
                    await c.message.answer(f'📣 Рассылка запущена в фоне. Получателей: {len(recipients)}. Панель уже доступна; итог придёт отдельным сообщением.')
                elif sub=='close':
                    if data.get('status')!='registration':
                        await c.answer('Сейчас регистрация не открыта.',show_alert=True); return
                    data['status']='registration_closed'
                    data['registration_closed_at']=now().astimezone(MOSCOW).isoformat()
                    setting=await s.get(AppSetting,'club_battle_current')
                    setting.setting_value=json.dumps(data,ensure_ascii=False)
                    await s.commit()
                    await c.message.answer('🔒 <b>Регистрация на Битву клубов закрыта.</b>\nКогда будете готовы, нажмите «Начать битву».',parse_mode='HTML')
                elif sub=='start':
                    if data.get('status')!='registration_closed':
                        await c.answer('Сначала закройте регистрацию отдельной кнопкой.',show_alert=True); return
                    ids=list(dict.fromkeys(int(uid) for uid in data.get('registrations',[])))
                    if len(ids)<2:
                        await c.answer('Нужно минимум 2 зарегистрированных игрока.',show_alert=True); return
                    current=now().astimezone(MOSCOW)
                    await start_club_battle(data,ids,current)
                    setting=await s.get(AppSetting,'club_battle_current')
                    setting.setting_value=json.dumps(data,ensure_ascii=False)
                    await s.commit()
                    assigned=len([p for p in data['participants'].values() if p.get('club')])
                    await c.message.answer(f'🏒 <b>БИТВА КЛУБОВ НАЧАЛАСЬ!</b>\nУчастников распределено: <b>{assigned}</b>\nСобытие продлится 7 дней. Сначала заполняются клубы КХЛ, затем НХЛ.',parse_mode='HTML')
                    announcement=('🌍 <b>БИТВА КЛУБОВ НАЧАЛАСЬ!</b>\nВы распределены по клубам. У вас ровно 7 дней, чтобы приносить очки своей команде.\nОткройте «Соревнования» → «Битва клубов», чтобы увидеть свой клуб, рейтинг и правила.')
                    asyncio.create_task(run_admin_broadcast(c.bot,c.from_user.id,recipients=ids,message_text=announcement))
                else:
                    await c.answer('Неизвестная команда.',show_alert=True); return

        elif action[1]=='club_battle_history':
            sub=action[2] if len(action)>2 else 'list'
            def club_battle_date_label(value):
                try:
                    dt=datetime.fromisoformat(str(value))
                    if dt.tzinfo is None: dt=dt.replace(tzinfo=MOSCOW)
                    return dt.astimezone(MOSCOW).strftime('%d.%m.%Y %H:%M МСК')
                except Exception:
                    return '—'
            def club_battle_week_label(value):
                try:
                    year,week=str(value).split('-W')
                    monday=datetime.fromisocalendar(int(year),int(week),1)
                    sunday=monday+timedelta(days=7)
                    return f'{monday.strftime("%d.%m.%Y")} — {sunday.strftime("%d.%m.%Y")}'
                except Exception:
                    return str(value)
            if sub=='list':
                async with Session() as s:
                    await ensure_club_battle(s)
                    await s.commit()
                    rows=(await s.scalars(select(AppSetting).where(AppSetting.setting_key.like('club_battle_history:%')).order_by(desc(AppSetting.setting_key)).limit(50))).all()
                    current=await s.get(AppSetting,'club_battle_current')
                records=[]
                for row in rows:
                    try: records.append(json.loads(row.setting_value or '{}'))
                    except Exception: pass
                if current and current.setting_value:
                    try:
                        active=json.loads(current.setting_value)
                        if all(x.get('week_key')!=active.get('week_key') for x in records): records.insert(0,active)
                    except Exception: pass
                kb=InlineKeyboardBuilder()
                lines=['🌍 <b>ИСТОРИЯ БИТВ КЛУБОВ</b>','Выберите событие:']
                for item in records[:50]:
                    key=str(item.get('week_key',''))
                    count=len([x for x in item.get('participants',{}).values() if x.get('club')])
                    status='🟢 идёт' if item.get('status')=='active' else '🏁 завершена'
                    week_label=club_battle_week_label(key)
                    lines.append(f'\n{week_label} · {count} участников · {status}')
                    kb.button(text=f'{week_label} · {count} уч. · {"🟢" if item.get("status")=="active" else "🏁"}',callback_data=f'adm:club_battle_history:detail:{key}')
                if not records: lines.append('\nИстория пока пуста. Событие создаётся автоматически при первом входе игрока в «Битву клубов».')
                kb.button(text='⬅️ В админ-меню',callback_data='adm:home')
                kb.adjust(1)
                await c.message.answer('\n'.join(lines)[:3900],parse_mode='HTML',reply_markup=kb.as_markup())
            elif sub=='detail' and len(action)>3:
                key=action[3]
                async with Session() as s:
                    row=await s.get(AppSetting,'club_battle_history:'+key)
                    if row: data=json.loads(row.setting_value or '{}')
                    else:
                        current=await s.get(AppSetting,'club_battle_current')
                        data=json.loads(current.setting_value or '{}') if current else {}
                        if data.get('week_key')!=key: data={}
                    if not data:
                        await c.answer('Битва клубов не найдена.',show_alert=True); return
                    ids=[int(uid) for uid,p in data.get('participants',{}).items() if p.get('club')]
                    users=(await s.scalars(select(User).where(User.id.in_(ids)))).all() if ids else []
                    names={u.id:((u.team_name if u.team_name and u.team_name!='Моя команда' else (u.first_name or str(u.id))) + (f' (@{u.username.lstrip("@")})' if u.username else '')) for u in users}
                ranked=sorted(data.get('clubs',{}).items(),key=lambda item:(-int(item[1].get('points',0)),item[0]))
                lines=['🌍 <b>БИТВА КЛУБОВ · '+html.escape(club_battle_week_label(key))+'</b>',
                    f'Статус: {"🟢 идёт" if data.get("status")=="active" else "🏁 завершена"}',
                    f'Начало: {club_battle_date_label(data.get("started_at"))}',
                    f'Завершение: {club_battle_date_label(data.get("ended_at") or data.get("ends_at"))}',
                    f'Игроков распределено: <b>{len(ids)}</b>',
                    f'Матчей учтено: <b>{len(data.get("matches",[]))}</b>',
                    '', '<b>ЛИДЕРЫ КЛУБОВ</b>']
                for place,(club,record) in enumerate(ranked[:10],1):
                    lines.append(f'{place}. {html.escape(club)} — {record.get("points",0)} очк. · {len(record.get("members",[]))}/5')
                kb=InlineKeyboardBuilder()
                for view,label in [('clubs','🏒 Команды и составы'),('matches','📅 Матчи и результаты'),('players','⭐ Личный вклад')]:
                    kb.button(text=label,callback_data=f'adm:club_battle_history:view:{key}:{view}')
                kb.button(text='⬅️ К истории',callback_data='adm:club_battle_history:list')
                kb.adjust(1)
                if data.get('status')=='completed':
                    kb.button(text='🗑 Удалить историю битвы',callback_data=f'adm:club_battle_history:delete:{key}')
                await c.message.answer('\n'.join(lines)[:3900],parse_mode='HTML',reply_markup=kb.as_markup())
            elif sub=='view' and len(action)>4:
                key,view=action[3],action[4]
                async with Session() as s:
                    row=await s.get(AppSetting,'club_battle_history:'+key)
                    if row: data=json.loads(row.setting_value or '{}')
                    else:
                        current=await s.get(AppSetting,'club_battle_current')
                        data=json.loads(current.setting_value or '{}') if current else {}
                    if data.get('week_key')!=key:
                        await c.answer('Битва клубов не найдена.',show_alert=True); return
                    ids=[int(uid) for uid,p in data.get('participants',{}).items() if p.get('club')]
                    users=(await s.scalars(select(User).where(User.id.in_(ids)))).all() if ids else []
                    names={u.id:((u.team_name if u.team_name and u.team_name!='Моя команда' else (u.first_name or str(u.id))) + (f' (@{u.username.lstrip("@")})' if u.username else '')) for u in users}
                lines=[f'🌍 <b>БИТВА КЛУБОВ · {html.escape(key)}</b>']
                if view=='clubs':
                    for club,record in sorted(data.get('clubs',{}).items()):
                        members=record.get('members') or [uid for uid,p in data.get('participants',{}).items() if p.get('club')==club]
                        captain=_club_battle_captain(data,club)
                        try: captain_id=int(captain) if captain is not None else None
                        except (TypeError,ValueError): captain_id=None
                        captain_name=names.get(captain_id,str(captain or 'не выбран')) if captain_id is not None else str(captain or 'не выбран')
                        lines.append(f'\n<b>{html.escape(str(club))}</b> · {record.get("points",0)} очк. · {len(members)}/5')
                        lines.append(f'Лига: {"КХЛ" if record.get("league")=="KHL" else "НХЛ"} · капитан: {html.escape(captain_name)}')
                        votes=data.get('captain_votes',{}).get(club,{})
                        if votes:
                            counts={}
                            for voted in votes.values(): counts[str(voted)]=counts.get(str(voted),0)+1
                            vote_text=', '.join(f'{html.escape(names.get(int(candidate),candidate))}: {count}' for candidate,count in sorted(counts.items(),key=lambda item:-item[1]))
                            lines.append('Голоса: '+vote_text)
                        for uid in members:
                            try: member_id=int(uid)
                            except (TypeError,ValueError): member_id=uid
                            lines.append(f'• {html.escape(names.get(member_id,str(uid)))} · ID <code>{uid}</code>')
                elif view=='matches':
                    matches=data.get('matches',[])
                    for item in matches[-80:]:
                        lines.append(f'\n{item.get("date","—")} · {html.escape(names.get(int(item.get("user_id",0)),str(item.get("user_id","—"))))}: {item.get("score","—")} · +{item.get("points",0)} очк.')
                    if not matches: lines.append('Матчи ещё не учитывались.')
                elif view=='players':
                    players=sorted(data.get('participants',{}).items(),key=lambda item:(-int(item[1].get("points",0)),item[0]))
                    shown=0
                    for place,(uid,record) in enumerate(players,1):
                        if not record.get('club'): continue
                        shown+=1
                        if shown>100: break
                        lines.append(f'{shown}. {html.escape(names.get(int(uid),uid))} · {html.escape(record.get("club",""))} — {record.get("points",0)} очк. · {record.get("games",0)} матч. · {record.get("wins",0)} побед · {record.get("goals",0)} голов')
                    if not shown: lines.append('Данных пока нет.')
                else:
                    await c.answer('Неизвестный раздел.',show_alert=True); return
                kb=InlineKeyboardBuilder()
                kb.button(text='⬅️ К битве',callback_data=f'adm:club_battle_history:detail:{key}')
                kb.button(text='⬅️ К истории',callback_data='adm:club_battle_history:list')
                kb.adjust(1)
                message='\n'.join(lines)
                if len(message)>3900: message=message[:3850]+'\n… список сокращён.'
                await c.message.answer(message,parse_mode='HTML',reply_markup=kb.as_markup())
            elif sub=='delete' and len(action)>3:
                key=action[3]
                async with Session() as s:
                    row=await s.get(AppSetting,'club_battle_history:'+key)
                    current=await s.get(AppSetting,'club_battle_current')
                    source=row
                    if not source and current:
                        try:
                            current_data=json.loads(current.setting_value or '{}')
                            if current_data.get('week_key')==key: source=current
                        except Exception: pass
                    if not source:
                        await c.answer('История уже удалена.',show_alert=True); return
                    data=json.loads(source.setting_value or '{}')
                    if data.get('status')!='completed':
                        await c.answer('Удалять можно только завершённую битву.',show_alert=True); return
                kb=InlineKeyboardBuilder()
                kb.button(text='⚠️ Да, удалить историю',callback_data=f'adm:club_battle_history:delete_confirm:{key}')
                kb.button(text='Отмена',callback_data=f'adm:club_battle_history:detail:{key}')
                kb.adjust(1)
                await c.message.answer(f'Удалить историю Битвы клубов за {html.escape(key)}? Будут удалены составы, результаты и статистика события. Награды игроков останутся.',reply_markup=kb.as_markup())
            elif sub=='delete_confirm' and len(action)>3:
                key=action[3]
                async with Session() as s:
                    row=await s.get(AppSetting,'club_battle_history:'+key)
                    current=await s.get(AppSetting,'club_battle_current')
                    source=row
                    if not source and current:
                        try:
                            current_data=json.loads(current.setting_value or '{}')
                            if current_data.get('week_key')==key: source=current
                        except Exception: pass
                    if not source:
                        await c.answer('История уже удалена.',show_alert=True); return
                    data=json.loads(source.setting_value or '{}')
                    if data.get('status')!='completed':
                        await c.answer('Удалять можно только завершённую битву.',show_alert=True); return
                    await s.delete(source)
                    await audit(s,c.from_user.id,'club_battle_history_delete',0,key)
                    await s.commit()
                await c.answer('История битвы удалена.')
                kb=InlineKeyboardBuilder()
                kb.button(text='📚 К истории Битв клубов',callback_data='adm:club_battle_history:list')
                kb.button(text='⬅️ В админ-панель',callback_data='adm:home')
                kb.adjust(1)
                await c.message.answer(f'🗑 История Битвы клубов {html.escape(key)} удалена. Награды игроков сохранены.',reply_markup=kb.as_markup())

        elif action[1]=='cup_history':
            sub=action[2] if len(action)>2 else 'list'
            if sub=='list':
                async with Session() as s:
                    cups=(await s.scalars(select(KhlCup).order_by(KhlCup.day_key.desc()).limit(100))).all()
                    rows=[]
                    for cup_item in cups:
                        total=await s.scalar(select(func.count(KhlCupEntry.id)).where(KhlCupEntry.cup_id==cup_item.id)) or 0
                        status={'registration':'регистрация','closed':'закрыт','running':'регулярка','playoffs':'плей-офф','completed':'завершён'}.get(cup_item.status,cup_item.status)
                        rows.append((cup_item.id,cup_item.day_key,total,status))
                kb=InlineKeyboardBuilder()
                for cid,key,total,status in rows:
                    kb.button(text=f'{key} · {total} уч. · {status}',callback_data=f'adm:cup_history:detail:{cid}')
                kb.button(text='⬅️ Назад',callback_data='adm:home'); kb.adjust(1)
                await c.message.answer('📚 <b>ИСТОРИЯ КУБКОВ КХЛ</b>\nВыберите сезон:',parse_mode='HTML',reply_markup=kb.as_markup())
            elif sub=='detail' and len(action)>3 and action[3].isdigit():
                cid=int(action[3])
                async with Session() as s:
                    cup_item=await s.get(KhlCup,cid)
                    if not cup_item:
                        await c.answer('Кубок не найден.',show_alert=True); return
                    entries=(await s.scalars(select(KhlCupEntry).where(KhlCupEntry.cup_id==cid).order_by(KhlCupEntry.points.desc(),KhlCupEntry.wins.desc(),KhlCupEntry.goals.desc()))).all()
                    champion=await s.get(User,cup_item.champion_id) if cup_item.champion_id else None
                    names=[]
                    for entry_item in entries:
                        player=await s.get(User,entry_item.user_id)
                        names.append((player.first_name or player.team_name or str(entry_item.user_id)) if player else str(entry_item.user_id))
                    started=cup_item.started_at.astimezone(MOSCOW).strftime('%d.%m.%Y %H:%M МСК') if cup_item.started_at else 'не начинался'
                    finished=cup_item.finished_at.astimezone(MOSCOW).strftime('%d.%m.%Y %H:%M МСК') if cup_item.finished_at else 'не завершён'
                    champ_name=(champion.first_name or champion.team_name) if champion else 'не определён'
                    status={'registration':'регистрация','closed':'закрыт','running':'регулярный этап','playoffs':'плей-офф','completed':'завершён'}.get(cup_item.status,cup_item.status)
                text_value=(f'🏆 <b>КУБОК КХЛ · {html.escape(cup_item.day_key)}</b>\nСтатус: {status}\n'
                    f'Начало: {started}\nЗавершение: {finished}\nПобедитель: <b>{html.escape(champ_name)}</b>\n'
                    f'Участников: {len(names)}')
                kb=InlineKeyboardBuilder()
                for label,view in [('📋 Регулярка','regular'),('🏆 Плей-офф','playoff'),('👥 Кто зарегистрирован','registered'),('📅 Расписание и итоги','results')]:
                    kb.button(text=label,callback_data=f'adm:cup_history:view:{cid}:{view}')
                kb.button(text='⬅️ К списку кубков',callback_data='adm:cup_history:list'); kb.adjust(2,2,1)
                if cup_item.status=='completed':
                    kb.button(text='🗑 Удалить историю кубка',callback_data=f'adm:cup_history:delete:{cid}')
                await c.message.answer(text_value,parse_mode='HTML',reply_markup=kb.as_markup())
            elif sub=='view' and len(action)>4 and action[3].isdigit():
                cid=int(action[3]); view=action[4]
                async with Session() as s:
                    cup_item=await s.get(KhlCup,cid)
                    if not cup_item:
                        await c.answer('Кубок не найден.',show_alert=True); return
                    entries=(await s.scalars(select(KhlCupEntry).where(KhlCupEntry.cup_id==cid).order_by(KhlCupEntry.points.desc(),KhlCupEntry.wins.desc(),KhlCupEntry.goals.desc()))).all()
                    if view=='registered':
                        body=['👥 <b>ЗАРЕГИСТРИРОВАННЫЕ УЧАСТНИКИ</b>']
                        for idx,e in enumerate(entries,1):
                            u=await s.get(User,e.user_id)
                            if u:
                                nick=u.team_name if u.team_name and u.team_name!='Моя команда' else (u.first_name or str(e.user_id))
                                name=f'{nick} (@{u.username.lstrip("@")})' if u.username else nick
                            else:
                                name=str(e.user_id)
                            body.append(f'{idx}. {html.escape(name)} · ID <code>{e.user_id}</code>')
                    elif view in ('regular','playoff','results'):
                        stages=('league','playoff') if view=='results' else (('league',) if view=='regular' else ('playoff',))
                        games=(await s.scalars(select(KhlCupMatch).where(KhlCupMatch.cup_id==cid,KhlCupMatch.stage.in_(stages)).order_by(KhlCupMatch.scheduled_at,KhlCupMatch.round_no,KhlCupMatch.match_index))).all()
                        body=[('📅 <b>РАСПИСАНИЕ И ИТОГИ</b>' if view=='results' else '📋 <b>РЕГУЛЯРНЫЙ ЭТАП</b>' if view=='regular' else '🏆 <b>ПЛЕЙ-ОФФ</b>')]
                        for game in games:
                            home=await s.get(User,game.home_user_id)
                            away=await s.get(User,game.away_user_id) if game.away_user_id else None
                            home_nick=(home.team_name if home and home.team_name and home.team_name!='Моя команда' else (home.first_name if home else str(game.home_user_id)))
                            hn=f'{home_nick} (@{home.username.lstrip("@")})' if home and home.username else home_nick
                            away_nick=(away.team_name if away and away.team_name and away.team_name!='Моя команда' else (away.first_name if away else ('Бот' if game.is_bot_match else '—')))
                            an=f'{away_nick} (@{away.username.lstrip("@")})' if away and away.username else away_nick
                            match=await s.get(Match,game.match_id) if game.match_id else None
                            when=game.scheduled_at.astimezone(MOSCOW).strftime('%d.%m %H:%M МСК') if game.scheduled_at else 'время не назначено'
                            result=f' · {match.home_score}:{match.away_score}' if match and match.status=='completed' else (' · ожидается' if game.status!='completed' else ' · завершён')
                            body.append(f'{when} · {html.escape(str(hn))} — {html.escape(str(an))}{result}')
                        if not games: body.append('Матчи ещё не сформированы.')
                    else:
                        await c.answer('Неизвестный раздел.',show_alert=True); return
                    kb=InlineKeyboardBuilder()
                    kb.button(text='⬅️ К сезону',callback_data=f'adm:cup_history:detail:{cid}')
                    kb.button(text='⬅️ К списку кубков',callback_data='adm:cup_history:list')
                    kb.adjust(1)
                message='\n'.join(body)
                if len(message)>3900: message=message[:3850]+'\n… список сокращён.'
                await c.message.answer(message,parse_mode='HTML',reply_markup=kb.as_markup())
            elif sub=='delete' and len(action)>3 and action[3].isdigit():
                cid=int(action[3])
                async with Session() as s:
                    cup_item=await s.get(KhlCup,cid)
                    if not cup_item:
                        await c.answer('Кубок уже удалён.',show_alert=True); return
                    if cup_item.status!='completed':
                        await c.answer('Удалять можно только завершённый Кубок КХЛ.',show_alert=True); return
                kb=InlineKeyboardBuilder()
                kb.button(text='⚠️ Да, удалить кубок',callback_data=f'adm:cup_history:delete_confirm:{cid}')
                kb.button(text='Отмена',callback_data=f'adm:cup_history:detail:{cid}')
                kb.adjust(1)
                await c.message.answer('Удалить историю этого Кубка КХЛ? Будут удалены участники, расписание и результаты. История матчей и выданные награды игроков сохранятся.',reply_markup=kb.as_markup())
            elif sub=='delete_confirm' and len(action)>3 and action[3].isdigit():
                cid=int(action[3])
                async with Session() as s:
                    cup_item=await s.get(KhlCup,cid)
                    if not cup_item:
                        await c.answer('Кубок уже удалён.',show_alert=True); return
                    if cup_item.status!='completed':
                        await c.answer('Удалять можно только завершённый Кубок КХЛ.',show_alert=True); return
                    await s.execute(delete(KhlCupMatch).where(KhlCupMatch.cup_id==cid))
                    await s.execute(delete(KhlCupEntry).where(KhlCupEntry.cup_id==cid))
                    day_key=cup_item.day_key
                    await s.delete(cup_item)
                    await audit(s,c.from_user.id,'khl_cup_history_delete',cid,day_key)
                    await s.commit()
                await c.answer('История кубка удалена.')
                kb=InlineKeyboardBuilder()
                kb.button(text='📚 К истории Кубка КХЛ',callback_data='adm:cup_history:list')
                kb.button(text='⬅️ В админ-панель',callback_data='adm:home')
                kb.adjust(1)
                await c.message.answer(f'🗑 История Кубка КХЛ #{cid} удалена. Матчи и награды игроков сохранены.',reply_markup=kb.as_markup())

        elif action[1]=='setall':
            if len(action)>2 and action[2]=='menu':
                kb=InlineKeyboardBuilder()
                kb.button(text='🪙 Установить монеты всем',callback_data='adm:setall:coins')
                kb.button(text='💎 Установить кристаллы всем',callback_data='adm:setall:gems')
                kb.button(text='⬅️ Назад',callback_data='adm:home'); kb.adjust(1)
                await c.message.answer('🌍 <b>ЕДИНЫЙ БАЛАНС ДЛЯ ВСЕХ</b>\nВыберите валюту. Значение будет установлено каждому зарегистрированному игроку вместо текущего баланса.',parse_mode='HTML',reply_markup=kb.as_markup())
            elif len(action)>2 and action[2] in ('coins','gems'):
                kind='setallcoins' if action[2]=='coins' else 'setallgems'
                admin_steps[c.from_user.id]={'kind':kind,'step':'amount'}
                currency='монет 🪙' if action[2]=='coins' else 'кристаллов 💎'
                await c.message.answer(f'Введите новое количество {currency} для каждого игрока. Текущий баланс будет заменён.\n\nДля отмены: /canceladmin')
            elif len(action)>2 and action[2] in ('confirm','cancel'):
                state=admin_steps.get(c.from_user.id)
                if not state or state.get('kind') not in ('setallcoins','setallgems') or state.get('step')!='confirm':
                    await c.answer('Действие уже завершено или отменено.',show_alert=True); return
                if action[2]=='cancel':
                    admin_steps.pop(c.from_user.id,None)
                    await c.message.answer('Массовая установка баланса отменена.',reply_markup=admin_keyboard())
                else:
                    kind=state['kind']; amount=state['amount']
                    field='coins' if kind=='setallcoins' else 'gems'
                    emoji='🪙' if field=='coins' else '💎'
                    currency='монет' if field=='coins' else 'кристаллов'
                    async with Session() as s:
                        players=(await s.scalars(select(User))).all()
                        for player in players:
                            old_value=int(getattr(player,field) or 0)
                            setattr(player,field,amount)
                            delta=amount-old_value
                            if delta:
                                s.add(EconomyLedger(user_id=player.id,currency=field,amount=delta,reason='admin_set_all',reference_id=0))
                        await audit(s,c.from_user.id,'admin_set_all_'+field,0,f'{amount}; players={len(players)}')
                        player_ids=[player.id for player in players]
                        await s.commit()
                    admin_steps.pop(c.from_user.id,None)
                    notice=(f'🎁 <b>Администрация установила единый баланс!</b>\n\n'
                            f'Ваш новый баланс: <b>{amount:,} {currency} {emoji}</b>.')
                    delivered=0; failed=0
                    for player_id in player_ids:
                        try:
                            await c.bot.send_message(player_id,notice,parse_mode='HTML')
                            delivered+=1
                        except Exception:
                            failed+=1
                        if (delivered+failed)%25==0:
                            await asyncio.sleep(1)
                    await c.message.answer(f'✅ Баланс установлен всем игрокам.\nВалюта: {currency}\nНовое значение: {amount:,} {emoji}\nИгроков: {len(player_ids)}\nУведомлений доставлено: {delivered}\nНе доставлено: {failed}',reply_markup=admin_keyboard())
            await c.answer()
            return
        if action[1]=='contests':
            if len(action)>2 and action[2]=='create':
                admin_steps[c.from_user.id]={'kind':'contest_create','step':'places_count','data':{}}
                await c.message.answer('🎉 <b>СОЗДАНИЕ КОНКУРСА</b>\n\nСколько призовых мест будет в конкурсе? Введите число от 1 до 10.\n\nДля отмены: /canceladmin',parse_mode='HTML')
            elif len(action)>2 and action[2]=='cancel':
                admin_steps.pop(c.from_user.id,None)
                await c.message.answer('Создание конкурса отменено.',reply_markup=admin_keyboard())
            elif len(action)>3 and action[2]=='placeprize':
                state=admin_steps.get(c.from_user.id)
                if state and state.get('kind')=='contest_create':
                    data=state.setdefault('data',{})
                    prizes=data.setdefault('prizes',[])
                    expected_place=len(prizes)+1
                    if expected_place<=int(data.get('places',0)):
                        data['current_place']=expected_place
                        state['step']='place_prize_type'
                if not state or state.get('kind')!='contest_create' or state.get('step')!='place_prize_type':
                    await c.answer('Состояние создания конкурса потеряно. Запустите создание конкурса заново через админ-панель.',show_alert=True); return
                prize_type=action[3]
                if prize_type not in ('card','coins','gems','kosh_coins','bp_levels','premium'):
                    await c.answer('Неизвестный тип приза.',show_alert=True); return
                state['data']['current_prize_type']=prize_type
                state['step']='place_prize_value'
                place=state['data'].get('current_place',1)
                prompts={'card':'Выберите карточку по лиге, команде и игроку.',
                         'coins':'Введите количество монет.',
                         'gems':'Введите количество кристаллов.',
                         'kosh_coins':'Введите количество KOSH COINS.',
                         'bp_levels':'Введите количество уровней Battle Pass (от 1 до 100).',
}
                if prize_type=='premium':
                    prize={'place':int(place),'type':'premium','label':'🎟 Premium Battle Pass'}
                    data.setdefault('prizes',[]).append(prize)
                    if place<int(data.get('places',1)):
                        data['current_place']=int(place)+1; state['step']='place_prize_type'
                        kb=InlineKeyboardBuilder()
                        kb.button(text='🃏 Карточка',callback_data='adm:contests:placeprize:card')
                        kb.button(text='🪙 Монеты',callback_data='adm:contests:placeprize:coins')
                        kb.button(text='💎 Кристаллы',callback_data='adm:contests:placeprize:gems')
                        kb.button(text='💠 KOSH COINS',callback_data='adm:contests:placeprize:kosh_coins')
                        kb.button(text='⭐ Уровни Battle Pass',callback_data='adm:contests:placeprize:bp_levels')
                        kb.button(text='🎟 Premium Pass',callback_data='adm:contests:placeprize:premium')
                        kb.button(text='❌ Отмена',callback_data='adm:contests:cancel'); kb.adjust(1)
                        await c.message.answer(f'✅ Награда за {place} место: {prize["label"]}\n\n🏅 <b>НАГРАДА ЗА {int(place)+1} МЕСТО</b>\nВыберите тип награды:',parse_mode='HTML',reply_markup=kb.as_markup())
                    else:
                        state['step']='duration'
                        prize_lines='\n'.join(f"{p['place']} место — {html.escape(p['label'])}" for p in data['prizes'])
                        await c.message.answer(f'✅ Все призы настроены:\n{prize_lines}\n\n⏳ Теперь укажите длительность конкурса: например 30м, 2ч, 3д или 1д12ч.',parse_mode='HTML')
                    await c.answer(); return
                if prize_type=='card':
                    state['step']='cards'
                    kb=InlineKeyboardBuilder(); kb.button(text='🏒 КХЛ',callback_data='admcard:league:KHL'); kb.button(text='🇺🇸 НХЛ',callback_data='admcard:league:NHL'); kb.button(text='⭐ Легенды',callback_data='admcard:league:LEGENDS'); kb.button(text='🏆 Легенды КХЛ',callback_data='admcard:league:KHL_LEGENDS'); kb.button(text='💎 Эксклюзив',callback_data='admcard:league:EXCLUSIVE'); kb.button(text='🏒 Завершили карьеру',callback_data='admcard:league:RETIRED'); kb.button(text='🆓 НСА',callback_data='admcard:league:NFA'); kb.button(text='❌ Отмена',callback_data='admcard:cancel'); kb.adjust(1)
                    await c.message.answer(f"🎁 <b>Награда за {place} место</b>\nВыберите категорию карточки:\nДля отмены: /canceladmin",parse_mode='HTML',reply_markup=kb.as_markup())
                else:
                    await c.message.answer(f"🎁 <b>Награда за {place} место</b>\n{prompts[prize_type]}\nДля отмены: /canceladmin",parse_mode='HTML')
            elif len(action)>2 and action[2]=='history':
                async with Session() as s:
                    rows=(await s.scalars(select(AppSetting).where(
                        AppSetting.setting_key.like('contest_history:%')
                    ).order_by(desc(AppSetting.setting_key)).limit(30))).all()
                kb=InlineKeyboardBuilder(); lines=['📚 <b>ИСТОРИЯ КОНКУРСОВ</b>','Выберите конкурс:']
                for row in rows:
                    try: data=json.loads(row.setting_value or '{}')
                    except Exception: continue
                    cid=str(data.get('contest_id') or '')
                    if not cid: continue
                    status='🟢' if data.get('status')=='active' else '🏁'
                    prize=data.get('reward_label') or data.get('prize') or 'Приз'
                    lines.append(f"\n{status} {html.escape(str(prize))} · {len(data.get('participants',[]))} уч. · #{cid}")
                    kb.button(text=f"{status} {str(prize)[:30]} · #{cid}",callback_data=f'adm:contests:detail:{cid}')
                if not rows: lines.append('\nКонкурсов пока нет.')
                kb.button(text='➕ Создать конкурс',callback_data='adm:contests:create')
                kb.button(text='⬅️ В админ-панель',callback_data='adm:home'); kb.adjust(1)
                await c.message.answer('\n'.join(lines)[:3900],reply_markup=kb.as_markup(),parse_mode='HTML')
            elif len(action)>3 and action[2]=='participants':
                cid=action[3]
                page=max(0,int(action[4])) if len(action)>4 else 0
                page_size=20
                async with Session() as sdb:
                    row=await sdb.get(AppSetting,f'contest_history:{cid}')
                    if not row:
                        await c.answer('Конкурс не найден.',show_alert=True); return
                    data=json.loads(row.setting_value or '{}')
                    ids=list(dict.fromkeys(int(x) for x in data.get('participants',[])))
                    total=len(ids)
                    page_count=max(1,(total+page_size-1)//page_size)
                    page=min(page,page_count-1)
                    page_ids=ids[page*page_size:(page+1)*page_size]
                    users=(await sdb.scalars(select(User).where(User.id.in_(page_ids)))).all() if page_ids else []
                    users_by_id={u.id:u for u in users}
                lines=[f'👥 <b>УЧАСТНИКИ КОНКУРСА #{html.escape(cid)}</b>',f'Всего участников: <b>{total}</b>',f'Страница {page+1}/{page_count}','']
                for index,uid in enumerate(page_ids,page*page_size+1):
                    user=users_by_id.get(uid)
                    nickname=(' '.join(x for x in (user.first_name,user.last_name) if x).strip() if user else '') or 'Игрок'
                    username=('@'+user.username if user and user.username else 'нет username')
                    lines.append(f'{index}. {html.escape(username)} · {html.escape(nickname)} · ID <code>{uid}</code>')
                if not page_ids:
                    lines.append('Участников пока нет.')
                kb=InlineKeyboardBuilder()
                if page>0: kb.button(text='⬅️ Назад',callback_data=f'adm:contests:participants:{cid}:{page-1}')
                if page+1<page_count: kb.button(text='Вперёд ➡️',callback_data=f'adm:contests:participants:{cid}:{page+1}')
                kb.button(text='⬅️ К конкурсу',callback_data=f'adm:contests:detail:{cid}')
                kb.button(text='⬅️ К истории',callback_data='adm:contests:history')
                kb.adjust(2,1,1)
                await c.message.answer('\n'.join(lines)[:3900],reply_markup=kb.as_markup(),parse_mode='HTML')
            elif len(action)>3 and action[2]=='delete':
                cid=action[3]
                async with Session() as sdb:
                    row=await sdb.get(AppSetting,f'contest_history:{cid}')
                    if not row:
                        await c.answer('Конкурс не найден.',show_alert=True); return
                    data=json.loads(row.setting_value or '{}')
                    if data.get('status')=='active':
                        await c.answer('Удалять можно только завершённые конкурсы.',show_alert=True); return
                kb=InlineKeyboardBuilder()
                kb.button(text='🗑 Да, удалить историю',callback_data=f'adm:contests:delete_confirm:{cid}')
                kb.button(text='Отмена',callback_data=f'adm:contests:detail:{cid}')
                kb.adjust(1)
                await c.message.answer(f'⚠️ <b>Удалить историю конкурса #{html.escape(cid)}?</b>\n\nБудут удалены запись конкурса, список участников и результаты. Начисленные игрокам награды и их аккаунты не изменятся. Действие необратимо.',reply_markup=kb.as_markup(),parse_mode='HTML')
            elif len(action)>3 and action[2]=='delete_confirm':
                cid=action[3]
                async with Session() as sdb:
                    row=await sdb.get(AppSetting,f'contest_history:{cid}')
                    if not row:
                        await c.answer('История уже удалена или конкурс не найден.',show_alert=True); return
                    data=json.loads(row.setting_value or '{}')
                    if data.get('status')=='active':
                        await c.answer('Удалять можно только завершённые конкурсы.',show_alert=True); return
                    await sdb.delete(row)
                    await audit(sdb,c.from_user.id,'contest_history_delete',int(cid) if cid.isdigit() else 0,f"participants={len(data.get('participants',[]))}")
                    await sdb.commit()
                await c.answer('История конкурса удалена.')
                kb=InlineKeyboardBuilder()
                kb.button(text='📚 К истории конкурсов',callback_data='adm:contests:history')
                kb.button(text='⬅️ В админ-панель',callback_data='adm:home')
                kb.adjust(1)
                await c.message.answer(f'🗑 История конкурса #{html.escape(cid)} удалена. Награды и данные игроков сохранены.',reply_markup=kb.as_markup())
            elif len(action)>3 and action[2]=='detail':
                cid=action[3]
                async with Session() as s:
                    row=await s.get(AppSetting,f'contest_history:{cid}')
                    if not row:
                        await c.answer('Конкурс не найден.',show_alert=True); return
                    data=json.loads(row.setting_value or '{}')
                    ids=list(dict.fromkeys(int(x) for x in data.get('participants',[])))
                    winners=data.get('winners') or []
                    lookup=set(ids+[int(x.get('user_id',0)) for x in winners])
                    users=(await s.scalars(select(User).where(User.id.in_(lookup)))).all() if lookup else []
                    names={u.id:{'nickname':(' '.join(x for x in (u.first_name,u.last_name) if x).strip() or (('@'+u.username) if u.username else 'Игрок')),
                        'username':('@'+u.username if u.username else 'нет username')} for u in users}
                fmt=lambda value: format_msk(datetime.fromisoformat(value)) if value else '—'
                status='🟢 Приём участников' if data.get('status')=='active' else '🏁 Завершён'
                prizes=data.get('prizes') or [{'place':1,'label':data.get('reward_label') or data.get('prize') or '—'}]
                prize_lines=[f"{int(p.get('place',idx+1))} место — {html.escape(str(p.get('label','Приз')))}" for idx,p in enumerate(prizes)]
                lines=['🎉 <b>ИНФОРМАЦИЯ О КОНКУРСЕ</b>',f"Статус: {status}",
                    f"Создан: {fmt(data.get('created_at'))} МСК",
                    f"Создал: {html.escape(str(data.get('admin_name') or data.get('admin_id') or '—'))} · ID <code>{data.get('admin_id','—')}</code>",
                    f"Окончание: {fmt(data.get('ends_at'))} МСК",f"Участников: <b>{len(ids)}</b>",
                    '<b>НАГРАДЫ ПО МЕСТАМ</b>']+prize_lines
                lines += ['', '<b>ПРИЗОВЫЕ МЕСТА</b>']
                if winners:
                    for win in winners:
                        uid=int(win.get('user_id',0))
                        reward=next((p.get('label') for p in prizes if int(p.get('place',0))==int(win.get('place',0))),None)
                        person=names.get(uid,{'nickname':'Игрок','username':'нет username'})
                        lines.append(f"{win.get('place')}. {html.escape(person['username'])} · {html.escape(person['nickname'])} · ID <code>{uid}</code>"+(f" — {html.escape(str(reward))}" if reward else ''))
                elif data.get('status')=='active': lines.append('Победители будут выбраны автоматически после окончания.')
                else: lines.append('Победителей нет — никто не участвовал.')
                kb=InlineKeyboardBuilder()
                kb.button(text=f'👥 Посмотреть участников ({len(ids)})',callback_data=f'adm:contests:participants:{cid}:0')
                kb.button(text='⬅️ К истории конкурсов',callback_data='adm:contests:history')
                if data.get('status')!='active':
                    kb.button(text='🗑 Удалить историю конкурса',callback_data=f'adm:contests:delete:{cid}')
                kb.button(text='⬅️ В админ-панель',callback_data='adm:home'); kb.adjust(1)
                await c.message.answer('\n'.join(lines)[:3900],reply_markup=kb.as_markup(),parse_mode='HTML')
            else:
                kb=InlineKeyboardBuilder()
                kb.button(text='➕ Создать конкурс',callback_data='adm:contests:create')
                kb.button(text='📚 История конкурсов',callback_data='adm:contests:history')
                kb.button(text='⬅️ В админ-панель',callback_data='adm:home'); kb.adjust(1)
                await c.message.answer('🎉 <b>КОНКУРСЫ</b>\n\nВыберите приз, укажите длительность и количество победителей. Бот объявит конкурс игрокам, примет сообщения «Участвую» и автоматически выдаст призы после завершения.',reply_markup=kb.as_markup(),parse_mode='HTML')
        elif action[1]=='bans':
            kb=InlineKeyboardBuilder()
            kb.button(text='🚫 Заблокировать игрока',callback_data='adm:wiz:ban')
            kb.button(text='📋 Список заблокированных',callback_data='adm:banned')
            kb.button(text='🎲 Раздать имущество забаненного',callback_data='adm:wiz:banloot')
            kb.button(text='📊 История и статус раздач',callback_data='adm:giveaways')
            kb.button(text='🗑 Удалить данные игрока',callback_data='adm:wiz:deleteuser')
            kb.button(text='⬅️ Назад в админ-панель',callback_data='adm:home'); kb.adjust(1)
            await c.message.answer('🚫 <b>УПРАВЛЕНИЕ БАНАМИ</b>\n\nВыберите действие. Здесь собраны блокировка, список забаненных, раздача их имущества и удаление игровых данных.',reply_markup=kb.as_markup(),parse_mode='HTML')
        elif action[1]=='broadcast':
            if len(action)>2 and action[2]=='send':
                state=_broadcast_drafts.get(c.from_user.id)
                if not state or state.get('stage')!='ready':
                    await c.answer('Нет подготовленной рассылки.',show_alert=True); return
                state['stage']='sending'
                await c.answer('Рассылка запущена в фоне.')
                asyncio.create_task(run_admin_broadcast(
                    c.bot,c.from_user.id,
                    copy_source=(state['chat_id'],state['message_id'])
                ))
                await c.message.answer('📢 Рассылка выполняется в фоне. Вы можете продолжать пользоваться админ-панелью; отчёт о доставке придёт отдельным сообщением.')
                return
            if len(action)>2 and action[2]=='cancel':
                _broadcast_drafts.pop(c.from_user.id,None)
                await c.message.answer('Рассылка отменена.',reply_markup=admin_keyboard())
                await c.answer()
                return
            _broadcast_drafts[c.from_user.id]={'stage':'message'}
            kb=InlineKeyboardBuilder()
            kb.button(text='❌ Отмена',callback_data='adm:broadcast:cancel')
            await c.message.answer(
                '📢 <b>РАССЫЛКА ИГРОКАМ</b>\n\n'
                'Отправьте следующим сообщением текст, фото, видео или другой материал. '
                'Бот покажет количество получателей и попросит подтверждение перед отправкой.\n'
                'Для отмены нажмите кнопку ниже.',
                parse_mode='HTML',reply_markup=kb.as_markup()
            )
        elif action[1]=='giveaways':
            # Acknowledge the Telegram callback immediately so the button does not appear stuck
            # while the history records and participant details are loaded from PostgreSQL.
            await c.answer('Загружаю историю…')
            if len(action)>2 and action[2]=='detail':
                giveaway_id=action[3] if len(action)>3 else ''
                async with Session() as s:
                    item=await s.get(AppSetting,f'ban_loot_giveaway_history:{giveaway_id}')
                    if not item:
                        await c.message.answer('Раздача не найдена.'); return
                    try: data=json.loads(item.setting_value or '{}')
                    except Exception: data={}
                    participant_ids=list(dict.fromkeys(data.get('participants',[])))
                    result=data.get('result') if isinstance(data.get('result'),dict) else {}
                    all_ids=set(int(x) for x in participant_ids)
                    all_ids.update(int(x) for x in result.get('card_wins',{}))
                    all_ids.update(int(x) for x in result.get('currency_wins',{}))
                    users=(await s.scalars(select(User).where(User.id.in_(all_ids)))).all() if all_ids else []
                    user_names={u.id:(' '.join(x for x in (u.first_name,u.last_name) if x).strip() or (('@'+u.username) if u.username else str(u.id))) for u in users}
                fmt=lambda value: format_msk(datetime.fromisoformat(value)) if value else '—'
                status={'registration':'🟢 Регистрация идёт','drawing':'🟡 Распределение','finished':'✅ Завершена'}.get(data.get('status'),'—')
                lines=['🎲 <b>ПОДРОБНОСТИ РАЗДАЧИ</b>',f'ID: <code>{html.escape(giveaway_id)}</code>',
                    f'Статус: {status}',f'Начало: {fmt(data.get("started_at"))} МСК',
                    f'Плановое окончание: {fmt(data.get("ends_at"))} МСК',
                    f'Фактическое окончание: {fmt(data.get("finished_at"))} МСК',
                    f'Зарегистрировано: <b>{len(participant_ids)}</b>',
                    f'Забаненный игрок ID: <code>{data.get("banned_user_id","—")}</code>',
                    f'Администратор ID: <code>{data.get("admin_id","—")}</code>']
                if isinstance(data.get('result'),dict):
                    lines += ['', '<b>ИТОГИ</b>',f'Карточек распределено: {result.get("cards",0)}',
                        f'Монет: {result.get("coins",0)} 🪙',f'Алмазов: {result.get("gems",0)} 💎']
                    card_wins=result.get('card_wins',{})
                    if card_wins:
                        lines += ['', '<b>КТО КАКИЕ КАРТОЧКИ ВЫИГРАЛ</b>']
                        for uid,won_cards in card_wins.items():
                            lines.append(f'\n👤 {html.escape(user_names.get(int(uid),str(uid)))} · ID <code>{uid}</code>')
                            if isinstance(won_cards,list):
                                for card in won_cards:
                                    lines.append(f'  🃏 {html.escape(str(card.get("player_name","Карточка")))} · {html.escape(str(card.get("club","—")))} · {html.escape(str(card.get("position","—")))} · OVR {card.get("ovr","—")} · {html.escape(str(card.get("rarity","—")))}')
                            else:
                                lines.append(f'  🃏 Карточек: {won_cards} · названия в старой записи не сохранялись')
                    currency_wins=result.get('currency_wins',{})
                    if currency_wins:
                        lines += ['', '<b>ПОЛУЧЕННАЯ ВАЛЮТА</b>']
                        for uid,amounts in currency_wins.items():
                            lines.append(f'👤 {html.escape(user_names.get(int(uid),str(uid)))} · ID <code>{uid}</code>: {html.escape(", ".join(map(str,amounts)))}')
                elif data.get('result')=='no_participants':
                    lines += ['', 'Участников не было — имущество осталось у владельца.']
                kb=InlineKeyboardBuilder()
                kb.button(text='⬅️ К списку раздач',callback_data='adm:giveaways')
                if data.get('status')=='finished':
                    kb.button(text='🗑 Удалить историю раздачи',callback_data=f'adm:giveaways:delete:{giveaway_id}')
                kb.button(text='⬅️ В админ-меню',callback_data='adm:home'); kb.adjust(1)
                await c.message.answer('\n'.join(lines)[:4000],reply_markup=kb.as_markup(),parse_mode='HTML')
            elif len(action)>2 and action[2]=='delete':
                giveaway_id=action[3] if len(action)>3 else ''
                async with Session() as s:
                    item=await s.get(AppSetting,f'ban_loot_giveaway_history:{giveaway_id}')
                    if not item:
                        await c.answer('История уже удалена.',show_alert=True); return
                    data=json.loads(item.setting_value or '{}')
                    if data.get('status')!='finished':
                        await c.answer('Удалять можно только завершённую раздачу.',show_alert=True); return
                kb=InlineKeyboardBuilder(); kb.button(text='⚠️ Да, удалить',callback_data=f'adm:giveaways:delete_confirm:{giveaway_id}'); kb.button(text='Отмена',callback_data=f'adm:giveaways:detail:{giveaway_id}'); kb.adjust(1)
                await c.message.answer(f'Удалить историю раздачи {html.escape(giveaway_id)}? Уже выданные карточки и валюта останутся у игроков.',reply_markup=kb.as_markup())
                return
            elif len(action)>2 and action[2]=='delete_confirm':
                giveaway_id=action[3] if len(action)>3 else ''
                async with Session() as s:
                    item=await s.get(AppSetting,f'ban_loot_giveaway_history:{giveaway_id}')
                    if not item:
                        await c.answer('История уже удалена.',show_alert=True); return
                    data=json.loads(item.setting_value or '{}')
                    if data.get('status')!='finished':
                        await c.answer('Удалять можно только завершённую раздачу.',show_alert=True); return
                    await s.delete(item)
                    await audit(s,c.from_user.id,'giveaway_history_delete',0,giveaway_id)
                    await s.commit()
                await c.answer('История раздачи удалена.')
                kb=InlineKeyboardBuilder(); kb.button(text='📊 К истории раздач',callback_data='adm:giveaways'); kb.button(text='⬅️ В админ-панель',callback_data='adm:home'); kb.adjust(1)
                await c.message.answer(f'🗑 История раздачи {html.escape(giveaway_id)} удалена. Выданные награды сохранены.',reply_markup=kb.as_markup())
                return
                # Giveaway IDs are millisecond timestamps, so the key itself
                # provides a chronological order and can use the primary-key index.
                history_prefix='ban_loot_giveaway_history:'
                rows=(await s.scalars(
                    select(AppSetting).where(
                        AppSetting.setting_key >= history_prefix,
                        AppSetting.setting_key < history_prefix + '\uffff'
                    ).order_by(desc(AppSetting.setting_key)).limit(20)
                )).all()
                current_setting=await s.get(AppSetting,'ban_loot_giveaway')
                current={}
                if current_setting and current_setting.setting_value:
                    try: current=json.loads(current_setting.setting_value)
                    except Exception: current={}
            entries=[]
            for item in rows:
                try: data=json.loads(item.setting_value or '{}')
                except Exception: continue
                if data.get('giveaway_id'): entries.append(data)
            if current.get('giveaway_id') and all(x.get('giveaway_id')!=current.get('giveaway_id') for x in entries):
                entries.insert(0,current)
            kb=InlineKeyboardBuilder()
            lines=['📊 <b>ИСТОРИЯ РАЗДАЧ</b>','Выберите раздачу, чтобы открыть подробную информацию:']
            for data in entries[:20]:
                gid=str(data.get('giveaway_id'))
                started=data.get('started_at')
                date_label=format_msk(datetime.fromisoformat(started)) if started else 'Дата неизвестна'
                result=data.get('result') if isinstance(data.get('result'),dict) else {}
                count=len(set(data.get('participants',[])))
                status='🟢' if data.get('status')=='registration' else ('✅' if data.get('status')=='finished' else '🟡')
                lines.append(f'\n{status} {date_label} · {count} участн. · {result.get("cards",0)} карт.')
                kb.button(text=f'{status} {date_label} · {count} уч.',callback_data=f'adm:giveaways:detail:{gid}')
            if not entries:
                lines += ['', 'Раздач пока нет.']
            kb.button(text='⬅️ В управление банами',callback_data='adm:bans'); kb.adjust(1)
            await c.message.answer('\n'.join(lines)[:3900],reply_markup=kb.as_markup(),parse_mode='HTML')
        elif action[1]=='banned':
            async with Session() as s:
                users=(await s.scalars(select(User).where(User.is_banned.is_(True)).order_by(User.id))).all()
            if not users:
                await c.message.answer('🚫 Заблокированных игроков нет.',reply_markup=admin_back_keyboard()); return
            lines=['🚫 <b>ЗАБЛОКИРОВАННЫЕ ИГРОКИ</b>']; kb=InlineKeyboardBuilder()
            for u in users:
                name=' '.join(x for x in (u.first_name,u.last_name) if x).strip() or 'Игрок'
                username='@'+u.username if u.username else 'нет username'
                remaining='Бессрочно' if not u.ban_until else auction_countdown(u.ban_until.replace(tzinfo=timezone.utc) if u.ban_until.tzinfo is None else u.ban_until)
                lines.append(f'\n👤 {html.escape(name)} · ID <code>{u.id}</code>\nTelegram: {html.escape(username)}\nПричина: {html.escape(u.ban_reason or "не указана")}\nДо окончания: {remaining}')
                kb.button(text=f'🔓 Разбанить {u.id}',callback_data=f'admin_unban:{u.id}')
            kb.button(text='⬅️ В админ-меню',callback_data='adm:home'); kb.adjust(1)
            await c.message.answer('\n'.join(lines),reply_markup=kb.as_markup(),parse_mode='HTML')
        elif action[1]=='stats':
            async with Session() as s:
                total=await s.scalar(select(func.count(User.id))) or 0
                banned=await s.scalar(select(func.count(User.id)).where(User.is_banned.is_(True))) or 0
                cards=await s.scalar(select(func.count(Card.id))) or 0
                matches=await s.scalar(select(func.count(Match.id))) or 0
                active=await s.scalar(select(func.count(Match.id)).where(Match.status.in_(['queued','searching','running','challenge']))) or 0
                listings=await s.scalar(select(func.count(MarketListing.id)).where(MarketListing.status=='active')) or 0
                coins=await s.scalar(select(func.coalesce(func.sum(User.coins),0))) or 0
                gems=await s.scalar(select(func.coalesce(func.sum(User.gems),0))) or 0
            await c.message.answer(f'📊 СТАТИСТИКА БОТА\n👥 Игроков: {total}\n🚫 Заблокировано: {banned}\n🃏 Шаблонов карточек: {cards}\n🏒 Всего матчей: {matches}\n🔥 Активных матчей: {active}\n🏪 Активных лотов: {listings}\n🪙 Монет в экономике: {coins}\n💎 Алмазов в экономике: {gems}',reply_markup=admin_back_keyboard())
        elif action[1]=='players':
            page=max(0,int(action[2])) if len(action)>2 else 0
            page_size=5
            async with Session() as session:
                total=await session.scalar(select(func.count(User.id))) or 0
                pages=max(1,(total+page_size-1)//page_size)
                page=min(page,pages-1)
                rows=(await session.scalars(
                    select(User).order_by(desc(User.rating),desc(User.games),User.id)
                    .offset(page*page_size).limit(page_size)
                )).all()
                user_ids=[u.id for u in rows]
                avg_rows={}
                last_rows={}
                if user_ids:
                    averages=(await session.execute(
                        select(OwnedCard.user_id,func.avg(Card.ovr))
                        .join(Card,Card.id==OwnedCard.card_id)
                        .where(OwnedCard.user_id.in_(user_ids),OwnedCard.slot!='')
                        .group_by(OwnedCard.user_id)
                    )).all()
                    avg_rows={uid:avg for uid,avg in averages}
                    for uid in user_ids:
                        last=await session.scalar(
                            select(Match).where(
                                Match.status=='completed',
                                or_(Match.home_user_id==uid,Match.away_user_id==uid)
                            ).order_by(Match.id.desc()).limit(1)
                        )
                        if last:
                            last_rows[uid]=last
            lines=[f'👥 СПИСОК ИГРОКОВ · страница {page+1}/{pages} · всего {total}',
                   'Сортировка: рейтинг и количество матчей. По 5 игроков на странице.']
            from html import escape
            for u in rows:
                avg_team=avg_rows.get(u.id)
                avg_text=f'{float(avg_team):.1f} OVR' if avg_team is not None else 'состав не собран'
                display_name=escape(u.first_name or (f'@{u.username}' if u.username else 'Без имени'))
                last=last_rows.get(u.id)
                if last:
                    own=last.home_score if last.home_user_id==u.id else last.away_score
                    opp=last.away_score if last.home_user_id==u.id else last.home_score
                    last_text=f'#{last.id} · {own}:{opp}'
                else:
                    last_text='ещё не играл'
                lines.append(f'\n👤 {display_name}'+(f' · @{escape(u.username)}' if u.username else '')+
                    f'\n🆔 ID: <code>{u.id}</code>\n⭐ {u.rating} · {league_for_rating(u.rating)}'
                    f'\n🏒 Состав: {avg_text}\nПоследний матч: {last_text}'+(' · 🚫 Бан' if u.is_banned else ''))
            if not rows:
                lines.append('Игроков пока нет.')
            kb=InlineKeyboardBuilder()
            if page>0:
                kb.button(text='⬅️ Назад',callback_data=f'adm:players:{page-1}')
            if page+1<pages:
                kb.button(text='Вперёд ➡️',callback_data=f'adm:players:{page+1}')
            kb.button(text='⬅️ В админ-меню',callback_data='adm:home')
            # Pagination controls share a row; navigation back is always isolated below.
            kb.adjust(2,1)
            text='\n'.join(lines)
            try:
                await c.message.edit_text(text,reply_markup=kb.as_markup(),parse_mode='HTML')
            except Exception:
                await c.message.answer(text,reply_markup=kb.as_markup(),parse_mode='HTML')
        elif action[1]=='match_history':
            kb=InlineKeyboardBuilder(); kb.button(text='🗑 Очистить историю всех матчей',callback_data='adm_match_clear_confirm'); kb.button(text='⬅️ В админ-меню',callback_data='adm:home'); kb.adjust(1)
            await c.message.answer('🏒 История матчей администратора\nВведите /matchinfo НОМЕР_МАТЧА, например /matchinfo 1.\nНумерация матчей начинается с 1 и увеличивается автоматически.',reply_markup=kb.as_markup())
        elif action[1]=='trade_history':
            if len(action)>2 and action[2]=='clear':
                kb=InlineKeyboardBuilder()
                kb.button(text='⚠️ Да, удалить завершённые обмены',callback_data='adm:trade_history:clear_confirm')
                kb.button(text='Отмена',callback_data='adm:trade_history'); kb.adjust(1)
                await c.message.answer('Удалить все завершённые, отменённые и просроченные обмены из истории? Незавершённые предложения и имущество игроков останутся без изменений.',reply_markup=kb.as_markup())
            elif len(action)>2 and action[2]=='clear_confirm':
                async with Session() as s:
                    result=await s.execute(delete(TradeOffer).where(TradeOffer.status!='pending'))
                    removed=max(0,int(result.rowcount or 0))
                    await audit(s,c.from_user.id,'trade_history_clear',0,f'removed={removed}')
                    await s.commit()
                await c.answer(f'Удалено обменов: {removed}.')
                await c.message.answer(f'🗑 Удалено записей обменов: {removed}. Активные предложения сохранены.',reply_markup=admin_back_keyboard())
            else:
                kb=InlineKeyboardBuilder()
                kb.button(text='🗑 Очистить завершённые обмены',callback_data='adm:trade_history:clear')
                kb.button(text='⬅️ В админ-меню',callback_data='adm:home'); kb.adjust(1)
                await c.message.answer('🔁 История обменов администратора\nВведите /tradeinfo НОМЕР_ОБМЕНА, например /tradeinfo 3.',reply_markup=kb.as_markup())
        elif action[1]=='wiz':
            kind=action[2]
            admin_steps[c.from_user.id]={'kind':kind,'step':'user'}
            prompt={'givecoins':'💰 Введите Telegram ID игрока. Баланс монет будет изменён на указанную сумму.','givegems':'💎 Введите Telegram ID игрока. Баланс алмазов будет изменён на указанную сумму.','givekoshcoins':'💠 Введите Telegram ID игрока. Баланс KOSH COINS будет изменён на указанную сумму.','givecard':'🃏 Введите числовой Telegram ID игрока, которому нужно выдать карточку.','givepremium':'🎟 Введите Telegram ID игрока, которому нужно выдать Premium Pass.','givebpxp':'⭐ Введите Telegram ID игрока, которому нужно начислить уровни Battle Pass.','ban':'🚫 Введите Telegram ID игрока, которого нужно заблокировать. Далее укажите причину и срок.', 'banloot':'🎲 Введите Telegram ID забаненного игрока, имущество которого раздать случайным игрокам.', 'deleteuser':'🗑 Введите Telegram ID игрока, чьи данные нужно полностью удалить.'}.get(kind,'Неизвестное действие.')
            await c.message.answer(prompt+'\n'+('Шаг 1 из 3.' if kind=='ban' else 'Шаг 1 из 1.' if kind in ('banloot','deleteuser') else 'Шаг 1 из 4.' if kind=='givecard' else 'Шаг 1 из 2.')+' Отмена: /canceladmin')
        elif action[1]=='tournaments':
            async with Session() as s:
                rows=(await s.scalars(select(DailyTournament).order_by(DailyTournament.id.desc()).limit(10))).all()
            lines=['🏆 УПРАВЛЕНИЕ ТУРНИРАМИ','Запуск и завершение турниров выполняются администраторами. Автоматического завершения по времени нет. Название можно изменить в любой момент.','\nПоследние турниры:']
            kb=InlineKeyboardBuilder()
            for t in rows:
                lines.append(f"\n{t.title or 'Без названия'} · {'🟢 идёт' if t.status=='open' else ('🏁 завершён' if t.rewarded_at else ('🚫 отменён' if t.status=='cancelled' else '⚪ не запущен'))} · ID {t.id}")
                kb.button(text=f"{'🟢' if t.status=='open' else '🔴'} {t.title or ('Турнир #'+str(t.id))}",callback_data=f'adm:tournament_view:{t.id}')
            kb.button(text='🎁 Награды за места',callback_data='adm:tournament_prizes')
            kb.button(text='➕ Создать новый турнир',callback_data='adm:tournament_date')
            kb.button(text='⬅️ Назад',callback_data='adm:home'); kb.adjust(1)
            await c.message.answer('\n'.join(lines),reply_markup=kb.as_markup())
        elif action[1]=='tournament_prizes':
            defaults={1:(10000,20),2:(7000,15),3:(5000,10),4:(3000,7),5:(2000,5)}
            async with Session() as s:
                lines=['🎁 НАГРАДЫ ТУРНИРА']
                kb=InlineKeyboardBuilder()
                for place,(coins,gems) in defaults.items():
                    cfg=await s.get(TournamentPrizeConfig,place)
                    coins,gems=(cfg.coins,cfg.gems) if cfg else (coins,gems)
                    lines.append(f'{place} место — {coins} 🪙 + {gems} 💎')
                    kb.button(text=f'✏️ Изменить {place} место',callback_data=f'adm:tournament_prize:{place}')
            kb.button(text='⬅️ К турнирам',callback_data='adm:tournaments'); kb.adjust(1)
            await c.message.answer('\n'.join(lines)+'\n\nВыберите место для изменения награды:',reply_markup=kb.as_markup())
        elif action[1]=='tournament_prize':
            place=int(action[2])
            if place<1 or place>5:
                await c.answer('Можно настроить места с 1-го по 5-е.',show_alert=True); return
            admin_steps[c.from_user.id]={'kind':'tournament_prize','step':'amounts','place':place}
            await c.message.answer(f'Введите награду за {place} место в формате: МОНЕТЫ АЛМАЗЫ. Например: 12000 25. Отмена: /canceladmin')
        elif action[1]=='tournament_date':
            admin_steps[c.from_user.id]={'kind':'tournament','step':'date'}
            await c.message.answer('➕ СОЗДАНИЕ ТУРНИРА\nВведите название нового турнира (до 100 символов). Турнир не привязан к календарной дате.\nШаг 1 из 2. Отмена: /canceladmin')
        elif action[1]=='tournament_view':
            tid=int(action[2])
            async with Session() as s:
                t=await s.get(DailyTournament,tid)
                count=await s.scalar(select(func.count(TournamentEntry.id)).where(TournamentEntry.tournament_id==tid,TournamentEntry.games>0)) if t else 0
            if not t:
                await c.answer('Турнир не найден.',show_alert=True); return
            kb=InlineKeyboardBuilder()
            if t.status=='open': kb.button(text='🔴 Завершить турнир',callback_data=f'adm:tournament_finish:{tid}')
            else:
                kb.button(text='🟢 Открыть турнир',callback_data=f'adm:tournament_start:{tid}')
                if not t.rewarded_at and t.status!='cancelled': kb.button(text='🎁 Начислить награды',callback_data=f'adm:tournament_reward:{tid}')
            kb.button(text='✏️ Изменить название',callback_data=f'adm:tournament_rename:{tid}')
            
            kb.button(text='🗑 Удалить турнир',callback_data=f'adm:tournament_delete:{tid}')
            kb.button(text='⬅️ К списку',callback_data='adm:tournaments'); kb.adjust(1)
            await c.message.answer(f'🏆 {t.title or "Без названия"}\nСтатус: {"🟢 идёт, приём участников открыт" if t.status=="open" else ("🏁 завершён" if t.rewarded_at else ("🚫 отменён" if t.status=="cancelled" else "⚪ не запущен / закрыт"))}\nУчастников: {count}\nID: {tid}\n\nВыберите действие:',reply_markup=kb.as_markup())
        elif action[1]=='tournament_end':
            tid=int(action[2])
            async with Session() as s:
                t=await s.get(DailyTournament,tid)
            if not t or t.status!='open':
                await c.answer('Можно менять срок только у открытого турнира.',show_alert=True); return
            admin_steps[c.from_user.id]={'kind':'tournament_end','step':'datetime','tournament_id':tid}
            current=format_msk(t.ends_at) if t.ends_at else 'не задан (по умолчанию до конца дня)'
            await c.message.answer(f'Введите новую дату и время окончания по Москве в формате ГГГГ-ММ-ДД ЧЧ:ММ. Сейчас: {current}. Отмена: /canceladmin')
        elif action[1]=='tournament_rename':
            tid=int(action[2])
            async with Session() as s:
                t=await s.get(DailyTournament,tid)
            if not t:
                await c.answer('Турнир не найден.',show_alert=True); return
            admin_steps[c.from_user.id]={'kind':'tournament_rename','step':'title','tournament_id':tid}
            await c.message.answer(f'Введите новое название турнира (до 100 символов). Сейчас: {t.title or "Без названия"}. Название можно изменить и после автоматического запуска. Отмена: /canceladmin')
        elif action[1]=='tournament_delete':
            tid=int(action[2])
            async with Session() as s:
                t=await s.get(DailyTournament,tid)
                if not t:
                    await c.answer('Турнир не найден.',show_alert=True); return
                count=await s.scalar(select(func.count(TournamentEntry.id)).where(TournamentEntry.tournament_id==tid)) or 0
            kb=InlineKeyboardBuilder()
            kb.button(text='⚠️ Да, удалить',callback_data=f'adm:tournament_delete_apply:{tid}')
            kb.button(text='❌ Отмена',callback_data=f'adm:tournament_view:{tid}'); kb.adjust(1)
            await c.message.answer(f'Удалить турнир «{t.title or "Без названия"}»? Будут удалены сведения о турнире и {count} записей участников. Уже начисленные награды с балансов не списываются.',reply_markup=kb.as_markup())
        elif action[1]=='tournament_delete_apply':
            tid=int(action[2])
            async with Session() as s:
                t=await s.get(DailyTournament,tid)
                if not t:
                    await c.answer('Турнир уже удалён.',show_alert=True); return
                # Remove both individual and clan standings before deleting the parent row.
                await s.execute(ClanTournamentEntry.__table__.delete().where(ClanTournamentEntry.tournament_id==tid))
                await s.execute(TournamentEntry.__table__.delete().where(TournamentEntry.tournament_id==tid))
                await audit(s,c.from_user.id,'tournament_deleted',tid,str(t.title))
                await s.delete(t)
                await s.commit()
            await c.answer('Турнир удалён.')
            await c.message.answer('🗑 Турнир, личные и клановые результаты удалены. Ранее начисленные награды не изменены.',reply_markup=admin_back_keyboard())
        elif action[1] in ('tournament_start','tournament_finish','tournament_reward'):
            tid=int(action[2]); mode='open' if action[1]=='tournament_start' else 'closed'
            async with Session() as s:
                t=await s.get(DailyTournament,tid)
                if not t:
                    await c.answer('Турнир не найден.',show_alert=True); return
                if t.status==mode and not (mode=='closed' and action[1]=='tournament_reward' and not t.rewarded_at):
                    await c.answer('Турнир уже в этом статусе.',show_alert=True); return
                admin_steps[c.from_user.id]={'kind':'tournament_confirm','step':'confirm','tournament_id':tid,'mode':mode}
            kb=InlineKeyboardBuilder()
            kb.button(text='✅ Подтвердить',callback_data=f'adm:tournament_apply:{tid}:{mode}')
            kb.button(text='❌ Отмена',callback_data='adm:tournaments'); kb.adjust(1)
            await c.message.answer(f"Подтвердите {'запуск турнира и открытие приёма участников' if mode=='open' else 'завершение турнира и подведение итогов'}.",reply_markup=kb.as_markup())
        elif action[1]=='tournament_apply' and action[3]=='closed':
            tid=int(action[2])
            from .worker import finalize_daily_tournament
            async with Session() as s:
                t=await s.get(DailyTournament,tid)
                if not t:
                    await c.answer('Турнир уже удалён.',show_alert=True); return
                title=t.title or 'Без названия'
                await audit(s,c.from_user.id,'tournament_early_finish',tid,str(t.title))
                await finalize_daily_tournament(s,t,c.bot,c.from_user.id)
            admin_steps.pop(c.from_user.id,None)
            await c.message.answer(f'🏁 Турнир «{title}» завершён. Итоговая таблица отправлена участникам, награды начислены. Запись турнира сохранена в админ-панели со статусом «завершён».',reply_markup=admin_back_keyboard())
        elif action[1]=='tournament_apply':
            tid=int(action[2]); mode=action[3]
            async with Session() as s:
                t=await s.get(DailyTournament,tid)
                if not t:
                    await c.answer('Турнир не найден.',show_alert=True); return
                if mode=='open':
                    other=await s.scalar(select(DailyTournament).where(DailyTournament.status=='open',DailyTournament.id!=tid).order_by(DailyTournament.id.desc()))
                    if other:
                        await c.answer(f'Сначала завершите текущий турнир «{other.title or "Без названия"}». Одновременно может идти только один турнир.',show_alert=True)
                        return
                t.status=mode
                notices=[]
                if mode=='open':
                    users=(await s.scalars(select(User.id))).all()
                elif mode=='closed' and not t.rewarded_at:
                    rows=(await s.scalars(select(TournamentEntry).where(TournamentEntry.tournament_id==tid,TournamentEntry.games>0).order_by(desc(TournamentEntry.points),desc(TournamentEntry.wins),desc(TournamentEntry.goals),TournamentEntry.user_id))).all()
                    defaults={1:(10000,20),2:(7000,15),3:(5000,10),4:(3000,7),5:(2000,5)}
                    for place,entry in enumerate(rows,1):
                        user=await s.get(User,entry.user_id)
                        if user and not user.is_banned:
                            coins,gems=(0,0)
                            if place<=5:
                                cfg=await s.get(TournamentPrizeConfig,place)
                                coins,gems=(cfg.coins,cfg.gems) if cfg else defaults[place]
                                user.coins+=coins; user.gems+=gems
                            notices.append((user.id,place,coins,gems))
                    t.rewarded_at=now()
                await audit(s,c.from_user.id,'tournament_status',tid,mode)
                await s.commit()
            admin_steps.pop(c.from_user.id,None)
            if mode=='open':
                sent_count=0
                for uid in users:
                    try:
                        await c.bot.send_message(uid,
                            f'🏆 Начался новый турнир «{t.title or "ТУРНИР"}»! '
                            'Сыграйте матч, чтобы попасть в турнирную таблицу и побороться за призы.')
                        sent_count+=1
                    except Exception:
                        pass
            else:
                for uid,place,coins,gems in notices:
                    try:
                        await c.bot.send_message(uid,f'🏁 Турнир «{t.title or "Без названия"}» завершён!\n\n🎉 Ваше место: {place}.\n🎁 Ваши награды: {coins} 🪙 и {gems} 💎.'+( '\nНаграды начислены на баланс.' if coins or gems else '\nВ этот раз вы не попали в призовую пятёрку. Удачи в следующем турнире!'))
                    except Exception: pass
                sent_count=len(notices)
            await c.message.answer(f"✅ Турнир «{t.title or 'Без названия'}» {'запущен: уведомления отправлены: ' + str(sent_count) if mode=='open' else 'завершён'}.",reply_markup=admin_back_keyboard())
        elif action[1]=='auctions':
            kb=InlineKeyboardBuilder()
            kb.button(text='📋 Заявки на аукцион',callback_data='adm:auction_queue')
            
            kb.button(text='⬅️ Назад',callback_data='adm:home'); kb.adjust(1)
            await c.message.answer('🔨 УПРАВЛЕНИЕ АУКЦИОНАМИ\nЗдесь можно просматривать заявки и запускать аукционы. После запуска отмена невозможна.',reply_markup=kb.as_markup())
        elif action[1]=='auction_queue':
            async with Session() as s:
                rows=(await s.scalars(select(Auction).where(Auction.status=='submitted').order_by(Auction.created_at))).all()
                lines=['📋 ЗАЯВКИ НА АУКЦИОН']; kb=InlineKeyboardBuilder()
                for a in rows:
                    oc=await s.get(OwnedCard,a.owned_card_id); card=await s.get(Card,oc.card_id) if oc else None
                    if card:
                        lines.append(f'\n{card.player_name} · {card.ovr} OVR · заявка от игрока')
                        kb.button(text=f'▶️ Запустить · {card.player_name}',callback_data=f'adm:auction_start:{a.id}')
                if len(lines)==1: lines.append('\nНовых заявок нет.')
                kb.button(text='⬅️ В админ-меню',callback_data='adm:home'); kb.adjust(1)
            await c.message.answer('\n'.join(lines),reply_markup=kb.as_markup())
        elif action[1]=='auction_start':
            if len(action)<3:
                await c.answer('Заявка не выбрана.',show_alert=True); return
            aid=int(action[2])
            async with Session() as s:
                a=await s.get(Auction,aid); oc=await s.get(OwnedCard,a.owned_card_id) if a else None
                card=await s.get(Card,oc.card_id) if oc else None
                if not a or a.status!='submitted' or not card:
                    await c.answer('Заявка уже недоступна.',show_alert=True); return
            admin_auction_steps[c.from_user.id]={'auction_id':aid,'step':'start'}
            async with Session() as state_session:
                state_key=f'admin_auction_state:{c.from_user.id}'
                saved=await state_session.get(AppSetting,state_key)
                payload=json.dumps(admin_auction_steps[c.from_user.id],ensure_ascii=False)
                if saved is None: state_session.add(AppSetting(setting_key=state_key,setting_value=payload))
                else: saved.setting_value=payload
                await state_session.commit()
            await c.message.answer(f'Запускаем аукцион: {card.player_name} · {card.ovr} OVR.\nШаг 1 из 5. Введите начальную цену в монетах.')
        elif action[1]=='auction_cancel':
            await c.message.answer('Отмена аукционов отключена. Запущенный аукцион автоматически завершится по таймеру.',reply_markup=admin_back_keyboard())
        elif action[1]=='cards':
            await c.message.answer('🃏 КАРТОЧКИ И ПАКИ\n/createcard — создать шаблон карточки. После команды укажите через |: имя игрока | позиция | общий рейтинг | редкость | страна | клуб | лига | ссылка на фото | ключ игрока.\n/editcard ID ПОЛЕ ЗНАЧЕНИЕ — изменить карточку. ID — номер шаблона; поле: ovr (общий рейтинг), rarity (редкость), country (страна) или image_url (ссылка на фото).\n/transfercard ID НОВЫЙ_КЛУБ НОВАЯ_ЛИГА СЕЗОН — создать новую версию карточки после трансфера.\n/cardactive ID on|off — включить или отключить карточку в новых выпадениях (уже выданные карты сохраняются).\n/setpack — изменить стоимость пака и вероятности выпадения редкостей.\n/importcards и /importchem — загрузить CSV-файл с карточками или сыгранностью.',reply_markup=admin_back_keyboard())
        elif action[1]=='promos':
            kb=InlineKeyboardBuilder()
            kb.button(text='➕ Создать промокод',callback_data='adm:promo_create')
            kb.button(text='📈 Статистика промокодов',callback_data='adm:promo_stats')
            kb.button(text='⬅️ Назад',callback_data='adm:home'); kb.adjust(1)
            await c.message.answer('🎟 УПРАВЛЕНИЕ ПРОМОКОДАМИ\nСоздавайте коды с KOSH COINS, монетами, алмазами, XP, Premium, карточками и процентным бонусом к пополнению. Лимит 0 — без ограничений.',reply_markup=kb.as_markup())
        elif action[1]=='medal_create':
            admin_steps[c.from_user.id]={'kind':'medal','step':'name','data':{}}
            kb=InlineKeyboardBuilder()
            kb.button(text='❌ Отмена',callback_data='adm:medal:cancel')
            kb.adjust(1)
            await c.message.answer('🏅 <b>СОЗДАНИЕ МЕДАЛИ</b>\n\nШаг 1 из 5. Введите название медали (до 60 символов).',parse_mode='HTML',reply_markup=kb.as_markup())
        elif action[1]=='medal_award':
            admin_steps[c.from_user.id]={'kind':'medal_award','step':'target_id','data':{}}
            kb=InlineKeyboardBuilder(); kb.button(text='❌ Отмена',callback_data='adm:medal_manage_cancel'); kb.adjust(1)
            await c.message.answer('🎖 <b>НАГРАДИТЬ МЕДАЛЬЮ</b>\nВведите Telegram ID игрока.',parse_mode='HTML',reply_markup=kb.as_markup())
        elif action[1]=='medal_manage':
            admin_steps[c.from_user.id]={'kind':'medal_manage','step':'target_id','data':{}}
            kb=InlineKeyboardBuilder(); kb.button(text='❌ Отмена',callback_data='adm:medal_manage_cancel'); kb.adjust(1)
            await c.message.answer('🚫 <b>УДАЛИТЬ МЕДАЛЬ У ОДНОГО ИГРОКА</b>\nВведите Telegram ID игрока.',parse_mode='HTML',reply_markup=kb.as_markup())
        elif action[1]=='medal_delete':
            async with Session() as s:
                catalog=await load_medal_catalog(s)
            kb=InlineKeyboardBuilder()
            for medal in catalog:
                if isinstance(medal,dict) and medal.get('id'):
                    kb.button(text=f'{medal.get("emoji","🏅")} {medal.get("name","Медаль")}'[:60],callback_data=f'adm:medal_delete_select:{medal["id"]}')
            kb.button(text='❌ Отмена',callback_data='adm:medal_manage_cancel'); kb.adjust(1)
            await c.message.answer('🗑 <b>УДАЛЕНИЕ МЕДАЛИ</b>\nВыберите медаль из общего списка. После подтверждения она будет удалена из каталога и у всех игроков, которым её выдавали.',parse_mode='HTML',reply_markup=kb.as_markup())
        elif action[1]=='medal_delete_select':
            medal_id=action[2] if len(action)>2 else ''
            async with Session() as s:
                catalog=await load_medal_catalog(s)
                medal=next((x for x in catalog if isinstance(x,dict) and str(x.get('id'))==medal_id),None)
            if not medal:
                await c.answer('Медаль не найдена.',show_alert=True); return
            kb=InlineKeyboardBuilder()
            kb.button(text='✅ Да, удалить везде',callback_data=f'adm:medal_delete_confirm:{medal_id}')
            kb.button(text='❌ Отмена',callback_data='adm:medal_manage_cancel'); kb.adjust(1)
            await c.message.edit_text(f'Подтвердите полное удаление медали\n\n{html.escape(str(medal.get("emoji") or "🏅"))} <b>{html.escape(str(medal.get("name") or "Медаль"))}</b>\nОна исчезнет из каталога и из профилей всех игроков.',parse_mode='HTML',reply_markup=kb.as_markup())
            await c.answer()
            return
        elif action[1]=='medal_delete_confirm':
            medal_id=action[2] if len(action)>2 else ''
            async with Session() as s:
                catalog=await load_medal_catalog(s)
                medal=next((x for x in catalog if isinstance(x,dict) and str(x.get('id'))==medal_id),None)
                if not medal:
                    await c.answer('Медаль уже удалена.',show_alert=True); return
                setting.setting_value=json.dumps([x for x in catalog if not (isinstance(x,dict) and str(x.get('id'))==medal_id)],ensure_ascii=False)
                rows=(await s.scalars(select(AppSetting).where(AppSetting.setting_key.like('player_medals:%')))).all()
                removed_count=0
                for row in rows:
                    try: medals=json.loads(row.setting_value or '[]')
                    except (TypeError,ValueError): medals=[]
                    if not isinstance(medals,list): continue
                    filtered=[x for x in medals if not (isinstance(x,dict) and str(x.get('id'))==medal_id)]
                    removed_count+=len(medals)-len(filtered)
                    if len(filtered)!=len(medals): row.setting_value=json.dumps(filtered,ensure_ascii=False)
                await audit(s,c.from_user.id,'medal_catalog_delete',0,f'{medal_id}:{medal.get("name","")}:removed={removed_count}')
                await s.commit()
            await c.message.edit_text(f'✅ Медаль <b>{html.escape(str(medal.get("emoji") or "🏅"))} {html.escape(str(medal.get("name") or "Медаль"))}</b> удалена из каталога и профилей игроков.\nУдалено экземпляров: {removed_count}.',parse_mode='HTML')
            await c.answer('Медаль удалена.')
            return
        elif action[1]=='medal_award_select':
            target_id=int(action[2]); medal_id=action[3]
            async with Session() as s:
                user=await s.get(User,target_id)
                catalog=await load_medal_catalog(s)
                medal=next((x for x in catalog if isinstance(x,dict) and str(x.get('id'))==medal_id),None)
            if not user or not medal:
                await c.answer('Игрок или медаль не найдены.',show_alert=True); return
            kb=InlineKeyboardBuilder()
            kb.button(text='✅ Подтвердить выдачу',callback_data=f'adm:medal_award_confirm:{target_id}:{medal_id}')
            kb.button(text='❌ Отмена',callback_data='adm:medal_manage_cancel'); kb.adjust(1)
            rewards=[]
            if int(medal.get('coins') or 0)>0: rewards.append(f'+{int(medal["coins"]):,} 🪙')
            if int(medal.get('gems') or 0)>0: rewards.append(f'+{int(medal["gems"])} 💎')
            reward_text='\nНаграда: '+' · '.join(rewards) if rewards else ''
            player_name=html.escape(str(user.team_name if user.team_name and user.team_name!='Моя команда' else user.first_name or target_id))
            await c.message.edit_text(f'Подтвердите выдачу медали игроку <b>{player_name}</b> · ID <code>{target_id}</code>\n\n{html.escape(str(medal.get("emoji") or "🏅"))} <b>{html.escape(str(medal.get("name") or "Медаль"))}</b>\n{html.escape(str(medal.get("description") or ""))}{reward_text}',parse_mode='HTML',reply_markup=kb.as_markup())
            await c.answer()
            return
        elif action[1]=='medal_award_confirm':
            target_id=int(action[2]); medal_id=action[3]
            async with Session() as s:
                user=await s.get(User,target_id)
                catalog=await load_medal_catalog(s)
                medal=next((x for x in catalog if isinstance(x,dict) and str(x.get('id'))==medal_id),None)
                if not user or not medal:
                    await c.answer('Игрок или медаль не найдены.',show_alert=True); return
                coins=max(0,int(medal.get('coins') or 0)); gems=max(0,int(medal.get('gems') or 0))
                key=f'player_medals:{target_id}'; player_setting=await s.get(AppSetting,key)
                try: medals=json.loads(player_setting.setting_value or '[]') if player_setting else []
                except (TypeError,ValueError): medals=[]
                if not isinstance(medals,list): medals=[]
                if any(isinstance(x,dict) and str(x.get('id'))==medal_id for x in medals):
                    await c.answer('У игрока уже есть эта медаль.',show_alert=True); return
                awarded={k:v for k,v in medal.items() if k in ('id','name','emoji','description')}
                awarded.update({'awarded_by':c.from_user.id,'awarded_at':now().isoformat()})
                medals.append(awarded)
                if player_setting is None: s.add(AppSetting(setting_key=key,setting_value=json.dumps(medals,ensure_ascii=False)))
                else: player_setting.setting_value=json.dumps(medals,ensure_ascii=False)
                user.coins+=coins; user.gems+=gems
                if coins: s.add(EconomyLedger(user_id=target_id,currency='coins',amount=coins,reason='Награда за медаль'))
                if gems: s.add(EconomyLedger(user_id=target_id,currency='gems',amount=gems,reason='Награда за медаль'))
                await audit(s,c.from_user.id,'medal_award',target_id,f'{medal_id}:{medal.get("name","")}:coins={coins}:gems={gems}')
                player_name=html.escape(str(user.team_name if user.team_name and user.team_name!='Моя команда' else user.first_name or target_id))
                await s.commit()
            reward_lines=[]
            if coins: reward_lines.append(f'+{coins:,} 🪙')
            if gems: reward_lines.append(f'+{gems} 💎')
            reward_text='\n\n🎁 Награда: '+' · '.join(reward_lines) if reward_lines else ''
            try:
                await c.bot.send_message(target_id,f'🏅 <b>Вас наградили медалью!</b>\n{html.escape(str(medal.get("emoji") or "🏅"))} <b>{html.escape(str(medal.get("name") or "Медаль"))}</b>\n{html.escape(str(medal.get("description") or ""))}{reward_text}',parse_mode='HTML')
                notified=True
            except Exception: notified=False
            await c.message.edit_text(f'✅ Медаль выдана игроку {player_name} · ID <code>{target_id}</code>.{reward_text if reward_lines else ""}\n'+('Уведомление отправлено.' if notified else 'Не удалось отправить уведомление.'),parse_mode='HTML')
            await c.answer('Медаль выдана.')
            return
        elif action[1]=='medal_remove':
            if len(action)<4: await c.answer('Некорректная команда.',show_alert=True); return
            target_id=int(action[2]); medal_id=action[3]
            async with Session() as s:
                user=await s.get(User,target_id); setting=await s.get(AppSetting,f'player_medals:{target_id}')
                try: medals=json.loads(setting.setting_value or '[]') if setting else []
                except (TypeError,ValueError): medals=[]
                medal=next((x for x in medals if isinstance(x,dict) and str(x.get('id'))==medal_id),None)
            if not user or not medal: await c.answer('Медаль не найдена.',show_alert=True); return
            kb=InlineKeyboardBuilder()
            kb.button(text='✅ Подтвердить удаление',callback_data=f'adm:medal_remove_confirm:{target_id}:{medal_id}')
            kb.button(text='❌ Отмена',callback_data='adm:medal_manage_cancel'); kb.adjust(1)
            await c.message.edit_text(f'Удалить медаль только у этого игрока?\n\n{html.escape(str(medal.get("emoji") or "🏅"))} <b>{html.escape(str(medal.get("name") or "Медаль"))}</b>\nID игрока: <code>{target_id}</code>',parse_mode='HTML',reply_markup=kb.as_markup())
            await c.answer()
            return
        elif action[1]=='medal_remove_confirm':
            target_id=int(action[2]); medal_id=action[3]
            async with Session() as s:
                user=await s.get(User,target_id); setting=await s.get(AppSetting,f'player_medals:{target_id}')
                try: medals=json.loads(setting.setting_value or '[]') if setting else []
                except (TypeError,ValueError): medals=[]
                removed=next((x for x in medals if isinstance(x,dict) and str(x.get('id'))==medal_id),None)
                if not user or not removed: await c.answer('Медаль уже отсутствует.',show_alert=True); return
                medals=[x for x in medals if not (isinstance(x,dict) and str(x.get('id'))==medal_id)]
                setting.setting_value=json.dumps(medals,ensure_ascii=False)
                await audit(s,c.from_user.id,'medal_remove',target_id,f'{medal_id}:{removed.get("name","")}')
                player_name=html.escape(str(user.team_name if user.team_name and user.team_name!='Моя команда' else user.first_name or target_id))
                await s.commit()
            try: await c.bot.send_message(target_id,f'ℹ️ У вас удалена медаль: {html.escape(str(removed.get("emoji") or "🏅"))} <b>{html.escape(str(removed.get("name") or "Медаль"))}</b>.',parse_mode='HTML')
            except Exception: pass
            await c.message.edit_text(f'✅ Медаль удалена у игрока {player_name} · ID <code>{target_id}</code>. Баланс и ранее выданные награды не изменены.',parse_mode='HTML')
            await c.answer('Медаль удалена.')
            return
        elif action[1]=='medal_manage_cancel':
            admin_steps.pop(c.from_user.id,None)
            await c.message.edit_text('Действие с медалями отменено.')
            await c.answer()
            return
        elif action[1]=='medal':
            sub=action[2] if len(action)>2 else ''
            state=admin_steps.get(c.from_user.id,{})
            if state.get('kind')!='medal':
                await c.answer('Мастер создания медали не активен.',show_alert=True); return
            if sub=='cancel':
                admin_steps.pop(c.from_user.id,None)
                await c.message.edit_text('Создание медали отменено.')
                await c.answer()
                return
            if sub=='confirm':
                data=state.get('data',{})
                try: coins=int(data.get('coins',0)); gems=int(data.get('gems',0))
                except (TypeError,ValueError):
                    await c.answer('Данные мастера повреждены. Начните заново.',show_alert=True); return
                async with Session() as s:
                    catalog=await load_medal_catalog(s)
                    setting=await s.get(AppSetting,'medal_catalog')
                    if not isinstance(catalog,list): catalog=[]
                    medal_id='MED-'+secrets.token_hex(3).upper()
                    medal={'id':medal_id,'name':data['name'],'emoji':data['emoji'],'description':data['description'],'coins':coins,'gems':gems,'created_by':c.from_user.id,'created_at':now().isoformat()}
                    catalog.append(medal)
                    if setting is None: s.add(AppSetting(setting_key='medal_catalog',setting_value=json.dumps(catalog,ensure_ascii=False)))
                    else: setting.setting_value=json.dumps(catalog,ensure_ascii=False)
                    await audit(s,c.from_user.id,'medal_create',0,f'{medal_id}:{data["name"]}:coins={coins}:gems={gems}')
                    await s.commit()
                admin_steps.pop(c.from_user.id,None)
                reward_lines=[]
                if coins: reward_lines.append(f'{coins:,} 🪙')
                if gems: reward_lines.append(f'{gems} 💎')
                reward_text='Награды: '+' · '.join(reward_lines) if reward_lines else 'Без дополнительных наград.'
                await c.message.edit_text(f'✅ Медаль создана и добавлена в общий список!\n{html.escape(data["emoji"])} <b>{html.escape(data["name"])}</b>\n{html.escape(data["description"])}\n{reward_text}\nКод: <code>{medal_id}</code>',parse_mode='HTML')
                await c.answer('Медаль создана.')
                return
            await c.answer('Неизвестное действие.',show_alert=True)
        elif action[1]=='promo_create':
            admin_steps[c.from_user.id]={'kind':'promo','step':'code','data':{}}
            await c.message.answer('🎟 Шаг 1 из 9. Введите промокод латинскими буквами, цифрами или _ (до 40 символов).')
        elif action[1]=='promo_stats':
            page=max(0,int(action[2])) if len(action)>2 else 0
            page_size=8
            async with Session() as s:
                # Personal Koshelev secret codes are tracked by owner settings and hidden from admin promo statistics.
                secret_codes=select(func.substr(AppSetting.setting_key, len('secret_koshelev_owner:')+1)).where(
                    AppSetting.setting_key.like('secret_koshelev_owner:%')
                )
                visible_promos=PromoCode.code.not_in(secret_codes)
                total_codes=await s.scalar(select(func.count(PromoCode.code)).where(visible_promos)) or 0
                codes=(await s.scalars(select(PromoCode).where(visible_promos).order_by(
                    PromoCode.created_at.desc()
                ).offset(page*page_size).limit(page_size))).all()
                total_uses=await s.scalar(select(func.coalesce(func.sum(PromoCode.uses_count),0)).where(visible_promos)) or 0
            kb=InlineKeyboardBuilder()
            for p in codes:
                kb.button(text=f'🎟 {p.code} · {p.uses_count} активац.',callback_data=f'adm:promo_view:{p.code}:{page}')
            if page>0: kb.button(text='⬅️ Предыдущая',callback_data=f'adm:promo_stats:{page-1}')
            if (page+1)*page_size<total_codes: kb.button(text='Следующая ➡️',callback_data=f'adm:promo_stats:{page+1}')
            kb.button(text='⬅️ В управление промокодами',callback_data='adm:promos')
            kb.adjust(1)
            pages=max(1,(total_codes+page_size-1)//page_size)
            await c.message.answer(f'📈 <b>ПРОМОКОДЫ</b> · страница {page+1}/{pages}\nВсего кодов: {total_codes} · активаций: {total_uses}\nВыберите промокод для подробной статистики.',reply_markup=kb.as_markup(),parse_mode='HTML')
        elif action[1]=='promo_view':
            code=action[2].upper()
            page=max(0,int(action[3])) if len(action)>3 else 0
            async with Session() as s:
                p=await s.get(PromoCode,code)
                if not p:
                    await c.answer('Промокод не найден.',show_alert=True); return
                activations=await s.scalar(select(func.count(PromoRedemption.id)).where(PromoRedemption.promo_code==code)) or 0
                unique_users=await s.scalar(select(func.count(func.distinct(PromoRedemption.user_id))).where(PromoRedemption.promo_code==code)) or 0
                latest=await s.scalar(select(func.max(PromoRedemption.created_at)).where(PromoRedemption.promo_code==code))
            status='🟢 открыт' if p.active else '🔴 закрыт'
            opened=p.created_at.strftime('%d.%m.%Y %H:%M UTC') if p.created_at else 'неизвестно'
            closed=p.closed_at.strftime('%d.%m.%Y %H:%M UTC') if p.closed_at else ('дата неизвестна' if not p.active else 'не закрыт')
            limit=str(p.max_uses) if p.max_uses else 'без лимита'
            latest_text=latest.strftime('%d.%m.%Y %H:%M UTC') if latest else 'активаций пока не было'
            kb=InlineKeyboardBuilder()
            if p.active:
                kb.button(text='🔒 Закрыть промокод',callback_data=f'adm:promo_close:{code}:{page}')
            else:
                kb.button(text='🔓 Открыть снова',callback_data=f'adm:promo_open:{code}:{page}')
            if activations:
                kb.button(text='🗑 Удалить историю активаций',callback_data=f'adm:promo_history_delete_confirm:{code}:{page}')
            kb.button(text='⬅️ К списку промокодов',callback_data=f'adm:promo_stats:{page}')
            kb.adjust(1)
            await c.message.answer(
                f'🎟 <b>{html.escape(p.code)}</b> · {status}\n'
                f'Открыт: {opened}\nЗакрыт: {closed}\n'
                f'Активаций: <b>{activations}/{limit}</b>\nУникальных игроков: {unique_users}\n'
                f'Последняя активация: {latest_text}\n'
                f'Награда: {p.reward_kosh_coins} KOSH COINS · {p.reward_coins} 🪙 · {p.reward_gems} 💎 · {p.reward_xp} XP · Premium: {"да" if p.reward_premium else "нет"} · карточек: {len(p.reward_card_ids or [])}\nБонус к пополнению: +{p.topup_bonus_percent}%',
                reply_markup=kb.as_markup(),parse_mode='HTML')
        elif action[1]=='promo_history_delete_confirm':
            code=action[2].upper()
            page=max(0,int(action[3])) if len(action)>3 else 0
            async with Session() as s:
                p=await s.get(PromoCode,code)
                if not p:
                    await c.answer('Промокод не найден.',show_alert=True); return
                activations=await s.scalar(select(func.count(PromoRedemption.id)).where(PromoRedemption.promo_code==code)) or 0
            if not activations:
                await c.answer('История активаций уже пуста.',show_alert=True)
                return
            kb=InlineKeyboardBuilder()
            kb.button(text='✅ Да, удалить историю',callback_data=f'adm:promo_history_delete:{code}:{page}')
            kb.button(text='❌ Отмена',callback_data=f'adm:promo_view:{code}:{page}')
            kb.adjust(1)
            await c.message.answer(
                f'⚠️ <b>Удалить историю промокода {html.escape(code)}?</b>\n'
                f'Будут удалены все записи об активациях ({activations}). Счётчик использований будет сброшен, '
                'поэтому лимит использований начнёт отсчитываться заново. Уже выданные награды у игроков не изменятся.',
                reply_markup=kb.as_markup(),parse_mode='HTML'
            )
        elif action[1]=='promo_history_delete':
            code=action[2].upper()
            page=max(0,int(action[3])) if len(action)>3 else 0
            async with Session() as s:
                p=await s.get(PromoCode,code)
                if not p:
                    await c.answer('Промокод не найден.',show_alert=True); return
                result=await s.execute(delete(PromoRedemption).where(PromoRedemption.promo_code==code))
                removed=max(0,int(result.rowcount or 0))
                p.uses_count=0
                await audit(s,c.from_user.id,'promo_history_delete',0,f'{code}: удалено активаций {removed}')
                await s.commit()
            await c.answer(f'История удалена: {removed}.')
            kb=InlineKeyboardBuilder()
            kb.button(text='🎟 Открыть промокод',callback_data=f'adm:promo_view:{code}:{page}')
            kb.button(text='⬅️ К списку промокодов',callback_data=f'adm:promo_stats:{page}')
            kb.adjust(1)
            await c.message.answer(
                f'✅ История активаций промокода <b>{html.escape(code)}</b> удалена.\n'
                f'Удалено записей: {removed}. Счётчик использований сброшен; выданные награды не затронуты.',
                reply_markup=kb.as_markup(),parse_mode='HTML'
            )
        elif action[1] in ('promo_close','promo_open'):
            code=action[2].upper()
            page=max(0,int(action[3])) if len(action)>3 else 0
            async with Session() as s:
                p=await s.get(PromoCode,code)
                if not p:
                    await c.answer('Промокод не найден.',show_alert=True); return
                if action[1]=='promo_close':
                    p.active=False
                    p.closed_at=p.closed_at or now()
                else:
                    p.active=True
                    p.closed_at=None
                await s.commit()
            await c.answer('Промокод закрыт.' if action[1]=='promo_close' else 'Промокод снова открыт.')
            action[1]='promo_view'
            action[2]=code
            action[3]=str(page)
            # Render the updated detail view below.
            async with Session() as s:
                p=await s.get(PromoCode,code)
                activations=await s.scalar(select(func.count(PromoRedemption.id)).where(PromoRedemption.promo_code==code)) or 0
                unique_users=await s.scalar(select(func.count(func.distinct(PromoRedemption.user_id))).where(PromoRedemption.promo_code==code)) or 0
                latest=await s.scalar(select(func.max(PromoRedemption.created_at)).where(PromoRedemption.promo_code==code))
            opened=p.created_at.strftime('%d.%m.%Y %H:%M UTC') if p.created_at else 'неизвестно'
            closed=p.closed_at.strftime('%d.%m.%Y %H:%M UTC') if p.closed_at else ('дата неизвестна' if not p.active else 'не закрыт')
            kb=InlineKeyboardBuilder()
            kb.button(text='🔒 Закрыть промокод' if p.active else '🔓 Открыть снова',callback_data=f'adm:{"promo_close" if p.active else "promo_open"}:{code}:{page}')
            kb.button(text='⬅️ К списку промокодов',callback_data=f'adm:promo_stats:{page}'); kb.adjust(1)
            await c.message.answer(f'🎟 <b>{html.escape(p.code)}</b> · {"🟢 открыт" if p.active else "🔴 закрыт"}\nОткрыт: {opened}\nЗакрыт: {closed}\nАктиваций: <b>{activations}/{p.max_uses if p.max_uses else "без лимита"}</b>\nУникальных игроков: {unique_users}\nПоследняя активация: {latest.strftime("%d.%m.%Y %H:%M UTC") if latest else "активаций пока не было"}\nНаграда: {p.reward_coins} 🪙 · {p.reward_gems} 💎 · {p.reward_xp} XP · Premium: {"да" if p.reward_premium else "нет"} · карточек: {len(p.reward_card_ids or [])}',reply_markup=kb.as_markup(),parse_mode='HTML')

        elif action[1]=='messages':
            async with Session() as s:
                rows=(await s.scalars(select(SupportMessage).where(SupportMessage.status!='answered').order_by(SupportMessage.created_at.desc()).limit(20))).all()
                unread=await s.scalar(select(func.count(SupportMessage.id)).where(SupportMessage.status=='new')) or 0
                users={u.id:u for u in (await s.scalars(select(User).where(User.id.in_([x.user_id for x in rows if not x.anonymous])))).all()} if rows else {}
            lines=[f'📩 <b>ВХОДЯЩИЕ СООБЩЕНИЯ</b>\nНовых: <b>{unread}</b> · В списке: {len(rows)}\nНажмите на обращение, чтобы открыть его и ответить.']
            kb=InlineKeyboardBuilder()
            for item in rows:
                title={'suggestion':'💡 Предложение','complaint':'⚠️ Жалоба','request':'✉️ Обращение','bug':'🐞 Ошибка / баг'}.get(item.category,item.category)
                user=users.get(item.user_id)
                who='анонимно' if item.anonymous else ((user.first_name or user.username or 'Игрок') if user else 'Игрок')+f' · ID {item.user_id}'
                preview=' '.join((item.body or '').split())
                if len(preview)>75: preview=preview[:72]+'...'
                status=('⚠️ Ответ не доставлен' if item.admin_reply and item.status!='answered'
                        else ('🆕 Новое' if item.status=='new' else '👀 Просмотрено'))
                lines.append(f'\n<b>#{item.id} · {title}</b>\n👤 {html.escape(who)} · {status}\n{html.escape(preview)}')
                kb.button(text=f'Открыть #{item.id} · {title.split(" ",1)[0]}',callback_data=f'adm:message:{item.id}')
            kb.button(text='⬅️ Назад в админ-панель',callback_data='adm:home'); kb.adjust(1)
            await c.message.answer('\n'.join(lines) if rows else '📭 <b>Новых обращений нет.</b> Все сообщения обработаны.',reply_markup=kb.as_markup(),parse_mode='HTML')
        elif action[1]=='message':
            mid=int(action[2])
            async with Session() as s:
                item=await s.get(SupportMessage,mid)
                if not item:
                    await c.answer('Сообщение не найдено.',show_alert=True); return
                title={'suggestion':'💡 Предложение','complaint':'⚠️ Жалоба','request':'✉️ Обращение','bug':'🐞 Ошибка / баг'}.get(item.category,item.category)
                user=await s.get(User,item.user_id) if not item.anonymous else None
                who='анонимно' if item.anonymous else f'{user.first_name or "Игрок"}'+(f' (@{user.username})' if user and user.username else '')+f' · ID {item.user_id}'
                created=format_msk(item.created_at) if getattr(item,'created_at',None) else 'время неизвестно'
                kb=InlineKeyboardBuilder()
                kb.button(text='✍️ Ответить игроку',callback_data=f'adm:reply:{mid}')
                kb.button(text='📩 К списку сообщений',callback_data='adm:messages')
                kb.button(text='⬅️ В админ-панель',callback_data='adm:home'); kb.adjust(1)
                reply_pending=bool(item.admin_reply and item.status!='answered')
                if item.status!='answered':
                    item.status='read'
                    await s.commit()
            pending_reply=(
                f'\n\n<b>⚠️ СОХРАНЁННЫЙ ОТВЕТ — ДОСТАВКА НЕ ПОДТВЕРЖДЕНА:</b>\n{html.escape(item.admin_reply)}'
                if reply_pending else ''
            )
            await c.message.answer(f'📩 <b>ОБРАЩЕНИЕ #{mid}</b>\n━━━━━━━━━━━━━━\n🏷 Тип: {title}\n👤 От: {html.escape(who)}\n🕒 Дата: {created}\n\n<b>Текст игрока:</b>\n{html.escape(item.body or "")}{pending_reply}',reply_markup=kb.as_markup(),parse_mode='HTML')
        elif action[1]=='reply':
            mid=int(action[2])
            async with Session() as s:
                item=await s.get(SupportMessage,mid)
                if not item:
                    await c.answer('Сообщение не найдено.',show_alert=True); return
            admin_steps[c.from_user.id]={'kind':'support_reply','step':'reply','message_id':mid}
            await c.message.answer(f'Введите ответ для сообщения #{mid}. Игрок получит его в боте.')

        elif action[1]=='help':
            await c.message.answer('📖 СПРАВОЧНИК АДМИНИСТРАТОРА\n/givecoins ID_ИГРОКА СУММА — изменить баланс монет. Положительное число начисляет, отрицательное списывает.\n/givegems ID_ИГРОКА СУММА — изменить баланс алмазов по тому же принципу.\n/givecard ID_ИГРОКА ID_КАРТОЧКИ — выдать игроку карточку по номеру шаблона.\n/ban ID_ИГРОКА — заблокировать игрока.\n/unban ID_ИГРОКА — снять блокировку.\n/createcard — создать шаблон карточки; порядок полей показан в разделе «Карточки и паки».\n/editcard — изменить рейтинг, редкость, страну или фото карточки.\n/transfercard — создать новую версию карточки после перехода игрока в другой клуб.\n/cardactive — разрешить или запретить выпадение карточки из паков.\n/auction_queue — посмотреть заявки на аукцион. /auction_create — запустить аукцион, указав цены, шаг и срок. После запуска аукцион нельзя отменить.\n/setpack — настроить стоимость пака и шансы редкостей.\n/importcards /importchem — загрузить данные из CSV-файлов.\n/bpgrant ID_ИГРОКА КОЛИЧЕСТВО_XP — начислить опыт Battle Pass.\n/season_reset — обнулить рейтинг текущего сезона (общая статистика матчей сохранится).\n/stats — краткая статистика бота.',reply_markup=admin_back_keyboard())
        elif action[1]=='home':
            await c.message.answer('🛡 ПАНЕЛЬ АДМИНИСТРАТОРА\nВыберите нужный раздел:',reply_markup=admin_keyboard())
        await c.answer()

    @dp.callback_query(F.data.startswith('admq:'))
    async def admin_quest_callback(c:CallbackQuery):
        if not admin(c.from_user.id):
            await c.answer('Нет доступа.',show_alert=True); return
        parts=c.data.split(':'); action=parts[1] if len(parts)>1 else ''
        if action=='condition':
            state=admin_steps.get(c.from_user.id)
            if not state or state.get('kind')!='adminquest': await c.answer('Создание задания завершено.',show_alert=True); return
            condition=parts[2]
            if condition not in ('goals','wins','games','win_streak','packs'): await c.answer('Неизвестное условие.',show_alert=True); return
            state['data']['condition']=condition; state['step']='target'
            labels={'goals':'голов','wins':'побед','games':'сыгранных матчей','win_streak':'побед подряд','packs':'открытых паков'}
            await c.message.answer(f'Введите количество: сколько {labels[condition]} нужно для выполнения?')
        elif action=='reward':
            state=admin_steps.get(c.from_user.id)
            if not state or state.get('kind')!='adminquest': await c.answer('Создание задания завершено.',show_alert=True); return
            reward=parts[2]
            if reward not in ('coins','gems','premium','bp_levels','pack','card','other'): await c.answer('Неизвестная награда.',show_alert=True); return
            state['data']['reward_type']=reward
            if reward in ('coins','gems','bp_levels'):
                state['step']='reward_amount'
                await c.message.answer('Введите количество награды (целое положительное число).')
            elif reward=='other':
                state['step']='reward_text'
                await c.message.answer('Напишите точный текст награды, который увидят игроки.')
            elif reward=='pack':
                kb=InlineKeyboardBuilder()
                for name in PACKS: kb.button(text=f'📦 {name}',callback_data=f'admq:pack:{name}')
                kb.button(text='❌ Отмена',callback_data='adm:adminquests')
                kb.adjust(1)
                await c.message.answer('Выберите пак:',reply_markup=kb.as_markup())
            elif reward=='card':
                kb=InlineKeyboardBuilder()
                kb.button(text='🔎 Выбрать хоккеиста по имени',callback_data='admq:cardname')
                kb.button(text='🎲 Случайная карточка по редкости',callback_data='admq:cardrarity')
                kb.button(text='❌ Отмена',callback_data='adm:adminquests')
                kb.adjust(1)
                await c.message.answer('Как выбрать карточку?',reply_markup=kb.as_markup())
            else:
                await admin_quest_finish_create(c,state)
        elif action=='pack':
            state=admin_steps.get(c.from_user.id)
            if not state or state.get('kind')!='adminquest' or parts[2] not in PACKS: await c.answer('Пак не найден.',show_alert=True); return
            state['data']['reward_pack_name']=parts[2]
            await admin_quest_finish_create(c,state)
        elif action=='cardname':
            state=admin_steps.get(c.from_user.id)
            if not state or state.get('kind')!='adminquest': await c.answer('Создание задания завершено.',show_alert=True); return
            state['step']='reward_card_name'
            await c.message.answer('Введите имя хоккеиста. ID карточки вводить не нужно — найдём актуальную карточку в каталоге.')
        elif action=='cardrarity':
            state=admin_steps.get(c.from_user.id)
            if not state or state.get('kind')!='adminquest': await c.answer('Создание задания завершено.',show_alert=True); return
            kb=InlineKeyboardBuilder()
            for rarity in RARITIES: kb.button(text=rarity,callback_data=f'admq:rarity:{rarity}')
            kb.adjust(2)
            await c.message.answer('Выберите редкость случайной карточки:',reply_markup=kb.as_markup())
        elif action=='rarity':
            state=admin_steps.get(c.from_user.id)
            if not state or state.get('kind')!='adminquest': await c.answer('Создание задания завершено.',show_alert=True); return
            state['data']['reward_rarity']=':'.join(parts[2:]); await admin_quest_finish_create(c,state)
        elif action=='info':
            qid=int(parts[2])
            async with Session() as s:
                q=await s.get(AdminQuest,qid)
                if not q: await c.answer('Задание не найдено.',show_alert=True); return
                player=await s.get(User,q.winner_id) if q.winner_id else None
            status={'active':'Активно','pending':'Ожидает подтверждения выдачи','completed':'Завершено'}.get(q.status,q.status)
            await c.message.answer(f'📋 <b>Задание #{q.id}</b>\n{html.escape(q.title)}\n{html.escape(q.description)}\nУсловие: {q.condition} × {q.target}\nНаграда: {html.escape(q.reward_text or q.reward_type)}\nСтатус: {status}\nПобедитель: {player.first_name if player else "—"} · {q.winner_id or "—"}',parse_mode='HTML')
        elif action=='confirm':
            qid=int(parts[2])
            async with Session() as s:
                q=await s.scalar(select(AdminQuest).where(AdminQuest.id==qid).with_for_update())
                if not q or q.status!='pending' or not q.winner_id:
                    await c.answer('Задание уже закрыто или не ожидает выдачи.',show_alert=True); return
                q.status='completed'; uid=q.winner_id; title=q.title; reward=q.reward_text or 'Награда'
                await s.commit()
            try: await c.bot.send_message(uid,f'✅ Администратор подтвердил выдачу награды за задание «{html.escape(title)}».\n🎁 Награда: {html.escape(reward)}',parse_mode='HTML')
            except Exception: pass
            await c.message.answer(f'✅ Выдача по заданию #{qid} подтверждена. Игрок уведомлён.')
        await c.answer()

    async def broadcast_admin_quest(bot,qid,title):
        sent=failed=0
        last_id=0
        message=(
            '📢 <b>НОВОЕ ЗАДАНИЕ ОТ АДМИНИСТРАЦИИ!</b>\n\n'
            f'📋 Появилось новое задание: <b>{html.escape(title)}</b>\n\n'
            'Чтобы посмотреть задание и условия, откройте:'
            '\n🏠 Главное меню → 🎉 Ивенты → 📋 Задания от администрации'
        )
        while True:
            async with Session() as s:
                ids=(await s.scalars(
                    select(User.id).where(
                        User.id>last_id,User.is_banned.is_(False)
                    ).order_by(User.id).limit(500)
                )).all()
            if not ids:
                break
            for uid in ids:
                try:
                    await bot.send_message(uid,message,parse_mode='HTML')
                    sent+=1
                except Exception as e:
                    failed+=1
                    print(f'Не удалось отправить уведомление о задании игроку {uid}: {e}')
                await asyncio.sleep(0.05)
            last_id=ids[-1]
        print(f'Рассылка нового админ-задания #{qid}: доставлено {sent}, ошибок {failed}')

    async def admin_quest_finish_create(target,state):
        data=state['data']
        async with Session() as s:
            q=AdminQuest(title=data['title'],description=data['description'],condition=data['condition'],
                target=int(data['target']),reward_type=data['reward_type'],reward_amount=int(data.get('reward_amount',0)),
                reward_text=data.get('reward_text',''),reward_card_name=data.get('reward_card_name',''),
                reward_rarity=data.get('reward_rarity',''),reward_pack_name=data.get('reward_pack_name',''),
                status='active',created_by=target.from_user.id)
            s.add(q); await s.commit(); await s.refresh(q)
            qid=q.id
            quest_title=q.title
        admin_steps.pop(target.from_user.id,None)
        reply_target=getattr(target,'message',None) or target
        await reply_target.answer(f'✅ Задание #{qid} создано и опубликовано в разделе «Ивенты». Начинаю уведомлять игроков.',reply_markup=admin_keyboard())
        asyncio.create_task(broadcast_admin_quest(target.bot,qid,quest_title))

    @dp.callback_query(F.data.startswith('admcard:'))
    async def admin_card_picker(c:CallbackQuery):
        if not admin(c.from_user.id):
            await c.answer('Нет доступа.',show_alert=True); return
        state=admin_steps.get(c.from_user.id)
        if not state or state.get('kind') not in ('givecard','promo','contest_create') or (state.get('kind') in ('promo','contest_create') and state.get('step') not in ('cards','league','team','player','exclusive_player','retired_player','nfa_player')):
            await c.answer('Начните выбор карточек заново из админ-меню.',show_alert=True); return
        parts=c.data.split(':')
        action=parts[1] if len(parts)>1 else ''
        if action=='cancel':
            admin_steps.pop(c.from_user.id,None); await c.message.answer('Выдача карточки отменена.',reply_markup=admin_keyboard()); await c.answer(); return
        league_map={'KHL':'КХЛ','NHL':'НХЛ','LEGENDS':'Легенды','KHL_LEGENDS':'Легенды КХЛ','EXCLUSIVE':'Эксклюзив','RETIRED':'Завершили карьеру','NFA':'НСА'}
        if action=='league':
            code=parts[2] if len(parts)>2 else ''
            if code not in league_map: await c.answer('Лига не найдена.',show_alert=True); return
            league=league_map[code]
            if code in ('EXCLUSIVE','RETIRED','NFA'): 
                async with Session() as s:
                    if code=='EXCLUSIVE':
                        cards=(await s.scalars(select(Card).where(Card.active.is_(True),Card.source!='demo',Card.league=='Эксклюзив').order_by(Card.player_name,Card.ovr.desc(),Card.id.desc()))).all()
                    elif code=='RETIRED':
                        raw=(await s.scalars(select(Card).where(Card.active.is_(True),Card.source!='demo',Card.league.in_(['Завершили карьеру','Завершил карьеру'])).order_by(Card.player_name,Card.ovr.desc(),Card.id.desc()))).all()
                        best={}
                        for candidate in raw:
                            key=' '.join(str(candidate.player_name or '').split()).casefold()
                            if key not in best or (candidate.ovr,candidate.id)>(best[key].ovr,best[key].id): best[key]=candidate
                        cards=list(best.values())
                    if code=='NFA':
                        raw=(await s.scalars(select(Card).where(Card.active.is_(True),Card.source!='demo',Card.league=='НСА').order_by(Card.player_name,Card.ovr.desc(),Card.id.desc()))).all()
                        best={}
                        for candidate in raw:
                            key=' '.join(str(candidate.player_name or '').split()).casefold()
                            if key not in best or (candidate.ovr,candidate.id)>(best[key].ovr,best[key].id): best[key]=candidate
                        cards=list(best.values())
                if not cards: await c.answer('В этой категории пока нет активных карточек.',show_alert=True); return
                state.update(step='exclusive_player' if code=='EXCLUSIVE' else ('retired_player' if code=='RETIRED' else 'nfa_player'),league=league,club='')
                kb=InlineKeyboardBuilder()
                for card in cards: kb.button(text=f'{card.player_name} · {card.ovr} OVR',callback_data=f'admcard:{"exclusiveplayer" if code=="EXCLUSIVE" else ("retiredplayer" if code=="RETIRED" else "nfaplayer")}:{card.id}')
                kb.button(text='⬅️ К выбору категории',callback_data='admcard:back:league'); kb.button(text='❌ Отмена',callback_data='admcard:cancel'); kb.adjust(1)
                await c.message.answer('Выберите карточку из категории «'+league+'»:',reply_markup=kb.as_markup())
                await c.answer()
                return
            async with Session() as s:
                clubs=(await s.scalars(select(Card.club).where(Card.active.is_(True),Card.source!='demo',Card.league==league,Card.club!='—').distinct().order_by(Card.club))).all()
            if not clubs: await c.answer(f'В каталоге пока нет активных карточек лиги {league}.',show_alert=True); return
            state.update(step='team',league=league,club='')
            kb=InlineKeyboardBuilder()
            for idx,club in enumerate(clubs): kb.button(text=club,callback_data=f'admcard:team:{code}:{idx}')
            kb.button(text='⬅️ К выбору лиги',callback_data='admcard:back:league'); kb.button(text='❌ Отмена',callback_data='admcard:cancel'); kb.adjust(1)
            await c.message.answer(f'Шаг 3 из 4. Лига: {league}. Выберите команду:',reply_markup=kb.as_markup())
        elif action=='back' and len(parts)>2 and parts[2]=='league':
            state['step']='league'
            kb=InlineKeyboardBuilder(); kb.button(text='🏒 КХЛ',callback_data='admcard:league:KHL'); kb.button(text='🇺🇸 НХЛ',callback_data='admcard:league:NHL'); kb.button(text='⭐ Легенды',callback_data='admcard:league:LEGENDS'); kb.button(text='🏆 Легенды КХЛ',callback_data='admcard:league:KHL_LEGENDS'); kb.button(text='💎 Эксклюзив',callback_data='admcard:league:EXCLUSIVE'); kb.button(text='🏒 Завершили карьеру',callback_data='admcard:league:RETIRED'); kb.button(text='🆓 НСА',callback_data='admcard:league:NFA'); kb.button(text='❌ Отмена',callback_data='admcard:cancel'); kb.adjust(1)
            await c.message.answer('Выберите лигу карточки:',reply_markup=kb.as_markup())
        elif action=='team':
            code=parts[2] if len(parts)>2 else ''; idx=int(parts[3]) if len(parts)>3 else -1
            if code not in league_map or state.get('league')!=league_map[code]: await c.answer('Сначала выберите лигу.',show_alert=True); return
            async with Session() as s:
                clubs=(await s.scalars(select(Card.club).where(Card.active.is_(True),Card.source!='demo',Card.league==state['league'],Card.club!='—').distinct().order_by(Card.club))).all()
                if idx<0 or idx>=len(clubs): await c.answer('Команда не найдена.',show_alert=True); return
                club=clubs[idx]
                raw_cards=(await s.scalars(select(Card).where(Card.active.is_(True),Card.source!='demo',Card.league==state['league'],Card.club==club).order_by(Card.player_name,Card.ovr.desc(),Card.id.desc()))).all()
                # Show each real player only once; keep the strongest available card.
                best_by_player={}
                for candidate in raw_cards:
                    player_key=' '.join(str(candidate.player_name or '').split()).casefold()
                    current=best_by_player.get(player_key)
                    if not current or (candidate.ovr,candidate.id)>(current.ovr,current.id):
                        best_by_player[player_key]=candidate
                cards=list(best_by_player.values())
                # Promo rewards must contain different players, not merely different card IDs.
                if state.get('kind')=='promo' and state.get('data',{}).get('card_ids'):
                    previous=(await s.scalars(select(Card).where(Card.id.in_(state['data']['card_ids'])))).all()
                    already_selected={' '.join(str(item.player_name or '').split()).casefold() for item in previous}
                    cards=[item for item in cards if ' '.join(str(item.player_name or '').split()).casefold() not in already_selected]
                cards.sort(key=lambda item:(str(item.player_name or '').casefold(),-item.ovr,-item.id))
            if not cards:
                await c.answer('В этой команде больше нет новых игроков для выбора.',show_alert=True); return
            state.update(step='player',club=club)
            kb=InlineKeyboardBuilder()
            for card in cards:
                kb.button(text=f'{card.player_name} · {card.position} · {card.ovr} OVR',callback_data=f'admcard:player:{card.id}')
            kb.button(text='⬅️ К командам',callback_data=f'admcard:league:{code}'); kb.button(text='❌ Отмена',callback_data='admcard:cancel'); kb.adjust(1)
            await c.message.answer(f'Шаг 4 из 4. {state["league"]} · {club}. Выберите игрока:',reply_markup=kb.as_markup())
        elif action in ('exclusiveplayer','retiredplayer','nfaplayer'): 
            try: cid=int(parts[2])
            except (ValueError,IndexError): await c.answer('Игрок не найден.',show_alert=True); return
            async with Session() as s:
                target=await s.get(User,state.get('uid')) if state.get('kind')=='givecard' else None
                card=await s.get(Card,cid)
                if (state.get('kind')=='givecard' and not target) or not card or not card.active or card.source=='demo' or (action=='exclusiveplayer' and card.league!='Эксклюзив') or (action=='retiredplayer' and card.league not in ('Завершили карьеру','Завершил карьеру')) or (action=='nfaplayer' and card.league!='НСА'):
                    await c.answer('Карточка больше недоступна или относится к другой категории.',show_alert=True); return
                if state.get('kind')=='promo':
                    ids=state['data'].setdefault('card_ids',[])
                    if card.id in ids: await c.answer('Эта карточка уже выбрана. Выберите другую.',show_alert=True); return
                    ids.append(card.id)
                elif state.get('kind')=='contest_create':
                    pass
                else:
                    s.add(OwnedCard(user_id=target.id,card_id=card.id,slot=''))
                    await audit(s,c.from_user.id,'givecard',target.id,str(card.id)); await s.commit()
                target_id=target.id if target else None; player_name=card.player_name; card_id=card.id; ovr=card.ovr
                card_details='\n'.join([f'📍 Позиция: {card.position}']+([f'🏒 Команда: {card.club}'] if card.league not in ('Завершил карьеру','Завершили карьеру') else [])+[f'🏆 Лига: {card.league}',f'🏷️ Редкость: {rarity_label(card.rarity)}',f'🌍 Страна: {card.country}']+([f'📅 Сезон: {card.season}'] if card.season else []))
            if state.get('kind')=='contest_create':
                data=state.setdefault('data',{})
                place=int(data.get('current_place',1))
                prize={'place':place,'type':'card','card_id':card_id,'label':f'🃏 {player_name} · {ovr} OVR'}
                data.setdefault('prizes',[]).append(prize)
                if place<int(data.get('places',1)):
                    data['current_place']=place+1
                    state['step']='place_prize_type'
                    kb=InlineKeyboardBuilder(); kb.button(text='🃏 Карточка',callback_data='adm:contests:placeprize:card'); kb.button(text='🪙 Монеты',callback_data='adm:contests:placeprize:coins'); kb.button(text='💎 Кристаллы',callback_data='adm:contests:placeprize:gems'); kb.button(text='💠 KOSH COINS',callback_data='adm:contests:placeprize:kosh_coins'); kb.button(text='⭐ Уровни Battle Pass',callback_data='adm:contests:placeprize:bp_levels'); kb.button(text='🎟 Premium Pass',callback_data='adm:contests:placeprize:premium'); kb.button(text='❌ Отмена',callback_data='adm:contests:cancel'); kb.adjust(1)
                    await c.message.answer(f'✅ Награда за {place} место: {html.escape(prize["label"])}\n\n🏅 <b>НАГРАДА ЗА {place+1} МЕСТО</b>\nВыберите тип награды:',parse_mode='HTML',reply_markup=kb.as_markup())
                else:
                    state['step']='duration'
                    prize_lines='\n'.join(f"{p['place']} место — {html.escape(p['label'])}" for p in data['prizes'])
                    await c.message.answer(f'✅ Все призы настроены:\n{prize_lines}\n\n⏳ Теперь укажите длительность конкурса: например 30м, 2ч, 3д или 1д12ч.',parse_mode='HTML')
            elif state.get('kind')=='promo':
                if len(state['data']['card_ids'])<state['data']['cards_count']:
                    state.update(step='cards',league='',club='')
                    kb=InlineKeyboardBuilder(); kb.button(text='🏒 КХЛ',callback_data='admcard:league:KHL'); kb.button(text='🇺🇸 НХЛ',callback_data='admcard:league:NHL'); kb.button(text='⭐ Легенды',callback_data='admcard:league:LEGENDS'); kb.button(text='🏆 Легенды КХЛ',callback_data='admcard:league:KHL_LEGENDS'); kb.button(text='💎 Эксклюзив',callback_data='admcard:league:EXCLUSIVE'); kb.button(text='🏒 Завершили карьеру',callback_data='admcard:league:RETIRED'); kb.button(text='🆓 НСА',callback_data='admcard:league:NFA'); kb.button(text='❌ Отмена',callback_data='admcard:cancel'); kb.adjust(1)
                    await c.message.answer(f'Выбрана карточка {player_name} · {ovr} OVR. Теперь выберите карточку {len(state["data"]["card_ids"])+1} из {state["data"]["cards_count"]}:',reply_markup=kb.as_markup())
                else:
                    state['step']='limit'; await c.message.answer('Все карточки выбраны. Шаг 9 из 9. Укажите максимальное число активаций. 0 — без ограничений.')
            else:
                admin_steps.pop(c.from_user.id,None)
                try:
                    title='💎 Вам выдана эксклюзивная карточка!' if action=='exclusiveplayer' else ('🏒 Вам выдана карточка игрока, завершившего карьеру!' if action=='retiredplayer' else '🆓 Вам выдана карточка свободного агента!')
                    await c.bot.send_message(target_id,f'{title}\n\n🏒 {player_name} · {ovr} OVR\n{card_details}')
                except Exception: pass
                label='Эксклюзивная карточка' if action=='exclusiveplayer' else ('Карточка из категории «Завершили карьеру»' if action=='retiredplayer' else 'Карточка из лиги «НСА»')
                await c.message.answer(f'✅ {label}: {player_name} · {ovr} OVR (шаблон #{card_id}) выдана игроку {target_id}.',reply_markup=admin_keyboard())
        elif action=='player':
            try: cid=int(parts[2])
            except (ValueError,IndexError): await c.answer('Игрок не найден.',show_alert=True); return
            async with Session() as s:
                target=await s.get(User,state.get('uid')) if state.get('kind')=='givecard' else None
                card=await s.get(Card,cid)
                if (state.get('kind')=='givecard' and not target) or not card or not card.active or card.source=='demo' or card.league!=state.get('league') or card.club!=state.get('club'):
                    await c.answer('Игрок или карточка больше недоступны.',show_alert=True); return
                if state.get('kind')=='promo':
                    ids=state['data'].setdefault('card_ids',[])
                    if card.id in ids: await c.answer('Эта карточка уже выбрана. Выберите другую.',show_alert=True); return
                    ids.append(card.id)
                elif state.get('kind')=='contest_create':
                    pass
                else:
                    s.add(OwnedCard(user_id=target.id,card_id=card.id,slot=''))
                    await audit(s,c.from_user.id,'givecard',target.id,str(card.id)); await s.commit()
                target_id=target.id if target else None; player_name=card.player_name; card_id=card.id; ovr=card.ovr
                card_details='\n'.join([f'📍 Позиция: {card.position}',f'🏒 Команда: {card.club}',f'🏆 Лига: {card.league}',f'🏷️ Редкость: {rarity_label(card.rarity)}',f'🌍 Страна: {card.country}']+([f'📅 Сезон: {card.season}'] if card.season else []))
            if state.get('kind')=='contest_create':
                data=state.setdefault('data',{})
                place=int(data.get('current_place',1))
                prize={'place':place,'type':'card','card_id':card_id,'label':f'🃏 {player_name} · {ovr} OVR'}
                data.setdefault('prizes',[]).append(prize)
                if place<int(data.get('places',1)):
                    data['current_place']=place+1
                    state['step']='place_prize_type'
                    kb=InlineKeyboardBuilder(); kb.button(text='🃏 Карточка',callback_data='adm:contests:placeprize:card'); kb.button(text='🪙 Монеты',callback_data='adm:contests:placeprize:coins'); kb.button(text='💎 Кристаллы',callback_data='adm:contests:placeprize:gems'); kb.button(text='💠 KOSH COINS',callback_data='adm:contests:placeprize:kosh_coins'); kb.button(text='⭐ Уровни Battle Pass',callback_data='adm:contests:placeprize:bp_levels'); kb.button(text='🎟 Premium Pass',callback_data='adm:contests:placeprize:premium'); kb.button(text='❌ Отмена',callback_data='adm:contests:cancel'); kb.adjust(1)
                    await c.message.answer(f'✅ Награда за {place} место: {html.escape(prize["label"])}\n\n🏅 <b>НАГРАДА ЗА {place+1} МЕСТО</b>\nВыберите тип награды:',parse_mode='HTML',reply_markup=kb.as_markup())
                else:
                    state['step']='duration'
                    prize_lines='\n'.join(f"{p['place']} место — {html.escape(p['label'])}" for p in data['prizes'])
                    await c.message.answer(f'✅ Все призы настроены:\n{prize_lines}\n\n⏳ Теперь укажите длительность конкурса: например 30м, 2ч, 3д или 1д12ч.',parse_mode='HTML')
            elif state.get('kind')=='promo':
                if len(state['data']['card_ids'])<state['data']['cards_count']:
                    state.update(step='cards',league='',club='')
                    kb=InlineKeyboardBuilder(); kb.button(text='🏒 КХЛ',callback_data='admcard:league:KHL'); kb.button(text='🇺🇸 НХЛ',callback_data='admcard:league:NHL'); kb.button(text='⭐ Легенды',callback_data='admcard:league:LEGENDS'); kb.button(text='🏆 Легенды КХЛ',callback_data='admcard:league:KHL_LEGENDS'); kb.button(text='💎 Эксклюзив',callback_data='admcard:league:EXCLUSIVE'); kb.button(text='🏒 Завершили карьеру',callback_data='admcard:league:RETIRED'); kb.button(text='🆓 НСА',callback_data='admcard:league:NFA'); kb.button(text='❌ Отмена',callback_data='admcard:cancel'); kb.adjust(1)
                    await c.message.answer(f'Выбрана карточка {player_name} · {ovr} OVR. Теперь выберите карточку {len(state["data"]["card_ids"])+1} из {state["data"]["cards_count"]}:',reply_markup=kb.as_markup())
                else:
                    state['step']='limit'; await c.message.answer('Все карточки выбраны. Шаг 7 из 7. Укажите максимальное число активаций. 0 — без ограничений.')
            else:
                admin_steps.pop(c.from_user.id,None)
                try: await c.bot.send_message(target_id,f'🃏 Вам выдана карточка!\n\n🏒 {player_name} · {ovr} OVR\n{card_details}')
                except Exception: pass
                await c.message.answer(f'✅ Карточка {player_name} · {ovr} OVR (шаблон #{card_id}) выдана игроку {target_id}.',reply_markup=admin_keyboard())
        await c.answer()

    @dp.callback_query(F.data.startswith('admdelete:'))
    async def admin_delete_player_callback(c:CallbackQuery):
        if not admin(c.from_user.id):
            await c.answer('⛔ Нет доступа.',show_alert=True); return
        action=c.data.split(':')
        if action[1]=='cancel':
            await c.message.edit_text('Удаление отменено.'); await c.answer(); return
        if action[1]!='confirm':
            await c.answer('Неизвестное действие.',show_alert=True); return
        uid=int(action[2])
        from sqlalchemy import delete, or_
        player_columns={'user_id','player_id','owner_id','inviter_id','invitee_id','sender_id','receiver_id','bidder_id','home_user_id','away_user_id','challenger_id','opponent_id','creator_id','participant_id','target_user_id'}
        preserved={'cards','pack_configs','tournament_prize_configs','seasons','promo_codes','audit_logs','app_settings','chemistry_pairs','users'}
        try:
            async with Session() as s:
                if not await s.get(User,uid):
                    await c.answer('Игрок не найден.',show_alert=True); return
                for table in reversed(Base.metadata.sorted_tables):
                    if table.name in preserved: continue
                    clauses=[table.c[name]==uid for name in player_columns if name in table.c]
                    if clauses: await s.execute(delete(table).where(or_(*clauses)))
                await s.execute(delete(User).where(User.id==uid))
                await audit(s,c.from_user.id,'delete_player',uid,'Полное удаление данных игрока из админ-панели')
                await s.commit()
        except Exception as e:
            print(f'Ошибка удаления игрока {uid}: {e}')
            await c.answer('Ошибка удаления. Транзакция отменена.',show_alert=True); return
        await c.message.edit_text(f'🗑 Все данные игрока {uid} удалены.'); await c.answer('Удалено.')

    @dp.message(Command('canceladmin'))
    async def cancel_admin_wizard(m):
        if not admin(m.from_user.id): return
        admin_steps.pop(m.from_user.id,None)
        admin_auction_steps.pop(m.from_user.id,None)
        async with Session() as session:
            saved=await session.get(AppSetting,f'admin_auction_state:{m.from_user.id}')
            if saved is not None:
                await session.delete(saved)
                await session.commit()
        await m.answer('❎ Пошаговый ввод отменён.',reply_markup=admin_keyboard())

    @dp.callback_query(F.data.startswith('banloot:'))
    async def banloot_setup_callback(c:CallbackQuery):
        if not admin(c.from_user.id):
            await c.answer('Нет доступа.',show_alert=True); return
        state=admin_steps.get(c.from_user.id)
        if not state or state.get('kind')!='banloot' or state.get('step')!='options':
            await c.answer('Начните настройку заново из админ-панели.',show_alert=True); return
        parts=c.data.split(':'); action=parts[1]
        if action=='cancel':
            admin_steps.pop(c.from_user.id,None); await c.message.edit_text('Настройка раздачи отменена.'); await c.answer(); return
        if action=='toggle':
            key='loot_cards' if parts[2]=='cards' else 'loot_currency'
            state[key]=not state.get(key,False)
            kb=InlineKeyboardBuilder()
            kb.button(text=f'🃏 Карточки: {"ВКЛ" if state["loot_cards"] else "ВЫКЛ"}',callback_data='banloot:toggle:cards')
            kb.button(text=f'💰 Валюта: {"ВКЛ" if state["loot_currency"] else "ВЫКЛ"}',callback_data='banloot:toggle:currency')
            kb.button(text='🚀 Начать регистрацию',callback_data='banloot:start')
            kb.button(text='❌ Отмена',callback_data='banloot:cancel'); kb.adjust(1)
            await c.message.edit_reply_markup(reply_markup=kb.as_markup()); await c.answer(); return
        if action!='start' or not (state.get('loot_cards') or state.get('loot_currency')):
            await c.answer('Выберите хотя бы один вид имущества.',show_alert=True); return
        uid=state['loot_uid']; include_cards=state['loot_cards']; include_currency=state['loot_currency']
        async with Session() as s:
            setting=await s.get(AppSetting,'ban_loot_giveaway')
            if setting and setting.setting_value:
                try: existing=json.loads(setting.setting_value)
                except Exception: existing={}
                if existing.get('status') in ('registration','drawing'):
                    await c.answer('Уже идёт другая раздача.',show_alert=True); return
            target=await s.get(User,uid)
            if not target or not target.is_banned:
                await c.answer('Забаненный игрок не найден.',show_alert=True); return
            cards=(await s.scalars(select(OwnedCard).where(OwnedCard.user_id==uid))).all() if include_cards else []
            coins,gems=(target.coins,target.gems) if include_currency else (0,0)
            if not cards and not coins and not gems:
                await c.answer('Выбранных активов для раздачи нет.',show_alert=True); return
            started=now()
            giveaway_id=str(int(started.timestamp()*1000))
            payload={'giveaway_id':giveaway_id,'status':'registration','banned_user_id':uid,'cards':include_cards,'currency':include_currency,'owned_card_ids':[x.id for x in cards],'coins':coins,'gems':gems,'participants':[],'started_at':started.isoformat(),'ends_at':(started+timedelta(minutes=10)).isoformat(),'finished_at':None,'admin_id':c.from_user.id}
            serialized=json.dumps(payload,ensure_ascii=False)
            if setting: setting.setting_value=serialized
            else: s.add(AppSetting(setting_key='ban_loot_giveaway',setting_value=serialized))
            s.add(AppSetting(setting_key=f'ban_loot_giveaway_history:{giveaway_id}',setting_value=serialized))
            await audit(s,c.from_user.id,'ban_loot_giveaway_started',uid,f'cards={include_cards};currency={include_currency};owned_cards={len(cards)};coins={coins};gems={gems}')
            recipients=(await s.scalars(select(User.id).where(User.is_banned.is_(False)))).all()
            await s.commit()
        admin_steps.pop(c.from_user.id,None)
        notice='🎲 <b>НАЧАЛАСЬ РАЗДАЧА ИМУЩЕСТВА ЗАБАНЕННОГО ИГРОКА!</b>\n\nЧтобы принять участие, отправьте сообщением слово <b>Раздача</b>.\nРегистрация продлится 10 минут. После этого бот автоматически распределит призы случайным образом. Кому-то достанется несколько карточек и валюта, кому-то — только карточка или только валюта. Удачи!'
        sent=0
        for rid in recipients:
            try: await c.bot.send_message(rid,notice,parse_mode='HTML'); sent+=1
            except Exception: pass
        await c.message.edit_text(f'✅ Раздача запущена. Уведомлено игроков: {sent}. Регистрация завершится через 10 минут.',reply_markup=admin_keyboard())
        await c.answer('Регистрация открыта.')

    @dp.message(lambda m: (m.text or '').strip().casefold()=='раздача')
    async def ban_loot_join(m:Message):
        async with Session() as s:
            setting=await s.get(AppSetting,'ban_loot_giveaway')
            if not setting or not setting.setting_value:
                await m.answer('Сейчас регистрация на раздачу не открыта.'); return
            try: data=json.loads(setting.setting_value)
            except Exception: data={}
            if data.get('status')!='registration' or now()>=datetime.fromisoformat(data.get('ends_at','1970-01-01T00:00:00+00:00')):
                await m.answer('Регистрация на раздачу уже завершена.'); return
            if m.from_user.id in data.get('participants',[]):
                await m.answer('✅ Вы уже зарегистрированы на раздачу. Ожидайте окончания регистрации!'); return
            user=await s.get(User,m.from_user.id)
            if not user or user.is_banned:
                await m.answer('Участвовать могут только зарегистрированные незаблокированные игроки.'); return
            data.setdefault('participants',[]).append(m.from_user.id)
            setting.setting_value=json.dumps(data,ensure_ascii=False)
            await s.commit()
        await m.answer('✅ Вы зарегистрированы! После окончания 10-минутной регистрации бот автоматически распределит призы.')

    @dp.message(lambda m: m.from_user and m.from_user.id in _broadcast_drafts)
    async def admin_broadcast_message(m:Message):
        if not admin(m.from_user.id):
            _broadcast_drafts.pop(m.from_user.id,None)
            return
        if (m.text or '').strip()=='/cancelbroadcast':
            _broadcast_drafts.pop(m.from_user.id,None)
            await m.answer('Рассылка отменена.',reply_markup=admin_keyboard())
            return
        if m.text and m.text.startswith('/'):
            await m.answer('Отправьте содержимое рассылки или /cancelbroadcast для отмены.')
            return
        _broadcast_drafts[m.from_user.id]={
            'stage':'ready','chat_id':m.chat.id,'message_id':m.message_id
        }
        async with Session() as s:
            recipients=await s.scalar(
                select(func.count(User.id)).where(User.is_banned.is_(False))
            ) or 0
        kb=InlineKeyboardBuilder()
        kb.button(text='🚀 Подтвердить рассылку',callback_data='adm:broadcast:send')
        kb.button(text='❌ Отменить',callback_data='adm:broadcast:cancel')
        kb.adjust(1)
        await m.answer(
            f'📢 Сообщение готово к отправке.\nПолучателей: <b>{recipients}</b> '
            '(зарегистрированные незаблокированные игроки).\n\n'
            'Проверьте исходное сообщение. Рассылка начнётся только после подтверждения.',
            parse_mode='HTML',reply_markup=kb.as_markup()
        )

    @dp.message(lambda m: (m.text or '').strip().casefold()=='участвую')
    async def contest_join(m:Message):
        async with Session() as s:
            active=(await s.scalars(select(AppSetting).where(
                AppSetting.setting_key.like('contest_history:%')
            ).order_by(desc(AppSetting.setting_key)).limit(50))).all()
            current=None
            for row in active:
                try: data=json.loads(row.setting_value or '{}')
                except Exception: continue
                ends=datetime.fromisoformat(data.get('ends_at',''))
                if ends.tzinfo is None: ends=ends.replace(tzinfo=timezone.utc)
                if data.get('status')=='active' and ends>now():
                    current=row; break
            if not current:
                await m.answer('Сейчас нет открытых конкурсов. Следите за объявлениями!'); return
            data=json.loads(current.setting_value or '{}')
            if m.from_user.id in [int(x) for x in data.get('participants',[])]:
                await m.answer('Вы уже участвуете в конкурсе!'); return
            user=await s.get(User,m.from_user.id)
            if not user:
                await m.answer('Сначала нажмите /start, чтобы зарегистрироваться.'); return
            if user.is_banned:
                await m.answer('Заблокированные аккаунты не могут участвовать в конкурсах.'); return
            data.setdefault('participants',[]).append(m.from_user.id)
            current.setting_value=json.dumps(data,ensure_ascii=False)
            await s.commit()
            count=len(data['participants'])
        await m.answer(f'✅ Вы участвуете в конкурсе!\nУчастников сейчас: {count}. Удачи! 🎉')

    @dp.message(lambda m: m.from_user and m.from_user.id in admin_steps and admin_steps[m.from_user.id].get('kind')=='guessphoto_add' and bool(m.photo))
    async def guessphoto_upload_handler(m:Message):
        if not admin(m.from_user.id): return
        state=admin_steps.get(m.from_user.id) or {}
        if state.get('step')!='photo' or not state.get('player_name'):
            await m.answer('Сначала укажите имя игрока командой /guessphoto_add.'); return
        photo_id=m.photo[-1].file_id
        player_name=state['player_name']
        async with Session() as s:
            player=GuessPhotoPlayer(player_name=player_name,photo_file_id=photo_id,active=True,created_by=m.from_user.id)
            s.add(player)
            await s.flush()
            pid=player.id
            await audit(s,m.from_user.id,'guessphoto_added',pid,player_name)
            await s.commit()
        admin_steps.pop(m.from_user.id,None)
        await m.answer('Загадка #'+str(pid)+' добавлена: '+player_name+'. Посмотреть статистику: /guessphoto_stats',reply_markup=admin_keyboard())

    @dp.message(lambda m: m.from_user.id in admin_steps)
    async def admin_wizard_input(m:Message):
        state=admin_steps.get(m.from_user.id)
        if not state or not admin(m.from_user.id) or not m.text: return
        kind=state['kind']; step=state['step']
        try:
            if kind=='adminquest':
                data=state.setdefault('data',{})
                if step=='title':
                    title=' '.join(m.text.strip().split())
                    if not title or len(title)>160: await m.answer('Название — от 1 до 160 символов.'); return
                    data['title']=title; state['step']='description'
                    await m.answer('Введите полный текст задания, который увидят игроки.')
                elif step=='description':
                    description=m.text.strip()
                    if not description or len(description)>1500: await m.answer('Текст задания должен быть от 1 до 1500 символов.'); return
                    data['description']=description; state['step']='condition'
                    kb=InlineKeyboardBuilder()
                    for label,key in [('🎯 Забить голы','goals'),('🏆 Выиграть матчи','wins'),('🏒 Сыграть матчи','games'),('🔥 Победы подряд','win_streak'),('📦 Открыть паки','packs')]:
                        kb.button(text=label,callback_data=f'admq:condition:{key}')
                    kb.button(text='❌ Отмена',callback_data='adm:adminquests'); kb.adjust(1)
                    await m.answer('Выберите условие задания:',reply_markup=kb.as_markup())
                elif step=='target':
                    value=int(m.text.strip())
                    if value<1 or value>100000: await m.answer('Укажите число от 1 до 100000.'); return
                    data['target']=value; state['step']='reward'
                    kb=InlineKeyboardBuilder()
                    for label,key in [('🪙 Монеты','coins'),('💎 Кристаллы','gems'),('🎟 Premium Pass','premium'),('⭐ Уровни Battle Pass','bp_levels'),('📦 Пак','pack'),('🃏 Карточка','card'),('🎁 Другое (текст)','other')]:
                        kb.button(text=label,callback_data=f'admq:reward:{key}')
                    kb.adjust(1)
                    await m.answer('Выберите награду:',reply_markup=kb.as_markup())
                elif step=='reward_amount':
                    value=int(m.text.strip()); reward=data['reward_type']
                    maximum=100000000 if reward=='coins' else (1000000 if reward=='gems' else 100)
                    if value<1 or value>maximum: await m.answer(f'Введите число от 1 до {maximum:,}.'); return
                    data['reward_amount']=value
                    await admin_quest_finish_create(m,state)
                elif step=='reward_text':
                    value=m.text.strip()
                    if not value or len(value)>1000: await m.answer('Текст награды должен быть от 1 до 1000 символов.'); return
                    data['reward_text']=value
                    await admin_quest_finish_create(m,state)
                elif step=='reward_card_name':
                    name=' '.join(m.text.strip().split())
                    async with Session() as s:
                        card=await s.scalar(select(Card).where(Card.active.is_(True),Card.source!='demo',Card.player_name.ilike(f'%{name}%')).order_by(Card.ovr.desc(),Card.id.desc()).limit(1))
                    if not card: await m.answer('Не нашёл активную карточку с таким именем. Попробуйте другое написание.'); return
                    data['reward_card_name']=card.player_name
                    await admin_quest_finish_create(m,state)
                return
            if kind=='guessphoto_add' and step=='name':
                player_name=' '.join(m.text.strip().split())
                if len(player_name)<3 or len(player_name)>120:
                    await m.answer('Имя должно содержать от 3 до 120 символов.'); return
                state['player_name']=player_name
                state['step']='photo'
                await m.answer('Имя сохранено: '+player_name+'. Теперь отправьте фотографию как фото, не файлом.')
                return
            if kind=='contest_create':
                data=state.setdefault('data',{})
                if step=='places_count':
                    places=int(m.text.strip())
                    if places<1 or places>10:
                        await m.answer('Укажите от 1 до 10 призовых мест.'); return
                    data['places']=places
                    data['prizes']=[]
                    data['current_place']=1
                    state['step']='place_prize_type'
                    kb=InlineKeyboardBuilder()
                    kb.button(text='🃏 Карточка',callback_data='adm:contests:placeprize:card')
                    kb.button(text='🪙 Монеты',callback_data='adm:contests:placeprize:coins')
                    kb.button(text='💎 Кристаллы',callback_data='adm:contests:placeprize:gems')
                    kb.button(text='💠 KOSH COINS',callback_data='adm:contests:placeprize:kosh_coins')
                    kb.button(text='⭐ Уровни Battle Pass',callback_data='adm:contests:placeprize:bp_levels')
                    kb.button(text='🎟 Premium Pass',callback_data='adm:contests:placeprize:premium')
                    kb.button(text='❌ Отмена',callback_data='adm:contests:cancel')
                    kb.adjust(1)
                    await m.answer('🏅 <b>НАГРАДА ЗА 1 МЕСТО</b>\nВыберите тип награды:',parse_mode='HTML',reply_markup=kb.as_markup())
                elif step=='place_prize_value':
                    value=int(m.text.strip())
                    prize_type=data.get('current_prize_type')
                    place=int(data.get('current_place',1))
                    prize={'place':place,'type':prize_type}
                    if prize_type=='card':
                        async with Session() as s:
                            card=await s.get(Card,value)
                            if not card or not card.active:
                                await m.answer('Активная карточка с таким ID не найдена. Введите ID ещё раз.'); return
                            prize['card_id']=card.id
                            prize['label']=f'🃏 {card.player_name} · {card.ovr} OVR'
                    elif prize_type in ('coins','gems','kosh_coins','bp_levels'):
                        maximum=100000000 if prize_type=='coins' else (1000000 if prize_type=='gems' else (100000000 if prize_type=='kosh_coins' else 100))
                        if value<1 or value>maximum:
                            await m.answer(f'Введите число от 1 до {maximum:,}.'); return
                        prize['amount']=value
                        prize['label']=f'{value:,} '+('🪙 монет' if prize_type=='coins' else ('💎 кристаллов' if prize_type=='gems' else ('💠 KOSH COINS' if prize_type=='kosh_coins' else '⭐ уровней Battle Pass')))
                    else:
                        await m.answer('Выберите тип награды кнопкой.'); return
                    data['prizes'].append(prize)
                    if place<int(data['places']):
                        data['current_place']=place+1
                        state['step']='place_prize_type'
                        kb=InlineKeyboardBuilder()
                        kb.button(text='🃏 Карточка',callback_data='adm:contests:placeprize:card')
                        kb.button(text='🪙 Монеты',callback_data='adm:contests:placeprize:coins')
                        kb.button(text='💎 Кристаллы',callback_data='adm:contests:placeprize:gems')
                        kb.button(text='💠 KOSH COINS',callback_data='adm:contests:placeprize:kosh_coins')
                        kb.button(text='⭐ Уровни Battle Pass',callback_data='adm:contests:placeprize:bp_levels')
                        kb.button(text='🎟 Premium Pass',callback_data='adm:contests:placeprize:premium')
                        kb.button(text='❌ Отмена',callback_data='adm:contests:cancel')
                        kb.adjust(1)
                        await m.answer(f"✅ Награда за {place} место: {html.escape(prize['label'])}\n\n🏅 <b>НАГРАДА ЗА {place+1} МЕСТО</b>\nВыберите тип награды:",parse_mode='HTML',reply_markup=kb.as_markup())
                    else:
                        state['step']='duration'
                        prize_lines='\n'.join(f"{p['place']} место — {html.escape(p['label'])}" for p in data['prizes'])
                        await m.answer(f"✅ Все призы настроены:\n{prize_lines}\n\n⏳ Теперь укажите длительность конкурса: например 30м, 2ч, 3д или 1д12ч.",parse_mode='HTML')
                elif step=='duration':
                    import re
                    raw=m.text.strip().lower().replace(' ','')
                    match=re.fullmatch(r'(?:(\d+)д)?(?:(\d+)ч)?(?:(\d+)м)?',raw)
                    if not match or not any(match.groups()):
                        await m.answer('Формат длительности: 30м, 2ч, 3д или 1д12ч.'); return
                    minutes=int(match.group(1) or 0)*1440+int(match.group(2) or 0)*60+int(match.group(3) or 0)
                    if minutes<1 or minutes>43200:
                        await m.answer('Длительность должна быть от 1 минуты до 30 дней.'); return
                    created=now(); ends=created+timedelta(minutes=minutes)
                    cid=str(int(created.timestamp()*1000))
                    data['ends_at']=ends.astimezone(timezone.utc).isoformat()
                    payload={'contest_id':cid,'prizes':data['prizes'],'places':data['places'],
                        'status':'active','created_at':created.isoformat(),'ends_at':data['ends_at'],
                        'admin_id':m.from_user.id,'admin_name':m.from_user.full_name,'participants':[],'winners':[]}
                    prize_lines='\n'.join(f"{p['place']} место — {html.escape(p['label'])}" for p in data['prizes'])
                    announcement=(f"🎉 <b>НОВЫЙ КОНКУРС!</b>\n\n"
                        f"🎁 <b>ПРИЗЫ:</b>\n{prize_lines}\n\n"
                        f"⏳ <b>Длительность:</b> {raw}\n"
                        f"🏁 <b>Завершение:</b> {format_msk(ends)} МСК\n\n"
                        "Для участия просто напишите: <b>Участвую</b>")
                    async with Session() as s:
                        s.add(AppSetting(setting_key=f'contest_history:{cid}',setting_value=json.dumps(payload,ensure_ascii=False)))
                        await audit(s,m.from_user.id,'contest_create',int(cid),f"prizes={json.dumps(data['prizes'],ensure_ascii=False)} ends={data['ends_at']}")
                        await s.commit()
                    sent=failed=0; last_id=0
                    while True:
                        async with Session() as s:
                            ids=(await s.scalars(select(User.id).where(User.id>last_id,User.is_banned.is_(False)).order_by(User.id).limit(400))).all()
                        if not ids: break
                        for uid in ids:
                            try: await m.bot.send_message(uid,announcement,parse_mode='HTML'); sent+=1
                            except Exception: failed+=1
                            await asyncio.sleep(0.05)
                        last_id=ids[-1]
                    admin_steps.pop(m.from_user.id,None)
                    await m.answer(f"✅ Конкурс создан!\nПризы:\n{prize_lines}\nДлительность: {raw}\nID: {cid}\nРассылка: доставлено {sent}, ошибок {failed}.",reply_markup=admin_keyboard(),parse_mode='HTML')
                return
            if kind=='tournament_prize' and step=='amounts':
                parts=m.text.replace(',',' ').split()
                if len(parts)!=2:
                    await m.answer('Формат: МОНЕТЫ АЛМАЗЫ, например 12000 25.'); return
                coins,gems=map(int,parts)
                if coins<0 or gems<0 or coins>100000000 or gems>1000000: raise ValueError()
                place=state['place']
                async with Session() as s:
                    cfg=await s.get(TournamentPrizeConfig,place)
                    if cfg: cfg.coins=coins; cfg.gems=gems
                    else: s.add(TournamentPrizeConfig(place=place,coins=coins,gems=gems))
                    await audit(s,m.from_user.id,'tournament_prize_update',place,f'{coins}:{gems}')
                    await s.commit()
                admin_steps.pop(m.from_user.id,None)
                await m.answer(f'✅ Награда за {place} место обновлена: {coins} 🪙 + {gems} 💎',reply_markup=admin_keyboard())
                return
            if kind=='tournament_rename' and step=='title':
                title=m.text.strip()
                if not title or len(title)>100:
                    await m.answer('Название должно содержать от 1 до 100 символов.'); return
                tid=state['tournament_id']
                async with Session() as s:
                    t=await s.get(DailyTournament,tid)
                    if not t:
                        await m.answer('Турнир не найден.'); admin_steps.pop(m.from_user.id,None); return
                    t.title=title
                    await audit(s,m.from_user.id,'tournament_renamed',tid,title)
                    await s.commit()
                admin_steps.pop(m.from_user.id,None)
                await m.answer(f'✅ Название турнира изменено: «{title}».',reply_markup=admin_keyboard())
                return
            if kind=='tournament_end' and step=='datetime':
                try:
                    from datetime import datetime
                    parsed=datetime.strptime(m.text.strip(),'%Y-%m-%d %H:%M').replace(tzinfo=MOSCOW)
                    if parsed<=now(): raise ValueError()
                except ValueError:
                    await m.answer('Укажите будущую дату и время: ГГГГ-ММ-ДД ЧЧ:ММ (МСК).'); return
                tid=state['tournament_id']
                async with Session() as s:
                    t=await s.get(DailyTournament,tid)
                    if not t or t.status!='open':
                        admin_steps.pop(m.from_user.id,None); await m.answer('Турнир уже закрыт или удалён.'); return
                    t.ends_at=parsed
                    await audit(s,m.from_user.id,'tournament_end_changed',tid,parsed.isoformat())
                    await s.commit()
                admin_steps.pop(m.from_user.id,None)
                await m.answer(f'✅ Время окончания турнира изменено: {parsed:%d.%m.%Y %H:%M} МСК.',reply_markup=admin_keyboard())
                return
            if kind=='tournament' and step=='date':
                title=m.text.strip()
                if not title or len(title)>100:
                    await m.answer('Название должно содержать от 1 до 100 символов.'); return
                async with Session() as s:
                    t=DailyTournament(tournament_date=str(int(now().timestamp())),title=title,status='closed')
                    s.add(t); await s.commit(); await s.refresh(t)
                    tid=t.id
                admin_steps.pop(m.from_user.id,None)
                kb=InlineKeyboardBuilder()
                kb.button(text='🟢 Запустить турнир',callback_data=f'adm:tournament_start:{tid}')
                kb.button(text='❌ Отмена',callback_data='adm:tournaments'); kb.adjust(1)
                await m.answer(f'Новый турнир «{title}» создан. Он не привязан к календарной дате. Нажмите «Запустить турнир», чтобы открыть приём матчей.',reply_markup=kb.as_markup())
                return
            if kind=='support_reply' and step=='reply':
                reply_text=m.text.strip()
                if not reply_text or len(reply_text)>3000:
                    await m.answer('Ответ должен содержать текст до 3000 символов.'); return
                message_id=state['message_id']
                async with Session() as s:
                    item=await s.get(SupportMessage,message_id)
                    if not item:
                        await m.answer('Сообщение не найдено.'); admin_steps.pop(m.from_user.id,None); return
                    target=item.user_id
                    item.admin_reply=reply_text
                    item.status='read'
                    await s.commit()
                try:
                    admin_name=m.from_user.full_name or 'Администратор'
                    await m.bot.send_message(target,f'✉️ Ответ администрации на ваше сообщение #{message_id}:\n👤 Ответил: {admin_name} (ID {m.from_user.id})\n\n{reply_text}')
                except Exception:
                    await m.answer('⚠️ Ответ сохранён, но не доставлен. Обращение осталось во входящих — его можно открыть и повторить отправку.')
                else:
                    async with Session() as s:
                        item=await s.get(SupportMessage,message_id)
                        if item and item.admin_reply==reply_text:
                            item.status='answered'
                            await s.commit()
                    await m.answer('✅ Ответ отправлен игроку.',reply_markup=admin_keyboard())
                admin_steps.pop(m.from_user.id,None)
                return
            if kind in ('medal_award','medal_manage'):
                value=(m.text or '').strip()
                if value.startswith('/'):
                    await m.answer('Введите Telegram ID игрока или нажмите «Отмена».'); return
                try: target_id=int(value)
                except ValueError:
                    await m.answer('ID должен быть числом. Введите Telegram ID ещё раз.'); return
                async with Session() as s:
                    user=await s.get(User,target_id)
                    if not user:
                        await m.answer('Игрок не найден. Проверьте ID и попробуйте ещё раз.'); return
                    player_name=html.escape(str(user.team_name if user.team_name and user.team_name!='Моя команда' else user.first_name or target_id))
                    if kind=='medal_award':
                        catalog=await load_medal_catalog(s)
                        player_setting=await s.get(AppSetting,f'player_medals:{target_id}')
                        try: owned=json.loads(player_setting.setting_value or '[]') if player_setting else []
                        except (TypeError,ValueError): owned=[]
                        owned_ids={str(x.get('id')) for x in owned if isinstance(x,dict)}
                        available=[x for x in catalog if isinstance(x,dict) and x.get('id') and str(x.get('id')) not in owned_ids]
                    else:
                        player_setting=await s.get(AppSetting,f'player_medals:{target_id}')
                        try: available=json.loads(player_setting.setting_value or '[]') if player_setting else []
                        except (TypeError,ValueError): available=[]
                        if not isinstance(available,list): available=[]
                if not available:
                    await m.answer((f'У игрока {player_name} уже есть все медали из каталога.' if kind=='medal_award' else f'У игрока {player_name} нет выданных медалей.')+' Введите другой ID или нажмите /canceladmin.',parse_mode='HTML'); return
                admin_steps.pop(m.from_user.id,None)
                kb=InlineKeyboardBuilder()
                for medal in available:
                    if not isinstance(medal,dict): continue
                    mid=str(medal.get('id') or '')
                    if not mid: continue
                    label=f'{medal.get("emoji","🏅")} {medal.get("name","Медаль")}'
                    if kind=='medal_award': callback=f'adm:medal_award_select:{target_id}:{mid}'
                    else: callback=f'adm:medal_remove:{target_id}:{mid}'
                    kb.button(text=label[:60],callback_data=callback)
                kb.button(text='❌ Отмена',callback_data='adm:medal_manage_cancel'); kb.adjust(1)
                title='ДОСТУПНЫЕ МЕДАЛИ' if kind=='medal_award' else 'МЕДАЛИ ИГРОКА'
                prompt='Выберите медаль, которой наградить игрока.' if kind=='medal_award' else 'Выберите медаль, которую нужно удалить у этого игрока.'
                await m.answer(f'🏅 <b>{title}</b>\nИгрок: {player_name}\nID: <code>{target_id}</code>\n\n{prompt}',parse_mode='HTML',reply_markup=kb.as_markup())
                return
            if kind=='medal':
                data=state.setdefault('data',{})
                value=(m.text or '').strip()
                if value.startswith('/'):
                    await m.answer('Отправьте значение текущего шага или нажмите «Отмена».'); return
                if step=='name':
                    if not value or len(value)>60: await m.answer('Название должно содержать от 1 до 60 символов.'); return
                    data['name']=value; state['step']='emoji'; await m.answer('Шаг 2 из 5. Отправьте эмодзи медали.')
                elif step=='emoji':
                    if not value or len(value)>16: await m.answer('Отправьте один эмодзи или короткую комбинацию эмодзи.'); return
                    data['emoji']=value; state['step']='description'; await m.answer('Шаг 3 из 5. Введите описание медали (до 240 символов).')
                elif step=='description':
                    if not value or len(value)>240: await m.answer('Описание должно содержать от 1 до 240 символов.'); return
                    data['description']=value; state['step']='coins'; await m.answer('Шаг 4 из 5. Сколько игровых монет 🪙 выдавать вместе с медалью? Введите 0, если без награды.')
                elif step=='coins':
                    try: amount=int(value)
                    except ValueError: await m.answer('Введите целое число монет.'); return
                    if amount<0 or amount>1000000000: await m.answer('Количество монет должно быть от 0 до 1 000 000 000.'); return
                    data['coins']=amount; state['step']='gems'; await m.answer('Шаг 5 из 5. Сколько кристаллов 💎 выдавать? Введите 0, если без награды.')
                elif step=='gems':
                    try: amount=int(value)
                    except ValueError: await m.answer('Введите целое число кристаллов.'); return
                    if amount<0 or amount>1000000: await m.answer('Количество кристаллов должно быть от 0 до 1 000 000.'); return
                    data['gems']=amount; state['step']='confirm'
                    kb=InlineKeyboardBuilder(); kb.button(text='✅ Создать медаль',callback_data='adm:medal:confirm'); kb.button(text='❌ Отмена',callback_data='adm:medal:cancel'); kb.adjust(1)
                    reward_lines=[]
                    if data['coins']: reward_lines.append(f'+{data["coins"]:,} 🪙')
                    if data['gems']: reward_lines.append(f'+{data["gems"]} 💎')
                    reward_text=' · '.join(reward_lines) if reward_lines else 'Наград за медаль нет'
                    await m.answer(f'🔎 <b>ПРОВЕРЬТЕ МЕДАЛЬ</b>\n\n{html.escape(data["emoji"])} <b>{html.escape(data["name"])}</b>\n{html.escape(data["description"])}\nНаграда: {reward_text}\n\nСоздать медаль?',parse_mode='HTML',reply_markup=kb.as_markup())
                return
            if kind=='promo':
                data=state.setdefault('data',{})
                if step=='code':
                    code=m.text.strip().upper()
                    if not code or len(code)>40 or not code.replace('_','').isalnum():
                        await m.answer('Код должен содержать только латинские буквы, цифры и знак _. Введите ещё раз.'); return
                    async with Session() as s:
                        if await s.get(PromoCode,code): await m.answer('Такой промокод уже существует. Придумайте другой.'); return
                    data['code']=code; state['step']='coins'
                    await m.answer('Шаг 2 из 9. Сколько игровых монет выдавать? 0 — без монет.')
                elif step=='coins':
                    value=int(m.text.strip())
                    if value<0: raise ValueError()
                    data['coins']=value; state['step']='gems'
                    await m.answer('Шаг 3 из 9. Сколько алмазов выдавать? 0 — без алмазов.')
                elif step=='gems':
                    value=int(m.text.strip())
                    if value<0: raise ValueError()
                    data['gems']=value; state['step']='kosh'
                    await m.answer('Шаг 4 из 9. Сколько KOSH COINS выдавать? 0 — без KOSH COINS.')
                elif step=='kosh':
                    value=int(m.text.strip())
                    if value<0: raise ValueError()
                    data['kosh_coins']=value; state['step']='xp'
                    await m.answer('Шаг 5 из 9. Сколько XP Battle Pass начислить? 0 — без XP.')
                elif step=='xp':
                    value=int(m.text.strip())
                    if value<0 or value>100000: raise ValueError()
                    data['xp']=value; state['step']='premium'
                    await m.answer('Шаг 6 из 9. Подарить Premium Battle Pass? Ответьте да или нет.')
                elif step=='premium':
                    value=m.text.strip().lower()
                    if value not in ('да','нет','yes','no'): await m.answer('Ответьте «да» или «нет».'); return
                    data['premium']=value in ('да','yes'); state['step']='topup_bonus'
                    await m.answer('Шаг 7 из 9. Какой процент бонуса давать при пополнении? Введите целое число от 0 до 10000. 0 — без процентного бонуса.')
                elif step=='topup_bonus':
                    value=int(m.text.strip())
                    if value<0 or value>10000: raise ValueError()
                    data['topup_bonus_percent']=value; state['step']='cards_count'
                    await m.answer('Шаг 8 из 9. Сколько разных карточек игроков будет выдаваться за промокод? Укажите число от 0 до 20.')
                elif step=='cards_count':
                    count=int(m.text.strip())
                    if count<0 or count>20: raise ValueError()
                    data['card_ids']=[]; data['cards_count']=count
                    if count:
                        state['step']='cards'
                        kb=InlineKeyboardBuilder(); kb.button(text='🏒 КХЛ',callback_data='admcard:league:KHL'); kb.button(text='🇺🇸 НХЛ',callback_data='admcard:league:NHL'); kb.button(text='⭐ Легенды',callback_data='admcard:league:LEGENDS'); kb.button(text='🏆 Легенды КХЛ',callback_data='admcard:league:KHL_LEGENDS'); kb.button(text='💎 Эксклюзив',callback_data='admcard:league:EXCLUSIVE'); kb.button(text='🏒 Завершили карьеру',callback_data='admcard:league:RETIRED'); kb.button(text='🆓 НСА',callback_data='admcard:league:NFA'); kb.button(text='❌ Отмена',callback_data='admcard:cancel'); kb.adjust(1)
                        await m.answer(f'Выберите карточку 1 из {count}:',reply_markup=kb.as_markup())
                    else:
                        state['step']='limit'; await m.answer('Шаг 9 из 9. Укажите максимальное число активаций. 0 — без ограничений.')
                elif step=='limit':
                    limit=int(m.text.strip())
                    if limit<0: raise ValueError()
                    if not any((data.get('coins',0),data.get('gems',0),data.get('kosh_coins',0),data.get('xp',0),data.get('premium',False),data.get('card_ids',[]),data.get('topup_bonus_percent',0))):
                        await m.answer('Укажите хотя бы одну награду или процентный бонус к пополнению.'); return
                    async with Session() as s:
                        s.add(PromoCode(code=data['code'],reward_coins=data['coins'],reward_gems=data['gems'],
                            reward_kosh_coins=data['kosh_coins'],reward_xp=data['xp'],topup_bonus_percent=data['topup_bonus_percent'],
                            reward_premium=data['premium'],reward_card_ids=data.get('card_ids',[]),max_uses=limit,uses_count=0,active=True))
                        await audit(s,m.from_user.id,'promo_create',0,f'{data["code"]}:{data["coins"]}:{data["gems"]}:{data["xp"]}:{data["premium"]}:{limit}')
                        await s.commit()
                    admin_steps.pop(m.from_user.id,None)
                    await m.answer(f'✅ Промокод {data["code"]} создан!\nНаграда: {data["kosh_coins"]} KOSH COINS · {data["coins"]} 🪙 · {data["gems"]} 💎 · {data["xp"]} XP · Premium: {"да" if data["premium"] else "нет"}\nБонус к пополнению: +{data["topup_bonus_percent"]}%\nЛимит: {limit if limit else "без ограничений"}',reply_markup=admin_keyboard())
                return
            if kind in ('setallcoins','setallgems') and step=='amount':
                amount=int(m.text.strip())
                if amount<0 or amount>1000000000: raise ValueError()
                state['amount']=amount; state['step']='confirm'
                currency='монет 🪙' if kind=='setallcoins' else 'кристаллов 💎'
                kb=InlineKeyboardBuilder()
                kb.button(text='✅ Подтвердить для всех',callback_data='adm:setall:confirm')
                kb.button(text='❌ Отмена',callback_data='adm:setall:cancel'); kb.adjust(1)
                await m.answer(f'⚠️ <b>Подтвердите массовое изменение</b>\n\nКаждому зарегистрированному игроку будет установлен баланс <b>{amount:,} {currency}</b>. Старый баланс будет заменён.\nИгроки получат уведомление.\n\nПродолжить?',parse_mode='HTML',reply_markup=kb.as_markup())
                return
            if step=='user':
                try:
                    uid=int(m.text.strip())
                except ValueError:
                    await m.answer('Введите числовой Telegram ID без имени и фамилии.'); return
                async with Session() as s:
                    if not await s.get(User,uid):
                        await m.answer('Игрок с таким Telegram ID не найден.'); return
                state['uid']=uid
                if kind in ('givecoins','givegems','givekoshcoins'):
                    state['step']='amount'
                    await m.answer('Шаг 2 из 2. Введите количество валюты. Например: 500 начислит 500, а -200 спишет 200.')
                elif kind=='givecard':
                    state['step']='league'
                    kb=InlineKeyboardBuilder(); kb.button(text='🏒 КХЛ',callback_data='admcard:league:KHL'); kb.button(text='🇺🇸 НХЛ',callback_data='admcard:league:NHL'); kb.button(text='⭐ Легенды',callback_data='admcard:league:LEGENDS'); kb.button(text='🏆 Легенды КХЛ',callback_data='admcard:league:KHL_LEGENDS'); kb.button(text='💎 Эксклюзив',callback_data='admcard:league:EXCLUSIVE'); kb.button(text='🏒 Завершили карьеру',callback_data='admcard:league:RETIRED'); kb.button(text='🆓 НСА',callback_data='admcard:league:NFA'); kb.button(text='❌ Отмена',callback_data='admcard:cancel'); kb.adjust(1)
                    await m.answer('Шаг 2 из 4. Выберите лигу карточки:',reply_markup=kb.as_markup())
                elif kind=='givepremium':
                    async with Session() as s:
                        bp=await s.scalar(select(BattlePassProgress).where(BattlePassProgress.user_id==uid,BattlePassProgress.season==season_key()).with_for_update())
                        if not bp: bp=BattlePassProgress(user_id=uid,season=season_key(),xp=0,premium=False,claimed_free=[],claimed_premium=[],xp_curve=True); s.add(bp)
                        ensure_bp_xp_curve(bp)
                        bp.premium=True; await audit(s,m.from_user.id,'givepremium',uid,'admin grant'); await s.commit()
                    admin_steps.pop(m.from_user.id,None)
                    try: await m.bot.send_message(uid,'🎟 Администрация выдала вам Premium Battle Pass!')
                    except Exception: pass
                    await m.answer(f'✅ Premium Pass выдан игроку {uid}.',reply_markup=admin_keyboard())
                elif kind=='givebpxp':
                    state['step']='amount'
                    await m.answer('Шаг 2 из 2. Сколько уровней Battle Pass начислить? Каждый следующий уровень требует больше XP.')
                elif kind=='ban':
                    state['step']='reason'
                    await m.answer('Шаг 2 из 3. Укажите причину блокировки (до 500 символов).')
                elif kind=='banloot':
                    async with Session() as s:
                        target=await s.get(User,uid)
                        if not target or not target.is_banned:
                            await m.answer('Игрок не заблокирован. Раздача доступна только для забаненного аккаунта.'); return
                        recipients=await s.scalar(select(func.count(User.id)).where(User.id!=uid,User.is_banned.is_(False)))
                    if not recipients:
                        await m.answer('Нет доступных игроков для раздачи.'); return
                    state.update(step='options',loot_uid=uid,loot_cards=True,loot_currency=True)
                    admin_steps[m.from_user.id]=state
                    kb=InlineKeyboardBuilder()
                    kb.button(text='🃏 Карточки: ВКЛ',callback_data='banloot:toggle:cards')
                    kb.button(text='💰 Валюта: ВКЛ',callback_data='banloot:toggle:currency')
                    kb.button(text='🚀 Начать регистрацию',callback_data='banloot:start')
                    kb.button(text='❌ Отмена',callback_data='banloot:cancel'); kb.adjust(1)
                    await m.answer(f'🎲 Настройка раздачи имущества игрока {uid}. Выберите, что разыгрывать. Регистрация участников продлится 10 минут.',reply_markup=kb.as_markup())
                elif kind=='deleteuser':
                    kb=InlineKeyboardBuilder(); kb.button(text='⚠️ Да, удалить ВСЕ данные',callback_data=f'admdelete:confirm:{uid}'); kb.button(text='❌ Отмена',callback_data='admdelete:cancel'); kb.adjust(1)
                    admin_steps.pop(m.from_user.id,None)
                    await m.answer(f'⚠️ Подтвердите полное удаление игрока {uid}. Будут удалены его аккаунт, карточки, валюта, матчи, история, прогресс и связанные записи. Операция необратима.',reply_markup=kb.as_markup())
            elif kind=='ban' and step=='reason':
                reason=m.text.strip()
                if not reason or len(reason)>500:
                    await m.answer('Причина должна содержать от 1 до 500 символов.'); return
                state['reason']=reason; state['step']='duration'
                await m.answer('Шаг 3 из 3. Срок бана: например 30м, 12ч, 7д или «навсегда».')
            elif kind=='ban' and step=='duration':
                raw=m.text.strip().lower()
                if raw in ('навсегда','навечно','постоянно','перманентно'):
                    until=None; duration_label='бессрочно'
                else:
                    import re
                    match=re.fullmatch(r'(\d+)(м|мин|ч|д|дн)',raw)
                    if not match:
                        await m.answer('Формат срока: 30м, 12ч, 7д или «навсегда».'); return
                    amount=int(match.group(1)); unit=match.group(2)
                    minutes=amount*{'м':1,'мин':1,'ч':60,'д':1440,'дн':1440}[unit]
                    if minutes<1 or minutes>525600:
                        await m.answer('Срок должен быть от 1 минуты до 365 дней.'); return
                    until=now()+timedelta(minutes=minutes); duration_label=raw
                uid=state['uid']; reason=state['reason']
                async with Session() as s:
                    target=await s.get(User,uid)
                    if not target:
                        await m.answer('Игрок не найден.'); admin_steps.pop(m.from_user.id,None); return
                    target.is_banned=True; target.ban_reason=reason; target.ban_until=until
                    await audit(s,m.from_user.id,'ban',uid,f'{reason}; until={until.isoformat() if until else "permanent"}')
                    await s.commit()
                admin_steps.pop(m.from_user.id,None)
                admin_name=html.escape(m.from_user.full_name or 'Администратор')
                admin_username=f'@{html.escape(m.from_user.username)}' if m.from_user.username else 'не указан'
                ban_until_label=until.strftime('%d.%m.%Y %H:%M МСК') if until else 'бессрочно'
                notice=(
                    '🚫 <b>Вы заблокированы</b>\n\n'
                    f'👮 Администратор: <b>{admin_name}</b> ({admin_username})\n'
                    f'📝 Причина: {html.escape(reason)}\n'
                    f'⏳ Срок бана: <b>{html.escape(duration_label)}</b>\n'
                    f'📅 До: <b>{ban_until_label}</b>' if until else
                    '🚫 <b>Вы заблокированы</b>\n\n'
                    f'👮 Администратор: <b>{admin_name}</b> ({admin_username})\n'
                    f'📝 Причина: {html.escape(reason)}\n'
                    '⏳ Срок бана: <b>бессрочно</b>'
                )
                try:
                    await m.bot.send_message(uid,notice,parse_mode='HTML')
                    delivered=True
                except Exception:
                    delivered=False
                await m.answer(f'🚫 Игрок {uid} заблокирован. Причина: {reason}. Срок: {duration_label}. Уведомление '+('отправлено игроку.' if delivered else 'не удалось доставить — игрок должен открыть бота.'),reply_markup=admin_keyboard())
                return
            elif step=='amount':
                amount=int(m.text.strip())
                if amount==0: raise ValueError()
                if kind=='givebpxp':
                    if amount<0 or amount>100: raise ValueError()
                    async with Session() as s:
                        bp=await s.scalar(select(BattlePassProgress).where(BattlePassProgress.user_id==state['uid'],BattlePassProgress.season==season_key()).with_for_update())
                        if not bp: bp=BattlePassProgress(user_id=state['uid'],season=season_key(),xp=0,premium=False,claimed_free=[],claimed_premium=[],xp_curve=True); s.add(bp)
                        ensure_bp_xp_curve(bp)
                        current_level=bp_level_from_xp(bp.xp)
                        xp=sum(bp_xp_required(current_level+i+1)-bp_xp_required(current_level+i) for i in range(min(amount,100-current_level)))
                        bp.xp=min(BP_MAX_XP,bp.xp+xp)
                        await audit(s,m.from_user.id,'bpgrant',state['uid'],f'{amount} levels / {xp} XP'); await s.commit()
                    admin_steps.pop(m.from_user.id,None)
                    try: await m.bot.send_message(state['uid'],f'⭐ Администрация начислила вам {amount} уровней Battle Pass ({xp} XP).')
                    except Exception: pass
                    await m.answer(f'✅ Начислено {amount} уровней Battle Pass ({xp} XP) игроку {state["uid"]}.',reply_markup=admin_keyboard())
                    return
                async with Session() as s:
                    target=await s.get(User,state['uid']); field={'givecoins':'coins','givegems':'gems','givekoshcoins':'kosh_coins'}[kind]
                    if getattr(target,field)+amount<0: await m.answer('Недостаточно средств для списания. Введите другую сумму.'); return
                    setattr(target,field,getattr(target,field)+amount)
                    await audit(s,m.from_user.id,kind,state['uid'],str(amount)); await s.commit()
                admin_steps.pop(m.from_user.id,None)
                currency,emoji=({'givecoins':('игровых монет','🪙'),'givegems':('алмазов','💎'),'givekoshcoins':('KOSH COINS','💠')})[kind]
                action='начислила' if amount>0 else 'списала'
                try:
                    await m.bot.send_message(state['uid'],f'🎁 Администрация {action} вам {abs(amount)} {currency} {emoji}.')
                except Exception: pass
                await m.answer(f'✅ Баланс обновлён: {amount:+} {emoji}.',reply_markup=admin_keyboard())
            elif step=='card':
                cid=int(m.text.strip())
                async with Session() as s:
                    if not await s.get(Card,cid): await m.answer('Шаблон карточки не найден. Введите другой ID.'); return
                    s.add(OwnedCard(user_id=state['uid'],card_id=cid,slot=''))
                    await audit(s,m.from_user.id,'givecard',state['uid'],str(cid)); await s.commit()
                admin_steps.pop(m.from_user.id,None)
                await m.answer(f'✅ Карточка #{cid} выдана игроку {state["uid"]}.',reply_markup=admin_keyboard())
        except ValueError:
            await m.answer('Введите целое число (без букв) или отправьте /canceladmin для отмены.')

    @dp.message(lambda m: (m.text or '').strip().casefold() == 'кошелев')
    async def secret_koshelev(m:Message):
        if not m.from_user:
            return
        # The hidden keyword must not trigger inside a group while a photo-guess
        # round is active; otherwise it can interfere with the game's chat flow.
        if m.chat.type in ('group','supergroup'):
            async with Session() as s:
                active_game=await s.get(GuessPhotoGroupSession,m.chat.id)
            if active_game:
                return
        user_key=f'secret_koshelev_user:{m.from_user.id}'
        async with Session() as s:
            u=await s.scalar(select(User).where(User.id==m.from_user.id).with_for_update())
            if not u:
                await m.answer('Сначала запустите бота командой /start.')
                return
            claimed=await s.get(AppSetting,f'secret_koshelev_claimed:{u.id}')
            if claimed:
                await m.answer('🤫 Секрет Кошелева можно найти только один раз. Ты уже получил свой личный промокод.')
                return
            setting=await s.get(AppSetting,user_key)
            code=(setting.setting_value or '').strip().upper() if setting else ''
            if code:
                # Legacy users who already found the secret are grandfathered into the one-time rule.
                s.add(AppSetting(setting_key=f'secret_koshelev_claimed:{u.id}',setting_value='1'))
                await s.commit()
                owner=await s.get(AppSetting,f'secret_koshelev_owner:{code}')
                promo=await s.get(PromoCode,code)
                if owner and owner.setting_value==str(u.id) and promo and promo.active and (not promo.max_uses or promo.uses_count<promo.max_uses):
                    pass
                else:
                    await m.answer('🤫 Ты уже находил секрет Кошелева. Повторно получить этот секретный промокод нельзя.')
                    return
            else:
                card=await s.scalar(select(Card).where(Card.active.is_(True),Card.ovr>=85).order_by(func.random()).limit(1))
                if not card:
                    await m.answer('Пока нет доступных карточек с рейтингом 85+. Попробуйте позже.')
                    return
                while True:
                    code='KOSH'+secrets.token_hex(4).upper()
                    if not await s.get(PromoCode,code):
                        break
                promo=PromoCode(code=code,reward_coins=10000,reward_gems=100,reward_xp=2500,
                    reward_card_ids=[card.id],max_uses=1,uses_count=0,active=True)
                s.add(promo)
                s.add(AppSetting(setting_key=user_key,setting_value=code))
                s.add(AppSetting(setting_key=f'secret_koshelev_owner:{code}',setting_value=str(u.id)))
                s.add(AppSetting(setting_key=f'secret_koshelev_claimed:{u.id}',setting_value='1'))
                await s.commit()
            await m.answer(
                '🤫 <b>Ты нашёл секрет Кошелева!</b>\n\n'
                'Твой личный промокод — активируй его командой:\n'
                f'/promo <b>{html.escape(code)}</b>\n\n'
                '🎁 Награда: <b>10 000 🪙 · 100 💎 · 2 500 XP · 1 карточка 85+ OVR</b>',
                parse_mode='HTML'
            )

    @dp.message(F.text=='🎟 Промокоды')
    async def promo_section(m:Message):
        await m.answer('🎟 ПРОМОКОДЫ\nЧтобы активировать код, отправьте команду:\n/promo ВАШ_КОД')

    @dp.message(Command('promo'))
    async def redeem_promo(m:Message):
        parts=(m.text or '').split(maxsplit=1)
        if len(parts)<2:
            await m.answer('🎟 Чтобы активировать промокод, отправьте: /promo КОД'); return
        code=parts[1].strip().upper()
        async with Session() as s:
            u=await s.scalar(select(User).where(User.id==m.from_user.id).with_for_update())
            if not u:
                await m.answer('Сначала запустите бота командой /start.'); return
            if u.is_banned:
                await m.answer('Аккаунт заблокирован. Активация промокодов недоступна.')
                return
            promo=await s.scalar(select(PromoCode).where(PromoCode.code==code).with_for_update())
            owner_setting=await s.get(AppSetting,f'secret_koshelev_owner:{code}')
            if owner_setting and owner_setting.setting_value!=str(u.id):
                await m.answer('❌ Этот секретный промокод принадлежит другому игроку.')
                return
            if not promo or not promo.active or (promo.max_uses and promo.uses_count>=promo.max_uses):
                await m.answer('❌ Промокод не найден, отключён или лимит активаций исчерпан.'); return
            if promo.topup_bonus_percent:
                await m.answer('Этот промокод предназначен для пополнения. Введите его на шаге оформления заявки через СБП, чтобы получить процентный бонус.'); return
            used=await s.scalar(select(PromoRedemption.id).where(PromoRedemption.promo_code==code,PromoRedemption.user_id==u.id))
            if used:
                await m.answer('Вы уже активировали этот промокод.'); return
            u.coins+=promo.reward_coins; u.gems+=promo.reward_gems; u.kosh_coins+=promo.reward_kosh_coins; promo.uses_count+=1
            if promo.max_uses and promo.uses_count>=promo.max_uses:
                promo.active=False
                promo.closed_at=now()
            awarded_cards=[]
            for card_id in (promo.reward_card_ids or []):
                card=await s.get(Card,card_id)
                if card:
                    s.add(OwnedCard(user_id=u.id,card_id=card.id,slot=''))
                    awarded_cards.append(f'{card.player_name} · {card.ovr} OVR')
            if promo.reward_xp or promo.reward_premium:
                bp=await s.scalar(select(BattlePassProgress).where(BattlePassProgress.user_id==u.id,BattlePassProgress.season==season_key()).with_for_update())
                if not bp:
                    bp=BattlePassProgress(user_id=u.id,season=season_key(),xp=0,premium=False,claimed_free=[],claimed_premium=[],xp_curve=True); s.add(bp)
                ensure_bp_xp_curve(bp)
                bp.xp=min(BP_MAX_XP,bp.xp+promo.reward_xp)
                if promo.reward_premium: bp.premium=True
            s.add(PromoRedemption(promo_code=code,user_id=u.id,coins_awarded=promo.reward_coins,gems_awarded=promo.reward_gems,kosh_coins_awarded=promo.reward_kosh_coins,
                xp_awarded=promo.reward_xp,premium_awarded=promo.reward_premium))
            await s.commit()
        rewards=[]
        if promo.reward_kosh_coins: rewards.append(f'💠 {promo.reward_kosh_coins:,} KOSH COINS')
        if promo.reward_coins: rewards.append(f'🪙 {promo.reward_coins:,} монет')
        if promo.reward_gems: rewards.append(f'💎 {promo.reward_gems:,} алмазов')
        if promo.reward_xp: rewards.append(f'⭐ {promo.reward_xp:,} XP')
        if promo.reward_premium: rewards.append('🎟 Premium активирован')
        rewards.extend(f'🃏 {html.escape(card)}' for card in awarded_cards)
        reward_text='\n'.join(rewards) if rewards else 'Особые награды начислены.'
        await m.answer(f'🎉 Промокод {html.escape(code)} активирован!\n\n🎁 Получено:\n{reward_text}',parse_mode='HTML')

    @dp.message(Command('givecoins'))
    async def givecoins(m):
        if not admin(m.from_user.id): return
        try: _,uid,amount=m.text.split(); uid=int(uid); amount=int(amount)
        except: await m.answer('Использование: /givecoins USER_ID AMOUNT'); return
        async with Session() as s:
            u=await s.get(User,uid)
            if not u or amount==0: await m.answer('Игрок не найден или сумма равна нулю.'); return
            if u.coins+amount<0: await m.answer('Операция приведёт к отрицательному балансу.'); return
            u.coins+=amount; await audit(s,m.from_user.id,'givecoins',uid,str(amount)); await s.commit()
        try:
            action='начислила' if amount>0 else 'списала'
            await m.bot.send_message(uid,f'🎁 Администрация {action} вам {abs(amount)} монет 🪙.')
        except Exception: pass
        await m.answer('Баланс монет изменён.')

    @dp.message(Command('givegems'))
    async def givegems(m):
        if not admin(m.from_user.id): return
        try: _,uid,amount=m.text.split(); uid=int(uid); amount=int(amount)
        except: await m.answer('Использование: /givegems USER_ID AMOUNT'); return
        async with Session() as s:
            u=await s.get(User,uid)
            if not u or amount==0: await m.answer('Игрок не найден или сумма равна нулю.'); return
            if u.gems+amount<0: await m.answer('Операция приведёт к отрицательному балансу.'); return
            u.gems+=amount; await audit(s,m.from_user.id,'givegems',uid,str(amount)); await s.commit()
        try:
            action='начислила' if amount>0 else 'списала'
            await m.bot.send_message(uid,f'🎁 Администрация {action} вам {abs(amount)} алмазов 💎.')
        except Exception: pass
        await m.answer('Баланс алмазов изменён.')

    @dp.message(Command('givekoshcoins'))
    async def givekoshcoins(m):
        if not admin(m.from_user.id): return
        try: _,uid,amount=m.text.split(); uid=int(uid); amount=int(amount)
        except: await m.answer('Формат: /givekoshcoins ID_ИГРОКА СУММА'); return
        async with Session() as s:
            u=await s.get(User,uid)
            if not u or amount==0: await m.answer('Игрок не найден или сумма равна нулю.'); return
            if u.kosh_coins+amount<0: await m.answer('Операция приведёт к отрицательному балансу.'); return
            u.kosh_coins+=amount
            await audit(s,m.from_user.id,'givekoshcoins',uid,str(amount))
            await s.commit()
        try:
            action='начислила' if amount>0 else 'списала'
            await m.bot.send_message(uid,f'🎁 Администрация {action} вам {abs(amount)} KOSH COINS 💠.')
        except Exception: pass
        await m.answer('Баланс KOSH COINS изменён.')

    def weakestteam_menu_keyboard():
        kb=InlineKeyboardBuilder()
        kb.button(text='⬇️ Самый слабый',callback_data='weakestteam:weak')
        kb.button(text='🎯 Настроенный рейтинг',callback_data='weakestteam:rating')
        kb.button(text='⬆️ Самый сильный',callback_data='weakestteam:strong')
        kb.adjust(1)
        return kb.as_markup()

    async def weakestteam_issue(bot, admin_id, uid, mode, target_rating=None, reply_message=None):
        async with Session() as s:
            user=await s.get(User,uid)
            if not user:
                if reply_message:
                    await reply_message.answer('Игрок с таким ID не найден. Запустите /weakestteam ещё раз.')
                return False
            issued=[]
            for pos in POSITIONS:
                query=select(Card).where(Card.position==pos,Card.active.is_(True))
                if mode=='weak':
                    query=query.order_by(Card.ovr.asc(),Card.id.asc())
                elif mode=='strong':
                    query=query.order_by(Card.ovr.desc(),Card.id.asc())
                else:
                    query=query.order_by(
                        (Card.ovr-target_rating)*(Card.ovr-target_rating),Card.id.asc()
                    )
                card=await s.scalar(query.limit(1))
                if not card:
                    if reply_message:
                        await reply_message.answer(
                            f'Не найдена активная карточка для позиции {pos}. Ничего не выдано.'
                        )
                    return False
                issued.append(card)
            for card in issued:
                s.add(OwnedCard(user_id=uid,card_id=card.id,slot=''))
            mode_label={'weak':'слабейший','strong':'сильнейший','rating':f'с рейтингом около {target_rating}'}[mode]
            await audit(
                s,admin_id,'weakestteam_'+mode,uid,
                '; '.join(f'{card.player_name} ({card.position}, {card.ovr} OVR)' for card in issued)
            )
            await s.commit()
            lines=[
                f'• {html.escape(card.player_name)} — {card.position}, {card.ovr} OVR'
                for card in issued
            ]
        if reply_message:
            await reply_message.answer(f'✅ Выдал игроку {uid} {mode_label} состав из 6 карточек.')
        try:
            await bot.send_message(
                uid,
                f'🎁 <b>Вам выдан {mode_label} состав!</b>\n\n'+'\n'.join(lines)+
                '\n\nКарточки добавлены в вашу коллекцию. Соберите из них команду.',
                parse_mode='HTML'
            )
        except Exception:
            pass
        return True

    @dp.message(Command('weakestteam'))
    async def admin_weakest_team(m):
        if not admin(m.from_user.id):
            return
        async with Session() as s:
            key=f'weakestteam_state:{m.from_user.id}'
            state=await s.get(AppSetting,key)
            if state is None:
                state=AppSetting(setting_key=key,setting_value=json.dumps({'step':'user_id'}))
                s.add(state)
            else:
                state.setting_value=json.dumps({'step':'user_id'})
            await s.commit()
        await m.answer('Введите Telegram ID игрока, которому нужно выдать состав:')

    @dp.message(F.text & ~F.text.startswith('/'))
    async def weakestteam_admin_input(m:Message):
        if not m.from_user or not admin(m.from_user.id) or not m.text:
            return
        # This broad text handler is registered before the auction wizard and
        # otherwise consumes every admin message. Forward active auction input.
        async with Session() as check_session:
            auction_state=await check_session.get(AppSetting,f'admin_auction_state:{m.from_user.id}')
        if auction_state is not None:
            await admin_auction_wizard(m)
            return
        key=f'weakestteam_state:{m.from_user.id}'
        async with Session() as s:
            state=await s.get(AppSetting,key)
            if not state:
                return
            try:
                payload=json.loads(state.setting_value or '{}')
            except (TypeError,ValueError):
                payload={}
            step=payload.get('step')
            if step=='user_id':
                try:
                    uid=int(m.text.strip())
                except ValueError:
                    await m.answer('Нужен числовой Telegram ID. Введите ID ещё раз:')
                    return
                if not await s.get(User,uid):
                    await m.answer('Игрок с таким ID не найден. Введите другой ID:')
                    return
                payload={'step':'mode','user_id':uid}
                state.setting_value=json.dumps(payload)
                await s.commit()
                await m.answer('Выберите, какой состав выдать игроку:',reply_markup=weakestteam_menu_keyboard())
                return
            if step=='rating':
                try:
                    target_rating=int(m.text.strip())
                except ValueError:
                    await m.answer('Введите целый рейтинг от 50 до 100:')
                    return
                if not 50<=target_rating<=100:
                    await m.answer('Рейтинг должен быть от 50 до 100. Введите значение ещё раз:')
                    return
                uid=int(payload['user_id'])
                await s.delete(state)
                await s.commit()
            else:
                return
        await weakestteam_issue(m.bot,m.from_user.id,uid,'rating',target_rating,m)

    @dp.callback_query(F.data.startswith('weakestteam:'))
    async def weakestteam_admin_choice(c:CallbackQuery):
        if not admin(c.from_user.id):
            await c.answer('⛔ Нет доступа.',show_alert=True)
            return
        action=c.data.split(':',1)[1]
        key=f'weakestteam_state:{c.from_user.id}'
        async with Session() as s:
            state=await s.get(AppSetting,key)
            if not state:
                await c.answer('Сначала запустите /weakestteam.',show_alert=True)
                return
            try:
                payload=json.loads(state.setting_value or '{}')
            except (TypeError,ValueError):
                payload={}
            if payload.get('step')!='mode' or not payload.get('user_id'):
                await c.answer('Сначала введите ID игрока.',show_alert=True)
                return
            uid=int(payload['user_id'])
            if action=='rating':
                payload['step']='rating'
                state.setting_value=json.dumps(payload)
                await s.commit()
                await c.message.answer('Введите желаемый рейтинг состава (от 50 до 100 OVR):')
                await c.answer()
                return
            if action not in ('weak','strong'):
                await c.answer('Неизвестный вариант.',show_alert=True)
                return
            await s.delete(state)
            await s.commit()
        await c.answer()
        await weakestteam_issue(c.bot,c.from_user.id,uid,action,reply_message=c.message)
    @dp.message(Command('givecard'))
    async def givecard(m):
        if not admin(m.from_user.id): return
        try: _,uid,cid=m.text.split(); uid=int(uid); cid=int(cid)
        except: await m.answer('Формат: /givecard ID_ИГРОКА ID_ШАБЛОНА_КАРТОЧКИ.'); return
        async with Session() as s:
            if not await s.get(User,uid) or not await s.get(Card,cid): await m.answer('Пользователь или шаблон карточки не найден.'); return
            oc=OwnedCard(user_id=uid,card_id=cid,slot=''); s.add(oc); await audit(s,m.from_user.id,'givecard',uid,str(cid)); await s.commit()
        await m.answer('Карточка выдана.')

    @dp.message(Command('createcard'))
    async def createcard(m):
        if not admin(m.from_user.id): return
        raw=m.text.partition(' ')[2]
        try:
            p=[x.strip() for x in raw.split('|')]
            name,pos,ovr,_rarity_input,country,club,league=p[:7]
            player_key=p[8] if len(p)>8 else ''
            base_ovr=int(ovr)
            final_ovr=base_ovr
            if pos not in POSITIONS or not 50<=base_ovr<=100: raise ValueError('Позиция/OVR указаны неверно (OVR 50–100).')
            card=Card(player_name=name,player_key=player_key,position=pos,ovr=final_ovr,rarity=rarity_for_ovr(final_ovr,player_key),country=country,club=club,league=league,image_url=p[7] if len(p)>7 else '',source='admin',rating_boosted=False)
        except Exception as e:
            await m.answer(f'Ошибка: {e}\nФормат: name|position|ovr|rarity|country|club|league|image_url|player_key'); return
        async with Session() as s:
            s.add(card); await audit(s,m.from_user.id,'createcard',0,name); await s.commit(); await s.refresh(card)
        await m.answer(f'Карточка создана: ID {card.id}.')

    @dp.message(Command('transfercard'))
    async def transfercard(m):
        if not admin(m.from_user.id): return
        try:
            _,cid,club,league,season_value=m.text.split(maxsplit=4); cid=int(cid)
        except: await m.answer('Формат: /transfercard ID_КАРТОЧКИ НОВЫЙ_КЛУБ НОВАЯ_ЛИГА СЕЗОН.'); return
        async with Session() as s:
            old=await s.get(Card,cid)
            if not old: await m.answer('Карточка не найдена.'); return
            new=Card(player_name=old.player_name,player_key=old.player_key,position=old.position,ovr=old.ovr,
                rarity=rarity_for_ovr(old.ovr,old.player_key),country=old.country,club=club,league=league,season=season_value,
                image_url=old.image_url,source='team-transfer',active=True)
            old.active=False
            s.add(new); await audit(s,m.from_user.id,'transfercard',cid,f'{club}/{league}/{season_value}'); await s.commit(); await s.refresh(new)
        await m.answer(f'Создана новая историческая версия карточки #{new.id}. Старая версия #{cid} не изменена; OVR сохранён.')

    @dp.message(Command('editcard'))
    async def editcard(m):
        if not admin(m.from_user.id): return
        try: _,cid,field,value=m.text.split(maxsplit=3); cid=int(cid)
        except: await m.answer('Формат: /editcard ID ovr|rarity|country|image_url VALUE'); return
        async with Session() as s:
            c=await s.get(Card,cid)
            if not c: await m.answer('Карточка не найдена.'); return
            if field=='ovr':
                v=int(value)
                if not 50<=v<=100: await m.answer('OVR: 50–100.'); return
                c.ovr=v
                c.rarity=rarity_for_ovr(v,c.player_key)
            elif field=='rarity':
                await m.answer('Редкость теперь определяется автоматически по OVR. Измените рейтинг командой /editcard ID ovr НОВЫЙ_OVR.'); return
            elif field in ('country','image_url'): setattr(c,field,value[:500])
            else: await m.answer('Поле недоступно для редактирования.'); return
            await audit(s,m.from_user.id,'editcard',cid,f'{field}={value}'); await s.commit()
        await m.answer('Карточка обновлена.')

    @dp.message(Command('setpack'))
    async def setpack(m):
        if not admin(m.from_user.id): return
        # /setpack PACK_NAME|PRICE|coins-or-gems|RARITY=WEIGHT,...
        try:
            fields=m.text.partition(' ')[2].split('|')
            name=fields[0].strip(); price=int(fields[1]); currency=fields[2].strip()
            odds=[]
            for item in fields[3].split(','):
                rarity,weight=item.split('='); odds.append((rarity.strip(),int(weight)))
            async with Session() as s:
                await save_pack_config(s,name,price,currency,odds); await audit(s,m.from_user.id,'setpack',0,name); await s.commit()
            await m.answer('Настройки пака сохранены.')
        except Exception as e: await m.answer(f'Не удалось сохранить: {e}\nФормат: /setpack Премиум|1500|coins|Обычный=35,Редкий=35,Сверхредкий=20,Эпический=8,Мифический=2')

    @dp.message(Command('bpgrant'))
    async def bpgrant(m):
        if not admin(m.from_user.id): return
        try: _,uid,xp=m.text.split(); uid=int(uid); xp=int(xp)
        except: await m.answer('Формат: /bpgrant ID_ИГРОКА КОЛИЧЕСТВО_XP.'); return
        if xp<=0 or xp>100000: await m.answer('XP должен быть от 1 до 100000.'); return
        async with Session() as s:
            if not await s.get(User,uid): await m.answer('Игрок не найден.'); return
            bp=await s.scalar(select(BattlePassProgress).where(BattlePassProgress.user_id==uid,BattlePassProgress.season==season_key()).with_for_update())
            if not bp:
                bp=BattlePassProgress(user_id=uid,season=season_key(),xp=0,premium=False,claimed_free=[],claimed_premium=[],xp_curve=True); s.add(bp)
            ensure_bp_xp_curve(bp)
            bp.xp=min(BP_MAX_XP,bp.xp+xp); await audit(s,m.from_user.id,'bpgrant',uid,str(xp)); await s.commit()
        await m.answer('XP Battle Pass начислен.')

    @dp.message(Command('cardactive'))
    async def cardactive(m):
        if not admin(m.from_user.id): return
        try: _,cid,value=m.text.split(); cid=int(cid); value=value.lower()
        except: await m.answer('Формат: /cardactive ID_КАРТОЧКИ on|off. Укажите on, чтобы включить выпадение, или off, чтобы отключить.'); return
        if value not in ('on','off'): await m.answer('Укажите on или off.'); return
        async with Session() as s:
            card=await s.get(Card,cid)
            if not card: await m.answer('Карточка не найдена.'); return
            card.active=(value=='on'); await audit(s,m.from_user.id,'cardactive',cid,value); await s.commit()
        await m.answer('Карточка включена в пул выпадения.' if value=='on' else 'Карточка отключена от новых выпадений; уже выданные экземпляры сохраняются.')

    @dp.message(Command('ban'))
    async def ban(m):
        if not admin(m.from_user.id): return
        try: uid=int(m.text.split()[1])
        except: await m.answer('Формат: /ban ID_ИГРОКА.'); return
        async with Session() as s:
            u=await s.get(User,uid)
            if not u: await m.answer('Игрок не найден.'); return
            u.is_banned=True
            u.ban_reason=u.ban_reason or 'Решение администрации'
            u.ban_until=None
            reason=u.ban_reason
            await audit(s,m.from_user.id,'ban',uid,reason); await s.commit()
        admin_name=html.escape(m.from_user.full_name or 'Администратор')
        admin_username='@'+html.escape(m.from_user.username) if m.from_user.username else 'не указан'
        notice=('🚫 <b>Ваш аккаунт заблокирован</b>\n\n'
                f'👮 Администратор: <b>{admin_name}</b> ({admin_username})\n'
                f'📝 Причина: {html.escape(reason)}\n⏳ Срок: <b>бессрочно</b>')
        try:
            await m.bot.send_message(uid,notice,parse_mode='HTML')
            delivered=True
        except Exception:
            delivered=False
        await m.answer('🚫 Игрок заблокирован. Уведомление игроку '+('отправлено.' if delivered else 'не доставлено (игрок должен открыть бота).'))

    @dp.message(Command('banned'))
    async def banned_list(m):
        if not admin(m.from_user.id): return
        async with Session() as s:
            users=(await s.scalars(select(User).where(User.is_banned.is_(True)).order_by(User.id))).all()
        if not users:
            await m.answer('🚫 Заблокированных игроков нет.')
            return
        kb=InlineKeyboardBuilder()
        lines=['🚫 ЗАБЛОКИРОВАННЫЕ ИГРОКИ:']
        for u in users:
            name=' '.join(x for x in (u.first_name,u.last_name) if x).strip() or u.username or 'Игрок'
            lines.append(f'{name} · ID {u.id}')
            kb.button(text=f'🔓 Разбанить {name} · {u.id}',callback_data=f'admin_unban:{u.id}')
        kb.adjust(1)
        await m.answer('\n'.join(lines),reply_markup=kb.as_markup())

    @dp.callback_query(F.data.startswith('admin_unban:'))
    async def admin_unban_button(c:CallbackQuery):
        if not admin(c.from_user.id):
            await c.answer('Нет доступа.',show_alert=True); return
        try: uid=int(c.data.split(':',1)[1])
        except ValueError:
            await c.answer('Некорректный ID.',show_alert=True); return
        async with Session() as s:
            u=await s.get(User,uid)
            if not u:
                await c.answer('Игрок не найден.',show_alert=True); return
            if not u.is_banned:
                await c.answer('Игрок уже разблокирован.',show_alert=True); return
            old_reason=u.ban_reason or ''
            u.is_banned=False
            u.ban_reason=''
            u.ban_until=None
            await audit(s,c.from_user.id,'unban',uid,old_reason)
            await s.commit()
        admin_name=html.escape(c.from_user.full_name or 'Администратор')
        admin_username='@'+html.escape(c.from_user.username) if c.from_user.username else 'не указан'
        notice=('🔓 <b>Ваш аккаунт разблокирован!</b>\n\n'
                f'👮 Разблокировал: <b>{admin_name}</b> ({admin_username})\n'
                'Теперь вы снова можете пользоваться ботом и играть. Удачи на льду! 🏒')
        try:
            await c.bot.send_message(uid,notice,parse_mode='HTML')
            delivered=True
        except Exception:
            delivered=False
        await c.message.answer(f'🔓 Игрок {uid} разблокирован. Уведомление '+('отправлено игроку.' if delivered else 'не удалось доставить — игрок должен открыть бота.'))
        await c.answer('Разбан выполнен.')

    @dp.message(Command('unban'))
    async def unban(m):
        if not admin(m.from_user.id): return
        try: uid=int(m.text.split()[1])
        except: await m.answer('Формат: /unban ID_ИГРОКА.'); return
        async with Session() as s:
            u=await s.get(User,uid)
            if not u: await m.answer('Игрок не найден.'); return
            old_reason=u.ban_reason or ''
            u.is_banned=False; u.ban_reason=''; u.ban_until=None
            await audit(s,m.from_user.id,'unban',uid,old_reason); await s.commit()
        admin_name=html.escape(m.from_user.full_name or 'Администратор')
        admin_username='@'+html.escape(m.from_user.username) if m.from_user.username else 'не указан'
        notice=('🔓 <b>Ваш аккаунт разблокирован!</b>\n\n'
                f'👮 Разблокировал: <b>{admin_name}</b> ({admin_username})\n'
                'Теперь вы снова можете пользоваться ботом и играть. Удачи на льду! 🏒')
        try:
            await m.bot.send_message(uid,notice,parse_mode='HTML')
            delivered=True
        except Exception:
            delivered=False
        await m.answer('🔓 Игрок разблокирован. Уведомление '+('отправлено игроку.' if delivered else 'не удалось доставить — игрок должен открыть бота.'))

    @dp.message(Command('matchinfo'))
    async def admin_match_info(m:Message):
        if not admin(m.from_user.id): return
        try: mid=int(m.text.split()[1])
        except: await m.answer('Формат: /matchinfo НОМЕР_МАТЧА'); return
        async with Session() as s:
            match=await s.get(Match,mid)
            if not match: await m.answer('Матч с таким номером не найден.'); return
            def shots(side): return sum(1 for e in (match.events or []) if e.get('type')=='shot' and e.get('side')==side)
            hg=len(match.home_goals or []); ag=len(match.away_goals or [])
            text=(f'🏒 <b>МАТЧ #{match.id}</b>\n<b>Режим:</b> {match.mode} · <b>Статус:</b> {match.status}\n'
                  f'<b>{match.home_name}</b> (ID <code>{match.home_user_id}</code>) — <b>{match.away_name}</b> (ID <code>{match.away_user_id}</code>)\n'
                  f'<b>Счёт: {match.home_score}:{match.away_score}</b> · голы: <b>{hg}:{ag}</b>\n'
                  f'<b>Броски:</b> {shots("home")+hg}:{shots("away")+ag}\n'
                  f'<b>Рейтинг:</b> {match.rating_change} · <b>Создан:</b> {format_msk(match.created_at)} МСК · <b>Завершён:</b> {format_msk(match.finished_at,naive_is_utc=False)} МСК')
            kb=InlineKeyboardBuilder(); kb.button(text='🗑 Удалить данные матча',callback_data=f'adm_match_delete_confirm:{match.id}')
            await m.answer(text,parse_mode='HTML',reply_markup=kb.as_markup())

    @dp.callback_query(F.data.startswith('adm_match_delete_confirm:'))
    async def admin_match_delete_confirm(c:CallbackQuery):
        if not admin(c.from_user.id): await c.answer('Нет доступа.',show_alert=True); return
        try: mid=int(c.data.split(':')[1])
        except ValueError: await c.answer('Некорректный номер матча.',show_alert=True); return
        async with Session() as s:
            match=await s.get(Match,mid)
            if not match: await c.answer('Матч уже отсутствует.',show_alert=True); return
            if match.status in ('queued','searching','running','challenge'):
                await c.answer('Нельзя удалять активный матч.',show_alert=True); return
        kb=InlineKeyboardBuilder()
        kb.button(text='⚠️ Да, удалить матч и трансляцию',callback_data=f'adm_match_delete:{mid}')
        kb.button(text='Отмена',callback_data='adm_match_delete_cancel')
        kb.adjust(1)
        await c.message.answer(f'Подтвердите удаление данных матча #{mid}. Запись и события трансляции будут удалены из базы.',reply_markup=kb.as_markup())
        await c.answer()

    @dp.callback_query(F.data.startswith('adm_match_delete:'))
    async def admin_match_delete(c:CallbackQuery):
        if not admin(c.from_user.id): await c.answer('Нет доступа.',show_alert=True); return
        try: mid=int(c.data.split(':')[1])
        except ValueError: await c.answer('Некорректный номер матча.',show_alert=True); return
        async with Session() as s:
            match=await s.get(Match,mid)
            if not match: await c.answer('Матч уже удалён.',show_alert=True); return
            if match.status in ('queued','searching','running','challenge'):
                await c.answer('Нельзя удалять активный матч.',show_alert=True); return
            await s.delete(match)
            await audit(s,c.from_user.id,'admin_match_delete',mid,'Удалена запись матча и события')
            await s.commit()
        await c.message.answer(f'🗑 Данные матча #{mid} удалены.')
        await c.answer('Удалено.')

    @dp.callback_query(F.data=='adm_match_delete_cancel')
    async def admin_match_delete_cancel(c:CallbackQuery):
        if not admin(c.from_user.id): await c.answer('Нет доступа.',show_alert=True); return
        await c.message.answer('Удаление отменено.')
        await c.answer()

    @dp.callback_query(F.data=='adm_match_clear_confirm')
    async def admin_match_clear_confirm(c:CallbackQuery):
        if not admin(c.from_user.id):
            await c.answer('Нет доступа.',show_alert=True); return
        kb=InlineKeyboardBuilder()
        kb.button(text='⚠️ Да, очистить все матчи',callback_data='adm_match_clear_all')
        kb.button(text='Отмена',callback_data='adm_match_clear_cancel')
        kb.adjust(1)
        await c.message.answer('⚠️ <b>Очистить всю историю матчей?</b> Будут удалены все записи матчей и события трансляций. Активные матчи должны быть завершены или отменены. После очистки следующий матч получит номер 1.',reply_markup=kb.as_markup(),parse_mode='HTML')
        await c.answer()

    @dp.callback_query(F.data=='adm_match_clear_all')
    async def admin_match_clear_all(c:CallbackQuery):
        if not admin(c.from_user.id):
            await c.answer('Нет доступа.',show_alert=True); return
        async with Session() as s:
            active=await s.scalar(select(func.count(Match.id)).where(Match.status.in_(['queued','searching','running','challenge']))) or 0
            if active:
                await c.answer(f'Сначала завершите или отмените активные матчи: {active}.',show_alert=True); return
            total=await s.scalar(select(func.count(Match.id))) or 0
            await s.execute(delete(Match))
            dialect=s.bind.dialect.name
            if dialect=='postgresql':
                await s.execute(text("SELECT setval(pg_get_serial_sequence('matches','id'), 1, false)"))
            elif dialect=='sqlite':
                await s.execute(text("DELETE FROM sqlite_sequence WHERE name='matches'"))
            await audit(s,c.from_user.id,'admin_match_clear_all',0,f'Удалено матчей: {total}; нумерация сброшена')
            await s.commit()
        await c.message.answer(f'🗑 История матчей очищена. Удалено записей: {total}. Следующий матч начнётся с номера 1.')
        await c.answer('История очищена.')

    @dp.callback_query(F.data=='adm_match_clear_cancel')
    async def admin_match_clear_cancel(c:CallbackQuery):
        if not admin(c.from_user.id):
            await c.answer('Нет доступа.',show_alert=True); return
        await c.message.answer('Очистка истории отменена.')
        await c.answer()

    @dp.message(Command('tradeinfo'))
    async def admin_trade_info(m:Message):
        if not admin(m.from_user.id): return
        try: oid=int(m.text.split()[1])
        except: await m.answer('Формат: /tradeinfo НОМЕР_ОБМЕНА'); return
        async with Session() as s:
            offer=await s.get(TradeOffer,oid)
            if not offer: await m.answer('Обмен с таким номером не найден.'); return
            async def describe(ids):
                result=[]
                for owned_id in ids:
                    oc=await s.get(OwnedCard,owned_id)
                    card=await s.get(Card,oc.card_id) if oc else None
                    result.append(f'{card.player_name} · {card.ovr} OVR · владелец {oc.user_id}' if card and oc else f'Карточка #{owned_id}: отсутствует')
                return '; '.join(result) or '—'
            text=(f'🔁 ОБМЕН #{offer.id}\nСтатус: {offer.status}\n'
                  f'Отправитель: {offer.sender_id}\nПолучатель: {offer.receiver_id}\n'
                  f'Отдаёт: {await describe(offer.give_card_ids)}\nПолучает: {await describe(offer.receive_card_ids)}\n'
                  f'Создан: {format_msk(offer.created_at)} МСК')
            await m.answer(text)

    @dp.message(Command('stats'))
    async def stats(m):
        if not admin(m.from_user.id): return
        async with Session() as s:
            users=await s.scalar(select(func.count(User.id)))
            cards=await s.scalar(select(func.count(Card.id)))
            unique_players=await s.scalar(select(func.count(func.distinct(func.coalesce(func.nullif(Card.player_key, ''), Card.player_name)))))
            owned_cards=await s.scalar(select(func.count(OwnedCard.id)))
            matches=await s.scalar(select(func.count(Match.id)))
            listings=await s.scalar(select(func.count(MarketListing.id)).where(MarketListing.status=='active'))
            await m.answer(
                f'📊 Статистика\nИгроки: {users}\nШаблоны карточек: {cards}\n'
                f'Уникальные хоккеисты: {unique_players}\nКарточки у игроков: {owned_cards}\n'
                f'Матчи: {matches}\nАктивные лоты: {listings}'
            )

    @dp.message(lambda m: bool(m.from_user and admin(m.from_user.id)))
    async def admin_auction_wizard(m:Message):
        if not admin(m.from_user.id): return
        state=admin_auction_steps.get(m.from_user.id)
        if state is None:
            async with Session() as state_session:
                saved=await state_session.get(AppSetting,f'admin_auction_state:{m.from_user.id}')
                try: state=json.loads(saved.setting_value) if saved else None
                except (TypeError,ValueError): state=None
            if state: admin_auction_steps[m.from_user.id]=state
        # This handler is also the persistent-state fallback after a restart;
        # unrelated admin messages must continue through their own handlers.
        if not state:
            return
        prompts={'step':'Шаг 2 из 5. Введите шаг повышения ставки.','hours':'Шаг 3 из 5. Укажите срок: 2ч, 90м или 1ч30м (максимум 720 часов).','minprice':'Шаг 4 из 5. Введите минимальную цену продажи.','maxbid':'Шаг 5 из 5. Введите максимальную ставку (лимит).'}
        raw_value=(m.text or '').strip()
        try: value=int(raw_value)
        except ValueError: value=None
        if state['step']=='hours':
            try: duration_minutes=auction_duration(raw_value)
            except ValueError as e: await m.answer(str(e)); return
        elif value is None:
            await m.answer('Введите целое число. Для отмены нажмите /canceladmin.'); return
        elif value<=0:
            await m.answer('Значение должно быть больше нуля. Повторите ввод.'); return
        if state['step']=='start':
            state['start']=value; state['step']='step'; await m.answer(prompts['step'])
        elif state['step']=='step':
            state['bid_step']=value; state['step']='hours'; await m.answer(prompts['hours'])
        elif state['step']=='hours':
            state['duration_minutes']=duration_minutes; state['step']='minprice'; await m.answer(prompts['minprice'])
        elif state['step']=='minprice':
            state['min_price']=value; state['step']='maxbid'; await m.answer(prompts['maxbid'])
        if state.get('step') not in ('maxbid',):
            async with Session() as state_session:
                saved=await state_session.get(AppSetting,f'admin_auction_state:{m.from_user.id}')
                payload=json.dumps(state,ensure_ascii=False)
                if saved is None: state_session.add(AppSetting(setting_key=f'admin_auction_state:{m.from_user.id}',setting_value=payload))
                else: saved.setting_value=payload
                await state_session.commit()
        elif state['step']=='maxbid':
            if value<state['start'] or value<state['min_price']:
                await m.answer('Максимальная ставка не может быть ниже начальной или минимальной цены. Введите ещё раз.'); return
            from datetime import timedelta
            async with Session() as s:
                a=await s.scalar(select(Auction).where(Auction.id==state['auction_id'],Auction.status=='submitted').with_for_update())
                if not a: admin_auction_steps.pop(m.from_user.id,None); await m.answer('Заявка уже обработана.'); return
                a.start_price=state['start']; a.highest_bid=0; a.bid_step=state['bid_step']
                a.min_price=state['min_price']; a.max_bid=value
                a.ends_at=now()+timedelta(minutes=state['duration_minutes']); a.status='active'
                await audit(s,m.from_user.id,'auction_create',a.id); owner_id=a.owner_id; await s.commit()
            admin_auction_steps.pop(m.from_user.id,None)
            try: await m.bot.send_message(owner_id,'🔨 Ваша карточка одобрена и выставлена на аукцион!')
            except Exception: pass
            async with Session() as notify_session:
                auction=await notify_session.get(Auction,state['auction_id'])
                owned=await notify_session.get(OwnedCard,auction.owned_card_id) if auction else None
                card=await notify_session.get(Card,owned.card_id) if owned else None
                if auction and card:
                    await notify_auction_players(m.bot,owner_id,auction.id,card.player_name,card.ovr,auction.start_price,auction.ends_at)
            async with Session() as state_session:
                saved=await state_session.get(AppSetting,f'admin_auction_state:{m.from_user.id}')
                if saved: await state_session.delete(saved)
                await state_session.commit()
            await m.answer('✅ Аукцион запущен. Игрокам отправлены уведомления (владелец исключён).',reply_markup=admin_back_keyboard())

    @dp.message(Command('auction_queue'))
    async def auction_queue(m):
        if not admin(m.from_user.id): return
        async with Session() as s:
            rows=(await s.scalars(select(Auction).where(Auction.status=='submitted').order_by(Auction.created_at))).all()
            lines=['ЗАЯВКИ НА АУКЦИОН']
            for a in rows:
                oc=await s.get(OwnedCard,a.owned_card_id); c=await s.get(Card,oc.card_id) if oc else None
                if c: lines.append(f'#{a.id} · владелец {a.owner_id} · {c.player_name} · OVR {c.ovr}\n/auction_create {a.id} СТАРТ ШАГ СРОК(2ч/90м) МИН_СТАВКА МАКС_СТАВКА')
            await m.answer('\n'.join(lines) if len(lines)>1 else 'Очередь пуста.')

    @dp.message(Command('auction_create'))
    async def auction_create(m):
        if not admin(m.from_user.id): return
        try:
            _,aid,start,step,duration,minprice,maxbid=m.text.split()
            aid=int(aid); start=int(start); step=int(step); duration_minutes=auction_duration(duration); minprice=int(minprice); maxbid=int(maxbid)
        except: await m.answer('Формат: /auction_create ID СТАРТ ШАГ СРОК(2ч/90м/1ч30м) МИН_ЦЕНА МАКС_СТАВКА'); return
        async with Session() as s:
            a=await s.get(Auction,aid)
            if not a or a.status!='submitted': await m.answer('Заявка не найдена или уже обработана.'); return
            if min(start,step,minprice)<=0 or maxbid<start or maxbid<minprice or maxbid>1_000_000_000: await m.answer('Проверьте цены, шаг, срок и лимит.'); return
            from datetime import timedelta
            a.start_price=start; a.highest_bid=0; a.bid_step=step; a.min_price=minprice; a.max_bid=maxbid; a.ends_at=now()+timedelta(minutes=duration_minutes); a.status='active'
            await audit(s,m.from_user.id,'auction_create',aid); await s.commit()
            try: await m.bot.send_message(a.owner_id,f'🔨 Ваша карточка выставлена на аукцион #{aid}.')
            except Exception: pass
            oc=await s.get(OwnedCard,a.owned_card_id)
            card=await s.get(Card,oc.card_id) if oc else None
            if card:
                await notify_auction_players(m.bot,a.owner_id,a.id,card.player_name,card.ovr,a.start_price,a.ends_at)
        await m.answer('Аукцион запущен. Игрокам отправлены уведомления (владелец исключён).')

    @dp.message(Command('auction_cancel'))
    async def auction_cancel(m):
        if not admin(m.from_user.id): return
        await m.answer('❌ Отмена аукционов отключена. Если аукцион уже запущен, он завершится автоматически по таймеру.')


    async def card_upload_show(target, uid, stage, page=0):
        state=_card_upload_states.get(uid,{})
        page=max(0,int(page))
        kb=InlineKeyboardBuilder()
        async with Session() as s:
            if stage=='league':
                values=await get_card_upload_leagues(s)
                title='🌍 Выберите лигу'
            elif stage=='rarity':
                values=list(RARITIES)
                title='🏷️ Выберите редкость'
            elif stage=='club':
                values=(await s.scalars(select(Card.club).where(Card.active.is_(True),Card.league==state.get('league'),Card.rarity==state.get('rarity')).distinct().order_by(Card.club))).all()
                title='🏒 Выберите команду'
            else:
                rows=(await s.scalars(select(Card).where(Card.active.is_(True),Card.league==state.get('league'),Card.rarity==state.get('rarity'),Card.club==state.get('club')).order_by(Card.player_name,Card.id))).all()
                values=[]
                seen_players=set()
                for card in rows:
                    player_key=(card.player_key or '').strip().casefold()
                    identity=('key',player_key) if player_key else ('name',' '.join((card.player_name or '').casefold().split()))
                    if identity in seen_players:
                        continue
                    seen_players.add(identity)
                    values.append(card)
                title='👤 Выберите игрока'
        state['stage']=stage
        _card_upload_states[uid]=state
        if stage=='league':
            kb.row(InlineKeyboardButton(text='🖼️ Карточка-заглушка состава',callback_data='cu:placeholder'))
        page_size=18
        start=page*page_size
        subset=values[start:start+page_size]
        for item in subset:
            if stage=='player':
                kb.button(text=f'{item.player_name} · {item.ovr} OVR · {rarity_label(item.rarity)}',callback_data=f'cu:pick:player:{item.id}')
            else:
                kb.button(text=rarity_label(item) if stage=='rarity' else str(item),callback_data=f'cu:pick:{stage}:{start+subset.index(item)}')
        kb.adjust(1)
        nav=[]
        if page>0: nav.append(InlineKeyboardButton(text='⬅️ Назад',callback_data=f'cu:page:{stage}:{page-1}'))
        if start+page_size<len(values): nav.append(InlineKeyboardButton(text='Далее ➡️',callback_data=f'cu:page:{stage}:{page+1}'))
        if nav: kb.row(*nav)
        kb.row(InlineKeyboardButton(text='✖️ Отмена',callback_data='cu:cancel'))
        msg=f'{title}\nСтраница {page+1} · найдено: {len(values)}'
        if hasattr(target,'message') and target.message:
            await target.message.edit_text(msg,reply_markup=kb.as_markup())
        else:
            await target.answer(msg,reply_markup=kb.as_markup())

    @dp.message(Command('uploadcards'))
    async def upload_cards_start(m:Message):
        if not admin(m.from_user.id): return
        _card_upload_states[m.from_user.id]={}
        await card_upload_show(m,m.from_user.id,'league')

    @dp.callback_query(F.data=='cu:placeholder')
    async def upload_placeholder_start(c:CallbackQuery):
        if not admin(c.from_user.id):
            await c.answer('Нет доступа.',show_alert=True); return
        _card_upload_states[c.from_user.id]={'stage':'placeholder_file'}
        await c.message.edit_text('🖼️ <b>Загрузка карточки-заглушки</b>\n\nОтправьте изображение заглушки как обычное фото или документ (без сжатия — лучше документом). Оно будет показываться в составе вместо карточек игроков, для которых ещё не загружено изображение.',parse_mode='HTML',reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='✖️ Отмена',callback_data='cu:cancel')]]))
        await c.answer()

    @dp.callback_query(F.data=='cu:cancel')
    async def upload_cards_cancel(c:CallbackQuery):
        _card_upload_states.pop(c.from_user.id,None)
        await c.message.edit_text('Загрузка карточки отменена.')
        await c.answer()

    @dp.callback_query(F.data.startswith('cu:page:'))
    async def upload_cards_page(c:CallbackQuery):
        if not admin(c.from_user.id):
            await c.answer('Нет доступа.',show_alert=True); return
        _,_,stage,page=c.data.split(':',3)
        await c.answer()
        await card_upload_show(c,c.from_user.id,stage,int(page))

    @dp.callback_query(F.data.startswith('cu:pick:'))
    async def upload_cards_pick(c:CallbackQuery):
        if not admin(c.from_user.id):
            await c.answer('Нет доступа.',show_alert=True); return
        _,_,stage,value=c.data.split(':',3)
        state=_card_upload_states.get(c.from_user.id)
        if state is None:
            await c.answer('Начните заново: /uploadcards',show_alert=True); return
        await c.answer()
        if stage=='league':
            async with Session() as s:
                values=await get_card_upload_leagues(s)
            if not 0<=int(value)<len(values): await c.answer('Лига не найдена.',show_alert=True); return
            state['league']=values[int(value)]
            await card_upload_show(c,c.from_user.id,'rarity')
        elif stage=='rarity':
            try:
                rarity_index=int(value)
            except (TypeError, ValueError):
                await c.answer('Редкость не найдена.',show_alert=True); return
            if not 0<=rarity_index<len(RARITIES):
                await c.answer('Редкость не найдена.',show_alert=True); return
            state['rarity']=RARITIES[rarity_index]
            await card_upload_show(c,c.from_user.id,'club')
        elif stage=='club':
            async with Session() as s:
                values=(await s.scalars(select(Card.club).where(Card.active.is_(True),Card.league==state.get('league'),Card.rarity==state.get('rarity')).distinct().order_by(Card.club))).all()
            if not 0<=int(value)<len(values): await c.answer('Команда не найдена.',show_alert=True); return
            state['club']=values[int(value)]
            await card_upload_show(c,c.from_user.id,'player')
        elif stage=='player':
            card_id=int(value)
            async with Session() as s:
                card=await s.get(Card,card_id)
                if not card or not card.active or card.league!=state.get('league') or card.rarity!=state.get('rarity') or card.club!=state.get('club'):
                    await c.answer('Игрок не найден в выбранной категории.',show_alert=True); return
                state['card_id']=card.id
                state['stage']='file'
                label=f'📤 Теперь отправьте карточку игрока <b>{html.escape(card.player_name)}</b> обычным фото или документом (документ сохраняет исходное качество).\n\n{card.league} · {card.club} · {rarity_label(card.rarity)} · {card.ovr} OVR'
            await c.message.edit_text(label,parse_mode='HTML',reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='✖️ Отмена',callback_data='cu:cancel')]]))
        _card_upload_states[c.from_user.id]=state

    @dp.message(Command('season_reset'))
    async def season_reset(m):
        if not admin(m.from_user.id): return
        async with Session() as s:
            users=(await s.scalars(select(User))).all()
            for u in users: u.rating=0
            await audit(s,m.from_user.id,'season_reset'); await s.commit()
        await m.answer('Рейтинг сезона сброшен; постоянная статистика сохранена.')

    @dp.message(F.document | F.photo)
    async def upload_csv(m):
        if not admin(m.from_user.id): return
        doc=m.document
        photo=(m.photo[-1] if m.photo else None)
        file_id=(doc.file_id if doc else (photo.file_id if photo else None))
        file_size=(doc.file_size if doc else (photo.file_size if photo else 0))
        mime=(doc.mime_type or '').lower() if doc else ('image/jpeg' if photo else '')
        filename=(doc.file_name or 'card-image') if doc else ('telegram-photo.jpg' if photo else 'upload.csv')
        pending=_card_upload_states.get(m.from_user.id)
        image_upload_pending = pending and pending.get('stage') in {'placeholder_file', 'file'}
        # Ignore ordinary photos and unrelated documents in admin chats.
        # Only handle images when an image upload was explicitly started,
        # or documents that are clearly CSV imports.
        if not image_upload_pending and (not doc or not (doc.file_name or '').lower().endswith('.csv')):
            return
        if pending and pending.get('stage')=='placeholder_file':
            filename=filename or 'team-placeholder'
            if not mime.startswith('image/'):
                await m.answer('Нужно изображение PNG/JPG: отправьте его обычным фото или документом.'); return
            if (file_size or 0)>15*1024*1024:
                await m.answer('Файл должен быть меньше 15 МБ.'); return
            async with Session() as s:
                setting=await s.get(AppSetting,'team_card_placeholder')
                if setting is None:
                    setting=AppSetting(setting_key='team_card_placeholder',setting_value='')
                    s.add(setting)
                setting.setting_value='tgfile:'+file_id
                await audit(s,m.from_user.id,'upload_team_placeholder',0,f'{filename} · Telegram file_id')
                await s.commit()
            global _CARD_PLACEHOLDER_FILE_ID, _CARD_PLACEHOLDER_LOADED
            _CARD_PLACEHOLDER_FILE_ID=file_id
            _CARD_PLACEHOLDER_LOADED=True
            _card_upload_states.pop(m.from_user.id,None)
            await m.answer('✅ Карточка-заглушка состава обновлена. Теперь она будет показываться вместо изображений игроков, для которых ещё не загружена карточка.\n\nЧтобы заменить её снова: /uploadcards → 🖼️ Карточка-заглушка.')
            return
        if pending and pending.get('stage')=='file':
            filename=filename or 'card-image'
            if not mime.startswith('image/'):
                await m.answer('Нужен файл изображения (PNG/JPG), отправленный как документ.'); return
            if (file_size or 0)>15*1024*1024:
                await m.answer('Файл должен быть меньше 15 МБ.'); return
            async with Session() as s:
                card=await s.get(Card,pending.get('card_id'))
                if not card:
                    _card_upload_states.pop(m.from_user.id,None)
                    await m.answer('Карточка игрока больше не найдена. Начните заново: /uploadcards'); return
                if card.player_key:
                    matching=(await s.scalars(select(Card).where(
                        Card.active.is_(True), Card.player_key==card.player_key,
                        Card.league==card.league, Card.rarity==card.rarity, Card.club==card.club
                    ))).all()
                else:
                    matching=(await s.scalars(select(Card).where(
                        Card.active.is_(True), Card.player_name==card.player_name,
                        Card.league==card.league, Card.rarity==card.rarity, Card.club==card.club
                    ))).all()
                for duplicate in matching or [card]:
                    duplicate.image_url='tgfile:'+file_id
                await audit(s,m.from_user.id,'upload_player_card',card.id,f'{filename} · Telegram file_id · updated {len(matching or [card])} matching records')
                await s.commit()
                player_name=card.player_name
                updated_count=len(matching or [card])
            _card_upload_states.pop(m.from_user.id,None)
            await m.answer(f'✅ Карточка игрока <b>{html.escape(player_name)}</b> сохранена и привязана.\nОбновлено записей: {updated_count}.\n\nМожешь загрузить следующую: /uploadcards',parse_mode='HTML')
            return
        if not doc:
            await m.answer('Для CSV пришлите файл документом.'); return
        filename=doc.file_name or 'upload.csv'
        if not filename.lower().endswith('.csv'): await m.answer('Пришлите CSV-файл.'); return
        if (file_size or 0)>5*1024*1024: await m.answer('CSV-файл должен быть меньше 5 МБ.'); return
        os.makedirs('uploads',exist_ok=True); path=f'uploads/{doc.file_unique_id}_{filename.replace("/", "_")}'
        await m.bot.download(doc,destination=path)
        async with Session() as s:
            try:
                if filename.lower().startswith('chem'):
                    count=await import_chemistry(s,path); task='пар совместной сыгранности'
                    await audit(s,m.from_user.id,'import_chemistry',0,f'{count} rows')
                else:
                    count=await import_cards(s,path); task='карточек'
                    await audit(s,m.from_user.id,'import_cards',0,f'{count} cards')
                await s.commit()
            except Exception as e:
                await s.rollback(); await m.answer(f'Импорт не выполнен: {e}'); return
        await m.answer(f'✅ Импортировано: {count} {task}.')




    # 🎄 Advent event: December 1–31. Progress is persisted per player and event year.
    ADVENT_GIFTS = {
        1:('1 000 монет','calendar',1000), 2:('5 снежинок','snowflakes',5),
        3:('Обычный пак','pack_common',1), 4:('1 500 монет','coins',1500),
        5:('Редкий пак','pack_rare',1), 6:('10 снежинок','snowflakes',10),
        7:('Случайная карточка','card_random',1), 8:('2 500 монет','coins',2500),
        9:('Обычный пак ×2','pack_common',2), 10:('15 снежинок','snowflakes',15),
        11:('Редкий пак','pack_rare',1), 12:('Особый праздничный пак','pack_holiday',1),
        13:('3 000 монет','coins',3000), 14:('Случайная карточка','card_random',1),
        15:('20 снежинок','snowflakes',20), 16:('Элитный пак','pack_elite',1),
        17:('4 000 монет','coins',4000), 18:('Редкий пак ×2','pack_rare',2),
        19:('Карточка повышенной редкости','card_high',1), 20:('25 снежинок','snowflakes',25),
        21:('Праздничный пак','pack_holiday',1), 22:('5 000 монет','coins',5000),
        23:('Эксклюзивный зимний пак','pack_exclusive',1), 24:('Случайная зимняя карточка','card_winter',1),
        25:('30 снежинок','snowflakes',30), 26:('Элитный пак ×2','pack_elite',2),
        27:('7 000 монет','coins',7000), 28:('Карточка высокой редкости','card_high',1),
        29:('Легендарный праздничный пак','pack_legend',1), 30:('50 снежинок','snowflakes',50),
        31:('Главный приз на выбор','final',1)
    }
    ADVENT_TASKS = {
        1:('Зайти в календарь',0,0,0,0), 2:('Сыграть 1 матч',1,0,0,0),
        3:('Открыть 1 пак',0,0,0,1), 4:('Забить 2 гола',0,0,2,0),
        5:('Сыграть 2 матча',2,0,0,0), 6:('Получить ежедневную награду',0,0,0,0),
        7:('Сыграть 3 матча',3,0,0,0), 8:('Выиграть 1 матч',0,1,0,0),
        9:('Открыть 2 пака',0,0,0,2), 10:('Забить 5 голов',0,0,5,0),
        11:('Сыграть 3 матча',3,0,0,0), 12:('Выиграть 2 матча',0,2,0,0),
        13:('Провести 4 матча',4,0,0,0), 14:('Забить 7 голов',0,0,7,0),
        15:('Получить ежедневную награду',0,0,0,0), 16:('Сыграть 5 матчей',5,0,0,0),
        17:('Выиграть 3 матча',0,3,0,0), 18:('Открыть 3 пака',0,0,0,3),
        19:('Забить 10 голов',0,0,10,0), 20:('Сыграть 5 матчей',5,0,0,0),
        21:('Выиграть 4 матча',0,4,0,0), 22:('Провести 6 матчей',6,0,0,0),
        23:('Выполнить 3 победы',0,3,0,0), 24:('Забить 12 голов',0,0,12,0),
        25:('Сыграть 7 матчей',7,0,0,0), 26:('Выиграть 5 матчей',0,5,0,0),
        27:('Провести 8 матчей',8,0,0,0), 28:('Забить 15 голов',0,0,15,0),
        29:('Выиграть 6 матчей',0,6,0,0), 30:('Выполнить 3 любых задания события',0,0,0,0),
        31:('Финал: 15 матчей · 8 побед · 30 голов · 10 паков · 3 победы подряд',15,8,30,10)
    }

    async def advent_progress(session, uid, year=None):
        year=year or now().year
        row=await session.get(EventProgress,(uid,str(year)))
        if row is None:
            row=EventProgress(user_id=uid,event_key=str(year),snowflakes=0,packs_opened=0,opened_days=[],paid_days=[],claimed_achievements=[])
            session.add(row)
            await session.flush()
        return row

    async def advent_stats(session, uid, year, task_day=None):
        # Daily calendar tasks count only activity completed during that Moscow
        # calendar day. Day 31 intentionally remains the cumulative final test.
        if task_day is not None and task_day != 31:
            start=datetime(year,12,task_day,tzinfo=MOSCOW)
            end=start+timedelta(days=1)
        else:
            start=datetime(year,12,1,tzinfo=MOSCOW)
            end=now()
        matches=(await session.scalars(select(Match).where(
            Match.status=='completed', Match.mode.in_(['pve','ranked','pvp','bot','clan','tournament']), Match.finished_at>=start, Match.finished_at<end,
            or_(Match.home_user_id==uid,Match.away_user_id==uid)
        ).order_by(Match.finished_at))).all()
        games=wins=goals=streak=0
        win_flags=[]
        for match in matches:
            home=match.home_user_id==uid
            games+=1
            goals+=len(match.home_goals or []) if home else len(match.away_goals or [])
            won=(match.home_score>match.away_score) if home else (match.away_score>match.home_score)
            wins+=int(won); win_flags.append(won)
        current=0
        for won in reversed(win_flags):
            if not won: break
            current+=1
        best=0; run=0
        for won in win_flags:
            run=run+1 if won else 0
            best=max(best,run)
        streak=best
        event_progress=await advent_progress(session,uid,year)
        if task_day is not None and task_day != 31:
            pack_day=await session.get(AppSetting,f'advent_packs:{uid}:{year}:{task_day}')
            packs=int(pack_day.setting_value or 0) if pack_day else 0
        else:
            packs=int(event_progress.packs_opened or 0)
        user=await session.get(User,uid)
        return {'games':games,'wins':wins,'goals':goals,'packs':packs,'streak':streak,
                'daily':bool(user and user.daily_claimed==now().date().isoformat())}

    def advent_task_done(day,stats,progress):
        if day==1: return True
        if day in (6,15): return stats['daily']
        if day==30: return len(progress.opened_days or [])>=3
        if day==31:
            return stats['games']>=15 and stats['wins']>=8 and stats['goals']>=30 and stats['packs']>=10 and stats['streak']>=3
        task=ADVENT_TASKS[day]
        return stats['games']>=task[1] and stats['wins']>=task[2] and stats['goals']>=task[3] and stats['packs']>=task[4]

    def advent_cost(day,today):
        passed=today-day
        return 10 if passed<=5 else 15 if passed<=10 else 20 if passed<=20 else 25

    def advent_calendar_keyboard(progress,today):
        kb=InlineKeyboardBuilder()
        opened=set(progress.opened_days or [])
        for day in range(1,32):
            if day in opened: label=f'✅ {day}'
            elif day>today: label=f'🔒 {day}'
            else: label=f'🎁 {day}'
            kb.button(text=label,callback_data=f'advent:day:{day}')
        kb.adjust(4,4,4,4,4,4,4,4)
        kb.row(InlineKeyboardButton(text='⬅️ К выбору ивентов',callback_data='eventmenu:home'))
        return kb.as_markup()

    async def events(message):
        kb=InlineKeyboardBuilder()
        kb.button(text='📋 Задания от администрации',callback_data='eventmenu:adminquests')
        kb.button(text='🎄 Адвент-календарь · 1–31 декабря',callback_data='eventmenu:advent')
        kb.button(text='⬅️ Главное меню',callback_data='player:home')
        kb.adjust(1)
        await message.answer('🎉 <b>ИВЕНТЫ</b>\nВыбери событие:',reply_markup=kb.as_markup(),parse_mode='HTML')

    async def show_advent(target,uid,edit=False):
        year=now().year
        async with Session() as session:
            progress=await advent_progress(session,uid,year)
            today=now().day if now().month==12 else (0 if now().month<12 else 32)
            stats=await advent_stats(session,uid,year)
            opened=len(progress.opened_days or [])
            text_value=(f'🎄 <b>АДВЕНТ-КАЛЕНДАРЬ · ДЕКАБРЬ {year}</b>\n'
                f'❄️ Снежинки: <b>{progress.snowflakes}</b>\n'
                f'🎁 Открыто окошек: <b>{opened}/31</b>\n'
                f'🏒 Матчи: {stats["games"]} · 🏆 Победы: {stats["wins"]} · 🎯 Голы: {stats["goals"]}\n\n'
                'Выбирай только доступные окошки. Будущие дни закрыты.')
            await session.commit()
        markup=advent_calendar_keyboard(progress,today)
        if edit:
            try: await target.edit_text(text_value,reply_markup=markup,parse_mode='HTML')
            except Exception: await target.answer(text_value,reply_markup=markup,parse_mode='HTML')
        else:
            await target.answer(text_value,reply_markup=markup,parse_mode='HTML')

    @dp.callback_query(F.data=='eventmenu:home')
    async def eventmenu_home(c:CallbackQuery):
        await c.answer()
        kb=InlineKeyboardBuilder()
        kb.button(text='📋 Задания от администрации',callback_data='eventmenu:adminquests')
        kb.button(text='🎄 Адвент-календарь · 1–31 декабря',callback_data='eventmenu:advent')
        kb.button(text='⬅️ Главное меню',callback_data='player:home')
        kb.adjust(1)
        await c.message.answer('🎉 <b>ИВЕНТЫ</b>\nВыбери событие:',reply_markup=kb.as_markup(),parse_mode='HTML')

    @dp.callback_query(F.data=='eventmenu:adminquests')
    async def eventmenu_adminquests(c:CallbackQuery):
        await c.answer()
        async with Session() as s:
            quests=(await s.scalars(
                select(AdminQuest)
                .where(AdminQuest.status=='active')
                .order_by(AdminQuest.id.desc())
            )).all()
            lines=['📋 <b>ЗАДАНИЯ ОТ АДМИНИСТРАЦИИ</b>']
            kb=InlineKeyboardBuilder()
            if quests:
                quest_ids=[q.id for q in quests]
                # Fetch this player's progress for all quests in one query.
                my_progress_rows=(await s.scalars(
                    select(AdminQuestProgress).where(
                        AdminQuestProgress.quest_id.in_(quest_ids),
                        AdminQuestProgress.user_id==c.from_user.id
                    )
                )).all()
                my_progress={p.quest_id:int(p.progress or 0) for p in my_progress_rows}

                # Rank the top three players per quest in SQL, avoiding N+1 queries.
                ranked=select(
                    AdminQuestProgress.id.label('progress_id'),
                    func.row_number().over(
                        partition_by=AdminQuestProgress.quest_id,
                        order_by=(AdminQuestProgress.progress.desc(),AdminQuestProgress.created_at.asc())
                    ).label('rank')
                ).where(
                    AdminQuestProgress.quest_id.in_(quest_ids),
                    AdminQuestProgress.progress>0
                ).subquery()
                leader_rows=(await s.execute(
                    select(AdminQuestProgress,User)
                    .join(ranked,ranked.c.progress_id==AdminQuestProgress.id)
                    .join(User,User.id==AdminQuestProgress.user_id)
                    .where(ranked.c.rank<=3)
                    .order_by(AdminQuestProgress.quest_id,ranked.c.rank)
                )).all()
                leaders_by_quest={}
                for progress,user in leader_rows:
                    leaders_by_quest.setdefault(progress.quest_id,[]).append((progress,user))

            for q in quests:
                current=my_progress.get(q.id,0)
                leaders=leaders_by_quest.get(q.id,[])
                if leaders:
                    leader_lines=[]
                    for place,(leader_progress,leader_user) in enumerate(leaders,1):
                        leader_name=(leader_user.first_name or '').strip()
                        if leader_user.last_name:
                            leader_name=(leader_name+' '+leader_user.last_name).strip()
                        if not leader_name:
                            leader_name='@'+leader_user.username if leader_user.username else f'Игрок {leader_user.id}'
                        elif leader_user.username:
                            leader_name+=' (@'+leader_user.username+')'
                        medal={1:'🥇',2:'🥈',3:'🥉'}.get(place,f'{place}.')
                        leader_lines.append(f'{medal} {html.escape(leader_name)} — {leader_progress.progress}/{q.target}')
                    leaderboard='\n🏆 <b>Лидеры:</b>\n'+'\n'.join(leader_lines)
                else:
                    leaderboard='\n🏆 <b>Лидеры:</b> пока никто не начал'

                if q.reward_type=='other':
                    reward=q.reward_text
                elif q.reward_type=='coins':
                    reward=f'{q.reward_amount:,} монет 🪙'
                elif q.reward_type=='gems':
                    reward=f'{q.reward_amount:,} кристаллов 💎'
                elif q.reward_type=='premium':
                    reward='Premium Pass 🎟'
                elif q.reward_type=='bp_levels':
                    reward=f'{q.reward_amount} уровней Battle Pass ⭐'
                elif q.reward_type=='pack':
                    reward=f'{q.reward_pack_name} пак 📦'
                else:
                    reward=f'Карточка: {q.reward_card_name or q.reward_rarity} 🃏'
                condition={'goals':'забить голов','wins':'выиграть матчей','games':'сыграть матчей','win_streak':'выиграть подряд','packs':'открыть паков'}.get(q.condition,q.condition)
                lines.append(f'\n<b>#{q.id} {html.escape(q.title)}</b>\n{html.escape(q.description)}\n📈 Ваш прогресс: <b>{current}/{q.target}</b> ({condition}){leaderboard}\n🎁 Награда: <b>{html.escape(reward)}</b>')
            if len(lines)==1:
                lines.append('\nПока нет активных заданий. Загляни позже!')
            kb.button(text='⬅️ К выбору ивентов',callback_data='eventmenu:home')
            kb.adjust(1)
        await c.message.answer('\n'.join(lines),parse_mode='HTML',reply_markup=kb.as_markup())

    @dp.callback_query(F.data=='eventmenu:advent')
    async def eventmenu_advent(c:CallbackQuery):
        await c.answer()
        await show_advent(c.message,c.from_user.id)

    @dp.callback_query(F.data.startswith('advent:day:'))
    async def advent_day(c:CallbackQuery):
        try: day=int(c.data.rsplit(':',1)[1])
        except ValueError: await c.answer('Окошко не найдено.',show_alert=True); return
        if not 1<=day<=31: await c.answer('Окошко не найдено.',show_alert=True); return
        year=now().year
        async with Session() as session:
            progress=await advent_progress(session,c.from_user.id,year)
            today=now().day if now().month==12 else (0 if now().month<12 else 32)
            if day>today:
                await c.answer('Это окошко откроется в свой день.',show_alert=True)
                return
            stats=await advent_stats(session,c.from_user.id,year,day)
            opened=set(progress.opened_days or [])
            if day in opened:
                status='✅ Подарок уже получен.'
                can_claim=False; cost=0
            else:
                missed=day<today
                cost=advent_cost(day,today) if missed else 0
                done=advent_task_done(day,stats,progress)
                can_claim=missed or done
                status=('⏳ Задание выполнено — подарок можно забрать.' if done else '📋 Задание пока не выполнено.')
                if missed: status=f'🕰 Пропущенный день. Открытие стоит {cost} ❄️.'
            gift=ADVENT_GIFTS[day][0]
            task=ADVENT_TASKS[day][0]
            text_value=(f'🎁 <b>ОКОШКО {day}/31</b>\n'
                f'🎁 Награда: <b>{html.escape(gift)}</b>\n'
                f'📋 Задание: <b>{html.escape(task)}</b>\n\n{status}\n'
                f'❄️ Ваши снежинки: <b>{progress.snowflakes}</b>')
            kb=InlineKeyboardBuilder()
            if can_claim: kb.button(text=('🎁 Забрать подарок' if not (day<today) else f'❄️ Открыть за {cost}'),callback_data=f'advent:claim:{day}')
            kb.button(text='⬅️ К календарю',callback_data='eventmenu:advent')
            kb.adjust(1)
            await session.commit()
        await c.message.answer(text_value,reply_markup=kb.as_markup(),parse_mode='HTML')
        await c.answer()

    async def advent_grant_card(session,uid,rarities=None,exact_name=None,ovr=None):
        query=select(Card).where(Card.active.is_(True),Card.source!='demo')
        if exact_name:
            query=query.where(Card.player_name.ilike(f'%{exact_name}%'),Card.ovr==ovr,Card.league.ilike('%Эксклюзив%'))
        elif rarities:
            query=query.where(Card.rarity.in_(rarities),
                ~(((Card.player_name.ilike('%Голдобин%')) & (Card.ovr==93)) |
                  ((Card.player_name.ilike('%Серебряков%')) & (Card.ovr==92))))
        card=await session.scalar(query.order_by(func.random()).limit(1))
        if not card: raise ValueError('Нужная карточка пока не найдена в каталоге. Сообщите администратору.')
        owned=OwnedCard(user_id=uid,card_id=card.id,slot='')
        session.add(owned)
        await session.flush()
        return card,owned

    async def advent_reward(session,uid,day,progress):
        user=await session.scalar(select(User).where(User.id==uid).with_for_update())
        label,kind,amount=ADVENT_GIFTS[day]
        details=[]
        if kind in ('calendar','coins'):
            user.coins+=amount; details.append(f'+{amount:,} монет'.replace(',',' '))
        elif kind=='snowflakes':
            progress.snowflakes+=amount; details.append(f'+{amount} снежинок')
        elif kind.startswith('pack_'):
            rarity_map={'pack_common':['Обычный','Редкий'],'pack_rare':['Редкий','Элитный'],
                'pack_holiday':['Элитный','Эпический','Мифический'],'pack_elite':['Эпический','Мифический','Легендарный'],
                'pack_exclusive':['Легендарный','Легенда'],'pack_legend':['Легендарный','Легенда','Икона']}
            for _ in range(amount):
                card,_=await advent_grant_card(session,uid,rarity_map[kind])
                details.append(f'{card.player_name} · {card.ovr} OVR')
        elif kind in ('card_random','card_high','card_winter'):
            rarities=['Редкий','Элитный','Сверхредкий','Эпический'] if kind=='card_random' else ['Эпический','Мифический','Легендарный','Легенда','Икона']
            card,_=await advent_grant_card(session,uid,rarities)
            details.append(f'{card.player_name} · {card.ovr} OVR')
        elif kind=='final':
            if not progress.selected_prize: raise ValueError('Сначала выберите главный приз.')
            if progress.selected_prize=='A':
                card,_=await advent_grant_card(session,uid,exact_name='Голдобин',ovr=93)
                details.append(f'Эксклюзив: {card.player_name} · 93 OVR')
            elif progress.selected_prize=='C':
                card,_=await advent_grant_card(session,uid,exact_name='Серебряков',ovr=92)
                user.coins+=5000
                details.extend([f'Эксклюзив: {card.player_name} · 92 OVR','+5 000 монет'])
            else:
                for _ in range(2):
                    card,_=await advent_grant_card(session,uid,['Эпический','Мифический','Легендарный'])
                    details.append(f'{card.player_name} · {card.ovr} OVR')
                user.coins+=15000; progress.snowflakes+=50
                details.extend(['+15 000 монет','+50 снежинок'])
        progress.opened_days=sorted(set(progress.opened_days or [])|{day})
        # Cumulative event milestones are awarded once, independently of daily gifts.
        milestones={7:('milestone_7','+1 000 монет'),14:('milestone_14','Редкая карточка'),21:('milestone_21','Элитная карточка'),30:('milestone_30','+30 снежинок'),31:('milestone_31','Рамка «Зимнее чудо»')}
        opened_count=len(progress.opened_days or [])
        for threshold,(key,description) in milestones.items():
            claimed=set(progress.claimed_achievements or [])
            if opened_count>=threshold and key not in claimed:
                if threshold==7:
                    user.coins+=1000
                elif threshold==14:
                    card,_=await advent_grant_card(session,uid,['Редкий','Элитный'])
                    description=f'Редкая карточка: {card.player_name} · {card.ovr} OVR'
                elif threshold==21:
                    card,_=await advent_grant_card(session,uid,['Эпический','Мифический','Легендарный'])
                    description=f'Элитная карточка: {card.player_name} · {card.ovr} OVR'
                elif threshold==30:
                    progress.snowflakes+=30
                elif threshold==31:
                    setting=await session.get(AppSetting,f'profile_frames:{uid}')
                    try: unlocked=set(json.loads(setting.setting_value or '[]')) if setting else {'classic'}
                    except (TypeError,ValueError): unlocked={'classic'}
                    unlocked.update({'classic','winter_champion'})
                    value=json.dumps(sorted(unlocked),ensure_ascii=False)
                    if setting: setting.setting_value=value
                    else: session.add(AppSetting(setting_key=f'profile_frames:{uid}',setting_value=value))
                progress.claimed_achievements=sorted(claimed|{key})
                details.append(f'🏅 Достижение: {description}')
        if opened_count==31 and not progress.paid_days and not progress.perfect_bonus_claimed:
            user.coins+=10000
            progress.snowflakes+=100
            progress.perfect_bonus_claimed=True
            details.append('🏆 Идеальный декабрь: +10 000 монет, +100 снежинок и рамка «Зимнее чудо»')
            setting=await session.get(AppSetting,f'profile_frames:{uid}')
            try: unlocked=set(json.loads(setting.setting_value or '[]')) if setting else {'classic'}
            except (TypeError,ValueError): unlocked={'classic'}
            unlocked.update({'classic','winter_champion'})
            value=json.dumps(sorted(unlocked),ensure_ascii=False)
            if setting: setting.setting_value=value
            else: session.add(AppSetting(setting_key=f'profile_frames:{uid}',setting_value=value))
        return label,details

    @dp.callback_query(F.data.startswith('advent:claim:'))
    async def advent_claim(c:CallbackQuery):
        try: day=int(c.data.rsplit(':',1)[1])
        except ValueError: await c.answer('Окошко не найдено.',show_alert=True); return
        year=now().year
        try:
            async with Session() as session:
                progress=await advent_progress(session,c.from_user.id,year)
                today=now().day if now().month==12 else (0 if now().month<12 else 32)
                if day>today or not 1<=day<=31: raise ValueError('Будущие окошки открывать нельзя.')
                opened=set(progress.opened_days or [])
                if day in opened: raise ValueError('Этот подарок уже получен.')
                if day<today:
                    cost=advent_cost(day,today)
                    if progress.snowflakes<cost: raise ValueError(f'Не хватает снежинок: нужно {cost} ❄️.')
                    progress.snowflakes-=cost
                    progress.paid_days=sorted(set(progress.paid_days or [])|{day})
                else:
                    stats=await advent_stats(session,c.from_user.id,year,day)
                    if not advent_task_done(day,stats,progress): raise ValueError('Сначала выполни задание этого дня.')
                if day==31 and not progress.selected_prize:
                    kb=InlineKeyboardBuilder()
                    kb.button(text='🏒 A · Голдобин 93 OVR',callback_data='advent:prize:A')
                    kb.button(text='📦 B · 2 элитных пака + 15 000 монет + 50 ❄️',callback_data='advent:prize:B')
                    kb.button(text='🥅 C · Серебряков 92 OVR + 5 000 монет',callback_data='advent:prize:C')
                    kb.button(text='⬅️ К финальному заданию',callback_data='advent:day:31')
                    kb.adjust(1)
                    await session.commit()
                    await c.message.answer('🏆 <b>ВЫБЕРИ ГЛАВНЫЙ ПРИЗ</b>\nВыбор нельзя будет изменить.',reply_markup=kb.as_markup(),parse_mode='HTML')
                    await c.answer()
                    return
                if day==31 and progress.selected_prize:
                    stats=await advent_stats(session,c.from_user.id,year)
                    if not advent_task_done(31,stats,progress): raise ValueError('Не выполнены все пять финальных испытаний.')
                label,details=await advent_reward(session,c.from_user.id,day,progress)
                progress.snowflakes+=3 if day not in (2,6,10,15,20,25,30) else 0
                await session.commit()
                result='\n'.join('• '+html.escape(x) for x in details)
                await c.message.answer(f'🎉 <b>Подарок получен: {html.escape(label)}</b>\n{result}\n\n❄️ Снежинки: {progress.snowflakes}',parse_mode='HTML')
                await c.answer('Подарок получен!')
        except ValueError as exc:
            await c.answer(str(exc),show_alert=True)

    @dp.callback_query(F.data.startswith('advent:prize:'))
    async def advent_choose_prize(c:CallbackQuery):
        prize=c.data.rsplit(':',1)[1]
        if prize not in ('A','B','C'): await c.answer('Неизвестный приз.',show_alert=True); return
        async with Session() as session:
            progress=await advent_progress(session,c.from_user.id,now().year)
            if progress.selected_prize: await c.answer('Главный приз уже выбран.',show_alert=True); return
            stats=await advent_stats(session,c.from_user.id,now().year)
            if not advent_task_done(31,stats,progress): await c.answer('Сначала выполни все пять финальных испытаний.',show_alert=True); return
            progress.selected_prize=prize
            try:
                label,details=await advent_reward(session,c.from_user.id,31,progress)
            except ValueError as exc:
                await session.rollback(); await c.answer(str(exc),show_alert=True); return
            await session.commit()
        await c.message.answer('🏆 <b>ФИНАЛЬНЫЙ ПРИЗ ПОЛУЧЕН!</b>\n'+'\n'.join('• '+html.escape(x) for x in details),parse_mode='HTML')
        await c.answer('Выбор сохранён навсегда!')

    @dp.callback_query(F.data.startswith('player:'))
    async def player_menu_callback(c:CallbackQuery):
        action=c.data.split(':',1)[1]
        # Acknowledge the Telegram callback immediately; section rendering may do DB work.
        await c.answer()
        handlers={
            'team':team,'play':play,'matches':matches,'events':events,'support':support_start,'bug':bug_report_start,'cards':collection,
            'packs':packs,'market':market,'auctions':auctions,'leaderboard':leaderboard,'tops':tops,
            'daily':daily,'tournament':tournament,'cup':khl_cup,'competitions':competitions,'clans':clan,'battlepass':battlepass,
            'profile':profile,'achievements':achievements,'balance':balance,'messages':player_messages_start,'promo':promo_section,'donate':donation_main,'trades':trade_menu,'quests':quest,'help':help_cmd
        }
        handler=handlers.get(action)
        if not handler and action!='home':
            await c.answer('Раздел не найден.',show_alert=True); return
        try:
            def add_player_back(kwargs):
                markup=kwargs.get('reply_markup')
                rows=list(markup.inline_keyboard) if isinstance(markup,InlineKeyboardMarkup) else []
                has_section_nav=any(btn.callback_data and (btn.callback_data.startswith(('auctionmenu:','player:','market:','team:'))) for row in rows for btn in row)
                if not has_section_nav:
                    rows.append([InlineKeyboardButton(text='⬅️ Назад в главное меню',callback_data='player:home')])
                kwargs['reply_markup']=InlineKeyboardMarkup(inline_keyboard=rows)
                return kwargs
            async def remove_menu_photo():
                # Compatibility no-op: menu navigation never deletes messages.
                return None

            async def update_menu_text(text_value, reply_markup=None, parse_mode=None):
                # Never edit the main-menu message: every section is a new message.
                return await c.bot.send_message(
                    c.from_user.id,str(text_value or ''),
                    reply_markup=reply_markup,parse_mode=parse_mode
                )

            async def proxy_answer(*args,**kwargs):
                kwargs=add_player_back(kwargs)
                text_value=args[0] if args else kwargs.pop('text',None)
                if text_value is None: text_value=kwargs.pop('caption','')
                parse_mode=kwargs.pop('parse_mode',None)
                reply_markup=kwargs.pop('reply_markup',None)
                return await update_menu_text(text_value,reply_markup,parse_mode)

            async def proxy_answer_photo(*args,**kwargs):
                photo=kwargs.pop('photo',args[0] if args else None)
                caption=kwargs.pop('caption',None)
                if caption is None and len(args)>1: caption=args[1]
                kwargs=add_player_back(kwargs)
                caption=caption or ''
                return await c.bot.send_photo(
                    c.from_user.id,photo=photo,caption=caption,
                    reply_markup=kwargs.get('reply_markup'),
                    parse_mode=kwargs.get('parse_mode')
                )
            from types import SimpleNamespace
            menu_text={'clans':'🛡 Кланы','battlepass':'🎟 Battle Pass','tournament':'⚔️ Турнир','cup':'🏆 Кубок КХЛ','competitions':'🏆 Соревнования','quests':'📋 Задания'}.get(action,'')
            player_message=SimpleNamespace(from_user=c.from_user,bot=c.bot,text=menu_text,
                answer=proxy_answer,answer_photo=proxy_answer_photo)
            if action=='home':
                caption='🏒 <b>KOSH KHL CARDS</b>\n━━━━━━━━━━━━━━\nВыбери раздел игры — команда, карточки, матчи, турниры и развитие клуба ждут тебя!'
                try:
                    from aiogram.types import BufferedInputFile
                    photo=BufferedInputFile(await telegram_post_photo(),filename='main-menu.jpg')
                    await c.bot.send_photo(c.from_user.id,photo=photo,caption=caption,reply_markup=keyboard(),parse_mode='HTML')
                except Exception as e:
                    print(f'Не удалось показать фото главного меню: {e}')
                    await c.bot.send_message(c.from_user.id,caption,reply_markup=keyboard(),parse_mode='HTML')
            else:
                await handler(player_message)
            # Do not append the main menu automatically: each section should
            # remain visible until the player explicitly returns.
        except Exception as e:
            print(f'Не удалось открыть раздел {action!r} для user_id={c.from_user.id}: {type(e).__name__}: {e}')
            await c.bot.send_message(c.from_user.id,'Не удалось открыть раздел. Попробуйте ещё раз.')


    GUESSPHOTO_REWARD=500

    def guessphoto_hint_prices():
        return {
            'position': max(1, round(GUESSPHOTO_REWARD*0.02)),
            'first_letter': max(1, round(GUESSPHOTO_REWARD*0.10)),
            'club': max(1, round(GUESSPHOTO_REWARD*0.10)),
        }

    def guessphoto_hint_keyboard():
        prices=guessphoto_hint_prices()
        kb=InlineKeyboardBuilder()
        kb.button(text=f'🏒 Позиция — {prices["position"]} 🪙',callback_data='gphint:position')
        kb.button(text=f'🔤 Первая буква — {prices["first_letter"]} 🪙',callback_data='gphint:first_letter')
        kb.button(text=f'🏆 Клуб — {prices["club"]} 🪙',callback_data='gphint:club')
        kb.adjust(1)
        return kb.as_markup()

    @dp.message(Command('guessphoto'))
    async def guessphoto_start(m:Message):
        if m.chat.type not in ('group','supergroup'):
            await m.answer('🏒 Режим «Угадай хоккеиста» доступен только в общих чатах. Добавьте бота в группу и запустите /guessphoto там.'); return
        async with Session() as s:
            setting=await s.get(AppSetting,'guessphoto_enabled')
            if not setting or setting.setting_value!='1':
                await m.answer('Сейчас режим «Угадай хоккеиста по фото» выключен.'); return
            user=await s.get(User,m.from_user.id)
            if not user:
                await m.answer('Сначала зарегистрируйтесь в личном чате с ботом командой /start.'); return
            if user.is_banned:
                await m.answer('Заблокированные аккаунты не могут участвовать.'); return
            game=await s.get(GuessPhotoGroupSession,m.chat.id)
            if game:
                player=await s.get(GuessPhotoPlayer,game.player_id)
                if not player or not player.active:
                    await s.delete(game)
                    await s.commit()
                    game=None
            if not game:
                player=await s.scalar(select(GuessPhotoPlayer).where(GuessPhotoPlayer.active.is_(True)).order_by(func.random()).limit(1))
                if not player:
                    await m.answer('Пока нет доступных фотографий.'); return
                game=GuessPhotoGroupSession(chat_id=m.chat.id,player_id=player.id,attempts_by_user={},started_by=m.from_user.id)
                s.add(game)
                await s.commit()
            photo_id=player.photo_file_id
        prices=guessphoto_hint_prices()
        caption=('🏒 УГАДАЙ ХОККЕИСТА!\nОдна общая загадка для всего чата. Каждый участник может отправлять сколько угодно ответов. '
                 f'Первый правильный ответ приносит {GUESSPHOTO_REWARD} монет!\n\n'
                 f'Подсказки за монеты: позиция — {prices["position"]}, первая буква — {prices["first_letter"]}, клуб — {prices["club"]}.\n'
                 'Ответьте на это фото сообщением с именем игрока или напишите /guess имя игрока.')
        try:
            await m.answer_photo(photo=photo_id,caption=caption,reply_markup=guessphoto_hint_keyboard())
        except Exception as photo_error:
            print(f'Не удалось отправить фото загадки (file_id): {photo_error}')
            try:
                telegram_file=await m.bot.get_file(photo_id)
                downloaded=await m.bot.download_file(telegram_file.file_path)
                image_bytes=downloaded.read() if hasattr(downloaded,'read') else downloaded
                if not image_bytes:
                    raise RuntimeError('Telegram вернул пустой файл')
                await m.answer_photo(
                    photo=BufferedInputFile(image_bytes,filename='guess-player.jpg'),
                    caption=caption,reply_markup=guessphoto_hint_keyboard()
                )
            except Exception as fallback_error:
                print(f'Не удалось восстановить фото загадки: {fallback_error}')
                async with Session() as s:
                    stale=await s.get(GuessPhotoGroupSession,m.chat.id)
                    if stale:
                        await s.delete(stale)
                        await s.commit()
                await m.answer('Не удалось загрузить фото загадки. Активная сессия сброшена, чтобы чат не зависал. Сообщите администратору: проверьте фотографию через /guessphoto_stats и при необходимости загрузите её заново командой /guessphoto_add.')

    @dp.callback_query(F.data.startswith('gphint:'))
    async def guessphoto_hint_callback(c:CallbackQuery):
        if not c.message or c.message.chat.type not in ('group','supergroup'):
            await c.answer('Подсказки доступны только в групповом режиме.',show_alert=True); return
        hint_key=c.data.split(':',1)[1]
        prices=guessphoto_hint_prices()
        if hint_key not in prices:
            await c.answer('Неизвестная подсказка.',show_alert=True); return
        async with Session() as s:
            game=await s.scalar(select(GuessPhotoGroupSession).where(
                GuessPhotoGroupSession.chat_id==c.message.chat.id
            ).with_for_update())
            if not game:
                await c.answer('Эта загадка уже завершена.',show_alert=True); return
            player=await s.get(GuessPhotoPlayer,game.player_id)
            user=await s.get(User,c.from_user.id)
            if not player:
                await c.answer('Загадка больше недоступна.',show_alert=True); return
            if not user or user.is_banned:
                await c.answer('Сначала зарегистрируйтесь через /start в личном чате с ботом.',show_alert=True); return
            attempts=dict(game.attempts_by_user or {})
            user_state=attempts.get(str(c.from_user.id),0)
            if isinstance(user_state,dict):
                purchased=list(user_state.get('hints',[]))
            else:
                user_state={'attempts':int(user_state or 0),'hints':[]}
                purchased=[]
            already_purchased=hint_key in purchased
            price=prices[hint_key]
            if not already_purchased and user.coins < price:
                await c.answer(f'Недостаточно монет. Нужно {price} 🪙, у вас {user.coins} 🪙.',show_alert=True); return
            card=None
            if hint_key in ('position','club'):
                card=await s.scalar(select(Card).where(
                    func.lower(Card.player_name)==player.player_name.lower()
                ).order_by(Card.active.desc(),Card.ovr.desc()).limit(1))
                if not card:
                    await c.answer('Для этого хоккеиста пока нет данных о позиции и клубе.',show_alert=True); return
            if hint_key=='position':
                hint_text=f'Позиция: {card.position}'
            elif hint_key=='club':
                hint_text=f'Клуб: {card.club}'
            else:
                first=next((ch for ch in player.player_name if ch.isalpha()),'—')
                hint_text=f'Первая буква имени: {first.upper()}'
            if not already_purchased:
                user.coins-=price
                s.add(EconomyLedger(user_id=user.id,currency='coins',amount=-price,
                                    reason='guess_photo_hint_'+hint_key,reference_id=player.id))
                purchased.append(hint_key)
                user_state={'attempts':int(user_state.get('attempts',0)),'hints':purchased}
                attempts[str(c.from_user.id)]=user_state
                game.attempts_by_user=attempts
                await s.commit()
        prefix='Подсказка уже куплена ранее.\n' if already_purchased else f'Списано {price} 🪙.\n'
        await c.answer(prefix+hint_text,show_alert=True)

    @dp.message(Command('guess'))
    @dp.message(lambda m: m.from_user and m.chat.type in ('group','supergroup') and m.text and not m.text.startswith('/') and m.reply_to_message is not None and bool(m.reply_to_message.photo) and m.reply_to_message.from_user is not None and m.reply_to_message.from_user.id == m.bot.id and 'УГАДАЙ ХОККЕИСТА' in (m.reply_to_message.caption or ''))
    async def guessphoto_player_guess_handler(m:Message):
        guess_text=(m.text or '').strip()
        if guess_text.startswith('/'):
            parts=guess_text.split(maxsplit=1)
            guess_text=parts[1].strip() if len(parts)>1 else ''
            if not guess_text:
                await m.answer('Напишите ответ после команды: /guess имя игрока')
                return
        async with Session() as s:
            game=await s.scalar(select(GuessPhotoGroupSession).where(GuessPhotoGroupSession.chat_id==m.chat.id).with_for_update())
            if not game:
                if (m.text or '').startswith('/guess'):
                    await m.answer('Сейчас нет активной загадки. Запустите её командой /guessphoto.')
                return
            player=await s.get(GuessPhotoPlayer,game.player_id)
            if not player:
                await s.delete(game)
                await s.commit()
                await m.answer('Загадка больше недоступна. Запустите новую: /guessphoto')
                return
            user=await s.get(User,m.from_user.id)
            if not user or user.is_banned:
                await m.answer('Для участия сначала зарегистрируйтесь в личном чате с ботом командой /start.'); return
            attempts=dict(game.attempts_by_user or {})
            user_state=attempts.get(str(m.from_user.id),0)
            used=int(user_state.get('attempts',0)) if isinstance(user_state,dict) else int(user_state or 0)
            normalize=lambda value:' '.join(''.join(ch for ch in str(value or '').casefold() if ch.isalnum() or ch.isspace()).split())
            answer=normalize(guess_text)
            expected=normalize(player.player_name)
            if answer==expected or (len(expected.split())>1 and expected.split()[-1]==answer):
                user.coins+=GUESSPHOTO_REWARD
                s.add(EconomyLedger(user_id=user.id,currency='coins',amount=GUESSPHOTO_REWARD,reason='guess_photo_correct',reference_id=player.id))
                await s.delete(game)
                await s.commit()
                await m.answer('🎉 Верно, '+html.escape(m.from_user.full_name)+'! Это '+html.escape(player.player_name)+'. Вам начислено '+str(GUESSPHOTO_REWARD)+' монет. Новую общую загадку можно начать командой /guessphoto.')
                return
            used+=1
            if isinstance(user_state,dict):
                user_state['attempts']=used
                attempts[str(m.from_user.id)]=user_state
            else:
                attempts[str(m.from_user.id)]={'attempts':used,'hints':[]}
            game.attempts_by_user=attempts
            await s.commit()
            await m.answer('❌ Не угадали. Можете пробовать снова — количество попыток не ограничено! Общая загадка остаётся активной для остальных участников.')

    worker_task=None
    # Match processing runs in the dedicated app.worker service. Do not start a
    # second copy inside the Telegram polling process unless explicitly enabled.
    if os.getenv('RUN_MATCH_WORKER','1').strip().lower() not in ('0','false','no','off'):
        async def embedded_match_worker():
            while True:
                try:
                    await run_worker()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    import logging
                    logging.exception('Embedded match worker stopped; restarting in 5 seconds')
                    await asyncio.sleep(5)
        worker_task=asyncio.create_task(embedded_match_worker(),name='embedded-match-worker')
    try:
        await dp.start_polling(bot)
    finally:
        if worker_task:
            worker_task.cancel()
            await asyncio.gather(worker_task,return_exceptions=True)
        await bot.session.close()
