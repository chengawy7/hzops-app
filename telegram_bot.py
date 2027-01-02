"""1991 Laundry — 24/7 Telegram Employee & Approval Bot.

Runs locally using `requests` against the official Telegram Bot API (zero extra heavy SDKs).
Never stores passwords or logs the bot token. Config lives locally in `data/telegram_config.json`.

Features:
- Periodic proactive check (default every 30 min) for:
  * Damage & Loss overdue / critical / angry follow-up alerts
  * Daily Report reminder & ready-to-copy WhatsApp draft
  * Dilmun ERP snapshot readiness (Untagged >= 300 -> Tag 111+, Campaign 120+ reminder)
  * Optional live Playwright read-only sync if installed & logged in
- Inline Telegram Approval Buttons (Approve / Skip / Snooze) — NEVER sends WhatsApp
  messages, assigns tags, or launches campaigns without explicit owner confirmation.
- Send any complaint text (or photo + caption) on Telegram to log directly into Damage & Loss!
"""
from __future__ import annotations

import base64
import getpass
import html
import json
import os
import platform
import re
import socket
import sys
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from app import import_inbox_folder
from backend.attribution import normalize_bh_phone
from backend.http_erp_client import (
    http_find_pending_order_link_followups,
    http_mark_whatsapp_chat_read,
    fetch_invoice_metadata,
)
from backend.cs_knowledge import (
    CS_PLAYBOOK_SUMMARY,
    delete_learned_reply,
    format_learned_group_messages_prompt,
    format_learned_replies_prompt,
    load_learned_group_messages,
    load_learned_replies,
    record_learned_group_message,
    record_learned_reply,
)
from backend.db import (
    DATA_DIR,
    DEFAULT_DB_PATH,
    INBOX_DIR,
    UPLOADS_DIR,
    create_case,
    create_workshop_repair,
    delete_case,
    init_db,
    list_cases,
    list_daily_reports,
    list_workshop_repairs,
    update_case,
    update_workshop_repair,
    upsert_daily_report,
)
from backend.erp_sync import get_sync_status, load_erp_snapshot, run_local_sync
from backend.parser import parse_daily_report_text, parse_random_complaint
from backend.playwright_sync import (
    DEFAULT_STORAGE_STATE,
    assign_tag_to_untagged_batch,
    create_scheduled_campaign,
    get_quick_replies,
    import_storage_state,
    inspect_campaigns_and_tags,
    is_erp_connector_ready,
    is_playwright_installed,
    lookup_delivery_tasks,
    preview_campaign_setup,
    preview_next_tag_batch,
    pull_daily_report_signals,
    pull_dilmun_snapshot,
    pull_inbox_actionable_chats,
    pull_unread_inbox_preview,
    send_whatsapp_inbox_reply,
    sync_all_damaged_labels,
    sync_damaged_label_for_phone,
)
from backend.wa_bridge_client import (
    wa_bridge_get_messages,
    wa_bridge_list_groups,
    wa_bridge_qr_png,
    wa_bridge_request_pairing_code,
    wa_bridge_status,
)
from backend.wa_damage_sync import apply_wa_damage_sync, build_wa_damage_sync_preview

# Per-user short-term conversation memory for true multi-turn AI Agent behavior
CHAT_HISTORY: dict[str, list[dict[str, str]]] = {}
MAX_HISTORY_TURNS = 24

INBOX_STATE_PATH = DATA_DIR / "telegram_inbox_state.json"
PENDING_WA_DRAFTS_PATH = DATA_DIR / "pending_wa_drafts.json"
PENDING_CAMPAIGNS_PATH = DATA_DIR / "pending_campaigns.json"
PENDING_TAGS_PATH = DATA_DIR / "pending_tag_batches.json"
PENDING_DAMAGE_SYNC_PATH = DATA_DIR / "pending_damage_sync.json"
AUTO_REPLY_LOG_PATH = DATA_DIR / "auto_reply_log.json"
BH_TZ = timezone(timedelta(hours=3))


def _record_auto_action(
    action_type: str,
    phone: str,
    customer_name: str,
    customer_msg: str,
    reply_sent: str = "",
    label: str = "",
) -> None:
    """Persist every autonomous inbox action (auto_reply / auto_read) for the 10:00 PM audit report."""
    now_bh = datetime.now(BH_TZ)
    today_bh = now_bh.date().isoformat()
    store = _load_json_store(AUTO_REPLY_LOG_PATH, {"by_date": {}})
    by_date = store.get("by_date")
    if not isinstance(by_date, dict):
        by_date = {}
    entries = by_date.get(today_bh)
    if not isinstance(entries, list):
        entries = []
    entries.append({
        "time_bh": now_bh.strftime("%H:%M"),
        "action_type": action_type,
        "phone": str(phone or "").strip(),
        "customer_name": str(customer_name or "عميل").strip(),
        "customer_msg": str(customer_msg or "").replace("\n", " ").strip()[:240],
        "reply_sent": str(reply_sent or "").strip()[:500],
        "label": str(label or "").strip()[:80],
    })
    by_date[today_bh] = entries[-200:]
    # Retain last 14 days only
    for old_k in sorted(by_date.keys())[:-14]:
        by_date.pop(old_k, None)
    store["by_date"] = by_date
    _save_json_store(AUTO_REPLY_LOG_PATH, store)


def _build_daily_auto_replies_report(target_date: str | None = None) -> str:
    """Format a clear Arabic audit report of all auto-replies and auto-reads for target_date."""
    day_str = target_date or datetime.now(BH_TZ).date().isoformat()
    store = _load_json_store(AUTO_REPLY_LOG_PATH, {"by_date": {}})
    entries = (store.get("by_date") or {}).get(day_str) or []
    replied = [e for e in entries if e.get("action_type") == "auto_reply"]
    approved = [e for e in entries if e.get("action_type") == "approved_reply"]
    read_only = [e for e in entries if e.get("action_type") == "auto_read"]

    lines = [
        f"📋 **تقرير رسائل البوت اليومي ({day_str})**",
        f"• بموافقتك: **{len(approved)}** | تلقائي سابق: **{len(replied)}** | مقروءة بدون رد: **{len(read_only)}**",
    ]
    if not replied and not approved and not read_only:
        lines.append("\n✅ لا توجد ردود مسجّلة من البوت اليوم.")
        return "\n".join(lines)

    if approved:
        lines.append("\n✅ **ردود أُرسلت بموافقتك:**")
        for idx, it in enumerate(approved, 1):
            t_bh = it.get("time_bh", "")
            nm = it.get("customer_name", "عميل")
            ph = it.get("phone", "")
            rep = it.get("reply_sent", "—").replace("\n", " / ")[:180]
            lbl = it.get("label", "")
            by_p = f" ({lbl})" if lbl else ""
            lines.append(f"{idx}) [{t_bh}] {nm} ({ph}){by_p} ← {rep}")

    if replied:
        lines.append("\n🤖 **ردود تلقائية مرسلة:**")
        for idx, it in enumerate(replied, 1):
            t_bh = it.get("time_bh", "")
            nm = it.get("customer_name", "عميل")
            ph = it.get("phone", "")
            q = it.get("customer_msg", "—")[:120]
            rep = it.get("reply_sent", "—").replace("\n", " / ")[:220]
            lbl = it.get("label", "")
            lbl_part = f" [{lbl}]" if lbl else ""
            lines.append(
                f"{idx}) [{t_bh}] **{nm}** ({ph}){lbl_part}\n"
                f"   • سؤال العميل: {q}\n"
                f"   • الرد المرسل: {rep}"
            )

    if read_only:
        lines.append("\n👁️ **محادثات معلّمة كمقروءة (لا تحتاج رد):**")
        for idx, it in enumerate(read_only, 1):
            t_bh = it.get("time_bh", "")
            nm = it.get("customer_name", "عميل")
            ph = it.get("phone", "")
            sm = it.get("label") or it.get("customer_msg") or "—"
            lines.append(f"{idx}) [{t_bh}] {nm} ({ph}) — {sm[:100]}")

    return "\n".join(lines)


def _load_json_store(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return dict(default)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else dict(default)
    except (OSError, ValueError):
        return dict(default)


def _save_json_store(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _save_damage_sync_draft(tg_chat_id: str | int, preview: dict[str, Any]) -> dict[str, Any]:
    store = _load_json_store(PENDING_DAMAGE_SYNC_PATH, {"syncs": {}})
    sid = uuid.uuid4().hex[:8]
    item = {
        "sync_id": sid,
        "tg_chat_id": str(tg_chat_id),
        "damage_group": preview.get("damage_group", ""),
        "before_group": preview.get("before_group", ""),
        "moda_group": preview.get("moda_group", ""),
        "new_candidates": preview.get("new_candidates") or [],
        "moda_candidates": preview.get("moda_candidates") or [],
        "status": "pending",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    store.setdefault("syncs", {})[sid] = item
    if len(store["syncs"]) > 20:
        for old_k in list(store["syncs"].keys())[:-20]:
            store["syncs"].pop(old_k, None)
    _save_json_store(PENDING_DAMAGE_SYNC_PATH, store)
    return item


def _build_damage_sync_preview_response(
    chat_id: str | int,
    days: int = 35,
    damage_group: str = "",
    before_group: str = "",
    moda_group: str = "",
) -> tuple[str, dict[str, Any] | None]:
    prev = build_wa_damage_sync_preview(
        days=days,
        damage_group_hint=damage_group,
        before_group_hint=before_group,
        moda_group_hint=moda_group,
    )
    if not prev.get("ok"):
        avail = prev.get("available_groups") or []
        extra = ("\nالجروبات المتاحة:\n• " + "\n• ".join(str(x) for x in avail)) if avail else ""
        return f"⚠️ {prev.get('error', 'تعذّر فحص الجروب.')}{extra}", None

    new_cands = prev.get("new_candidates") or []
    moda_cands = prev.get("moda_candidates") or []
    existing = prev.get("existing_matches") or []
    lines = [
        f"🔎 معاينة جروبات الواتساب (آخر {prev['days']} يوم):",
        f"• التلف/الفقدان: **{prev.get('damage_group') or 'غير موجود'}** ({prev['scanned_damage_msgs']} رسالة)",
        f"• قبل الغسيل: **{prev.get('before_group') or 'غير موجود'}** ({prev['scanned_before_msgs']} رسالة)",
        f"• ورشة مودا مول: **{prev.get('moda_group') or 'غير موجود'}** ({prev.get('scanned_moda_msgs', 0)} رسالة)",
        f"• جديد لـ **Damage & Loss**: **{len(new_cands)}** (مسجل مسبقاً: {len(existing)}) | جديد لـ **Moda Mall**: **{len(moda_cands)}**",
    ]
    if existing:
        ex_nums = ", ".join(str(e.get("existing_case_number") or "?") for e in existing[:8])
        lines.append(f"  ↳ (مسجلة مسبقاً ولن تتكرر في D&L: {ex_nums})")

    if not new_cands and not moda_cands:
        lines.append("\n✅ مفيش حالات جديدة غير مسجلة في الفترة دي.")
        return "\n".join(lines), None

    if new_cands:
        lines.append("\n1️⃣ حالات **Damage & Loss** الجديدة:")
        for idx, c in enumerate(new_cands[:12], 1):
            ph = c.get("customer_phone") or "—"
            ord_s = f" | {c['order_number']}" if c.get("order_number") else ""
            aft = "✓" if c.get("after_image") else "—"
            bef = "✓ من before" if c.get("before_image") else ("⚠️ بدون صورة" if "لم يتم" in str(c.get("before_match_note")) else c.get("before_match_note", "—"))
            lines.append(
                f"  {idx}) **{c.get('customer_name')}** ({ph}{ord_s}) — {c.get('complaint_date')}\n"
                f"     {c.get('item_description') or c.get('issue_type')} | بعد: {aft} | قبل: {bef}"
            )
        if len(new_cands) > 12:
            lines.append(f"  ... و{len(new_cands) - 12} حالة أخرى.")

    if moda_cands:
        lines.append("\n2️⃣ حالات ورشة **Moda Mall** (`loving my bag`):")
        for idx, mc in enumerate(moda_cands[:12], 1):
            ph = mc.get("customer_phone") or "—"
            ord_s = f" | {mc['order_number']}" if mc.get("order_number") else ""
            q_val = mc.get("quote_bhd")
            q_lbl = f"{float(q_val):.3f} BHD" if q_val is not None else "بدون تسعيرة"
            lines.append(
                f"  {idx}) **{mc.get('customer_name')}** ({ph}{ord_s}) — وصول: {mc.get('arrived_date')}\n"
                f"     تسعيرة: {q_lbl} | موافقة: {mc.get('approval_status')} | حالة: {mc.get('status')}"
            )
        if len(moda_cands) > 12:
            lines.append(f"  ... و{len(moda_cands) - 12} حالة أخرى.")

    draft = _save_damage_sync_draft(chat_id, prev)
    lines.append("\n⚠️ لن تتم إضافة أي حالة قبل موافقتك — راجع القائمة واضغط:")
    markup = {
        "inline_keyboard": [
            [
                {
                    "text": f"✅ موافق — مزامنة الكل (D&L: {len(new_cands)} · Moda: {len(moda_cands)})",
                    "callback_data": f"sync_dmg_{draft['sync_id']}",
                },
                {"text": "❌ إلغاء", "callback_data": f"cancel_dmg_{draft['sync_id']}"},
            ]
        ]
    }
    return "\n".join(lines), markup


def _sync_phone_damaged_label_bg(phone: str) -> None:
    short_ph = normalize_bh_phone(str(phone or ""))
    if len(short_ph) < 7:
        return

    def _run() -> None:
        try:
            open_res = list_cases({"statuses": "open"})
            should_have = any(
                not c.get("is_sample")
                and normalize_bh_phone(str(c.get("customer_phone") or "")) == short_ph
                for c in (open_res.get("cases") or [])
            )
            sync_damaged_label_for_phone(short_ph, should_have_label=should_have)
        except Exception as exc:
            print(f"[Warn] damaged label sync failed for {short_ph}: {exc}")

    threading.Thread(target=_run, daemon=True).start()


def _reconcile_all_damaged_labels() -> dict[str, Any]:
    open_res = list_cases({"statuses": "open"})
    open_phones = sorted(
        {
            normalize_bh_phone(str(c.get("customer_phone") or ""))
            for c in (open_res.get("cases") or [])
            if not c.get("is_sample")
            and len(normalize_bh_phone(str(c.get("customer_phone") or ""))) >= 7
        }
    )
    return sync_all_damaged_labels(open_phones)


def _extract_delivery_card_if_present(ch: dict[str, Any]) -> str:
    """If a customer's thread contains a filled pickup form, build a clean copy-paste card for the Delivery group."""
    msgs = [m for m in (ch.get("recent_messages") or []) if m.get("from") == "customer"]
    if not msgs:
        return ""
    joined = "\n".join(str(m.get("text") or "") for m in msgs)
    low = joined.lower()
    has_form = ("name:" in low or "الاسم" in joined) and (
        "house" in low or "road" in low or "block" in low or "area" in low or "بيت" in joined
    )
    if not has_form:
        return ""

    def _grab(label_pat: str) -> str:
        mm = re.search(r"(?:" + label_pat + r")\s*[:：\-]?\s*([^\n]+)", joined, re.IGNORECASE)
        if not mm or mm.group(1) is None:
            return ""
        val = mm.group(1).strip()
        if any(val.lower().startswith(p) for p in ("phone", "house", "road", "block", "area", "location", "service", "preferred")):
            return ""
        return val

    name = _grab(r"(?:^|\n)\s*name") or str(ch.get("name") or "")
    phone = _grab(r"phone\s*number|phone") or str(ch.get("phone") or "")
    house = _grab(r"house")
    road = _grab(r"road")
    block = _grab(r"block")
    area = _grab(r"area")
    loc = _grab(r"location\s*link|location")
    if not loc or not loc.startswith("http"):
        loc = str(ch.get("location_link") or "").strip()
    all_joined = "\n".join(str(m.get("text") or "") for m in (ch.get("recent_messages") or []))
    all_low = all_joined.lower()
    is_carpet = bool(re.search(r"(سجاد|زولي[ةه]|موكيت|carpet|rug)", all_joined, re.IGNORECASE))
    inv_link_m = re.search(r"(https?://1991cleaning\.com/invoice/[^\s\"'<>]+)", all_joined, re.IGNORECASE)
    inv_link = inv_link_m.group(1).strip() if inv_link_m else str(ch.get("latest_invoice_url") or "").strip()
    imeta = fetch_invoice_metadata(inv_link) if inv_link else {}
    branch_name = ""
    br_m = re.search(r"(?:Branch|الفرع)\s*[:：\-]?\s*([^\n]+)", all_joined, re.IGNORECASE)
    if br_m:
        branch_name = br_m.group(1).strip()
    elif imeta.get("branch"):
        branch_name = imeta["branch"]

    # Smart Service tag enrichment: Economy / Normal / Urgent / Re-service / Re-fix / Changing delivery address / Reschedule / Carpet
    service = _grab(r"service")
    svc_tags: list[str] = []
    if re.search(r"(re[\-\s]?fix|معاين[ةه]\s*وتعديل|تصليح|تعديل\s*تلف|تلف|اخترب)", all_joined, re.IGNORECASE):
        svc_tags.append("Re-fix")
    elif re.search(r"(re[\-\s]?service|إعادة\s*(?:خدمة|غسيل)|اعادة\s*(?:خدمة|غسيل)|مب\s*نظيف|ما\s*تنظف)", all_joined, re.IGNORECASE):
        svc_tags.append("Re-service")
    if re.search(r"(chang\w*\s*(?:delivery\s*)?address|new\s*address|تغيير\s*(?:العنوان|الموقع)|غير\s*(?:العنوان|الموقع)|عنوان\s*(?:ثاني|جديد|يديد)|لوكيشن\s*(?:ثاني|جديد))", all_joined, re.IGNORECASE):
        svc_tags.append("Changing delivery address")
    elif re.search(r"(reschedule|تأجيل|تاجيل|تغيير\s*الموعد|تغير\s*الموعد)", all_joined, re.IGNORECASE):
        svc_tags.append("Reschedule")
    if is_carpet and "carpet" not in service.lower() and "سجاد" not in service:
        svc_tags.append("Carpet cleaning")
    inv_svc = str(imeta.get("service_type") or "").strip().lower()
    if re.search(r"(سوبر\s*مستعجل|super\s*fast)", all_joined, re.IGNORECASE) or "super" in inv_svc:
        svc_tags.append("Super Fast")
    elif re.search(r"(مستعجل|urgent|express)", all_joined, re.IGNORECASE) or any(k in inv_svc for k in ("urgent", "express", "fast")):
        svc_tags.append("Urgent")
    elif re.search(r"(اقتصاد|econom)", all_joined, re.IGNORECASE) or "econom" in inv_svc:
        svc_tags.append("Economy")
    elif re.search(r"(عادي|normal|regular)", all_joined, re.IGNORECASE) or any(k in inv_svc for k in ("normal", "regular")):
        svc_tags.append("Normal")

    # Merge detected tags cleanly without duplicating words already in customer's Service text
    svc_low = service.lower()
    extra_tags = [t for t in svc_tags if t.lower() not in svc_low]
    if service and extra_tags:
        service = f"{service} ({' / '.join(extra_tags)})"
    elif not service and extra_tags:
        service = " / ".join(extra_tags)

    pref_time = ""
    tm = re.search(r"[✅✓]\s*(\d{1,2}\s*-\s*\d{1,2}\s*(?:am|pm))", joined, re.IGNORECASE)
    if tm:
        pref_time = tm.group(1).strip()
    else:
        tm2 = re.search(r"preferred\s*time[^\n]*\n([^\n]+)", joined, re.IGNORECASE)
        if tm2:
            pref_time = tm2.group(1).strip()

    lines: list[str] = []
    if is_carpet:
        lines.append("Carpet order")
    lines.extend([
        f"Name: {name}",
        f"Phone number: {phone}",
        f"House: {house}",
        f"Road: {road}",
        f"Block: {block}",
        f"Area: {area}",
        f"Location link: {loc}",
        f"Service: {service}",
        f"Preferred time for pick up: {pref_time}",
    ])
    if branch_name:
        lines.append(f"Branch: {branch_name}")
    if inv_link:
        lines.append(f"Invoice link: {inv_link}")
    return "\n".join(lines)


_CLOSING_EMOJI_CHARS = set(
    "❤♥💙🤍💚💛💜💗💖💕💞💓💘💝👍👌✅☑✔🙏🌹🌸💐🌷🌺😊🥰😍🫡🤝👏🙌✨⭐🌟🫶🏻🏼🏽🏾🏿\ufe0f\u200d "
)
_FORBIDDEN_CLOSING_CHARS = set("?؟❓❔!👎😡😠🤬💔😢😭")
_CLOSING_ACK_PHRASES = {
    "شكرا",
    "شكرا جزيلا",
    "مشكور",
    "مشكورين",
    "مشكوره",
    "يعطيك العافيه",
    "يعطيكم العافيه",
    "الله يعافيك",
    "الله يعافيكم",
    "جزاك الله خير",
    "جزاكم الله خير",
    "ما قصرت",
    "ما قصرتوا",
    "ماقصرت",
    "ماقصرتوا",
    "تمام",
    "تمام شكرا",
    "تمام مشكور",
    "اوكي",
    "اوك",
    "طيب",
    "حاضر",
    "ان شاء الله",
    "انشالله",
    "ان شاءالله",
    "باذن الله",
    "رحم الله والديك",
    "تسلم",
    "تسلمون",
    "يسلمو",
    "عساكم ع القوه",
    "عساكم على القوه",
    "احسنت",
    "احسنتم",
    "thanks",
    "thank you",
    "thank u",
    "thx",
    "ty",
    "tysm",
    "ok",
    "okay",
    "k",
    "kk",
    "ok thanks",
    "okay thanks",
    "ok thank you",
    "okay thank you",
    "noted",
    "noted thanks",
    "noted thank you",
    "got it",
    "perfect",
    "perfect thanks",
    "perfect thank you",
    "great thanks",
    "alright",
    "all good",
    "appreciate it",
    "will do",
    "inshallah",
    "in sha allah",
}


def _normalize_closing_phrase(txt: str) -> str:
    s = str(txt or "").strip().lower()
    # Strip positive emojis & punctuation around short closing words
    s = "".join(ch for ch in s if ch not in _CLOSING_EMOJI_CHARS and ch not in ".,،؛:-_~")
    s = re.sub(r"[\u064b-\u065f\u0670\u0640]", "", s)  # strip tashkeel & tatweel
    s = s.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا").replace("ة", "ه").replace("ى", "ي")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _detect_conversation_ended_signal(ch: dict[str, Any]) -> str | None:
    """Detect when a customer clearly ended the conversation (reaction, sticker, ❤️/👍/✅, or closing thanks/ok)
    so the bot marks the chat as Read immediately without bothering Hazem or calling Gemini.
    """
    rec = ch.get("recent_messages") or []
    if not rec:
        return None
    last_msg = rec[-1]
    if last_msg.get("from") != "customer":
        return None

    m_type = str(last_msg.get("type") or ch.get("latest_inbound_type") or "").strip().lower()
    raw_txt = str(last_msg.get("text") or ch.get("latest_inbound_text") or "").strip()
    low_txt = raw_txt.lower()

    # 1) WhatsApp Reaction (❤️, 👍, ✅, etc.) -> ALWAYS end-of-turn acknowledgment
    if m_type == "reaction" or low_txt == "[reaction]":
        return "رياكشن من العميل"

    # Check if 1991 Laundry already spoke earlier in the thread (so we don't close a brand-new opener)
    had_laundry_reply = any(m.get("from") == "laundry" for m in rec[:-1])

    # 2) WhatsApp Sticker sent after laundry reply
    if (m_type == "sticker" or low_txt == "[sticker]") and had_laundry_reply:
        return "ستيكر ختامي من العميل"

    if not raw_txt or any(bad in raw_txt for bad in _FORBIDDEN_CLOSING_CHARS):
        return None

    # 3) Pure positive/closing emoji message (❤️, 👍, ✅, 🙏, 🌹) after laundry reply
    if had_laundry_reply and len(raw_txt) <= 16 and all(c in _CLOSING_EMOJI_CHARS for c in raw_txt):
        return f"إيموجي ختامي ({raw_txt})"

    # 4) Short closing acknowledgment phrase ("شكراً", "انشالله", "تمام", "Thank you", "Ok") after laundry reply
    # Make sure the customer didn't send multiple unread substantive questions right before it
    prev_msg = rec[-2] if len(rec) >= 2 else None
    prev_was_laundry = bool(prev_msg and prev_msg.get("from") == "laundry")
    if prev_was_laundry and len(raw_txt) <= 40 and not any(ch_d.isdigit() for ch_d in raw_txt):
        norm_p = _normalize_closing_phrase(raw_txt)
        if norm_p in _CLOSING_ACK_PHRASES:
            return f"رد ختامي ({raw_txt})"

    return None


def _detect_order_link_trouble_reply(
    ch: dict[str, Any],
    quick_replies: list[dict[str, Any]],
) -> tuple[str, str] | None:
    """If an order link or 'قدرتوا تسووا الطلب ؟' was recently sent and the customer replies
    that the link isn't working / they couldn't place the order / 'لا', return the official
    manual-order Quick Reply ('زودنا' QR #42 / 'زودنا - ملابس' QR #43 / 'customer info' QR #8).
    """
    rec = ch.get("recent_messages") or []
    if len(rec) < 2 or rec[-1].get("from") != "customer":
        return None

    latest_in = str(rec[-1].get("text") or ch.get("latest_inbound_text") or "").strip()
    if not latest_in or len(latest_in) > 180:
        return None

    # Never trigger on complaints, damage, audio, or images
    if re.search(
        r"(خرب|اخترب|تلف|دمج|بقعة|بقع|مفقود|ضايع|شكوى|تعويض|معصب|damage|stain|lost|missing|refund|complaint|\[audio\]|\[image\]|😡|😠)",
        latest_in,
        re.I,
    ):
        return None

    laundry_texts = [str(m.get("text") or "") for m in rec[:-1] if m.get("from") == "laundry"]
    had_order_link = any("deliverymanagement.dilmun-erp.com/new-order" in t.lower() for t in laundry_texts)
    asked_gidartaw = any("قدرتوا" in t for t in laundry_texts[-3:])
    if not (had_order_link or asked_gidartaw):
        return None

    # Don't re-send if we already sent the manual form right before
    if any(("زودونا ب" in t or "Please provide us with the following information" in t) for t in laundry_texts[-2:]):
        return None

    norm_in = _normalize_closing_phrase(latest_in)
    trouble_hit = bool(
        re.search(
            r"(ما\s*قدرت|ماقدرت|ما\s*يشتغل|مايشتغل|مو\s*شغال|مش\s*شغال|ما\s*يفتح|مايفتح|مو\s*راضي|ما\s*صار|ما\s*ضبط|ما\s*عرفت|ماعرف|مشكله|مشكلة|يعلق|علق|خطأ|ايرور|مو\s*قاعد\s*يصير|ما\s*يصير|not\s*working|doesn'?t\s*work|not\s*opening|can'?t\s*order|unable|error|problem\s*with\s*link)",
            latest_in,
            re.I,
        )
    )
    direct_no_after_gidartaw = asked_gidartaw and norm_in in {
        "لا",
        "لا والله",
        "للحين",
        "للحين لا",
        "لا للاسف",
        "ما قدرت",
        "ماقدرت",
        "لا ما قدرت",
        "لا ماقدرت",
        "no",
        "not yet",
        "nope",
    }
    if not (trouble_hit or direct_no_after_gidartaw):
        return None

    qr_by_id = {str(q.get("id")): q for q in quick_replies}
    is_english = bool(re.search(r"[a-zA-Z]{2,}", latest_in)) and not bool(re.search(r"[\u0600-\u06FF]", latest_in))
    full_thread_txt = "\n".join(str(m.get("text") or "") for m in rec)
    is_clothes = bool(
        re.search(r"(ملابس|ثوب|ثياب|عباية|عبايه|غترة|غتره|جاكيت|بدلة|بدله|فستان|بيجامة|بيجامه|قميص|بنطلون)", full_thread_txt)
    )

    if is_english and qr_by_id.get("8"):
        return str(qr_by_id["8"]["body"]).strip(), "customer info (QR #8)"
    if is_clothes and qr_by_id.get("43"):
        return str(qr_by_id["43"]["body"]).strip(), "زودنا - ملابس (QR #43)"
    if qr_by_id.get("42"):
        return str(qr_by_id["42"]["body"]).strip(), "زودنا (QR #42)"
    if qr_by_id.get("4"):
        return str(qr_by_id["4"]["body"]).strip(), "معلومات العميل (QR #4)"

    fallback_form = (
        "زودونا ب \n"
        "Name:\n"
        "Phone number:\n\n"
        "House:\n"
        "Road: \n"
        "Block: \n"
        "Area:\n"
        "Location link: \n\n"
        "Service:\n\n"
        "preferred time for pick up \n"
        "9-12am\n"
        "3-6pm\n"
        "6-9pm"
    )
    return fallback_form, "زودنا"


def _summarize_turn_for_mini_history(sender: str, raw_text: str) -> str | None:
    """Compress a single message into a 1-line scannable history bullet, dropping noisy bot menus."""
    t = str(raw_text or "").strip()
    if not t:
        return None
    tl = t.lower()
    if tl == "[interactive]":
        return None
    if sender != "customer" and any(
        noise in t
        for noise in (
            "مرحباً بك في مغسلة 1991",
            "كيف يمكننا خدمتك اليوم",
            "How can we assist you today",
            "The agent is not available right now",
            "اختر نوع الخدمة لمعرفة الأسعار",
            "Please choose the service type",
        )
    ):
        return None

    if "deliverymanagement.dilmun-erp.com/new-order" in tl:
        return "[أرسلنا رابط الطلب 🔗]"
    if "زودونا ب" in t or "please provide us with the following information" in tl:
        if sender == "customer" and any(k in tl for k in ("house", "block", "road", "area")):
            return "[عبّى استمارة العنوان والطلب 📝]"
        return "[أرسلنا استمارة الطلب اليدوي 📝]"
    if sender == "customer" and "name:" in tl and any(k in tl for k in ("house", "block", "road", "area")):
        return "[عبّى استمارة العنوان والطلب 📝]"
    if "your pickup booking" in tl or "ord-" in tl:
        return "[تأكيد حجز طلب ✅]"
    if "رقم فاتورتك" in t or "invoice number:" in tl:
        m_inv = re.search(r"(?:رقم فاتورتك|Invoice Number)\s*[:：]\s*([A-Za-z0-9\-]+)", t, re.I)
        inv_tag = f" {m_inv.group(1)}" if m_inv else ""
        return f"[أرسلنا الفاتورة{inv_tag} 🧾]"
    if "تم تجهيز طلب الغسيل" in t or "now ready for collection" in tl:
        return "[إشعار الطلب جاهز للاستلام 🧺]"
    if "forms.gle" in tl or "طابت أوقاتك عميلنا العزيز" in t:
        return "[رسالة التقييم ⭐]"
    if any(k in t for k in ("الخدمه العاديه", "الخدمة الاقتصادية", "Shoe Cleaning Services", "Normal service / within")):
        return "[أرسلنا قائمة الأسعار 💰]"
    if "عروضنا 🎁" in t:
        return "[أرسلنا العروض 🎁]"
    if "طالت الغيبة" in t or "وينك؟ طالت الغيبة" in t:
        return "[حملة تسويقية 📣]"

    one_line = re.sub(r"\s+", " ", t).strip()
    return one_line[:95] + ("…" if len(one_line) > 95 else "")


def _build_mini_history_and_new(ch: dict[str, Any], max_history: int = 4) -> tuple[str, str]:
    """Return (mini_prior_history_block, new_customer_message_line) for fast visual scanning."""
    raw_msgs = ch.get("recent_messages") or []
    cleaned: list[tuple[str, str]] = []
    for rm in raw_msgs:
        who = "customer" if rm.get("from") == "customer" else "laundry"
        line = _summarize_turn_for_mini_history(who, str(rm.get("text") or ""))
        if not line:
            continue
        # Deduplicate consecutive identical template badges
        if cleaned and cleaned[-1] == (who, line):
            continue
        cleaned.append((who, line))

    if not cleaned:
        fallback_new = str(ch.get("latest_inbound_text") or "—").replace("\n", " ").strip()[:130]
        return "", fallback_new

    # Collect trailing consecutive customer messages as "الجديد"
    new_parts: list[str] = []
    idx = len(cleaned) - 1
    while idx >= 0 and cleaned[idx][0] == "customer" and len(new_parts) < 3:
        new_parts.append(cleaned[idx][1])
        idx -= 1
    new_parts.reverse()
    if not new_parts:
        new_parts = [cleaned[-1][1]]
        prior = cleaned[:-1]
    else:
        prior = cleaned[: idx + 1]

    prior_slice = prior[-max_history:]
    hist_lines = [
        f"  • {'عميل' if w == 'customer' else '1991'}: {txt}"
        for w, txt in prior_slice
    ]
    return "\n".join(hist_lines), " | ".join(new_parts)


def _format_chat_context(ch: dict[str, Any], max_msgs: int = 10) -> str:
    msgs = (ch.get("recent_messages") or [])[-max_msgs:]
    if msgs:
        return "\n".join(
            f"  • [{'عميل' if rm.get('from') == 'customer' else '1991'}]: {str(rm.get('text') or '')[:300]}"
            for rm in msgs
        )
    return f"  • [عميل]: {str(ch.get('latest_inbound_text') or '')[:260]}"


_QR_CACHE: dict[str, Any] = {"ts": 0.0, "items": []}


def _get_cached_quick_replies(max_age_sec: int = 1800) -> list[dict[str, Any]]:
    now = time.time()
    if _QR_CACHE["items"] and (now - _QR_CACHE["ts"] < max_age_sec):
        return list(_QR_CACHE["items"])
    try:
        res = get_quick_replies(query="")
        if res.get("connected") and (res.get("quick_replies") or []):
            _QR_CACHE["items"] = list(res["quick_replies"])
            _QR_CACHE["ts"] = now
    except Exception:
        pass
    return list(_QR_CACHE["items"])


BRANCH_PHONES_PATH = DATA_DIR / "branch_phones.json"

DEFAULT_BRANCH_PHONES: dict[str, str] = {
    "damistan": "1991 laundry Damistan",
    "riffa": "Lauadry Riffa",
    "sitra": "Sitra Laundry",
    "arad": "1991 Laundy ARAD",
    "busaiteen": "BUSAITEEN LAUNDRY",
    "saar": "1991 Saar Branch",
    "delivery": "Driver 1 - Mostafa",
}


def _load_branch_phones() -> dict[str, str]:
    merged = dict(DEFAULT_BRANCH_PHONES)
    saved = _load_json_store(BRANCH_PHONES_PATH, {})
    if isinstance(saved, dict):
        for k, v in saved.items():
            key = str(k or "").strip().lower()
            val = str(v or "").strip().lstrip("@")
            if key and val:
                merged[key] = val
    return merged


def _replace_branch_mentions_with_numbers(text: str) -> str:
    """Replace @BranchName / @Delivery / @CX placeholders with exact saved WhatsApp contact names."""
    s = str(text or "").strip()
    if not s:
        return ""
    bmap = _load_branch_phones()
    aliases: list[tuple[str, str]] = [
        ("damistan", r"@(?:Damistan(?:\s+Branch)?|فرع\s*دمستان|دمستان|97337619919)"),
        ("riffa", r"@(?:Riffa(?:\s+Branch)?|فرع\s*الرفاع|الرفاع|97337147991)"),
        ("sitra", r"@(?:Sitra(?:\s+Branch)?|فرع\s*سترة|سترة|97366901991)"),
        ("arad", r"@(?:Arad(?:\s+Branch)?|فرع\s*عراد|عراد|97337147992)"),
        ("busaiteen", r"@(?:Busaiteen(?:\s+Branch)?|Al\s*Sayh(?:\s+Branch)?|فرع\s*البسيتين|البسيتين|الساية|ساية|97337494991)"),
        ("saar", r"@(?:Sa?ar(?:\s+Branch)?|فرع\s*سار|سار|97337451991)"),
        ("delivery", r"@(?:Delivery(?:\s+Team)?|التوصيل|الدليفري|97339333951)"),
    ]
    for key, pat in aliases:
        target = bmap.get(key, "")
        if target:
            s = re.sub(pat, f"@{target}", s, flags=re.IGNORECASE)
    # Never self-mention Hazem's own CX number
    s = re.sub(r"@(?:1991\s*CX|CX|Customer\s*Service)\s*[-—:]?\s*", "", s, flags=re.IGNORECASE).strip()
    return s


_READY_Q_RE = re.compile(
    r"(جاهز|جهز|يجهز|خلص|خلصت|ready|done\b|متى.*(ياخذ|يجي|يخلص)|وين.*(الطلب|الاوردر|الأوردر|الجوتي|الكوتشي)|للحين|لحد الحين|ما.*جهز)",
    re.IGNORECASE,
)

_ALREADY_PAID_RE = re.compile(
    r"(دفع(?:ت|ته|تة|نا|ناه)?(?:\s+(?:أمس|امس|اليوم|البارحة|البارحه|خلاص|الحين|لك|لكم|عليه))?|حول(?:ت|ته|تة|نا)|تم\s*الدفع|سددت|already\s*paid|\bpaid\b)",
    re.IGNORECASE,
)
_PAYMENT_COMPLAINT_EXCLUDE_RE = re.compile(
    r"(ما\s*دفعت|مب\s*دافع|رجع|ترجيع|استرجاع|باقي|فرق|غلط|خطأ|خرب|تلف|تعويض|مشكلة|مشكله|وين|متى|تأخر|refund|wrong|problem|issue|return)",
    re.IGNORECASE,
)


def _detect_already_paid_thanks(ch: dict[str, Any], quick_replies: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Deterministic rule: if customer states they paid (e.g. 'دفعته امس' / 'دفعنا أمس'), reply QR #22 'عليكم بالعافية، الله يغنيكم'."""
    q = str(ch.get("latest_inbound_text") or "").strip()
    if not q or q.startswith("["):
        return None
    if not _ALREADY_PAID_RE.search(q) or _PAYMENT_COMPLAINT_EXCLUDE_RE.search(q):
        return None
    q22 = next((qr for qr in (quick_replies or []) if str(qr.get("id")) == "22"), None)
    body = str((q22 or {}).get("body") or "عليكم بالعافية 🌹\nالله يغنيكم").strip()
    return {
        "triage": "auto_quick_reply",
        "summary": "العميل أبلغ أنه دفع الفاتورة.",
        "action": "إرسال شكر الدفع (عليكم بالعافية، الله يغنيكم).",
        "messages": [body],
        "qr_labels": ["QR #22 (عليكم بالعافية، الله يغنيكم)"],
        "source": "quick_reply",
        "group_escalation_en": "",
    }


def _fmt_ar_time(dt: datetime) -> str:
    h = dt.hour % 12 or 12
    suffix = "مساءً" if dt.hour >= 12 else "صباحاً"
    return f"{h}:{dt.minute:02d} {suffix}"


def _compute_ready_reply(ch: dict[str, Any], meta: dict[str, str]) -> dict[str, str] | None:
    """Deterministic ready-check from the invoice date + service type (no LLM guessing).
    Economy = 3 days (ready at 8:30 PM on day 3); Normal = 24h from invoice time; Fast/Urgent = 6h; Super Fast = 1h.
    """
    q = str(ch.get("latest_inbound_text") or "").strip()
    if not q or q.startswith("[") or not _READY_Q_RE.search(q):
        return None
    raw_dt = str((meta or {}).get("invoice_date") or "").strip()
    svc = str((meta or {}).get("service_type") or "").strip().lower()
    inv_no = str(ch.get("latest_invoice_no") or "").strip()
    if not raw_dt or not svc:
        return {"reply": "", "note": "ما قدرت أحسب الجاهزية: تاريخ الفاتورة أو نوع الخدمة غير واضحين — تأكد من الفرع."}
    dt: datetime | None = None
    for fmt in ("%d/%m/%Y %I:%M %p", "%d/%m/%Y"):
        try:
            dt = datetime.strptime(raw_dt, fmt).replace(tzinfo=BH_TZ)
            break
        except ValueError:
            continue
    if dt is None:
        return {"reply": "", "note": f"تاريخ الفاتورة ({raw_dt}) ما انقرأ صح."}
    if "super" in svc:
        ready_at = dt + timedelta(hours=1)
        rule = "سوبر مستعجلة (ساعة)"
    elif any(k in svc for k in ("fast", "urgent", "express")):
        ready_at = dt + timedelta(hours=6)
        rule = "مستعجلة (6 ساعات توصيل / ساعتان بالمحل)"
    elif any(k in svc for k in ("normal", "regular")):
        ready_at = dt + timedelta(hours=24)
        rule = "عادية (24 ساعة)"
    elif "econom" in svc:
        d3 = dt.date() + timedelta(days=3)
        ready_at = datetime(d3.year, d3.month, d3.day, 20, 30, tzinfo=BH_TZ)
        rule = "اقتصادية (+3 أيام من تاريخ الفاتورة، جاهز الساعة 8:30 م)"
    else:
        return {"reply": "", "note": f"نوع الخدمة ({svc}) ما أعرف مدته — تأكد من الفرع."}
    now = datetime.now(BH_TZ)
    if now >= ready_at:
        reply = "طلبكم جاهز للاستلام بإذن الله 🙏"
    elif ready_at.date() == now.date():
        reply = f"يجهز اليوم الساعة {_fmt_ar_time(ready_at)} بإذن الله."
    else:
        reply = f"يجهز يوم {ready_at.strftime('%d/%m')} الساعة {_fmt_ar_time(ready_at)} بإذن الله."
    note = f"حسبتها من الفاتورة {inv_no} بتاريخ {raw_dt} — خدمة {rule}"
    return {"reply": reply, "note": note}


_DELIVERY_CHARGE_RE = re.compile(
    r"(سعر\s*التوصيل|رسوم\s*(?:التوصيل|الاستلام)|(?:بكم|كم)\s*التوصيل|التوصيل\s*(?:بكم|كم|مجان[اًي]?|بفلوس|عليكم)|"
    r"delivery\s*(?:charge|fee|cost|price|extra)|extra\s*for\s*(?:pick\s*up|delivery)|"
    r"(?:charge|fee|cost|pay)\s*(?:extra|for)?\s*(?:pick\s*up|delivery)|free\s*delivery|delivery\s*free|minimum\s*(?:charge|order))",
    re.IGNORECASE,
)
_DELIVERY_EXCLUDE_RE = re.compile(
    r"(تأخر|تاخر|تأجيل|أجل|ما\s*وصل|مشكلة|مشكله|غلط|خطأ|شكوى|delay|late|wrong|problem|issue|complaint|cancel)",
    re.IGNORECASE,
)


def _detect_delivery_charge_reply(ch: dict[str, Any], quick_replies: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Deterministic auto-reply for delivery charge / pickup fee questions -> QR #33 + QR #41 (Order Link)."""
    q = str(ch.get("latest_inbound_text") or "").strip()
    if not q or q.startswith("["):
        return None
    if not _DELIVERY_CHARGE_RE.search(q) or _DELIVERY_EXCLUDE_RE.search(q):
        return None
    q_by_id = {str(qr.get("id")): qr for qr in (quick_replies or [])}
    q33 = q_by_id.get("33")
    q41 = q_by_id.get("41")
    msgs: list[str] = []
    labels: list[str] = []
    if q33 and str(q33.get("body") or "").strip():
        msgs.append(str(q33["body"]).strip())
        labels.append("QR #33 (Delivery Charge)")
    else:
        msgs.append(
            "بس بغينا نخبركم التوصيل مجاناً إذا حسابكم 5 دينار أو أكثر، وإذا أقل يكون التوصيل دينارين فقط.\n"
            "We would like to inform you if your order is 5 BD and more you will get free delivery. If less, delivery is 2 BD only."
        )
        labels.append("Delivery Charge (AR/EN)")
    if q41 and str(q41.get("body") or "").strip():
        msgs.append(str(q41["body"]).strip())
        labels.append("QR #41 (Order Link)")
    else:
        msgs.append(
            "يمكنكم إنشاء طلب جديد من خلال الرابط:\nYou can place a new order from the link:\n"
            "https://deliverymanagement.dilmun-erp.com/new-order"
        )
        labels.append("Order Link")
    return {
        "triage": "auto_quick_reply",
        "summary": "العميل يسأل عن رسوم التوصيل/الاستلام.",
        "action": "إرسال سياسة رسوم التوصيل (QR #33) + رابط الطلب (QR #41) تلقائياً.",
        "messages": msgs,
        "qr_labels": labels,
        "source": "quick_reply",
        "group_escalation_en": "",
    }


_CARPET_INQUIRY_RE = re.compile(
    r"(سجاد[ةه]?|زولي[ةه]|موكيت|carpets?|rugs?)",
    re.IGNORECASE,
)
_CARPET_EXCLUDE_RE = re.compile(
    r"(تلف|خرب|اخترب|بقعة|بقع|مب نظيف|ما تنظف|تأخر|تاخر|شكوى|تعويض|damage|stain|not clean|dirty|delay|late|complaint|refund)",
    re.IGNORECASE,
)


def _detect_carpet_inquiry_reply(ch: dict[str, Any], quick_replies: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Deterministic auto-reply for carpet inquiries:
    - Price: 1 BD/sqm (8 BD handmade), duration: 3-5 days, FREE delivery (no minimum).
    - NO order link! Send manual order form (QR #42 AR / QR #8 EN) directly.
    """
    q = str(ch.get("latest_inbound_text") or "").strip()
    if not q or q.startswith("["):
        return None
    if not _CARPET_INQUIRY_RE.search(q) or _CARPET_EXCLUDE_RE.search(q):
        return None
    # If customer already filled the pickup form, do NOT send the form again
    if ("name:" in q.lower() or "الاسم" in q) and ("house" in q.lower() or "road" in q.lower() or "منزل" in q):
        return None
    is_ar = bool(re.search(r"[\u0600-\u06FF]", q))
    q_by_id = {str(qr.get("id")): qr for qr in (quick_replies or [])}
    if is_ar:
        details_msg = (
            "نعم، عندنا خدمة غسيل السجاد 🧺\n"
            "• السعر: دينار واحد للمتر المربع (8 دينار للسجاد اليدوي).\n"
            "• مدة الخدمة: من 3 إلى 5 أيام.\n"
            "• الاستلام والتوصيل: مجاني (بدون حد أدنى)."
        )
        form_qr = q_by_id.get("42")
        form_msg = str((form_qr or {}).get("body") or "زودونا بـ:\nالاسم:\nرقم التلفون:\nالمنزل:\nالطريق:\nالمجمع:\nالمنطقة:\nاللوكيشن:\nالوقت المناسب للاستلام:").strip()
        form_lbl = "QR #42 (زودنا)"
    else:
        details_msg = (
            "Yes, we offer carpet cleaning! 🧺\n"
            "• Price: 1 BD per square meter (8 BD for handmade carpets).\n"
            "• Duration: 3 to 5 days.\n"
            "• Pickup & Delivery: Free delivery (no minimum order)."
        )
        form_qr = q_by_id.get("8")
        form_msg = str((form_qr or {}).get("body") or "Please share:\nName:\nPhone number:\nHouse:\nRoad:\nBlock:\nArea:\nLocation link:\nPreferred time for pick up:").strip()
        form_lbl = "QR #8 (Customer Info)"
    return {
        "triage": "auto_quick_reply",
        "summary": "العميل يستفسر عن غسيل السجاد (بدون رابط — نموذج بيانات يدوي).",
        "action": f"إرسال تفاصيل السجاد (3-5 أيام، توصيل مجاني) + {form_lbl} بدون رابط الطلب.",
        "messages": [details_msg, form_msg],
        "qr_labels": ["Carpet Details (3-5d Free Delivery)", form_lbl],
        "source": "quick_reply",
        "group_escalation_en": "",
    }


_DILMUN_AUTO_MENU_RE = re.compile(
    r"(مرحباً بك في مغسلة 1991|Welcome to 1991 Laundry|كيف يمكننا خدمتك اليوم|How can we assist you today|"
    r"An agent will contact you soon|The agent is not available right now|اختر اللغة المفضلة لديك|"
    r"نحن نهتم برأيك|يرجى اختيار الخيار المناسب|Please choose the appropriate\s+option)",
    re.IGNORECASE,
)


def _customer_awaiting_human_reply(ch: dict[str, Any]) -> bool:
    """Return True if the latest meaningful (non-Dilmun-auto-menu) message in the thread is from the customer."""
    rec = ch.get("recent_messages") or []
    for rm in reversed(rec):
        if rm.get("from") == "customer":
            return True
        txt = str(rm.get("text") or "").strip()
        mtype = str(rm.get("type") or "").lower()
        if mtype == "interactive" or _DILMUN_AUTO_MENU_RE.search(txt):
            continue
        return False
    return False


_SIMPLE_GREETING_AR_RE = re.compile(
    r"^(?:السلام\s*عليكم(?:\s*ورحمة\s*الله(?:\s*وبركاته)?)?|سلام\s*عليكم|مرحبا|مرحباً|هلا(?:\s*والله)?|أهلا|اهلا|أهلاً|صباح\s*الخير|مساء\s*الخير|يعطيكم\s*العافية|مساكم\s*الله\s*بالخير)[\s!؟?.🌹🙏]*$",
    re.IGNORECASE,
)
_SIMPLE_GREETING_EN_RE = re.compile(
    r"^(?:hi|hello|hey|good\s*morning|good\s*afternoon|good\s*evening|salam|assalam\s*alaikum|hello!?\s*can\s*i\s*get\s*more\s*info\s*on\s*this\??|مرحبًا!?\s*هل\s*يمكنني\s*الحصول\s*على\s*مزيد\s*من\s*المعلومات\s*حول\s*هذا\??)[\s!?.]*$",
    re.IGNORECASE,
)


def _detect_simple_greeting_reply(ch: dict[str, Any], quick_replies: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Deterministic auto-reply for simple greetings (e.g. 'سلام عليكم' -> QR #21 / 'Hello' -> QR #29)."""
    q = str(ch.get("latest_inbound_text") or "").strip()
    if not q or q.startswith("["):
        return None
    q_by_id = {str(qr.get("id")): qr for qr in (quick_replies or [])}
    if _SIMPLE_GREETING_AR_RE.match(q):
        if "سلام" in q:
            q21 = q_by_id.get("21")
            body = str((q21 or {}).get("body") or "وعليكم السلام\nكيف نقدر نساعدكم ؟").strip()
            if "نساعد" not in body:
                body = f"{body}\nكيف نقدر نساعدكم ؟"
            lbl = "QR #21 (وعليكم السلام)"
        else:
            q50 = q_by_id.get("50")
            body = str((q50 or {}).get("body") or "مرحبا، كيف نقدر نساعدكم ؟").strip()
            lbl = "QR #50 (مرحبا كيف نقدر نساعدكم)"
        return {
            "triage": "auto_quick_reply",
            "summary": "العميل أرسل تحية عامة.",
            "action": f"الرد بالتحية ({lbl}).",
            "messages": [body],
            "qr_labels": [lbl],
            "source": "quick_reply",
            "group_target": "customer_service",
            "group_escalation_en": "",
        }
    if _SIMPLE_GREETING_EN_RE.match(q):
        is_ar_info = "مرحب" in q
        if is_ar_info:
            q50 = q_by_id.get("50")
            body = str((q50 or {}).get("body") or "مرحبا، كيف نقدر نساعدكم ؟").strip()
            lbl = "QR #50 (مرحبا كيف نقدر نساعدكم)"
        else:
            q29 = q_by_id.get("29")
            body = str((q29 or {}).get("body") or "Hi dear..How may i help you...?").strip()
            lbl = "QR #29 (Hi dear..How may i help you...?)"
        return {
            "triage": "auto_quick_reply",
            "summary": "العميل أرسل تحية/طلب معلومات عامة.",
            "action": f"الرد بالترحيب ({lbl}).",
            "messages": [body],
            "qr_labels": [lbl],
            "source": "quick_reply",
            "group_target": "customer_service",
            "group_escalation_en": "",
        }
    return None


def _suggest_reply_for_chat(
    ch: dict[str, Any],
    quick_replies: list[dict[str, Any]],
    api_key: str,
) -> dict[str, Any]:
    """Wrapper: deterministic already-paid thanks + delivery charge + carpet + simple greeting + LLM + ready-time override."""
    paid_hit = _detect_already_paid_thanks(ch, quick_replies)
    if paid_hit:
        return paid_hit
    deliv_hit = _detect_delivery_charge_reply(ch, quick_replies)
    if deliv_hit:
        return deliv_hit
    carpet_hit = _detect_carpet_inquiry_reply(ch, quick_replies)
    if carpet_hit:
        return carpet_hit
    greet_hit = _detect_simple_greeting_reply(ch, quick_replies)
    if greet_hit:
        return greet_hit
    try:
        sug = _suggest_reply_for_chat_llm(ch, quick_replies, api_key)
    except Exception:
        sug = {"triage": "needs_human", "summary": _format_chat_context(ch, max_msgs=8), "action": "", "messages": [], "qr_labels": [], "source": "none", "group_escalation_en": ""}
    try:
        inv_url = str(ch.get("latest_invoice_url") or "").strip()
        meta = fetch_invoice_metadata(inv_url) if inv_url else {}
        ready = _compute_ready_reply(ch, meta)
    except Exception:
        ready = None
    if ready:
        if ready.get("reply"):
            sug["messages"] = [ready["reply"]]
            sug["qr_labels"] = ["⏱️ رد جاهزية محسوب"]
            sug["source"] = "custom"
            sug["triage"] = "needs_human"
            sug["action"] = ready["note"]
        else:
            sug["action"] = (str(sug.get("action") or "") + " | " + ready["note"]).strip(" |")
            sug["triage"] = "needs_human"
    return sug


PENDING_GROUP_DRAFTS_PATH = DATA_DIR / "pending_group_drafts.json"

_GROUP_TARGET_LABELS: dict[str, str] = {
    "complaints": "جروب الشكاوى",
    "customer_service": "جروب الكاستمر سيرفيس للمتابعة",
    "delivery": "جروب الدليفري",
    "branch": "جروب الفرع",
}


def _ai_rewrite_customer_reply(
    draft: dict[str, Any],
    instruction: str,
    api_key: str,
) -> str:
    """Use Gemini to follow Hazem's natural instruction (translate to EN, polish in Bahraini AR, shorten, apologize, etc.)
    and return ONLY the clean ready-to-send customer message text."""
    if not api_key:
        return instruction.strip()
    ctx = str(draft.get("context_summary") or "").strip()
    prev_msg = str(draft.get("message") or "").strip()
    cname = str(draft.get("customer_name") or "عميل").strip()
    prompt = (
        "أنت مساعد ذكي لخدمة عملاء مغسلة 1991 Laundry في البحرين.\n"
        "حازم يوجّهك الآن لصياغة أو ترجمة أو تعديل رد سيتم إرساله للعميل على واتساب.\n"
        f"• العميل: {cname} ({draft.get('phone', '')})\n"
        + (f"• سياق المحادثة: {ctx}\n" if ctx else "")
        + (f"• المسودة السابقة (إن وُجدت): {prev_msg}\n" if prev_msg else "")
        + f"• توجيه حازم: {instruction}\n\n"
        "القواعد الصارمة:\n"
        "1. نفّذ توجيه حازم بدقة (لو طلب الترجمة للإنجليزي اكتب بالإنجليزية الطبيعية المهذبة؛ لو طلب بالعربي اكتب بلهجة بحرينية بيضاء مختصرة وراقية؛ لو طلب تعديل نبرة أو اختصار نفّذه).\n"
        "2. أرجع **نص الرسالة الصافي للعميل فقط** بدون أي مقدمات أو شروحات أو علامات تنصيص."
    )
    try:
        out = _call_gemini_text(prompt, api_key, timeout=25).strip()
        return out.strip('"').strip("'").strip() or instruction.strip()
    except Exception:
        return instruction.strip()


def _wa_draft_keyboard(draft_id: str, has_msg: bool = True, msg_count: int = 1) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = []
    if has_msg:
        btn_lbl = f"✅ ابعت ({msg_count} رسائل)" if msg_count > 1 else "✅ ابعت"
        rows.append([
            {"text": btn_lbl, "callback_data": f"send_wa_{draft_id}"},
            {"text": "❌ تجاهل", "callback_data": f"cancel_wa_{draft_id}"},
        ])
        rows.append([
            {"text": "🤖 وجّه الـ AI (أوامر الشات)", "callback_data": f"ai_wa_{draft_id}"},
            {"text": "✍️ رد مخصص", "callback_data": f"custom_wa_{draft_id}"},
        ])
    else:
        rows.append([
            {"text": "🤖 وجّه الـ AI (أوامر الشات)", "callback_data": f"ai_wa_{draft_id}"},
            {"text": "✍️ رد مخصص", "callback_data": f"custom_wa_{draft_id}"},
        ])
        rows.append([
            {"text": "❌ تجاهل", "callback_data": f"cancel_wa_{draft_id}"},
        ])
    return {"inline_keyboard": rows}


def _save_group_draft(
    tg_chat_id: str | int,
    group_target: str,
    message_text: str,
    context_summary: str = "",
    phone: str = "",
) -> dict[str, Any]:
    store = _load_json_store(PENDING_GROUP_DRAFTS_PATH, {"drafts": {}, "awaiting_edit": {}})
    gd_id = uuid.uuid4().hex[:8]
    entry = {
        "draft_id": gd_id,
        "tg_chat_id": str(tg_chat_id),
        "group_target": str(group_target or "customer_service").strip().lower(),
        "message": str(message_text or "").strip(),
        "context_summary": str(context_summary or "").strip()[:260],
        "phone": str(phone or "").strip(),
        "created_at": datetime.now(BH_TZ).strftime("%Y-%m-%d %H:%M"),
    }
    store.setdefault("drafts", {})[gd_id] = entry
    if len(store["drafts"]) > 80:
        keys = list(store["drafts"].keys())[-80:]
        store["drafts"] = {k: store["drafts"][k] for k in keys}
    _save_json_store(PENDING_GROUP_DRAFTS_PATH, store)
    return entry


def _clear_awaiting_modes(chat_id: str | int, from_user_id: str | int = "") -> None:
    """Clear any active awaiting_edit / awaiting_ai_wa / awaiting_custom_wa pointers for this chat & user
    so button switches, anonymous group admins, and slash commands never collide."""
    cid_s = str(chat_id)
    wkey = f"{cid_s}:{from_user_id}" if str(from_user_id or "").strip() else ""
    keys_to_clear = {cid_s}
    if wkey:
        keys_to_clear.add(wkey)

    gstore = _load_json_store(PENDING_GROUP_DRAFTS_PATH, {"drafts": {}, "awaiting_edit": {}})
    g_await = gstore.get("awaiting_edit") or {}
    g_dirty = False
    for k in list(g_await.keys()):
        if k in keys_to_clear or k.startswith(f"{cid_s}:"):
            g_await.pop(k, None)
            g_dirty = True
    if g_dirty:
        _save_json_store(PENDING_GROUP_DRAFTS_PATH, gstore)

    wstore = _load_json_store(
        PENDING_WA_DRAFTS_PATH,
        {"drafts": {}, "active_by_chat": {}, "awaiting_custom_wa": {}, "awaiting_ai_wa": {}},
    )
    w_dirty = False
    for map_name in ("awaiting_custom_wa", "awaiting_ai_wa"):
        amap = wstore.get(map_name) or {}
        for k in list(amap.keys()):
            if k in keys_to_clear or k.startswith(f"{cid_s}:"):
                amap.pop(k, None)
                w_dirty = True
    if w_dirty:
        _save_json_store(PENDING_WA_DRAFTS_PATH, wstore)


def _group_edit_markup(gd_id: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "✏️ تعديل الاقتراح (وتعليم البوت)", "callback_data": f"edit_grp_{gd_id}"}]
        ]
    }


def _suggest_reply_for_chat_llm(
    ch: dict[str, Any],
    quick_replies: list[dict[str, Any]],
    api_key: str,
) -> dict[str, Any]:
    """Use Gemini to read full thread context (+ live invoice page metadata) and recommend replies."""
    ctx_blob = _format_chat_context(ch, max_msgs=10)
    inv_url = str(ch.get("latest_invoice_url") or "").strip()
    inv_no = str(ch.get("latest_invoice_no") or "").strip()
    inv_amt = ch.get("latest_invoice_amount")
    inv_sent = str(ch.get("latest_invoice_sent_at") or "").strip()
    inv_meta = fetch_invoice_metadata(inv_url) if inv_url else {}
    if inv_no or inv_url:
        parts = []
        if inv_no:
            parts.append(f"رقم الفاتورة: {inv_no}")
        if inv_meta.get("branch"):
            parts.append(f"الفرع: {inv_meta['branch']}")
        if inv_meta.get("invoice_date") or inv_sent:
            parts.append(f"التاريخ: {inv_meta.get('invoice_date') or inv_sent}")
        if inv_meta.get("service_type"):
            parts.append(f"نوع الخدمة: {inv_meta['service_type']}")
        if inv_amt is not None:
            parts.append(f"المبلغ: {float(inv_amt):.3f} BHD")
        if inv_meta.get("items"):
            parts.append(f"الأصناف: {inv_meta['items']}")
        if inv_url:
            parts.append(f"الرابط: {inv_url}")
        ctx_blob = "[بيانات أحدث فاتورة في الشات: " + " | ".join(parts) + "]\n" + ctx_blob
    if not api_key:
        return {"summary": ctx_blob, "messages": [], "qr_labels": [], "source": "none", "group_escalation_en": ""}

    qr_catalog = "\n".join(
        f"ID={q.get('id')} | shortcut=\\{q.get('shortcut') or ''} | title={q.get('title') or ''} | preview={str(q.get('body') or '').replace(chr(10), ' ')[:140]}"
        for q in quick_replies[:80]
    )
    learned_block = format_learned_replies_prompt(max_items=20)
    learned_grp_block = format_learned_group_messages_prompt(max_items=10)
    now_bh_str = datetime.now(BH_TZ).strftime("%Y-%m-%d %H:%M")
    prompt = (
        "أنت مساعد خدمة عملاء ذكي لـ 1991 Laundry في البحرين.\n"
        f"التاريخ والوقت الحالي في البحرين: {now_bh_str}\n"
        "**قاعدة الأسلوب**: استخدم كلاماً **مختصراً، راقياً، غير مبتذل، وبلهجة بحرينية بيضاء** سواء في الملخص الموجه لحازم/مصطفى أو في الرد المقترح للعميل (وتجنب المبالغات والعبارات المتكلّفة).\n"
        "اقرأ سياق المحادثة الكامل للعميل بتركيز شديد (كل الرسائل فوق وتحت، ومن المرسل: [عميل] أم [1991]، وهل العميل دفع أم لسه، وهل توجد فاتورة وتاريخها، وهل بيسأل أم بيشكر) ثم اختر أفضل رد من قائمة الـ Quick Replies الرسمية:\n"
        "- **الأولوية الأولى**: إذا كان يوجد رد مشابه جداً في قائمة **الردود المخصصة التي علّمك إياها حازم/مصطفى** بالأسفل، طبّقه بنفس الأسلوب والصياغة في `custom_bahraini` (واترك `qr_ids` فاضية إلا إذا كان الرد المعلّم يطابق Quick Reply رسمي).\n"
        "- **الأولوية الثانية**: الـ Quick Replies الرسمية (`\\`) خاصة لأوقات عمل الفروع والأسعار والروابط.\n"
        "- **انتبه جداً لحالة الدفع**: إذا العميل أرسل إيصال دفع / صورة تحويل / قال 'تم / دفعت / حولت / paid' بعد الفاتورة -> **ممنوع** تختار رد رقم البنفت! اختر رد **'عليكم بالعافية / الله يغنيكم'** من الـ Quick Replies (أو اكتبه في `custom_bahraini`).\n"
        "- فقط إذا العميل يسأل كيف يدفع أو لم يدفع بعد -> اختر رد رقم البنفت.\n"
        "- **قاعدة زيادة المبيعات**: أي عميل سأل عن **الأسعار** أو **العروض** (حتى لو البوت رد عليه بالأسعار/العروض وسكت بدون ما يطلب الرابط) ولم يُرسل له رابط الطلب (`#41`) بعد -> صنّفه `auto_quick_reply` واختر `qr_ids: [41]` (أو الأسعار/العروض + `41` إذا لم تُرسل له بعد) عشان نسهل عليه يطلب!\n"
        "- **قاعدة مشكلة رابط الطلب**: إذا أُرسل للعميل رابط الطلب أو سؤال 'قدرتوا تسووا الطلب ؟' وقال إن الرابط لا يعمل / فيه مشكلة / ما قدر يطلب / قال 'لا' -> صنّفه `auto_quick_reply` واختر `qr_ids: [42]` (`زودنا` — أو `43` للملابس، أو `8` للإنجليزي) لأخذ بيانات الطلب يدوياً!\n"
        "- **لا تصنّف `no_reply`** لعميل تصفح الأسعار أو العروض بدون ما يوصله رابط الطلب (`deliverymanagement.dilmun-erp.com/new-order`)!\n"
        "- **قاعدة سؤال الجاهزية (Ready Check)**: إذا سأل العميل «هل الجوتي/الطلب جاهز؟ / متى يجهز؟ / ready?» وبيانات الفاتورة موجودة أعلاه (التاريخ + نوع الخدمة)، طبّق قاعدة الجاهزية فوراً واكتب الرد المقترح المختصر باللهجة البحرينية البيضاء في `custom_bahraini` (مثلاً: 'طلبكم جاهز للاستلام بإذن الله' أو 'يجهز اليوم الساعة 8:30 مساءً بإذن الله') — **لا تترك `custom_bahraini` فارغاً**! وإذا العميل مستعجل أو منزعج أن الطلب تأخر عن موعده، اكتب أيضاً رسالة تصعيد إنجليزية للفرع المذكور في الفاتورة في `group_escalation_en`.\n"
        "- فقط إذا لم يوجد أي Quick Reply أو رد معلّم مناسب، اترك `qr_ids` فاضية واكتب رد مختصر وراقٍ بلهجة بحرينية بيضاء (أو إنجليزي مختصر إذا كتب بالإنجليزي) في `custom_bahraini`.\n\n"
        f"{CS_PLAYBOOK_SUMMARY}\n\n"
        + (f"{learned_block}\n\n" if learned_block else "")
        + (f"{learned_grp_block}\n\n" if learned_grp_block else "")
        + f"=== قائمة الـ Quick Replies المتاحة ===\n{qr_catalog or '(غير متاحة حالياً)'}\n\n"
        f"=== محادثة العميل ({ch.get('name')} — {ch.get('phone')}) ===\n{ctx_blob}\n\n"
        "صنّف المحادثة أيضاً في حقل `triage` إلى واحد من 3 قيم فقط:\n"
        "- `no_reply`: العميل ما يحتاج أي رد (قال اوك/تمام/شكراً/تسلم/👍/Alright/reaction/sticker، أو خلّص حجزه في البوت، أو رسالة سبام).\n"
        "- `auto_quick_reply`: استفسار روتيني بسيط وآمن 100% يخلص بالـ Quick Replies الرسمية (أسعار، أوقات عمل، مواقع الفروع، رسوم التوصيل، رابط الطلب، ترحيب عام لطلب موظف بلا نص، أو 'عليكم بالعافية الله يغنيكم' بعد الدفع). ممنوع تماماً استخدامه لو في شكوى أو تلف أو بقع أو استفسار جاهزية بدون فاتورة واضحة أو تغيير موعد/موقع أو فويس/صورة.\n"
        "- `needs_human`: يحتاج تدخّل حازم شخصياً (شكوى/تلف/تغيّر لون/بقع/مفقود، سؤال هل الجوتي جاهز بدون فاتورة واضحة، تغيير موعد أو موقع توصيل، فويس، صورة بدون نص واضح، أو طلب خاص).\n"
        "- **رسالة مقترحة للجروب (`group_escalation_en` + `group_target`)**: إذا كان العميل يشتكي أو يحتاج متابعة من جروب معيّن، حدّد **`group_target`** بقيمة واحدة من: `complaints` (شكوى/تعويض/Happy Points/تلف)، `customer_service` (متابعة عامة/رقم خاطئ على الريسيت)، `delivery` (استلام/توصيل/تأجيل)، `branch` (تأكد مباشر من فرع). واكتب في `group_escalation_en` رسالة **قصيرة جداً، طبيعية، كأن إنسان كتبها وليس AI، بالبحريني البسيط (أو إنجليزي مختصر لو يخص فرع/مندوب)**، بدون كلام زايد أو كلمات مثل \"شباب\" أو \"جيكو\" لو موجهة للمدير، وبدون تنسيق مبالغ فيه — ابدأ بـ `@رقم_الفرع` (أو `@Delivery`) لو لفرع/دليفري، وحط رقم العميل والمشكلة باختصار ورابط الفاتورة إن وُجد! وإذا لا تحتاج رسالة لجروب اترك `group_escalation_en` فارغة `\"\"`.\n\n"
        "أرجع JSON فقط بدون markdown:\n"
        '{"triage": "needs_human", "summary": "ملخص مختصر بلهجة بحرينية بيضاء راقية للسياق", "action": "الأكشن المطلوب من حازم بجملة قصيرة ومباشرة", "use_learned": false, "qr_ids": [9, 12], "custom_bahraini": "", "group_target": "customer_service", "group_escalation_en": ""}'
    )
    try:
        raw_out = _call_gemini_text(prompt, api_key, timeout=25)
        m = re.search(r"\{.*\}", raw_out, re.DOTALL)
        if not m:
            return {"triage": "needs_human", "summary": raw_out.strip() or ctx_blob, "action": "", "messages": [], "qr_labels": [], "source": "none", "group_escalation_en": ""}
        parsed = json.loads(m.group(0))
        triage = str(parsed.get("triage") or "needs_human").strip().lower()
        if triage not in ("no_reply", "auto_quick_reply", "needs_human"):
            triage = "needs_human"
        # Hard safety guardrail: NEVER auto-reply or silence complaints, damage, voice/images, or delivery changes
        latest_in = str(ch.get("latest_inbound_text") or "").strip()
        if re.search(
            r"(خرب|اخترب|تلف|دمج|بقعة|بقع|تغير|تغيّر|مفقود|ضايع|شكوى|تعويض|غاضب|معصب|جاهز|تأجيل|أجل|تغيير|تغير الموعد|damage|stain|lost|missing|refund|complaint|angry|ready|delay|change|reschedule|\[audio\]|\[image\]|😡|😠)",
            latest_in,
            re.I,
        ):
            triage = "needs_human"
        summary = str(parsed.get("summary") or "").strip() or ctx_blob
        action_txt = str(parsed.get("action") or "").strip()
        group_target = str(parsed.get("group_target") or "customer_service").strip().lower()
        if group_target not in _GROUP_TARGET_LABELS:
            group_target = "customer_service"
        group_esc = _replace_branch_mentions_with_numbers(str(parsed.get("group_escalation_en") or "").strip())
        use_learned = bool(parsed.get("use_learned"))
        custom = str(parsed.get("custom_bahraini") or "").strip()
        if use_learned and custom:
            return {
                "triage": triage,
                "summary": summary,
                "action": action_txt,
                "messages": [custom],
                "qr_labels": ["🧠 رد متعلّم من حازم/مصطفى"],
                "source": "learned",
                "group_target": group_target,
                "group_escalation_en": group_esc,
            }
        qr_ids = [str(x).strip() for x in (parsed.get("qr_ids") or []) if str(x).strip()]
        chosen_msgs: list[str] = []
        chosen_labels: list[str] = []
        qr_by_id = {str(q.get("id")): q for q in quick_replies}
        for qid in qr_ids[:3]:
            qobj = qr_by_id.get(qid)
            if qobj and str(qobj.get("body") or "").strip():
                chosen_msgs.append(str(qobj["body"]).strip())
                lbl = str(qobj.get("title") or qobj.get("shortcut") or f"QR #{qid}").strip()
                if qobj.get("shortcut"):
                    lbl = f"\\{qobj['shortcut']} ({qobj.get('title') or qid})"
                chosen_labels.append(lbl)
        if chosen_msgs:
            return {"triage": triage, "summary": summary, "action": action_txt, "messages": chosen_msgs, "qr_labels": chosen_labels, "source": "quick_reply", "group_target": group_target, "group_escalation_en": group_esc}
        if custom:
            return {"triage": triage, "summary": summary, "action": action_txt, "messages": [custom], "qr_labels": ["رد بحريني مخصص"], "source": "custom", "group_target": group_target, "group_escalation_en": group_esc}
        return {"triage": triage, "summary": summary, "action": action_txt, "messages": [], "qr_labels": [], "source": "none", "group_target": group_target, "group_escalation_en": group_esc}
    except Exception:
        return {"triage": "needs_human", "summary": ctx_blob, "action": "", "messages": [], "qr_labels": [], "source": "none", "group_escalation_en": ""}


def _get_today_seq_state() -> dict[str, Any]:
    """2-day rolling reference code table so Hazem can reference '#1, #2, ...' across multiple reports."""
    state = _load_json_store(INBOX_STATE_PATH, {"seen_inbound_ids": []})
    today_dt = datetime.now(BH_TZ).date()
    today_bh = today_dt.isoformat()
    start_str = str(state.get("daily_seq_date") or "").strip()
    need_reset = True
    if start_str:
        try:
            start_dt = date.fromisoformat(start_str)
            if 0 <= (today_dt - start_dt).days < 2:
                need_reset = False
        except ValueError:
            need_reset = True
    if need_reset:
        state["daily_seq_date"] = today_bh
        state["daily_seq_counter"] = 0
        state["daily_seq_map"] = {}
        _save_json_store(INBOX_STATE_PATH, state)
    return state


def _assign_daily_seq_number(ch: dict[str, Any], summary: str = "") -> int:
    """Assign (or reuse within the 2-day rolling window) a stable #code for this conversation."""
    state = _get_today_seq_state()
    smap = state.setdefault("daily_seq_map", {})
    cid = ch.get("conv_id")
    phone = str(ch.get("phone") or "").strip()
    now_hm = datetime.now(BH_TZ).strftime("%H:%M")

    # Reuse existing code if this conv_id (or same phone) already has one in the current 2-day window
    for k, entry in smap.items():
        if not isinstance(entry, dict):
            continue
        if (cid is not None and entry.get("conv_id") == cid) or (phone and entry.get("phone") == phone):
            entry["name"] = str(ch.get("name") or entry.get("name") or "عميل").strip()
            if summary:
                entry["summary"] = str(summary).replace("\n", " ")[:160]
            entry["at"] = now_hm
            _save_json_store(INBOX_STATE_PATH, state)
            return int(entry.get("num") or k)

    num = int(state.get("daily_seq_counter") or 0) + 1
    state["daily_seq_counter"] = num
    smap[str(num)] = {
        "num": num,
        "conv_id": cid,
        "phone": phone,
        "name": str(ch.get("name") or "عميل").strip(),
        "summary": str(summary or "").replace("\n", " ")[:160],
        "at": now_hm,
    }
    _save_json_store(INBOX_STATE_PATH, state)
    return num


def _lookup_daily_seq(num: int | str) -> dict[str, Any] | None:
    key = re.sub(r"\D+", "", str(num or ""))
    if not key:
        return None
    state = _get_today_seq_state()
    hit = (state.get("daily_seq_map") or {}).get(key)
    return hit if isinstance(hit, dict) else None


def _format_today_seq_index(limit: int = 35) -> str:
    state = _get_today_seq_state()
    smap = state.get("daily_seq_map") or {}
    if not smap:
        return "(لم تصل رسائل عملاء مرقّمة اليوم بعد)"
    keys = sorted((int(k) for k in smap if str(k).isdigit()), reverse=True)[:limit]
    lines = []
    for k in reversed(keys):
        e = smap[str(k)]
        lines.append(
            f"#{k} ({e.get('at', '')}): {e.get('name')} ({e.get('phone')}) [conv_id={e.get('conv_id')}] — {e.get('summary', '')[:90]}"
        )
    return "\n".join(lines)


def _save_wa_draft(
    tg_chat_id: str | int,
    conv_id: int | None,
    phone: str,
    customer_name: str,
    bahraini_message: str,
    messages: list[str] | None = None,
    context_summary: str = "",
) -> dict[str, Any]:
    store = _load_json_store(PENDING_WA_DRAFTS_PATH, {"drafts": {}, "active_by_chat": {}})
    draft_id = uuid.uuid4().hex[:8]
    msg_list = [str(m).strip() for m in (messages or []) if str(m).strip()]
    if not msg_list and str(bahraini_message or "").strip():
        msg_list = [str(bahraini_message).strip()]
    draft = {
        "draft_id": draft_id,
        "tg_chat_id": str(tg_chat_id),
        "conv_id": conv_id,
        "phone": str(phone or "").strip(),
        "customer_name": str(customer_name or "عميل").strip(),
        "message": str(bahraini_message or "").strip() or ("\n\n---\n\n".join(msg_list)),
        "messages": msg_list,
        "context_summary": str(context_summary or "").strip(),
        "status": "pending",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    store.setdefault("drafts", {})[draft_id] = draft
    store.setdefault("active_by_chat", {})[str(tg_chat_id)] = draft_id
    store.setdefault("active_by_chat", {})["team_shared"] = draft_id
    # Keep last 40 drafts to avoid unbounded growth
    if len(store["drafts"]) > 40:
        for old_k in list(store["drafts"].keys())[:-40]:
            store["drafts"].pop(old_k, None)
    _save_json_store(PENDING_WA_DRAFTS_PATH, store)
    return draft


def _get_active_wa_draft(tg_chat_id: str | int) -> dict[str, Any] | None:
    store = _load_json_store(PENDING_WA_DRAFTS_PATH, {"drafts": {}, "active_by_chat": {}})
    did = store.get("active_by_chat", {}).get("team_shared") or store.get("active_by_chat", {}).get(str(tg_chat_id))
    if not did:
        return None
    d = store.get("drafts", {}).get(did)
    if d and d.get("status") == "pending":
        return d
    return None


def _save_campaign_draft(
    tg_chat_id: str | int,
    campaign_name: str,
    tag_name: str,
    sender: str,
    template_name: str,
    schedule_date: str,
    schedule_time: str,
    matched_recipients: int,
) -> dict[str, Any]:
    store = _load_json_store(PENDING_CAMPAIGNS_PATH, {"campaigns": {}})
    cid = uuid.uuid4().hex[:8]
    item = {
        "camp_draft_id": cid,
        "tg_chat_id": str(tg_chat_id),
        "campaign_name": str(campaign_name).strip(),
        "tag_name": str(tag_name).strip(),
        "sender": str(sender).strip(),
        "template_name": str(template_name).strip(),
        "schedule_date": str(schedule_date).strip(),
        "schedule_time": str(schedule_time).strip() or "08:00",
        "matched_recipients": int(matched_recipients or 0),
        "status": "pending",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    store.setdefault("campaigns", {})[cid] = item
    _save_json_store(PENDING_CAMPAIGNS_PATH, store)
    return item


def _save_tag_draft(
    tg_chat_id: str | int,
    tag_name: str,
    batch_count: int,
    untagged_total: int,
) -> dict[str, Any]:
    store = _load_json_store(PENDING_TAGS_PATH, {"batches": {}})
    tid = uuid.uuid4().hex[:8]
    item = {
        "tag_draft_id": tid,
        "tg_chat_id": str(tg_chat_id),
        "tag_name": str(tag_name).strip(),
        "batch_count": int(batch_count or 0),
        "untagged_total": int(untagged_total or 0),
        "status": "pending",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    store.setdefault("batches", {})[tid] = item
    _save_json_store(PENDING_TAGS_PATH, store)
    return item

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

CONFIG_PATH = DATA_DIR / "telegram_config.json"


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        return {}
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict[str, Any]) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def interactive_setup() -> None:
    print("========================================================")
    print("  1991 Laundry — Telegram Bot Local Setup")
    print("========================================================")
    print("1) Open Telegram -> @BotFather -> /newbot")
    print("2) Copy the HTTP API token and paste it below (saved locally only).")
    print("")
    token = getpass.getpass("Paste Bot Token (input hidden): ").strip()
    if not token or ":" not in token:
        print("Invalid bot token format. Setup cancelled.")
        sys.exit(1)

    interval_raw = input("Check interval in minutes [default 30]: ").strip()
    try:
        interval = max(5, int(interval_raw)) if interval_raw else 30
    except ValueError:
        interval = 30

    # Verify token via getMe without printing the token
    resp = requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=15)
    info = resp.json()
    if not info.get("ok"):
        print("Telegram rejected the token. Please double-check it in @BotFather.")
        sys.exit(1)

    bot_username = info["result"].get("username", "")
    save_config(
        {
            "bot_token": token,
            "chat_id": "",
            "bot_username": bot_username,
            "check_interval_minutes": interval,
            "enabled_auto_playwright_sync": False,
        }
    )
    print(f"\n[OK] Connected to @{bot_username}!")
    print("Now run start_telegram_bot.bat and send /start to your bot on Telegram.")
    print("The very first /start message will lock the bot to your personal account.")


class TelegramAPI:
    def __init__(self, token: str) -> None:
        self.base = f"https://api.telegram.org/bot{token}"
        self.file_base = f"https://api.telegram.org/file/bot{token}"

    def call(self, method: str, payload: dict[str, Any] | None = None, timeout: int = 35) -> dict[str, Any]:
        resp = requests.post(f"{self.base}/{method}", json=payload or {}, timeout=timeout)
        return resp.json()

    def send_message(
        self,
        chat_id: str | int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str = "",
        disable_web_page_preview: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if disable_web_page_preview:
            payload["disable_web_page_preview"] = True
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self.call("sendMessage", payload)

    def send_photo_bytes(self, chat_id: str | int, photo_bytes: bytes, caption: str = "") -> dict[str, Any]:
        resp = requests.post(
            f"{self.base}/sendPhoto",
            data={"chat_id": chat_id, "caption": caption},
            files={"photo": ("qr.png", photo_bytes, "image/png")},
            timeout=35,
        )
        return resp.json()

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})

    def edit_message(self, chat_id: str | int, message_id: int, text: str) -> None:
        self.call("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text})

    def delete_message(self, chat_id: str | int, message_id: int) -> None:
        self.call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    def download_photo(self, file_id: str, dest_dir: Path) -> str:
        info = self.call("getFile", {"file_id": file_id})
        file_path = info.get("result", {}).get("file_path")
        if not file_path:
            return ""
        ext = Path(file_path).suffix or ".jpg"
        dest_dir.mkdir(parents=True, exist_ok=True)
        fname = f"tg_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}{ext}"
        dest = dest_dir / fname
        r = requests.get(f"{self.file_base}/{file_path}", timeout=30)
        r.raise_for_status()
        dest.write_bytes(r.content)
        return f"uploads/{fname}"

    def download_file_bytes(self, file_id: str) -> tuple[bytes, str]:
        info = self.call("getFile", {"file_id": file_id})
        file_path = info.get("result", {}).get("file_path")
        if not file_path:
            raise RuntimeError("Could not resolve Telegram file path.")
        r = requests.get(f"{self.file_base}/{file_path}", timeout=45)
        r.raise_for_status()
        return r.content, file_path


def get_gemini_api_key(cfg: dict[str, Any] | None = None) -> str:
    data = cfg if cfg is not None else load_config()
    return str(data.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY") or "").strip()


def analyze_customer_media_with_gemini(
    media_url: str,
    media_type: str,
    api_key: str,
    mime_type: str = "",
) -> str:
    """Download an inbound WhatsApp voice/audio or video from Dilmun ERP S3 and analyze it with Gemini."""
    if not media_url or not api_key:
        return ""
    mtype = str(media_type or "").lower()
    if mtype not in ("audio", "voice", "video"):
        return ""
    try:
        r = requests.get(media_url, timeout=25)
        r.raise_for_status()
        raw_bytes = r.content
        if not raw_bytes or len(raw_bytes) > 10 * 1024 * 1024:
            return ""
        content_mime = str(r.headers.get("content-type") or mime_type or "").split(";")[0].strip()
        if mtype in ("audio", "voice"):
            clean_mime = content_mime if content_mime.startswith("audio/") else "audio/ogg"
            transcript = transcribe_audio_with_gemini(raw_bytes, clean_mime, api_key)
            return f'🎤 الفويس: "{transcript[:240]}"' if transcript else ""
        # Video summary
        clean_mime = content_mime if content_mime.startswith("video/") else "video/mp4"
        b64_vid = base64.b64encode(raw_bytes).decode("utf-8")
        prompt = "لخّص ما يظهر أو يُقال في هذا الفيديو المرسل من عميل إلى مغسلة 1991 Laundry بسطر واحد مختصر بالعربي فقط."
        for mdl in ("gemini-3.5-flash-lite", "gemini-2.5-flash"):
            resp = requests.post(
                "https://generativelanguage.googleapis.com/v1beta/interactions",
                headers={
                    "x-goog-api-key": api_key,
                    "Content-Type": "application/json",
                    "Api-Revision": "2026-05-20",
                },
                json={
                    "model": mdl,
                    "input": [
                        {"type": "text", "text": prompt},
                        {"type": "video", "data": b64_vid, "mime_type": clean_mime},
                    ],
                },
                timeout=45,
            )
            try:
                data = resp.json()
            except ValueError:
                data = {}
            if resp.status_code < 400 and not data.get("error"):
                texts: list[str] = []
                for step in data.get("steps") or []:
                    if step.get("type") == "model_output":
                        for part in step.get("content") or []:
                            if part.get("type") == "text" and part.get("text"):
                                texts.append(part["text"].strip())
                out = " ".join(texts).strip()
                return f'🎥 الفيديو: "{out[:240]}"' if out else ""
        return ""
    except Exception:
        return ""


def analyze_customer_image_with_gemini(
    image_url: str,
    api_key: str,
    mime_type: str = "image/jpeg",
    invoice_amount: float | None = None,
    invoice_no: str = "",
) -> dict[str, Any]:
    """Download an inbound WhatsApp image and analyze it with Gemini Vision.
    Detects BenefitPay/bank transfer receipts and verifies exact amount match against the latest invoice.
    """
    if not image_url or not api_key:
        return {"ok": False, "image_type": "unknown", "is_payment_receipt": False, "summary_ar": ""}
    try:
        img_resp = requests.get(image_url, timeout=20)
        img_resp.raise_for_status()
        img_bytes = img_resp.content
        if not img_bytes or len(img_bytes) > 8 * 1024 * 1024:
            return {"ok": False, "image_type": "unknown", "is_payment_receipt": False, "summary_ar": ""}
        clean_mime = str(img_resp.headers.get("content-type") or mime_type or "image/jpeg").split(";")[0].strip()
        if not clean_mime.startswith("image/"):
            clean_mime = "image/jpeg"
        b64_img = base64.b64encode(img_bytes).decode("utf-8")

        prompt = (
            "افحص هذه الصورة المرسلة من عميل إلى مغسلة 1991 Laundry بالبحرين وأرجع JSON فقط بدون أي نص خارجي:\n"
            '{"image_type": "benefit_receipt|shoe_item|damage_photo|invoice|other", '
            '"is_payment_receipt": true/false, '
            '"amount_bhd": 1.400 أو null, '
            '"payment_status": "success|pending|failed|unknown", '
            '"summary_ar": "وصف مختصر جداً للصورة بسطر واحد بالعربي"}\n'
            "قواعد صارمة:\n"
            "- اجعل `is_payment_receipt: true` فقط إذا كانت الصورة إيصال دفع/تحويل بنكي واضح (BenefitPay / Fawri+ / bank transfer).\n"
            "- اكتب `amount_bhd` بدقة تامة بالأرقام الإنجليزية (مثل 1.400 أو 12.650).\n"
            "- لو الصورة حذاء أو ملابس أو بقعة أو تلف، اجعل `is_payment_receipt: false`."
        )
        data: dict[str, Any] = {}
        last_err = ""
        for mdl in ("gemini-3.5-flash-lite", "gemini-2.5-flash"):
            resp = requests.post(
                "https://generativelanguage.googleapis.com/v1beta/interactions",
                headers={
                    "x-goog-api-key": api_key,
                    "Content-Type": "application/json",
                    "Api-Revision": "2026-05-20",
                },
                json={
                    "model": mdl,
                    "input": [
                        {"type": "text", "text": prompt},
                        {"type": "image", "data": b64_img, "mime_type": clean_mime},
                    ],
                },
                timeout=45,
            )
            try:
                data = resp.json()
            except ValueError:
                data = {}
            if resp.status_code < 400 and not data.get("error"):
                last_err = ""
                break
            last_err = (data.get("error") or {}).get("message") or f"HTTP {resp.status_code}"
        if last_err:
            return {"ok": False, "error": last_err, "image_type": "unknown", "is_payment_receipt": False, "summary_ar": ""}

        texts: list[str] = []
        for step in data.get("steps") or []:
            if step.get("type") == "model_output":
                for part in step.get("content") or []:
                    if part.get("type") == "text" and part.get("text"):
                        texts.append(part["text"].strip())
        if not texts and data.get("outputs"):
            for out in reversed(data["outputs"]):
                if out.get("text"):
                    texts.append(str(out["text"]).strip())
                    break
        raw_out = " ".join(texts).strip()
        m = re.search(r"\{.*\}", raw_out, re.DOTALL)
        if not m:
            return {"ok": False, "image_type": "unknown", "is_payment_receipt": False, "summary_ar": raw_out[:120]}
        parsed = json.loads(m.group(0))
        is_rec = bool(parsed.get("is_payment_receipt"))
        amt_raw = parsed.get("amount_bhd")
        paid_amt: float | None = None
        if amt_raw is not None and str(amt_raw).strip() != "":
            try:
                paid_amt = float(str(amt_raw).replace(",", "").strip())
            except ValueError:
                paid_amt = None
        p_status = str(parsed.get("payment_status") or "unknown").strip().lower()
        img_type = str(parsed.get("image_type") or "other").strip().lower()
        summary_ar = str(parsed.get("summary_ar") or "").strip()[:140]

        match_status = "no_invoice"
        diff_bhd: float | None = None
        if is_rec and invoice_amount is not None and paid_amt is not None:
            diff_bhd = round(paid_amt - float(invoice_amount), 3)
            match_status = "match" if abs(diff_bhd) <= 0.005 else "mismatch"

        return {
            "ok": True,
            "image_type": img_type,
            "is_payment_receipt": is_rec,
            "paid_amount_bhd": paid_amt,
            "invoice_amount_bhd": invoice_amount,
            "invoice_no": invoice_no,
            "payment_status": p_status,
            "match_status": match_status,
            "diff_bhd": diff_bhd,
            "summary_ar": summary_ar,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc), "image_type": "unknown", "is_payment_receipt": False, "summary_ar": ""}


def transcribe_audio_with_gemini(
    audio_bytes: bytes, mime_type: str, api_key: str
) -> str:
    """Transcribe Telegram voice/audio using Gemini Interactions API (Egyptian Arabic + English)."""
    b64_audio = base64.b64encode(audio_bytes).decode("utf-8")
    prompt = (
        "فرّغ الكلام المنطوق في التسجيل الصوتي بدقة كما قيل بالضبط (عربي أو إنجليزي أو خليط بينهما، مع كتابة الأرقام والتليفونات بـ 0-9).\n"
        "قاعدة صارمة جداً: لو التسجيل فاضي أو صامت أو مجرد نغمة/ضوضاء بدون كلام بشري واضح، رجّع الكلمة `[EMPTY]` فقط وممنوع تماماً تخمّن أو تألّف أي جملة.\n"
        "رجّع النص المفرّغ فقط بدون أي مقدمات."
    )
    clean_mime = str(mime_type or "audio/ogg").split(";")[0].strip() or "audio/ogg"
    last_err = ""
    data: dict[str, Any] = {}
    for mdl in ("gemini-3.5-flash-lite", "gemini-2.5-flash"):
        resp = requests.post(
            "https://generativelanguage.googleapis.com/v1beta/interactions",
            headers={
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
                "Api-Revision": "2026-05-20",
            },
            json={
                "model": mdl,
                "input": [
                    {"type": "text", "text": prompt},
                    {"type": "audio", "data": b64_audio, "mime_type": clean_mime},
                ],
            },
            timeout=60,
        )
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code < 400 and not data.get("error"):
            last_err = ""
            break
        last_err = (data.get("error") or {}).get("message") or f"HTTP {resp.status_code}"
    if last_err:
        raise RuntimeError(f"Gemini transcription failed: {last_err}")

    texts: list[str] = []
    for step in data.get("steps") or []:
        if step.get("type") == "model_output":
            for part in step.get("content") or []:
                if part.get("type") == "text" and part.get("text"):
                    texts.append(part["text"].strip())
    if not texts and data.get("outputs"):
        for out in reversed(data["outputs"]):
            if out.get("text"):
                texts.append(str(out["text"]).strip())
                break
    out_txt = " ".join(texts).strip()
    if "[EMPTY]" in out_txt.upper() or out_txt in ("...", ".", "-"):
        return ""
    return out_txt


def interactive_voice_setup() -> None:
    print("========================================================")
    print("  1991 Laundry — Voice Support Setup (Gemini API)")
    print("========================================================")
    print("1) Get a free Gemini API key from Google AI Studio:")
    print("   https://aistudio.google.com/apikey")
    print("2) Paste it below (saved locally in data/telegram_config.json only).")
    print("")
    key = getpass.getpass("Paste Gemini API Key (input hidden): ").strip()
    if not key:
        print("No key entered. Cancelled.")
        sys.exit(1)
    cfg = load_config()
    cfg["gemini_api_key"] = key
    save_config(cfg)
    print("\n[OK] Gemini voice transcription enabled for Egyptian Arabic & English!")
    print("Restart start_telegram_bot.bat (or the running bot) and send a voice note.")


def build_status_message() -> str:
    st = get_sync_status()
    k = st["damage_kpis"]
    s = st["snapshot"]
    daily_ok = "Saved ✓" if st["today_daily_report"] else "Not saved yet"

    lines = [
        "1991 Laundry — Status Report",
        "------------------------",
        f"Damage & Loss Open: {k['open_total']} (Overdue >21d: {k['sla_overdue_open']}, Critical: {k['sla_critical_open']})",
        f"Priority Follow-up: Angry {k['angry_open']} | Need Call {k['followup_open']}",
        f"Total Cost: {k['total_cost_formatted']}",
        "",
        f"Today Daily Report ({st['today_iso']}): {daily_ok}",
        f"Inbox Pending Files: {st['inbox_pending_count']}",
        "",
        f"WhatsApp 1d Conversations: {s.get('whatsapp_conversations_1d') if s.get('whatsapp_conversations_1d') is not None else '—'}",
        f"Untagged: {s.get('whatsapp_untagged_count') if s.get('whatsapp_untagged_count') is not None else '—'} | Next Tag: {s.get('next_tag') or '—'}",
        f"Latest Campaign: {s.get('latest_campaign') or '—'} -> Next: {s.get('next_campaign') or '—'}",
        f"DMS Orders Today: {s.get('dms_orders_1d') if s.get('dms_orders_1d') is not None else 'Login needed'}",
        "",
        "Commands: /status /alerts /daily /tasks /sync",
    ]
    return "\n".join(lines)


def build_alerts_message() -> str:
    res = list_cases({"statuses": "open", "sort_by": "sla_urgency"})
    urgent = [c for c in res["cases"] if c["sla_level"] in ("overdue", "critical", "warning") or c["is_angry"]]
    if not urgent:
        return "لا توجد حالات متأخرة أو عملاء متضايقين حالياً."
    lines = ["1991 Laundry — Urgent Follow-up Alerts:"]
    for c in urgent[:10]:
        flags = []
        if c["is_angry"]:
            flags.append("Angry")
        if c["needs_followup"]:
            flags.append("Call")
        flag_txt = f" [{', '.join(flags)}]" if flags else ""
        lines.append(
            f"- {c['case_number']} | {c['customer_name']} ({c['customer_phone'] or '—'}) | {c['sla_label']}{flag_txt}"
        )
    return "\n".join(lines)


def build_daily_message(target_date: str | None = None) -> str:
    sel_date = (target_date or date.today().isoformat()).strip()[:10]
    rows = list_daily_reports(date_from=sel_date, date_to=sel_date, limit=1)
    if rows:
        r = rows[0]
        return (
            f"👔 نسخة المدير ({r['date_dmy']} - {r['weekday_ar']}):\n"
            f"{r['whatsapp_text']}\n\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"{r['detailed_text']}"
        )
    snap = load_erp_snapshot()
    conv = snap.get("whatsapp_conversations_1d") if snap.get("snapshot_date") == sel_date else None
    orders = snap.get("dms_orders_1d") if snap.get("snapshot_date") == sel_date else None
    return (
        f"تقرير يوم {sel_date} لسه ما اتحفظش بأرقام كاملة.\n"
        f"آخر أرقام مسحوبة لنفس اليوم: orders={orders if orders is not None else '—'}, conversations={conv if conv is not None else '—'}\n\n"
        "ابعتلي أرقام اليوم أو قولّي «اعمل استخراج كامل ليوم " + sel_date + "» عشان أسحبه من Dilmun ERP."
    )


def _call_gemini_text(prompt: str, api_key: str, timeout: int = 30) -> str:
    """Call Gemini Interactions API (tries gemini-2.5-flash first, falls back to gemini-3.5-flash-lite)."""
    last_err: Exception | None = None
    for model_name in ("gemini-2.5-flash", "gemini-3.5-flash-lite"):
        try:
            resp = requests.post(
                "https://generativelanguage.googleapis.com/v1beta/interactions",
                headers={
                    "x-goog-api-key": api_key,
                    "Content-Type": "application/json",
                    "Api-Revision": "2026-05-20",
                },
                json={
                    "model": model_name,
                    "input": [{"type": "text", "text": prompt}],
                },
                timeout=timeout,
            )
            data = resp.json()
            if resp.status_code >= 400 or data.get("error"):
                last_err = RuntimeError((data.get("error") or {}).get("message") or f"HTTP {resp.status_code}")
                continue
            texts: list[str] = []
            for step in data.get("steps") or []:
                if step.get("type") == "model_output":
                    for part in step.get("content") or []:
                        if part.get("type") == "text" and part.get("text"):
                            texts.append(part["text"].strip())
            if not texts and data.get("outputs"):
                for out in reversed(data["outputs"]):
                    if out.get("text"):
                        texts.append(str(out["text"]).strip())
                        break
            out_str = " ".join(texts).strip()
            if out_str:
                return out_str
        except Exception as exc:
            last_err = exc
            continue
    if last_err:
        raise last_err
    return ""


def _append_history(chat_id: str | int, role: str, text: str) -> None:
    key = str(chat_id)
    hist = CHAT_HISTORY.setdefault(key, [])
    hist.append({"role": role, "text": str(text or "")[:2400]})
    if len(hist) > MAX_HISTORY_TURNS:
        CHAT_HISTORY[key] = hist[-MAX_HISTORY_TURNS:]


def _execute_agent_tool(
    tool: str,
    args: dict[str, Any],
    chat_id: str | int = "",
    photo_rel: str = "",
) -> dict[str, Any]:
    """Execute one real 1991 Laundry tool and return structured JSON result."""
    today_iso = date.today().isoformat()
    if tool == "get_status":
        st = get_sync_status()
        return {
            "today_iso": st["today_iso"],
            "damage_kpis": st["damage_kpis"],
            "today_daily_saved": bool(st["today_daily_report"]),
            "inbox_pending": st["inbox_pending_count"],
            "snapshot": st["snapshot"],
        }

    if tool == "get_daily_report":
        sel_d = str(args.get("date") or today_iso).strip()[:10]
        rows = list_daily_reports(date_from=sel_d, date_to=sel_d, limit=1)
        if rows:
            r = rows[0]
            return {
                "found": True,
                "report_date": r["report_date"],
                "date_dmy": r["date_dmy"],
                "weekday_ar": r["weekday_ar"],
                "manager_whatsapp_text": r["whatsapp_text"],
                "my_detailed_text": r["detailed_text"],
                "complaint_summary": r.get("complaint_summary", ""),
                "details": r.get("details") or {},
            }
        recent = list_daily_reports(limit=5)
        return {
            "found": False,
            "date": sel_d,
            "recent_saved_dates": [r["report_date"] for r in recent],
        }

    if tool == "update_daily_report":
        sel_d = str(args.get("date") or today_iso).strip()[:10]
        existing = list_daily_reports(date_from=sel_d, date_to=sel_d, limit=1)
        payload = dict(existing[0]) if existing else {"report_date": sel_d}
        mapping = {
            "orders": "orders_count",
            "orders_count": "orders_count",
            "conversations": "conversations_count",
            "conversations_count": "conversations_count",
            "reservice": "reservice_count",
            "reservice_count": "reservice_count",
            "refix": "refix_count",
            "refix_count": "refix_count",
            "refix_is_old": "refix_is_old",
            "other_complaints": "other_complaints",
            "complaint_summary": "complaint_summary",
            "wipes": "wipes_inquiries",
            "wipes_inquiries": "wipes_inquiries",
            "offers": "offers_inquiries",
            "offers_inquiries": "offers_inquiries",
            "numbers": "contact_numbers",
            "contact_numbers": "contact_numbers",
        }
        for k, v in (args or {}).items():
            if k in mapping and v is not None:
                payload[mapping[k]] = v
        payload["is_sample"] = 0
        payload["report_date"] = sel_d
        saved = upsert_daily_report(payload)
        return {
            "saved": True,
            "report_date": saved["report_date"],
            "manager_whatsapp_text": saved["whatsapp_text"],
            "my_detailed_text": saved["detailed_text"],
        }

    if tool == "auto_extract_day":
        sel_d = str(args.get("date") or today_iso).strip()[:10]
        tag = str(args.get("campaign_tag") or "").strip() or None
        sig = pull_daily_report_signals(target_date=sel_d, campaign_tag=tag, headless=True)
        if not sig.get("connected"):
            return {"ok": False, "error": sig.get("error") or "Sessions expired. Click Login Browser once."}
        existing = list_daily_reports(date_from=sel_d, date_to=sel_d, limit=1)
        base = dict(existing[0]) if existing else {"report_date": sel_d}
        match = sig.get("match") or {}
        if sig.get("orders_count") is not None:
            base["orders_count"] = sig["orders_count"]
        if sig.get("conversations_count") is not None:
            base["conversations_count"] = sig["conversations_count"]
        base["wipes_inquiries"] = sig.get("wipes_inquiries", 0)
        base["reservice_count"] = sig.get("reservice_count", 0)
        base["refix_count"] = sig.get("refix_count", 0)
        base["other_complaints"] = sig.get("other_complaints", 0)
        base["complaint_summary"] = sig.get("complaint_summary", "")
        base["offers_inquiries"] = match.get("offers_count", 0)
        base["contact_numbers"] = match.get("numbers_text", "")
        base["details"] = {
            "signal_details": sig.get("signal_details") or [],
            "campaign_breakdown": match.get("campaign_breakdown") or [],
        }
        base["is_sample"] = 0
        saved = upsert_daily_report(base)
        return {
            "ok": True,
            "report_date": saved["report_date"],
            "manager_whatsapp_text": saved["whatsapp_text"],
            "my_detailed_text": saved["detailed_text"],
            "signals": {
                "scanned_inbound_chats": sig.get("scanned_inbound_chats", 0),
                "campaign_breakdown": match.get("campaign_breakdown") or [],
                "signal_details": sig.get("signal_details") or [],
                "notes": sig.get("notes") or [],
            },
        }

    if tool == "list_cases":
        st_filter = str(args.get("status") or "open")
        urgent_only = bool(args.get("urgent_only"))
        res = list_cases({"statuses": st_filter, "sort_by": "sla_urgency"})
        rows = res["cases"]
        if urgent_only:
            rows = [c for c in rows if c["sla_level"] in ("overdue", "critical", "warning") or c["is_angry"]]
        compact = [
            {
                "case_number": c["case_number"],
                "customer_name": c["customer_name"],
                "phone": c["customer_phone"],
                "item": c["item_description"],
                "issue": c["issue_label"],
                "status": c["status"],
                "limit_21d": c["sla_label"],
                "angry": bool(c["is_angry"]),
                "cost_bhd": c["cost_bhd_formatted"],
            }
            for c in rows[:10]
        ]
        return {"count": len(rows), "cases": compact}

    if tool == "add_damage_case":
        raw_t = str(args.get("raw_text") or "").strip()
        if not raw_t and not photo_rel:
            return {"ok": False, "error": "Complaint text or photo required."}
        parsed_c = parse_random_complaint(raw_t or "شكوى واردة مع صورة")
        if photo_rel:
            parsed_c["after_image"] = photo_rel
        created = create_case(parsed_c)
        _sync_phone_damaged_label_bg(created.get("customer_phone", ""))
        return {
            "ok": True,
            "case_number": created["case_number"],
            "customer_name": created["customer_name"],
            "phone": created["customer_phone"],
            "item": created["item_description"],
            "issue": created["issue_label"],
            "limit_21d": created["sla_label"],
        }

    if tool == "update_damage_case":
        ref = str(args.get("case_ref") or "").strip()
        if not ref:
            return {"ok": False, "error": "محتاج رقم الحالة مثل CASE-001."}
        updates = {k: v for k, v in args.items() if k != "case_ref" and v is not None and v != ""}
        updated = update_case(ref, updates)
        if not updated:
            return {"ok": False, "error": f"مفيش حالة بالرقم {ref}."}
        _sync_phone_damaged_label_bg(updated.get("customer_phone", ""))
        return {
            "ok": True,
            "case_number": updated["case_number"],
            "customer_name": updated["customer_name"],
            "phone": updated["customer_phone"],
            "status": updated["status"],
            "resolution": updated.get("resolution_type"),
            "cost_bhd": updated["cost_bhd_formatted"],
            "damaged_label_sync": "scheduled",
        }

    if tool == "sync_damaged_labels":
        return _reconcile_all_damaged_labels()

    if tool == "preview_wa_damage_sync":
        days = int(args.get("days") or 35)
        dg = str(args.get("damage_group") or "").strip()
        bg = str(args.get("before_group") or "").strip()
        txt, markup = _build_damage_sync_preview_response(chat_id, days=days, damage_group=dg, before_group=bg)
        out_res: dict[str, Any] = {"ok": True, "preview_text": txt}
        if markup:
            out_res["_reply_markup"] = markup
        return out_res

    if tool == "delete_damage_case":
        ref = str(args.get("case_ref") or "last").strip()
        if ref.lower() == "last":
            cases = list_cases({"sort_by": "newest"})["cases"]
            if not cases:
                return {"ok": False, "error": "No cases exist."}
            target = cases[0]
            delete_case(target["id"])
            return {"ok": True, "deleted": target["case_number"], "customer_name": target["customer_name"]}
        ok = delete_case(ref)
        return {"ok": ok, "deleted": ref if ok else None}

    if tool in ("check_unread_inbox", "get_inbox_messages"):
        filt = str(args.get("filter") or "needs_reply").strip()
        sq = str(args.get("search") or "").strip()
        pulled = pull_inbox_actionable_chats(limit=8, filter_mode=filt, search_query=sq, headless=True)
        gem_key = get_gemini_api_key(load_config())
        for ch_it in (pulled.get("chats") or []):
            ch_it["seq_code"] = f"#{_assign_daily_seq_number(ch_it, str(ch_it.get('latest_inbound_text') or '')[:120])}"
            if ch_it.get("conv_id"):
                ch_it["erp_link"] = f"https://whatsapp.dilmun-erp.com/inbox/{ch_it['conv_id']}"
            inv_u = str(ch_it.get("latest_invoice_url") or "").strip()
            if inv_u:
                ch_it["invoice_metadata"] = fetch_invoice_metadata(inv_u)
            dcard = _extract_delivery_card_if_present(ch_it)
            if dcard:
                ch_it["delivery_card"] = dcard
            m_url = str(ch_it.get("latest_inbound_media_url") or "").strip()
            m_tp = str(ch_it.get("latest_inbound_type") or "").lower()
            if gem_key and m_url and m_tp in ("audio", "voice", "video"):
                ch_it["media_summary"] = analyze_customer_media_with_gemini(
                    m_url, m_tp, gem_key, mime_type=str(ch_it.get("latest_inbound_media_mime") or "")
                )
        return pulled

    if tool == "draft_whatsapp_reply":
        dnum = args.get("daily_num")
        seq_hit = _lookup_daily_seq(dnum) if dnum is not None and str(dnum).strip() != "" else None
        conv_raw = args.get("conv_id") or (seq_hit or {}).get("conv_id")
        conv_id = int(conv_raw) if str(conv_raw or "").isdigit() else None
        phone = str(args.get("phone") or (seq_hit or {}).get("phone") or "").strip()
        cname = str(args.get("customer_name") or (seq_hit or {}).get("name") or "عميل").strip()
        bh_msg = str(args.get("bahraini_message") or "").strip()
        if not bh_msg or (not conv_id and not phone):
            return {"ok": False, "error": "محتاج daily_num أو conv_id أو phone ونص الرسالة بالبحريني."}
        draft = _save_wa_draft(
            chat_id,
            conv_id,
            phone,
            cname,
            bh_msg,
            context_summary=str((seq_hit or {}).get("summary") or "").strip(),
        )
        # Mark as custom-taught so approving it automatically trains learned_replies.json
        wa_store_all = _load_json_store(PENDING_WA_DRAFTS_PATH, {"drafts": {}, "active_by_chat": {}})
        if draft["draft_id"] in (wa_store_all.get("drafts") or {}):
            wa_store_all["drafts"][draft["draft_id"]]["is_custom_taught"] = True
            _save_json_store(PENDING_WA_DRAFTS_PATH, wa_store_all)
        draft["is_custom_taught"] = True
        return {
            "ok": True,
            "draft": draft,
            "_reply_markup": _wa_draft_keyboard(draft["draft_id"], has_msg=True, msg_count=1),
        }

    if tool == "list_quick_replies":
        q = str(args.get("query") or "").strip()
        res = get_quick_replies(query=q)
        if not res.get("connected"):
            return res
        compact = [
            {
                "id": qr.get("id"),
                "shortcut": qr.get("shortcut"),
                "title": qr.get("title"),
                "preview": str(qr.get("body") or "")[:180],
            }
            for qr in (res.get("quick_replies") or [])[:40]
        ]
        return {"connected": True, "count": len(compact), "quick_replies": compact}

    if tool == "draft_quick_reply":
        dnum = args.get("daily_num")
        seq_hit = _lookup_daily_seq(dnum) if dnum is not None and str(dnum).strip() != "" else None
        conv_raw = args.get("conv_id") or (seq_hit or {}).get("conv_id")
        conv_id = int(conv_raw) if str(conv_raw or "").isdigit() else None
        phone = str(args.get("phone") or (seq_hit or {}).get("phone") or "").strip()
        cname = str(args.get("customer_name") or (seq_hit or {}).get("name") or "عميل").strip()
        key = str(args.get("shortcut_or_id") or args.get("query") or "").strip().lstrip("/\\")
        if not key or (not conv_id and not phone):
            return {"ok": False, "error": "محتاج daily_num أو conv_id أو phone واسم الاختصار أو ID بتاع الـ Quick Reply."}
        all_qr = get_quick_replies(query="")
        if not all_qr.get("connected"):
            return all_qr
        qrs = all_qr.get("quick_replies") or []
        chosen = None
        if key.isdigit():
            chosen = next((q for q in qrs if str(q.get("id")) == key), None)
        if not chosen:
            kl = key.lower()
            chosen = next(
                (q for q in qrs if str(q.get("shortcut") or "").strip().lstrip("/\\").lower() == kl),
                None,
            )
        if not chosen:
            chosen = next(
                (
                    q
                    for q in qrs
                    if kl in f"{q.get('shortcut', '')} {q.get('title', '')}".lower()
                ),
                None,
            )
        if not chosen:
            chosen = next((q for q in qrs if kl in str(q.get("body") or "").lower()), None)
        if not chosen:
            return {
                "ok": False,
                "error": f"مفيش Quick Reply مطابق لـ '{key}'.",
                "available_shortcuts": [f"{q.get('id')}: {q.get('shortcut')} ({q.get('title')})" for q in qrs[:25]],
            }
        exact_body = str(chosen.get("body") or "").strip()
        draft = _save_wa_draft(
            chat_id,
            conv_id,
            phone,
            cname,
            exact_body,
            context_summary=str((seq_hit or {}).get("summary") or "").strip(),
        )
        return {
            "ok": True,
            "quick_reply_used": {
                "id": chosen.get("id"),
                "shortcut": chosen.get("shortcut"),
                "title": chosen.get("title"),
            },
            "draft": draft,
            "_reply_markup": _wa_draft_keyboard(draft["draft_id"], has_msg=True, msg_count=1),
        }

    if tool == "lookup_delivery_driver":
        q = str(args.get("query") or args.get("phone") or args.get("order_no") or "").strip()
        return lookup_delivery_tasks(q)

    if tool == "draft_tag_batch":
        tname = str(args.get("tag_name") or "").strip()
        bsize = int(args.get("batch_size") or 300)
        prev = preview_next_tag_batch(batch_size=bsize, tag_name=tname)
        if not prev.get("ok"):
            return prev
        if prev.get("batch_count", 0) <= 0:
            return {"ok": False, "error": "مفيش عملاء بدون تاج حالياً (untagged = 0)."}
        tdraft = _save_tag_draft(
            chat_id,
            prev["tag_name"],
            prev["batch_count"],
            prev["untagged_total"],
        )
        return {
            "ok": True,
            "tag_draft": tdraft,
            "sample_phones": prev.get("sample_phones") or [],
            "_reply_markup": {
                "inline_keyboard": [
                    [
                        {
                            "text": f"✅ موافق — اعمل Tag {tdraft['tag_name']} ({tdraft['batch_count']} عميل)",
                            "callback_data": f"do_tag_{tdraft['tag_draft_id']}",
                        },
                        {"text": "❌ إلغاء", "callback_data": f"cancel_tag_{tdraft['tag_draft_id']}"},
                    ]
                ]
            },
        }

    if tool == "inspect_campaigns_and_tags":
        return inspect_campaigns_and_tags(headless=True)

    if tool == "draft_campaign":
        cname = str(args.get("campaign_name") or "").strip()
        tname = str(args.get("tag_name") or "").strip()
        sender = str(args.get("sender") or "97336366777").strip()
        tpl = str(args.get("template_name") or "campaign_the_absence_was_long").strip()
        tomorrow_bh = (datetime.now(BH_TZ).date() + timedelta(days=1)).isoformat()
        sdate = str(args.get("schedule_date") or tomorrow_bh).strip()
        stime = str(args.get("schedule_time") or "08:30").strip()
        if not cname or not tname:
            return {"ok": False, "error": "محتاج اسم الحملة (مثلاً 120) والتاج المستهدف (مثلاً 110)."}
        prev = preview_campaign_setup(cname, tname, sender=sender, template_name=tpl, headless=True)
        if not prev.get("ok"):
            return prev
        cdraft = _save_campaign_draft(
            chat_id,
            cname,
            tname,
            sender,
            tpl,
            sdate,
            stime,
            prev.get("matched_recipients", 0),
        )
        return {
            "ok": True,
            "campaign_draft": cdraft,
            "_reply_markup": {
                "inline_keyboard": [
                    [
                        {"text": "✅ موافق — أنشئ وجدول الحملة", "callback_data": f"launch_camp_{cdraft['camp_draft_id']}"},
                        {"text": "❌ إلغاء", "callback_data": f"cancel_camp_{cdraft['camp_draft_id']}"},
                    ]
                ]
            },
        }

    if tool == "get_pending_tasks":
        txt, _ = build_tasks_approval_message()
        return {"tasks_text": txt}

    if tool == "list_whatsapp_groups":
        q = str(args.get("query") or "").strip()
        return wa_bridge_list_groups(query=q)

    if tool == "read_whatsapp_group_messages":
        grp = str(args.get("group") or "").strip()
        q = str(args.get("query") or "").strip()
        lim = int(args.get("limit") or 20)
        return wa_bridge_get_messages(group=grp, query=q, limit=min(50, max(1, lim)))

    if tool == "list_workshop_repairs":
        st_f = str(args.get("status") or "active").strip()
        res = list_workshop_repairs({"status": st_f})
        compact = [
            {
                "repair_code": it["repair_code"],
                "customer_name": it["customer_name"],
                "phone": it["customer_phone"],
                "order_number": it["order_number"],
                "case_number": it["case_number"],
                "item": it["item_description"],
                "issue": it["issue_summary"],
                "arrived_date": it["arrived_date"],
                "days_at_workshop": it["days_at_workshop"],
                "quote_bhd": it["quote_bhd_formatted"],
                "approval": it["approval_status"],
                "status": it["status"],
                "exited_date": it["exited_date"],
                "notes": it["notes"],
            }
            for it in (res.get("items") or [])[:15]
        ]
        return {"kpis": res.get("kpis"), "count": len(res.get("items") or []), "items": compact}

    if tool == "add_workshop_repair":
        payload = {
            "customer_name": str(args.get("customer_name") or "").strip(),
            "customer_phone": str(args.get("customer_phone") or "").strip(),
            "order_number": str(args.get("order_number") or "").strip(),
            "case_number": str(args.get("case_number") or "").strip(),
            "item_description": str(args.get("item_description") or "").strip(),
            "issue_summary": str(args.get("issue_summary") or "").strip(),
            "arrived_date": str(args.get("arrived_date") or today_iso).strip(),
            "quote_bhd": args.get("quote_bhd"),
            "approval_status": str(args.get("approval_status") or "").strip(),
            "exited_date": str(args.get("exited_date") or "").strip(),
            "notes": str(args.get("notes") or "").strip(),
        }
        if not payload["customer_name"]:
            return {"ok": False, "error": "محتاج اسم العميل لإضافة الجوتي لورشة مودا مول."}
        created = create_workshop_repair(payload)
        return {"ok": True, "item": created}

    if tool == "update_workshop_repair":
        ref = str(args.get("repair_ref") or "").strip()
        if not ref:
            return {"ok": False, "error": "محتاج رقم المتابعة مثل MM-001."}
        updates = {k: v for k, v in args.items() if k != "repair_ref" and v is not None and v != ""}
        updated = update_workshop_repair(ref, updates)
        if not updated:
            return {"ok": False, "error": f"مفيش سجل في مودا مول بالرقم {ref}."}
        return {"ok": True, "item": updated}

    return {"error": f"Unknown tool: {tool}"}


def run_ai_agent(
    api: TelegramAPI,
    chat_id: str | int,
    user_text: str,
    api_key: str,
    photo_rel: str = "",
) -> tuple[str, dict[str, Any] | None]:
    """True multi-turn AI Agent loop with memory, live tools, and inline approval cards."""
    today_iso = date.today().isoformat()
    yest_iso = (date.today() - timedelta(days=1)).isoformat()
    tomorrow_iso = (date.today() + timedelta(days=1)).isoformat()
    _append_history(chat_id, "user", user_text + (" [attached photo]" if photo_rel else ""))

    active_draft = _get_active_wa_draft(chat_id)
    active_draft_blob = (
        f"مسودة رد واتساب نشطة حالياً بانتظار موافقة/تعديل حازم:\n"
        f"conv_id={active_draft['conv_id']}, customer={active_draft['customer_name']} ({active_draft['phone']})\n"
        f"الرسالة الحالية: {active_draft['message']}\n"
        "(لو حازم طلب تعديل عليها بالمصري أو فويس، عدّلها باللهجة البحرينية واستدعي draft_whatsapp_reply تاني بالنسخة الجديدة!)"
        if active_draft
        else "(لا توجد مسودة رد واتساب معلقة حالياً)"
    )

    learned_blob = format_learned_replies_prompt(max_items=25)
    system_prompt = (
        f"أنت المساعد الذكي لحازم ومصطفى في إدارة خدمة عملاء مغسلة **1991 Laundry** بالبحرين (@1991cleaning).\n"
        f"تاريخ اليوم: {today_iso} | أمس: {yest_iso} | بكرة: {tomorrow_iso}.\n"
        "أسلوبك دائماً: **مختصر جداً، مرتب بصرياً بسطور قصيرة، مباشر وبدون حشو أو رغي**، باللهجة البحرينية البيضاء المهذبة (أو العربي الواضح مع مصطلحات الشغل الإنجليزية: orders, conversations, re-service, refix, wipes, offers, Damage & Loss, BHD).\n\n"
        "قواعد أمان وشغل صارمة:\n"
        "1) **ممنوع تماماً إرسال أي رسالة واتساب لعميل بدون موافقة حازم/مصطفى** — دائماً اعرض المسودة المختصرة عبر `draft_whatsapp_reply` أو `draft_quick_reply` لتظهر أزرار الموافقة (`✅ ابعت` / `✍️ رد مخصص` / `❌ تجاهل`).\n"
        "2) ممنوع تضيف Case في Damage & Loss إلا لو حازم فعلاً يبلغ عن شكوى تلف أو فقدان.\n"
        "3) **المهام الداخلية (نفّذها مباشرة وباختصار):** قراءة وتلخيص المحادثات، معرفة السواق وموعد الطلب (`lookup_delivery_driver`)، قراءة جروبات واتساب (`read_whatsapp_group_messages`)، إضافة/تحديث سجل ورشة مودا مول (`add_workshop_repair` / `update_workshop_repair`)، وتحديث حالة أو تكلفة Case في `Damage & Loss` (`update_damage_case`).\n"
        "4) **السياق الكامل للرسائل وتنسيق العرض الإجباري:** راجع كل الرسائل السابقة في `recent_messages` و`invoice_metadata` و`media_summary` قبل صياغة أي رد، وعند عرض أي شات لحازم اكتب دائماً الكود المرجعي (`#1`, `#2`...) والرابط المباشر (`https://whatsapp.dilmun-erp.com/inbox/{conv_id}`) والتزم بـ 3 نقاط مرتبة ومختصرة:\n"
        "   - `📜 قبلها:` (هيستوري مختصر لآخر ما دار في الشات مثل: أرسلنا الرابط / قال الرابط ما يشتغل / أرسلنا الفاتورة)\n"
        "   - `💬 الجديد:` (الرسالة الجديدة من العميل + ملخص الفويس `🎤` أو الفيديو `🎥` إن وُجد)\n"
        "   - `🎯 الأكشن:` (الإجراء المطلوب أو الرد المقترح)\n"
        "   - **بطاقة التوصيل (Delivery Card)**: لو العميل أرسل بيانات الاستلام، أرسلها صافية للنسخ (شاملة `Location link` و`Branch` و`Invoice link` إن وُجدوا) وتأكد دائماً من كتابة نوع الخدمة أو سبب الطلب بدقة في خانة `Service:` (مثل `Economy`, `Normal`, `Urgent`, `Re-service`, `Re-fix`, `Changing delivery address`, `Reschedule`, `Carpet cleaning` أو أي شيء يطلبه العميل).\n"
        "   - **رسالة التصعيد للفروع أو التوصيل (مع `@الاسم` المطابق لتليفون حازم)**: لو الشكوى تحتاج مراجعة فرع أو توصيل، اقرأ الفرع من `invoice_metadata` واكتب رسالة مختصرة وطبيعية تبدأ بـ `@الاسم` المطابق للمحفوظ في تليفون حازم: Damistan=`@1991 laundry Damistan`, Riffa=`@Lauadry Riffa`, Sitra=`@Sitra Laundry`, Arad=`@1991 Laundy ARAD`, Busaiteen/AL SAYH=`@BUSAITEEN LAUNDRY`, Saar/SAR=`@1991 Saar Branch`, Delivery=`@Driver 1 - Mostafa`. **ممنوع تماماً عمل منشن لـ `@1991 CX` (ده رقم حازم نفسه!).**\n"
        "5) **دليل خدمة العملاء المعتمد (1991 Laundry Playbook):**\n"
        f"{CS_PLAYBOOK_SUMMARY}\n"
        + (f"\n{learned_blob}\n" if learned_blob else "")
        + "\n6) **قواعد إضافية مهمة للردود على العملاء:**\n"
        "   - استخدم **اللهجة البحرينية البيضاء المختصرة وغير المبتذلة** (بدون مبالغات أو جمل طويلة).\n"
        "   - إذا العميل دفع وأرسل الرصيد: الرد هو `عليكم بالعافية، الله يغنيكم 🙏🏼🌹` (ممنوع ترسل رقم البنفت لشخص دفع!).\n"
        "   - إذا العميل سأل هل الطلب جاهز: افحص الفاتورة ونوع الخدمة أولاً (الاقتصادية 3 أيام ← في اليوم الثالث نبلغه يجهز اليوم الساعة 8:30 مساءً، وبعد الثالث جاهز؛ العادية يوم واحد؛ السريعة 6 ساعات بالتوصيل أو ساعتان بالفرع).\n"
        "   - إذا العميل سأل عن أسعار أو عروض وما وصله رابط الطلب: اقترح إرسال رابط الطلب الرسمي معه (`https://deliverymanagement.dilmun-erp.com/new-order`).\n"
        "7) **الحملات (`Campaigns`) والتاجات (`Tags`):**\n"
        "   - التاجات: دفعات من 300 عميل بدون تاج (`draft_tag_batch`).\n"
        "   - الحملات: `draft_campaign` (الافتراضي بكرة الساعة **`08:30` صباحاً**، Sender `97336366777`، Template `campaign_the_absence_was_long`).\n\n"
        f"=== حالة المسودة النشطة ===\n{active_draft_blob}\n\n"
        f"=== أرقام رسائل العملاء اليوم (للرد السريع مثل 'رد على 1') ===\n{_format_today_seq_index()}\n\n"
        "الأدوات المتاحة:\n"
        '- `get_status` {} -> ملخص الداشبورد وDilmun ERP.\n'
        '- `get_daily_report` {"date": "YYYY-MM-DD"} -> عرض النسختين (نسخة المدير + التفصيلية).\n'
        '- `update_daily_report` {"date": "YYYY-MM-DD", "orders": N, "conversations": N, "reservice": N, "refix": N, "refix_is_old": 0|1, "other_complaints": N, "complaint_summary": "...", "wipes": N, "offers": N, "numbers": "..."} -> تعديل وحفظ يوم.\n'
        '- `auto_extract_day` {"date": "YYYY-MM-DD", "campaign_tag": ""} -> استخراج لايف كامل من الموقعين وحفظ النسختين.\n'
        '- `get_inbox_messages` {"filter": "needs_reply|unread|recent", "search": "60463|Ameena|39963300"} -> قراءة رسايل عميل محدد برقم الشات (`conv_id`) أو الاسم أو الهاتف (يرجّع `recent_messages` و`location_link` تلقائياً).\n'
        '- `list_quick_replies` {"query": ""} -> عرض اختصارات الرد الجاهز (38 Quick Reply) الموجودة على الواتساب.\n'
        '- `draft_quick_reply` {"daily_num": 1, "conv_id": 12525, "phone": "97335163929", "customer_name": "...", "shortcut_or_id": "حقائب|Link|9"} -> تجهيز مسودة بالنص الرسمي للـ Quick Reply بالحرف مع أزرار الموافقة (تقدر تبعت daily_num بس زي 1 أو 2!).\n'
        '- `draft_whatsapp_reply` {"daily_num": 1, "conv_id": 12525, "phone": "97335163929", "customer_name": "...", "bahraini_message": "..."} -> تجهيز مسودة رد باللهجة البحرينية وعرضها للموافقة (تقدر تبعت daily_num بس زي 1 أو 2!).\n'
        '- `lookup_delivery_driver` {"query": "39917113|ORD-004362"} -> معرفة السواق (pickup/delivery)، حالة الطلب، والميعاد المجدول من نظام التوصيل (DMS).\n'
        '- `draft_tag_batch` {"tag_name": "", "batch_size": 300} -> معاينة دفعة من الـ untagged وتجهيز بطاقة موافقة لإنشاء التاج التالي (مثلاً 111 لـ 300 عميل).\n'
        '- `inspect_campaigns_and_tags` {} -> فحص الحملات الأخيرة والتاجات المتاحة وعدد الـ untagged.\n'
        '- `draft_campaign` {"campaign_name": "120", "tag_name": "110", "sender": "97336366777", "template_name": "campaign_the_absence_was_long", "schedule_date": "YYYY-MM-DD", "schedule_time": "08:30"} -> معاينة العدد الفعلي وتجهيز بطاقة موافقة لإنشاء الحملة (الافتراضي: بكرة الساعة 08:30 الصبح).\n'
        '- `list_cases` {"status": "open|all|closed", "urgent_only": false|true} -> عرض حالات Damage & Loss.\n'
        '- `add_damage_case` {"raw_text": "..."} -> **فقط** لشكاوى التلف والفقدان الحقيقية (يضيف ليبل `damaged` تلقائياً على الواتساب).\n'
        '- `update_damage_case` {"case_ref": "CASE-001", "status": "pending|under_repair|awaiting_compensation|closed|rejected", "resolution_type": "repaired|compensated|found|rejected_preexisting", "cost_bhd": 0.0, "comments": "..."} -> تحديث/إغلاق حالة Damage & Loss (ويشيل ليبل `damaged` تلقائياً عند الإغلاق).\n'
        '- `sync_damaged_labels` {} -> إنشاء/مزامنة ليبل `damaged` على الواتساب (يضيف كل الحالات المفتوحة ويشيل المغلقة).\n'
        '- `delete_damage_case` {"case_ref": "CASE-001|last"} -> حذف حالة.\n'
        '- `list_workshop_repairs` {"status": "all|active|exited"} -> عرض الجواتي الموجودة في ورشة مودا مول (`Moda Mall` / `Love My Bag`).\n'
        '- `add_workshop_repair` {"customer_name": "...", "customer_phone": "...", "order_number": "...", "case_number": "...", "item_description": "...", "issue_summary": "...", "arrived_date": "YYYY-MM-DD", "quote_bhd": null, "approval_status": "pending_quote|pending_approval|approved|rejected", "exited_date": "", "notes": "..."} -> تسجيل جوتي جديد وصل ورشة مودا مول (`Love My Bag`).\n'
        '- `update_workshop_repair` {"repair_ref": "MM-001", "quote_bhd": null, "approval_status": "approved|rejected|pending_approval", "exited_date": "YYYY-MM-DD", "status": "at_workshop|in_repair|ready_pickup|exited", "notes": "..."} -> تحديث تسعيرة مودا مول أو الموافقة أو تاريخ الخروج.\n'
        '- `list_whatsapp_groups` {"query": ""} -> عرض جروبات WhatsApp Web المربوطة (مثل `loving my bag`, `shoes before`, `damage and lost`, `delivery`, `customer service`, `inquiries`).\n'
        '- `read_whatsapp_group_messages` {"group": "loving my bag", "query": "", "limit": 20} -> قراءة آخر رسايل جروب معين في واتساب ويب أو البحث برقم/كلمة في كل الجروبات (Read-Only).\n'
        '- `preview_wa_damage_sync` {"days": 35, "damage_group": "", "before_group": ""} -> فحص جروبات `damaged_and_lost` و`before` و`loving my bag` (تسعيرات وموافقة مودا مول) آخر شهر، ويعرضهم مع زر موافقة لإضافتهم في **Damage & Loss** و**Moda Mall** سوا!\n'
        '- `get_pending_tasks` {} -> المهام المعلقة للموافقة.\n\n'
        "رجّع JSON **فقط** (بدون markdown أو كلام بره الـ JSON) بواحدة من الصيغتين:\n"
        '1) لتنفيذ أداة: {"action": "tool", "tool": "اسم_الأداة", "args": {...}}\n'
        '2) للرد النهائي على حازم: {"action": "reply", "text": "ردك الطبيعي والذكي"}'
    )

    history = CHAT_HISTORY.get("team_shared") or CHAT_HISTORY.get(str(chat_id), [])
    scratch: list[str] = []
    called_sigs: set[str] = set()
    pending_markup: dict[str, Any] | None = None

    for step_idx in range(6):
        hist_blob = "\n".join(f"{m['role']}: {m['text']}" for m in history)
        tools_blob = "\n".join(scratch) if scratch else "(لا توجد أدوات نُفّذت في هذا الطلب بعد)"
        final_hint = (
            '\n\n⚠️ هذه آخر خطوة — ممنوع استدعاء أداة الآن! ارجع JSON بصيغة {"action": "reply", "text": "..."} بالبيانات المتاحة فوراً.'
            if step_idx == 5
            else ""
        )
        full_prompt = (
            f"{system_prompt}\n\n"
            f"=== المحادثة الأخيرة ===\n{hist_blob}\n\n"
            f"=== نتائج الأدوات في هذه الخطوة ===\n{tools_blob}{final_hint}\n\n"
            "قرر الخطوة التالية وأرجع JSON فقط:"
        )
        raw_out = _call_gemini_text(full_prompt, api_key, timeout=30)
        m = re.search(r"\{.*\}", raw_out, re.DOTALL)
        if not m:
            final_text = raw_out.strip() or "حصل لبس بسيط، ممكن تعيد طلبك؟"
            _append_history("team_shared", "assistant", final_text)
            return final_text, pending_markup

        try:
            decision = json.loads(m.group(0))
        except ValueError:
            final_text = raw_out.strip()
            _append_history("team_shared", "assistant", final_text)
            return final_text, pending_markup

        if decision.get("action") == "tool" and decision.get("tool") and step_idx < 5:
            tname = str(decision["tool"]).strip()
            targs = decision.get("args") if isinstance(decision.get("args"), dict) else {}
            sig = f"{tname}:{json.dumps(targs, sort_keys=True, ensure_ascii=False)}"
            if sig in called_sigs:
                scratch.append(f"NOTE: الأداة {tname} بنفس المدخلات نُفّذت بالفعل أعلاه — أعطِ ردك النهائي الآن.")
                continue
            called_sigs.add(sig)
            if tname in ("auto_extract_day", "get_inbox_messages", "check_unread_inbox", "inspect_campaigns_and_tags", "draft_campaign", "list_quick_replies", "draft_quick_reply", "lookup_delivery_driver", "draft_tag_batch", "list_whatsapp_groups", "read_whatsapp_group_messages", "preview_wa_damage_sync") and step_idx == 0:
                api.send_message(chat_id, "ثواني بسحب البيانات لايف من الموقع...")
            try:
                tool_res = _execute_agent_tool(tname, targs, chat_id=chat_id, photo_rel=photo_rel)
            except Exception as exc:
                tool_res = {"ok": False, "error": str(exc)}
            if isinstance(tool_res, dict) and tool_res.get("_reply_markup"):
                pending_markup = tool_res.pop("_reply_markup")
            scratch.append(
                f"TOOL {tname}({json.dumps(targs, ensure_ascii=False)}) => "
                f"{json.dumps(tool_res, ensure_ascii=False)[:3600]}"
            )
            continue

        reply_txt = str(decision.get("text") or "").strip() or "تمام يا حازم!"
        _append_history("team_shared", "assistant", reply_txt)
        return reply_txt, pending_markup

    fallback = "نفذت الخطوات بس محتاج أوضّح لك النتيجة — قولي لو عايز تفاصيل أكتر أو /status."
    _append_history(chat_id, "assistant", fallback)
    return fallback, pending_markup


def check_and_notify_new_inbox_messages(
    api: TelegramAPI,
    cfg: dict[str, Any],
    seed_only: bool = False,
) -> None:
    """Poll WhatsApp Inbox via Inertia and notify authorized users about NEW inbound customer messages."""
    if not (cfg.get("enabled_auto_playwright_sync") and is_erp_connector_ready()):
        return
    res = pull_inbox_actionable_chats(limit=25, filter_mode="needs_reply", headless=True)
    if not res.get("connected"):
        return
    chats = res.get("chats") or []
    state = _load_json_store(INBOX_STATE_PATH, {"seen_inbound_ids": []})
    seen: set[int] = {int(x) for x in (state.get("seen_inbound_ids") or []) if str(x).isdigit()}

    new_alerts: list[dict[str, Any]] = []
    for ch in chats:
        mid = ch.get("latest_inbound_id")
        if not isinstance(mid, int):
            continue
        if mid not in seen:
            seen.add(mid)
            if not seed_only and (ch.get("unread_count", 0) > 0 or ch.get("want_to_talk") or ch.get("mode") == "AGENT"):
                # Alert if customer is awaiting a real reply (ignoring Dilmun ERP's automated welcome menu!)
                if _customer_awaiting_human_reply(ch):
                    new_alerts.append(ch)

    # Persist latest 400 seen message IDs
    state["seen_inbound_ids"] = sorted(seen)[-400:]
    _save_json_store(INBOX_STATE_PATH, state)

    if seed_only or not new_alerts:
        return

    api_key = get_gemini_api_key(cfg)
    recipients = get_broadcast_targets(cfg)
    if not recipients:
        return
    quick_replies = _get_cached_quick_replies() if api_key else []

    for ch in new_alerts[:20]:
        # Fast path 1: Reaction (❤️/👍/✅), Sticker, or clear closing ack -> mark Read immediately!
        ended_reason = _detect_conversation_ended_signal(ch)
        if ended_reason and ch.get("conv_id"):
            try:
                http_mark_whatsapp_chat_read(int(ch["conv_id"]))
                _record_auto_action(
                    "auto_read",
                    ch.get("phone", ""),
                    ch.get("name", ""),
                    str(ch.get("latest_inbound_text") or ended_reason),
                    "",
                    ended_reason,
                )
                note_msg = f"👁️ مقروءة تلقائياً: {ch.get('name')} ({ch.get('phone')}) — {ended_reason}"
                for target_uid in recipients:
                    api.send_message(target_uid, note_msg)
                continue
            except Exception:
                pass

        # Fast path 2: Customer couldn't order via link / replied 'لا' to 'قدرتوا تسووا الطلب ؟' -> send 'زودونا ب' directly!
        trouble_qr = _detect_order_link_trouble_reply(ch, quick_replies or _get_cached_quick_replies())
        if trouble_qr and ch.get("conv_id"):
            form_txt, form_lbl = trouble_qr
            r_form = send_whatsapp_inbox_reply(
                conv_id=ch.get("conv_id"),
                phone=ch.get("phone", ""),
                message_text=form_txt,
                headless=True,
            )
            if r_form.get("ok"):
                _record_auto_action(
                    "auto_reply",
                    ch.get("phone", ""),
                    ch.get("name", ""),
                    str(ch.get("latest_inbound_text") or ""),
                    form_txt[:220],
                    form_lbl,
                )
                note_msg = (
                    f"⚡ رد تلقائي | {ch.get('name')} ({ch.get('phone')})\n"
                    f"💬 العميل: {str(ch.get('latest_inbound_text') or '')[:110]}\n"
                    f"✅ أُرسل: {form_lbl}"
                )
                for target_uid in recipients:
                    api.send_message(target_uid, note_msg)
                continue

        # Fast path 3: Inbound image/audio/video -> Gemini Vision & Audio/Video understanding!
        vision_note = ""
        latest_media_url = str(ch.get("latest_inbound_media_url") or "").strip()
        latest_in_tp = str(ch.get("latest_inbound_type") or "").lower()
        if api_key and latest_media_url and latest_in_tp in ("audio", "voice", "video"):
            vision_note = analyze_customer_media_with_gemini(
                latest_media_url,
                latest_in_tp,
                api_key,
                mime_type=str(ch.get("latest_inbound_media_mime") or ""),
            )
        elif api_key and latest_in_tp == "image" and latest_media_url:
            inv_amt = ch.get("latest_invoice_amount")
            inv_no = str(ch.get("latest_invoice_no") or "")
            vres = analyze_customer_image_with_gemini(
                latest_media_url,
                api_key,
                mime_type=str(ch.get("latest_inbound_media_mime") or "image/jpeg"),
                invoice_amount=float(inv_amt) if inv_amt is not None else None,
                invoice_no=inv_no,
            )
            if vres.get("ok") and vres.get("is_payment_receipt"):
                paid_s = f"{vres['paid_amount_bhd']:.3f} BHD" if vres.get("paid_amount_bhd") is not None else "غير واضح"
                inv_s = f"{inv_amt:.3f} BHD" if inv_amt is not None else "غير متوفرة"
                if vres.get("payment_status") == "success" and vres.get("match_status") == "match":
                    qrs_v = quick_replies or _get_cached_quick_replies()
                    q22 = next((q for q in qrs_v if str(q.get("id")) == "22"), None)
                    thanks_txt = str((q22 or {}).get("body") or "عليكم بالعافية 🌹\nالله يغنيكم").strip()
                    r_th = send_whatsapp_inbox_reply(conv_id=ch.get("conv_id"), phone=ch.get("phone", ""), message_text=thanks_txt, headless=True)
                    if r_th.get("ok"):
                        _record_auto_action("auto_reply", ch.get("phone", ""), ch.get("name", ""), f"إيصال دفع BenefitPay ({paid_s}) مطابق للفاتورة {inv_no} ({inv_s})", thanks_txt, "QR #22 (إيصال دفع مطابق ✅)")
                        ok_note = f"⚡ رد تلقائي (دفع مطابق ✅) | {ch.get('name')} ({ch.get('phone')})\n🧾 الفاتورة {inv_no}: {inv_s} = المدفوع: {paid_s}\n✅ أُرسل: عليكم بالعافية الله يغنيكم"
                        api.send_message(chat_id, ok_note)
                        if cfg is not None:
                            mirror_to_team(api, cfg, chat_id, sender_label, ok_note)
                        continue
                elif vres.get("match_status") == "mismatch":
                    diff_v = vres.get("diff_bhd")
                    diff_s = f"{diff_v:+.3f} BHD" if diff_v is not None else ""
                    vision_note = f"⚠️ إيصال دفع غير مطابق! الفاتورة {inv_no}: {inv_s} ≠ المدفوع: {paid_s} ({diff_s})"
                else:
                    vision_note = f"🧾 إيصال دفع ({paid_s}) — حالة التحويل: {vres.get('payment_status')} (الفاتورة {inv_no}: {inv_s})"
            elif vres.get("ok") and vres.get("summary_ar"):
                vision_note = f"🖼️ محتوى الصورة: {vres['summary_ar']}"
        elif api_key and latest_in_tp == "image" and latest_media_url:
            inv_amt = ch.get("latest_invoice_amount")
            inv_no = str(ch.get("latest_invoice_no") or "")
            vres = analyze_customer_image_with_gemini(
                latest_media_url,
                api_key,
                mime_type=str(ch.get("latest_inbound_media_mime") or "image/jpeg"),
                invoice_amount=float(inv_amt) if inv_amt is not None else None,
                invoice_no=inv_no,
            )
            if vres.get("ok") and vres.get("is_payment_receipt"):
                paid_s = f"{vres['paid_amount_bhd']:.3f} BHD" if vres.get("paid_amount_bhd") is not None else "غير واضح"
                inv_s = f"{inv_amt:.3f} BHD" if inv_amt is not None else "غير متوفرة"
                if vres.get("payment_status") == "success" and vres.get("match_status") == "match":
                    qrs_v = quick_replies or _get_cached_quick_replies()
                    q22 = next((q for q in qrs_v if str(q.get("id")) == "22"), None)
                    thanks_txt = str((q22 or {}).get("body") or "عليكم بالعافية 🌹\nالله يغنيكم").strip()
                    r_th = send_whatsapp_inbox_reply(
                        conv_id=ch.get("conv_id"),
                        phone=ch.get("phone", ""),
                        message_text=thanks_txt,
                        headless=True,
                    )
                    if r_th.get("ok"):
                        _record_auto_action(
                            "auto_reply",
                            ch.get("phone", ""),
                            ch.get("name", ""),
                            f"إيصال دفع BenefitPay ({paid_s}) مطابق للفاتورة {inv_no} ({inv_s})",
                            thanks_txt,
                            "QR #22 (إيصال دفع مطابق ✅)",
                        )
                        ok_note = (
                            f"⚡ رد تلقائي (دفع مطابق ✅) | {ch.get('name')} ({ch.get('phone')})\n"
                            f"🧾 الفاتورة {inv_no}: {inv_s} = المدفوع: {paid_s}\n"
                            f"✅ أُرسل: عليكم بالعافية الله يغنيكم"
                        )
                        for target_uid in recipients:
                            api.send_message(target_uid, ok_note)
                        continue
                elif vres.get("match_status") == "mismatch":
                    diff_v = vres.get("diff_bhd")
                    diff_s = f"{diff_v:+.3f} BHD" if diff_v is not None else ""
                    vision_note = f"⚠️ إيصال دفع غير مطابق! الفاتورة {inv_no}: {inv_s} ≠ المدفوع: {paid_s} ({diff_s})"
                else:
                    vision_note = f"🧾 إيصال دفع ({paid_s}) — حالة التحويل: {vres.get('payment_status')} (الفاتورة {inv_no}: {inv_s})"
            elif vres.get("ok") and vres.get("summary_ar"):
                vision_note = f"🖼️ محتوى الصورة: {vres['summary_ar']}"

        vision_note = ""
        latest_media_url = str(ch.get("latest_inbound_media_url") or "").strip()
        latest_in_tp = str(ch.get("latest_inbound_type") or "").lower()
        if api_key and latest_media_url and latest_in_tp in ("audio", "voice", "video"):
            vision_note = analyze_customer_media_with_gemini(
                latest_media_url,
                latest_in_tp,
                api_key,
                mime_type=str(ch.get("latest_inbound_media_mime") or ""),
            )
        elif api_key and latest_in_tp == "image" and latest_media_url:
            inv_amt = ch.get("latest_invoice_amount")
            inv_no = str(ch.get("latest_invoice_no") or "")
            vres = analyze_customer_image_with_gemini(
                latest_media_url,
                api_key,
                mime_type=str(ch.get("latest_inbound_media_mime") or "image/jpeg"),
                invoice_amount=float(inv_amt) if inv_amt is not None else None,
                invoice_no=inv_no,
            )
            if vres.get("ok") and vres.get("is_payment_receipt"):
                paid_s = f"{vres['paid_amount_bhd']:.3f} BHD" if vres.get("paid_amount_bhd") is not None else "غير واضح"
                inv_s = f"{inv_amt:.3f} BHD" if inv_amt is not None else "غير متوفرة"
                if vres.get("payment_status") == "success" and vres.get("match_status") == "match":
                    qrs_v = quick_replies or _get_cached_quick_replies()
                    q22 = next((q for q in qrs_v if str(q.get("id")) == "22"), None)
                    thanks_txt = str((q22 or {}).get("body") or "عليكم بالعافية 🌹\nالله يغنيكم").strip()
                    r_th = send_whatsapp_inbox_reply(conv_id=ch.get("conv_id"), phone=ch.get("phone", ""), message_text=thanks_txt, headless=True)
                    if r_th.get("ok"):
                        _record_auto_action("auto_reply", ch.get("phone", ""), ch.get("name", ""), f"إيصال دفع BenefitPay ({paid_s}) مطابق للفاتورة {inv_no} ({inv_s})", thanks_txt, "QR #22 (إيصال دفع مطابق ✅)")
                        ok_note = f"⚡ رد تلقائي (دفع مطابق ✅) | {ch.get('name')} ({ch.get('phone')})\n🧾 الفاتورة {inv_no}: {inv_s} = المدفوع: {paid_s}\n✅ أُرسل: عليكم بالعافية الله يغنيكم"
                        api.send_message(chat_id, ok_note)
                        if cfg is not None:
                            mirror_to_team(api, cfg, chat_id, sender_label, ok_note)
                        continue
                elif vres.get("match_status") == "mismatch":
                    diff_v = vres.get("diff_bhd")
                    diff_s = f"{diff_v:+.3f} BHD" if diff_v is not None else ""
                    vision_note = f"⚠️ إيصال دفع غير مطابق! الفاتورة {inv_no}: {inv_s} ≠ المدفوع: {paid_s} ({diff_s})"
                else:
                    vision_note = f"🧾 إيصال دفع ({paid_s}) — حالة التحويل: {vres.get('payment_status')} (الفاتورة {inv_no}: {inv_s})"
            elif vres.get("ok") and vres.get("summary_ar"):
                vision_note = f"🖼️ محتوى الصورة: {vres['summary_ar']}"
        if api_key:
            sug = _suggest_reply_for_chat(ch, quick_replies, api_key)
            triage = sug.get("triage") or "needs_human"
            summary_txt = sug["summary"]
            action_txt = sug.get("action") or ""
            sug_msgs = sug["messages"]
            sug_labels = sug["qr_labels"]
            sug_source = sug.get("source") or "none"
            group_target = str(sug.get("group_target") or "customer_service").strip()
            group_esc_en = str(sug.get("group_escalation_en") or "").strip()
        else:
            triage = "needs_human"
            summary_txt = _format_chat_context(ch, max_msgs=8)
            action_txt = ""
            sug_msgs = []
            sug_labels = []
            sug_source = "none"
            group_target = "customer_service"
            group_esc_en = ""

        # 1) No reply needed (e.g. reaction / thank you / completed bot booking) -> mark Read directly
        if triage == "no_reply" and ch.get("conv_id"):
            try:
                http_mark_whatsapp_chat_read(int(ch["conv_id"]))
                _record_auto_action(
                    "auto_read",
                    ch.get("phone", ""),
                    ch.get("name", ""),
                    str(ch.get("latest_inbound_text") or ""),
                    "",
                    summary_txt,
                )
                short_sum = str(summary_txt or "").replace("\n", " ").strip()[:80]
                note_msg = f"👁️ مقروءة: {ch.get('name')} ({ch.get('phone')}) — {short_sum}"
                for target_uid in recipients:
                    api.send_message(target_uid, note_msg)
                continue
            except Exception:
                pass

        # 2) Official Quick Reply (prices, order link, hours, branches, delivery, offers) -> send directly!
        if triage == "auto_quick_reply" and sug_source == "quick_reply" and sug_msgs and ch.get("conv_id"):
            auto_ok = True
            for i_m, m_txt in enumerate(sug_msgs):
                if i_m > 0:
                    time.sleep(0.8)
                r_auto = send_whatsapp_inbox_reply(
                    conv_id=ch.get("conv_id"),
                    phone=ch.get("phone", ""),
                    message_text=m_txt,
                    headless=True,
                )
                if not r_auto.get("ok"):
                    auto_ok = False
                    break
            if auto_ok:
                lbl_str = " + ".join(sug_labels) if sug_labels else "Quick Reply"
                sent_preview = "\n---\n".join(m[:220] for m in sug_msgs)
                _record_auto_action(
                    "auto_reply",
                    ch.get("phone", ""),
                    ch.get("name", ""),
                    str(ch.get("latest_inbound_text") or ""),
                    sent_preview,
                    lbl_str,
                )
                latest_in_short = str(ch.get("latest_inbound_text") or summary_txt).replace("\n", " ").strip()[:110]
                note_msg = (
                    f"⚡ رد تلقائي | {ch.get('name')} ({ch.get('phone')})\n"
                    f"💬 العميل: {latest_in_short}\n"
                    f"✅ أُرسل: {lbl_str}"
                )
                for target_uid in recipients:
                    api.send_message(target_uid, note_msg)
                continue

        # 3) Custom / non-Quick-Reply / complaints / special requests -> ALWAYS ask Hazem first (Mini History + New + Action + Direct ERP Link)
        seq_num = _assign_daily_seq_number(ch, summary_txt)
        hist_block, new_line = _build_mini_history_and_new(ch, max_history=4)
        short_ctx = str(summary_txt or "").replace("\n", " ").strip()[:140]
        act_line = str(action_txt or short_ctx).replace("\n", " ").strip()[:140]
        learn_ctx = f"{short_ctx} | {new_line}" if new_line else short_ctx
        erp_link = f"https://whatsapp.dilmun-erp.com/inbox/{ch.get('conv_id')}" if ch.get("conv_id") else ""

        header_line = f"📩 #{seq_num} | {ch['name']} ({ch['phone']})"
        alert_lines = [header_line]
        if erp_link:
            alert_lines.append(f"🔗 فتح الشات: {erp_link}")
        if hist_block:
            alert_lines.append(f"📜 قبلها:\n{hist_block}")
        alert_lines.append(f"💬 الجديد: {new_line}")
        if vision_note:
            alert_lines.append(vision_note)
        if act_line:
            alert_lines.append(f"🎯 الأكشن: {act_line}")

        reply_markup = None
        if sug_msgs:
            combined_preview = "\n---\n".join(sug_msgs)
            alert_lines.append(f"💡 الرد المقترح:\n{combined_preview[:500]}")
            draft = _save_wa_draft(
                recipients[0],
                ch.get("conv_id"),
                ch.get("phone", ""),
                ch.get("name", "عميل"),
                combined_preview,
                messages=sug_msgs,
                context_summary=learn_ctx,
            )
            reply_markup = _wa_draft_keyboard(draft["draft_id"], has_msg=True, msg_count=len(sug_msgs))
        else:
            draft = _save_wa_draft(
                recipients[0],
                ch.get("conv_id"),
                ch.get("phone", ""),
                ch.get("name", "عميل"),
                "",
                messages=[],
                context_summary=learn_ctx,
            )
            reply_markup = _wa_draft_keyboard(draft["draft_id"], has_msg=False)

        out_msg = "\n".join(alert_lines)
        _append_history("team_shared", "assistant", out_msg)
        for target_uid in recipients:
            api.send_message(target_uid, out_msg, reply_markup=reply_markup)

        # If the customer filled a pickup form, also send a standalone copy-paste Delivery card (with Location link merged!)
        delivery_card = _extract_delivery_card_if_present(ch)
        if delivery_card:
            card_msg = f"🚚 بطاقة Delivery جاهزة للنسخ (Chat #{ch['conv_id']}):\n\n{delivery_card}"
            _append_history("team_shared", "assistant", card_msg)
            for target_uid in recipients:
                api.send_message(target_uid, delivery_card)

        # If this complaint needs a group message (Complaints / Customer Service / Delivery / Branch),
        # send it as a clean standalone copy-paste message with an inline "✏️ تعديل الاقتراح" learning button!
        if group_esc_en:
            gd = _save_group_draft(recipients[0], group_target, group_esc_en, context_summary=learn_ctx, phone=ch.get("phone", ""))
            g_lbl = _GROUP_TARGET_LABELS.get(group_target, "جروب الكاستمر سيرفيس")
            _append_history("team_shared", "assistant", f"[{g_lbl}]\n{group_esc_en}")
            for target_uid in recipients:
                api.send_message(target_uid, f"📤 مقترح لـ {g_lbl}", disable_web_page_preview=True)
                api.send_message(target_uid, group_esc_en, reply_markup=_group_edit_markup(gd["draft_id"]), disable_web_page_preview=True)


def check_and_followup_order_links(api: TelegramAPI, cfg: dict[str, Any]) -> None:
    """Every 5-min check: if a customer with explicit order intent received the order link
    >= 15 minutes ago (up to 3h) with NO order confirmation, automatically send QR #51 ('قدرتوا تسووا الطلب ؟').
    Proactive price/offer links are excluded so we never bother browsers.
    """
    if not (cfg.get("enabled_auto_playwright_sync") and is_erp_connector_ready()):
        return
    res = http_find_pending_order_link_followups(min_minutes=15.0, max_minutes=180.0)
    if not res.get("ok"):
        return
    candidates = res.get("candidates") or []
    if not candidates:
        return

    state = _load_json_store(INBOX_STATE_PATH, {"seen_inbound_ids": []})
    done_keys: list[str] = [str(x) for x in (state.get("followed_up_link_keys") or []) if x]
    done_set = set(done_keys)

    qrs = _get_cached_quick_replies()
    qr_51 = next((q for q in qrs if str(q.get("id")) == "51" or str(q.get("title") or "").strip() == "قدرتوا"), None)
    followup_text = str((qr_51 or {}).get("body") or "قدرتوا تسووا الطلب ؟").strip()
    recipients = get_broadcast_targets(cfg)

    changed = False
    for cand in candidates[:5]:
        cid = cand.get("conv_id")
        lmid = cand.get("link_msg_id")
        key = f"{cid}:{lmid}"
        if not cid or key in done_set:
            continue
        r_send = send_whatsapp_inbox_reply(
            conv_id=cid,
            phone=cand.get("phone", ""),
            message_text=followup_text,
            headless=True,
        )
        if r_send.get("ok"):
            done_keys.append(key)
            done_set.add(key)
            changed = True
            _record_auto_action(
                "auto_reply",
                cand.get("phone", ""),
                cand.get("name", ""),
                f"طلب رابط للطلب ولم يصل تأكيد بعد {int(cand.get('elapsed_min') or 15)} دقيقة",
                followup_text,
                "متابعة الرابط بعد 15 د (QR #51 قدرتوا)",
            )
            note = (
                f"🔄 متابعة رابط طلب (بعد {int(cand.get('elapsed_min') or 15)} د) | "
                f"{cand.get('name')} ({cand.get('phone')})\n"
                f"✅ أُرسل: {followup_text}"
            )
            for uid in recipients:
                api.send_message(uid, note)

    if changed:
        state["followed_up_link_keys"] = done_keys[-300:]
        _save_json_store(INBOX_STATE_PATH, state)


def _resolve_sender_label(cfg: dict[str, Any], chat_id: str | int, from_user: dict[str, Any] | None = None) -> str:
    if isinstance(from_user, dict):
        fname = str(from_user.get("first_name") or "").strip()
        if fname:
            return fname
    owner = str(cfg.get("chat_id") or "").strip()
    return "حازم" if str(chat_id) == owner else "مصطفى"


def mirror_to_team(
    api: TelegramAPI,
    cfg: dict[str, Any],
    sender_chat_id: str | int,
    sender_label: str,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    parse_mode: str = "",
    disable_web_page_preview: bool = False,
) -> None:
    """Send a synchronized copy of bot messages/alerts/drafts to all other authorized team members.
    Skips mirroring when sent inside the configured shared Telegram Team Group (everyone already sees it).
    """
    if not text:
        return
    src = str(sender_chat_id)
    grp_id = str(cfg.get("team_group_chat_id") or "").strip()
    if grp_id and src == grp_id:
        return
    label = sender_label or _resolve_sender_label(cfg, src)
    hdr = f"👥 [مشترك — {html.escape(label) if parse_mode == 'HTML' else label}]\n"
    mirrored = hdr + text
    for uid in sorted(get_allowed_chat_ids(cfg)):
        if uid != src:
            try:
                api.send_message(
                    uid,
                    mirrored,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                    disable_web_page_preview=disable_web_page_preview,
                )
            except Exception as exc:
                print(f"[Warn] mirror_to_team failed for {uid}: {exc}")


def get_broadcast_targets(cfg: dict[str, Any]) -> list[str]:
    """Return [team_group_chat_id] when a shared Telegram group is linked, else all private allowed chat IDs."""
    grp_id = str(cfg.get("team_group_chat_id") or "").strip()
    if grp_id:
        return [grp_id]
    return sorted(get_allowed_chat_ids(cfg))


def build_modamall_message(status_filter: str = "active") -> str:
    res = list_workshop_repairs({"status": status_filter})
    k = res.get("kpis") or {}
    items = res.get("items") or []
    lines = [
        "🛠️ Moda Mall — Love My Bag Workshop:",
        f"• في الورشة حالياً: {k.get('at_workshop_count', 0)} | بانتظار تسعيرة/موافقة: {k.get('awaiting_quote_or_approval', 0)}",
        f"• موافق عليه: {k.get('approved_count', 0)} ({k.get('approved_total_formatted', '0.000 BHD')}) | طلع: {k.get('exited_count', 0)}",
    ]
    if not items:
        lines.append("\nلا توجد جواتي مسجلة حالياً في هذا الفلتر.")
        return "\n".join(lines)
    lines.append("")
    for it in items[:10]:
        lines.append(
            f"• {it['repair_code']} — {it['customer_name']} ({it['customer_phone'] or '—'})\n"
            f"  {it['item_description'] or '—'} | وصول: {it['arrived_date']} ({it['days_at_workshop']} يوم)\n"
            f"  تسعيرة: {it['quote_bhd_formatted']} | الموافقة: {it['approval_label']} | الحالة: {it['status_label']}"
            + (f" (خروج: {it['exited_date']})" if it.get("exited_date") else "")
        )
    return "\n".join(lines)


def summarize_unread_inbox(
    api: TelegramAPI,
    chat_id: str | int,
    api_key: str,
    cfg: dict[str, Any] | None = None,
    sender_label: str = "",
) -> None:
    """Full on-demand 3-tier Inbox Sweep (/work, /run, /inbox):
    1) Pulls ALL unread chats (plus any unanswered customer handover chats).
    2) Marks ended/no-reply chats as Read automatically.
    3) Sends safe official Quick Replies (+ BenefitPay verified thanks + link trouble form) automatically.
    4) Outputs a grouped 3-category Executive Digest with clickable Dilmun ERP phone links,
       followed by interactive approval cards + standalone Delivery / @BranchPhone cards for needs_human chats.
    """
    api.send_message(chat_id, "⚙️ جاري فحص كل الشاتات الـ Unread والمعلقة وتصنيفها الآن...")
    unread_info = pull_inbox_actionable_chats(limit=150, filter_mode="unread", headless=True)
    if not unread_info.get("connected"):
        api.send_message(
            chat_id,
            f"⚠️ مش قادر أفتح الواتساب دلوقتي: {unread_info.get('error', 'Session expired')}\n"
            "افتح الداشبورد ← Synchronize ← Login Browser وسجّل دخول في 1991cleaning.com ثم Open Whatsapp (وفعّل Remember Me).",
        )
        return

    chats_by_id: dict[Any, dict[str, Any]] = {}
    for c in (unread_info.get("chats") or []):
        key = c.get("conv_id") or c.get("phone")
        if key:
            chats_by_id[key] = c

    # Also check open customer-spoke-last handover chats so nothing awaiting reply is missed
    extra_info = pull_inbox_actionable_chats(limit=15, filter_mode="needs_reply", headless=True)
    for c in (extra_info.get("chats") or []):
        key = c.get("conv_id") or c.get("phone")
        if not key or key in chats_by_id:
            continue
        cust_spoke_last = _customer_awaiting_human_reply(c)
        if int(c.get("unread_count") or 0) > 0 or (cust_spoke_last and (c.get("want_to_talk") or c.get("mode") == "AGENT")):
            chats_by_id[key] = c

    chats = list(chats_by_id.values())
    if not chats:
        done_empty = "✅ فحصت الشاتات كلها دلوقتي — مفيش أي محادثات Unread أو معلقة بدون رد!"
        api.send_message(chat_id, done_empty)
        if cfg is not None:
            mirror_to_team(api, cfg, chat_id, sender_label, done_empty)
        return

    total_unread = sum(1 for c in chats if int(c.get("unread_count") or 0) > 0)

    # Record latest_inbound_id into seen_inbound_ids so the 7-min watcher doesn't duplicate right after /work
    st_seen = _load_json_store(INBOX_STATE_PATH, {"seen_inbound_ids": []})
    seen_ids: list[int] = [int(x) for x in (st_seen.get("seen_inbound_ids") or []) if str(x).isdigit()]
    seen_set = set(seen_ids)
    for c in chats:
        lid = c.get("latest_inbound_id")
        if isinstance(lid, int) and lid not in seen_set:
            seen_ids.append(lid)
            seen_set.add(lid)
    st_seen["seen_inbound_ids"] = seen_ids[-400:]
    _save_json_store(INBOX_STATE_PATH, st_seen)

    def _html_phone_link(c_obj: dict[str, Any]) -> str:
        ph_s = html.escape(str(c_obj.get("phone") or "—").strip())
        cid_s = c_obj.get("conv_id")
        if cid_s:
            return f'<a href="https://whatsapp.dilmun-erp.com/inbox/{cid_s}">{ph_s}</a>'
        return ph_s

    auto_read_lines: list[str] = []
    auto_reply_lines: list[str] = []
    needs_human_lines: list[str] = []
    pending_cards_to_send: list[dict[str, Any]] = []

    quick_replies = _get_cached_quick_replies() if api_key else []

    for ch in chats[:150]:
        nm_esc = html.escape(str(ch.get("name") or "عميل").strip())
        ph_lnk = _html_phone_link(ch)
        is_unread = int(ch.get("unread_count") or 0) > 0

        # Fast path 1: Reaction (❤️/👍/✅), Sticker, or clear closing ack
        ended_reason = _detect_conversation_ended_signal(ch)
        if ended_reason and ch.get("conv_id"):
            if is_unread:
                try:
                    http_mark_whatsapp_chat_read(int(ch["conv_id"]))
                except Exception:
                    pass
            _record_auto_action(
                "auto_read",
                ch.get("phone", ""),
                ch.get("name", ""),
                str(ch.get("latest_inbound_text") or ended_reason),
                "",
                ended_reason,
            )
            auto_read_lines.append(f"• {nm_esc} ({ph_lnk}) — {html.escape(ended_reason)}")
            continue

        # Fast path 2: Link trouble -> send manual order form ('زودنا') directly
        trouble_qr = _detect_order_link_trouble_reply(ch, quick_replies or _get_cached_quick_replies())
        if trouble_qr and ch.get("conv_id"):
            form_txt, form_lbl = trouble_qr
            r_form = send_whatsapp_inbox_reply(conv_id=ch.get("conv_id"), phone=ch.get("phone", ""), message_text=form_txt, headless=True)
            if r_form.get("ok"):
                _record_auto_action("auto_reply", ch.get("phone", ""), ch.get("name", ""), str(ch.get("latest_inbound_text") or ""), form_txt[:220], form_lbl)
                auto_reply_lines.append(f"• {nm_esc} ({ph_lnk}) ← <b>{html.escape(form_lbl)}</b>")
                continue

        # Fast path 3: Voice / Video / Image (BenefitPay Vision OCR)
        vision_note = ""
        latest_media_url = str(ch.get("latest_inbound_media_url") or "").strip()
        latest_in_tp = str(ch.get("latest_inbound_type") or "").lower()
        if api_key and latest_media_url and latest_in_tp in ("audio", "voice", "video"):
            vision_note = analyze_customer_media_with_gemini(
                latest_media_url,
                latest_in_tp,
                api_key,
                mime_type=str(ch.get("latest_inbound_media_mime") or ""),
            )
        elif api_key and latest_in_tp == "image" and latest_media_url:
            inv_amt = ch.get("latest_invoice_amount")
            inv_no = str(ch.get("latest_invoice_no") or "")
            vres = analyze_customer_image_with_gemini(
                latest_media_url,
                api_key,
                mime_type=str(ch.get("latest_inbound_media_mime") or "image/jpeg"),
                invoice_amount=float(inv_amt) if inv_amt is not None else None,
                invoice_no=inv_no,
            )
            if vres.get("ok") and vres.get("is_payment_receipt"):
                paid_s = f"{vres['paid_amount_bhd']:.3f} BHD" if vres.get("paid_amount_bhd") is not None else "غير واضح"
                inv_s = f"{inv_amt:.3f} BHD" if inv_amt is not None else "غير متوفرة"
                if vres.get("payment_status") == "success" and vres.get("match_status") == "match":
                    qrs_v = quick_replies or _get_cached_quick_replies()
                    q22 = next((q for q in qrs_v if str(q.get("id")) == "22"), None)
                    thanks_txt = str((q22 or {}).get("body") or "عليكم بالعافية 🌹\nالله يغنيكم").strip()
                    r_th = send_whatsapp_inbox_reply(conv_id=ch.get("conv_id"), phone=ch.get("phone", ""), message_text=thanks_txt, headless=True)
                    if r_th.get("ok"):
                        _record_auto_action("auto_reply", ch.get("phone", ""), ch.get("name", ""), f"إيصال دفع BenefitPay ({paid_s}) مطابق للفاتورة {inv_no} ({inv_s})", thanks_txt, "QR #22 (إيصال دفع مطابق ✅)")
                        auto_reply_lines.append(
                            f"• {nm_esc} ({ph_lnk}) ← <b>عليكم بالعافية الله يغنيكم</b> (إيصال مطابق {html.escape(paid_s)} ✅)"
                        )
                        continue
                elif vres.get("match_status") == "mismatch":
                    diff_v = vres.get("diff_bhd")
                    diff_s = f"{diff_v:+.3f} BHD" if diff_v is not None else ""
                    vision_note = f"⚠️ إيصال دفع غير مطابق! الفاتورة {inv_no}: {inv_s} ≠ المدفوع: {paid_s} ({diff_s})"
                else:
                    vision_note = f"🧾 إيصال دفع ({paid_s}) — حالة التحويل: {vres.get('payment_status')} (الفاتورة {inv_no}: {inv_s})"
            elif vres.get("ok") and vres.get("summary_ar"):
                vision_note = f"🖼️ محتوى الصورة: {vres['summary_ar']}"

        if api_key:
            sug = _suggest_reply_for_chat(ch, quick_replies, api_key)
            triage = sug.get("triage") or "needs_human"
            summary_txt = sug["summary"]
            sug_msgs = sug["messages"]
            sug_labels = sug["qr_labels"]
            sug_source = sug.get("source") or "none"
            group_target = str(sug.get("group_target") or "customer_service").strip()
            group_esc_en = str(sug.get("group_escalation_en") or "").strip()
        else:
            triage = "needs_human"
            summary_txt = str(ch.get("latest_inbound_text") or "").strip()[:140]
            sug_msgs = []
            sug_labels = []
            sug_source = "none"
            group_target = "customer_service"
            group_esc_en = ""

        # Category 1: No reply needed -> mark Read
        if triage == "no_reply" and ch.get("conv_id"):
            if is_unread:
                try:
                    http_mark_whatsapp_chat_read(int(ch["conv_id"]))
                except Exception:
                    pass
            _record_auto_action("auto_read", ch.get("phone", ""), ch.get("name", ""), str(ch.get("latest_inbound_text") or ""), "", summary_txt)
            short_r = html.escape(str(summary_txt or "").replace("\n", " ").strip()[:85])
            auto_read_lines.append(f"• {nm_esc} ({ph_lnk}) — {short_r}")
            continue

        # Category 2: Official Quick Reply -> send directly
        if triage == "auto_quick_reply" and sug_source == "quick_reply" and sug_msgs and ch.get("conv_id"):
            auto_ok = True
            for i_m, m_txt in enumerate(sug_msgs):
                if i_m > 0:
                    time.sleep(0.8)
                r_auto = send_whatsapp_inbox_reply(conv_id=ch.get("conv_id"), phone=ch.get("phone", ""), message_text=m_txt, headless=True)
                if not r_auto.get("ok"):
                    auto_ok = False
                    break
            if auto_ok:
                lbl_str = " + ".join(sug_labels) if sug_labels else "Quick Reply"
                _record_auto_action("auto_reply", ch.get("phone", ""), ch.get("name", ""), str(ch.get("latest_inbound_text") or ""), "\n---\n".join(m[:220] for m in sug_msgs), lbl_str)
                auto_reply_lines.append(f"• {nm_esc} ({ph_lnk}) ← <b>{html.escape(lbl_str)}</b>")
                continue

        # Category 3: Needs Hazem's approval or direct intervention
        seq_num = _assign_daily_seq_number(ch, summary_txt)
        hist_block, new_line = _build_mini_history_and_new(ch, max_history=4)
        short_ctx = str(summary_txt or "").replace("\n", " ").strip()[:140]
        act_line = str((sug.get("action") if api_key else "") or short_ctx).replace("\n", " ").strip()[:140]
        learn_ctx = f"{short_ctx} | {new_line}" if new_line else short_ctx
        erp_link = f"https://whatsapp.dilmun-erp.com/inbox/{ch.get('conv_id')}" if ch.get("conv_id") else ""

        needs_human_lines.append(
            f"• <b>#{seq_num}</b> {nm_esc} ({ph_lnk}) — {html.escape(short_ctx[:95])}"
        )

        lines_card = [f"📩 #{seq_num} | {ch['name']} ({ch['phone']})"]
        if erp_link:
            lines_card.append(f"🔗 فتح الشات: {erp_link}")
        if hist_block:
            lines_card.append(f"📜 قبلها:\n{hist_block}")
        lines_card.append(f"💬 الجديد: {new_line}")
        if vision_note:
            lines_card.append(vision_note)
        if act_line:
            lines_card.append(f"🎯 الأكشن: {act_line}")
        if sug_msgs:
            combined_preview = "\n---\n".join(sug_msgs)
            lines_card.append(f"💡 الرد المقترح:\n{combined_preview[:500]}")
            draft = _save_wa_draft(chat_id, ch.get("conv_id"), ch.get("phone", ""), ch.get("name", "عميل"), combined_preview, messages=sug_msgs, context_summary=learn_ctx)
            markup_card = _wa_draft_keyboard(draft["draft_id"], has_msg=True, msg_count=len(sug_msgs))
        else:
            draft = _save_wa_draft(chat_id, ch.get("conv_id"), ch.get("phone", ""), ch.get("name", "عميل"), "", messages=[], context_summary=learn_ctx)
            markup_card = _wa_draft_keyboard(draft["draft_id"], has_msg=False)

        pending_cards_to_send.append(
            {
                "card_txt": "\n".join(lines_card),
                "markup": markup_card,
                "delivery_card": _extract_delivery_card_if_present(ch),
                "group_target": group_target,
                "group_esc_en": group_esc_en,
                "learn_ctx": learn_ctx,
                "phone": ch.get("phone", ""),
            }
        )

    # 1) Send the Executive 3-Category Summary Digest FIRST (with clickable HTML phone links!)
    total_scanned = len(auto_read_lines) + len(auto_reply_lines) + len(needs_human_lines)
    digest_parts = [
        f"📊 <b>ملخص فحص الشاتات</b> (إجمالي: <b>{total_scanned}</b> | Unread حالياً: <b>{total_unread}</b>)",
        f"👁️ مقروءة تلقائياً: <b>{len(auto_read_lines)}</b> | ⚡ رد تلقائي: <b>{len(auto_reply_lines)}</b> | 🎯 تحتاج تدخلك: <b>{len(needs_human_lines)}</b>",
    ]
    if auto_read_lines:
        digest_parts.append("\n1️⃣ <b>اتعملت Read تلقائياً (لا تحتاج رد):</b>\n" + "\n".join(auto_read_lines))
    if auto_reply_lines:
        digest_parts.append("\n2️⃣ <b>تم الرد تلقائياً بالـ Quick Replies:</b>\n" + "\n".join(auto_reply_lines))
    if needs_human_lines:
        digest_parts.append("\n3️⃣ <b>تحتاج موافقتك / تدخلك المباشر (البطاقات بالأسفل 👇):</b>\n" + "\n".join(needs_human_lines))
    else:
        digest_parts.append("\n✅ <b>لا توجد أي محادثة تحتاج تدخلك حالياً!</b>")

    digest_html = "\n".join(digest_parts)
    for chunk_start in range(0, len(digest_html), 3800):
        chunk = digest_html[chunk_start:chunk_start + 3800]
        api.send_message(chat_id, chunk, parse_mode="HTML", disable_web_page_preview=True)
        if cfg is not None:
            mirror_to_team(api, cfg, chat_id, sender_label, chunk, parse_mode="HTML", disable_web_page_preview=True)

    # 2) Send each actionable needs_human card + standalone Delivery Card + standalone @BranchPhone English escalation
    for item in pending_cards_to_send:
        api.send_message(chat_id, item["card_txt"], reply_markup=item["markup"], disable_web_page_preview=True)
        if cfg is not None:
            mirror_to_team(api, cfg, chat_id, sender_label, item["card_txt"], reply_markup=item["markup"], disable_web_page_preview=True)
        if item["delivery_card"]:
            api.send_message(chat_id, item["delivery_card"], disable_web_page_preview=True)
            if cfg is not None:
                mirror_to_team(api, cfg, chat_id, sender_label, item["delivery_card"], disable_web_page_preview=True)
        if item["group_esc_en"]:
            gt = item.get("group_target") or "customer_service"
            gd = _save_group_draft(chat_id, gt, item["group_esc_en"], context_summary=item.get("learn_ctx", ""), phone=item.get("phone", ""))
            g_lbl = _GROUP_TARGET_LABELS.get(gt, "جروب الكاستمر سيرفيس")
            hdr_g = f"📤 مقترح لـ {g_lbl}"
            api.send_message(chat_id, hdr_g, disable_web_page_preview=True)
            api.send_message(chat_id, item["group_esc_en"], reply_markup=_group_edit_markup(gd["draft_id"]), disable_web_page_preview=True)
            if cfg is not None:
                mirror_to_team(api, cfg, chat_id, sender_label, hdr_g, disable_web_page_preview=True)
                mirror_to_team(api, cfg, chat_id, sender_label, item["group_esc_en"], reply_markup=_group_edit_markup(gd["draft_id"]), disable_web_page_preview=True)


def run_end_of_day_routine(api: TelegramAPI, cfg: dict[str, Any], target_chat_id: str | int | None = None) -> None:
    """Single clean 10:00 PM Bahrain-time end-of-day routine (authorized by Hazem):
    1) Auto-extracts & saves today's Daily Report and sends BOTH versions (Manager + Detailed).
    2) Sends today's full Auto-Replies Audit Report so Hazem can review every automatic reply.
    3) Automatically tags the next batch of 300 untagged customers (sequential numeric tag).
    4) Automatically schedules tomorrow's 08:30 AM Bahrain-time campaign (#next, sender 97336366777, template campaign_the_absence_was_long).
    5) Sends daily WhatsApp Groups + Hazem Chat sync preview.
    """
    now_bh = datetime.now(BH_TZ)
    today_bh = now_bh.date().isoformat()
    tomorrow_bh = (now_bh.date() + timedelta(days=1)).isoformat()
    recipients = [str(target_chat_id)] if target_chat_id else get_broadcast_targets(cfg)
    if not recipients:
        return

    # 1) Auto-extract & send today's Daily Report (both versions)
    report_msg = f"🌙 ملخص نهاية اليوم ({today_bh} — 10:00 م):\n\n"
    try:
        sig = pull_daily_report_signals(target_date=today_bh, headless=True)
        if sig.get("connected"):
            existing = list_daily_reports(date_from=today_bh, date_to=today_bh, limit=1)
            base = dict(existing[0]) if existing else {"report_date": today_bh}
            match = sig.get("match") or {}
            if sig.get("orders_count") is not None:
                base["orders_count"] = sig["orders_count"]
            if sig.get("conversations_count") is not None:
                base["conversations_count"] = sig["conversations_count"]
            base["wipes_inquiries"] = sig.get("wipes_inquiries", 0)
            base["reservice_count"] = sig.get("reservice_count", 0)
            base["refix_count"] = sig.get("refix_count", 0)
            base["other_complaints"] = sig.get("other_complaints", 0)
            base["complaint_summary"] = sig.get("complaint_summary", "")
            base["offers_inquiries"] = match.get("offers_count", 0)
            base["contact_numbers"] = match.get("numbers_text", "")
            base["details"] = {
                "signal_details": sig.get("signal_details") or [],
                "campaign_breakdown": match.get("campaign_breakdown") or [],
            }
            base["is_sample"] = 0
            saved = upsert_daily_report(base)
            report_msg += (
                f"👔 نسخة المدير ({saved['date_dmy']} - {saved['weekday_ar']}):\n"
                f"{saved['whatsapp_text']}\n\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"{saved['detailed_text']}"
            )
        else:
            report_msg += f"⚠️ تعذّر سحب بيانات اليوم أوتوماتيك ({sig.get('error', 'session expired')})."
    except Exception as exc:
        report_msg += f"⚠️ خطأ أثناء سحب التقرير اليومي: {exc}"

    for uid in recipients:
        api.send_message(uid, report_msg)

    # 2) Send today's Auto-Replies Audit Report
    try:
        audit_msg = _build_daily_auto_replies_report(today_bh)
        for chunk_start in range(0, len(audit_msg), 3800):
            chunk = audit_msg[chunk_start:chunk_start + 3800]
            for uid in recipients:
                api.send_message(uid, chunk)
    except Exception as exc:
        for uid in recipients:
            api.send_message(uid, f"⚠️ خطأ أثناء تجهيز تقرير الردود التلقائية: {exc}")

    # 3) Automatically tag next batch of 300 untagged customers (authorized by Hazem)
    newly_created_tag = ""
    try:
        tprev = preview_next_tag_batch(batch_size=300)
        if tprev.get("ok"):
            untagged_total = int(tprev.get("untagged_total") or 0)
            batch_count = int(tprev.get("batch_count") or 0)
            if untagged_total >= 300 and batch_count > 0:
                tres = assign_tag_to_untagged_batch(tag_name=tprev["tag_name"], batch_size=300)
                if tres.get("ok"):
                    newly_created_tag = str(tres.get("tag_name") or tprev["tag_name"])
                    tag_done_msg = (
                        f"🏷️ **تم عمل تاج جديد تلقائياً ✅**\n"
                        f"• اسم التاج: **{newly_created_tag}**\n"
                        f"• عدد العملاء: **{tres.get('tagged_count', batch_count)}** عميل\n"
                        f"• المتبقي بدون تاج: **{tres.get('remaining_untagged', 0):,}**"
                    )
                else:
                    tag_done_msg = f"⚠️ تعذّر عمل تاج 300 اسم تلقائياً: {tres.get('error', 'خطأ غير معروف')}"
                for uid in recipients:
                    api.send_message(uid, tag_done_msg)
            elif untagged_total > 0:
                for uid in recipients:
                    api.send_message(
                        uid,
                        f"🏷️ عدد العملاء بدون تاج حالياً **{untagged_total}** فقط (أقل من 300)، فتم تأجيل التاج التلقائي حتى يكتمل 300.",
                    )
            else:
                for uid in recipients:
                    api.send_message(uid, "🏷️ لا يوجد عملاء بدون تاج حالياً (Untagged = 0).")
    except Exception as exc:
        for uid in recipients:
            api.send_message(uid, f"⚠️ خطأ أثناء عمل التاج التلقائي: {exc}")

    # 4) Automatically schedule tomorrow's 08:30 AM Bahrain-time Campaign (authorized by Hazem)
    try:
        info = inspect_campaigns_and_tags(headless=True)
        if info.get("connected"):
            next_camp = str(info.get("next_campaign_number") or "120")
            target_tag = newly_created_tag or str(info.get("latest_numeric_tag") or "110")
            cres = create_scheduled_campaign(
                campaign_name=next_camp,
                tag_name=target_tag,
                schedule_date=tomorrow_bh,
                schedule_time="08:30",
                sender="97336366777",
                template_name="campaign_the_absence_was_long",
                headless=True,
            )
            if cres.get("ok"):
                camp_done_msg = (
                    f"📣 **تمت جدولة حملة بكرة تلقائياً ✅**\n"
                    f"• Campaign: **#{cres.get('campaign_name', next_camp)}**\n"
                    f"• Target Tag: **{cres.get('tag_name', target_tag)}** ({cres.get('matched_recipients', 0)} عميل)\n"
                    f"• Sender: `{cres.get('sender', '97336366777')}`\n"
                    f"• Template: `{cres.get('template_name', 'campaign_the_absence_was_long')}`\n"
                    f"• الموعد: **{tomorrow_bh} الساعة 08:30 صباحاً** (بتوقيت البحرين)"
                )
            else:
                camp_done_msg = f"⚠️ تعذّرت جدولة حملة بكرة تلقائياً: {cres.get('error', 'خطأ غير معروف')}"
            for uid in recipients:
                api.send_message(uid, camp_done_msg)
    except Exception as exc:
        for uid in recipients:
            api.send_message(uid, f"⚠️ خطأ أثناء جدولة الحملة التلقائية: {exc}")

    # 5) Daily WhatsApp Groups + Hazem Chat (66988803) Sync Preview (Damage & Loss + Moda Mall)
    try:
        sync_msg, sync_markup = _build_damage_sync_preview_response(recipients[0], days=7)
        if sync_markup is not None:
            for uid in recipients:
                api.send_message(uid, sync_msg, reply_markup=sync_markup)
    except Exception:
        pass


def build_tasks_approval_message() -> tuple[str, dict[str, Any] | None]:
    st = get_sync_status()
    k = st["damage_kpis"]
    s = st["snapshot"]
    tasks: list[str] = []
    buttons: list[list[dict[str, str]]] = []

    if k["sla_overdue_open"] > 0 or k["angry_open"] > 0:
        tasks.append(f"• {k['sla_overdue_open']} overdue case(s) & {k['angry_open']} angry customer(s) need follow-up.")
        buttons.append([{"text": "📋 عرض الحالات العاجلة", "callback_data": "show_alerts"}])

    if not st["today_daily_report"]:
        conv = s.get("whatsapp_conversations_1d")
        orders = s.get("dms_orders_1d")
        tasks.append(
            f"• Daily Report not saved yet (Synced: conv={conv if conv is not None else '—'}, orders={orders if orders is not None else '—'})."
        )
        if conv is not None:
            buttons.append([
                {"text": "✅ Approve: Save Daily Draft", "callback_data": "approve_daily_draft"},
                {"text": "⏭️ Skip", "callback_data": "skip_task"},
            ])

    untagged = s.get("whatsapp_untagged_count")
    if isinstance(untagged, int) and untagged >= 300:
        next_tag = s.get("next_tag") or "111"
        tasks.append(f"• {untagged} untagged numbers ready — create Tag {next_tag} (batch of 300)?")
        buttons.append([
            {"text": f"✅ Approve Tag {next_tag} Plan", "callback_data": f"approve_tag_{next_tag}"},
            {"text": "⏭️ Skip", "callback_data": "skip_task"},
        ])

    next_camp = s.get("next_campaign") or "120"
    if s.get("latest_campaign"):
        tasks.append(
            f"• Next Campaign #{next_camp} (97336366777 · campaign_the_absence_was_long · 07:30 a.m.) awaits target tag & approval."
        )

    if not tasks:
        return "كل المهام اليومية منظمة ومفيش حاجة معلقة الآن.", None

    msg = "1991 Laundry — Pending Tasks for Your Approval:\n\n" + "\n".join(tasks)
    msg += "\n\n(لن يتم إرسال أي رسالة لعميل أو تعديل Tag أو حملة بدون موافقتك.)"
    markup = {"inline_keyboard": buttons} if buttons else None
    return msg, markup


def handle_text_message(
    api: TelegramAPI,
    chat_id: str | int,
    text: str,
    photo_rel: str = "",
    sender_label: str = "",
    cfg: dict[str, Any] | None = None,
) -> None:
    cfg = cfg if cfg is not None else load_config()
    sender_label = sender_label or _resolve_sender_label(cfg, chat_id)
    raw = (text or "").strip()
    lower = raw.lower()
    cmd = lower.split()[0].split("@")[0] if lower else ""

    if cmd in ("/start", "/help"):
        api.send_message(
            chat_id,
            "أهلاً بيك يا حازم! أنا مساعد 1991 Laundry.\n\n"
            "الأوامر السريعة:\n"
            "/work (أو /run) — فحص شامل لكل الشاتات الـ Unread (يعمل Read للمنتهي + يرد تلقائياً بـ Quick Replies + يعرض لك اللي يحتاج تدخلك)\n"
            "/autoreplies — سجل الرسائل اللي اترد عليها تلقائياً اليوم\n"
            "/status — ملخص الحالة كلها دلوقتي\n"
            "/alerts — الحالات المتأخرة والعملاء المتضايقين\n"
            "/daily — رسالة الواتساب اليومية (أو /daily 2026-12-25)\n"
            "/eod — روتين نهاية اليوم (التقرير اليومي + التاجات + حملة 8:30 ص)\n"
            "/modamall — حالة الجواتي في ورشة مودا مول (Love My Bag)\n"
            "/wa_qr — ربط واتساب خدمة العملاء بـ QR Code (قراءة الجروبات 24/7)\n"
            "/wa_pair 973XXXXXXXX — ربط واتساب بكود 8 أرقام (على نفس الموبايل)\n"
            "/wa_groups — عرض جروبات واتساب المربوطة\n"
            "/sync_damaged — مزامنة ليبل damaged (إضافة المفتوحة وحذف المغلقة)\n"
            "/sync_wa_cases — فحص جروب damaged_and_lost والبحث في before ثم معاينة وموافقة\n"
            "/learned — عرض الردود المخصصة اللي تعلّمها البوت\n"
            "/cloud — فحص مكان تشغيل البوت (سحابة 24/7 ولا لابتوب)\n\n"
            "وتقدر تكلمني عادي بالمصري أو الإنجليزي (كتابة أو فويس) — وتقولي مثلاً (رد على محادثة رقم 1 بكذا)!",
        )
        return

    if cmd == "/status":
        out = build_status_message()
        api.send_message(chat_id, out)
        mirror_to_team(api, cfg, chat_id, sender_label, out)
        return

    if cmd == "/modamall":
        out = build_modamall_message("active")
        api.send_message(chat_id, out)
        mirror_to_team(api, cfg, chat_id, sender_label, out)
        return

    if lower == "/wa_qr":
        st = wa_bridge_status()
        if st.get("connected"):
            me_phone = (st.get("me") or {}).get("phone") or "—"
            out = f"✅ WhatsApp Web متصل بالفعل!\n• الرقم: {me_phone}\n• الجروبات: {st.get('groups_count', 0)}\n• الرسايل المحفوظة: {st.get('messages_count', 0)}"
            api.send_message(chat_id, out)
            return
        png = wa_bridge_qr_png()
        if png:
            api.send_photo_bytes(
                chat_id,
                png,
                caption=(
                    "امسح الكود ده من واتساب رقم خدمة العملاء:\n"
                    "واتساب ← الأجهزة المرتبطة ← ربط جهاز\n\n"
                    "ولو بتستخدم نفس الموبايل، ابعت: /wa_pair 973XXXXXXXX"
                ),
            )
            return
        api.send_message(
            chat_id,
            f"⚠️ كود الـ QR مش جاهز حالياً (الحالة: {st.get('status', 'offline')}).\n"
            "استنى ثواني وجرب `/wa_qr` تاني، أو استخدم `/wa_pair 973XXXXXXXX`.",
        )
        return

    if lower.startswith("/wa_pair"):
        parts = raw.split(None, 1)
        if len(parts) < 2 or not parts[1].strip():
            api.send_message(chat_id, "اكتب الرقم بعد الأمر، مثلاً:\n/wa_pair 97336366777")
            return
        phone = parts[1].strip()
        res = wa_bridge_request_pairing_code(phone)
        if res.get("ok") and res.get("code"):
            api.send_message(
                chat_id,
                f"🔑 كود ربط واتساب للرقم {res.get('phone')}:\n\n"
                f"👉 {res['code']}\n\n"
                "افتح واتساب ← الأجهزة المرتبطة ← ربط جهاز ← **الربط برقم الهاتف بدلاً من ذلك** ودخّل الكود ده.",
            )
        else:
            api.send_message(chat_id, f"⚠️ تعذّر استخراج كود الربط: {res.get('error', 'خطأ غير معروف')}")
        return

    if lower == "/wa_groups":
        res = wa_bridge_list_groups()
        if not res.get("connected") and not res.get("groups"):
            api.send_message(
                chat_id,
                f"⚠️ WhatsApp Web مش مربوط حالياً ({res.get('error', 'not connected')}).\n"
                "ابعت /wa_pair 973XXXXXXXX أو /wa_qr عشان تربطه.",
            )
            return
        grps = res.get("groups") or []
        if not grps:
            api.send_message(chat_id, "مفيش جروبات محمّلة لسه — استنى دقيقة بعد الربط وجرّب تاني.")
            return
        lines = [f"👥 جروبات WhatsApp Web المربوطة ({len(grps)}):"]
        for g in grps[:25]:
            star = "⭐ " if g.get("watched") else "• "
            lines.append(f"{star}{g.get('name')} ({g.get('cached_messages', 0)} رسالة)")
        out = "\n".join(lines)
        api.send_message(chat_id, out)
        mirror_to_team(api, cfg, chat_id, sender_label, out)
        return

    if cmd == "/cloud":
        sys_os = platform.system()
        env_label = "Linux Cloud 24/7 ☁️" if sys_os == "Linux" else f"{sys_os} Laptop 💻"
        snap = load_erp_snapshot()
        api.send_message(
            chat_id,
            f"🖥️ 1991 Laundry Bot Runtime:\n"
            f"• Environment: {env_label}\n"
            f"• Host: {socket.gethostname()}\n"
            f"• Server Time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"• WhatsApp Connected: {'Yes ✅' if snap.get('whatsapp_connected') else 'No ⚠️'}\n"
            f"• DMS Connected: {'Yes ✅' if snap.get('dms_connected') else 'No ⚠️'}\n"
            f"• Last ERP Sync: {snap.get('last_erp_sync_at') or '—'}",
        )
        return

    if cmd == "/alerts":
        out = build_alerts_message()
        api.send_message(chat_id, out)
        mirror_to_team(api, cfg, chat_id, sender_label, out)
        return

    if cmd == "/daily":
        parts = raw.split()
        target_d = parts[1].strip() if len(parts) > 1 else None
        out = build_daily_message(target_d)
        api.send_message(chat_id, out)
        mirror_to_team(api, cfg, chat_id, sender_label, out)
        return

    if cmd == "/sync_damaged":
        api.send_message(chat_id, "🏷️ جاري مزامنة ليبل `damaged` على الواتساب...")
        res = _reconcile_all_damaged_labels()
        if res.get("ok"):
            out = (
                f"✅ تمت مزامنة ليبل **{res.get('label_name', 'damaged')}**:\n"
                f"• إجمالي الحالات المفتوحة: {res.get('total_open_phones', 0)}\n"
                f"• تمت إضافتهم: {len(res.get('added') or [])}\n"
                f"• تمت إزالتهم (بعد الإغلاق): {len(res.get('removed') or [])}\n"
                f"• أرقام بدون شات مطابق: {len(res.get('not_found') or [])}"
            )
        else:
            out = f"⚠️ تعذّرت مزامنة ليبل damaged: {res.get('error', 'خطأ غير معروف')}"
        api.send_message(chat_id, out)
        mirror_to_team(api, cfg, chat_id, sender_label, out)
        return

    if cmd == "/sync_wa_cases":
        parts = raw.split()
        days_arg = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 35
        api.send_message(chat_id, f"🔎 جاري فحص جروب damaged_and_lost والبحث في جروب before (آخر {days_arg} يوم)...")
        out, markup = _build_damage_sync_preview_response(chat_id, days=days_arg)
        api.send_message(chat_id, out, reply_markup=markup)
        mirror_to_team(api, cfg, chat_id, sender_label, out, reply_markup=markup)
        return

    if cmd == "/ai":
        ai_q = raw[len("/ai"):].strip()
        if not ai_q:
            api.send_message(
                chat_id,
                "🤖 **وضع الشات مع الـ AI جاهز!**\n"
                "تقدر تكتب أو تسجّل فويس مباشرة في أي وقت (أو تضغط زر **🤖 وجّه الـ AI** تحت أي محادثة):\n"
                "• مثال 1: `رد على محادثة رقم 3 بالإنجليزي وقوله الطلب جاهز بكره`\n"
                "• مثال 2: `ترجم لي الكلام ده للإنجليزي بشكل مهذب: ...`\n"
                "• مثال 3: `صغ لي رد لبق للعميل رقم 2 إنا ما نقدر نعوضه`\n"
                "وهجهّز لك الرد وأعرضه عليك للموافقة قبل ما يتبعت لأي عميل.",
            )
            return
        gemini_key = get_gemini_api_key(cfg)
        if gemini_key:
            reply_txt, reply_markup = run_ai_agent(api, chat_id, ai_q, gemini_key, photo_rel=photo_rel)
            api.send_message(chat_id, reply_txt, reply_markup=reply_markup)
            mirror_to_team(api, cfg, chat_id, sender_label, reply_txt, reply_markup=reply_markup)
        return

    if cmd in ("/work", "/run", "/check", "/inbox"):
        summarize_unread_inbox(api, chat_id, get_gemini_api_key(cfg), cfg=cfg, sender_label=sender_label)
        return

    if cmd == "/eod":
        api.send_message(chat_id, "🌙 جاري تجهيز ملخص نهاية اليوم للجميع (التقرير اليومي + تقرير الردود التلقائية + التاجات + حملة 8:30 ص)...")
        run_end_of_day_routine(api, cfg, target_chat_id=None)
        return

    if cmd == "/tasks":
        msg, markup = build_tasks_approval_message()
        api.send_message(chat_id, msg, reply_markup=markup)
        mirror_to_team(api, cfg, chat_id, sender_label, msg, reply_markup=markup)
        return

    if cmd == "/sync":
        parts = raw.split()
        target_d = parts[1].strip() if len(parts) > 1 else date.today().isoformat()
        api.send_message(chat_id, f"جاري المزامنة ليوم {target_d}...")
        res = run_local_sync(
            import_inbox_folder,
            DEFAULT_DB_PATH,
            UPLOADS_DIR,
            INBOX_DIR,
            pull_erp=bool(is_erp_connector_ready() and cfg.get("enabled_auto_playwright_sync")),
            target_date=target_d,
        )
        note = f"Imported {res['imported_inbox_count']} file(s) from inbox."
        if res.get("erp_pull_note"):
            note += f"\n{res['erp_pull_note']}"
        if res.get("daily_auto_updated"):
            note += f"\nDaily Report ({target_d}) auto-updated ✓"
        out = f"{note}\n\n{build_status_message()}"
        api.send_message(chat_id, out)
        mirror_to_team(api, cfg, chat_id, sender_label, out)
        return

    # Direct numeric Daily Report input (explicit keywords)
    if any(k in lower for k in ("orders ", "conversations ", "wipes ", "offers ")):
        parsed_d = parse_daily_report_text(raw)
        saved = upsert_daily_report(parsed_d)
        out = f"✅ Saved Daily Report ({saved['date_dmy']}):\n\n{saved['whatsapp_text']}"
        api.send_message(chat_id, out)
        mirror_to_team(api, cfg, chat_id, sender_label, out)
        return

    # Photo with empty/complaint caption -> safely add as Damage & Loss case
    if photo_rel and (not raw or any(w in lower for w in ("جوتي", "كوتشي", "تلف", "فقدان", "ضايع", "شكوى", "damage", "lost", "shoe"))):
        parsed_c = parse_random_complaint(raw or "شكوى واردة من تليجرام مع صورة")
        parsed_c["after_image"] = photo_rel
        created = create_case(parsed_c)
        _sync_phone_damaged_label_bg(created.get("customer_phone", ""))
        out = (
            f"✅ تمت إضافة الحالة {created['case_number']}\n"
            f"Customer: {created['customer_name']} ({created['customer_phone'] or '—'})\n"
            f"Item: {created['item_description'] or created['category_label']} | {created['issue_label']}\n"
            f"21-Day Limit: {created['sla_label']}"
        )
        api.send_message(chat_id, out)
        mirror_to_team(api, cfg, chat_id, sender_label, out)
        return

    if lower == "/reset":
        CHAT_HISTORY.pop(str(chat_id), None)
        api.send_message(chat_id, "تمام، بدأت محادثة جديدة من الصفر.")
        return

    if lower == "/autoreplies":
        audit_msg = _build_daily_auto_replies_report()
        for chunk_start in range(0, len(audit_msg), 3800):
            api.send_message(chat_id, audit_msg[chunk_start:chunk_start + 3800])
        return

    if lower == "/learned":
        items = load_learned_replies()
        if not items:
            api.send_message(
                chat_id,
                "🧠 لسه مفيش ردود مخصصة متعلّمة حتى الآن.\n"
                "لما تضغط على زر (✍️ رد مخصص وتعلم البوت) وتوافق على الإرسال، هيتحفظ هنا تلقائياً.",
            )
            return
        lines = [f"🧠 **الردود المخصصة التي تعلّمها البوت ({len(items)})**:"]
        for idx, it in enumerate(items, 1):
            ctx = str(it.get("context") or "—").replace("\n", " ")[:90]
            rep = str(it.get("reply") or "").replace("\n", " ")[:110]
            lines.append(f"{idx}) [{it.get('saved_at', '')}] الحالة: {ctx}\n   💬 الرد: {rep}")
        lines.append("\nلحذف أي رد متعلّم اكتب: `/del_learned رقم` (مثلاً `/del_learned 1`).")
        api.send_message(chat_id, "\n".join(lines)[:3900])
        return

    if lower.startswith("/del_learned "):
        num_str = lower.split(None, 1)[1].strip()
        if num_str.isdigit():
            rem = delete_learned_reply(int(num_str))
            if rem:
                api.send_message(chat_id, f"🗑️ تم حذف الرد المتعلّم رقم {num_str}:\n{rem.get('reply', '')[:200]}")
            else:
                api.send_message(chat_id, f"⚠️ مفيش رد متعلّم برقم {num_str}.")
        else:
            api.send_message(chat_id, "اكتب الرقم بعد الأمر، مثلاً: `/del_learned 1`")
        return

    # Full Conversational AI Agent with Memory & Live Tools
    gemini_key = get_gemini_api_key(cfg)
    if gemini_key and raw:
        try:
            reply_txt, reply_markup = run_ai_agent(api, chat_id, raw, gemini_key, photo_rel=photo_rel)
            api.send_message(chat_id, reply_txt, reply_markup=reply_markup)
            mirror_to_team(api, cfg, chat_id, sender_label, reply_txt, reply_markup=reply_markup)
            return
        except Exception as exc:
            print(f"[Warn] AI Agent error: {exc}")

    # Safe fallback when Gemini isn't configured or timed out — DO NOT create junk cases!
    api.send_message(
        chat_id,
        "ما فهمتش طلبك بالظبط، وعشان ما أضيفش حاجة بالغلط ما سجلتش أي Case جديدة.\n\n"
        "استخدم واحد من الأوامر دي أو ابعت تفاصيل الشكوى/الأرقام بوضوح:\n"
        "/status — ملخص الحالة\n"
        "/daily — التقرير اليومي (أو /daily 2026-12-25)\n"
        "/modamall — ورشة مودا مول\n"
        "/inbox — فحص الرسائل غير المقروءة\n"
        "/alerts — الحالات المتأخرة\n"
        "/tasks — المهام المستنية موافقتك\n"
        "/sync — مزامنة (أو /sync 2026-12-25)",
    )


def handle_callback(api: TelegramAPI, cfg: dict[str, Any], cq: dict[str, Any]) -> None:
    cq_id = cq["id"]
    data = cq.get("data") or ""
    msg = cq.get("message") or {}
    chat_id = msg.get("chat", {}).get("id")
    msg_id = msg.get("message_id")
    from_user_id = str((cq.get("from") or {}).get("id") or chat_id)
    actor_label = _resolve_sender_label(cfg, from_user_id, cq.get("from"))

    if data == "show_alerts":
        api.answer_callback(cq_id, "Loading alerts...")
        api.send_message(chat_id, build_alerts_message())
        return

    if data == "approve_daily_draft":
        snap = load_erp_snapshot()
        saved = upsert_daily_report(
            {
                "report_date": date.today().isoformat(),
                "orders_count": snap.get("dms_orders_1d") or 0,
                "conversations_count": snap.get("whatsapp_conversations_1d") or 0,
            }
        )
        done_txt = f"✅ Approved & Saved Daily Draft ({saved['date_dmy']}):\n\n{saved['whatsapp_text']}"
        api.answer_callback(cq_id, "Daily draft saved ✓")
        if chat_id and msg_id:
            api.edit_message(chat_id, msg_id, done_txt)
        mirror_to_team(api, cfg, chat_id, actor_label, done_txt)
        return

    if data.startswith("approve_tag_"):
        tag_num = data.replace("approve_tag_", "")
        api.answer_callback(cq_id, f"Tag {tag_num} approved")
        if chat_id and msg_id:
            api.edit_message(
                chat_id,
                msg_id,
                f"✅ Approved plan to create Tag {tag_num} (batch of 300 untagged).\n"
                "Open Dilmun ERP / run Browser Agent to execute the tag assignment safely.",
            )
        return

    if data.startswith("edit_grp_"):
        gd_id = data.split("_", 2)[-1].strip()
        gstore = _load_json_store(PENDING_GROUP_DRAFTS_PATH, {"drafts": {}, "awaiting_edit": {}})
        gd = gstore.get("drafts", {}).get(gd_id)
        if not gd:
            api.answer_callback(cq_id, "الاقتراح ده منتهي.")
            return
        _clear_awaiting_modes(chat_id, from_user_id)
        gstore = _load_json_store(PENDING_GROUP_DRAFTS_PATH, {"drafts": {}, "awaiting_edit": {}})
        wait_key = f"{chat_id}:{from_user_id}"
        gstore.setdefault("awaiting_edit", {})[wait_key] = gd_id
        gstore["awaiting_edit"][str(chat_id)] = gd_id
        _save_json_store(PENDING_GROUP_DRAFTS_PATH, gstore)
        api.answer_callback(cq_id, "اكتب أو سجّل تعديلك الآن")
        g_lbl = _GROUP_TARGET_LABELS.get(gd.get("group_target", ""), "الجروب")
        api.send_message(
            chat_id,
            f"✏️ {actor_label} — اكتب صياغتك اللي تفضّلها لـ **{g_lbl}** الآن (كتابة أو فويس):\n"
            "هحفظها في ذاكرة البوت 🧠 عشان يتعلم أسلوبك ويطبقه المرة الجاية، وهبعث لك الرسالة الجديدة صافية للنسخ.\n"
            "(أرسل `إلغاء` لو تراجعت).",
        )
        return

    if data.startswith("ai_wa_"):
        draft_id = data.split("_", 2)[-1].strip()
        store = _load_json_store(PENDING_WA_DRAFTS_PATH, {"drafts": {}, "active_by_chat": {}, "awaiting_custom_wa": {}, "awaiting_ai_wa": {}})
        draft = store.get("drafts", {}).get(draft_id)
        if not draft or draft.get("status") != "pending":
            api.answer_callback(cq_id, "المسودة دي منتهية أو اتبعتت قبل كده.")
            return
        _clear_awaiting_modes(chat_id, from_user_id)
        store = _load_json_store(PENDING_WA_DRAFTS_PATH, {"drafts": {}, "active_by_chat": {}, "awaiting_custom_wa": {}, "awaiting_ai_wa": {}})
        wait_key = f"{chat_id}:{from_user_id}"
        store.setdefault("awaiting_ai_wa", {})[wait_key] = draft_id
        store["awaiting_ai_wa"][str(chat_id)] = draft_id
        _save_json_store(PENDING_WA_DRAFTS_PATH, store)
        api.answer_callback(cq_id, "وجّه الـ AI الآن")
        api.send_message(
            chat_id,
            f"🤖 {actor_label} — وضع الـ AI مفتوح الآن لمحادثة **{draft['customer_name']}** ({draft['phone']}):\n"
            "اكتب أو سجّل فويس بأي أمر تحتاجه في الشات ده، مثل:\n"
            "• `ابعت لي الرصيد / الفاتورة`\n"
            "• `ابعت لي العنوان واللوكيشن`\n"
            "• `ترجم كلامي للإنجليزي ورد عليه بكذا`\n"
            "• `شوف لي السواق وحالة الطلب` أو `جهز رسالة للفرع`\n"
            "ولو في حاجة ما أقدرش أعملها هقولك بصراحة (أرسل `إلغاء` للخروج).",
        )
        return

    if data.startswith("custom_wa_"):
        draft_id = data.split("_", 2)[-1].strip()
        store = _load_json_store(PENDING_WA_DRAFTS_PATH, {"drafts": {}, "active_by_chat": {}, "awaiting_custom_wa": {}})
        draft = store.get("drafts", {}).get(draft_id)
        if not draft or draft.get("status") != "pending":
            api.answer_callback(cq_id, "المسودة دي منتهية أو اتبعتت قبل كده.")
            return
        _clear_awaiting_modes(chat_id, from_user_id)
        store = _load_json_store(PENDING_WA_DRAFTS_PATH, {"drafts": {}, "active_by_chat": {}, "awaiting_custom_wa": {}, "awaiting_ai_wa": {}})
        wait_key = f"{chat_id}:{from_user_id}"
        store.setdefault("awaiting_custom_wa", {})[wait_key] = draft_id
        store["awaiting_custom_wa"][str(chat_id)] = draft_id
        _save_json_store(PENDING_WA_DRAFTS_PATH, store)
        api.answer_callback(cq_id, "اكتب ردك المخصص الآن")
        api.send_message(
            chat_id,
            f"✍️ {actor_label} — اكتب الرد المخصص للعميل **{draft['customer_name']}** ({draft['phone']}) الآن (أو ابعته فويس):\n"
            "بمجرد ما توافق وتبعته، هيتحفظ تلقائياً في ذاكرة البوت ليطبقه مع الحالات المشابهة مستقبلاً 🧠\n"
            "(أرسل `إلغاء` لو تراجعت).",
        )
        return

    if data.startswith("send_wa_") or data.startswith("cancel_wa_"):
        draft_id = data.split("_", 2)[-1].strip()
        store = _load_json_store(PENDING_WA_DRAFTS_PATH, {"drafts": {}, "active_by_chat": {}, "awaiting_custom_wa": {}, "awaiting_ai_wa": {}})
        draft = store.get("drafts", {}).get(draft_id)
        if not draft or draft.get("status") != "pending":
            api.answer_callback(cq_id, "المسودة دي منتهية أو اتبعتت قبل كده.")
            return
        # Clean any awaiting_custom_wa / awaiting_ai_wa pointer for this draft_id
        for map_name in ("awaiting_custom_wa", "awaiting_ai_wa"):
            await_map = store.get(map_name) or {}
            for k_rm in [k for k, v in list(await_map.items()) if v == draft_id]:
                await_map.pop(k_rm, None)
        if data.startswith("cancel_wa_"):
            draft["status"] = "cancelled"
            if store.get("active_by_chat", {}).get(str(chat_id)) == draft_id:
                store["active_by_chat"].pop(str(chat_id), None)
            _save_json_store(PENDING_WA_DRAFTS_PATH, store)
            done_txt = f"❌ تم إلغاء مسودة الرد للعميل {draft['customer_name']} ({draft['phone']})."
            api.answer_callback(cq_id, "تم إلغاء المسودة")
            if chat_id and msg_id:
                api.edit_message(chat_id, msg_id, done_txt)
            mirror_to_team(api, cfg, chat_id, actor_label, done_txt)
            return
        api.answer_callback(cq_id, "جاري الإرسال للعميل على الواتساب...")
        msg_list = [str(m).strip() for m in (draft.get("messages") or []) if str(m).strip()]
        if not msg_list and str(draft.get("message") or "").strip():
            msg_list = [str(draft["message"]).strip()]
        if not msg_list:
            api.send_message(chat_id, "⚠️ المسودة فاضية — اضغط (✍️ رد مخصص) واكتب النص الأول.")
            return
        sent_ok_parts: list[str] = []
        last_err = ""
        for idx, part_txt in enumerate(msg_list):
            if idx > 0:
                time.sleep(1.0)
            r_send = send_whatsapp_inbox_reply(
                conv_id=draft.get("conv_id"),
                phone=draft.get("phone", ""),
                message_text=part_txt,
                headless=True,
            )
            if r_send.get("ok"):
                sent_ok_parts.append(part_txt)
            else:
                last_err = str(r_send.get("error") or "خطأ غير معروف")
                break
        if sent_ok_parts and len(sent_ok_parts) == len(msg_list):
            draft["status"] = "sent"
            draft["sent_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if store.get("active_by_chat", {}).get(str(chat_id)) == draft_id:
                store["active_by_chat"].pop(str(chat_id), None)
            _save_json_store(PENDING_WA_DRAFTS_PATH, store)
            joined_sent = "\n\n---\n\n".join(sent_ok_parts)
            _record_auto_action(
                "approved_reply",
                str(draft.get("phone") or ""),
                str(draft.get("customer_name") or "عميل"),
                str(draft.get("context_summary") or ""),
                joined_sent,
                actor_label,
            )
            learned_note = ""
            if draft.get("is_custom_taught"):
                ctx_text = str(draft.get("context_summary") or draft.get("customer_name") or "").strip()
                record_learned_reply(
                    customer_context=ctx_text,
                    reply_text=joined_sent,
                    summary=ctx_text,
                    phone=str(draft.get("phone") or ""),
                    author=str(draft.get("taught_by") or actor_label),
                )
                learned_note = "\n🧠 تم حفظه في ذاكرة البوت."
            done_txt = (
                f"✅ تم الإرسال ({actor_label}) ← {draft['customer_name']} ({draft['phone']})\n"
                f"💬 {joined_sent}{learned_note}"
            )
            if chat_id and msg_id:
                api.edit_message(chat_id, msg_id, done_txt)
            mirror_to_team(api, cfg, chat_id, actor_label, done_txt)
        else:
            api.send_message(
                chat_id,
                f"⚠️ اتبعت {len(sent_ok_parts)}/{len(msg_list)} رسالة للعميل ({draft['customer_name']}):\n{last_err}",
            )
        return

    if data.startswith("do_tag_") or data.startswith("cancel_tag_"):
        tid = data.split("_", 2)[-1].strip()
        store = _load_json_store(PENDING_TAGS_PATH, {"batches": {}})
        item = store.get("batches", {}).get(tid)
        if not item or item.get("status") != "pending":
            api.answer_callback(cq_id, "طلب التاج ده منتهي أو اتنفذ قبل كده.")
            return
        if data.startswith("cancel_tag_"):
            item["status"] = "cancelled"
            _save_json_store(PENDING_TAGS_PATH, store)
            done_txt = f"❌ تم إلغاء إنشاء Tag {item['tag_name']}."
            api.answer_callback(cq_id, "تم الإلغاء")
            if chat_id and msg_id:
                api.edit_message(chat_id, msg_id, done_txt)
            mirror_to_team(api, cfg, chat_id, actor_label, done_txt)
            return
        api.answer_callback(cq_id, f"جاري إنشاء Tag {item['tag_name']}...")
        res = assign_tag_to_untagged_batch(
            tag_name=item["tag_name"],
            batch_size=int(item.get("batch_count") or 300),
        )
        if res.get("ok"):
            item["status"] = "done"
            item["done_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _save_json_store(PENDING_TAGS_PATH, store)
            done_txt = (
                f"✅ {actor_label} وافق وتم إنشاء Tag **{res['tag_name']}** بنجاح!\n"
                f"• عدد العملاء المضافين: {res['tagged_count']}\n"
                f"• المتبقي بدون تاج (Untagged): {res['remaining_untagged']:,}\n\n"
                f"تحب أجهّز لك حملة بكرة (8:00 ص) على Tag {res['tag_name']}؟ قولّي بس!"
            )
            if chat_id and msg_id:
                api.edit_message(chat_id, msg_id, done_txt)
            mirror_to_team(api, cfg, chat_id, actor_label, done_txt)
        else:
            api.send_message(
                chat_id,
                f"⚠️ ما قدرتش أضيف Tag {item['tag_name']}:\n{res.get('error', 'خطأ غير معروف')}",
            )
        return

    if data.startswith("launch_camp_") or data.startswith("cancel_camp_"):
        cid = data.split("_", 2)[-1].strip()
        store = _load_json_store(PENDING_CAMPAIGNS_PATH, {"campaigns": {}})
        item = store.get("campaigns", {}).get(cid)
        if not item or item.get("status") != "pending":
            api.answer_callback(cq_id, "مسودة الحملة دي منتهية أو اتنفذت قبل كده.")
            return
        if data.startswith("cancel_camp_"):
            item["status"] = "cancelled"
            _save_json_store(PENDING_CAMPAIGNS_PATH, store)
            done_txt = f"❌ تم إلغاء إنشاء الحملة #{item['campaign_name']}."
            api.answer_callback(cq_id, "تم إلغاء الحملة")
            if chat_id and msg_id:
                api.edit_message(chat_id, msg_id, done_txt)
            mirror_to_team(api, cfg, chat_id, actor_label, done_txt)
            return
        api.answer_callback(cq_id, "جاري إنشاء وجدولة الحملة على الموقع...")
        res = create_scheduled_campaign(
            campaign_name=item["campaign_name"],
            tag_name=item["tag_name"],
            schedule_date=item["schedule_date"],
            schedule_time=item["schedule_time"],
            sender=item["sender"],
            template_name=item["template_name"],
            headless=True,
        )
        if res.get("ok"):
            item["status"] = "scheduled"
            item["scheduled_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _save_json_store(PENDING_CAMPAIGNS_PATH, store)
            done_txt = (
                f"✅ {actor_label} وافق وتم إنشاء وجدولة الحملة #{item['campaign_name']} بنجاح!\n"
                f"• Tag: {item['tag_name']} ({res.get('matched_recipients', item['matched_recipients'])} عميل)\n"
                f"• Sender: {item['sender']}\n"
                f"• Template: {item['template_name']}\n"
                f"• Schedule: {item['schedule_date']} {item['schedule_time']}"
            )
            if chat_id and msg_id:
                api.edit_message(chat_id, msg_id, done_txt)
            mirror_to_team(api, cfg, chat_id, actor_label, done_txt)
        else:
            api.send_message(
                chat_id,
                f"⚠️ ما قدرتش أجدول الحملة #{item['campaign_name']}:\n{res.get('error', 'خطأ غير معروف')}",
            )
        return

    if data.startswith("sync_dmg_") or data.startswith("cancel_dmg_"):
        sid = data.split("_", 2)[-1].strip()
        store = _load_json_store(PENDING_DAMAGE_SYNC_PATH, {"syncs": {}})
        item = store.get("syncs", {}).get(sid)
        if not item or item.get("status") != "pending":
            api.answer_callback(cq_id, "المعاينة دي منتهية أو اتنفذت قبل كده.")
            return
        if data.startswith("cancel_dmg_"):
            item["status"] = "cancelled"
            _save_json_store(PENDING_DAMAGE_SYNC_PATH, store)
            done_txt = "❌ تم إلغاء مزامنة حالات جروب damaged_and_lost."
            api.answer_callback(cq_id, "تم الإلغاء")
            if chat_id and msg_id:
                api.edit_message(chat_id, msg_id, done_txt)
            mirror_to_team(api, cfg, chat_id, actor_label, done_txt)
            return
        api.answer_callback(cq_id, "جاري إضافة الحالات للداشبورد ومودا مول...")
        res = apply_wa_damage_sync(
            item.get("new_candidates") or [],
            moda_candidates=item.get("moda_candidates") or [],
        )
        item["status"] = "synced"
        item["synced_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _save_json_store(PENDING_DAMAGE_SYNC_PATH, store)
        created = res.get("created_cases") or []
        created_moda = res.get("created_moda_items") or []
        for c in created:
            _sync_phone_damaged_label_bg(c.get("customer_phone", ""))
        codes = ", ".join(c.get("case_number", "?") for c in created[:15]) or "—"
        mm_codes = ", ".join(m.get("repair_code", "?") for m in created_moda[:15]) or "—"
        done_txt = (
            f"✅ {actor_label} وافق وتمت المزامنة بنجاح!\n"
            f"• **Damage & Loss**: تمت إضافة **{res.get('created_count', 0)}** حالة ({codes})\n"
            f"• **Moda Mall**: تمت إضافة **{res.get('created_moda_count', 0)}** حالة ({mm_codes})\n"
            "• جاري إضافة ليبل `damaged` تلقائياً لأرقام الحالات الجديدة على الواتساب."
        )
        if chat_id and msg_id:
            api.edit_message(chat_id, msg_id, done_txt)
        mirror_to_team(api, cfg, chat_id, actor_label, done_txt)
        return

    if data == "skip_task":
        api.answer_callback(cq_id, "Skipped")
        if chat_id and msg_id:
            api.edit_message(chat_id, msg_id, "⏭️ Skipped — no changes made.")
        return

    if data.startswith("allow_user_") or data.startswith("deny_user_"):
        owner_id = str(cfg.get("chat_id") or "").strip()
        if str(chat_id) != owner_id:
            api.answer_callback(cq_id, "Owner only")
            return
        if data.startswith("allow_user_"):
            target_id = data.replace("allow_user_", "").strip()
            allowed = [str(x) for x in (cfg.get("allowed_chat_ids") or [])]
            if target_id and target_id not in allowed and target_id != owner_id:
                allowed.append(target_id)
                cfg["allowed_chat_ids"] = allowed
                save_config(cfg)
            api.answer_callback(cq_id, "تمت إضافة المستخدم ✓")
            if chat_id and msg_id:
                api.edit_message(chat_id, msg_id, f"✅ تمت إضافة المستخدم ({target_id}) بنجاح!")
            if target_id:
                api.send_message(
                    target_id,
                    "✅ تمت الموافقة على دخولك! أهلاً بيك في بوت 1991 Laundry.\n"
                    "ابعت /start عشان تشوف الأوامر المتاحة.",
                )
        else:
            target_id = data.replace("deny_user_", "").strip()
            api.answer_callback(cq_id, "تم الرفض")
            if chat_id and msg_id:
                api.edit_message(chat_id, msg_id, f"❌ تم رفض طلب المستخدم ({target_id}).")
            if target_id:
                api.send_message(target_id, "❌ عذراً، لم تتم الموافقة على طلبك.")
        return

    api.answer_callback(cq_id)


def get_allowed_chat_ids(cfg: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    owner = str(cfg.get("chat_id") or "").strip()
    if owner:
        ids.add(owner)
    for x in cfg.get("allowed_chat_ids") or []:
        sx = str(x).strip()
        if sx:
            ids.add(sx)
    return ids


def run_bot_loop() -> None:
    init_db()
    cfg = load_config()
    token = (cfg.get("bot_token") or "").strip()
    if not token:
        print("Telegram bot not configured yet. Run: python telegram_bot.py --setup")
        sys.exit(1)

    api = TelegramAPI(token)
    try:
        api.call(
            "setMyCommands",
            {
                "commands": [
                    {"command": "work", "description": "فحص كل الشاتات الـ Unread (Read + رد تلقائي + اللي يحتاج تدخلك)"},
                    {"command": "run", "description": "نفس /work — فحص وتنفيذ الشاتات فوراً"},
                    {"command": "ai", "description": "توجيه الـ AI لصياغة أو ترجمة رد وعرضه للموافقة"},
                    {"command": "autoreplies", "description": "سجل الرسائل اللي اترد عليها تلقائياً اليوم"},
                    {"command": "daily", "description": "التقرير اليومي (نسخة المدير + التفصيلية)"},
                    {"command": "eod", "description": "روتين نهاية اليوم (تقرير + تاج 300 + حملة 8:30 ص)"},
                    {"command": "status", "description": "ملخص الداشبورد والحالات المفتوحة"},
                    {"command": "learned", "description": "الردود المخصصة اللي تعلّمها البوت"},
                ]
            },
        )
    except Exception:
        pass
    owner_chat_id = str(cfg.get("chat_id") or "").strip()
    interval_sec = max(300, int(cfg.get("check_interval_minutes") or 30) * 60)
    inbox_interval_sec = max(180, int(cfg.get("inbox_check_minutes") or 7) * 60)
    last_check = 0.0
    last_inbox_check = 0.0
    inbox_seeded = False
    offset = 0
    pending_requests: set[str] = set()

    print(
        f"1991 Laundry Telegram Bot running (tasks: {interval_sec // 60} min, inbox watch: {inbox_interval_sec // 60} min, team_group={cfg.get('team_group_chat_id')})...",
        flush=True,
    )
    while True:
        try:
            now = time.time()
            # Responsive Inbox new-message watcher (seeds silently on startup so old chats never spam)
            if owner_chat_id and (now - last_inbox_check >= inbox_interval_sec):
                last_inbox_check = now
                is_first_seed = not inbox_seeded
                try:
                    check_and_notify_new_inbox_messages(api, cfg, seed_only=is_first_seed)
                    inbox_seeded = True
                except Exception as exc:
                    print(f"[Warn] Inbox watch error: {exc}", flush=True)
                if not is_first_seed:
                    try:
                        check_and_followup_order_links(api, cfg)
                    except Exception as exc:
                        print(f"[Warn] Order link follow-up error: {exc}", flush=True)

            # Single End-of-Day routine at 22:00 (10:00 PM) Bahrain time (NO 30-min spam!)
            if owner_chat_id and (now - last_check >= 60):
                last_check = now
                now_bh = datetime.now(BH_TZ)
                today_bh = now_bh.date().isoformat()
                if now_bh.hour >= 22:
                    st_eod = _load_json_store(INBOX_STATE_PATH, {"seen_inbound_ids": []})
                    if st_eod.get("last_eod_date") != today_bh:
                        st_eod["last_eod_date"] = today_bh
                        _save_json_store(INBOX_STATE_PATH, st_eod)
                        try:
                            run_end_of_day_routine(api, cfg)
                        except Exception as exc:
                            print(f"[Warn] EOD routine error: {exc}")

            # Long-poll Telegram updates
            updates_resp = api.call("getUpdates", {"offset": offset, "timeout": 20}, timeout=30)
            if not updates_resp.get("ok"):
                print(f"[TG-ERR] getUpdates failed: {updates_resp}", flush=True)
                time.sleep(3)
                continue
            for upd in updates_resp.get("result") or []:
                offset = upd["update_id"] + 1
                if "callback_query" in upd:
                    cq = upd["callback_query"]
                    from_chat = str(cq.get("message", {}).get("chat", {}).get("id") or "")
                    from_user = str((cq.get("from") or {}).get("id") or "")
                    team_grp = str(cfg.get("team_group_chat_id") or "").strip()
                    allowed_ids = get_allowed_chat_ids(cfg)
                    if from_chat in allowed_ids or (
                        (from_user in allowed_ids or from_user == "1087968824")
                        and ((team_grp and from_chat == team_grp) or from_chat in allowed_ids)
                    ):
                        handle_callback(api, cfg, cq)
                        if cq.get("data", "").startswith(("allow_user_", "deny_user_")):
                            pending_requests.discard(cq["data"].split("_", 2)[-1])
                    continue

                message = upd.get("message") or upd.get("edited_message")
                if not message:
                    continue
                chat_obj = message.get("chat") or {}
                chat_id = str(chat_obj.get("id") or "")
                chat_type = str(chat_obj.get("type") or "private")
                from_obj = message.get("from") or {}
                from_user_id = str(from_obj.get("id") or chat_id)
                sender_chat_id = str((message.get("sender_chat") or {}).get("id") or "")
                text = message.get("text") or message.get("caption") or ""
                team_grp = str(cfg.get("team_group_chat_id") or "").strip()

                # Allow owner to bind/unbind a shared Telegram Group as the team workspace
                if chat_type in ("group", "supergroup"):
                    tlow = text.strip().lower().split("@")[0]
                    if tlow == "/setgroup" and (from_user_id == owner_chat_id or from_user_id == "1087968824"):
                        cfg["team_group_chat_id"] = chat_id
                        save_config(cfg)
                        api.send_message(
                            chat_id,
                            "✅ تم ربط الجروب ده كجروب الفريق الرسمي لـ 1991 Laundry.",
                        )
                        continue
                    if tlow == "/unsetgroup" and (from_user_id == owner_chat_id or from_user_id == "1087968824"):
                        cfg.pop("team_group_chat_id", None)
                        save_config(cfg)
                        api.send_message(chat_id, "✅ تم فك ربط الجروب.")
                        continue
                    allowed_ids = get_allowed_chat_ids(cfg)
                    is_allowed_group = (team_grp and chat_id == team_grp) or (chat_id in allowed_ids)
                    is_allowed_sender = (
                        (from_user_id in allowed_ids)
                        or (from_user_id == "1087968824" and is_allowed_group)
                        or (sender_chat_id and sender_chat_id in allowed_ids)
                    )
                    if not is_allowed_sender:
                        continue
                    # Auto-bind team group if an authorized owner speaks in a group and team_grp wasn't set
                    if not team_grp and from_user_id == owner_chat_id:
                        cfg["team_group_chat_id"] = chat_id
                        save_config(cfg)
                        team_grp = chat_id
                    print(
                        f"[TG-GRP] chat={chat_id} from={from_user_id} voice={bool(message.get('voice') or message.get('audio') or message.get('video_note'))} text={text[:40]!r}",
                        flush=True,
                    )

                # Lock to the very first user who sends /start (private chat only)
                if not owner_chat_id:
                    owner_chat_id = chat_id
                    cfg["chat_id"] = owner_chat_id
                    save_config(cfg)
                    print(f"[OK] Locked bot to owner chat_id={owner_chat_id}")
                    api.send_message(
                        chat_id,
                        "✅ تم ربط البوت بحسابك بنجاح! أي إشعارات أو طلبات موافقة هتوصل هنا.",
                    )
                elif chat_type == "private" and chat_id not in get_allowed_chat_ids(cfg):
                    # Forward access request to the owner once with Approve / Deny buttons
                    if chat_id not in pending_requests:
                        pending_requests.add(chat_id)
                        sender = message.get("from") or {}
                        full_name = " ".join(
                            p for p in (sender.get("first_name", ""), sender.get("last_name", "")) if p
                        ).strip() or "Unknown"
                        uname = f"@{sender['username']}" if sender.get("username") else "بدون username"
                        api.send_message(
                            chat_id,
                            "تم إرسال طلبك لصاحب البوت، استنى موافقته.",
                        )
                        api.send_message(
                            owner_chat_id,
                            f"طلب دخول جديد للبوت:\n"
                            f"الاسم: {full_name}\n"
                            f"اليوزر: {uname}\n"
                            f"ID: {chat_id}\n\n"
                            "توافق تضيفه؟",
                            reply_markup={
                                "inline_keyboard": [
                                    [
                                        {"text": "✅ قبول وإضافة", "callback_data": f"allow_user_{chat_id}"},
                                        {"text": "❌ رفض", "callback_data": f"deny_user_{chat_id}"},
                                    ]
                                ]
                            },
                        )
                    continue

                # Owner-only team management commands
                if chat_id == owner_chat_id and text.strip().lower() == "/users":
                    extra = [str(x) for x in (cfg.get("allowed_chat_ids") or [])]
                    lines = [f"👑 Owner: {owner_chat_id}"]
                    if extra:
                        lines.extend(f"• User: {uid}  (/remove {uid})" for uid in extra)
                    else:
                        lines.append("• مفيش مستخدمين إضافيين لسه.")
                    api.send_message(chat_id, "\n".join(lines))
                    continue

                if chat_id == owner_chat_id and text.strip().lower().startswith("/remove "):
                    rem_id = text.strip().split(None, 1)[1].strip()
                    allowed = [str(x) for x in (cfg.get("allowed_chat_ids") or [])]
                    if rem_id in allowed:
                        allowed.remove(rem_id)
                        cfg["allowed_chat_ids"] = allowed
                        save_config(cfg)
                        pending_requests.discard(rem_id)
                        api.send_message(chat_id, f"✅ تم حذف المستخدم ({rem_id}) من البوت.")
                    else:
                        api.send_message(chat_id, f"الرقم ({rem_id}) مش موجود في القائمة.")
                    continue

                # Owner-only remote ERP session import (auto-deletes file from Telegram chat immediately!)
                doc = message.get("document")
                if (
                    chat_id == owner_chat_id
                    and isinstance(doc, dict)
                    and str(doc.get("file_name") or "").strip().lower() == "erp_storage_state.json"
                ):
                    try:
                        raw_bytes, _ = api.download_file_bytes(doc["file_id"])
                        parsed_state = json.loads(raw_bytes.decode("utf-8"))
                        if not isinstance(parsed_state, dict) or "cookies" not in parsed_state:
                            raise ValueError("Invalid storage_state format.")
                        DEFAULT_STORAGE_STATE.parent.mkdir(parents=True, exist_ok=True)
                        DEFAULT_STORAGE_STATE.write_bytes(raw_bytes)
                        try:
                            api.delete_message(chat_id, message["message_id"])
                        except Exception:
                            pass
                        api.send_message(chat_id, "🔐 استلمت ملف الجلسة ومسحته من الشات للأمان، جاري استيراد الدخول على المتصفح...")
                        imp = import_storage_state(DEFAULT_STORAGE_STATE, headless=True)
                        if imp.get("ok"):
                            api.send_message(
                                chat_id,
                                f"✅ تم تحديث جلسة الدخول بنجاح!\n"
                                f"• WhatsApp Connected: {'Yes ✅' if imp.get('whatsapp_connected') else 'No ⚠️'}\n"
                                f"• DMS Connected: {'Yes ✅' if imp.get('dms_connected') else 'No ⚠️'}\n"
                                f"• Cookies Imported: {imp.get('cookies_imported', 0)}",
                            )
                        else:
                            api.send_message(chat_id, f"⚠️ فشل استيراد الجلسة: {imp.get('error')}")
                    except Exception as exc:
                        api.send_message(chat_id, f"⚠️ مشكلة في استيراد ملف الجلسة: {exc}")
                    continue

                photo_rel = ""
                photos = message.get("photo")
                if photos:
                    best = photos[-1]
                    try:
                        photo_rel = api.download_photo(best["file_id"], UPLOADS_DIR)
                    except Exception:
                        photo_rel = ""

                # Voice note / Audio / Video-note support (Arabic + English via Gemini)
                voice_obj = message.get("voice") or message.get("audio") or message.get("video_note")
                if voice_obj:
                    gemini_key = get_gemini_api_key(load_config())
                    if not gemini_key:
                        api.send_message(
                            chat_id,
                            "عشان أسمع الفويس محتاج Gemini API Key في الإعدادات.",
                        )
                        continue
                    try:
                        api.send_message(chat_id, "🎤 جاري سماع الفويس...")
                        audio_bytes, tg_path = api.download_file_bytes(voice_obj["file_id"])
                        mime = voice_obj.get("mime_type") or (
                            "audio/ogg"
                            if tg_path.lower().endswith((".oga", ".ogg"))
                            else ("video/mp4" if tg_path.lower().endswith(".mp4") else "audio/mp3")
                        )
                        print(f"[TG-VOICE] chat={chat_id} bytes={len(audio_bytes)} mime={mime} path={tg_path}", flush=True)
                        transcript = transcribe_audio_with_gemini(audio_bytes, mime, gemini_key)
                        if not transcript:
                            api.send_message(chat_id, "ما قدرت أسمع الكلام بوضوح، ممكن تعيده أو تكتبه؟")
                            continue
                        text = f"{text}\n{transcript}".strip() if text else transcript
                        api.send_message(chat_id, f"🎤 {transcript}")
                    except Exception as exc:
                        print(f"[TG-VOICE-ERR] {exc}", flush=True)
                        api.send_message(chat_id, f"⚠️ مشكلة في تفريغ الفويس: {exc}")
                        continue

                # Pass natural text and voice transcripts directly to the AI Agent
                sender_label = _resolve_sender_label(cfg, from_user_id, from_obj)
                if (
                    chat_type == "private"
                    and text.strip()
                    and not text.strip().lower().startswith(("/start", "/help", "/users", "/remove", "/setgroup", "/unsetgroup", "/work", "/run", "/check", "/inbox", "/autoreplies", "/eod", "/ai"))
                ):
                    for uid in sorted(get_allowed_chat_ids(cfg)):
                        if uid != chat_id:
                            try:
                                api.send_message(uid, f"💬 [{sender_label} للبوت]: {text.strip()}")
                            except Exception:
                                pass
                # If user sent a slash command (e.g. /work, /status, /ai), auto-exit any awaiting edit/custom/AI prompt
                if text.strip().startswith("/"):
                    _clear_awaiting_modes(chat_id, from_user_id)

                # Intercept edited group message when user clicked "✏️ تعديل الاقتراح (وتعليم البوت)"
                if text.strip() and not text.strip().startswith("/"):
                    gstore = _load_json_store(PENDING_GROUP_DRAFTS_PATH, {"drafts": {}, "awaiting_edit": {}})
                    g_await = gstore.get("awaiting_edit") or {}
                    g_wait_key = f"{chat_id}:{from_user_id}"
                    g_pending_id = g_await.get(g_wait_key) or g_await.get(str(chat_id))
                    if g_pending_id:
                        new_grp_txt = text.strip()
                        _clear_awaiting_modes(chat_id, from_user_id)
                        gstore = _load_json_store(PENDING_GROUP_DRAFTS_PATH, {"drafts": {}, "awaiting_edit": {}})
                        if new_grp_txt.lower() in ("إلغاء", "الغاء", "cancel"):
                            api.send_message(chat_id, "↩️ تم إلغاء تعديل رسالة الجروب.")
                            continue
                        gd = gstore.get("drafts", {}).get(g_pending_id)
                        if gd:
                            gd["message"] = new_grp_txt
                            _save_json_store(PENDING_GROUP_DRAFTS_PATH, gstore)
                            record_learned_group_message(
                                gd.get("group_target", "customer_service"),
                                gd.get("context_summary", ""),
                                new_grp_txt,
                                author=sender_label,
                            )
                            g_lbl = _GROUP_TARGET_LABELS.get(gd.get("group_target", ""), "الجروب")
                            api.send_message(chat_id, f"🧠 تم الحفظ! البوت تعلّم أسلوبك لـ **{g_lbl}**:")
                            api.send_message(chat_id, new_grp_txt, reply_markup=_group_edit_markup(gd["draft_id"]), disable_web_page_preview=True)
                            continue

                # Intercept AI-guided reply instruction when user clicked "🤖 وجّه الـ AI (أوامر الشات)"
                if text.strip() and not text.strip().startswith("/"):
                    wa_store = _load_json_store(PENDING_WA_DRAFTS_PATH, {"drafts": {}, "active_by_chat": {}, "awaiting_custom_wa": {}, "awaiting_ai_wa": {}})
                    ai_await_map = wa_store.get("awaiting_ai_wa") or {}
                    wait_key = f"{chat_id}:{from_user_id}"
                    pending_ai_id = ai_await_map.get(wait_key) or ai_await_map.get(str(chat_id))
                    if pending_ai_id:
                        instr_txt = text.strip()
                        _clear_awaiting_modes(chat_id, from_user_id)
                        if instr_txt.lower() in ("إلغاء", "الغاء", "cancel"):
                            api.send_message(chat_id, "↩️ تم إلغاء وضع توجيه الـ AI.")
                            continue
                        wa_store = _load_json_store(PENDING_WA_DRAFTS_PATH, {"drafts": {}, "active_by_chat": {}, "awaiting_custom_wa": {}, "awaiting_ai_wa": {}})
                        cdraft = wa_store.get("drafts", {}).get(pending_ai_id)
                        if cdraft:
                            gkey = get_gemini_api_key(cfg)
                            if not gkey:
                                api.send_message(chat_id, "⚠️ محتاج Gemini API Key لتشغيل وضع الـ AI.")
                                continue
                            scoped_prompt = (
                                f"[توجيه مباشر من {sender_label} بخصوص محادثة عميل محددة]\n"
                                f"• conv_id: {cdraft.get('conv_id')} | العميل: {cdraft.get('customer_name')} | الهاتف: {cdraft.get('phone')}\n"
                                f"• ملخص السياق: {cdraft.get('context_summary', '')}\n"
                                f"• المسودة الحالية: {cdraft.get('message', '')}\n"
                                f"• أمر {sender_label}: {instr_txt}\n\n"
                                "نفّذ المطلوب باستخدام أدواتك مباشرة:\n"
                                "- لو طلب الرصيد/الفاتورة/العنوان/اللوكيشن/تفاصيل من الشات: استدعِ `get_inbox_messages` بـ search=conv_id أو رقم الهاتف واستخرج المطلوب وأرسله له بوضوح.\n"
                                "- لو طلب صياغة أو ترجمة رد للعميل: استدعِ `draft_whatsapp_reply` ليظهر له الرد بأزرار الموافقة قبل الإرسال.\n"
                                "- لو طلب متابعة سواق/توصيل: استدعِ `lookup_delivery_driver`.\n"
                                "- لو طلب شيء خارج صلاحياتك أو غير ممكن بأدواتك: أخبره بوضوح وصراحة أنك لا تستطيع تنفيذه والسبب."
                            )
                            try:
                                reply_txt, reply_markup = run_ai_agent(api, chat_id, scoped_prompt, gkey, photo_rel=photo_rel)
                                api.send_message(chat_id, reply_txt, reply_markup=reply_markup, disable_web_page_preview=True)
                                mirror_to_team(api, cfg, chat_id, sender_label, reply_txt, reply_markup=reply_markup, disable_web_page_preview=True)
                            except Exception as exc:
                                api.send_message(chat_id, f"⚠️ تعذّر تنفيذ أمر الـ AI: {exc}")
                            continue

                # Intercept custom reply when THIS user clicked "✍️ رد مخصص (وتعليم البوت)"
                if text.strip() and not text.strip().startswith("/"):
                    wa_store = _load_json_store(PENDING_WA_DRAFTS_PATH, {"drafts": {}, "active_by_chat": {}, "awaiting_custom_wa": {}})
                    await_map = wa_store.get("awaiting_custom_wa") or {}
                    wait_key = f"{chat_id}:{from_user_id}"
                    pending_custom_id = await_map.get(wait_key) or await_map.get(str(chat_id))
                    if pending_custom_id:
                        custom_txt = text.strip()
                        _clear_awaiting_modes(chat_id, from_user_id)
                        if custom_txt.lower() in ("إلغاء", "الغاء", "cancel"):
                            api.send_message(chat_id, "↩️ تم إلغاء وضع الرد المخصص.")
                            continue
                        wa_store = _load_json_store(PENDING_WA_DRAFTS_PATH, {"drafts": {}, "active_by_chat": {}, "awaiting_custom_wa": {}})
                        cdraft = wa_store.get("drafts", {}).get(pending_custom_id)
                        if cdraft and cdraft.get("status") == "pending":
                            cdraft["messages"] = [custom_txt]
                            cdraft["message"] = custom_txt
                            cdraft["is_custom_taught"] = True
                            cdraft["taught_by"] = sender_label
                            _save_json_store(PENDING_WA_DRAFTS_PATH, wa_store)
                            api.send_message(
                                chat_id,
                                f"✍️ **معاينة ردك المخصص قبل الإرسال:**\n"
                                f"• العميل: {cdraft['customer_name']} ({cdraft['phone']})\n"
                                f"• النص:\n{custom_txt}\n\n"
                                "*(عند الضغط على موافق، سيُرسل للعميل ويُحفظ تلقائياً في ذاكرة البوت 🧠 للحالات المشابهة)*",
                                reply_markup=_wa_draft_keyboard(cdraft["draft_id"], has_msg=True, msg_count=1),
                            )
                            continue

                _append_history("team_shared", "user", f"[{sender_label}]: {text.strip()}")
                handle_text_message(api, chat_id, text, photo_rel=photo_rel, sender_label=sender_label, cfg=cfg)
        except KeyboardInterrupt:
            print("\nStopping Telegram bot...")
            break
        except Exception as exc:
            print(f"[Warn] Loop error: {exc}")
            time.sleep(5)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="1991 Laundry Telegram Approval Bot")
    parser.add_argument("--setup", action="store_true", help="Run interactive token setup")
    parser.add_argument("--setup-voice", action="store_true", help="Add Gemini API key for voice notes")
    args = parser.parse_args()

    if args.setup:
        interactive_setup()
    elif args.setup_voice:
        interactive_voice_setup()
    else:
        run_bot_loop()
