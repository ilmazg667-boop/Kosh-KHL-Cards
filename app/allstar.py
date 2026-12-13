import json, logging, random
from datetime import timezone, datetime, timedelta
from sqlalchemy import select
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from .db import Session
from .models import AppSetting, User, OwnedCard, Card
from .services import now
from .game import simulate
logger=logging.getLogger('kosh.allstar')
DIVISIONS=['Дивизион Кошелева','Дивизион Семёнова','Дивизион Сафонова','Дивизион Зарипова']

def _dt(value):
    try:
        result=datetime.fromisoformat(value)
        return result if result.tzinfo else result.replace(tzinfo=timezone.utc)
    except Exception: return None

def _deadline_label(value):
    dt=_dt(value)
    if not dt: return 'не задано'
    from zoneinfo import ZoneInfo
    return dt.astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M МСК')

async def _archive_event(s, d):
    if d.get('status') not in ('completed','admin_selection_expired'):
        return
    row=await s.get(AppSetting,'allstar_history')
    if row:
        try: history=json.loads(row.setting_value or '[]')
        except Exception: history=[]
    else:
        history=[]
        row=AppSetting(setting_key='allstar_history',setting_value='[]')
        s.add(row)
    key=d.get('opened_at') or d.get('month') or str(len(history)+1)
    if any(item.get('event_key')==key for item in history):
        return
    snapshot=json.loads(json.dumps(d,ensure_ascii=False))
    snapshot['event_key']=key
    history.append(snapshot)
    history.sort(key=lambda item:item.get('opened_at',''))
    row.setting_value=json.dumps(history[-50:],ensure_ascii=False)

async def _broadcast(bot,message):
    async with Session() as s:
        users=(await s.scalars(select(User.id).where(User.is_banned.is_(False)))).all()
    for uid in users:
        try: await bot.send_message(uid,message,parse_mode='HTML',reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='⭐ Открыть Матч всех звёзд',callback_data='allstar:home')]]))
        except Exception: pass

async def _admins(bot,message):
    from .config import ADMIN_IDS
    for uid in ADMIN_IDS:
        try: await bot.send_message(int(uid),message,parse_mode='HTML')
        except Exception: pass

async def _playoff_game(s, teams, home_name, away_name):
    from sqlalchemy import select
    async def roster(name):
        ids=teams.get(name,[])
        result=[]
        for oid in ids:
            oc=await s.get(OwnedCard,int(oid)); card=await s.get(Card,oc.card_id) if oc else None
            if card: result.append(card)
        return result
    home=await roster(home_name); away=await roster(away_name)
    if len(home)!=6 or len(away)!=6:
        raise ValueError(f'В дивизионах {home_name} или {away_name} нет полного состава из 6 карточек.')
    hnames=[f'{x.player_name} · {x.ovr} OVR' for x in home if x.position!='G']
    anames=[f'{x.player_name} · {x.ovr} OVR' for x in away if x.position!='G']
    hg=next((x.ovr for x in home if x.position=='G'),70); ag=next((x.ovr for x in away if x.position=='G'),70)
    hp=round(sum(x.ovr for x in home)/6); ap=round(sum(x.ovr for x in away)/6)
    hgn=next((f'{x.player_name} · {x.ovr} OVR' for x in home if x.position=='G'),'Вратарь')
    agn=next((f'{x.player_name} · {x.ovr} OVR' for x in away if x.position=='G'),'Вратарь')
    hs,as_,ot,so,events,hgoals,agoals=simulate(hp,ap,hg,ag,0,0,hnames,anames,hgn,agn,home_name,away_name)
    return {'home':home_name,'away':away_name,'home_score':hs,'away_score':as_,'overtime':ot,'shootout':so,
            'winner':home_name if hs>as_ else away_name,'loser':away_name if hs>as_ else home_name,
            'home_goals':hgoals,'away_goals':agoals}

async def process_allstar(bot):
    async with Session() as s:
        row=await s.get(AppSetting,'allstar_current')
        if not row or not row.setting_value: return
        try: d=json.loads(row.setting_value)
        except Exception: return
        status=d.get('status'); current=now().astimezone(timezone.utc)
        if status=='nomination':
            end=_dt(d.get('nomination_ends_at'))
            if not end or current<end.astimezone(timezone.utc): return
            d['status']='voting'; d['voting_started_at']=now().isoformat()
            d['voting_ends_at']=(now()+timedelta(hours=24)).isoformat()
            row.setting_value=json.dumps(d,ensure_ascii=False); await s.commit()
            async with Session() as ss:
                count=len({
                int(x)
                for rec in d.get('nominations',{}).values()
                for x in (rec.get('popular') if rec.get('popular') is not None else rec.get('cards',[]))
                if int(x) not in {int(v) for v in rec.get('statistical_cards',[])}
            })
            await _broadcast(bot,f'⭐ <b>ГОЛОСОВАНИЕ МАТЧА ВСЕХ ЗВЁЗД ОТКРЫТО!</b>\nКандидатов: <b>{count}</b>. У каждого игрока по 1 голосу на каждую из 6 позиций.\n⏰ Голосование завершится: <b>{_deadline_label(d.get("voting_ends_at"))}</b>.')
            return
        if status=='voting':
            end=_dt(d.get('voting_ends_at'))
            if not end or current<end.astimezone(timezone.utc): return
            totals={}
            candidate_positions={}
            for rec in d.get('nominations',{}).values():
                bypos=rec.get('by_position') or {}
                for pos,cid in bypos.items():
                    cid=int(cid); totals[cid]=0; candidate_positions[cid]=pos
                if not bypos:
                    for cid in rec.get('popular',rec.get('cards',[])):
                        oc=await s.get(OwnedCard,int(cid)); card=await s.get(Card,oc.card_id) if oc else None
                        if card: totals[int(cid)]=0; candidate_positions[int(cid)]=card.position
            for values in d.get('votes',{}).values():
                for cid in values:
                    cid=int(cid)
                    if cid in totals: totals[cid]+=1
            popular=[]
            for pos in ('LW','C','RW','LD','RD','G'):
                ranked=sorted((cid for cid,p in candidate_positions.items() if p==pos),key=lambda cid:(-totals.get(cid,0),cid))
                popular.extend(ranked[:2])
            d['popular_winners']=popular; d['status']='admin_selection'
            d['admin_deadline']=(now()+timedelta(hours=24)).isoformat()
            d['admin_selection_started_at']=now().isoformat(); d['statistical_picks']=[]
            lines=[]
            for cid in popular:
                oc=await s.get(OwnedCard,cid); card=await s.get(Card,oc.card_id) if oc else None
                owner=await s.get(User,oc.user_id) if oc else None
                if card:
                    uname='@'+owner.username.lstrip('@') if owner and owner.username else (f'ID {owner.id}' if owner else 'владелец не найден')
                    lines.append(f'• {card.player_name} · {card.position} ({uname}) — {totals.get(cid,0)} голосов')
            row.setting_value=json.dumps(d,ensure_ascii=False); await s.commit()
            await _broadcast(bot,'⭐ <b>ГОЛОСОВАНИЕ МАТЧА ВСЕХ ЗВЁЗД ЗАКРЫТО!</b>\n\n<b>12 ПОБЕДИТЕЛЕЙ НАРОДНОГО ГОЛОСОВАНИЯ (по 2 на позицию)</b>\n'+('\n'.join(lines) if lines else 'Голосов не поступило.')+'\n\nТеперь администратору даётся 24 часа на выбор ещё 12 игроков по статистике и распределение 24 хоккеистов по дивизионам.')
            await _admins(bot,'⭐ <b>ОТКРЫТ ЭТАП СОСТАВОВ МАТЧА ВСЕХ ЗВЁЗД</b>\nУ вас 24 часа, чтобы добрать 12 игроков по статистике, затем распределить 24 хоккеистов по четырём дивизионам (по 6). Откройте админ-панель → Соревнования → Матч всех звёзд.')
            return
        if status=='admin_selection':
            end=_dt(d.get('admin_deadline'))
            if end and current>=end.astimezone(timezone.utc):
                d['status']='admin_selection_expired'; d['admin_closed_at']=now().isoformat()
                row.setting_value=json.dumps(d,ensure_ascii=False); await _archive_event(s,d); await s.commit()
                await _admins(bot,'⌛ <b>ВРЕМЯ СОЗДАНИЯ СОСТАВОВ МАТЧА ВСЕХ ЗВЁЗД ИСТЕКЛО.</b> Этап закрыт. Плей-офф не запущен, поскольку составы не были утверждены вовремя.')
                await _broadcast(bot,'⭐ Этап формирования составов Матча всех звёзд завершён по истечении 24 часов. В этот раз плей-офф не состоится.')
            return
        if status=='playoffs':
            teams=d.get('teams',{}); stage=d.get('playoff_stage','semifinals')
            try:
                if stage=='semifinals':
                    pairs=d.get('semifinal_pairs') or [[DIVISIONS[0],DIVISIONS[1]],[DIVISIONS[2],DIVISIONS[3]]]
                    results=[]
                    for home,away in pairs: results.append(await _playoff_game(s,teams,home,away))
                    d['semifinals']=results; d['playoff_stage']='medal_matches'
                    row.setting_value=json.dumps(d,ensure_ascii=False); await s.commit()
                    msg='⭐ <b>МАТЧ ВСЕХ ЗВЁЗД · ПОЛУФИНАЛЫ</b>\n\n'+'\n\n'.join(f"🏒 {x['home']} — {x['away']}\n<b>{x['home_score']} : {x['away_score']}</b>"+(' (ОТ/Б)' if x['overtime'] or x['shootout'] else '')+f"\nВ финал: <b>{x['winner']}</b>" for x in results)
                    await _broadcast(bot,msg)
                    return
                if stage=='medal_matches':
                    semis=d.get('semifinals',[])
                    if len(semis)!=2: raise ValueError('Не найдены результаты двух полуфиналов.')
                    final=await _playoff_game(s,teams,semis[0]['winner'],semis[1]['winner'])
                    third=await _playoff_game(s,teams,semis[0]['loser'],semis[1]['loser'])
                    d['final']=final; d['third_place']=third; d['status']='completed'; d['playoff_stage']='completed'
                    d['placements']={final['winner']:1,final['loser']:2,third['winner']:3,third['loser']:4}
                    row.setting_value=json.dumps(d,ensure_ascii=False); await _archive_event(s,d); await s.commit()
                    msg=('⭐ <b>МАТЧ ВСЕХ ЗВЁЗД · ИТОГИ ПЛЕЙ-ОФФ</b>\n\n'
                         f"🥉 Матч за 3-е место: {third['home']} {third['home_score']} : {third['away_score']} {third['away']}\n"
                         f"🥇 Финал: {final['home']} {final['home_score']} : {final['away_score']} {final['away']}\n\n"
                         f"🥇 Чемпион: <b>{final['winner']}</b>\n🥈 2-е место: {final['loser']}\n🥉 3-е место: {third['winner']}\n4-е место: {third['loser']}")
                    await _broadcast(bot,msg)
            except Exception:
                logger.exception('All-Star playoff processing failed')
                await _admins(bot,'⚠️ Ошибка при проведении плей-офф Матча всех звёзд. Проверьте составы в админке.')
