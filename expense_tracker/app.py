import base64
import csv
import io
import json
import os
import re
import sqlite3
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import httpx
import pytesseract
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DB_PATH = DATA_DIR / "expenses.db"
RECEIPTS_DIR = DATA_DIR / "receipts"
OPTIONS_PATH = DATA_DIR / "options.json"
STATIC_DIR = Path(__file__).parent / "static"

DATA_DIR.mkdir(parents=True, exist_ok=True)
RECEIPTS_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_CATEGORIES = [
    "Gas / Auto",
    "Groceries",
    "Eating Out",
    "Presents",
    "Home / Apartment",
    "Utilities / Bills",
    "Taxes",
    "Investments",
    "Savings",
    "Shopping",
    "Health",
    "Travel",
    "Misc",
]

DEFAULT_ASSETS = [
    "None",
    "2024 RAV4",
    "Zeus (Model Y)",
    "Apartment",
]

DEFAULT_PEOPLE = [
    "Micho",
    "Gigi",
    "Shared",
]

ASSET_ODOMETER_ENTITIES = {
    "2024 RAV4": "sensor.garage_2024_rav4_odometer",
    "Zeus (Model Y)": "sensor.zeus_odometer",
}

app = FastAPI(title="Expense & Receipt Tracker")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            merchant TEXT NOT NULL,
            amount REAL NOT NULL,
            tax REAL DEFAULT 0,
            category TEXT NOT NULL,
            asset TEXT DEFAULT 'None',
            person TEXT NOT NULL,
            notes TEXT DEFAULT '',
            gallons REAL,
            price_per_gallon REAL,
            odometer REAL,
            receipt_filename TEXT,
            ocr_method TEXT DEFAULT 'manual',
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute("CREATE TABLE IF NOT EXISTS custom_categories (name TEXT PRIMARY KEY)")
    cur.execute("CREATE TABLE IF NOT EXISTS custom_assets (name TEXT PRIMARY KEY)")
    cur.execute("CREATE TABLE IF NOT EXISTS custom_people (name TEXT PRIMARY KEY)")
    cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")

    for cat in DEFAULT_CATEGORIES:
        cur.execute("INSERT OR IGNORE INTO custom_categories (name) VALUES (?)", (cat,))
    for asset in DEFAULT_ASSETS:
        cur.execute("INSERT OR IGNORE INTO custom_assets (name) VALUES (?)", (asset,))
    for person in DEFAULT_PEOPLE:
        cur.execute("INSERT OR IGNORE INTO custom_people (name) VALUES (?)", (person,))

    conn.commit()
    conn.close()


init_db()


def load_addon_options() -> dict:
    if OPTIONS_PATH.exists():
        try:
            return json.loads(OPTIONS_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def get_setting(key: str, default: str = "") -> str:
    conn = get_db()
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    conn.close()
    if row and row["value"]:
        return row["value"]
    opts = load_addon_options()
    val = opts.get(key)
    return str(val).strip() if val else default


def set_setting(key: str, value: str) -> None:
    conn = get_db()
    if value:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value.strip()),
        )
    else:
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))
    conn.commit()
    conn.close()


def detect_person_from_request(request: Request) -> str:
    raw = (
        request.headers.get("X-Remote-User-Display-Name")
        or request.headers.get("X-Remote-User-Name")
        or request.headers.get("X-Ingress-User")
        or ""
    ).strip()
    if not raw:
        return "Micho"
    low = raw.lower()
    if "gigi" in low:
        return "Gigi"
    if "micho" in low or "michel" in low:
        return "Micho"
    return raw


async def fetch_ha_odometers() -> dict:
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return {}
    headers = {"Authorization": f"Bearer {token}"}
    out = {}
    async with httpx.AsyncClient(timeout=4.0) as client:
        for asset, ent_id in ASSET_ODOMETER_ENTITIES.items():
            try:
                r = await client.get(f"http://supervisor/core/api/states/{ent_id}", headers=headers)
                if r.status_code == 200:
                    st = r.json().get("state")
                    if st not in (None, "", "unknown", "unavailable"):
                        out[asset] = round(float(st), 1)
            except Exception:
                pass
    return out


def optimize_receipt_image(raw_bytes: bytes) -> bytes:
    img = Image.open(io.BytesIO(raw_bytes))
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    max_dim = 1600
    if max(img.size) > max_dim:
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85, optimize=True)
    return buf.getvalue()


def guess_category_and_asset(text: str) -> tuple[str, str]:
    low = text.lower()
    gas_words = [
        "unleaded", "regular", "premium", "gallon", "gal ", "fuel", "pump",
        "shell", "chevron", "exxon", "mobil", "bp ", "marathon", "sunoco",
        "speedway", "sheetz", "getgo", "circle k", "costco gas", "sam's gas", "valero", "citgo",
    ]
    grocery_words = [
        "grocery", "supermarket", "whole foods", "trader joe", "aldi", "kroger",
        "giant eagle", "heinen", "meijer", "walmart", "target", "costco", "sam's club", "produce",
    ]
    dining_words = [
        "restaurant", "cafe", "coffee", "starbucks", "chipotle", "mcdonald",
        "panera", "diner", "grill", "pizza", "sushi", "bar ", "tip:", "gratuity", "server:",
    ]
    tax_words = ["irs", "tax", "turbotax", "h&r block", "treasury", "property tax"]
    util_words = ["electric", "illuminating", "firstenergy", "water", "gas bill", "at&t", "internet", "rent"]

    if any(w in low for w in gas_words):
        return "Gas / Auto", "2024 RAV4"
    if any(w in low for w in grocery_words):
        return "Groceries", "None"
    if any(w in low for w in dining_words):
        return "Eating Out", "None"
    if any(w in low for w in tax_words):
        return "Taxes", "None"
    if any(w in low for w in util_words):
        return "Utilities / Bills", "Apartment"
    return "Misc", "None"


def parse_ocr_text(text: str) -> dict:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    merchant = ""
    for ln in lines[:5]:
        cleaned = re.sub(r"[^A-Za-z0-9 &'\-\.]", "", ln).strip()
        if len(cleaned) >= 3 and not re.fullmatch(r"[\d\-\/\.\s]+", cleaned):
            merchant = cleaned[:60]
            break

    # Date extraction
    parsed_date = date.today().isoformat()
    date_patterns = [
        r"\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b",
        r"\b(\d{1,2})[-/](\d{1,2})[-/](20\d{2})\b",
        r"\b(\d{1,2})[-/](\d{1,2})[-/](\d{2})\b",
    ]
    for pat in date_patterns:
        m = re.search(pat, text)
        if m:
            g = m.groups()
            try:
                if len(g[0]) == 4:
                    dt = date(int(g[0]), int(g[1]), int(g[2]))
                else:
                    yr = int(g[2])
                    if yr < 100:
                        yr += 2000
                    dt = date(yr, int(g[0]), int(g[1]))
                parsed_date = dt.isoformat()
                break
            except ValueError:
                pass

    # Total amount extraction
    amount = None
    total_patterns = [
        r"(?:grand\s*total|total\s*due|amount\s*due|balance\s*due|total\s*sale|total)\s*[:\$]?\s*\$?\s*(\d{1,5}\.\d{2})",
        r"(?:visa|mastercard|amex|debit|credit|charged)\s*[:\$]?\s*\$?\s*(\d{1,5}\.\d{2})",
    ]
    for pat in total_patterns:
        matches = re.findall(pat, text, flags=re.IGNORECASE)
        if matches:
            amount = float(matches[-1])
            break
    if amount is None:
        all_money = [float(x) for x in re.findall(r"\$?\s*(\d{1,5}\.\d{2})\b", text)]
        if all_money:
            amount = max(all_money)

    # Tax extraction
    tax = 0.0
    tax_m = re.findall(r"(?:sales\s*tax|tax)\s*[:\$]?\s*\$?\s*(\d{1,4}\.\d{2})", text, flags=re.IGNORECASE)
    if tax_m:
        tax = float(tax_m[-1])

    # Fuel extraction
    gallons = None
    gal_m = re.search(r"(\d{1,3}\.\d{2,3})\s*(?:gal|gallons|g)\b", text, flags=re.IGNORECASE)
    if gal_m:
        gallons = round(float(gal_m.group(1)), 3)

    ppg = None
    ppg_m = re.search(r"\$?\s*(\d\.\d{2,3})\s*/?\s*(?:gal|g)\b", text, flags=re.IGNORECASE)
    if ppg_m:
        ppg = round(float(ppg_m.group(1)), 3)
    elif gallons and amount and gallons > 0:
        ppg = round(amount / gallons, 3)

    category, asset = guess_category_and_asset(text)

    return {
        "merchant": merchant,
        "date": parsed_date,
        "amount": round(amount, 2) if amount is not None else None,
        "tax": round(tax, 2),
        "gallons": gallons,
        "price_per_gallon": ppg,
        "category": category,
        "asset": asset,
        "notes": "",
        "ocr_method": "tesseract",
        "raw_text": text[:1200],
    }


async def scan_with_gemini(jpeg_bytes: bytes, api_key: str, model: str, categories: list[str], assets: list[str]) -> dict:
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    prompt = (
        "Extract receipt information into strict JSON with these exact keys: "
        "merchant (string), date (YYYY-MM-DD string, or empty if unreadable), "
        "amount (number, total paid), tax (number, 0 if not shown), "
        "gallons (number or null, only for fuel/gas receipts), "
        "price_per_gallon (number or null, only for fuel/gas receipts), "
        f"category (choose best match from: {', '.join(categories)}), "
        f"asset (choose best match from: {', '.join(assets)} — pick '2024 RAV4' for gasoline/fuel receipts, otherwise 'None' unless clearly tied to an asset), "
        "notes (short 1-line summary of key items or empty string). "
        "Return ONLY raw JSON with no markdown fences."
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
                ]
            }
        ],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
    }
    async with httpx.AsyncClient(timeout=25.0) as client:
        resp = await client.post(url, json=payload)
        resp.raise_for_status()
        data = resp.json()
        raw = data["candidates"][0]["content"]["parts"][0]["text"]
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
        parsed = json.loads(cleaned)
        parsed["ocr_method"] = f"gemini ({model})"
        if not parsed.get("date"):
            parsed["date"] = date.today().isoformat()
        return parsed


@app.get("/", response_class=HTMLResponse)
async def root():
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/manifest.json")
async def manifest():
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")


@app.get("/api/meta")
async def get_meta(request: Request):
    conn = get_db()
    categories = [r["name"] for r in conn.execute("SELECT name FROM custom_categories ORDER BY name").fetchall()]
    assets = [r["name"] for r in conn.execute("SELECT name FROM custom_assets ORDER BY CASE WHEN name='None' THEN 0 ELSE 1 END, name").fetchall()]
    people = [r["name"] for r in conn.execute("SELECT name FROM custom_people ORDER BY name").fetchall()]
    conn.close()

    detected_person = detect_person_from_request(request)
    if detected_person and detected_person not in people:
        people.append(detected_person)

    odometers = await fetch_ha_odometers()
    api_key = get_setting("gemini_api_key", "")
    model = get_setting("gemini_model", "gemini-2.5-flash")

    return {
        "categories": categories,
        "assets": assets,
        "people": people,
        "detected_person": detected_person,
        "odometers": odometers,
        "gemini_configured": bool(api_key),
        "gemini_model": model,
        "today": date.today().isoformat(),
    }


@app.post("/api/meta/{kind}")
async def add_meta_item(kind: str, payload: dict):
    table_map = {
        "categories": "custom_categories",
        "assets": "custom_assets",
        "people": "custom_people",
    }
    if kind not in table_map:
        raise HTTPException(status_code=400, detail="Invalid metadata type")
    name = str(payload.get("name", "")).strip()
    if not name or len(name) > 50:
        raise HTTPException(status_code=400, detail="Name must be 1-50 characters")
    conn = get_db()
    conn.execute(f"INSERT OR IGNORE INTO {table_map[kind]} (name) VALUES (?)", (name,))
    conn.commit()
    conn.close()
    return {"ok": True, "name": name}


@app.get("/api/settings")
async def get_settings_api():
    key = get_setting("gemini_api_key", "")
    model = get_setting("gemini_model", "gemini-2.5-flash")
    masked = f"{key[:4]}…{key[-4:]}" if len(key) >= 10 else ("Configured" if key else "")
    return {"gemini_configured": bool(key), "gemini_key_masked": masked, "gemini_model": model}


@app.post("/api/settings")
async def update_settings_api(payload: dict):
    if "gemini_api_key" in payload:
        set_setting("gemini_api_key", str(payload["gemini_api_key"] or "").strip())
    if "gemini_model" in payload and payload["gemini_model"]:
        set_setting("gemini_model", str(payload["gemini_model"]).strip())
    return await get_settings_api()


@app.post("/api/scan")
async def scan_receipt(file: UploadFile = File(...)):
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty file")
    jpeg_bytes = optimize_receipt_image(raw)

    conn = get_db()
    categories = [r["name"] for r in conn.execute("SELECT name FROM custom_categories ORDER BY name").fetchall()]
    assets = [r["name"] for r in conn.execute("SELECT name FROM custom_assets ORDER BY name").fetchall()]
    conn.close()

    api_key = get_setting("gemini_api_key", "")
    model = get_setting("gemini_model", "gemini-2.5-flash")
    if api_key:
        try:
            result = await scan_with_gemini(jpeg_bytes, api_key, model, categories, assets)
            return result
        except Exception as e:
            # Fall back to offline Tesseract OCR if Gemini fails
            img = Image.open(io.BytesIO(jpeg_bytes))
            text = pytesseract.image_to_string(img)
            parsed = parse_ocr_text(text)
            parsed["warning"] = f"Gemini scan failed ({e}); fell back to offline OCR."
            return parsed

    img = Image.open(io.BytesIO(jpeg_bytes))
    text = pytesseract.image_to_string(img)
    return parse_ocr_text(text)


@app.get("/api/expenses")
async def list_expenses(
    month: Optional[str] = None,
    category: Optional[str] = None,
    person: Optional[str] = None,
    asset: Optional[str] = None,
    q: Optional[str] = None,
):
    clauses = []
    params = []
    if month:
        clauses.append("substr(date, 1, 7) = ?")
        params.append(month)
    if category:
        clauses.append("category = ?")
        params.append(category)
    if person:
        clauses.append("person = ?")
        params.append(person)
    if asset:
        clauses.append("asset = ?")
        params.append(asset)
    if q:
        clauses.append("(merchant LIKE ? OR notes LIKE ? OR category LIKE ? OR asset LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like, like, like])

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = get_db()
    rows = conn.execute(
        f"SELECT * FROM expenses {where} ORDER BY date DESC, id DESC LIMIT 500",
        params,
    ).fetchall()
    conn.close()
    return {"expenses": [dict(r) for r in rows]}


@app.post("/api/expenses")
async def create_expense(
    date_val: str = Form(..., alias="date"),
    merchant: str = Form(...),
    amount: float = Form(...),
    tax: float = Form(0.0),
    category: str = Form(...),
    asset: str = Form("None"),
    person: str = Form("Micho"),
    notes: str = Form(""),
    gallons: Optional[str] = Form(None),
    price_per_gallon: Optional[str] = Form(None),
    odometer: Optional[str] = Form(None),
    ocr_method: str = Form("manual"),
    receipt: Optional[UploadFile] = File(None),
):
    receipt_filename = None
    if receipt and receipt.filename:
        raw = await receipt.read()
        if raw:
            jpeg_bytes = optimize_receipt_image(raw)
            receipt_filename = f"{uuid.uuid4().hex}.jpg"
            (RECEIPTS_DIR / receipt_filename).write_bytes(jpeg_bytes)

    def to_float(v: Optional[str]) -> Optional[float]:
        if v is None or str(v).strip() == "":
            return None
        return float(v)

    gal_f = to_float(gallons)
    ppg_f = to_float(price_per_gallon)
    odo_f = to_float(odometer)
    if gal_f and ppg_f is None and gal_f > 0:
        ppg_f = round(amount / gal_f, 3)

    conn = get_db()
    cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO custom_categories (name) VALUES (?)", (category.strip(),))
    cur.execute("INSERT OR IGNORE INTO custom_assets (name) VALUES (?)", (asset.strip() or "None",))
    cur.execute("INSERT OR IGNORE INTO custom_people (name) VALUES (?)", (person.strip() or "Micho",))
    cur.execute(
        """
        INSERT INTO expenses (
            date, merchant, amount, tax, category, asset, person, notes,
            gallons, price_per_gallon, odometer, receipt_filename, ocr_method, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            date_val.strip(),
            merchant.strip(),
            round(float(amount), 2),
            round(float(tax or 0), 2),
            category.strip(),
            asset.strip() or "None",
            person.strip() or "Micho",
            notes.strip(),
            gal_f,
            ppg_f,
            odo_f,
            receipt_filename,
            ocr_method,
            datetime.utcnow().isoformat(),
        ),
    )
    new_id = cur.lastrowid
    conn.commit()
    row = conn.execute("SELECT * FROM expenses WHERE id = ?", (new_id,)).fetchone()
    conn.close()
    return {"expense": dict(row)}


@app.delete("/api/expenses/{expense_id}")
async def delete_expense(expense_id: int):
    conn = get_db()
    row = conn.execute("SELECT receipt_filename FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Expense not found")
    if row["receipt_filename"]:
        f = RECEIPTS_DIR / row["receipt_filename"]
        if f.exists():
            f.unlink()
    conn.execute("DELETE FROM expenses WHERE id = ?", (expense_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.get("/api/receipts/{filename}")
async def get_receipt(filename: str):
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")
    path = RECEIPTS_DIR / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail="Receipt not found")
    return FileResponse(path, media_type="image/jpeg")


@app.get("/api/summary")
async def get_summary(month: Optional[str] = None):
    conn = get_db()
    where = "WHERE substr(date, 1, 7) = ?" if month else ""
    params = [month] if month else []

    total_row = conn.execute(
        f"SELECT COALESCE(SUM(amount), 0) AS total, COALESCE(SUM(tax), 0) AS tax, COUNT(*) AS count FROM expenses {where}",
        params,
    ).fetchone()

    cur_month = date.today().strftime("%Y-%m")
    this_month_row = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS total, COUNT(*) AS count FROM expenses WHERE substr(date, 1, 7) = ?",
        (cur_month,),
    ).fetchone()

    by_category = [
        dict(r)
        for r in conn.execute(
            f"SELECT category AS label, ROUND(SUM(amount), 2) AS total, COUNT(*) AS count FROM expenses {where} GROUP BY category ORDER BY total DESC",
            params,
        ).fetchall()
    ]
    by_person = [
        dict(r)
        for r in conn.execute(
            f"SELECT person AS label, ROUND(SUM(amount), 2) AS total, COUNT(*) AS count FROM expenses {where} GROUP BY person ORDER BY total DESC",
            params,
        ).fetchall()
    ]
    by_asset = [
        dict(r)
        for r in conn.execute(
            f"SELECT asset AS label, ROUND(SUM(amount), 2) AS total, COUNT(*) AS count FROM expenses {where} GROUP BY asset ORDER BY total DESC",
            params,
        ).fetchall()
    ]
    months = [
        r["m"]
        for r in conn.execute("SELECT DISTINCT substr(date, 1, 7) AS m FROM expenses ORDER BY m DESC").fetchall()
    ]

    # Vehicle fuel stats (RAV4 or any asset with gallons logged)
    fuel_rows = conn.execute(
        """
        SELECT asset, date, amount, gallons, price_per_gallon, odometer
        FROM expenses
        WHERE gallons IS NOT NULL AND gallons > 0
        ORDER BY asset, date ASC, id ASC
        """
    ).fetchall()
    fuel_stats = {}
    for r in fuel_rows:
        a = r["asset"]
        s = fuel_stats.setdefault(a, {"fillups": 0, "total_spend": 0.0, "total_gallons": 0.0, "odos": []})
        s["fillups"] += 1
        s["total_spend"] += r["amount"]
        s["total_gallons"] += r["gallons"]
        if r["odometer"] is not None:
            s["odos"].append((r["odometer"], r["gallons"]))
    fuel_summary = []
    for a, s in fuel_stats.items():
        avg_ppg = round(s["total_spend"] / s["total_gallons"], 2) if s["total_gallons"] > 0 else None
        avg_mpg = None
        if len(s["odos"]) >= 2:
            miles = s["odos"][-1][0] - s["odos"][0][0]
            gals = sum(g for _, g in s["odos"][1:])
            if miles > 0 and gals > 0:
                avg_mpg = round(miles / gals, 1)
        fuel_summary.append(
            {
                "asset": a,
                "fillups": s["fillups"],
                "total_spend": round(s["total_spend"], 2),
                "total_gallons": round(s["total_gallons"], 2),
                "avg_ppg": avg_ppg,
                "avg_mpg": avg_mpg,
            }
        )

    conn.close()
    return {
        "total": round(total_row["total"], 2),
        "tax": round(total_row["tax"], 2),
        "count": total_row["count"],
        "this_month_total": round(this_month_row["total"], 2),
        "this_month_count": this_month_row["count"],
        "by_category": by_category,
        "by_person": by_person,
        "by_asset": by_asset,
        "months": months,
        "fuel_summary": fuel_summary,
    }


@app.get("/api/export.csv")
async def export_csv(
    month: Optional[str] = None,
    category: Optional[str] = None,
    person: Optional[str] = None,
    asset: Optional[str] = None,
):
    data = await list_expenses(month=month, category=category, person=person, asset=asset)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["ID", "Date", "Merchant", "Amount", "Tax", "Category", "Linked Asset", "Person", "Gallons", "Price/Gal", "Odometer", "Notes", "OCR Method"]
    )
    for e in data["expenses"]:
        writer.writerow(
            [
                e["id"], e["date"], e["merchant"], e["amount"], e["tax"],
                e["category"], e["asset"], e["person"], e["gallons"] or "",
                e["price_per_gallon"] or "", e["odometer"] or "", e["notes"], e["ocr_method"],
            ]
        )
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=expenses.csv"},
    )
