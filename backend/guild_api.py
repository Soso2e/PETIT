"""Discord Guild mode (D3): per-guild SQLite, DeepSeek-only chat, and budget.

Strict isolation guarantees:
- Guild data lives in ``storage/guilds/<guild_id>.db`` (never ``storage/app.db``).
- Guild mode runs with ``guild_mode()`` active in ``request_context``, which
  causes any attempt to access owner DB (``backend.db``), owner Tool Registry
  (``backend.tools.registry``), PETIT Home (``backend.petit_home``), or owner
  Brain / CLI (``backend.brain_priority``) to fail immediately.
- Brain is DeepSeek only. Unconfigured guilds make 0 DeepSeek calls.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from . import config, discord_api, discord_reminders, lmstudio_client, request_context, setup_store
from .petit_prompt import CORE_SYSTEM_PROMPT

router = APIRouter()
log = logging.getLogger(__name__)

GUILD_ID_RE = re.compile(r"^[0-9]{1,40}$")
MANAGE_GUILD_BIT = 0x20  # Discord permission flag: MANAGE_GUILD (1 << 5)

UNSET_GUIDE = (
    "このサーバーではまだプティのサーバー設定が行われていません。"
    "サーバーの管理者が `/petit setup` を実行すると使えるようになります。"
)
BUDGET_EXCEEDED_REPLY = "今日はここまでです。1日の利用上限に達したため、明日また話しかけてください。"
RATE_LIMITED_REPLY = "今日はここまでです。短時間に集中しているため、少し時間を置いてから話しかけてください。"

DEFAULT_TIMEZONE = "Asia/Tokyo"
DEFAULT_DAILY_CALL_LIMIT = 50
DEFAULT_DAILY_TOKEN_LIMIT = 60000
DEFAULT_USER_HOURLY_LIMIT = 15
HISTORY_LIMIT = 6
HISTORY_MAX_CHARS = 4000
MAX_REPLY_TOKENS = 800
GUILD_ARCHIVE_SEARCH_LIMIT = 5

GUILD_SEARCH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "search_guild_archive",
        "description": (
            "このサーバー内のDiscord過去ログ（アーカイブ）を単語・キーワードで類似検索し、"
            "マッチ度上位5件のチャット文章を全文取得する。サーバー内の情報・過去の会話・決定事項を調べる際に使う。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "検索したい単語やキーワード（スペース区切りで複数指定可）",
                }
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}

GUILD_CREATE_REMINDER_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "create_discord_reminder",
        "description": (
            "このDiscordチャンネル宛に指定日時でリマインダーを登録する（即時登録）。"
            "日付のみ（例: 2026-12-01）で時刻が省略された場合は朝09:00として登録される。"
            "メンション先 mention_target は指定がなければ 'user'（本人）、全員・everyone指定時は 'everyone' を使う。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "リマインドする内容・件名（例: 定例MTG、提出期限）",
                },
                "trigger_at": {
                    "type": "string",
                    "description": "通知日時。YYYY-MM-DD（09:00扱い）または ISO 8601 日時（例: 2026-12-01T15:00:00+09:00）。",
                },
                "delay_minutes": {
                    "type": "integer",
                    "description": "現在から何分後に通知するか（相対指定用）。trigger_atと同時指定しない。",
                    "minimum": 1,
                },
                "message": {
                    "type": "string",
                    "description": "通知本文。省略時はtitleが使われる。",
                },
                "mention_target": {
                    "type": "string",
                    "enum": ["user", "everyone"],
                    "default": "user",
                    "description": "通知時のメンション先。指定がなければ 'user'（本人）。全員宛なら 'everyone'。",
                },
            },
            "required": ["title"],
            "additionalProperties": False,
        },
    },
}

GUILD_LIST_REMINDERS_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "list_discord_reminders",
        "description": "このサーバーまたは現在のチャンネルに登録済みのリマインダー一覧を取得する。",
        "parameters": {
            "type": "object",
            "properties": {
                "channel_only": {
                    "type": "boolean",
                    "default": True,
                    "description": "Trueなら現在のチャンネルのみ、Falseならサーバー全体を取得。",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
            },
            "additionalProperties": False,
        },
    },
}

GUILD_CANCEL_REMINDER_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "cancel_discord_reminder",
        "description": "登録済みのリマインダーをキャンセルする（自分が登録したもののみ）。",
        "parameters": {
            "type": "object",
            "properties": {
                "reminder_id": {"type": "integer", "description": "キャンセルするリマインダーID"},
            },
            "required": ["reminder_id"],
            "additionalProperties": False,
        },
    },
}

GUILD_COMMAND_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "petit_command",
        "description": (
            "Discordの `/petit` スラッシュコマンド相当の操作をチャットから実行する統一ツール。"
            "利用できるコマンド: "
            "me_get（自分の情報確認）, me_update（自分の情報更新: display_name/role_note/memo）, "
            "forget_me（自分の記録を全消去）, "
            "channel_list（メンションなし応答チャンネル一覧）, "
            "channel_add / channel_remove（メンションなし応答チャンネルの追加・解除。サーバー管理権限が必要。channel_id省略時は現在のチャンネル）, "
            "archive_list（保存対象チャンネルと毎朝同期設定の確認）, "
            "archive_register / archive_unregister（保存対象チャンネルの追加・解除。サーバー管理権限が必要。channel_id省略時は現在のチャンネル）, "
            "archive_schedule（毎朝同期の時刻・ON/OFF設定。サーバー管理権限が必要。time=HH:MM, enabled=true/false）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "enum": [
                        "me_get",
                        "me_update",
                        "forget_me",
                        "channel_list",
                        "channel_add",
                        "channel_remove",
                        "archive_list",
                        "archive_register",
                        "archive_unregister",
                        "archive_schedule",
                    ],
                },
                "channel_id": {"type": "string", "description": "対象チャンネルID（省略時は現在のチャンネル）"},
                "display_name": {"type": "string", "description": "me_update時の表示名"},
                "role_note": {"type": "string", "description": "me_update時の役割メモ"},
                "memo": {"type": "string", "description": "me_update時の自由メモ"},
                "time": {"type": "string", "description": "archive_schedule時の時刻（HH:MM）"},
                "enabled": {"type": "boolean", "description": "archive_schedule時のON/OFF"},
            },
            "required": ["command"],
        },
    },
}

GUILD_TOOLS: list[dict[str, Any]] = [
    GUILD_SEARCH_TOOL,
    GUILD_CREATE_REMINDER_TOOL,
    GUILD_LIST_REMINDERS_TOOL,
    GUILD_CANCEL_REMINDER_TOOL,
    GUILD_COMMAND_TOOL,
]

GUILD_SYSTEM_PROMPT = (
    CORE_SYSTEM_PROMPT
    + "\n\n【Discord サーバー（Guild）モードの原則】\n"
    "- いまはサーバー共有のアシスタント（Guild モード）として話しています。\n"
    "- このサーバーのアーカイブ過去ログ、直近の会話履歴、登録されたメンバー情報だけを使って答えてください。\n"
    "- サーバー内の出来事・仕様・過去の発言について質問された場合は、まず `search_guild_archive` を呼んで単語検索を行ってください。\n"
    "- 検索結果が空、または質問に答えられる情報が含まれていない場合は、推測や創作をせず「Discordの中に引っかかる情報がありませんでした。」と正直に答えてください。\n"
    "- チャンネルへのリマインダー登録・確認・キャンセルを頼まれた場合は、`create_discord_reminder` / `list_discord_reminders` / `cancel_discord_reminder` を使ってください。日付のみで時刻の指定がない場合は朝09:00として登録されます。メンション先は指定がなければ `user`（本人）、全員宛なら `everyone` を指定してください。\n"
    "- `/petit me` / `forget-me` / `channel` / `archive list・register・unregister・schedule` 相当の操作を頼まれた場合は `petit_command` を使ってください。権限不足のエラーが返ったらそのまま理由を伝えてください。\n"
    "- `setup` / `reset` / `archive init` / `archive sync`（過去ログ一括取得）/ `digest` / `admin` はチャットから直接実行できないため、対応するスラッシュコマンドを案内してください。\n"
    "- PETIT の持ち主（owner）の個人データ・予定・タスク・記憶・開発環境には一切アクセスできません。\n"
    "- 簡潔で親しみやすい日本語で答えてください。\n"
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id            TEXT PRIMARY KEY,
    enabled             INTEGER NOT NULL DEFAULT 1,
    timezone            TEXT NOT NULL DEFAULT 'Asia/Tokyo',
    allowed_channels    TEXT NOT NULL DEFAULT '',
    no_mention_channels TEXT NOT NULL DEFAULT '',
    reminder_channel_id TEXT,
    daily_call_limit    INTEGER NOT NULL DEFAULT 50,
    daily_token_limit   INTEGER NOT NULL DEFAULT 60000,
    user_hourly_limit   INTEGER NOT NULL DEFAULT 15,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS guild_members (
    user_id      TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    role_note    TEXT NOT NULL DEFAULT '',
    memo         TEXT NOT NULL DEFAULT '',
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS guild_conversations (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id       TEXT NOT NULL UNIQUE,
    channel_id     TEXT NOT NULL,
    author_id      TEXT NOT NULL,
    user_text      TEXT NOT NULL,
    assistant_text TEXT NOT NULL,
    prompt_tokens  INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens   INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_guild_conv_channel ON guild_conversations(channel_id, id);
CREATE INDEX IF NOT EXISTS idx_guild_conv_author ON guild_conversations(author_id, id);

CREATE TABLE IF NOT EXISTS guild_usage_log (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id          TEXT NOT NULL UNIQUE,
    user_id           TEXT NOT NULL,
    day_key           TEXT NOT NULL,
    created_ts        REAL NOT NULL,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_guild_usage_day ON guild_usage_log(day_key);
CREATE INDEX IF NOT EXISTS idx_guild_usage_user_ts ON guild_usage_log(user_id, created_ts);
""" + discord_reminders.GUILD_REMINDER_SCHEMA


def guilds_dir() -> Path:
    return config.STORAGE_DIR / "guilds"


def db_path(guild_id: str) -> Path:
    if not isinstance(guild_id, str) or not GUILD_ID_RE.match(guild_id):
        raise HTTPException(400, "guild_id が不正です。")
    base = guilds_dir().resolve()
    target = (base / f"{guild_id}.db").resolve()
    if target.parent != base:
        raise HTTPException(400, "guild_id が不正です。")
    return target


def is_configured(guild_id: str) -> bool:
    path = db_path(guild_id)
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path, timeout=5.0)) as conn:
        conn.row_factory = sqlite3.Row
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='guild_settings'").fetchone():
            return False
        row = conn.execute("SELECT enabled FROM guild_settings WHERE guild_id=?", (guild_id,)).fetchone()
        return bool(row and row["enabled"])


def _connect(guild_id: str, *, create: bool = False) -> sqlite3.Connection:
    path = db_path(guild_id)
    if not create and not path.is_file():
        raise FileNotFoundError(guild_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    if create:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
    else:
        try:
            conn.execute("ALTER TABLE guild_settings ADD COLUMN no_mention_channels TEXT NOT NULL DEFAULT ''")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # already migrated
    return conn


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _valid_timezone(tz_name: str) -> str:
    name = (tz_name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        raise HTTPException(400, f"タイムゾーンが不正です: {name}") from None
    return name


def _day_key(tz_name: str) -> str:
    try:
        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001
        tz = timezone.utc
    return datetime.now(tz).strftime("%Y-%m-%d")


def _has_manage_guild(*, manage_guild: bool, permissions: int | None) -> bool:
    return bool(manage_guild or (permissions is not None and (permissions & MANAGE_GUILD_BIT)))


def _require_manage_guild(*, manage_guild: bool, permissions: int | None) -> None:
    if not _has_manage_guild(manage_guild=manage_guild, permissions=permissions):
        raise HTTPException(403, "この操作にはサーバーの「サーバー管理（Manage Server）」権限が必要です。")


def _require_guild_mode() -> None:
    """Setup / profile / chat need Guild mode on; reset and forget-me always work (#504)."""
    if not discord_api.guild_mode_enabled():
        raise HTTPException(403, discord_api.PRIVATE_NOTE)


def _deepseek_target() -> dict[str, Any]:
    """Build DeepSeek target without touching brain_priority or owner Brain."""
    data = setup_store.load()
    key = data.get("secrets", {}).get(
        "deepseek_key",
        os.getenv("PETIT_DEEPSEEK_API_KEY", os.getenv("DEEPSEEK_API_KEY", "")),
    )
    model = data.get("deepseek_model") or "deepseek-chat"
    return {
        "provider": "deepseek",
        "profile": "guild_deepseek",
        "label": "DeepSeek",
        "external": True,
        "model": model,
        "base_url": "https://api.deepseek.com",
        "api_key": key,
        "configured": bool(key),
        "timeout_seconds": 60,
    }


def _redact_secrets(text: str, api_key: str) -> str:
    cleaned = str(text or "")
    if api_key and len(api_key) >= 4:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    for env_key in ("PETIT_DEEPSEEK_API_KEY", "DEEPSEEK_API_KEY", "PETIT_DISCORD_SERVICE_TOKEN"):
        secret_val = os.getenv(env_key, "")
        if secret_val and len(secret_val) >= 4:
            cleaned = cleaned.replace(secret_val, "[REDACTED]")
    return cleaned


def _search_guild_archive(guild_id: str, query: str) -> dict[str, Any]:
    """Search only the caller guild's Discord archive and return top 5 full-text matches."""
    if not request_context.is_guild_mode() or request_context.current_guild_id() != str(guild_id):
        raise lmstudio_client.LMStudioError("Guild 境界が一致しないため検索できません。")
    from .tools.discord_search import get_searcher

    searcher = get_searcher(zone=f"guild_{guild_id}")
    if searcher is None:
        return {"query": query, "count": 0, "matches": [], "note": "このサーバーのアーカイブはまだありません。"}

    raw_matches = searcher.search(query, limit=GUILD_ARCHIVE_SEARCH_LIMIT, guild_id=str(guild_id))
    matches = []
    for m in raw_matches:
        attachments_info = [
            {
                "filename": a.get("filename"),
                "extracted_text": a.get("extracted_text"),
            }
            for a in m.get("attachments", [])
            if a.get("filename") or a.get("extracted_text")
        ]
        matches.append(
            {
                "message_id": m.get("message_id"),
                "channel_name": m.get("channel_name"),
                "thread_name": m.get("thread_name"),
                "author_name": m.get("author_name"),
                "content": m.get("content"),
                "created_at": m.get("created_at"),
                "discord_url": m.get("discord_url"),
                "score": m.get("search_score"),
                "attachments": attachments_info,
            }
        )
    return {"query": query, "count": len(matches), "matches": matches}


def _extract_usage(usage_raw: dict[str, Any], messages: list[dict[str, Any]], reply: str) -> dict[str, int]:
    prompt_tokens = int(usage_raw.get("prompt_tokens") or 0)
    completion_tokens = int(usage_raw.get("completion_tokens") or 0)
    total_tokens = int(usage_raw.get("total_tokens") or (prompt_tokens + completion_tokens))
    if total_tokens <= 0:
        msg_chars = sum(len(str(m.get("content") or "")) for m in messages)
        total_tokens = max(1, (msg_chars + len(reply)) // 2)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }


def _execute_guild_command(
    parsed_args: dict[str, Any],
    *,
    guild_id: str,
    channel_id: str | None,
    author_id: str | None,
    manage_guild: bool,
    permissions: int | None,
) -> dict[str, Any]:
    cmd = str(parsed_args.get("command") or "").strip().lower()
    target_ch = str(parsed_args.get("channel_id") or channel_id or "").strip()
    has_perm = _has_manage_guild(manage_guild=manage_guild, permissions=permissions)

    if cmd == "me_get":
        if not author_id:
            return {"ok": False, "error": "発信者を特定できませんでした。"}
        with closing(_connect(guild_id)) as conn:
            row = conn.execute(
                "SELECT user_id, display_name, role_note, memo, updated_at FROM guild_members WHERE user_id=?",
                (author_id,),
            ).fetchone()
        if not row:
            return {"ok": True, "profile": None, "message": "このサーバーにはまだあなたのプロフィールは登録されていません。"}
        return {"ok": True, "profile": dict(row)}

    if cmd == "me_update":
        if not author_id:
            return {"ok": False, "error": "発信者を特定できませんでした。"}
        now = _now_iso()
        with closing(_connect(guild_id)) as conn, conn:
            existing = conn.execute(
                "SELECT display_name, role_note, memo FROM guild_members WHERE user_id=?",
                (author_id,),
            ).fetchone()
            cur_name = str(existing["display_name"] or "") if existing else ""
            cur_role = str(existing["role_note"] or "") if existing else ""
            cur_memo = str(existing["memo"] or "") if existing else ""
            new_name = str(parsed_args["display_name"]).strip()[:120] if "display_name" in parsed_args else cur_name
            new_role = str(parsed_args["role_note"]).strip()[:300] if "role_note" in parsed_args else cur_role
            new_memo = str(parsed_args["memo"]).strip()[:1000] if "memo" in parsed_args else cur_memo
            conn.execute(
                "INSERT INTO guild_members(user_id,display_name,role_note,memo,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET display_name=excluded.display_name,"
                "role_note=excluded.role_note,memo=excluded.memo,updated_at=excluded.updated_at",
                (author_id, new_name, new_role, new_memo, now),
            )
        return {
            "ok": True,
            "profile": {"user_id": author_id, "display_name": new_name, "role_note": new_role, "memo": new_memo},
            "message": "このサーバー内のあなたのプロフィールを更新しました。",
        }

    if cmd == "forget_me":
        if not author_id:
            return {"ok": False, "error": "発信者を特定できませんでした。"}
        with closing(_connect(guild_id)) as conn, conn:
            conn.execute("DELETE FROM guild_members WHERE user_id=?", (author_id,))
            conn.execute("DELETE FROM guild_conversations WHERE author_id=?", (author_id,))
        return {"ok": True, "message": "このサーバーに保存されたあなたの記録をすべて消去しました。"}

    if cmd == "channel_list":
        with closing(_connect(guild_id)) as conn:
            row = conn.execute(
                "SELECT no_mention_channels FROM guild_settings WHERE guild_id=?",
                (guild_id,),
            ).fetchone()
        current = [c.strip() for c in ((row["no_mention_channels"] if row else "") or "").split(",") if c.strip()]
        return {"ok": True, "no_mention_channel_ids": current}

    if cmd in {"channel_add", "channel_remove"}:
        if not has_perm:
            return {"ok": False, "error": "この操作にはサーバーの「サーバー管理（Manage Server）」権限が必要です。"}
        if not target_ch or not target_ch.isdigit():
            return {"ok": False, "error": "有効なチャンネルIDを指定してください。"}
        with closing(_connect(guild_id)) as conn, conn:
            row = conn.execute(
                "SELECT no_mention_channels FROM guild_settings WHERE guild_id=?",
                (guild_id,),
            ).fetchone()
            if not row:
                return {"ok": False, "error": UNSET_GUIDE}
            current = [c.strip() for c in (row["no_mention_channels"] or "").split(",") if c.strip()]
            if cmd == "channel_add":
                if target_ch not in current:
                    current.append(target_ch)
                msg = f"<#{target_ch}> をメンションなし返答チャンネルに追加しました（最大5分で反映されます）。"
            else:
                current = [c for c in current if c != target_ch]
                msg = f"<#{target_ch}> をメンションなし返答チャンネルから解除しました。"
            conn.execute(
                "UPDATE guild_settings SET no_mention_channels=?, updated_at=? WHERE guild_id=?",
                (",".join(dict.fromkeys(current)), _now_iso(), guild_id),
            )
        return {"ok": True, "no_mention_channel_ids": current, "message": msg}

    if cmd in {"archive_list", "archive_register", "archive_unregister", "archive_schedule"}:
        from . import archive_api
        from .discord_archive.allowlist import (
            allowlist_path,
            get_sync_configs,
            read_state,
            set_registrations,
            set_sync_config,
            validate_sync_time,
        )

        archive_dir = archive_api.get_archive_dir()
        target_zone = archive_api.resolve_zone(guild_id, None, author_id or "")

        if cmd == "archive_list":
            state = read_state(allowlist_path(archive_dir, target_zone), target_zone)
            changes = state.get("guilds", {}).get(guild_id, {})
            channels = (
                sorted(str(c) for c, enabled in changes.items() if enabled)
                if isinstance(changes, dict)
                else []
            )
            cfg = get_sync_configs(archive_dir, target_zone).get(guild_id) or {"enabled": False, "sync_time": "05:00"}
            return {"ok": True, "channels": channels, "sync_config": cfg}

        if not has_perm:
            return {"ok": False, "error": "アーカイブ設定の変更にはサーバーの「サーバー管理（Manage Server）」権限が必要です。"}

        if cmd in {"archive_register", "archive_unregister"}:
            if not target_ch or not target_ch.isdigit():
                return {"ok": False, "error": "有効なチャンネルIDを指定してください。"}
            enable = cmd == "archive_register"
            set_registrations(archive_dir, target_zone, guild_id, [target_ch], enable)
            verb = "追加" if enable else "除外"
            return {"ok": True, "message": f"<#{target_ch}> を保存対象チャンネルから{verb}しました。" if not enable else f"<#{target_ch}> を保存対象チャンネルに{verb}しました。"}

        # archive_schedule
        sync_time = str(parsed_args.get("time") or "05:00").strip()
        try:
            sync_time = validate_sync_time(sync_time)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        enabled = bool(parsed_args.get("enabled", True))
        cfg = set_sync_config(archive_dir, target_zone, guild_id, enabled=enabled, sync_time=sync_time)
        state_str = f"有効（毎日 {cfg['sync_time']}）" if cfg["enabled"] else "無効"
        return {"ok": True, "sync_config": cfg, "message": f"毎朝定期同期の設定を更新しました: {state_str}"}

    return {"ok": False, "error": f"未対応のコマンドです: {cmd}"}


def _execute_guild_tool(
    name: str,
    parsed_args: dict[str, Any],
    *,
    guild_id: str,
    channel_id: str | None,
    author_id: str | None,
    tz_name: str,
    manage_guild: bool = False,
    permissions: int | None = None,
) -> dict[str, Any]:
    if not request_context.is_guild_mode() or request_context.current_guild_id() != str(guild_id):
        raise lmstudio_client.LMStudioError("Guild 境界が一致しないため操作できません。")
    if name == "search_guild_archive":
        query = str(parsed_args.get("query") or "").strip()
        return _search_guild_archive(guild_id, query) if query else {"query": "", "count": 0, "matches": []}

    if name == "petit_command":
        return _execute_guild_command(
            parsed_args,
            guild_id=guild_id,
            channel_id=channel_id,
            author_id=author_id,
            manage_guild=manage_guild,
            permissions=permissions,
        )

    if name == "create_discord_reminder":
        if not channel_id or not author_id:
            return {"created": False, "error": "チャンネルまたは発信者を特定できませんでした。"}
        try:
            with closing(_connect(guild_id)) as conn, conn:
                item = discord_reminders.create_guild_reminder(
                    conn,
                    channel_id=channel_id,
                    author_id=author_id,
                    title=str(parsed_args.get("title") or ""),
                    trigger_at=parsed_args.get("trigger_at"),
                    delay_minutes=parsed_args.get("delay_minutes"),
                    message=parsed_args.get("message"),
                    mention_target=str(parsed_args.get("mention_target") or "user"),
                    tz_name=tz_name,
                )
        except ValueError as exc:
            return {"created": False, "error": str(exc)}
        mention_label = "@everyone" if item["mention_target"] == "everyone" else f"<@{item['author_id']}>"
        return {
            "created": True,
            "reminder": item,
            "message": f"{item['trigger_at_local']} にこのチャンネル（<#{channel_id}>）へ {mention_label} 宛で『{item['title']}』をリマインドします。",
        }

    if name == "list_discord_reminders":
        channel_only = bool(parsed_args.get("channel_only", True))
        limit = int(parsed_args.get("limit") or 20)
        with closing(_connect(guild_id)) as conn:
            items = discord_reminders.list_guild_reminders(
                conn,
                channel_id=channel_id if channel_only else None,
                limit=limit,
                tz_name=tz_name,
            )
        return {"count": len(items), "items": items}

    if name == "cancel_discord_reminder":
        if not author_id:
            return {"cancelled": False, "error": "発信者を特定できませんでした。"}
        try:
            reminder_id = int(parsed_args.get("reminder_id"))
            with closing(_connect(guild_id)) as conn, conn:
                item = discord_reminders.cancel_guild_reminder(
                    conn,
                    reminder_id,
                    author_id=author_id,
                    channel_id=channel_id,
                )
        except (TypeError, ValueError) as exc:
            return {"cancelled": False, "error": str(exc)}
        return {"cancelled": True, "reminder": item}

    raise lmstudio_client.LMStudioError(f"Guild モードでは {name} の呼び出しは許可されていません。")


def call_deepseek(
    messages: list[dict[str, Any]],
    *,
    guild_id: str | None = None,
    channel_id: str | None = None,
    author_id: str | None = None,
    tz_name: str = DEFAULT_TIMEZONE,
    manage_guild: bool = False,
    permissions: int | None = None,
) -> tuple[str, dict[str, int]]:
    """Call DeepSeek for Guild mode with 2-step tools. Never calls CLI or owner Brain."""
    if not request_context.is_guild_mode():
        raise RuntimeError("guild_deepseek_requires_guild_mode")
    target = _deepseek_target()
    api_key = str(target.get("api_key") or "")
    if not target["configured"]:
        raise lmstudio_client.LMStudioError("DeepSeek APIキーが設定されていないため、いまは返答できません。")

    tools = GUILD_TOOLS if guild_id else None
    working_messages: list[dict[str, Any]] = list(messages)
    total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def _invoke(msgs: list[dict[str, Any]], *, allow_tools: list[dict[str, Any]] | None) -> tuple[dict[str, Any], dict[str, int]]:
        try:
            with lmstudio_client.observe_turn() as metrics:
                resp = lmstudio_client.chat_completion(
                    msgs,
                    tools=allow_tools,
                    temperature=0.3,
                    max_tokens=MAX_REPLY_TOKENS,
                    route="guild",
                    target_override=target,
                )
                usage_list = (metrics or {}).get("usage") or []
                usage_raw = usage_list[-1] if usage_list else {}
        except Exception as exc:  # noqa: BLE001
            safe_msg = _redact_secrets(str(exc), api_key)
            log.warning("guild deepseek call failed: %s", type(exc).__name__)
            raise lmstudio_client.LMStudioError(safe_msg) from None
        step_reply = str(resp.get("content") or "").strip()
        return resp, _extract_usage(usage_raw, msgs, step_reply)

    response, u1 = _invoke(working_messages, allow_tools=tools)
    for k in total_usage:
        total_usage[k] += u1[k]

    tool_calls = response.get("tool_calls") or []
    if tool_calls:
        if not guild_id:
            raise lmstudio_client.LMStudioError("Guild モードでは Tool 呼び出しは許可されていません。")
        working_messages.append({
            "role": "assistant",
            "content": response.get("content") or "",
            "tool_calls": tool_calls,
        })
        for tc in tool_calls:
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "")
            raw_args = fn.get("arguments") or "{}"
            try:
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except (TypeError, ValueError):
                parsed_args = {}
            tool_result = _execute_guild_tool(
                name,
                parsed_args,
                guild_id=guild_id,
                channel_id=channel_id,
                author_id=author_id,
                tz_name=tz_name,
                manage_guild=manage_guild,
                permissions=permissions,
            )
            working_messages.append({
                "role": "tool",
                "tool_call_id": tc.get("id") or f"{name}_0",
                "content": json.dumps(tool_result, ensure_ascii=False),
            })

        response, u2 = _invoke(working_messages, allow_tools=None)
        for k in total_usage:
            total_usage[k] += u2[k]
        if response.get("tool_calls"):
            raise lmstudio_client.LMStudioError("Guild モードでは追加の Tool 呼び出しは許可されていません。")

    reply = _redact_secrets(str(response.get("content") or "").strip(), api_key)
    return reply, total_usage


class GuildSetupRequest(BaseModel):
    interaction_id: str = Field(default="0", min_length=1, max_length=40, pattern=r"^[0-9]+$")
    guild_id: str = Field(min_length=1, max_length=40, pattern=r"^[0-9]+$")
    author_id: str = Field(min_length=1, max_length=40, pattern=r"^[0-9]+$")
    manage_guild: bool = False
    permissions: int | None = None
    timezone: str = Field(default=DEFAULT_TIMEZONE, max_length=64)
    allowed_channels: list[str] = Field(default_factory=list, max_length=50)
    no_mention_channels: list[str] = Field(default_factory=list, max_length=50)
    reminder_channel_id: str | None = Field(default=None, max_length=40, pattern=r"^[0-9]+$")
    daily_call_limit: int = Field(default=DEFAULT_DAILY_CALL_LIMIT, ge=1, le=10000)
    daily_token_limit: int = Field(default=DEFAULT_DAILY_TOKEN_LIMIT, ge=100, le=10_000_000)
    user_hourly_limit: int = Field(default=DEFAULT_USER_HOURLY_LIMIT, ge=1, le=1000)


class GuildChannelRequest(BaseModel):
    interaction_id: str = Field(default="0", min_length=1, max_length=40, pattern=r"^[0-9]+$")
    guild_id: str = Field(min_length=1, max_length=40, pattern=r"^[0-9]+$")
    author_id: str = Field(min_length=1, max_length=40, pattern=r"^[0-9]+$")
    manage_guild: bool = False
    permissions: int | None = None
    action: str = Field(default="list", max_length=20)
    channel_id: str | None = Field(default=None, max_length=40, pattern=r"^[0-9]+$")


class GuildResetRequest(BaseModel):
    interaction_id: str = Field(default="0", min_length=1, max_length=40, pattern=r"^[0-9]+$")
    guild_id: str = Field(min_length=1, max_length=40, pattern=r"^[0-9]+$")
    author_id: str = Field(min_length=1, max_length=40, pattern=r"^[0-9]+$")
    manage_guild: bool = False
    permissions: int | None = None


class GuildMemberRequest(BaseModel):
    interaction_id: str = Field(default="0", min_length=1, max_length=40, pattern=r"^[0-9]+$")
    guild_id: str = Field(min_length=1, max_length=40, pattern=r"^[0-9]+$")
    author_id: str = Field(min_length=1, max_length=40, pattern=r"^[0-9]+$")
    display_name: str = Field(default="", max_length=120)
    role_note: str = Field(default="", max_length=300)
    memo: str = Field(default="", max_length=1000)


class GuildMessageRequest(BaseModel):
    event_id: str = Field(min_length=1, max_length=40, pattern=r"^[0-9]+$")
    guild_id: str = Field(min_length=1, max_length=40, pattern=r"^[0-9]+$")
    channel_id: str = Field(min_length=1, max_length=40, pattern=r"^[0-9]+$")
    author_id: str = Field(min_length=1, max_length=40, pattern=r"^[0-9]+$")
    display_name: str = Field(default="", max_length=120)
    message: str = Field(min_length=1, max_length=20000)
    channel_context: str = Field(default="", max_length=8000)
    manage_guild: bool = False
    permissions: int | None = None


@router.post("/api/guild/setup")
def setup_guild(body: GuildSetupRequest, authorization: str | None = Header(default=None)) -> dict:
    discord_api._authorize(authorization)
    _require_guild_mode()
    _require_manage_guild(manage_guild=body.manage_guild, permissions=body.permissions)
    tz_name = _valid_timezone(body.timezone)
    for ch in body.allowed_channels:
        if not GUILD_ID_RE.match(ch):
            raise HTTPException(400, "allowed_channels のチャンネルIDが不正です。")
    for ch in body.no_mention_channels:
        if not GUILD_ID_RE.match(ch):
            raise HTTPException(400, "no_mention_channels のチャンネルIDが不正です。")
    channels_csv = ",".join(dict.fromkeys(body.allowed_channels))
    no_mention_csv = ",".join(dict.fromkeys(body.no_mention_channels))
    now = _now_iso()
    with request_context.guild_mode(guild_id=body.guild_id):
        with closing(_connect(body.guild_id, create=True)) as conn, conn:
            conn.execute(
                "INSERT INTO guild_settings("
                "guild_id,enabled,timezone,allowed_channels,no_mention_channels,reminder_channel_id,"
                "daily_call_limit,daily_token_limit,user_hourly_limit,created_at,updated_at"
                ") VALUES(?,1,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(guild_id) DO UPDATE SET "
                "enabled=1,timezone=excluded.timezone,allowed_channels=excluded.allowed_channels,"
                "no_mention_channels=excluded.no_mention_channels,"
                "reminder_channel_id=excluded.reminder_channel_id,"
                "daily_call_limit=excluded.daily_call_limit,daily_token_limit=excluded.daily_token_limit,"
                "user_hourly_limit=excluded.user_hourly_limit,updated_at=excluded.updated_at",
                (
                    body.guild_id,
                    tz_name,
                    channels_csv,
                    no_mention_csv,
                    body.reminder_channel_id,
                    body.daily_call_limit,
                    body.daily_token_limit,
                    body.user_hourly_limit,
                    now,
                    now,
                ),
            )
    reply = (
        f"このサーバーでプティの Guild モードを有効にしました（タイムゾーン: {tz_name}、"
        f"1日上限: {body.daily_call_limit}回 / {body.daily_token_limit}トークン）。"
    )
    return {
        "mode": "guild",
        "status": "completed",
        "guild_id": body.guild_id,
        "enabled": True,
        "reply": reply,
    }


@router.post("/api/guild/reset")
def reset_guild(body: GuildResetRequest, authorization: str | None = Header(default=None)) -> dict:
    discord_api._authorize(authorization)
    _require_manage_guild(manage_guild=body.manage_guild, permissions=body.permissions)
    with request_context.guild_mode(guild_id=body.guild_id):
        path = db_path(body.guild_id)
        for suffix in ("", "-wal", "-shm"):
            Path(str(path) + suffix).unlink(missing_ok=True)
    return {
        "mode": "guild",
        "status": "completed",
        "guild_id": body.guild_id,
        "enabled": False,
        "reply": "このサーバーのプティ設定と保存データをすべて削除しました。",
    }


@router.post("/api/guild/me")
def member_me(body: GuildMemberRequest, authorization: str | None = Header(default=None)) -> dict:
    discord_api._authorize(authorization)
    _require_guild_mode()
    with request_context.guild_mode(guild_id=body.guild_id):
        if not is_configured(body.guild_id):
            return {"mode": "guild", "status": "unconfigured", "reply": UNSET_GUIDE}
        now = _now_iso()
        with closing(_connect(body.guild_id)) as conn, conn:
            if body.display_name.strip() or body.role_note.strip() or body.memo.strip():
                existing = conn.execute(
                    "SELECT display_name,role_note,memo FROM guild_members WHERE user_id=?",
                    (body.author_id,),
                ).fetchone()
                name = body.display_name.strip() or (existing["display_name"] if existing else "")
                role = body.role_note.strip() or (existing["role_note"] if existing else "")
                memo = body.memo.strip() or (existing["memo"] if existing else "")
                conn.execute(
                    "INSERT INTO guild_members(user_id,display_name,role_note,memo,updated_at) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(user_id) DO UPDATE SET "
                    "display_name=excluded.display_name,role_note=excluded.role_note,memo=excluded.memo,updated_at=excluded.updated_at",
                    (body.author_id, name, role, memo, now),
                )
            member = conn.execute(
                "SELECT user_id,display_name,role_note,memo,updated_at FROM guild_members WHERE user_id=?",
                (body.author_id,),
            ).fetchone()
            recent = conn.execute(
                "SELECT user_text,assistant_text,created_at FROM guild_conversations "
                "WHERE author_id=? ORDER BY id DESC LIMIT 5",
                (body.author_id,),
            ).fetchall()
            conv_count = conn.execute(
                "SELECT COUNT(*) FROM guild_conversations WHERE author_id=?",
                (body.author_id,),
            ).fetchone()[0]

    lines: list[str] = []
    if member and (member["display_name"] or member["role_note"] or member["memo"]):
        if member["display_name"]:
            lines.append(f"・呼び名: {member['display_name']}")
        if member["role_note"]:
            lines.append(f"・担当: {member['role_note']}")
        if member["memo"]:
            lines.append(f"・メモ: {member['memo']}")
    if conv_count:
        lines.append(f"・このサーバーでの会話記録: {conv_count}件")
        for row in reversed(recent[:3]):
            lines.append(f"  - 「{row['user_text'][:60]}」")
    if not lines:
        reply = "このサーバーでは、あなたについてまだ何も記録していません。"
    else:
        reply = "このサーバーで覚えているあなたのこと:\n" + "\n".join(lines)
    return {
        "mode": "guild",
        "status": "completed",
        "profile": dict(member) if member else None,
        "conversation_count": conv_count,
        "reply": reply,
    }


@router.post("/api/guild/forget-me")
def forget_me(body: GuildMemberRequest, authorization: str | None = Header(default=None)) -> dict:
    discord_api._authorize(authorization)
    with request_context.guild_mode(guild_id=body.guild_id):
        path = db_path(body.guild_id)
        if not path.is_file():
            return {
                "mode": "guild",
                "status": "completed",
                "deleted": False,
                "reply": "このサーバーにあなたの記録はありません。",
            }
        with closing(_connect(body.guild_id)) as conn, conn:
            m_deleted = conn.execute("DELETE FROM guild_members WHERE user_id=?", (body.author_id,)).rowcount
            c_deleted = conn.execute("DELETE FROM guild_conversations WHERE author_id=?", (body.author_id,)).rowcount
        return {
            "mode": "guild",
            "status": "completed",
            "deleted": bool(m_deleted or c_deleted),
            "reply": "このサーバーに保存されていたあなたのプロフィールと会話記録をすべて消去しました。",
        }


def handle_mention(body: GuildMessageRequest) -> dict:
    """Process a guild mention strictly in Guild mode using only the guild's SQLite and DeepSeek."""
    with request_context.guild_mode(guild_id=body.guild_id):
        if not is_configured(body.guild_id):
            return {"mode": "guest", "status": "completed", "reply": discord_api.GUEST_GUIDE, "approvals": []}

        with closing(_connect(body.guild_id)) as conn:
            settings_row = conn.execute(
                "SELECT * FROM guild_settings WHERE guild_id=?", (body.guild_id,)
            ).fetchone()
            if not settings_row or not settings_row["enabled"]:
                return {"mode": "guest", "status": "completed", "reply": discord_api.GUEST_GUIDE, "approvals": []}

            # Idempotency: if this Discord event_id was already answered, return saved reply without calling DeepSeek.
            existing = conn.execute(
                "SELECT assistant_text FROM guild_conversations WHERE event_id=?",
                (body.event_id,),
            ).fetchone()
            if existing is not None:
                return {
                    "mode": "guild",
                    "status": "completed",
                    "reply": existing["assistant_text"],
                    "request_id": f"guild:{body.guild_id}:{body.event_id}",
                    "approvals": [],
                }

            allowed = [c.strip() for c in (settings_row["allowed_channels"] or "").split(",") if c.strip()]
            if allowed and body.channel_id not in allowed:
                return {
                    "mode": "guild",
                    "status": "ignored_channel",
                    "reply": "このチャンネルでは応答しない設定になっています。",
                    "approvals": [],
                }

            day_key = _day_key(settings_row["timezone"])
            now_ts = time.time()

            # Check server daily call/token budget
            day_usage = conn.execute(
                "SELECT COUNT(*) AS calls, COALESCE(SUM(total_tokens), 0) AS tokens "
                "FROM guild_usage_log WHERE day_key=?",
                (day_key,),
            ).fetchone()
            if (
                int(day_usage["calls"] or 0) >= int(settings_row["daily_call_limit"])
                or int(day_usage["tokens"] or 0) >= int(settings_row["daily_token_limit"])
            ):
                return {
                    "mode": "guild",
                    "status": "budget_exceeded",
                    "reply": BUDGET_EXCEEDED_REPLY,
                    "approvals": [],
                }

            # Check per-user hourly rate limit
            user_calls = conn.execute(
                "SELECT COUNT(*) AS calls FROM guild_usage_log WHERE user_id=? AND created_ts>=?",
                (body.author_id, now_ts - 3600.0),
            ).fetchone()
            if int(user_calls["calls"] or 0) >= int(settings_row["user_hourly_limit"]):
                return {
                    "mode": "guild",
                    "status": "rate_limited",
                    "reply": RATE_LIMITED_REPLY,
                    "approvals": [],
                }

            # Build guild-only context (member profiles + recent channel conversations in this guild DB)
            members = conn.execute(
                "SELECT user_id,display_name,role_note,memo FROM guild_members ORDER BY updated_at DESC LIMIT 20"
            ).fetchall()
            history_rows = conn.execute(
                "SELECT author_id,user_text,assistant_text FROM guild_conversations "
                "WHERE channel_id=? ORDER BY id DESC LIMIT ?",
                (body.channel_id, HISTORY_LIMIT),
            ).fetchall()

        messages: list[dict[str, str]] = [{"role": "system", "content": GUILD_SYSTEM_PROMPT}]
        if members:
            member_lines = []
            for m in members:
                label = m["display_name"] or f"user:{m['user_id']}"
                parts = [p for p in (m["role_note"], m["memo"]) if p]
                member_lines.append(f"- {label} (ID: {m['user_id']})" + (f": {' / '.join(parts)}" if parts else ""))
            messages.append({
                "role": "system",
                "content": "このサーバーのメンバー情報:\n" + "\n".join(member_lines),
            })

        budget_chars = HISTORY_MAX_CHARS
        history_msgs: list[dict[str, str]] = []
        for row in history_rows:
            a_text = str(row["assistant_text"] or "").strip()
            u_text = str(row["user_text"] or "").strip()
            if a_text and budget_chars > 0:
                clipped_a = a_text[-budget_chars:]
                history_msgs.append({"role": "assistant", "content": clipped_a})
                budget_chars -= len(clipped_a)
            if u_text and budget_chars > 0:
                clipped_u = u_text[-budget_chars:]
                history_msgs.append({"role": "user", "content": clipped_u})
                budget_chars -= len(clipped_u)
        messages.extend(reversed(history_msgs))

        tz_name = str(settings_row["timezone"] or DEFAULT_TIMEZONE)
        try:
            now_local = datetime.now(ZoneInfo(tz_name))
        except Exception:  # noqa: BLE001
            now_local = datetime.now(timezone.utc)
        weekday_ja = ["月", "火", "水", "木", "金", "土", "日"][now_local.weekday()]
        messages.append({
            "role": "user",
            "content": f"現在日時（参考メタデータ）: {now_local.isoformat(timespec='seconds')} ({weekday_ja}曜日, {tz_name})",
        })
        if body.channel_context.strip():
            messages.append({"role": "user", "content": body.channel_context.strip()})
        speaker_prefix = f"[{body.display_name.strip()}] " if body.display_name.strip() else ""
        messages.append({"role": "user", "content": f"{speaker_prefix}{body.message}"})

        try:
            reply, usage = call_deepseek(
                messages,
                guild_id=body.guild_id,
                channel_id=body.channel_id,
                author_id=body.author_id,
                tz_name=tz_name,
                manage_guild=body.manage_guild,
                permissions=body.permissions,
            )
        except lmstudio_client.LMStudioError as exc:
            return {
                "mode": "guild",
                "status": "failed",
                "reply": str(exc) or "うまく処理できませんでした。",
                "approvals": [],
            }

        now = _now_iso()
        with closing(_connect(body.guild_id)) as conn, conn:
            if body.display_name.strip():
                conn.execute(
                    "INSERT INTO guild_members(user_id,display_name,role_note,memo,updated_at) VALUES(?,?,'','',?) "
                    "ON CONFLICT(user_id) DO UPDATE SET "
                    "display_name=CASE WHEN guild_members.display_name='' THEN excluded.display_name ELSE guild_members.display_name END",
                    (body.author_id, body.display_name.strip(), now),
                )
            conn.execute(
                "INSERT OR IGNORE INTO guild_conversations("
                "event_id,channel_id,author_id,user_text,assistant_text,"
                "prompt_tokens,completion_tokens,total_tokens,created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    body.event_id,
                    body.channel_id,
                    body.author_id,
                    body.message,
                    reply,
                    usage["prompt_tokens"],
                    usage["completion_tokens"],
                    usage["total_tokens"],
                    now,
                ),
            )
            conn.execute(
                "INSERT OR IGNORE INTO guild_usage_log("
                "event_id,user_id,day_key,created_ts,prompt_tokens,completion_tokens,total_tokens"
                ") VALUES(?,?,?,?,?,?,?)",
                (
                    body.event_id,
                    body.author_id,
                    day_key,
                    now_ts,
                    usage["prompt_tokens"],
                    usage["completion_tokens"],
                    usage["total_tokens"],
                ),
            )

        return {
            "mode": "guild",
            "status": "completed",
            "reply": reply,
            "request_id": f"guild:{body.guild_id}:{body.event_id}",
            "approvals": [],
        }


@router.post("/api/guild/messages")
def receive_guild_message(body: GuildMessageRequest, authorization: str | None = Header(default=None)) -> dict:
    discord_api._authorize(authorization)
    _require_guild_mode()
    return handle_mention(body)


@router.get("/api/guild/{guild_id}/usage")
def guild_usage(guild_id: str, authorization: str | None = Header(default=None)) -> dict:
    discord_api._authorize(authorization)
    with request_context.guild_mode(guild_id=guild_id):
        if not is_configured(guild_id):
            raise HTTPException(404, "このサーバーは未設定です。")
        with closing(_connect(guild_id)) as conn:
            settings_row = conn.execute(
                "SELECT * FROM guild_settings WHERE guild_id=?", (guild_id,)
            ).fetchone()
            day_key = _day_key(settings_row["timezone"])
            day_usage = conn.execute(
                "SELECT COUNT(*) AS calls, COALESCE(SUM(total_tokens), 0) AS tokens "
                "FROM guild_usage_log WHERE day_key=?",
                (day_key,),
            ).fetchone()
        return {
            "guild_id": guild_id,
            "day": day_key,
            "calls_today": int(day_usage["calls"] or 0),
            "tokens_today": int(day_usage["tokens"] or 0),
            "daily_call_limit": int(settings_row["daily_call_limit"]),
            "daily_token_limit": int(settings_row["daily_token_limit"]),
            "user_hourly_limit": int(settings_row["user_hourly_limit"]),
        }


@router.get("/api/guild/{guild_id}/no-mention-channels")
def guild_no_mention_channels(guild_id: str, authorization: str | None = Header(default=None)) -> dict:
    """Return the list of channel IDs where the Bot responds without @mention."""
    discord_api._authorize(authorization)
    if not GUILD_ID_RE.match(guild_id):
        raise HTTPException(400, "guild_id が不正です。")
    with request_context.guild_mode(guild_id=guild_id):
        if not is_configured(guild_id):
            return {"guild_id": guild_id, "no_mention_channel_ids": []}
        try:
            with closing(_connect(guild_id)) as conn:
                row = conn.execute(
                    "SELECT no_mention_channels FROM guild_settings WHERE guild_id=?",
                    (guild_id,),
                ).fetchone()
        except FileNotFoundError:
            return {"guild_id": guild_id, "no_mention_channel_ids": []}
        if not row:
            return {"guild_id": guild_id, "no_mention_channel_ids": []}
        channels = [c.strip() for c in (row["no_mention_channels"] or "").split(",") if c.strip()]
        return {"guild_id": guild_id, "no_mention_channel_ids": channels}


@router.post("/api/guild/channel")
def guild_channel_settings(body: GuildChannelRequest, authorization: str | None = Header(default=None)) -> dict:
    """Add, remove, or list channels where the Bot responds without @mention."""
    discord_api._authorize(authorization)
    _require_guild_mode()

    action = str(body.action or "list").strip().lower()
    if action not in {"add", "remove", "list"}:
        raise HTTPException(400, "action は add / remove / list のいずれかを指定してください。")

    if action in {"add", "remove"}:
        _require_manage_guild(manage_guild=body.manage_guild, permissions=body.permissions)
        if not body.channel_id:
            raise HTTPException(400, "channel_id を指定してください。")

    with request_context.guild_mode(guild_id=body.guild_id):
        if not is_configured(body.guild_id):
            return {"mode": "guild", "status": "unconfigured", "reply": UNSET_GUIDE}
        with closing(_connect(body.guild_id)) as conn:
            row = conn.execute(
                "SELECT no_mention_channels FROM guild_settings WHERE guild_id=?",
                (body.guild_id,),
            ).fetchone()
        if not row:
            return {"mode": "guild", "status": "unconfigured", "reply": UNSET_GUIDE}

        current = [c.strip() for c in (row["no_mention_channels"] or "").split(",") if c.strip()]

        if action == "list":
            if not current:
                reply = (
                    "メンションなし返答チャンネルは設定されていません。\n"
                    "`/petit channel add` で追加するとそのチャンネルではメンションなしでも応答します。"
                )
            else:
                mentions = " ".join(f"<#{c}>" for c in current)
                reply = f"メンションなし返答チャンネル（{len(current)}件）:\n{mentions}"
            return {"mode": "guild", "status": "completed", "reply": reply, "no_mention_channel_ids": current}

        if action == "add":
            if body.channel_id not in current:
                current.append(body.channel_id)
                new_csv = ",".join(dict.fromkeys(current))
                with closing(_connect(body.guild_id)) as conn, conn:
                    conn.execute(
                        "UPDATE guild_settings SET no_mention_channels=?, updated_at=? WHERE guild_id=?",
                        (new_csv, _now_iso(), body.guild_id),
                    )
            reply = (
                f"<#{body.channel_id}> をメンションなし返答チャンネルに追加しました。"
                "このチャンネルでは @mention なしでもプティが応答します。"
                "リマインダー設定・アーカイブ検索もそのまま使えます。"
            )
            return {"mode": "guild", "status": "completed", "reply": reply, "no_mention_channel_ids": current}

        # action == "remove"
        if body.channel_id in current:
            current = [c for c in current if c != body.channel_id]
            new_csv = ",".join(current)
            with closing(_connect(body.guild_id)) as conn, conn:
                conn.execute(
                    "UPDATE guild_settings SET no_mention_channels=?, updated_at=? WHERE guild_id=?",
                    (new_csv, _now_iso(), body.guild_id),
                )
        reply = f"<#{body.channel_id}> をメンションなし返答チャンネルから解除しました。"
        return {"mode": "guild", "status": "completed", "reply": reply, "no_mention_channel_ids": current}
