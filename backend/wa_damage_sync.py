"""Preview & Sync WhatsApp `damaged_and_lost`, `before`, and `loving my bag` (Moda Mall) groups.

Cross-matches:
- `damaged_and_lost` -> Damage & Loss cases
- `before` / `shoes before` -> Missing Before-Wash photos
- `loving my bag` (Moda Mall workshop) -> Repair quotes (BHD), approval, arrived/exited dates
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.attribution import normalize_bh_phone
from backend.db import create_case, create_workshop_repair, list_cases, list_workshop_repairs
from backend.parser import parse_random_complaint
from backend.wa_bridge_client import wa_bridge_get_messages, wa_bridge_list_groups

DAMAGE_GROUP_HINTS = ["damaged_and_lost", "damage_and_lost", "damage and lost", "damaged", "damage", "lost", "تلف", "فقدان"]
BEFORE_GROUP_HINTS = ["shoes before", "before wash", "before", "قبل الغسيل", "قبل"]
MODA_GROUP_HINTS = ["loving my bag", "love my bag", "lovin my bag", "moda mall", "مودا مول", "الورشة"]
COMPENSATION_GROUP_HINTS = ["compensation", "تعويض", "تعويضات"]
COMPLAINTS_GROUP_HINTS = ["complains", "complaints", "complain", "شكاوي", "شكاوى"]
HAZEM_CHAT_PHONE = "66988803"

_TRIVIAL_CHATTER = {
    "ok", "okay", "done", "noted", "thanks", "thank you",
    "تم", "تمام", "اوكي", "أوكي", "مشكور", "يعطيك العافية", "إن شاء الله", "ان شاء الله",
}
_SHOE_BRAND_WORDS = (
    "nike", "adidas", "puma", "jordan", "yeezy", "dunk", "new balance", "gucci", "dior",
    "balenciaga", "prada", "lv", "louis vuitton", "hermes", "chanel", "asics", "vans", "converse",
    "golden goose", "on running", "hoka", "timberland", "valentino", "fendi", "loro piana",
    "نايك", "أديداس", "اديداس", "بوما", "جوردان", "جوتي", "كوتشي", "شنطة", "حقيبة",
)

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def _norm_digits(text: str) -> str:
    return str(text or "").translate(_AR_DIGITS)


def _find_group_name(groups: list[dict[str, Any]], hints: list[str]) -> str:
    if not groups:
        return ""
    for hint in hints:
        hl = hint.strip().lower()
        if not hl:
            continue
        for g in groups:
            gname = str(g.get("name") or "")
            if gname.lower() == hl:
                return gname
        for g in groups:
            gname = str(g.get("name") or "")
            if hl in gname.lower():
                return gname
    return ""


def _parse_ts(ts_str: str | None) -> datetime | None:
    if not ts_str:
        return None
    s = str(ts_str).strip()
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _extract_order_digits(order_no: str) -> str:
    d = re.sub(r"\D+", "", _norm_digits(str(order_no or "")))
    return d if len(d) >= 4 else ""


def _extract_quote_bhd(text: str) -> float | None:
    """Extract a repair quote price in BHD from Arabic/English workshop messages."""
    norm = _norm_digits(text or "")
    patterns = [
        r"(?:quote|price|cost|total|fee|amount|تسعيرة|التسعيرة|سعر|السعر|تكلفة|التكلفة|بـ)\s*[:=\-]?\s*(\d{1,3}(?:\.\d{1,3})?)",
        r"(\d{1,3}(?:\.\d{1,3})?)\s*(?:bhd|bd|dinar|دينار|د\.ب|د\.ب\.)",
    ]
    for pat in patterns:
        matches = re.findall(pat, norm, re.IGNORECASE)
        for m in reversed(matches):
            try:
                val = float(m)
            except ValueError:
                continue
            if 0.5 <= val <= 500.0:
                return round(val, 3)
    return None


def _detect_workshop_signals(texts: list[str]) -> dict[str, Any]:
    """Detect quote (BHD), approval status, and workshop status from one or more workshop messages."""
    joined = "\n".join(str(t or "") for t in texts if str(t or "").strip())
    low = joined.lower()

    quote_bhd: float | None = None
    for t in texts:
        q = _extract_quote_bhd(t)
        if q is not None:
            quote_bhd = q

    approve_terms = ("approved", "approve", "proceed", "go ahead", "موافق", "موافقة", "صلحوه", "توكل", "اعتمد")
    reject_terms = ("rejected", "reject", "don't fix", "do not fix", "cancel", "مرفوض", "لا تصلح", "الغاء", "إلغاء", "رجعه")
    exit_terms = ("picked up", "collected", "delivered", "exited", "استلمناه", "تم الاستلام", "خلص وطلع", "طلع")
    ready_terms = ("ready", "finished", "done", "جاهز", "خلص")

    if any(w in low for w in reject_terms):
        approval = "rejected"
    elif any(w in low for w in approve_terms):
        approval = "approved"
    elif quote_bhd is not None:
        approval = "pending_approval"
    else:
        approval = "pending_quote"

    is_exited = any(w in low for w in exit_terms)
    is_ready = any(w in low for w in ready_terms)
    if is_exited:
        st = "exited"
    elif is_ready:
        st = "ready_pickup"
    elif approval == "approved":
        st = "in_repair"
    elif approval == "rejected":
        st = "cancelled"
    else:
        st = "at_workshop"

    return {
        "quote_bhd": quote_bhd,
        "approval_status": approval,
        "status": st,
        "is_exited": is_exited,
    }


def _is_candidate_message(msg: dict[str, Any]) -> bool:
    txt = str(msg.get("text") or "").strip()
    low = txt.lower()
    if low in _TRIVIAL_CHATTER:
        return False
    has_img = msg.get("media_type") == "image" or bool(msg.get("image_path"))
    if has_img and len(txt) >= 3:
        return True
    if has_img and not txt:
        return False
    norm = _norm_digits(txt)
    if re.search(r"\b\d{7,8}\b", norm):
        return True
    if re.search(r"(?:ord|order|طلب|فاتورة|#|رقم)\s*[:#\-]?\s*\d{3,}", norm, re.IGNORECASE):
        return True
    if any(w in low for w in _SHOE_BRAND_WORDS):
        return True
    if any(w in low for w in ("تلف", "فقدان", "ضايع", "انشق", "اخترب", "مصبوغ", "damage", "lost", "refix", "missing", "stain", "torn")):
        return True
    return len(txt) >= 25


def _is_moda_candidate_message(msg: dict[str, Any]) -> bool:
    txt = str(msg.get("text") or "").strip()
    low = txt.lower()
    if low in _TRIVIAL_CHATTER or len(txt) < 4:
        return False
    if _extract_quote_bhd(txt) is not None:
        return True
    return _is_candidate_message(msg)


def _find_adjacent_image(msg: dict[str, Any], all_msgs: list[dict[str, Any]]) -> str:
    if msg.get("image_path"):
        return str(msg["image_path"])
    base_ts = _parse_ts(msg.get("timestamp"))
    sender = str(msg.get("sender_phone") or msg.get("sender_jid") or "")
    if not base_ts:
        return ""
    for other in all_msgs:
        if other.get("id") == msg.get("id"):
            continue
        if not other.get("image_path"):
            continue
        if sender and str(other.get("sender_phone") or other.get("sender_jid") or "") != sender:
            continue
        ots = _parse_ts(other.get("timestamp"))
        if ots and abs((ots - base_ts).total_seconds()) <= 180:
            return str(other["image_path"])
    return ""


def _msg_matches_candidate(cand: dict[str, Any], msg: dict[str, Any], max_days: int = 21) -> tuple[int, list[str]]:
    txt = str(msg.get("text") or "")
    norm_digits = re.sub(r"\D+", "", _norm_digits(txt))
    low = txt.lower()
    msg_phone = normalize_bh_phone(str(msg.get("sender_phone") or ""))

    order_digits = _extract_order_digits(cand.get("order_number", ""))
    phone8 = normalize_bh_phone(str(cand.get("customer_phone") or ""))
    cname = str(cand.get("customer_name") or "").strip().lower()
    item_low = str(cand.get("item_description") or "").lower()
    brand_hits = [b for b in _SHOE_BRAND_WORDS if len(b) >= 4 and b in item_low]

    score = 0
    reasons: list[str] = []
    if order_digits and order_digits in norm_digits:
        score += 10
        reasons.append(f"Order #{order_digits}")
    if phone8 and len(phone8) >= 7 and (phone8 in norm_digits or msg_phone == phone8):
        score += 9
        reasons.append(f"Phone {phone8}")
    if cname and len(cname) >= 4 and cname not in ("عميل", "customer", "غير محدد", "عميل من الجروب") and cname in low:
        score += 5
        reasons.append(f"Name {cname}")
    if brand_hits and any(bh in low for bh in brand_hits):
        score += 3
        reasons.append("Brand match")

    if score <= 0:
        return 0, []

    cand_dt = _parse_ts(cand.get("complaint_date"))
    mts = _parse_ts(msg.get("timestamp"))
    if cand_dt and mts:
        delta_days = abs((cand_dt.date() - mts.date()).days)
        if delta_days > max_days and score < 9:
            return 0, []
        if delta_days <= 7:
            score += 1
    return score, reasons


def _search_before_group(
    candidate: dict[str, Any],
    before_msgs: list[dict[str, Any]],
) -> tuple[str, str]:
    """Search the `before` group for a matching Before-Wash photo by order#, phone, or brand/name."""
    if not before_msgs:
        return "", "لم يتم العثور على رسائل في جروب before"

    best_score = 0
    best_msg: dict[str, Any] | None = None
    best_reason = ""
    for bm in before_msgs:
        score, reasons = _msg_matches_candidate(candidate, bm, max_days=21)
        if score <= 0:
            continue
        if bm.get("image_path"):
            score += 2
        elif bm.get("media_type") == "image":
            score += 1
        if score > best_score:
            best_score = score
            best_msg = bm
            best_reason = " + ".join(reasons)

    if not best_msg:
        return "", "⚠️ لم يتم العثور على صورة قبل الغسيل في جروب before"

    bdate = str(best_msg.get("timestamp") or "")[:10]
    img_path = str(best_msg.get("image_path") or "")
    if img_path:
        return img_path, f"✓ تم العثور على صورة من جروب before ({bdate} — {best_reason})"
    if best_msg.get("media_type") == "image":
        return "", f"تم العثور على رسالة بصورة في جروب before ({bdate} — {best_reason}) لكن الصورة لم تُحمّل محلياً"
    return "", f"تم العثور على إشارة في جروب before ({bdate} — {best_reason}) بدون صورة"


def _match_loving_my_bag(
    candidate: dict[str, Any],
    moda_msgs: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Find matching messages for a case in `loving my bag` and extract quote, approval, and status."""
    matched: list[tuple[dict[str, Any], int, list[str]]] = []
    for mm in moda_msgs:
        sc, reasons = _msg_matches_candidate(candidate, mm, max_days=21)
        if sc >= 3:
            matched.append((mm, sc, reasons))
    if not matched:
        return None
    matched.sort(key=lambda t: str(t[0].get("timestamp") or ""))
    texts = [str(m.get("text") or "") for m, _, _ in matched]
    sigs = _detect_workshop_signals(texts)
    arrived_date = str(matched[0][0].get("timestamp") or "")[:10] or candidate.get("complaint_date")
    last_date = str(matched[-1][0].get("timestamp") or "")[:10]
    exited_date = last_date if sigs["is_exited"] else ""
    note_summary = " | ".join(t.replace("\n", " ")[:120] for t in texts[-2:])
    return {
        "matched_msg_ids": [str(m.get("id") or "") for m, _, _ in matched if m.get("id")],
        "arrived_date": arrived_date,
        "quote_bhd": sigs["quote_bhd"],
        "approval_status": sigs["approval_status"],
        "status": sigs["status"],
        "exited_date": exited_date,
        "notes": f"[loving my bag] {note_summary}".strip()[:400],
    }


def _case_already_exists(candidate: dict[str, Any], existing_cases: list[dict[str, Any]]) -> str:
    ord_d = _extract_order_digits(candidate.get("order_number", ""))
    ph8 = normalize_bh_phone(str(candidate.get("customer_phone") or ""))
    cdate = str(candidate.get("complaint_date") or "")[:10]
    cdt = _parse_ts(cdate)

    for ex in existing_cases:
        ex_ord = _extract_order_digits(ex.get("order_number", ""))
        if ord_d and ex_ord and ord_d == ex_ord:
            return str(ex.get("case_number") or "exists")
        ex_ph = normalize_bh_phone(str(ex.get("customer_phone") or ""))
        if ph8 and ex_ph and ph8 == ex_ph:
            edt = _parse_ts(str(ex.get("complaint_date") or "")[:10])
            if not cdt or not edt or abs((cdt.date() - edt.date()).days) <= 7:
                return str(ex.get("case_number") or "exists")
    return ""


def _workshop_already_exists(item: dict[str, Any], existing_items: list[dict[str, Any]]) -> str:
    ord_d = _extract_order_digits(item.get("order_number", ""))
    case_no = str(item.get("case_number") or "").strip().upper()
    ph8 = normalize_bh_phone(str(item.get("customer_phone") or ""))
    adate = str(item.get("arrived_date") or "")[:10]
    adt = _parse_ts(adate)

    for ex in existing_items:
        ex_ord = _extract_order_digits(ex.get("order_number", ""))
        if ord_d and ex_ord and ord_d == ex_ord:
            return str(ex.get("repair_code") or "exists")
        ex_case = str(ex.get("case_number") or "").strip().upper()
        if case_no and ex_case and case_no == ex_case:
            return str(ex.get("repair_code") or "exists")
        ex_ph = normalize_bh_phone(str(ex.get("customer_phone") or ""))
        if ph8 and ex_ph and ph8 == ex_ph:
            edt = _parse_ts(str(ex.get("arrived_date") or "")[:10])
            if not adt or not edt or abs((adt.date() - edt.date()).days) <= 7:
                return str(ex.get("repair_code") or "exists")
    return ""


def build_wa_damage_sync_preview(
    days: int = 35,
    damage_group_hint: str = "",
    before_group_hint: str = "",
    moda_group_hint: str = "",
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Scan WhatsApp `damaged_and_lost`, `before`, and `loving my bag` (Moda Mall) groups
    and return a preview for BOTH `Damage & Loss` AND `Moda Mall` tabs without modifying DB.
    """
    grp_res = wa_bridge_list_groups()
    if not grp_res.get("ok") and not grp_res.get("groups"):
        return {
            "ok": False,
            "error": grp_res.get("error") or "WhatsApp Web bridge is not connected.",
        }
    groups = grp_res.get("groups") or []

    dmg_hints = ([damage_group_hint.strip()] if damage_group_hint.strip() else []) + DAMAGE_GROUP_HINTS
    bef_hints = ([before_group_hint.strip()] if before_group_hint.strip() else []) + BEFORE_GROUP_HINTS
    moda_hints = ([moda_group_hint.strip()] if moda_group_hint.strip() else []) + MODA_GROUP_HINTS

    damage_group = _find_group_name(groups, dmg_hints)
    before_group = _find_group_name(groups, bef_hints)
    moda_group = _find_group_name(groups, moda_hints)
    if not damage_group and not moda_group:
        return {
            "ok": False,
            "error": "لم يتم العثور على جروب damaged_and_lost أو loving my bag في جروبات الواتساب المربوطة.",
            "available_groups": [g.get("name") for g in groups[:20]],
        }

    scan_days = max(1, int(days or 35))
    dmg_msgs = (
        wa_bridge_get_messages(group=damage_group, limit=180, days=scan_days).get("messages") or []
        if damage_group
        else []
    )
    bef_msgs = (
        wa_bridge_get_messages(group=before_group, limit=180, days=scan_days + 14).get("messages") or []
        if before_group
        else []
    )
    moda_msgs = (
        wa_bridge_get_messages(group=moda_group, limit=180, days=scan_days).get("messages") or []
        if moda_group
        else []
    )
    hazem_msgs = (
        wa_bridge_get_messages(phone=HAZEM_CHAT_PHONE, limit=150, days=scan_days).get("messages") or []
    )

    existing_cases = list_cases({"statuses": "all"}, db_path=db_path).get("cases") or []
    existing_moda = list_workshop_repairs({"status": "all"}, db_path=db_path).get("items") or []

    new_candidates: list[dict[str, Any]] = []
    existing_matches: list[dict[str, Any]] = []
    moda_candidates: list[dict[str, Any]] = []
    used_moda_msg_ids: set[str] = set()
    seen_dmg_keys: set[str] = set()
    seen_moda_keys: set[str] = set()

    for m in dmg_msgs:
        if not _is_candidate_message(m):
            continue
        txt = str(m.get("text") or "").strip()
        parsed = parse_random_complaint(txt or "حالة تلف/فقدان من جروب الواتساب")
        msg_date = str(m.get("timestamp") or "")[:10]
        if msg_date and len(msg_date) == 10:
            parsed["complaint_date"] = msg_date

        dedup_key = (
            _extract_order_digits(parsed.get("order_number", ""))
            or normalize_bh_phone(parsed.get("customer_phone", ""))
            or txt[:40].lower()
        )
        if dedup_key and dedup_key in seen_dmg_keys:
            continue
        if dedup_key:
            seen_dmg_keys.add(dedup_key)

        after_img = _find_adjacent_image(m, dmg_msgs)
        cand: dict[str, Any] = {
            "source_msg_id": m.get("id"),
            "customer_name": parsed.get("customer_name") or "عميل من الجروب",
            "customer_phone": parsed.get("customer_phone") or "",
            "order_number": parsed.get("order_number") or "",
            "item_description": parsed.get("item_description") or "",
            "issue_type": parsed.get("issue_type") or "damage",
            "item_category": parsed.get("item_category") or "shoes",
            "complaint_date": parsed.get("complaint_date") or datetime.now().strftime("%Y-%m-%d"),
            "comments": txt[:500] or parsed.get("comments") or "",
            "raw_input": txt[:1000],
            "after_image": after_img,
            "before_image": "",
            "before_match_note": "",
        }

        existing_num = _case_already_exists(cand, existing_cases)
        if existing_num:
            cand["existing_case_number"] = existing_num
            existing_matches.append(cand)
        else:
            b_img, b_note = _search_before_group(cand, bef_msgs)
            cand["before_image"] = b_img
            cand["before_match_note"] = b_note
            new_candidates.append(cand)

        # Cross-match against `loving my bag` for Moda Mall tab
        lmb = _match_loving_my_bag(cand, moda_msgs) if moda_msgs else None
        if lmb:
            used_moda_msg_ids.update(lmb["matched_msg_ids"])
        moda_entry: dict[str, Any] = {
            "customer_name": cand["customer_name"],
            "customer_phone": cand["customer_phone"],
            "order_number": cand["order_number"],
            "case_number": existing_num or "",
            "item_description": cand["item_description"],
            "issue_summary": cand["comments"][:160],
            "arrived_date": (lmb or {}).get("arrived_date") or cand["complaint_date"],
            "quote_bhd": (lmb or {}).get("quote_bhd"),
            "approval_status": (lmb or {}).get("approval_status") or "pending_quote",
            "status": (lmb or {}).get("status") or "at_workshop",
            "exited_date": (lmb or {}).get("exited_date") or "",
            "notes": (lmb or {}).get("notes") or "[from damaged_and_lost]",
        }
        if not _workshop_already_exists(moda_entry, existing_moda):
            mkey = (
                _extract_order_digits(moda_entry["order_number"])
                or normalize_bh_phone(moda_entry["customer_phone"])
                or moda_entry["customer_name"].lower()
            )
            if not mkey or mkey not in seen_moda_keys:
                if mkey:
                    seen_moda_keys.add(mkey)
                moda_candidates.append(moda_entry)

    # Merge/enrich with Hazem's personal chat (66988803 / حازم) — richer descriptions, never duplicate!
    for hm in hazem_msgs:
        if not _is_candidate_message(hm):
            continue
        htxt = str(hm.get("text") or "").strip()
        hparsed = parse_random_complaint(htxt or "حالة من شات حازم")
        hdate = str(hm.get("timestamp") or "")[:10]
        if hdate and len(hdate) == 10:
            hparsed["complaint_date"] = hdate
        h_ord = _extract_order_digits(hparsed.get("order_number", ""))
        h_ph = normalize_bh_phone(hparsed.get("customer_phone", ""))
        h_after = _find_adjacent_image(hm, hazem_msgs)

        # 1) Match against already-collected new_candidates and enrich with Hazem's extra details
        matched_new = None
        for nc in new_candidates:
            nc_ord = _extract_order_digits(nc.get("order_number", ""))
            nc_ph = normalize_bh_phone(nc.get("customer_phone", ""))
            if (h_ord and nc_ord and h_ord == nc_ord) or (h_ph and nc_ph and h_ph == nc_ph):
                matched_new = nc
                break
        if matched_new is not None:
            if htxt and htxt not in str(matched_new.get("comments") or ""):
                matched_new["comments"] = f"{matched_new['comments']}\n[وصف حازم]: {htxt}".strip()[:800]
            if not matched_new.get("after_image") and h_after:
                matched_new["after_image"] = h_after
            if len(str(hparsed.get("item_description") or "")) > len(str(matched_new.get("item_description") or "")):
                matched_new["item_description"] = hparsed["item_description"]
            if matched_new.get("customer_name") in ("عميل من الجروب", "", None) and hparsed.get("customer_name"):
                matched_new["customer_name"] = hparsed["customer_name"]
            for mc in moda_candidates:
                mc_ord = _extract_order_digits(mc.get("order_number", ""))
                mc_ph = normalize_bh_phone(mc.get("customer_phone", ""))
                if (h_ord and mc_ord and h_ord == mc_ord) or (h_ph and mc_ph and h_ph == mc_ph):
                    mc["issue_summary"] = str(matched_new["comments"])[:180]
                    break
            continue

        # 2) Skip if already saved in DB
        h_cand: dict[str, Any] = {
            "source_msg_id": hm.get("id"),
            "customer_name": hparsed.get("customer_name") or "عميل (من شات حازم)",
            "customer_phone": hparsed.get("customer_phone") or "",
            "order_number": hparsed.get("order_number") or "",
            "item_description": hparsed.get("item_description") or "",
            "issue_type": hparsed.get("issue_type") or "damage",
            "item_category": hparsed.get("item_category") or "shoes",
            "complaint_date": hparsed.get("complaint_date") or datetime.now().strftime("%Y-%m-%d"),
            "comments": f"[شات حازم] {htxt}"[:500],
            "raw_input": htxt[:1000],
            "after_image": h_after,
            "before_image": "",
            "before_match_note": "",
        }
        existing_num = _case_already_exists(h_cand, existing_cases)
        if existing_num:
            continue

        h_dedup = h_ord or h_ph or htxt[:40].lower()
        if h_dedup and h_dedup in seen_dmg_keys:
            continue
        if h_dedup:
            seen_dmg_keys.add(h_dedup)

        b_img, b_note = _search_before_group(h_cand, bef_msgs)
        h_cand["before_image"] = b_img
        h_cand["before_match_note"] = b_note
        new_candidates.append(h_cand)

        lmb = _match_loving_my_bag(h_cand, moda_msgs) if moda_msgs else None
        if lmb:
            used_moda_msg_ids.update(lmb["matched_msg_ids"])
        moda_entry = {
            "customer_name": h_cand["customer_name"],
            "customer_phone": h_cand["customer_phone"],
            "order_number": h_cand["order_number"],
            "case_number": "",
            "item_description": h_cand["item_description"],
            "issue_summary": h_cand["comments"][:160],
            "arrived_date": (lmb or {}).get("arrived_date") or h_cand["complaint_date"],
            "quote_bhd": (lmb or {}).get("quote_bhd"),
            "approval_status": (lmb or {}).get("approval_status") or "pending_quote",
            "status": (lmb or {}).get("status") or "at_workshop",
            "exited_date": (lmb or {}).get("exited_date") or "",
            "notes": (lmb or {}).get("notes") or "[from Hazem chat]",
        }
        if not _workshop_already_exists(moda_entry, existing_moda):
            mkey = h_ord or h_ph or moda_entry["customer_name"].lower()
            if not mkey or mkey not in seen_moda_keys:
                if mkey:
                    seen_moda_keys.add(mkey)
                moda_candidates.append(moda_entry)

    # Also capture standalone repair items posted only in `loving my bag`
    for mm in moda_msgs:
        if str(mm.get("id") or "") in used_moda_msg_ids:
            continue
        if not _is_moda_candidate_message(mm):
            continue
        txt = str(mm.get("text") or "").strip()
        parsed = parse_random_complaint(txt)
        sigs = _detect_workshop_signals([txt])
        mdate = str(mm.get("timestamp") or "")[:10] or datetime.now().strftime("%Y-%m-%d")
        moda_entry = {
            "customer_name": parsed.get("customer_name") or "عميل مودا مول",
            "customer_phone": parsed.get("customer_phone") or "",
            "order_number": parsed.get("order_number") or "",
            "case_number": "",
            "item_description": parsed.get("item_description") or txt[:100],
            "issue_summary": txt[:160],
            "arrived_date": mdate,
            "quote_bhd": sigs["quote_bhd"],
            "approval_status": sigs["approval_status"],
            "status": sigs["status"],
            "exited_date": mdate if sigs["is_exited"] else "",
            "notes": f"[loving my bag] {txt[:300]}",
        }
        if _workshop_already_exists(moda_entry, existing_moda):
            continue
        mkey = (
            _extract_order_digits(moda_entry["order_number"])
            or normalize_bh_phone(moda_entry["customer_phone"])
            or txt[:40].lower()
        )
        if mkey and mkey in seen_moda_keys:
            continue
        if mkey:
            seen_moda_keys.add(mkey)
        moda_candidates.append(moda_entry)

    return {
        "ok": True,
        "damage_group": damage_group,
        "before_group": before_group,
        "moda_group": moda_group,
        "days": scan_days,
        "scanned_damage_msgs": len(dmg_msgs),
        "scanned_before_msgs": len(bef_msgs),
        "scanned_moda_msgs": len(moda_msgs),
        "scanned_hazem_msgs": len(hazem_msgs),
        "new_candidates": new_candidates,
        "existing_matches": existing_matches,
        "moda_candidates": moda_candidates,
        "total_candidates": len(new_candidates) + len(existing_matches),
    }


def apply_wa_damage_sync(
    candidates: list[dict[str, Any]],
    moda_candidates: list[dict[str, Any]] | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Create approved Damage & Loss cases AND Moda Mall workshop entries."""
    created_cases: list[dict[str, Any]] = []
    case_by_order: dict[str, str] = {}
    case_by_phone: dict[str, str] = {}

    for cand in candidates or []:
        payload = {
            "customer_name": cand.get("customer_name") or "عميل من الجروب",
            "customer_phone": cand.get("customer_phone") or "",
            "order_number": cand.get("order_number") or "",
            "item_description": cand.get("item_description") or "",
            "issue_type": cand.get("issue_type") or "damage",
            "item_category": cand.get("item_category") or "shoes",
            "complaint_date": cand.get("complaint_date") or datetime.now().strftime("%Y-%m-%d"),
            "comments": cand.get("comments") or "",
            "raw_input": cand.get("raw_input") or "",
            "after_image": cand.get("after_image") or "",
            "before_image": cand.get("before_image") or "",
        }
        if cand.get("before_match_note"):
            payload["comments"] = f"{payload['comments']}\n[Before Group]: {cand['before_match_note']}".strip()
        created = create_case(payload, db_path=db_path)
        created_cases.append(created)
        ord_d = _extract_order_digits(created.get("order_number", ""))
        ph8 = normalize_bh_phone(created.get("customer_phone", ""))
        if ord_d:
            case_by_order[ord_d] = created["case_number"]
        if ph8:
            case_by_phone[ph8] = created["case_number"]

    created_moda: list[dict[str, Any]] = []
    for mc in moda_candidates or []:
        m_payload = dict(mc)
        if not m_payload.get("case_number"):
            ord_d = _extract_order_digits(m_payload.get("order_number", ""))
            ph8 = normalize_bh_phone(m_payload.get("customer_phone", ""))
            if ord_d and ord_d in case_by_order:
                m_payload["case_number"] = case_by_order[ord_d]
            elif ph8 and ph8 in case_by_phone:
                m_payload["case_number"] = case_by_phone[ph8]
        created_moda.append(create_workshop_repair(m_payload, db_path=db_path))

    return {
        "ok": True,
        "created_count": len(created_cases),
        "created_cases": created_cases,
        "created_moda_count": len(created_moda),
        "created_moda_items": created_moda,
    }
