"""Admin-only database export/import and optional daily Telegram backups."""
import asyncio
import io
import json
import logging
import os
import zipfile
from datetime import datetime
from bson import BSON, json_util
from pyrogram import Client, filters
from pyrogram.types import Message
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from database.ia_filterdb import col, sec_col
from info import ADMINS

log = logging.getLogger(__name__)
BACKUP_CHANNEL = os.getenv("BACKUP_CHANNEL", "").strip()
BACKUP_HOUR = int(os.getenv("BACKUP_HOUR", "3"))
BACKUP_MINUTE = int(os.getenv("BACKUP_MINUTE", "30"))
MAX_IMPORT_BYTES = 50 * 1024 * 1024

def _collections():
    return {"primary": col, "secondary": sec_col}

def _json_backup():
    payload = {
        "format": "autofilter-mov-json-v1",
        "created_at": datetime.utcnow().isoformat() + "Z",
        "collections": {}
    }
    for name, collection in _collections().items():
        payload["collections"][name] = list(collection.find({}))
    return json_util.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")

def _bson_backup():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        manifest = {"format": "autofilter-mov-bson-v1", "created_at": datetime.utcnow().isoformat() + "Z"}
        archive.writestr("manifest.json", json.dumps(manifest, indent=2))
        for name, collection in _collections().items():
            data = b"".join(BSON.encode(doc) for doc in collection.find({}))
            archive.writestr(name + ".bson", data)
    stream.seek(0)
    return stream

@Client.on_message(filters.private & filters.command("exportjson") & filters.user(ADMINS))
async def export_json(client, message: Message):
    try:
        data = await asyncio.to_thread(_json_backup)
        await message.reply_document(io.BytesIO(data), file_name="autofilter-index.json",
                                     caption="JSON index export (primary + secondary).")
    except Exception:
        log.exception("JSON export failed")
        await message.reply_text("JSON export failed. Check bot logs and MongoDB connection.")

@Client.on_message(filters.private & filters.command("exportbson") & filters.user(ADMINS))
async def export_bson(client, message: Message):
    try:
        data = await asyncio.to_thread(_bson_backup)
        await message.reply_document(data, file_name="autofilter-full-bson.zip",
                                     caption="BSON full collection backup (primary + secondary).")
    except Exception:
        log.exception("BSON export failed")
        await message.reply_text("BSON export failed. Check bot logs and MongoDB connection.")


@Client.on_message(filters.private & filters.command("importbson") & filters.user(ADMINS))
async def ask_bson_import(client, message: Message):
    await message.reply_text("இப்போது /importbson command-க்கு reply ஆக /exportbson மூலம் எடுத்த ZIP backup file அனுப்புங்கள். Existing data delete/overwrite ஆகாது; file_id duplicate பதிவுகள் skip செய்யப்படும்.")

def _decode_bson_stream(data):
    """Decode concatenated BSON documents with strict length/bounds checks."""
    offset = 0
    while offset < len(data):
        if len(data) - offset < 4:
            raise ValueError("Truncated BSON length header")
        size = int.from_bytes(data[offset:offset + 4], "little", signed=True)
        if size < 5 or size > 16 * 1024 * 1024 or offset + size > len(data):
            raise ValueError("Invalid BSON document length")
        raw = data[offset:offset + size]
        doc = BSON(raw).decode()
        if not isinstance(doc, dict) or not doc.get("file_id"):
            raise ValueError("BSON record is missing file_id")
        yield doc
        offset += size

@Client.on_message(filters.private & filters.user(ADMINS) & filters.document)
async def import_bson_file(client, message: Message):
    reply = message.reply_to_message
    if not reply or not reply.text or not reply.text.startswith("/importbson"):
        return
    if not (message.document.file_name or "").lower().endswith(".zip"):
        return await message.reply_text("BSON backup ZIP file மட்டும் அனுப்பவும்.")
    if message.document.file_size and message.document.file_size > MAX_IMPORT_BYTES:
        return await message.reply_text("File 50 MB-ஐ விட பெரியது. Smaller backup பயன்படுத்தவும்.")
    status = await message.reply_text("BSON backup validate செய்கிறேன்...")
    try:
        downloaded = await message.download(in_memory=True)
        raw = downloaded.getvalue() if hasattr(downloaded, "getvalue") else downloaded
        with zipfile.ZipFile(io.BytesIO(raw), "r") as archive:
            names = set(archive.namelist())
            if not {"manifest.json", "primary.bson", "secondary.bson"}.issubset(names):
                raise ValueError("Backup ZIP is missing required files")
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            if manifest.get("format") != "autofilter-mov-bson-v1":
                raise ValueError("Unsupported BSON backup format")
            if any(archive.getinfo(n).file_size > MAX_IMPORT_BYTES for n in ("primary.bson", "secondary.bson")):
                raise ValueError("Uncompressed BSON data exceeds import limit")
            stats = {}
            for name, target in _collections().items():
                inserted = skipped = 0
                for doc in _decode_bson_stream(archive.read(name + ".bson")):
                    result = target.update_one({"file_id": doc["file_id"]}, {"$setOnInsert": doc}, upsert=True)
                    if result.upserted_id is not None:
                        inserted += 1
                    else:
                        skipped += 1
                stats[name] = {"inserted": inserted, "skipped": skipped}
        await status.edit_text("BSON import completed. Existing records were not overwritten.\\n" +
            "\\n".join(f"{k}: added {v['inserted']}, skipped {v['skipped']}" for k, v in stats.items()))
    except Exception as exc:
        log.exception("BSON import failed")
        await status.edit_text(f"BSON import failed: {type(exc).__name__}. Existing records were not deleted.")

@Client.on_message(filters.private & filters.command("importjson") & filters.user(ADMINS))
async def ask_json_import(client, message: Message):
    await message.reply_text("இப்போது /importjson command-க்கு reply ஆக JSON backup file அனுப்புங்கள். Existing data delete ஆகாது; duplicate file_id records skip/update செய்யப்படும்.")

@Client.on_message(filters.private & filters.user(ADMINS) & filters.document)
async def import_json_file(client, message: Message):
    if not message.reply_to_message or not message.reply_to_message.text or not message.reply_to_message.text.startswith("/importjson"):
        return
    if not (message.document.file_name or "").lower().endswith(".json"):
        return await message.reply_text("JSON backup file மட்டும் அனுப்பவும்.")
    if message.document.file_size and message.document.file_size > MAX_IMPORT_BYTES:
        return await message.reply_text("File 50 MB-ஐ விட பெரியது. Smaller export ஆகப் பிரித்து அனுப்பவும்.")
    status = await message.reply_text("Import validating...")
    path = None
    try:
        downloaded = await message.download(in_memory=True)
        raw = downloaded.getvalue() if hasattr(downloaded, "getvalue") else downloaded
        payload = json_util.loads(raw.decode("utf-8"))
        if payload.get("format") != "autofilter-mov-json-v1" or not isinstance(payload.get("collections"), dict):
            raise ValueError("Unsupported backup format")
        stats = {}
        for name, target in _collections().items():
            records = payload["collections"].get(name, [])
            if not isinstance(records, list):
                raise ValueError("Invalid collection data")
            inserted = updated = skipped = 0
            for doc in records:
                if not isinstance(doc, dict) or not doc.get("file_id"):
                    skipped += 1
                    continue
                result = target.update_one({"file_id": doc["file_id"]}, {"$setOnInsert": doc}, upsert=True)
                if result.upserted_id is not None:
                    inserted += 1
                else:
                    skipped += 1
            stats[name] = {"inserted": inserted, "skipped": skipped}
        await status.edit_text("Import completed (no existing records overwritten).\n" +
            "\n".join(f"{k}: added {v['inserted']}, skipped {v['skipped']}" for k, v in stats.items()))
    except Exception as exc:
        log.exception("JSON import failed")
        await status.edit_text(f"Import failed: {type(exc).__name__}. Existing records were not deleted.")

async def _send_daily_backup():
    if not BACKUP_CHANNEL:
        return
    bot = getattr(__import__("utils").temp, "BOT", None)
    if bot is None:
        return
    try:
        data = await asyncio.to_thread(_json_backup)
        await bot.send_document(int(BACKUP_CHANNEL), io.BytesIO(data),
                                file_name="daily-autofilter-index.json",
                                caption="Daily AutoFilter database backup")
    except Exception:
        log.exception("Scheduled database backup failed")

if BACKUP_CHANNEL:
    scheduler = AsyncIOScheduler(timezone="Asia/Kolkata")
    scheduler.add_job(_send_daily_backup, CronTrigger(hour=BACKUP_HOUR, minute=BACKUP_MINUTE),
                      id="daily_database_backup", replace_existing=True)
    scheduler.start()
else:
    log.warning("Daily backup disabled: set BACKUP_CHANNEL to a private Telegram backup channel ID.")
