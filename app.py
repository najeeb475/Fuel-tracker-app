import base64
import hashlib
import hmac
import io
import json
import os
import re
import time
import zlib
from datetime import date, datetime, timedelta, timezone

import firebase_admin
import numpy as np
import pandas as pd
import plotly.express as px
import streamlit as st
from firebase_admin import credentials, firestore
from streamlit_cookies_controller import CookieController

# ---------- 0. PAGE CONFIG (must be the first Streamlit call) ----------
st.set_page_config(page_title="Supply & CPD Tracker", layout="wide")

# ASCII keys are compared in code and emoji only ever appear in a display map, so
# copy/paste or an editor that mangles emoji cannot break a branch again.
ADD_WAYBILL_OPTION = "add"
VIEW_WAYBILL_OPTION = "view"
WAYBILL_LABELS = {ADD_WAYBILL_OPTION: "➕ Add New Waybill", VIEW_WAYBILL_OPTION: "📋 View Recent Waybills"}

COHORT_LABELS = {
    "recent": "🟢 Supplied recently",
    "due_soon": "🟡 Due soon",
    "overdue": "🔴 Overdue",
    "steady": "🟠 Supplied in the past – steady",
    "no_data": "⚪ No consumption data",
}
COHORT_COLORS = {
    "recent": "#28a745", "due_soon": "#ffc107", "overdue": "#dc3545",
    "steady": "#fd7e14", "no_data": "#6c757d",
}
VARIANCE_LABELS = {
    "target": "🟢 On Target", "slight": "🟡 Slight Variance",
    "high": "🔴 High Variance", "na": "⚪ N/A",
}

COOKIE_TTL_SECONDS = 30 * 24 * 60 * 60
APP_VERSION = "2026-12-15 delivery-level duplicate fix: same site + cycle + supply number is one delivery across dates; newest wins in math, upload and manual entry replace and delete old-dated duplicates"
LITRES_PER_MT = 1960  # 1 Metric Ton of fuel = 1,960 litres
CPD_QUEUE_PENDING = "Pending"
CPD_QUEUE_CHECKED = "Checked"
CPD_UPDATE_SOURCES = (
    "Manual Entry", "Single Record Edit", "Bulk Edit", "Approved CPD Upload",
    "Site CPD Update", "Validation Queue Correction",
)
SUPPLY_NUM_COLS = [
    "Qty before supply Tank 1",
    "QTY supplied Tank 1",
    "Qty before supply Tank 2",
    "QTY supplied Tank 2",
    "Approved CPD",
]
WB_NUM_COLS = [
    "Initial QTY (L)", "Loaded QTY (L)", "Loaded QTY (Kg)",
    "Supplied QTY (L)", "Remaining QTY (L)", "Mapped Sites", "Supplied Sites",
]


# ---------- HELPERS ----------
def clean_numeric(val):
    if pd.isnull(val):
        return 0.0
    stripped = re.sub(r"[A-Za-z,\s]", "", str(val))
    match = re.search(r"-?\d+(?:\.\d+)?", stripped)
    return float(match.group()) if match else 0.0


def safe_float(val, default=0.0):
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    return num if np.isfinite(num) else default


def secret(key, default=None):
    try:
        return st.secrets[key]
    except Exception:
        return default


BLANK_SITE_VALUES = {"", "nan", "none", "null", "nat", "<na>"}


def is_blank_site(val):
    return str(val).strip().lower() in BLANK_SITE_VALUES


def unwrap_value(val):
    """Firestore returns Timestamp objects; pandas cannot parse them and
    errors='coerce' silently turns every date into NaT."""
    if hasattr(val, "to_datetime"):
        try:
            return val.to_datetime().replace(tzinfo=None)
        except Exception:
            return None
    if isinstance(val, datetime):
        return val.replace(tzinfo=None)
    return val


def to_date_column(series):
    """Parse dates deterministically: ISO text, day-first dd/mm/yyyy text,
    real datetimes and Excel day serials.

    Pandas infers one format from the first row, so an ambiguous leading date
    (for example 02/11/2026) can silently flip a whole dd/mm/yyyy column to
    month-first (11 Feb) and reorder the supplies. ISO dates are parsed first
    so stored yyyy-mm-dd values never pass through day-first parsing; any
    remaining text is read day-first, keeping the entered day and month.
    """
    if isinstance(series, pd.Series) and pd.api.types.is_numeric_dtype(series):
        numeric = pd.to_numeric(series, errors="coerce")
        serial = numeric.where(numeric.between(20000, 80000))
        return pd.to_datetime(serial, unit="D", origin="1899-12-30")
    if isinstance(series, pd.Series) and pd.api.types.is_datetime64_any_dtype(series):
        out = series.copy()
    else:
        text = series.astype("string").str.strip()
        out = pd.Series(pd.NaT, index=text.index, dtype="datetime64[us]")
        for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d", "%Y-%m-%dT%H:%M:%S"):
            pending = out.isna() & text.notna()
            if not pending.any():
                break
            out.loc[pending] = pd.to_datetime(text[pending], format=fmt, errors="coerce")
        pending = out.isna() & text.notna()
        if pending.any():
            out.loc[pending] = pd.to_datetime(text[pending], dayfirst=True, errors="coerce")
    if getattr(out.dt, "tz", None) is not None:
        out = out.dt.tz_localize(None)
    return out


MONTH_ABBR = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
CYCLE_MONTHS = {name.lower(): num for num, name in enumerate(MONTH_ABBR) if num}


def supply_cycle_parts(dates, types):
    """Supply cycle is the month named in 'Type of supply' (for example
    'Oct 3rd Supply'), because a cycle can be delivered in the next month.
    When the type carries no month, the supply date's month is used."""
    dt = pd.to_datetime(dates, errors="coerce")
    if isinstance(types, pd.Series):
        text = types.fillna("").astype(str).str.lower()
    else:
        text = pd.Series("", index=dt.index)
    named = text.str.extract(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", expand=False)
    month = named.map(CYCLE_MONTHS).fillna(dt.dt.month)
    year = dt.dt.year.mask((month == 12) & (dt.dt.month == 1), dt.dt.year - 1)
    labels = pd.Series(pd.NA, index=dt.index, dtype="object")
    valid = month.notna() & year.notna()
    if valid.any():
        labels.loc[valid] = [
            f"{MONTH_ABBR[int(m)]} {int(y)}" for m, y in zip(month[valid], year[valid])
        ]
    sort_key = (year * 100 + month).astype("float64")
    return labels, sort_key


def supply_sequence_sort(df):
    """Order each site's supplies the way CPD pairs them.

    Cycle month first, then the supply number in 'Type of supply' (1st, 2nd,
    3rd...), then the date as a tie-breaker. This keeps 'Oct 2nd after
    Oct 1st', 'Nov 1st after Oct 2nd' and 'Dec 1st after the last November
    supply' regardless of upload order or a delivery dated in the next month.
    """
    out = df.copy()
    labels, cycle_key = supply_cycle_parts(
        get_col(out, "Supply Date"), get_col(out, "Type of supply", "")
    )
    numbers = get_col(out, "Type of supply", "").astype(str).str.extract(
        r"(\d+)\s*(?:st|nd|rd|th)", expand=False
    )
    out["__cycle_label__"] = labels.astype("string").fillna("")
    out["__cycle_key__"] = pd.to_numeric(cycle_key, errors="coerce").fillna(0)
    out["__ordinal__"] = pd.to_numeric(numbers, errors="coerce").fillna(0).astype(int)
    return out.sort_values(
        ["Site ID", "__cycle_key__", "__ordinal__", "Supply Date"], kind="stable"
    ).reset_index(drop=True)


def supply_upsert_key(site_id, supply_day, type_value, cycle_label):
    """A delivery is identified by site, date, supply type and cycle."""
    type_text = " ".join(str(type_value if type_value is not None else "").split()).lower()
    if pd.isnull(supply_day):
        return (str(site_id), "date", None, None)
    day = pd.Timestamp(supply_day).date()
    if type_text and type_text != "nan" and pd.notna(cycle_label):
        return (str(site_id), str(cycle_label), type_text, day)
    return (str(site_id), "date", day, day)


def supply_delivery_key(site_id, supply_day, type_value, cycle_label):
    """The delivery a record represents inside its cycle: site, cycle month
    and the supply number in 'Type of supply' (1st, 2nd, 3rd...).

    A corrected supply date keeps the same delivery key, so a new record for
    'Dec 1st Supply' replaces the old dated record instead of showing twice in
    the same cycle. Unnumbered types fall back to the type label; rows without
    a cycle or type fall back to the date.
    """
    site = str(site_id)
    if pd.isnull(supply_day):
        return f"{site}|date|None|None"
    type_text = " ".join(str(type_value if type_value is not None else "").split()).lower()
    if pd.isna(cycle_label) or not type_text or type_text == "nan":
        day = pd.Timestamp(supply_day).strftime("%Y-%m-%d")
        return f"{site}|date|{day}|{day}"
    number = re.search(r"(\d+)\s*(?:st|nd|rd|th)", type_text)
    if number:
        return f"{site}|{str(cycle_label)}|ordinal|{int(number.group(1))}"
    return f"{site}|{str(cycle_label)}|type|{type_text}"


def supply_delivery_keys(df):
    cycles, _ = supply_cycle_parts(
        get_col(df, "Supply Date"), get_col(df, "Type of supply")
    )
    return pd.Series(
        [
            supply_delivery_key(site, day, type_value, cycle)
            for site, day, type_value, cycle in zip(
                get_col(df, "Site ID").astype(str),
                get_col(df, "Supply Date"),
                get_col(df, "Type of supply"),
                cycles,
            )
        ],
        index=df.index,
    )


def cpd_change_payload(previous_cpd, new_cpd, source, note=""):
    previous = safe_float(previous_cpd)
    updated = safe_float(new_cpd)
    return {
        "Approved CPD": updated,
        "CPD Previous Value": previous,
        "CPD Updated At": datetime.now(timezone.utc).replace(tzinfo=None),
        "CPD Updated By": str(st.session_state.get("role", "Admin")),
        "CPD Update Source": str(source),
        "CPD Review Status": CPD_QUEUE_PENDING,
        "CPD Validation Note": str(note or "").strip(),
        "CPD Checked At": None,
        "CPD Checked By": "",
    }


def previous_uploaded_cpd(df_raw, doc_id):
    """Approved CPD already stored for a record an upload is about to overwrite."""
    if doc_id is None or df_raw is None or "doc_id" not in df_raw.columns:
        return 0.0
    matches = df_raw.loc[df_raw["doc_id"].astype(str) == str(doc_id)]
    if matches.empty:
        return 0.0
    return safe_float(matches.iloc[0].get("Approved CPD", 0.0))


def _record_timestamp(value):
    if value is None or value == "":
        return pd.NaT
    ts = pd.to_datetime(value, errors="coerce")
    if pd.isna(ts):
        return pd.NaT
    ts = pd.Timestamp(ts)
    if ts.tzinfo is not None:
        ts = ts.tz_convert(None)
    return ts


def pick_latest_record(doc_ids, stored_records):
    """Pick the most recently saved document among duplicates for one site and date."""
    best_id = None
    best_ts = pd.NaT
    for doc_id in doc_ids:
        stored = (stored_records or {}).get(str(doc_id)) or {}
        ts = _record_timestamp(stored.get("Record Updated At"))
        if best_id is None:
            best_id, best_ts = doc_id, ts
        elif pd.notna(ts) and (pd.isna(best_ts) or ts > best_ts):
            best_id, best_ts = doc_id, ts
    return best_id


def upload_record_unchanged(stored, record):
    """True when Firestore already stores exactly what this upload row would write."""
    if stored is None:
        return False
    for field, new_value in record.items():
        stored_value = stored.get(field)
        if field == "Supply Date":
            old_day = pd.to_datetime(stored_value, errors="coerce")
            new_day = pd.to_datetime(new_value, errors="coerce")
            if pd.isnull(old_day) or pd.isnull(new_day) or old_day.date() != new_day.date():
                return False
        elif isinstance(new_value, (int, float)) and not isinstance(new_value, bool):
            if abs(safe_float(stored_value) - float(new_value)) > 1e-6:
                return False
        elif str(stored_value if stored_value is not None else "") != str(new_value):
            return False
    return True


def add_cpd_update_to_batch(batch, doc_id, previous_cpd, new_cpd, source, note=""):
    previous = safe_float(previous_cpd)
    updated = safe_float(new_cpd)
    if updated < 0 or abs(updated - previous) < 1e-9:
        return False
    batch.update(
        db.collection("supplies").document(str(doc_id)),
        cpd_change_payload(previous, updated, source, note),
    )
    return True


def build_cpd_validation_queue(base_df, update_date=None, cycle_label=None, include_checked=True):
    if base_df.empty or "CPD Updated At" not in base_df.columns:
        return pd.DataFrame()

    queue = base_df.copy()
    queue["CPD Updated At"] = to_date_column(queue["CPD Updated At"])
    queue = queue[queue["CPD Updated At"].notna()].copy()
    if update_date is not None:
        wanted_day = pd.Timestamp(update_date).date()
        queue = queue[queue["CPD Updated At"].dt.date == wanted_day].copy()
    if cycle_label:
        if "Supply Cycle" not in queue.columns:
            queue["Supply Cycle"], _ = supply_cycle_parts(
                get_col(queue, "Supply Date"), get_col(queue, "Type of supply")
            )
        queue = queue[queue["Supply Cycle"] == cycle_label].copy()
    if not include_checked:
        queue = queue[queue.get("CPD Review Status", CPD_QUEUE_PENDING) != CPD_QUEUE_CHECKED].copy()
    if queue.empty:
        return pd.DataFrame()

    queue["Review Status"] = get_col(queue, "CPD Review Status", CPD_QUEUE_PENDING).fillna(CPD_QUEUE_PENDING)
    queue["CPD Validation Queue"] = np.where(
        queue["Review Status"] == CPD_QUEUE_CHECKED, CPD_QUEUE_CHECKED, CPD_QUEUE_PENDING
    )
    queue["Previous CPD"] = pd.to_numeric(get_col(queue, "CPD Previous Value", 0.0), errors="coerce").fillna(0.0)
    queue["Updated CPD"] = pd.to_numeric(get_col(queue, "Approved CPD", 0.0), errors="coerce").fillna(0.0)
    queue["CPD Change"] = queue["Updated CPD"] - queue["Previous CPD"]
    queue["Queue Date"] = queue["CPD Updated At"].dt.normalize()
    queue["Updated At"] = queue["CPD Updated At"]
    queue["Update Source"] = get_col(queue, "CPD Update Source", "").fillna("")
    queue["Updated By"] = get_col(queue, "CPD Updated By", "").fillna("")
    queue["Validation Note"] = get_col(queue, "CPD Validation Note", "").fillna("")

    columns = [
        "CPD Validation Queue", "Queue Date", "Updated At", "Site ID", "Region", "Cluster", "Zones",
        "Supply Cycle", "Supply Date", "Previous CPD", "Updated CPD", "CPD Change",
        "Update Source", "Updated By", "Review Status", "Validation Note", "doc_id",
    ]
    queue = queue[[c for c in columns if c in queue.columns]].sort_values(
        ["Site ID", "Supply Date"], kind="stable"
    )
    return queue.reset_index(drop=True)


def get_col(df, name, fill=np.nan):
    if name in df.columns:
        return df[name]
    return pd.Series(fill, index=df.index, dtype="float64")


def num_col(df, name):
    return pd.to_numeric(get_col(df, name), errors="coerce").fillna(0.0)


def apply_eq(mask, df, column, value):
    if column not in df.columns:
        return mask
    if isinstance(value, (list, tuple, set)):
        if not value:
            return mask & False
        return mask & df[column].isin(list(value))
    if value != "All":
        return mask & (df[column] == value)
    return mask


def in_window(df, column, start, end):
    if column not in df.columns:
        return pd.Series(True, index=df.index)
    ts_start = pd.Timestamp(start)
    ts_end = pd.Timestamp(end) + pd.Timedelta(days=1)
    return (df[column] >= ts_start) & (df[column] < ts_end)


# ---------- 1. FIREBASE CONNECTION ----------
@st.cache_resource
def init_firebase():
    try:
        config = dict(secret("firebase_config"))
        cred = credentials.Certificate(config)
        if not firebase_admin._apps:
            # Firestore does not use databaseURL (that is Realtime Database only).
            firebase_admin.initialize_app(cred)
        return firestore.client()
    except Exception as e:
        st.error(f"Database connection failed: {e}")
        return None


db = init_firebase()


SNAPSHOT_TTL_SECONDS = 2 * 60 * 60
SNAPSHOT_COLLECTION = "app_snapshots"
SNAPSHOT_FORMAT = 1
SNAPSHOT_CHUNK_BYTES = 600_000


@st.cache_resource
def _snapshot_store():
    """Server-wide copy of each collection, so page reruns cost no Firestore reads."""
    return {}


def _stream_collection(collection_name):
    rows = []
    for doc in db.collection(collection_name).stream():
        row = {k: unwrap_value(v) for k, v in (doc.to_dict() or {}).items()}
        row["doc_id"] = doc.id
        rows.append(row)
    return pd.DataFrame(rows)


def _snapshot_clean_value(value):
    if value is None:
        return None
    if isinstance(value, dict):
        return {str(k): _snapshot_clean_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_snapshot_clean_value(v) for v in value]
    try:
        if pd.isnull(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, pd.Timestamp):
        return {"__datetime__": value.isoformat()}
    if isinstance(value, datetime):
        return {"__datetime__": value.isoformat()}
    if isinstance(value, date):
        return {"__date__": value.isoformat()}
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _snapshot_restore_value(value):
    if isinstance(value, dict):
        if "__datetime__" in value:
            ts = pd.to_datetime(value["__datetime__"], errors="coerce")
            if pd.isna(ts):
                return None
            ts = pd.Timestamp(ts)
            if ts.tzinfo is not None:
                ts = ts.tz_convert(None)
            return ts.to_pydatetime()
        if "__date__" in value:
            ts = pd.to_datetime(value["__date__"], errors="coerce")
            return None if pd.isna(ts) else pd.Timestamp(ts).date()
        return {k: _snapshot_restore_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_snapshot_restore_value(v) for v in value]
    return value


def _write_collection_snapshot(collection_name, df):
    """Store the whole collection as a few compressed documents.

    The real data still lives one document per record; this snapshot is only a
    read cache so a restart costs a handful of reads instead of one read per
    record (which is what exhausted the free Firestore daily read quota).
    """
    collection_ref = db.collection(SNAPSHOT_COLLECTION)
    chunks = []
    current_chunk = []
    current_size = 0
    records = df.to_dict("records") if not df.empty else []
    for record in records:
        clean_row = {str(k): _snapshot_clean_value(v) for k, v in record.items()}
        row_size = len(json.dumps(clean_row, ensure_ascii=False).encode("utf-8")) + 1
        if current_chunk and current_size + row_size > SNAPSHOT_CHUNK_BYTES:
            chunks.append(current_chunk)
            current_chunk = []
            current_size = 0
        current_chunk.append(clean_row)
        current_size += row_size
    if current_chunk:
        chunks.append(current_chunk)
    snapshot_id = f"{time.time_ns()}"
    for index, chunk in enumerate(chunks):
        payload = json.dumps(chunk, ensure_ascii=False).encode("utf-8")
        blob = base64.b64encode(zlib.compress(payload, 6)).decode("ascii")
        collection_ref.document(f"{collection_name}__chunk_{index:04d}").set({
            "collection": collection_name,
            "snapshot_id": snapshot_id,
            "index": index,
            "rows": len(chunk),
            "data": blob,
        })
    collection_ref.document(f"{collection_name}__meta").set({
        "collection": collection_name,
        "format": SNAPSHOT_FORMAT,
        "snapshot_id": snapshot_id,
        "chunk_count": len(chunks),
        "rows": int(len(df)),
        "updated_at": datetime.now(timezone.utc).replace(tzinfo=None),
    })


def _read_collection_snapshot(collection_name):
    collection_ref = db.collection(SNAPSHOT_COLLECTION)
    meta_snap = collection_ref.document(f"{collection_name}__meta").get()
    if not meta_snap.exists:
        return None
    meta = meta_snap.to_dict() or {}
    if meta.get("format") != SNAPSHOT_FORMAT or meta.get("collection") != collection_name:
        return None
    chunk_count = int(meta.get("chunk_count", 0) or 0)
    snapshot_id = meta.get("snapshot_id")
    rows = []
    for index in range(chunk_count):
        chunk_snap = collection_ref.document(
            f"{collection_name}__chunk_{index:04d}"
        ).get()
        if not chunk_snap.exists:
            return None
        chunk_data = chunk_snap.to_dict() or {}
        if snapshot_id is None or chunk_data.get("snapshot_id") != snapshot_id:
            # The snapshot was replaced mid-write or is from another format.
            return None
        blob = chunk_data.get("data")
        if not blob:
            return None
        try:
            payload = json.loads(zlib.decompress(base64.b64decode(blob)).decode("utf-8"))
        except Exception:
            return None
        rows.extend(payload)
    if chunk_count == 0:
        return pd.DataFrame()
    if len(rows) != int(meta.get("rows", len(rows)) or 0):
        return None
    decoded = [
        {k: _snapshot_restore_value(v) for k, v in row.items()} for row in rows
    ]
    return pd.DataFrame(decoded)


def collection_df(collection_name):
    store = _snapshot_store()
    entry = store.get(collection_name)
    if entry is not None and time.time() - entry["loaded_at"] <= SNAPSHOT_TTL_SECONDS:
        return entry["df"].copy()
    try:
        df = _read_collection_snapshot(collection_name)
        if df is None:
            df = _stream_collection(collection_name)
            try:
                _write_collection_snapshot(collection_name, df)
            except Exception:
                pass
    except Exception:
        if entry is not None:
            # Keep showing the last good snapshot instead of an empty dashboard.
            return entry["df"].copy()
        raise
    store[collection_name] = {"df": df, "loaded_at": time.time()}
    return df.copy()


def invalidate_collection(collection_name):
    _snapshot_store().pop(collection_name, None)


def apply_collection_changes(collection_name, updates=None, inserts=None, deletes=None):
    """Apply writes that were just committed to the in-memory snapshot and save it.

    No documents are read back from Firestore, and the snapshot is rewritten
    as a few chunk documents, so an edit costs only the writes it truly needs.
    """
    updates = {str(k): dict(v) for k, v in (updates or {}).items()}
    inserts = [(str(k), dict(v)) for k, v in (inserts or [])]
    deletes = {str(d) for d in (deletes or [])}
    if not updates and not inserts and not deletes:
        return
    store = _snapshot_store()
    entry = store.get(collection_name)
    if entry is None:
        try:
            df = collection_df(collection_name)
        except Exception:
            return
        entry = store.get(collection_name)
        if entry is None:
            entry = {"df": df, "loaded_at": time.time()}
            store[collection_name] = entry
    df = entry["df"]
    records = df.to_dict("records") if not df.empty else []
    result = []
    seen = set()
    for record in records:
        doc_id = str(record.get("doc_id"))
        if doc_id in deletes:
            continue
        if doc_id in updates:
            merged = dict(record)
            merged.update(updates[doc_id])
            merged["doc_id"] = record.get("doc_id", doc_id)
            result.append(merged)
            seen.add(doc_id)
        else:
            result.append(record)
    for doc_id, payload in updates.items():
        if doc_id not in seen and doc_id not in deletes:
            merged = dict(payload)
            merged["doc_id"] = doc_id
            result.append(merged)
    for doc_id, payload in inserts:
        if doc_id in deletes:
            continue
        merged = dict(payload)
        merged["doc_id"] = doc_id
        result.append(merged)
    new_df = pd.DataFrame(result)
    if new_df.empty:
        new_df = pd.DataFrame(columns=list(df.columns) if len(df.columns) else ["doc_id"])
    entry["df"] = new_df
    entry["loaded_at"] = time.time()
    try:
        _write_collection_snapshot(collection_name, new_df)
    except Exception:
        pass


def _load_error_message(label, error):
    text = str(error)
    if "429" in text or "quota" in text.lower():
        return (
            f"{label} load issue: Firestore read quota exceeded (429). Your data is safe — the "
            "Firebase project has used its free daily read quota. It resets at midnight US Pacific. "
            "This version stores a compact snapshot so normal use costs only a few reads per restart."
        )
    return f"{label} load issue: {error}"


# ---------- 2. SECURITY & LOGIN ----------
try:
    controller = CookieController()
except Exception:
    controller = None


def cookie_get(key):
    if controller is None:
        return None
    try:
        cookies = controller.getAll()
    except Exception:
        return None
    return cookies.get(key) if isinstance(cookies, dict) else None


def cookie_set(key, value):
    if controller is None:
        return
    try:
        expires = datetime.now(timezone.utc) + timedelta(seconds=COOKIE_TTL_SECONDS)
        controller.set(key, value, expires=expires)
    except Exception:
        # Login still works for the current session if browser cookies fail.
        pass


def cookie_delete(key):
    if controller is None:
        return
    for name in ("delete", "remove", "expire"):
        fn = getattr(controller, name, None)
        if callable(fn):
            try:
                fn(key)
                return
            except Exception:
                continue


ADMIN_AUTH_COLLECTION = "app_settings"
ADMIN_AUTH_DOC_ID = "admin_auth"
ADMIN_AUTH_CACHE_TTL = 24 * 60 * 60
PBKDF2_ITERATIONS = 200_000
_admin_auth_error = False


@st.cache_resource
def _admin_auth_cache():
    return {}


def _hash_password(password, salt=None):
    salt = salt or os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return {
        "salt": base64.b64encode(salt).decode("ascii"),
        "hash": base64.b64encode(digest).decode("ascii"),
        "iterations": PBKDF2_ITERATIONS,
    }


def _password_matches(password, stored):
    try:
        salt = base64.b64decode(stored["salt"])
        expected = base64.b64decode(stored["hash"])
        iterations = int(stored.get("iterations", PBKDF2_ITERATIONS))
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(digest, expected)
    except (KeyError, TypeError, ValueError):
        return False


def _stored_admin_auth():
    global _admin_auth_error
    _admin_auth_error = False
    cache = _admin_auth_cache()
    entry = cache.get("admin_auth")
    if entry is not None and time.time() - entry["loaded_at"] <= ADMIN_AUTH_CACHE_TTL:
        return entry["value"]
    if not db:
        return entry["value"] if entry is not None else None
    try:
        snap = db.collection(ADMIN_AUTH_COLLECTION).document(ADMIN_AUTH_DOC_ID).get()
        value = snap.to_dict() if snap.exists else None
        cache["admin_auth"] = {"value": value, "loaded_at": time.time()}
        return value
    except Exception:
        # Quota or network trouble must not lock the admin out: keep using the
        # last password hash we saw in this server process.
        _admin_auth_error = True
        return entry["value"] if entry is not None else None


def save_admin_password(new_password):
    if not db:
        raise RuntimeError("Database not connected.")
    payload = {
        **_hash_password(new_password),
        "updated_at": datetime.now(timezone.utc).replace(tzinfo=None),
    }
    db.collection(ADMIN_AUTH_COLLECTION).document(ADMIN_AUTH_DOC_ID).set(payload)
    _admin_auth_cache()["admin_auth"] = {"value": payload, "loaded_at": time.time()}


def verify_admin_password(password):
    if not password:
        return False

    stored = _stored_admin_auth()
    if stored and stored.get("salt") and stored.get("hash"):
        return _password_matches(password, stored)

    # Nothing stored yet: accept the secrets password once, then keep only a
    # salted hash so the password can be changed from inside the app.
    initial = str(secret("admin_password", "") or "")
    if not initial or not hmac.compare_digest(password.encode("utf-8"), initial.encode("utf-8")):
        return False
    try:
        save_admin_password(password)
    except Exception:
        pass
    return True


if "logged_in" not in st.session_state and cookie_get("logged_in") == "true":
    # A cookie is client-editable, so it restores Team only. Admin always
    # requires the password.
    if (cookie_get("role") or "Team") == "Admin":
        cookie_delete("logged_in")
        cookie_delete("role")
    else:
        st.session_state.logged_in = True
        st.session_state.role = "Team"

if "logged_in" not in st.session_state or not st.session_state.logged_in:
    st.title("🔒 Access Portal")
    tab1, tab2 = st.tabs(["👥 Team Access", "🔑 Admin Login"])
    with tab1:
        st.write("Load data, add waybills, and view basic supply metrics. (No password required)")
        if st.button("Enter as Team"):
            st.session_state.logged_in = True
            st.session_state.role = "Team"
            cookie_set("logged_in", "true")
            cookie_set("role", "Team")
            st.rerun()
    with tab2:
        st.write("Full access to analytics, editing, and database management.")
        password = st.text_input("Enter Admin Password", type="password")
        st.caption(
            "First login uses the admin_password from Streamlit secrets. "
            "After logging in you can set your own under Admin Controls → Change Admin Password."
        )
        if st.button("Login as Admin"):
            if verify_admin_password(password):
                st.session_state.logged_in = True
                st.session_state.role = "Admin"
                st.rerun()
            elif _admin_auth_error:
                st.error(
                    "The saved admin password could not be read from the database right now. "
                    "Use the admin_password from Streamlit secrets for this login, or wait for "
                    "the Firestore daily quota to reset at midnight US Pacific."
                )
            else:
                st.error("Incorrect password.")
    st.stop()

st.title("📊 Supply & CPD Tracker App")

if st.session_state.role == "Admin":
    st.sidebar.success("🔑 Logged in as Admin")
else:
    st.sidebar.info("👥 Logged in as Team Member")

if st.sidebar.button("Logout"):
    st.session_state.logged_in = False
    st.session_state.role = None
    cookie_delete("logged_in")
    cookie_delete("role")
    st.rerun()

st.sidebar.caption(f"App version: {APP_VERSION}")

# Manual refresh: clear cached data and reload the latest records
if st.sidebar.button(
    "🔄 Refresh Data",
    use_container_width=True,
    help="Clears cached data and reloads the latest records from the database",
):
    invalidate_collection("supplies")
    invalidate_collection("waybills")
    st.session_state.pop("file_to_upload", None)
    st.rerun()


# ---------- 3. LOAD DATA (SUPPLIES & WAYBILLS) ----------
df_raw = pd.DataFrame()
df_math = pd.DataFrame()
df_waybills = pd.DataFrame()
dropped_supply_rows = 0
duplicate_supply_details = []


def prepare_supplies(df):
    global dropped_supply_rows, duplicate_supply_details
    duplicate_supply_details = []
    if df.empty:
        return df, pd.DataFrame()

    df = df.copy()
    if "Site ID" not in df.columns and "Site" in df.columns:
        df = df.rename(columns={"Site": "Site ID"})
    if "Supply Date" not in df.columns and "Date" in df.columns:
        df = df.rename(columns={"Date": "Supply Date"})

    if "Site ID" in df.columns:
        df["Site ID"] = df["Site ID"].astype(str).str.strip()
    if "Supply Date" in df.columns:
        df["Supply Date"] = to_date_column(df["Supply Date"])
    for col in SUPPLY_NUM_COLS:
        if col in df.columns:
            df[col] = df[col].apply(clean_numeric).fillna(0.0)
    if "Zones" in df.columns:
        df["Zones"] = df["Zones"].astype(str).str.strip().str.upper()

    if "Site ID" not in df.columns or "Supply Date" not in df.columns:
        return df, pd.DataFrame()

    usable = ~df["Site ID"].apply(is_blank_site) & df["Supply Date"].notna()
    dropped_supply_rows = int((~usable).sum())
    df = df[usable].copy()
    if df.empty:
        return df, pd.DataFrame()

    # A delivery can be saved twice: once with a wrong type/cycle label or a
    # wrong date, and once corrected. Adding them doubles the tank level and
    # breaks CPD pairing, so calculations use one record per site+date and one
    # record per delivery (site + cycle + supply number): the most recently
    # saved one (every upload, manual entry and edit stamps "Record Updated At").
    # Older legacy records without a timestamp fall back to the one leaving the
    # tank fullest.
    after_level = (
        num_col(df, "Qty before supply Tank 1") + num_col(df, "QTY supplied Tank 1")
        + num_col(df, "Qty before supply Tank 2") + num_col(df, "QTY supplied Tank 2")
    )
    supplied_level = (
        num_col(df, "QTY supplied Tank 1") + num_col(df, "QTY supplied Tank 2")
    )
    if "Record Updated At" in df.columns:
        updated_at = pd.Series(
            [_record_timestamp(v) for v in df["Record Updated At"]],
            index=df.index,
            dtype="datetime64[ns]",
        )
    else:
        updated_at = pd.Series(pd.NaT, index=df.index, dtype="datetime64[ns]")
    work = df.assign(
        __after_level__=after_level,
        __supplied__=supplied_level,
        __updated_at__=updated_at,
        __delivery__=supply_delivery_keys(df),
    ).sort_values(
        ["__updated_at__", "__after_level__", "__supplied__"],
        na_position="first",
        kind="stable",
    )
    duplicate_detail_map = {}
    date_dup_groups = work.groupby(["Site ID", "Supply Date"], dropna=False).size()
    for (dup_site, dup_day), dup_count in date_dup_groups[date_dup_groups > 1].items():
        duplicate_detail_map[(str(dup_site), pd.Timestamp(dup_day).strftime("%Y-%m-%d"))] = int(dup_count)
    delivery_groups = work.groupby("__delivery__", dropna=False).size()
    for delivery_key, delivery_count in delivery_groups[delivery_groups > 1].items():
        if "|date|" in str(delivery_key):
            continue
        members = work.loc[work["__delivery__"] == delivery_key]
        member_dates = pd.to_datetime(
            members["Supply Date"], errors="coerce"
        ).dropna().dt.strftime("%Y-%m-%d").unique()
        if len(member_dates) <= 1:
            continue
        member_site = str(delivery_key).split("|", 1)[0]
        for day_text in member_dates:
            pair = (member_site, str(day_text))
            duplicate_detail_map[pair] = max(
                duplicate_detail_map.get(pair, 0), int(delivery_count)
            )
    duplicate_supply_details = sorted(
        (site, day, count) for (site, day), count in duplicate_detail_map.items()
    )
    df_math = (
        work.drop_duplicates("__delivery__", keep="last")
        .drop_duplicates(["Site ID", "Supply Date"], keep="last")
        .drop(columns=["__after_level__", "__supplied__", "__updated_at__", "__delivery__"])
        .reset_index(drop=True)
    )
    return df, df_math


def check_truck_variance(row):
    prev = row["Prev Remaining QTY (L)"]
    if pd.isnull(prev):
        return "First Trip"
    if prev == 0:
        return "N/A"
    pct = abs(row["Initial QTY (L)"] - prev) / abs(prev) * 100
    return f"🚨 {pct:.1f}% Variance" if pct > 3.0 else "✅ OK"


def prepare_waybills(df):
    if df.empty:
        return df

    df = df.copy()
    if "Trip Start Date" not in df.columns and "Waybill Date" in df.columns:
        df["Trip Start Date"] = df["Waybill Date"]

    for col in ("Trip Start Date", "Trip End Date"):
        if col in df.columns:
            df[col] = to_date_column(df[col])

    for col in WB_NUM_COLS:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)

    if "Mapped Sites" in df.columns and "Supplied Sites" in df.columns:
        df["Site Variance"] = df["Mapped Sites"] - df["Supplied Sites"]

    sort_cols = [c for c in ("Truck Number", "Trip Start Date") if c in df.columns]
    if sort_cols:
        df = df.sort_values(sort_cols)

    if {"Loaded QTY (L)", "Supplied QTY (L)", "Initial QTY (L)"} <= set(df.columns):
        df["Delivery Difference (L)"] = (
            df["Loaded QTY (L)"] + df["Initial QTY (L)"] - df["Supplied QTY (L)"]
        )

    if "Truck Number" in df.columns and "Remaining QTY (L)" in df.columns:
        df["Prev Remaining QTY (L)"] = df.groupby("Truck Number")["Remaining QTY (L)"].shift(1)
    if "Initial QTY (L)" in df.columns and "Prev Remaining QTY (L)" in df.columns:
        df["Truck Variance Status"] = df.apply(check_truck_variance, axis=1)

    if "Trip Start Date" in df.columns:
        df = df.sort_values("Trip Start Date", ascending=False)
    return df


if db:
    try:
        df_raw, df_math = prepare_supplies(collection_df("supplies"))
    except Exception as e:
        st.warning(_load_error_message("Supplies", e))
    try:
        df_waybills = prepare_waybills(collection_df("waybills"))
    except Exception as e:
        st.warning(_load_error_message("Waybills", e))
    if st.session_state.role == "Admin":
        st.sidebar.info(f"📊 Loaded {len(df_raw)} supply records & {len(df_waybills)} waybills.")
    else:
        st.sidebar.info(f"📊 Loaded {len(df_raw)} supply records.")
    if dropped_supply_rows:
        st.sidebar.warning(
            f"⚠️ {dropped_supply_rows} supply rows skipped (missing/invalid Site ID or Supply Date)."
        )
    if duplicate_supply_details:
        dup_examples = ", ".join(
            f"{site} ({day})" for site, day, _ in duplicate_supply_details[:5]
        )
        more = len(duplicate_supply_details) - 5
        if more > 0:
            dup_examples += f" and {more} more"
        st.sidebar.warning(
            f"⚠️ {len(duplicate_supply_details)} duplicate site/date pair(s) found "
            f"(e.g. {dup_examples}). This includes the same delivery saved again with a "
            "different date. Calculations use the most recently saved record; re-upload the "
            "Excel file to remove old duplicates automatically, or delete them in Single Record Edit."
        )

if not df_math.empty:
    df_math["Supply Cycle"], df_math["__cycle_sort__"] = supply_cycle_parts(
        get_col(df_math, "Supply Date"), get_col(df_math, "Type of supply")
    )
if not df_raw.empty:
    df_raw["Supply Cycle"], df_raw["__cycle_sort__"] = supply_cycle_parts(
        get_col(df_raw, "Supply Date"), get_col(df_raw, "Type of supply")
    )

cycle_options = []
if not df_math.empty and "Supply Cycle" in df_math.columns:
    cycle_options = (
        df_math[["Supply Cycle", "__cycle_sort__"]]
        .dropna(subset=["Supply Cycle"])
        .drop_duplicates("Supply Cycle")
        .sort_values("__cycle_sort__", ascending=False)["Supply Cycle"]
        .tolist()
    )
latest_cycle = cycle_options[0] if cycle_options else None

# ---------- 4. DATA INPUT (Role-Based) ----------
st.sidebar.header("📥 Data Input")

if st.session_state.role == "Admin":
    input_options = (
        "Manual Entry", "Update Site CPD", "Upload Approved CPDs", "Edit Single Record",
        "Bulk Edit (Spreadsheet)", "Upload Excel File",
    )
else:
    input_options = ("Manual Entry", "Upload Excel File")

input_method = st.sidebar.radio("How would you like to input data?", input_options, horizontal=True)

if input_method == "Manual Entry":
    st.sidebar.subheader("Enter Supply Details")
    site_id = ""
    site_default_cpd = 0.0
    region = ""
    cluster = ""
    zone = "A1"
    existing_sites = (
        sorted({s for s in df_raw["Site ID"].astype(str) if not is_blank_site(s)})
        if not df_raw.empty and "Site ID" in df_raw.columns else []
    )
    if existing_sites:
        site_id = str(st.sidebar.selectbox("Select Site", existing_sites))
        site_df = df_raw[df_raw["Site ID"] == site_id].sort_values("Supply Date")
        last_record = site_df.iloc[-1]
        known_cpd = pd.to_numeric(site_df.get("Approved CPD"), errors="coerce").fillna(0.0)
        known_cpd = known_cpd[known_cpd > 0]
        site_default_cpd = float(known_cpd.iloc[-1]) if not known_cpd.empty else 0.0
        region = str(last_record.get("Region", "") or "")
        cluster = str(last_record.get("Cluster", "") or "")
        zone = str(last_record.get("Zones", "A1") or "A1")
        st.sidebar.text_input(
            "Region", value=region, disabled=True, key=f"manual_site_region_{site_id}"
        )
        st.sidebar.text_input(
            "Cluster", value=cluster, disabled=True, key=f"manual_site_cluster_{site_id}"
        )
        st.sidebar.text_input(
            "Zones", value=zone, disabled=True, key=f"manual_site_zone_{site_id}"
        )
        st.sidebar.success(f"Existing site: {site_id}")

        with st.sidebar.form("manual_entry_form"):
            col1, col2 = st.columns(2)
            with col1:
                qty_before_t1 = st.number_input("Qty before supply Tank 1", min_value=0.0, format="%.2f")
                qty_supplied_t1 = st.number_input("QTY supplied Tank 1", min_value=0.0, format="%.2f")
                qty_before_t2 = st.number_input("Qty before supply Tank 2", min_value=0.0, format="%.2f")
                qty_supplied_t2 = st.number_input("QTY supplied Tank 2", min_value=0.0, format="%.2f")
            with col2:
                if st.session_state.role == "Admin":
                    approved_cpd = st.number_input(
                        "Approved CPD", value=site_default_cpd, min_value=0.0, format="%.2f",
                        key=f"manual_approved_cpd_{site_id}",
                    )
                else:
                    approved_cpd = 0.0
                supply_date = st.date_input("Supply Date")
                bobtail = st.text_input("Bobtail number")
                supply_type = st.text_input("Type of supply", value="Oct 1st supply")

            submitted = st.form_submit_button("💾 Save to Database")
            if submitted:
                if not db:
                    st.error("Database not connected.")
                else:
                    record = {
                        "Site ID": str(site_id).strip(),
                        "Region": str(region), "Cluster": str(cluster),
                        "Zones": str(zone).strip().upper(),
                        "Qty before supply Tank 1": float(qty_before_t1),
                        "QTY supplied Tank 1": float(qty_supplied_t1),
                        "Qty before supply Tank 2": float(qty_before_t2),
                        "QTY supplied Tank 2": float(qty_supplied_t2),
                        "Approved CPD": float(approved_cpd),
                        "Supply Date": supply_date.strftime("%Y-%m-%d"),
                        "Bobtail number": str(bobtail),
                        "Type of supply": str(supply_type).strip(),
                        "Record Updated At": datetime.now(timezone.utc).replace(tzinfo=None),
                    }
                    existing_id = None
                    existing_cpd = 0.0
                    stale_ids = []
                    if not df_raw.empty and {"Site ID", "Supply Date", "doc_id"} <= set(df_raw.columns):
                        raw_types = df_raw["Type of supply"] if "Type of supply" in df_raw.columns else pd.Series("", index=df_raw.index)
                        raw_cycles, _ = supply_cycle_parts(df_raw["Supply Date"], raw_types)
                        new_cycle, _ = supply_cycle_parts(
                            pd.Series([pd.Timestamp(supply_date)]),
                            pd.Series([record["Type of supply"]]),
                        )
                        wanted = supply_upsert_key(
                            record["Site ID"], pd.Timestamp(supply_date),
                            record["Type of supply"], new_cycle.iloc[0],
                        )
                        wanted_delivery = supply_delivery_key(
                            record["Site ID"], pd.Timestamp(supply_date),
                            record["Type of supply"], new_cycle.iloc[0],
                        )
                        stored_lookup = {
                            str(d): r
                            for d, r in zip(df_raw["doc_id"], df_raw.to_dict("records"))
                            if pd.notnull(d)
                        }
                        record_day = pd.Timestamp(supply_date).date()
                        same_day_docs = df_raw.loc[
                            (df_raw["Site ID"].astype(str) == record["Site ID"])
                            & (df_raw["Supply Date"].dt.date == record_day),
                            "doc_id",
                        ].dropna().astype(str).tolist()
                        raw_deliveries = supply_delivery_keys(df_raw)
                        delivery_docs = [
                            str(doc) for doc, delivery in zip(df_raw["doc_id"], raw_deliveries)
                            if pd.notnull(doc) and delivery == wanted_delivery
                        ]
                        for site, day, type_value, cycle, doc in zip(
                            df_raw["Site ID"].astype(str), df_raw["Supply Date"],
                            raw_types, raw_cycles, df_raw["doc_id"],
                        ):
                            if pd.notnull(day) and supply_upsert_key(site, day, type_value, cycle) == wanted:
                                existing_id = str(doc)
                                break
                        if not existing_id:
                            # A corrected date or type label must not create a
                            # second record for the same delivery: update the
                            # most recently saved record for that delivery
                            # (site + cycle + supply number) instead, then the
                            # same site and date as a fallback.
                            if delivery_docs:
                                existing_id = pick_latest_record(delivery_docs, stored_lookup)
                            elif same_day_docs:
                                existing_id = pick_latest_record(same_day_docs, stored_lookup)
                        if existing_id:
                            existing_cpd = safe_float(
                                stored_lookup.get(str(existing_id), {}).get("Approved CPD", 0.0)
                            )
                            candidate_ids = set(same_day_docs) | set(delivery_docs)
                            stale_ids = sorted(d for d in candidate_ids if d != str(existing_id))

                    if existing_id:
                        if st.session_state.role != "Admin":
                            # Team may correct quantities but not the approved target.
                            record.pop("Approved CPD", None)
                        elif abs(safe_float(approved_cpd) - existing_cpd) > 1e-9:
                            record.update(cpd_change_payload(existing_cpd, approved_cpd, "Manual Entry"))
                        db.collection("supplies").document(str(existing_id)).update(record)
                        for stale_id in stale_ids:
                            db.collection("supplies").document(stale_id).delete()
                        saved_id = str(existing_id)
                        apply_collection_changes(
                            "supplies", updates={saved_id: record}, deletes=stale_ids
                        )
                        st.success("✅ This site already has this supply saved — it was updated, no duplicate created.")
                    else:
                        if st.session_state.role == "Admin" and safe_float(approved_cpd) > 0:
                            record.update(cpd_change_payload(0.0, approved_cpd, "Manual Entry"))
                        _, saved_ref = db.collection("supplies").add(record)
                        saved_id = str(saved_ref.id)
                        for stale_id in stale_ids:
                            db.collection("supplies").document(stale_id).delete()
                        apply_collection_changes(
                            "supplies", inserts=[(saved_id, record)], deletes=stale_ids
                        )
                        st.success("✅ Saved successfully!")
                    st.rerun()
    else:
        st.sidebar.warning("No existing sites are available. Upload supply records before using Manual Entry.")

elif input_method == "Update Site CPD":
    st.sidebar.subheader("🎯 Update Approved CPD for One Site")
    if df_math.empty or "Site ID" not in df_math.columns:
        st.sidebar.warning("No supply data available.")
    else:
        cpd_cycle = st.sidebar.selectbox(
            "Supply cycle", cycle_options,
            index=cycle_options.index(latest_cycle) if latest_cycle in cycle_options else 0,
        )
        all_sites = sorted(df_math["Site ID"].astype(str).unique().tolist())
        cpd_site = st.sidebar.selectbox("Site ID", all_sites)
        site_history = df_math[df_math["Site ID"].astype(str) == str(cpd_site)].sort_values("Supply Date")
        known_cpd = pd.to_numeric(site_history.get("Approved CPD"), errors="coerce").fillna(0.0)
        known_cpd = known_cpd[known_cpd > 0]
        current_site_cpd = float(known_cpd.iloc[-1]) if not known_cpd.empty else 0.0
        target_rows = site_history[site_history["Supply Cycle"] == cpd_cycle]
        if target_rows.empty:
            target_rows = site_history.tail(1)
            st.sidebar.caption(
                "This site has no supply in the selected cycle; its latest record will be updated."
            )
        else:
            st.sidebar.caption(
                f"Updates all {len(target_rows)} {cpd_site} supply record(s) in {cpd_cycle}. "
                "Earlier cycles stay unchanged."
            )
        with st.sidebar.form("site_cpd_form"):
            new_site_cpd = st.number_input(
                "New Approved CPD", value=current_site_cpd, min_value=0.0, format="%.2f"
            )
            cpd_note = st.text_input("Reason / note (optional)")
            save_site_cpd = st.form_submit_button("💾 Update Site CPD", type="primary")
        if save_site_cpd:
            if not db:
                st.sidebar.error("Database not connected.")
            elif new_site_cpd <= 0:
                st.sidebar.error("Approved CPD must be greater than zero.")
            else:
                try:
                    batch = db.batch()
                    changed = 0
                    changed_updates = {}
                    for _, row in target_rows.iterrows():
                        previous_cpd = row.get("Approved CPD", 0.0)
                        if add_cpd_update_to_batch(
                            batch, row["doc_id"], previous_cpd,
                            new_site_cpd, "Site CPD Update", cpd_note,
                        ):
                            changed += 1
                            changed_updates[str(row["doc_id"])] = cpd_change_payload(
                                previous_cpd, new_site_cpd, "Site CPD Update", cpd_note
                            )
                    if changed:
                        batch.commit()
                        apply_collection_changes("supplies", updates=changed_updates)
                        st.sidebar.success(
                            f"✅ Updated {cpd_site} to {new_site_cpd:,.2f} L/day "
                            f"in {changed} record(s). Added to the validation queue."
                        )
                    else:
                        st.sidebar.info("That CPD is already set for the selected record(s).")
                    st.rerun()
                except Exception as e:
                    st.sidebar.error(f"Could not update CPD: {e}")

elif input_method == "Upload Approved CPDs":
    st.sidebar.subheader("📤 Upload Approved CPDs")
    st.sidebar.caption(
        "Excel or CSV with 'Site ID' and 'Approved CPD' columns. The selected cycle is updated; "
        "sites without a supply in that cycle use their latest record."
    )
    cpd_upload_cycle = st.sidebar.selectbox(
        "Supply cycle", cycle_options,
        index=cycle_options.index(latest_cycle) if latest_cycle in cycle_options else 0,
    ) if cycle_options else None
    cpd_upload_note = st.sidebar.text_input("Reason / note for this upload (optional)")
    cpd_file = st.sidebar.file_uploader(
        "Choose approved CPD Excel or CSV", type=["xlsx", "csv"]
    )
    if cpd_file is not None:
        st.sidebar.success(f"✅ '{cpd_file.name}' is ready.")
        if st.sidebar.button("🚀 Upload Approved CPDs", type="primary"):
            file_to_process = cpd_file
            if not db:
                st.sidebar.error("Database not connected.")
            elif df_math.empty or not cpd_upload_cycle:
                st.sidebar.error("No supply records are available to update.")
            else:
                try:
                    file_to_process.seek(0)
                    if file_to_process.name.lower().endswith(".csv"):
                        cpd_upload_df = pd.read_csv(file_to_process)
                    else:
                        cpd_upload_df = pd.read_excel(file_to_process)
                    cpd_upload_df.columns = [str(c).strip() for c in cpd_upload_df.columns]

                    def cpd_upload_col(keywords):
                        for col in cpd_upload_df.columns:
                            normalized = str(col).lower().strip()
                            if all(keyword in normalized for keyword in keywords):
                                return col
                        return None

                    site_col = next(
                        (col for col in cpd_upload_df.columns
                         if re.sub(r"[^a-z0-9]", "", str(col).lower()) in {"site", "siteid"}),
                        None,
                    )
                    site_col = site_col or cpd_upload_col(["site", "id"])
                    value_col = cpd_upload_col(["approved", "cpd"]) or cpd_upload_col(["cpd"])
                    note_col = cpd_upload_col(["note"]) or cpd_upload_col(["reason"])
                    if not site_col or not value_col:
                        raise ValueError("The file must include Site ID and Approved CPD columns.")
                    cpd_upload_df = cpd_upload_df.rename(columns={
                        site_col: "Site ID", value_col: "Approved CPD",
                    })
                    if note_col:
                        cpd_upload_df = cpd_upload_df.rename(columns={note_col: "Note"})
                    cpd_upload_df["Site ID"] = cpd_upload_df["Site ID"].astype(str).str.strip()
                    cpd_upload_df["Approved CPD"] = cpd_upload_df["Approved CPD"].apply(clean_numeric)
                    cpd_upload_df = cpd_upload_df[
                        ~cpd_upload_df["Site ID"].apply(is_blank_site)
                        & (cpd_upload_df["Approved CPD"] > 0)
                    ].copy()
                    if cpd_upload_df.empty:
                        raise ValueError("No valid Site ID and positive Approved CPD rows were found.")
                    duplicate_sites = int(cpd_upload_df["Site ID"].duplicated().sum())
                    cpd_upload_df = cpd_upload_df.drop_duplicates("Site ID", keep="last")

                    known_sites = set(df_math["Site ID"].astype(str))
                    matched = cpd_upload_df[cpd_upload_df["Site ID"].isin(known_sites)]
                    unmatched_sites = sorted(set(cpd_upload_df["Site ID"]) - known_sites)
                    if matched.empty:
                        raise ValueError("None of the uploaded Site IDs exist in the supply database.")

                    batch = db.batch()
                    pending = 0
                    changed_records = 0
                    changed_sites = 0
                    changed_updates = {}
                    for _, upload_row in matched.iterrows():
                        site_id = upload_row["Site ID"]
                        site_history = df_math[df_math["Site ID"].astype(str) == site_id].sort_values("Supply Date")
                        target_rows = site_history[site_history["Supply Cycle"] == cpd_upload_cycle]
                        if target_rows.empty:
                            target_rows = site_history.tail(1)
                        row_note = str(upload_row.get("Note", "") or "").strip() or cpd_upload_note
                        site_changed = 0
                        for _, target_row in target_rows.iterrows():
                            previous_cpd = target_row.get("Approved CPD", 0.0)
                            changed = add_cpd_update_to_batch(
                                batch, target_row["doc_id"], previous_cpd,
                                upload_row["Approved CPD"], "Approved CPD Upload", row_note,
                            )
                            site_changed += int(changed)
                            if changed:
                                changed_updates[str(target_row["doc_id"])] = cpd_change_payload(
                                    previous_cpd, upload_row["Approved CPD"],
                                    "Approved CPD Upload", row_note,
                                )
                                pending += 1
                                if pending >= 400:
                                    batch.commit()
                                    batch = db.batch()
                                    pending = 0
                        changed_records += site_changed
                        changed_sites += int(site_changed > 0)
                    if pending:
                        batch.commit()
                    if changed_updates:
                        apply_collection_changes("supplies", updates=changed_updates)
                    st.sidebar.success(
                        f"✅ Updated {changed_sites} site(s) and {changed_records} supply record(s). "
                        "Changes are available in the CPD Validation Queue."
                    )
                    if duplicate_sites:
                        st.sidebar.info(f"ℹ️ Kept the last row for {duplicate_sites} duplicate Site ID(s).")
                    if unmatched_sites:
                        st.sidebar.warning(
                            f"⚠️ Skipped {len(unmatched_sites)} unknown Site ID(s): "
                            + ", ".join(unmatched_sites[:10])
                        )
                    st.rerun()
                except Exception as e:
                    st.sidebar.error(f"❌ CPD upload failed: {e}")

    template_df = pd.DataFrame({
        "Site ID": ["SITE-001", "SITE-002"],
        "Approved CPD": [125.50, 98.00],
        "Note": ["Approved daily target", "Approved daily target"],
    })
    template_output = io.BytesIO()
    template_df.to_excel(template_output, index=False, engine="openpyxl")
    st.download_button(
        "📥 Download Approved CPD Upload Template",
        data=template_output.getvalue(),
        file_name="approved_cpd_upload_template.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

elif input_method == "Edit Single Record":
    st.sidebar.subheader("✏️ Edit / Update Single Record")
    if not df_raw.empty and {"Site ID", "Supply Date", "doc_id"} <= set(df_raw.columns):
        edit_site = st.sidebar.selectbox("1. Select Site ID", sorted(df_raw["Site ID"].unique().tolist()))
        site_dates = df_raw.loc[df_raw["Site ID"] == edit_site, "Supply Date"].dropna().sort_values(ascending=False)
        date_options = [d.date() for d in site_dates]
        edit_date = st.sidebar.selectbox("2. Select Date to Edit", date_options) if date_options else None
        row_data_df = df_raw[
            (df_raw["Site ID"] == str(edit_site)) & (df_raw["Supply Date"].dt.date == edit_date)
        ] if edit_date else pd.DataFrame()
        if not row_data_df.empty:
            row_data = row_data_df.iloc[0]
            doc_id = row_data["doc_id"]
            st.sidebar.info(f"Editing record ID: {str(doc_id)[:8]}...")
            with st.sidebar.form("edit_form"):
                st.markdown("**Update Values:**")
                new_cpd = st.number_input("Approved CPD", value=safe_float(row_data.get("Approved CPD")), format="%.2f")
                new_q_b_t1 = st.number_input("Qty before supply Tank 1", value=safe_float(row_data.get("Qty before supply Tank 1")), format="%.2f")
                new_q_s_t1 = st.number_input("QTY supplied Tank 1", value=safe_float(row_data.get("QTY supplied Tank 1")), format="%.2f")
                new_q_b_t2 = st.number_input("Qty before supply Tank 2", value=safe_float(row_data.get("Qty before supply Tank 2")), format="%.2f")
                new_q_s_t2 = st.number_input("QTY supplied Tank 2", value=safe_float(row_data.get("QTY supplied Tank 2")), format="%.2f")
                new_bobtail = st.text_input("Bobtail number", value=str(row_data.get("Bobtail number", "") or ""))
                new_type = st.text_input("Type of supply", value=str(row_data.get("Type of supply", "") or ""))
                col_btn1, col_btn2 = st.columns(2)
                with col_btn1:
                    save_changes = st.form_submit_button("✅ Save", type="primary")
                with col_btn2:
                    delete_record = st.form_submit_button("🗑️ Delete", type="secondary")
            if not db:
                st.sidebar.error("Database not connected.")
            elif save_changes:
                update_data = {
                    "Qty before supply Tank 1": float(new_q_b_t1),
                    "QTY supplied Tank 1": float(new_q_s_t1),
                    "Qty before supply Tank 2": float(new_q_b_t2),
                    "QTY supplied Tank 2": float(new_q_s_t2),
                    "Bobtail number": str(new_bobtail),
                    "Type of supply": str(new_type),
                    "Record Updated At": datetime.now(timezone.utc).replace(tzinfo=None),
                }
                previous_record_cpd = safe_float(row_data.get("Approved CPD", 0.0))
                new_record_cpd = safe_float(new_cpd)
                if abs(new_record_cpd - previous_record_cpd) >= 1e-9:
                    update_data.update(
                        cpd_change_payload(previous_record_cpd, new_record_cpd, "Single Record Edit")
                    )
                batch = db.batch()
                batch.update(db.collection("supplies").document(doc_id), update_data)
                batch.commit()
                apply_collection_changes(
                    "supplies", updates={str(doc_id): update_data}
                )
                st.sidebar.success("✅ Record updated!")
                st.rerun()
            elif delete_record:
                db.collection("supplies").document(doc_id).delete()
                apply_collection_changes("supplies", deletes=[doc_id])
                st.sidebar.success("🗑️ Record deleted!")
                st.rerun()
        else:
            st.sidebar.warning("Could not find this specific record.")
    else:
        st.sidebar.warning("No data available to edit.")

elif input_method == "Bulk Edit (Spreadsheet)":
    st.sidebar.subheader("✏️ Bulk Update Records")
    if not df_raw.empty and "Supply Date" in df_raw.columns:
        unique_dates = sorted({d.date() for d in df_raw["Supply Date"].dropna()}, reverse=True)
        selected_bulk_date = st.sidebar.date_input("Select Date to Edit", value=unique_dates[0] if unique_dates else date.today())
        bulk_df = df_raw[df_raw["Supply Date"].dt.date == selected_bulk_date].copy()
        if not bulk_df.empty:
            st.sidebar.success(f"Found {len(bulk_df)} records for {selected_bulk_date}")
            editable_cols = ["Approved CPD", "Qty before supply Tank 1", "QTY supplied Tank 1",
                             "Qty before supply Tank 2", "QTY supplied Tank 2", "Bobtail number", "Type of supply"]
            editable_cols = [c for c in editable_cols if c in bulk_df.columns]
            numeric_edit = [c for c in editable_cols if c in SUPPLY_NUM_COLS]
            cols_to_show = [c for c in ["Site ID", "Region", "Zones", "doc_id"] + editable_cols if c in bulk_df.columns]
            st.subheader(f"Edit Records for {selected_bulk_date}")
            st.write("Click on any cell below to change the value. When finished, click 'Save All Changes'.")
            edited_df = st.data_editor(
                bulk_df[cols_to_show].drop(columns=["doc_id"], errors="ignore"),
                num_rows="fixed", use_container_width=True, key="bulk_editor",
            )
            if st.button("💾 Save All Changes to Database", type="primary"):
                if not db:
                    st.error("Database not connected.")
                else:
                    batch = db.batch()
                    count = 0
                    pending = 0
                    changed_ids = []
                    changed_updates = {}
                    edit_ts = datetime.now(timezone.utc).replace(tzinfo=None)
                    for idx in edited_df.index:
                        doc_id = bulk_df.loc[idx, "doc_id"]
                        update_data = {}
                        for col in editable_cols:
                            if col == "Approved CPD":
                                continue
                            val = edited_df.loc[idx, col]
                            if col in numeric_edit:
                                new_val = clean_numeric(val)
                                if abs(new_val - clean_numeric(bulk_df.loc[idx, col])) >= 1e-9:
                                    update_data[col] = new_val
                            else:
                                new_val = "" if pd.isnull(val) else str(val)
                                old_val = "" if pd.isnull(bulk_df.loc[idx, col]) else str(bulk_df.loc[idx, col])
                                if new_val != old_val:
                                    update_data[col] = new_val
                        if "Approved CPD" in editable_cols:
                            previous_cpd = safe_float(bulk_df.loc[idx, "Approved CPD"])
                            edited_cpd = safe_float(edited_df.loc[idx, "Approved CPD"])
                            if abs(edited_cpd - previous_cpd) >= 1e-9:
                                update_data.update(
                                    cpd_change_payload(previous_cpd, edited_cpd, "Bulk Edit")
                                )
                        count += 1
                        if update_data:
                            update_data["Record Updated At"] = edit_ts
                            batch.update(db.collection("supplies").document(doc_id), update_data)
                            changed_ids.append(doc_id)
                            changed_updates[str(doc_id)] = dict(update_data)
                            pending += 1
                            if pending >= 400:
                                batch.commit()
                                batch = db.batch()
                                pending = 0
                    if pending:
                        batch.commit()
                    if changed_updates:
                        apply_collection_changes("supplies", updates=changed_updates)
                    st.success(
                        f"✅ Successfully updated {len(changed_ids)} of {count} records in the database!"
                    )
                    st.rerun()
        else:
            st.warning("No records found for this date.")
    else:
        st.warning("Database is empty.")

elif input_method == "Upload Excel File":
    st.sidebar.subheader("Upload Excel to Database")
    st.sidebar.caption(
        "Safe to re-upload. Each supply is matched on Site ID + Type of supply + "
        "Supply Cycle; an existing match is updated and only new supplies are added. "
        "Rows already identical in the database are skipped."
    )
    uploaded_file = st.sidebar.file_uploader("Choose your Excel or CSV file", type=["xlsx", "csv"])
    if uploaded_file is not None:
        st.session_state["file_to_upload"] = uploaded_file
        st.sidebar.success(f"✅ File '{uploaded_file.name}' is ready.")
    if "file_to_upload" in st.session_state:
        if st.sidebar.button("🚀 CLICK HERE TO UPLOAD DATA TO DASHBOARD", type="primary"):
            file_to_process = st.session_state["file_to_upload"]
            if not db:
                st.sidebar.error("❌ Database not connected.")
            else:
                try:
                    file_to_process.seek(0)  # the buffer is consumed on the previous read
                    if file_to_process.name.lower().endswith(".csv"):
                        temp_df = pd.read_csv(file_to_process)
                    else:
                        temp_df = pd.read_excel(file_to_process)
                    if temp_df.empty:
                        st.sidebar.error("❌ The file appears to be empty.")
                        st.stop()

                    temp_df.columns = [str(c).strip() for c in temp_df.columns]

                    def find_col(keywords, exclude=()):
                        for col in temp_df.columns:
                            c = str(col).lower()
                            if any(x in c for x in exclude):
                                continue
                            if all(k in c for k in keywords):
                                return col
                        return None

                    rename_map = {}
                    pairs = [
                        (["before", "tank", "1"], (), "Qty before supply Tank 1"),
                        (["suppl", "tank", "1"], ("before",), "QTY supplied Tank 1"),
                        (["before", "tank", "2"], (), "Qty before supply Tank 2"),
                        (["suppl", "tank", "2"], ("before",), "QTY supplied Tank 2"),
                        (["approved", "cpd"], (), "Approved CPD"),
                        (["cpd"], (), "Approved CPD"),
                        (["supply", "date"], (), "Supply Date"),
                        (["date"], ("start", "end"), "Supply Date"),
                        (["site", "id"], (), "Site ID"),
                        (["site"], ("website", "variance", "mapped", "sites"), "Site ID"),
                        (["region"], (), "Region"),
                        (["cluster"], (), "Cluster"),
                        (["bobtail"], (), "Bobtail number"),
                        (["zone"], (), "Zones"),
                        (["type", "supply"], (), "Type of supply"),
                    ]
                    for keywords, exclude, target in pairs:
                        if target in rename_map.values():
                            continue
                        found = find_col(keywords, exclude)
                        if found:
                            rename_map[found] = target
                    temp_df.rename(columns=rename_map, inplace=True)
                    has_approved_cpd = "Approved CPD" in temp_df.columns

                    for col in ["Site ID", "Region", "Cluster", "Bobtail number"]:
                        if col not in temp_df.columns:
                            temp_df[col] = ""
                    for col in SUPPLY_NUM_COLS:
                        if col not in temp_df.columns:
                            temp_df[col] = 0.0
                    if "Zones" not in temp_df.columns:
                        temp_df["Zones"] = "A1"
                    if "Type of supply" not in temp_df.columns:
                        temp_df["Type of supply"] = "1st supply"

                    temp_df["Site ID"] = temp_df["Site ID"].astype(str).str.strip()
                    if "Supply Date" not in temp_df.columns:
                        temp_df["Supply Date"] = pd.NaT
                    temp_df["__date__"] = to_date_column(temp_df["Supply Date"])

                    temp_df["__cycle__"], _ = supply_cycle_parts(
                        temp_df["__date__"], temp_df["Type of supply"]
                    )
                    temp_df["__key__"] = [
                        supply_upsert_key(site, day, type_value, cycle)
                        for site, day, type_value, cycle in zip(
                            temp_df["Site ID"], temp_df["__date__"],
                            temp_df["Type of supply"], temp_df["__cycle__"],
                        )
                    ]
                    temp_df["__delivery__"] = supply_delivery_keys(temp_df)

                    # Rows repeating the same site and date, or the same
                    # delivery (site + cycle + supply number) on two different
                    # dates, are one delivery entered twice (possibly an old row
                    # and a corrected row further down the sheet). CPD math can
                    # only use one record per delivery, so keep the last row in
                    # the file and report how many were collapsed.
                    for col in SUPPLY_NUM_COLS:
                        temp_df[col] = temp_df[col].apply(clean_numeric)
                    merged_rows = 0
                    valid_rows = temp_df["__date__"].notna() & ~temp_df["Site ID"].apply(is_blank_site)
                    valid_df = temp_df[valid_rows]
                    if (
                        valid_df.duplicated("__delivery__").any()
                        or valid_df.duplicated(["Site ID", "__date__"]).any()
                    ):
                        collapsed = (
                            valid_df.drop_duplicates("__delivery__", keep="last")
                            .drop_duplicates(["Site ID", "__date__"], keep="last")
                        )
                        merged_rows = len(valid_df) - len(collapsed)
                        temp_df = (
                            pd.concat([temp_df[~valid_rows], collapsed])
                            .sort_index()
                            .reset_index(drop=True)
                        )

                    existing = {}
                    existing_by_day = {}
                    existing_by_delivery = {}
                    existing_records = {}
                    if not df_raw.empty and {"Site ID", "Supply Date", "doc_id"} <= set(df_raw.columns):
                        for doc, stored_row in zip(df_raw["doc_id"], df_raw.to_dict("records")):
                            if pd.notnull(doc):
                                existing_records[str(doc)] = stored_row
                        raw_types = (
                            df_raw["Type of supply"] if "Type of supply" in df_raw.columns
                            else pd.Series("", index=df_raw.index)
                        )
                        raw_cycles, _ = supply_cycle_parts(df_raw["Supply Date"], raw_types)
                        raw_deliveries = supply_delivery_keys(df_raw)
                        for site, day, type_value, cycle, delivery, doc in zip(
                            df_raw["Site ID"].astype(str), df_raw["Supply Date"],
                            raw_types, raw_cycles, raw_deliveries, df_raw["doc_id"],
                        ):
                            if pd.notnull(day) and pd.notnull(doc):
                                existing[supply_upsert_key(site, day, type_value, cycle)] = doc
                                existing_by_day.setdefault(
                                    (str(site), pd.Timestamp(day).date()), []
                                ).append(doc)
                                existing_by_delivery.setdefault(delivery, []).append(doc)

                    count = 0
                    skipped = 0
                    new_rows = 0
                    unchanged_rows = 0
                    used_docs = set()
                    stale_docs = set()
                    pending_updates = {}
                    pending_inserts = []
                    total_rows = len(temp_df)
                    progress_bar = st.sidebar.progress(0.0)
                    batch = db.batch()
                    pending = 0
                    upload_ts = datetime.now(timezone.utc).replace(tzinfo=None)

                    for _, row in temp_df.iterrows():
                        supply_day = row["__date__"]
                        if pd.isnull(supply_day) or is_blank_site(row["Site ID"]):
                            skipped += 1
                        else:
                            record = {
                                "Site ID": str(row["Site ID"]),
                                "Region": str(row["Region"]),
                                "Cluster": str(row["Cluster"]),
                                "Zones": str(row.get("Zones", "A1")).strip().upper(),
                                "Qty before supply Tank 1": clean_numeric(row["Qty before supply Tank 1"]),
                                "QTY supplied Tank 1": clean_numeric(row["QTY supplied Tank 1"]),
                                "Qty before supply Tank 2": clean_numeric(row["Qty before supply Tank 2"]),
                                "QTY supplied Tank 2": clean_numeric(row["QTY supplied Tank 2"]),
                                "Supply Date": supply_day.strftime("%Y-%m-%d"),
                                "Bobtail number": str(row["Bobtail number"]),
                                "Type of supply": str(row.get("Type of supply", "1st supply")).strip(),
                            }
                            uploaded_cpd = clean_numeric(row["Approved CPD"]) if has_approved_cpd else 0.0
                            if has_approved_cpd and uploaded_cpd > 0:
                                record["Approved CPD"] = uploaded_cpd
                            doc_id = existing.get(row["__key__"])
                            same_day_key = (str(row["Site ID"]), supply_day.date())
                            delivery_key = row["__delivery__"]
                            delivery_docs = [
                                str(d) for d in existing_by_delivery.get(delivery_key, [])
                                if pd.notnull(d)
                            ]
                            if not doc_id:
                                # A corrected date or cycle label changes the exact
                                # key. Fall back to the same delivery (site + cycle
                                # + supply number) first, then to the same site and
                                # date, so the record is updated instead of kept
                                # twice under two dates.
                                delivery_match = [
                                    d for d in delivery_docs if str(d) not in used_docs
                                ]
                                if delivery_match:
                                    doc_id = pick_latest_record(delivery_match, existing_records)
                                else:
                                    same_day = [
                                        d for d in existing_by_day.get(same_day_key, [])
                                        if str(d) not in used_docs
                                    ]
                                    if same_day:
                                        doc_id = pick_latest_record(same_day, existing_records)
                            if doc_id:
                                target_id = str(doc_id)
                                candidate_ids = set(delivery_docs)
                                candidate_ids.update(
                                    str(d) for d in existing_by_day.get(same_day_key, [])
                                    if pd.notnull(d)
                                )
                                row_stale = [
                                    d for d in candidate_ids
                                    if d != target_id and d not in used_docs
                                ]
                                for stale_id in row_stale:
                                    stale_docs.add(stale_id)
                                    used_docs.add(stale_id)
                                used_docs.add(target_id)
                                if (
                                    not row_stale
                                    and upload_record_unchanged(existing_records.get(target_id), record)
                                ):
                                    unchanged_rows += 1
                                else:
                                    payload = dict(record)
                                    payload["Record Updated At"] = upload_ts
                                    if has_approved_cpd and uploaded_cpd > 0:
                                        previous_cpd = previous_uploaded_cpd(df_raw, doc_id)
                                        if abs(previous_cpd - uploaded_cpd) >= 1e-9:
                                            payload.update(cpd_change_payload(
                                                previous_cpd, uploaded_cpd, "Upload Excel File"
                                            ))
                                    batch.update(
                                        db.collection("supplies").document(target_id), payload
                                    )
                                    pending_updates[target_id] = dict(payload)
                                existing[row["__key__"]] = doc_id
                                existing_by_delivery.setdefault(delivery_key, []).append(doc_id)
                            else:
                                candidate_ids = set(delivery_docs)
                                candidate_ids.update(
                                    str(d) for d in existing_by_day.get(same_day_key, [])
                                    if pd.notnull(d)
                                )
                                row_stale = [
                                    d for d in candidate_ids if d not in used_docs
                                ]
                                for stale_id in row_stale:
                                    stale_docs.add(stale_id)
                                    used_docs.add(stale_id)
                                ref = db.collection("supplies").document()
                                record["Record Updated At"] = upload_ts
                                if has_approved_cpd and uploaded_cpd > 0:
                                    record.update(cpd_change_payload(0.0, uploaded_cpd, "Upload Excel File"))
                                batch.set(ref, record)
                                used_docs.add(str(ref.id))
                                pending_inserts.append((str(ref.id), dict(record)))
                                existing[row["__key__"]] = ref.id
                                existing_by_day.setdefault(same_day_key, []).append(ref.id)
                                existing_by_delivery.setdefault(delivery_key, []).append(ref.id)
                                new_rows += 1
                            count += 1
                            pending += 1
                            if pending >= 400:
                                batch.commit()
                                batch = db.batch()
                                pending = 0
                        progress_bar.progress(min((count + skipped) / max(total_rows, 1), 1.0))

                    if pending:
                        batch.commit()
                    if stale_docs:
                        stale_list = sorted(stale_docs)
                        for start in range(0, len(stale_list), 400):
                            delete_batch = db.batch()
                            for stale_id in stale_list[start:start + 400]:
                                delete_batch.delete(
                                    db.collection("supplies").document(stale_id)
                                )
                            delete_batch.commit()
                    apply_collection_changes(
                        "supplies",
                        updates=pending_updates,
                        inserts=pending_inserts,
                        deletes=stale_docs,
                    )
                    st.sidebar.success(
                        f"✅ Processed {count} rows: {new_rows} new, "
                        f"{count - new_rows - unchanged_rows} updated, "
                        f"{unchanged_rows} already up to date."
                    )
                    if stale_docs:
                        st.sidebar.info(
                            f"♻️ {len(stale_docs)} old duplicate record(s) for the uploaded sites/dates/"
                            "deliveries were removed so the uploaded record is the only one used in calculations."
                        )
                    if merged_rows:
                        st.sidebar.info(
                            f"ℹ️ {merged_rows} duplicate row(s) repeated the same delivery "
                            "(site, cycle and supply number) or the same site and date. "
                            "Only the last row for each was saved, replacing the earlier row in the file."
                        )
                    if skipped:
                        st.sidebar.warning(f"⚠️ Skipped {skipped} rows with no Site ID or an unparseable Supply Date.")
                    del st.session_state["file_to_upload"]
                    st.rerun()
                except Exception as e:
                    st.sidebar.error(f"❌ Upload failed: {e}")

# ---------- 4.5 WAYBILL MANAGEMENT (Admin only) ----------
if st.session_state.role == "Admin":
    st.sidebar.markdown("---")
    st.sidebar.header("🚛 Waybill Management")
    waybill_action = st.sidebar.radio(
        "Select Waybill Action", [ADD_WAYBILL_OPTION, VIEW_WAYBILL_OPTION],
        format_func=lambda v: WAYBILL_LABELS.get(v, v),
    )

    if waybill_action == ADD_WAYBILL_OPTION:
        st.sidebar.subheader("Log Truck Waybill")
        if not db:
            st.sidebar.error("Database not connected.")
        else:
            with st.sidebar.form("waybill_form"):
                waybill_no = st.text_input("Waybill Number / ID")
                truck_no = st.text_input("Truck / Bobtail Number")
                driver_name = st.text_input("Driver Name (Optional)")

                col_d1, col_d2 = st.columns(2)
                with col_d1:
                    trip_start_date = st.date_input("Trip Start Date", value=date.today())
                with col_d2:
                    trip_end_date = st.date_input("Trip End Date", value=date.today())

                st.markdown("**Quantity Tracking:**")
                initial_qty_l = st.number_input("Initial QTY (Litres)", min_value=0.0, format="%.2f")
                loaded_qty_l = st.number_input("QTY After Loading (Litres)", min_value=0.0, format="%.2f")
                loaded_qty_kg = st.number_input("QTY After Loading (Kg)", min_value=0.0, format="%.2f")
                supplied_qty_l = st.number_input("Total QTY Supplied (Litres)", min_value=0.0, format="%.2f")
                remaining_qty_l = st.number_input("Remaining QTY in Truck (Litres)", min_value=0.0, format="%.2f")

                st.markdown("**Site Mapping:**")
                mapped_sites = st.number_input("Mapped Sites (Planned)", min_value=0, step=1)
                supplied_sites = st.number_input("Supplied Sites (Actual)", min_value=0, step=1)

                if st.form_submit_button("💾 Save Waybill", type="primary"):
                    if not waybill_no or not truck_no:
                        st.sidebar.error("Waybill Number and Truck Number are required.")
                    else:
                        waybill_record = {
                            "Waybill Number": str(waybill_no).strip(),
                            "Truck Number": str(truck_no).strip(),
                            "Driver Name": str(driver_name).strip(),
                            "Trip Start Date": trip_start_date.strftime("%Y-%m-%d"),
                            "Trip End Date": trip_end_date.strftime("%Y-%m-%d"),
                            "Initial QTY (L)": float(initial_qty_l),
                            "Loaded QTY (L)": float(loaded_qty_l),
                            "Loaded QTY (Kg)": float(loaded_qty_kg),
                            "Supplied QTY (L)": float(supplied_qty_l),
                            "Remaining QTY (L)": float(remaining_qty_l),
                            "Mapped Sites": int(mapped_sites),
                            "Supplied Sites": int(supplied_sites),
                            "Added By": st.session_state.role,
                        }
                        waybill_ref = db.collection("waybills").document()
                        waybill_ref.set(waybill_record)
                        apply_collection_changes(
                            "waybills", inserts=[(str(waybill_ref.id), waybill_record)]
                        )
                        st.sidebar.success("✅ Waybill saved successfully!")
                        st.rerun()

    elif waybill_action == VIEW_WAYBILL_OPTION:
        st.sidebar.subheader("Recent Waybills")
        if not df_waybills.empty:
            wb_display_cols = ["Trip Start Date", "Waybill Number", "Truck Number", "Loaded QTY (L)", "Supplied Sites"]
            final_wb_cols = [c for c in wb_display_cols if c in df_waybills.columns]
            st.sidebar.dataframe(df_waybills[final_wb_cols].head(10), hide_index=True, use_container_width=True)
        else:
            st.sidebar.info("No waybills logged yet.")

# ---------- 5. ADMIN CONTROLS ----------
if st.session_state.role == "Admin":
    st.sidebar.markdown("---")
    st.sidebar.subheader("🔑 Admin Controls")

    with st.sidebar.expander("🔐 Change Admin Password"):
        with st.form("change_admin_password_form", clear_on_submit=True):
            current_pw = st.text_input("Current password", type="password")
            new_pw = st.text_input("New password", type="password")
            confirm_pw = st.text_input("Confirm new password", type="password")
            change_pw = st.form_submit_button("Update Password", type="primary")
        if change_pw:
            if not verify_admin_password(current_pw):
                st.error("Current password is incorrect.")
            elif len(new_pw) < 8:
                st.error("The new password must be at least 8 characters.")
            elif new_pw != confirm_pw:
                st.error("The new passwords do not match.")
            else:
                try:
                    save_admin_password(new_pw)
                    st.success("✅ Admin password updated.")
                except Exception as e:
                    st.error(f"Could not update the password: {e}")
        st.caption(
            "Stored as a salted hash in Firestore → app_settings/admin_auth. If you ever lose it, "
            "delete that document and log in with the admin_password from Streamlit secrets."
        )

    if st.sidebar.button("🗑️ Clear Database"):
        st.session_state.confirm_clear = True
    if st.session_state.get("confirm_clear") and st.sidebar.checkbox(
        "Are you sure? This deletes everything permanently.", key="confirm_clear_box"
    ):
        if not db:
            st.sidebar.error("Database not connected.")
        else:
            total = 0
            for name in ("supplies", "waybills"):
                batch = db.batch()
                pending = 0
                for doc in db.collection(name).stream():
                    batch.delete(doc.reference)
                    total += 1
                    pending += 1
                    if pending >= 400:
                        batch.commit()
                        batch = db.batch()
                        pending = 0
                batch.commit()
                store = _snapshot_store()
                store[name] = {"df": pd.DataFrame(), "loaded_at": time.time()}
                try:
                    _write_collection_snapshot(name, pd.DataFrame())
                except Exception:
                    pass
            st.success(f"All databases cleared! ({total} documents deleted)")
            st.session_state.confirm_clear = False
            st.rerun()

# ---------- 6. CONSUMPTION MODEL ----------
def build_consumption_model(base_df, today, recent_days, due_soon_days):
    # Sort on real dates so each supply's baseline is always the earlier
    # delivery, even if the caller passes text dates in upload order.
    d = base_df.copy()
    d["Supply Date"] = to_date_column(d["Supply Date"])
    # Pair each supply with the one before it in the supply sequence (cycle,
    # supply number, then date), so CPD always measures the earlier delivery
    # against the later one whichever way the file was ordered.
    d = supply_sequence_sort(d).drop(
        columns=["__cycle_label__", "__cycle_key__", "__ordinal__"]
    )

    supplied = num_col(d, "QTY supplied Tank 1") + num_col(d, "QTY supplied Tank 2")
    before = num_col(d, "Qty before supply Tank 1") + num_col(d, "Qty before supply Tank 2")
    d["Total QTY Supplied"] = supplied
    d["Total QTY Before Supply"] = before
    d["Total_QTY_After_Supply"] = before + supplied

    grp = d.groupby("Site ID", sort=False)
    d["Prev_Total_Before"] = grp["Total QTY Before Supply"].shift(1)
    d["Prev_Total_Supplied"] = grp["Total QTY Supplied"].shift(1)
    d["Prev_Supply_Date"] = grp["Supply Date"].shift(1)
    d["Days_Diff"] = (d["Supply Date"] - d["Prev_Supply_Date"]).dt.days

    d["Total_Consumed"] = d["Prev_Total_Before"] + d["Prev_Total_Supplied"] - d["Total QTY Before Supply"]
    d["Reading Check"] = np.where(d["Total_Consumed"] < 0, "⚠️ Negative consumption", "")

    valid = d["Days_Diff"].gt(0) & d["Total_Consumed"].notna()
    d["Estimated CPD"] = np.nan
    d.loc[valid, "Estimated CPD"] = (
        d.loc[valid, "Total_Consumed"].clip(lower=0) / d.loc[valid, "Days_Diff"]
    )

    approved = num_col(d, "Approved CPD")
    d["Approved CPD"] = approved
    # A new cycle file often carries quantities only. Keep the site's last known
    # approved target so variance is still measured instead of turning N/A.
    d["Approved CPD (Effective)"] = approved.where(approved > 0).groupby(d["Site ID"]).ffill()
    d["Days_Fuel_Last"] = np.nan
    can_run = d["Estimated CPD"].gt(0)
    d.loc[can_run, "Days_Fuel_Last"] = (
        d.loc[can_run, "Total_QTY_After_Supply"] / d.loc[can_run, "Estimated CPD"]
    )

    next_dates = []
    for supply_date, days_last in zip(d["Supply Date"], d["Days_Fuel_Last"]):
        if pd.notnull(days_last) and days_last > 0 and pd.notnull(supply_date):
            next_dates.append((supply_date + timedelta(days=float(days_last))).date())
        else:
            next_dates.append(None)
    d["Estimated Next Supply Date"] = next_dates

    d["Supply Alert"] = [_supply_alert(nd, today) for nd in d["Estimated Next Supply Date"]]

    d["CPD Variance"] = d["Approved CPD (Effective)"] - d["Estimated CPD"]
    status_key = d.apply(_variance_key, axis=1)
    d["_status_key"] = status_key
    d["Variance Status"] = status_key.map(VARIANCE_LABELS)

    # Spell out why a supply produced no CPD, so an N/A row is explainable.
    d["CPD Reason"] = ""
    no_prev = d["Prev_Supply_Date"].isna()
    same_day = (~no_prev) & d["Days_Diff"].eq(0)
    backwards = (~no_prev) & d["Days_Diff"].lt(0)
    consumption = d["Total_Consumed"].fillna(0)
    zero_use = (~no_prev) & (d["Days_Diff"] > 0) & (consumption <= 0)
    no_target = ((~no_prev) & (d["Days_Diff"] > 0) & (consumption > 0)
                 & d["Approved CPD (Effective)"].isna())
    d.loc[no_prev, "CPD Reason"] = "No earlier supply recorded for this site"
    d.loc[same_day, "CPD Reason"] = "Previous supply is on the same date"
    d.loc[backwards, "CPD Reason"] = (
        "Previous supply in the sequence is dated after this supply "
        "(check Supply Date or Type of supply)"
    )
    d.loc[zero_use, "CPD Reason"] = "Consumption is zero or negative (check before-supply readings)"
    d.loc[no_target, "CPD Reason"] = "No approved CPD on record"

    sites = []
    for site, g in d.groupby("Site ID", sort=False):
        g = g.sort_values("Supply Date")
        last = g.iloc[-1]
        # A CPD is valid whenever the site has an earlier supply, even if that
        # supply belongs to a previous cycle; only a zero/negative gap is unusable.
        cpd_series = g["Estimated CPD"].dropna()
        usable_cpd = cpd_series[cpd_series > 0]
        targets = g["Approved CPD (Effective)"].dropna()
        targets = targets[targets > 0]
        site_approved = float(targets.iloc[-1]) if not targets.empty else 0.0
        last_cpd = last["Estimated CPD"]

        if not usable_cpd.empty and pd.notnull(last_cpd) and last_cpd > 0:
            cpd = float(last_cpd)
            cpd_basis = "Last supply gap"
        elif not usable_cpd.empty:
            cpd = float(usable_cpd.iloc[-1])
            cpd_basis = (
                f"Carried forward from last calculated supply "
                f"({pd.Timestamp(g.loc[usable_cpd.index[-1], 'Supply Date']):%d %b %Y})"
            )
        elif site_approved > 0:
            cpd = site_approved
            cpd_basis = "Approved CPD (no history)"
        else:
            cpd = np.nan
            cpd_basis = str(last["CPD Reason"] or "No usable supply history")

        avg_cpd = float(usable_cpd.mean()) if not usable_cpd.empty else np.nan
        gaps = g["Days_Diff"].dropna()
        avg_gap = float(gaps.mean()) if not gaps.empty else np.nan

        last_date = last["Supply Date"]
        days_since = (pd.Timestamp(today) - last_date).days if pd.notnull(last_date) else np.nan
        level_now = last["Total_QTY_After_Supply"]
        projected_level = max(level_now - cpd * days_since, 0.0) if pd.notnull(cpd) and pd.notnull(days_since) else np.nan
        days_left = projected_level / cpd if pd.notnull(cpd) and cpd > 0 and pd.notnull(projected_level) else np.nan

        next_supply = last["Estimated Next Supply Date"]
        days_to_next = (next_supply - today).days if next_supply else np.nan
        category = _classify(days_since, days_to_next, cpd, recent_days, due_soon_days)

        # Only a measured CPD can produce a variance; the approved fallback is
        # not evidence of actual consumption.
        target_status = _variance_from(cpd, site_approved) if not usable_cpd.empty else "na"

        sites.append({
            "Site ID": site,
            "Region": last.get("Region", ""),
            "Cluster": last.get("Cluster", ""),
            "Zones": last.get("Zones", ""),
            "Type of supply": last.get("Type of supply", ""),
            "Supply Cycle": last.get("Supply Cycle", ""),
            "Last Supply Date": last_date,
            "Days Since Last Supply": days_since,
            "Approved CPD": site_approved,
            "CPD": cpd,
            "Avg CPD (history)": avg_cpd,
            "CPD Basis": cpd_basis,
            "Avg Days Between Supplies": avg_gap,
            "Qty After Last Supply": level_now,
            "Projected Qty Today": projected_level,
            "Projected Days Left": days_left,
            "Estimated Next Supply Date": next_supply,
            "Days Until Next": days_to_next,
            "Supply Cohort Key": category,
            "Supply Cohort": COHORT_LABELS[category],
            "Supply Alert": last["Supply Alert"],
            "Variance Status": VARIANCE_LABELS[target_status],
            "Total QTY Supplied": last["Total QTY Supplied"],
            "Bobtail number": last.get("Bobtail number", ""),
        })

    sites_df = pd.DataFrame(sites)
    if not sites_df.empty:
        sites_df["Cohort"] = np.where(
            sites_df["Days Since Last Supply"] <= recent_days, "Supplied recently", "Supplied in the past"
        )
    return d, sites_df


def _variance_from(cpd, approved):
    """Variance needs both a usable CPD and a target; the CPD may have been
    calculated on an earlier supply, or the target may come from an earlier cycle.
    A difference above 10 litres per day is flagged as a variance."""
    if pd.isnull(cpd) or cpd <= 0 or pd.isnull(approved) or approved <= 0:
        return "na"
    difference = abs(approved - cpd)
    return "target" if difference <= 5 else ("slight" if difference <= 10 else "high")


def _variance_key(row):
    return _variance_from(row["Estimated CPD"], row["Approved CPD (Effective)"])


def _supply_alert(next_date, today):
    if next_date is None or pd.isnull(next_date):
        return ""
    days_diff = (next_date - today).days
    if days_diff < 0:
        return "🚨 OVERDUE"
    if days_diff == 0:
        return "🚨 CRITICAL: Supply Today"
    if days_diff <= 2:
        return f"🟡 WARNING: Supply in {days_diff} days"
    return ""


def _classify(days_since, days_to_next, cpd, recent_days, due_soon_days):
    if pd.isna(cpd) or cpd <= 0:
        return "no_data"
    if pd.notna(days_to_next) and days_to_next < 0:
        return "overdue"
    if pd.notna(days_since) and days_since <= recent_days:
        return "recent"
    if pd.notna(days_to_next) and days_to_next <= due_soon_days:
        return "due_soon"
    return "steady"


def fmt_date_cols(df, columns):
    out = df.copy()
    for cname in columns:
        if cname in out.columns and pd.api.types.is_datetime64_any_dtype(out[cname]):
            out[cname] = out[cname].dt.strftime("%Y-%m-%d")
    return out


def prepare_cpd_supply_history(df):
    if df.empty:
        return pd.DataFrame()
    out = df.copy()
    if "CPD Validation Queue" not in out.columns and "CPD Review Status" in out.columns:
        out["CPD Validation Queue"] = out["CPD Review Status"].fillna("")
    out = out.rename(columns={
        "doc_id": "Supply Record ID",
        "Prev_Supply_Date": "Previous Supply Date",
        "Days_Diff": "Days Since Previous Supply",
        "Estimated CPD": "CPD Calculated (This Supply)",
        "Approved CPD (Effective)": "Approved CPD Used",
        "CPD Reason": "CPD Not Calculated Because",
    })
    columns = [
        "Supply Record ID", "Site ID", "Region", "Cluster", "Zones", "Supply Cycle",
        "Supply Date", "Previous Supply Date", "Days Since Previous Supply", "Type of supply",
        "Total QTY Supplied", "Total QTY Supplied (MT)", "Total_Consumed",
        "CPD Calculated (This Supply)", "Approved CPD", "Approved CPD Used", "CPD Variance",
        "Variance Status", "CPD Not Calculated Because", "Reading Check", "CPD Validation Queue",
    ]
    out = out[[column for column in columns if column in out.columns]]
    sort_columns = [column for column in ("Site ID", "Supply Date") if column in out.columns]
    if sort_columns:
        out = out.sort_values(sort_columns, kind="stable")
    out = fmt_date_cols(out, ["Supply Date", "Previous Supply Date"])
    numeric_columns = [
        "Total QTY Supplied", "Total QTY Supplied (MT)", "Total_Consumed",
        "CPD Calculated (This Supply)", "Approved CPD", "Approved CPD Used", "CPD Variance",
    ]
    for column in numeric_columns:
        if column in out.columns:
            out[column] = pd.to_numeric(out[column], errors="coerce").round(2)
    return out.reset_index(drop=True)


def prepare_cpd_history_report(df):
    """One row per site, with each supply cycle as its own side-by-side block.

    Every block keeps its calculated supply CPDs and validation status. The
    average and approved CPD are reported for the latest cycle, and the latest
    CPD and variance for the latest two cycles only, so the export stays
    focused on the cycles currently being evaluated. Values never cross
    blocks, so Oct, Nov and Dec are never averaged together.
    """
    identity_columns = ["Site ID", "Region", "Cluster", "Zones"]
    cycle_summary_labels = [
        "Avg CPD", "Latest CPD", "Approved CPD", "CPD Variance",
        "Variance vs Approved %", "High Variance Flag", "CPD Validation Queue",
    ]

    def block_headings(cycle_label):
        return [f"{label} ({cycle_label})" for label in cycle_summary_labels]

    if df.empty:
        return pd.DataFrame(columns=identity_columns + block_headings("Cycle"))

    out = df.copy()
    out["Supply Date"] = pd.to_datetime(out["Supply Date"], errors="coerce")
    out["Estimated CPD"] = pd.to_numeric(out["Estimated CPD"], errors="coerce")
    if "Supply Cycle" not in out.columns:
        out["Supply Cycle"], out["__cycle_sort__"] = supply_cycle_parts(
            get_col(out, "Supply Date"), get_col(out, "Type of supply")
        )
    elif "__cycle_sort__" not in out.columns:
        _, out["__cycle_sort__"] = supply_cycle_parts(
            get_col(out, "Supply Date"), get_col(out, "Type of supply")
        )
    out = out.dropna(subset=["Supply Cycle"]).reset_index(drop=True)
    if out.empty:
        return pd.DataFrame(columns=identity_columns + block_headings("Cycle"))

    type_text = get_col(out, "Type of supply", "").fillna("").astype(str)
    cycle_text = out["Supply Cycle"].fillna("").astype(str)
    type_parts = type_text.str.extract(r"^\s*([A-Za-z]+)\s*(\d+)", expand=True)
    cycle_month = cycle_text.str.extract(r"^\s*([A-Za-z]+)", expand=False)
    month = type_parts[0].fillna(cycle_month).str[:3].str.title()
    month = month.where(month.str.lower().isin(CYCLE_MONTHS), "Cycle")
    ordinal = pd.to_numeric(type_parts[1], errors="coerce")
    missing_ordinal = ordinal.isna()
    if missing_ordinal.any():
        ordinal.loc[missing_ordinal] = (
            out.loc[missing_ordinal]
            .groupby(["Site ID", "Supply Cycle"], dropna=False)
            .cumcount()
            + 1
        )
    ordinal = ordinal.fillna(1).astype(int)
    out["_cpd_ordinal"] = ordinal
    base_columns = "CPD " + month + " " + ordinal.astype(str)
    cycle_counts = out.groupby(base_columns)["Supply Cycle"].nunique()
    repeated_columns = set(cycle_counts[cycle_counts > 1].index)
    out["_cpd_column"] = [
        f"{base} {cycle}" if base in repeated_columns else base
        for base, cycle in zip(base_columns, cycle_text)
    ]
    column_order = (
        out.sort_values(["__cycle_sort__", "_cpd_ordinal", "Supply Date"], kind="stable")[
            "_cpd_column"
        ]
        .drop_duplicates()
        .tolist()
    )

    group_keys = ["Site ID", "Supply Cycle"]
    ordered = out.sort_values(group_keys + ["Supply Date"], kind="stable")
    records = ordered.drop_duplicates(group_keys + ["_cpd_column"], keep="last")
    wide = records.pivot_table(
        index="Site ID", columns="_cpd_column", values="Estimated CPD", aggfunc="first"
    ).reindex(columns=column_order).dropna(axis=1, how="all")
    column_order = [column for column in column_order if column in wide.columns]

    positive = out[out["Estimated CPD"] > 0]
    latest_cpd = (
        positive.sort_values(group_keys + ["Supply Date"], kind="stable")
        .groupby(group_keys, sort=False)
        .tail(1)
        .set_index(group_keys)["Estimated CPD"]
    )
    out["_approved_cpd"] = pd.to_numeric(
        get_col(out, "Approved CPD (Effective)"), errors="coerce"
    )
    if "Approved CPD" in out.columns:
        out["_approved_cpd"] = out["_approved_cpd"].fillna(
            pd.to_numeric(out["Approved CPD"], errors="coerce")
        )
    approved_cpd = (
        out[out["_approved_cpd"] > 0]
        .sort_values(group_keys + ["Supply Date"], kind="stable")
        .groupby(group_keys, sort=False)
        .tail(1)
        .set_index(group_keys)["_approved_cpd"]
    )

    rollup = pd.DataFrame({
        "Avg CPD": positive.groupby(group_keys)["Estimated CPD"].mean(),
        "Latest CPD": latest_cpd,
        "Approved CPD": approved_cpd,
    })
    rollup["CPD Variance"] = (rollup["Approved CPD"] - rollup["Latest CPD"]).round(10)

    latest_ref = pd.to_numeric(rollup["Latest CPD"], errors="coerce")
    approved_ref = pd.to_numeric(rollup["Approved CPD"], errors="coerce")
    can_compare = approved_ref.gt(0) & latest_ref.gt(0)
    rollup["Variance vs Approved %"] = np.nan
    rollup.loc[can_compare, "Variance vs Approved %"] = (
        (latest_ref[can_compare] - approved_ref[can_compare]).abs()
        / approved_ref[can_compare]
        * 100
    ).round(1)
    # Approved is compared with the latest CPD of the same cycle; a difference
    # above 10 litres per day is flagged as a variance.
    rollup["High Variance Flag"] = np.where(
        can_compare & ((latest_ref - approved_ref).abs() > 10),
        "🔴 High Variance",
        np.where(can_compare, "🟢 OK", ""),
    )

    status_values = (
        out["CPD Review Status"]
        if "CPD Review Status" in out.columns
        else pd.Series("", index=out.index, dtype=object)
    )
    status_values = status_values.fillna("").astype(str).str.strip()

    def group_status(values):
        if (values == CPD_QUEUE_PENDING).any():
            return CPD_QUEUE_PENDING
        if (values == CPD_QUEUE_CHECKED).any():
            return CPD_QUEUE_CHECKED
        return ""

    rollup["CPD Validation Queue"] = (
        out.assign(_status=status_values)
        .groupby(group_keys)["_status"]
        .apply(group_status)
    )

    identity = (
        out.sort_values(["Site ID", "Supply Date"], kind="stable")
        .groupby("Site ID", sort=False)
        .last()
        .reindex(columns=[c for c in ("Region", "Cluster", "Zones") if c in out.columns])
    )
    identity.index.name = "Site ID"

    column_cycle = out.drop_duplicates("_cpd_column").set_index("_cpd_column")["Supply Cycle"]
    columns_by_cycle = {}
    for column in column_order:
        columns_by_cycle.setdefault(column_cycle[column], []).append(column)
    cycle_order = (
        out[["Supply Cycle", "__cycle_sort__"]]
        .drop_duplicates("Supply Cycle")
        .sort_values("__cycle_sort__", kind="stable")["Supply Cycle"]
        .tolist()
    )

    latest_cycle = cycle_order[-1] if cycle_order else None
    second_latest_cycle = cycle_order[-2] if len(cycle_order) > 1 else None
    blocks = []
    for cycle in cycle_order:
        pieces = []
        supply_columns = columns_by_cycle.get(cycle, [])
        if supply_columns:
            pieces.append(wide[supply_columns])
        cycle_rollup = rollup.xs(cycle, level="Supply Cycle", drop_level=True)
        if cycle != latest_cycle:
            # Average and approved CPD belong to the latest cycle; latest CPD
            # and variance follow the latest two cycles, so the file stays
            # focused on the cycles currently being evaluated.
            drop_columns = ["Avg CPD", "Approved CPD"]
            if cycle != second_latest_cycle:
                drop_columns += ["Latest CPD", "CPD Variance", "Variance vs Approved %"]
            cycle_rollup = cycle_rollup.drop(columns=drop_columns)
        cycle_rollup = cycle_rollup.rename(
            columns={label: f"{label} ({cycle})" for label in cycle_rollup.columns}
        )
        pieces.append(cycle_rollup)
        blocks.append(pd.concat(pieces, axis=1))

    report = identity.join(pd.concat(blocks, axis=1)).sort_index()
    queue_columns = [c for c in report.columns if str(c).startswith("CPD Validation Queue (")]
    if queue_columns:
        report[queue_columns] = report[queue_columns].fillna("")
    block_columns = [c for block in blocks for c in block.columns]
    data_columns = [c for c in identity_columns if c != "Site ID"] + block_columns
    return report.reindex(columns=data_columns).reset_index()


def prepare_fuel_projection_report(sites_df, projection_date):
    columns = [
        "Site ID", "Region", "Cluster", "Zones", "Type of supply", "Supply Cycle",
        "Last Supply Date", "Days Since Last Supply", "Approved CPD", "CPD",
        "Avg CPD (history)", "Avg Days Between Supplies", "Qty After Last Supply",
        "Projected Qty Today", "Projected Days Left", "Estimated Next Supply Date",
        "Days Until Next",
    ]
    if sites_df.empty:
        return pd.DataFrame(columns=columns)

    out = sites_df.copy()
    projection_day = pd.Timestamp(projection_date).normalize()
    out["Last Supply Date"] = pd.to_datetime(get_col(out, "Last Supply Date"), errors="coerce")
    out["Days Since Last Supply"] = (
        projection_day - out["Last Supply Date"]
    ).dt.days.clip(lower=0)
    for column in (
        "Approved CPD", "CPD", "Avg CPD (history)", "Avg Days Between Supplies",
        "Qty After Last Supply",
    ):
        out[column] = pd.to_numeric(get_col(out, column), errors="coerce")

    valid = (
        out["CPD"].gt(0)
        & out["Qty After Last Supply"].notna()
        & out["Days Since Last Supply"].notna()
    )
    out["Projected Qty Today"] = np.nan
    out.loc[valid, "Projected Qty Today"] = (
        out.loc[valid, "Qty After Last Supply"]
        - out.loc[valid, "CPD"] * out.loc[valid, "Days Since Last Supply"]
    ).clip(lower=0).round(10)
    out["Projected Days Left"] = np.nan
    out.loc[valid, "Projected Days Left"] = (
        out.loc[valid, "Projected Qty Today"] / out.loc[valid, "CPD"]
    ).round(2)
    out["Estimated Next Supply Date"] = pd.to_datetime(
        get_col(out, "Estimated Next Supply Date"), errors="coerce"
    )
    out["Days Until Next"] = (
        out["Estimated Next Supply Date"] - projection_day
    ).dt.days
    out = fmt_date_cols(out, ["Last Supply Date", "Estimated Next Supply Date"])
    return (
        out.reindex(columns=columns)
        .sort_values("Site ID", kind="stable")
        .reset_index(drop=True)
    )


def prepare_fuel_projection(sites_df, projection_date):
    columns = [
        "Site ID", "Region", "Cluster", "Zones", "Supply Cycle", "Last Supply Date",
        "Projection Date", "Days Since Last Supply", "Approved CPD", "CPD Used", "CPD Basis",
        "Last Recorded Fuel Level (L)", "Projected Fuel Level (L)", "Days Left to Supply",
        "Estimated Next Supply Date", "Days Until Next", "Supply Alert", "Variance Status",
    ]
    if sites_df.empty:
        return pd.DataFrame(columns=columns)

    out = sites_df.copy().rename(columns={
        "CPD": "CPD Used",
        "Qty After Last Supply": "Last Recorded Fuel Level (L)",
    })
    projection_day = pd.Timestamp(projection_date).normalize()
    out["Projection Date"] = projection_day
    out["Last Supply Date"] = pd.to_datetime(out["Last Supply Date"], errors="coerce")
    out["Days Since Last Supply"] = (
        projection_day - out["Last Supply Date"]
    ).dt.days.clip(lower=0)
    out["CPD Used"] = pd.to_numeric(out["CPD Used"], errors="coerce")
    out["Last Recorded Fuel Level (L)"] = pd.to_numeric(
        out["Last Recorded Fuel Level (L)"], errors="coerce"
    )
    valid = (
        out["CPD Used"].gt(0)
        & out["Last Recorded Fuel Level (L)"].notna()
        & out["Days Since Last Supply"].notna()
    )
    out["Projected Fuel Level (L)"] = np.nan
    out.loc[valid, "Projected Fuel Level (L)"] = (
        out.loc[valid, "Last Recorded Fuel Level (L)"]
        - out.loc[valid, "CPD Used"] * out.loc[valid, "Days Since Last Supply"]
    ).clip(lower=0)
    out["Days Left to Supply"] = np.nan
    out.loc[valid, "Days Left to Supply"] = (
        out.loc[valid, "Projected Fuel Level (L)"] / out.loc[valid, "CPD Used"]
    )
    out["Estimated Next Supply Date"] = pd.to_datetime(
        out["Estimated Next Supply Date"], errors="coerce"
    )
    out["Days Until Next"] = (
        out["Estimated Next Supply Date"] - projection_day
    ).dt.days
    out = fmt_date_cols(out, ["Last Supply Date", "Projection Date", "Estimated Next Supply Date"])
    for column in ("Approved CPD", "CPD Used", "Last Recorded Fuel Level (L)", "Projected Fuel Level (L)"):
        if column in out.columns:
            out[column] = pd.to_numeric(out[column], errors="coerce").round(2)
    if "Days Left to Supply" in out.columns:
        out["Days Left to Supply"] = out["Days Left to Supply"].round(1)
    sort_columns = [column for column in ("Days Left to Supply", "Site ID") if column in out.columns]
    if sort_columns:
        out = out.sort_values(sort_columns, kind="stable", na_position="last")
    return out[[column for column in columns if column in out.columns]].reset_index(drop=True)


def add_supply_total_columns(df):
    out = df.copy()
    if "Total QTY Supplied" not in out.columns:
        out["Total QTY Supplied"] = (
            num_col(out, "QTY supplied Tank 1") + num_col(out, "QTY supplied Tank 2")
        )
    out["Total QTY Supplied (MT)"] = (
        pd.to_numeric(out["Total QTY Supplied"], errors="coerce").fillna(0.0) / LITRES_PER_MT
    )
    return out


def build_cycle_supply_summary(df):
    if df.empty:
        return pd.DataFrame()
    out = add_supply_total_columns(df)
    if "Supply Cycle" not in out.columns:
        out["Supply Cycle"], out["__cycle_sort__"] = supply_cycle_parts(
            get_col(out, "Supply Date"), get_col(out, "Type of supply")
        )
    elif "__cycle_sort__" not in out.columns:
        _, out["__cycle_sort__"] = supply_cycle_parts(
            get_col(out, "Supply Date"), get_col(out, "Type of supply")
        )
    out = out.dropna(subset=["Supply Cycle"])
    if out.empty:
        return pd.DataFrame()
    summary = (
        out.groupby(["Supply Cycle", "__cycle_sort__"], dropna=False)
        .agg(
            Sites=("Site ID", "nunique"),
            **{
                "Supply Records": ("Supply Date", "count"),
                "First Supply": ("Supply Date", "min"),
                "Last Supply": ("Supply Date", "max"),
                "Total Supplied (L)": ("Total QTY Supplied", "sum"),
                "Total Supplied (MT)": ("Total QTY Supplied (MT)", "sum"),
            },
        )
        .reset_index()
        .sort_values("__cycle_sort__", ascending=False)
        .drop(columns="__cycle_sort__")
    )
    summary["Total Supplied (L)"] = summary["Total Supplied (L)"].round(2)
    summary["Total Supplied (MT)"] = summary["Total Supplied (MT)"].round(2)
    return fmt_date_cols(summary, ["First Supply", "Last Supply"]).reset_index(drop=True)


def build_site_supply_totals(df):
    if df.empty:
        return pd.DataFrame()
    out = add_supply_total_columns(df)
    aggregations = {
        "Supply Cycles": ("Supply Cycle", "nunique"),
        "Supply Records": ("Supply Date", "count"),
        "First Supply": ("Supply Date", "min"),
        "Last Supply": ("Supply Date", "max"),
        "Total Supplied (L)": ("Total QTY Supplied", "sum"),
        "Total Supplied (MT)": ("Total QTY Supplied (MT)", "sum"),
    }
    for column in ("Region", "Cluster", "Zones", "Type of supply"):
        if column in out.columns:
            aggregations[column] = (column, "last")
    totals = (
        out.sort_values("Supply Date")
        .groupby("Site ID", dropna=False)
        .agg(**aggregations)
        .reset_index()
        .sort_values("Total Supplied (L)", ascending=False)
    )
    totals["Total Supplied (L)"] = totals["Total Supplied (L)"].round(2)
    totals["Total Supplied (MT)"] = totals["Total Supplied (MT)"].round(2)
    return fmt_date_cols(totals, ["First Supply", "Last Supply"]).reset_index(drop=True)


def prepare_all_cycle_supply_export(df, is_admin):
    source = add_supply_total_columns(df)
    drop_cols = [
        "_status_key", "__cycle_sort__", "doc_id", "CPD Variance", "Variance Status",
        "CPD Validation Queue", "CPD Review Status",
    ]
    if not is_admin:
        # Team downloads must not expose the Admin-only CPD audit fields.
        drop_cols.extend(column for column in source.columns if "cpd" in column.lower())
    out = fmt_date_cols(source, ["Supply Date", "Prev_Supply_Date"]).drop(
        columns=drop_cols, errors="ignore"
    )
    out = out.rename(columns={
        "Estimated CPD": "CPD Calculated (This Supply)",
        "Prev_Supply_Date": "Previous Supply Date",
        "Days_Diff": "Days Since Previous Supply",
        "Approved CPD (Effective)": "Approved CPD Used",
        "CPD Reason": "CPD Not Calculated Because",
    })
    if {"Site ID", "Total QTY Supplied"} <= set(out.columns):
        cycle_cols = [c for c in ["Site ID", "Supply Cycle"] if c in out.columns]
        site_total_l = out.groupby(cycle_cols, dropna=False)["Total QTY Supplied"].transform("sum")
        out["Site Total Supplied (L)"] = site_total_l.round(2)
        out["Site Total Supplied (MT)"] = (site_total_l / LITRES_PER_MT).round(2)
        columns = list(out.columns)
        anchor = "Supply Cycle" if "Supply Cycle" in columns else "Site ID"
        insert_at = columns.index(anchor) + 1
        for offset, column in enumerate(("Site Total Supplied (L)", "Site Total Supplied (MT)")):
            columns.remove(column)
            columns.insert(insert_at + offset, column)
        out = out[columns]
    return out


def prepare_early_resupply_report(df, is_admin):
    """Supplies that look like an early resupply.

    A delivery is flagged only when all three checks hold: it arrived fewer
    than 7 days after the site's previous supply, that previous supply left
    more than 2,000 L in the tanks, and the consumption signal is abnormal —
    either the last two CPDs differ by more than 40 L/day, or the tanks held
    less than 250 L before this supply.
    """
    lead_columns = [
        "Site ID", "Region", "Cluster", "Zones", "Supply Cycle", "Supply Date",
        "Previous Supply Date", "Days Since Previous Supply", "Resupply Warning",
        "Type of supply",
    ]
    if df.empty:
        return pd.DataFrame(columns=[c for c in lead_columns if c != "Resupply Warning"])

    detail = prepare_all_cycle_supply_export(df, is_admin)
    days = pd.to_numeric(get_col(df, "Days_Diff"), errors="coerce")
    previous = pd.to_datetime(get_col(df, "Prev_Supply_Date"), errors="coerce")

    # Rebuild the cycle/type sequence so the two earlier CPDs and the previous
    # after-supply level come from the same pairing the model used, whichever
    # order the caller passed the rows in.
    work = df.copy()
    work["Supply Date"] = pd.to_datetime(work["Supply Date"], errors="coerce")
    _, cycle_key = supply_cycle_parts(work["Supply Date"], get_col(work, "Type of supply"))
    ordinals = pd.to_numeric(
        get_col(work, "Type of supply").fillna("").astype(str)
        .str.extract(r"(\d+)\s*(?:st|nd|rd|th)", expand=False),
        errors="coerce",
    ).fillna(0).astype(int)
    work["__cycle_key__"] = pd.to_numeric(cycle_key, errors="coerce").fillna(0)
    work["__ordinal__"] = ordinals
    work = work.sort_values(
        ["Site ID", "__cycle_key__", "__ordinal__", "Supply Date"], kind="stable"
    )
    site = work["Site ID"].astype(str)
    after_level = (
        num_col(work, "Qty before supply Tank 1") + num_col(work, "QTY supplied Tank 1")
        + num_col(work, "Qty before supply Tank 2") + num_col(work, "QTY supplied Tank 2")
    )
    before_level = (
        num_col(work, "Qty before supply Tank 1") + num_col(work, "Qty before supply Tank 2")
    )
    cpd = pd.to_numeric(get_col(work, "Estimated CPD"), errors="coerce")
    checks = pd.DataFrame({
        "prev_after": after_level.groupby(site, sort=False).shift(1),
        "cpd_swing": (
            cpd.groupby(site, sort=False).shift(1) - cpd.groupby(site, sort=False).shift(2)
        ).abs(),
        "before": before_level,
    }).reindex(df.index)

    time_ok = previous.notna() & days.notna() & days.ge(0) & days.lt(7)
    stock_ok = checks["prev_after"].gt(2000)
    swing_ok = checks["cpd_swing"].gt(40)
    low_tank = checks["before"].lt(250)
    early = time_ok & stock_ok & (swing_ok | low_tank)

    columns = [
        c for c in lead_columns if c == "Resupply Warning" or c in detail.columns
    ] + [c for c in detail.columns if c not in lead_columns]
    flagged = detail.loc[early.reindex(detail.index, fill_value=False)].copy()
    if flagged.empty:
        return pd.DataFrame(columns=columns)

    warning = pd.Series("", index=df.index, dtype=object)
    warning[early & swing_ok & low_tank] = (
        "⚠️ Early resupply: <7 days, previous stock >2,000 L, "
        "CPD swing >40 L/day and tank below 250 L"
    )
    warning[early & swing_ok & ~low_tank] = (
        "⚠️ Early resupply: <7 days, previous stock >2,000 L and CPD swing >40 L/day"
    )
    warning[early & ~swing_ok & low_tank] = (
        "⚠️ Early resupply: <7 days, previous stock >2,000 L and tank below 250 L"
    )
    flagged["Resupply Warning"] = warning.reindex(detail.index)
    flagged = flagged[columns]
    sort_columns = [c for c in ("Site ID", "Supply Date") if c in flagged.columns]
    return flagged.sort_values(sort_columns, kind="stable").reset_index(drop=True)


def prepare_cpd_trace_report(df):
    """Audit trail for every supply's CPD calculation.

    Shows the previous supply the app used, the tank levels on both sides of
    the gap, the litres consumed and the days counted, so a figure that looks
    wrong can be checked step by step against the raw readings.
    """
    columns = [
        "Site ID", "Region", "Cluster", "Zones", "Supply Cycle", "Supply Date",
        "Type of supply", "Supply Sequence", "Previous Supply Date",
        "Previous Supply Type", "Days Since Previous Supply",
        "Prev Before T1", "Prev Supplied T1", "Prev Before T2", "Prev Supplied T2",
        "Previous Level After Supply", "Before T1", "Before T2",
        "Before Supply Level", "Consumed Since Previous", "Estimated CPD",
        "Approved CPD (Effective)", "CPD Variance", "CPD Basis", "Record Updated",
    ]
    if df.empty:
        return pd.DataFrame(columns=columns)

    out = df.copy()
    out["Supply Date"] = pd.to_datetime(out["Supply Date"], errors="coerce")
    # Same pairing as the model: previous supply in the cycle/type sequence.
    out = supply_sequence_sort(out)

    levels = pd.DataFrame({
        "Site ID": out["Site ID"].astype(str),
        "Before T1": num_col(out, "Qty before supply Tank 1"),
        "Supplied T1": num_col(out, "QTY supplied Tank 1"),
        "Before T2": num_col(out, "Qty before supply Tank 2"),
        "Supplied T2": num_col(out, "QTY supplied Tank 2"),
        "Type of supply": get_col(out, "Type of supply", "").astype(str),
        "Supply Date": out["Supply Date"],
    })
    previous = levels.groupby("Site ID", sort=False)[
        ["Before T1", "Supplied T1", "Before T2", "Supplied T2",
         "Type of supply", "Supply Date"]
    ].shift(1)

    days = (levels["Supply Date"] - previous["Supply Date"]).dt.days
    previous_level = (
        previous["Before T1"] + previous["Supplied T1"]
        + previous["Before T2"] + previous["Supplied T2"]
    )
    before_level = levels["Before T1"] + levels["Before T2"]
    consumed = (previous_level - before_level).round(2)
    cpd = (consumed.clip(lower=0) / days.where(days.gt(0))).round(2)

    basis = pd.Series("", index=out.index, dtype=object)
    no_previous = previous["Supply Date"].isna()
    same_day = (~no_previous) & days.eq(0)
    backwards = (~no_previous) & days.lt(0)
    zero_use = (~no_previous) & days.gt(0) & consumed.le(0)
    basis[no_previous] = "No earlier supply recorded for this site"
    basis[same_day] = "Previous supply is on the same date"
    basis[backwards] = (
        "Previous supply in the sequence is dated after this supply "
        "(check Supply Date or Type of supply)"
    )
    basis[zero_use] = "Consumption is zero or negative (check before-supply readings)"

    approved = pd.to_numeric(get_col(out, "Approved CPD (Effective)"), errors="coerce")
    trace = pd.DataFrame({
        "Site ID": out["Site ID"],
        "Region": get_col(out, "Region", ""),
        "Cluster": get_col(out, "Cluster", ""),
        "Zones": get_col(out, "Zones", ""),
        "Supply Cycle": get_col(out, "Supply Cycle", ""),
        "Supply Date": out["Supply Date"],
        "Type of supply": get_col(out, "Type of supply", ""),
    })
    trace["Supply Sequence"] = (
        out["__cycle_label__"] + " #" + out["__ordinal__"].astype(str)
    ).str.strip()
    trace["Previous Supply Date"] = previous["Supply Date"]
    trace["Previous Supply Type"] = previous["Type of supply"]
    trace["Days Since Previous Supply"] = days
    trace["Prev Before T1"] = previous["Before T1"].round(2)
    trace["Prev Supplied T1"] = previous["Supplied T1"].round(2)
    trace["Prev Before T2"] = previous["Before T2"].round(2)
    trace["Prev Supplied T2"] = previous["Supplied T2"].round(2)
    trace["Previous Level After Supply"] = previous_level.round(2)
    trace["Before T1"] = levels["Before T1"].round(2)
    trace["Before T2"] = levels["Before T2"].round(2)
    trace["Before Supply Level"] = before_level.round(2)
    trace["Consumed Since Previous"] = consumed
    trace["Estimated CPD"] = cpd
    trace["Approved CPD (Effective)"] = approved
    trace["CPD Variance"] = (approved - cpd).round(2)
    trace["CPD Basis"] = basis
    if "Record Updated At" in out.columns:
        updated_labels = []
        for value in out["Record Updated At"]:
            ts = _record_timestamp(value)
            updated_labels.append("" if pd.isna(ts) else ts.strftime("%Y-%m-%d %H:%M UTC"))
    else:
        updated_labels = [""] * len(out)
    trace["Record Updated"] = updated_labels
    return fmt_date_cols(trace[columns], ["Supply Date", "Previous Supply Date"]).reset_index(drop=True)


def cohort_comparison(sites_df, recent_days):
    if sites_df.empty:
        return pd.DataFrame()
    rows = []
    for label, sub in sites_df.groupby("Cohort", sort=False):
        known = sub[sub["CPD"].notna() & (sub["CPD"] > 0)].copy()
        app = known["Approved CPD"].replace(0, np.nan)
        variance = ((known["CPD"] - app) / app * 100).mean() if not known.empty else np.nan
        rows.append({
            "Cohort": label,
            "Sites": len(sub),
            "Supplied within": f"≤ {recent_days} days" if label == "Supplied recently" else f"> {recent_days} days",
            "Avg CPD (L/day)": round(known["CPD"].mean(), 2) if not known.empty else np.nan,
            "Median CPD (L/day)": round(known["CPD"].median(), 2) if not known.empty else np.nan,
            "Avg Approved CPD": round(app.mean(), 2) if not known.empty else np.nan,
            "Avg Variance vs Approved %": round(variance, 1) if pd.notna(variance) else np.nan,
            "Avg Days Between Supplies": round(sub["Avg Days Between Supplies"].mean(), 1),
            "Avg Days Since Supply": round(sub["Days Since Last Supply"].mean(), 1),
            "Total Supplied (L)": round(sub["Total QTY Supplied"].sum(), 1),
            "Total Supplied (MT)": round(sub["Total QTY Supplied"].sum() / LITRES_PER_MT, 2),
        })
    return pd.DataFrame(rows)


def render_cpd_validation_queue():
    st.subheader("✅ CPD Validation Queue")
    st.caption(
        "Newly changed approved CPDs appear here on the day they are updated. "
        "Review the previous and updated values, enter a correction or note, then mark the item as checked."
    )
    if df_math.empty:
        st.info("No supply records are available.")
        return

    control_col1, control_col2, control_col3 = st.columns(3)
    with control_col1:
        queue_date = st.date_input("Updates made on", value=date.today(), key="cpd_queue_date")
    with control_col2:
        queue_cycle_options = ["All cycles"] + cycle_options
        queue_cycle_choice = st.selectbox(
            "Supply cycle", queue_cycle_options,
            index=queue_cycle_options.index(latest_cycle) if latest_cycle in queue_cycle_options else 0,
            key="cpd_queue_cycle",
        )
    with control_col3:
        include_checked = st.checkbox("Show checked items", value=True, key="cpd_queue_show_checked")

    queue_cycle = None if queue_cycle_choice == "All cycles" else queue_cycle_choice
    queue_df = build_cpd_validation_queue(
        df_math, update_date=queue_date, cycle_label=queue_cycle, include_checked=include_checked
    )
    st.session_state["cpd_queue_export_date"] = queue_date
    st.session_state["cpd_queue_export_cycle"] = queue_cycle

    if queue_df.empty:
        st.info(f"No CPD updates found for {queue_date} with the selected filters.")
    else:
        pending_count = int((queue_df["CPD Validation Queue"] == CPD_QUEUE_PENDING).sum())
        checked_count = int((queue_df["CPD Validation Queue"] == CPD_QUEUE_CHECKED).sum())
        metric_col1, metric_col2, metric_col3 = st.columns(3)
        metric_col1.metric("Updated Records", len(queue_df))
        metric_col2.metric("Pending Review", pending_count)
        metric_col3.metric("Checked", checked_count)

        display_cols = [
            "CPD Validation Queue", "Updated At", "Site ID", "Supply Cycle", "Supply Date",
            "Previous CPD", "Updated CPD", "CPD Change", "Update Source", "Updated By", "Validation Note",
        ]
        queue_view = fmt_date_cols(
            queue_df[[c for c in display_cols if c in queue_df.columns]],
            ["Updated At", "Supply Date"],
        ).copy()
        for cname in ["Previous CPD", "Updated CPD", "CPD Change"]:
            if cname in queue_view.columns:
                queue_view[cname] = queue_view[cname].round(2)
        st.dataframe(queue_view, use_container_width=True, hide_index=True)

        selection_labels = []
        for _, row in queue_df.iterrows():
            supply_day = pd.Timestamp(row["Supply Date"]).strftime("%Y-%m-%d") if pd.notnull(row.get("Supply Date")) else "No date"
            selection_labels.append(
                f"{row['Site ID']} | {supply_day} | {row['Updated CPD']:.2f} L/day | {row['CPD Validation Queue']}"
            )
        selected_index = st.selectbox(
            "Select an update to review", range(len(queue_df)), format_func=lambda i: selection_labels[i]
        )
        selected_row = queue_df.iloc[selected_index]
        with st.form("cpd_validation_review_form"):
            st.markdown(
                f"**Site:** {selected_row['Site ID']}  \n"
                f"**Previous CPD:** {selected_row['Previous CPD']:.2f}  \n"
                f"**Updated CPD:** {selected_row['Updated CPD']:.2f}  \n"
                f"**Source:** {selected_row['Update Source']}"
            )
            corrected_cpd = st.number_input(
                "Corrected Approved CPD", value=float(selected_row["Updated CPD"]),
                min_value=0.0, format="%.2f",
            )
            validation_note = st.text_input(
                "Validation note", value=str(selected_row["Validation Note"] or "")
            )
            action_col1, action_col2 = st.columns(2)
            with action_col1:
                save_correction = st.form_submit_button("💾 Save Correction", type="primary")
            with action_col2:
                mark_checked = st.form_submit_button("✅ Mark as Checked")

        if save_correction or mark_checked:
            if not db:
                st.error("Database not connected.")
            elif save_correction and corrected_cpd <= 0:
                st.error("Corrected Approved CPD must be greater than zero.")
            else:
                try:
                    batch = db.batch()
                    doc_ref = db.collection("supplies").document(str(selected_row["doc_id"]))
                    if save_correction:
                        previous_cpd = selected_row["Updated CPD"]
                        changed = add_cpd_update_to_batch(
                            batch, selected_row["doc_id"], previous_cpd, corrected_cpd,
                            "Validation Queue Correction", validation_note,
                        )
                        if not changed:
                            validation_payload = {
                                "CPD Review Status": CPD_QUEUE_PENDING,
                                "CPD Validation Note": validation_note,
                            }
                            batch.update(doc_ref, validation_payload)
                        else:
                            validation_payload = cpd_change_payload(
                                previous_cpd, corrected_cpd,
                                "Validation Queue Correction", validation_note,
                            )
                        batch.commit()
                        apply_collection_changes(
                            "supplies",
                            updates={str(selected_row["doc_id"]): validation_payload},
                        )
                        st.success("✅ Correction saved and returned to Pending review.")
                    else:
                        checked_payload = {
                            "CPD Review Status": CPD_QUEUE_CHECKED,
                            "CPD Checked At": datetime.now(timezone.utc).replace(tzinfo=None),
                            "CPD Checked By": str(st.session_state.get("role", "Admin")),
                            "CPD Validation Note": validation_note,
                        }
                        batch.update(doc_ref, checked_payload)
                        batch.commit()
                        apply_collection_changes(
                            "supplies",
                            updates={str(selected_row["doc_id"]): checked_payload},
                        )
                        st.success("✅ CPD update marked as checked.")
                    st.rerun()
                except Exception as e:
                    st.error(f"Could not save the validation action: {e}")

    queue_export = fmt_date_cols(
        queue_df.rename(columns={"doc_id": "Supply Record ID"}).drop(columns=["doc_id"], errors="ignore"),
        ["Queue Date", "Updated At", "Supply Date"],
    )
    if queue_export.empty:
        queue_export = pd.DataFrame(columns=[
            "CPD Validation Queue", "Queue Date", "Updated At", "Site ID", "Supply Cycle",
            "Supply Date", "Previous CPD", "Updated CPD", "CPD Change", "Update Source",
            "Updated By", "Review Status", "Validation Note", "Supply Record ID",
        ])
    queue_output = io.BytesIO()
    queue_export.to_excel(queue_output, index=False, sheet_name="CPD Validation Queue", engine="openpyxl")
    st.download_button(
        "📥 Download CPD Validation Queue (.xlsx)",
        data=queue_output.getvalue(),
        file_name=f"cpd_validation_queue_{queue_date}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


# ---------- 7. DASHBOARD LOGIC ----------
role = st.session_state.role
is_admin = role == "Admin"

current_dashboard_tab, total_dashboard_tab, validation_tab = st.tabs(
    ["📊 Current Cycle Dashboard", "📈 All Cycles Total", "✅ CPD Validation Queue"]
)
with current_dashboard_tab:
    if not df_math.empty:
        st.divider()
    
        today = pd.Timestamp.today().normalize()
        selected_cycle = st.sidebar.selectbox(
            "Dashboard supply cycle", cycle_options, index=0,
            help="Defaults to the latest available cycle. Every summary metric, chart and export is limited to this cycle.",
        )
    
        if is_admin:
            recent_window = st.sidebar.slider("Sites supplied within N days = 'recent'", 1, 60, 14,
                                              help="Cohort split used by the consumption analysis.")
            due_soon_window = st.sidebar.slider("Flag as 'Due soon' when next supply is within N days", 1, 60, 15)
            df_math, df_sites = build_consumption_model(df_math, today.date(), recent_window, due_soon_window)
        else:
            # Team sessions never build the consumption model, so no CPD, projection
            # or variance value is computed, let alone rendered.
            recent_window, due_soon_window = 14, 15
            df_sites = pd.DataFrame()
    
        # Earlier cycles remain in df_math only as the baseline for CPD calculations.
        dashboard_math_df = df_math[df_math["Supply Cycle"] == selected_cycle].copy()
        dashboard_raw_df = df_raw[df_raw["Supply Cycle"] == selected_cycle].copy()
    
        # Both roles need the litre total and its Metric Ton equivalent. The
        # consumption model adds the litre column for Admin; Team gets it from the
        # stored tank quantities.
        if "Total QTY Supplied" not in dashboard_math_df.columns:
            dashboard_math_df["Total QTY Supplied"] = (
                num_col(dashboard_math_df, "QTY supplied Tank 1")
                + num_col(dashboard_math_df, "QTY supplied Tank 2")
            )
        dashboard_math_df["Total QTY Supplied (MT)"] = dashboard_math_df["Total QTY Supplied"] / LITRES_PER_MT
    
        st.sidebar.header("🔍 Filters")
        valid_dates = dashboard_math_df["Supply Date"].dropna()
        if not valid_dates.empty:
            min_date = valid_dates.min().date()
            max_date = valid_dates.max().date()
            start_date = st.sidebar.date_input("Start Date", value=min_date, min_value=min_date, max_value=max_date)
            end_date = st.sidebar.date_input("End Date", value=max_date, min_value=min_date, max_value=max_date)
        else:
            start_date = st.sidebar.date_input("Start Date", value=date.today().replace(day=1))
            end_date = st.sidebar.date_input("End Date", value=date.today())
    
        def unique_options(column):
            if column in dashboard_math_df.columns:
                vals = [str(v) for v in dashboard_math_df[column].dropna().unique()]
                return sorted(vals)
            return []
    
        region_options = unique_options("Region")
        cluster_options = unique_options("Cluster")
        zone_options = unique_options("Zones")
        supply_type_options = unique_options("Type of supply")
        site_options = unique_options("Site ID")
    
        selected_region = st.sidebar.multiselect("Region", region_options, default=region_options)
        selected_cluster = st.sidebar.multiselect("Cluster", cluster_options, default=cluster_options)
        selected_zone = st.sidebar.multiselect("Zones", zone_options, default=zone_options)
        selected_supply_type = st.sidebar.multiselect("Type of Supply", supply_type_options,
                                                      default=supply_type_options)
        selected_site = st.sidebar.multiselect("Site ID", site_options, default=site_options)
    
        filter_map = {"Region": selected_region, "Cluster": selected_cluster, "Zones": selected_zone,
                      "Type of supply": selected_supply_type, "Site ID": selected_site}
    
        mask_math = in_window(dashboard_math_df, "Supply Date", start_date, end_date)
        for cname, value in filter_map.items():
            mask_math = apply_eq(mask_math, dashboard_math_df, cname, value)
        filtered_math_df = dashboard_math_df[mask_math].copy()
    
        mask_raw = in_window(dashboard_raw_df, "Supply Date", start_date, end_date)
        for cname, value in filter_map.items():
            mask_raw = apply_eq(mask_raw, dashboard_raw_df, cname, value)
        filtered_raw_df = dashboard_raw_df[mask_raw].copy()
    
        cycle_site_ids = set(dashboard_math_df["Site ID"].astype(str))
        mask_sites = df_sites["Site ID"].astype(str).isin(cycle_site_ids) if not df_sites.empty else pd.Series(dtype=bool)
        for cname, value in filter_map.items():
            mask_sites = apply_eq(mask_sites, df_sites, cname, value)
        filtered_sites = df_sites[mask_sites].copy()
        if not filtered_sites.empty:
            filtered_sites = filtered_sites[
                filtered_sites["Site ID"].isin(set(filtered_math_df["Site ID"]))
            ].copy()
    
        if not df_waybills.empty and "Trip Start Date" in df_waybills.columns:
            cycle_waybills = df_waybills[in_window(df_waybills, "Trip Start Date", start_date, end_date)].copy()
        else:
            cycle_waybills = df_waybills.copy()
    
        if not filtered_sites.empty and {"Site ID", "Supply Cycle", "Total QTY Supplied"} <= set(filtered_math_df.columns):
            cycle_source = filtered_math_df.dropna(subset=["Supply Cycle"])
            latest_cycle_by_site = (
                cycle_source.sort_values("Supply Date")
                .drop_duplicates(subset=["Site ID"], keep="last")
                .set_index("Site ID")["Supply Cycle"]
            )
            filtered_sites["Supply Cycle"] = (
                filtered_sites["Site ID"].map(latest_cycle_by_site)
                if "Supply Cycle" not in filtered_sites.columns
                else filtered_sites["Site ID"].map(latest_cycle_by_site).fillna(filtered_sites["Supply Cycle"])
            )
            cycle_totals_map = cycle_source.groupby(["Site ID", "Supply Cycle"])["Total QTY Supplied"].sum()
            cycle_count_map = cycle_source.groupby(["Site ID", "Supply Cycle"])["Supply Date"].count()
            site_cycles = list(zip(filtered_sites["Site ID"], filtered_sites["Supply Cycle"]))
            filtered_sites["Supplies in Cycle"] = [int(cycle_count_map.get(k, 0)) for k in site_cycles]
            filtered_sites["Site Total Supplied (L)"] = [
                round(float(cycle_totals_map.get(k, 0.0)), 2) for k in site_cycles
            ]
            filtered_sites["Site Total Supplied (MT)"] = (
                filtered_sites["Site Total Supplied (L)"] / LITRES_PER_MT
            ).round(2)
    
        if filtered_math_df.empty:
            st.warning("No data found for the selected filters.")
        else:
            st.info(f"Showing supply data for **{selected_cycle} only**. Earlier cycles are excluded from this dashboard.")
            st.subheader(f"📊 Current Cycle Dashboard — {selected_cycle}")
            sites_supplied = filtered_math_df.loc[filtered_math_df["Total QTY Supplied"] > 0, "Site ID"].nunique()
            total_supplied = float(filtered_math_df["Total QTY Supplied"].sum())
            total_supplied_mt = total_supplied / LITRES_PER_MT
            total_waybills = len(cycle_waybills)
    
            if is_admin:
                total_sites_tracked = filtered_math_df["Site ID"].nunique()
    
                valid_var = filtered_math_df[
                    (filtered_math_df["Estimated CPD"] > 0) & (filtered_math_df["Approved CPD (Effective)"] > 0)
                ]
                # Same rule as the CPD history report: more than 10 L/day of
                # difference between approved and measured CPD is a variance.
                high_variance_count = int(
                    (valid_var["CPD Variance"].abs() > 10).sum()
                ) if not valid_var.empty else 0
    
                if "Supply Alert" in filtered_sites.columns:
                    is_urgent = filtered_sites["Supply Alert"].astype(str).str.contains("OVERDUE|CRITICAL|WARNING")
                    urgent_supplies = int(filtered_sites.loc[is_urgent, "Site ID"].nunique())
                else:
                    urgent_supplies = 0
    
                col1, col2, col3, col4, col5, col6, col7 = st.columns(7)
                col1.metric("Sites in Cycle", total_sites_tracked)
                col2.metric("Sites Supplied (cycle)", sites_supplied)
                col3.metric("Fuel Supplied (L)", f"{total_supplied:,.2f} L")
                col4.metric("Fuel Supplied (MT)", f"{total_supplied_mt:,.2f} MT",
                            help=f"Litres ÷ {LITRES_PER_MT:,}")
                col5.metric("High Variance", high_variance_count)
                col6.metric("Urgent Sites", urgent_supplies)
                col7.metric("Waybills in Window", total_waybills)
            else:
                col1, col2, col3 = st.columns(3)
                col1.metric("Sites Supplied (cycle)", sites_supplied)
                col2.metric("Fuel Supplied (L)", f"{total_supplied:,.2f} L")
                col3.metric("Fuel Supplied (MT)", f"{total_supplied_mt:,.2f} MT",
                            help=f"Litres ÷ {LITRES_PER_MT:,}")
                st.caption(
                    f"Team access shows sites and fuel supplied in {selected_cycle} only, in litres and "
                    f"Metric Tonnes (1 MT = {LITRES_PER_MT:,} L). "
                    "Consumption, CPD, projection and variance analysis are Admin-only."
                )
    
            st.markdown("---")
            st.subheader(f"📍 Sites & Fuel by Zone — {selected_cycle} (1 MT = {LITRES_PER_MT:,} L)")
            if "Zones" in filtered_math_df.columns:
                # Records without a zone were previously dropped by groupby, which
                # made whole supply cycles disappear. Keep them as "Unassigned".
                zone_source = filtered_math_df.copy()
                zone_source["Zones"] = (
                    zone_source["Zones"].fillna("Unassigned").astype(str).str.strip().replace("", "Unassigned")
                )
                zone_tbl = (
                    zone_source.groupby("Zones")
                    .agg(Sites=("Site ID", "nunique"),
                         **{"Supplied (L)": ("Total QTY Supplied", "sum")})
                    .reset_index()
                    .rename(columns={"Zones": "Zone"})
                    .sort_values("Zone")
                )
                zone_tbl["Supplied (L)"] = zone_tbl["Supplied (L)"].round(2)
                zone_tbl["Supplied (MT)"] = (zone_tbl["Supplied (L)"] / LITRES_PER_MT).round(2)
                zone_tbl = pd.concat([
                    zone_tbl,
                    pd.DataFrame([{
                        "Zone": "Total",
                        "Sites": filtered_math_df["Site ID"].nunique(),
                        "Supplied (L)": round(float(filtered_math_df["Total QTY Supplied"].sum()), 2),
                        "Supplied (MT)": round(
                            float(filtered_math_df["Total QTY Supplied"].sum()) / LITRES_PER_MT, 2
                        ),
                    }]),
                ], ignore_index=True)
                st.dataframe(zone_tbl, use_container_width=True, hide_index=True)
    
                if "Supply Cycle" in zone_source.columns:
                    st.markdown(f"**Fuel supplied by zone — {selected_cycle} (MT)**")
                    cycle_df = zone_source.dropna(subset=["Supply Cycle"])
                    _, cycle_sort = supply_cycle_parts(
                        cycle_df["Supply Date"], get_col(cycle_df, "Type of supply")
                    )
                    cycle_keys = sorted({int(k) for k in cycle_sort.dropna().tolist()})
                    if cycle_df.empty or not cycle_keys:
                        st.info("No dated supplies to split by supply cycle for these filters.")
                    else:
                        # Every month between the first and last cycle is shown, so a
                        # cycle with no recorded supply appears as 0 instead of vanishing.
                        cycle_order = []
                        year, month = divmod(cycle_keys[0], 100)
                        end_year, end_month = divmod(cycle_keys[-1], 100)
                        while (year, month) <= (end_year, end_month):
                            cycle_order.append(f"{MONTH_ABBR[month]} {year}")
                            month += 1
                            if month == 13:
                                month, year = 1, year + 1
                        zone_cycle = pd.pivot_table(
                            cycle_df, index="Zones", columns="Supply Cycle",
                            values="Total QTY Supplied (MT)", aggfunc="sum", fill_value=0,
                        ).reindex(columns=cycle_order, fill_value=0)
                        zone_cycle["Total"] = zone_cycle.sum(axis=1)
                        zone_cycle.loc["Total"] = zone_cycle.sum()
                        zone_cycle = zone_cycle.round(2).reset_index().rename(columns={"Zones": "Zone"})
                        st.caption(
                            "Cycles come from the month named in Type of supply (e.g. 'Oct 3rd Supply'), "
                            f"so a delivery made in early November still counts in October. Values are Metric "
                            f"Tonnes (1 MT = {LITRES_PER_MT:,} L); records without a zone show as Unassigned."
                        )
                        st.dataframe(zone_cycle, use_container_width=True, hide_index=True)
    
            st.markdown("---")
            st.subheader("🚛 Sites by Supply Type")
            if "Type of supply" in filtered_math_df.columns:
                supply_counts = filtered_math_df.groupby("Type of supply")["Site ID"].nunique().sort_values(ascending=False)
                if len(supply_counts) > 0:
                    cols = st.columns(min(len(supply_counts), 4))
                    for i, (stype, count) in enumerate(supply_counts.items()):
                        with cols[i % 4]:
                            st.metric(str(stype).title(), count)
            st.markdown("---")
    
            region_unit = st.radio("Region chart unit", ["Litres (L)", "Metric Tonnes (MT)"],
                                   horizontal=True, key="region_chart_unit")
            region_col = "Total QTY Supplied" if region_unit.startswith("Litres") else "Total QTY Supplied (MT)"
            region_title = f"Total QTY Supplied by Region ({region_unit})"
    
            if is_admin:
                chart_col1, chart_col2 = st.columns(2)
                with chart_col1:
                    st.subheader(region_title)
                    if "Region" in filtered_math_df.columns:
                        st.bar_chart(filtered_math_df.groupby("Region")[region_col].sum(),
                                     use_container_width=True)
                with chart_col2:
                    st.subheader("Variance Status Distribution (per supply)")
                    status_counts = filtered_math_df["_status_key"].value_counts().rename_axis("_status_key").reset_index(name="Count")
                    labels = {"target": "🟢 On Target", "slight": "🟡 Slight Variance",
                              "high": "🔴 High Variance", "na": "⚪ N/A"}
                    color_map = {"🟢 On Target": "#28a745", "🟡 Slight Variance": "#ffc107",
                                 "🔴 High Variance": "#dc3545", "⚪ N/A": "#6c757d"}
                    status_counts["Status"] = status_counts["_status_key"].map(labels)
                    fig = px.bar(status_counts, x="Status", y="Count", color="Status",
                                 color_discrete_map=color_map, text="Count")
                    fig.update_layout(showlegend=False, yaxis_title="Supply records", xaxis_title="")
                    st.plotly_chart(fig, use_container_width=True)
                    if not filtered_sites.empty and "Variance Status" in filtered_sites.columns:
                        na_sites = int((filtered_sites["Variance Status"] == VARIANCE_LABELS["na"]).sum())
                        st.caption(
                            f"Counts are supply records, not sites. Each site's first recorded supply has no "
                            f"earlier reading, so it is always N/A — that alone is one N/A record per site. "
                            f"At site level, {na_sites} of {len(filtered_sites)} sites have no measurable CPD; "
                            f"see 'Sites without a CPD — reason breakdown' below."
                        )
            else:
                st.subheader(region_title)
                if "Region" in filtered_math_df.columns:
                    st.bar_chart(filtered_math_df.groupby("Region")[region_col].sum(),
                                 use_container_width=True)
    
            # ---------- 7.5 CONSUMPTION ANALYSIS: RECENT vs PAST SUPPLY ----------
            # Admin only: this whole block is built from the consumption model that
            # team sessions never compute.
            if is_admin:
                st.markdown("---")
                st.subheader("🔥 Consumption Analysis — Sites supplied recently vs in the past")
                st.caption(
                    f"'Recently' = last supply within {recent_window} days of {today.date()}. "
                    "CPD is derived from the gap between consecutive supplies: "
                    "(before_prev + supplied_prev − before_current) ÷ days between supplies."
                )
                fuel_projection_df = prepare_fuel_projection(filtered_sites, today.date())
    
                if filtered_sites.empty:
                    st.info("No site-level consumption data for the current filters.")
                else:
                    cohort_tbl = cohort_comparison(filtered_sites, recent_window)
                    st.dataframe(cohort_tbl, use_container_width=True, hide_index=True)
    
                    c1, c2, c3, c4 = st.columns(4)
                    recent_grp = filtered_sites[filtered_sites["Cohort"] == "Supplied recently"]
                    past_grp = filtered_sites[filtered_sites["Cohort"] != "Supplied recently"]
                    c1.metric("Sites supplied recently", len(recent_grp))
                    c2.metric("Sites last supplied earlier", len(past_grp))
                    c3.metric("Overdue sites", int((filtered_sites["Supply Cohort Key"] == "overdue").sum()))
                    c4.metric("Sites with no CPD data", int((filtered_sites["Supply Cohort Key"] == "no_data").sum()))

                    st.markdown("---")
                    st.markdown("**Fuel level and days left to supply**")
                    projection_metrics = st.columns(4)
                    projected_fuel_total = float(fuel_projection_df["Projected Fuel Level (L)"].sum())
                    days_left_values = fuel_projection_df["Days Left to Supply"].dropna()
                    sites_due_soon = int(days_left_values.le(7).sum())
                    minimum_days_left = float(days_left_values.min()) if not days_left_values.empty else None
                    projection_metrics[0].metric("Projected Fuel Today (L)", f"{projected_fuel_total:,.2f} L")
                    projection_metrics[1].metric("Sites Due Within 7 Days", sites_due_soon)
                    projection_metrics[2].metric(
                        "Minimum Days Left",
                        f"{minimum_days_left:.1f}" if minimum_days_left is not None else "N/A",
                    )
                    projection_metrics[3].metric("Projection Date", today.strftime("%Y-%m-%d"))
                    projection_columns = [
                        "Site ID", "Region", "Cluster", "Zones", "Last Supply Date", "Projection Date",
                        "Days Since Last Supply", "CPD Used", "Last Recorded Fuel Level (L)",
                        "Projected Fuel Level (L)", "Days Left to Supply", "Estimated Next Supply Date",
                        "Supply Alert",
                    ]
                    st.dataframe(
                        fuel_projection_df[[c for c in projection_columns if c in fuel_projection_df.columns]],
                        hide_index=True,
                        alt="Current-cycle fuel level and days left by site",
                    )
                    st.caption(
                        "Projected fuel level = max(last recorded fuel level − CPD × days since last supply, 0). "
                        "Days left to supply = projected fuel level ÷ CPD, calculated for the projection date."
                    )
    
                    layout_col1, layout_col2 = st.columns(2)
                    with layout_col1:
                        st.markdown("**Sites by supply status**")
                        label_colors = {COHORT_LABELS[k]: c for k, c in COHORT_COLORS.items()}
                        cohort_counts = (filtered_sites.groupby("Supply Cohort Key", observed=True)
                                         .size().rename("Sites").reset_index())
                        order = [k for k in ("recent", "due_soon", "overdue", "steady", "no_data")
                                 if k in set(cohort_counts["Supply Cohort Key"])]
                        cohort_counts["Supply Cohort Key"] = pd.Categorical(
                            cohort_counts["Supply Cohort Key"], categories=order, ordered=True)
                        cohort_counts = cohort_counts.sort_values("Supply Cohort Key").reset_index(drop=True)
                        cohort_counts["Supply Cohort"] = cohort_counts["Supply Cohort Key"].map(COHORT_LABELS)
                        fig_cohort = px.bar(cohort_counts, x="Supply Cohort", y="Sites",
                                            color="Supply Cohort", color_discrete_map=label_colors, text="Sites")
                        fig_cohort.update_layout(showlegend=False, xaxis_title="", yaxis_title="Sites")
                        st.plotly_chart(fig_cohort, use_container_width=True)
    
                    with layout_col2:
                        st.markdown("**Average CPD by supply status**")
                        cpd_by_cohort = (filtered_sites[filtered_sites["CPD"].notna()]
                                         .groupby("Supply Cohort")
                                         .agg(Avg_CPD=("CPD", "mean"), Approved=("Approved CPD", "mean"),
                                              Sites=("Site ID", "nunique"))
                                         .reset_index())
                        if not cpd_by_cohort.empty:
                            fig_cpd = px.bar(cpd_by_cohort.melt(id_vars=["Supply Cohort", "Sites"],
                                                                value_vars=["Avg_CPD", "Approved"],
                                                                var_name="Metric", value_name="L/day"),
                                             x="Supply Cohort", y="L/day", color="Metric",
                                             hover_data=["Sites"])
                            fig_cpd.update_layout(xaxis_title="", yaxis_title="Litres per day")
                            st.plotly_chart(fig_cpd, use_container_width=True)
    
                    st.markdown("**Supply vs consumption by month**")
                    monthly = filtered_math_df.copy()
                    if not monthly.empty:
                        monthly["Month"] = monthly["Supply Date"].dt.to_period("M").astype(str)
                        monthly_tbl = monthly.groupby("Month").agg(
                            Supplied=("Total QTY Supplied", "sum"),
                            Consumed=("Total_Consumed", "sum"),
                            Sites=("Site ID", "nunique"),
                        ).reset_index()
                        monthly_tbl["Gap (Supplied − Consumed)"] = monthly_tbl["Supplied"] - monthly_tbl["Consumed"]
                        fig_month = px.line(
                            monthly_tbl.melt(id_vars="Month", value_vars=["Supplied", "Consumed"],
                                             var_name="Flow", value_name="Litres"),
                            x="Month", y="Litres", color="Flow", markers=True)
                        st.plotly_chart(fig_month, use_container_width=True)
                        st.dataframe(monthly_tbl, use_container_width=True, hide_index=True)
    
                    st.markdown("**Burn rate vs time since last supply**")
                    scatter_df = filtered_sites[filtered_sites["CPD"].notna() & filtered_sites["Days Since Last Supply"].notna()]
                    if not scatter_df.empty:
                        fig_scatter = px.scatter(
                            scatter_df, x="Days Since Last Supply", y="CPD", color="Supply Cohort",
                            size="Qty After Last Supply", hover_name="Site ID",
                            hover_data=["Approved CPD", "Projected Days Left", "Estimated Next Supply Date"],
                            color_discrete_map=label_colors)
                        avg_approved = scatter_df["Approved CPD"].replace(0, np.nan).mean()
                        if pd.notna(avg_approved):
                            fig_scatter.add_hline(y=float(avg_approved), line_dash="dot",
                                                  annotation_text="Avg approved CPD")
                        fig_scatter.update_layout(xaxis_title="Days since last supply",
                                                  yaxis_title="Estimated CPD (L/day)")
                        st.plotly_chart(fig_scatter, use_container_width=True)
    
                    st.markdown("**Site-level consumption status**")
                    site_cols = ["Site ID", "Region", "Cluster", "Zones", "Supply Cycle", "Type of supply",
                                 "Supplies in Cycle",
                                 "Site Total Supplied (L)", "Site Total Supplied (MT)", "Last Supply Date",
                                 "Days Since Last Supply", "Supply Cohort", "Approved CPD", "CPD", "CPD Basis",
                                 "Avg Days Between Supplies", "Qty After Last Supply", "Projected Qty Today",
                                 "Projected Days Left", "Estimated Next Supply Date", "Supply Alert", "Variance Status"]
                    status_view = fmt_date_cols(
                        filtered_sites[[c for c in site_cols if c in filtered_sites.columns]],
                        ["Last Supply Date"],
                    )
                    numeric_view = ["Days Since Last Supply", "Approved CPD", "CPD", "Avg Days Between Supplies",
                                    "Qty After Last Supply", "Projected Qty Today", "Projected Days Left"]
                    for cname in numeric_view:
                        if cname in status_view.columns:
                            status_view[cname] = status_view[cname].round(2)
                    st.dataframe(status_view, use_container_width=True, hide_index=True)
                    st.caption(
                        "A CPD is calculated from the site's previous supply even when that supply belongs to "
                        "an earlier cycle. N/A remains only when the site has no usable earlier supply (or "
                        "consumption came out zero/negative); a site with no measured CPD shows its approved "
                        "target instead, and 'CPD Basis' says which value is shown."
                    )
                    with st.expander("Sites without a CPD — reason breakdown"):
                        basis_counts = (
                            filtered_sites["CPD Basis"].fillna("Unknown").value_counts()
                            .rename_axis("CPD Basis").reset_index(name="Sites")
                        )
                        st.dataframe(basis_counts, use_container_width=True, hide_index=True)
    
            st.markdown("---")
            if is_admin:
                st.subheader("📜 Site History & CPD Trend")
                st.write(f"Select a site below to see its supply and CPD history within {selected_cycle}.")
            else:
                st.subheader("📜 Site Supply History")
            if is_admin:
                st.markdown("**CPD record for every supply — all cycles**")
                cpd_history_view = prepare_cpd_supply_history(df_math)
                if cpd_history_view.empty:
                    st.info("No CPD history is available.")
                else:
                    history_cycles = [
                        cycle for cycle in cycle_options
                        if cycle in set(cpd_history_view["Supply Cycle"].dropna())
                    ]
                    st.caption(
                        f"{len(cpd_history_view)} recorded supplies across {', '.join(history_cycles)}. "
                        f"This history is not limited to {selected_cycle} or the dashboard date filter."
                    )
                    st.dataframe(cpd_history_view, hide_index=True, use_container_width=True)
                st.markdown("**CPD trend for one site**")
                history_site = st.selectbox("Select Site ID to view history:", sorted(filtered_math_df["Site ID"].unique().tolist()))
                site_hist_df = filtered_math_df[filtered_math_df["Site ID"] == history_site].sort_values("Supply Date")
                hist_cols = ["Supply Date", "Type of supply", "Total QTY Supplied", "Total QTY Supplied (MT)",
                             "Total_Consumed", "Days_Diff", "Estimated CPD", "Approved CPD",
                             "Approved CPD (Effective)", "CPD Variance",
                             "Variance Status", "CPD Reason", "Reading Check"]
                hist_view = site_hist_df[[c for c in hist_cols if c in site_hist_df.columns]].copy()
                if "Total QTY Supplied (MT)" in hist_view.columns:
                    hist_view["Total QTY Supplied (MT)"] = hist_view["Total QTY Supplied (MT)"].round(2)
                st.dataframe(hist_view, hide_index=True, use_container_width=True)
                if not site_hist_df.empty:
                    chart_data = site_hist_df[["Supply Date", "Estimated CPD", "Approved CPD"]].melt(
                        id_vars="Supply Date", value_vars=["Estimated CPD", "Approved CPD"],
                        var_name="CPD Type", value_name="Value")
                    fig_hist = px.line(chart_data, x="Supply Date", y="Value", color="CPD Type",
                                       markers=True, title=f"CPD History for {history_site}")
                    st.plotly_chart(fig_hist, use_container_width=True)
            else:
                history_site = st.selectbox("Select Site ID to view history:", sorted(filtered_math_df["Site ID"].unique().tolist()))
                site_hist_df = filtered_math_df[filtered_math_df["Site ID"] == history_site].sort_values("Supply Date").copy()
                site_hist_df["Total QTY Supplied"] = (
                    num_col(site_hist_df, "QTY supplied Tank 1")
                    + num_col(site_hist_df, "QTY supplied Tank 2")
                )
                site_hist_df["Total QTY Supplied (MT)"] = site_hist_df["Total QTY Supplied"] / LITRES_PER_MT
                hist_cols = ["Supply Date", "Type of supply", "QTY supplied Tank 1", "QTY supplied Tank 2",
                             "Total QTY Supplied", "Total QTY Supplied (MT)", "Bobtail number"]
                hist_view = site_hist_df[[c for c in hist_cols if c in site_hist_df.columns]].copy()
                hist_view["Total QTY Supplied (MT)"] = hist_view["Total QTY Supplied (MT)"].round(2)
                st.dataframe(hist_view, hide_index=True, use_container_width=True)
    
            st.markdown("---")
            st.subheader(f"📋 Current Status — {selected_cycle} (Latest Record per Site)")
            df_latest = filtered_math_df.sort_values("Supply Date").drop_duplicates(
                subset=["Site ID", "Supply Cycle"], keep="last"
            ).copy()
            cycle_key = ["Site ID", "Supply Cycle"]
            cycle_keys = list(zip(df_latest["Site ID"], df_latest["Supply Cycle"]))
            site_total_map = filtered_math_df.groupby(cycle_key)["Total QTY Supplied"].sum()
            cycle_count_map = filtered_math_df.groupby(cycle_key)["Supply Date"].count()
            df_latest["Supplies in Cycle"] = [int(cycle_count_map.get(k, 0)) for k in cycle_keys]
            df_latest["Site Total Supplied (L)"] = [
                round(float(site_total_map.get(k, 0.0)), 2) for k in cycle_keys
            ]
            df_latest["Site Total Supplied (MT)"] = (
                df_latest["Site Total Supplied (L)"] / LITRES_PER_MT
            ).round(2)
    
            if is_admin:
                projection_status_columns = [
                    "Site ID", "Projection Date", "Last Recorded Fuel Level (L)",
                    "Projected Fuel Level (L)", "Days Left to Supply",
                ]
                df_latest = df_latest.merge(
                    fuel_projection_df[
                        [c for c in projection_status_columns if c in fuel_projection_df.columns]
                    ].drop_duplicates("Site ID"),
                    on="Site ID",
                    how="left",
                )
                display_cols = ["Site ID", "Region", "Cluster", "Zones", "Supply Cycle", "Supplies in Cycle",
                                "Type of supply", "Total QTY Supplied",
                                "Total QTY Supplied (MT)",
                                "Site Total Supplied (L)", "Site Total Supplied (MT)",
                                "Total QTY Before Supply", "Approved CPD", "Estimated CPD", "CPD Variance",
                                "Variance Status", "Supply Date", "Projection Date",
                                "Last Recorded Fuel Level (L)", "Projected Fuel Level (L)",
                                "Days Left to Supply", "Estimated Next Supply Date", "Supply Alert",
                                "Bobtail number"]
            else:
                display_cols = ["Site ID", "Region", "Cluster", "Zones", "Supply Cycle", "Supplies in Cycle",
                                "Type of supply",
                                "QTY supplied Tank 1", "QTY supplied Tank 2", "Total QTY Supplied",
                                "Total QTY Supplied (MT)",
                                "Site Total Supplied (L)", "Site Total Supplied (MT)",
                                "Supply Date", "Bobtail number"]
    
            status_view_df = df_latest[[c for c in display_cols if c in df_latest.columns]].copy()
            status_view_df = fmt_date_cols(
                status_view_df, ["Supply Date", "Estimated Next Supply Date", "Projection Date"]
            )
            if "Total QTY Supplied (MT)" in status_view_df.columns:
                status_view_df["Total QTY Supplied (MT)"] = status_view_df["Total QTY Supplied (MT)"].round(2)
            st.dataframe(
                status_view_df,
                hide_index=True,
                alt="Latest supply record and current status for each site",
            )
            if is_admin:
                st.caption(
                    "Projected fuel level and days left to supply are recalculated for the projection date "
                    "shown in each row."
                )
    
            # ---------- WAYBILL TRACKER (Admin only) ----------
            if is_admin:
                st.markdown("---")
                st.subheader(f"🚛 Waybill Tracker — {selected_cycle} Supply Window")
                if not cycle_waybills.empty:
                    valid_wb_dates = cycle_waybills["Trip Start Date"].dropna() if "Trip Start Date" in cycle_waybills.columns else pd.Series(dtype="datetime64[ns]")
                    if not valid_wb_dates.empty:
                        wb_min = valid_wb_dates.min().date()
                        wb_max = valid_wb_dates.max().date()
                        wb_filter_date = st.date_input("Filter Waybills by Trip Start Date", value=wb_max,
                                                       min_value=wb_min, max_value=wb_max)
                        filtered_wb = cycle_waybills[cycle_waybills["Trip Start Date"].dt.date == wb_filter_date]
                    else:
                        filtered_wb = cycle_waybills
                        wb_filter_date = date.today()
                else:
                    filtered_wb = pd.DataFrame()
                    wb_filter_date = date.today()
    
                if not filtered_wb.empty and "Supplied QTY (L)" in filtered_wb.columns:
                    filtered_wb = filtered_wb.copy()
                    filtered_wb["Supplied QTY (MT)"] = (
                        pd.to_numeric(filtered_wb["Supplied QTY (L)"], errors="coerce").fillna(0)
                        / LITRES_PER_MT
                    ).round(2)
    
                if not cycle_waybills.empty:
                    if filtered_wb.empty:
                        st.info("No waybills logged for the selected date.")
                    else:
                        wb_cols_show = ["Waybill Number", "Truck Number", "Driver Name", "Trip Start Date",
                                        "Trip End Date", "Initial QTY (L)", "Loaded QTY (L)", "Loaded QTY (Kg)",
                                        "Supplied QTY (L)", "Supplied QTY (MT)", "Remaining QTY (L)",
                                        "Delivery Difference (L)",
                                        "Prev Remaining QTY (L)", "Mapped Sites", "Supplied Sites",
                                        "Site Variance", "Truck Variance Status"]
                        final_wb_show = [c for c in wb_cols_show if c in filtered_wb.columns]
    
                        def highlight_truck_var(val):
                            text = str(val)
                            if "Variance" in text:
                                return "background-color: #ffcccc; font-weight: bold;"
                            if "✅" in text:
                                return "background-color: #d4edda;"
                            return ""
    
                        styled_wb = filtered_wb[final_wb_show].style
                        if "Truck Variance Status" in final_wb_show:
                            apply_map = getattr(styled_wb, "map", None) or styled_wb.applymap
                            apply_map(highlight_truck_var, subset=["Truck Variance Status"])
    
                        st.dataframe(styled_wb, use_container_width=True, hide_index=True)
    
                        w_col1, w_col2, w_col3, w_col4, w_col5 = st.columns(5)
                        w_col1.metric("Total Trucks Dispatched", len(filtered_wb))
                        if "Loaded QTY (L)" in filtered_wb.columns:
                            loaded_l = float(filtered_wb["Loaded QTY (L)"].sum())
                            w_col2.metric("Total Fuel Dispatched (L)", f"{loaded_l:,.2f} L")
                            w_col3.metric("Total Fuel Dispatched (MT)", f"{loaded_l / LITRES_PER_MT:,.2f} MT",
                                          help=f"Litres ÷ {LITRES_PER_MT:,}")
                        if "Loaded QTY (Kg)" in filtered_wb.columns:
                            w_col4.metric("Total Fuel Dispatched (Kg)", f"{filtered_wb['Loaded QTY (Kg)'].sum():,.2f} Kg")
                        if "Supplied Sites" in filtered_wb.columns and "Mapped Sites" in filtered_wb.columns:
                            total_mapped = int(filtered_wb["Mapped Sites"].sum())
                            total_supplied_wb = int(filtered_wb["Supplied Sites"].sum())
                            w_col5.metric("Sites: Mapped vs Supplied", f"{total_supplied_wb} / {total_mapped}")
                else:
                    st.info(f"No waybills fall inside the {selected_cycle} supply window. Use the sidebar to add one.")
    
            # ---------- EXPORT ----------
            st.markdown("---")
            st.subheader("📥 Export Data to Excel")
            st.write(
                f"Download the {selected_cycle} supply data. Admin CPD history covers this cycle "
                "only, so its averages and variance are never mixed with other cycles."
            )
    
            if is_admin:
                col_exp1, col_exp2 = st.columns(2)
            else:
                col_exp1 = st.container()
    
            with col_exp1:
                st.markdown("**1. Site Supply Data**")
                if is_admin:
                    st.caption(
                        f"The supply sheets contain only {selected_cycle}. 'Site Supplies' has one row per "
                        "supply with that cycle's site total in litres and MT. 'CPD Calculated (This Supply)' "
                        "uses the previous reading even when it belongs to an earlier cycle. 'CPD History' "
                        "has one row per site with this cycle as its own column block: the cycle's "
                        "calculated supply CPDs, average, latest CPD, approved CPD, variance (flagged "
                        "above 10 L/day) and validation status. "
                        "'Early Resupply (<7 Days)' flags a delivery less than 7 days after the "
                        "previous one when that supply left more than 2,000 L in the tanks and "
                        "either the last two CPDs differ by more than 40 L/day or the tanks held "
                        "less than 250 L before the new supply. "
                        "'CPD Calculation Trace' audits every CPD step by step: previous supply date, "
                        "tank readings, litres consumed, days between supplies and the resulting CPD "
                        "(consumed litres / days). "
                        "'Fuel Projection' recalculates fuel and days left for the download date."
                    )
                else:
                    st.caption(
                        f"The download contains only {selected_cycle}. 'Site Supplies' has one row per supply "
                        "and 'Site Totals' summarizes each site. Admin-only CPD and consumption fields are "
                        "excluded. 'Early Resupply (<7 Days)' flags a delivery less than 7 days after "
                        "the previous one when that supply left more than 2,000 L and either the last "
                        "two CPDs swung by more than 40 L/day or the tanks held less than 250 L."
                    )
                drop_cols = [
                    "_status_key", "__cycle_sort__", "doc_id", "CPD Variance", "Variance Status",
                    "CPD Validation Queue", "CPD Review Status",
                ]
                if not is_admin:
                    drop_cols.extend(
                        column for column in filtered_math_df.columns if "cpd" in column.lower()
                    )
                export_supply_df = fmt_date_cols(
                    filtered_math_df, ["Supply Date", "Prev_Supply_Date"]
                ).drop(columns=drop_cols, errors="ignore").copy()
                export_supply_df = export_supply_df.rename(columns={
                    "Estimated CPD": "CPD Calculated (This Supply)",
                    "Prev_Supply_Date": "Previous Supply Date",
                    "Days_Diff": "Days Since Previous Supply",
                    "Approved CPD (Effective)": "Approved CPD Used",
                    "CPD Reason": "CPD Not Calculated Because",
                })
    
                if {"Site ID", "Total QTY Supplied"} <= set(export_supply_df.columns):
                    cycle_cols = [c for c in ["Site ID", "Supply Cycle"] if c in export_supply_df.columns]
                    site_total_l = export_supply_df.groupby(cycle_cols)["Total QTY Supplied"].transform("sum")
                    export_supply_df["Site Total Supplied (L)"] = site_total_l.round(2)
                    export_supply_df["Site Total Supplied (MT)"] = (site_total_l / LITRES_PER_MT).round(2)
                    export_cols = list(export_supply_df.columns)
                    anchor = "Supply Cycle" if "Supply Cycle" in export_cols else "Site ID"
                    insert_at = export_cols.index(anchor) + 1 if anchor in export_cols else len(export_cols)
                    new_cols = ["Site Total Supplied (L)", "Site Total Supplied (MT)"]
                    export_cols = [c for c in export_cols if c not in new_cols]
                    for offset, cname in enumerate(new_cols):
                        export_cols.insert(insert_at + offset, cname)
                    export_supply_df = export_supply_df[export_cols]
    
                    cpd_cols = [c for c in ("CPD Calculated (This Supply)", "Approved CPD Used",
                                            "CPD Not Calculated Because", "Previous Supply Date",
                                            "Days Since Previous Supply")
                                if c in export_supply_df.columns]
                    if cpd_cols:
                        rest = [c for c in export_supply_df.columns if c not in cpd_cols]
                        anchor = next((c for c in ("Site Total Supplied (MT)", "Supply Cycle", "Site ID")
                                       if c in rest), None)
                        at = rest.index(anchor) + 1 if anchor else len(rest)
                        export_supply_df = export_supply_df[rest[:at] + cpd_cols + rest[at:]]
    
                group_cols = [c for c in ["Site ID", "Supply Cycle"] if c in filtered_math_df.columns]
                site_agg = {
                    "Supply Records": ("Supply Date", "count"),
                    "First Supply": ("Supply Date", "min"),
                    "Last Supply": ("Supply Date", "max"),
                    "Total Supplied (L)": ("Total QTY Supplied", "sum"),
                    "Total Supplied (MT)": ("Total QTY Supplied (MT)", "sum"),
                }
                for cname in ["Region", "Cluster", "Zones", "Type of supply"]:
                    if cname in filtered_math_df.columns:
                        site_agg[cname] = (cname, "last")
                for src, label in [("Estimated CPD", "CPD Calculated (Latest in Cycle)"),
                                   ("Approved CPD (Effective)", "Approved CPD Used"),
                                   ("CPD Reason", "CPD Not Calculated Because")]:
                    if src in filtered_math_df.columns:
                        site_agg[label] = (src, "last")
    
                site_totals_df = (
                    filtered_math_df.sort_values("Supply Date")
                    .groupby(group_cols, dropna=False)
                    .agg(**site_agg)
                    .reset_index()
                )
                if "Supply Cycle" in site_totals_df.columns:
                    site_totals_df["__cycle_sort__"] = pd.to_datetime(
                        site_totals_df["Supply Cycle"], format="%b %Y", errors="coerce"
                    )
                    site_totals_df = (
                        site_totals_df.sort_values(["__cycle_sort__", "Total Supplied (L)"],
                                                   ascending=[True, False])
                        .drop(columns="__cycle_sort__")
                    )
                else:
                    site_totals_df = site_totals_df.sort_values("Total Supplied (L)", ascending=False)
                site_totals_df["Total Supplied (L)"] = site_totals_df["Total Supplied (L)"].round(2)
                site_totals_df["Total Supplied (MT)"] = site_totals_df["Total Supplied (MT)"].round(2)
                site_total_order = [c for c in ["Site ID", "Supply Cycle"] if c in site_totals_df.columns] + [
                    c for c in ["Region", "Cluster", "Zones", "Type of supply"] if c in site_totals_df.columns
                ] + ["Supply Records", "First Supply", "Last Supply",
                     "Total Supplied (L)", "Total Supplied (MT)",
                     "CPD Calculated (Latest in Cycle)", "Approved CPD Used",
                     "CPD Not Calculated Because"]
                site_total_order = [c for c in site_total_order if c in site_totals_df.columns]
                site_totals_df = fmt_date_cols(
                    site_totals_df[site_total_order], ["First Supply", "Last Supply"]
                )
    
                cpd_history_report_df = (
                    prepare_cpd_history_report(filtered_math_df) if is_admin else pd.DataFrame()
                )
                cpd_trace_df = (
                    prepare_cpd_trace_report(filtered_math_df) if is_admin else pd.DataFrame()
                )
                export_fuel_projection_df = (
                    prepare_fuel_projection_report(filtered_sites, date.today())
                    if is_admin else pd.DataFrame()
                )
                early_resupply_df = prepare_early_resupply_report(filtered_math_df, is_admin)
    
                output_supply = io.BytesIO()
                with pd.ExcelWriter(output_supply, engine="openpyxl") as writer:
                    export_supply_df.to_excel(writer, index=False, sheet_name="Site Supplies")
                    site_totals_df.to_excel(writer, index=False, sheet_name="Site Totals")
                    early_resupply_df.to_excel(
                        writer, index=False, sheet_name="Early Resupply (<7 Days)"
                    )
                    if is_admin:
                        cpd_history_report_df.to_excel(
                            writer, index=False, sheet_name="CPD History"
                        )
                        cpd_trace_df.to_excel(
                            writer, index=False, sheet_name="CPD Calculation Trace"
                        )
                        export_fuel_projection_df.to_excel(
                            writer, index=False, sheet_name="Fuel Projection"
                        )
                    report_info_items = [
                        "App version", "Report generated", "Date range", "Supply cycle",
                        "Litres per MT", "Supply cycle basis", "Early resupply rule",
                    ]
                    report_info_values = [
                        APP_VERSION, datetime.now().strftime("%Y-%m-%d %H:%M"),
                        f"{start_date} to {end_date}", selected_cycle, LITRES_PER_MT,
                        "Month in 'Type of supply' (e.g. Oct 3rd Supply)",
                        "A supply <7 days after the previous one, which left >2,000 L, and "
                        "either the last two CPDs differ by >40 L/day or the tank held "
                        "<250 L before supply; listed in 'Early Resupply (<7 Days)'",
                    ]
                    if is_admin:
                        report_info_items.extend([
                            "CPD history scope", "CPD calculation",
                            "Projection date", "Fuel projection method"
                        ])
                        report_info_values.extend([
                            "Selected cycle only (one row per site, side-by-side cycle blocks)",
                            "(previous supply's tank levels after supply - current before-supply "
                            "levels) / days between supplies. The previous supply is the earlier "
                            "delivery in the cycle/type sequence (Oct 2nd after Oct 1st, Nov 1st "
                            "after Oct 2nd, Dec 1st after the last November supply). Clipped at 0 "
                            "and skipped when days <= 0. See 'CPD Calculation Trace' for each step.",
                            date.today().isoformat(),
                            "max(last recorded fuel level - CPD * days since last supply, 0); "
                            "days left = projected fuel level / CPD",
                        ])
                    pd.DataFrame({
                        "Item": report_info_items,
                        "Value": report_info_values,
                    }).to_excel(writer, index=False, sheet_name="Report Info")
                    if is_admin and not filtered_sites.empty:
                        fmt_date_cols(
                            filtered_sites.drop(
                                columns=["Supply Cohort Key", "CPD Variance", "Variance Status"],
                                errors="ignore",
                            ),
                            ["Last Supply Date"],
                        ).to_excel(writer, index=False, sheet_name="Consumption Status")
    
                st.download_button(
                    label="📥 Download Site Supply Data (.xlsx)",
                    data=output_supply.getvalue(),
                    file_name=f"site_supplies_{selected_cycle.replace(' ', '_')}_{start_date}_to_{end_date}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
    
            if is_admin:
                with col_exp2:
                    st.markdown("**2. Waybill Data**")
                    if not filtered_wb.empty:
                        export_wb_df = fmt_date_cols(filtered_wb, ["Trip Start Date", "Trip End Date"])
    
                        output_wb = io.BytesIO()
                        with pd.ExcelWriter(output_wb, engine="openpyxl") as writer:
                            export_wb_df.to_excel(writer, index=False, sheet_name="Waybills")
    
                        st.download_button(
                            label="📥 Download Waybill Data (.xlsx)",
                            data=output_wb.getvalue(),
                            file_name=f"waybills_{wb_filter_date}.xlsx",
                            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        )
                    else:
                        st.info("No waybill data available to download.")
    
    else:
        st.info("👆 Database is empty. Use the sidebar to upload an Excel file or add manual entries!")

with total_dashboard_tab:
    if df_math.empty:
        st.info("👆 Database is empty. Add supply records to build the all-cycle dashboard.")
    else:
        st.divider()
        st.subheader("📈 All Cycles Total Dashboard")
        st.caption(
            "This dashboard includes every recorded supply cycle. Use the filters to narrow the period, "
            "region, cluster, zone, supply type or site; the download keeps all cycles by default."
        )

        total_source = add_supply_total_columns(df_math)
        total_dates = total_source["Supply Date"].dropna()
        if not total_dates.empty:
            total_min_date = total_dates.min().date()
            total_max_date = total_dates.max().date()
        else:
            total_min_date = date.today().replace(day=1)
            total_max_date = date.today()

        with st.expander("Filter all-cycle dashboard", expanded=False):
            total_start_date = st.date_input(
                "Start Date", value=total_min_date, min_value=total_min_date,
                max_value=total_max_date, key="total_dashboard_start_date",
            )
            total_end_date = st.date_input(
                "End Date", value=total_max_date, min_value=total_min_date,
                max_value=total_max_date, key="total_dashboard_end_date",
            )

            def total_unique_options(column):
                if column in total_source.columns:
                    return sorted(str(value) for value in total_source[column].dropna().unique())
                return []

            total_filter_map = {}
            for column, label, key in (
                ("Region", "Region", "total_dashboard_region"),
                ("Cluster", "Cluster", "total_dashboard_cluster"),
                ("Zones", "Zones", "total_dashboard_zone"),
                ("Type of supply", "Type of Supply", "total_dashboard_supply_type"),
                ("Site ID", "Site ID", "total_dashboard_site"),
            ):
                options = total_unique_options(column)
                if options:
                    total_filter_map[column] = st.multiselect(
                        label, options, default=options, key=key
                    )

        total_mask = in_window(total_source, "Supply Date", total_start_date, total_end_date)
        for column, values in total_filter_map.items():
            total_mask = apply_eq(total_mask, total_source, column, values)
        total_filtered = total_source[total_mask].copy()
        if not total_filtered.empty:
            total_filtered = total_filtered.sort_values(["Site ID", "Supply Date"])

        total_projection_sites = pd.DataFrame()
        total_fuel_projection_df = pd.DataFrame()
        if is_admin:
            selected_total_sites = set(total_filtered["Site ID"].astype(str))
            total_projection_sites = df_sites[
                df_sites["Site ID"].astype(str).isin(selected_total_sites)
            ].copy()
            for column, values in total_filter_map.items():
                total_projection_sites = total_projection_sites[
                    apply_eq(
                        pd.Series(True, index=total_projection_sites.index),
                        total_projection_sites,
                        column,
                        values,
                    )
                ]
            total_fuel_projection_df = prepare_fuel_projection(
                total_projection_sites, date.today()
            )

        if is_admin and not df_waybills.empty and "Trip Start Date" in df_waybills.columns:
            total_waybills = df_waybills[
                in_window(df_waybills, "Trip Start Date", total_start_date, total_end_date)
            ].copy()
        else:
            total_waybills = pd.DataFrame()

        if total_filtered.empty:
            st.warning("No supply data found for the selected total-dashboard filters.")
        else:
            total_sites = int(total_filtered["Site ID"].nunique())
            total_records = int(len(total_filtered))
            total_cycles = int(total_filtered["Supply Cycle"].nunique())
            total_supplied = float(total_filtered["Total QTY Supplied"].sum())
            total_supplied_mt = total_supplied / LITRES_PER_MT

            metric_columns = st.columns(6 if is_admin else 5)
            metric_columns[0].metric("Sites (All Cycles)", total_sites)
            metric_columns[1].metric("Total Supply Records", total_records)
            metric_columns[2].metric("Total Supply Cycles", total_cycles)
            metric_columns[3].metric("Total Fuel Supplied (L)", f"{total_supplied:,.2f} L")
            metric_columns[4].metric(
                "Total Fuel Supplied (MT)", f"{total_supplied_mt:,.2f} MT",
                help=f"Litres ÷ {LITRES_PER_MT:,}",
            )
            if is_admin:
                metric_columns[5].metric("Waybills in Total Window", len(total_waybills))
            else:
                st.caption(
                    "Team access includes total supply records for every cycle. "
                    "Consumption, CPD, projection and variance analysis remain Admin-only."
                )

            cycle_summary = build_cycle_supply_summary(total_filtered)
            st.markdown("---")
            st.subheader("📅 Supply Totals by Cycle")
            if cycle_summary.empty:
                st.info("No cycle labels are available for the selected records.")
            else:
                st.dataframe(cycle_summary, use_container_width=True, hide_index=True)
                total_chart_unit = st.radio(
                    "Cycle chart unit", ["Litres (L)", "Metric Tonnes (MT)"],
                    horizontal=True, key="total_dashboard_chart_unit",
                )
                total_chart_column = (
                    "Total Supplied (L)" if total_chart_unit.startswith("Litres")
                    else "Total Supplied (MT)"
                )
                st.bar_chart(
                    cycle_summary.set_index("Supply Cycle")[total_chart_column],
                    use_container_width=True,
                )

            site_totals = build_site_supply_totals(total_filtered)
            st.markdown("---")
            st.subheader("📍 All-Cycle Totals by Site")
            if site_totals.empty:
                st.info("No site totals are available for the selected records.")
            else:
                st.dataframe(site_totals, use_container_width=True, hide_index=True)

            if is_admin:
                st.markdown("---")
                st.subheader("Fuel Level and Days Left to Supply")
                st.caption(
                    "For sites included by the all-cycle filters, this uses the latest recorded supply and "
                    f"recalculates the projection for {date.today():%Y-%m-%d}."
                )
                if total_fuel_projection_df.empty:
                    st.info("No fuel projection is available for the selected records.")
                else:
                    total_projection_metrics = st.columns(4)
                    total_projected_fuel = float(
                        total_fuel_projection_df["Projected Fuel Level (L)"].sum()
                    )
                    total_days_left = total_fuel_projection_df["Days Left to Supply"].dropna()
                    total_minimum_days_left = (
                        float(total_days_left.min()) if not total_days_left.empty else None
                    )
                    total_projection_metrics[0].metric(
                        "Projected Fuel Today (L)", f"{total_projected_fuel:,.2f} L"
                    )
                    total_projection_metrics[1].metric(
                        "Sites Due Within 7 Days", int(total_days_left.le(7).sum())
                    )
                    total_projection_metrics[2].metric(
                        "Minimum Days Left",
                        f"{total_minimum_days_left:.1f}" if total_minimum_days_left is not None else "N/A",
                    )
                    total_projection_metrics[3].metric("Projection Date", date.today().isoformat())
                    total_projection_columns = [
                        "Site ID", "Region", "Cluster", "Zones", "Supply Cycle", "Last Supply Date",
                        "Projection Date", "Days Since Last Supply", "Approved CPD", "CPD Used",
                        "CPD Basis", "Last Recorded Fuel Level (L)", "Projected Fuel Level (L)",
                        "Days Left to Supply", "Estimated Next Supply Date", "Days Until Next",
                        "Supply Alert", "Variance Status",
                    ]
                    st.dataframe(
                        total_fuel_projection_df[
                            [c for c in total_projection_columns if c in total_fuel_projection_df.columns]
                        ],
                        hide_index=True,
                        alt="All-cycle fuel level and days left by site",
                    )
                    st.caption(
                        "Projected fuel level = max(last recorded fuel level − CPD × days since last supply, 0). "
                        "Days left to supply = projected fuel level ÷ CPD."
                    )

                st.markdown("---")
                st.subheader("📋 Admin CPD History — Every Supply")
                st.caption(
                    "One row per supply across all selected cycles, including the calculated CPD, "
                    "approved CPD, variance, variance status and validation status."
                )
                total_cpd_history = prepare_cpd_supply_history(total_filtered)
                if total_cpd_history.empty:
                    st.info("No CPD history is available for the selected records.")
                else:
                    total_history_cycles = [
                        cycle for cycle in cycle_options
                        if cycle in set(total_cpd_history["Supply Cycle"].dropna())
                    ]
                    st.caption(
                        f"{len(total_cpd_history)} supply records across {', '.join(total_history_cycles)}."
                    )
                    st.dataframe(total_cpd_history, hide_index=True, use_container_width=True)

            st.markdown("---")
            st.subheader("📥 Download Complete Supply History")
            st.write(
                "Available to both Admin and Team logins. 'Site Supplies' contains one row per supply "
                "across the selected cycles; 'Cycle Totals' and 'Site Totals (All Cycles)' provide summaries."
            )
            if is_admin:
                st.caption(
                    "Admin downloads also include 'CPD History' with one row per site and a side-by-side "
                    "column block per supply cycle: each block holds that cycle's calculated supply CPDs; "
                    "the average and approved CPD are kept in the latest cycle's block, and the latest "
                    "CPD and variance (flagged above 10 L/day) in the latest two cycles' blocks. These "
                    "follow new cycles automatically. Cycles are never averaged together. "
                    "'Site Supplies' shows each site's total for the row's supply cycle, not its "
                    "all-cycle total. 'Early Resupply (<7 Days)' flags a delivery less than "
                    "7 days after the previous one when that supply left more than 2,000 L and "
                    "either the last two CPDs differ by more than 40 L/day or the tanks held "
                    "less than 250 L before the new supply. "
                    "'CPD Calculation Trace' audits every CPD step by step: previous supply date, "
                    "tank readings, litres consumed, days between supplies and the resulting CPD "
                    "(consumed litres / days) so any figure can be checked against the manual math. "
                    "'Fuel Projection' recalculates fuel and days left for the download date."
                )
            else:
                st.caption(
                    "Team downloads exclude Admin-only CPD, consumption, projection and variance "
                    "fields. 'Early Resupply (<7 Days)' still flags a delivery less than 7 days "
                    "after the previous one when that supply left more than 2,000 L and either "
                    "the last two CPDs swung by more than 40 L/day or the tanks held less than "
                    "250 L before the new supply."
                )

            export_supply_df = prepare_all_cycle_supply_export(total_filtered, is_admin)
            export_total_cpd_history_df = (
                prepare_cpd_history_report(total_filtered) if is_admin else pd.DataFrame()
            )
            export_total_cpd_trace_df = (
                prepare_cpd_trace_report(total_filtered) if is_admin else pd.DataFrame()
            )
            export_total_fuel_projection_df = (
                prepare_fuel_projection_report(total_projection_sites, date.today())
                if is_admin else pd.DataFrame()
            )
            export_early_resupply_df = prepare_early_resupply_report(total_filtered, is_admin)
            output_total = io.BytesIO()
            with pd.ExcelWriter(output_total, engine="openpyxl") as writer:
                export_supply_df.to_excel(writer, index=False, sheet_name="Site Supplies")
                if not cycle_summary.empty:
                    cycle_summary.to_excel(writer, index=False, sheet_name="Cycle Totals")
                if not site_totals.empty:
                    site_totals.to_excel(writer, index=False, sheet_name="Site Totals (All Cycles)")
                export_early_resupply_df.to_excel(
                    writer, index=False, sheet_name="Early Resupply (<7 Days)"
                )
                if is_admin:
                    export_total_cpd_history_df.to_excel(
                        writer, index=False, sheet_name="CPD History"
                    )
                    export_total_cpd_trace_df.to_excel(
                        writer, index=False, sheet_name="CPD Calculation Trace"
                    )
                    export_total_fuel_projection_df.to_excel(
                        writer, index=False, sheet_name="Fuel Projection"
                    )
                total_report_info_items = [
                    "App version", "Report generated", "Date range", "Dashboard scope", "Role",
                    "Litres per MT", "Supply cycle basis", "Early resupply rule",
                ]
                total_report_info_values = [
                    APP_VERSION, datetime.now().strftime("%Y-%m-%d %H:%M"),
                    f"{total_start_date} to {total_end_date}", "All cycles", role, LITRES_PER_MT,
                    "Month in 'Type of supply' (e.g. Oct 3rd Supply)",
                    "A supply <7 days after the previous one, which left >2,000 L, and "
                    "either the last two CPDs differ by >40 L/day or the tank held "
                    "<250 L before supply; listed in 'Early Resupply (<7 Days)'",
                ]
                if is_admin:
                    total_report_info_items.extend([
                        "CPD calculation", "Projection date", "Fuel projection method"
                    ])
                    total_report_info_values.extend([
                        "(previous supply's tank levels after supply - current before-supply "
                        "levels) / days between supplies. The previous supply is the earlier "
                        "delivery in the cycle/type sequence (Oct 2nd after Oct 1st, Nov 1st "
                        "after Oct 2nd, Dec 1st after the last November supply). Clipped at 0 "
                        "and skipped when days <= 0. See 'CPD Calculation Trace' for each step.",
                        date.today().isoformat(),
                        "max(last recorded fuel level - CPD * days since last supply, 0); "
                        "days left = projected fuel level / CPD",
                    ])
                pd.DataFrame({
                    "Item": total_report_info_items,
                    "Value": total_report_info_values,
                }).to_excel(writer, index=False, sheet_name="Report Info")

            st.download_button(
                label="📥 Download All-Cycle Supply Data (.xlsx)",
                data=output_total.getvalue(),
                file_name=f"all_cycle_supplies_{total_start_date}_to_{total_end_date}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )

with validation_tab:
    if is_admin:
        render_cpd_validation_queue()
    else:
        st.info("CPD validation and approval are available to Admin users.")
