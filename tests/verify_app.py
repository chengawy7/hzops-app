"""End-to-end verification suite for the Bahraini Laundry Operations Hub (Task 1)."""
from __future__ import annotations

import base64
import io
import json
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

from openpyxl import load_workbook
from PIL import Image
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import create_server
from backend.parser import (
    format_daily_detailed_report,
    format_daily_whatsapp,
    parse_daily_report_text,
    parse_random_complaint,
)


def _make_png_bytes(color: tuple[int, int, int] = (20, 140, 130)) -> bytes:
    im = Image.new("RGB", (320, 240), color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with NO_PROXY_OPENER.open(req, timeout=15) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _http_bytes(url: str, method: str = "GET", data: bytes | None = None, headers: dict | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with NO_PROXY_OPENER.open(req, timeout=20) as resp:
        return resp.status, resp.read()


def test_parser() -> None:
    p1 = parse_random_complaint(
        "علي بوحمد ٣٩٤٤٥٥٦٦ أوردر #٨٨٤١ جوتي نايك أبيض النعل فك عقب الغسيل تاريخ ٢٠/١٢/٢٠٢٦ الزبون معصب وايد ويبيله اتصال",
        today=date(2026, 12, 25),
    )
    assert p1["customer_phone"] == "39445566", f"Bad phone: {p1}"
    assert p1["order_number"] == "8841", f"Bad order: {p1}"
    assert p1["complaint_date"] == "2026-12-20", f"Bad date: {p1}"
    assert p1["item_category"] == "shoes", f"Bad category: {p1}"
    assert p1["issue_type"] == "damage", f"Bad issue: {p1}"
    assert p1["is_angry"] == 1 and p1["needs_followup"] == 1, f"Bad flags: {p1}"

    p2 = parse_random_complaint(
        "الزبون: مريم العلي - عباية حرير ضايعه في الفرع - تعويض ١٢.٥٠٠ دينار",
        today=date(2026, 12, 25),
    )
    assert p2["item_category"] == "clothes", f"Bad category p2: {p2}"
    assert p2["issue_type"] == "loss", f"Bad issue p2: {p2}"
    assert abs(p2["cost_bhd"] - 12.5) < 1e-6, f"Bad cost p2: {p2}"

    p3 = parse_random_complaint(
        "Customer: Sara Ali, 33112233, Order 9012, White Gucci sneaker color bleed, 2026-12-18, angry",
        today=date(2026, 12, 25),
    )
    assert p3["customer_name"] == "Sara Ali", f"Bad name p3: {p3}"
    assert p3["customer_phone"] == "33112233", f"Bad phone p3: {p3}"
    assert p3["order_number"] == "9012", f"Bad order p3: {p3}"
    assert p3["item_category"] == "shoes", f"Bad cat p3: {p3}"
    assert p3["is_angry"] == 1, f"Bad angry p3: {p3}"

    # Daily WhatsApp Report exact sample round-trip
    sample_wa = (
        "orders 36\n"
        "re-service 1\n"
        "complaints 2 (1 re-service, 1 old refix)\n\n"
        "conversations 270\n"
        "wipes inquires : 1\n"
        "offers : 1\n"
        "numbers 33933782"
    )
    pd = parse_daily_report_text(sample_wa, today=date(2026, 12, 9))
    assert pd["orders_count"] == 36
    assert pd["reservice_count"] == 1
    assert pd["refix_count"] == 1 and pd["refix_is_old"] == 1
    assert pd["total_complaints"] == 2
    assert pd["conversations_count"] == 270
    assert pd["wipes_inquiries"] == 1 and pd["offers_inquiries"] == 1
    assert pd["contact_numbers"] == "33933782"
    assert format_daily_whatsapp(pd) == sample_wa, f"Mismatch:\n{format_daily_whatsapp(pd)}\nVS\n{sample_wa}"

    # Custom dynamic WhatsApp fields (top & bottom, numbers + free text)
    pd_cf = dict(pd)
    pd_cf["custom_fields"] = [
        {"label": "pickup", "value": "5", "section": "top"},
        {"label": "note", "value": "urgent delivery", "section": "top"},
        {"label": "vip", "value": "2", "section": "bottom"},
        {"label": "shoe care", "value": "3 requests", "section": "bottom"},
    ]
    wa_cf = format_daily_whatsapp(pd_cf)
    expected_wa_cf = (
        "orders 36\n"
        "re-service 1\n"
        "complaints 2 (1 re-service, 1 old refix)\n"
        "pickup 5\n"
        "note urgent delivery\n\n"
        "conversations 270\n"
        "wipes inquires : 1\n"
        "offers : 1\n"
        "numbers 33933782\n"
        "vip : 2\n"
        "shoe care : 3 requests"
    )
    assert wa_cf == expected_wa_cf, f"Custom fields WA mismatch:\n{wa_cf}\nVS\n{expected_wa_cf}"

    parsed_cf = parse_daily_report_text(wa_cf, today=date(2026, 12, 9))
    assert len(parsed_cf["custom_fields"]) == 4, f"Expected 4 parsed custom fields: {parsed_cf['custom_fields']}"
    assert parsed_cf["custom_fields"][0] == {"label": "pickup", "value": "5", "section": "top"}
    assert parsed_cf["custom_fields"][2] == {"label": "vip", "value": "2", "section": "bottom"}

    # Two-version daily reports: Manager Brief (with concise complaint summary & new refix) + Hazem Detailed Copy
    two_ver_data = {
        "report_date": "2026-12-25",
        "date_dmy": "25/12/2026",
        "weekday_ar": "الجمعة",
        "orders_count": 31,
        "conversations_count": 68,
        "reservice_count": 1,
        "refix_count": 1,
        "refix_is_old": 0,
        "other_complaints": 1,
        "total_complaints": 3,
        "complaint_summary": "زبون متضايق من تأخير التوصيل",
        "wipes_inquiries": 0,
        "offers_inquiries": 2,
        "contact_numbers": "37795900, 36613335",
        "details": {
            "campaign_breakdown": ["Camp 118: 37795900", "Camp 117: 36613335"],
            "signal_details": [
                {
                    "name": "Asmaa",
                    "phone": "35163929",
                    "category": "re-service",
                    "brief_reason": "re-service",
                    "quote": "الجوتي ما تنظف عدل",
                },
                {
                    "name": "Ali",
                    "phone": "39227912",
                    "category": "other",
                    "brief_reason": "زبون متضايق من تأخير التوصيل",
                    "quote": "ليحين مايه الدلفري",
                },
            ],
        },
    }
    mgr_txt = format_daily_whatsapp(two_ver_data)
    assert "refix 1" in mgr_txt, f"Expected refix line in Manager report:\n{mgr_txt}"
    assert "زبون متضايق من تأخير التوصيل" in mgr_txt and "1 other" not in mgr_txt, f"Bad Manager summary:\n{mgr_txt}"
    det_txt = format_daily_detailed_report(two_ver_data)
    assert "35163929" in det_txt and "الجوتي ما تنظف عدل" in det_txt, f"Missing customer quote in Detailed report:\n{det_txt}"
    assert "Camp 118: 37795900" in det_txt, f"Missing campaign breakdown in Detailed report:\n{det_txt}"
    print("[PASS] Parser tests (Bahraini dialect, Arabic-Indic digits, BHD, English, Daily WhatsApp + Two-Version Reports)")


def test_http_and_exports() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        db_path = tmp_path / "test.db"
        uploads_dir = tmp_path / "uploads"
        inbox_dir = tmp_path / "inbox"
        sync_file = tmp_path / "erp_sync_status.json"

        srv = create_server(
            host="127.0.0.1",
            port=0,
            db_path=db_path,
            uploads_dir=uploads_dir,
            inbox_dir=inbox_dir,
            sync_file=sync_file,
            seed=True,
        )
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()

        try:
            # 1. Serve index.html
            st, html = _http_bytes(f"{base}/")
            assert st == 200 and b"1991 Laundry" in html

            # 2. Seeded cases + KPIs
            st, data = _http_json(f"{base}/api/cases")
            assert st == 200 and len(data["cases"]) == 6 and data["has_samples"] is True

            # 3. Upload Before & After PNG images
            png_before = _make_png_bytes((20, 130, 120))
            png_after = _make_png_bytes((200, 50, 50))
            st, up1 = _http_bytes(f"{base}/api/upload", method="POST", data=png_before, headers={"X-Filename": "before.png"})
            assert st == 201
            before_path = json.loads(up1.decode("utf-8"))["path"]

            st, up2 = _http_bytes(f"{base}/api/upload", method="POST", data=png_after, headers={"X-Filename": "after.png"})
            assert st == 201
            after_path = json.loads(up2.decode("utf-8"))["path"]

            st, fetched_img = _http_bytes(f"{base}/{before_path}")
            assert st == 200 and len(fetched_img) > 100

            # 4. Create new case via random text + uploaded images
            st, created_res = _http_json(
                f"{base}/api/cases",
                method="POST",
                payload={
                    "raw_text": "حسين الماجد 39112233 أوردر 9901 جوتي أديداس أبيض النعل فك تاريخ 2026-12-20 الزبون معصب",
                    "before_image": before_path,
                    "after_image": after_path,
                },
            )
            assert st == 201
            new_case = created_res["case"]
            cid = new_case["id"]
            assert new_case["customer_phone"] == "39112233"
            assert new_case["is_angry"] == 1

            # 5. Add bilingual comment
            st, cmt_res = _http_json(
                f"{base}/api/cases/{cid}/comments",
                method="POST",
                payload={"note": "كلمنا الزبون اليوم - Customer agreed to sole repair."},
            )
            assert st == 201 and len(cmt_res["comments_history"]) == 1

            # 6. Close case with 4.500 BHD cost
            st, upd_res = _http_json(
                f"{base}/api/cases/{cid}",
                method="PATCH",
                payload={
                    "status": "closed",
                    "resolution_type": "repaired",
                    "cost_bhd": 4.5,
                    "comment_note": "تم التصليح والتسليم بـ 4.500 د.ب",
                },
            )
            assert st == 200
            assert upd_res["case"]["status"] == "closed"
            assert upd_res["case"]["cost_bhd_formatted"] == "4.500 BHD"
            assert len(upd_res["comments_history"]) == 2

            # 7. Filter by month & status
            st, filt = _http_json(f"{base}/api/cases?date_mode=month&month=2026-12&statuses=closed")
            assert st == 200 and any(x["id"] == cid for x in filt["cases"])

            # 8. Export Excel (.xlsx) and verify with openpyxl
            st, xlsx_bytes = _http_bytes(f"{base}/api/export/excel?statuses=all&include_kpis=1&include_comments=1")
            assert st == 200 and len(xlsx_bytes) > 2000
            wb = load_workbook(io.BytesIO(xlsx_bytes))
            assert "Cases - الحالات" in wb.sheetnames
            assert "KPIs Summary - الملخص" in wb.sheetnames
            ws = wb["Cases - الحالات"]
            assert ws.views.sheetView[0].rightToLeft is True

            # 9. Export PDF (summary + photos) and single-case PDF, verify with pypdf
            st, pdf_bytes = _http_bytes(f"{base}/api/export/pdf?statuses=all&include_kpis=1&include_photos=1")
            assert st == 200 and len(pdf_bytes) > 2000
            reader = PdfReader(io.BytesIO(pdf_bytes))
            assert len(reader.pages) >= 2, f"Expected multi-page PDF with photos, got {len(reader.pages)}"

            st, single_pdf = _http_bytes(f"{base}/api/cases/{cid}/pdf")
            assert st == 200 and len(single_pdf) > 2000
            reader_single = PdfReader(io.BytesIO(single_pdf))
            assert len(reader_single.pages) == 1

            # 10. Inbox import test
            inbox_dir.mkdir(parents=True, exist_ok=True)
            (inbox_dir / "ticket1.txt").write_text(
                "راشد الخالدي 36223344 جوتي بوما أسود ضايع في الفرع",
                encoding="utf-8",
            )
            (inbox_dir / "ticket1_before.png").write_bytes(png_before)
            st, imp_res = _http_json(f"{base}/api/inbox/import", method="POST")
            assert st == 200 and imp_res["imported_count"] == 1
            assert imp_res["cases"][0]["issue_type"] == "loss"
            assert imp_res["cases"][0]["before_image"].startswith("uploads/")

            # 10b. Daily Report API + Bulk Customer Follow-ups + Weekly Report Aggregation & Exports
            st, wk_data = _http_json(f"{base}/api/weekly?date_from=2026-12-07&date_to=2026-12-14")
            assert st == 200
            assert wk_data["summary"]["total_orders"] == 258
            assert wk_data["summary"]["total_conversations"] == 1645
            assert wk_data["summary"]["total_reservice"] == 7
            assert wk_data["summary"]["total_refix"] == 2
            assert wk_data["summary"]["total_complaints"] == 9
            assert len(wk_data["followups"]) == 10

            st, d_res = _http_json(
                f"{base}/api/daily",
                method="POST",
                payload={
                    "report_date": "2026-12-20",
                    "raw_text": "orders 40 re-service 2 conversations 250 wipes 3 offers 2 numbers 39112233",
                    "custom_fields": [
                        {"label": "pickup", "value": "5", "section": "top"},
                        {"label": "vip", "value": "2", "section": "bottom"},
                    ],
                },
            )
            assert st == 201 and d_res["report"]["orders_count"] == 40
            assert len(d_res["report"]["custom_fields"]) == 2
            assert "pickup 5" in d_res["report"]["whatsapp_text"]
            assert "vip : 2" in d_res["report"]["whatsapp_text"]

            st, pin_res = _http_json(
                f"{base}/api/daily/pinned-fields",
                method="POST",
                payload={"pinned_fields": [{"label": "pickup", "section": "top"}]},
            )
            assert st == 200 and len(pin_res["pinned_fields"]) == 1

            st, d_list = _http_json(f"{base}/api/daily")
            assert st == 200 and len(d_list["pinned_fields"]) == 1
            d_dec20 = next(r for r in d_list["reports"] if r["report_date"] == "2026-12-20")
            assert len(d_dec20["custom_fields"]) == 2

            st, f_res = _http_json(
                f"{base}/api/followups/bulk",
                method="POST",
                payload={"call_date": "2026-12-14", "raw_text": "+97339991111 الخدمة ممتازة\n33445566 لم يرد"},
            )
            assert st == 201 and f_res["added_count"] == 2

            st, wk_pdf = _http_bytes(f"{base}/api/weekly/export/pdf?date_from=2026-12-07&date_to=2026-12-14&prepared_by=%D8%AD%D8%A7%D8%B2%D9%85")
            assert st == 200 and len(wk_pdf) > 3000
            wk_reader = PdfReader(io.BytesIO(wk_pdf))
            assert len(wk_reader.pages) >= 2, f"Expected >=2 pages for Weekly PDF, got {len(wk_reader.pages)}"

            st, wk_xlsx = _http_bytes(f"{base}/api/weekly/export/excel?date_from=2026-12-07&date_to=2026-12-14")
            assert st == 200 and len(wk_xlsx) > 2000
            wk_wb = load_workbook(io.BytesIO(wk_xlsx))
            assert len(wk_wb.sheetnames) == 3

            # 11. Clear samples preserves real cases
            st, clr_res = _http_json(f"{base}/api/samples/clear", method="POST")
            assert st == 200 and clr_res["deleted"] == 23
            st, after_clr = _http_json(f"{base}/api/cases")
            assert len(after_clr["cases"]) == 2 and after_clr["has_samples"] is False

            # 12. Sync Center API
            st, snap_res = _http_json(
                f"{base}/api/sync/snapshot",
                method="POST",
                payload={"whatsapp_connected": True, "whatsapp_conversations_1d": 25, "latest_tag": "110", "latest_campaign": "119"},
            )
            assert st == 200 and snap_res["snapshot"]["next_tag"] == "111" and snap_res["snapshot"]["next_campaign"] == "120"
            st, sync_st = _http_json(f"{base}/api/sync/status")
            assert st == 200 and sync_st["snapshot"]["whatsapp_conversations_1d"] == 25
            st, sync_run = _http_json(f"{base}/api/sync/run", method="POST")
            assert st == 200 and sync_run["snapshot"]["last_local_sync_at"] is not None

            # 13. Campaign vs Orders Matcher API (offers & numbers attribution)
            st, match_res = _http_json(
                f"{base}/api/daily/match-offers",
                method="POST",
                payload={
                    "campaign_text": "+973 3393-3782\n97339445566\n36112233",
                    "orders_text": "33933782\n39998877\n973 36112233",
                },
            )
            assert st == 200
            assert match_res["offers_count"] == 2
            assert match_res["matched_numbers"] == ["33933782", "36112233"]
            assert match_res["numbers_text"] == "33933782, 36112233"

            # 14. Chat signal classifier + concise reason summarizer + /api/daily two-version persistence
            from backend.attribution import (
                build_manager_complaint_summary,
                classify_chat_signals,
                summarize_complaint_reason,
            )

            assert summarize_complaint_reason("ليحين مايه الدلفري", "other") == "زبون متضايق من تأخير التوصيل"
            assert summarize_complaint_reason("التنظيف جدا سيئ", "other") == "زبون متضايق من جودة التنظيف"

            sig = classify_chat_signals([
                {"id": "c1", "name": "W", "phone": "33110011", "text": "عندكم وايبس؟ wipes price?"},
                {"id": "c2", "name": "R", "phone": "33110022", "text": "أبي اعادة خدمة الجوتي مو نظيف", "labels": ["complain"]},
                {"id": "c3", "name": "F", "phone": "33110033", "text": "الجوتي اخترب وانشق عقب الغسيل - damage"},
                {"id": "c4", "name": "D", "phone": "33110044", "text": "تأخير في التوصيل والمندوب ما وصل", "labels": ["complain"]},
            ])
            assert sig["wipes_inquiries"] == 1
            assert sig["reservice_count"] == 1
            assert sig["refix_count"] == 1
            assert sig["other_complaints"] == 1
            assert sig["total_complaints"] == 3
            assert "تأخير التوصيل" in sig["complaint_summary"]
            assert build_manager_complaint_summary(sig["classified_items"]) == sig["complaint_summary"]

            st, d_two = _http_json(
                f"{base}/api/daily",
                method="POST",
                payload={
                    "skip_auto_parse": True,
                    "report_date": "2026-12-25",
                    "orders_count": 31,
                    "conversations_count": 68,
                    "reservice_count": 1,
                    "refix_count": 0,
                    "other_complaints": 1,
                    "complaint_summary": "زبون متضايق من تأخير التوصيل",
                    "offers_inquiries": 1,
                    "contact_numbers": "37795900",
                    "details": {
                        "campaign_breakdown": ["Camp 118: 37795900"],
                        "signal_details": [
                            {
                                "name": "Ali",
                                "phone": "39227912",
                                "category": "other",
                                "brief_reason": "زبون متضايق من تأخير التوصيل",
                                "quote": "ليحين مايه الدلفري",
                            }
                        ],
                    },
                },
            )
            assert st == 201
            assert "زبون متضايق من تأخير التوصيل" in d_two["report"]["whatsapp_text"]
            assert "39227912" in d_two["report"]["detailed_text"]
            assert "Camp 118: 37795900" in d_two["report"]["detailed_text"]

            # 15. Health endpoint + Basic Auth protection (used on Cloud VM public IP)
            st, hz = _http_json(f"{base}/healthz")
            assert st == 200 and hz["ok"] is True

            auth_srv = create_server(
                host="127.0.0.1",
                port=0,
                db_path=db_path,
                uploads_dir=uploads_dir,
                inbox_dir=inbox_dir,
                sync_file=sync_file,
                seed=False,
                dashboard_password="test-pin-1991",
            )
            auth_port = auth_srv.server_address[1]
            auth_base = f"http://127.0.0.1:{auth_port}"
            auth_thread = threading.Thread(target=auth_srv.serve_forever, daemon=True)
            auth_thread.start()
            try:
                st_hz, _ = _http_json(f"{auth_base}/healthz")
                assert st_hz == 200
                got_401 = False
                try:
                    _http_json(f"{auth_base}/api/cases")
                except urllib.error.HTTPError as e:
                    got_401 = e.code == 401
                assert got_401, "Expected 401 Unauthorized without Basic Auth header"
                tok = base64.b64encode(b"hazem:test-pin-1991").decode("ascii")
                req_ok = urllib.request.Request(
                    f"{auth_base}/api/cases",
                    headers={"Authorization": f"Basic {tok}"},
                )
                with NO_PROXY_OPENER.open(req_ok, timeout=10) as resp:
                    assert resp.status == 200
            finally:
                auth_srv.shutdown()
                auth_srv.server_close()

            # 16. Moda Mall (Love My Bag) Workshop Repairs CRUD + KPIs
            st, mm_create = _http_json(
                f"{base}/api/workshop",
                method="POST",
                payload={
                    "customer_name": "علي حسين",
                    "customer_phone": "39112233",
                    "item_description": "Nike Dunk Low",
                    "issue_summary": "إعادة صبغ وخياطة",
                    "arrived_date": "2026-12-24",
                    "quote_bhd": 12.5,
                },
            )
            assert st == 201
            mm_item = mm_create["item"]
            assert mm_item["repair_code"] == "MM-001"
            assert mm_item["approval_status"] == "pending_approval"
            assert mm_item["quote_bhd_formatted"] == "12.500 BHD"

            st, mm_list = _http_json(f"{base}/api/workshop")
            assert st == 200
            assert mm_list["kpis"]["at_workshop_count"] == 1
            assert mm_list["kpis"]["awaiting_quote_or_approval"] == 1

            st, mm_app = _http_json(
                f"{base}/api/workshop/MM-001",
                method="PATCH",
                payload={"approval_status": "approved"},
            )
            assert st == 200
            assert mm_app["item"]["status"] == "in_repair"
            assert mm_app["item"]["approved_date"]

            st, mm_exit = _http_json(
                f"{base}/api/workshop/MM-001",
                method="PATCH",
                payload={"exited_date": "2026-12-26"},
            )
            assert st == 200
            assert mm_exit["item"]["status"] == "exited"

            st, mm_list2 = _http_json(f"{base}/api/workshop")
            assert st == 200
            assert mm_list2["kpis"]["exited_count"] == 1
            assert mm_list2["kpis"]["approved_total_formatted"] == "12.500 BHD"

            st, mm_del = _http_json(f"{base}/api/workshop/MM-001", method="DELETE")
            assert st == 200 and mm_del["ok"] is True
            st, mm_list3 = _http_json(f"{base}/api/workshop")
            assert st == 200 and len(mm_list3["items"]) == 0

            # 17. WhatsApp Web Bridge API (graceful offline responses when bridge runs on cloud)
            st, wb_st = _http_json(f"{base}/api/wa-bridge/status")
            assert st == 200 and "status" in wb_st
            st, wb_gr = _http_json(f"{base}/api/wa-bridge/groups")
            assert st == 200 and "groups" in wb_gr
            st, wb_ms = _http_json(f"{base}/api/wa-bridge/messages?limit=5")
            assert st == 200 and "messages" in wb_ms

            # 18. Damaged label reconciliation endpoint (skips live ERP on temp test DB)
            st, dl_res = _http_json(f"{base}/api/sync/damaged-labels", method="POST")
            assert st == 200 and dl_res["ok"] is True and dl_res.get("skipped_test_db") is True

            # 19. WhatsApp damaged_and_lost + before + loving my bag Dual-Sync Preview & Apply (mocked bridge)
            from unittest.mock import patch as _mock_patch
            from backend import wa_damage_sync as _wds

            mock_groups = {
                "ok": True,
                "connected": True,
                "groups": [
                    {"name": "damaged_and_lost", "jid": "111@g.us"},
                    {"name": "shoes before", "jid": "222@g.us"},
                    {"name": "loving my bag", "jid": "333@g.us"},
                ],
            }
            mock_dmg_msgs = {
                "ok": True,
                "messages": [
                    {
                        "id": "m_dmg_1",
                        "timestamp": "2026-12-01T10:00:00Z",
                        "text": "سلمان محمد 36778899 ORD-5544 جوتي Nike أبيض انشق عقب الغسيل",
                        "media_type": "image",
                        "image_path": "uploads/after_mock.jpg",
                        "sender_phone": "97333000001",
                    },
                    {
                        "id": "m_dmg_ok",
                        "timestamp": "2026-12-01T10:05:00Z",
                        "text": "ok",
                        "media_type": "",
                        "image_path": "",
                    },
                ],
            }
            mock_bef_msgs = {
                "ok": True,
                "messages": [
                    {
                        "id": "m_bef_1",
                        "timestamp": "2026-11-28T09:00:00Z",
                        "text": "ORD-5544 Nike before wash",
                        "media_type": "image",
                        "image_path": "uploads/before_mock.jpg",
                        "sender_phone": "97333000002",
                    }
                ],
            }
            mock_moda_msgs = {
                "ok": True,
                "messages": [
                    {
                        "id": "m_moda_1",
                        "timestamp": "2026-12-02T11:00:00Z",
                        "text": "ORD-5544 Nike quote 14.5 BD — approved",
                        "media_type": "",
                        "image_path": "",
                        "sender_phone": "97333000003",
                    }
                ],
            }

            mock_hazem_msgs = {
                "ok": True,
                "messages": [
                    {
                        "id": "m_hz_enrich",
                        "timestamp": "2026-12-03T12:00:00Z",
                        "text": "ORD-5544 العميل زعلان جداً ومحتاج تعويض أو صبغ كامل",
                        "media_type": "",
                        "image_path": "",
                        "sender_phone": "97366988803",
                    },
                    {
                        "id": "m_hz_new",
                        "timestamp": "2026-12-04T12:00:00Z",
                        "text": "يوسف علي 39887766 ORD-7788 جوتي Adidas أسود ضايع",
                        "media_type": "",
                        "image_path": "",
                        "sender_phone": "97366988803",
                    },
                ],
            }

            def _mock_get_msgs(group="", phone="", **kw):
                if phone == "66988803":
                    return mock_hazem_msgs
                if "damage" in group:
                    return mock_dmg_msgs
                if "before" in group:
                    return mock_bef_msgs
                return mock_moda_msgs

            with _mock_patch.object(_wds, "wa_bridge_list_groups", return_value=mock_groups), \
                 _mock_patch.object(_wds, "wa_bridge_get_messages", side_effect=_mock_get_msgs):
                prev_wa = _wds.build_wa_damage_sync_preview(days=35, db_path=db_path)
                assert prev_wa["ok"] is True
                assert prev_wa["damage_group"] == "damaged_and_lost"
                assert prev_wa["before_group"] == "shoes before"
                assert prev_wa["moda_group"] == "loving my bag"
                assert prev_wa["scanned_hazem_msgs"] == 2
                # ORD-5544 enriched (not duplicated) + ORD-7788 added from Hazem's chat
                assert len(prev_wa["new_candidates"]) == 2
                assert len(prev_wa["moda_candidates"]) == 2
                cand = next(c for c in prev_wa["new_candidates"] if "5544" in c["order_number"])
                assert cand["after_image"] == "uploads/after_mock.jpg"
                assert cand["before_image"] == "uploads/before_mock.jpg"
                assert "وصف حازم" in cand["comments"]
                mcand = next(m for m in prev_wa["moda_candidates"] if "5544" in m["order_number"])
                assert mcand["quote_bhd"] == 14.5
                assert mcand["approval_status"] == "approved"

                applied = _wds.apply_wa_damage_sync(
                    prev_wa["new_candidates"],
                    moda_candidates=prev_wa["moda_candidates"],
                    db_path=db_path,
                )
                assert applied["created_count"] == 2
                assert applied["created_moda_count"] == 2
                mm_5544 = next(m for m in applied["created_moda_items"] if "5544" in m["order_number"])
                assert mm_5544["quote_bhd_formatted"] == "14.500 BHD"

                # Re-running preview must detect both as already existing and avoid duplicating
                prev_wa2 = _wds.build_wa_damage_sync_preview(days=35, db_path=db_path)
                assert len(prev_wa2["new_candidates"]) == 0
                assert len(prev_wa2["moda_candidates"]) == 0
                assert len(prev_wa2["existing_matches"]) == 1

            print("[PASS] HTTP API, Uploads, Filters, Excel/PDF, Daily WhatsApp, Weekly PDF/Excel, Auth, Moda Mall, WA Bridge, Damaged Labels, WA Group Sync & Cloud Health")
        finally:
            srv.shutdown()
            srv.server_close()


def test_cli() -> None:
    r1 = subprocess.run([sys.executable, str(ROOT / "cli.py"), "stats"], capture_output=True, text=True, encoding="utf-8")
    assert r1.returncode == 0, f"cli stats failed: {r1.stderr}"
    r2 = subprocess.run([sys.executable, str(ROOT / "cli.py"), "list", "--status", "open"], capture_output=True, text=True, encoding="utf-8")
    assert r2.returncode == 0, f"cli list failed: {r2.stderr}"
    r3 = subprocess.run([sys.executable, str(ROOT / "cli.py"), "daily-list"], capture_output=True, text=True, encoding="utf-8")
    assert r3.returncode == 0, f"cli daily-list failed: {r3.stderr}"
    with tempfile.TemporaryDirectory() as tmp:
        out_pdf = Path(tmp) / "weekly.pdf"
        r4 = subprocess.run(
            [
                sys.executable,
                str(ROOT / "cli.py"),
                "weekly-export",
                "--from",
                "2026-12-07",
                "--to",
                "2026-12-14",
                "--format",
                "pdf",
                "--out",
                str(out_pdf),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert r4.returncode == 0 and out_pdf.exists() and out_pdf.stat().st_size > 3000, f"cli weekly-export failed: {r4.stderr}"
    print("[PASS] CLI stats, list, daily-list, and weekly-export commands")


if __name__ == "__main__":
    test_parser()
    test_http_and_exports()
    test_cli()
    print("ALL VERIFICATION CHECKS PASSED")
