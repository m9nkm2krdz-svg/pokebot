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
            v = 10 + 2 * s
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
