import asyncio, hashlib, hmac, json, os, random, time
from pathlib import Path
from urllib.parse import parse_qsl
from aiohttp import web, WSMsgType
from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import WebAppInfo, InlineKeyboardMarkup, InlineKeyboardButton

TOKEN = os.environ["BOT_TOKEN"]
URL = os.environ["WEBAPP_URL"]          # публичный https-адрес этого сервера
CARD_EVERY, LEVEL_EVERY, TURN_TIME, HAND_MAX, HP = 20, 45, 30, 6, 100

# Сила карты считается В МОМЕНТ ИСПОЛЬЗОВАНИЯ: накопленные карты растут вместе с уровнем игры
VAL = {
    "fire":   lambda s: 10 + 6 * s,   # урон
    "ice":    lambda s: 6 + 4 * s,    # урон + ослабляет следующую атаку врага
    "bolt":   lambda s: 6 + 5 * s,    # урон + оглушение (враг пропускает ход)
    "shield": lambda s: 8 + 6 * s,    # щит
    "life":   lambda s: 10 + 6 * s,   # лечение
    "power":  lambda s: 0,            # следующая атака x2
}


def check_init(init):
    d = dict(parse_qsl(init))
    h = d.pop("hash", "")
    s = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if hmac.new(key, s.encode(), hashlib.sha256).hexdigest() != h:
        return None
    return json.loads(d["user"])


class P:
    def __init__(s, ws, user):
        s.ws, s.name = ws, user.get("first_name", "Игрок")
        s.hp, s.sh, s.pw, s.weak, s.stun, s.used = HP, 0, False, False, False, False
        s.hand, s.g, s.i = [], None, 0


class Game:
    def __init__(g, a, b):
        g.p = [a, b]
        g.t = random.randint(0, 1)
        g.t0 = time.time()
        g.next_card = g.t0 + CARD_EVERY
        g.deadline = g.t0 + TURN_TIME
        g.ev, g.over, g.win = [], False, None

    @property
    def lvl(g):
        return 1 + int((time.time() - g.t0) // LEVEL_EVERY)

    def hit(g, i, d):
        p = g.p[i]
        ab = min(p.sh, d)
        p.sh -= ab
        p.hp -= d - ab
        if p.hp <= 0:
            p.hp, g.over, g.win = 0, True, 1 - i

    def end_turn(g):
        if g.over:
            return
        n = 1 - g.t
        if g.p[n].stun:                     # оглушён — ход остаётся у текущего
            g.p[n].stun = False
            g.ev.append({"who": n, "k": "stun"})
            n = g.t
        g.t = n
        g.p[n].used = False
        g.deadline = time.time() + TURN_TIME

    def act(g, i, a, idx=None):
        if g.over or i != g.t:
            return
        p, o, s = g.p[i], g.p[1 - i], g.lvl
        if a == "attack":
            d = random.randint(8, 12) * (2 if p.pw else 1) // (2 if p.weak else 1)
            p.pw = p.weak = False
            g.hit(1 - i, d)
            g.ev.append({"who": i, "k": "attack", "v": d})
            g.end_turn()
        elif a == "heal":
            v = 9
            p.hp = min(HP, p.hp + v)
            g.ev.append({"who": i, "k": "heal", "v": v})
            g.end_turn()
        elif a == "card" and not p.used and isinstance(idx, int) and 0 <= idx < len(p.hand):
            k = p.hand.pop(idx)
            p.used = True                    # одна карта за ход, ход не тратится
            v = VAL[k](s)
            if k in ("fire", "ice", "bolt"):
                g.hit(1 - i, v)
                if k == "ice":
                    o.weak = True
                if k == "bolt":
                    o.stun = True
            elif k == "shield":
                p.sh += v
            elif k == "life":
                p.hp = min(HP, p.hp + v)
            elif k == "power":
                p.pw = True
            g.ev.append({"who": i, "k": k, "v": v})
            if g.over:
                return


async def push(g):
    now = time.time()
    for i, p in enumerate(g.p):
        o = g.p[1 - i]
        m = {
            "t": "state", "you": i, "turn": g.t, "lvl": g.lvl,
            "card_in": max(0, int(g.next_card - now)),
            "turn_left": max(0, int(g.deadline - now)),
            "me": {"name": p.name, "hp": p.hp, "sh": p.sh, "pw": p.pw, "weak": p.weak,
                   "used": p.used, "hand": [{"k": k, "v": VAL[k](g.lvl)} for k in p.hand]},
            "foe": {"name": o.name, "hp": o.hp, "sh": o.sh, "pw": o.pw, "weak": o.weak, "n": len(o.hand)},
            "ev": g.ev, "over": g.over, "win": g.win,
        }
        try:
            await p.ws.send_str(json.dumps(m))
        except Exception:
            pass
    g.ev = []


async def loop(g):
    while not g.over:
        await asyncio.sleep(1)
        now = time.time()
        if now >= g.next_card:
            g.next_card += CARD_EVERY
            for p in g.p:
                if len(p.hand) < HAND_MAX:
                    p.hand.append(random.choice(list(VAL)))
        if now >= g.deadline:
            g.act(g.t, "attack")             # время вышло — автоатака
        await push(g)


waiting = None


async def ws_handler(req):
    global waiting
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(req)
    me = None
    try:
        async for m in ws:
            if m.type != WSMsgType.TEXT:
                continue
            d = json.loads(m.data)
            if d["t"] == "join" and not me:
                u = check_init(d.get("init", "")) or ({"first_name": "Dev"} if os.getenv("DEV") else None)
                if not u:
                    await ws.close()
                    break
                me = P(ws, u)
                if waiting and not waiting.ws.closed:
                    a, waiting = waiting, None
                    g = Game(a, me)
                    for i, p in enumerate(g.p):
                        p.g, p.i = g, i
                    await push(g)
                    asyncio.create_task(loop(g))
                else:
                    waiting = me
                    await ws.send_str(json.dumps({"t": "wait"}))
            elif me and me.g and d["t"] in ("attack", "heal", "card"):
                me.g.act(me.i, d["t"], d.get("i"))
                await push(me.g)
    finally:
        if me:
            if waiting is me:
                waiting = None
            if me.g and not me.g.over:
                me.g.over, me.g.win = True, 1 - me.i
                await push(me.g)
    return ws


bot, dp = Bot(TOKEN), Dispatcher()


@dp.message(CommandStart())
async def start(m):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⚔️ В бой!", web_app=WebAppInfo(url=URL))]])
    await m.answer("Дуэль монстров! Нажми кнопку — и тебе найдётся соперник.", reply_markup=kb)


async def on_start(app):
    app["poll"] = asyncio.create_task(dp.start_polling(bot))


async def index(_):
    return web.FileResponse(Path(__file__).with_name("index.html"))


app = web.Application()
app.add_routes([web.get("/", index), web.get("/ws", ws_handler)])
app.on_startup.append(on_start)

if __name__ == "__main__":
    web.run_app(app, port=int(os.getenv("PORT", 8080)))

<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,user-scalable=no">
<title>Дуэль монстров</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<link href="https://fonts.googleapis.com/css2?family=Press+Start+2P&display=swap" rel="stylesheet">
<style>
:root{--bg:#14162b;--panel:#1f2340;--line:#3a4175;--txt:#f1ecff;--gold:#ffc857;--red:#ff5d6c;--grn:#5df28a}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font:10px/1.5 'Press Start 2P',monospace;display:flex;flex-direction:column;align-items:center;min-height:100vh;padding:8px}
#top{width:100%;max-width:420px;display:flex;justify-content:space-between;color:var(--gold);padding:4px 2px}
canvas{width:100%;max-width:420px;aspect-ratio:360/300;background:#1b1f3d;border:3px solid var(--line);image-rendering:pixelated}
#msg{width:100%;max-width:420px;padding:8px 2px;min-height:34px}
#acts{display:flex;gap:8px;width:100%;max-width:420px}
.b{flex:1;font:inherit;font-size:11px;padding:14px 6px;border:3px solid var(--line);background:var(--panel);color:var(--txt);cursor:pointer}
.b:active:not(:disabled){transform:translateY(2px)}
.b:disabled{opacity:.35}
#atk{border-color:var(--red)}#hl{border-color:var(--grn)}
#hand{display:flex;gap:6px;width:100%;max-width:420px;overflow-x:auto;padding:10px 0}
.c{flex:0 0 74px;font:inherit;font-size:8px;padding:8px 4px;border:3px solid var(--c);background:var(--panel);color:var(--txt);text-align:center;cursor:pointer;line-height:1.6}
.c:disabled{opacity:.4}.c b{display:block;font-size:18px;margin-bottom:4px}
#ov{position:fixed;inset:0;background:#14162bee;display:flex;align-items:center;justify-content:center;text-align:center;font-size:14px;line-height:2;padding:20px;flex-direction:column;gap:16px}
#ov button{font:inherit;padding:12px 16px;background:var(--gold);border:0;color:#14162b}
</style></head><body>
<div id="top"><span id="lv">Ур. 1</span><span id="cd">Карта: 20с</span></div>
<canvas id="cv" width="360" height="300"></canvas>
<div id="msg"></div>
<div id="acts"><button class="b" id="atk">⚔ Атака</button><button class="b" id="hl">✚ Лечение</button></div>
<div id="hand"></div>
<div id="ov"><div id="ovt">Ищем соперника…</div></div>
<script>
const tg=window.Telegram.WebApp;tg.ready();tg.expand();
const $=id=>document.getElementById(id),cv=$('cv'),ctx=cv.getContext('2d');
const CARD={fire:['Огонь','🔥','#ff6a3d','урон'],ice:['Лёд','❄','#7fd8ff','урон + слабость'],bolt:['Молния','⚡','#ffe14d','урон + оглушение'],
  shield:['Щит','🛡','#6aa8ff','щит'],life:['Жизнь','🌿','#5df28a','лечение'],power:['Ярость','💢','#ff4d8d','атака ×2']};
const POS={me:{x:95,y:215},foe:{x:265,y:110}};
const COL={attack:'#fff',fire:'#ff6a3d',ice:'#7fd8ff',bolt:'#ffe14d'};
const SELF={heal:'#5df28a',life:'#5df28a',shield:'#6aa8ff',power:'#ff4d8d'};
let S=null,fx=[],pops=[],shake={me:0,foe:0},T=0;
const ws=new WebSocket((location.protocol=='https:'?'wss://':'ws://')+location.host+'/ws');
ws.onopen=()=>ws.send(JSON.stringify({t:'join',init:tg.initData}));
ws.onmessage=e=>{const m=JSON.parse(e.data);
  if(m.t=='wait')return;
  if(m.t=='state'){S=m;$('ov').style.display='none';m.ev.forEach(play);ui();if(m.over)end();}};
ws.onclose=()=>{if(!S||!S.over){$('ovt').textContent='Связь потеряна';$('ov').style.display='flex';}};
const send=(t,i)=>ws.send(JSON.stringify({t,i}));
$('atk').onclick=()=>send('attack');$('hl').onclick=()=>send('heal');

function play(ev){const w=ev.who==S.you?'me':'foe',o=w=='me'?'foe':'me';
  if(ev.k=='stun'){pops.push({...POS[w],txt:'ПРОПУСК',c:'#ffe14d',t:0});return;}
  if(SELF[ev.k]){fx.push({k:ev.k,from:w,to:w,t:0,d:.5,v:ev.v,c:SELF[ev.k],self:1});}
  else fx.push({k:ev.k,from:w,to:o,t:0,d:.45,v:ev.v,c:COL[ev.k]});}

function ui(){const my=S.turn==S.you;
  $('lv').textContent='Ур. '+S.lvl+' (карты сильнее)';$('cd').textContent='Карта: '+S.card_in+'с';
  $('atk').disabled=$('hl').disabled=!my||S.over;
  $('msg').textContent=S.over?'':(my?`Твой ход · ${S.turn_left}с`:`Ход соперника · ${S.turn_left}с`);
  const h=$('hand');h.innerHTML='';
  S.me.hand.forEach((c,i)=>{const d=CARD[c.k],b=document.createElement('button');b.className='c';b.style.setProperty('--c',d[2]);
    b.innerHTML=`<b>${d[1]}</b>${d[0]}<br>${c.v?c.v+' ':''}${d[3]}`;b.disabled=!my||S.me.used||S.over;b.onclick=()=>send('card',i);h.appendChild(b);});
  if(!S.me.hand.length)h.innerHTML='<span style="color:#7a82c0">Новая карта каждые 20с. Копи — они растут с уровнем!</span>';}

function end(){const w=S.win==S.you;setTimeout(()=>{$('ov').style.display='flex';
  $('ovt').innerHTML=(w?'ПОБЕДА!':'ПОРАЖЕНИЕ')+'<br><button onclick="location.reload()">Ещё бой</button>';},900);}

function mon(x,y,c,flip,hit,t){ctx.save();ctx.translate(x,y+Math.sin(t*3+(flip?1:0))*2);ctx.scale(flip?-1:1,1);
  if(hit>0)ctx.translate((Math.random()-.5)*8,0);
  ctx.fillStyle='#0004';ctx.beginPath();ctx.ellipse(0,30,34,9,0,0,7);ctx.fill();
  ctx.fillStyle=c;ctx.beginPath();ctx.ellipse(0,0,30,27,0,0,7);ctx.fill();
  [-1,1].forEach(s=>{ctx.beginPath();ctx.moveTo(s*10,-22);ctx.lineTo(s*26,-48);ctx.lineTo(s*28,-14);ctx.fill();});
  ctx.fillStyle='#ffffff55';ctx.beginPath();ctx.ellipse(0,9,18,14,0,0,7);ctx.fill();
  ctx.fillStyle='#fff';[-11,11].forEach(s=>{ctx.beginPath();ctx.arc(s,-6,7,0,7);ctx.fill();});
  ctx.fillStyle='#14162b';[-9,13].forEach(s=>{ctx.beginPath();ctx.arc(s,-5,3.5,0,7);ctx.fill();});
  if(hit>0){ctx.fillStyle='#ff5d6c66';ctx.beginPath();ctx.ellipse(0,0,30,27,0,0,7);ctx.fill();}
  ctx.restore();}

function plate(x,y,w,name,p,me){ctx.fillStyle='#1f2340';ctx.fillRect(x,y,w,me?46:38);ctx.strokeStyle='#3a4175';ctx.lineWidth=3;ctx.strokeRect(x,y,w,me?46:38);
  ctx.fillStyle='#f1ecff';ctx.font='8px "Press Start 2P",monospace';ctx.fillText(name.slice(0,12),x+8,y+15);
  ctx.fillStyle='#0a0c1c';ctx.fillRect(x+8,y+22,w-16,8);
  const f=Math.max(0,p.hp)/100;ctx.fillStyle=f>.5?'#5df28a':f>.25?'#ffc857':'#ff5d6c';ctx.fillRect(x+8,y+22,(w-16)*f,8);
  let s=`${p.hp}`;if(p.sh)s+=` 🛡${p.sh}`;if(p.pw)s+=' 💢';if(p.weak)s+=' ❄';
  if(me){ctx.fillStyle='#f1ecff';ctx.fillText(s,x+8,y+42);}}

let last=performance.now();
function frame(now){const dt=(now-last)/1000;last=now;T+=dt;
  ctx.clearRect(0,0,360,300);
  ctx.fillStyle='#1b1f3d';ctx.fillRect(0,0,360,300);
  ctx.fillStyle='#252b52';ctx.beginPath();ctx.ellipse(265,140,80,20,0,0,7);ctx.fill();ctx.beginPath();ctx.ellipse(95,245,95,24,0,0,7);ctx.fill();
  if(S){shake.me=Math.max(0,shake.me-dt);shake.foe=Math.max(0,shake.foe-dt);
    mon(POS.foe.x,POS.foe.y,'#ff7a6b',false,shake.foe,T);mon(POS.me.x,POS.me.y,'#4fd1c5',true,shake.me,T);
    plate(14,14,170,S.foe.name,S.foe,false);plate(176,236,170,S.me.name,S.me,true);
    ctx.fillStyle='#7a82c0';ctx.font='7px "Press Start 2P",monospace';ctx.fillText('карт: '+S.foe.n,22,62);}
  fx=fx.filter(f=>{f.t+=dt;const k=Math.min(1,f.t/f.d),a=POS[f.from],b=POS[f.to];
    if(f.self){ctx.strokeStyle=f.c;ctx.lineWidth=4;ctx.globalAlpha=1-k;ctx.beginPath();ctx.arc(b.x,b.y,20+k*45,0,7);ctx.stroke();ctx.globalAlpha=1;}
    else{const x=a.x+(b.x-a.x)*k,y=a.y+(b.y-a.y)*k-Math.sin(k*Math.PI)*25;
      ctx.fillStyle=f.c;ctx.shadowColor=f.c;ctx.shadowBlur=14;ctx.beginPath();ctx.arc(x,y,f.k=='attack'?6:10,0,7);ctx.fill();ctx.shadowBlur=0;}
    if(k>=1){if(!f.self)shake[f.to]=.35;if(f.v)pops.push({x:POS[f.to].x,y:POS[f.to].y-40,txt:(f.self?'+':'-')+f.v,c:f.c,t:0});return false;}
    return true;});
  pops=pops.filter(p=>{p.t+=dt;ctx.globalAlpha=Math.max(0,1-p.t);ctx.fillStyle=p.c;ctx.font='12px "Press Start 2P",monospace';
    ctx.fillText(p.txt,p.x-20,p.y-p.t*30);ctx.globalAlpha=1;return p.t<1;});
  requestAnimationFrame(frame);}
requestAnimationFrame(frame);
</script></body></html>
