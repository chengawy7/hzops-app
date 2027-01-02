"""1991 Laundry (@1991cleaning) Customer Service Knowledge Base & Smart Reply Rules.

Used by the Telegram AI Agent when analyzing customer WhatsApp threads and
recommending official Dilmun ERP Quick Replies (\\) or Bahraini-dialect replies.

IMPORTANT:
- Live Dilmun ERP Quick Replies ALWAYS take priority over this handbook
  (especially for branch working hours, which may be outdated in old notes).
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.db import DATA_DIR

LEARNED_REPLIES_PATH: Path = DATA_DIR / "learned_replies.json"


def load_learned_replies() -> list[dict[str, Any]]:
    """Load custom replies previously taught by Hazem/Mustafa."""
    if not LEARNED_REPLIES_PATH.exists():
        return []
    try:
        raw = json.loads(LEARNED_REPLIES_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            items = raw.get("items") or []
            return items if isinstance(items, list) else []
        if isinstance(raw, list):
            return raw
    except (OSError, ValueError):
        pass
    return []


def record_learned_reply(
    customer_context: str,
    reply_text: str,
    summary: str = "",
    phone: str = "",
    author: str = "Hazem",
) -> dict[str, Any]:
    """Persist a custom reply so the bot learns and reuses it in similar future cases."""
    clean_reply = str(reply_text or "").strip()
    if not clean_reply:
        return {}
    items = load_learned_replies()
    entry = {
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "author": str(author or "Hazem").strip(),
        "phone": str(phone or "").strip(),
        "context": str(summary or customer_context or "").strip()[:320],
        "reply": clean_reply[:900],
    }
    # Deduplicate identical reply+context
    items = [
        it for it in items
        if not (it.get("reply") == entry["reply"] and it.get("context") == entry["context"])
    ]
    items.append(entry)
    # Keep the latest 60 learned examples so prompts stay compact and relevant
    if len(items) > 60:
        items = items[-60:]
    LEARNED_REPLIES_PATH.parent.mkdir(parents=True, exist_ok=True)
    LEARNED_REPLIES_PATH.write_text(
        json.dumps({"items": items}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return entry


def delete_learned_reply(index_1based: int) -> dict[str, Any] | None:
    """Delete a learned reply by its 1-based display index."""
    items = load_learned_replies()
    idx = int(index_1based) - 1
    if idx < 0 or idx >= len(items):
        return None
    removed = items.pop(idx)
    LEARNED_REPLIES_PATH.parent.mkdir(parents=True, exist_ok=True)
    LEARNED_REPLIES_PATH.write_text(
        json.dumps({"items": items}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return removed


def format_learned_replies_prompt(max_items: int = 20) -> str:
    """Format taught replies as few-shot examples for Gemini's reply-suggestion prompt."""
    items = load_learned_replies()
    if not items:
        return ""
    recent = items[-max_items:]
    lines = ["=== ردود مخصصة علّمك إياها حازم/مصطفى (طبّق نفس الأسلوب والمعنى مع الحالات المشابهة!) ==="]
    for i, it in enumerate(recent, 1):
        ctx = str(it.get("context") or "").replace("\n", " ").strip()
        rep = str(it.get("reply") or "").replace("\n", " ").strip()
        lines.append(f"{i}. الحالة: {ctx}\n   الرد المعتمد: {rep}")
    return "\n".join(lines)


LEARNED_GROUP_MSGS_PATH: Path = DATA_DIR / "learned_group_messages.json"


def load_learned_group_messages() -> list[dict[str, Any]]:
    """Load human-style group escalation message examples taught by Hazem."""
    if not LEARNED_GROUP_MSGS_PATH.exists():
        return []
    try:
        raw = json.loads(LEARNED_GROUP_MSGS_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            items = raw.get("items") or []
            return items if isinstance(items, list) else []
        if isinstance(raw, list):
            return raw
    except (OSError, ValueError):
        pass
    return []


def record_learned_group_message(
    group_target: str,
    context_summary: str,
    message_text: str,
    author: str = "Hazem",
) -> dict[str, Any]:
    """Save an edited/preferred group escalation message so the bot matches Hazem's real voice."""
    clean_msg = str(message_text or "").strip()
    if not clean_msg:
        return {}
    items = load_learned_group_messages()
    entry = {
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "author": str(author or "Hazem").strip(),
        "group_target": str(group_target or "customer_service").strip(),
        "context": str(context_summary or "").strip()[:260],
        "message": clean_msg[:800],
    }
    items = [it for it in items if not (it.get("message") == entry["message"] and it.get("group_target") == entry["group_target"])]
    items.append(entry)
    if len(items) > 40:
        items = items[-40:]
    LEARNED_GROUP_MSGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    LEARNED_GROUP_MSGS_PATH.write_text(
        json.dumps({"items": items}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return entry


def format_learned_group_messages_prompt(max_items: int = 12) -> str:
    """Format Hazem's preferred group escalation examples as few-shot guidance for Gemini."""
    items = load_learned_group_messages()
    base = [
        "=== أسلوب حازم المفضّل لرسائل الجروبات (طبيعي، مختصر، بشري، بدون تفاصيل زايدة أو ترتيب آلي!) ===",
        "مثال معتمد (جروب الشكاوى / للمدير):",
        "هاي الكستمر 37133305 عنده مشكلة إن الـ happy points ثابت على 14.79 وما يتغير من تاريخ 16/11\n"
        "هاي الفاتورة من 16/11:\nhttps://1991cleaning.com/invoice/...\nوهاي آخر فاتورة:\nhttps://1991cleaning.com/invoice/...",
    ]
    for i, it in enumerate(items[-max_items:], 1):
        tgt = str(it.get("group_target") or "").strip()
        ctx = str(it.get("context") or "").replace("\n", " ").strip()
        msg = str(it.get("message") or "").strip()
        base.append(f"{i}. [{tgt}] الحالة: {ctx}\n   رسالة حازم المعتمدة:\n{msg}")
    return "\n".join(base)


CS_PLAYBOOK_SUMMARY = """
=== دليل خدمة عملاء 1991 Laundry (مرجع ذكي للردود — الأولوية دائماً للـ Quick Replies الرسمية) ===

⚠️ قواعد ذهبية ضد الأخطاء الشائعة:
1. **إذا العميل دفع بالفعل** (أرسل صورة إيصال بنفت/تحويل، أو قال "تم الدفع / دفعت / دفعته امس / دفعنا أمس / حولت / paid / sent / done" بعد ما استلم الفاتورة/الرصيد):
   - **ممنوع تماماً** ترسل له رقم البنفت مرة ثانية!
   - اختر من الـ Quick Replies رد **"عليكم بالعافية / الله يغنيكم"** (وإذا لم تجده، اكتب: "عليكم بالعافية، الله يغنيكم 🙏🏼🌹").
2. **لا ترسل رقم البنفت (+973 3714 7991)** إلا إذا العميل سأل "كيف أدفع / رقم البنفت" أو استلم الطلب ولم يدفع بعد.
3. **أوقات عمل الفروع**: لا تعتمد على أوقات قديمة — اختر دائماً الـ Quick Reply الرسمي لأوقات العمل إذا كان موجوداً.
4. **اللغة والأسلوب**: إذا كتب العميل بالإنجليزي اختر Quick Reply إنجليزي أو رد إنجليزي مختصر ومحترم؛ إذا بالعربي اختر Quick Reply عربي أو رد **مختصر، راقٍ، غير مبتذل، وبلهجة بحرينية بيضاء**.
5. **قاعدة زيادة المبيعات (الأسعار والعروض → رابط الطلب دائماً!)**:
   - أي عميل سأل عن **الأسعار** أو **العروض** (حتى لو البوت الآلي عرضها له ومشي بدون ما يطلب الرابط) وما زال **رابط إنشاء الطلب (`QR #41`)** لم يُرسل له في المحادثة → نرسل له **رابط الطلب (`QR #41`)** تلقائياً عشان نشجعه يطلب أو لو كان نسي!
   - إذا سأل عن العروض، نرسل له العروض (`#52`) + رابط الطلب (`#41`).
   - إذا سأل عن أسعار أي خدمة، نرسل له الأسعار + رابط الطلب (`#41`).
6. **قاعدة متابعة رابط الطلب بعد ربع ساعة وأخذ الطلب يدوياً (`قدرتوا` → `زودونا ب`)**:
   - **فقط للعملاء الذين طلبوا/نووا فعلاً عمل طلب** (اختاروا "طلب خدمة جديد / New order" أو طلبوا الاستلام/الطلب/الرابط صراحةً): إذا مرت **15 دقيقة (ربع ساعة)** على إرسال الرابط بدون وصول تأكيد حجز، يرسل البوت تلقائياً **`قدرتوا تسووا الطلب ؟` (`QR #51`)**.
   - **ممنوع تماماً** إرسال `قدرتوا تسووا الطلب ؟` للعملاء الذين سألوا فقط عن الأسعار أو العروض وبعثنا لهم الرابط من عندنا لتشجيعهم (حتى لا تكون الرسالة مبتذلة أو لحوحة).
   - إذا رد العميل أن الرابط لا يعمل / فيه مشكلة / ما قدر يسوي الطلب / قال "لا" أو "ما يشتغل" أو "مو راضي يصير" → نرسل له **مباشرة وتلقائياً (`auto_quick_reply`)** رسالة أخذ الطلب يدوياً **`زودنا` (`QR #42`)** (أو `QR #43` للملابس، أو `QR #8` `customer info` للإنجليزي).

📋 ملخص السياسات والأسعار (للاستعانة به إذا لم يوجد Quick Reply مطابق):
- **الأحذية (Shoes)**:
  * عادية (3 أيام): رياضي قماش 2 BD | قماش+جلد أو قماش+شمواه أو كاجوال/جلد 3 BD | شمواه 5 BD.
  * مستعجلة (24 ساعة): رياضي قماش 3 BD | قماش+جلد/شمواه/كاجوال/جلد 4.5 BD | شمواه 7 BD.
  * سوبر مستعجلة (ساعة واحدة — بدون استلام وتوصيل، بالفرع فقط): قماش 5 BD | قماش+جلد/شمواه/كاجوال/جلد 7 BD | شمواه 12 BD.
- **التوصيل والاستلام (Delivery)**:
  * مجاناً إذا الفاتورة 5 دينار أو أكثر، وإذا أقل التوصيل دينارين فقط (2 BD).
  * السايق يتواصل خلال 24 ساعة لترتيب الاستلام (أوقات الاستلام/التوصيل: 4 مساءً إلى 9 مساءً).
  * السجاد: لا يوجد حد أدنى لخدمة التوصيل.
- **السجاد (Carpets)**: 1 BD للمتر المربع | السجاد اليدوي 8 BD | المدة: **3–5 أيام** | توصيل **مجاني بدون حد أدنى** | **لا ترسل رابط الطلب للسجاد** — أرسل نموذج البيانات (`QR #42` / `QR #8`) واكتب **`Carpet order`** أعلى بطاقة التوصيل.
- **الملاحف (Blankets/Duvets)**:
  * غسيل عادي: صغير 1.5 BD | كبير 2 BD.
  * غسيل جاف: صغير 2 BD | كبير 2.5 BD.
  * سجادة الصلاة: 1 BD | المدة: 3 أيام (مستعجل دلفري 24 ساعة، بالمحل ساعتين).
  * خدمة Vacuum Bag: 0.500 BD إضافية مع الغسيل | 1.000 BD بدون غسيل.
- **الملابس (Clothes)**: نرسل Price List | إزالة البقع الصعبة: 1 BD (نحاول قدر المستطاع، وإذا البقعة ما تروح نعتذر لأن زيادة المحاولة قد تتلف القماش) | المدة: 3 أيام.
- **الشنط (Bags)**: شنطة يد نسائية 4 BD | مدرسية/أكل 2 BD | سفر: كبير 5 BD، متوسط/صغير 4 BD | المدة: 3 أيام.
- **الستائر (Curtains)**: نسأل أولاً "مفكوكة ولا مركبة؟" — إذا مركبة: نعتذر ما عندنا هالخدمة | إذا مفكوكة: 2.5 أو 3.5 BD حسب الحجم (المدة 3 أيام).
- **الكوبون (Coupon)**: يشمل الطلب بالحضور الشخصي فقط ولا يشمل الدلفري.
- **عدم الرضا / إعادة الخدمة / جوتي غالي**:
  * "ولا يهمكم مايصير خاطركم إلا طيب، راح نسويلكم إعادة خدمة ومالكم إلا طيبة الخاطر."
  * الجوتي غالي: "إحنا نتحمل كل المسؤولية ومايصير خاطركم إلا طيب."
  * قطعة فيها تلف/مشكلة: نطلب صور أولاً للتأكد، وإذا بالمحل نطلب إحضارها للمعاينة أو نسوي طلب refix.
- **موقع فرع الرفاع**: https://maps.app.goo.gl/1Zhvx6gMqZ4a8FFD6
- **رقم البنفت (عند طلب الدفع فقط)**: +973 3714 7991

⏱️ **قاعدة الرد على سؤال «هل الجوتي / الطلب جاهز؟» (Ready Check Rule)**:
إذا سأل العميل عن جاهزية الجوتي أو الطلب (مثل: "جاهز؟ / shoes ready? / متى يجهز؟"):
1. **راجع الفاتورة المرسلة في الشات أولاً** (تاريخ الفاتورة + نوع الخدمة: اقتصادية / عادية / سريعة).
2. **قواعد مدة التجهيز** (مقارنة بتاريخ ووقت البحرين الحالي الموجود في الـ prompt):
   - **الخدمة الاقتصادية (Economy — +3 أيام من تاريخ الفاتورة)**:
     * مثال: الفاتورة تاريخ `1` ← الجاهزية والتوصيل يوم `4` (`تاريخ الفاتورة + 3 أيام`) الساعة **8:30 مساءً**.
     * قبل يوم الجاهزية (مثلاً يوم `2` أو `3`): رد **«يجهز يوم 04/01 الساعة 8:30 مساءً بإذن الله»**.
     * في يوم الجاهزية (يوم `4` قبل 8:30 م): رد **«يجهز اليوم الساعة 8:30 مساءً بإذن الله»** (بالإنجليزية: `It will be ready today at 8:30 PM, God willing`).
     * بعد 8:30 م في يوم الجاهزية أو اليوم اللي بعده: رد بأن الطلب **جاهز** (مع ذكر أوقات العمل أو التوصيل).
   - **الخدمة العادية (Normal — يوم واحد)**:
     * في اليوم التالي قبل 8:30 م: **«بيجهز اليوم الساعة 8:30 مساءً بإذن الله»**.
     * بعد ذلك: الطلب **جاهز**.
   - **الخدمة السريعة / المستعجلة (Fast / Urgent)**:
     * إذا **طلب توصيل (Delivery)**: خلال **6 ساعات** من وقت الاستلام/الفاتورة.
     * إذا **طلب في المغسلة (Walk-in)**: خلال **ساعتين** من وقت الفاتورة.
3. إذا **لم تكن الفاتورة مرسلة في الشات** أو نوع الخدمة غير واضح، اكتب في الملخص: «لا توجد فاتورة/نوع خدمة واضح في الشات — يحتاج التأكد من الفرع».
""".strip()
