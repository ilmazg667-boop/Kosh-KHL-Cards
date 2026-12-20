"""Persistent match/auction worker. Run separately: python -m app.worker"""
import asyncio, os, random, logging, html, json
from types import SimpleNamespace
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from sqlalchemy import select, and_, func
from aiogram import Bot
from .config import BOT_TOKEN, REDIS_URL, ADMIN_IDS
from .db import Session, init_db
from .models import Match, MatchQueue, BattlePassProgress, User, OwnedCard, Card, AdminQuest, AdminQuestProgress, ClanMember, Clan, TournamentEntry, ClanTournamentEntry, DailyTournament, WeeklyClanTournament, WeeklyClanTournamentEntry, Auction, EconomyLedger, PackConfig, AppSetting, EventProgress, ReferralInvite, AuditLog, KhlCup, KhlCupEntry, KhlCupMatch
from .game import simulate, team_power, chemistry, chemistry_level, chemistry_bonus_percent, record_chemistry_progress, record_chemistry_match, league_for_rating, PACKS, rarity_pick, adjust_pack_odds
from .allstar import process_allstar
from .services import now, ensure_season, season_key, BP_MAX_XP, bp_level_from_xp, bp_xp_required, ensure_bp_xp_curve, ensure_daily_tournament, progress_after_match, settle_auction, expire_trade_offers, repair_stale_trade_card_locks, pack_card_exclusion, unique_player_cards

logging.basicConfig(level=os.getenv('LOG_LEVEL','INFO').upper(), format='%(asctime)s %(levelname)s [match-worker] %(message)s')
logger=logging.getLogger('kosh.match_worker')
MOSCOW=ZoneInfo('Europe/Moscow')
# A regulation match lasts 60 simulation minutes; cap misconfigured Railway values.
TICK=min(5.0,max(0.2,float(os.getenv('MATCH_SECOND_PER_MINUTE','0.5'))))

async def cup_player_nick(session, user_id):
    """Return a display name for a KHL Cup participant."""
    if not user_id:
        return 'Команда бота'
    player=await session.get(User,user_id)
    if not player:
        return f'Игрок {user_id}'
    nick=(player.team_name or '').strip()
    if not nick or nick=='Моя команда':
        nick=(player.first_name or '').strip() or f'Игрок {user_id}'
    username=('@'+player.username.lstrip('@')) if player.username else ''
    return f'{nick} ({username})' if username else nick


def _counter(value):
    """Treat legacy NULL counters as zero before incrementing them."""
    return int(value or 0)

def goalie(cards): return next((c.ovr for c in cards if c.position=='G'),70)

_MATCH_IMAGE_CACHE={}

async def current_lineup(session,user_id):
    # Fetch all six cards in one joined query instead of one query per slot.
    return (await session.scalars(
        select(Card).join(OwnedCard,OwnedCard.card_id==Card.id)
        .where(OwnedCard.user_id==user_id,OwnedCard.slot!='')
    )).all()

async def choose_ai_roster(session,desired_power,league='КХЛ'):
    """Build a six-player AI roster under a real KHL club, scaled to the user's division."""
    bands={'ЮХЛ':(55,64),'МХЛ':(65,74),'ВХЛ':(75,84),'КХЛ':(85,94),'НХЛ':(95,100)}
    low,high=bands.get(league,(85,94))
    catalogue=(await session.scalars(select(Card).where(
        Card.active.is_(True),Card.source!='demo',Card.league=='КХЛ',
        Card.club.notin_(['','—','DEMO']),
        Card.position.in_(['LW','C','RW','LD','RD','G'])
    ).order_by(Card.club,Card.position,Card.ovr.desc()))).all()
    by_club={}
    by_position={pos:[] for pos in ('LW','C','RW','LD','RD','G')}
    for card in catalogue:
        by_club.setdefault(card.club,{}).setdefault(card.position,[]).append(card)
        by_position[card.position].append(card)
    fallback_clubs=[
        'Авангард','Ак Барс','Автомобилист','Адмирал','Амур','Барыс',
        'Динамо Минск','Динамо Москва','Лада','Локомотив','Металлург',
        'Нефтехимик','Салават Юлаев','Северсталь','Сибирь','СКА',
        'Спартак','Торпедо','Трактор','ЦСКА','Шанхай Дрэгонс','Сочи'
    ]
    # Select only a club that has all six positions, so an AI lineup
    # never mixes players from (for example) Lokomotiv and CSKA.
    positions=('LW','C','RW','LD','RD','G')
    complete_clubs=[club for club,players in by_club.items()
                    if all(players.get(pos) for pos in positions)]
    club=random.choice(complete_clubs) if complete_clubs else random.choice(fallback_clubs)
    target=max(low,min(high,int(desired_power)+random.randint(-3,3)))
    roster=[]
    for index,pos in enumerate(positions):
        options=by_club.get(club,{}).get(pos,[])
        source=random.choice(options) if options else None
        name=source.player_name if source else f'{club} · {pos}'
        rating=max(low,min(high,target+random.randint(-3,3)))
        roster.append(SimpleNamespace(
            id=-(index+1),player_name=name,ovr=rating,position=pos,
            image_url='',rarity='Обычный',club=club,league='КХЛ'
        ))
    return club,roster

async def _download_match_photo(bot,file_id,semaphore):
    if file_id in _MATCH_IMAGE_CACHE:
        return file_id,_MATCH_IMAGE_CACHE[file_id]
    async with semaphore:
        if file_id in _MATCH_IMAGE_CACHE:
            return file_id,_MATCH_IMAGE_CACHE[file_id]
        try:
            telegram_file=await bot.get_file(file_id)
            downloaded=await bot.download_file(telegram_file.file_path)
            data=downloaded.read() if hasattr(downloaded,'read') else downloaded
            if data:
                if len(_MATCH_IMAGE_CACHE)>=160:
                    _MATCH_IMAGE_CACHE.pop(next(iter(_MATCH_IMAGE_CACHE)))
                _MATCH_IMAGE_CACHE[file_id]=data
            return file_id,data
        except Exception:
            logger.exception('Could not download match image file_id=%s',file_id)
            return file_id,None


async def send(bot, chat_id, text, parse_mode=None, reply_markup=None):
    if not chat_id or not bot:
        return False
    try:
        await bot.send_message(chat_id,text,parse_mode=parse_mode,reply_markup=reply_markup)
        return True
    except Exception:
        logger.exception('Telegram send failed (first attempt): chat_id=%s text=%r', chat_id, text[:160])
    fallback = html.unescape(text)
    if parse_mode == 'HTML':
        import re
        fallback = re.sub(r'<[^>]*>', '', fallback)
    try:
        await bot.send_message(chat_id,fallback,reply_markup=reply_markup)
        return True
    except Exception:
        logger.exception('Telegram send failed (plain-text retry): chat_id=%s text=%r', chat_id, fallback[:160])
        return False

async def prepare_match(match_id,bot=None):
    logger.info('Preparing match #%s', match_id)
    async with Session() as s:
        # Claim the queued match atomically. The bot callback and the worker
        # can observe the same queued match at nearly the same time; without
        # this claim both would generate and send two different lineups.
        m=await s.scalar(select(Match).where(Match.id==match_id)
                         .with_for_update().execution_options(populate_existing=True))
        if not m or m.status not in ('queued','preparing','running'):
            logger.info('Match #%s preparation skipped: status=%s', match_id, m.status if m else 'missing')
            return
        # Another caller (bot callback or worker) already owns preparation.
        # Never generate a second random opponent lineup for the same match.
        if m.status=='preparing':
            logger.info('Match #%s preparation already claimed; skipping duplicate caller',match_id)
            return
        if m.status=='running' and m.events: return
        if m.status=='queued':
            m.status='preparing'
            await s.commit()
        if m.mode in ('pvp','ranked','clan') and not m.away_user_id:
            m.status='searching'; await s.commit(); return
        home=await current_lineup(s,m.home_user_id)
        if len(home)!=6 or {c.position for c in home}!={'LW','C','RW','LD','RD','G'}:
            if m.mode in ('cup','cup_bot'):
                m.home_score=0; m.away_score=1; m.status='completed'; m.finished_at=now(); m.updated_at=now()
                await s.commit(); await send(bot,m.home_user_id,'🏆 Кубок КХЛ: матч засчитан как техническое поражение — на момент старта у вас не было полного состава.'); return
            m.status='cancelled'; await s.commit(); await send(bot,m.home_user_id,'Матч отменён: сначала соберите полный состав из шести позиций.'); return
        m.home_power=team_power(home); m.home_goalie=goalie(home)
        m.home_card_ids=[c.id for c in home]
        home_chem=await chemistry(s,home); await record_chemistry_progress(s,m.home_user_id,home_chem); away_chem=0; away=[]
        if m.mode!='pve' and m.away_user_id:
            away=await current_lineup(s,m.away_user_id)
            if len(away)!=6 or {c.position for c in away}!={'LW','C','RW','LD','RD','G'}:
                if m.mode=='cup':
                    m.home_score=1; m.away_score=0; m.status='completed'; m.finished_at=now(); m.updated_at=now()
                    await s.commit(); await send(bot,m.home_user_id,'🏆 Кубок КХЛ: соперник не смог выставить полный состав. Вам засчитана техническая победа.'); await send(bot,m.away_user_id,'🏆 Кубок КХЛ: матч засчитан как техническое поражение — у вас не было полного состава.'); return
                m.status='cancelled'; await s.commit(); await send(bot,m.home_user_id,'Матч отменён: у соперника неполный состав.'); return
            m.away_power=team_power(away); m.away_goalie=goalie(away)
            m.away_card_ids=[c.id for c in away]
            away_chem=await chemistry(s,away)
            await record_chemistry_progress(s,m.away_user_id,away_chem)
        elif m.mode in ('pve','bot','cup_bot'):
            chosen=await choose_ai_roster(s,m.home_power,m.league or 'КХЛ')
            if chosen:
                m.away_name,away=chosen; m.away_power=team_power(away); m.away_goalie=goalie(away)
                m.away_card_ids=[]; away_chem=0
            else:
                m.away_name=f'Клуб КХЛ · {m.league or "КХЛ"}'; m.away_power=max(55,min(100,m.home_power))
                m.away_goalie=max(55,min(100,m.away_power)); m.away_card_ids=[]
        home_names=[f'{c.player_name} · {c.ovr} OVR' for c in home if c.position!='G']; away_names=[f'{c.player_name} · {c.ovr} OVR' for c in away if c.position!='G']
        home_goalie_name=next((f'{c.player_name} · {c.ovr} OVR' for c in home if c.position=='G'),'Вратарь команды')
        away_goalie_name=next((f'{c.player_name} · {c.ovr} OVR' for c in away if c.position=='G'),f'Вратарь {m.away_name or "соперника"}')
        home_team_name=m.home_name or 'Команда 1'; away_team_name=m.away_name or 'Команда 2'
        hs,as_,ot,so,events,hg,ag=simulate(
            m.home_power,m.away_power,m.home_goalie,m.away_goalie,home_chem,away_chem,
            home_names,away_names,home_goalie_name,away_goalie_name,home_team_name,away_team_name
        )
        if m.mode in ('pve','bot','cup_bot') and hs==as_:
            # Every AI match has a winner; OT/skill is represented by tie-break goal.
            if random.random()<.5: hs+=1
            else: as_+=1
        m.home_score=hs; m.away_score=as_; m.shootout=so; m.overtime=ot; m.events=events
        m.home_goals=hg; m.away_goals=ag; m.minute=0; m.event_index=0; m.status='preparing'
        m.updated_at=now(); await s.commit()
        logger.info('Match #%s started: mode=%s home=%s away=%s score=%s:%s events=%s', m.id, m.mode, m.home_user_id, m.away_user_id, hs, as_, len(events))
        # Each team's text and its rink image are sent together as ONE photo message.
        recipients=[m.home_user_id]
        if m.away_user_id and m.away_user_id != m.home_user_id:
            recipients.append(m.away_user_id)

        home_user=await s.get(User,m.home_user_id)
        home_display=(getattr(home_user,'team_name',None) or m.home_name or 'Команда 1')
        away_user=await s.get(User,m.away_user_id) if m.away_user_id else None
        away_display=(getattr(away_user,'team_name',None) or m.away_name or 'Команда соперника')
        if m.mode in ('cup','cup_bot'):
            home_nick=(home_user.team_name or home_user.first_name or f'Игрок {m.home_user_id}') if home_user else f'Игрок {m.home_user_id}'
            away_nick=(away_user.team_name or away_user.first_name or 'Команда бота') if away_user else 'Команда бота'
            home_display=f"{home_nick} (@{home_user.username.lstrip('@')})" if home_user and home_user.username else home_nick
            away_display=f"{away_nick} (@{away_user.username.lstrip('@')})" if away_user and away_user.username else away_nick

        # Release the DB connection before Telegram downloads, image rendering and sends.
        await s.commit()

        lineups=[
            (home,home_chem,m.home_power,home_display,'🔴 ПЕРВАЯ КОМАНДА'),
            (away,away_chem,m.away_power,away_display,'🔵 ВТОРАЯ КОМАНДА')
        ]

        if bot:
            from aiogram.types import BufferedInputFile
            from .team_art import render_team_art_image

            # Download Telegram-hosted card art concurrently and cache it across matches.
            image_file_ids=list(dict.fromkeys(
                str(card.image_url).split(':',1)[1]
                for roster,_,_,_,_ in lineups for card in roster
                if str(card.image_url or '').startswith('tgfile:')
                and card.rarity in ('Эпический','Мифический','Легендарный','Хроматический','Легенда','Икона')
            ))
            placeholder_setting=await s.get(AppSetting,'team_card_placeholder')
            placeholder_file_id=(placeholder_setting.setting_value.split(':',1)[1]
                if placeholder_setting and placeholder_setting.setting_value.startswith('tgfile:') else None)
            if placeholder_file_id:
                image_file_ids.append(placeholder_file_id)
            semaphore=asyncio.Semaphore(8)
            downloaded=await asyncio.gather(*(
                _download_match_photo(bot,file_id,semaphore) for file_id in dict.fromkeys(image_file_ids)
            ))
            image_cache=dict(downloaded)
            placeholder_image_bytes=image_cache.get(placeholder_file_id) if placeholder_file_id else None

            prepared_lineups=[]
            position_icons={'LW':'⚡','C':'🏒','RW':'⚡','LD':'🛡','RD':'🛡','G':'🥅'}
            async def prepare_art(roster,chem_value,power_value,team_name,label):
                visual_rows=[]
                for card in roster:
                    image_url=str(card.image_url or '')
                    image_bytes=image_cache.get(image_url.split(':',1)[1]) if image_url.startswith('tgfile:') and card.rarity in ('Эпический','Мифический','Легендарный','Хроматический','Легенда','Икона') else None
                    visual_rows.append((image_bytes,card))
                artwork=await asyncio.to_thread(
                    render_team_art_image,visual_rows,power_value,chem_value,team_name,
                    placeholder_image_bytes=placeholder_image_bytes
                )
                players_text='\n'.join(
                    f"{position_icons.get(card.position,'🏒')} <b>{card.position}</b> — {html.escape(card.player_name)} · <b>{card.ovr} OVR</b>"
                    for card in roster
                ) or 'Игроки состава не найдены'
                caption=(f'{label}\n'
                         f'🏒 <b>{html.escape(team_name)}</b>\n'
                         f'{players_text}\n\n'
                         f'💪 <b>Сила команды: {power_value} OVR</b>\n'
                         f'🤝 <b>Сыгранность: {chem_value}/40 · {chemistry_level(chem_value)}</b>\n'
                         f'⚡ Бонус к эффективности: <b>+{chemistry_bonus_percent(chem_value)}%</b>\n'
                         f'🏆 Матч #{m.id}')
                return artwork,caption,team_name
            results=await asyncio.gather(*(
                prepare_art(roster,chem_value,power_value,team_name,label)
                for roster,chem_value,power_value,team_name,label in lineups
            ),return_exceptions=True)
            for result in results:
                if isinstance(result,Exception):
                    logger.error('Could not prepare combined lineup for match %s: %s',m.id,result)
                else:
                    prepared_lineups.append(result)

            if m.mode in ('cup','cup_bot'):
                # Cup participants receive only their own lineup poster.
                if prepared_lineups:
                    artwork,caption,team_name=prepared_lineups[0]
                    try:
                        await bot.send_photo(recipients[0],BufferedInputFile(artwork,filename=f'match-{m.id}-lineup.png'),caption=caption,parse_mode='HTML')
                    except Exception:
                        logger.exception('Could not send Cup home lineup: match=%s recipient=%s',m.id,recipients[0])
                if len(recipients)>1 and len(prepared_lineups)>1:
                    artwork,caption,team_name=prepared_lineups[1]
                    try:
                        await bot.send_photo(recipients[1],BufferedInputFile(artwork,filename=f'match-{m.id}-lineup.png'),caption=caption,parse_mode='HTML')
                    except Exception:
                        logger.exception('Could not send Cup away lineup: match=%s recipient=%s',m.id,recipients[1])
            else:
                # Keep the existing two-team lineup delivery for ordinary matches.
                uploaded_file_ids=[]
                first_chat=recipients[0]
                for artwork,caption,team_name in prepared_lineups:
                    try:
                        message=await bot.send_photo(first_chat,BufferedInputFile(artwork,filename=f'match-{m.id}-lineup.png'),caption=caption,parse_mode='HTML')
                        uploaded_file_ids.append(message.photo[-1].file_id if message.photo else None)
                    except Exception:
                        logger.exception('Could not upload lineup: match=%s recipient=%s team=%s',m.id,first_chat,team_name)
                        uploaded_file_ids.append(None)
                for chat_id in recipients[1:]:
                    for item,file_id in zip(prepared_lineups,uploaded_file_ids):
                        artwork,caption,team_name=item
                        try:
                            await bot.send_photo(chat_id,file_id or BufferedInputFile(artwork,filename=f'match-{m.id}-lineup.png'),caption=caption,parse_mode='HTML')
                        except Exception:
                            logger.exception('Could not send lineup: match=%s recipient=%s team=%s',m.id,chat_id,team_name)
        else:
            for chat_id in recipients:
                for roster,chem_value,power_value,team_name,label in lineups:
                    players_text='\n'.join(f'{card.position} — {card.player_name} · {card.ovr} OVR' for card in roster) or 'Игроки состава не найдены'
                    await send(bot,chat_id,f'{label}\n🏒 {team_name}\n{players_text}\n💪 Сила команды: {power_value} OVR\n🤝 Сыгранность: {chem_value}/40 · {chemistry_level(chem_value)}\n⚡ Бонус к эффективности: +{chemistry_bonus_percent(chem_value)}%')

        # Start the match clock only after lineup delivery has been attempted.
        async with Session() as start_session:
            started=await start_session.scalar(select(Match).where(Match.id==match_id).with_for_update())
            if started and started.status=='preparing':
                started.status='running'
                started.updated_at=now()
                await start_session.commit()
                logger.info('Match #%s clock started after lineup delivery',match_id)

async def progress_referral_match(session, invitee_id):
    referral=await session.scalar(select(ReferralInvite).where(ReferralInvite.invitee_id==invitee_id).with_for_update())
    if not referral or referral.reward_claimed:
        return None
    referral.matches_count=min(5,int(referral.matches_count or 0)+1)
    if referral.matches_count<5:
        return None
    inviter=await session.get(User,referral.inviter_id,with_for_update=True)
    invitee=await session.get(User,invitee_id,with_for_update=True)
    if not inviter or not invitee:
        return None
    cfg=await session.get(PackConfig,'Обычный')
    pack_data={'odds':cfg.odds} if cfg else PACKS['Обычный']
    rarity=rarity_pick(adjust_pack_odds('Обычный',pack_data['odds']))
    catalogue=(await session.scalars(select(Card).where(Card.active.is_(True),Card.source!='demo',pack_card_exclusion()))).all()
    catalogue=unique_player_cards(catalogue)
    if not catalogue:
        return None
    pack_pool=[card for card in catalogue if card.rarity==rarity]
    if not pack_pool:
        rarity_rank={value:index for index,value in enumerate(('Обычный','Редкий','Элитный','Сверхредкий','Эпический','Мифический','Легендарный','Хроматический','Легенда','Икона'))}
        lower=[card for card in catalogue if rarity_rank.get(card.rarity,-1)<rarity_rank.get(rarity,0)]
        pack_pool=[card for card in lower if card.rarity==max((item.rarity for item in lower),key=lambda value:rarity_rank.get(value,-1))] if lower else []
    if not pack_pool:
        pack_pool=catalogue
    newcomer_pool=[card for card in catalogue if int(card.ovr or 0)>=75]
    if len(newcomer_pool)<2:
        return None
    # The inviter receives the result of one free standard pack, with normal rarity odds and no currency charge.
    inviter_card=random.choice(pack_pool)
    session.add(OwnedCard(user_id=inviter.id,card_id=inviter_card.id,slot=''))
    newcomer_cards=random.sample(newcomer_pool,2)
    for card in newcomer_cards:
        session.add(OwnedCard(user_id=invitee.id,card_id=card.id,slot=''))
    inviter.coins+=10000
    inviter.gems+=25
    referral.reward_claimed=True
    return {'inviter_id':inviter.id,'invitee_id':invitee.id,'pack_card':inviter_card.player_name,'new_cards':[card.player_name for card in newcomer_cards]}


async def update_admin_quest_match(session, bot, user_id, won, goals, trigger='match'):
    """Advance active admin quests and atomically reserve the first finisher."""
    quests=(await session.scalars(select(AdminQuest).where(AdminQuest.status=='active').order_by(AdminQuest.id).with_for_update())).all()
    for quest in quests:
        progress=await session.scalar(select(AdminQuestProgress).where(
            AdminQuestProgress.quest_id==quest.id,AdminQuestProgress.user_id==user_id
        ).with_for_update())
        if not progress:
            progress=AdminQuestProgress(quest_id=quest.id,user_id=user_id,progress=0,win_streak=0)
            session.add(progress); await session.flush()
        if quest.condition=='packs' and trigger=='pack':
            progress.progress+=1
        elif quest.condition=='games' and trigger=='match':
            progress.progress+=1
        elif quest.condition=='wins' and trigger=='match':
            if won: progress.progress+=1
        elif quest.condition=='goals' and trigger=='match':
            progress.progress+=max(0,int(goals or 0))
        elif quest.condition=='win_streak' and trigger=='match':
            progress.win_streak=(progress.win_streak+1) if won else 0
            progress.progress=max(progress.progress,progress.win_streak)
        else:
            continue
        if progress.progress<int(quest.target or 1):
            continue
        # The quest row lock ensures that only one player can win it.
        quest.status='pending' if quest.reward_type=='other' else 'completed'
        quest.winner_id=user_id
        progress.completed=True
        player=await session.get(User,user_id)
        reward_label=quest.reward_text or 'Награда'
        if player and quest.reward_type!='other':
            if quest.reward_type=='coins':
                amount=max(0,int(quest.reward_amount or 0)); player.coins+=amount
                session.add(EconomyLedger(user_id=user_id,currency='coins',amount=amount,reason='admin_quest',reference_id=quest.id))
                reward_label=f'{amount:,} монет 🪙'
            elif quest.reward_type=='gems':
                amount=max(0,int(quest.reward_amount or 0)); player.gems+=amount
                session.add(EconomyLedger(user_id=user_id,currency='gems',amount=amount,reason='admin_quest',reference_id=quest.id))
                reward_label=f'{amount:,} кристаллов 💎'
            elif quest.reward_type=='premium':
                season=await ensure_season(session)
                bp=await session.scalar(select(BattlePassProgress).where(BattlePassProgress.user_id==user_id,BattlePassProgress.season==season.season_key).with_for_update())
                if not bp:
                    bp=BattlePassProgress(user_id=user_id,season=season.season_key,xp=0,premium=True,claimed_free=[],claimed_premium=[],xp_curve=True); session.add(bp)
                else: bp.premium=True
                reward_label='Premium Battle Pass 🎟'
            elif quest.reward_type=='bp_levels':
                season=await ensure_season(session)
                bp=await session.scalar(select(BattlePassProgress).where(BattlePassProgress.user_id==user_id,BattlePassProgress.season==season.season_key).with_for_update())
                if not bp:
                    bp=BattlePassProgress(user_id=user_id,season=season.season_key,xp=0,premium=False,claimed_free=[],claimed_premium=[],xp_curve=True); session.add(bp); await session.flush()
                await ensure_bp_xp_curve(bp)
                current=bp_level_from_xp(bp.xp)
                levels=max(1,int(quest.reward_amount or 1))
                grant=sum(bp_xp_required(level) for level in range(current+1,min(100,current+levels)+1))
                bp.xp=min(BP_MAX_XP,bp.xp+grant)
                reward_label=f'{levels} уровней Battle Pass ⭐'
            elif quest.reward_type=='card':
                query=select(Card).where(Card.active.is_(True),Card.source!='demo')
                if quest.reward_card_name:
                    query=query.where(Card.player_name.ilike(f'%{quest.reward_card_name}%')).order_by(Card.ovr.desc(),Card.id.desc())
                else:
                    query=query.where(Card.rarity==quest.reward_rarity).order_by(func.random())
                card=await session.scalar(query.limit(1))
                if card:
                    session.add(OwnedCard(user_id=user_id,card_id=card.id,slot=''))
                    reward_label=f'{card.player_name} · {card.ovr} OVR 🃏'
                else:
                    quest.status='pending'; reward_label='Карточка не найдена в каталоге — требуется проверка администратора'
            elif quest.reward_type=='pack':
                pack_name=quest.reward_pack_name
                if pack_name in PACKS:
                    card=await award_pack_card(session,user_id,pack_name)
                    reward_label=f'{pack_name} пак открыт: {card.player_name} · {card.ovr} OVR 📦' if card else f'{pack_name} пак'
        notifications=[]
        if quest.reward_type=='other' or quest.status=='pending':
            notifications.append({
                'kind':'manual','quest_id':quest.id,'user_id':user_id,
                'player_name':player.first_name if player else 'Игрок',
                'title':quest.title,'reward':reward_label
            })
        else:
            notifications.append({
                'kind':'completed','quest_id':quest.id,'user_id':user_id,
                'player_name':player.first_name if player else 'Игрок',
                'title':quest.title,'reward':reward_label
            })
        return notifications
    return []


async def finish_match(match_id,bot):
    async with Session() as s:
        m=await s.get(Match,match_id)
        if not m: return
        already_settled = (m.status == 'completed')
        home=await s.get(User,m.home_user_id); away=await s.get(User,m.away_user_id) if m.away_user_id else None
        # Chemistry values must be rebuilt from the card IDs persisted at kickoff.
        # The local variables from prepare_match() do not exist in this worker task.
        home_cards=(await s.scalars(select(Card).where(Card.id.in_(m.home_card_ids or [])))).all() if m.home_card_ids else []
        away_cards=(await s.scalars(select(Card).where(Card.id.in_(m.away_card_ids or [])))).all() if m.away_card_ids else []
        home_chem=await chemistry(s,home_cards) if home_cards else 0
        away_chem=await chemistry(s,away_cards) if away_cards else 0
        if not already_settled:
            m.status='completed'; m.finished_at=now(); m.minute=65 if any(e.get('minute')==65 for e in (m.events or [])) else 60
        if not already_settled:
            winner=m.home_user_id if m.home_score>m.away_score else m.away_user_id
            loser=m.away_user_id if winner==m.home_user_id else m.home_user_id
            # Snapshot chemistry is counted once when the match is settled, not when it starts.
            if m.home_user_id:
                await record_chemistry_match(s,m.home_user_id,home_chem,m.home_score>m.away_score)
            if m.away_user_id:
                await record_chemistry_match(s,m.away_user_id,away_chem,m.away_score>m.home_score)
            is_ot=m.shootout
            overtime=m.overtime
            if m.mode in ('pve','tournament'):
                won=m.home_score>m.away_score
                reward=m.reward if won else int(m.reward*.5)
                if home:
                    home.coins+=reward
                    home.games+=1
                    home.wins+=int(won)
                    home.losses+=int(not won)
                    if m.mode=='pve':
                        # PvE matches also advance rating; losses cannot push it below zero.
                        rating_delta=10 if won else -5
                        previous_rating=home.rating
                        home.rating=max(0,home.rating+rating_delta)
                        home.lifetime_rating=max(home.lifetime_rating,home.rating)
                        m.rating_change=home.rating-previous_rating
                    s.add(EconomyLedger(user_id=home.id,currency='coins',amount=reward,
                        reason='pve_match_win' if won else 'pve_match_loss',reference_id=m.id))
                    if won: home.gems+=1
                    await progress_after_match(s,home.id,won,len(m.home_goals or []),home.rating)
            else:
                if home: home.games+=1; home.wins+=int(winner==home.id); home.losses+=int(winner!=home.id)
                if away: away.games+=1; away.wins+=int(winner==away.id); away.losses+=int(winner!=away.id)
                if m.mode in ('ranked','pvp') and home and away:
                    diff=away.rating-home.rating
                    raw=16 + max(-6,min(6,int(diff/250))) + min(6,abs(m.home_score-m.away_score))
                    delta=max(5,min(28,raw))
                    home.rating=max(0,home.rating+(delta if winner==home.id else -delta))
                    away.rating=max(0,away.rating+(-delta if winner==home.id else delta))
                    home.lifetime_rating=max(home.lifetime_rating,home.rating); away.lifetime_rating=max(away.lifetime_rating,away.rating)
                    m.rating_change=delta if winner==home.id else -delta
                if home and winner==home.id and m.mode not in ('cup','cup_bot'): home.gems+=1
                if away and winner==away.id and m.mode not in ('cup','cup_bot'): away.gems+=1
                if m.mode in ('pvp','ranked') and home and away:
                    if winner==home.id: home.coins+=1000; away.coins+=500
                    else: away.coins+=1000; home.coins+=500
                elif m.mode in ('bot','cup_bot') and home:
                    home.coins+=1000 if winner==home.id else 500
                if m.bet and home and away:
                    stake=m.bet
                    if winner==home.id: home.coins+=stake*2
                    else: away.coins+=stake*2
                if m.mode=='ranked':
                    # Ordinary ranked matches contribute to each participant's clan.
                    # Win = 2 clan points; overtime/shootout loss = 1; regulation loss = 0.
                    for uid in (home.id if home else 0,away.id if away else 0):
                        if not uid: continue
                        member=await s.scalar(select(ClanMember).where(ClanMember.user_id==uid))
                        if not member: continue
                        clan=await s.get(Clan,member.clan_id)
                        if clan:
                            if winner==uid:
                                clan.points=_counter(clan.points)+2
                            elif m.overtime or m.shootout:
                                clan.points=_counter(clan.points)+1
                if home: await progress_after_match(s,home.id,winner==home.id,len(m.home_goals or []),home.rating)
                if away: await progress_after_match(s,away.id,winner==away.id,len(m.away_goals or []),away.rating)
            referral_rewards=[]
            for uid in (m.home_user_id,m.away_user_id):
                if uid:
                    reward=await progress_referral_match(s,uid)
                    if reward: referral_rewards.append(reward)
            # Every completed match contributes to the daily individual tournament
            # and to clan competitions for any participant who belongs to a clan.
            match_dt=m.created_at or now()
            if match_dt.tzinfo is None: match_dt=match_dt.replace(tzinfo=timezone.utc)
            t=await s.scalar(select(DailyTournament).where(DailyTournament.status=='open').order_by(DailyTournament.id.desc()))
            participants=[
                (m.home_user_id, winner==m.home_user_id, m.home_score),
                (m.away_user_id, winner==m.away_user_id, m.away_score),
            ]
            participants=[item for item in participants if item[0]]
            # Seven-day Club Battle: only ordinary matches count; cup fixtures are excluded.
            if m.mode not in ('cup','cup_bot'):
                battle_setting=await s.get(AppSetting,'club_battle_current')
                if battle_setting and battle_setting.setting_value:
                    try:
                        battle=json.loads(battle_setting.setting_value)
                    except Exception:
                        battle={}
                    processed=battle.setdefault('processed_matches',[])
                    try:
                        battle_start=datetime.fromisoformat(battle['started_at'])
                        battle_end=datetime.fromisoformat(battle['ends_at'])
                    except (KeyError,TypeError,ValueError):
                        battle_start=battle_end=None
                    if battle_start and battle_end and battle_start<=match_dt.astimezone(MOSCOW)<battle_end and battle.get('status')=='active' and m.id not in processed:
                        match_date=match_dt.astimezone(MOSCOW).date().isoformat()
                        last_day=match_dt.astimezone(MOSCOW)>=battle_end-timedelta(days=1)
                        for uid,won,goals in participants:
                            player=battle.get('participants',{}).get(str(uid))
                            if not player or not player.get('club'):
                                continue
                            club=battle.setdefault('clubs',{}).get(player['club'])
                            if not club:
                                continue
                            points=int(goals or 0)
                            if won:
                                player['wins']=int(player.get('wins',0))+1
                                player['win_streak']=int(player.get('win_streak',0))+1
                                points += 7 if (m.overtime or m.shootout) else (15 if last_day else 10)
                                if player['win_streak'] % 3 == 0:
                                    points += 10
                            else:
                                player['win_streak']=0
                                if m.overtime or m.shootout:
                                    points += 3
                            bonus_dates=player.setdefault('daily_bonus_dates',[])
                            if match_date not in bonus_dates:
                                points += 15
                                bonus_dates.append(match_date)
                            player['games']=int(player.get('games',0))+1
                            player['goals']=int(player.get('goals',0))+int(goals or 0)
                            player['points']=int(player.get('points',0))+points
                            club['points']=int(club.get('points',0))+points
                            battle.setdefault('daily_points',{}).setdefault(match_date,{})
                            daily=battle['daily_points'][match_date]
                            daily[str(uid)]=int(daily.get(str(uid),0))+points
                            battle.setdefault('matches',[]).append({
                                'match_id':m.id,'date':match_date,'user_id':uid,
                                'club':player['club'],'score':f'{m.home_score}:{m.away_score}',
                                'won':bool(won),'points':points,'overtime':bool(m.overtime),
                                'shootout':bool(m.shootout)
                            })
                        processed.append(m.id)
                        battle_setting.setting_value=json.dumps(battle,ensure_ascii=False)
            quest_notifications=[]
            for uid,won,score in participants:
                quest_notifications.extend(await update_admin_quest_match(
                    s,bot,uid,won,len(m.home_goals or []) if uid==m.home_user_id else len(m.away_goals or [])
                ))
            if t and t.status=='open' and m.mode not in ('cup','cup_bot'):
                for uid,won,score in participants:
                    entry=await s.scalar(select(TournamentEntry).where(TournamentEntry.tournament_id==t.id,TournamentEntry.user_id==uid))
                    if not entry:
                        entry=TournamentEntry(tournament_id=t.id,user_id=uid); s.add(entry)
                    entry.points=_counter(entry.points); entry.wins=_counter(entry.wins); entry.goals=_counter(entry.goals); entry.games=_counter(entry.games)+1
                    if won: entry.points+=2; entry.wins+=1
                    elif m.shootout or m.overtime: entry.points+=1
                    entry.goals+=_counter(score)
                # Daily clan standings mirror the results of each clan member.
                for uid,won,score in participants:
                    member=await s.scalar(select(ClanMember).where(ClanMember.user_id==uid))
                    if not member: continue
                    entry=await s.scalar(select(ClanTournamentEntry).where(ClanTournamentEntry.tournament_id==t.id,ClanTournamentEntry.clan_id==member.clan_id))
                    if not entry:
                        entry=ClanTournamentEntry(tournament_id=t.id,clan_id=member.clan_id); s.add(entry)
                    entry.points=_counter(entry.points); entry.wins=_counter(entry.wins); entry.goals=_counter(entry.goals)
                    if won: entry.points+=2; entry.wins+=1
                    elif m.shootout or m.overtime: entry.points+=1
                    entry.goals+=_counter(score)
            # Weekly clan battle receives all match modes, not only ranked matches.
            iso=match_dt.astimezone(MOSCOW).date().isocalendar()
            week_key=f'{iso.year}-W{iso.week:02d}'
            weekly=await s.scalar(select(WeeklyClanTournament).where(WeeklyClanTournament.week_key==week_key))
            if not weekly:
                weekly=WeeklyClanTournament(week_key=week_key,status='open'); s.add(weekly); await s.flush()
            if weekly.status=='open' and m.mode not in ('cup','cup_bot'):
                for uid,won,score in participants:
                    member=await s.scalar(select(ClanMember).where(ClanMember.user_id==uid))
                    if not member: continue
                    entry=await s.scalar(select(WeeklyClanTournamentEntry).where(WeeklyClanTournamentEntry.tournament_id==weekly.id,WeeklyClanTournamentEntry.clan_id==member.clan_id))
                    if not entry:
                        entry=WeeklyClanTournamentEntry(tournament_id=weekly.id,clan_id=member.clan_id); s.add(entry)
                    entry.points=_counter(entry.points); entry.wins=_counter(entry.wins); entry.goals=_counter(entry.goals)
                    if won: entry.points+=2; entry.wins+=1
                    elif m.shootout or m.overtime: entry.points+=1
                    entry.goals+=_counter(score)
            if m.mode in ('cup','cup_bot'):
                cup_match=await s.scalar(select(KhlCupMatch).where(KhlCupMatch.match_id==m.id).with_for_update())
                if cup_match and cup_match.stage=='league' and cup_match.status!='completed':
                    cup_match.status='completed'
                    cup_match.winner_id=m.home_user_id if m.home_score>m.away_score else (m.away_user_id or 0)
                    league_cup=await s.get(KhlCup,cup_match.cup_id)
                    for uid,score,won in (
                        (m.home_user_id,m.home_score,m.home_score>m.away_score),
                        (m.away_user_id,m.away_score,m.away_score>m.home_score)
                    ):
                        if not uid: continue
                        entry=await s.scalar(select(KhlCupEntry).where(
                            KhlCupEntry.cup_id==cup_match.cup_id,KhlCupEntry.user_id==uid
                        ).with_for_update())
                        if entry:
                            entry.games=_counter(entry.games)+1
                            entry.goals=_counter(entry.goals)+_counter(score)
                            if won:
                                entry.wins=_counter(entry.wins)+1
                                entry.points=_counter(entry.points)+2
                            elif m.overtime or m.shootout:
                                entry.points=_counter(entry.points)+1
            await s.commit()
        if m.mode in ('cup','cup_bot'):
            # Technical lineup results are already marked completed by prepare_match();
            # record their league points here as well, exactly once.
            async with Session() as cup_session:
                cup_match=await cup_session.scalar(select(KhlCupMatch).where(
                    KhlCupMatch.match_id==m.id).with_for_update())
                if cup_match and cup_match.stage=='league' and cup_match.status!='completed':
                    cup_match.status='completed'
                    cup_match.winner_id=m.home_user_id if m.home_score>m.away_score else (m.away_user_id or 0)
                    for uid,score,won in (
                        (m.home_user_id,m.home_score,m.home_score>m.away_score),
                        (m.away_user_id,m.away_score,m.away_score>m.home_score)
                    ):
                        if not uid: continue
                        entry=await cup_session.scalar(select(KhlCupEntry).where(
                            KhlCupEntry.cup_id==cup_match.cup_id,KhlCupEntry.user_id==uid).with_for_update())
                        if entry:
                            entry.games=_counter(entry.games)+1
                            entry.goals=_counter(entry.goals)+_counter(score)
                            if won:
                                entry.wins=_counter(entry.wins)+1
                                entry.points=_counter(entry.points)+2
                            elif m.overtime or m.shootout:
                                entry.points=_counter(entry.points)+1
                    await cup_session.commit()
            await resolve_khl_cup_match(match_id,bot)
        # Referral rewards are sent after the transaction commits; the claim flag prevents duplicate payouts.
        for reward in locals().get('referral_rewards',[]):
            try:
                await send(bot,reward['inviter_id'],f"🎁 Реферальная награда!\n10 000 🪙 · 25 💎 · бесплатный пак: {html.escape(reward['pack_card'])}",parse_mode='HTML')
                await send(bot,reward['invitee_id'],f"🏒 Вы завершили 5 матчей по приглашению!\nВаши 2 карточки OVR 75+: {', '.join(html.escape(name) for name in reward['new_cards'])}",parse_mode='HTML')
            except Exception:
                logger.exception('Could not send referral reward notification')
        # Claim the one-time result notification before sending. If delivery to one
        # participant fails, the other participant must not receive the same result
        # again on every worker poll.
        claimed = await s.scalar(
            select(Match).where(Match.id==match_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not claimed or claimed.result_sent:
            return

        home_ok = await send(bot,m.home_user_id,format_result(m,home,away,for_home=True),parse_mode='HTML')
        away_ok = True
        if away:
            away_ok = await send(bot,m.away_user_id,format_result(m,home,away,for_home=False),parse_mode='HTML')
        # Mark sent only after successful delivery. Failed Telegram sends stay pending
        # and are retried by the worker's pending_results poll.
        if home_ok and away_ok:
            claimed.result_sent = True
        await s.commit()
        logger.info(
            'Match #%s result notification delivery: home_delivered=%s away_delivered=%s retry_pending=%s',
            match_id, home_ok, away_ok, not (home_ok and away_ok)
        )
        if home_ok and away_ok and m.mode in ('cup','cup_bot'):
            # Resolve the playoff series only after both players received this game's result.
            await resolve_khl_cup_match(match_id,bot)
        # Publish one consolidated report per completed regular-season slot.
        if m.mode in ('cup','cup_bot'):
            async with Session() as public_session:
                cup_match=await public_session.scalar(select(KhlCupMatch).where(
                    KhlCupMatch.match_id==match_id
                ))
                if cup_match and cup_match.stage=='league' and cup_match.scheduled_at:
                    slot_rows=(await public_session.scalars(select(KhlCupMatch).where(
                        KhlCupMatch.cup_id==cup_match.cup_id,
                        KhlCupMatch.stage=='league',
                        KhlCupMatch.scheduled_at==cup_match.scheduled_at
                    ).order_by(KhlCupMatch.match_index))).all()
                    if slot_rows and all(row.status=='completed' for row in slot_rows):
                        marker_key=f'khl_cup_slot_announcement:{cup_match.cup_id}:{cup_match.scheduled_at.isoformat()}'
                        marker=await public_session.get(AppSetting,marker_key)
                        if not marker:
                            cup_entries=(await public_session.scalars(select(KhlCupEntry).where(
                                KhlCupEntry.cup_id==cup_match.cup_id
                            ))).all()
                            result_lines=['🏁 <b>ИТОГИ МАТЧЕЙ КУБКА КХЛ</b>',
                                          f'🕒 Игровой слот: {cup_match.scheduled_at.astimezone(MOSCOW):%d.%m %H:%M} МСК','']
                            for slot_row in slot_rows:
                                if not slot_row.match_id:
                                    continue
                                game=await public_session.get(Match,slot_row.match_id)
                                if not game:
                                    continue
                                home_label=html.escape(str(game.home_name or await cup_player_nick(public_session,game.home_user_id)))
                                away_label=html.escape(str(game.away_name or await cup_player_nick(public_session,game.away_user_id)))
                                extra=' · буллиты' if game.shootout else (' · овертайм' if game.overtime else '')
                                winner_label=home_label if game.home_score>game.away_score else away_label
                                result_lines.append(
                                    f'🔴 <b>{home_label}</b> {game.home_score}:{game.away_score} '
                                    f'<b>{away_label}</b>{extra}\n🏆 Победитель: {winner_label}'
                                )
                            # Calculate mathematically secure qualification/elimination using
                            # current points and each team's maximum points from unplayed fixtures.
                            cup_entries.sort(key=lambda e:(e.points,e.wins,e.goals),reverse=True)
                            remaining={entry.user_id:0 for entry in cup_entries}
                            league_rows=(await public_session.scalars(select(KhlCupMatch).where(
                                KhlCupMatch.cup_id==cup_match.cup_id,
                                KhlCupMatch.stage=='league',
                                KhlCupMatch.status!='completed'
                            ))).all()
                            for pending in league_rows:
                                if pending.home_user_id in remaining:
                                    remaining[pending.home_user_id]+=1
                                if pending.away_user_id in remaining:
                                    remaining[pending.away_user_id]+=1
                            cup=await public_session.get(KhlCup,cup_match.cup_id)
                            playoff_size=int(cup.playoff_size or 8) if cup else 8
                            by_id={entry.user_id:entry for entry in cup_entries}
                            max_points={uid:int(entry.points or 0)+2*remaining.get(uid,0)
                                        for uid,entry in by_id.items()}
                            # Classify every entrant first, so guaranteed and eliminated
                            # teams are never shown as contenders for the remaining slots.
                            possible_ahead_by_id={}
                            status_by_id={}
                            for entry in cup_entries:
                                uid=entry.user_id
                                current_points=int(entry.points or 0)
                                ceiling=max_points[uid]
                                teams_ahead_now=sum(
                                    1 for other in cup_entries
                                    if other.user_id!=uid and int(other.points or 0)>ceiling
                                )
                                possible_ahead=sum(
                                    1 for other in cup_entries
                                    if other.user_id!=uid and max_points[other.user_id]>=current_points
                                )
                                possible_ahead_by_id[uid]=possible_ahead
                                if teams_ahead_now>=playoff_size:
                                    status_by_id[uid]='eliminated'
                                elif possible_ahead<playoff_size:
                                    status_by_id[uid]='qualified'
                                else:
                                    status_by_id[uid]='contending'
                            # Send a short personal alert when qualification becomes mathematically certain.
                            for entry in cup_entries:
                                if status_by_id.get(entry.user_id)!='qualified':
                                    continue
                                qualification_key=f'khl_cup_qualified_notice:{cup_match.cup_id}:{entry.user_id}'
                                qualification_marker=await public_session.get(AppSetting,qualification_key)
                                if not qualification_marker:
                                    qualification_text=('✅ <b>ВЫ ВЫШЛИ В ПЛЕЙ-ОФФ КУБКА КХЛ!</b>\n'
                                        f'🏒 Вы гарантировали место в топ-{playoff_size}.\n'
                                        'Расписание раунда и соперник придут отдельным сообщением.')
                                    if await send(bot,entry.user_id,qualification_text,parse_mode='HTML'):
                                        public_session.add(AppSetting(setting_key=qualification_key,setting_value='sent'))
                            math_lines=['','📊 <b>МАТЕМАТИЧЕСКИЕ ШАНСЫ НА ПЛЕЙ-ОФФ</b>']
                            for entry in cup_entries:
                                uid=entry.user_id
                                player_label=html.escape(await cup_player_nick(public_session,uid))
                                current_points=int(entry.points or 0)
                                ceiling=max_points[uid]
                                status=status_by_id[uid]
                                if status=='eliminated':
                                    teams_ahead_now=sum(
                                        1 for other in cup_entries
                                        if other.user_id!=uid and int(other.points or 0)>ceiling
                                    )
                                    math_lines.append(
                                        f'❌ <b>{player_label}</b> — математически потерял шансы на плей-офф '
                                        f'(максимум {ceiling} очков; {teams_ahead_now} команд уже имеют больше).'
                                    )
                                elif status=='qualified':
                                    math_lines.append(
                                        f'✅ <b>{player_label}</b> — гарантировал выход в плей-офф.'
                                    )
                                else:
                                    own_remaining=[
                                        row for row in league_rows
                                        if uid in (row.home_user_id,row.away_user_id)
                                    ]
                                    today_remaining=[]
                                    for own_row in own_remaining:
                                        if not own_row.scheduled_at:
                                            continue
                                        own_time=own_row.scheduled_at
                                        if own_time.tzinfo is None:
                                            own_time=own_time.replace(tzinfo=MOSCOW)
                                        else:
                                            own_time=own_time.astimezone(MOSCOW)
                                        if own_time.date()==current.date():
                                            today_remaining.append(own_row)
                                    # Teams already above this player's maximum are unavoidable;
                                    # among the rest, enough must finish below that maximum.
                                    locked_ahead=sum(
                                        1 for other in cup_entries
                                        if other.user_id!=uid and int(other.points or 0)>ceiling
                                    )
                                    rivals=[
                                        other for other in cup_entries
                                        if other.user_id!=uid
                                        and int(other.points or 0)<=ceiling
                                        and max_points[other.user_id]>=ceiling
                                    ]
                                    slots_left=max(0,playoff_size-locked_ahead)
                                    must_drop=max(0,len(rivals)-max(0,slots_left-1))
                                    if today_remaining:
                                        own_condition=f'сегодня выиграть {len(today_remaining)} матч(а/ей)'
                                        if len(own_remaining)>len(today_remaining):
                                            own_condition+=f' и выиграть ещё {len(own_remaining)-len(today_remaining)} оставшихся'
                                    elif own_remaining:
                                        own_condition=f'выиграть все {len(own_remaining)} оставшихся матч(а/ей)'
                                    else:
                                        own_condition='сохранить текущие очки'
                                    condition=f'Условие: {own_condition} (до {ceiling} очков).'
                                    if must_drop:
                                        rival_names=[
                                            html.escape(await cup_player_nick(public_session,other.user_id))
                                            for other in rivals
                                        ]
                                        condition+=(
                                            f' Ещё минимум {must_drop} из {len(rivals)} команд '
                                            f'({", ".join(rival_names[:8])}) должны набрать меньше {ceiling} очков.'
                                        )
                                    math_lines.append(
                                        f'🟡 <b>{player_label}</b> — {condition}'
                                    )
                            public_text='\n'.join(result_lines+math_lines)
                            delivery_ok=True
                            for entry in cup_entries:
                                if not await send(bot,entry.user_id,public_text,parse_mode='HTML'):
                                    delivery_ok=False
                            if delivery_ok:
                                public_session.add(AppSetting(setting_key=marker_key,setting_value='sent'))
                                await public_session.commit()
                            logger.info('KHL Cup slot report cup=%s slot=%s delivered=%s games=%s entrants=%s',
                                        cup_match.cup_id,cup_match.scheduled_at.isoformat(),
                                        delivery_ok,len(slot_rows),len(cup_entries))
        # Quest completion notifications are deliberately sent only after match results.
        for item in locals().get('quest_notifications',[]):
            try:
                if item['kind']=='manual':
                    from aiogram.utils.keyboard import InlineKeyboardBuilder
                    kb=InlineKeyboardBuilder()
                    kb.button(text='✅ Подтвердить выдачу',callback_data=f"admq:confirm:{item['quest_id']}")
                    msg=(f"📩 Игрок выполнил админ-задание #{item['quest_id']}.\n"
                         f"Игрок: {html.escape(str(item['player_name']))} · ID {item['user_id']}\n"
                         f"Задание: {html.escape(item['title'])}\n"
                         f"Награда: {html.escape(item['reward'])}\n"
                         "Выдайте приз вручную и подтвердите:")
                    for admin_id in ADMIN_IDS:
                        await send(bot,admin_id,msg,reply_markup=kb.as_markup(),parse_mode='HTML')
                    await send(bot,item['user_id'],
                        f"⏳ Вы выполнили задание «{html.escape(item['title'])}»! Администратор должен выдать и подтвердить награду.",
                        parse_mode='HTML')
                else:
                    msg=(f"🏁 <b>АДМИН-ЗАДАНИЕ ВЫПОЛНЕНО!</b>\n"
                         f"Игрок: {html.escape(str(item['player_name']))} · ID {item['user_id']}\n"
                         f"Задание: {html.escape(item['title'])}\n"
                         f"Награда: {html.escape(item['reward'])}")
                    for admin_id in ADMIN_IDS:
                        await send(bot,admin_id,msg,parse_mode='HTML')
                    await send(bot,item['user_id'],
                        f"🏆 <b>ЗАДАНИЕ ВЫПОЛНЕНО!</b>\n{html.escape(item['title'])}\n🎁 Награда получена: {html.escape(item['reward'])}",
                        parse_mode='HTML')
            except Exception:
                logger.exception('Could not send admin quest completion notification')


def format_result(m,home_user,away_user,for_home=True):
    own_goals=m.home_goals if for_home else m.away_goals
    opp_goals=m.away_goals if for_home else m.home_goals
    home_name=m.home_name or (home_user.first_name if home_user else None) or f'Игрок {m.home_user_id}'
    if m.mode in ('cup','cup_bot'):
        home_nick=(home_user.team_name or home_user.first_name or f'Игрок {m.home_user_id}') if home_user else f'Игрок {m.home_user_id}'
        home_name=f'{home_nick} (@{home_user.username.lstrip("@")})' if home_user and home_user.username else home_nick
    away_name=m.away_name or (away_user.first_name if away_user else None) or ('KHL Bot' if not m.away_user_id else f'Игрок {m.away_user_id}')
    if m.mode in ('cup','cup_bot'):
        away_nick=(away_user.team_name or away_user.first_name or ('Команда бота' if not m.away_user_id else f'Игрок {m.away_user_id}')) if away_user else 'Команда бота'
        away_name=f'{away_nick} (@{away_user.username.lstrip("@")})' if away_user and away_user.username else away_nick
    title=f"🏒 Матч #{m.id} завершён\n<b>{html.escape(str(home_name))}</b> <b>{m.home_score}:{m.away_score}</b> <b>{html.escape(str(away_name))}</b>"
    if m.mode in ('ranked','pvp','pve'):
        change=m.rating_change or 0
        title+=f"\n⭐ Изменение рейтинга: <b>{change if for_home else -change:+d}</b>"
    from collections import Counter
    goals_by_player=Counter(); assists_by_player=Counter()
    for goal in (m.home_goals or [])+(m.away_goals or []):
        if goal.get('scorer'): goals_by_player[goal['scorer']]+=1
        if goal.get('assist'): assists_by_player[goal['assist']]+=1
        if goal.get('assist2'): assists_by_player[goal['assist2']]+=1
    point_players=set(goals_by_player)|set(assists_by_player)
    player_team={}
    for goal in (m.home_goals or [])+(m.away_goals or []):
        team=goal.get('team','')
        for name in (goal.get('scorer'),goal.get('assist'),goal.get('assist2')):
            if name: player_team[name]=team
    point_lines='\n'.join(
        f"• <b>{html.escape(str(name))}</b> · <b>{html.escape(str(player_team.get(name,'—')))}</b> — <b>{goals_by_player[name]}+{assists_by_player[name]} ({goals_by_player[name]+assists_by_player[name]} оч.)</b>"
        for name in sorted(point_players,key=lambda n:(-(goals_by_player[n]+assists_by_player[n]),n))
    ) or '—'
    title+=f"\n\n⭐ <b>Очки игроков (гол+пас):</b>\n{point_lines}"
    home_events=m.events or []
    def stat(kind,side):
        return sum(1 for e in home_events if e.get('type')==kind and e.get('side')==side)
    side='home' if for_home else 'away'; other='away' if for_home else 'home'
    own_goals_count=len(own_goals or []); opp_goals_count=len(opp_goals or [])
    own_shots=stat('shot',side)+own_goals_count; opp_shots=stat('shot',other)+opp_goals_count
    own_saves=max(0,opp_shots-opp_goals_count); opp_saves=max(0,own_shots-own_goals_count)
    own_pct=(own_saves/opp_shots*100) if opp_shots else 0; opp_pct=(opp_saves/own_shots*100) if own_shots else 0
    title+=f"\n\n🎯 <b>Броски: {own_shots}:{opp_shots}</b> · 🧤 <b>Сейвы: {own_saves} ({own_pct:.1f}%):{opp_saves} ({opp_pct:.1f}%)</b>"
    own_pen=stat('penalty',side); opp_pen=stat('penalty',other)
    own_pp=stat('powerplay',side); opp_pp=stat('powerplay',other)
    own_pp_goals=sum(1 for g in (own_goals or []) if g.get('powerplay'))
    opp_pp_goals=sum(1 for g in (opp_goals or []) if g.get('powerplay'))
    title+=f"\n⚠️ <b>Удаления: {own_pen}:{opp_pen}</b> · 🔵 <b>Реализованное большинство: {own_pp_goals}:{opp_pp_goals}</b> (возможностей {own_pp}:{opp_pp})"
    if point_players:
        top=max(point_players,key=lambda name:(goals_by_player[name]+assists_by_player[name],goals_by_player[name],assists_by_player[name],str(name)))
        team_name=player_team.get(top,'Команда не определена')
        title+=(
            f"\n⭐ <b>MVP матча: {html.escape(str(top))}</b>"
            f"\n🏒 Команда: <b>{html.escape(str(team_name))}</b>"
            f"\n📊 Почему лучший: <b>{goals_by_player[top]} гола(ов) + {assists_by_player[top]} ассиста(ов) = {goals_by_player[top]+assists_by_player[top]} результативных очка</b>."
        )
    # Shootout winners have the same regulation goal totals; use the settled match score,
    # which includes the shootout tiebreaker, to calculate the displayed rewards.
    won = (m.home_score > m.away_score) if for_home else (m.away_score > m.home_score)
    if m.mode in ('pve','tournament'):
        coins_awarded = int(m.reward or 0) if won else int(int(m.reward or 0)*.5)
    else:
        coins_awarded = (1000 if won else 500) if m.mode in ('pvp','ranked','bot','cup_bot') else 0
        if m.bet and won:
            coins_awarded += int(m.bet)*2
    gems_awarded = 0 if m.mode in ('cup','cup_bot') else (1 if won else 0)
    title+=f"\n\n💰 <b>Начислено за матч:</b>\n🪙 Монеты: <b>+{coins_awarded}</b>\n💎 Кристаллы: <b>+{gems_awarded}</b>"
    title+="\n\nПосмотреть трансляцию: /match"
    return title

async def process_match(match_id,bot):
    logger.info('Processing match #%s', match_id)
    await prepare_match(match_id,bot)
    while True:
        messages=[]
        chat_ids=[]
        done=False
        wait_for_preparation=False
        should_finish=False
        async with Session() as s:
            m=await s.scalar(select(Match).where(Match.id==match_id).with_for_update().execution_options(populate_existing=True))
            if not m or m.status not in ('preparing','running','completed'):
                return
            if m.status=='preparing':
                wait_for_preparation=True
            elif m.status=='completed':
                should_finish=True
            else:
                match_events=m.events or []
                end_minute=65 if any(e.get('minute')==65 for e in match_events) else 60
                next_min=min(end_minute,m.minute+1)
                available=[e for e in match_events if e.get('minute',next_min)<=next_min]
                previous_index=m.event_index
                event=available[previous_index] if previous_index<len(available) else None
                # Drain events in chronological order, one Telegram event per tick.
                # Keep the simulation minute fixed until every event from that minute is delivered.
                if event is not None:
                    m.event_index=previous_index+1
                else:
                    m.minute=next_min
                m.updated_at=now()
                done=m.minute>=end_minute and m.event_index>=len(match_events)
                chat_ids=[m.home_user_id]+([m.away_user_id] if m.away_user_id else [])
                home_name=m.home_name or 'Команда 1'
                away_name=m.away_name or 'Команда 2'
                if event is not None and event.get('type')!='shot':
                    if m.mode in ('cup','cup_bot'):
                        home_user=await s.get(User,m.home_user_id)
                        home_nick=(home_user.team_name or home_user.first_name or f'Игрок {m.home_user_id}') if home_user else f'Игрок {m.home_user_id}'
                        home_name=f'{home_nick} (@{home_user.username.lstrip("@")})' if home_user and home_user.username else home_nick
                        away_user=await s.get(User,m.away_user_id) if m.away_user_id else None
                        away_nick=(away_user.team_name or away_user.first_name or ('Команда бота' if not m.away_user_id else f'Игрок {m.away_user_id}')) if away_user else 'Команда бота'
                        away_name=f'{away_nick} (@{away_user.username.lstrip("@")})' if away_user and away_user.username else away_nick
                    delivered_events=available[:previous_index]
                    live_home=sum(1 for e in delivered_events if e.get('type')=='goal' and e.get('side')=='home')
                    live_away=sum(1 for e in delivered_events if e.get('type')=='goal' and e.get('side')=='away')
                    minute=event.get('minute',next_min)
                    if event.get('type')=='goal':
                        if event.get('side')=='home':
                            live_home+=1
                        else:
                            live_away+=1
                    if event.get('type')=='shootout_shot':
                        series=f"\n🎯 Буллиты: {event.get('shootout_home',0)} — {event.get('shootout_away',0)}"
                        messages.append(f"⏱ {minute}' {event.get('text','')}\n🏒 {home_name} {live_home}:{live_away} {away_name}{series}")
                    elif event.get('type')=='final':
                        messages.append(f"⏱ {minute}' {event.get('text','')}\n🏒 {home_name} {m.home_score}:{m.away_score} {away_name}")
                    else:
                        messages.append(f"⏱ {minute}' {event.get('text','')}\n🏒 {home_name} {live_home}:{live_away} {away_name}")
                # Commit the event cursor before network I/O so DB connections and row locks
                # are never held while Telegram responds.
                await s.commit()
        if wait_for_preparation:
            await asyncio.sleep(0.5)
            continue
        if should_finish:
            await finish_match(match_id,bot)
            return
        # Send each event as its own message; the next tick provides a readable pause.
        if messages and chat_ids:
            for chat_id in dict.fromkeys(chat_ids):
                await send(bot,chat_id,messages[0],parse_mode='HTML')
        if done:
            break
        await asyncio.sleep(TICK)
    await finish_match(match_id,bot)
    logger.info('Finished processing match #%s', match_id)

async def award_pack_card(session,user_id,pack_name):
    """Award and open a configured pack without charging the winner."""
    pack=PACKS[pack_name]
    config=await session.get(PackConfig,pack_name)
    rarity=rarity_pick(config.odds if config and config.odds else pack['odds'])
    cards=(await session.scalars(select(Card).where(Card.active.is_(True),Card.rarity==rarity,Card.source!='demo'))).all()
    if not cards:
        available=(await session.scalars(select(Card.rarity).where(Card.active.is_(True),Card.source!='demo').distinct())).all()
        if not available:
            logger.warning('Cannot award %s pack to %s: no real cards in database',pack_name,user_id)
            return None
        from .game import RARITY_RANGES
        target=RARITY_RANGES[rarity]
        midpoint=(target[0]+target[1])/2
        nearest=min(available,key=lambda value:abs(sum(RARITY_RANGES.get(value,target))/2-midpoint))
        cards=(await session.scalars(select(Card).where(Card.active.is_(True),Card.rarity==nearest,Card.source!='demo'))).all()
    if not cards: return None
    card=random.choice(cards)
    session.add(OwnedCard(user_id=user_id,card_id=card.id,slot=''))
    return card

async def finalize_daily_tournament(session, tournament, bot, actor_id=0):
    """Pay final standings, publish results, then remove tournament data."""
    from .models import TournamentEntry, TournamentPrizeConfig, ClanTournamentEntry
    entries=(await session.scalars(select(TournamentEntry).where(TournamentEntry.tournament_id==tournament.id,TournamentEntry.games>0).order_by(TournamentEntry.points.desc(),TournamentEntry.wins.desc(),TournamentEntry.goals.desc(),TournamentEntry.user_id))).all()
    defaults={1:(10000,20),2:(7000,15),3:(5000,10),4:(3000,7),5:(2000,5)}
    ranked=[]
    for place,entry in enumerate(entries,1):
        user=await session.get(User,entry.user_id)
        coins=gems=0
        if place<=5:
            cfg=await session.get(TournamentPrizeConfig,place)
            coins,gems=(cfg.coins,cfg.gems) if cfg else defaults[place]
            if user and not user.is_banned:
                user.coins=_counter(user.coins)+coins
                user.gems=_counter(user.gems)+gems
        ranked.append((place,entry,user,coins,gems))
    extra=''
    if ranked and ranked[0][2] and not ranked[0][2].is_banned:
        card=await award_pack_card(session,ranked[0][2].id,'Элитный')
        if card: extra=f'\n🎁 Дополнительный пак «Элитный»: {card.player_name} · {card.ovr} OVR.'
    table=[]
    for place,entry,user,coins,gems in ranked:
        name=(user.first_name or f'Игрок {entry.user_id}') if user else f'Игрок {entry.user_id}'
        table.append(f'{place}. {name} — {entry.points} очк. · {entry.games} матч. · {entry.wins} побед · {entry.goals} голов')
    title=tournament.title or 'Без названия'
    header=f'🏁 Турнир «{title}» завершён!\n\n🏆 ИТОГОВАЯ ТУРНИРНАЯ ТАБЛИЦА\n'+('\n'.join(table) if table else 'Участников нет.')
    for place,entry,user,coins,gems in ranked:
        if user and not user.is_banned:
            message=header+f'\n\n🎉 Ваше место: {place}.\n🎁 Награда: {coins} 🪙 и {gems} 💎.'
            if coins or gems: message+=' Награда начислена на баланс.'
            if place==1: message+=extra
            await send(bot,user.id,message)
    # Keep the tournament and its standings for the admin panel/history.
    # Marking it closed prevents ensure_daily_tournament() from recreating it as open.
    tournament.status='closed'
    tournament.rewarded_at=now()
    tid=tournament.id
    await session.commit()
    logger.info('Daily tournament %s finalized, rewards paid and standings announced; record retained as closed',tid)


async def close_old_tournaments(session,bot):
    """Турниры больше не закрываются автоматически по времени."""
    return


async def audit_worker(session,target_id,action,details=''):
    from .models import AuditLog
    session.add(AuditLog(actor_id=0,action=action,target_id=target_id,details=str(details)))
    await session.commit()


async def close_old_clan_tournaments(session,bot):
    current_date=now().date()
    iso=current_date.isocalendar()
    current_key=f'{iso.year}-W{iso.week:02d}'
    current=await session.scalar(select(WeeklyClanTournament).where(WeeklyClanTournament.week_key==current_key))
    if not current:
        session.add(WeeklyClanTournament(week_key=current_key,status='open'))
        await session.flush()
    old_weeks=(await session.scalars(select(WeeklyClanTournament).where(WeeklyClanTournament.week_key<current_key,WeeklyClanTournament.status=='open').order_by(WeeklyClanTournament.week_key))).all()
    notifications=[]
    weekly_prizes={1:(30000,60),2:(20000,40),3:(15000,30),4:(10000,20),5:(5000,10)}
    for old in old_weeks:
        year_text,week_text=old.week_key.split('-W')
        week_start_date=date.fromisocalendar(int(year_text),int(week_text),1)
        week_start=datetime.combine(week_start_date,datetime.min.time(),tzinfo=MOSCOW).astimezone(timezone.utc)
        week_end=week_start+timedelta(days=7)
        unfinished=await session.scalar(select(Match.id).where(Match.created_at>=week_start,Match.created_at<week_end,Match.status.in_(['searching','challenge','queued','running'])).limit(1))
        if unfinished:
            continue
        rows=(await session.scalars(select(WeeklyClanTournamentEntry).where(WeeklyClanTournamentEntry.tournament_id==old.id).order_by(WeeklyClanTournamentEntry.points.desc(),WeeklyClanTournamentEntry.wins.desc(),WeeklyClanTournamentEntry.goals.desc(),WeeklyClanTournamentEntry.clan_id).limit(5))).all()
        for place,row in enumerate(rows,1):
            clan=await session.get(Clan,row.clan_id)
            if not clan: continue
            coins,gems=weekly_prizes[place]
            members=(await session.scalars(select(ClanMember).where(ClanMember.clan_id==clan.id))).all()
            for member in members:
                user=await session.get(User,member.user_id)
                if not user: continue
                user.coins=_counter(user.coins)+coins
                user.gems=_counter(user.gems)+gems
                message=(f'🏆 <b>ИТОГИ НЕДЕЛЬНОЙ БИТВЫ КЛАНОВ</b>\n🛡 Клан «{html.escape(clan.name)}» занял <b>{place}-е место</b>!\n🎁 Ваша награда: <b>{coins:,} 🪙</b> и <b>{gems} 💎</b>.').replace(',',' ')
                if place==1:
                    card=await award_pack_card(session,user.id,'Премиум')
                    if card: message+=f'\n🎟 <b>Бонус:</b> премиум-пак открыт автоматически!\n🃏 {html.escape(card.player_name)} · {card.ovr} OVR · {html.escape(card.rarity)}.'
                notifications.append((user.id,message))
        old.status='completed'; old.rewarded_at=now()
    await session.commit()
    for user_id,message in notifications:
        await send(bot,user_id,message,parse_mode='HTML')

async def expire_challenges(session,bot):
    from .models import Match, User
    cutoff=now().astimezone(timezone.utc)-timedelta(minutes=30)
    rows=(await session.scalars(select(Match).where(Match.status=='challenge',Match.created_at<cutoff))).all()
    for m in rows:
        u=await session.get(User,m.home_user_id)
        if u: u.coins+=m.bet
        m.status='expired'
        await send(bot,m.home_user_id,f'⌛ Вызов #{m.id} истёк без ответа. Ставка возвращена.')
    if rows: await session.commit()

async def expire_match_searches(session,bot):
    cutoff=now().astimezone(timezone.utc)-timedelta(minutes=10)
    rows=(await session.scalars(select(MatchQueue).where(MatchQueue.created_at<cutoff))).all()
    for queue in rows:
        await send(bot,queue.user_id,'⌛ Поиск соперника завершён без подбора за 10 минут. Матч не был создан — попробуйте запустить поиск ещё раз.')
        await session.delete(queue)
    if rows: await session.commit()

async def matchmaking(bot=None):
    notifications=[]
    async with Session() as s:
        # Move searches created by older versions out of match history.
        legacy=(await s.scalars(select(Match).where(Match.status=='searching').with_for_update())).all()
        for old_search in legacy:
            if old_search.home_user_id and not await s.get(MatchQueue,old_search.home_user_id):
                s.add(MatchQueue(user_id=old_search.home_user_id,mode=old_search.mode,
                    home_name=old_search.home_name,home_power=old_search.home_power,
                    home_goalie=old_search.home_goalie,league=old_search.league or '',
                    created_at=old_search.created_at))
            await s.delete(old_search)
        waiting=(await s.scalars(select(MatchQueue).order_by(MatchQueue.created_at,MatchQueue.user_id).with_for_update())).all()
        paired=set()
        for first in waiting:
            if first.user_id in paired: continue
            for second in waiting:
                if second.user_id==first.user_id or second.user_id in paired: continue
                if first.mode!=second.mode or first.league!=second.league: continue
                if first.mode=='clan':
                    c1=await s.scalar(select(ClanMember).where(ClanMember.user_id==first.user_id))
                    c2=await s.scalar(select(ClanMember).where(ClanMember.user_id==second.user_id))
                    if not c1 or not c2 or c1.clan_id==c2.clan_id: continue
                match=Match(mode=first.mode,status='queued',home_user_id=first.user_id,away_user_id=second.user_id,
                    home_name=first.home_name,away_name=second.home_name,home_power=first.home_power,
                    away_power=second.home_power,home_goalie=first.home_goalie,away_goalie=second.home_goalie,league=first.league)
                s.add(match); await s.flush()
                notifications.extend([(first.user_id,f'✅ Соперник найден! Матч #{match.id} начинается: {first.home_name} — {second.home_name}.'),
                    (second.user_id,f'✅ Соперник найден! Матч #{match.id} начинается: {first.home_name} — {second.home_name}.')])
                await s.delete(first); await s.delete(second); paired.update({first.user_id,second.user_id}); break
        cutoff=now().astimezone(timezone.utc)-timedelta(seconds=30)
        bot_offers=[]
        for queue in waiting:
            if queue.user_id in paired or queue.mode not in ('pvp','ranked') or queue.bot_offer_sent: continue
            created=queue.created_at
            if created and created.tzinfo is None: created=created.replace(tzinfo=timezone.utc)
            if not created or created>cutoff: continue
            queue.bot_offer_sent=True
            bot_offers.append(queue.user_id)
        await s.commit()
    for uid,message in notifications: await send(bot,uid,message)
    if bot:
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        for uid in bot_offers:
            try:
                await bot.send_message(
                    uid,
                    '🔎 Не удалось найти соперника за 30 секунд. Поиск можно продолжить или сыграть с ботом.',
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text='🎮 Играть с ботом',callback_data='matchbot:start')
                    ]])
                )
            except Exception:
                logger.exception('Could not send bot-match offer to user=%s',uid)
    if notifications: logger.info('Matchmaking started %s real matches',len(notifications))

async def guarded_process_match(match_id,bot,redis_client=None):
    lock=None
    if redis_client is not None:
        try:
            lock=redis_client.lock(f'kosh:match:{match_id}',timeout=7200,blocking_timeout=0)
            acquired=await lock.acquire(blocking=False)
            if not acquired: return
        except Exception:
            lock=None
    try:
        await process_match(match_id,bot)
    except Exception:
        logger.exception('Unhandled error while processing match #%s', match_id)
        raise
    finally:
        if lock is not None:
            try: await lock.release()
            except Exception: pass

async def process_ban_loot_giveaway(bot):
    """Resolve the single active 10-minute public giveaway exactly once."""
    async with Session() as s:
        setting=await s.scalar(select(AppSetting).where(AppSetting.setting_key=='ban_loot_giveaway').with_for_update())
        if not setting or not setting.setting_value:
            return
        try:
            data=json.loads(setting.setting_value)
            if data.get('status')!='registration':
                return
            deadline=datetime.fromisoformat(data['ends_at'])
            if deadline.tzinfo is None:
                deadline=deadline.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc)<deadline:
                return
        except Exception:
            logger.exception('Invalid banned-loot giveaway state')
            return
        participant_ids=list(dict.fromkeys(int(x) for x in data.get('participants',[])))
        recipients=(await s.scalars(select(User).where(User.id.in_(participant_ids),User.is_banned.is_(False)))).all() if participant_ids else []
        if not recipients:
            data['status']='finished'
            data['finished_at']=datetime.now(timezone.utc).isoformat()
            data['registration_count']=0
            data['result']='no_participants'
            serialized=json.dumps(data,ensure_ascii=False)
            setting.setting_value=serialized
            history_setting=await s.get(AppSetting,f"ban_loot_giveaway_history:{data.get('giveaway_id','')}")
            if history_setting:
                history_setting.setting_value=serialized
            await s.commit()
            return
        recipient_ids=[u.id for u in recipients]
        banned_id=int(data['banned_user_id'])
        target=await s.get(User,banned_id)
        owned_ids=list(data.get('owned_card_ids',[])) if data.get('cards') else []
        moved_cards=0
        card_wins={}
        for owned_id in owned_ids:
            owned=await s.get(OwnedCard,int(owned_id))
            if not owned or owned.user_id!=banned_id:
                continue
            card=await s.get(Card,owned.card_id)
            receiver_id=random.choice(recipient_ids)
            owned.user_id=receiver_id
            owned.slot=''
            owned.locked=False
            moved_cards+=1
            if card:
                card_wins.setdefault(receiver_id,[]).append({
                    'card_id':card.id,'player_name':card.player_name,'club':card.club,
                    'position':card.position,'ovr':card.ovr,'rarity':card.rarity,
                    'country':card.country,'league':card.league
                })
        coins=int(data.get('coins',0)) if data.get('currency') else 0
        gems=int(data.get('gems',0)) if data.get('currency') else 0
        currency_wins={}
        if target and coins:
            receiver_id=random.choice(recipient_ids)
            receiver=await s.get(User,receiver_id)
            receiver.coins+=coins
            currency_wins.setdefault(receiver_id,[]).append(f'{coins} 🪙')
        if target and gems:
            receiver_id=random.choice(recipient_ids)
            receiver=await s.get(User,receiver_id)
            receiver.gems+=gems
            currency_wins.setdefault(receiver_id,[]).append(f'{gems} 💎')
        if target:
            if data.get('currency'):
                target.coins=0
                target.gems=0
        data['status']='finished'
        data['finished_at']=datetime.now(timezone.utc).isoformat()
        data['registration_count']=len(participant_ids)
        data['result']={'cards':moved_cards,'coins':coins,'gems':gems,'card_wins':card_wins,'currency_wins':currency_wins,'participants':recipient_ids}
        serialized=json.dumps(data,ensure_ascii=False)
        setting.setting_value=serialized
        history_setting=await s.get(AppSetting,f"ban_loot_giveaway_history:{data.get('giveaway_id','')}")
        if history_setting:
            history_setting.setting_value=serialized
        s.add(AuditLog(actor_id=int(data.get('admin_id') or 0),action='ban_loot_giveaway_finished',target_id=banned_id,
                       details=f'participants={len(recipient_ids)};cards={moved_cards};coins={coins};gems={gems}'))
        await s.commit()
    for user in recipients:
        card_count=card_wins.get(user.id,0)
        currency=currency_wins.get(user.id,[])
        if card_count or currency:
            parts=[]
            if card_count:
                parts.append(f'🃏 Карточек: {card_count}')
            if currency:
                parts.append('Валюта: '+', '.join(currency))
            await send(bot,user.id,'🎉 <b>Вы выиграли в раздаче имущества!</b>\n'+'\n'.join(parts)+'\nНаграды уже добавлены в ваш аккаунт.',parse_mode='HTML')
        else:
            await send(bot,user.id,'🎲 Раздача завершена. В этот раз вам ничего не выпало — удачи в следующий раз!')
    logger.info('Banned-loot giveaway completed: banned_user=%s participants=%s cards=%s coins=%s gems=%s',banned_id,len(recipients),moved_cards,coins,gems)


async def process_contests(bot):
    """Close expired contests, grant each place's reward, and notify players/admins."""
    completed=[]
    async with Session() as s:
        rows=(await s.scalars(select(AppSetting).where(
            AppSetting.setting_key.like('contest_history:%')
        ).order_by(AppSetting.setting_key).limit(100).with_for_update())).all()
        for row in rows:
            try:
                data=json.loads(row.setting_value or '{}')
                if data.get('status')!='active':
                    continue
                ends=datetime.fromisoformat(data.get('ends_at',''))
                if ends.tzinfo is None:
                    ends=ends.replace(tzinfo=timezone.utc)
            except Exception:
                logger.exception('Invalid contest record: %s',row.setting_key)
                continue
            if datetime.now(timezone.utc)<ends:
                continue
            participant_ids=list(dict.fromkeys(int(x) for x in data.get('participants',[])))
            eligible=(await s.scalars(select(User).where(
                User.id.in_(participant_ids),User.is_banned.is_(False)
            ).with_for_update())).all() if participant_ids else []
            eligible_ids=[u.id for u in eligible]
            prizes=data.get('prizes') or [{
                'place':1,'type':data.get('reward_type'),'amount':data.get('reward_amount'),
                'card_id':data.get('reward_card_id'),'label':data.get('reward_label') or data.get('prize') or 'Приз'
            }]
            prizes=sorted(prizes,key=lambda p:int(p.get('place',1)))
            winner_ids=random.sample(eligible_ids,min(len(eligible_ids),len(prizes))) if eligible_ids else []
            winners=[]
            reward_by_user={}
            for place,uid in enumerate(winner_ids,1):
                prize=next((p for p in prizes if int(p.get('place',0))==place),None)
                if prize is None:
                    continue
                user=next((u for u in eligible if u.id==uid),None)
                if not user:
                    continue
                reward_type=prize.get('type')
                reward_label=str(prize.get('label') or 'Приз')
                if reward_type=='coins':
                    user.coins+=int(prize.get('amount') or 0)
                elif reward_type=='gems':
                    user.gems+=int(prize.get('amount') or 0)
                elif reward_type=='kosh_coins':
                    amount=int(prize.get('amount') or 0)
                    user.kosh_coins=int(user.kosh_coins or 0)+amount
                    if amount:
                        raw_reference=int(data.get('contest_id') or 0)
                        safe_reference=raw_reference if 0<=raw_reference<=2147483647 else 0
                        s.add(EconomyLedger(user_id=uid,currency='kosh_coins',amount=amount,reason='contest_prize',reference_id=safe_reference))
                elif reward_type=='card':
                    card=await s.get(Card,int(prize.get('card_id') or 0))
                    if card and card.active:
                        s.add(OwnedCard(user_id=uid,card_id=card.id,slot=''))
                    else:
                        reward_label='Карточка недоступна — обратитесь к администратору'
                elif reward_type in ('bp_levels','premium'):
                    bp=await s.scalar(select(BattlePassProgress).where(
                        BattlePassProgress.user_id==uid,
                        BattlePassProgress.season==season_key()
                    ).with_for_update())
                    if not bp:
                        bp=BattlePassProgress(user_id=uid,season=season_key(),xp=0,premium=False,
                            claimed_free=[],claimed_premium=[],xp_curve=True)
                        s.add(bp)
                    ensure_bp_xp_curve(bp)
                    if reward_type=='bp_levels':
                        amount=max(1,min(100,int(prize.get('amount') or 1)))
                        current_level=bp_level_from_xp(bp.xp)
                        xp=sum(bp_xp_required(current_level+i+1)-bp_xp_required(current_level+i)
                               for i in range(min(amount,100-current_level)))
                        bp.xp=min(BP_MAX_XP,bp.xp+xp)
                        actual=bp_level_from_xp(bp.xp)-current_level
                        reward_label=f'{actual} уровней Battle Pass'
                    else:
                        bp.premium=True
                        reward_label='Premium Battle Pass'
                nickname=' '.join(x for x in (user.first_name,user.last_name) if x).strip() or 'Игрок'
                winners.append({'place':place,'user_id':uid,'username':user.username,'nickname':nickname,'reward_label':reward_label})
                reward_by_user[uid]=reward_label
            data['status']='finished'
            data['finished_at']=datetime.now(timezone.utc).isoformat()
            data['winners']=winners
            data['winner_count']=len(winners)
            data['eligible_participant_count']=len(eligible_ids)
            row.setting_value=json.dumps(data,ensure_ascii=False)
            completed.append((data,participant_ids,reward_by_user))
        if completed:
            await s.commit()
    for data,participant_ids,reward_by_user in completed:
        winners={int(x['user_id']):int(x['place']) for x in data.get('winners',[])}
        public_lines=[]
        admin_lines=[]
        for item in data.get('winners',[]):
            uid=int(item['user_id'])
            nickname=html.escape(str(item.get('nickname') or 'Игрок'))
            username=str(item.get('username') or '').strip()
            prize=html.escape(str(item.get('reward_label') or 'Приз'))
            public_lines.append(f"{item['place']}. {nickname} · ID <code>{uid}</code> — {prize}")
            admin_username=html.escape('@'+username if username else 'нет username')
            admin_lines.append(f"{item['place']}. {admin_username} · {nickname} · ID <code>{uid}</code> — {prize}")
        public_result='\n'.join(public_lines) or 'Победителей нет — никто не участвовал.'
        for uid in participant_ids:
            await send(bot,uid,"🏆 <b>РЕЗУЛЬТАТЫ КОНКУРСА</b>\n"+public_result,parse_mode='HTML')
            if uid in winners:
                label=html.escape(reward_by_user.get(uid,'Приз'))
                message=(f"🎉 <b>ВЫ ВЫИГРАЛИ!</b> 🏆\n\n"
                         f"🥇 Ваше место: <b>{winners[uid]}</b>\n"
                         f"🎁 Ваша награда: <b>{label}</b>\n\n"
                         "Награда автоматически выдана на ваш аккаунт. Поздравляем!")
            else:
                message='🏁 Конкурс завершён. В этот раз вы не выиграли. Спасибо за участие!'
            await send(bot,uid,message,parse_mode='HTML')
        await send(bot,int(data.get('admin_id') or 0),
            f"🏁 <b>КОНКУРС ЗАВЕРШЁН</b>\nУчастников: {len(participant_ids)}\nПобедители:\n"+
            ('\n'.join(admin_lines) if admin_lines else 'Победителей нет — никто не участвовал.'),parse_mode='HTML')
    if completed:
        logger.info('Finalized %s contests',len(completed))

async def _create_khl_cup_round(session, cup, participants, bot, stage='playoff', scheduled_at=None):
    """Create best-of-seven playoff series; each game is tracked as a separate Cup match."""
    participants=list(participants)
    random.shuffle(participants)
    bye=participants.pop() if len(participants)%2 else None
    pairings=[(participants[i],participants[i+1]) for i in range(0,len(participants),2)]
    round_no=int(cup.round_no or 99)+1
    cup.round_no=round_no
    first_round_no=100 if int(cup.playoff_size or 8)<=8 else 101
    display_round=max(1,round_no-first_round_no+1)
    notifications=[]
    if scheduled_at:
        schedule_time=scheduled_at.astimezone(MOSCOW) if scheduled_at.tzinfo else scheduled_at.replace(tzinfo=MOSCOW)
        schedule_label=schedule_time.strftime('%d.%m.%Y в %H:%M МСК')
    else:
        schedule_label='время будет объявлено дополнительно'
    if bye:
        session.add(KhlCupMatch(
            cup_id=cup.id,round_no=round_no,match_index=0,match_id=None,
            home_user_id=bye,away_user_id=0,winner_id=bye,status='completed',
            is_bot_match=False,stage=stage,scheduled_at=scheduled_at
        ))
        notifications.append((bye,f'🏆 <b>ПЛЕЙ-ОФФ · РАУНД {display_round}</b>\nВы проходите раунд автоматически. Следующий раунд будет назначен после завершения всех серий текущего раунда.'))
    for series_no,(first_id,second_id) in enumerate(pairings,1):
        home=await session.get(User,first_id)
        away=await session.get(User,second_id)
        home_name=(f"{(home.team_name or home.first_name or f'Игрок {first_id}')} (@{home.username.lstrip('@')})" if home and home.username else ((home.team_name or home.first_name or f'Игрок {first_id}') if home else f'Игрок {first_id}'))
        away_name=(f"{(away.team_name or away.first_name or f'Игрок {second_id}')} (@{away.username.lstrip('@')})" if away and away.username else ((away.team_name or away.first_name or f'Игрок {second_id}') if away else f'Игрок {second_id}'))
        # Schedule the first game of each series in a separate 10-minute slot.
        game_time=scheduled_at+timedelta(minutes=(series_no-1)*10) if scheduled_at else None
        game_schedule_label=(game_time.strftime('%d.%m.%Y в %H:%M МСК') if game_time else schedule_label)
        start_now=not game_time or game_time<=now()
        match=None
        if start_now:
            match=Match(mode='cup',status='queued',home_user_id=first_id,away_user_id=second_id,
                home_name=home_name,away_name=away_name,home_power=70,away_power=70,league='КХЛ')
            session.add(match)
            await session.flush()
        session.add(KhlCupMatch(cup_id=cup.id,round_no=round_no,match_index=series_no*10+1,
            match_id=match.id if match else None,home_user_id=first_id,away_user_id=second_id,
            status='queued' if match else 'scheduled',is_bot_match=False,stage=stage,scheduled_at=game_time))
        notifications.extend([
            (first_id,f'🏆 <b>ПЛЕЙ-ОФФ · РАУНД {display_round}</b>\n📅 Расписание вашей серии:\n{home_name} — {away_name}\n🕒 Первый матч: <b>{game_schedule_label}</b>\nСерия до 4 побед (максимум 7 матчей).'),
            (second_id,f'🏆 <b>ПЛЕЙ-ОФФ · РАУНД {display_round}</b>\n📅 Расписание вашей серии:\n{home_name} — {away_name}\n🕒 Первый матч: <b>{game_schedule_label}</b>\nСерия до 4 побед (максимум 7 матчей).')
        ])
    await session.flush()
    return notifications


async def _build_khl_cup_league_schedule(session,cup,participants):
    """Create 24 scheduled slots: four matches per participant per day, Mon-Sat."""
    participants=list(participants)
    year,week=cup.day_key.split('-W',1)
    base=date.fromisocalendar(int(year),int(week),1)
    pair_counts={}
    created=[]
    for day in range(6):
        for slot,(hour,minute) in enumerate(((10,10),(13,10),(16,10),(19,10))):
            shuffled=participants[:]
            random.shuffle(shuffled)
            pairs=[]
            while len(shuffled)>=2:
                best=None
                best_score=None
                for i in range(len(shuffled)):
                    for j in range(i+1,len(shuffled)):
                        key=tuple(sorted((shuffled[i],shuffled[j])))
                        score=pair_counts.get(key,0)
                        if best_score is None or score<best_score:
                            best=(i,j); best_score=score
                i,j=best
                a,b=shuffled[i],shuffled[j]
                pairs.append((a,b))
                pair_counts[tuple(sorted((a,b)))]=pair_counts.get(tuple(sorted((a,b))),0)+1
                shuffled=[x for k,x in enumerate(shuffled) if k not in (i,j)]
            if shuffled:
                pairs.append((shuffled[0],0))
            scheduled=datetime.combine(base+timedelta(days=day),datetime.min.time(),tzinfo=MOSCOW).replace(hour=hour,minute=minute)
            for index,(home_id,away_id) in enumerate(pairs,1):
                session.add(KhlCupMatch(cup_id=cup.id,round_no=day*4+slot+1,
                    match_index=index,match_id=None,home_user_id=home_id,away_user_id=away_id,
                    status='scheduled',is_bot_match=not bool(away_id),stage='league',scheduled_at=scheduled))
                created.append((home_id,away_id,scheduled))
    await session.flush()
    return created


async def process_khl_cup_schedule(bot):
    """Weekly KHL Cup: Sunday registration, Mon-Sat league, Sunday playoffs."""
    current=now().astimezone(MOSCOW)
    clock=(current.hour,current.minute)
    notifications=[]
    recovered_completed=[]

    async with Session() as s:
        if current.weekday()==6 and clock>=(19,0):
            next_monday=current.date()+timedelta(days=1)
            iso=next_monday.isocalendar()
            key=f'{iso.year}-W{iso.week:02d}'
            cup=await s.scalar(select(KhlCup).where(KhlCup.day_key==key).with_for_update())
            if cup is None:
                cup=KhlCup(day_key=key,status='registration',round_no=0,playoff_size=8)
                s.add(cup); await s.flush()
            if cup.status=='registration' and not cup.registration_notified:
                users=(await s.scalars(select(User.id).where(User.is_banned.is_(False)))).all()
                notifications.extend((uid,'🏆 Открыта регистрация на недельный Кубок КХЛ!\nСезон стартует в понедельник. Регистрация сегодня с 19:00 до 23:00 МСК. В регулярном этапе — 4 матча ежедневно, плей-офф в воскресенье.') for uid in users)
                cup.registration_notified=True
            if cup.status=='registration' and clock>=(23,0):
                entries=(await s.scalars(select(KhlCupEntry).where(KhlCupEntry.cup_id==cup.id).order_by(KhlCupEntry.registered_at))).all()
                cup.status='closed'
                if len(entries)<2:
                    cup.status='completed'; cup.finished_at=current
                    notifications.extend((e.user_id,'🏁 Кубок КХЛ не запущен: для сезона нужно минимум 2 участника.') for e in entries)
                else:
                    cup.playoff_size=8 if len(entries)<=16 else 16
                    await _build_khl_cup_league_schedule(s,cup,[e.user_id for e in entries])
                    notifications.extend((e.user_id,'🔒 Регистрация закрыта. Первый матч сезона — в понедельник в 12:10 МСК.') for e in entries)
        # Find this week's Cup, keyed by Monday.
        iso=current.date().isocalendar()
        week_key=f'{iso.year}-W{iso.week:02d}'
        cup=await s.scalar(select(KhlCup).where(KhlCup.day_key==week_key).with_for_update())
        global _LAST_KHL_CUP_DIAG
        diag_minute=current.strftime('%Y-%m-%d %H:%M')
        if globals().get('_LAST_KHL_CUP_DIAG')!=diag_minute:
            globals()['_LAST_KHL_CUP_DIAG']=diag_minute
            if cup:
                diag_counts={}
                for status,count in (await s.execute(
                    select(KhlCupMatch.status,func.count(KhlCupMatch.id))
                    .where(KhlCupMatch.cup_id==cup.id,KhlCupMatch.stage=='league')
                    .group_by(KhlCupMatch.status)
                )).all():
                    diag_counts[status]=count
                logger.info('KHL Cup scheduler state: local=%s week_key=%s cup_id=%s cup_status=%s slot_statuses=%s',
                            current.isoformat(),week_key,cup.id,cup.status,diag_counts)
            else:
                logger.warning('KHL Cup scheduler: no cup found for local=%s week_key=%s',current.isoformat(),week_key)
        if cup and cup.status=='running':
            league_match_states=(await s.execute(
                select(KhlCupMatch.status,func.count(KhlCupMatch.id))
                .where(KhlCupMatch.cup_id==cup.id,KhlCupMatch.stage=='league')
                .group_by(KhlCupMatch.status)
            )).all()
            league_matches_total=sum(count for _,count in league_match_states)
            league_matches_done=sum(count for status,count in league_match_states if status=='completed')
            if league_matches_total==0 or league_matches_done!=league_matches_total:
                logger.info('KHL Cup playoff draw postponed: regular season not complete; cup=%s completed=%s total=%s states=%s',
                            cup.id,league_matches_done,league_matches_total,dict(league_match_states))
            else:
                entries=(await s.scalars(select(KhlCupEntry).where(KhlCupEntry.cup_id==cup.id).order_by(
                KhlCupEntry.points.desc(),KhlCupEntry.wins.desc(),KhlCupEntry.goals.desc(),KhlCupEntry.user_id
            ))).all()
                qualified=entries[:cup.playoff_size]
                if len(qualified)>=2:
                    cup.status='playoffs'; cup.round_no=99
                    playoff_start=current.replace(hour=10,minute=0,second=0,microsecond=0)
                    days_until_sunday=(6-current.weekday())%7
                    if days_until_sunday==0 and current>=playoff_start:
                        days_until_sunday=7
                    playoff_start=playoff_start+timedelta(days=days_until_sunday)
                    notifications.extend(await _create_khl_cup_round(s,cup,[e.user_id for e in qualified],bot,stage='playoff',scheduled_at=playoff_start))
                    notifications.extend((e.user_id,'🏆 Регулярный этап завершён! Сегодня плей-офф Кубка КХЛ. Соперник и ваша пара указаны в отдельном сообщении.') for e in qualified)
                else:
                    cup.status='completed'; cup.finished_at=current
                    notifications.extend((e.user_id,'🏁 Кубок КХЛ завершён: для плей-офф не хватило участников.') for e in entries)
        if cup and cup.status=='playoffs':
            # One-time repair for the already-created playoff round: preserve all
            # played/live games and only stagger first games that have not started.
            playoff_round=int(cup.round_no or 0)
            repair_key=f'khl_cup_playoff_slots_v1:{cup.id}:{playoff_round}'
            repair_marker=await s.get(AppSetting,repair_key)
            if not repair_marker:
                first_games=(await s.scalars(select(KhlCupMatch).where(
                    KhlCupMatch.cup_id==cup.id,
                    KhlCupMatch.stage=='playoff',
                    KhlCupMatch.round_no==playoff_round,
                    KhlCupMatch.match_index%10==1,
                    KhlCupMatch.status=='scheduled',
                    KhlCupMatch.match_id.is_(None)
                ).order_by(KhlCupMatch.match_index).with_for_update())).all()
                # Start the remaining untouched series one by one, ten minutes apart.
                # Completed series, live matches, and their scores are never modified.
                next_slot=current+timedelta(minutes=1)
                for slot_number,row in enumerate(first_games):
                    row.scheduled_at=next_slot+timedelta(minutes=slot_number*10)
                    for uid in (row.home_user_id,row.away_user_id):
                        if uid:
                            notifications.append((uid,
                                f'🏆 Расписание плей-офф обновлено: первый матч вашей серии назначен на '
                                f'{row.scheduled_at.astimezone(MOSCOW):%H:%M} МСК. Уже сыгранные матчи и счёт сохранены.'))
                s.add(AppSetting(setting_key=repair_key,setting_value='done'))
                logger.info('KHL Cup playoff schedule repair: cup=%s round=%s untouched_series=%s',
                            cup.id,playoff_round,len(first_games))
        if cup and cup.status in ('registration','closed','running','playoffs','completed'):
            # Align untouched league slots with the updated 12:10 / 17:10 Moscow schedule.
            # Only untouched scheduled rows are shifted; started/completed games stay intact.
            if current.weekday()<6 and cup.status in ('registration','closed','running'):
                legacy_slots=(await s.scalars(select(KhlCupMatch).where(
                    KhlCupMatch.cup_id==cup.id,KhlCupMatch.stage=='league',
                    KhlCupMatch.status=='scheduled',KhlCupMatch.scheduled_at.is_not(None)
                ).with_for_update())).all()
                for legacy in legacy_slots:
                    slot_time=legacy.scheduled_at
                    if slot_time.hour in (9,12):
                        legacy.scheduled_at=slot_time.replace(hour=12,minute=10,second=0,microsecond=0)
                    elif slot_time.hour in (15,18):
                        legacy.scheduled_at=slot_time.replace(hour=17,minute=10,second=0,microsecond=0)
            if current.weekday()<6 and cup.status in ('registration','closed'):
                cup.status='running'
                if not cup.started_at: cup.started_at=current
            # One-time full-week schedule update: notify every entrant with the new Moscow start times.
            schedule_update_key=f'khl_cup_schedule_personal_v3:{cup.id}'
            schedule_update_marker=await s.get(AppSetting,schedule_update_key)
            if not schedule_update_marker:
                all_slots=(await s.scalars(select(KhlCupMatch).where(
                    KhlCupMatch.cup_id==cup.id,KhlCupMatch.stage=='league',
                    KhlCupMatch.scheduled_at.is_not(None)
                ).order_by(KhlCupMatch.scheduled_at,KhlCupMatch.round_no,KhlCupMatch.match_index))).all()
                if all_slots:
                    all_entries=(await s.scalars(select(KhlCupEntry).where(KhlCupEntry.cup_id==cup.id))).all()
                    for entry in all_entries:
                        # Each player receives only the matches in which they participate.
                        own_slots=[row for row in all_slots
                                   if entry.user_id in (row.home_user_id,row.away_user_id)]
                        today_rows=[]
                        future_rows=[]
                        for slot_row in own_slots:
                            slot_time=slot_row.scheduled_at
                            if slot_time.tzinfo is None: slot_time=slot_time.replace(tzinfo=MOSCOW)
                            else: slot_time=slot_time.astimezone(MOSCOW)
                            if slot_time.date()==current.date():
                                today_rows.append((slot_row,slot_time))
                            elif slot_time.date()>current.date():
                                future_rows.append((slot_row,slot_time))
                        schedule_lines=[
                            '🏒 <b>ВАШЕ РАСПИСАНИЕ — КУБОК КХЛ</b>',
                            '⏰ Время указано по Москве.',
                            '',
                            '📌 <b>Сегодня:</b>'
                        ]
                        if today_rows:
                            for slot_row,slot_time in today_rows:
                                home_nick=await cup_player_nick(s,slot_row.home_user_id)
                                away_nick=await cup_player_nick(s,slot_row.away_user_id)
                                schedule_lines.append(
                                    f'{slot_time:%H:%M} — <b>{html.escape(home_nick)}</b> vs <b>{html.escape(away_nick)}</b>'
                                )
                        else:
                            schedule_lines.append('Сегодня у вас матчей нет.')
                        if future_rows:
                            schedule_lines.extend(['', '📅 <b>Ваши следующие матчи:</b>'])
                            for slot_row,slot_time in future_rows:
                                home_nick=await cup_player_nick(s,slot_row.home_user_id)
                                away_nick=await cup_player_nick(s,slot_row.away_user_id)
                                schedule_lines.append(
                                    f'{slot_time:%d.%m %H:%M} — <b>{html.escape(home_nick)}</b> vs <b>{html.escape(away_nick)}</b>'
                                )
                        full_schedule='\n'.join(schedule_lines)
                        notifications.append((entry.user_id,full_schedule))
                    s.add(AppSetting(setting_key=schedule_update_key,setting_value='sent'))
            if (current.weekday()<6 or current.weekday()==6 and cup.status=='playoffs') and clock>=(8,0):
                today=current.date().isoformat()
                notified=list(cup.schedule_notified_days or [])
                if today not in notified:
                    entries=(await s.scalars(select(KhlCupEntry).where(KhlCupEntry.cup_id==cup.id))).all()
                    day_start=datetime.combine(current.date(),datetime.min.time(),tzinfo=MOSCOW)
                    rows=(await s.scalars(select(KhlCupMatch).where(
                        KhlCupMatch.cup_id==cup.id,
                        KhlCupMatch.stage.in_(['league','playoff']),
                        KhlCupMatch.scheduled_at>=day_start,
                        KhlCupMatch.scheduled_at.is_not(None)
                    ).order_by(KhlCupMatch.scheduled_at,KhlCupMatch.match_index))).all()
                    # Include today's fixtures and every still-unplayed fixture through the end of the Cup week.
                    for entry in entries:
                        own_rows=[]
                        for row in rows:
                            if entry.user_id not in (row.home_user_id,row.away_user_id):
                                continue
                            if row.status in ('scheduled','queued','running') or (
                                row.stage=='playoff' and row.status=='completed' and row.match_id is None
                            ):
                                slot_time=row.scheduled_at
                                if slot_time.tzinfo is None:
                                    slot_time=slot_time.replace(tzinfo=MOSCOW)
                                else:
                                    slot_time=slot_time.astimezone(MOSCOW)
                                own_rows.append((row,slot_time))
                        lines=[
                            '🏒 <b>РАСПИСАНИЕ КУБКА КХЛ</b>',
                            '⏰ Все даты и время указаны по Москве.',
                            ''
                        ]
                        if not own_rows:
                            lines.append('У вас нет оставшихся матчей по расписанию.')
                        else:
                            grouped={}
                            for row,slot_time in own_rows:
                                grouped.setdefault(slot_time.date(),[]).append((row,slot_time))
                            for day,day_rows in sorted(grouped.items()):
                                if day==current.date():
                                    lines.append('📌 <b>Сегодня</b>')
                                else:
                                    lines.append(f'📅 <b>{day:%d.%m.%Y}</b>')
                                for row,slot_time in day_rows:
                                    if row.stage=='playoff' and row.match_id is None and row.status=='completed':
                                        lines.append(f'{slot_time:%H:%M} — Свободный проход в следующий раунд')
                                        continue
                                    home_name=await cup_player_nick(s,row.home_user_id)
                                    away_name=await cup_player_nick(s,row.away_user_id)
                                    lines.append(
                                        f'{slot_time:%H:%M} — <b>{html.escape(home_name)}</b> vs <b>{html.escape(away_name)}</b>'
                                    )
                                lines.append('')
                        notifications.append((entry.user_id,'\n'.join(lines).strip()))
                    cup.schedule_notified_days=notified+[today]
            if current.weekday()<6 or cup.status=='playoffs':
                # Fetch every still-scheduled game and compare normalized Moscow timestamps.
                # This also recovers slots missed while the worker was restarting/offline.
                scheduled_rows=(await s.scalars(select(KhlCupMatch).where(
                    KhlCupMatch.cup_id==cup.id,KhlCupMatch.stage.in_(['league','playoff']),
                    KhlCupMatch.status.in_(['scheduled','queued']),KhlCupMatch.scheduled_at.is_not(None),
                    KhlCupMatch.scheduled_at<=current
                ).order_by(KhlCupMatch.scheduled_at,KhlCupMatch.match_index).with_for_update())).all()
                due=[]
                recovered_completed=[]
                for candidate in scheduled_rows:
                    slot_time=candidate.scheduled_at
                    if slot_time.tzinfo is None:
                        slot_time=slot_time.replace(tzinfo=MOSCOW)
                    else:
                        slot_time=slot_time.astimezone(MOSCOW)
                    # A queued Cup slot may already point to a completed Match if the
                    # worker crashed between finishing the match and resolving its series.
                    # Re-run the resolver instead of leaving this slot permanently queued.
                    if candidate.stage=='playoff' and candidate.status=='queued' and candidate.match_id:
                        linked_match=await s.get(Match,candidate.match_id)
                        linked_status=linked_match.status if linked_match else 'missing'
                        logger.warning('KHL Cup playoff linked slot audit cup=%s slot=%s match=%s match_status=%s round=%s index=%s',
                                       cup.id,candidate.id,candidate.match_id,linked_status,candidate.round_no,candidate.match_index)
                        if linked_match and linked_match.status=='completed':
                            recovered_completed.append(candidate.match_id)
                            continue
                        if linked_match and linked_match.status in ('queued','preparing','running'):
                            # This is a live match; leave the slot linked and let the match worker handle it.
                            continue
                        # The linked match is missing or stuck in a non-runnable terminal/legacy state.
                        # Detach it and recreate the Cup match from the overdue slot below.
                        if linked_match:
                            linked_match.status='cancelled'
                            linked_match.updated_at=now()
                        candidate.match_id=None
                        candidate.status='scheduled'
                        candidate.scheduled_at=current-timedelta(seconds=1)
                        slot_time=candidate.scheduled_at
                        logger.error('KHL Cup playoff recovery: detached stale linked match cup=%s slot=%s old_match=%s old_status=%s',
                                     cup.id,candidate.id,linked_match.id if linked_match else None,linked_status)
                    # Recover a next series game by the actual participant pair, not
                    # by match_index arithmetic (legacy rows may use a different numbering).
                    if candidate.stage=='playoff' and candidate.status=='scheduled' and not candidate.match_id:
                        previous=(await s.scalars(select(KhlCupMatch).where(
                            KhlCupMatch.cup_id==cup.id,KhlCupMatch.stage=='playoff',
                            KhlCupMatch.round_no==candidate.round_no,
                            KhlCupMatch.match_index<candidate.match_index,
                            (
                                ((KhlCupMatch.home_user_id==candidate.home_user_id) & (KhlCupMatch.away_user_id==candidate.away_user_id))
                                | ((KhlCupMatch.home_user_id==candidate.away_user_id) & (KhlCupMatch.away_user_id==candidate.home_user_id))
                            )
                        ).order_by(KhlCupMatch.match_index))).all()
                        if previous and all(row.status=='completed' for row in previous):
                            slot_time=current-timedelta(seconds=1)
                            candidate.scheduled_at=slot_time
                            logger.info('KHL Cup playoff catch-up: making game due cup=%s round=%s match_index=%s pair=%s:%s previous_completed=%s',
                                        cup.id,candidate.round_no,candidate.match_index,
                                        candidate.home_user_id,candidate.away_user_id,len(previous))
                    # Send one personal reminder in the ten-minute window before kickoff.
                    if candidate.stage=='league' and candidate.status=='scheduled' and not candidate.match_id:
                        minutes_left=(slot_time-current).total_seconds()/60
                        reminder_key=f'khl_cup_10m_reminder:{candidate.id}'
                        reminder_marker=await s.get(AppSetting,reminder_key)
                        if 0 < minutes_left <= 10 and not reminder_marker:
                            opponent=await cup_player_nick(
                                s,candidate.away_user_id if candidate.home_user_id else candidate.home_user_id
                            )
                            reminder_text=(
                                '⏰ <b>До матча 10 минут!</b>\n'
                                'Соберите свой наилучший состав, для победы!\n'
                                f'🏒 Начало в {slot_time:%H:%M} МСК'
                            )
                            for uid in (candidate.home_user_id,candidate.away_user_id):
                                if uid:
                                    notifications.append((uid,reminder_text))
                            s.add(AppSetting(setting_key=reminder_key,setting_value='sent'))
                    
                    if slot_time.tzinfo is None:
                        slot_time=slot_time.replace(tzinfo=MOSCOW)
                    else:
                        slot_time=slot_time.astimezone(MOSCOW)
                    if slot_time<=current and (candidate.status=='scheduled' or not candidate.match_id):
                        due.append(candidate)
                if due:
                    logger.info('KHL Cup catch-up: cup=%s overdue_matches_to_queue=%s status=%s current=%s',
                                cup.id,len(due),cup.status,current.isoformat())
                for row in due:
                    home=await s.get(User,row.home_user_id)
                    away=await s.get(User,row.away_user_id) if row.away_user_id else None
                    home_nick=(home.team_name or home.first_name or 'Игрок') if home else 'Игрок'
                    away_nick=(away.team_name or away.first_name or 'Команда бота') if away else 'Команда бота'
                    home_name=f'{home_nick} (@{home.username.lstrip("@")})' if home and home.username else home_nick
                    away_name=f'{away_nick} (@{away.username.lstrip("@")})' if away and away.username else away_nick
                    match=Match(mode='cup_bot' if not row.away_user_id else 'cup',status='queued',
                        home_user_id=row.home_user_id,away_user_id=row.away_user_id,
                        home_name=home_name,away_name=away_name,
                        home_power=70,away_power=70,league='КХЛ')
                    s.add(match); await s.flush()
                    row.match_id=match.id; row.status='queued'
                    home_nick=await cup_player_nick(s,row.home_user_id)
                    away_nick=await cup_player_nick(s,row.away_user_id)
                    if row.stage=='league':
                        kickoff=(f'🏒 <b>КУБОК КХЛ — НАЧАЛО МАТЧА!</b>\n'
                                 f'🔴 {html.escape(home_nick)} vs 🔵 {html.escape(away_nick)}\n'
                                 f'⏱ Начинается прямая трансляция. Следите за ходом матча здесь!')
                        notifications.extend((uid,kickoff) for uid in (row.home_user_id,row.away_user_id) if uid)
        await s.commit()
    for recovered_match_id in dict.fromkeys(recovered_completed):
        await resolve_khl_cup_match(recovered_match_id,bot)
    for uid,message in notifications:
        if uid: await send(bot,uid,message,parse_mode='HTML' if '<b>' in message else None)


async def _grant_khl_cup_prize(session,user,cup_id,coins,gems,pack_rewards):
    """Credit weekly Cup currency and open every earned pack immediately."""
    from .models import OwnedCard
    user.coins=int(user.coins or 0)+coins
    user.gems=int(user.gems or 0)+gems
    if coins:
        session.add(EconomyLedger(user_id=user.id,currency='coins',amount=coins,reason='khl_cup_prize',reference_id=cup_id))
    if gems:
        session.add(EconomyLedger(user_id=user.id,currency='gems',amount=gems,reason='khl_cup_prize',reference_id=cup_id))
    opened=[]
    excluded=pack_card_exclusion()
    catalogue=(await session.scalars(select(Card).where(Card.active.is_(True),Card.source!='demo',excluded))).all()
    catalogue=unique_player_cards(catalogue)
    for pack_name,amount in pack_rewards.items():
        pack=PACKS[pack_name]
        cfg=await session.get(PackConfig,pack_name)
        odds=cfg.odds if cfg else pack['odds']
        available={}
        for rarity,weight in odds:
            cards=[card for card in catalogue if card.rarity==rarity]
            if cards and float(weight)>0: available[rarity]=(float(weight),cards)
        if not available:
            logger.warning('KHL Cup prize pack %s unavailable for user %s: no eligible cards',pack_name,user.id)
            continue
        for _ in range(amount):
            rarity=random.choices(list(available),weights=[v[0] for v in available.values()],k=1)[0]
            card=random.choice(available[rarity][1])
            session.add(OwnedCard(user_id=user.id,card_id=card.id,slot=''))
            opened.append(f'{card.player_name} ({card.ovr} OVR)')
    return opened


async def resolve_khl_cup_match(match_id,bot):
    """Resolve best-of-seven playoff series and advance only after four series wins."""
    current=now()
    notifications=[]
    async with Session() as s:
        cup_match=await s.scalar(select(KhlCupMatch).where(KhlCupMatch.match_id==match_id).with_for_update())
        if not cup_match or cup_match.stage!='playoff' or cup_match.status=='completed': return
        match=await s.get(Match,match_id)
        if not match or match.status!='completed' or not match.result_sent: return
        cup=await s.scalar(select(KhlCup).where(KhlCup.id==cup_match.cup_id).with_for_update())
        if not cup or cup.status!='playoffs': return
        winner_id=match.home_user_id if match.home_score>=match.away_score else (match.away_user_id or 0)
        cup_match.winner_id=winner_id; cup_match.status='completed'
        round_rows=(await s.scalars(select(KhlCupMatch).where(
            KhlCupMatch.cup_id==cup.id,KhlCupMatch.stage=='playoff',KhlCupMatch.round_no==cup_match.round_no
        ).order_by(KhlCupMatch.match_index))).all()
        series={}
        for row in round_rows:
            if row.away_user_id==0:
                series[row.match_index//10]=[row]
            else:
                series.setdefault(row.match_index//10,[]).append(row)
        winners=[]; losers=[]; round_finished=True
        for series_no,game_rows in series.items():
            if game_rows[0].away_user_id==0:
                winners.append(game_rows[0].home_user_id)
                continue
            home_id=game_rows[0].home_user_id
            away_id=game_rows[0].away_user_id
            home_wins=sum(1 for row in game_rows if row.status=='completed' and row.winner_id==home_id)
            away_wins=sum(1 for row in game_rows if row.status=='completed' and row.winner_id==away_id)
            if home_wins>=4 or away_wins>=4:
                series_winner=home_id if home_wins>=4 else away_id
                series_loser=away_id if series_winner==home_id else home_id
                winners.append(series_winner)
                losers.append(series_loser)
                home_user=await s.get(User,home_id)
                away_user=await s.get(User,away_id)
                home_label=(home_user.team_name or home_user.first_name or f'Игрок {home_id}') if home_user else f'Игрок {home_id}'
                away_label=(away_user.team_name or away_user.first_name or f'Игрок {away_id}') if away_user else f'Игрок {away_id}'
                if home_user and home_user.username:
                    home_label+=f' (@{home_user.username.lstrip("@")})'
                if away_user and away_user.username:
                    away_label+=f' (@{away_user.username.lstrip("@")})'
                series_lines=[
                    '🏁 СЕРИЯ ПЛЕЙ-ОФФ ЗАВЕРШЕНА!',
                    f'{home_label} — {away_label}',
                    f'Итог серии: {home_wins}:{away_wins}',
                    '',
                    '🏒 Сыгранные матчи:'
                ]
                for game_no,row in enumerate(game_rows,1):
                    played=await s.get(Match,row.match_id) if row.match_id else None
                    if played:
                        series_lines.append(
                            f'Матч #{played.id}: {played.home_name} {int(played.home_score or 0)}:{int(played.away_score or 0)} {played.away_name}'
                        )
                series_lines.append(
                    f'Победитель серии: {home_label if series_winner==home_id else away_label}'
                )
                series_message='\n'.join(series_lines)
                notifications.extend([(home_id,series_message),(away_id,series_message)])
                continue
            round_finished=False
            if all(row.status=='completed' for row in game_rows) and len(game_rows)<7:
                next_game=len(game_rows)+1
                # 2-2-1-1-1 home-ice pattern: higher-seeded (first) side hosts 1,2,5,7.
                first_hosts=next_game in (1,2,5,7)
                h_id,a_id=(home_id,away_id) if first_hosts else (away_id,home_id)
                home=await s.get(User,h_id); away=await s.get(User,a_id)
                home_nick=(home.team_name or home.first_name or f'Игрок {h_id}') if home else f'Игрок {h_id}'
                away_nick=(away.team_name or away.first_name or f'Игрок {a_id}') if away else f'Игрок {a_id}'
                home_name=f'{home_nick} (@{home.username.lstrip("@")})' if home and home.username else home_nick
                away_name=f'{away_nick} (@{away.username.lstrip("@")})' if away and away.username else away_nick
                # Keep a 10-minute break between games in the same best-of-seven series.
                round_start=now().astimezone(MOSCOW)+timedelta(minutes=10)
                s.add(KhlCupMatch(cup_id=cup.id,round_no=cup_match.round_no,
                    match_index=series_no*10+next_game,match_id=None,
                    home_user_id=home_id,away_user_id=away_id,status='scheduled',
                    is_bot_match=False,stage='playoff',scheduled_at=round_start))
        if not round_finished:
            await s.commit()
            for uid,message in notifications:
                if uid: await send(bot,uid,message)
            return
        if len(winners)==1:
            champion_id=winners[0]; cup.champion_id=champion_id; cup.status='completed'; cup.finished_at=now()
            champ=await s.get(User,champion_id)
            champion_cards=[]
            runner_cards={}
            if champ:
                champion_cards=await _grant_khl_cup_prize(s,champ,cup.id,15000,100,{'Легендарный':3})
            entries=(await s.scalars(select(KhlCupEntry).where(KhlCupEntry.cup_id==cup.id))).all()
            for entry in entries:
                if entry.user_id==champion_id:
                    entry.playoff_place=1
                elif entry.user_id in losers:
                    entry.playoff_place=2
                    user=await s.get(User,entry.user_id)
                    if user:
                        runner_cards[user.id]=await _grant_khl_cup_prize(s,user,cup.id,10000,70,{'Легендарный':2})
            champion_name=html.escape((champ.first_name or champ.team_name) if champ else str(champion_id))
            for entry in entries:
                if entry.user_id==champion_id:
                    message=f'🏆 <b>ВЫ ЧЕМПИОН КУБКА КХЛ!</b>\n🥇 Награда: 15 000 🪙, 100 💎 и 3 легендарных пака.\n🎴 Автоматически открыты: '+(', '.join(champion_cards) if champion_cards else 'карточки не выпали — сообщите администратору.')
                elif entry.user_id in losers:
                    message=f'🥈 <b>ВЫ ЗАНЯЛИ 2-Е МЕСТО!</b>\n🎁 Награда: 10 000 🪙, 70 💎 и 2 легендарных пака.\n🎴 Автоматически открыты: '+(', '.join(runner_cards.get(entry.user_id,[])) if runner_cards.get(entry.user_id) else 'проверьте коллекцию — пак не удалось открыть.')
                else:
                    message=f'🏁 Кубок КХЛ завершён! Чемпион недели: {champion_name}. Спасибо за участие!'
                notifications.append((entry.user_id,message))
        elif winners:
            qf_round=101 if cup.playoff_size==16 else 100
            semi_round=qf_round+1
            for uid in losers:
                entry=await s.scalar(select(KhlCupEntry).where(KhlCupEntry.cup_id==cup.id,KhlCupEntry.user_id==uid))
                if cup.playoff_size==16 and cup_match.round_no==100:
                    reward,place=2000,9
                elif cup_match.round_no==qf_round:
                    reward,place=4000,5
                elif cup_match.round_no==semi_round:
                    reward,place=6000,3
                else:
                    reward,place=0,0
                if entry and reward:
                    entry.playoff_place=place
                    user=await s.get(User,uid)
                    if user:
                        if place==3: gems,packs=50,{'Хроматический':1}
                        elif place==5: gems,packs=30,{'Элитный':1}
                        else: gems,packs=15,{'Премиум':1}
                        cards=await _grant_khl_cup_prize(s,user,cup.id,reward,gems,packs)
                        place_label='3–4' if place==3 else ('5–8' if place==5 else '9–16')
                        notifications.append((uid,f'🏆 Кубок КХЛ: вы заняли {place_label}-е место!\n🎁 Награда: {reward:,} 🪙, {gems} 💎 и '+('1 хроматический пак' if place==3 else '1 элитный пак' if place==5 else '1 премиум-пак')+'\n🎴 Автоматически открыты: '+(', '.join(cards) if cards else 'карточки не выпали — сообщите администратору.')))
            next_round_no=int(cup.round_no or 100)+1
            round_hours=(10,12,15,20)
            first_round_no=101 if cup.playoff_size==16 else 100
            round_index=max(0,min(3,next_round_no-first_round_no))
            sunday=current.astimezone(MOSCOW).replace(hour=round_hours[round_index],minute=0,second=0,microsecond=0)
            days_until_sunday=(6-sunday.weekday())%7
            if days_until_sunday==0 and sunday<=current.astimezone(MOSCOW):
                days_until_sunday=7
            next_round_start=sunday+timedelta(days=days_until_sunday)
            # If a round finishes after its planned Sunday kickoff, start the next
            # round now instead of postponing the whole bracket for seven days.
            if current.weekday()==6 and days_until_sunday==7:
                next_round_start=current-timedelta(seconds=1)
            notifications.extend(await _create_khl_cup_round(s,cup,winners,bot,stage='playoff',scheduled_at=next_round_start))
        await s.commit()
    for uid,message in notifications:
        if uid: await send(bot,uid,message,parse_mode='HTML' if '<b>' in message else None)



async def process_club_battle(bot):
    """Finalize the seven-day Club Battle exactly once and pay automatic prizes."""
    notifications=[]
    async with Session() as s:
        setting=await s.get(AppSetting,'club_battle_current')
        if not setting or not setting.setting_value: return
        try: battle=json.loads(setting.setting_value)
        except Exception: return
        if battle.get('status')!='active' or battle.get('rewards_paid'): return
        try: end=datetime.fromisoformat(battle['ends_at'])
        except (KeyError,TypeError,ValueError): return
        if now().astimezone(MOSCOW)<end.astimezone(MOSCOW): return
        ranked=sorted(battle.get('clubs',{}).items(),key=lambda item:(-int(item[1].get('points',0)),item[0]))
        prizes={1:(20000,100,'Легендарный'),2:(15000,75,'Элитный'),3:(10000,50,'Хроматический'),4:(6000,30,'Премиум'),5:(6000,30,'Премиум')}
        top_players=sorted(((int(uid),p) for uid,p in battle.get('participants',{}).items() if p.get('club')),
            key=lambda item:(-int(item[1].get('points',0)),-int(item[1].get('wins',0)),-int(item[1].get('goals',0)),item[0]))
        personal={uid:amount for (uid,_),amount in zip(top_players[:3],(10000,6000,4000))}
        for place,(club_name,club) in enumerate(ranked,1):
            coins,gems,pack=prizes.get(place,(1500,15,'Редкий'))
            for uid in club.get('members',[]):
                user=await s.get(User,int(uid),with_for_update=True)
                if not user: continue
                bonus=personal.get(int(uid),0)
                user.coins=int(user.coins or 0)+coins+bonus
                user.gems=int(user.gems or 0)+gems
                s.add(EconomyLedger(user_id=user.id,currency='coins',amount=coins,reason='club_battle_prize',reference_id=0))
                s.add(EconomyLedger(user_id=user.id,currency='gems',amount=gems,reason='club_battle_prize',reference_id=0))
                if bonus: s.add(EconomyLedger(user_id=user.id,currency='coins',amount=bonus,reason='club_battle_mvp',reference_id=0))
                opened=await award_pack_card(s,user.id,pack)
                note=f'🏁 <b>БИТВА КЛУБОВ ЗАВЕРШЕНА!</b>\nВаш клуб: <b>{club_name}</b> · место: <b>{place}</b>\n🎁 Награда: {coins:,} 🪙 + {gems} 💎 + {pack} пак'
                if opened: note+=f'\n🃏 Карточка из пака: {opened.player_name} · {opened.ovr} OVR'
                if bonus: note+=f'\n⭐ Личный бонус: +{bonus:,} 🪙'
                notifications.append((user.id,note))
        battle['status']='completed'; battle['ended_at']=now().astimezone(MOSCOW).isoformat()
        battle['rewards_paid']=True; battle['participation_rewards_paid']=True
        history_key='club_battle_history:'+str(battle.get('week_key',''))
        history=await s.get(AppSetting,history_key)
        payload=json.dumps(battle,ensure_ascii=False)
        if history: history.setting_value=payload
        else: s.add(AppSetting(setting_key=history_key,setting_value=payload))
        setting.setting_value=payload
        await s.commit()
    for uid,message in notifications:
        await send(bot,uid,message,parse_mode='HTML')


async def process_advent_reminders(bot):
    """Remind each player at 20:00 Moscow if today's Advent gift is still unclaimed."""
    current=now().astimezone(MOSCOW)
    if current.month!=12 or current.day>31 or current.hour<20:
        return
    year_key=str(current.year)
    day=current.day
    async with Session() as s:
        user_ids=(await s.scalars(select(User.id).where(User.is_banned.is_(False)))).all()
        sent=0
        for uid in user_ids:
            progress=await s.get(EventProgress,(uid,year_key))
            if progress and day in (progress.opened_days or []):
                continue
            marker_key=f'advent_unclaimed_reminder:{year_key}:{day}:{uid}'
            if await s.get(AppSetting,marker_key):
                continue
            message=(
                '🎄 <b>Не забудьте про Адвент-календарь!</b>\n'
                f'Подарок за сегодня, {day} декабря, ещё не забран. '
                'Зайдите в календарь и выполните задание дня, чтобы получить награду. 🎁'
            )
            if await send(bot,uid,message,parse_mode='HTML'):
                s.add(AppSetting(setting_key=marker_key,setting_value='sent'))
                sent+=1
        await s.commit()
        if sent:
            logger.info('Advent reminders sent: date=%s recipients=%s',current.date().isoformat(),sent)


async def run_worker():
    logger.info('Worker starting; tick=%ss bot_token_configured=%s redis_configured=%s', TICK, bool(BOT_TOKEN), bool(REDIS_URL))
    await init_db()
    logger.info('Database initialized')
    bot=Bot(BOT_TOKEN) if BOT_TOKEN else None
    if bot is None:
        raise RuntimeError('BOT_TOKEN is missing; worker cannot send match updates')
    redis_client=None
    try:
        from redis.asyncio import Redis
        if REDIS_URL:
            redis_client=Redis.from_url(REDIS_URL,decode_responses=True)
            await redis_client.ping()
            logger.info('Redis connected; distributed match locks enabled')
        else:
            logger.warning('REDIS_URL is empty; running without distributed match locks')
    except Exception:
        logger.exception('Redis unavailable; continuing without distributed match locks')
        redis_client=None
    cycle=0
    active_tasks={}
    try:
        while True:
            cycle+=1
            try:
                async with Session() as s:
                    await ensure_season(s); await ensure_daily_tournament(s)
                    await expire_challenges(s,bot)
                    await expire_match_searches(s,bot)
                    expired_trades=await expire_trade_offers(s)
                    repaired_trade_locks=await repair_stale_trade_card_locks(s)
                    if repaired_trade_locks:
                        logger.warning('Repaired %s stale trade card locks',repaired_trade_locks)
                    for oid,sender_id,receiver_id,old_status,sender_mid,receiver_mid in expired_trades:
                        reason='Приглашение не принято за 10 минут.' if old_status=='pending' else 'Время на согласование обмена (15 минут) истекло.'
                        for chat_id,message_id in ((sender_id,sender_mid),(receiver_id,receiver_mid)):
                            if message_id:
                                try: await bot.edit_message_text(f'⌛ Обмен #{oid} завершён. {reason} Карточки разблокированы.',chat_id=chat_id,message_id=message_id)
                                except Exception: pass
                    await close_old_tournaments(s,bot)
                    await close_old_clan_tournaments(s,bot)
                    expired=(await s.scalars(select(Auction).where(Auction.status=='active',Auction.ends_at<=now()))).all()
                    for a in expired:
                        oc=await s.get(OwnedCard,a.owned_card_id); card=await s.get(Card,oc.card_id) if oc else None
                        settled=await settle_auction(s,a)
                        if not settled: continue
                        owner_id=a.owner_id; winner_id=a.winner_id; bid=a.highest_bid; minimum=a.min_price
                        oc_after=await s.get(OwnedCard,a.owned_card_id)
                        sold=bool(winner_id and bid>=minimum and oc_after and oc_after.user_id==winner_id and not oc_after.locked)
                        owner_after=await s.scalar(select(User).where(User.id==owner_id).execution_options(populate_existing=True))
                        winner_after=await s.scalar(select(User).where(User.id==winner_id).execution_options(populate_existing=True)) if winner_id else None
                        owner_balance=owner_after.coins if owner_after else 0
                        winner_balance=winner_after.coins if winner_after else 0
                        card_name=card.player_name if card else 'карточка'
                        if sold:
                            payout=bid*90//100
                            fee=bid-payout
                            await send(bot,owner_id,f'🏁 Аукцион #{a.id} завершён!\nКарточка: {card_name}\nПродана за: {bid} 🪙\nКомиссия: {fee} 🪙 (10%)\nНачислено вам: +{payout} 🪙\n💰 Ваш баланс: {owner_balance} 🪙')
                            await send(bot,winner_id,f'🏆 Вы выиграли аукцион #{a.id}!\nКарточка {card_name} · ставка {bid} 🪙\nКарточка передана в вашу коллекцию.\n💰 Остаток баланса: {winner_balance} 🪙')
                        else:
                            reason='Минимальная цена не достигнута' if winner_id and bid<minimum else 'Покупатель не найден или лот недоступен'
                            await send(bot,owner_id,f'🏁 Аукцион #{a.id} завершён без продажи.\nКарточка: {card_name}\nПричина: {reason if winner_id else "Не поступило ни одной ставки"}\nКарточка возвращена в вашу коллекцию.\n💰 Ваш баланс: {owner_balance} 🪙')
                            if winner_id: await send(bot,winner_id,f'🏁 Аукцион #{a.id} завершён без продажи.\nПричина: {reason}.\nСтавка {bid} 🪙 возвращена.\n💰 Ваш баланс: {winner_balance} 🪙')
                # Pair waiting players before optional event/tournament maintenance,
                # so match-found notifications are not delayed by slower background jobs.
                await matchmaking(bot)
                await process_allstar(bot)
                await process_khl_cup_schedule(bot)
                await process_club_battle(bot)
                await process_ban_loot_giveaway(bot)
                await process_contests(bot)
                await process_advent_reminders(bot)
                async with Session() as s:
                    # Recover matches abandoned in "preparing" after a worker crash.
                    # Events are committed before lineup delivery; if present, resume
                    # the clock. If absent, safely put the match back in the queue.
                    stale_cutoff=now().astimezone(timezone.utc)-timedelta(minutes=5)
                    stale_preparing=(await s.scalars(
                        select(Match).where(
                            Match.status=='preparing',
                            Match.updated_at < stale_cutoff
                        ).with_for_update()
                    )).all()
                    for stale in stale_preparing:
                        stale.status='running' if stale.events else 'queued'
                        stale.updated_at=now()
                        logger.warning(
                            'Recovered stale match #%s from preparing to %s (events=%s)',
                            stale.id,stale.status,bool(stale.events)
                        )
                    if stale_preparing:
                        await s.commit()
                    local_now=now().astimezone(MOSCOW)
                    cup_games_allowed=(local_now.weekday()<6 or (local_now.weekday()==6 and (local_now.hour,local_now.minute)>=(10,0)))
                    queued_query=select(Match.id).where(Match.status=='queued')
                    if not cup_games_allowed:
                        queued_query=queued_query.where(Match.mode.notin_(['cup','cup_bot']))
                    queued=(await s.scalars(queued_query.limit(20))).all()
                    running=(await s.scalars(select(Match.id).where(Match.status=='running').limit(20))).all()
                    pending_results=(await s.scalars(select(Match.id).where(Match.status=='completed',Match.result_sent.is_(False)).limit(20))).all()
                    searching_count=await s.scalar(select(func.count(Match.id)).where(Match.status=='searching'))
                ids=list(dict.fromkeys(queued+running+pending_results))
                # Run matches concurrently without blocking the matchmaking poll.
                # This keeps accepting/pairing new players while other matches play.
                for mid in ids:
                    task=active_tasks.get(mid)
                    if task is None or task.done():
                        active_tasks[mid]=asyncio.create_task(
                            guarded_process_match(mid,bot,redis_client),
                            name=f"match-{mid}"
                        )
                for mid,task in list(active_tasks.items()):
                    if task.done():
                        try:
                            task.result()
                        except asyncio.CancelledError:
                            pass
                        except Exception:
                            logger.exception('Match task #%s failed',mid)
                        active_tasks.pop(mid,None)
                if ids:
                    logger.info('Cycle %s: queued=%s running=%s searching=%s active_tasks=%s',cycle,queued,running,searching_count,len(active_tasks))
                elif cycle==1 or cycle%30==0:
                    logger.info('Worker alive; searching=%s queued=0 running=0 active_tasks=%s',searching_count,len(active_tasks))
                await asyncio.sleep(2)
            except asyncio.CancelledError:
                logger.info('Worker shutdown requested')
                raise
            except Exception:
                logger.exception('Worker cycle %s failed; retrying in 5 seconds',cycle)
                await asyncio.sleep(5)
    finally:
        for task in active_tasks.values():
            task.cancel()
        if active_tasks:
            await asyncio.gather(*active_tasks.values(),return_exceptions=True)
        await bot.session.close()

if __name__=='__main__':
    if not BOT_TOKEN: raise RuntimeError('Set BOT_TOKEN in .env before starting the worker')
    asyncio.run(run_worker())