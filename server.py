import asyncio, hashlib, hmac, json, os, random, string, time
from pathlib import Path
from urllib.parse import parse_qsl
from aiohttp import web, WSMsgType
from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart, CommandObject
from aiogram.types import WebAppInfo, InlineKeyboardMarkup, InlineKeyboardButton

TOKEN = os.environ["BOT_TOKEN"]
BASE = os.environ["WEBAPP_URL"].split("?")[0].rstrip("/")
CARD_EVERY, CARDS_PER, LEVEL_EVERY, TURN_TIME, HAND_MAX, HP = 15, 2, 45, 30, 8, 100
BOT = {"name": ""}

# ---- рейтинг (на бесплатном Render файл стирается при перезапуске) ----
STATS_FILE = Path(os.getenv("STATS_FILE", Path(__file__).with_name("stats.json")))
try:
    STATS = json.loads(STATS_FILE.read_text())
except Exception:
    STATS = {}


def save():
    try:
        STATS_FILE.write_text(json.dumps(STATS))
    except Exception:
        pass


# сила карты считается в момент использования (растёт с уровнем игры)
VAL = {"fire": lambda s: 10 + 6 * s, "ice": lambda s: 6 + 4 * s, "bolt": lambda s: 6 + 5 * s,
       "vamp": lambda s: 6 + 4 * s, "poison": lambda s: 10, "shield": lambda s: 8 + 6 * s,
       "life": lambda s: 10 + 6 * s}
for _k in "power thorns silence steal guard freeze loupe dodge star swap".split():
    VAL[_k] = lambda s: 0


def check_init(init):
    d = dict(parse_qsl(init))
    h = d.pop("hash", "")
    s = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if hmac.new(key, s.encode(), hashlib.sha256).hexdigest() != h:
        return None
    return json.loads(d["user"])


class P:
    def __init__(s, ws, u):
        s.ws, s.g, s.i = ws, None, 0
        s.uid = str(u.get("id", random.randint(1, 10**9)))
        s.name = u.get("first_name", "Игрок")
        s.hp, s.sh, s.poison, s.burn, s.guard = HP, 0, 0, 0, 0
        s.pw = s.weak = s.stun = s.used = s.silent = s.thorns = s.dodge = False
        s.hand = []


class Game:
    def __init__(g, a, b):
        g.p = [a, b]
        g.t = random.randint(0, 1)
        g.t0 = time.time()
        g.next_card = g.t0 + CARD_EVERY
        g.deadline = g.t0 + TURN_TIME
        g.ev, g.over, g.win, g.rec = [], False, None, False

    @property
    def lvl(g):
        return 1 + int((time.time() - g.t0) // LEVEL_EVERY)

    def e(g, who, k, **kw):
        g.ev.append({"who": who, "k": k, **kw})

    def hit(g, i, d):
        p = g.p[i]
        ab = min(p.sh, d)
        p.sh -= ab
        p.hp -= d - ab
        if p.hp <= 0:
            p.hp, g.over, g.win = 0, True, 1 - i

    def dmg(g, src, v):
        """урон от src: ярость x2, уклонение, шипы"""
        t = 1 - src
        p, o = g.p[src], g.p[t]
        if p.pw:
            v, p.pw = v * 2, False
        if o.dodge:
            o.dodge = False
            g.e(t, "txt", tx="УКЛОНЕНИЕ!")
            return 0
        g.hit(t, v)
        if o.thorns and not g.over:
            g.e(t, "txt", tx="ШИПЫ")
            g.hit(src, v // 2)
            g.e(src, "dmg", v=v // 2, c="fire")
        return v

    def neg(g, src, dst, fn):
        """негативный эффект: Хранитель блокирует, Шипы отражают"""
        t = dst
        if g.p[t].guard > 0:
            g.e(t, "txt", tx="ЗАЩИТА")
            return
        if g.p[t].thorns:
            t = src
            g.e(dst, "txt", tx="ОТРАЖЕНО")
            if g.p[t].guard > 0:
                g.e(t, "txt", tx="ЗАЩИТА")
                return
        fn(g.p[t], g.p[1 - t])

    def use(g, i, k):
        p, o, s = g.p[i], g.p[1 - i], g.lvl
        v, t = VAL[k](s), 1 - i
        if k in ("fire", "ice", "bolt", "vamp", "poison"):
            d = g.dmg(i, v)
            g.e(i, k, v=d)
            if d and not g.over:
                if k == "fire":
                    g.neg(i, t, lambda x, y: setattr(x, "burn", d // 2))
                elif k == "ice":
                    g.neg(i, t, lambda x, y: setattr(x, "weak", True))
                elif k == "bolt":
                    g.neg(i, t, lambda x, y: setattr(x, "stun", True))
                elif k == "poison":
                    g.neg(i, t, lambda x, y: setattr(x, "poison", 3))
                elif k == "vamp":
                    p.hp = min(HP, p.hp + d)
                    g.e(i, "heal", v=d)
        elif k == "shield":
            p.sh += v
            g.e(i, k, v=v)
        elif k == "life":
            p.hp = min(HP, p.hp + v)
            g.e(i, k, v=v)
        elif k == "power":
            p.pw = True
            g.e(i, k)
        elif k == "thorns":
            p.thorns = True
            g.e(i, k)
        elif k == "dodge":
            p.dodge = True
            g.e(i, k)
        elif k == "guard":
            p.guard = 3
            g.e(i, k)
        elif k == "silence":
            g.e(i, k)
            g.neg(i, t, lambda x, y: setattr(x, "silent", True))
        elif k == "freeze":
            g.e(i, k)

            def fz(x, y):
                c = [c for c in x.hand if not c["f"]]
                if c:
                    random.choice(c)["f"] = True
            g.neg(i, t, fz)
        elif k == "steal":
            g.e(i, k)

            def st(x, y):
                if x.hand and len(y.hand) < HAND_MAX:
                    c = random.choice(x.hand)
                    x.hand.remove(c)
                    c["f"] = False
                    y.hand.append(c)
            g.neg(i, t, st)
        elif k == "loupe":
            if o.hand:
                g.e(i, "loupe", c=random.choice(o.hand)["k"])
        elif k == "swap":
            k2 = random.choice([x for x in VAL if x not in ("swap", "star")])
            g.e(i, "swap", c=k2)
            g.use(i, k2)
        elif k == "star":
            g.e(i, "star")
            cs = [c for c in p.hand if not c["f"]]
            for c in random.sample(cs, min(3, len(cs))):
                p.hand.remove(c)
                g.use(i, c["k"])
                if g.over:
                    break

    def end_turn(g):
        if g.over:
            return
        cur = g.p[g.t]
        cur.silent = False
        for c in cur.hand:
            c["f"] = False
        n = 1 - g.t
        if g.p[n].stun:
            g.p[n].stun = False
            g.e(n, "txt", tx="ПРОПУСК ХОДА")
            n = g.t
        g.t, q = n, g.p[n]
        q.used = q.thorns = q.dodge = False
        q.guard = max(0, q.guard - 1)
        if q.burn:
            b, q.burn = q.burn, 0
            g.hit(n, b)
            g.e(n, "dmg", v=b, c="fire")
        if q.poison and not g.over:
            q.poison -= 1
            g.hit(n, 5)
            g.e(n, "dmg", v=5, c="poison")
        g.deadline = time.time() + TURN_TIME

    def act(g, i, a, idx=None):
        if g.over or i != g.t:
            return
        p = g.p[i]
        if a == "attack":
            base = random.randint(8, 12)
            if p.weak:
                base, p.weak = base // 2, False
            g.e(i, "attack", v=g.dmg(i, base))
            g.end_turn()
        elif a == "heal":
            p.hp = min(HP, p.hp + 9)
            g.e(i, "heal", v=9)
            g.end_turn()
        elif (a == "card" and not p.used and not p.silent and isinstance(idx, int)
              and 0 <= idx < len(p.hand) and not p.hand[idx]["f"]):
            c = p.hand.pop(idx)
            p.used = True                    # одна карта за ход, ход не тратится
            g.use(i, c["k"])


def view(p):
    return {"name": p.name, "hp": p.hp, "sh": p.sh, "pw": p.pw, "weak": p.weak, "poison": p.poison,
            "burn": p.burn, "thorns": p.thorns, "guard": p.guard, "dodge": p.dodge, "silent": p.silent}


def record(g):
    g.rec = True
    for i, p in enumerate(g.p):
        r = STATS.setdefault(p.uid, {"name": p.name, "wins": 0, "games": 0})
        r["name"] = p.name
        r["games"] += 1
        r["wins"] += g.win == i
    save()


async def push(g):
    if g.over and not g.rec:
        record(g)
    now = time.time()
    for i, p in enumerate(g.p):
        o = g.p[1 - i]
        m = {"t": "state", "you": i, "turn": g.t, "lvl": g.lvl,
             "card_in": max(0, int(g.next_card - now)), "turn_left": max(0, int(g.deadline - now)),
             "me": {**view(p), "used": p.used,
                    "hand": [{"k": c["k"], "v": VAL[c["k"]](g.lvl), "f": c["f"]} for c in p.hand]},
             "foe": {**view(o), "n": len(o.hand)}, "ev": g.ev, "over": g.over, "win": g.win}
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
                for _ in range(CARDS_PER):
                    if len(p.hand) < HAND_MAX:
                        p.hand.append({"k": random.choice(list(VAL)), "f": False})
        if now >= g.deadline:
            g.act(g.t, "attack")
        await push(g)


def top(uid):
    L = sorted(STATS.items(), key=lambda kv: (-kv[1]["wins"], kv[1]["games"]))
    return {"t": "top", "rank": next((n + 1 for n, (k, _) in enumerate(L) if k == uid), None),
            "list": [{"name": v["name"], "wins": v["wins"], "games": v["games"]} for _, v in L[:10]]}


waiting, rooms = None, {}


async def start_game(a, b):
    g = Game(a, b)
    for i, p in enumerate(g.p):
        p.g, p.i = g, i
    await push(g)
    asyncio.create_task(loop(g))


async def ws_handler(req):
    global waiting
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(req)
    me, code = None, None

    async def send(m):
        await ws.send_str(json.dumps(m))
    try:
        async for m in ws:
            if m.type != WSMsgType.TEXT:
                continue
            d = json.loads(m.data)
            t = d.get("t")
            if t == "hello" and not me:
                u = check_init(d.get("init", "")) or ({"first_name": "Dev"} if os.getenv("DEV") else None)
                if not u:
                    await ws.close()
                    break
                me = P(ws, u)
                r = STATS.get(me.uid, {"wins": 0, "games": 0})
                await send({"t": "hello", "bot": BOT["name"], "wins": r["wins"], "games": r["games"]})
            elif not me:
                continue
            elif t == "top":
                await send(top(me.uid))
            elif t == "join" and not me.g:
                mode = d.get("mode")
                if mode == "random":
                    if waiting and waiting is not me and not waiting.ws.closed:
                        a, waiting = waiting, None
                        await start_game(a, me)
                    else:
                        waiting = me
                        await send({"t": "wait"})
                elif mode == "friend":
                    code = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
                    rooms[code] = me
                    await send({"t": "room", "code": code, "bot": BOT["name"]})
                elif mode == "room":
                    a = rooms.pop(d.get("room"), None)
                    if a and a is not me and not a.ws.closed:
                        await start_game(a, me)
                    else:
                        await send({"t": "err", "msg": "Приглашение устарело"})
            elif t in ("attack", "heal", "card") and me.g:
                me.g.act(me.i, t, d.get("i"))
                await push(me.g)
    finally:
        if me:
            if waiting is me:
                waiting = None
            if code:
                rooms.pop(code, None)
            if me.g and not me.g.over:
                me.g.over, me.g.win = True, 1 - me.i
                await push(me.g)
    return ws


bot, dp = Bot(TOKEN), Dispatcher()


@dp.message(CommandStart())
async def start(m, command: CommandObject):
    a = command.args or ""
    room = a[2:] if a.startswith("r_") else ""
    url = f"{BASE}/?v=3" + (f"&room={room}" if room else "")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⚔️ В бой!", web_app=WebAppInfo(url=url))]])
    await m.answer("Тебя вызвали на дуэль драконов! Жми кнопку 🐉" if room
                   else "Битва драконов! Нажми кнопку, чтобы начать 🐉", reply_markup=kb)


async def on_start(app):
    BOT["name"] = (await bot.get_me()).username
    app["poll"] = asyncio.create_task(dp.start_polling(bot))


async def index(_):
    return web.FileResponse(Path(__file__).with_name("index.html"))


app = web.Application()
app.add_routes([web.get("/", index), web.get("/ws", ws_handler)])
app.on_startup.append(on_start)

if __name__ == "__main__":
    web.run_app(app, port=int(os.getenv("PORT", 8080)))
