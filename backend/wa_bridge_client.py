"""Python HTTP client wrapper for the lightweight Node.js Baileys WhatsApp Web Bridge."""
from __future__ import annotations

import os
from typing import Any

import requests

WA_BRIDGE_URL = os.environ.get("WA_BRIDGE_URL", "http://127.0.0.1:8766").rstrip("/")
_TIMEOUT = 10


def _offline(err: Exception | str = "WhatsApp Web bridge is not running on this host.") -> dict[str, Any]:
    return {
        "ok": False,
        "connected": False,
        "status": "offline",
        "qr_available": False,
        "groups_count": 0,
        "messages_count": 0,
        "error": str(err),
    }


def wa_bridge_status() -> dict[str, Any]:
    try:
        r = requests.get(f"{WA_BRIDGE_URL}/status", timeout=_TIMEOUT)
        return r.json()
    except (requests.RequestException, ValueError) as exc:
        return _offline(exc)


def wa_bridge_qr_png() -> bytes | None:
    try:
        r = requests.get(f"{WA_BRIDGE_URL}/qr.png", timeout=_TIMEOUT)
        if r.status_code == 200 and r.headers.get("Content-Type", "").startswith("image/"):
            return r.content
        return None
    except requests.RequestException:
        return None


def wa_bridge_request_pairing_code(phone: str) -> dict[str, Any]:
    try:
        r = requests.post(
            f"{WA_BRIDGE_URL}/pair-code",
            json={"phone": str(phone or "").strip()},
            timeout=20,
        )
        return r.json()
    except (requests.RequestException, ValueError) as exc:
        return _offline(exc)


def wa_bridge_list_groups(query: str = "") -> dict[str, Any]:
    try:
        r = requests.get(
            f"{WA_BRIDGE_URL}/groups",
            params={"q": query or ""},
            timeout=_TIMEOUT,
        )
        return r.json()
    except (requests.RequestException, ValueError) as exc:
        return {"ok": False, "connected": False, "groups": [], "error": str(exc)}


def wa_bridge_get_messages(
    group: str = "",
    query: str = "",
    limit: int = 25,
    days: int = 0,
    phone: str = "",
) -> dict[str, Any]:
    try:
        params: dict[str, Any] = {
            "group": group or "",
            "q": query or "",
            "limit": int(limit or 25),
        }
        if days and int(days) > 0:
            params["days"] = int(days)
        if phone and str(phone).strip():
            params["phone"] = str(phone).strip()
        r = requests.get(f"{WA_BRIDGE_URL}/messages", params=params, timeout=_TIMEOUT)
        return r.json()
    except (requests.RequestException, ValueError) as exc:
        return {"ok": False, "connected": False, "count": 0, "messages": [], "error": str(exc)}


def wa_bridge_reconnect() -> dict[str, Any]:
    try:
        r = requests.post(f"{WA_BRIDGE_URL}/reconnect", timeout=_TIMEOUT)
        return r.json()
    except (requests.RequestException, ValueError) as exc:
        return _offline(exc)


def wa_bridge_logout() -> dict[str, Any]:
    try:
        r = requests.post(f"{WA_BRIDGE_URL}/logout", timeout=15)
        return r.json()
    except (requests.RequestException, ValueError) as exc:
        return _offline(exc)
