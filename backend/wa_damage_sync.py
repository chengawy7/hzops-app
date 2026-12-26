"""Preview & Sync WhatsApp `damaged_and_lost` group cases with automatic `before` group photo lookup."""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.attribution import normalize_bh_phone
from backend.db import create_case, list_cases
from backend.parser import parse_random_complaint
from backend.wa_bridge_client import wa_bridge_get_messages, wa_bridge_list_groups

DAMAGE_GROUP_HINTS = ["damaged_and_lost", "damage_and_lost", "damage and lost", "damaged", "damage", "lost", "تلف", "فقدان"]
BEFORE_GROUP_HINTS = ["shoes before", "before wash", "before", "قبل الغسيل", "قبل"]

_TRIVIAL_CHATTER = {"ok", "okay", "done", "noted", "thanks", "thank you", "تم", "تمام", "اوكي", "أوكي", "مشكور", "يعطيك العافية", "إن شاء الله", "ان شاء الله"}
_SHOE_BRAND_WORDS = (
    "nike", "adidas", "puma", "jordan", "yeezy", "dunk", "new balance", "gucci", "dior",
    "balenciaga", "prada", "lv", "louis vuitton", "hermes", "chanel", "asics", "vans", "converse",
    "golden goose", "on running", "hoka", "timberland", "valentino", "fendi", "loro piana",
    "نايك", "أديداس", "اديداس", "بوما", "جوردان", "جوتي", "كوتشي", "شنطة", "حقيبة",
)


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
    d = re.sub(r"\D+", "", str(order_no or ""))
    return d if len(d) >= 4 else ""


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
    # Look for meaningful complaint/case signals: phone, order #, shoe/damage keywords, or longer text
    if re.search(r"\b\d{7,8}\b", txt):
        return True
    if re.search(r"(?:ord|order|طلب|فاتورة|#|رقم)\s*[:#\-]?\s*\d{3,}", txt, re.IGNORECASE):
        return True
    if any(w in low for w in _SHOE_BRAND_WORDS):
        return True
    if any(w in low for w in ("تلف", "فقدان", "ضايع", "انشق", "اخترب", "مصبوغ", "damage", "lost", "refix", "missing", "stain", "torn")):
        return True
    return len(txt) >= 25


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


def _search_before_group(
    candidate: dict[str, Any],
    before_msgs: list[dict[str, Any]],
) -> tuple[str, str]:
    """Search the `before` group for a matching Before-Wash photo by order#, phone, or brand/name."""
    if not before_msgs:
        return "", "لم يتم العثور على رسائل في جروب before"

    order_digits = _extract_order_digits(candidate.get("order_number", ""))
    phone8 = normalize_bh_phone(str(candidate.get("customer_phone") or ""))
    cname = str(candidate.get("customer_name") or "").strip().lower()
    item_low = str(candidate.get("item_description") or "").lower()
    brand_hits = [b for b in _SHOE_BRAND_WORDS if len(b) >= 4 and b in item_low]
    cand_dt = _parse_ts(candidate.get("complaint_date"))

    best_score = 0
    best_msg: dict[str, Any] | None = None
    best_reason = ""

    for bm in before_msgs:
        btxt = str(bm.get("text") or "")
        blow = btxt.lower()
        bphone = normalize_bh_phone(str(bm.get("sender_phone") or ""))
        score = 0
        reasons: list[str] = []

        if order_digits and order_digits in re.sub(r"\D+", "", btxt):
            score += 10
            reasons.append(f"Order #{order_digits}")
        if phone8 and len(phone8) >= 7 and (phone8 in re.sub(r"\D+", "", btxt) or bphone == phone8):
            score += 9
            reasons.append(f"Phone {phone8}")
        if cname and len(cname) >= 4 and cname not in ("عميل", "customer", "غير محدد") and cname in blow:
            score += 5
            reasons.append(f"Name {cname}")
        if brand_hits and any(bh in blow for bh in brand_hits):
            score += 3
            reasons.append("Brand match")

        if score <= 0:
            continue

        # Slight bonus for having an actual downloaded image & close date
        if bm.get("image_path"):
            score += 2
        elif bm.get("media_type") == "image":
            score += 1

        bts = _parse_ts(bm.get("timestamp"))
        if cand_dt and bts:
            delta_days = abs((cand_dt.date() - bts.date()).days)
            if delta_days > 21 and score < 9:
                continue
            if delta_days <= 7:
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


def build_wa_damage_sync_preview(
    days: int = 35,
    damage_group_hint: str = "",
    before_group_hint: str = "",
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Scan WhatsApp `damaged_and_lost` group, cross-search `before` group for missing before-photos,
    and return a structured preview WITHOUT modifying the database.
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

    damage_group = _find_group_name(groups, dmg_hints)
    before_group = _find_group_name(groups, bef_hints)
    if not damage_group:
        return {
            "ok": False,
            "error": "لم يتم العثور على جروب damaged_and_lost في جروبات الواتساب المربوطة.",
            "available_groups": [g.get("name") for g in groups[:20]],
        }

    dmg_msgs_res = wa_bridge_get_messages(group=damage_group, limit=150, days=max(1, int(days or 35)))
    dmg_msgs = dmg_msgs_res.get("messages") or []

    bef_msgs: list[dict[str, Any]] = []
    if before_group:
        bef_msgs_res = wa_bridge_get_messages(group=before_group, limit=150, days=max(1, int(days or 35) + 14))
        bef_msgs = bef_msgs_res.get("messages") or []

    existing_cases = list_cases({"statuses": "all"}, db_path=db_path).get("cases") or []

    new_candidates: list[dict[str, Any]] = []
    existing_matches: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for m in dmg_msgs:
        if not _is_candidate_message(m):
            continue
        txt = str(m.get("text") or "").strip()
        parsed = parse_random_complaint(txt or "حالة تلف/فقدان من جروب الواتساب")
        msg_date = str(m.get("timestamp") or "")[:10]
        if msg_date and len(msg_date) == 10:
            parsed["complaint_date"] = msg_date

        # Deduplicate repeated messages inside the same preview
        dedup_key = (
            _extract_order_digits(parsed.get("order_number", ""))
            or normalize_bh_phone(parsed.get("customer_phone", ""))
            or txt[:40].lower()
        )
        if dedup_key and dedup_key in seen_keys:
            continue
        if dedup_key:
            seen_keys.add(dedup_key)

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
            continue

        # Search `before` group for missing Before-Wash photo
        b_img, b_note = _search_before_group(cand, bef_msgs)
        cand["before_image"] = b_img
        cand["before_match_note"] = b_note
        new_candidates.append(cand)

    return {
        "ok": True,
        "damage_group": damage_group,
        "before_group": before_group,
        "days": int(days or 35),
        "scanned_damage_msgs": len(dmg_msgs),
        "scanned_before_msgs": len(bef_msgs),
        "new_candidates": new_candidates,
        "existing_matches": existing_matches,
        "total_candidates": len(new_candidates) + len(existing_matches),
    }


def apply_wa_damage_sync(
    candidates: list[dict[str, Any]],
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Create approved Damage & Loss cases from preview candidates."""
    created: list[dict[str, Any]] = []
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
            payload["comments"] = (
                f"{payload['comments']}\n[Before Group]: {cand['before_match_note']}".strip()
            )
        created.append(create_case(payload, db_path=db_path))
    return {
        "ok": True,
        "created_count": len(created),
        "created_cases": created,
    }
