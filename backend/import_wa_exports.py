"""Import Sep-Dec 2026 cases from exported WhatsApp ZIP archives into Damage & Loss and Moda Mall.

Reads:
- `D:\\1991\\damage group\\WhatsApp Chat with Damage  lost *.zip`
- `D:\\1991\\damage group\\WhatsApp Chat with Lovin my bag & 1991 group *.zip`

Skips cases already marked TRUE (Solved) in Hazem's Google Sheet (`8/2026`),
imports the 6 still-open (FALSE) Sep 2026 cases plus all missing Sep-Dec 2026 cases,
extracts & resizes up to 2 photos per case, and populates Moda Mall (`workshop_repairs`)
with quotes in BHD, approvals, and status.
"""
from __future__ import annotations

import argparse
import io
import json
import re
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from backend.attribution import normalize_bh_phone
from backend.db import (
    DEFAULT_DB_PATH,
    UPLOADS_DIR,
    clear_sample_data,
    create_case,
    create_workshop_repair,
    init_db,
    list_cases,
    list_workshop_repairs,
)
from backend.parser import parse_random_complaint

EXPORT_DIR = Path(r"D:\1991\damage group")
MIN_DATE = "2026-09-01"

# Exact normalized 8-digit Bahrain phones marked TRUE (Solved) in Google Sheet tab `8/2026`
SOLVED_SHEET_PHONES = {
    "37727758", "36555107", "33414494", "33121332", "66669493",
    "33006033", "66366321", "35638588", "36588875", "33520123",
    "36343621", "37786262", "36111022", "39777972", "36334540",
    "39886363", "38818842", "32211239", "38393199", "33338201",
    "33141213", "36800443", "66662502", "39641667", "33878855",
    "32323851", "66378101", "39892292",
}

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
_MSG_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{2}),\s+(\d{1,2}:\d{2})\s*([AP]M)\s*-\s*([^:]+?):\s*(.*)$")
_IMG_ATTACH_RE = re.compile(r"(IMG-\d{8}-WA\d+\.(?:jpg|jpeg|png|webp))", re.IGNORECASE)
_PHONE_RE = re.compile(r"(?:\+?973[\s\-]?)?([36]\d{3}[\s\-]?\d{4})\b")
_CASE_NUM_RE = re.compile(r"\bcase\s*[=:#\-]?\s*(\d{3})\b", re.IGNORECASE)
_SO_RE = re.compile(r"\b(SO[\s\-]?\d{3,5})\b", re.IGNORECASE)
_NAME_RE = re.compile(r"(?:^|\n)\s*name\s*[=:.\-]?\s*([A-Za-z\u0600-\u06FF][A-Za-z\u0600-\u06FF\s]{1,35})", re.IGNORECASE)

_CLOTHES_KEYWORDS = (
    "dress", "cap", "vest", "duvet", "pillow", "sheet", "thob", "abaya", "baby bed",
    "nest", "prayer mat", "mat", "shirt", "tshirt", "t-shirt", "belt", "ring", "stroller",
    "شنطة", "حقيبة", "فستان", "كبوس", "ثوب", "عباية", "لحاف", "وسادة", "مخدة", "غطاء", "سير", "خاتم",
)
_LOSS_KEYWORDS = ("missing", "lost", "ضايع", "مفقود", "مو موجود", "ما استلم", "ماستلم", "ما استلمنا")


def _norm_digits(s: str) -> str:
    return str(s or "").translate(_AR_DIGITS)


def _extract_phones(text: str) -> list[str]:
    clean = _norm_digits(text)
    out: list[str] = []
    for m in _PHONE_RE.findall(clean):
        p = re.sub(r"\D+", "", m)
        if len(p) == 8 and p[0] in ("3", "6") and p not in out:
            out.append(p)
    return out


def _extract_quote_bhd(text: str) -> float | None:
    norm = _norm_digits(text or "")
    patterns = [
        r"(\d{1,3}(?:\.\d{1,3})?)\s*(?:bd|bhd|dinar|دينار|د\.ب)\b",
        r"(?:cost|quote|price|total|تعويض|بنفت|سعر|تسعيرة)\s*[:=\-]?\s*(\d{1,3}(?:\.\d{1,3})?)",
    ]
    for pat in patterns:
        hits = re.findall(pat, norm, re.IGNORECASE)
        for h in reversed(hits):
            try:
                val = float(h)
            except ValueError:
                continue
            if 0.5 <= val <= 500.0:
                return round(val, 3)
    return None


def _parse_wa_export_zip(zip_path: Path, min_date: str = MIN_DATE) -> list[dict[str, Any]]:
    with zipfile.ZipFile(zip_path, "r") as zf:
        txt_files = [n for n in zf.namelist() if n.lower().endswith(".txt")]
        if not txt_files:
            return []
        raw = zf.read(txt_files[0]).decode("utf-8-sig", errors="replace")

    msgs: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for line in raw.splitlines():
        clean = line.replace("\u202f", " ").replace("\u200e", "").replace("\u200f", "")
        m = _MSG_RE.match(clean)
        if m:
            if cur and cur["date"] >= min_date:
                cur["attachments"] = _IMG_ATTACH_RE.findall(cur["body"])
                msgs.append(cur)
            mo, dy, yr, tm, ap, sender, body = m.groups()
            year = 2000 + int(yr)
            dt_str = f"{year:04d}-{int(mo):02d}-{int(dy):02d}"
            cur = {
                "date": dt_str,
                "time": f"{tm} {ap}",
                "sender": sender.strip(),
                "body": body.strip(),
                "attachments": [],
            }
        elif cur:
            cur["body"] += "\n" + clean
    if cur and cur["date"] >= min_date:
        cur["attachments"] = _IMG_ATTACH_RE.findall(cur["body"])
        msgs.append(cur)
    return msgs


def _save_zip_image(zf: zipfile.ZipFile, znames_lower: dict[str, str], img_name: str, dest_name: str) -> str:
    actual = znames_lower.get(img_name.lower())
    if not actual:
        return ""
    try:
        raw = zf.read(actual)
        with Image.open(io.BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            if max(im.size) > 1000:
                im.thumbnail((1000, 1000), Image.Resampling.LANCZOS)
            UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
            dest = UPLOADS_DIR / dest_name
            im.save(dest, format="JPEG", quality=80, optimize=True)
            return f"uploads/{dest_name}"
    except Exception:
        return ""


def _msg_minutes(msg: dict[str, Any]) -> int:
    try:
        dt = datetime.strptime(f"{msg['date']} {msg['time']}", "%Y-%m-%d %I:%M %p")
        return int(dt.timestamp() // 60)
    except Exception:
        return 0


def _merge_case_text(rec: dict[str, Any], msg: dict[str, Any]) -> None:
    body = msg["body"].strip()
    clean_body = _IMG_ATTACH_RE.sub("", body).replace("(file attached)", "").strip()
    if clean_body and clean_body not in rec["notes_parts"]:
        rec["notes_parts"].append(f"[{msg['date']}] {clean_body[:260]}")
    for att in msg.get("attachments") or []:
        if att not in rec["attachments"]:
            rec["attachments"].append(att)
    if not rec["case_ref"]:
        cm = _CASE_NUM_RE.search(body)
        if cm:
            rec["case_ref"] = f"Case {cm.group(1)}"
    if not rec["phone"]:
        phs = _extract_phones(body)
        if phs:
            rec["phone"] = phs[0]
    if not rec["name"]:
        nm = _NAME_RE.search(body)
        if nm:
            cand_n = nm.group(1).strip()
            if cand_n.lower() not in ("number", "damage", "lost", "missing", "case", "no", "mo"):
                rec["name"] = cand_n
    q = _extract_quote_bhd(body)
    if q is not None and any(k in body.lower() for k in ("تعويض", "بنفت", "compensated", "cost", "fixed", "bd", "bhd", "دينار")):
        rec["cost_bhd"] = max(float(rec.get("cost_bhd") or 0.0), q)


def extract_damage_cases(
    msgs: list[dict[str, Any]],
    zip_path: Path,
    solved_sep_phones: set[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    solved_phones = solved_sep_phones or set()
    records: list[dict[str, Any]] = []
    by_case: dict[str, dict[str, Any]] = {}
    by_phone: dict[str, dict[str, Any]] = {}

    last_rec: dict[str, Any] | None = None
    last_sender = ""
    last_min = -999999

    for msg in msgs:
        body = msg["body"].strip()
        if not body or "waiting for this message" in body.lower():
            continue
        low = body.lower()
        cm = _CASE_NUM_RE.search(body)
        case_key = cm.group(1) if cm else ""
        phs = _extract_phones(body)
        ph_key = phs[0] if phs else ""
        cur_min = _msg_minutes(msg)

        # Match existing incident by explicit Case number or phone
        target: dict[str, Any] | None = None
        if case_key and case_key in by_case:
            target = by_case[case_key]
        elif ph_key and ph_key in by_phone:
            target = by_phone[ph_key]
        elif (
            last_rec is not None
            and msg["sender"] == last_sender
            and abs(cur_min - last_min) <= 10
            and not case_key
            and (
                low.startswith(("name", "mo", "no", "number", "damage", "lost", "missing", "case", "تعويض", "solved", "delivered", "fixed"))
                or msg.get("attachments")
                or (ph_key and not last_rec["phone"])
            )
        ):
            target = last_rec

        if target is None:
            # Start a new record ONLY if it has real case identity (Case NNN or BH phone or strong complaint keyword)
            is_new = bool(case_key or ph_key)
            if not is_new:
                continue
            target = {
                "case_ref": f"Case {case_key}" if case_key else "",
                "case_num": case_key,
                "phone": ph_key,
                "name": "",
                "complaint_date": msg["date"],
                "last_date": msg["date"],
                "notes_parts": [],
                "attachments": [],
                "cost_bhd": 0.0,
            }
            records.append(target)

        _merge_case_text(target, msg)
        target["last_date"] = msg["date"]
        if case_key and case_key not in by_case:
            by_case[case_key] = target
        if target["case_num"] and target["case_num"] not in by_case:
            by_case[target["case_num"]] = target
        if ph_key and ph_key not in by_phone:
            by_phone[ph_key] = target
        if target["phone"] and target["phone"] not in by_phone:
            by_phone[target["phone"]] = target

        last_rec = target
        last_sender = msg["sender"]
        last_min = cur_min

    # Filter out cases already solved (TRUE) in Google Sheet tab 8/2026
    skipped_solved = 0
    final_cases: list[dict[str, Any]] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        znames_lower = {Path(n).name.lower(): n for n in zf.namelist()}
        for idx, rec in enumerate(records, 1):
            if rec["phone"] in solved_phones and rec["complaint_date"] < "2026-10-01":
                skipped_solved += 1
                continue
            joined = "\n".join(rec["notes_parts"])
            low = joined.lower()
            if not rec["name"]:
                parsed_fallback = parse_random_complaint(joined)
                fn = parsed_fallback.get("customer_name") or ""
                rec["name"] = fn if fn and fn not in ("غير محدد", "عميل") else (rec["case_ref"] or rec["phone"] or f"Customer {idx}")

            is_loss = any(k in low for k in _LOSS_KEYWORDS)
            is_clothes = any(k in low for k in _CLOTHES_KEYWORDS)
            issue_type = "loss" if is_loss else "damage"
            item_category = "clothes" if is_clothes else "shoes"

            # Determine status & resolution
            status = "pending"
            resolution_type = "none"
            closed_date: str | None = None
            if any(k in low for k in ("compensated", "تعويض", "بنفت")):
                status = "closed"
                resolution_type = "compensated"
                closed_date = rec["last_date"]
            elif any(k in low for k in ("found already", "not missing", "delivered", "fixed", "solved", "تم التسليم", "تصلح", "ما يستحق تعويض")):
                status = "closed"
                resolution_type = "found" if "found" in low else ("rejected_preexisting" if "ما يستحق" in low else "repaired")
                closed_date = rec["last_date"]
            elif any(k in low for k in ("moda mall", "refix", "مودا مول", "repair")):
                status = "under_repair"

            # Extract up to 2 photos (resized)
            before_img = ""
            after_img = ""
            tag = (rec["case_num"] or rec["phone"] or f"c{idx}")
            atts = rec["attachments"]
            if len(atts) >= 2:
                before_img = _save_zip_image(zf, znames_lower, atts[0], f"waexp_{tag}_before.jpg")
                after_img = _save_zip_image(zf, znames_lower, atts[1], f"waexp_{tag}_after.jpg")
            elif len(atts) == 1:
                after_img = _save_zip_image(zf, znames_lower, atts[0], f"waexp_{tag}_after.jpg")

            # Short item description
            first_meaningful = next(
                (p.split("] ", 1)[-1].replace("\n", " ").strip() for p in rec["notes_parts"] if len(p) > 15),
                "Damage/Loss item",
            )
            final_cases.append(
                {
                    "order_number": rec["case_ref"],
                    "customer_name": rec["name"][:60],
                    "customer_phone": rec["phone"],
                    "complaint_date": rec["complaint_date"],
                    "closed_date": closed_date,
                    "item_category": item_category,
                    "item_description": first_meaningful[:120],
                    "issue_type": issue_type,
                    "fault_source": "pre_existing" if resolution_type == "rejected_preexisting" else ("our_fault" if status == "closed" else "pending_check"),
                    "status": status,
                    "resolution_type": resolution_type,
                    "cost_bhd": round(float(rec.get("cost_bhd") or 0.0), 3),
                    "before_image": before_img,
                    "after_image": after_img,
                    "comments": "\n".join(rec["notes_parts"])[:1200],
                    "raw_input": "\n".join(rec["notes_parts"])[:1200],
                }
            )
    return final_cases, skipped_solved


def extract_moda_mall_items(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract Sep-Dec 2026 Moda Mall (`Lovin my bag`) workshop repair items."""
    items: list[dict[str, Any]] = []
    by_so: dict[str, dict[str, Any]] = {}

    for i, msg in enumerate(msgs):
        body = msg["body"].strip()
        if not body:
            continue
        low = body.lower()
        so_hits = _SO_RE.findall(body)
        so_key = re.sub(r"\s+", "-", so_hits[0].upper()) if so_hits else ""
        if so_key and "-" not in so_key:
            so_key = so_key.replace("SO", "SO-")
        quote = _extract_quote_bhd(body)

        is_interesting = bool(so_key or (quote is not None and any(k in low for k in ("cost", "restoration", "tax", "bd", "bhd", "shoes", "bag", "boot", "sandal", "heel", "repair", "paint", "glue"))))
        if not is_interesting:
            continue

        target = by_so.get(so_key) if so_key else None
        if target is None:
            # Build snippet for description
            clean_txt = _IMG_ATTACH_RE.sub("", body).replace("(file attached)", "").strip()
            first_line = next(
                (ln.strip() for ln in clean_txt.splitlines() if ln.strip() and not ln.lower().startswith(("good morning", "good afternoon", "hello", "hi "))),
                clean_txt[:80],
            )
            item_title = first_line[:90] if first_line else (so_key or "Moda Mall Item")
            target = {
                "order_number": so_key,
                "customer_name": so_key or item_title[:45],
                "customer_phone": (_extract_phones(body) or [""])[0],
                "item_description": item_title,
                "issue_summary": clean_txt.replace("\n", " ")[:180],
                "arrived_date": msg["date"],
                "quote_bhd": quote,
                "approval_status": "pending_approval" if quote is not None else "pending_quote",
                "status": "at_workshop",
                "exited_date": "",
                "notes_parts": [f"[{msg['date']}] {clean_txt[:220]}"],
            }
            items.append(target)
            if so_key:
                by_so[so_key] = target
        else:
            if quote is not None and target["quote_bhd"] is None:
                target["quote_bhd"] = quote
                if target["approval_status"] == "pending_quote":
                    target["approval_status"] = "pending_approval"
            clean_txt = _IMG_ATTACH_RE.sub("", body).replace("(file attached)", "").strip()
            target["notes_parts"].append(f"[{msg['date']}] {clean_txt[:180]}")

        # Look ahead at next 6 messages (up to 48h) for Hazem/Mustafa approval or ready/collection status
        cur_min = _msg_minutes(msg)
        for nxt in msgs[i + 1 : i + 7]:
            if abs(_msg_minutes(nxt) - cur_min) > 48 * 60:
                break
            nb = nxt["body"].strip()
            nlow = nb.lower()
            if so_key and _SO_RE.search(nb) and so_key not in re.sub(r"\s+", "-", nb.upper()):
                continue
            if any(w in nlow for w in ("approved", "proceed", "go ahead", "موافق")):
                target["approval_status"] = "approved"
                if target["status"] == "at_workshop":
                    target["status"] = "in_repair"
                target["notes_parts"].append(f"[{nxt['date']}] {nxt['sender']}: {nb[:80]}")
            elif any(w in nlow for w in ("reject", "cancel", "don't fix", "do not fix", "مرفوض")):
                target["approval_status"] = "rejected"
                target["status"] = "cancelled"
                target["notes_parts"].append(f"[{nxt['date']}] {nxt['sender']}: {nb[:80]}")
            elif any(w in nlow for w in ("ready for collection", "ready to collect", "item is ready", "ready")):
                if target["status"] != "exited":
                    target["status"] = "ready_pickup"
                target["notes_parts"].append(f"[{nxt['date']}] {nb[:80]}")
            elif any(w in nlow for w in ("collected", "picked up", "delivered")):
                target["status"] = "exited"
                target["exited_date"] = nxt["date"]
                target["notes_parts"].append(f"[{nxt['date']}] {nb[:80]}")

    out: list[dict[str, Any]] = []
    for it in items:
        out.append(
            {
                "order_number": it["order_number"],
                "customer_name": it["customer_name"][:60],
                "customer_phone": it["customer_phone"],
                "item_description": it["item_description"][:140],
                "issue_summary": it["issue_summary"][:200],
                "arrived_date": it["arrived_date"],
                "quote_bhd": it["quote_bhd"],
                "approval_status": it["approval_status"],
                "status": it["status"],
                "exited_date": it["exited_date"],
                "notes": "\n".join(it["notes_parts"][:6])[:600],
            }
        )
    return out


def run_import(dry_run: bool = False) -> dict[str, Any]:
    init_db()
    dmg_zips = [p for p in EXPORT_DIR.glob("*.zip") if "damage" in p.name.lower()]
    lmb_zips = [p for p in EXPORT_DIR.glob("*.zip") if "lovin" in p.name.lower() or "bag" in p.name.lower()]
    if not dmg_zips or not lmb_zips:
        raise FileNotFoundError(f"Expected Damage & Lovin my bag ZIPs inside {EXPORT_DIR}")

    dmg_msgs = _parse_wa_export_zip(dmg_zips[0], min_date=MIN_DATE)
    lmb_msgs = _parse_wa_export_zip(lmb_zips[0], min_date=MIN_DATE)

    dmg_cases, skipped_solved = extract_damage_cases(dmg_msgs, dmg_zips[0], solved_sep_phones=SOLVED_SHEET_PHONES)
    moda_items = extract_moda_mall_items(lmb_msgs)

    result: dict[str, Any] = {
        "dry_run": dry_run,
        "skipped_sheet_solved": skipped_solved,
        "extracted_damage_cases": len(dmg_cases),
        "damage_by_month": dict(sorted(Counter(c["complaint_date"][:7] for c in dmg_cases).items())),
        "damage_by_status": dict(Counter(c["status"] for c in dmg_cases)),
        "damage_with_photos": sum(1 for c in dmg_cases if c["before_image"] or c["after_image"]),
        "extracted_moda_items": len(moda_items),
        "moda_by_month": dict(sorted(Counter(m["arrived_date"][:7] for m in moda_items).items())),
        "moda_by_approval": dict(Counter(m["approval_status"] for m in moda_items)),
        "moda_by_status": dict(Counter(m["status"] for m in moda_items)),
        "moda_with_quote": sum(1 for m in moda_items if m["quote_bhd"] is not None),
        "inserted_damage": 0,
        "inserted_moda": 0,
    }

    if not dry_run:
        clear_sample_data(db_path=DEFAULT_DB_PATH)
        existing_cases = list_cases({"statuses": "all"}, db_path=DEFAULT_DB_PATH).get("cases") or []
        ex_dmg_keys = {
            (str(c.get("order_number") or "").lower(), normalize_bh_phone(c.get("customer_phone", "")), c.get("complaint_date"))
            for c in existing_cases
        }
        ex_dmg_refs = {str(c.get("order_number") or "").lower() for c in existing_cases if c.get("order_number")}

        for c in dmg_cases:
            k = (c["order_number"].lower(), normalize_bh_phone(c["customer_phone"]), c["complaint_date"])
            if k in ex_dmg_keys or (c["order_number"] and c["order_number"].lower() in ex_dmg_refs):
                continue
            create_case(c, db_path=DEFAULT_DB_PATH)
            ex_dmg_keys.add(k)
            if c["order_number"]:
                ex_dmg_refs.add(c["order_number"].lower())
            result["inserted_damage"] += 1

        existing_mm = list_workshop_repairs({"status": "all"}, db_path=DEFAULT_DB_PATH).get("items") or []
        ex_mm_keys = {
            (str(m.get("order_number") or "").lower(), m.get("arrived_date"), str(m.get("item_description") or "")[:30].lower())
            for m in existing_mm
        }
        for m in moda_items:
            k = (m["order_number"].lower(), m["arrived_date"], m["item_description"][:30].lower())
            if k in ex_mm_keys:
                continue
            create_workshop_repair(m, db_path=DEFAULT_DB_PATH)
            ex_mm_keys.add(k)
            result["inserted_moda"] += 1

    return result


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    print(json.dumps(run_import(dry_run=args.dry_run), ensure_ascii=False, indent=2))
