from io import BytesIO
from PIL import Image, ImageDraw, ImageFont, ImageOps

def _font(size, bold=False):
    candidates = [
        '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf' if bold else '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
        '/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf' if bold else '/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf',
    ]
    for path in candidates:
        try: return ImageFont.truetype(path, size)
        except OSError: pass
    return ImageFont.load_default()

def _fit(draw, text, width, size, bold=False):
    while size > 16:
        f=_font(size,bold)
        if draw.textbbox((0,0),text,font=f)[2] <= width: return f
        size-=2
    return _font(size,bold)

def _cover(draw, box, fill=(5,18,38,235), radius=18):
    draw.rounded_rectangle(box,radius=radius,fill=fill)

def render_profile_card(template_bytes, avatar_bytes, name, league, stats, achievements, frame_name):
    base=Image.open(BytesIO(template_bytes)).convert('RGBA')
    w,h=base.size
    sx,sy=w/1536,h/1404
    def p(v): return int(v*sx)
    def q(v): return int(v*sy)
    draw=ImageDraw.Draw(base,'RGBA')
    # Replace demo name and subtitle, retaining the original icy composition.
    _cover(draw,(p(455),q(155),p(1435),q(365)),radius=p(16))
    draw.text((p(475),q(190)),str(name)[:24],font=_fit(draw,str(name)[:24],p(790),p(66),True),fill=(245,249,255,255))
    draw.text((p(478),q(285)),str(league)[:38],font=_fit(draw,str(league)[:38],p(820),p(34)),fill=(174,205,239,255))
    # Insert the player's portrait inside the shield area.
    if avatar_bytes:
        try:
            avatar=Image.open(BytesIO(avatar_bytes)).convert('RGB')
            avatar=ImageOps.fit(avatar,(p(300),q(300)),method=Image.Resampling.LANCZOS,centering=(0.5,0.35))
            mask=Image.new('L',avatar.size,0)
            md=ImageDraw.Draw(mask)
            md.ellipse((p(4),q(4),p(296),q(296)),fill=255)
            base.paste(avatar,(p(118),q(165)),mask)
            draw=ImageDraw.Draw(base,'RGBA')
        except Exception: pass
    # Actual player stats replace demo numbers.
    labels=['Матчей','Побед','Голов','Карточек']
    values=[stats.get('games',0),stats.get('wins',0),stats.get('goals',0),stats.get('cards',0)] if stats is not None else []
    centers=[550,810,1070,1340]
    for x,label,value in zip(centers,labels,values):
        _cover(draw,(p(x-88),q(395),p(x+88),q(560)),radius=p(10))
        value_text=f'{int(value):,}'.replace(',',' ')
        draw.text((p(x),q(447)),value_text,font=_fit(draw,value_text,p(160),p(38),True),fill=(248,250,255,255),anchor='mm')
        draw.text((p(x),q(505)),label,font=_font(p(25)),fill=(184,211,243,255),anchor='mm')
    # Achievement strip: show up to five actual earned achievements.
    _cover(draw,(p(55),q(640),p(1480),q(1035)),radius=p(28))
    draw.text((p(100),q(665)),'★  Достижения',font=_font(p(38),True),fill=(245,249,255,255))
    items=(achievements or [])[:5]
    if not items:
        items=['Пока нет полученных достижений']
    gap=p(18); left=p(95); top=q(755); card_w=p(255); card_h=q(235)
    for i,item in enumerate(items):
        x=left+i*(card_w+gap)
        draw.rounded_rectangle((x,top,x+card_w,top+card_h),radius=p(20),fill=(10,29,55,245),outline=(67,111,169,220),width=max(2,p(2)))
        title=str(item)[:42]
        draw.text((x+p(18),top+q(78)),title,font=_fit(draw,title,card_w-p(36),p(23),True),fill=(232,241,255,255))
        draw.text((x+p(18),top+q(142)),'Выполнено',font=_font(p(20)),fill=(133,190,244,255))
    # Active frame details in lower panel.
    _cover(draw,(p(55),q(1080),p(1480),q(1355)),radius=p(24))
    draw.text((p(365),q(1130)),'Рамка профиля',font=_font(p(27)),fill=(166,202,240,255))
    draw.text((p(365),q(1180)),str(frame_name)[:34],font=_fit(draw,str(frame_name)[:34],p(850),p(38),True),fill=(248,250,255,255))
    draw.text((p(365),q(1240)),'Оформление игрока Kosh KHL Cards',font=_font(p(23)),fill=(166,202,240,255))
    out=BytesIO()
    base.convert('RGB').save(out,format='JPEG',quality=91,optimize=True)
    return out.getvalue()
