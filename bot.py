"""
Navruz Botirov — o'quv markazi uchun yo'qlama va test natijalari boti.

Asosiy imkoniyatlar:
  • Eval Bee faylidan yo'qlama: kelgan / kelmagan, davomat foizi
  • Eval Bee faylidan test natijalari: o'rinlar, TOP-3, Excel jadval
  • Haftalik / oylik (shu va o'tgan davr) statistika + Excel
  • Har bir kanalga faqat o'ziga biriktirilgan guruh natijalari yuboriladi
  • Yakshanba va oy oxirida avtomatik hisobot (Toshkent vaqti bilan)
  • Zaxira nusxa (/backup), adminlarni boshqarish

Ishga tushirish:  pip install -r requirements.txt  →  .env to'ldiring  →  python bot.py
"""

import asyncio
import html
import io
import json
import logging
import math
import os
import re
import shutil
import tempfile
import warnings
import zipfile
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes,
    ConversationHandler, MessageHandler, filters,
)
from telegram.warnings import PTBUserWarning

warnings.filterwarnings("ignore", category=PTBUserWarning)

# ─── SOZLAMALAR ───────────────────────────────────────────────────────────────

load_dotenv()
logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Tashkent"))
AUTO_STAT_HOUR = int(os.getenv("AUTO_STAT_HOUR", "21"))
# .env dagi ADMIN_ID — doimiy (o'chirib bo'lmaydigan) adminlar. Bir nechta bo'lsa vergul bilan.
SUPER_ADMINS = {int(x) for x in re.split(r"[,\s]+", os.getenv("ADMIN_ID", "")) if x.lstrip("-").isdigit()}

DATA_DIR = os.getenv("DATA_DIR") or ("/data" if os.path.isdir("/data") else "data")
os.makedirs(DATA_DIR, exist_ok=True)

F_GROUPS = "groups.json"      # [{"name": "11-A"}]
F_STUDENTS = "students.json"  # {"11-A": [{"ism": "...", "rolik": "12"}]}
F_ADMINS = "admins.json"      # [123, 456]
F_CHANNELS = "channels.json"  # [{"id": -100.., "name": "..", "guruhlar": ["11-A"]}]  ([] = barcha guruhlar)
F_DAVOMAT = "davomat.json"    # {"11-A": {"2026-11-30": {"kelganlar": [kalit..], "ismlar": {kalit: ism}}}}
F_TESTLAR = "testlar.json"    # {"11-A": [{"nomi", "sana", "savol", "natijalar": [...]}]}

# Eval Bee eksportidagi ustunlar (0 dan sanaladi): C = rolik, D = ism, E = to'g'ri javoblar
COL_ROLIK, COL_ISM, COL_BALL = 2, 3, 4

TABRIK = ("🙏 Yuqori natija ko'rsatgan shogirtlarning ota-onalariga rahmat! "
          "Shunday o'qishdan charchamang va toliqmang.")

LINE = "━━━━━━━━━━━━━━━━"
HTML = ParseMode.HTML
MSG_LIMIT = 4000

(
    MAIN,
    Y_GURUH, Y_FAYL, Y_NATIJA,
    T_GURUH, T_FAYL, T_SAVOL, T_NATIJA,
    STAT_GURUH, STAT_DAVR,
    G_MENU, G_TEXT,
    K_MENU, K_TEXT,
) = range(14)


# ─── JSON (xavfsiz saqlash) ───────────────────────────────────────────────────

def _path(fname):
    return os.path.join(DATA_DIR, fname)


def load_json(fname, default):
    """Faylni o'qiydi. Asosiy fayl buzilgan bo'lsa, .bak nusxadan tiklaydi."""
    p = _path(fname)
    for cand in (p, p + ".bak"):
        if not os.path.exists(cand):
            continue
        try:
            with open(cand, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            log.exception("JSON o'qib bo'lmadi: %s", cand)
    return default


def save_json(fname, data):
    """Avval vaqtinchalik faylga yozadi, keyin almashtiradi — yozish chala qolsa ham fayl buzilmaydi."""
    p = _path(fname)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    if os.path.exists(p):
        shutil.copy2(p, p + ".bak")
    os.replace(tmp, p)


def file_exists(fname):
    p = _path(fname)
    return os.path.exists(p) or os.path.exists(p + ".bak")


# ─── YORDAMCHI FUNKSIYALAR ────────────────────────────────────────────────────

def now():
    return datetime.now(TZ)


def bugun():
    return now().date()


def e(s):
    """HTML uchun xavfsiz matn (ism/guruh nomidagi < > & belgilar xabarni buzmasin)."""
    return html.escape(str(s), quote=False)


def norm(s):
    """Ismlarni solishtirish uchun: kichik harf, bitta bo'shliq, barcha apostroflar bir xil."""
    s = str(s or "").strip().lower()
    s = re.sub(r"[ʻʼ’‘`´']", "'", s)
    return re.sub(r"\s+", " ", s)


def cell_str(v):
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return ""
    s = str(v).strip()
    return "" if s.lower() in ("nan", "none") else s


def norm_rolik(v):
    s = cell_str(v)
    if re.fullmatch(r"\d+\.0+", s):  # pandas 12 ni 12.0 qilib o'qiydi
        s = s.split(".")[0]
    return s


def pct(a, b):
    return round(a / b * 100) if b else 0


def foiz_rang(foiz):
    if foiz >= 80:
        return "yashil"
    if foiz >= 60:
        return "sariq"
    return "qizil"


RANG_EMOJI = {"yashil": "🟢", "sariq": "🟡", "qizil": "🔴", "kulrang": "⚪"}
RANG_RANG = {"yashil": "C6EFCE", "sariq": "FFEB9C", "qizil": "FFC7CE", "kulrang": "E7E6E6"}
HOLAT = {"yashil": "Yaxshi", "sariq": "Ogohlantirish", "qizil": "Muammo", "kulrang": "Qatnashmagan"}
MEDAL = {1: "🥇", 2: "🥈", 3: "🥉"}


def rang_soni(rows):
    return tuple(sum(1 for r in rows if r["rang"] == k) for k in ("yashil", "sariq", "qizil"))


def safe_fname(s):
    return re.sub(r"[^\w\-]+", "_", str(s)).strip("_") or "fayl"


# Davrlar
DAVR_NOM = {"hafta": "Haftalik", "ohafta": "O'tgan hafta", "oy": "Oylik", "ooy": "O'tgan oy"}


def oy_oxiri(d):
    nxt = d.replace(day=28) + timedelta(days=4)
    return nxt - timedelta(days=nxt.day)


def davr_oraligi(davr, d=None):
    d = d or bugun()
    if davr == "hafta":
        s = d - timedelta(days=d.weekday())
        return s, s + timedelta(days=6)
    if davr == "ohafta":
        s = d - timedelta(days=d.weekday() + 7)
        return s, s + timedelta(days=6)
    if davr == "oy":
        s = d.replace(day=1)
        return s, oy_oxiri(s)
    oxir = d.replace(day=1) - timedelta(days=1)  # "ooy"
    return oxir.replace(day=1), oxir


def oraliq_str(s, en):
    return f"{s:%d.%m} – {en:%d.%m.%Y}"


# ─── TELEGRAM YORDAMCHILARI ───────────────────────────────────────────────────

def b(text, data):
    return InlineKeyboardButton(text, callback_data=data)


def back_kb(cb="back_main", text="◀️ Orqaga"):
    return InlineKeyboardMarkup([[b(text, cb)]])


def main_kb():
    return InlineKeyboardMarkup([
        [b("📋 Yo'qlama", "m_yoklama"), b("📊 Test natijalari", "m_test")],
        [b("👥 Guruhlar va o'quvchilar", "m_guruh")],
        [b("📢 Kanallar", "m_kanal"), b("💾 Zaxira nusxa", "m_backup")],
    ])


def split_text(text, limit=MSG_LIMIT):
    """Telegram 4096 belgi chegarasi uchun matnni qatorlar bo'yicha bo'ladi."""
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            parts.append(line[:limit])
            line = line[limit:]
        if cur and len(cur) + len(line) + 1 > limit:
            parts.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        parts.append(cur)
    return parts or ["—"]


async def send_long(bot, chat_id, text, kb=None):
    parts = split_text(text)
    for i, p in enumerate(parts):
        await bot.send_message(chat_id, p, parse_mode=HTML, disable_web_page_preview=True,
                               reply_markup=kb if i == len(parts) - 1 else None)


async def reply(message, text, kb=None):
    await send_long(message.get_bot(), message.chat_id, text, kb)


async def detach(q):
    """Eski xabardagi tugmalarni olib tashlaydi (xabar matni saqlanib qoladi)."""
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass


async def show(q, text, kb=None, new=False):
    """Menyuni ko'rsatadi: odatda xabarni tahrirlaydi, new=True bo'lsa yangi xabar yuboradi."""
    parts = split_text(text)
    if not new and len(parts) == 1:
        try:
            await q.edit_message_text(parts[0], parse_mode=HTML, reply_markup=kb,
                                      disable_web_page_preview=True)
            return
        except BadRequest as ex:
            if "not modified" in str(ex).lower():
                return
            # masalan, xabar hujjat bo'lsa — yangi xabar yuboramiz
    if new:
        await detach(q)
    await reply(q.message, text, kb)


def get_groups():
    return load_json(F_GROUPS, [])


def group_by_idx(data, prefix):
    try:
        idx = int(data[len(prefix):])
    except (ValueError, TypeError):
        return None
    groups = get_groups()
    return groups[idx]["name"] if 0 <= idx < len(groups) else None


def groups_kb(prefix, extra=(), back="back_main"):
    rows = [[b(f"👥 {g['name']}", f"{prefix}{i}")] for i, g in enumerate(get_groups())]
    rows += [list(r) for r in extra]
    rows.append([b("◀️ Orqaga", back)])
    return InlineKeyboardMarkup(rows)


# ─── ADMINLAR ─────────────────────────────────────────────────────────────────

def get_admins():
    return set(load_json(F_ADMINS, [])) | SUPER_ADMINS


def is_admin(uid):
    return uid in get_admins()


def maybe_first_admin(uid):
    """ADMIN_ID berilmagan va admins.json umuman yo'q bo'lsa — birinchi foydalanuvchi admin bo'ladi.
    Fayl buzilgan holatda bu ishlamaydi (begona odam admin bo'lib qolmasligi uchun)."""
    if SUPER_ADMINS or file_exists(F_ADMINS):
        return False
    save_json(F_ADMINS, [uid])
    return True


# ─── O'QUVCHILAR ──────────────────────────────────────────────────────────────

def get_students(guruh):
    out = []
    for s in load_json(F_STUDENTS, {}).get(guruh, []):
        if isinstance(s, str):
            s = {"ism": s, "rolik": ""}
        out.append({"ism": s.get("ism", ""), "rolik": s.get("rolik", "") or ""})
    return [s for s in out if s["ism"]]


def save_students(guruh, students):
    data = load_json(F_STUDENTS, {})
    data[guruh] = students
    save_json(F_STUDENTS, data)


def skey(s):
    return norm(s["ism"])


def add_students(guruh, items):
    """items: [(rolik, ism)] → qo'shilgan ismlar ro'yxati (takrorlanganlar o'tkazib yuboriladi)."""
    students = get_students(guruh)
    have = {skey(s) for s in students}
    used_rolik = {s["rolik"] for s in students if s["rolik"]}
    added = []
    for rolik, ism in items:
        ism = re.sub(r"\s+", " ", ism).strip()
        if not ism or norm(ism) in have:
            continue
        rolik = rolik if rolik and rolik not in used_rolik else ""
        students.append({"ism": ism, "rolik": rolik})
        have.add(norm(ism))
        if rolik:
            used_rolik.add(rolik)
        added.append(ism)
    save_students(guruh, students)
    return added


def match_students(guruh, entries):
    """Fayldagi yozuvlarni guruh ro'yxati bilan solishtiradi.
    Avval ism bo'yicha, topilmasa rolik bo'yicha. Ism mos kelsa, rolik raqami eslab qolinadi.
    entries: [(rolik, ism, ...)]  →  (students, matched {kalit: (student, entry)}, unknown [entry])"""
    students = get_students(guruh)
    by_name = {skey(s): s for s in students}
    by_rolik = {s["rolik"]: s for s in students if s["rolik"]}
    matched, unknown, changed = {}, [], False
    for ent in entries:
        rolik, ism = ent[0], ent[1]
        st = by_name.get(norm(ism)) or (by_rolik.get(rolik) if rolik else None)
        if st is None:
            unknown.append(ent)
            continue
        if rolik and not st["rolik"] and rolik not in by_rolik:
            st["rolik"] = rolik
            by_rolik[rolik] = st
            changed = True
        matched[skey(st)] = (st, ent)
    if changed:
        save_students(guruh, students)
    seen, uniq = set(), []
    for ent in unknown:
        if norm(ent[1]) not in seen:
            seen.add(norm(ent[1]))
            uniq.append(ent)
    return students, matched, uniq


# ─── KANALLAR ─────────────────────────────────────────────────────────────────

def channels_for(guruh):
    return [c for c in load_json(F_CHANNELS, []) if not c.get("guruhlar") or guruh in c["guruhlar"]]


async def send_to_channels(bot, guruh, text, doc_builder=None, fname=None):
    sent, failed = [], []
    for ch in channels_for(guruh):
        try:
            await send_long(bot, ch["id"], text)
            if doc_builder:
                await bot.send_document(ch["id"], document=doc_builder(), filename=fname)
            sent.append(ch["name"])
        except TelegramError as ex:
            log.warning("Kanalga yuborilmadi (%s): %s", ch["name"], ex)
            failed.append(ch["name"])
    return sent, failed


def send_result_text(sent, failed):
    msg = []
    if sent:
        msg.append("✅ Yuborildi: " + ", ".join(e(x) for x in sent))
    if failed:
        msg.append("❌ Yuborilmadi: " + ", ".join(e(x) for x in failed)
                   + "\n<i>Bot kanalda admin bo'lishi va xabar yuborish ruxsati bo'lishi kerak.</i>")
    return "\n".join(msg) or "Bu guruhga biriktirilgan kanal yo'q."


# ─── EXCEL ────────────────────────────────────────────────────────────────────

def read_rows(path, suffix):
    import pandas as pd
    last = None
    for eng in (["xlrd"] if suffix == ".xls" else ["openpyxl"]) + [None]:
        try:
            return pd.read_excel(path, engine=eng, header=0).values.tolist()
        except Exception as ex:
            last = ex
    try:  # ba'zi tizimlar .xls nomi bilan aslida HTML jadval beradi
        return [r for t in pd.read_html(path) for r in t.values.tolist()]
    except Exception:
        pass
    raise ValueError(f"Faylni o'qib bo'lmadi: {last}")


async def download_rows(doc):
    low = (doc.file_name or "").lower()
    suffix = ".xls" if low.endswith(".xls") else ".xlsx"
    f = await doc.get_file()
    data = await f.download_as_bytearray()
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as t:
        t.write(data)
        p = t.name
    try:
        return await asyncio.to_thread(read_rows, p, suffix)  # bot qotib qolmasligi uchun alohida oqimda
    finally:
        try:
            os.unlink(p)
        except OSError:
            pass


def is_excel(doc):
    return bool(doc) and (doc.file_name or "").lower().endswith((".xls", ".xlsx"))


def make_excel(title, headers, rows, rangs, widths, left_cols=(0,), sheet="Hisobot"):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = sheet[:31]
    n = len(headers)
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    thin = Side(style="thin", color="999999")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=n)
    c = ws.cell(row=1, column=1, value=title)
    c.font = Font(bold=True, size=12, color="FFFFFF")
    c.fill = PatternFill("solid", start_color="0A1423")
    c.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 24

    for col, h in enumerate(headers, 1):
        cell = ws.cell(row=2, column=col, value=h)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", start_color="193050")
        cell.alignment = Alignment(horizontal="center")
        cell.border = border

    for r, (row, rang) in enumerate(zip(rows, rangs), 3):
        fill = PatternFill("solid", start_color=RANG_RANG.get(rang, "FFFFFF"))
        for col, val in enumerate(row, 1):
            cell = ws.cell(row=r, column=col, value=val)
            cell.fill = fill
            cell.border = border
            cell.alignment = Alignment(horizontal="left" if col - 1 in left_cols else "center")
    ws.freeze_panes = "A3"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


# ─── START / ASOSIY MENYU ─────────────────────────────────────────────────────

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.effective_message
    yangi = maybe_first_admin(user.id)
    if not is_admin(user.id):
        await msg.reply_text(
            "⛔ Bu bot faqat adminlar uchun.\n\n"
            f"Sizning ID: <code>{user.id}</code>\n"
            "<i>Admin bo'lish uchun shu raqamni bot egasiga yuboring.</i>",
            parse_mode=HTML)
        return ConversationHandler.END
    ctx.user_data.clear()
    text = f"👋 Assalomu alaykum, <b>{e(user.first_name)}</b>!"
    if yangi:
        text += "\n\n⭐ Siz birinchi admin sifatida ro'yxatga olindingiz."
    text += "\n\nBo'limni tanlang:"
    await msg.reply_text(text, parse_mode=HTML, reply_markup=main_kb())
    return MAIN


async def go_main(q, ctx, new=False):
    ctx.user_data.clear()
    await show(q, "🏠 <b>Asosiy menyu</b>", main_kb(), new=new)
    return MAIN


async def back_main_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    # "home" — natija xabarlaridan: natija o'chib ketmasin, menyu yangi xabarda chiqadi
    return await go_main(q, ctx, new=(q.data == "home"))


async def bekor_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    await update.effective_message.reply_text("Bekor qilindi. Qaytadan boshlash uchun /start")
    return ConversationHandler.END


async def main_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    d = q.data
    if d == "m_yoklama":
        return await y_guruh_show(q, ctx)
    if d == "m_test":
        return await t_guruh_show(q, ctx)
    if d == "m_guruh":
        return await g_menu_show(q, ctx)
    if d == "m_kanal":
        return await k_menu_show(q, ctx)
    if d == "m_backup":
        await send_backup(q.message)
    return MAIN


async def need_file(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("📎 Iltimos, Eval Bee'dan olingan .xls yoki .xlsx faylni yuboring.")


# ─── YO'QLAMA ─────────────────────────────────────────────────────────────────

async def y_guruh_show(q, ctx, new=False):
    if not get_groups():
        await show(q, "❌ Hali guruh yo'q. Avval «👥 Guruhlar» bo'limidan qo'shing.", back_kb(), new=new)
        return MAIN
    await show(q, "📋 <b>Yo'qlama</b>\n\nGuruhni tanlang:",
               groups_kb("yg:", extra=[[b("📈 Davomat statistikasi", "y_stat")]]), new=new)
    return Y_GURUH


async def y_guruh_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.data == "y_stat":
        return await stat_guruh_show(q, ctx, "y")
    guruh = group_by_idx(q.data, "yg:")
    if not guruh:
        return await y_guruh_show(q, ctx)
    ctx.user_data["guruh"] = guruh
    warn = ""
    if not get_students(guruh):
        warn = ("\n\n⚠️ Bu guruhda hali o'quvchilar ro'yxati yo'q. "
                "Fayldagi ismlarni keyin bitta tugma bilan ro'yxatga qo'shishingiz mumkin.")
    await show(q, f"📋 Yo'qlama — <b>{e(guruh)}</b>\n\n"
                  f"Eval Bee'dan olingan <b>.xls / .xlsx</b> faylni yuboring.{warn}",
               back_kb("m_yoklama"))
    return Y_FAYL


def yoklama_hisobot(guruh, entries):
    """Bugungi yo'qlamani saqlaydi va xabar matnlarini qaytaradi.
    Bir kunda qayta yuklansa — ikki marta sanalmaydi, bugungi yozuv yangilanadi."""
    students, matched, unknown = match_students(guruh, entries)
    sana = bugun()
    davomat = load_json(F_DAVOMAT, {})
    g = davomat.setdefault(guruh, {})
    qayta = sana.isoformat() in g

    ismlar = {k: st["ism"] for k, (st, _) in matched.items()}
    for ent in unknown:
        ismlar.setdefault(norm(ent[1]), ent[1])
    g[sana.isoformat()] = {"kelganlar": sorted(ismlar), "ismlar": ismlar, "vaqt": now().strftime("%H:%M")}
    save_json(F_DAVOMAT, davomat)

    if students:
        kelgan = sorted((st["ism"] for st, _ in matched.values()), key=str.lower)
        kelmagan = sorted((s["ism"] for s in students if skey(s) not in matched), key=str.lower)
    else:  # ro'yxat yo'q — fayldagi hamma kelgan hisoblanadi
        kelgan = sorted((ent[1] for ent in unknown), key=str.lower)
        kelmagan = []

    lines = [f"📋 <b>Yo'qlama — {e(guruh)}</b>", f"📅 {sana:%d.%m.%Y}", LINE,
             f"✅ <b>Kelganlar ({len(kelgan)} ta):</b>"]
    lines += [f"  {i}. {e(x)}" for i, x in enumerate(kelgan, 1)]
    if kelmagan:
        lines += ["", f"❌ <b>Kelmaganlar ({len(kelmagan)} ta):</b>"]
        lines += [f"  {i}. {e(x)}" for i, x in enumerate(kelmagan, 1)]
    if students:
        lines += ["", f"📈 Davomat: <b>{pct(len(matched), len(students))}%</b> ({len(matched)}/{len(students)})"]
    public = "\n".join(lines)

    extra = []
    if students and unknown:
        extra += ["", f"❔ <b>Ro'yxatda yo'q, lekin faylda bor ({len(unknown)} ta):</b>",
                  ", ".join(e(x[1]) for x in unknown),
                  "<i>Ism yozilishi farq qilishi yoki yangi o'quvchi bo'lishi mumkin. "
                  "Bu qism kanalga yuborilmaydi.</i>"]
    if qayta:
        extra += ["", "♻️ <i>Bugungi yo'qlama yangilandi (ikki marta sanalmaydi).</i>"]
    if not channels_for(guruh):
        extra += ["", "ℹ️ <i>Bu guruhga kanal biriktirilmagan.</i>"]
    unk_items = [(ent[0], ent[1]) for ent in unknown]
    return public, "\n".join(extra), unk_items


def y_natija_kb(guruh, unknown):
    rows = []
    if channels_for(guruh):
        rows.append([b("📤 Kanalga yuborish", "y_send")])
    if unknown:
        rows.append([b(f"➕ Ro'yxatda yo'qlarni guruhga qo'shish ({len(unknown)})", "add_unknown")])
    rows.append([b("📋 Boshqa guruh", "m_yoklama"), b("🏠 Menyu", "home")])
    return InlineKeyboardMarkup(rows)


async def y_fayl(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    guruh = ctx.user_data.get("guruh")
    if not guruh:
        await msg.reply_text("Sessiya tugagan. /start ni bosing.")
        return ConversationHandler.END
    if not is_excel(msg.document):
        await msg.reply_text("❌ .xls yoki .xlsx fayl yuboring.", reply_markup=back_kb("m_yoklama"))
        return Y_FAYL

    await msg.reply_text("⏳ Fayl o'qilmoqda...")
    try:
        rows = await download_rows(msg.document)
    except Exception as ex:
        log.exception("Yo'qlama faylini o'qishda xato")
        await msg.reply_text(f"❌ Faylni o'qib bo'lmadi: {e(ex)}", parse_mode=HTML,
                             reply_markup=back_kb("m_yoklama"))
        return Y_FAYL

    entries = []
    for r in rows:
        if len(r) <= COL_ISM:
            continue
        ism = cell_str(r[COL_ISM])
        if ism:
            entries.append((norm_rolik(r[COL_ROLIK]), ism))
    if not entries:
        await msg.reply_text("❌ Faylda o'quvchilar topilmadi (D ustunida ism bo'lishi kerak).",
                             reply_markup=back_kb("m_yoklama"))
        return Y_FAYL

    public, extra, unknown = yoklama_hisobot(guruh, entries)
    ctx.user_data.update(y_entries=entries, y_public=public, unknown=(guruh, unknown), sent=False)
    await reply(msg, public + extra, y_natija_kb(guruh, unknown))
    return Y_NATIJA


async def y_natija_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    d = q.data
    guruh = ctx.user_data.get("guruh")
    if d == "m_yoklama":
        await q.answer()
        return await y_guruh_show(q, ctx, new=True)
    if not guruh:
        await q.answer("Sessiya tugagan. /start ni bosing.", show_alert=True)
        return Y_NATIJA

    if d == "y_send":
        if ctx.user_data.get("sent"):
            await q.answer("Allaqachon yuborilgan.", show_alert=True)
            return Y_NATIJA
        await q.answer("Yuborilmoqda...")
        sent, failed = await send_to_channels(ctx.bot, guruh, ctx.user_data["y_public"])
        ctx.user_data["sent"] = bool(sent)
        await detach(q)
        await q.message.reply_text(send_result_text(sent, failed), parse_mode=HTML,
                                   reply_markup=InlineKeyboardMarkup([[b("📋 Boshqa guruh", "m_yoklama"),
                                                                       b("🏠 Menyu", "home")]]))
        return Y_NATIJA

    if d == "add_unknown":
        await q.answer()
        g, items = ctx.user_data.get("unknown", (guruh, []))
        added = add_students(g, items)
        await detach(q)
        # Hisobotni yangilangan ro'yxat bilan qayta tuzamiz
        public, extra, unknown = yoklama_hisobot(guruh, ctx.user_data["y_entries"])
        ctx.user_data.update(y_public=public, unknown=(guruh, unknown))
        await q.message.reply_text(f"✅ {len(added)} ta o'quvchi <b>{e(guruh)}</b> guruhiga qo'shildi.",
                                   parse_mode=HTML)
        await reply(q.message, public + extra, y_natija_kb(guruh, unknown))
        return Y_NATIJA

    await q.answer()
    return Y_NATIJA


# ─── TEST NATIJALARI ──────────────────────────────────────────────────────────

async def t_guruh_show(q, ctx, new=False):
    if not get_groups():
        await show(q, "❌ Hali guruh yo'q. Avval «👥 Guruhlar» bo'limidan qo'shing.", back_kb(), new=new)
        return MAIN
    await show(q, "📊 <b>Test natijalari</b>\n\nGuruhni tanlang:",
               groups_kb("tg:", extra=[[b("📈 Test statistikasi", "t_stat")]]), new=new)
    return T_GURUH


async def t_guruh_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.data == "m_test":
        return await t_guruh_show(q, ctx)
    if q.data == "t_stat":
        return await stat_guruh_show(q, ctx, "t")
    guruh = group_by_idx(q.data, "tg:")
    if not guruh:
        return await t_guruh_show(q, ctx)
    ctx.user_data["guruh"] = guruh
    await show(q, f"📊 Test — <b>{e(guruh)}</b>\n\nEval Bee'dan olingan <b>.xls / .xlsx</b> faylni yuboring.",
               back_kb("m_test"))
    return T_FAYL


async def t_fayl(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    guruh = ctx.user_data.get("guruh")
    if not guruh:
        await msg.reply_text("Sessiya tugagan. /start ni bosing.")
        return ConversationHandler.END
    if not is_excel(msg.document):
        await msg.reply_text("❌ .xls yoki .xlsx fayl yuboring.", reply_markup=back_kb("m_test"))
        return T_FAYL

    await msg.reply_text("⏳ Fayl o'qilmoqda...")
    try:
        rows = await download_rows(msg.document)
    except Exception as ex:
        log.exception("Test faylini o'qishda xato")
        await msg.reply_text(f"❌ Faylni o'qib bo'lmadi: {e(ex)}", parse_mode=HTML,
                             reply_markup=back_kb("m_test"))
        return T_FAYL

    entries = []
    for r in rows:
        if len(r) <= COL_BALL:
            continue
        ism = cell_str(r[COL_ISM])
        if not ism:
            continue
        v = r[COL_BALL]
        try:
            togri = 0 if v is None or (isinstance(v, float) and math.isnan(v)) else int(round(float(v)))
        except (TypeError, ValueError):
            continue  # sarlavha yoki matnli qator
        entries.append((norm_rolik(r[COL_ROLIK]), ism, max(togri, 0)))
    if not entries:
        await msg.reply_text("❌ Faylda natijalar topilmadi (D — ism, E — to'g'ri javoblar).",
                             reply_markup=back_kb("m_test"))
        return T_FAYL

    nomi = re.sub(r"[_]+", " ", os.path.splitext(msg.document.file_name)[0]).strip() or "Test"
    mx = max(x[2] for x in entries)
    ctx.user_data.update(t_entries=entries, t_nomi=nomi)
    await msg.reply_text(
        f"📊 <b>{e(nomi)}</b>\n"
        f"👥 {e(guruh)}  |  {len(entries)} ta o'quvchi  |  eng yuqori: {mx} ta to'g'ri\n\n"
        "Bu testda jami nechta savol bo'lgan?\n"
        "<i>Raqam yozing, masalan:</i> <code>30</code>\n"
        "<i>Test nomini o'zgartirish ham mumkin:</i> <code>30 | Kimyo 5-test</code>",
        parse_mode=HTML, reply_markup=back_kb("m_test"))
    return T_SAVOL


def reyting(natijalar):
    """Teng ball — teng o'rin (1, 1, 3, ...)."""
    natijalar.sort(key=lambda x: (-x["togri"], x["ism"].lower()))
    prev, orin = None, 0
    for i, n in enumerate(natijalar, 1):
        if n["togri"] != prev:
            orin, prev = i, n["togri"]
        n["orin"] = orin
    return natijalar


def test_excel(t):
    rows, rangs = [], []
    for n in t["natijalar"]:
        rows.append([n["orin"], n["ism"], f"{n['togri']}/{t['savol']}", f"{n['foiz']}%", HOLAT[n["rang"]]])
        rangs.append(n["rang"])
    for ism in t["qatnashmadi"]:
        rows.append(["—", ism, "—", "—", "Qatnashmadi"])
        rangs.append("kulrang")
    return make_excel(f"{t['nomi']}  |  {t['guruh']}  |  {t['sana']}",
                      ["O'rin", "Ism familiya", "To'g'ri", "Foiz", "Holat"],
                      rows, rangs, [8, 32, 12, 10, 16], left_cols=(1,), sheet="Test")


async def t_savol(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    guruh = ctx.user_data.get("guruh")
    entries = ctx.user_data.get("t_entries")
    if not guruh or not entries:
        await msg.reply_text("Sessiya tugagan. /start ni bosing.")
        return ConversationHandler.END

    txt = msg.text.strip()
    nomi = ctx.user_data.get("t_nomi", "Test")
    num = txt
    if "|" in txt:
        num, yangi = txt.split("|", 1)
        nomi = yangi.strip()[:80] or nomi
    try:
        savol = int(num.strip())
        if not 0 < savol <= 1000:
            raise ValueError
    except ValueError:
        await msg.reply_text("❌ Noto'g'ri raqam. Musbat son kiriting, masalan: 30")
        return T_SAVOL
    mx = max(x[2] for x in entries)
    if mx > savol:
        await msg.reply_text(f"❌ Faylda {mx} ta to'g'ri javob bor. Savollar soni kamida {mx} bo'lishi kerak.")
        return T_SAVOL

    students, matched, unknown = match_students(guruh, entries)
    natijalar = [{"key": k, "ism": st["ism"], "togri": ent[2]} for k, (st, ent) in matched.items()]
    natijalar += [{"key": norm(ent[1]), "ism": ent[1], "togri": ent[2]} for ent in unknown]
    for n in natijalar:
        n["foiz"] = pct(n["togri"], savol)
        n["rang"] = foiz_rang(n["foiz"])
    reyting(natijalar)
    qatnashmadi = sorted((s["ism"] for s in students if skey(s) not in matched), key=str.lower)

    # Saqlash: bir kunda shu nomli test qayta yuklansa — almashtiriladi, ikki marta sanalmaydi
    sana = bugun()
    testlar = load_json(F_TESTLAR, {})
    lst = testlar.setdefault(guruh, [])
    eski = len(lst)
    lst[:] = [t for t in lst if not (t["sana"] == sana.isoformat() and norm(t["nomi"]) == norm(nomi))]
    qayta = len(lst) != eski
    lst.append({"nomi": nomi, "sana": sana.isoformat(), "savol": savol,
                "natijalar": [{k: n[k] for k in ("key", "ism", "togri", "foiz")} for n in natijalar]})
    save_json(F_TESTLAR, testlar)

    sana_ko = f"{sana:%d.%m.%Y}"
    t = {"guruh": guruh, "nomi": nomi, "sana": sana_ko, "savol": savol,
         "natijalar": natijalar, "qatnashmadi": qatnashmadi}

    # 1) Admin uchun xulosa
    y, s, q_ = rang_soni(natijalar)
    avg = round(sum(n["foiz"] for n in natijalar) / len(natijalar))
    lines = [f"📊 <b>Test: {e(nomi)}</b>", f"👥 {e(guruh)}  |  📅 {sana_ko}",
             f"👤 Qatnashdi: {len(natijalar)} ta  |  📚 {savol} savol",
             f"📈 O'rtacha natija: <b>{avg}%</b>", "",
             f"🟢 80% va yuqori: {y} ta", f"🟡 60–79%: {s} ta", f"🔴 60% dan past: {q_} ta"]
    if qatnashmadi:
        lines += ["", f"⚪ <b>Qatnashmadi ({len(qatnashmadi)} ta):</b>", ", ".join(e(x) for x in qatnashmadi)]
    if students and unknown:
        lines += ["", f"❔ <b>Ro'yxatda yo'q ({len(unknown)} ta):</b>", ", ".join(e(x[1]) for x in unknown)]
    if qayta:
        lines += ["", "♻️ <i>Bugungi shu nomli test natijasi yangilandi (ikki marta sanalmaydi).</i>"]
    await reply(msg, "\n".join(lines))

    # 2) Excel jadval
    fname = f"test_{safe_fname(guruh)}_{sana:%d%m%Y}.xlsx"
    await msg.reply_document(document=test_excel(t), filename=fname, caption="📊 Test jadvali")

    # 3) Kanal uchun TOP-3
    top = [LINE, f"🏆 <b>{e(nomi)}</b>", f"📅 {sana_ko}  |  👥 {e(guruh)}", LINE, ""]
    for n in natijalar:
        if n["orin"] > 3 or n["togri"] == 0:
            break
        top.append(f"{MEDAL[n['orin']]} <b>{n['orin']}-o'rin:</b> {e(n['ism'])}")
        top.append(f"     📊 {n['togri']}/{savol} ball  |  {n['foiz']}%")
        top.append("")
    top += [LINE, TABRIK]
    top_text = "\n".join(top)

    ctx.user_data.update(t_last=t, t_top=top_text, t_fname=fname, sent=False,
                         unknown=(guruh, [(x[0], x[1]) for x in unknown]))
    rows = []
    if channels_for(guruh):
        rows.append([b("📤 Kanalga yuborish (TOP-3 + jadval)", "t_send")])
    else:
        top_text += "\n\nℹ️ <i>Bu guruhga kanal biriktirilmagan.</i>"
    if students and unknown:
        rows.append([b(f"➕ Ro'yxatda yo'qlarni guruhga qo'shish ({len(unknown)})", "add_unknown")])
    rows.append([b("📊 Boshqa test", "m_test"), b("🏠 Menyu", "home")])
    await reply(msg, top_text, InlineKeyboardMarkup(rows))
    return T_NATIJA


async def t_natija_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    d = q.data
    if d == "m_test":
        await q.answer()
        return await t_guruh_show(q, ctx, new=True)
    t = ctx.user_data.get("t_last")
    if not t:
        await q.answer("Sessiya tugagan. /start ni bosing.", show_alert=True)
        return T_NATIJA

    if d == "t_send":
        if ctx.user_data.get("sent"):
            await q.answer("Allaqachon yuborilgan.", show_alert=True)
            return T_NATIJA
        await q.answer("Yuborilmoqda...")
        sent, failed = await send_to_channels(ctx.bot, t["guruh"], ctx.user_data["t_top"],
                                              doc_builder=lambda: test_excel(t),
                                              fname=ctx.user_data["t_fname"])
        ctx.user_data["sent"] = bool(sent)
        await detach(q)
        await q.message.reply_text(send_result_text(sent, failed), parse_mode=HTML,
                                   reply_markup=InlineKeyboardMarkup([[b("📊 Boshqa test", "m_test"),
                                                                       b("🏠 Menyu", "home")]]))
        return T_NATIJA

    if d == "add_unknown":
        await q.answer()
        g, items = ctx.user_data.get("unknown", (t["guruh"], []))
        added = add_students(g, items)
        await detach(q)
        await q.message.reply_text(
            f"✅ {len(added)} ta o'quvchi <b>{e(g)}</b> guruhiga qo'shildi.\n"
            "<i>Ularning bugungi natijasi statistikada hisobga olinadi.</i>",
            parse_mode=HTML,
            reply_markup=InlineKeyboardMarkup(
                ([[b("📤 Kanalga yuborish", "t_send")]] if channels_for(g) and not ctx.user_data.get("sent") else [])
                + [[b("📊 Boshqa test", "m_test"), b("🏠 Menyu", "home")]]))
        return T_NATIJA

    await q.answer()
    return T_NATIJA


# ─── STATISTIKA (davomat va test uchun umumiy) ────────────────────────────────

def davomat_stat(guruh, s, en):
    recs = [r for d, r in load_json(F_DAVOMAT, {}).get(guruh, {}).items()
            if s.isoformat() <= d <= en.isoformat()]
    if not recs:
        return [], 0
    names = {skey(x): x["ism"] for x in get_students(guruh)}
    if not names:
        for r in recs:
            names.update(r.get("ismlar", {}))
    sets = [set(r.get("kelganlar", [])) for r in recs]
    jami = len(recs)
    rows = []
    for k, ism in names.items():
        kel = sum(k in st for st in sets)
        f = pct(kel, jami)
        rows.append({"ism": ism, "kelgan": kel, "jami": jami, "foiz": f, "rang": foiz_rang(f)})
    rows.sort(key=lambda r: (-r["foiz"], r["ism"].lower()))
    return rows, jami


def test_stat(guruh, s, en):
    tests = [t for t in load_json(F_TESTLAR, {}).get(guruh, [])
             if s.isoformat() <= t["sana"] <= en.isoformat()]
    if not tests:
        return [], 0
    names = {skey(x): x["ism"] for x in get_students(guruh)}
    if not names:
        for t in tests:
            for n in t["natijalar"]:
                names.setdefault(n["key"], n["ism"])
    rows = []
    for k, ism in names.items():
        fz = [n["foiz"] for t in tests for n in t["natijalar"] if n["key"] == k]
        avg = round(sum(fz) / len(fz)) if fz else None
        rows.append({"ism": ism, "ortacha": avg, "soni": len(fz), "jami": len(tests),
                     "rang": foiz_rang(avg) if fz else "kulrang"})
    rows.sort(key=lambda r: (r["ortacha"] is None, -(r["ortacha"] or 0), r["ism"].lower()))
    return rows, len(tests)


def davomat_text(guruh, davr, s, en, rows, jami):
    y, sa, qi = rang_soni(rows)
    t = [f"📋 <b>{e(guruh)} — {DAVR_NOM[davr]} davomat</b>", f"🗓 {oraliq_str(s, en)}  |  📚 {jami} ta dars",
         f"🟢 {y}   🟡 {sa}   🔴 {qi}", LINE]
    t += [f"{RANG_EMOJI[r['rang']]} {e(r['ism'])} — {r['kelgan']}/{r['jami']} ({r['foiz']}%)" for r in rows]
    return "\n".join(t)


def test_text(guruh, davr, s, en, rows, jami):
    y, sa, qi = rang_soni(rows)
    t = [f"📊 <b>{e(guruh)} — {DAVR_NOM[davr]} test natijalari</b>",
         f"🗓 {oraliq_str(s, en)}  |  🧪 {jami} ta test", f"🟢 {y}   🟡 {sa}   🔴 {qi}", LINE]
    for r in rows:
        if r["ortacha"] is None:
            t.append(f"⚪ {e(r['ism'])} — qatnashmagan")
        else:
            t.append(f"{RANG_EMOJI[r['rang']]} {e(r['ism'])} — {r['ortacha']}% ({r['soni']}/{r['jami']} test)")
    return "\n".join(t)


async def stat_guruh_show(q, ctx, kind):
    ctx.user_data["stat_kind"] = kind
    title = "📈 Davomat statistikasi" if kind == "y" else "📈 Test statistikasi"
    await show(q, f"<b>{title}</b>\n\nGuruhni tanlang:",
               groups_kb("sg:", back="m_yoklama" if kind == "y" else "m_test"))
    return STAT_GURUH


async def stat_davr_show(q, ctx):
    guruh = ctx.user_data["stat_guruh"]
    await show(q, f"📈 <b>{e(guruh)}</b> — davrni tanlang:", InlineKeyboardMarkup([
        [b("📅 Shu hafta", "sd:hafta"), b("🗓 Shu oy", "sd:oy")],
        [b("⏪ O'tgan hafta", "sd:ohafta"), b("⏪ O'tgan oy", "sd:ooy")],
        [b("◀️ Orqaga", "stat_back")],
    ]))
    return STAT_DAVR


async def stat_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    d = q.data
    kind = ctx.user_data.get("stat_kind", "y")
    if d == "m_yoklama":
        await q.answer()
        return await y_guruh_show(q, ctx)
    if d == "m_test":
        await q.answer()
        return await t_guruh_show(q, ctx)
    if d == "stat_back":
        await q.answer()
        return await stat_guruh_show(q, ctx, kind)
    if d.startswith("sg:"):
        await q.answer()
        guruh = group_by_idx(d, "sg:")
        if not guruh:
            return await stat_guruh_show(q, ctx, kind)
        ctx.user_data["stat_guruh"] = guruh
        return await stat_davr_show(q, ctx)

    guruh = ctx.user_data.get("stat_guruh")
    if not guruh:
        await q.answer()
        return await go_main(q, ctx)
    if d == "sd_back":
        await q.answer()
        return await stat_davr_show(q, ctx)

    if d.startswith(("sd:", "sx:")):
        davr = d[3:]
        if davr not in DAVR_NOM:
            await q.answer()
            return STAT_DAVR
        s, en = davr_oraligi(davr)
        if kind == "y":
            rows, jami = davomat_stat(guruh, s, en)
        else:
            rows, jami = test_stat(guruh, s, en)

        if not rows:
            await q.answer()
            what = "yo'qlama olinmagan" if kind == "y" else "test o'tkazilmagan"
            await show(q, f"📈 <b>{e(guruh)}</b> — {DAVR_NOM[davr]}\n🗓 {oraliq_str(s, en)}\n\n❌ Bu davrda {what}.",
                       back_kb("sd_back"))
            return STAT_DAVR

        if d.startswith("sx:"):
            await q.answer("Excel tayyorlanmoqda...")
            if kind == "y":
                buf = make_excel(f"{guruh} — {DAVR_NOM[davr]} davomat ({oraliq_str(s, en)}) | {jami} ta dars",
                                 ["Ism familiya", "Kelgan", "Jami dars", "Davomat"],
                                 [[r["ism"], r["kelgan"], r["jami"], f"{r['foiz']}%"] for r in rows],
                                 [r["rang"] for r in rows], [32, 10, 12, 12], sheet="Davomat")
                fname = f"davomat_{safe_fname(guruh)}_{davr}_{s:%d%m%Y}.xlsx"
            else:
                buf = make_excel(f"{guruh} — {DAVR_NOM[davr]} test ({oraliq_str(s, en)}) | {jami} ta test",
                                 ["Ism familiya", "O'rtacha", "Testlar", "Holat"],
                                 [[r["ism"], "—" if r["ortacha"] is None else f"{r['ortacha']}%",
                                   f"{r['soni']}/{r['jami']}", HOLAT[r["rang"]]] for r in rows],
                                 [r["rang"] for r in rows], [32, 12, 10, 16], sheet="Test statistika")
                fname = f"test_stat_{safe_fname(guruh)}_{davr}_{s:%d%m%Y}.xlsx"
            await q.message.reply_document(document=buf, filename=fname,
                                           caption=f"📥 {guruh} — {DAVR_NOM[davr]}")
            return STAT_DAVR

        await q.answer()
        text = (davomat_text if kind == "y" else test_text)(guruh, davr, s, en, rows, jami)
        await show(q, text, InlineKeyboardMarkup([
            [b("📥 Excel yuklab olish", f"sx:{davr}")],
            [b("◀️ Orqaga", "sd_back"), b("🏠 Menyu", "back_main")],
        ]))
        return STAT_DAVR

    await q.answer()
    return STAT_DAVR


# ─── AVTOMATIK HISOBOT ────────────────────────────────────────────────────────

async def auto_statistika(ctx: ContextTypes.DEFAULT_TYPE):
    """Har kuni belgilangan soatda ishga tushadi.
    Yakshanba — haftalik, oyning oxirgi kuni — oylik (ikkalasi bir kunga to'g'ri kelsa — ikkalasi ham)."""
    d = bugun()
    davrlar = []
    if d.weekday() == 6:
        davrlar.append("hafta")
    if (d + timedelta(days=1)).month != d.month:
        davrlar.append("oy")
    if not davrlar:
        return
    for davr in davrlar:
        s, en = davr_oraligi(davr, d)
        for g in get_groups():
            guruh = g["name"]
            if not channels_for(guruh):
                continue
            texts = []
            rows, jami = davomat_stat(guruh, s, en)
            if rows:
                texts.append(davomat_text(guruh, davr, s, en, rows, jami))
            rows, jami = test_stat(guruh, s, en)
            if rows:
                texts.append(test_text(guruh, davr, s, en, rows, jami))
            for text in texts:
                sent, failed = await send_to_channels(ctx.bot, guruh, text)
                log.info("Avto hisobot %s/%s: yuborildi=%s xato=%s", guruh, davr, sent, failed)


# ─── GURUHLAR VA O'QUVCHILAR ──────────────────────────────────────────────────

async def g_menu_show(q, ctx, new=False):
    groups = get_groups()
    data = load_json(F_STUDENTS, {})
    lines = ["👥 <b>Guruhlar va o'quvchilar</b>", ""]
    if groups:
        lines += [f"• {e(g['name'])} — {len(data.get(g['name'], []))} ta o'quvchi" for g in groups]
    else:
        lines.append("Hali guruh qo'shilmagan.")
    await show(q, "\n".join(lines), InlineKeyboardMarkup([
        [b("➕ Guruh qo'shish", "g_add"), b("🗑 Guruhni o'chirish", "g_del")],
        [b("👤 O'quvchi qo'shish", "g_sadd"), b("🚫 O'quvchini o'chirish", "g_sdel")],
        [b("📋 O'quvchilar ro'yxati", "g_list")],
        [b("◀️ Orqaga", "back_main")],
    ]), new=new)
    return G_MENU


async def g_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    d = q.data
    back = back_kb("g_menu")

    if d == "g_menu":
        return await g_menu_show(q, ctx)

    if d == "g_add":
        ctx.user_data["g_step"] = "add"
        await show(q, "➕ Yangi guruh nomini yozing (masalan: <code>11-A</code>):", back)
        return G_TEXT

    if d in ("g_del", "g_sadd", "g_sdel", "g_list"):
        if not get_groups():
            await show(q, "❌ Hali guruh yo'q.", back)
            return G_MENU
        title = {"g_del": "🗑 Qaysi guruhni o'chirmoqchisiz?",
                 "g_sadd": "👤 Qaysi guruhga o'quvchi qo'shasiz?",
                 "g_sdel": "🚫 Qaysi guruhdan o'quvchi o'chirasiz?",
                 "g_list": "📋 Qaysi guruh ro'yxatini ko'rasiz?"}[d]
        await show(q, title, groups_kb(f"{d}:", back="g_menu"))
        return G_MENU

    if d.startswith("g_del:"):
        guruh = group_by_idx(d, "g_del:")
        if not guruh:
            return await g_menu_show(q, ctx)
        ctx.user_data["del_guruh"] = guruh
        n = len(get_students(guruh))
        await show(q, f"⚠️ <b>{e(guruh)}</b> guruhi o'chirilsinmi?\n"
                      f"Ro'yxatdagi {n} ta o'quvchi ham o'chiriladi.\n"
                      "<i>(Statistika arxivda qoladi.)</i>",
                   InlineKeyboardMarkup([[b("✅ Ha, o'chirish", "g_delok"), b("❌ Bekor", "g_menu")]]))
        return G_MENU

    if d == "g_delok":
        guruh = ctx.user_data.pop("del_guruh", None)
        if guruh:
            save_json(F_GROUPS, [g for g in get_groups() if g["name"] != guruh])
            data = load_json(F_STUDENTS, {})
            data.pop(guruh, None)
            save_json(F_STUDENTS, data)
            await show(q, f"✅ <b>{e(guruh)}</b> guruhi o'chirildi.", back)
        return G_MENU

    if d.startswith("g_sadd:"):
        guruh = group_by_idx(d, "g_sadd:")
        if not guruh:
            return await g_menu_show(q, ctx)
        ctx.user_data.update(g_step="students", guruh=guruh)
        await show(q, f"👤 <b>{e(guruh)}</b> — o'quvchi qo'shish\n\n"
                      "Ism familiyalarni yozing. Bir nechta bo'lsa — har birini <b>yangi qatorga</b>:\n\n"
                      "<i>Ali Valiyev\nVali Aliyev</i>\n\n"
                      "<i>Ro'yxatni Excel'dan nusxalab tashlasangiz ham bo'ladi, raqamlar olib tashlanadi.</i>",
                   back)
        return G_TEXT

    if d.startswith("g_list:"):
        guruh = group_by_idx(d, "g_list:")
        if not guruh:
            return await g_menu_show(q, ctx)
        st = sorted(get_students(guruh), key=lambda s: s["ism"].lower())
        lines = [f"📋 <b>{e(guruh)}</b> — {len(st)} ta o'quvchi", ""]
        lines += [f"{i}. {e(s['ism'])}" + (f"  <i>(#{e(s['rolik'])})</i>" if s["rolik"] else "")
                  for i, s in enumerate(st, 1)] or ["Ro'yxat bo'sh."]
        await show(q, "\n".join(lines), back)
        return G_MENU

    if d.startswith("g_sdel:"):
        guruh = group_by_idx(d, "g_sdel:")
        if not guruh:
            return await g_menu_show(q, ctx)
        st = get_students(guruh)
        if not st:
            await show(q, "❌ Bu guruhda o'quvchilar yo'q.", back)
            return G_MENU
        ctx.user_data["guruh"] = guruh
        rows = [[b(f"👤 {s['ism']}", f"g_s:{i}")] for i, s in enumerate(st)]
        rows.append([b("◀️ Orqaga", "g_menu")])
        await show(q, f"🚫 <b>{e(guruh)}</b> — kimni o'chirasiz?", InlineKeyboardMarkup(rows))
        return G_MENU

    if d.startswith("g_s:"):
        guruh = ctx.user_data.get("guruh")
        st = get_students(guruh) if guruh else []
        try:
            s = st[int(d[4:])]
        except (ValueError, IndexError):
            return await g_menu_show(q, ctx)
        ctx.user_data["del_student"] = skey(s)
        await show(q, f"⚠️ <b>{e(s['ism'])}</b> ({e(guruh)}) o'chirilsinmi?",
                   InlineKeyboardMarkup([[b("✅ Ha", "g_sok"), b("❌ Bekor", "g_menu")]]))
        return G_MENU

    if d == "g_sok":
        guruh = ctx.user_data.get("guruh")
        key = ctx.user_data.pop("del_student", None)
        if guruh and key:
            st = get_students(guruh)
            qoldi = [s for s in st if skey(s) != key]
            save_students(guruh, qoldi)
            await show(q, "✅ O'quvchi o'chirildi." if len(qoldi) < len(st) else "Topilmadi.",
                       InlineKeyboardMarkup([[b("🚫 Yana o'chirish", "g_sdel"), b("◀️ Guruhlar", "g_menu")]]))
        return G_MENU

    return G_MENU


async def g_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    text = msg.text.strip()
    step = ctx.user_data.get("g_step")
    back = back_kb("g_menu", "◀️ Guruhlar")

    if step == "add":
        nom = re.sub(r"\s+", " ", text)[:60]
        groups = get_groups()
        if any(norm(g["name"]) == norm(nom) for g in groups):
            await msg.reply_text("⚠️ Bunday guruh allaqachon bor. Boshqa nom yozing:", reply_markup=back)
            return G_TEXT
        groups.append({"name": nom})
        save_json(F_GROUPS, groups)
        data = load_json(F_STUDENTS, {})
        data.setdefault(nom, [])
        save_json(F_STUDENTS, data)
        ctx.user_data.pop("g_step", None)
        await msg.reply_text(f"✅ <b>{e(nom)}</b> guruhi qo'shildi!", parse_mode=HTML,
                             reply_markup=InlineKeyboardMarkup([
                                 [b("👤 Shu guruhga o'quvchi qo'shish", f"g_sadd:{len(groups) - 1}")],
                                 [b("◀️ Guruhlar", "g_menu")]]))
        return G_MENU

    if step == "students":
        guruh = ctx.user_data.get("guruh")
        ismlar = [re.sub(r"^\s*\d+\s*[.)\-]?\s*", "", x).strip() for x in text.split("\n")]
        ismlar = [x for x in ismlar if x]
        oldin = {skey(s) for s in get_students(guruh)}
        added = add_students(guruh, [("", x) for x in ismlar])
        bor = [x for x in ismlar if norm(x) in oldin]
        lines = [f"✅ <b>{len(added)} ta o'quvchi qo'shildi</b> ({e(guruh)})"]
        lines += [f"  {i}. {e(n)}" for i, n in enumerate(added, 1)]
        if bor:
            lines += ["", "⚠️ Allaqachon bor: " + ", ".join(e(x) for x in bor)]
        lines += ["", "<i>Yana qo'shish uchun ismlarni yozishda davom eting.</i>"]
        await reply(msg, "\n".join(lines), back)
        return G_TEXT

    return G_MENU


# ─── KANALLAR ─────────────────────────────────────────────────────────────────

async def k_menu_show(q, ctx, new=False):
    chs = load_json(F_CHANNELS, [])
    lines = ["📢 <b>Kanallar</b>", ""]
    for ch in chs:
        gs = ", ".join(ch.get("guruhlar") or []) or "barcha guruhlar"
        lines.append(f"• <b>{e(ch['name'])}</b> (<code>{ch['id']}</code>)\n    ↳ {e(gs)}")
    if not chs:
        lines.append("Hali kanal ulanmagan.")
    lines += ["", "<i>Har bir kanalga faqat unga biriktirilgan guruh natijalari yuboriladi. "
                  "Biriktirishni o'zgartirish uchun kanalni qaytadan ulang.</i>"]
    rows = [[b("➕ Kanal ulash", "k_add")]]
    if chs:
        rows.append([b("🗑 Kanalni o'chirish", "k_del")])
    rows.append([b("◀️ Orqaga", "back_main")])
    await show(q, "\n".join(lines), InlineKeyboardMarkup(rows), new=new)
    return K_MENU


def k_groups_kb(ctx):
    tanlangan = ctx.user_data.setdefault("k_tanlangan", [])
    rows = [[b(("✅ " if g["name"] in tanlangan else "▫️ ") + g["name"], f"kg:{i}")]
            for i, g in enumerate(get_groups())]
    rows.append([b(("✅ " if not tanlangan else "▫️ ") + "Barcha guruhlar", "kg:all")])
    rows.append([b("💾 Saqlash", "kg:save")])
    return InlineKeyboardMarkup(rows)


def save_channel(ctx):
    chs = [c for c in load_json(F_CHANNELS, []) if c["id"] != ctx.user_data["k_id"]]
    ch = {"id": ctx.user_data["k_id"], "name": ctx.user_data["k_nom"],
          "guruhlar": list(ctx.user_data.get("k_tanlangan", []))}
    chs.append(ch)
    save_json(F_CHANNELS, chs)
    return ch


async def k_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    d = q.data

    if d == "k_menu":
        return await k_menu_show(q, ctx)

    if d == "k_add":
        ctx.user_data["k_step"] = "nom"
        await show(q, "📢 <b>Kanal ulash</b>\n\n1️⃣ Kanal yoki guruh nomini yozing\n"
                      "<i>(masalan: 11-A ota-onalar)</i>", back_kb("k_menu"))
        return K_TEXT

    if d == "k_del":
        chs = load_json(F_CHANNELS, [])
        rows = [[b(f"🗑 {ch['name']}", f"k_del:{i}")] for i, ch in enumerate(chs)]
        rows.append([b("◀️ Orqaga", "k_menu")])
        await show(q, "🗑 Qaysi kanalni o'chirasiz?", InlineKeyboardMarkup(rows))
        return K_MENU

    if d.startswith("k_del:"):
        chs = load_json(F_CHANNELS, [])
        try:
            ch = chs.pop(int(d[6:]))
            save_json(F_CHANNELS, chs)
            await q.answer(f"{ch['name']} o'chirildi")
        except (ValueError, IndexError):
            pass
        return await k_menu_show(q, ctx)

    if d.startswith("kg:"):
        if "k_id" not in ctx.user_data:
            return await k_menu_show(q, ctx)
        tanlangan = ctx.user_data.setdefault("k_tanlangan", [])
        v = d[3:]
        if v == "save":
            ch = save_channel(ctx)
            gs = ", ".join(ch["guruhlar"]) or "barcha guruhlar"
            for k in ("k_id", "k_nom", "k_step", "k_tanlangan"):
                ctx.user_data.pop(k, None)
            await show(q, f"✅ <b>{e(ch['name'])}</b> ulandi!\n\nYuboriladigan natijalar: <b>{e(gs)}</b>",
                       InlineKeyboardMarkup([[b("◀️ Kanallar", "k_menu"), b("🏠 Menyu", "back_main")]]))
            return K_MENU
        if v == "all":
            tanlangan.clear()
        else:
            guruh = group_by_idx(d, "kg:")
            if guruh:
                if guruh in tanlangan:
                    tanlangan.remove(guruh)
                else:
                    tanlangan.append(guruh)
        await show(q, f"3️⃣ <b>{e(ctx.user_data['k_nom'])}</b> kanaliga qaysi guruh natijalari yuborilsin?\n"
                      "<i>Bir nechtasini tanlash mumkin.</i>", k_groups_kb(ctx))
        return K_MENU

    return K_MENU


def forwarded_chat(msg):
    """Kanaldan forward qilingan xabardan kanalni aniqlaydi (PTB turli versiyalari uchun)."""
    fo = getattr(msg, "forward_origin", None)
    ch = getattr(fo, "chat", None)
    if ch:
        return ch
    try:
        return getattr(msg, "forward_from_chat", None)
    except Exception:
        return None


async def k_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    step = ctx.user_data.get("k_step")
    back = back_kb("k_menu")

    if step == "nom":
        if not msg.text:
            await msg.reply_text("Kanal nomini matn ko'rinishida yozing:", reply_markup=back)
            return K_TEXT
        ctx.user_data.update(k_nom=msg.text.strip()[:60], k_step="id")
        await msg.reply_text(
            f"📢 Nom: <b>{e(ctx.user_data['k_nom'])}</b>\n\n"
            "2️⃣ Endi kanalni ko'rsating — <b>istalgan usulda</b>:\n\n"
            "• <b>Eng oson:</b> kanaldagi istalgan postni shu botga <b>forward</b> qiling\n"
            "• yoki kanal manzilini yozing: <code>@kanal_nomi</code>\n"
            "• yoki ID raqamini yozing: <code>-1001234567890</code>\n"
            "  <i>(ID ni bilish uchun kanalda /get_id yozing)</i>\n\n"
            "⚠️ Oldin botni kanalga <b>admin</b> qilib, <b>xabar yuborish</b> ruxsatini bering.",
            parse_mode=HTML, reply_markup=back)
        return K_TEXT

    if step == "id":
        fchat = forwarded_chat(msg)
        if fchat:
            target = fchat.id
        elif msg.text:
            t = msg.text.strip().replace(" ", "")
            if t.startswith("@"):
                target = t
            elif "t.me/" in t:
                target = "@" + t.rsplit("/", 1)[-1]
            else:
                try:
                    target = int(t)
                except ValueError:
                    await msg.reply_text("❌ Noto'g'ri format. Post forward qiling, @manzil yoki ID yozing.",
                                         reply_markup=back)
                    return K_TEXT
        else:
            await msg.reply_text("❌ Post forward qiling, @manzil yoki ID yozing.", reply_markup=back)
            return K_TEXT

        await msg.reply_text("⏳ Kanal tekshirilmoqda...")
        try:
            chat = await ctx.bot.get_chat(target)
            test = await ctx.bot.send_message(chat.id, "✅ Bot ulandi — bu tekshiruv xabari.")
            try:
                await test.delete()
            except TelegramError:
                pass
        except Forbidden:
            await msg.reply_text(
                "❌ Bot bu kanalga xabar yubora olmayapti.\n\n<b>Qadamma-qadam:</b>\n"
                "1. Kanal sozlamalari → Administratorlar\n2. Botni qo'shing\n"
                "3. <b>Xabar yuborish (Post Messages)</b> ruxsatini yoqing\n4. Qaytadan urinib ko'ring",
                parse_mode=HTML, reply_markup=back)
            return K_TEXT
        except BadRequest as ex:
            err = str(ex).lower()
            if "not enough rights" in err or "administrator" in err:
                text = "❌ Botda <b>xabar yuborish</b> ruxsati yo'q. Kanal sozlamalarida yoqing va qayta urining."
            elif "not found" in err:
                text = ("❌ Kanal topilmadi.\n\nTekshiring:\n• ID/manzil to'g'rimi? (ID -100... bilan boshlanadi)\n"
                        "• Bot kanalga qo'shilganmi?")
            else:
                text = f"❌ Xato: {e(ex)}"
            await msg.reply_text(text, parse_mode=HTML, reply_markup=back)
            return K_TEXT

        ctx.user_data.update(k_id=chat.id, k_tanlangan=[], k_step="guruh")
        if not get_groups():
            ch = save_channel(ctx)
            await msg.reply_text(f"✅ <b>{e(ch['name'])}</b> ulandi! (barcha guruhlar uchun)",
                                 parse_mode=HTML, reply_markup=back_kb())
            return MAIN
        await msg.reply_text(
            f"✅ Kanal topildi: <b>{e(chat.title or chat.id)}</b>\n\n"
            f"3️⃣ <b>{e(ctx.user_data['k_nom'])}</b> kanaliga qaysi guruh natijalari yuborilsin?\n"
            "<i>Bir nechtasini tanlash mumkin.</i>",
            parse_mode=HTML, reply_markup=k_groups_kb(ctx))
        return K_MENU

    return K_MENU


# ─── BUYRUQLAR ────────────────────────────────────────────────────────────────

async def get_id_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    msg = update.effective_message
    try:
        await msg.reply_text(f"🆔 ID: <code>{chat.id}</code>\n📝 {e(chat.title or 'Shaxsiy chat')}",
                             parse_mode=HTML)
    except TelegramError as ex:
        log.warning("get_id javob bera olmadi: %s", ex)


async def yordam_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await update.effective_message.reply_text(
        "ℹ️ <b>Buyruqlar</b>\n\n"
        "/start — asosiy menyu\n"
        "/bekor — joriy amalni bekor qilish\n"
        "/get_id — chat yoki kanal ID sini bilish\n"
        "/backup — barcha ma'lumotlarning zaxira nusxasi\n"
        "/adminlar — adminlar ro'yxati\n"
        "/admin_qosh <code>ID</code> — admin qo'shish\n"
        "/admin_ochir <code>ID</code> — adminni o'chirish\n\n"
        f"⏰ Avtomatik hisobot: har yakshanba va oy oxirida soat {AUTO_STAT_HOUR}:00 da.",
        parse_mode=HTML)


async def admin_qosh_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    msg = update.effective_message
    if not ctx.args or not ctx.args[0].lstrip("-").isdigit():
        await msg.reply_text("Foydalanish: /admin_qosh 123456789\n"
                             "<i>ID ni bilish uchun o'sha odam botga /start yozsin.</i>", parse_mode=HTML)
        return
    uid = int(ctx.args[0])
    admins = load_json(F_ADMINS, [])
    if uid in admins or uid in SUPER_ADMINS:
        await msg.reply_text("⚠️ Allaqachon admin.")
        return
    admins.append(uid)
    save_json(F_ADMINS, admins)
    await msg.reply_text(f"✅ <code>{uid}</code> admin qilindi.", parse_mode=HTML)


async def admin_ochir_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    msg = update.effective_message
    if not ctx.args or not ctx.args[0].lstrip("-").isdigit():
        await msg.reply_text("Foydalanish: /admin_ochir 123456789")
        return
    uid = int(ctx.args[0])
    if uid in SUPER_ADMINS:
        await msg.reply_text("⛔ Bu asosiy admin (.env dagi ADMIN_ID) — o'chirib bo'lmaydi.")
        return
    admins = load_json(F_ADMINS, [])
    if uid not in admins:
        await msg.reply_text("Bunday admin yo'q.")
        return
    if len(get_admins()) <= 1:
        await msg.reply_text("⛔ Oxirgi adminni o'chirib bo'lmaydi.")
        return
    admins.remove(uid)
    save_json(F_ADMINS, admins)
    await msg.reply_text(f"✅ <code>{uid}</code> adminlikdan olindi.", parse_mode=HTML)


async def adminlar_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    lines = ["👮 <b>Adminlar</b>"]
    for uid in sorted(get_admins()):
        lines.append(f"• <code>{uid}</code>" + (" ⭐" if uid in SUPER_ADMINS else ""))
    await update.effective_message.reply_text("\n".join(lines), parse_mode=HTML)


async def send_backup(message):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(os.listdir(DATA_DIR)):
            if f.endswith(".json"):
                z.write(_path(f), f)
    buf.seek(0)
    await message.reply_document(document=buf, filename=f"zaxira_{now():%Y%m%d_%H%M}.zip",
                                 caption="💾 Barcha ma'lumotlar zaxira nusxasi. Xavfsiz joyda saqlang.")


async def backup_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if is_admin(update.effective_user.id):
        await send_backup(update.effective_message)


async def stale_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Sessiya tugagandan keyin eski tugmalar bosilsa."""
    await update.callback_query.answer("Sessiya tugagan. /start ni bosing.", show_alert=True)


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    log.error("Kutilmagan xato", exc_info=ctx.error)
    if isinstance(update, Update) and update.effective_chat and update.effective_chat.type == "private":
        try:
            await update.effective_message.reply_text(
                "⚠️ Kutilmagan xato yuz berdi. /start ni bosib qaytadan urinib ko'ring.")
        except Exception:
            pass


# ─── ISHGA TUSHIRISH ──────────────────────────────────────────────────────────

def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN topilmadi. .env faylida BOT_TOKEN=... ni yozing.")

    app = Application.builder().token(BOT_TOKEN).build()
    private = filters.ChatType.PRIVATE
    text = filters.TEXT & ~filters.COMMAND
    doc = filters.Document.ALL
    cq = CallbackQueryHandler

    states = {
        MAIN: [cq(main_cb)],
        Y_GURUH: [cq(y_guruh_cb)],
        Y_FAYL: [MessageHandler(doc, y_fayl), MessageHandler(~filters.COMMAND, need_file), cq(y_guruh_cb)],
        Y_NATIJA: [cq(y_natija_cb)],
        T_GURUH: [cq(t_guruh_cb)],
        T_FAYL: [MessageHandler(doc, t_fayl), MessageHandler(~filters.COMMAND, need_file), cq(t_guruh_cb)],
        T_SAVOL: [MessageHandler(text, t_savol), cq(t_guruh_cb)],
        T_NATIJA: [cq(t_natija_cb)],
        STAT_GURUH: [cq(stat_cb)],
        STAT_DAVR: [cq(stat_cb)],
        G_MENU: [cq(g_cb)],
        G_TEXT: [MessageHandler(text, g_text), cq(g_cb)],
        K_MENU: [cq(k_cb)],
        K_TEXT: [MessageHandler(~filters.COMMAND, k_text), cq(k_cb)],
    }
    # "Asosiy menyu" tugmasi har qanday holatda ishlaydi
    home = cq(back_main_cb, pattern=r"^(back_main|home)$")
    states = {k: [home, *v] for k, v in states.items()}

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start, filters=private)],
        states=states,
        fallbacks=[CommandHandler("start", start, filters=private), CommandHandler("bekor", bekor_cmd)],
        allow_reentry=True,
        per_user=True,
        per_chat=False,
        conversation_timeout=1800,
    )

    app.add_handler(conv)
    # /get_id kanallarda ham ishlashi uchun channel_post larni ham qabul qiladi
    app.add_handler(CommandHandler("get_id", get_id_cmd,
                                   filters=filters.UpdateType.MESSAGES | filters.UpdateType.CHANNEL_POSTS))
    app.add_handler(CommandHandler("yordam", yordam_cmd))
    app.add_handler(CommandHandler("help", yordam_cmd))
    app.add_handler(CommandHandler("admin_qosh", admin_qosh_cmd))
    app.add_handler(CommandHandler("admin_ochir", admin_ochir_cmd))
    app.add_handler(CommandHandler("adminlar", adminlar_cmd))
    app.add_handler(CommandHandler("backup", backup_cmd))
    app.add_handler(CallbackQueryHandler(stale_cb))
    app.add_error_handler(on_error)

    if app.job_queue:
        app.job_queue.run_daily(auto_statistika, time=dtime(AUTO_STAT_HOUR, 0, tzinfo=TZ), name="auto_stat")
        log.info("Avtomatik hisobot: har kuni %02d:00 (%s)", AUTO_STAT_HOUR, TZ)
    else:
        log.warning("JobQueue yo'q — avtomatik hisobot ishlamaydi. "
                    "O'rnating: pip install \"python-telegram-bot[job-queue]\"")

    log.info("Bot ishga tushdi. Ma'lumotlar papkasi: %s", os.path.abspath(DATA_DIR))
    asyncio.set_event_loop(asyncio.new_event_loop())  # Python 3.14 uchun
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    main()