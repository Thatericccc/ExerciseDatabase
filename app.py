"""
Exercise Database Selector — Streamlit version
--------------------------------------------------------
- Exercise library stored in a Google Sheet, so it survives app restarts
  and redeploys (e.g. on Streamlit Community Cloud) and is shared by
  everyone using this deployment.
- Anyone can browse, search, filter, tick exercises, set reps, copy the
  final list as text, and add/edit/remove exercises from the sidebar.

Setup (one-time):
    1. Create a Google Sheet. Add a header row to its first worksheet
       (default name "Sheet1") with exactly these columns:
       id | name | category | pattern | regression | progression | equipment | image | tags
       (the "image" column is new — if your Sheet predates it, the app adds
       it automatically the next time it saves.)
    2. Create a Google Cloud service account with Sheets API access,
       download its JSON key.
    3. Share the Google Sheet with the service account's email (found as
       "client_email" inside the downloaded JSON key) — give it Editor access.
    4. Set SPREADSHEET_URL below to your Sheet's URL.
    5. Provide the credentials one of two ways, depending on where you run
       this:

       LOCAL development:
           Save the downloaded JSON key file as service_account.json,
           directly in this same folder, right next to app.py. No
           .streamlit folder needed.

       STREAMLIT COMMUNITY CLOUD:
           Local files aren't available on Streamlit Cloud, so instead go
           to your deployed app → Settings → Secrets, and paste in a
           [gcp_service_account] section with the same fields as the JSON
           key file, e.g.:

               [gcp_service_account]
               type = "service_account"
               project_id = "your-project-id"
               private_key_id = "..."
               private_key = "-----BEGIN PRIVATE KEY-----\\n...\\n-----END PRIVATE KEY-----\\n"
               client_email = "your-service-account@your-project.iam.gserviceaccount.com"
               client_id = "..."
               auth_uri = "https://accounts.google.com/o/oauth2/auth"
               token_uri = "https://oauth2.googleapis.com/token"
               auth_provider_x509_cert_url = "https://www.googleapis.com/oauth2/v1/certs"
               client_x509_cert_url = "https://www.googleapis.com/robot/v1/metadata/x509/your-service-account%40your-project.iam.gserviceaccount.com"

           The app checks for this Streamlit secret first, and only falls
           back to the local service_account.json file if it isn't found
           — so the same app.py works in both places unchanged.

Images:
    - Exercise photos are shrunk to a small JPEG and stored as text inside
      the Sheet's "image" column (Google Sheets cells hold at most 50,000
      characters, so images are compressed to fit).

Shareable PDF links:
    - "Create PDF link & QR code" (Selected panel) logs the current selection
      as a row in a worksheet called "Plans" (created automatically) with a
      link and an expiry time. The QR code encodes that link.
    - Opening the link shows a page with one big "Download PDF" button; the
      PDF (names, reps and photos) is built when the page opens.
    - Expired rows are deleted from "Plans" whenever a new link is created.

Run locally:
    pip install -r requirements.txt
    streamlit run app.py
"""

import base64
import json
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import gspread
import pandas as pd
import qrcode
import streamlit as st
from fpdf import FPDF
from PIL import Image, ImageOps

# --- Fill in your own Google Sheet URL here ---
SPREADSHEET_URL = "https://docs.google.com/spreadsheets/d/1zDZgeY77XMCTqIAtStlzJwsy_AU_LJO-K4bO-QUe9Ag/edit"
SERVICE_ACCOUNT_FILE = Path(__file__).parent / "service_account.json"
WORKSHEET = "Sheet1"
COLUMNS = ["id", "name", "category", "pattern", "regression", "progression", "equipment", "image", "tags"]

# Google Sheets cells max out at 50,000 characters; stay safely under that.
# A single Google Sheets cell holds at most ~50,000 characters, which caps any
# one image at a small, blurry thumbnail. To allow real, viewable resolution,
# each image is split across several cells (columns) and reassembled on read.
IMAGE_CHUNK_COLUMNS = ["image", "image2", "image3", "image4", "image5", "image6"]
IMAGE_CHARS_PER_CELL = 49000  # a safety margin under the ~50,000 cell limit
MAX_IMAGE_CHARS = IMAGE_CHARS_PER_CELL * len(IMAGE_CHUNK_COLUMNS)  # total budget per image

# The real sheet layout: COLUMNS with "image" expanded into several chunk
# columns. The app-facing shape (COLUMNS) stays a single "image" field, so
# every other part of the app (cards, dialogs, search, PDF) needs no changes.
SHEET_COLUMNS = [c for c in COLUMNS if c != "image"]
SHEET_COLUMNS[SHEET_COLUMNS.index("tags"):SHEET_COLUMNS.index("tags")] = IMAGE_CHUNK_COLUMNS

# Shared PDF links: each one is a row in this worksheet (created automatically).
PLANS_WORKSHEET = "Plans"
PLAN_COLUMNS = ["plan_id", "created_utc", "expires_utc", "link", "count", "token", "summary", "instructions"]
LINK_VALIDITY = {"1 hour": 1, "24 hours": 24, "7 days": 168}

# Public address of your deployed app, e.g. "https://your-app.streamlit.app".
# Leave blank to auto-detect it (you can still correct it inside the app).
APP_URL = ""

CATEGORY_LABELS = {
    "upper": "Upper Body",
    "lower": "Lower Body",
    "core": "Core",
    "carry": "Carry",
    "full_body": "Full Body Compound",
}
CATEGORY_ICONS = {
    "upper": "💪",
    "lower": "🦵",
    "core": "🧍",
    "carry": "🎒",
    "full_body": "🔥",
}

EQUIPMENT_OPTIONS = ["Bodyweight", "Resistance Band", "Dumbbell", "Kettlebell", "Barbell", "Machine", "Cable"]
EQUIPMENT_COLORS = {
    "Bodyweight": "#6b6b66",
    "Resistance Band": "#2e8b57",
    "Dumbbell": "#3465a4",
    "Kettlebell": "#7b4fa0",
    "Barbell": "#b5651d",
    "Machine": "#1f7a7a",
    "Cable": "#a63b6b",
}

DEFAULT_SEED = [
    ("Push-up", "upper", "Push", "Wall / incline push-up", "Weighted / deficit push-up", "Bodyweight", "beginner, home"),
    ("Overhead press (dumbbell)", "upper", "Push", "Seated overhead press", "Standing barbell press", "Dumbbell", "shoulders, strength"),
    ("Seated row (band/machine)", "upper", "Pull", "Band row, light resistance", "Bent-over barbell row", "Resistance Band", "back, beginner"),
    ("Assisted pull-up", "upper", "Pull", "Lat pulldown", "Strict pull-up", "Bodyweight", "back, upper-body"),
    ("Romanian deadlift (dumbbell)", "lower", "Hinge", "Hip hinge with dowel (bodyweight)", "Single-leg RDL", "Dumbbell", "hamstrings, posterior-chain"),
    ("Split squat", "lower", "Single Leg", "Assisted split squat (hold support)", "Bulgarian split squat / pistol squat", "Bodyweight", "balance, unilateral"),
    ("Squat jump", "lower", "Triple Extension", "Box step-up with arm drive", "Broad jump / hang clean", "Bodyweight", "power, plyometric"),
    ("Plank", "core", "Core", "Dead bug", "Pallof press / hanging leg raise", "Bodyweight", "core, isometric, beginner"),
    ("Farmer's carry", "carry", "Carry", "Suitcase carry (single side, light load)", "Overhead carry / uneven load carry", "Dumbbell", "grip, conditioning"),
    ("Dumbbell thruster", "full_body", "Squat-to-Press", "Bodyweight squat to overhead reach (no load)", "Barbell thruster", "Dumbbell", "full-body, conditioning"),
    ("Kettlebell swing", "full_body", "Hinge-to-Pull", "Two-hand swing, lighter load", "Single-arm swing / snatch", "Kettlebell", "power, conditioning"),
    ("Clean and press", "full_body", "Pull-to-Press", "Dumbbell clean and press, light load", "Barbell clean and jerk", "Barbell", "power, strength"),
]


# --------------------------------------------------------------- helpers --
def compress_image(file_bytes):
    """Shrink an uploaded photo into a JPEG and return it as a base64 string
    that fits the total image budget (spread across several Sheets cells —
    see IMAGE_CHUNK_COLUMNS). Starts at high resolution/quality and only
    steps down as far as actually needed for this particular photo."""
    img = Image.open(BytesIO(file_bytes))
    img = ImageOps.exif_transpose(img)  # respect phone-camera rotation
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        background = Image.new("RGB", img.size, "white")
        background.paste(img, mask=img.split()[-1])
        img = background
    else:
        img = img.convert("RGB")

    max_side = 1600
    while max_side >= 300:
        work = img.copy()
        work.thumbnail((max_side, max_side))
        for quality in (90, 85, 78, 70, 60, 50, 40):
            buf = BytesIO()
            work.save(buf, format="JPEG", quality=quality, optimize=True)
            encoded = base64.b64encode(buf.getvalue()).decode("ascii")
            if len(encoded) <= MAX_IMAGE_CHARS:
                return encoded
        max_side = int(max_side * 0.8)
    return ""


def image_bytes(encoded):
    """Decode a stored base64 image, or return None if there isn't one."""
    if not encoded:
        return None
    try:
        return base64.b64decode(encoded)
    except Exception:
        return None


def _short_kind(key):
    """The <first 8 chars of exercise id>.<kind> identifier used as both the
    plan-token item prefix and the key into the instructions map, so the two
    line up when a saved plan is reopened."""
    ex_id, _, suffix = key.partition("::")
    kind = {"": "m", "reg": "r", "prog": "p"}.get(suffix, "m")
    return f"{ex_id[:8]}.{kind}"


def build_plan_token(selections):
    """Compact, URL-safe description of the current selection.
    Each item is  <first 8 chars of exercise id>.<kind>.<reps>  where kind is
    m (main exercise), r (regression) or p (progression); items joined by '-'."""
    parts = [f"{_short_kind(key)}.{int(sel['reps'])}" for key, sel in selections.items()]
    return "-".join(parts)


def build_instructions_map(selections):
    """JSON string mapping each item's <short_id>.<kind> to its saved
    instructions/cues text, for non-empty ones only. Stored alongside the
    plan token (not inside it) so the token stays short for the QR code."""
    out = {
        _short_kind(key): sel["instructions"]
        for key, sel in selections.items()
        if sel.get("instructions", "").strip()
    }
    return json.dumps(out) if out else ""


def parse_plan_token(token):
    items = []
    for part in token.split("-"):
        short, kind, reps = part.split(".")
        if kind not in ("m", "r", "p"):
            raise ValueError("bad kind")
        items.append((short, kind, int(reps)))
    return items


def make_qr_png(payload):
    qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=2,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def resolve_plan(df, items, instructions_map=None):
    """Turn parsed plan items into display-ready entries (title, note,
    instructions/cues, reps, photo bytes). Returns (entries, number_of_missing_exercises)."""
    instructions_map = instructions_map or {}
    entries, missing = [], 0
    for short, kind, reps in items:
        match = df[df["id"].astype(str).str.startswith(short)]
        if match.empty:
            missing += 1
            continue
        row = match.iloc[0]
        if kind == "m":
            title, note, pic = row["name"], "", image_bytes(row["image"])
        elif kind == "r":
            title, note, pic = row["regression"], f"Easier option for {row['name']}", None
        else:
            title, note, pic = row["progression"], f"Harder option for {row['name']}", None
        instructions = instructions_map.get(f"{short}.{kind}", "")
        entries.append({"title": title, "note": note, "instructions": instructions, "reps": reps, "image": pic})
    return entries, missing


def _pdf_text(text):
    """PDF's built-in fonts only cover Latin-1; swap common punctuation for
    plain equivalents and replace anything else so nothing crashes."""
    for old, new in {
        "\u2014": "-", "\u2013": "-", "\u2018": "'", "\u2019": "'",
        "\u201c": '"', "\u201d": '"', "\u2022": "-", "\u00b7": "-", "\u2026": "...",
    }.items():
        text = text.replace(old, new)
    return str(text).encode("latin-1", "replace").decode("latin-1")


def truncate_words(text, limit=150):
    """Cap free text at `limit` words. Returns (truncated_text, was_truncated)."""
    words = text.split()
    if len(words) <= limit:
        return text.strip(), False
    return " ".join(words[:limit]) + " …", True


def _fit_single_line(pdf, text, max_w):
    """Clip text with '...' so a single-line cell never overflows into the
    next grid column (fpdf2's plain cell() doesn't wrap or clip on its own)."""
    text = _pdf_text(text)
    if pdf.get_string_width(text) <= max_w:
        return text
    while text and pdf.get_string_width(text + "...") > max_w:
        text = text[:-1]
    return (text + "...") if text else "..."


def _wrapped_lines(pdf, text, max_w, max_lines):
    """Wrap text to max_w and cap it at max_lines, so a long note can't grow
    a grid cell past its fixed row height. Uses fpdf2's own wrapping (dry
    run) so what we measure here is exactly what gets drawn."""
    lines = pdf.multi_cell(max_w, 5, _pdf_text(text), dry_run=True, output="LINES")
    if len(lines) <= max_lines:
        return lines
    kept = lines[:max_lines]
    kept[-1] = _fit_single_line(pdf, kept[-1] + "...", max_w)
    return kept


class _PlanPDF(FPDF):
    """A4 pages with a repeating header: space for a logo plus the plan
    title, redrawn automatically every time add_page() starts a new page."""

    header_title = "Exercise plan"
    HEADER_H = 32
    LOGO_W = 30  # blank space on the left, sized for a clinic/practice logo

    def header(self):
        self.set_draw_color(228, 217, 195)
        self.set_xy(self.l_margin + self.LOGO_W, 10)
        self.set_font("Helvetica", "B", 18)
        self.set_text_color(30, 30, 30)
        self.cell(self.w - self.r_margin - self.l_margin - self.LOGO_W, 9,
                  _pdf_text(self.header_title), new_x="LMARGIN", new_y="NEXT")
        self.set_x(self.l_margin + self.LOGO_W)
        self.set_font("Helvetica", "", 10)
        self.set_text_color(130, 130, 130)
        self.cell(0, 6, date.today().strftime("%d %b %Y"), new_x="LMARGIN", new_y="NEXT")
        self.line(self.l_margin, self.HEADER_H, self.w - self.r_margin, self.HEADER_H)
        self.set_y(self.HEADER_H + 6)


def build_plan_pdf(entries, title="Exercise plan"):
    """Build a PDF grid of exercise cards (photo, name, note, reps), at
    least 4 per page (2 columns x 2 rows), with a repeating header on every
    page leaving room for a logo. Returns the PDF as bytes."""
    pdf = _PlanPDF(format="A4")
    pdf.header_title = title
    pdf.set_margins(12, 12, 12)
    pdf.set_auto_page_break(auto=False, margin=12)  # grid rows are fixed-height; we paginate ourselves
    pdf.add_page()

    cols, rows_per_page = 2, 2
    col_gap, row_gap = 8, 8
    page_w = pdf.w - pdf.l_margin - pdf.r_margin
    col_w = (page_w - col_gap * (cols - 1)) / cols

    grid_top = pdf.get_y()
    grid_bottom = pdf.h - pdf.b_margin
    row_h = (grid_bottom - grid_top - row_gap * (rows_per_page - 1)) / rows_per_page
    img_max_h = max(30, row_h - 46)  # leaves room below the image for title, note, instructions/cues and reps

    for n, e in enumerate(entries, 1):
        slot = n - 1
        per_page = cols * rows_per_page
        if slot > 0 and slot % per_page == 0:
            pdf.add_page()
        pos = slot % per_page
        col, row = pos % cols, pos // cols

        x = pdf.l_margin + col * (col_w + col_gap)
        y = grid_top + row * (row_h + row_gap)

        img_w = img_h = 0
        if e["image"]:
            try:
                w_px, h_px = Image.open(BytesIO(e["image"])).size
                scale = min(col_w / w_px, img_max_h / h_px)
                img_w, img_h = w_px * scale, h_px * scale
            except Exception:
                img_w = img_h = 0

        cy = y
        pdf.set_xy(x, cy)
        pdf.set_text_color(30, 30, 30)
        pdf.set_font("Helvetica", "B", 12)
        pdf.cell(col_w, 7, _fit_single_line(pdf, f"{n}. {e['title']}", col_w), new_x="LEFT", new_y="TOP")
        cy += 8

        if img_w:
            img_x = x + (col_w - img_w) / 2  # centered within its cell
            pdf.image(BytesIO(e["image"]), x=img_x, y=cy, w=img_w, h=img_h)
        cy += img_max_h + 2

        if e["note"]:
            pdf.set_font("Helvetica", "I", 9)
            pdf.set_text_color(130, 130, 130)
            for line in _wrapped_lines(pdf, e["note"], col_w, max_lines=2):
                pdf.set_xy(x, cy)
                pdf.cell(col_w, 5, line, new_x="LEFT", new_y="TOP")
                cy += 5
            cy += 1

        if e.get("instructions"):
            pdf.set_font("Helvetica", "I", 9)
            pdf.set_text_color(70, 70, 70)
            for line in _wrapped_lines(pdf, e["instructions"], col_w, max_lines=2):
                pdf.set_xy(x, cy)
                pdf.cell(col_w, 5, line, new_x="LEFT", new_y="TOP")
                cy += 5
            cy += 1

        pdf.set_xy(x, cy)
        pdf.set_font("Helvetica", "B", 11)
        pdf.set_text_color(138, 109, 59)
        pdf.cell(col_w, 7, _fit_single_line(pdf, f"{e['reps']} reps", col_w), new_x="LEFT", new_y="TOP")

        pdf.set_draw_color(228, 217, 195)
        pdf.rect(x - 3, y - 3, col_w + 6, row_h + 2)

    return bytes(pdf.output())


def normalize_base_url(url):
    url = (url or "").strip()
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url.split("?")[0].split("#")[0].rstrip("/")


def detect_app_url():
    """Best-effort guess of the address people use to reach this app."""
    if APP_URL:
        return normalize_base_url(APP_URL)
    try:
        url = st.context.url
        if url:
            return normalize_base_url(url)
    except Exception:
        pass
    try:
        headers = st.context.headers
        host = headers.get("Host", "")
        if host:
            local = host.startswith(("localhost", "127.0.0.1"))
            proto = "http" if local else headers.get("X-Forwarded-Proto", "https")
            return f"{proto}://{host}"
    except Exception:
        pass
    return ""


def _utc_now():
    return datetime.now(timezone.utc)


def create_plan_record(ws, base_url, token, summary, hours, instructions=""):
    """Log a new temporary PDF link as a row in the Plans worksheet."""
    plan_id = secrets.token_urlsafe(9)
    created = _utc_now()
    expires = created + timedelta(hours=hours)
    link = f"{base_url}/?pdf={plan_id}"
    ws.append_row([
        plan_id, created.isoformat(timespec="seconds"), expires.isoformat(timespec="seconds"),
        link, len(token.split("-")), token, summary, instructions,
    ])
    return {"plan_id": plan_id, "link": link, "expires": expires}


def lookup_plan(ws, plan_id):
    for row in ws.get_all_values()[1:]:
        if row and row[0] == plan_id:
            padded = list(row) + [""] * (len(PLAN_COLUMNS) - len(row))
            return dict(zip(PLAN_COLUMNS, padded))
    return None


def plan_is_expired(plan):
    try:
        return datetime.fromisoformat(plan["expires_utc"]) < _utc_now()
    except Exception:
        return True  # unreadable expiry: treat as expired rather than live forever


def purge_expired_plans(ws):
    """Delete expired rows from the Plans worksheet. Returns how many were removed."""
    rows = ws.get_all_values()
    expired = [
        i for i, row in enumerate(rows[1:], start=2)
        if row and row[0] and plan_is_expired(
            dict(zip(PLAN_COLUMNS, list(row) + [""] * (len(PLAN_COLUMNS) - len(row))))
        )
    ]
    runs = []  # group neighbouring rows so each block is one API call
    for i in expired:
        if runs and i == runs[-1][1] + 1:
            runs[-1][1] = i
        else:
            runs.append([i, i])
    for start, end in reversed(runs):  # bottom-up so row numbers stay valid
        ws.delete_rows(start, end)
    return len(expired)


def render_pdf_page(df, plan_id):
    """Page that opens when someone scans the QR code: one tap to the PDF."""
    st.title("🏋️ Your exercise plan")
    try:
        plan = lookup_plan(get_plans_worksheet(), plan_id)
    except Exception:
        st.error("Couldn't load this plan right now. Please try again in a moment.")
        return
    if plan is None:
        st.error("This link isn't valid. Ask for a fresh QR code.")
        return
    if plan_is_expired(plan):
        st.warning("This link has expired. Ask for a fresh QR code.")
        return
    try:
        items = parse_plan_token(plan["token"])
    except Exception:
        st.error("This plan couldn't be read. Ask for a fresh QR code.")
        return

    try:
        instructions_map = json.loads(plan.get("instructions") or "{}")
    except Exception:
        instructions_map = {}
    entries, missing = resolve_plan(df, items, instructions_map)
    if missing:
        st.warning(
            f"{missing} exercise{'s' if missing != 1 else ''} in this plan "
            "no longer exist and were left out."
        )
    if not entries:
        st.info("This plan is empty.")
        return

    st.download_button(
        "📄 Download PDF", data=build_plan_pdf(entries),
        file_name="exercise-plan.pdf", mime="application/pdf",
        type="primary", use_container_width=True,
    )
    try:
        valid_until = datetime.fromisoformat(plan["expires_utc"]).strftime("%d %b %Y %H:%M UTC")
        st.caption(f"Link valid until {valid_until}")
    except Exception:
        pass

    for e in entries:
        with st.container(border=True):
            if e["image"]:
                c_img, c_txt = st.columns([1, 2])
                c_img.image(e["image"], use_container_width=True)
            else:
                c_txt = st.container()
            with c_txt:
                st.markdown(f"### {e['title']}")
                if e["note"]:
                    st.caption(e["note"])
                if e["instructions"]:
                    st.markdown(f"*{e['instructions']}*")
                st.markdown(f"**{e['reps']} reps**")


# ---------------------------------------------------------------- storage --
def _cloud_credentials():
    """Return the [gcp_service_account] secret as a dict, or None if it
    isn't configured. Safe to call even when no secrets.toml exists at all
    (e.g. pure local-file setups) — that case is not an error here."""
    try:
        if "gcp_service_account" in st.secrets:
            return dict(st.secrets["gcp_service_account"])
    except Exception:
        pass
    return None


@st.cache_resource
def get_client():
    creds = _cloud_credentials()
    if creds:
        return gspread.service_account_from_dict(creds)

    if SERVICE_ACCOUNT_FILE.exists():
        return gspread.service_account(filename=str(SERVICE_ACCOUNT_FILE))

    st.error(
        "No Google service account credentials found.\n\n"
        "- **Running locally:** save your service account's JSON key as "
        f"`{SERVICE_ACCOUNT_FILE.name}` next to app.py.\n"
        "- **Running on Streamlit Community Cloud:** add the credentials "
        "under your app's Settings → Secrets as a `[gcp_service_account]` "
        "section (see the setup notes at the top of app.py)."
    )
    st.stop()


@st.cache_resource
def get_spreadsheet():
    gc = get_client()
    try:
        return gc.open_by_url(SPREADSHEET_URL)
    except gspread.exceptions.APIError as e:
        st.error(
            "Couldn't open the Google Sheet. Make sure you've shared it with "
            "the service account's email (the 'client_email' field in your "
            "JSON key or [gcp_service_account] secret) with Editor access.\n\n"
            f"{e}"
        )
        st.stop()


@st.cache_resource
def get_worksheet():
    sh = get_spreadsheet()
    try:
        return sh.worksheet(WORKSHEET)
    except gspread.exceptions.WorksheetNotFound:
        return sh.sheet1


@st.cache_resource
def get_plans_worksheet():
    """The worksheet that logs shared PDF links. Created on first use."""
    sh = get_spreadsheet()
    try:
        return sh.worksheet(PLANS_WORKSHEET)
    except gspread.exceptions.WorksheetNotFound:
        ws = sh.add_worksheet(title=PLANS_WORKSHEET, rows=200, cols=len(PLAN_COLUMNS))
        ws.update([PLAN_COLUMNS])
        return ws


@st.cache_data(ttl=60, show_spinner=False)
def _read_records():
    """Cached for a minute: every checkbox click re-runs the script, and
    reading the Sheet each time would quickly hit Google's rate limit.
    save_df() clears this cache so your own changes show up immediately."""
    ws = get_worksheet()
    return ws.get_all_records(numericise_ignore=["all"])


def load_df(force=False):
    """Read the exercise sheet as a DataFrame (app-facing shape: COLUMNS,
    with one combined "image" field — chunk columns are reassembled here)."""
    if force:
        _read_records.clear()
    records = _read_records()
    if not records:
        return pd.DataFrame(columns=COLUMNS)
    df = pd.DataFrame(records)
    for col in SHEET_COLUMNS:
        if col not in df.columns:
            df[col] = ""
    df = df[SHEET_COLUMNS].fillna("")
    df["image"] = df[IMAGE_CHUNK_COLUMNS].astype(str).sum(axis=1)
    df = df[COLUMNS]
    df["id"] = df["id"].astype(str)
    return df.reset_index(drop=True)


def _split_into_chunks(value):
    value = value or ""
    chunks = [value[i : i + IMAGE_CHARS_PER_CELL] for i in range(0, len(value), IMAGE_CHARS_PER_CELL)]
    chunks = chunks[: len(IMAGE_CHUNK_COLUMNS)]
    chunks += [""] * (len(IMAGE_CHUNK_COLUMNS) - len(chunks))
    return chunks


def save_df(df):
    ws = get_worksheet()
    sheet_df = df.copy()
    chunk_cols = sheet_df["image"].astype(str).apply(_split_into_chunks)
    for i, col in enumerate(IMAGE_CHUNK_COLUMNS):
        sheet_df[col] = chunk_cols.apply(lambda c: c[i])
    ws.clear()
    values = [SHEET_COLUMNS] + sheet_df[SHEET_COLUMNS].astype(str).values.tolist()
    ws.update(values)
    _read_records.clear()


def seed_if_empty():
    df = load_df()
    if df.empty:
        seed_rows = [
            {
                "id": str(uuid.uuid4()),
                "name": name, "category": category, "pattern": pattern,
                "regression": regression, "progression": progression, "equipment": equipment,
                "image": "", "tags": tags,
            }
            for name, category, pattern, regression, progression, equipment, tags in DEFAULT_SEED
        ]
        df = pd.DataFrame(seed_rows, columns=COLUMNS)
        save_df(df)
    return df


def fetch_exercises(df):
    """Return rows as plain tuples, same shape the rest of the app expects."""
    return list(df[COLUMNS].itertuples(index=False, name=None))


def add_exercise(df, name, category, pattern, regression, progression, equipment, image="", tags=""):
    new_row = {
        "id": str(uuid.uuid4()), "name": name, "category": category, "pattern": pattern,
        "regression": regression, "progression": progression, "equipment": equipment,
        "image": image, "tags": tags,
    }
    updated = pd.concat([df, pd.DataFrame([new_row])], ignore_index=True)
    save_df(updated)
    return updated


def update_exercise(df, ex_id, name, category, pattern, regression, progression, equipment, image=None, tags=""):
    """image=None leaves the stored photo untouched; a base64 string replaces it;
    an empty string "" removes it."""
    idx = df.index[df["id"] == ex_id]
    df.loc[idx, ["name", "category", "pattern", "regression", "progression", "equipment", "tags"]] = [
        name, category, pattern, regression, progression, equipment, tags,
    ]
    if image is not None:
        df.loc[idx, "image"] = image
    save_df(df)
    return df


def delete_exercise(df, ex_id):
    df = df[df["id"] != ex_id].reset_index(drop=True)
    save_df(df)
    return df


# --------------------------------------------------------------- dialogs --
@st.dialog("Exercise details")
def view_dialog(name, category, pattern, regression, progression, equipment, image="", tags=""):
    st.markdown(f"### {name}")
    pic = image_bytes(image)
    if pic:
        st.image(pic, use_container_width=True)
    st.markdown(f"**Category:** {CATEGORY_LABELS.get(category, category)}")
    st.markdown(f"**Movement pattern:** {pattern}")
    st.markdown(f"**Equipment:** {equipment}")
    if tags.strip():
        st.markdown(f"**Tags:** {tags}")
    st.divider()
    st.markdown(f"**Regression:** {regression}")
    st.markdown(f"**Progression:** {progression}")
    if st.button("Close", use_container_width=True):
        st.rerun()


@st.dialog("Edit exercise")
def edit_dialog(df, ex_id, name, category, pattern, regression, progression, equipment, image="", tags=""):
    new_name = st.text_input("Exercise name", value=name)
    new_category = st.selectbox(
        "Category",
        options=list(CATEGORY_LABELS.keys()),
        format_func=lambda c: CATEGORY_LABELS[c],
        index=list(CATEGORY_LABELS.keys()).index(category),
    )
    new_pattern = st.text_input("Movement pattern", value=pattern)
    new_equipment = st.selectbox(
        "Equipment",
        options=EQUIPMENT_OPTIONS,
        index=EQUIPMENT_OPTIONS.index(equipment) if equipment in EQUIPMENT_OPTIONS else 0,
    )
    new_regression = st.text_input("Regression", value=regression)
    new_progression = st.text_input("Progression", value=progression)
    new_tags = st.text_input("Tags (comma-separated)", value=tags, placeholder="e.g. beginner, strength")

    current_pic = image_bytes(image)
    remove_key = f"rm_img_{ex_id}"

    def _mark_removal(value):
        st.session_state[remove_key] = value

    marked_for_removal = bool(current_pic) and st.session_state.get(remove_key, False)
    if current_pic and not marked_for_removal:
        st.image(current_pic, caption="Current image", width=320)
        st.button(
            "✕", key=f"rm_btn_{ex_id}", help="Remove this image (applied when you save)",
            on_click=_mark_removal, args=(True,),
        )
    elif marked_for_removal:
        st.warning("The current image will be removed when you save changes.")
        st.button(
            "↩ Keep image", key=f"keep_btn_{ex_id}",
            on_click=_mark_removal, args=(False,),
        )
    new_image_file = st.file_uploader(
        "Replace image (optional)" if current_pic else "Add an image (optional)",
        type=["png", "jpg", "jpeg", "webp"], key=f"edit_img_{ex_id}",
    )

    col1, col2 = st.columns(2)
    if col1.button("Save changes", use_container_width=True):
        if not new_name.strip():
            st.error("Exercise name is required.")
        else:
            new_image_b64 = "" if marked_for_removal else None  # "" = remove, None = keep
            image_ok = True
            if new_image_file is not None:  # a new upload wins over a pending removal
                try:
                    new_image_b64 = compress_image(new_image_file.getvalue())
                    if not new_image_b64:
                        raise ValueError("image too large to compress")
                except Exception:
                    image_ok = False
                    st.error("Couldn't process that image. Try a different photo (PNG or JPG).")
            if image_ok:
                update_exercise(
                    df, ex_id, new_name.strip(), new_category,
                    new_pattern.strip() or "—", new_regression.strip() or "—",
                    new_progression.strip() or "—", new_equipment, image=new_image_b64,
                    tags=new_tags.strip(),
                )
                st.session_state.selections.pop(ex_id, None)
                st.session_state.pop(remove_key, None)
                st.rerun()
    if col2.button("Cancel", use_container_width=True):
        st.session_state.pop(remove_key, None)
        st.rerun()


@st.dialog("Add instructions/cues")
def instructions_dialog(sel_key, display_name, chk_key):
    """Shown when an exercise/regression/progression is first ticked.
    Save adds it to the Selected panel (with the instructions/cues
    attached); Close leaves it unselected and unticks the checkbox."""
    st.markdown(f"**{display_name}**")
    instructions_in = st.text_area(
        "Instructions/cues (optional, max 150 words)", key=f"instructions_input_{sel_key}", height=100,
        placeholder="e.g. coaching cue, modification, precaution…",
    )
    instructions_text, truncated = truncate_words(instructions_in, 150)
    word_count = len(instructions_in.split())
    if truncated:
        st.warning(f"{word_count} words — only the first 150 will be saved.")
    else:
        st.caption(f"{word_count}/150 words")

    col1, col2 = st.columns(2)
    if col1.button("Save", use_container_width=True):
        st.session_state.selections[sel_key] = {"name": display_name, "reps": 10, "instructions": instructions_text}
        st.rerun()
    if col2.button("Close", use_container_width=True):
        st.session_state[chk_key] = False  # leave it unticked since it wasn't saved
        st.rerun()


# -------------------------------------------------------------------- app --
st.set_page_config(page_title="Exercise Database Selector", page_icon="🏋️", layout="wide")

all_df = seed_if_empty()

if "selections" not in st.session_state:
    st.session_state.selections = {}  # id -> {"name": str, "reps": int}
if "reset_token" not in st.session_state:
    st.session_state.reset_token = 0  # bumped on "Clear all" to force fresh checkbox widgets

# Someone scanned a QR code: show the one-tap PDF page instead of the editor.
_pdf_plan_id = st.query_params.get("pdf")
if _pdf_plan_id:
    render_pdf_page(all_df, _pdf_plan_id)
    st.stop()

st.markdown(
    """
    <style>
    div[data-testid="stHorizontalBlock"] { align-items: center; }
    div.stButton > button {
        display: flex; justify-content: center; align-items: center;
        padding-left: 0; padding-right: 0; border-radius: 8px;
    }
    .cat-header { font-size: 1.05rem; font-weight: 700; color: #8a6d3b;
        border-bottom: 2px solid #e4d9c3; padding-bottom: 6px; margin: 18px 0 14px; }
    .card-title { font-weight: 700; font-size: 1rem; margin-bottom: 0; }
    .card-sub { color: #8a837a; font-size: 0.8rem; margin-bottom: 6px; }
    .card-label { color: #8a837a; font-weight: 600; }
    .card-line { font-size: 0.85rem; margin: 2px 0; }
    .badge {
        display: inline-block; padding: 2px 9px; border-radius: 999px;
        font-size: 0.72rem; font-weight: 700; margin-left: 6px;
    }
    .progress-banner {
        background: #f1e9db; border-radius: 10px; padding: 10px 16px;
        font-weight: 700; color: #8a6d3b; margin: 10px 0 18px; font-size: 0.95rem;
    }
    .rep-value { text-align: center; font-weight: 700; font-size: 0.95rem; }
    </style>
    """,
    unsafe_allow_html=True,
)

st.title("Exercise Database Selector")
st.caption("Search, filter, and tick exercises for the session. Your picks appear on the right as you go.")

# ------------------------------------------------------------- sidebar --
with st.sidebar:
    st.subheader("Filter by equipment")
    equipment_filter = st.multiselect(
        "Equipment", options=EQUIPMENT_OPTIONS, default=[],
        label_visibility="collapsed", help="Leave empty to show all equipment types.",
    )

    st.divider()
    with st.expander("➕ Add a new exercise", expanded=False):
        with st.form("add_exercise_form", clear_on_submit=True):
            name_in = st.text_input("Exercise name")
            category_in = st.selectbox(
                "Category", options=list(CATEGORY_LABELS.keys()),
                format_func=lambda c: CATEGORY_LABELS[c],
            )
            pattern_in = st.text_input("Movement pattern (e.g. Hinge, Push, Carry)")
            equipment_in = st.selectbox("Equipment", options=EQUIPMENT_OPTIONS)
            regression_in = st.text_input("Regression (easier variation)")
            progression_in = st.text_input("Progression (harder variation)")
            tags_in = st.text_input("Tags (comma-separated, optional)", placeholder="e.g. beginner, strength")
            image_in = st.file_uploader(
                "Exercise image (optional)", type=["png", "jpg", "jpeg", "webp"],
            )
            submitted = st.form_submit_button("Add to list", use_container_width=True)
            if submitted:
                if not name_in.strip():
                    st.error("Exercise name is required.")
                else:
                    image_b64 = ""
                    image_ok = True
                    if image_in is not None:
                        try:
                            image_b64 = compress_image(image_in.getvalue())
                            if not image_b64:
                                raise ValueError("image too large to compress")
                        except Exception:
                            image_ok = False
                            st.error("Couldn't process that image. Try a different photo (PNG or JPG).")
                    if image_ok:
                        add_exercise(
                            all_df, name_in.strip(), category_in,
                            pattern_in.strip() or "—", regression_in.strip() or "—",
                            progression_in.strip() or "—", equipment_in, image_b64,
                            tags=tags_in.strip(),
                        )
                        st.success(f"Added '{name_in}'.")
                        st.rerun()

# ------------------------------------------------------------- main area --
all_rows = fetch_exercises(all_df)

PANE_HEIGHT = 640

browse_col, selected_col = st.columns([2, 1])

with browse_col:
    search_term = st.text_input(
        "🔍 Search exercises by name or tag", placeholder="e.g. squat, beginner, conditioning",
    )

    if st.button("Clear all selected", use_container_width=False):
        st.session_state.selections = {}
        st.session_state.reset_token += 1
        st.rerun()

    rows = all_rows
    if equipment_filter:
        rows = [r for r in rows if r[6] in equipment_filter]
    if search_term.strip():
        term = search_term.strip().lower()
        rows = [r for r in rows if term in r[1].lower() or term in r[8].lower()]

    grouped = {cat: [] for cat in CATEGORY_LABELS}
    for r in rows:
        grouped.setdefault(r[2], []).append(r)

    with st.container(height=PANE_HEIGHT, border=True):
        if not rows:
            st.info("No exercises match your search/filter.")

        CARD_COLS = 2
        for cat, label in CATEGORY_LABELS.items():
            items = grouped.get(cat, [])
            if not items:
                continue
            icon = CATEGORY_ICONS.get(cat, "")
            with st.expander(f"{icon} {label} ({len(items)})", expanded=True):
                for i in range(0, len(items), CARD_COLS):
                    row_items = items[i : i + CARD_COLS]
                    grid = st.columns(CARD_COLS)
                    for col, item in zip(grid, row_items):
                        ex_id, name, category, pattern, regression, progression, equipment, image, tags = item
                        with col:
                            with st.container(border=True):
                                top = st.columns([0.5, 4])
                                chk_key = f"chk_{st.session_state.reset_token}_{ex_id}"
                                checked = top[0].checkbox("", key=chk_key, value=ex_id in st.session_state.selections)
                                color = EQUIPMENT_COLORS.get(equipment, "#6b6b66")
                                with top[1]:
                                    st.markdown(
                                        f'<div class="card-title">{name}{" 📷" if image else ""}</div>',
                                        unsafe_allow_html=True,
                                    )
                                    st.markdown(
                                        f'<div class="card-sub">{pattern}'
                                        f'<span class="badge" style="background:{color}20;color:{color};">{equipment}</span>'
                                        f'</div>',
                                        unsafe_allow_html=True,
                                    )
                                    tag_list = [t.strip() for t in tags.split(",") if t.strip()]
                                    if tag_list:
                                        pills = "".join(
                                            f'<span class="badge" style="background:#eceae6;color:#6b6b66;'
                                            f'margin-left:0;margin-right:4px;">#{t}</span>'
                                            for t in tag_list
                                        )
                                        st.markdown(f'<div class="card-sub">{pills}</div>', unsafe_allow_html=True)
                                reg_key = f"{ex_id}::reg"
                                prog_key = f"{ex_id}::prog"

                                reg_row = st.columns([0.4, 4])
                                reg_chk_key = f"chkreg_{st.session_state.reset_token}_{ex_id}"
                                reg_checked = reg_row[0].checkbox(
                                    "", key=reg_chk_key, value=reg_key in st.session_state.selections,
                                )
                                reg_row[1].markdown(
                                    f'<div class="card-line"><span class="card-label">Regression:</span> {regression}</div>',
                                    unsafe_allow_html=True,
                                )

                                prog_row = st.columns([0.4, 4])
                                prog_chk_key = f"chkprog_{st.session_state.reset_token}_{ex_id}"
                                prog_checked = prog_row[0].checkbox(
                                    "", key=prog_chk_key, value=prog_key in st.session_state.selections,
                                )
                                prog_row[1].markdown(
                                    f'<div class="card-line"><span class="card-label">Progression:</span> {progression}</div>',
                                    unsafe_allow_html=True,
                                )

                                if reg_checked and reg_key not in st.session_state.selections:
                                    instructions_dialog(reg_key, regression, reg_chk_key)
                                elif not reg_checked and reg_key in st.session_state.selections:
                                    st.session_state.selections.pop(reg_key, None)

                                if prog_checked and prog_key not in st.session_state.selections:
                                    instructions_dialog(prog_key, progression, prog_chk_key)
                                elif not prog_checked and prog_key in st.session_state.selections:
                                    st.session_state.selections.pop(prog_key, None)

                                btns = st.columns(3)
                                if btns[0].button("👁", key=f"view_{ex_id}", help="View exercise", use_container_width=True):
                                    view_dialog(name, category, pattern, regression, progression, equipment, image, tags)
                                if btns[1].button("✎", key=f"edit_{ex_id}", help="Edit exercise", use_container_width=True):
                                    st.session_state.pop(f"rm_img_{ex_id}", None)  # fresh open: nothing pending
                                    edit_dialog(all_df, ex_id, name, category, pattern, regression, progression, equipment, image, tags)
                                if btns[2].button("✕", key=f"del_{ex_id}", help="Remove exercise", use_container_width=True):
                                    delete_exercise(all_df, ex_id)
                                    st.session_state.selections.pop(ex_id, None)
                                    st.session_state.selections.pop(reg_key, None)
                                    st.session_state.selections.pop(prog_key, None)
                                    st.rerun()

                                if checked and ex_id not in st.session_state.selections:
                                    instructions_dialog(ex_id, name, chk_key)
                                elif not checked and ex_id in st.session_state.selections:
                                    st.session_state.selections.pop(ex_id, None)

with selected_col:
    st.markdown('<div class="cat-header" style="margin-top:0;">Selected exercises</div>', unsafe_allow_html=True)
    n_selected = len(st.session_state.selections)
    st.markdown(
        f'<div class="progress-banner" style="margin-top:0;">✅ {n_selected} exercise{"s" if n_selected != 1 else ""} selected</div>',
        unsafe_allow_html=True,
    )
    with st.container(height=PANE_HEIGHT, border=True):
        if not st.session_state.selections:
            st.caption("None selected yet — tick items on the left.")
        else:
            # Only main exercises (not their regression/progression variants) carry a photo.
            image_by_id = dict(zip(all_df["id"].astype(str), all_df["image"]))

            for sel_key, sel in list(st.session_state.selections.items()):
                pic = None if "::" in sel_key else image_bytes(image_by_id.get(sel_key, ""))
                if pic:
                    r0, r1, r2 = st.columns([1, 2.2, 1.3])
                    r0.image(pic, use_container_width=True)
                else:
                    r1, r2 = st.columns([3.2, 1.3])
                r1.markdown(f"**{sel['name']}**")
                new_reps = r2.number_input(
                    "Reps", min_value=1, step=1, value=int(sel["reps"]),
                    key=f"repnum_{sel_key}", label_visibility="collapsed",
                )
                st.session_state.selections[sel_key]["reps"] = new_reps
                if sel.get("instructions", "").strip():
                    r1.markdown(f'<div class="card-sub" style="margin-top:-4px;">{sel["instructions"]}</div>', unsafe_allow_html=True)
                st.markdown("<hr style='margin:6px 0;'>", unsafe_allow_html=True)

            list_text = "\n".join(
                f"{sel['name']} — {sel['reps']} reps"
                + (f" (Instructions/cues: {sel['instructions']})" if sel.get("instructions", "").strip() else "")
                for sel in st.session_state.selections.values()
            )
            st.markdown("**Copy list**")
            st.code(list_text, language=None)

            st.markdown("**Share as PDF**")
            validity_label = st.selectbox(
                "Link valid for", list(LINK_VALIDITY), index=1, key="plan_validity",
            )
            app_url_in = st.text_input(
                "Your app's public URL", value=detect_app_url(), key="plan_app_url",
                placeholder="https://your-app.streamlit.app",
                help="Where the QR code should point. Filled in automatically when "
                     "possible: check it's the address you'd open on a phone.",
            )
            if st.button("Create PDF link & QR code", use_container_width=True):
                base_url = normalize_base_url(app_url_in)
                if not base_url:
                    st.warning("Enter your app's public URL first so the QR code knows where to point.")
                else:
                    try:
                        plans_ws = get_plans_worksheet()
                        try:
                            purge_expired_plans(plans_ws)
                        except Exception:
                            pass  # tidying up must never stop a new link being created
                        summary = "; ".join(
                            f"{sel['name']} x{sel['reps']}"
                            for sel in st.session_state.selections.values()
                        )[:900]
                        st.session_state.last_plan = create_plan_record(
                            plans_ws, base_url, build_plan_token(st.session_state.selections),
                            summary, LINK_VALIDITY[validity_label],
                            instructions=build_instructions_map(st.session_state.selections),
                        )
                    except Exception as err:
                        st.error(f"Couldn't save the plan to Google Sheets: {err}")

            last_plan = st.session_state.get("last_plan")
            if last_plan:
                st.image(make_qr_png(last_plan["link"]), width=240, caption="Scan to open the PDF")
                st.code(last_plan["link"], language=None)
                st.caption(
                    f"Valid until {last_plan['expires'].strftime('%d %b %Y %H:%M UTC')}. "
                    "Logged in the 'Plans' sheet. Create a new one if you change the selection."
                )
