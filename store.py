"""طبقة البيانات + منطق العمل لبرنامج Myshurance."""
import base64
import hashlib
import hmac
import html as html_lib
import io
import json
import queue
import re
import secrets
import smtplib
import ssl
import threading
import time
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

CAIRO = ZoneInfo("Africa/Cairo")

PROVIDERS = ["Sarwa Life", "Sarwa", "Orient", "AXA", "GIG Life", "Allianz"]
CLIENTS_MAP = {
    "90502239912": "مدرسه نيو سكول",
    "90502239913": "بوب ليدرز",
    "90502239934": "مدرسه ليدرز انترناشونال",
    "90502239932": "ليدرز كوليدج للخدمات التعليميه",
}
DEFAULT_START, DEFAULT_END = "2026-09-29", "2027-09-28"

REQ_TYPES = ["add", "delete", "replace", "upgrade"]
REQ_STATUSES = ["draft", "sent", "review", "done", "rejected", "cancelled"]
OPEN_STATUSES = ["draft", "sent", "review"]
TRANSITIONS = {
    "draft": ["sent", "cancelled"],
    "sent": ["review", "rejected", "cancelled"],
    "review": ["done", "rejected", "cancelled"],
    "rejected": ["draft"],
    "done": [],
    "cancelled": [],
}
REF_PREFIX = {"add": "ADD", "delete": "DEL", "replace": "REP", "upgrade": "UPG"}
DEPENDENCIES = ["PRINCIPAL", "SPOUSE", "CHILD", "OTHER"]

# حقول العضو اللي بتتنقل في طلب الإضافة
MEMBER_FIELDS = ["name", "staff_no", "card_no", "national_id", "phone", "dependency", "dob",
                 "gender", "category", "source_start", "source_end", "plan"]

COLS = {
    "members": ["name", "staff_no", "card_no", "national_id", "phone", "policy_no", "dependency", "dob",
                "gender", "category", "source_start", "source_end", "status", "termination_date", "portal_pw", "plan"],
    "requests": ["ref_no", "type", "member_id", "member_name", "staff_no", "policy_no", "effective_date",
                 "details", "payload", "status", "created_by", "updated_at"],
    "policies": ["policy_no", "type", "start_date", "end_date", "premium", "status"],
    "notifications": ["event", "message", "status", "attempts", "sent_at", "error"],
    "approvals": ["ref_no", "member_id", "member_name", "staff_no", "policy_no", "approval_type", "provider",
                  "hospital", "amount", "details", "status", "created_by", "decided_by", "updated_at"],
    "audit_log": ["actor", "role", "action", "entity", "ref", "details"],
    "insurance_providers": ["name", "code", "is_active", "email"],
    "client_companies": ["name", "provider_id", "policy_no", "is_active"],
    "app_users": ["username", "full_name", "role", "password_hash", "policies", "is_active", "created_by"],
}

TYPE_AR = {"add": "إضافة", "delete": "حذف", "replace": "بدل فاقد", "upgrade": "ترقية فئة"}
STATUS_AR = {"draft": "مسودة", "sent": "مُرسل", "review": "قيد المراجعة", "done": "تم التنفيذ",
             "rejected": "مرفوض", "cancelled": "ملغي"}
ICON = {"add": "🟢", "delete": "🔴", "replace": "🟡", "upgrade": "🔵"}


# ───────────────────────── أدوات عامة ─────────────────────────
def now_iso():
    return datetime.now(CAIRO).isoformat(timespec="seconds")


def nn(v):
    """يرجّع None للفاضي / NaN، وإلا القيمة (نصوص بتتقص)."""
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(v, str):
        v = v.strip()
        return v or None
    return v


def str_id(v):
    """أرقام وظيفية/كروت: يمنع 104.0 ويحافظ على الأصفار لو جاية نص."""
    v = nn(v)
    if v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def to_iso(v):
    v = nn(v)
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    s = str(v).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}.*", s):
        d = pd.to_datetime(s, errors="coerce")
    else:
        d = pd.to_datetime(s, dayfirst=True, errors="coerce")
    return None if pd.isna(d) else d.date().isoformat()


def fmt_date(v):
    iso = to_iso(v)
    return f"{iso[8:10]}/{iso[5:7]}/{iso[:4]}" if iso else "—"


def fmt_ts(v):
    v = nn(v)
    return str(v)[:16].replace("T", " ") if v else "—"


def norm_name(s):
    return re.sub(r"\s+", " ", str(nn(s) or "")).casefold()


def norm_gender(v):
    v = str(nn(v) or "").strip().lower()
    if v in ("m", "male", "ذكر", "1"):
        return "M"
    if v in ("f", "female", "أنثى", "انثى", "2"):
        return "F"
    return None


def norm_category(v):
    m = re.match(r"([A-D])(?:$|[\s\-_/])", str(nn(v) or "").strip().upper())
    return m.group(1) if m else None


def parse_nid(nid):
    """يستخرج تاريخ الميلاد والنوع من الرقم القومي المصري (14 رقم)."""
    nid = str(nn(nid) or "")
    if len(nid) != 14 or not nid.isdigit():
        return {}
    try:
        century, yy, mm, dd = int(nid[0]), int(nid[1:3]), int(nid[3:5]), int(nid[5:7])
        if century not in (2, 3):
            return {}
        year = (1900 if century == 2 else 2000) + yy
        return {"dob": date(year, mm, dd).isoformat(), "gender": "M" if int(nid[12]) % 2 == 1 else "F"}
    except ValueError:
        return {}


def secret(name):
    try:
        v = st.secrets.get(name)
    except Exception:
        return None
    return str(v) if v not in (None, "") else None


# ───────────────────────── الاتصال بـ Supabase ─────────────────────────
@st.cache_resource
def _connect():
    url, key = secret("SUPABASE_URL"), secret("SUPABASE_KEY")
    if not url or not key:
        return None, None
    try:
        from supabase import create_client
        return create_client(url, key), None
    except Exception as e:  # noqa: BLE001
        return None, str(e)


SB, SB_ERR = _connect()


def _mem():
    if "db" not in st.session_state:
        st.session_state.db = {k: [] for k in COLS}
        for no in CLIENTS_MAP:
            st.session_state.db["policies"].append({
                "id": str(uuid.uuid4()), "policy_no": no, "type": "p_health", "start_date": DEFAULT_START,
                "end_date": DEFAULT_END, "premium": 0, "status": "active", "created_at": now_iso()})
    return st.session_state.db


# ───────────────────────── CRUD ─────────────────────────
def _clean(table, row, drop_none):
    out = {}
    for k, v in row.items():
        if k not in COLS[table]:
            continue
        v = nn(v) if not isinstance(v, (dict, list)) else v
        if isinstance(v, (date, datetime)):
            v = v.isoformat()
        if v is None and drop_none:
            continue
        out[k] = v
    return out


SCOPED_TABLES = {"members", "requests", "approvals", "policies"}  # الجداول اللي الأدمن بيشوف منها مدارسه بس


def current_scope():
    """قايمة أرقام وثائق الأدمن الحالي، أو None (المدير والموظف والنظام: من غير فلترة)."""
    ss = st.session_state
    return list(ss.get("scope") or []) if ss.get("role") == "admin" else None


def in_scope(policy_no):
    sc = current_scope()
    return sc is None or str(nn(policy_no) or "") in sc


def load(table):
    """قراءة مفلترة تلقائياً: الأدمن بيشوف مدارسه بس. القراءة الكاملة للأرقام المرجعية في _load_raw."""
    df = _load_raw(table)
    sc = current_scope()
    if sc is not None and table in SCOPED_TABLES and "policy_no" in df.columns:
        df = df[df["policy_no"].astype(str).isin(sc)].reset_index(drop=True)
    return df


def _load_raw(table):
    cols = ["id"] + COLS[table] + ["created_at"]
    rows = []
    try:
        if SB:
            start = 0
            while True:
                chunk = (SB.table(table).select("*").order("created_at", desc=True).order("id")
                         .range(start, start + 999).execute().data)
                rows += chunk
                if len(chunk) < 1000:
                    break
                start += 1000
        else:
            rows = list(reversed(_mem()[table]))
    except Exception as e:  # noqa: BLE001
        st.error(f"{table}: {e}")
        rows = []
    return pd.DataFrame(rows, columns=cols) if rows else pd.DataFrame(columns=cols)


def insert(table, row):
    row = _clean(table, row, drop_none=True)
    if SB:
        res = SB.table(table).insert(row).execute()
        return res.data[0] if res.data else row
    rec = {**row, "id": str(uuid.uuid4()), "created_at": now_iso()}
    _mem()[table].append(rec)
    return rec


def insert_many(table, rows):
    rows = [_clean(table, r, drop_none=True) for r in rows]
    if not rows:
        return
    if SB:
        for i in range(0, len(rows), 200):
            SB.table(table).insert(rows[i:i + 200]).execute()
    else:
        for r in rows:
            _mem()[table].append({**r, "id": str(uuid.uuid4()), "created_at": now_iso()})


def update(table, rid, row):
    row = _clean(table, row, drop_none=False)
    if SB:
        SB.table(table).update(row).eq("id", rid).execute()
    else:
        for r in _mem()[table]:
            if r["id"] == rid:
                r.update(row)


# ───────────────────────── الأعضاء ─────────────────────────
def find_member(policy_no, staff_no=None, name=None, members=None):
    """يرجّع Series للعضو أو None. الأولوية للرقم الوظيفي ثم الاسم."""
    df = load("members") if members is None else members
    if df.empty:
        return None
    df = df[df["policy_no"].astype(str) == str(policy_no)]
    staff = str_id(staff_no)
    if staff:
        hit = df[df["staff_no"].map(str_id) == staff]
        if not hit.empty:
            return hit.iloc[0]
    if name:
        hit = df[df["name"].map(norm_name) == norm_name(name)]
        if not hit.empty:
            return hit.iloc[0]
    return None


ALIASES = {
    "staff_no": ["employee no", "employee number", "emp no", "staff no", "staff number", "staff id", "staff",
                 "الرقم الوظيفي", "الرقم الوظيفي staff number"],
    "name": ["employee name", "insured name", "member name", "full name", "name", "adherentname", "adherent name",
             "الاسم", "الاسم الكامل"],
    "card_no": ["card number", "card no", "card", "individual", "رقم كارت التأمين", "رقم الكارت"],
    "national_id": ["national id", "nid", "الرقم القومي"],
    "dob": ["date of birth", "dob", "d o b", "birth date", "birthdate", "تاريخ الميلاد"],
    "gender": ["gender", "sex", "النوع"],
    "category": ["category", "class", "tier", "الفئة"],
    "dependency": ["dependency", "relation", "relationship", "member type", "نوع العضو",
                   "نوع العضو dependency"],
    "source_start": ["start date", "effective date", "inception date", "firsteligibilitydate", "first eligibility date",
                     "تاريخ السريان بالمصدر"],
    "source_end": ["end date", "expiry date", "expiry", "expiry date ", "تاريخ الانتهاء بالمصدر"],
    "phone": ["phone", "mobile", "mobile number", "mobile no", "phone number", "رقم الموبايل", "الموبايل"],
    "plan": ["tsname", "plan", "plan name", "الخطة", "اسم الخطة"],
}


def _hn(s):
    return re.sub(r"\s+", " ", re.sub(r"[\.:_#]+", " ", str(s))).strip().lower()


def detect_columns(df):
    cols = {_hn(c): c for c in df.columns}
    return {f: cols[_hn(n)] for f, names in ALIASES.items() for n in names[::-1] if _hn(n) in cols}


_DEP_MAP = {"PRINCIPLE": "PRINCIPAL", "EMPLOYEE": "PRINCIPAL", "MAIN": "PRINCIPAL", "SELF": "PRINCIPAL",
            "WIFE": "SPOUSE", "HUSBAND": "SPOUSE", "SON": "CHILD", "DAUGHTER": "CHILD", "KID": "CHILD"}


def clean_staff(v):
    """رقم وظيفي: يشيل علامات الاقتباس اللي إكسل بيحطها قدام الأرقام ('13001')."""
    s = str_id(v)
    return (s.strip("'\"` \u2018\u2019").strip() or None) if s else None


def clean_name(v):
    s = re.sub(r"\s+", " ", str(v).replace("\xa0", " ")).strip()
    if re.search(r"[A-Za-z]", s):
        s = re.sub(r"\s+", " ", s.replace("\u0622", "")).strip()  # حرف "آ" الدخيل في الأسماء الإنجليزية (ترميز بايظ)
    return s


def clean_phone(v):
    d = re.sub(r"\D", "", str(nn(v) or ""))
    if len(d) == 10 and d.startswith("1"):  # إكسل بيشيل الصفر من أول الموبايل
        d = "0" + d
    return d or None


def rows_from_df(df, mapping):
    """mapping: field -> اسم عمود في الملف. المفاتيح اللي بتبدأ بـ _ للتقرير بس (مبتتحفظش)."""
    out = []
    for i, (_, r) in enumerate(df.iterrows()):
        g = lambda f: r.get(mapping[f]) if mapping.get(f) is not None else None  # noqa: E731
        name = nn(g("name"))
        if not name:
            continue
        nid = str_id(g("national_id"))
        good_nid = bool(nid and nid.isdigit() and len(nid) == 14)
        dep = str(nn(g("dependency")) or "").strip().upper()
        plan = nn(g("plan"))
        row = {
            "name": clean_name(name), "staff_no": clean_staff(g("staff_no")), "card_no": str_id(g("card_no")),
            "national_id": nid if good_nid else None,
            "phone": clean_phone(g("phone")),
            "dob": to_iso(g("dob")), "gender": norm_gender(g("gender")), "category": norm_category(g("category")),
            "dependency": _DEP_MAP.get(dep, dep) or None,
            "source_start": to_iso(g("source_start")), "source_end": to_iso(g("source_end")),
            "plan": str(plan) if plan else None,
            "_nid_raw": nid, "_row": i + 2,
        }
        out.append(row)
    return out


def _public(row):
    return {k: v for k, v in row.items() if not k.startswith("_")}


def import_report(rows, total_rows=None):
    """تقرير قبل التنفيذ: أعداد + مشاكل لازم تتراجع. يرجّع dict."""
    from collections import Counter
    issues = []
    nids, staffs = Counter(r["national_id"] for r in rows if r["national_id"]), Counter(r["staff_no"] for r in rows if r["staff_no"])
    for r in rows:
        def bad(kind):
            issues.append({"row": r["_row"], "name": r["name"], "kind": kind})
        if not r["national_id"]:
            bad("nid_invalid" if r.get("_nid_raw") else "nid_missing")
        elif nids[r["national_id"]] > 1:
            bad("nid_dup")
        if r["staff_no"] and staffs[r["staff_no"]] > 1:
            bad("staff_dup")
        if not r["staff_no"]:
            bad("staff_missing")
        if not r["dob"]:
            bad("dob_missing")
    return {"total": len(rows), "skipped": (total_rows - len(rows)) if total_rows is not None else 0,
            "by_dep": dict(Counter(r["dependency"] or "—" for r in rows)),
            "by_plan": dict(Counter(r["plan"] or "—" for r in rows)),
            "issues": issues}


def upsert_members(policy_no, rows):
    """يستورد صفوف الماستر: العضو (بالرقم الوظيفي أو الاسم) يتحدّث، والجديد يتضاف.
    مبيمسحش حد، ومبيغيّرش حالة العضوية. يرجّع (جديد، متحدّث، من غير تغيير)."""
    if not in_scope(policy_no):
        raise PermissionError("policy out of scope")
    existing = load("members")
    existing = existing[existing["policy_no"].astype(str) == str(policy_no)]
    by_staff, by_name, rec = {}, {}, {}
    for r in existing.to_dict("records"):
        rec[r["id"]] = r
        if str_id(r["staff_no"]):
            by_staff[str_id(r["staff_no"])] = r["id"]
        by_name[norm_name(r["name"])] = r["id"]
    new_rows, updated, same = [], 0, 0
    for row in map(_public, rows):
        key = row.get("staff_no")
        rid = by_staff.get(key) if key else by_name.get(norm_name(row["name"]))
        if rid is None:
            new_rows.append({**row, "policy_no": policy_no, "status": "active"})
            tag = f"new{len(new_rows)}"
            if key:
                by_staff[key] = tag
            by_name[norm_name(row["name"])] = tag
            continue
        if rid.startswith("new"):  # مكرر جوه نفس الشيت
            same += 1
            continue
        old = rec[rid]
        changes = {k: v for k, v in row.items() if v is not None and nn(old.get(k)) != v}
        if changes:
            update("members", rid, changes)
            updated += 1
        else:
            same += 1
    insert_many("members", new_rows)
    return len(new_rows), updated, same


# ───────────────────────── الوثائق ─────────────────────────
def policies_df():
    df = load("policies")
    rows = {str(r["policy_no"]): r for r in df.to_dict("records")}
    out = []
    all_schools = _schools()["schools"]
    for no, school in clients().items():
        r = rows.pop(no, {})
        out.append({"policy_no": no, "school": school, "start_date": to_iso(r.get("start_date")),
                    "end_date": to_iso(r.get("end_date"))})
    for no in [n for n in rows if n in all_schools]:  # مدرسة معطّلة: مش بتظهر
        rows.pop(no)
    for no, r in rows.items():
        out.append({"policy_no": no, "school": "", "start_date": to_iso(r.get("start_date")),
                    "end_date": to_iso(r.get("end_date"))})
    df = pd.DataFrame(out, columns=["policy_no", "school", "start_date", "end_date"]).astype(object)
    return df.where(df.notna(), None)  # الفاضي يفضل None مش NaN


def save_policy_dates(policy_no, start, end):
    if not in_scope(policy_no):
        raise PermissionError("policy out of scope")
    row = {"policy_no": policy_no, "type": "p_health", "start_date": to_iso(start), "end_date": to_iso(end),
           "status": "active"}
    if SB:
        SB.table("policies").upsert(_clean("policies", row, False), on_conflict="policy_no").execute()
        return
    for r in _mem()["policies"]:
        if r["policy_no"] == policy_no:
            r.update(row)
            return
    insert("policies", row)


# ───────────────────────── الإشعارات (واتساب عبر جدول notifications) ─────────────────────────
def _t():
    return datetime.now(CAIRO).strftime("%Y-%m-%d %H:%M")


def _ctx(req):
    pol = nn(req.get("policy_no")) or "—"
    school = school_name(pol)
    return pol, f" ({school})" if school else ""


def msg_created(req, user):
    typ, (pol, school) = req["type"], _ctx(req)
    lines = [f"{ICON[typ]} طلب {TYPE_AR[typ]} جديد", f"المرجع: {req['ref_no']}",
             f"العضو: {req.get('member_name') or '—'}"]
    if nn(req.get("staff_no")):
        lines.append(f"الرقم الوظيفي: {req['staff_no']}")
    lines.append(f"الوثيقة: {pol}{school}")
    if typ == "delete" and nn(req.get("effective_date")):
        lines.append(f"تاريخ الحذف: {fmt_date(req['effective_date'])}")
    if typ == "upgrade":
        p = _payload(req)
        lines.append(f"الفئة: {p.get('old_category') or '—'} ← {p.get('new_category') or '—'}")
    return "\n".join(lines + [f"بواسطة: {user or '—'}", f"الوقت: {_t()}"])


def msg_status(req, old, new, user):
    typ, (pol, school) = req["type"], _ctx(req)
    lines = [f"🔄 الطلب {req['ref_no']} ({TYPE_AR[typ]}) اتغيرت حالته",
             f"من: {STATUS_AR[old]} ← إلى: {STATUS_AR[new]}",
             f"العضو: {req.get('member_name') or '—'}", f"الوثيقة: {pol}{school}"]
    if new == "done" and typ == "add":
        lines.append("✅ تم تفعيل العضو في الوثيقة")
    elif new == "done" and typ == "delete":
        lines.append("⛔ تم إنهاء عضوية العضو (السجل محفوظ)")
    elif new == "done" and typ == "upgrade":
        lines.append(f"⬆ تم تغيير الفئة إلى {_payload(req).get('new_category') or '—'}")
    return "\n".join(lines + [f"بواسطة: {user or '—'}", f"الوقت: {_t()}"])


def notify_import(policy_no, new, upd, same, user):
    pol, school = _ctx({"policy_no": policy_no})
    notify("master_import", "\n".join([
        "📥 استيراد ماستر Allianz", f"الوثيقة: {pol}{school}",
        f"جديد: {new} | اتحدّث: {upd} | بدون تغيير: {same}", f"بواسطة: {user or '—'}", f"الوقت: {_t()}"]))
    audit("member_import", "policy", policy_no, f"new {new} | updated {upd} | same {same}")


def import_new_client(name, policy_no, provider_name, provider_email, rows, start, end, user):
    """عميل جديد من شيت: يضيف العميل (لو مش موجود) + الأعضاء + تواريخ الوثيقة. يرجّع (نتيجة، كود_خطأ)."""
    rows = [r for r in rows if nn(r.get("name"))]
    if not rows:
        return None, "err_import_empty"
    no = re.sub(r"\s+", "", str(nn(policy_no) or ""))
    created = False
    if no not in school_list():
        rec, err = add_school(name, no, provider_name, provider_email)
        if err:
            return None, err
        created = True
    elif not in_scope(no):
        return None, "err_scope"
    new, upd, same = upsert_members(no, rows)
    if to_iso(start) or to_iso(end):
        save_policy_dates(no, start, end)
    notify_import(no, new, upd, same, user)
    audit("client_imported", "school", no, f"{nn(name)} | new {new} | updated {upd} | created={created}")
    return {"policy_no": no, "created": created, "new": new, "upd": upd, "same": same}, None


def notify_policy(policy_no, start, end, user):
    pol, school = _ctx({"policy_no": policy_no})
    notify("policy_dates", "\n".join([
        "📅 تعديل تواريخ وثيقة", f"الوثيقة: {pol}{school}",
        f"من {fmt_date(start)} إلى {fmt_date(end)}", f"بواسطة: {user or '—'}", f"الوقت: {_t()}"]))
    audit("policy_dates", "policy", policy_no, f"{to_iso(start)} -> {to_iso(end)}")


def notify(event, message, attach=None):
    try:
        insert("notifications", {"event": event, "message": message, "status": "pending", "attempts": 0})
    except Exception as e:  # noqa: BLE001 - الإشعار ميوقفش الشغل
        st.warning(f"notifications: {e}")
    send_email_async(event, message, attach)  # نسخة على الإيميل في نفس اللحظة (لو متظبط)


# ───────────────────────── إشعارات الإيميل (نسخة من إشعار الواتس اب) ─────────────────────────
_MAIL_RE = re.compile(r"[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+")
_EMAIL_STATE = {"last_error": None, "last_ok": None}
_MAIL_Q = queue.Queue()
_mail_lock = threading.Lock()
_mail_worker = None
BURST_SECONDS = 1.0  # إشعارات كتير في ثانية واحدة (زي تعليم 30 طلب) بتتجمّع في إيميل واحد


def email_cfg():
    """إعدادات الإرسال من Secrets، أو None لو الإيميل مش متظبط. NOTIFY_EMAIL لو فاضي بيتبعت لإيميل المرسل نفسه."""
    user, pw = secret("SMTP_USER"), secret("SMTP_PASSWORD")
    if not user or not pw:
        return None
    to = _MAIL_RE.findall(secret("NOTIFY_EMAIL") or user)
    if not to:
        return None
    sec = (secret("SMTP_SECURITY") or "").lower()
    port = int(secret("SMTP_PORT") or (465 if sec == "ssl" else 587))
    return {"host": secret("SMTP_HOST") or "smtp.gmail.com", "port": port,
            "security": sec or ("ssl" if port == 465 else "starttls"), "user": user,
            "password": pw.replace(" ", ""), "from": secret("SMTP_FROM") or user, "to": to}


def email_state():
    return dict(_EMAIL_STATE)


def _request_attachment(rec):
    """بيحفظ الطلب عشان يتحوّل لملف مرفق (Census List للإضافة/الحذف/الترقية) أو None لو الإرفاق مقفول."""
    if (secret("EMAIL_ATTACH") or "").lower() in ("false", "0", "no", "off"):
        return None
    pol = str(rec.get("policy_no") or "")
    return {"rtype": rec["type"], "policy": pol, "rec": dict(rec), "school": school_name(pol)}


_TYPE_WORD = {"add": "Addition", "delete": "Deletion", "upgrade": "Upgrade", "replace": "Replacement",
              "mixed": "Requests"}


def _safe_part(v, limit=50):
    """جزء من اسم ملف: بيشيل الرموز اللي ويندوز ما بيقبلهاش ويبدّل المسافات بشرطة."""
    v = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", str(v or "")).strip()
    return re.sub(r"\s+", "-", v)[:limit].strip("-._")


def census_filename(rtype, recs, school, policy=None, day=None):
    """طلب واحد: اسم العضو_رقمه_المدرسة_النوع.xlsx . أكتر من طلب: المدرسة_النوع_عدد_التاريخ.xlsx"""
    day = day or datetime.now(CAIRO).strftime("%Y-%m-%d")
    word = _TYPE_WORD.get(rtype, rtype)
    if len(recs) == 1:
        r = recs[0]
        parts = [r.get("member_name"), str_id(_payload(r).get("staff_no")) or str_id(r.get("staff_no")), school or policy,
                 word]
    else:
        parts = [school or policy, word, f"{len(recs)}-members" if rtype != "mixed" else f"{len(recs)}-requests", day]
    return "_".join(x for x in (_safe_part(p) for p in parts) if x)[:150] + ".xlsx"


def _attachments_from(items):
    """ملف لكل وثيقة. طلب واحد: باسم العضو ورقمه والمدرسة. أكتر من طلب: باسم المدرسة والعدد.
    Allianz: الإضافة والحذف والترقية في ملف Census (3 صفحات). GlobeMed: ملف منفصل للإضافة وملف للحذف بتمبلتهم.
    بدل الفاقد في ملف بسيط لوحده."""
    census, repl, gm = {}, {}, {}
    for a in items:
        if not a:
            continue
        if a["rtype"] in GM_COLS and export_style(a["policy"]) == "globemed":
            gm.setdefault((a["policy"], a["rtype"]), []).append(a)
        else:
            (census if a["rtype"] in CENSUS_COLS else repl).setdefault(a["policy"], []).append(a)
    files = []
    for (pol, rt), lst in gm.items():
        recs = [x["rec"] for x in lst]
        files.append((census_filename(rt, recs, lst[0].get("school"), pol),
                      globemed_workbook(rt, globemed_df(rt, pd.DataFrame(recs)))))
    for pol, lst in census.items():
        types = {x["rtype"] for x in lst}
        frames = {rt: census_df(rt, pd.DataFrame([x["rec"] for x in lst if x["rtype"] == rt])) for rt in types}
        name = census_filename(next(iter(types)) if len(types) == 1 else "mixed", [x["rec"] for x in lst],
                               lst[0].get("school"), pol)
        files.append((name, census_workbook(frames)))
    for pol, lst in repl.items():
        name = census_filename("replace", [x["rec"] for x in lst], lst[0].get("school"), pol)
        files.append((name, to_excel_bytes(export_df("replace", pd.DataFrame([x["rec"] for x in lst])))))
    return files


def _build_email(cfg, subject, text, event=None, attachments=()):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr(("Myshurance", cfg["from"]))
    msg["To"] = ", ".join(cfg["to"])
    if event:
        msg["X-Myshurance-Event"] = event
    msg.set_content(text)
    body = html_lib.escape(text)
    msg.add_alternative(
        '<div dir="rtl" style="font-family:Tahoma,Arial,sans-serif;font-size:15px;line-height:1.7;'
        f'white-space:pre-line;text-align:right">{body}</div>', subtype="html")
    for name, data in attachments:
        msg.add_attachment(data, maintype="application",
                           subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename=name)
    return msg


def send_email_now(cfg, subject, text, event=None, attachments=()):
    """بيبعت فوراً ويرجّع None لو نجح أو نص الخطأ. (من غير ما يطبع أو يخزّن الباسورد)."""
    try:
        msg = _build_email(cfg, subject, text, event, attachments)
        ctx = ssl.create_default_context()  # بيتأكد من شهادة السيرفر
        if cfg["security"] == "ssl":
            server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=15, context=ctx)
        else:
            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=15)
        with server:
            if cfg["security"] == "starttls":
                server.starttls(context=ctx)
            if cfg["security"] != "none":
                server.login(cfg["user"], cfg["password"])
            server.send_message(msg)
        _EMAIL_STATE.update(last_ok=datetime.now(CAIRO).strftime("%Y-%m-%d %H:%M"), last_error=None)
        return None
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}".replace(cfg.get("password") or "\0", "***")[:300]
        _EMAIL_STATE["last_error"] = err
        return err


def _mail_loop():
    while True:
        batch = [_MAIL_Q.get()]
        end = time.time() + BURST_SECONDS
        while time.time() < end:
            try:
                batch.append(_MAIL_Q.get(timeout=max(0.05, end - time.time())))
            except queue.Empty:
                break
        cfg = batch[0][0]
        if len(batch) == 1:
            _, subject, text, event, _a = batch[0]
        else:
            subject = f"[Myshurance] {len(batch)} إشعارات"
            text = ("\n\n" + "─" * 18 + "\n\n").join(b[2] for b in batch)
            event = "digest"
        try:
            files = _attachments_from([b[4] for b in batch])
        except Exception:  # noqa: BLE001 - لو الإرفاق فشل نبعت الإيميل من غيره
            files = []
        if send_email_now(cfg, subject, text, event, files) is not None:
            time.sleep(3)
            send_email_now(cfg, subject, text, event, files)  # محاولة تانية لو الأولى فشلت


def send_email_async(event, message, attach=None):
    cfg = email_cfg()
    if not cfg:
        return
    global _mail_worker
    first = next((ln.strip() for ln in str(message).splitlines() if ln.strip()), event)
    _MAIL_Q.put((cfg, f"[Myshurance] {first}"[:110], str(message), event, attach))
    with _mail_lock:
        if _mail_worker is None or not _mail_worker.is_alive():
            _mail_worker = threading.Thread(target=_mail_loop, daemon=True)
            _mail_worker.start()


def audit(action, entity, ref=None, details=None, actor=None, role=None):
    """سجل تدقيق: مين عمل إيه ومتى. بيتسجل تلقائياً ومفيش في البرنامج أي تعديل أو مسح فيه.
    لو الجدول مش موجود بيظهر تحذير مرة واحدة في الجلسة ومبيوقفش الشغل."""
    ss = st.session_state
    try:
        insert("audit_log", {"actor": actor or ss.get("user_name") or "—", "role": role or ss.get("role"),
                             "action": action, "entity": entity, "ref": ref, "details": details})
    except Exception as e:  # noqa: BLE001
        if not ss.get("_audit_warned"):
            ss["_audit_warned"] = True
            st.warning(f"audit_log: {e}")


# ───────────────────────── الطلبات ─────────────────────────
def next_ref(rtype):
    prefix = f"REQ-{REF_PREFIX[rtype]}-{datetime.now(CAIRO).year}-"
    nums = [int(x[len(prefix):]) for x in _load_raw("requests")["ref_no"].dropna().astype(str)
            if x.startswith(prefix) and x[len(prefix):].isdigit()]
    return f"{prefix}{(max(nums) if nums else 0) + 1:04d}"


def _json_safe(d):
    return {k: (v.isoformat() if isinstance(v, (date, datetime)) else nn(v)) for k, v in d.items()}


def create_request(rtype, policy_no, member_name, payload, user, member_id=None, staff_no=None,
                   effective_date=None, details=None):
    if not in_scope(policy_no):
        raise PermissionError("policy out of scope")
    rec = insert("requests", {
        "ref_no": next_ref(rtype), "type": rtype, "member_id": member_id, "member_name": member_name,
        "staff_no": staff_no, "policy_no": policy_no, "effective_date": to_iso(effective_date),
        "details": details, "payload": _json_safe(payload), "status": "draft", "created_by": user or None})
    rec = {**rec, "type": rtype, "member_name": member_name, "staff_no": staff_no, "policy_no": policy_no,
           "effective_date": to_iso(effective_date)}
    notify("request_created", msg_created(rec, user), attach=_request_attachment(rec))
    audit("request_created", "request", rec.get("ref_no"), f"{rtype} | {member_name} | {policy_no}")
    return rec


def _open_requests(reqs, rtype, policy_no, member_id=None, staff_no=None, name=None):
    df = reqs[(reqs["type"] == rtype) & (reqs["status"].isin(OPEN_STATUSES))
              & (reqs["policy_no"].astype(str) == str(policy_no))]
    if member_id:
        return df[df["member_id"] == member_id]
    if staff_no:
        return df[df["staff_no"].map(str_id) == str_id(staff_no)]
    return df[df["member_name"].map(norm_name) == norm_name(name)]


def create_add_request(policy_no, data, effective_date, user):
    """يرجّع (الطلب، None) أو (None، مفتاح رسالة الخطأ)."""
    name = nn(data.get("name"))
    if not name:
        return None, "err_name"
    if not policy_no:
        return None, "err_policy"
    d = {k: nn(data.get(k)) for k in MEMBER_FIELDS}
    d["name"], d["staff_no"], d["card_no"] = str(name), str_id(d["staff_no"]), str_id(d["card_no"])
    if d["national_id"]:
        d["national_id"] = str_id(d["national_id"])
        info = parse_nid(d["national_id"])
        if not info:
            return None, "err_nid"
        d["dob"], d["gender"] = to_iso(d["dob"]) or info["dob"], norm_gender(d["gender"]) or info["gender"]
    d.update(dob=to_iso(d["dob"]), gender=norm_gender(d["gender"]), category=norm_category(d["category"]),
             source_start=to_iso(d["source_start"]), source_end=to_iso(d["source_end"]),
             dependency=(str(d["dependency"]).upper() if d["dependency"] else None))
    ex = find_member(policy_no, d["staff_no"], d["name"])
    if ex is not None and (nn(ex["status"]) or "active") == "active":
        return None, "err_exists"
    if not _open_requests(load("requests"), "add", policy_no, staff_no=d["staff_no"], name=d["name"]).empty:
        return None, "err_dup_req"
    rec = create_request("add", policy_no, d["name"], d, user, staff_no=d["staff_no"],
                         effective_date=effective_date,
                         member_id=(ex["id"] if ex is not None else None))
    return rec, None


def _snapshot(m):
    return {k: nn(m.get(k)) for k in ("name", "staff_no", "card_no", "national_id", "dob", "gender",
                                      "category", "dependency", "source_start", "source_end", "phone", "plan")}


def create_delete_request(member, effective_date, user, details=None):
    if (nn(member["status"]) or "active") != "active":
        return None, "err_not_active"
    if not _open_requests(load("requests"), "delete", member["policy_no"], member_id=member["id"]).empty:
        return None, "err_open_exists"
    rec = create_request("delete", member["policy_no"], member["name"], _snapshot(member), user,
                         member_id=member["id"], staff_no=str_id(member["staff_no"]),
                         effective_date=effective_date, details=details)
    return rec, None


def create_replace_request(member, reason, user, details=None):
    if (nn(member["status"]) or "active") != "active":
        return None, "err_not_active"
    if not _open_requests(load("requests"), "replace", member["policy_no"], member_id=member["id"]).empty:
        return None, "err_open_exists"
    snap = {**_snapshot(member), "reason": reason}
    rec = create_request("replace", member["policy_no"], member["name"], snap, user, member_id=member["id"],
                         staff_no=str_id(member["staff_no"]), effective_date=date.today(),
                         details=details or reason)
    return rec, None


def create_upgrade_request(member, new_category, user, details=None):
    if (nn(member["status"]) or "active") != "active":
        return None, "err_not_active"
    new_category = norm_category(new_category)
    if not new_category or new_category == norm_category(member.get("category")):
        return None, "err_same_cat"
    if not _open_requests(load("requests"), "upgrade", member["policy_no"], member_id=member["id"]).empty:
        return None, "err_open_exists"
    snap = {**_snapshot(member), "old_category": norm_category(member.get("category")), "new_category": new_category}
    rec = create_request("upgrade", member["policy_no"], member["name"], snap, user, member_id=member["id"],
                         staff_no=str_id(member["staff_no"]), effective_date=date.today(), details=details)
    return rec, None


def _payload(req):
    p = req.get("payload")
    return p if isinstance(p, dict) else {}


def _apply_done(req):
    """الأثر على الأعضاء لما الطلب يوصل 'تم التنفيذ' (آمن لو اتنفذ أكتر من مرة)."""
    p, pol = _payload(req), req["policy_no"]
    if req["type"] == "add":
        fields = {k: p.get(k) for k in MEMBER_FIELDS if nn(p.get(k)) is not None}
        fields["name"] = nn(p.get("name")) or req["member_name"]
        ex = find_member(pol, fields.get("staff_no"), fields["name"])
        if ex is not None:
            update("members", ex["id"], {**fields, "status": "active", "termination_date": None})
        else:
            insert("members", {**fields, "policy_no": pol, "status": "active"})
    elif req["type"] == "delete":
        ex = None
        if nn(req.get("member_id")):
            m = load("members")
            hit = m[m["id"] == req["member_id"]]
            ex = hit.iloc[0] if not hit.empty else None
        if ex is None:
            ex = find_member(pol, req.get("staff_no"), req["member_name"])
        if ex is not None:
            update("members", ex["id"], {"status": "terminated",
                                         "termination_date": to_iso(req.get("effective_date")) or date.today().isoformat()})
    elif req["type"] == "upgrade":
        ex = None
        if nn(req.get("member_id")):
            m = load("members")
            hit = m[m["id"] == req["member_id"]]
            ex = hit.iloc[0] if not hit.empty else None
        if ex is None:
            ex = find_member(pol, req.get("staff_no"), req["member_name"])
        if ex is not None and norm_category(p.get("new_category")):
            update("members", ex["id"], {"category": norm_category(p.get("new_category"))})


def change_status(rid, new, user):
    df = load("requests")
    hit = df[df["id"] == rid]
    if hit.empty:
        raise ValueError("request not found")
    req = hit.iloc[0].to_dict()
    old = req["status"]
    if new not in TRANSITIONS.get(old, []):
        raise ValueError("transition")
    if new == "done":
        _apply_done(req)
    update("requests", rid, {"status": new, "updated_at": now_iso()})
    notify("status_changed", msg_status(req, old, new, user))
    audit("status_changed", "request", req.get("ref_no"), f"{old} -> {new} | {req.get('member_name')}")


# ───────────────────────── ملفات الإضافة/الحذف ─────────────────────────
ALLIANZ_EMAIL = "Health.Corporate@allianz.com.eg"
_MON = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]

# ───── ملف Census List (نفس صفحات وأعمدة شيت Allianz + رقم الوثيقة + تاريخ الإضافة/الحذف/الترقية) ─────
CENSUS_SHEETS = {"add": "addition ", "delete": "deletion ", "upgrade": "up grade "}  # بنفس أسماء الشيت (فيها مسافة)
_CENSUS_BASE = ["Staff ID", "* First Name", "* Family Name", "* Dependency", "* Gender ", "* Date of Birth ",
                "* Plan", "* Mobile Number"]
CENSUS_COLS = {
    "add": _CENSUS_BASE + ["Email ID", "* National ID", "Policy No", "Addition Date"],
    "delete": _CENSUS_BASE + ["Email ID", "* National ID", "Policy No", "Deletion Date"],
    "upgrade": _CENSUS_BASE + ["* National ID", "Policy No", "Upgrade Date"],
}
_CENSUS_DATE_COLS = {"* Date of Birth ", "Addition Date", "Deletion Date", "Upgrade Date"}
_CENSUS_TEXT_COLS = {"Staff ID", "* Mobile Number", "* National ID", "Policy No"}


def _to_date(v):
    iso = to_iso(v)
    return datetime.strptime(iso[:10], "%Y-%m-%d").date() if iso else None


def _census_row(rtype, r):
    p = _payload(r)
    first, _, family = str(nn(r.get("member_name")) or "").strip().partition(" ")
    plan = norm_category(p.get("new_category") if rtype == "upgrade" else p.get("category"))
    date_col = CENSUS_COLS[rtype][-1]
    return {
        "Staff ID": str_id(p.get("staff_no")) or str_id(r.get("staff_no")), "* First Name": first or None,
        "* Family Name": family.strip() or None,
        "* Dependency": str(p["dependency"]).title() if nn(p.get("dependency")) else None,
        "* Gender ": {"M": "Male", "F": "Female"}.get(norm_gender(p.get("gender"))),
        "* Date of Birth ": _to_date(p.get("dob")), "* Plan": plan, "* Mobile Number": nn(p.get("phone")),
        "Email ID": None, "* National ID": nn(p.get("national_id")),
        "Policy No": str(nn(r.get("policy_no")) or ""), date_col: _to_date(r.get("effective_date"))}


def census_df(rtype, reqs):
    if "created_at" in reqs.columns and len(reqs):
        reqs = reqs.sort_values(["created_at", "ref_no"], kind="stable")  # الأقدم الأول
    rows = [_census_row(rtype, r) for r in reqs.to_dict("records")]
    return pd.DataFrame(rows, columns=CENSUS_COLS[rtype])


def census_workbook(frames):
    """ملف Census List فيه الـ 3 صفحات. frames = {"add": df, "delete": df, "upgrade": df} (أي نوع ناقص بتفضل صفحته بعناوينها بس)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    wb.remove(wb.active)
    for rtype, sheet in CENSUS_SHEETS.items():
        ws = wb.create_sheet(sheet)
        cols = CENSUS_COLS[rtype]
        ws.append(cols)
        for c in ws[1]:
            c.font = Font(bold=True)
        df = frames.get(rtype)
        for rec in (df.to_dict("records") if df is not None else []):
            ws.append([None if (v is None or (not isinstance(v, (date, datetime, str)) and pd.isna(v))) else v
                       for v in (rec.get(c) for c in cols)])
        for i, col in enumerate(cols, 1):
            ws.column_dimensions[ws.cell(1, i).column_letter].width = 22 if i == 1 else 18
            for row in range(2, ws.max_row + 1):
                cell = ws.cell(row, i)
                if col in _CENSUS_DATE_COLS:
                    cell.number_format = "d-mmm-yy"
                elif col in _CENSUS_TEXT_COLS:
                    cell.number_format = "@"
        ws.freeze_panes = "A2"
        ws.page_setup.orientation = "landscape"  # للطباعة: صفحة واحدة بالعرض
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.fitToHeight = 0
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# ───────────────────────── صيغة GlobeMed (SSC وأي عميل على GlobeMed) ─────────────────────────
GM_SHEET = "Sample Sheet - Upload Additions"  # نفس اسم الشيت في تمبلت GlobeMed
GM_COLS = {
    "add": ["Serial", "First Name", "Second Name", "Last Name", "Date Of Birth (dd/mm/yyyy)", "Gender", "Relation",
            " Staff #", "Plan/Level", "National ID", "Phone number", "Principle ID # ", "COMPANY NAME",
            "Effective Date ", "REFERENCECODE", "Salary"],
    "delete": ["Serial", "Name", "Individual no. ( Medical card no.)", "Effective date"],
}
_GM_DATE_COLS = {"Date Of Birth (dd/mm/yyyy)", "Effective Date ", "Effective date"}
_GM_TEXT_COLS = {" Staff #", "National ID", "Phone number", "Principle ID # ", "Individual no. ( Medical card no.)",
                 "REFERENCECODE"}
_GM_REL = {"PRINCIPAL": "P", "SPOUSE": "S", "CHILD": "C"}


def export_style(policy_no):
    """صيغة ملف الإضافة/الحذف حسب شركة التأمين: globemed أو census (Allianz وغيرها)."""
    return "globemed" if "globemed" in (provider_for(policy_no)["name"] or "").casefold() else "census"


def _first_policy(reqs):
    return str(reqs["policy_no"].iloc[0]) if len(reqs) and "policy_no" in reqs else ""


def policy_plans(policy_no):
    """الخطط المسمّاة الموجودة عند أعضاء الوثيقة (لو فاضية يبقى العميل شغال بالفئات A-D)."""
    m = load("members")
    m = m[m["policy_no"].astype(str) == str(policy_no)]
    return sorted({str(p) for p in m["plan"].dropna() if str(p).strip()}) if "plan" in m else []


def _split_name3(full):
    w = str(nn(full) or "").split()
    if len(w) <= 1:
        return (w[0] if w else None), None, None
    if len(w) == 2:
        return w[0], None, w[1]
    return w[0], w[1], " ".join(w[2:])


def _staff_base(staff):
    return re.sub(r"[_\-]\d+$", "", str(staff or "")).strip()


def globemed_df(rtype, reqs):
    if "created_at" in reqs.columns and len(reqs):
        reqs = reqs.sort_values(["created_at", "ref_no"], kind="stable")
    recs = reqs.to_dict("records")
    pol = str(recs[0]["policy_no"]) if recs else ""
    mem = load("members")
    mem = mem[mem["policy_no"].astype(str) == pol] if len(mem) else mem
    principals = {}
    for m in mem.to_dict("records"):
        if (nn(m.get("dependency")) or "").upper() == "PRINCIPAL" and str_id(m.get("staff_no")):
            principals[_staff_base(m["staff_no"])] = str_id(m.get("card_no"))
    by_id = {m["id"]: m for m in mem.to_dict("records")}
    rows = []
    for i, r in enumerate(recs, 1):
        p = _payload(r)
        eff = _to_date(r.get("effective_date"))
        if rtype == "delete":
            m = by_id.get(r.get("member_id")) or {}
            card = str_id(p.get("card_no")) or str_id(m.get("card_no"))
            rows.append({"Serial": i, "Name": nn(r.get("member_name")), GM_COLS["delete"][2]: card,
                         "Effective date": eff})
            continue
        first, second, last = _split_name3(r.get("member_name"))
        dep = str(nn(p.get("dependency")) or "").upper()
        staff = str_id(p.get("staff_no")) or str_id(r.get("staff_no"))
        rows.append({
            "Serial": i, "First Name": first, "Second Name": second, "Last Name": last,
            "Date Of Birth (dd/mm/yyyy)": _to_date(p.get("dob")), "Gender": norm_gender(p.get("gender")),
            "Relation": _GM_REL.get(dep), " Staff #": staff,
            "Plan/Level": nn(p.get("plan")) or norm_category(p.get("category")),
            "National ID": nn(p.get("national_id")), "Phone number": nn(p.get("phone")),
            "Principle ID # ": principals.get(_staff_base(staff)) if dep in ("SPOUSE", "CHILD") else None,
            "COMPANY NAME": school_name(pol) or None, "Effective Date ": eff, "REFERENCECODE": None, "Salary": None})
    return pd.DataFrame(rows, columns=GM_COLS[rtype])


def globemed_workbook(rtype, df):
    """بيملّا تمبلت GlobeMed الأصلي (بنفس التنسيق والملاحظات N.B اللي تحت) بالبيانات."""
    import base64
    from copy import copy
    from openpyxl import load_workbook
    import gm_templates
    wb = load_workbook(io.BytesIO(base64.b64decode(getattr(gm_templates, "ADD" if rtype == "add" else "DEL"))))
    ws = wb.active
    cols = GM_COLS[rtype]
    recs = df.to_dict("records")
    n = len(recs)
    if rtype == "add" and n > 11:  # الملاحظات (صفوف 14-20) تنزل تحت آخر عضو بمسافة صف
        first, last, ncols = 14, 20, len(cols)
        notes = [[(ws.cell(r, c).value, copy(ws.cell(r, c)._style)) for c in range(1, ncols + 1)]
                 for r in range(first, last + 1)]
        heights = [ws.row_dimensions[r].height for r in range(first, last + 1)]
        blank = copy(ws.cell(60, 60)._style)
        for r in range(first, last + 1):
            for c in range(1, ncols + 1):
                ws.cell(r, c).value = None
                ws.cell(r, c)._style = copy(blank)
        base = n + 3
        for i, row in enumerate(notes):
            for c, (val, sty) in enumerate(row, 1):
                cell = ws.cell(base + i, c)
                cell.value, cell._style = val, sty
            ws.row_dimensions[base + i].height = heights[i]
    for i, rec in enumerate(recs, 2):
        for j, col in enumerate(cols, 1):
            v = rec.get(col)
            v = None if v is None or (not isinstance(v, str) and pd.isna(v)) else v
            cell = ws.cell(i, j)
            if col in _GM_TEXT_COLS and v is not None:
                v, cell.number_format = str(v), "@"
            elif col in _GM_DATE_COLS:
                cell.number_format = "dd/mm/yyyy"
            cell.value = v
    mins = {"Plan/Level": 30, " Staff #": 12, "National ID": 16, "Phone number": 14, "Principle ID # ": 14,
            "COMPANY NAME": 18, "Last Name": 16, "Second Name": 14, "First Name": 14, "Name": 30,
            "Individual no. ( Medical card no.)": 30, "Effective date": 14, "Effective Date ": 14}
    for j, col in enumerate(cols, 1):
        letter = ws.cell(1, j).column_letter
        ws.column_dimensions[letter].width = max(ws.column_dimensions[letter].width or 0, mins.get(col, 0))
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def request_workbook(rtype, df, policy_no):
    """ملف التحميل/المرفق للإضافة والحذف والترقية حسب صيغة شركة التأمين."""
    if rtype in GM_COLS and export_style(policy_no) == "globemed":
        return globemed_workbook(rtype, df)
    if rtype in CENSUS_COLS:
        return census_workbook({rtype: df})
    return to_excel_bytes(df)


def export_df(rtype, reqs):
    if rtype in GM_COLS and export_style(_first_policy(reqs)) == "globemed":
        return globemed_df(rtype, reqs)
    if rtype in CENSUS_COLS:
        return census_df(rtype, reqs)
    rows = []
    for r in reqs.to_dict("records"):
        p = _payload(r)
        rows.append({"Name": r["member_name"], "Staff ID": p.get("staff_no"), "Card No": p.get("card_no"),
                     "Policy": r["policy_no"], "Reason": p.get("reason"), "Date": fmt_date(r["effective_date"])})
    return pd.DataFrame(rows)


def to_excel_bytes(df):
    out = io.BytesIO()
    with pd.ExcelWriter(out, engine="openpyxl") as w:
        df.to_excel(w, index=False)
    return out.getvalue()


def export_all_requests(reqs):
    return pd.DataFrame({"Ref": reqs["ref_no"], "Type": reqs["type"], "Member": reqs["member_name"],
                         "Staff ID": reqs["staff_no"], "Policy": reqs["policy_no"],
                         "Effective": reqs["effective_date"].map(fmt_date), "Status": reqs["status"],
                         "Created": reqs["created_at"].map(fmt_ts), "By": reqs["created_by"]})


def to_excel_sheets(sheets):
    out = io.BytesIO()
    with pd.ExcelWriter(out, engine="openpyxl") as w:
        for name, df in sheets.items():
            (df if len(df.columns) else pd.DataFrame({"": []})).to_excel(w, sheet_name=name[:31], index=False)
    return out.getvalue()


def parse_allianz_file(file):
    """يقرا شيت Allianz سواء HTML بامتداد xls أو XLSX أو CSV. يرجّع (DataFrame، رسالة خطأ)."""
    content = file.getvalue() if hasattr(file, "getvalue") else file.read()
    name = (getattr(file, "name", "") or "").lower()
    if name.endswith(".csv"):
        try:
            return pd.read_csv(io.BytesIO(content), dtype=str), None
        except Exception:  # noqa: BLE001
            pass
    try:
        text = content.decode("utf-8", errors="ignore")
        if "<table" in text.lower():
            dfs = pd.read_html(io.StringIO(text), converters=defaultdict(lambda: str))
            if dfs:
                df = dfs[0]
                if len(df) and df.iloc[0].astype(str).str.contains("Employee", case=False, na=False).any():
                    df.columns = df.iloc[0]
                    df = df[1:]
                return df.reset_index(drop=True).dropna(how="all"), None
    except Exception:  # noqa: BLE001
        pass
    last = None
    for engine in ("xlrd", "openpyxl", None):
        try:
            kw = {"engine": engine} if engine else {}
            return pd.read_excel(io.BytesIO(content), dtype=str, **kw).dropna(how="all"), None
        except Exception as e:  # noqa: BLE001
            last = e
    return pd.DataFrame(), str(last)



# ───────────────────────── الموافقات الطبية ─────────────────────────
APPROVAL_TYPES = ["hospital", "lab", "pharmacy", "surgery", "checkup"]
APPROVAL_STATUSES = ["pending", "approved", "rejected"]
AP_TYPE_AR = {"hospital": "دخول مستشفى", "lab": "تحاليل / أشعة", "pharmacy": "صيدلية", "surgery": "عملية جراحية",
              "checkup": "كشف"}
AP_STATUS_AR = {"pending": "معلّقة", "approved": "موافق عليها", "rejected": "مرفوضة"}


def next_approval_ref():
    prefix = f"AP-{datetime.now(CAIRO).year}-"
    nums = [int(x[len(prefix):]) for x in _load_raw("approvals")["ref_no"].dropna().astype(str)
            if x.startswith(prefix) and x[len(prefix):].isdigit()]
    return f"{prefix}{(max(nums) if nums else 0) + 1:04d}"


def create_approval(member, ap_type, provider, hospital, amount, details, user):
    if not in_scope(member["policy_no"]):
        raise PermissionError("policy out of scope")
    if (nn(member["status"]) or "active") != "active":
        return None, "err_not_active"
    rec = insert("approvals", {
        "ref_no": next_approval_ref(), "member_id": member["id"], "member_name": member["name"],
        "staff_no": str_id(member["staff_no"]), "policy_no": member["policy_no"], "approval_type": ap_type,
        "provider": provider, "hospital": nn(hospital), "amount": float(amount or 0), "details": nn(details),
        "status": "pending", "created_by": user or None})
    pol, school = _ctx({"policy_no": member["policy_no"]})
    notify("approval_created", "\n".join([
        f"🏥 طلب موافقة جديد ({AP_TYPE_AR[ap_type]})", f"المرجع: {rec['ref_no']}", f"العضو: {member['name']}",
        f"الجهة: {nn(hospital) or '—'} | شركة التأمين: {provider}", f"المبلغ التقديري: {float(amount or 0):,.0f}",
        f"الوثيقة: {pol}{school}", f"بواسطة: {user or '—'}", f"الوقت: {_t()}"]))
    audit("approval_created", "approval", rec["ref_no"],
          f"{ap_type} | {member['name']} | {float(amount or 0):,.0f}", actor=user or None)
    return rec, None


def decide_approval(aid, new, user):
    df = load("approvals")
    hit = df[df["id"] == aid]
    if hit.empty:
        raise ValueError("approval not found")
    ap = hit.iloc[0].to_dict()
    if ap["status"] != "pending" or new not in ("approved", "rejected"):
        raise ValueError("transition")
    update("approvals", aid, {"status": new, "decided_by": user or None, "updated_at": now_iso()})
    pol, school = _ctx(ap)
    icon = "✅" if new == "approved" else "❌"
    notify("approval_decided", "\n".join([
        f"{icon} الموافقة {ap['ref_no']} اتغيرت حالتها", f"الحالة: {AP_STATUS_AR[new]}", f"العضو: {ap['member_name']}",
        f"المبلغ التقديري: {float(nn(ap.get('amount')) or 0):,.0f}", f"الوثيقة: {pol}{school}",
        f"بواسطة: {user or '—'}", f"الوقت: {_t()}"]))
    audit("approval_decided", "approval", ap["ref_no"], f"{ap['status']} -> {new} | {ap['member_name']}")


MAX_EMP_PENDING = 5


def employee_submit_approval(member, ap_type, hospital, amount, details):
    """طلب موافقة بيقدّمه الموظف نفسه. يرجّع (الطلب، None) أو (None، مفتاح الخطأ)."""
    if ap_type not in APPROVAL_TYPES:
        return None, "err_transition"
    a = pd.DataFrame(load("approvals"))
    pend = a[(a["member_id"] == member["id"]) & (a["status"] == "pending")]
    if len(pend) >= MAX_EMP_PENDING:
        return None, "err_too_many"
    amount = min(max(float(amount or 0), 0.0), 10_000_000.0)
    return create_approval(member, ap_type, provider_for(member["policy_no"])["name"] or "Allianz",
                           (nn(hospital) or "")[:120] or None, amount,
                           (nn(details) or "")[:300] or None, f"{member['name']} · employee")


# ───────────────────────── دخول الموظف (رقم قومي + كود من الـ HR) ─────────────────────────
_CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # من غير O/0/I/1 عشان ما يتلخبطوش


def _hash_code(code, salt):
    return hashlib.pbkdf2_hmac("sha256", str(code).strip().upper().encode(), salt, 120_000).hex()


def set_portal_code(member_id, label=None):
    """يولّد كود جديد للعضو ويخزّن الهاش بس. الكود الأصلي بيتعرض مرة واحدة ومش بيتخزن."""
    code = "".join(secrets.choice(_CODE_CHARS) for _ in range(8))
    salt = secrets.token_bytes(16)
    update("members", member_id, {"portal_pw": f"{salt.hex()}${_hash_code(code, salt)}"})
    audit("portal_code", "member", str(member_id)[:8], label)
    return code


def verify_portal(national_id, code):
    """يرجّع سجل العضو (dict) لو الرقم القومي والكود صح والعضو نشط، وإلا None."""
    nid, code = str_id(national_id), str(code or "").strip()
    if not nid or not code:
        return None
    m = load("members")
    m = m[(m["national_id"].map(str_id) == nid) & (m["status"].fillna("active") == "active") & m["portal_pw"].notna()]
    found = None
    for r in m.to_dict("records"):
        salt_hex, _, h = str(r["portal_pw"]).partition("$")
        try:
            ok = hmac.compare_digest(_hash_code(code, bytes.fromhex(salt_hex)), h)
        except ValueError:
            ok = False
        if ok:
            found = r
    if m.empty:  # نفس زمن الرد سواء الرقم موجود أو لأ
        _hash_code(code, b"0" * 16)
    return found


# ───────────────────────── التنبيهات ─────────────────────────
def _age_days(series):
    ts = pd.to_datetime(series, utc=True, errors="coerce")
    return (pd.Timestamp.now(tz="UTC") - ts).dt.days


def alerts(members, reqs, appr, pols, stale_days=2, soon_days=30):
    out = {}
    o = reqs[reqs["status"].isin(OPEN_STATUSES)].copy()
    o["age"] = _age_days(o["updated_at"].where(o["updated_at"].notna(), o["created_at"]))
    out["stale_requests"] = o[o["age"] >= stale_days]
    a = appr[appr["status"] == "pending"].copy()
    a["age"] = _age_days(a["created_at"])
    out["stale_approvals"] = a[a["age"] >= stale_days]
    today, limit = date.today().isoformat(), (date.today() + timedelta(days=soon_days)).isoformat()
    ends = pols["end_date"].fillna("")
    out["policies_soon"] = pols[(ends >= today) & (ends <= limit) & (ends != "")]
    out["policies_expired"] = pols[(ends < today) & (ends != "")]
    act = members[members["status"].fillna("active") == "active"].copy()
    act["_end"] = act["source_end"].map(to_iso).fillna("")
    out["members_soon"] = act[(act["_end"] >= today) & (act["_end"] <= limit) & (act["_end"] != "")]
    return out



# ───────────────────────── المدارس وشركات التأمين (في قاعدة البيانات) ─────────────────────────
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def _flag(v, default=True):
    v = nn(v)
    return default if v is None else bool(v)


def invalidate_schools():
    st.session_state.pop("_schools", None)


def _provider_id(name, prov_df):
    """id شركة التأمين بالاسم (بدون حساسية لحالة الحروف)، وبتتعمل لو مش موجودة."""
    key = str(name).casefold()
    for r in prov_df.to_dict("records"):
        if str(nn(r["name"]) or "").casefold() == key:
            return r["id"]
    return insert("insurance_providers", {"name": name}).get("id")


def _schools():
    """{'schools': {رقم الوثيقة: بيانات}, 'providers': {id: بيانات}}، مخزّنة 30 ثانية في الجلسة.
    أول مرة بتنقل المدارس الأربعة القديمة (CLIENTS_MAP) لقاعدة البيانات تحت Allianz."""
    ss = st.session_state
    c = ss.get("_schools")
    if c and time.time() - c["t"] < 30:
        return c["data"]
    prov, comp = load("insurance_providers"), load("client_companies")
    have = {str_id(x) for x in comp["policy_no"].dropna()} if not comp.empty else set()
    missing = {no: n for no, n in CLIENTS_MAP.items() if no not in have}
    if missing:
        try:
            pid = _provider_id("Allianz", prov)
            for no, name in missing.items():
                insert("client_companies", {"name": name, "provider_id": pid, "policy_no": no})
            prov, comp = load("insurance_providers"), load("client_companies")
        except Exception:  # noqa: BLE001 - لو الجداول مش جاهزة نكمل بالقايمة القديمة
            pass
    provs = {r["id"]: {"id": r["id"], "name": nn(r["name"]), "email": nn(r.get("email")),
                       "active": _flag(r.get("is_active"))} for r in prov.to_dict("records")}
    schools = {}
    for r in comp.to_dict("records"):
        no = str_id(r["policy_no"])
        if not no:
            continue
        p = provs.get(nn(r["provider_id"]), {})
        schools[no] = {"id": r["id"], "name": nn(r["name"]) or "", "provider_id": nn(r["provider_id"]),
                       "provider": p.get("name"), "active": _flag(r.get("is_active"))}
    if not schools:  # fallback: مفيش اتصال بالجداول
        schools = {no: {"id": None, "name": n, "provider_id": None, "provider": "Allianz", "active": True}
                   for no, n in CLIENTS_MAP.items()}
    data = {"schools": schools, "providers": provs}
    ss["_schools"] = {"t": time.time(), "data": data}
    return data


def clients():
    """المدارس المفعّلة فقط: {رقم الوثيقة: الاسم}."""
    sc = current_scope()
    return {no: s["name"] for no, s in _schools()["schools"].items() if s["active"] and (sc is None or no in sc)}


def school_name(policy_no):
    s = _schools()["schools"].get(str(nn(policy_no) or ""))
    return s["name"] if s else ""


def school_list():
    """كل المدارس (حتى المعطّلة) للشاشة الإدارية."""
    return _schools()["schools"]


def provider_list():
    return sorted((p for p in _schools()["providers"].values() if p["active"] and p["name"]),
                  key=lambda p: p["name"].casefold()) or [{"id": None, "name": n, "email": None, "active": True} for n in PROVIDERS]


def provider_names():
    return [p["name"] for p in provider_list()]


def provider_for(policy_no):
    """{'name', 'email'} لشركة التأمين بتاعة الوثيقة. Allianz من غير إيميل بتاخد الإيميل القديم."""
    sd = _schools()
    s = sd["schools"].get(str(nn(policy_no) or ""))
    name = s["provider"] if s else None
    email = (sd["providers"].get(s["provider_id"]) or {}).get("email") if s else None
    if not email and (name or "").casefold() == "allianz":
        email = ALLIANZ_EMAIL
    return {"name": name or "", "email": email or ""}


def _ensure_provider(name, email):
    name, email = nn(name), nn(email)
    if not name:
        return None, "err_provider_required"
    if email and not _EMAIL_RE.fullmatch(email):
        return None, "err_email_bad"
    prov = load("insurance_providers")
    for r in prov.to_dict("records"):
        if str(nn(r["name"]) or "").casefold() == name.casefold():
            if email and not nn(r.get("email")):
                update("insurance_providers", r["id"], {"email": email})
            return r["id"], None
    return insert("insurance_providers", {"name": name, "email": email}).get("id"), None


def add_school(name, policy_no, provider_name, provider_email=None):
    name, no = nn(name), re.sub(r"\s+", "", str(nn(policy_no) or ""))
    if not name or not no.isdigit() or len(no) < 6:
        return None, "err_school_fields"
    invalidate_schools()
    if no in school_list():
        return None, "err_school_dup"
    pid, err = _ensure_provider(provider_name, provider_email)
    if err:
        return None, err
    rec = insert("client_companies", {"name": name, "provider_id": pid, "policy_no": no})
    invalidate_schools()
    ss = st.session_state
    if ss.get("role") == "admin" and ss.get("user_id"):  # الأدمن اللي أضاف المدرسة تتعيّن له أوتوماتيك
        u = user_by_id(ss["user_id"])
        if u and no not in u["policies"]:
            update("app_users", u["id"], {"policies": u["policies"] + [no]})
            ss["scope"] = u["policies"] + [no]
    audit("school_added", "school", no, f"{name} | {nn(provider_name)}")
    return rec, None


def update_school(policy_no, name, provider_name, active, provider_email=None):
    s = school_list().get(str(policy_no))
    name = nn(name)
    if not in_scope(policy_no):
        return "err_scope"
    if not s or not s["id"] or not name:
        return "err_school_fields"
    pid, err = _ensure_provider(provider_name, provider_email)
    if err:
        return err
    update("client_companies", s["id"], {"name": name, "provider_id": pid, "is_active": bool(active)})
    invalidate_schools()
    audit("school_updated", "school", str(policy_no), f"{name} | {nn(provider_name)} | active={bool(active)}")
    return None


def set_provider_email(provider_id, email):
    email = nn(email)
    if email and not _EMAIL_RE.fullmatch(email):
        return "err_email_bad"
    update("insurance_providers", provider_id, {"email": email})
    invalidate_schools()
    audit("provider_email", "provider", str(provider_id)[:8], email or "(cleared)")
    return None



# ───────────────────────── تذكّر الدخول (كوكي موقّع، 8 ساعات) ─────────────────────────
SESSION_TTL = 8 * 3600  # يوم شغل


def token_fp(value):
    """بصمة قصيرة لباسورد/كود: لو اتغيّر، أي دخول متذكّر قبله بيبطل."""
    return hashlib.sha256(str(value).encode()).hexdigest()[:10]


def make_session_token(role, name, member_id=None, fp=""):
    secret = secret_cookie()
    if not secret:
        return None
    body = json.dumps({"r": role, "n": name, "m": member_id, "f": fp, "e": int(time.time()) + SESSION_TTL},
                      separators=(",", ":"), ensure_ascii=False)
    b = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    return f"{b}.{hmac.new(secret.encode(), b.encode(), hashlib.sha256).hexdigest()}"


def read_session_token(tok):
    """يرجّع بيانات الدخول لو التوقيع سليم ولسه مانتهتش، وإلا None."""
    secret = secret_cookie()
    if not secret or not tok or tok.count(".") != 1:
        return None
    b, sig = tok.split(".")
    if not hmac.compare_digest(hmac.new(secret.encode(), b.encode(), hashlib.sha256).hexdigest(), sig):
        return None
    try:
        d = json.loads(base64.urlsafe_b64decode(b + "=" * (-len(b) % 4)).decode())
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(d, dict) or d.get("e", 0) < time.time() or d.get("r") not in ("admin", "manager", "employee"):
        return None
    return d


def secret_cookie():
    return secret("COOKIE_SECRET")



# ───────────────────────── حسابات المستخدمين (مدير + أدمنز بمدارس محددة) ─────────────────────────
ROLES = ("manager", "admin")
MIN_PW = 6
LOCK_AFTER, LOCK_SECONDS = 5, 600  # 5 محاولات غلط على نفس الحساب = قفل 10 دقايق (لكل حساب، مش لكل جلسة)
_LOGIN_FAILS = {}
_PW_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
_USERNAME_RE = re.compile(r"[a-z0-9._-]{3,30}")


def _hash_pw(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", str(pw).encode(), salt, 200_000).hex()


def make_pw_hash(pw):
    salt = secrets.token_bytes(16)
    return f"{salt.hex()}${_hash_pw(pw, salt)}"


def check_pw(pw, stored):
    try:
        salt_hex, _, h = str(stored or "").partition("$")
        return hmac.compare_digest(_hash_pw(pw, bytes.fromhex(salt_hex)), h)
    except ValueError:
        return False


def random_password(n=10):
    return "".join(secrets.choice(_PW_CHARS) for _ in range(n))


def _norm_user(r):
    pol = r.get("policies")
    if isinstance(pol, str):
        try:
            pol = json.loads(pol)
        except ValueError:
            pol = []
    return {"id": r["id"], "username": nn(r.get("username")) or "", "full_name": nn(r.get("full_name")) or "",
            "role": nn(r.get("role")) or "admin", "policies": [str(x) for x in (pol if isinstance(pol, list) else [])],
            "active": _flag(r.get("is_active")), "password_hash": nn(r.get("password_hash")),
            "created_at": nn(r.get("created_at"))}


def users_list():
    return [_norm_user(r) for r in _load_raw("app_users").to_dict("records")]


def user_by_id(uid):
    return next((u for u in users_list() if u["id"] == uid), None)


def has_active_manager():
    return any(u["role"] == "manager" and u["active"] for u in users_list())


def authenticate(username, password):
    """يرجّع المستخدم لو الاسم والباسورد صح والحساب مفعّل، وإلا None (بنفس زمن الرد تقريباً)."""
    key = str(username or "").strip().casefold()
    u = next((x for x in users_list() if x["username"].casefold() == key), None)
    ok = check_pw(password, u["password_hash"] if u else "00$00")
    return u if (u and u["active"] and ok) else None


def apply_user(u):
    """بيحط بيانات المستخدم ومدارسه في الجلسة (الأدمن بس هو اللي ليه فلترة)."""
    ss = st.session_state
    ss["role"], ss["user_id"], ss["username"] = u["role"], u["id"], u["username"]
    ss["user_name"] = u["full_name"] or u["username"]
    ss["scope"] = list(u["policies"]) if u["role"] == "admin" else None


def end_session():
    for k in ("role", "user_name", "user_id", "username", "scope", "member_id", "_new_code", "_user_chk", "bootstrap"):
        st.session_state.pop(k, None)


def refresh_session_user():
    """كل 30 ثانية بيراجع حساب المستخدم: لو اتعطّل أو اتمسح بيتقفل، ولو اتغيّرت مدارسه أو صلاحيته بتتطبّق."""
    ss = st.session_state
    uid = ss.get("user_id")
    if not uid or time.time() - ss.get("_user_chk", 0) < 30:
        return True
    u = user_by_id(uid)
    ss["_user_chk"] = time.time()
    if not u or not u["active"]:
        end_session()
        return False
    apply_user(u)
    return True


def login_blocked(username):
    """الثواني المتبقية لقفل الحساب بعد محاولات غلط كتير، أو 0."""
    key = str(username or "").strip().casefold()
    now = time.time()
    fails = [t for t in _LOGIN_FAILS.get(key, []) if now - t < LOCK_SECONDS]
    _LOGIN_FAILS[key] = fails
    return int(LOCK_SECONDS - (now - fails[0])) if len(fails) >= LOCK_AFTER else 0


def note_login_failure(username):
    key = str(username or "").strip().casefold()[:60]
    _LOGIN_FAILS.setdefault(key, []).append(time.time())
    if len(_LOGIN_FAILS) > 500:  # تنضيف الأسماء القديمة
        for k in [k for k, v in _LOGIN_FAILS.items() if not v or time.time() - v[-1] > LOCK_SECONDS]:
            _LOGIN_FAILS.pop(k, None)


def clear_login_failures(username):
    _LOGIN_FAILS.pop(str(username or "").strip().casefold(), None)


def create_user(username, full_name, role, policies, created_by, password=None):
    """يرجّع (المستخدم، الباسورد) أو (None، مفتاح الخطأ). لو المدير كتب باسورد بيتستخدم، وإلا بيتولّد عشوائي.
    الباسورد مش بيتخزن، المخزّن هاش بس."""
    username, full_name = str(nn(username) or "").casefold(), nn(full_name)
    if not _USERNAME_RE.fullmatch(username) or not full_name:
        return None, "err_username"
    if role not in ROLES:
        return None, "err_role"
    if any(u["username"].casefold() == username for u in users_list()):
        return None, "err_user_dup"
    policies = [str(x) for x in (policies or [])] if role == "admin" else []
    if role == "admin" and (not policies or any(p not in school_list() for p in policies)):
        return None, "err_no_school"
    if nn(password) is not None and len(str(password)) < MIN_PW:
        return None, "err_pw_short"
    pw = str(password) if nn(password) is not None else random_password()
    rec = insert("app_users", {"username": username, "full_name": full_name, "role": role,
                               "password_hash": make_pw_hash(pw), "policies": policies, "is_active": True,
                               "created_by": created_by})
    audit("user_created", "user", username, f"{role} | {len(policies)} schools")
    return _norm_user({**rec, "username": username, "full_name": full_name, "role": role, "policies": policies}), pw


def update_user(uid, full_name, role, policies, active):
    """يرجّع None لو نجح أو مفتاح الخطأ. مينفعش يتشال آخر مدير مفعّل."""
    u = user_by_id(uid)
    full_name = nn(full_name)
    if not u or not full_name:
        return "err_username"
    if role not in ROLES:
        return "err_role"
    policies = [str(x) for x in (policies or [])] if role == "admin" else []
    if role == "admin" and (not policies or any(p not in school_list() for p in policies)):
        return "err_no_school"
    others = [x for x in users_list() if x["id"] != uid and x["role"] == "manager" and x["active"]]
    if not others and not (role == "manager" and active):
        return "err_last_manager"
    update("app_users", uid, {"full_name": full_name, "role": role, "policies": policies, "is_active": bool(active)})
    audit("user_updated", "user", u["username"], f"{role} | active={bool(active)} | {len(policies)} schools")
    return None


def reset_password(uid, password=None):
    """يرجّع (الباسورد، None) أو (None، مفتاح الخطأ). من غير باسورد بيتولّد عشوائي."""
    u = user_by_id(uid)
    if not u:
        return None, "err_username"
    if nn(password) is not None and len(str(password)) < MIN_PW:
        return None, "err_pw_short"
    pw = str(password) if nn(password) is not None else random_password()
    update("app_users", uid, {"password_hash": make_pw_hash(pw)})
    audit("user_password", "user", u["username"], "reset by manager")
    return pw, None


def change_own_password(uid, old, new):
    u = user_by_id(uid)
    if not u or not check_pw(old, u["password_hash"]):
        return "err_pw_old"
    if len(str(new or "")) < MIN_PW:
        return "err_pw_short"
    update("app_users", uid, {"password_hash": make_pw_hash(new)})
    audit("user_password", "user", u["username"], "changed by user")
    return None
