from io import BytesIO
from PIL import Image, ImageDraw, ImageFont, ImageOps

FONT_REG='/usr/share/fonts/truetype/lato/Lato-Regular.ttf'
FONT_BOLD='/usr/share/fonts/truetype/lato/Lato-Bold.ttf'
FONT_HEAVY='/usr/share/fonts/truetype/lato/Lato-Heavy.ttf'

def _font(size, bold=False):
    for path in ([FONT_HEAVY,FONT_BOLD] if bold else [FONT_REG]):
        try: return ImageFont.truetype(path,max(12,int(size)))
        except OSError: pass
    fallback='/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf' if bold else '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'
    try: return ImageFont.truetype(fallback,max(12,int(size)))
    except OSError: return ImageFont.load_default()

def _fit(draw,text,width,size,bold=False):
    size=int(size)
    while size>14:
        f=_font(size,bold)
        if draw.textbbox((0,0),str(text),font=f)[2]<=width: return f
        size-=2
    return _font(14,bold)

def _panel(draw,box,fill=(5,18,38,238),radius=18,outline=None,width=2):
    draw.rounded_rectangle(box,radius=radius,fill=fill,outline=outline,width=width)

def render_profile_card(template_bytes,avatar_bytes,name,league,stats,achievements,frame_name,rating=0,games=0,wins=0):
    base=Image.open(BytesIO(template_bytes)).convert('RGBA')
    w,h=base.size
    sx,sy=w/1536,h/1404
    X=lambda v:int(v*sx)
    Y=lambda v:int(v*sy)
    draw=ImageDraw.Draw(base,'RGBA')
    # Elegant nameplate, preserving the uploaded icy/gold template.
    _panel(draw,(X(455),Y(155),X(1435),Y(365)),radius=X(18))
    draw.text((X(480),Y(188)),str(name)[:24],font=_fit(draw,str(name)[:24],X(900),X(68),True),fill=(255,250,235,255))
    draw.text((X(482),Y(286)),str(league)[:38],font=_fit(draw,str(league)[:38],X(850),X(36)),fill=(190,216,245,255))
    if avatar_bytes:
        try:
            avatar=Image.open(BytesIO(avatar_bytes)).convert('RGB')
            avatar=ImageOps.fit(avatar,(X(300),Y(300)),method=Image.Resampling.LANCZOS,centering=(.5,.35))
            mask=Image.new('L',avatar.size,0)
            ImageDraw.Draw(mask).ellipse((X(4),Y(4),X(296),Y(296)),fill=255)
            base.paste(avatar,(X(118),Y(165)),mask)
            draw=ImageDraw.Draw(base,'RGBA')
        except Exception: pass

    # Main statistics and readable player information.
    labels=['МАТЧИ','ПОБЕДЫ','ГОЛЫ','КАРТОЧКИ']
    values=[(stats or {}).get('games',games),(stats or {}).get('wins',wins),(stats or {}).get('goals',0),(stats or {}).get('cards',0)]
    centers=[550,810,1070,1340]
    for x,label,value in zip(centers,labels,values):
        _panel(draw,(X(x-88),Y(395),X(x+88),Y(560)),radius=X(12))
        value_text=f'{int(value):,}'.replace(',',' ')
        draw.text((X(x),Y(447)),value_text,font=_fit(draw,value_text,X(160),X(43),True),fill=(255,248,226,255),anchor='mm')
        draw.text((X(x),Y(510)),label,font=_font(X(23),True),fill=(190,215,242,255),anchor='mm')

    # Profile information strip.
    _panel(draw,(X(55),Y(580),X(1480),Y(705)),fill=(5,18,38,242),radius=X(20))
    draw.text((X(90),Y(600)),'ИНФОРМАЦИЯ ОБ ИГРОКЕ',font=_font(X(26),True),fill=(238,199,124,255))
    details=[f'Рейтинг: {int(rating)}',f'Лига: {league}',f'Рамка: {frame_name}']
    for j,item in enumerate(details):
        xx=X(95+j*440)
        draw.text((xx,Y(650)),item,font=_fit(draw,item,X(400),X(25),True),fill=(235,242,252,255))

    # Achievement gallery: earned badges in gold, locked badges in muted steel with progress.
    _panel(draw,(X(55),Y(730),X(1480),Y(1355)),fill=(4,16,34,244),radius=X(26))
    items=list(achievements or [])
    earned=sum(1 for item in items if item.get('unlocked'))
    draw.text((X(95),Y(752)),f'ДОСТИЖЕНИЯ  ·  {earned}/{len(items)} ОТКРЫТО',font=_font(X(35),True),fill=(255,222,157,255))
    if not items:
        draw.text((X(100),Y(830)),'Достижения пока недоступны',font=_font(X(28)),fill=(195,210,230,255))
    else:
        # Show all achievements in a compact 5-column gallery (up to 10 visible entries).
        visible=items[:10]
        cols=5
        gap=X(14)
        card_w=(X(1330)-gap*4)//cols
        card_h=Y(235)
        top=Y(825)
        for i,item in enumerate(visible):
            col=i%cols; row=i//cols
            x=X(95)+col*(card_w+gap); y=top+row*(card_h+Y(16))
            unlocked=bool(item.get('unlocked'))
            fill=(34,27,13,248) if unlocked else (17,31,50,248)
            edge=(218,174,86,255) if unlocked else (76,99,130,220)
            _panel(draw,(x,y,x+card_w,y+card_h),fill=fill,radius=X(15),outline=edge,width=max(2,X(2)))
            # Custom medal illustration rather than a bare emoji/text-only badge.
            cx=x+card_w//2; cy=y+Y(53); rr=X(29)
            draw.polygon([(cx-X(16),cy+rr),(cx-X(4),cy+Y(80)),(cx+X(3),cy+Y(80)),(cx+X(15),cy+rr)],fill=(166,112,43,255) if unlocked else (66,84,108,255))
            draw.ellipse((cx-rr,cy-rr,cx+rr,cy+rr),fill=(224,177,82,255) if unlocked else (86,105,130,255),outline=(255,226,159,255) if unlocked else (145,161,182,255),width=max(2,X(3)))
            draw.ellipse((cx-X(18),cy-X(18),cx+X(18),cy+X(18)),outline=(255,241,199,255) if unlocked else (186,198,212,255),width=max(2,X(2)))
            mark='★' if unlocked else '•'
            draw.text((cx,cy),mark,font=_font(X(29),True),fill=(255,250,230,255),anchor='mm')
            title=str(item.get('title','Достижение')).split(' ',1)[-1][:38]
            draw.multiline_text((x+X(10),y+Y(100)),title,font=_fit(draw,title,card_w-X(20),X(21),True),fill=(255,239,201,255) if unlocked else (193,207,225,255),spacing=Y(3),align='center')
            if unlocked:
                status='ОТКРЫТО'
                color=(237,196,112,255)
            else:
                current=int(item.get('current',0)); goal=max(1,int(item.get('goal',1)))
                status=f'{min(current,goal)}/{goal}'
                color=(151,178,207,255)
            draw.text((cx,y+Y(202)),status,font=_font(X(18),True),fill=color,anchor='mm')
    out=BytesIO()
    base.convert('RGB').save(out,format='JPEG',quality=93,optimize=True)
    return out.getvalue()
