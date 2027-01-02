"""Hugging Face Spaces 24/7 container entrypoint for 1991 Laundry AI Agent & Dashboard.

Responsibilities:
1. Restore persistent SQLite DB, uploads, and ERP session state from a PRIVATE Hugging Face Dataset.
2. Hydrate `data/telegram_config.json` from encrypted HF Space Secrets (env vars).
3. Import cross-platform `erp_storage_state.json` into Linux Chromium's `data/browser_profile/`.
4. Run a background auto-backup thread syncing changed data files back to the PRIVATE Dataset.
5. Supervise both `app.py` (port 7860 with Basic Auth) and `telegram_bot.py` 24/7 with auto-restart.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.db import DATA_DIR, ensure_dirs, init_db
from backend.playwright_sync import DEFAULT_STORAGE_STATE, import_storage_state, is_playwright_installed

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
HF_TOKEN = os.environ.get("HF_TOKEN", "").strip()
HF_DATA_REPO = os.environ.get("HF_DATA_REPO", "").strip()
BACKUP_INTERVAL_SEC = max(60, int(os.environ.get("BACKUP_INTERVAL_SEC", "180")))

TRACKED_DATA_FILES = (
    "laundry_hub.db",
    "erp_storage_state.json",
    "erp_sync_status.json",
    "telegram_inbox_state.json",
    "pending_wa_drafts.json",
    "pending_group_drafts.json",
    "pending_campaigns.json",
    "telegram_config.json",
    "wa_messages.json",
    "learned_replies.json",
    "learned_group_messages.json",
    "auto_reply_log.json",
    "branch_phones.json",
)

_STOP_EVENT = threading.Event()
_LAST_HASHES: dict[str, str] = {}
_LAST_WA_AUTH_MANIFEST_HASH: str = ""
_LAST_WA_AUTH_BACKUP_TS: float = 0.0


def _wa_auth_manifest_hash(wa_auth_dir: Path) -> str:
    h = hashlib.sha256()
    for fp in sorted(wa_auth_dir.rglob("*")):
        if fp.is_file():
            try:
                h.update(fp.relative_to(wa_auth_dir).as_posix().encode("utf-8"))
                h.update(b"\0")
                h.update(_file_sha256(fp).encode("ascii"))
                h.update(b"\n")
            except OSError:
                continue
    return h.hexdigest()


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def restore_core_files_fast() -> None:
    """Fast-restore ONLY small DB/JSON/tar files (<5s) so Web + Telegram Bot start immediately!"""
    if not (HF_TOKEN and HF_DATA_REPO):
        print("[HF] HF_TOKEN / HF_DATA_REPO not set — skipping remote restore.")
        return
    try:
        from huggingface_hub import snapshot_download

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        print(f"[HF] Fast-restoring core DB & config files from {HF_DATA_REPO}...")
        snapshot_download(
            repo_id=HF_DATA_REPO,
            repo_type="dataset",
            token=HF_TOKEN,
            local_dir=str(DATA_DIR),
            allow_patterns=["*.db", "*.json", "wa_auth.tar.gz"],
        )
        tar_p = DATA_DIR / "wa_auth.tar.gz"
        if tar_p.exists() and tar_p.is_file():
            try:
                with tarfile.open(tar_p, "r:gz") as tf:
                    tf.extractall(path=DATA_DIR, filter="data")
                print("[HF] Extracted wa_auth.tar.gz ✓")
            except Exception as exc:
                print(f"[HF] wa_auth.tar.gz extract warning: {exc}")
        print("[HF] Fast core restore complete.")
    except Exception as exc:
        print(f"[HF] Core restore notice (may be first run): {exc}")


def restore_uploads_background() -> None:
    """Download case photos in the background AFTER Web & Telegram Bot are already live."""
    if not (HF_TOKEN and HF_DATA_REPO):
        return
    time.sleep(12)
    try:
        from huggingface_hub import snapshot_download

        print(f"[HF] Background-restoring uploads/* from {HF_DATA_REPO}...")
        snapshot_download(
            repo_id=HF_DATA_REPO,
            repo_type="dataset",
            token=HF_TOKEN,
            local_dir=str(DATA_DIR),
            allow_patterns=["uploads/*"],
        )
        print("[HF] Background uploads restore complete ✓")
    except Exception as exc:
        print(f"[HF] Background uploads restore warning: {exc}")


def hydrate_config_from_env() -> None:
    cfg_path = DATA_DIR / "telegram_config.json"
    cfg: dict[str, Any] = {}
    if cfg_path.exists():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg = loaded
        except (OSError, ValueError):
            cfg = {}

    env_map = {
        "TELEGRAM_BOT_TOKEN": "bot_token",
        "TELEGRAM_CHAT_ID": "chat_id",
        "TELEGRAM_BOT_USERNAME": "bot_username",
        "TEAM_GROUP_CHAT_ID": "team_group_chat_id",
        "GEMINI_API_KEY": "gemini_api_key",
        "DASHBOARD_PASSWORD": "dashboard_password",
    }
    for env_k, cfg_k in env_map.items():
        val = os.environ.get(env_k, "").strip()
        if val:
            cfg[cfg_k] = val

    allowed_env = os.environ.get("TELEGRAM_ALLOWED_IDS", "").strip()
    if allowed_env:
        existing_allowed = [str(x).strip() for x in (cfg.get("allowed_chat_ids") or []) if str(x).strip()]
        for part in allowed_env.split(","):
            pid = part.strip()
            if pid and pid not in existing_allowed:
                existing_allowed.append(pid)
        cfg["allowed_chat_ids"] = existing_allowed

    cfg.setdefault("check_interval_minutes", 30)
    cfg["inbox_check_minutes"] = int(os.environ.get("INBOX_CHECK_MINUTES") or 7)
    cfg["enabled_auto_playwright_sync"] = True

    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def backup_changed_files_once() -> None:
    if not (HF_TOKEN and HF_DATA_REPO):
        return
    try:
        from huggingface_hub import CommitOperationAdd, HfApi

        api = HfApi(token=HF_TOKEN)
        candidates: list[tuple[Path, str]] = []
        for fname in TRACKED_DATA_FILES:
            p = DATA_DIR / fname
            if p.exists() and p.is_file():
                candidates.append((p, fname))

        uploads_dir = DATA_DIR / "uploads"
        if uploads_dir.exists():
            for up in uploads_dir.rglob("*"):
                if up.is_file():
                    rel = up.relative_to(DATA_DIR).as_posix()
                    candidates.append((up, rel))

        global _LAST_WA_AUTH_MANIFEST_HASH, _LAST_WA_AUTH_BACKUP_TS
        wa_auth_dir = DATA_DIR / "wa_auth"
        if wa_auth_dir.exists() and any(wa_auth_dir.rglob("*")):
            now_ts = time.time()
            cur_manifest = _wa_auth_manifest_hash(wa_auth_dir)
            if cur_manifest != _LAST_WA_AUTH_MANIFEST_HASH and (now_ts - _LAST_WA_AUTH_BACKUP_TS >= 1800):
                tar_p = DATA_DIR / "wa_auth.tar.gz"
                try:
                    with tarfile.open(tar_p, "w:gz") as tf:
                        tf.add(wa_auth_dir, arcname="wa_auth")
                    candidates.append((tar_p, "wa_auth.tar.gz"))
                    _LAST_WA_AUTH_MANIFEST_HASH = cur_manifest
                    _LAST_WA_AUTH_BACKUP_TS = now_ts
                except Exception as exc:
                    print(f"[HF] wa_auth archive warning: {exc}")

        changed: list[tuple[Path, str, str]] = []
        for local_p, remote_p in candidates:
            try:
                digest = _file_sha256(local_p)
            except OSError:
                continue
            if _LAST_HASHES.get(remote_p) == digest:
                continue
            changed.append((local_p, remote_p, digest))

        if changed:
            ops = [
                CommitOperationAdd(path_in_repo=remote_p, path_or_fileobj=str(local_p))
                for local_p, remote_p, _ in changed
            ]
            api.create_commit(
                repo_id=HF_DATA_REPO,
                repo_type="dataset",
                operations=ops,
                commit_message=f"Auto-backup {len(changed)} file(s)",
            )
            for _, remote_p, digest in changed:
                _LAST_HASHES[remote_p] = digest
            print(f"[HF] Backed up {len(changed)} updated file(s) in 1 commit.")
    except Exception as exc:
        print(f"[HF] Auto-backup warning: {exc}")


def _backup_worker() -> None:
    # Seed initial hashes so we only upload on real changes
    for fname in TRACKED_DATA_FILES:
        p = DATA_DIR / fname
        if p.exists() and p.is_file():
            try:
                _LAST_HASHES[fname] = _file_sha256(p)
            except OSError:
                pass
    uploads_dir = DATA_DIR / "uploads"
    if uploads_dir.exists():
        for up in uploads_dir.rglob("*"):
            if up.is_file():
                try:
                    _LAST_HASHES[up.relative_to(DATA_DIR).as_posix()] = _file_sha256(up)
                except OSError:
                    pass
    global _LAST_WA_AUTH_MANIFEST_HASH, _LAST_WA_AUTH_BACKUP_TS
    wa_auth_dir = DATA_DIR / "wa_auth"
    if wa_auth_dir.exists() and any(wa_auth_dir.rglob("*")):
        _LAST_WA_AUTH_MANIFEST_HASH = _wa_auth_manifest_hash(wa_auth_dir)
        _LAST_WA_AUTH_BACKUP_TS = time.time()
    tar_p = DATA_DIR / "wa_auth.tar.gz"
    if tar_p.exists() and tar_p.is_file():
        try:
            _LAST_HASHES["wa_auth.tar.gz"] = _file_sha256(tar_p)
        except OSError:
            pass

    while not _STOP_EVENT.wait(BACKUP_INTERVAL_SEC):
        backup_changed_files_once()


def main() -> None:
    ensure_dirs()
    restore_core_files_fast()
    hydrate_config_from_env()
    init_db()
    threading.Thread(target=restore_uploads_background, daemon=True).start()

    if DEFAULT_STORAGE_STATE.exists():
        if is_playwright_installed():
            print("[Cloud] Importing cross-platform Dilmun ERP session into Linux Chromium...")
            try:
                imp = import_storage_state(DEFAULT_STORAGE_STATE, headless=True)
                print(
                    f"[Cloud] Session import: ok={imp.get('ok')} "
                    f"wa={imp.get('whatsapp_connected')} dms={imp.get('dms_connected')} "
                    f"cookies={imp.get('cookies_imported', 0)}"
                )
            except Exception as exc:
                print(f"[Cloud] Session import warning: {exc}")
        else:
            print("[Cloud] Pure-HTTP Dilmun ERP session ready (0 MB browser mode).")

    backup_thread = threading.Thread(target=_backup_worker, daemon=True)
    backup_thread.start()

    port = str(os.environ.get("PORT") or "7860").strip()
    web_cmd = [sys.executable, "-u", str(ROOT / "app.py"), "--host", "0.0.0.0", "--port", port, "--no-browser"]
    bot_cmd = [sys.executable, "-u", str(ROOT / "telegram_bot.py")]

    cmds: dict[str, list[str]] = {
        "web": web_cmd,
        "bot": bot_cmd,
    }
    wa_bridge_dir = ROOT / "wa_bridge"
    wa_node = shutil.which("node")
    if wa_node and (wa_bridge_dir / "node_modules" / "@whiskeysockets" / "baileys").exists():
        cmds["wa_bridge"] = [wa_node, str(wa_bridge_dir / "server.mjs")]
        print("[Cloud] Starting lightweight Baileys WhatsApp Web Bridge (port 8766)...")
    else:
        print("[Cloud] wa_bridge node_modules not installed — skipping bridge.")

    procs: dict[str, subprocess.Popen[Any]] = {}
    for name, cmd in cmds.items():
        cwd = str(wa_bridge_dir) if name == "wa_bridge" else str(ROOT)
        procs[name] = subprocess.Popen(cmd, cwd=cwd)

    def _shutdown(signum: int, _frame: Any) -> None:
        print(f"[HF] Signal {signum} received — shutting down & flushing backup...")
        _STOP_EVENT.set()
        for proc in procs.values():
            if proc.poll() is None:
                proc.terminate()
        backup_changed_files_once()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    print("[HF] 1991 Laundry Cloud Supervisor active (Web + Telegram AI Agent + WA Bridge).")
    while not _STOP_EVENT.is_set():
        for name, cmd in cmds.items():
            if procs[name].poll() is not None:
                print(f"[HF] Process '{name}' exited with code {procs[name].returncode}; restarting in 3s...")
                time.sleep(3)
                cwd = str(wa_bridge_dir) if name == "wa_bridge" else str(ROOT)
                procs[name] = subprocess.Popen(cmd, cwd=cwd)
        time.sleep(5)


if __name__ == "__main__":
    main()
