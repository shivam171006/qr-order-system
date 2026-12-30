import base64
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlparse

import qrcode
import qrcode.image.svg
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

try:
    import config
except ImportError:
    config = None

BASE = Path(__file__).parent


def _cfg(name: str, default=None):
    env_val = os.getenv(name)
    if env_val is not None:
        return env_val
    if config is not None and hasattr(config, name):
        return getattr(config, name)
    return default


def _cfg_bool(name: str, default: bool = False) -> bool:
    val = _cfg(name, default)
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _cfg_int(name: str, default: int) -> int:
    val = _cfg(name, default)
    if isinstance(val, bool):
        raise RuntimeError(f"{name} integer hona chahiye (bool nahi).")
    try:
        return int(str(val).strip())
    except ValueError as e:
        raise RuntimeError(f"{name} valid integer hona chahiye.") from e


DB = Path(str(_cfg("DB_PATH", BASE / "orders.db")).strip() or (BASE / "orders.db"))

# --- Startup safety checks -------------------------------------------------
KITCHEN_PASSWORD = str(_cfg("KITCHEN_PASSWORD", ""))
OWNER_PASSWORD = str(_cfg("OWNER_PASSWORD", ""))
SECRET_KEY = str(_cfg("SECRET_KEY", ""))

for _name, _val in (
    ("KITCHEN_PASSWORD", KITCHEN_PASSWORD),
    ("OWNER_PASSWORD", OWNER_PASSWORD),
    ("SECRET_KEY", SECRET_KEY),
):
    if not _val or _val == "change-me":
        raise RuntimeError(f"{_name} set karo (config.py ya environment variable me; 'change-me' allowed nahi).")
if len(SECRET_KEY) < 32:
    raise RuntimeError("SECRET_KEY kam se kam 32 characters ka rakho.")
if KITCHEN_PASSWORD == OWNER_PASSWORD:
    raise RuntimeError("Kitchen aur owner ke password alag rakho.")

TABLES = _cfg_int("TABLES", 10)
if not 1 <= TABLES <= 1000:
    raise RuntimeError("TABLES 1 se 1000 ke beech integer hona chahiye.")

RESTAURANT_NAME = str(_cfg("RESTAURANT_NAME", "Mera Restaurant")).strip() or "Mera Restaurant"
GSTIN = str(_cfg("GSTIN", "")).strip()
GST_PERCENT = _cfg_int("GST_PERCENT", 5)
if not 0 <= GST_PERCENT <= 28:
    raise RuntimeError("GST_PERCENT 0 se 28 ke beech integer hona chahiye.")

HTTPS_ONLY = _cfg_bool("HTTPS_ONLY", False)
TRUST_PROXY_HEADERS = _cfg_bool("TRUST_PROXY_HEADERS", False)

# Phase 5: Zero-fee dynamic UPI QR config (optional; empty means UPI QR disabled until configured)
UPI_ID = str(_cfg("UPI_ID", "")).strip()
UPI_NAME = str(_cfg("UPI_NAME", RESTAURANT_NAME)).strip() or RESTAURANT_NAME
if UPI_ID and not re.fullmatch(r"[A-Za-z0-9._-]{2,256}@[A-Za-z0-9.-]{2,64}", UPI_ID):
    raise RuntimeError("UPI_ID sahi format me rakho (e.g. 'restaurant@upi').")

# Phase 6: Optional Google Review link (shown after 4-5 star feedback; ₹0 WhatsApp uses wa.me links)
GOOGLE_REVIEW_URL = str(_cfg("GOOGLE_REVIEW_URL", "")).strip()
if GOOGLE_REVIEW_URL and not GOOGLE_REVIEW_URL.startswith(("https://", "http://")):
    raise RuntimeError("GOOGLE_REVIEW_URL https:// se shuru hona chahiye.")

# Pehli baar menu me yeh dishes jati hain. Baad me owner page se sold-out/edit/delete kar sakte ho.
SEED_MENU = [
    ("Paneer Butter Masala", 220, "Main Course", 1),
    ("Dal Tadka", 140, "Main Course", 1),
    ("Butter Naan", 40, "Breads", 1),
    ("Veg Biryani", 180, "Rice & Biryani", 1),
    ("Sweet Lassi", 60, "Drinks", 1),
]
SEED_CATEGORY_MAP = {name: (cat, veg) for name, _, cat, veg in SEED_MENU}


@contextmanager
def db():
    DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=10000")
    try:
        with con:  # commit / rollback
            yield con
    finally:
        con.close()


def init_db():
    with db() as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute(
            """CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                table_no INTEGER NOT NULL,
                items TEXT NOT NULL,
                note TEXT NOT NULL,
                total INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'new',
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                paid INTEGER NOT NULL DEFAULT 0,
                bill_id INTEGER
            )"""
        )
        cols = {r["name"] for r in con.execute("PRAGMA table_info(orders)").fetchall()}
        if "paid" not in cols:
            con.execute("ALTER TABLE orders ADD COLUMN paid INTEGER NOT NULL DEFAULT 0")
        if "bill_id" not in cols:
            con.execute("ALTER TABLE orders ADD COLUMN bill_id INTEGER")
        if "cancel_reason" not in cols:
            con.execute("ALTER TABLE orders ADD COLUMN cancel_reason TEXT NOT NULL DEFAULT ''")
        if "customer_name" not in cols:
            con.execute("ALTER TABLE orders ADD COLUMN customer_name TEXT NOT NULL DEFAULT ''")

        con.execute(
            """CREATE TABLE IF NOT EXISTS menu (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                price INTEGER NOT NULL,
                available INTEGER NOT NULL DEFAULT 1,
                category TEXT NOT NULL DEFAULT 'Main Course',
                is_veg INTEGER NOT NULL DEFAULT 1
            )"""
        )
        menu_cols = {r["name"] for r in con.execute("PRAGMA table_info(menu)").fetchall()}
        added_cat = "category" not in menu_cols
        if added_cat:
            con.execute("ALTER TABLE menu ADD COLUMN category TEXT NOT NULL DEFAULT 'Main Course'")
        if "is_veg" not in menu_cols:
            con.execute("ALTER TABLE menu ADD COLUMN is_veg INTEGER NOT NULL DEFAULT 1")
        if "half_price" not in menu_cols:
            con.execute("ALTER TABLE menu ADD COLUMN half_price INTEGER")
        if "image_url" not in menu_cols:
            con.execute("ALTER TABLE menu ADD COLUMN image_url TEXT NOT NULL DEFAULT ''")
        if con.execute("SELECT COUNT(*) FROM menu").fetchone()[0] == 0:
            con.executemany(
                "INSERT INTO menu (name, price, category, is_veg) VALUES (?, ?, ?, ?)",
                SEED_MENU,
            )
        elif added_cat:
            for dish_name, (cat, veg) in SEED_CATEGORY_MAP.items():
                con.execute(
                    "UPDATE menu SET category = ?, is_veg = ? WHERE name = ?",
                    (cat, veg, dish_name),
                )

        con.execute(
            """CREATE TABLE IF NOT EXISTS bills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                table_no INTEGER NOT NULL,
                lines TEXT NOT NULL,
                subtotal_paise INTEGER NOT NULL,
                cgst_paise INTEGER NOT NULL,
                sgst_paise INTEGER NOT NULL,
                total_paise INTEGER NOT NULL,
                gst_percent INTEGER NOT NULL,
                method TEXT NOT NULL,
                utr TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            )"""
        )
        bill_cols = {r["name"] for r in con.execute("PRAGMA table_info(bills)").fetchall()}
        if "utr" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN utr TEXT NOT NULL DEFAULT ''")
        if "customer_name" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN customer_name TEXT NOT NULL DEFAULT ''")
        if "discount_paise" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN discount_paise INTEGER NOT NULL DEFAULT 0")

        con.execute(
            """CREATE TABLE IF NOT EXISTS waiter_calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                table_no INTEGER NOT NULL,
                reason TEXT NOT NULL DEFAULT 'waiter',
                status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            )"""
        )

        con.execute(
            """CREATE TABLE IF NOT EXISTS payment_claims (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                table_no INTEGER NOT NULL,
                order_ids TEXT NOT NULL,
                amount_paise INTEGER NOT NULL,
                method TEXT NOT NULL DEFAULT 'upi',
                utr TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                bill_id INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            )"""
        )

        con.execute(
            """CREATE TABLE IF NOT EXISTS feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                table_no INTEGER NOT NULL,
                rating INTEGER NOT NULL,
                comment TEXT NOT NULL DEFAULT '',
                customer_phone TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            )"""
        )
        # Phase 1 ka 'done' ab 'served' kehlata hai
        con.execute("UPDATE orders SET status = 'served' WHERE status = 'done'")


init_db()


# --- Live WebSocket hub ----------------------------------------------------
class Hub:
    def __init__(self):
        self.clients: dict[WebSocket, str] = {}

    async def connect(self, ws: WebSocket, role: str):
        await ws.accept()
        self.clients[ws] = role

    def disconnect(self, ws: WebSocket):
        self.clients.pop(ws, None)

    async def broadcast(self, event: str, payload: dict | None = None, roles: tuple = ("kitchen", "owner")):
        msg = {"event": event, **(payload or {})}
        dead = []
        for ws, role in list(self.clients.items()):
            if role not in roles:
                continue
            try:
                await ws.send_json(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


hub = Hub()


# --- Helpers ---------------------------------------------------------------
def table_token(table_no: int) -> str:
    msg = f"table:{table_no}".encode()
    return hmac.new(SECRET_KEY.encode(), msg, hashlib.sha256).hexdigest()[:12]


def verify_table(table_no: int, token: str):
    if table_no < 1 or table_no > TABLES or not hmac.compare_digest(token, table_token(table_no)):
        raise HTTPException(403, "QR sahi nahi hai. Waiter ko bulayein.")


def client_ip(request: Request) -> str:
    if TRUST_PROXY_HEADERS:
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def require(request: Request, allowed: tuple):
    if request.session.get("role") not in allowed:
        raise HTTPException(401, "Login zaroori hai")


def page_guard(request: Request, allowed: tuple, path: str):
    if request.session.get("role") not in allowed:
        return RedirectResponse("/login?next=" + path, status_code=303)
    return None


FAILED_LOGINS: dict = {}  # ip -> [time, ...]


def check_rate_limit(ip: str):
    now = time.time()
    recent = [t for t in FAILED_LOGINS.get(ip, []) if now - t < 300]
    FAILED_LOGINS[ip] = recent
    if len(recent) >= 5:
        raise HTTPException(429, "Bahut galat try. 5 minute baad dobara try karein.")


def bill_title(gst_percent: int | None = None) -> str:
    pct = GST_PERCENT if gst_percent is None else gst_percent
    if pct == 0:
        return "Bill of Supply"
    if GSTIN:
        return "Tax Invoice"
    return "Bill"


def bill_no(bill_id: int) -> str:
    return f"B{bill_id:05d}"


def format_paise_plain(paise: int) -> str:
    return f"{paise // 100}.{paise % 100:02d}"


def build_upi_uri(table_no: int, amount_paise: int) -> str:
    if not UPI_ID or amount_paise <= 0:
        return ""
    pa = quote(UPI_ID, safe="@._-")
    pn = quote(UPI_NAME, safe="")
    am = format_paise_plain(amount_paise)
    tn = quote(f"Table {table_no} Bill", safe="")
    return f"upi://pay?pa={pa}&pn={pn}&am={am}&cu=INR&tn={tn}"


def bill_amounts(subtotal_rupees: int, gst_percent: int | None = None, discount_rupees: int = 0) -> dict:
    pct = GST_PERCENT if gst_percent is None else gst_percent
    disc = max(0, min(int(discount_rupees), subtotal_rupees))
    taxable_rupees = subtotal_rupees - disc
    subtotal_paise = subtotal_rupees * 100
    discount_paise = disc * 100
    taxable_paise = taxable_rupees * 100
    gst_paise = taxable_rupees * pct  # exact integer paise on post-discount taxable value
    cgst_paise = gst_paise // 2
    sgst_paise = gst_paise - cgst_paise
    return {
        "subtotal_paise": subtotal_paise,
        "discount_paise": discount_paise,
        "cgst_paise": cgst_paise,
        "sgst_paise": sgst_paise,
        "total_paise": taxable_paise + gst_paise,
        "gst_percent": pct,
    }


def compute_discount_rupees(subtotal_rupees: int, discount_type: str, discount_value: int) -> int:
    if discount_type == "none" or discount_value == 0:
        return 0
    if discount_type == "rs":
        if discount_value > subtotal_rupees:
            raise HTTPException(400, "Discount bill subtotal se zyada nahi ho sakta.")
        return int(discount_value)
    if discount_type == "percent":
        if discount_value > 100:
            raise HTTPException(400, "Percent discount 0 se 100 ke beech hona chahiye.")
        return (subtotal_rupees * int(discount_value)) // 100
    raise HTTPException(400, "Discount type galat hai.")


def order_lines(row) -> list[dict]:
    items = json.loads(row["items"])
    if items and all(isinstance(i, dict) and "price" in i and "qty" in i and "name" in i for i in items):
        return [
            {
                "name": i["name"],
                "qty": int(i["qty"]),
                "price": int(i["price"]),
                "amount": int(i["price"]) * int(i["qty"]),
            }
            for i in items
        ]
    # Phase 1/2 legacy orders me per-item price stored nahi tha
    total = int(row["total"])
    return [{"name": f"Order #{row['id']}", "qty": 1, "price": total, "amount": total}]


def merge_lines(rows) -> tuple[list[dict], int]:
    merged: dict[tuple[str, int], dict] = {}
    subtotal_rupees = 0
    for row in rows:
        subtotal_rupees += int(row["total"])
        for line in order_lines(row):
            key = (line["name"], line["price"])
            if key not in merged:
                merged[key] = {
                    "name": line["name"],
                    "qty": 0,
                    "price": line["price"],
                    "amount": 0,
                }
            merged[key]["qty"] += line["qty"]
            merged[key]["amount"] += line["amount"]
    return list(merged.values()), subtotal_rupees


def clean_utr(raw: str) -> str:
    val = re.sub(r"\s+", "", (raw or "").strip()).upper()
    if not val:
        return ""
    if not re.fullmatch(r"[A-Z0-9]{4,24}", val):
        raise HTTPException(400, "UTR / Ref ID 4 se 24 letters/numbers ka hona chahiye (ya khaali chhodein).")
    return val


def clean_phone(raw: str) -> str:
    digits = re.sub(r"\D+", "", (raw or "").strip())
    if not digits:
        return ""
    if len(digits) == 10:
        return digits
    if len(digits) == 12 and digits.startswith("91"):
        return digits[2:]
    raise HTTPException(400, "Mobile number 10 digits ka hona chahiye (ya khaali chhodein).")


def clean_customer_name(raw: str) -> str:
    val = re.sub(r"\s+", " ", (raw or "").strip())
    return val[:60]


def latest_customer_name(rows) -> str:
    for r in reversed(rows):
        name = (r["customer_name"] if "customer_name" in r.keys() else "") or ""
        if name.strip():
            return name.strip()
    return ""


def settle_orders_tx(
    con,
    table_no: int,
    order_ids: list[int],
    method: str,
    utr: str = "",
    claim_id: int | None = None,
    expected_paise: int | None = None,
    discount_type: str = "none",
    discount_value: int = 0,
):
    placeholders = ",".join("?" for _ in order_ids)
    rows = con.execute(
        f"SELECT * FROM orders WHERE table_no = ? AND paid = 0 AND status != 'cancelled' AND id IN ({placeholders}) ORDER BY id",
        [table_no, *order_ids],
    ).fetchall()
    if len(rows) != len(order_ids):
        raise HTTPException(
            409,
            "Kuch orders pehle hi paid/cancel ho chuke hain ya badal gaye hain. Page refresh karein.",
        )
    lines, subtotal_rupees = merge_lines(rows)
    guest_name = latest_customer_name(rows)
    disc_rupees = compute_discount_rupees(subtotal_rupees, discount_type, discount_value)
    amounts = bill_amounts(subtotal_rupees, discount_rupees=disc_rupees)
    if expected_paise is not None and amounts["total_paise"] != expected_paise:
        raise HTTPException(409, "Bill amount badal gaya hai. Page refresh karein.")
    cur = con.execute(
        f"UPDATE orders SET paid = 1 WHERE table_no = ? AND paid = 0 AND status != 'cancelled' AND id IN ({placeholders})",
        [table_no, *order_ids],
    )
    if cur.rowcount != len(order_ids):
        raise HTTPException(409, "Bill pehle hi ban chuka hai. Page refresh karein.")
    cur = con.execute(
        """INSERT INTO bills
           (table_no, lines, subtotal_paise, discount_paise, cgst_paise, sgst_paise, total_paise, gst_percent, method, utr, customer_name)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            table_no,
            json.dumps(lines),
            amounts["subtotal_paise"],
            amounts["discount_paise"],
            amounts["cgst_paise"],
            amounts["sgst_paise"],
            amounts["total_paise"],
            amounts["gst_percent"],
            method,
            utr,
            guest_name,
        ),
    )
    new_bill_id = cur.lastrowid
    con.execute(
        f"UPDATE orders SET bill_id = ? WHERE id IN ({placeholders})",
        [new_bill_id, *order_ids],
    )
    paid_set = set(order_ids)
    if claim_id is not None:
        con.execute(
            "UPDATE payment_claims SET status = 'verified', bill_id = ? WHERE id = ?",
            (new_bill_id, claim_id),
        )
    # Mark any other pending claims for this table whose orders are now fully settled
    pending = con.execute(
        "SELECT id, order_ids FROM payment_claims WHERE table_no = ? AND status = 'pending'",
        (table_no,),
    ).fetchall()
    for p in pending:
        p_ids = set(json.loads(p["order_ids"]))
        if p_ids and p_ids.issubset(paid_set):
            con.execute(
                "UPDATE payment_claims SET status = 'verified', bill_id = ? WHERE id = ?",
                (new_bill_id, p["id"]),
            )
    return new_bill_id


# --- Models ----------------------------------------------------------------
class Item(BaseModel):
    id: int
    qty: int = Field(ge=1, le=20)
    portion: Literal["full", "half"] = "full"


class Order(BaseModel):
    table_no: int = Field(ge=1, le=1000)
    token: str = Field(max_length=64)
    items: list[Item] = Field(min_length=1, max_length=30)
    note: str = Field(default="", max_length=200)
    customer_name: str = Field(default="", max_length=60)


class WaiterCall(BaseModel):
    table_no: int = Field(ge=1, le=1000)
    token: str = Field(max_length=64)
    reason: Literal["waiter", "water", "bill"] = "waiter"


class PaymentClaim(BaseModel):
    table_no: int = Field(ge=1, le=1000)
    token: str = Field(max_length=64)
    method: Literal["upi", "cash", "card"] = "upi"
    utr: str = Field(default="", max_length=40)


class Feedback(BaseModel):
    table_no: int = Field(ge=1, le=1000)
    token: str = Field(max_length=64)
    rating: int = Field(ge=1, le=5)
    comment: str = Field(default="", max_length=400)
    phone: str = Field(default="", max_length=20)


class Login(BaseModel):
    role: str
    password: str = Field(max_length=200)


class Pay(BaseModel):
    order_ids: list[int] = Field(min_length=1, max_length=100)
    method: Literal["cash", "upi", "card"]
    discount_type: Literal["none", "rs", "percent"] = "none"
    discount_value: int = Field(default=0, ge=0, le=50000)


class TransferTable(BaseModel):
    to_table: int = Field(ge=1, le=1000)


class DishInput(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    price: int = Field(ge=1, le=50000)
    category: str = Field(default="Main Course", max_length=40)
    is_veg: bool = True
    half_price: int | None = Field(default=None, ge=1, le=50000)


def clean_category(raw: str) -> str:
    val = re.sub(r"\s+", " ", (raw or "").strip())
    return val[:40] or "Main Course"


def csv_safe(val) -> str:
    s = "" if val is None else str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


class DishImageUpload(BaseModel):
    data_url: str = Field(min_length=20, max_length=2_200_000)


IMAGE_NAME_RE = re.compile(r"^dish-\d+-[a-f0-9]{12}\.(jpg|png|webp)$")
DATA_URL_RE = re.compile(r"^data:image/(jpeg|jpg|png|webp);base64,([A-Za-z0-9+/=\r\n]+)$")
MAX_IMAGE_BYTES = 1_500_000


def upload_dir() -> Path:
    d = DB.parent / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def delete_dish_image_file(image_url: str):
    if not image_url or not image_url.startswith("/api/menu-images/"):
        return
    fname = image_url.rsplit("/", 1)[-1]
    if not IMAGE_NAME_RE.match(fname):
        return
    path = upload_dir() / fname
    if path.exists():
        path.unlink(missing_ok=True)


def decode_and_validate_image(data_url: str) -> tuple[bytes, str]:
    m = DATA_URL_RE.match((data_url or "").strip())
    if not m:
        raise HTTPException(400, "Sirf JPG, PNG, ya WebP photo upload karein.")
    raw_b64 = re.sub(r"\s+", "", m.group(2))
    try:
        raw = base64.b64decode(raw_b64, validate=True)
    except Exception as e:
        raise HTTPException(400, "Photo data kharab hai. Dobara try karein.") from e
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        raise HTTPException(400, "Photo bahut badi hai (max 1.5 MB).")
    if raw.startswith(b"\xff\xd8\xff"):
        return raw, "jpg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return raw, "png"
    if raw.startswith(b"RIFF") and len(raw) >= 12 and raw[8:12] == b"WEBP":
        return raw, "webp"
    raise HTTPException(400, "Valid JPG, PNG, ya WebP photo upload karein.")


class CancelOrder(BaseModel):
    reason: str = Field(default="", max_length=160)


app = FastAPI()
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    max_age=60 * 60 * 12,  # 12 ghante
    same_site="lax",
    https_only=HTTPS_ONLY,
)


@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    return {"ok": True}


@app.get("/favicon.ico")
def favicon():
    return Response(status_code=204)


# --- WebSocket -------------------------------------------------------------
@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    origin = ws.headers.get("origin")
    host = ws.headers.get("host")
    if origin and host and urlparse(origin).netloc != host:
        await ws.close(code=1008)
        return
    role = ws.session.get("role")
    if role not in ("kitchen", "owner"):
        await ws.close(code=1008)
        return
    await hub.connect(ws, role)
    try:
        await ws.send_json({"event": "connected", "role": role})
        while True:
            text = await ws.receive_text()
            if text == "ping":
                await ws.send_text("pong")
    except WebSocketDisconnect:
        pass
    finally:
        hub.disconnect(ws)


# --- Pages -----------------------------------------------------------------
@app.api_route("/", methods=["GET", "HEAD"])
def menu_page():
    return FileResponse(BASE / "menu.html")


@app.api_route("/login", methods=["GET", "HEAD"])
def login_page():
    return FileResponse(BASE / "login.html")


@app.api_route("/kitchen", methods=["GET", "HEAD"])
def kitchen_page(request: Request):
    return page_guard(request, ("kitchen", "owner"), "/kitchen") or FileResponse(BASE / "kitchen.html")


@app.api_route("/owner", methods=["GET", "HEAD"])
def owner_page(request: Request):
    return page_guard(request, ("owner",), "/owner") or FileResponse(BASE / "owner.html")


@app.api_route("/owner/bill/{bill_id}", methods=["GET", "HEAD"])
def bill_page(bill_id: int, request: Request):
    return page_guard(request, ("owner",), "/owner") or FileResponse(BASE / "bill.html")


# --- Login -----------------------------------------------------------------
@app.post("/api/login")
def login(data: Login, request: Request):
    ip = client_ip(request)
    check_rate_limit(ip)
    passwords = {"kitchen": KITCHEN_PASSWORD, "owner": OWNER_PASSWORD}
    expected = passwords.get(data.role)
    if expected is None or not hmac.compare_digest(data.password.encode(), expected.encode()):
        FAILED_LOGINS.setdefault(ip, []).append(time.time())
        raise HTTPException(401, "Password galat hai")
    request.session["role"] = data.role
    return {"role": data.role}


@app.post("/api/logout")
def logout(request: Request):
    request.session.clear()
    return {"ok": True}


# --- Customer API ----------------------------------------------------------
@app.get("/api/info")
def public_info():
    return {"restaurant_name": RESTAURANT_NAME}


@app.get("/api/menu")
def get_menu():
    with db() as con:
        rows = con.execute(
            "SELECT id, name, price, category, is_veg, half_price, image_url FROM menu WHERE available = 1 ORDER BY id"
        ).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/menu-images/{filename}")
def get_menu_image(filename: str):
    if not IMAGE_NAME_RE.match(filename):
        raise HTTPException(404, "Image nahi mili.")
    path = upload_dir() / filename
    if not path.exists():
        raise HTTPException(404, "Image nahi mili.")
    ext = filename.rsplit(".", 1)[-1]
    media = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}[ext]
    return FileResponse(path, media_type=media, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/table/orders")
def customer_table_orders(table_no: int, token: str):
    verify_table(table_no, token)
    with db() as con:
        rows = con.execute(
            """SELECT id, items, note, total, status, paid, cancel_reason, customer_name, created_at
               FROM orders
               WHERE table_no = ?
                 AND (paid = 0 OR date(created_at) = date('now', 'localtime'))
               ORDER BY id DESC
               LIMIT 10""",
            (table_no,),
        ).fetchall()
    return [{**dict(r), "items": json.loads(r["items"])} for r in rows]


@app.post("/api/orders")
async def create_order(order: Order):
    verify_table(order.table_no, order.token)
    customer_name = clean_customer_name(order.customer_name)
    note = order.note.strip()
    lines, total = [], 0
    with db() as con:
        for item in order.items:
            dish = con.execute(
                "SELECT name, price, available, half_price FROM menu WHERE id = ?",
                (item.id,),
            ).fetchone()
            if dish is None or not dish["available"]:
                raise HTTPException(400, "Koi dish abhi available nahi hai. Menu refresh karein.")
            if item.portion == "half":
                if not dish["half_price"]:
                    raise HTTPException(400, f"{dish['name']} ka Half plate available nahi hai.")
                line_name = f"{dish['name']} (Half)"
                unit_price = int(dish["half_price"])
            else:
                line_name = dish["name"]
                unit_price = int(dish["price"])
            lines.append({"name": line_name, "qty": item.qty, "price": unit_price})
            total += unit_price * item.qty
        cur = con.execute(
            "INSERT INTO orders (table_no, items, note, total, customer_name) VALUES (?, ?, ?, ?, ?)",
            (order.table_no, json.dumps(lines), note, total, customer_name),
        )
        order_id = cur.lastrowid
    await hub.broadcast("order_created", {"order_id": order_id, "table_no": order.table_no})
    return {"order_id": order_id, "total": total, "customer_name": customer_name}


@app.post("/api/waiter-call")
async def create_waiter_call(call: WaiterCall):
    verify_table(call.table_no, call.token)
    with db() as con:
        dup = con.execute(
            """SELECT id FROM waiter_calls
               WHERE table_no = ? AND status = 'open'
                 AND (reason = ? OR created_at >= datetime('now', 'localtime', '-60 seconds'))
               LIMIT 1""",
            (call.table_no, call.reason),
        ).fetchone()
        if dup is not None:
            raise HTTPException(429, "Waiter ko pehle hi bula liya hai. Thoda intezaar karein.")
        cur = con.execute(
            "INSERT INTO waiter_calls (table_no, reason) VALUES (?, ?)",
            (call.table_no, call.reason),
        )
        call_id = cur.lastrowid
    await hub.broadcast(
        "waiter_call",
        {"call_id": call_id, "table_no": call.table_no, "reason": call.reason},
    )
    return {"call_id": call_id, "status": "open"}


@app.get("/api/table/bill")
def customer_table_bill(table_no: int, token: str):
    verify_table(table_no, token)
    with db() as con:
        rows = con.execute(
            "SELECT * FROM orders WHERE table_no = ? AND paid = 0 AND status != 'cancelled' ORDER BY id",
            (table_no,),
        ).fetchall()
        claim = con.execute(
            """SELECT id, method, amount_paise, utr, status, created_at
               FROM payment_claims
               WHERE table_no = ? AND status = 'pending'
               ORDER BY id DESC LIMIT 1""",
            (table_no,),
        ).fetchone()
    if not rows:
        return {
            "has_bill": False,
            "restaurant_name": RESTAURANT_NAME,
            "table_no": table_no,
            "lines": [],
            "subtotal_paise": 0,
            "cgst_paise": 0,
            "sgst_paise": 0,
            "total_paise": 0,
            "gst_percent": GST_PERCENT,
            "unserved_count": 0,
            "upi_configured": bool(UPI_ID),
            "upi_id": UPI_ID,
            "upi_name": UPI_NAME,
            "upi_uri": "",
            "has_static_qr": (BASE / "upi-qr.jpg").exists(),
            "pending_claim": dict(claim) if claim else None,
        }
    lines, subtotal_rupees = merge_lines(rows)
    amounts = bill_amounts(subtotal_rupees)
    unserved = sum(1 for r in rows if r["status"] in ("new", "cooking"))
    return {
        "has_bill": True,
        "restaurant_name": RESTAURANT_NAME,
        "table_no": table_no,
        "customer_name": latest_customer_name(rows),
        "order_ids": [r["id"] for r in rows],
        "lines": lines,
        **amounts,
        "unserved_count": unserved,
        "upi_configured": bool(UPI_ID),
        "upi_id": UPI_ID,
        "upi_name": UPI_NAME,
        "upi_uri": build_upi_uri(table_no, amounts["total_paise"]),
        "has_static_qr": (BASE / "upi-qr.jpg").exists(),
        "pending_claim": dict(claim) if claim else None,
    }


@app.get("/api/static-upi-qr.jpg")
def static_upi_qr():
    qr_path = BASE / "upi-qr.jpg"
    if not qr_path.exists():
        raise HTTPException(404, "Static UPI QR available nahi hai.")
    return FileResponse(qr_path, media_type="image/jpeg")


@app.get("/api/table/upi-qr.svg")
def customer_upi_qr(table_no: int, token: str):
    verify_table(table_no, token)
    if not UPI_ID:
        raise HTTPException(400, "UPI QR abhi configure nahi hai. Staff se baat karein.")
    with db() as con:
        rows = con.execute(
            "SELECT * FROM orders WHERE table_no = ? AND paid = 0 AND status != 'cancelled' ORDER BY id",
            (table_no,),
        ).fetchall()
    if not rows:
        raise HTTPException(400, "Is table par abhi koi unpaid order nahi hai.")
    _, subtotal_rupees = merge_lines(rows)
    amounts = bill_amounts(subtotal_rupees)
    uri = build_upi_uri(table_no, amounts["total_paise"])
    img = qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    return Response(
        buf.getvalue(),
        media_type="image/svg+xml",
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/table/payment-claim")
async def create_payment_claim(data: PaymentClaim):
    verify_table(data.table_no, data.token)
    if data.method == "upi" and not UPI_ID:
        raise HTTPException(400, "UPI abhi configure nahi hai. Cash ya Card select karein.")
    utr = clean_utr(data.utr) if data.method == "upi" else ""
    with db() as con:
        rows = con.execute(
            "SELECT * FROM orders WHERE table_no = ? AND paid = 0 AND status != 'cancelled' ORDER BY id",
            (data.table_no,),
        ).fetchall()
        if not rows:
            raise HTTPException(400, "Is table par abhi koi unpaid order nahi hai.")
        order_ids = [r["id"] for r in rows]
        _, subtotal_rupees = merge_lines(rows)
        amounts = bill_amounts(subtotal_rupees)
        order_ids_json = json.dumps(order_ids)
        dup = con.execute(
            """SELECT id FROM payment_claims
               WHERE table_no = ? AND status = 'pending'
                 AND order_ids = ? AND amount_paise = ? AND method = ?
               LIMIT 1""",
            (data.table_no, order_ids_json, amounts["total_paise"], data.method),
        ).fetchone()
        if dup is not None:
            raise HTTPException(429, "Payment request pehle hi bhej di gayi hai. Staff verify kar rahe hain.")
        cur = con.execute(
            """INSERT INTO payment_claims (table_no, order_ids, amount_paise, method, utr)
               VALUES (?, ?, ?, ?, ?)""",
            (data.table_no, order_ids_json, amounts["total_paise"], data.method, utr),
        )
        claim_id = cur.lastrowid
    await hub.broadcast(
        "payment_claim",
        {
            "claim_id": claim_id,
            "table_no": data.table_no,
            "amount_paise": amounts["total_paise"],
            "method": data.method,
            "utr": utr,
        },
        roles=("owner",),
    )
    return {
        "claim_id": claim_id,
        "status": "pending",
        "amount_paise": amounts["total_paise"],
        "method": data.method,
        "utr": utr,
    }


@app.post("/api/feedback")
async def create_feedback(data: Feedback):
    verify_table(data.table_no, data.token)
    phone = clean_phone(data.phone)
    comment = data.comment.strip()
    is_low = data.rating <= 3
    status = "open" if is_low else "resolved"
    with db() as con:
        recent = con.execute(
            """SELECT id FROM feedback
               WHERE table_no = ? AND created_at >= datetime('now', 'localtime', '-60 seconds')
               LIMIT 1""",
            (data.table_no,),
        ).fetchone()
        if recent is not None:
            raise HTTPException(429, "Aapka feedback mil chuka hai. Dhanyavaad!")
        cur = con.execute(
            """INSERT INTO feedback (table_no, rating, comment, customer_phone, status)
               VALUES (?, ?, ?, ?, ?)""",
            (data.table_no, data.rating, comment, phone, status),
        )
        fb_id = cur.lastrowid
    await hub.broadcast(
        "feedback_alert",
        {"feedback_id": fb_id, "table_no": data.table_no, "rating": data.rating, "is_low": is_low},
        roles=("owner",),
    )
    return {
        "id": fb_id,
        "rating": data.rating,
        "is_low": is_low,
        "google_review_url": GOOGLE_REVIEW_URL if not is_low else "",
    }


# --- Kitchen & Staff API ---------------------------------------------------
@app.get("/api/orders")
def open_orders(request: Request):
    require(request, ("kitchen", "owner"))
    with db() as con:
        rows = con.execute(
            "SELECT * FROM orders WHERE status IN ('new', 'cooking') ORDER BY id"
        ).fetchall()
    return [{**dict(r), "items": json.loads(r["items"])} for r in rows]


@app.post("/api/orders/{order_id}/advance")
async def advance_order(order_id: int, request: Request):
    require(request, ("kitchen", "owner"))
    nxt = {"new": "cooking", "cooking": "served"}
    with db() as con:
        row = con.execute("SELECT status FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Order nahi mila")
        if row["status"] not in nxt:
            raise HTTPException(400, "Order cancel ho chuka hai ya pehle hi serve ho chuka hai")
        new_status = nxt[row["status"]]
        con.execute("UPDATE orders SET status = ? WHERE id = ?", (new_status, order_id))
    await hub.broadcast("order_updated", {"order_id": order_id, "status": new_status})
    return {"status": new_status}


@app.post("/api/orders/{order_id}/cancel")
async def cancel_order(order_id: int, request: Request, data: CancelOrder | None = None):
    require(request, ("kitchen", "owner"))
    role = request.session.get("role")
    reason = (data.reason if data else "").strip()
    invalidated_claims = 0
    con = sqlite3.connect(DB, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT table_no, status, paid FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            con.execute("ROLLBACK")
            raise HTTPException(404, "Order nahi mila")
        if row["paid"]:
            con.execute("ROLLBACK")
            raise HTTPException(409, "Order pehle hi paid ho chuka hai, cancel nahi ho sakta.")
        if row["status"] == "cancelled":
            con.execute("ROLLBACK")
            raise HTTPException(409, "Order pehle hi cancel ho chuka hai.")
        if role != "owner" and row["status"] not in ("new", "cooking"):
            con.execute("ROLLBACK")
            raise HTTPException(403, "Served order sirf owner cancel kar sakte hain.")
        con.execute(
            "UPDATE orders SET status = 'cancelled', cancel_reason = ? WHERE id = ?",
            (reason, order_id),
        )
        # Invalidate any pending payment claims containing this cancelled order
        pending = con.execute(
            "SELECT id, order_ids FROM payment_claims WHERE table_no = ? AND status = 'pending'",
            (row["table_no"],),
        ).fetchall()
        for p in pending:
            if order_id in json.loads(p["order_ids"]):
                con.execute("UPDATE payment_claims SET status = 'rejected' WHERE id = ?", (p["id"],))
                invalidated_claims += 1
        con.execute("COMMIT")
    except HTTPException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    except Exception:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()
    await hub.broadcast("order_updated", {"order_id": order_id, "status": "cancelled"})
    if invalidated_claims:
        await hub.broadcast("payment_claim_updated", {"order_id": order_id}, roles=("owner",))
    return {"order_id": order_id, "status": "cancelled"}


@app.get("/api/waiter-calls")
def open_waiter_calls(request: Request):
    require(request, ("kitchen", "owner"))
    with db() as con:
        rows = con.execute(
            "SELECT id, table_no, reason, created_at FROM waiter_calls WHERE status = 'open' ORDER BY id"
        ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/waiter-calls/{call_id}/done")
async def done_waiter_call(call_id: int, request: Request):
    require(request, ("kitchen", "owner"))
    with db() as con:
        cur = con.execute(
            "UPDATE waiter_calls SET status = 'done' WHERE id = ? AND status = 'open'",
            (call_id,),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Call nahi mili ya pehle hi attend ho chuki hai")
    await hub.broadcast("waiter_call_done", {"call_id": call_id})
    return {"ok": True}


# --- Owner API -------------------------------------------------------------
@app.get("/api/owner/menu")
def owner_menu(request: Request):
    require(request, ("owner",))
    with db() as con:
        rows = con.execute(
            "SELECT id, name, price, available, category, is_veg, half_price, image_url FROM menu ORDER BY id"
        ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/owner/menu/{dish_id}/toggle")
async def toggle_dish(dish_id: int, request: Request):
    require(request, ("owner",))
    with db() as con:
        cur = con.execute("UPDATE menu SET available = 1 - available WHERE id = ?", (dish_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, "Dish nahi mili")
        row = con.execute("SELECT available FROM menu WHERE id = ?", (dish_id,)).fetchone()
        available = row["available"]
    await hub.broadcast("menu_updated", {"dish_id": dish_id, "available": available}, roles=("owner",))
    return {"available": available}


@app.post("/api/owner/menu")
async def add_dish(data: DishInput, request: Request):
    require(request, ("owner",))
    name = data.name.strip()
    if not name:
        raise HTTPException(400, "Dish ka naam zaroori hai.")
    category = clean_category(data.category)
    is_veg = 1 if data.is_veg else 0
    half_price = data.half_price
    with db() as con:
        cur = con.execute(
            "INSERT INTO menu (name, price, available, category, is_veg, half_price) VALUES (?, ?, 1, ?, ?, ?)",
            (name, data.price, category, is_veg, half_price),
        )
        dish_id = cur.lastrowid
    await hub.broadcast("menu_updated", {"dish_id": dish_id}, roles=("owner",))
    return {
        "id": dish_id, "name": name, "price": data.price,
        "available": 1, "category": category, "is_veg": is_veg, "half_price": half_price, "image_url": "",
    }


@app.put("/api/owner/menu/{dish_id}")
async def update_dish(dish_id: int, data: DishInput, request: Request):
    require(request, ("owner",))
    name = data.name.strip()
    if not name:
        raise HTTPException(400, "Dish ka naam zaroori hai.")
    category = clean_category(data.category)
    is_veg = 1 if data.is_veg else 0
    half_price = data.half_price
    with db() as con:
        cur = con.execute(
            "UPDATE menu SET name = ?, price = ?, category = ?, is_veg = ?, half_price = ? WHERE id = ?",
            (name, data.price, category, is_veg, half_price, dish_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Dish nahi mili")
        row = con.execute(
            "SELECT id, name, price, available, category, is_veg, half_price, image_url FROM menu WHERE id = ?",
            (dish_id,),
        ).fetchone()
    await hub.broadcast("menu_updated", {"dish_id": dish_id}, roles=("owner",))
    return dict(row)


@app.post("/api/owner/menu/{dish_id}/image")
async def upload_dish_image(dish_id: int, data: DishImageUpload, request: Request):
    require(request, ("owner",))
    raw, ext = decode_and_validate_image(data.data_url)
    with db() as con:
        row = con.execute("SELECT image_url FROM menu WHERE id = ?", (dish_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Dish nahi mili")
        old_url = row["image_url"] or ""
        filename = f"dish-{dish_id}-{secrets.token_hex(6)}.{ext}"
        dest = upload_dir() / filename
        dest.write_bytes(raw)
        new_url = f"/api/menu-images/{filename}"
        con.execute("UPDATE menu SET image_url = ? WHERE id = ?", (new_url, dish_id))
    delete_dish_image_file(old_url)
    await hub.broadcast("menu_updated", {"dish_id": dish_id}, roles=("owner",))
    return {"id": dish_id, "image_url": new_url}


@app.delete("/api/owner/menu/{dish_id}/image")
async def remove_dish_image(dish_id: int, request: Request):
    require(request, ("owner",))
    with db() as con:
        row = con.execute("SELECT image_url FROM menu WHERE id = ?", (dish_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Dish nahi mili")
        old_url = row["image_url"] or ""
        con.execute("UPDATE menu SET image_url = '' WHERE id = ?", (dish_id,))
    delete_dish_image_file(old_url)
    await hub.broadcast("menu_updated", {"dish_id": dish_id}, roles=("owner",))
    return {"ok": True}


@app.delete("/api/owner/menu/{dish_id}")
async def delete_dish(dish_id: int, request: Request):
    require(request, ("owner",))
    with db() as con:
        row = con.execute("SELECT image_url FROM menu WHERE id = ?", (dish_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Dish nahi mili")
        old_url = row["image_url"] or ""
        con.execute("DELETE FROM menu WHERE id = ?", (dish_id,))
    delete_dish_image_file(old_url)
    await hub.broadcast("menu_updated", {"dish_id": dish_id}, roles=("owner",))
    return {"ok": True}


@app.get("/api/owner/summary")
def owner_summary(request: Request):
    require(request, ("owner",))
    with db() as con:
        order_row = con.execute(
            "SELECT COUNT(*) AS orders FROM orders WHERE status != 'cancelled' AND date(created_at) = date('now', 'localtime')"
        ).fetchone()
        bill_row = con.execute(
            """SELECT COUNT(*) AS bills,
                      COALESCE(SUM(total_paise), 0) AS sale_paise,
                      COALESCE(SUM(cgst_paise + sgst_paise), 0) AS gst_paise
               FROM bills WHERE date(created_at) = date('now', 'localtime')"""
        ).fetchone()
    return {
        "orders": order_row["orders"],
        "bills": bill_row["bills"],
        "sale_paise": bill_row["sale_paise"],
        "gst_paise": bill_row["gst_paise"],
        "gst_percent": GST_PERCENT,
        "upi_configured": bool(UPI_ID),
        "tables": TABLES,
    }


@app.get("/api/owner/claims")
def owner_claims(request: Request):
    require(request, ("owner",))
    with db() as con:
        rows = con.execute(
            """SELECT id, table_no, order_ids, amount_paise, method, utr, status, created_at
               FROM payment_claims WHERE status = 'pending' ORDER BY id"""
        ).fetchall()
        out = []
        for r in rows:
            current_rows = con.execute(
                "SELECT id, total FROM orders WHERE table_no = ? AND paid = 0 AND status != 'cancelled' ORDER BY id",
                (r["table_no"],),
            ).fetchall()
            current_ids = [cr["id"] for cr in current_rows]
            claimed_ids = json.loads(r["order_ids"])
            out.append(
                {
                    "id": r["id"],
                    "table_no": r["table_no"],
                    "order_ids": claimed_ids,
                    "amount_paise": r["amount_paise"],
                    "method": r["method"],
                    "utr": r["utr"],
                    "status": r["status"],
                    "created_at": r["created_at"],
                    "has_extra_orders": any(cid not in claimed_ids for cid in current_ids),
                }
            )
    return out


@app.post("/api/owner/claims/{claim_id}/verify")
async def verify_claim(claim_id: int, request: Request):
    require(request, ("owner",))
    con = sqlite3.connect(DB, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute("BEGIN IMMEDIATE")
        claim = con.execute(
            "SELECT * FROM payment_claims WHERE id = ?",
            (claim_id,),
        ).fetchone()
        if claim is None:
            con.execute("ROLLBACK")
            raise HTTPException(404, "Payment request nahi mili.")
        if claim["status"] != "pending":
            con.execute("ROLLBACK")
            raise HTTPException(409, "Yeh payment request pehle hi process ho chuki hai.")
        order_ids = list(dict.fromkeys(json.loads(claim["order_ids"])))
        table_no = claim["table_no"]
        new_bill_id = settle_orders_tx(
            con,
            table_no,
            order_ids,
            claim["method"],
            utr=claim["utr"],
            claim_id=claim_id,
            expected_paise=claim["amount_paise"],
        )
        con.execute("COMMIT")
    except HTTPException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    except Exception:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()
    await hub.broadcast("bill_paid", {"table_no": table_no, "bill_id": new_bill_id}, roles=("owner",))
    await hub.broadcast("payment_claim_updated", {"claim_id": claim_id, "status": "verified"}, roles=("owner",))
    return {"bill_id": new_bill_id, "bill_no": bill_no(new_bill_id)}


@app.post("/api/owner/claims/{claim_id}/reject")
async def reject_claim(claim_id: int, request: Request):
    require(request, ("owner",))
    with db() as con:
        cur = con.execute(
            "UPDATE payment_claims SET status = 'rejected' WHERE id = ? AND status = 'pending'",
            (claim_id,),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Request nahi mili ya pehle hi process ho chuki hai.")
    await hub.broadcast("payment_claim_updated", {"claim_id": claim_id, "status": "rejected"}, roles=("owner",))
    return {"ok": True}


@app.get("/api/owner/tables")
def owner_tables(request: Request):
    require(request, ("owner",))
    with db() as con:
        rows = con.execute(
            "SELECT * FROM orders WHERE paid = 0 AND status != 'cancelled' ORDER BY table_no, id"
        ).fetchall()
    grouped: dict[int, list] = {}
    for row in rows:
        grouped.setdefault(row["table_no"], []).append(row)
    result = []
    for table_no, t_rows in grouped.items():
        lines, subtotal_rupees = merge_lines(t_rows)
        unserved = sum(1 for r in t_rows if r["status"] in ("new", "cooking"))
        result.append(
            {
                "table_no": table_no,
                "customer_name": latest_customer_name(t_rows),
                "order_ids": [r["id"] for r in t_rows],
                "orders": [
                    {"id": r["id"], "status": r["status"], "total": int(r["total"])}
                    for r in t_rows
                ],
                "order_count": len(t_rows),
                "unserved_count": unserved,
                "lines": lines,
                **bill_amounts(subtotal_rupees),
            }
        )
    return result


@app.post("/api/owner/tables/{table_no}/transfer")
async def transfer_table(table_no: int, data: TransferTable, request: Request):
    require(request, ("owner",))
    to_table = data.to_table
    if not 1 <= to_table <= TABLES:
        raise HTTPException(400, f"Target table 1 se {TABLES} ke beech hona chahiye.")
    if to_table == table_no:
        raise HTTPException(400, "Wahi table select kiya hai.")
    con = sqlite3.connect(DB, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute("BEGIN IMMEDIATE")
        cur = con.execute(
            "UPDATE orders SET table_no = ? WHERE table_no = ? AND paid = 0 AND status != 'cancelled'",
            (to_table, table_no),
        )
        moved = cur.rowcount
        if moved == 0:
            con.execute("ROLLBACK")
            raise HTTPException(404, "Is table par koi unpaid order nahi hai.")
        # Reject pending payment claims on source/destination because their bill changed
        inv = con.execute(
            "UPDATE payment_claims SET status = 'rejected' WHERE status = 'pending' AND table_no IN (?, ?)",
            (table_no, to_table),
        ).rowcount
        con.execute("COMMIT")
    except HTTPException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    except Exception:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()
    await hub.broadcast("order_updated", {"from_table": table_no, "to_table": to_table})
    if inv:
        await hub.broadcast("payment_claim_updated", {"from_table": table_no, "to_table": to_table}, roles=("owner",))
    return {"moved": moved, "from_table": table_no, "to_table": to_table}


@app.post("/api/owner/tables/{table_no}/pay")
async def pay_table(table_no: int, data: Pay, request: Request):
    require(request, ("owner",))
    order_ids = list(dict.fromkeys(data.order_ids))
    con = sqlite3.connect(DB, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute("BEGIN IMMEDIATE")
        new_bill_id = settle_orders_tx(
            con,
            table_no,
            order_ids,
            data.method,
            discount_type=data.discount_type,
            discount_value=data.discount_value,
        )
        con.execute("COMMIT")
    except HTTPException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    except Exception:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()
    await hub.broadcast("bill_paid", {"table_no": table_no, "bill_id": new_bill_id}, roles=("owner",))
    await hub.broadcast("payment_claim_updated", {"table_no": table_no}, roles=("owner",))
    return {"bill_id": new_bill_id, "bill_no": bill_no(new_bill_id)}


@app.get("/api/owner/bills")
def owner_bills(request: Request):
    require(request, ("owner",))
    with db() as con:
        rows = con.execute(
            """SELECT id, table_no, total_paise, method, utr, customer_name, created_at
               FROM bills
               WHERE date(created_at) = date('now', 'localtime')
               ORDER BY id DESC"""
        ).fetchall()
    return [{**dict(r), "bill_no": bill_no(r["id"])} for r in rows]


@app.get("/api/owner/bills/{bill_id}")
def get_bill(bill_id: int, request: Request):
    require(request, ("owner",))
    with db() as con:
        row = con.execute("SELECT * FROM bills WHERE id = ?", (bill_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Bill nahi mila")
    return {
        "id": row["id"],
        "bill_no": bill_no(row["id"]),
        "title": bill_title(row["gst_percent"]),
        "restaurant_name": RESTAURANT_NAME,
        "gstin": GSTIN,
        "table_no": row["table_no"],
        "lines": json.loads(row["lines"]),
        "subtotal_paise": row["subtotal_paise"],
        "discount_paise": row["discount_paise"] or 0,
        "cgst_paise": row["cgst_paise"],
        "sgst_paise": row["sgst_paise"],
        "total_paise": row["total_paise"],
        "gst_percent": row["gst_percent"],
        "method": row["method"],
        "utr": row["utr"],
        "customer_name": row["customer_name"] or "",
        "created_at": row["created_at"],
    }


@app.get("/api/owner/feedback")
def owner_feedback(request: Request):
    require(request, ("owner",))
    with db() as con:
        stats = con.execute(
            """SELECT COUNT(*) AS total,
                      AVG(rating) AS avg_rating,
                      SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END) AS open_alerts
               FROM feedback"""
        ).fetchone()
        rows = con.execute(
            """SELECT id, table_no, rating, comment, customer_phone, status, created_at
               FROM feedback
               ORDER BY CASE WHEN status = 'open' THEN 0 ELSE 1 END, id DESC
               LIMIT 20"""
        ).fetchall()
    return {
        "total": stats["total"] or 0,
        "avg_rating": round(float(stats["avg_rating"]), 1) if stats["avg_rating"] is not None else None,
        "open_alerts": stats["open_alerts"] or 0,
        "google_review_configured": bool(GOOGLE_REVIEW_URL),
        "items": [dict(r) for r in rows],
    }


@app.post("/api/owner/feedback/{feedback_id}/resolve")
async def resolve_feedback(feedback_id: int, request: Request):
    require(request, ("owner",))
    with db() as con:
        cur = con.execute(
            "UPDATE feedback SET status = 'resolved' WHERE id = ? AND status = 'open'",
            (feedback_id,),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Feedback nahi mila ya pehle hi resolve ho chuka hai.")
    await hub.broadcast("feedback_updated", {"feedback_id": feedback_id}, roles=("owner",))
    return {"ok": True}


@app.get("/api/owner/report")
def owner_report(request: Request, days: int = 1):
    require(request, ("owner",))
    if days not in (1, 7, 30):
        raise HTTPException(400, "days sirf 1, 7, ya 30 ho sakta hai.")
    offset = f"-{days - 1} days"
    with db() as con:
        bill_rows = con.execute(
            """SELECT id, lines, subtotal_paise, cgst_paise, sgst_paise, total_paise, method, created_at
               FROM bills
               WHERE date(created_at) >= date('now', 'localtime', ?)
               ORDER BY id DESC""",
            (offset,),
        ).fetchall()
        order_stats = con.execute(
            """SELECT
                   SUM(CASE WHEN status != 'cancelled' THEN 1 ELSE 0 END) AS orders,
                   SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END) AS cancelled
               FROM orders
               WHERE date(created_at) >= date('now', 'localtime', ?)""",
            (offset,),
        ).fetchone()
    by_method = {
        "cash": {"count": 0, "total_paise": 0},
        "upi": {"count": 0, "total_paise": 0},
        "card": {"count": 0, "total_paise": 0},
    }
    daily: dict[str, dict] = {}
    dishes: dict[str, dict] = {}
    subtotal_paise = 0
    gst_paise = 0
    total_paise = 0

    for b in bill_rows:
        subtotal_paise += int(b["subtotal_paise"])
        gst_paise += int(b["cgst_paise"]) + int(b["sgst_paise"])
        total_paise += int(b["total_paise"])
        m = b["method"] if b["method"] in by_method else "cash"
        by_method[m]["count"] += 1
        by_method[m]["total_paise"] += int(b["total_paise"])
        day = str(b["created_at"])[:10]
        if day not in daily:
            daily[day] = {"date": day, "bills": 0, "sale_paise": 0}
        daily[day]["bills"] += 1
        daily[day]["sale_paise"] += int(b["total_paise"])
        for line in json.loads(b["lines"]):
            nm = str(line.get("name", ""))
            if not nm:
                continue
            if nm not in dishes:
                dishes[nm] = {"name": nm, "qty": 0, "revenue_rupees": 0}
            dishes[nm]["qty"] += int(line.get("qty", 0))
            dishes[nm]["revenue_rupees"] += int(line.get("amount", 0))

    top_dishes = sorted(dishes.values(), key=lambda x: (-x["qty"], -x["revenue_rupees"]))[:8]
    daily_list = sorted(daily.values(), key=lambda x: x["date"], reverse=True)
    return {
        "days": days,
        "orders": order_stats["orders"] or 0,
        "cancelled_orders": order_stats["cancelled"] or 0,
        "bills": len(bill_rows),
        "subtotal_paise": subtotal_paise,
        "gst_paise": gst_paise,
        "total_paise": total_paise,
        "by_method": by_method,
        "top_dishes": top_dishes,
        "daily": daily_list,
    }


@app.get("/api/owner/report/csv")
def owner_report_csv(request: Request, days: int = 1):
    require(request, ("owner",))
    if days not in (1, 7, 30):
        raise HTTPException(400, "days sirf 1, 7, ya 30 ho sakta hai.")
    offset = f"-{days - 1} days"
    with db() as con:
        rows = con.execute(
            """SELECT id, table_no, customer_name, method, utr, subtotal_paise, discount_paise, cgst_paise, sgst_paise, total_paise, lines, created_at
               FROM bills
               WHERE date(created_at) >= date('now', 'localtime', ?)
               ORDER BY id DESC""",
            (offset,),
        ).fetchall()
    buf = io.StringIO()
    buf.write("\ufeff")  # UTF-8 BOM so Excel displays Hindi names properly
    writer = csv.writer(buf)
    writer.writerow([
        "Bill No", "Date Time", "Table", "Guest Name", "Payment",
        "UTR", "Subtotal (Rs)", "Discount (Rs)", "CGST (Rs)", "SGST (Rs)", "Total (Rs)", "Items",
    ])
    for r in rows:
        items_str = "; ".join(f"{l.get('qty', 1)}x {l.get('name', '')}" for l in json.loads(r["lines"]))
        writer.writerow([
            bill_no(r["id"]),
            csv_safe(r["created_at"]),
            r["table_no"],
            csv_safe(r["customer_name"] or ""),
            r["method"].upper(),
            csv_safe(r["utr"] or ""),
            format_paise_plain(int(r["subtotal_paise"])),
            format_paise_plain(int(r["discount_paise"] or 0)),
            format_paise_plain(int(r["cgst_paise"])),
            format_paise_plain(int(r["sgst_paise"])),
            format_paise_plain(int(r["total_paise"])),
            csv_safe(items_str),
        ])
    filename = f"apna-restaurant-bills-{days}d.csv"
    return Response(
        buf.getvalue().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/owner/qr/{table_no}.svg")
def table_qr(table_no: int, request: Request):
    require(request, ("owner",))
    if not 1 <= table_no <= TABLES:
        raise HTTPException(404, "Aisa table nahi hai")
    url = f"{request.base_url}?table={table_no}&t={table_token(table_no)}"
    img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    return Response(buf.getvalue(), media_type="image/svg+xml")
