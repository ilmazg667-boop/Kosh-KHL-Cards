import json, logging
from datetime import timezone
from sqlalchemy import select
from .db import Session
from .models import AppSetting, User, OwnedCard, Card
from .services import now
logger=logging.getLogger('kosh.allstar')
async def process_allstar(bot):
    async with Session() as s:
        row=await s.get(AppSetting,'allstar_current')
        if not row or not row.setting_value: return
        try: d=json.loads(row.setting_value)
        except Exception: return
        if d.get('status')!='voting': return
        try: end=__import__('datetime').datetime.fromisoformat(d.get('voting_ends_at',''))
        except Exception: return
        if end.tzinfo is None: end=end.replace(tzinfo=timezone.utc)
        if now().astimezone(timezone.utc)<end.astimezone(timezone.utc): return
        totals={}
        for vals in d.get('votes',{}).values():
            for cid in vals: totals[str(int(cid))]=totals.get(str(int(cid)),0)+1
        ranked=sorted(totals.items(),key=lambda x:(-x[1],int(x[0])))
        d['popular_winners']=[int(x[0]) for x in ranked[:12]]
        d['status']='voting_closed'; d['voting_closed_at']=now().isoformat()
        row.setting_value=json.dumps(d,ensure_ascii=False); await s.commit()
        lines=[]
        for cid in d['popular_winners']:
            oc=await s.get(OwnedCard,cid); card=await s.get(Card,oc.card_id) if oc else None
            owner=await s.get(User,oc.user_id) if oc else None
            if card:
                uname='@'+owner.username.lstrip('@') if owner and owner.username else (f'ID {owner.id}' if owner else 'владелец не найден')
                lines.append(f'• {card.player_name} ({uname}) — {totals[str(cid)]} голосов')
        users=(await s.scalars(select(User.id).where(User.is_banned.is_(False)))).all()
    msg='⭐ <b>ГОЛОСОВАНИЕ МАТЧА ВСЕХ ЗВЁЗД ЗАКРЫТО!</b>\n\n<b>12 ПОБЕДИТЕЛЕЙ НАРОДНОГО ГОЛОСОВАНИЯ</b>\n'+('\n'.join(lines) if lines else 'Голосов не поступило.')+'\n\nЕщё 12 участников будут выбраны организатором по статистике. После утверждения будет опубликован полный состав.'
    for uid in users:
        try: await bot.send_message(uid,msg,parse_mode='HTML')
        except Exception: pass
    logger.info('All-Star vote closed: %s voters, %s winners',len(d.get('votes',{})),len(lines))
