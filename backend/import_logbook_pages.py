"""Import the 63 handwritten Moda Mall logbook records (#83-#145, 2026-09-30 to 2026-12-05).

- Inserts all 63 entries into `workshop_repairs` (Moda Mall tab), deduplicated by `LOG-XX` or phone+date.
- Auto-closes matching open `Damage & Loss` cases that have a confirmed `DONE` date in the logbook.
"""
from __future__ import annotations

import json
from typing import Any

from backend.attribution import normalize_bh_phone
from backend.db import (
    DEFAULT_DB_PATH,
    create_workshop_repair,
    init_db,
    list_cases,
    list_workshop_repairs,
    update_case,
)

# (log_no, phone, name, arrived_date, done_date, item_desc, notes, is_done)
LOGBOOK_ROWS: list[tuple[int, str, str, str, str, str, str, bool]] = [
    # Page 1: Cases #83 - #103
    (83, "35610378", "Fatima", "2026-09-30", "2026-10-21", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    (84, "39799377", "Mohamed", "2026-09-30", "2026-10-21", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    (85, "36355778", "Batool", "2026-09-30", "2026-10-21", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    (86, "37701180", "Fatima", "2026-10-04", "2026-10-31", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    (87, "36355778", "Batool", "2026-10-07", "2026-11-19", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    (88, "33338201", "Foziya", "2026-10-12", "2026-10-28", "Moda Mall Shoe / Item", "Moda Mall Again DONE", True),
    (89, "35500551", "Abdulla", "2026-10-12", "", "Moda Mall Shoe / Item", "Moda Mall (no Done Date)", False),
    (90, "32100068", "Ebrahim", "2026-10-13", "", "Moda Mall Shoe / Item", "Moda Mall (see #106 DONE 2026-10-28)", False),
    (91, "33782200", "Ayat", "2026-10-13", "2026-10-19", "Skechers", "Return Skechers Moda Mall", True),
    (92, "66305313", "Zahra", "2026-10-13", "2026-10-19", "Bag", "Bag Moda Mall DONE", True),
    (93, "39916011", "Saud", "2026-10-14", "2026-11-07", "Moda Mall Shoe / Item", "DONE Return", True),
    (94, "37774756", "Ayah", "2026-10-15", "2026-12-16", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    (95, "39946622", "Mariyam", "2026-10-15", "2026-10-19", "Bag", "Bag Store-Room Return Moda Mall", True),
    (96, "39308082", "Amal", "2026-10-15", "2026-10-17", "Moda Mall Shoe / Item", "Store Return DONE", True),
    (97, "39018800", "Ahmed", "2026-10-15", "2026-10-19", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    (98, "36433377", "Nahla", "2026-10-19", "2026-10-28", "Moda Mall Shoe / Item", "Moda Mall Again DONE", True),
    (99, "39900513", "Rana", "2026-10-19", "2026-10-31", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    (100, "33307024", "Dalal", "2026-10-22", "2026-11-14", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    (101, "32112334", "Fatima", "2026-10-27", "2026-12-03", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    (102, "39606883", "Rabab", "2026-10-27", "", "Moda Mall Shoe / Item", "Moda Mall (no Done Date)", False),
    (103, "35610378", "Diraz", "2026-10-27", "2026-11-07", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    # Page 2: Cases #104 - #124
    (104, "33033629", "Salha", "2026-10-27", "", "Moda Mall Shoe / Item", "Moda Mall (no Done Date)", False),
    (105, "36988511", "Jenaan", "2026-10-27", "2026-11-15", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    (106, "32100068", "Ebrahim", "2026-10-27", "2026-10-28", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    (107, "66936999", "Maha", "2026-10-30", "2026-11-09", "Dior", "Dior DONE", True),
    (108, "37354621", "Hala", "2026-10-30", "", "Moda Mall Shoe / Item", "Moda Mall Return (no Done Date)", False),
    (109, "36361461", "Sama", "2026-10-30", "", "Onitsuka Tiger", "Tiger (no Done Date)", False),
    (110, "39955685", "Zainab", "2026-10-31", "2026-11-14", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    (111, "062382", "Reeda", "2026-10-31", "2026-11-22", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    (112, "32243421", "Arwa", "2026-10-31", "2026-11-14", "Cap", "Cap DONE", True),
    (113, "36931817", "Mariyam", "2026-10-31", "2026-11-14", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    (114, "34022986", "Dalal", "2026-11-03", "2026-11-19", "Nike", "Nike DONE", True),
    (115, "39606883", "Rabab", "2026-11-03", "2026-11-14", "Moda Mall Shoe / Item", "Moda Mall DONE", True),
    (116, "33147667", "Fazar", "2026-11-03", "2026-11-16", "Moda Mall Shoe / Item", "Return 2 Pair DONE", True),
    (117, "36858888", "Nayef", "2026-11-03", "2026-12-11", "Moda Mall Shoe / Item", "DONE", True),
    (118, "33233130", "Ali", "2026-11-04", "2026-11-22", "Moda Mall Shoe / Item", "Store Room DONE", True),
    (119, "36464414", "Alaa", "2026-11-04", "2026-11-16", "Moda Mall Shoe / Item", "Return DONE", True),
    (120, "37276672", "Malak", "2026-11-05", "2026-11-14", "Moda Mall Shoe / Item", "DONE", True),
    (121, "66994858", "Mohd", "2026-11-05", "2026-11-22", "Moda Mall Shoe / Item", "Return DONE", True),
    (122, "36355778", "Batool", "2026-11-05", "2026-11-08", "Moda Mall Shoe / Item", "Again DONE", True),
    (123, "38738777", "Latifa", "2026-11-05", "2026-11-26", "Moda Mall Shoe / Item", "DONE", True),
    (124, "37031841", "Hussain", "2026-11-05", "2026-11-24", "Moda Mall Shoe / Item", "DONE", True),
    # Page 3: Cases #125 - #145
    (125, "33033629", "Shiha", "2026-11-07", "2026-11-07", "Moda Mall Shoe / Item", "Store Return DONE", True),
    (126, "36977732", "Noor", "2026-11-07", "2026-11-19", "Moda Mall Shoe / Item", "DONE", True),
    (127, "39312184", "Mariyam", "2026-11-08", "2026-11-19", "Moda Mall Shoe / Item", "DONE", True),
    (128, "33909449", "Fatima", "2026-11-08", "2026-11-24", "2 Pair", "2 pair DONE", True),
    (129, "36510136", "Ali", "2026-11-08", "", "CC Logo Shoe", "CC Logo (no Done Date)", False),
    (130, "32018480", "Badoor", "2026-11-08", "2026-11-08", "3 Pairs", "3 pcs store / 1 return DONE", True),
    (131, "66306080", "Aziz", "2026-11-08", "2026-11-22", "Cap", "Cap Return DONE", True),
    (132, "36833498", "Fatima", "2026-11-09", "2026-11-09", "Moda Mall Shoe / Item", "Store Room DONE after delivery", True),
    (133, "33490863", "Salman", "2026-11-11", "2026-12-03", "Nike Air Color", "DONE Nike Air Color", True),
    (134, "33363456", "Hameda", "2026-11-11", "2026-12-03", "Skechers", "DONE Skechers", True),
    (135, "37777826", "Dana", "2026-11-11", "2026-12-03", "Moda Mall Shoe / Item", "DONE", True),
    (136, "36393245", "Fatin", "2026-11-11", "2026-11-26", "Jacket & Shoe", "Jacket DONE / Shoe DONE", True),
    (137, "32141716", "Hussain", "2026-11-11", "", "2 Pair", "2 pk — 1 DONE, 1 Pending", False),
    (138, "34515511", "Noora", "2026-11-15", "", "Moda Mall Shoe / Item", "Moda Mall (no Done Date)", False),
    (139, "36406116", "Yusuf", "2026-11-16", "2026-12-03", "Moda Mall Shoe / Item", "DONE", True),
    (140, "36464414", "Alaa", "2026-11-21", "2026-12-18", "Moda Mall Shoe / Item", "Again DONE", True),
    (141, "37656769", "Irsad", "2026-11-21", "2026-12-11", "Adidas Logo", "Store Room Adidas Logo DONE", True),
    (142, "66930113", "Hamad", "2026-12-01", "2026-12-14", "Moda Mall Shoe / Item", "DONE", True),
    (143, "37773554", "Dalal", "2026-12-03", "", "Suit Jacket (Logo)", "Suit jacket logo (no Done Date)", False),
    (144, "38282824", "Khalid", "2026-12-05", "2026-12-14", "Nike Paint Remove", "Nike paint remove DONE", True),
    (145, "32123333", "Yusuf", "2026-12-05", "2026-12-11", "Moda Mall Shoe / Item", "Store room DONE", True),
]


def run_logbook_import() -> dict[str, Any]:
    init_db()
    existing_mm = list_workshop_repairs({"status": "all"}, db_path=DEFAULT_DB_PATH).get("items") or []
    ex_refs = {str(m.get("order_number") or "").upper() for m in existing_mm if m.get("order_number")}
    ex_ph_date = {
        (normalize_bh_phone(m.get("customer_phone", "")), str(m.get("arrived_date") or "")[:10])
        for m in existing_mm
        if normalize_bh_phone(m.get("customer_phone", ""))
    }

    inserted_moda = 0
    skipped_moda = 0
    open_items: list[str] = []

    for log_no, phone, name, arrived, done, item_desc, notes, is_done in LOGBOOK_ROWS:
        ref = f"LOG-{log_no}"
        ph8 = normalize_bh_phone(phone)
        if not is_done:
            open_items.append(f"#{log_no} {name} ({phone}) — {arrived}")
        if ref in ex_refs or (ph8 and (ph8, arrived) in ex_ph_date):
            skipped_moda += 1
            continue
        create_workshop_repair(
            {
                "order_number": ref,
                "customer_name": name,
                "customer_phone": phone,
                "item_description": item_desc,
                "issue_summary": notes,
                "arrived_date": arrived,
                "exited_date": done if is_done else "",
                "status": "exited" if is_done else "at_workshop",
                "approval_status": "approved" if is_done else "pending_approval",
                "notes": f"[Moda Mall Logbook #{log_no}] {notes}".strip(),
            },
            db_path=DEFAULT_DB_PATH,
        )
        ex_refs.add(ref)
        if ph8:
            ex_ph_date.add((ph8, arrived))
        inserted_moda += 1

    # Auto-close matching open Damage & Loss cases that have a confirmed Done Date in the logbook
    all_cases = list_cases({"statuses": "open"}, db_path=DEFAULT_DB_PATH).get("cases") or []
    closed_damage: list[str] = []
    for log_no, phone, name, arrived, done, _item_desc, notes, is_done in LOGBOOK_ROWS:
        if not (is_done and done):
            continue
        ph8 = normalize_bh_phone(phone)
        if len(ph8) < 7:
            continue
        for c in all_cases:
            if c.get("status") not in ("pending", "under_repair", "awaiting_compensation"):
                continue
            if normalize_bh_phone(c.get("customer_phone", "")) != ph8:
                continue
            cdate = str(c.get("complaint_date") or "")[:10]
            if cdate and cdate > done:
                continue
            existing_comments = str(c.get("comments") or "").strip()
            tag = f"[Moda Mall Log #{log_no}]"
            if tag not in existing_comments:
                new_comments = f"{existing_comments}\n{tag}: DONE {done} ({notes})".strip()
                update_case(
                    c["id"],
                    {
                        "status": "closed",
                        "resolution_type": "repaired",
                        "closed_date": done,
                        "comments": new_comments,
                    },
                    db_path=DEFAULT_DB_PATH,
                )
                c["status"] = "closed"
                closed_damage.append(f"{c['case_number']} ({name} {ph8} -> {done})")

    mm_after = list_workshop_repairs({"status": "all"}, db_path=DEFAULT_DB_PATH)
    dmg_after = list_cases({"statuses": "all"}, db_path=DEFAULT_DB_PATH)

    return {
        "total_logbook_rows": len(LOGBOOK_ROWS),
        "inserted_moda": inserted_moda,
        "skipped_moda": skipped_moda,
        "auto_closed_damage_count": len(closed_damage),
        "auto_closed_damage_cases": closed_damage,
        "open_logbook_count": len(open_items),
        "open_logbook_items": open_items,
        "db_totals": {
            "moda_mall_total": mm_after.get("total_all", 0),
            "moda_mall_active": mm_after["kpis"]["at_workshop_count"],
            "moda_mall_exited": mm_after["kpis"]["exited_count"],
            "damage_loss_total": dmg_after.get("total_all", 0),
            "damage_loss_open": dmg_after["kpis"]["open_total"],
            "damage_loss_closed": dmg_after["kpis"]["closed"],
        },
    }


if __name__ == "__main__":
    print(json.dumps(run_logbook_import(), ensure_ascii=False, indent=2))
