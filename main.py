import os
import json
import time
import html
import logging
import secrets
import threading
import requests
from http.server import BaseHTTPRequestHandler, HTTPServer
from concurrent.futures import ThreadPoolExecutor

BOT_TOKEN = os.environ.get(
    "BOT_TOKEN",
    "9221146321:AAF6J6lPmit4YLMc9ZPmSypMr5VeCkolT2E",
)
OWNER_ID = int(os.environ.get("OWNER_ID", "9018808584"))
SUPPORT_USERNAME = os.environ.get("SUPPORT_USERNAME", "@alliankill")
API = f"https://api.telegram.org/bot{BOT_TOKEN}"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
BACKUP_DIR = os.path.join(DATA_DIR, "backups")
os.makedirs(BACKUP_DIR, exist_ok=True)
LOCK_FILE = os.path.join(DATA_DIR, "lock.pid")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("qveen")

session = requests.Session()
adapter = requests.adapters.HTTPAdapter(pool_connections=50, pool_maxsize=50, max_retries=0)
session.mount("https://", adapter)
session.mount("http://", adapter)

STATE = {}
CART = {}
RATE = {}
RATE_LOCK = threading.Lock()
RATE_WINDOW = 1.0
RATE_LIMIT = 12
POOL = ThreadPoolExecutor(max_workers=8)
LAST_BACKUP = 0
MAX_BACKUPS = 10


# -------------------------- storage --------------------------

def _path(name):
    return os.path.join(DATA_DIR, name)


def load_json(name, default):
    p = _path(name)
    if not os.path.exists(p):
        return default
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log.warning("load %s: %s", name, e)
        return default


def save_json(name, data):
    p = _path(name)
    tmp = p + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)
    except Exception as e:
        log.error("save %s: %s", name, e)


def backup_all():
    global LAST_BACKUP
    if time.time() - LAST_BACKUP < 300:
        return
    LAST_BACKUP = time.time()
    try:
        names = ["config.json", "products.json", "promos.json", "admins.json", "users.json", "orders.json"]
        payload = {n: load_json(n, {}) for n in names}
        stamp = time.strftime("%Y%m%d_%H%M%S")
        with open(os.path.join(BACKUP_DIR, f"backup_{stamp}.json"), "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        files = sorted(os.listdir(BACKUP_DIR))
        while len(files) > MAX_BACKUPS:
            os.remove(os.path.join(BACKUP_DIR, files[0]))
            files.pop(0)
    except Exception as e:
        log.warning("backup: %s", e)


CONFIG = load_json("config.json", {"owner_id": OWNER_ID, "support_username": SUPPORT_USERNAME})
if CONFIG.get("owner_id") != OWNER_ID:
    CONFIG["owner_id"] = OWNER_ID
    save_json("config.json", CONFIG)

PRODUCTS = load_json("products.json", {})
PROMOS = load_json("promos.json", {})
ADMINS = load_json("admins.json", [])
USERS = load_json("users.json", {})
ORDERS = load_json("orders.json", {})


def save_all():
    save_json("config.json", CONFIG)
    save_json("products.json", PRODUCTS)
    save_json("promos.json", PROMOS)
    save_json("admins.json", ADMINS)
    save_json("users.json", USERS)
    save_json("orders.json", ORDERS)
    backup_all()


def is_admin(uid):
    return uid == CONFIG.get("owner_id") or uid in ADMINS


def esc(s):
    return html.escape(str(s), quote=True)


def now():
    return int(time.time())


def register_user(u):
    if not u or not u.get("id"):
        return
    uid = str(u["id"])
    changed = False
    if uid not in USERS:
        USERS[uid] = {"id": u["id"], "username": u.get("username") or "",
                      "first_name": u.get("first_name") or "", "joined": now(), "purchases": []}
        changed = True
    else:
        if u.get("username") and USERS[uid].get("username") != u["username"]:
            USERS[uid]["username"] = u["username"]
            changed = True
    if changed:
        save_json("users.json", USERS)


def rate_ok(uid):
    with RATE_LOCK:
        t = time.time()
        arr = RATE.setdefault(uid, [])
        arr[:] = [x for x in arr if t - x < RATE_WINDOW]
        if len(arr) >= RATE_LIMIT:
            return False
        arr.append(t)
        if len(RATE) > 10000:
            for k in list(RATE.keys())[:1000]:
                RATE.pop(k, None)
        return True


# -------------------------- api --------------------------

def api(method, **params):
    url = f"{API}/{method}"
    for attempt in range(3):
        try:
            r = session.post(url, json=params, timeout=10)
            try:
                data = r.json()
            except ValueError:
                log.error("bad json %s: %s", method, r.text[:200])
                return {"ok": False, "description": "bad json"}
            if data.get("ok"):
                return data
            code = data.get("error_code")
            if code == 429:
                retry = data.get("parameters", {}).get("retry_after", 1)
                log.warning("429 %s wait %s", method, retry)
                time.sleep(retry)
                continue
            log.error("API %s: %s", method, data.get("description"))
            return data
        except requests.RequestException as e:
            log.warning("net %s: %s", method, e)
            time.sleep(0.5 + attempt)
    log.error("API %s: attempts exhausted", method)
    return {"ok": False}


def send(chat_id, text, kb=None, parse_mode="HTML", **extra):
    if not chat_id:
        return {"ok": False}
    params = {"chat_id": chat_id, "text": text, "parse_mode": parse_mode}
    if kb:
        params["reply_markup"] = kb
    params.update(extra)
    r = api("sendMessage", **params)
    if not r.get("ok"):
        log.error("send fail to %s: %s", chat_id, r.get("description"))
    return r


def edit(chat_id, message_id, text, kb=None, **extra):
    if not chat_id or not message_id:
        return {"ok": False}
    params = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML"}
    if kb:
        params["reply_markup"] = kb
    params.update(extra)
    return api("editMessageText", **params)


def answer_cb(cb_id, text="", alert=False):
    if not cb_id:
        return {"ok": False}
    return api("answerCallbackQuery", callback_query_id=cb_id, text=text, show_alert=alert)


# -------------------------- keyboards --------------------------

def kb(rows):
    return {"inline_keyboard": rows}


def main_menu(uid):
    support = (CONFIG.get("support_username") or "support").lstrip("@")
    rows = [
        [{"text": "🛒 Кряки DLL", "callback_data": "shop"}, {"text": "🧺 Корзина", "callback_data": "cart"}],
        [{"text": "📦 Мои покупки", "callback_data": "my"}, {"text": "👤 Профиль", "callback_data": "profile"}],
        [{"text": "💬 Поддержка", "url": f"https://t.me/{support}"}],
    ]
    if is_admin(uid):
        rows.append([{"text": "⚙️ Админ-панель", "callback_data": "admin"}])
    return kb(rows)


def shop_menu(page=0, per_page=6):
    items = list(PRODUCTS.items())
    total = len(items)
    start = page * per_page
    chunk = items[start:start + per_page]
    rows = []
    for pid, p in chunk:
        stock = p.get("stock", 0)
        label = f"{p['name']} — {p['price']}⭐"
        if stock >= 0:
            label += f" ({stock})"
        rows.append([{"text": label, "callback_data": f"prod:{pid}"}])
    nav = []
    if page > 0:
        nav.append({"text": "◀️", "callback_data": f"shop:{page-1}"})
    if start + per_page < total:
        nav.append({"text": "▶️", "callback_data": f"shop:{page+1}"})
    if nav:
        rows.append(nav)
    rows.append([{"text": "🔙 Назад", "callback_data": "back_main"}])
    return kb(rows), total


def product_menu(pid, in_cart=False):
    rows = [
        [{"text": "➖" if in_cart else "💳 Купить", "callback_data": f"buy:{pid}"}],
        [{"text": "🎟 Промокод", "callback_data": f"promo:{pid}"}],
    ]
    if in_cart:
        rows[0] = [{"text": "🧺 В корзине (убрать)", "callback_data": f"cart_rm:{pid}"}]
        rows.append([{"text": "💳 Купить сразу", "callback_data": f"buy:{pid}"}])
    rows.append([{"text": "🔙 Назад", "callback_data": "shop"}])
    return kb(rows)


def cart_menu(uid):
    items = CART.get(uid, {})
    rows = []
    total = 0
    for pid, qty in items.items():
        p = PRODUCTS.get(pid)
        if not p:
            continue
        total += p["price"] * qty
        rows.append([{"text": f"❌ {p['name']} x{qty} — {p['price']*qty}⭐", "callback_data": f"cart_rm:{pid}"}])
    if items:
        rows.append([{"text": f"💳 Оплатить {total} ⭐", "callback_data": "cart_pay"}])
    rows.append([{"text": "🔙 Назад", "callback_data": "back_main"}])
    return kb(rows)


def admin_menu():
    return kb([
        [{"text": "➕ Товар", "callback_data": "admin_add"}, {"text": "📦 Товары", "callback_data": "admin_list"}],
        [{"text": "🎟 Промокод", "callback_data": "admin_promo"}, {"text": "👥 Админ", "callback_data": "admin_setadmin"}],
        [{"text": "📣 Рассылка", "callback_data": "admin_broadcast"}, {"text": "📊 Отчёт", "callback_data": "admin_report"}],
        [{"text": "🔙 Назад", "callback_data": "back_main"}],
    ])


# -------------------------- texts --------------------------

def start_text():
    return ("🎯 <b>QveenHacks Shop</b>\n\n"
            "Добро пожаловать в магазин DDL/DLL от <b>QveenHacks</b>.\n"
            "Здесь ты можешь приобрести кряки DLL, байпассы и приватные сборки.\n\n"
            "• Мгновенная автовыдача\n• Промокоды и скидки\n• Корзина и мультипокупка\n• Поддержка 24/7\n\n"
            "Выбери раздел ниже.")


def product_text(pid):
    p = PRODUCTS.get(pid)
    if not p:
        return "Товар не найден."
    stock = p.get("stock", 0)
    stock_str = "∞" if stock < 0 else str(stock)
    return (f"📦 <b>{esc(p['name'])}</b>\n\n{esc(p.get('description', ''))}\n\n"
            f"💰 Цена: <b>{p['price']} ⭐</b>\n📊 Остаток: <b>{stock_str}</b>")


def profile_text(uid):
    u = USERS.get(str(uid), {})
    return (f"👤 <b>Профиль</b>\n\nID: <code>{uid}</code>\n"
            f"Покупок: <b>{len(u.get('purchases', []))}</b>\n"
            f"Статус: {'Админ' if is_admin(uid) else 'Пользователь'}")


def my_text(uid):
    u = USERS.get(str(uid), {})
    rows = []
    for x in u.get("purchases", [])[-10:]:
        pid = x.get("pid")
        if pid in PRODUCTS:
            rows.append(f"• {esc(PRODUCTS[pid]['name'])}")
    return "📦 <b>Последние покупки</b>\n\n" + ("\n".join(rows) if rows else "Покупок пока нет.")


# -------------------------- handlers --------------------------

def on_start(msg):
    u = msg.get("from") or {}
    chat = msg.get("chat") or {}
    uid = u.get("id")
    chat_id = chat.get("id")
    log.info("on_start uid=%s chat=%s", uid, chat_id)
    if not uid or not chat_id:
        return
    register_user(u)
    r = send(chat_id, start_text(), main_menu(uid))
    log.info("on_start send ok=%s desc=%s", r.get("ok"), r.get("description"))


def on_shop(chat_id, uid, message_id, page=0):
    menu, total = shop_menu(page)
    edit(chat_id, message_id, f"🛒 <b>Товары</b> ({total})", menu)


def on_product(chat_id, uid, message_id, pid):
    if pid not in PRODUCTS:
        return
    in_cart = pid in CART.get(uid, {})
    edit(chat_id, message_id, product_text(pid), product_menu(pid, in_cart))


def add_to_cart(uid, pid):
    if pid not in PRODUCTS:
        return
    cart = CART.setdefault(uid, {})
    cart[pid] = cart.get(pid, 0) + 1


def on_buy(chat_id, uid, pid):
    p = PRODUCTS.get(pid)
    if not p or p.get("price", 0) <= 0:
        return
    stock = p.get("stock", -1)
    if stock == 0:
        send(chat_id, "❌ Товар закончился.")
        return
    nonce = secrets.token_hex(6)
    STATE[f"nonce:{nonce}"] = {"uid": uid, "pid": pid, "price": p["price"]}
    api("sendInvoice", chat_id=chat_id, title=f"Покупка: {p['name']}"[:32],
        description=(p.get("description") or p["name"])[:255],
        payload=f"buy:{pid}:{uid}:{p['price']}:{nonce}", provider_token="", currency="XTR",
        prices=[{"label": p["name"], "amount": int(p["price"])}])


def on_cart_pay(chat_id, uid):
    items = CART.get(uid, {})
    if not items:
        send(chat_id, "Корзина пуста.")
        return
    total = 0
    prices = []
    payload_parts = []
    for pid, qty in items.items():
        p = PRODUCTS.get(pid)
        if not p:
            continue
        total += p["price"] * qty
        prices.append({"label": f"{p['name']} x{qty}", "amount": int(p["price"]) * qty})
        payload_parts.append(f"{pid}x{qty}")
    if not prices:
        return
    nonce = secrets.token_hex(6)
    STATE[f"nonce:{nonce}"] = {"uid": uid, "cart": dict(items), "total": total}
    payload = f"cart:{'|'.join(payload_parts)}:{uid}:{total}:{nonce}"
    if len(payload) > 128:
        payload = payload[:120] + nonce[:8]
    api("sendInvoice", chat_id=chat_id, title="Корзина QveenHacks"[:32],
        description="Оплата корзины", payload=payload, provider_token="", currency="XTR",
        prices=prices)


def on_promo_start(chat_id, uid, message_id, pid):
    STATE[uid] = {"action": "promo", "pid": pid, "message_id": message_id, "ts": now()}
    edit(chat_id, message_id, "🎟 Введи промокод в чат:",
         kb([[{"text": "🔙 Назад", "callback_data": f"prod:{pid}"}]]))


def apply_promo(uid, code, pid):
    if not code:
        return None, "Пустой промокод."
    code = code.strip().upper()
    promo = PROMOS.get(code)
    if not promo:
        return None, "Промокод не найден."
    if promo.get("used", 0) >= promo.get("limit", 1):
        return None, "Промокод исчерпан."
    if promo.get("expires") and promo["expires"] < now():
        return None, "Промокод истёк."
    used_by = promo.get("used_by", [])
    if promo.get("per_user", 1) and used_by.count(uid) >= promo.get("per_user", 1):
        return None, "Ты уже использовал этот промокод."
    p = PRODUCTS.get(pid)
    if not p:
        return None, "Товар не найден."
    discount = promo["discount"]
    new_price = max(1, int(round(p["price"] * (100 - discount) / 100)))
    promo["used"] = promo.get("used", 0) + 1
    used_by.append(uid)
    promo["used_by"] = used_by
    save_json("promos.json", PROMOS)
    return {"code": code, "discount": discount, "new_price": new_price}, None


def on_admin(chat_id, uid, message_id):
    if not is_admin(uid):
        return
    edit(chat_id, message_id, "⚙️ <b>Админ-панель</b>", admin_menu())


def on_admin_add(chat_id, uid, message_id):
    if not is_admin(uid):
        return
    STATE[uid] = {"action": "add_name"}
    edit(chat_id, message_id, "➕ <b>Новый товар</b>\n\n1/5 Введи название:",
         kb([[{"text": "❌ Отмена", "callback_data": "admin"}]]))


def on_admin_list(chat_id, uid, message_id):
    if not is_admin(uid):
        return
    if not PRODUCTS:
        edit(chat_id, message_id, "Товаров нет.", admin_menu())
        return
    rows = []
    for pid, p in PRODUCTS.items():
        rows.append([{"text": f"✏️ {p['name']} — {p['price']}⭐", "callback_data": f"edit:{pid}"}])
    rows.append([{"text": "🔙 Назад", "callback_data": "admin"}])
    edit(chat_id, message_id, "📦 <b>Товары</b>\nНажми для редактирования:", kb(rows))


def on_admin_promo(chat_id, uid, message_id):
    if not is_admin(uid):
        return
    STATE[uid] = {"action": "promo_code"}
    edit(chat_id, message_id, "🎟 <b>Промокод</b>\n\n1/4 Введи код (латиница/цифры):",
         kb([[{"text": "❌ Отмена", "callback_data": "admin"}]]))


def on_admin_setadmin(chat_id, uid, message_id):
    if not is_admin(uid):
        return
    STATE[uid] = {"action": "setadmin"}
    edit(chat_id, message_id, "👥 Введи ID пользователя, которому дать админку:",
         kb([[{"text": "❌ Отмена", "callback_data": "admin"}]]))


def on_admin_broadcast(chat_id, uid, message_id):
    if not is_admin(uid):
        return
    STATE[uid] = {"action": "broadcast"}
    edit(chat_id, message_id, "📣 Введи текст рассылки:",
         kb([[{"text": "❌ Отмена", "callback_data": "admin"}]]))


def on_admin_report(chat_id, uid, message_id):
    if not is_admin(uid):
        return
    total_orders = len(ORDERS)
    total_amount = sum(o.get("amount", 0) for o in ORDERS.values())
    text = (f"📊 <b>Отчёт</b>\n\nПользователей: <b>{len(USERS)}</b>\n"
            f"Товаров: <b>{len(PRODUCTS)}</b>\nПромокодов: <b>{len(PROMOS)}</b>\n"
            f"Заказов: <b>{total_orders}</b>\nСумма: <b>{total_amount} ⭐</b>")
    edit(chat_id, message_id, text, kb([[{"text": "🔙 Назад", "callback_data": "admin"}]]))


def on_edit_product(chat_id, uid, message_id, pid):
    if not is_admin(uid) or pid not in PRODUCTS:
        return
    p = PRODUCTS[pid]
    text = (f"✏️ <b>{esc(p['name'])}</b>\n\n"
            f"Описание: {esc(p.get('description', ''))}\nЦена: {p['price']}⭐\n"
            f"Остаток: {p.get('stock', 0)}")
    edit(chat_id, message_id, text, kb([
        [{"text": "Название", "callback_data": f"ef_name:{pid}"}, {"text": "Цена", "callback_data": f"ef_price:{pid}"}],
        [{"text": "Описание", "callback_data": f"ef_desc:{pid}"}, {"text": "Остаток", "callback_data": f"ef_stock:{pid}"}],
        [{"text": "🗑 Удалить", "callback_data": f"ef_del:{pid}"}],
        [{"text": "🔙 Назад", "callback_data": "admin_list"}],
    ]))


def do_broadcast(text):
    sent = 0

    def one(uid):
        try:
            return send(int(uid), text).get("ok")
        except Exception:
            return False

    for ok in POOL.map(one, list(USERS.keys())):
        if ok:
            sent += 1
    return sent


def handle_message(msg):
    u = msg.get("from") or {}
    uid = u.get("id")
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if not uid or not chat_id:
        return
    register_user(u)
    text = (msg.get("text") or "").strip()
    log.info("msg uid=%s chat=%s text=%r", uid, chat_id, text[:50])

    if text == "/start":
        STATE.pop(uid, None)
        RATE.pop(uid, None)
        on_start(msg)
        return

    if text == "/admin" and is_admin(uid):
        send(chat_id, "⚙️ <b>Админ-панель</b>", admin_menu())
        return

    if not rate_ok(uid):
        return

    st = STATE.get(uid)
    if not st:
        return

    action = st.get("action")

    if action == "promo" and text:
        pid = st["pid"]
        res, err = apply_promo(uid, text, pid)
        STATE.pop(uid, None)
        if err:
            send(chat_id, f"❌ {esc(err)}")
            return
        send(chat_id, f"✅ Промокод <code>{esc(res['code'])}</code> применён.\n"
                      f"Скидка: <b>{res['discount']}%</b>\nНовая цена: <b>{res['new_price']} ⭐</b>",
             kb([[{"text": f"💳 Купить за {res['new_price']} ⭐",
                  "callback_data": f"buy2:{pid}:{res['new_price']}"}]]))
        return

    if action == "add_name" and text:
        st.update({"action": "add_desc", "name": text[:64]})
        send(chat_id, "2/5 Введи описание:")
        return

    if action == "add_desc":
        st.update({"action": "add_price", "desc": text[:256]})
        send(chat_id, "3/5 Введи цену в ⭐ (целое число):")
        return

    if action == "add_price":
        try:
            price = int(text)
            if price <= 0:
                raise ValueError
        except ValueError:
            send(chat_id, "❌ Нужно целое положительное число. Попробуй снова:")
            return
        st.update({"action": "add_stock", "price": price})
        send(chat_id, "4/5 Введи остаток (целое число, -1 = безлимит):")
        return

    if action == "add_stock":
        try:
            stock = int(text)
        except ValueError:
            send(chat_id, "❌ Нужно целое число. Попробуй снова:")
            return
        st.update({"action": "add_file", "stock": stock})
        send(chat_id, "5/5 Отправь файл (документ) для товара:")
        return

    if action == "promo_code" and text:
        code = text.strip().upper()
        if not code.isalnum() or len(code) > 32:
            send(chat_id, "❌ Код: только латиница/цифры, до 32 символов.")
            return
        st.update({"action": "promo_discount", "code": code})
        send(chat_id, "2/4 Введи скидку в % (1–99):")
        return

    if action == "promo_discount":
        try:
            d = int(text)
            if not (1 <= d <= 99):
                raise ValueError
        except ValueError:
            send(chat_id, "❌ Нужно число 1–99. Попробуй снова:")
            return
        st.update({"action": "promo_limit", "discount": d})
        send(chat_id, "3/4 Введи лимит использований (целое число):")
        return

    if action == "promo_limit":
        try:
            lim = int(text)
            if lim <= 0:
                raise ValueError
        except ValueError:
            send(chat_id, "❌ Нужно целое положительное число. Попробуй снова:")
            return
        st.update({"action": "promo_per_user", "limit": lim})
        send(chat_id, "4/4 Лимит на одного пользователя (целое число):")
        return

    if action == "promo_per_user":
        try:
            per_user = int(text)
            if per_user <= 0:
                raise ValueError
        except ValueError:
            send(chat_id, "❌ Нужно целое положительное число. Попробуй снова:")
            return
        code = st["code"]
        PROMOS[code] = {"code": code, "discount": st["discount"], "limit": st["limit"],
                        "per_user": per_user, "used": 0, "used_by": [], "created": now()}
        save_json("promos.json", PROMOS)
        STATE.pop(uid, None)
        send(chat_id, f"✅ Промокод <code>{esc(code)}</code> создан: {st['discount']}% / лимит {st['limit']} / на юзера {per_user}.")
        return

    if action == "setadmin" and text:
        try:
            target = int(text)
        except ValueError:
            send(chat_id, "❌ Нужно числовой ID.")
            return
        if target not in ADMINS:
            ADMINS.append(target)
            save_json("admins.json", ADMINS)
        STATE.pop(uid, None)
        send(chat_id, f"✅ Пользователь <code>{target}</code> теперь админ.")
        return

    if action == "broadcast" and text:
        n = do_broadcast(text)
        STATE.pop(uid, None)
        send(chat_id, f"✅ Рассылка отправлена: {n}.")
        return

    if action == "ef_name" and text:
        pid = st["pid"]
        PRODUCTS[pid]["name"] = text[:64]
        save_json("products.json", PRODUCTS)
        STATE.pop(uid, None)
        send(chat_id, "✅ Название изменено.")
        return

    if action == "ef_price" and text:
        try:
            price = int(text)
            if price <= 0:
                raise ValueError
        except ValueError:
            send(chat_id, "❌ Нужно целое положительное число.")
            return
        PRODUCTS[st["pid"]]["price"] = price
        save_json("products.json", PRODUCTS)
        STATE.pop(uid, None)
        send(chat_id, "✅ Цена изменена.")
        return

    if action == "ef_desc":
        PRODUCTS[st["pid"]]["description"] = text[:256]
        save_json("products.json", PRODUCTS)
        STATE.pop(uid, None)
        send(chat_id, "✅ Описание изменено.")
        return

    if action == "ef_stock" and text:
        try:
            stock = int(text)
        except ValueError:
            send(chat_id, "❌ Нужно целое число.")
            return
        PRODUCTS[st["pid"]]["stock"] = stock
        save_json("products.json", PRODUCTS)
        STATE.pop(uid, None)
        send(chat_id, "✅ Остаток изменён.")
        return


def handle_document(msg):
    u = msg.get("from") or {}
    uid = u.get("id")
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    st = STATE.get(uid)
    if not st or st.get("action") != "add_file" or not chat_id:
        return
    doc = msg.get("document") or {}
    file_id = doc.get("file_id")
    if not file_id:
        return
    file_name = doc.get("file_name") or f"{secrets.token_hex(4)}.bin"
    pid = "p" + secrets.token_hex(4)
    PRODUCTS[pid] = {"id": pid, "name": st["name"], "description": st["desc"],
                     "price": st["price"], "stock": st.get("stock", 0),
                     "file_id": file_id, "file_name": file_name, "created": now()}
    save_json("products.json", PRODUCTS)
    STATE.pop(uid, None)
    send(chat_id, f"✅ Товар <code>{esc(pid)}</code> добавлен: {esc(st['name'])} — {st['price']}⭐")


def handle_callback(cb):
    cb_id = cb.get("id")
    u = cb.get("from") or {}
    uid = u.get("id")
    msg = cb.get("message") or {}
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    message_id = msg.get("message_id")
    data = cb.get("data") or ""

    answer_cb(cb_id)

    if not uid or not chat_id or not message_id:
        return
    if not rate_ok(uid):
        return

    if data == "back_main":
        edit(chat_id, message_id, start_text(), main_menu(uid))
        return
    if data == "shop" or data.startswith("shop:"):
        page = int(data.split(":")[1]) if ":" in data else 0
        on_shop(chat_id, uid, message_id, page)
        return
    if data.startswith("prod:"):
        on_product(chat_id, uid, message_id, data.split(":", 1)[1])
        return
    if data.startswith("buy:"):
        on_buy(chat_id, uid, data.split(":", 1)[1])
        return
    if data.startswith("buy2:"):
        _, pid, price = data.split(":", 2)
        p = PRODUCTS.get(pid)
        if not p:
            return
        try:
            price_int = int(price)
        except ValueError:
            return
        if price_int <= 0:
            return
        nonce = secrets.token_hex(6)
        STATE[f"nonce:{nonce}"] = {"uid": uid, "pid": pid, "price": price_int}
        api("sendInvoice", chat_id=chat_id, title=f"Покупка: {p['name']}"[:32],
            description=(p.get("description") or p["name"])[:255],
            payload=f"buy:{pid}:{uid}:{price_int}:{nonce}", provider_token="", currency="XTR",
            prices=[{"label": p["name"], "amount": price_int}])
        return
    if data.startswith("promo:"):
        on_promo_start(chat_id, uid, message_id, data.split(":", 1)[1])
        return
    if data == "cart":
        edit(chat_id, message_id, "🧺 <b>Корзина</b>", cart_menu(uid))
        return
    if data.startswith("cart_rm:"):
        pid = data.split(":", 1)[1]
        cart = CART.get(uid, {})
        if pid in cart:
            del cart[pid]
            if not cart:
                CART.pop(uid, None)
        edit(chat_id, message_id, "🧺 <b>Корзина</b>", cart_menu(uid))
        return
    if data == "cart_pay":
        on_cart_pay(chat_id, uid)
        return
    if data == "my":
        edit(chat_id, message_id, my_text(uid), kb([[{"text": "🔙 Назад", "callback_data": "back_main"}]]))
        return
    if data == "profile":
        edit(chat_id, message_id, profile_text(uid), kb([[{"text": "🔙 Назад", "callback_data": "back_main"}]]))
        return
    if data == "admin":
        on_admin(chat_id, uid, message_id)
        return
    if data == "admin_add":
        on_admin_add(chat_id, uid, message_id)
        return
    if data == "admin_list":
        on_admin_list(chat_id, uid, message_id)
        return
    if data == "admin_promo":
        on_admin_promo(chat_id, uid, message_id)
        return
    if data == "admin_setadmin":
        on_admin_setadmin(chat_id, uid, message_id)
        return
    if data == "admin_broadcast":
        on_admin_broadcast(chat_id, uid, message_id)
        return
    if data == "admin_report":
        on_admin_report(chat_id, uid, message_id)
        return
    if data.startswith("edit:"):
        on_edit_product(chat_id, uid, message_id, data.split(":", 1)[1])
        return
    if data.startswith("ef_name:"):
        STATE[uid] = {"action": "ef_name", "pid": data.split(":", 1)[1]}
        edit(chat_id, message_id, "Введи новое название:", kb([[{"text": "❌ Отмена", "callback_data": f"edit:{STATE[uid]['pid']}"}]]))
        return
    if data.startswith("ef_price:"):
        STATE[uid] = {"action": "ef_price", "pid": data.split(":", 1)[1]}
        edit(chat_id, message_id, "Введи новую цену:", kb([[{"text": "❌ Отмена", "callback_data": f"edit:{STATE[uid]['pid']}"}]]))
        return
    if data.startswith("ef_desc:"):
        STATE[uid] = {"action": "ef_desc", "pid": data.split(":", 1)[1]}
        edit(chat_id, message_id, "Введи новое описание:", kb([[{"text": "❌ Отмена", "callback_data": f"edit:{STATE[uid]['pid']}"}]]))
        return
    if data.startswith("ef_stock:"):
        STATE[uid] = {"action": "ef_stock", "pid": data.split(":", 1)[1]}
        edit(chat_id, message_id, "Введи новый остаток (-1 = безлимит):", kb([[{"text": "❌ Отмена", "callback_data": f"edit:{STATE[uid]['pid']}"}]]))
        return
    if data.startswith("ef_del:"):
        pid = data.split(":", 1)[1]
        if pid in PRODUCTS:
            del PRODUCTS[pid]
            save_json("products.json", PRODUCTS)
        on_admin_list(chat_id, uid, message_id)
        return


def handle_pre_checkout(q):
    if not q or not q.get("id"):
        return
    answer_cb(q["id"])


def handle_successful_payment(msg):
    u = msg.get("from") or {}
    uid = u.get("id")
    if not uid:
        return
    payment = msg.get("successful_payment") or {}
    payload = payment.get("payload") or ""
    parts = payload.split(":")
    charge = payment.get("telegram_payment_charge_id", "")
    if charge and charge in ORDERS:
        return
    if len(parts) >= 5 and parts[0] == "buy":
        pid, payer, price_s, nonce = parts[1], parts[2], parts[3], parts[4]
        try:
            price = int(price_s)
        except ValueError:
            return
        if str(uid) != str(payer):
            return
        if payment.get("total_amount") != price:
            send(uid, "❌ Сумма платежа не совпадает. Обратись в поддержку.")
            return
        p = PRODUCTS.get(pid)
        if not p:
            return
        if charge:
            ORDERS[charge] = {"uid": uid, "pid": pid, "amount": price, "ts": now()}
            save_json("orders.json", ORDERS)
        try:
            api("sendDocument", chat_id=uid, document=p["file_id"],
                caption=f"✅ Покупка: <b>{esc(p['name'])}</b>", parse_mode="HTML", protect_content=True)
        except Exception as e:
            log.exception("sendDocument: %s", e)
            send(uid, "❌ Не удалось выдать файл. Напиши в поддержку.")
            return
        if p.get("stock", 0) > 0:
            p["stock"] -= 1
            save_json("products.json", PRODUCTS)
        USERS.setdefault(str(uid), {"purchases": []})["purchases"].append({"pid": pid, "ts": now(), "amount": price})
        save_json("users.json", USERS)
        if CONFIG.get("owner_id"):
            send(CONFIG["owner_id"], f"💰 Покупка\nПользователь: {uid}\nТовар: {esc(p['name'])}\nСумма: {price}⭐")
        return

    if len(parts) >= 4 and parts[0] == "cart":
        items_s, payer, total_s = parts[1], parts[2], parts[3]
        try:
            total = int(total_s)
        except ValueError:
            return
        if str(uid) != str(payer):
            return
        if payment.get("total_amount") != total:
            send(uid, "❌ Сумма платежа не совпадает.")
            return
        if charge:
            ORDERS[charge] = {"uid": uid, "cart": items_s, "amount": total, "ts": now()}
            save_json("orders.json", ORDERS)
        for pair in items_s.split("|"):
            if "x" not in pair:
                continue
            pid, qty_s = pair.split("x", 1)
            try:
                qty = int(qty_s)
            except ValueError:
                continue
            p = PRODUCTS.get(pid)
            if not p:
                continue
            for _ in range(qty):
                try:
                    api("sendDocument", chat_id=uid, document=p["file_id"],
                        caption=f"✅ Покупка: <b>{esc(p['name'])}</b>", parse_mode="HTML", protect_content=True)
                except Exception as e:
                    log.exception("sendDocument: %s", e)
            if p.get("stock", 0) > 0:
                p["stock"] = max(0, p["stock"] - qty)
            USERS.setdefault(str(uid), {"purchases": []})["purchases"].append({"pid": pid, "ts": now(), "amount": p["price"] * qty})
        save_json("products.json", PRODUCTS)
        save_json("users.json", USERS)
        CART.pop(uid, None)
        if CONFIG.get("owner_id"):
            send(CONFIG["owner_id"], f"💰 Корзина\nПользователь: {uid}\nСумма: {total}⭐")


def handle_update(upd):
    kind = "unknown"
    try:
        if "message" in upd:
            kind = "message"
            m = upd["message"]
            if "successful_payment" in m:
                handle_successful_payment(m)
            elif "document" in m:
                handle_document(m)
            else:
                handle_message(m)
        elif "callback_query" in upd:
            kind = "callback"
            handle_callback(upd["callback_query"])
        elif "pre_checkout_query" in upd:
            kind = "pre_checkout"
            handle_pre_checkout(upd["pre_checkout_query"])
    except Exception as e:
        log.exception("update %s (%s): %s", upd.get("update_id"), kind, e)


def acquire_lock():
    if os.path.exists(LOCK_FILE):
        try:
            old = int(open(LOCK_FILE).read().strip())
        except Exception:
            old = 0
        if old and old != os.getpid():
            try:
                os.kill(old, 0)
                log.error("Уже запущен процесс %s. Выход.", old)
                return False
            except OSError:
                pass
    with open(LOCK_FILE, "w") as f:
        f.write(str(os.getpid()))
    return True


def poll_loop():
    offset = 0
    log.info("polling started")
    last_idle = 0
    while True:
        try:
            r = session.get(f"{API}/getUpdates", params={
                "offset": offset, "timeout": 10,
                "allowed_updates": json.dumps(["message", "callback_query", "pre_checkout_query"])
            }, timeout=15)
            data = r.json()
        except Exception as e:
            log.warning("polling: %s", e)
            time.sleep(2)
            continue
        if not data.get("ok"):
            log.error("getUpdates: %s", data.get("description"))
            time.sleep(2)
            continue
        res = data.get("result", [])
        if not res and time.time() - last_idle > 30:
            last_idle = time.time()
            log.info("idle, wait updates")
        for upd in res:
            offset = upd["update_id"] + 1
            handle_update(upd)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, fmt, *args):
        return


def health_server():
    port = int(os.environ.get("PORT", "8080"))
    srv = HTTPServer(("0.0.0.0", port), HealthHandler)
    log.info("health server on %s", port)
    srv.serve_forever()


def main():
    if not acquire_lock():
        return
    try:
        me = api("getMe")
        if not me or not me.get("ok"):
            log.error("Токен невалиден: %s", (me or {}).get("description"))
            return
        r = me.get("result") or {}
        log.info("bot: id=%s username=%s", r.get("id"), r.get("username"))
        api("deleteWebhook", drop_pending_updates=True)
        threading.Thread(target=poll_loop, daemon=True).start()
        health_server()
    except KeyboardInterrupt:
        log.info("stopped")
    finally:
        save_all()
        session.close()
        try:
            POOL.shutdown(wait=False)
        except Exception:
            pass
        try:
            if os.path.exists(LOCK_FILE):
                os.remove(LOCK_FILE)
        except Exception:
            pass


if __name__ == "__main__":
    main() 
