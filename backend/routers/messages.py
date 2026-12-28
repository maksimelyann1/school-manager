from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pyrogram import raw
from pyrogram.errors import FloodWait, RPCError
from pyrogram.types import InputMediaDocument, InputMediaPhoto, InputMediaVideo
from pydantic import BaseModel
from sqlalchemy.orm import Session
from typing import List, Optional
from datetime import datetime, timedelta
import asyncio
import hashlib
import httpx
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from urllib.parse import urlparse

from PIL import Image

from database import get_db
from file_storage import (
    MAX_REMOTE_IMPORT_BYTES,
    filename_from_url,
    import_file_path,
    remove_file_quiet,
    stored_file_path,
    unique_stored_name,
)
from logger import log_event
from models import AutoMessage, Group
from pyrogram_client import pyrogram_manager
from routers.stickers import refresh_sticker_file_id, resolve_sticker_file_id

router = APIRouter(prefix="/messages", tags=["Повідомлення"])

CONCURRENT_LIMIT_TEXT = 10
CONCURRENT_LIMIT_MEDIA = 4
CONCURRENT_LIMIT_CACHED_MEDIA = 10
STAGGER_DELAY = 0.12
CACHED_MEDIA_STAGGER_DELAY = 0.03
MEDIA_GROUP_LIMIT = 10
CAPTION_LIMIT = 1024
FILE_READ_CHUNK_SIZE = 1024 * 1024
MAX_STICKERS_PER_SEND = 12
GIF_TO_MP4_TIMEOUT = 120
PHOTO_AS_DOCUMENT_ERRORS = (
    "PHOTO_INVALID_DIMENSIONS",
    "PHOTO_EXT_INVALID",
    "PHOTO_INVALID",
    "IMAGE_PROCESS_FAILED",
    "MEDIA_INVALID",
)
REMOTE_IMPORT_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "application/pdf": ".pdf",
}


class ImportUrlRequest(BaseModel):
    url: str
    filename: Optional[str] = None


def _chunked(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _safe_filename(filename: str, fallback: str) -> str:
    name = os.path.basename(filename or fallback)
    return "".join("_" if ch in '<>:"/\\|?*' else ch for ch in name) or fallback


def _content_disposition_filename(value: str | None) -> str | None:
    if not value:
        return None
    match = re.search(r"filename\*=UTF-8''([^;]+)", value, flags=re.IGNORECASE)
    if not match:
        match = re.search(r'filename="?([^";]+)"?', value, flags=re.IGNORECASE)
    if not match:
        return None
    return match.group(1).strip()


def _filename_with_content_type_extension(filename: str, content_type: str) -> str:
    if os.path.splitext(filename)[1]:
        return filename
    extension = REMOTE_IMPORT_EXTENSIONS.get((content_type or "").split(";")[0].lower())
    return f"{filename}{extension}" if extension else filename


def _content_addressed_import_name(filename: str, digest: str) -> str:
    stem, ext = os.path.splitext(_safe_filename(filename, "imported_file"))
    stem = stem[:80] or "imported_file"
    ext = ext[:20]
    return f"import_{digest[:16]}_{stem}{ext}"


def _file_digest(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        while True:
            chunk = source.read(FILE_READ_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _find_matching_import_file(folder: str, expected_digest: str, expected_size: int, exclude_path: str) -> str | None:
    try:
        for entry in os.scandir(folder):
            if not entry.is_file():
                continue
            path = os.path.abspath(entry.path)
            if path == os.path.abspath(exclude_path):
                continue
            try:
                if entry.stat().st_size != expected_size:
                    continue
                if _file_digest(path) == expected_digest:
                    return path
            except OSError:
                continue
    except OSError:
        return None
    return None


def _is_gif_file_data(file_data: dict) -> bool:
    content_type = (file_data.get("type") or "").split(";")[0].lower()
    filename = (file_data.get("filename") or "").lower()
    return content_type == "image/gif" or filename.endswith(".gif")


def _detect_kind(file_data: dict) -> str:
    content_type = (file_data.get("type") or "").lower()
    filename = (file_data.get("filename") or "").lower()

    if _is_gif_file_data(file_data):
        return "animation"
    if content_type.startswith("image/"):
        return "photo"
    if content_type.startswith("video/"):
        return "video"
    return "document"


def _converted_animation_filename(filename: str | None) -> str:
    stem = os.path.splitext(_safe_filename(filename or "animation.gif", "animation.gif"))[0]
    return f"{stem or 'animation'}.mp4"


def _even_dimension(value: int) -> int:
    return max(2, int(value) - (int(value) % 2))


def _convert_gif_to_mp4(source_path: str, target_path: str, width: int | None = None, height: int | None = None):
    try:
        import imageio_ffmpeg
    except Exception as error:
        raise RuntimeError("imageio-ffmpeg не встановлено, неможливо підготувати GIF-анімацію") from error

    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    scale_filter = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
    if width and height:
        scale_filter = f"scale={_even_dimension(width)}:{_even_dimension(height)}"

    command = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        source_path,
        "-movflags",
        "+faststart",
        "-pix_fmt",
        "yuv420p",
        "-vf",
        scale_filter,
        "-an",
        target_path,
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=GIF_TO_MP4_TIMEOUT)
    if result.returncode != 0 or not os.path.exists(target_path) or os.path.getsize(target_path) == 0:
        details = (result.stderr or result.stdout or "невідома помилка ffmpeg").strip()
        raise RuntimeError(details[:500])


def _gif_video_metadata(source_path: str) -> dict:
    try:
        with Image.open(source_path) as image:
            width, height = image.size
            frame_count = getattr(image, "n_frames", 1) or 1
            total_ms = 0
            for frame_index in range(frame_count):
                try:
                    image.seek(frame_index)
                    total_ms += int(image.info.get("duration") or 100)
                except EOFError:
                    break

        duration = max(1, round(total_ms / 1000)) if total_ms else 0
        display_width = width
        display_height = height
        if width and height and max(width, height) < 480:
            scale = 480 / max(width, height)
            display_width = round(width * scale)
            display_height = round(height * scale)

        return {
            "duration": duration,
            "width": display_width,
            "height": display_height,
        }
    except Exception:
        return {}


def _prepare_gif_animations(file_data_list: list | None) -> str | None:
    temp_dir = None
    for index, file_data in enumerate(file_data_list or []):
        if file_data.get("kind") != "animation" or not _is_gif_file_data(file_data):
            continue
        if file_data.get("converted_from_gif"):
            continue

        source_path = file_data.get("path")
        if not source_path or not os.path.exists(source_path):
            continue

        if temp_dir is None:
            temp_dir = tempfile.mkdtemp(prefix="school_manager_gif_mp4_")

        original_filename = file_data.get("filename") or f"animation_{index}.gif"
        converted_filename = _converted_animation_filename(original_filename)
        target_path = os.path.join(temp_dir, f"{index:03d}_{converted_filename}")
        metadata = _gif_video_metadata(source_path)
        _convert_gif_to_mp4(
            source_path,
            target_path,
            width=metadata.get("width"),
            height=metadata.get("height"),
        )

        file_data["gif_source_path"] = source_path
        file_data["gif_original_filename"] = original_filename
        file_data["path"] = target_path
        file_data["filename"] = converted_filename
        file_data["type"] = "video/mp4"
        file_data["kind"] = "video"
        file_data["gif_as_video"] = True
        file_data.update(metadata)
        file_data["converted_from_gif"] = True

    return temp_dir


def _media_value(file_data: dict, prefer_cached: bool, as_document: bool = False):
    if prefer_cached and as_document and file_data.get("document_file_id"):
        return file_data["document_file_id"]
    if prefer_cached and file_data.get("file_id"):
        return file_data["file_id"]
    return file_data["path"]


def _cached_send_kind(file_data: dict, prefer_cached: bool) -> str | None:
    if not prefer_cached or not file_data.get("file_id"):
        return None
    return file_data.get("cached_send_kind") or file_data.get("kind")


def _message_media(message, kind: str):
    if not message:
        return None
    if kind == "photo":
        return getattr(message, "photo", None)
    if kind == "video":
        return getattr(message, "video", None)
    if kind == "animation":
        return getattr(message, "animation", None)
    return getattr(message, "document", None)


def _remember_file_id(file_data: dict, message, stored_kind: str | None = None):
    stored_kind = stored_kind or file_data["kind"]
    had_file_id = bool(file_data.get("file_id"))
    had_document_file_id = bool(file_data.get("document_file_id"))
    media = _message_media(message, stored_kind)
    file_id = getattr(media, "file_id", None)
    if not file_id and stored_kind == "video":
        animation = getattr(message, "animation", None)
        animation_file_id = getattr(animation, "file_id", None)
        if animation_file_id:
            file_data["file_id"] = animation_file_id
            file_data["cached_send_kind"] = "animation"
            if not had_file_id:
                source = "GIF" if file_data.get("gif_as_video") else "Video"
                log_event("INFO", "Send", f"{source} file_id отримано як Telegram animation; наступні групи підуть через ID")
            return
    if file_id:
        if stored_kind == "document" and file_data["kind"] != "document":
            file_data["document_file_id"] = file_id
            file_data["force_document"] = True
            if not had_document_file_id:
                log_event("INFO", "Send", "file_id отримано як Telegram document fallback; наступні групи підуть через ID")
        else:
            file_data["file_id"] = file_id
            file_data["cached_send_kind"] = stored_kind
            if file_data.get("gif_as_video") and not had_file_id:
                log_event("INFO", "Send", f"GIF file_id отримано як Telegram {stored_kind}; наступні групи підуть через ID")
            elif stored_kind in {"video", "document"} and not had_file_id:
                log_event("INFO", "Send", f"file_id отримано як Telegram {stored_kind}; наступні групи підуть через ID")


def _has_cached_media(file_data: dict) -> bool:
    if file_data.get("force_document") and file_data.get("document_file_id"):
        return True
    return bool(file_data.get("file_id"))


def _all_files_have_cached_media(file_data_list: list | None) -> bool:
    return all(_has_cached_media(file_data) for file_data in (file_data_list or []))


def _video_send_options(file_data: dict) -> dict:
    return {
        "duration": int(file_data.get("duration") or 0),
        "width": int(file_data.get("width") or 0),
        "height": int(file_data.get("height") or 0),
        "supports_streaming": True,
    }


def _is_photo_as_document_error(error: Exception) -> bool:
    text = str(error) or error.__class__.__name__
    return any(code in text for code in PHOTO_AS_DOCUMENT_ERRORS)


def _error_text(error: Exception) -> str:
    text = str(error) or error.__class__.__name__
    known = {
        "CHAT_WRITE_FORBIDDEN": "немає права писати в цю групу/канал",
        "USER_BANNED_IN_CHANNEL": "акаунт обмежений у цій групі/каналі",
        "PEER_ID_INVALID": "некоректний або недоступний Telegram ID групи",
        "CHAT_ADMIN_REQUIRED": "потрібні права адміністратора",
        "MEDIA_CAPTION_TOO_LONG": "підпис до файлу занадто довгий",
        "MESSAGE_TOO_LONG": "текст повідомлення занадто довгий",
        "FILE_PARTS_INVALID": "файл завеликий або пошкоджений",
        "PHOTO_INVALID_DIMENSIONS": "некоректний розмір зображення",
        "WEBPAGE_CURL_FAILED": "Telegram не зміг отримати файл за посиланням",
        "SCHEDULE_DATE_INVALID": "некоректна дата або час відкладеного повідомлення (оберіть час у майбутньому)",
        "SCHEDULE_TOO_MUCH": "у цій групі вже забагато відкладених повідомлень у Telegram",
        "SCHEDULE_STATUS_PRIVATE": "у цьому чаті не можна планувати відкладені повідомлення",
    }
    for code, description in known.items():
        if code in text:
            return f"{description} ({code})"
    if "Peer id invalid" in text:
        return "некоректний або недоступний Telegram ID групи (PEER_ID_INVALID)"
    return text


async def _ensure_client_user(client):
    if getattr(client, "me", None) is None:
        client.me = await client.get_me()


async def _send_single_file(
    client,
    chat: int,
    file_data: dict,
    caption: str | None,
    prefer_cached: bool,
    as_document: bool = False,
    schedule_date=None
):
    as_document = as_document or file_data.get("force_document", False)
    value = _media_value(file_data, prefer_cached, as_document=as_document)
    kind = file_data["kind"]
    cached_kind = _cached_send_kind(file_data, prefer_cached)

    if cached_kind == "animation":
        message = await client.send_animation(
            chat,
            value,
            caption=caption,
            file_name=file_data.get("filename"),
            schedule_date=schedule_date
        )
    elif cached_kind == "video":
        message = await client.send_video(chat, value, caption=caption, schedule_date=schedule_date)
    elif as_document or kind == "document":
        message = await client.send_document(
            chat,
            value,
            caption=caption,
            file_name=file_data.get("filename"),
            schedule_date=schedule_date
        )
        _remember_file_id(file_data, message, "document")
    elif kind == "photo":
        message = await client.send_photo(chat, value, caption=caption, schedule_date=schedule_date)
        _remember_file_id(file_data, message)
    elif kind == "video":
        message = await client.send_video(
            chat,
            value,
            caption=caption,
            schedule_date=schedule_date,
            **_video_send_options(file_data)
        )
        if file_data.get("gif_as_video") and not (getattr(message, "video", None) or getattr(message, "animation", None)):
            log_event(
                "WARNING",
                "Send",
                "Telegram прийняв GIF після MP4-підготовки, але не повернув video/animation media; повторне використання file_id може бути недоступне"
            )
        _remember_file_id(file_data, message)
    elif kind == "animation":
        message = await client.send_animation(
            chat,
            value,
            caption=caption,
            file_name=file_data.get("filename"),
            schedule_date=schedule_date
        )
        _remember_file_id(file_data, message)

    return [message]


async def _send_media_album(client, chat: int, files: list, caption: str | None, prefer_cached: bool, schedule_date=None):
    if len(files) == 1:
        return await _send_single_file(client, chat, files[0], caption, prefer_cached, schedule_date=schedule_date)

    if any(file_data.get("force_document") for file_data in files):
        return await _send_document_album(client, chat, files, caption, prefer_cached, schedule_date=schedule_date)

    media_group = []
    for i, file_data in enumerate(files):
        item_caption = caption if i == 0 else None
        value = _media_value(file_data, prefer_cached)
        if file_data["kind"] == "photo":
            media_group.append(InputMediaPhoto(value, caption=item_caption))
        else:
            media_group.append(InputMediaVideo(value, caption=item_caption))

    try:
        messages = await client.send_media_group(chat, media_group, schedule_date=schedule_date)
    except Exception as error:
        if any(file_data["kind"] == "photo" for file_data in files) and _is_photo_as_document_error(error):
            for file_data in files:
                if file_data["kind"] == "photo":
                    file_data["force_document"] = True
            log_event(
                "WARNING",
                "Send",
                f"Telegram відхилив фотоальбом ({_error_text(error)}); відправляю ці фото як файли"
            )
            return await _send_document_album(client, chat, files, caption, prefer_cached, schedule_date=schedule_date)
        raise

    for file_data, message in zip(files, messages):
        _remember_file_id(file_data, message)
    return messages


async def _send_document_album(client, chat: int, files: list, caption: str | None, prefer_cached: bool, schedule_date=None):
    if len(files) == 1:
        return await _send_single_file(client, chat, files[0], caption, prefer_cached, as_document=True, schedule_date=schedule_date)

    media_group = []
    for i, file_data in enumerate(files):
        item_caption = caption if i == 0 else None
        media_group.append(
            InputMediaDocument(
                _media_value(file_data, prefer_cached, as_document=True),
                caption=item_caption
            )
        )

    try:
        messages = await client.send_media_group(chat, media_group, schedule_date=schedule_date)
    except Exception as error:
        if not _is_photo_as_document_error(error):
            raise

        messages = []
        for i, file_data in enumerate(files):
            item_caption = caption if i == 0 else None
            messages.extend(
                await _send_single_file(
                    client,
                    chat,
                    file_data,
                    item_caption,
                    prefer_cached,
                    as_document=True,
                    schedule_date=schedule_date
                )
            )
        return messages

    for file_data, message in zip(files, messages):
        _remember_file_id(file_data, message, "document")
    return messages


async def _send_files(client, chat: int, text: str, file_data_list: list, prefer_cached: bool, schedule_date=None):
    media_files = [f for f in file_data_list if f["kind"] in ("photo", "video") and not f.get("gif_as_video")]
    gif_video_files = [f for f in file_data_list if f.get("gif_as_video")]
    document_files = [f for f in file_data_list if f["kind"] == "document"]
    animation_files = [f for f in file_data_list if f["kind"] == "animation"]

    caption_text = text if text and len(text) <= CAPTION_LIMIT else None
    if text and not caption_text:
        await client.send_message(chat, text, schedule_date=schedule_date)

    caption_used = False

    for files in _chunked(media_files, MEDIA_GROUP_LIMIT):
        caption = caption_text if not caption_used else None
        await _send_media_album(client, chat, files, caption, prefer_cached, schedule_date=schedule_date)
        caption_used = caption_used or bool(caption)

    for files in _chunked(document_files, MEDIA_GROUP_LIMIT):
        caption = caption_text if not caption_used else None
        await _send_document_album(client, chat, files, caption, prefer_cached, schedule_date=schedule_date)
        caption_used = caption_used or bool(caption)

    for file_data in gif_video_files:
        caption = caption_text if not caption_used else None
        await _send_single_file(client, chat, file_data, caption, prefer_cached, schedule_date=schedule_date)
        caption_used = caption_used or bool(caption)

    for file_data in animation_files:
        caption = caption_text if not caption_used else None
        await _send_single_file(client, chat, file_data, caption, prefer_cached, schedule_date=schedule_date)
        caption_used = caption_used or bool(caption)


async def _send_stickers(client, chat: int, stickers: list, schedule_date=None):
    for sticker in stickers:
        sticker_file_id = await resolve_sticker_file_id(sticker)
        if not sticker_file_id:
            continue

        try:
            await client.send_sticker(chat, sticker_file_id, schedule_date=schedule_date)
        except RPCError:
            if not isinstance(sticker, dict):
                raise
            pack = str(sticker.get("pack_short_name") or "").strip()
            document_id = str(sticker.get("document_id") or sticker.get("id") or "").strip()
            refreshed_file_id = await refresh_sticker_file_id(pack, document_id)
            if not refreshed_file_id:
                raise
            sticker["file_id"] = refreshed_file_id
            await client.send_sticker(chat, refreshed_file_id, schedule_date=schedule_date)


async def _send_pyrogram_message_now(
    chat_id: str,
    text: str,
    file_data_list: list | None = None,
    prefer_cached: bool = True,
    schedule_date=None,
    sticker_file_ids: list | None = None
) -> dict:
    client = pyrogram_manager.client
    if not client or not pyrogram_manager.is_connected:
        return {"ok": False, "description": "\u0050\u0079\u0072\u006f\u0067\u0072\u0061\u006d \u043d\u0435 \u043f\u0456\u0434\u043a\u043b\u044e\u0447\u0435\u043d\u043e", "retryable": False}

    chat = int(chat_id)
    sticker_file_ids = sticker_file_ids or []
    if not text and not file_data_list and not sticker_file_ids:
        return {
            "ok": False,
            "description": "\u041d\u0435\u043c\u0430\u0454 \u0442\u0435\u043a\u0441\u0442\u0443, \u0444\u0430\u0439\u043b\u0456\u0432 \u0430\u0431\u043e \u043d\u0430\u043b\u0456\u043f\u043e\u043a \u0434\u043b\u044f \u0432\u0456\u0434\u043f\u0440\u0430\u0432\u043a\u0438",
            "retryable": False,
        }

    conversion_temp_dir = None
    if file_data_list and any(item.get("kind") == "animation" and _is_gif_file_data(item) for item in file_data_list):
        file_data_list = [dict(item) for item in file_data_list]
        try:
            conversion_temp_dir = _prepare_gif_animations(file_data_list)
        except Exception as error:
            return {
                "ok": False,
                "description": f"\u041d\u0435 \u0432\u0434\u0430\u043b\u043e\u0441\u044f \u043f\u0456\u0434\u0433\u043e\u0442\u0443\u0432\u0430\u0442\u0438 GIF-\u0430\u043d\u0456\u043c\u0430\u0446\u0456\u044e: {_error_text(error)}",
            }

    try:
        sent_messages = []
        if not file_data_list:
            if text:
                sent_message = await client.send_message(chat, text, schedule_date=schedule_date)
                if sent_message is not None:
                    sent_messages.append(sent_message)
        else:
            await _ensure_client_user(client)
            await _send_files(client, chat, text, file_data_list, prefer_cached, schedule_date=schedule_date)

        if sticker_file_ids:
            await _send_stickers(client, chat, sticker_file_ids, schedule_date=schedule_date)

        message_ids = [
            getattr(message, "id", None)
            for message in sent_messages
            if getattr(message, "id", None) is not None
        ]
        return {"ok": True, "description": "OK", "message_ids": message_ids}

    except FloodWait as error:
        return {
            "ok": False,
            "description": f"Telegram \u043f\u0440\u043e\u0441\u0438\u0442\u044c \u0437\u0430\u0447\u0435\u043a\u0430\u0442\u0438 {error.value} \u0441",
            "retry_after": error.value,
        }
    except RPCError as error:
        return {"ok": False, "description": _error_text(error)}
    except Exception as error:
        return {"ok": False, "description": _error_text(error)}
    finally:
        if conversion_temp_dir and os.path.exists(conversion_temp_dir):
            shutil.rmtree(conversion_temp_dir, ignore_errors=True)


async def send_pyrogram_message(
    chat_id: str,
    text: str,
    file_data_list: list | None = None,
    prefer_cached: bool = True,
    schedule_date=None,
    sticker_file_ids: list | None = None,
    queue_label: str | None = None,
) -> dict:
    from telegram_send_queue import telegram_send_queue

    label = queue_label or f"Telegram chat {chat_id}"

    async def action():
        return await _send_pyrogram_message_now(
            chat_id,
            text,
            file_data_list=file_data_list,
            prefer_cached=prefer_cached,
            schedule_date=schedule_date,
            sticker_file_ids=sticker_file_ids,
        )

    return await telegram_send_queue.run(label, action, retries=2)

def _parse_schedule_date(raw_value: Optional[str]) -> Optional[datetime]:
    """Перевіряє та перетворює дату/час відкладеного повідомлення у локальний datetime для Telegram."""
    value = (raw_value or "").strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail="Некоректний формат дати та часу відкладеного повідомлення")

    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)

    now = datetime.now()
    if parsed < now + timedelta(seconds=30):
        raise HTTPException(
            status_code=400,
            detail="Оберіть дату та час у майбутньому (щонайменше через 1 хвилину)",
        )
    if parsed > now + timedelta(days=365):
        raise HTTPException(
            status_code=400,
            detail="Telegram дозволяє планувати відкладені повідомлення максимум на 1 рік наперед",
        )
    return parsed


async def _send_to_one_group_inner(
    group,
    message,
    file_data_list,
    sticker_file_ids,
    index,
    total,
    prefer_cached: bool,
    schedule_date=None,
):
    print(f"[Send] Sending to '{group.name}' [{index + 1}/{total}]")
    label_prefix = "Відкладена відправка" if schedule_date else "Ручна відправка"

    result = await send_pyrogram_message(
        group.telegram_id,
        message,
        file_data_list if file_data_list else None,
        prefer_cached=prefer_cached,
        schedule_date=schedule_date,
        sticker_file_ids=sticker_file_ids,
        queue_label=f"{label_prefix}: {group.name}",
    )

    success = result["ok"]
    error_msg = result.get("description", "")

    if success:
        print(f"[Send] OK {group.name}")
    else:
        print(f"[Send] FAILED {group.name}: {error_msg}")
        log_event("ERROR", "Send", f"Не вдалося відправити у '{group.name}': {error_msg}")

    return {
        "group_id": group.id,
        "group_name": group.name,
        "success": success,
        "error": error_msg if not success else None
    }


async def _send_to_one_group(
    semaphore,
    group,
    message,
    file_data_list,
    sticker_file_ids,
    index,
    total,
    prefer_cached: bool = True,
    delay_order: int | None = None,
    stagger_delay: float = STAGGER_DELAY,
    schedule_date=None,
):
    if semaphore is None:
        return await _send_to_one_group_inner(
            group, message, file_data_list, sticker_file_ids, index, total, prefer_cached, schedule_date=schedule_date
        )

    order = index if delay_order is None else delay_order
    if stagger_delay:
        await asyncio.sleep(order * stagger_delay)
    async with semaphore:
        return await _send_to_one_group_inner(
            group, message, file_data_list, sticker_file_ids, index, total, prefer_cached, schedule_date=schedule_date
        )


async def _save_uploads(files: List[UploadFile]) -> tuple[list, str | None]:
    file_data_list = []
    temp_dir = None

    if not files:
        return file_data_list, temp_dir

    temp_dir = tempfile.mkdtemp(prefix="school_manager_send_")

    for index, file in enumerate(files):
        filename = _safe_filename(file.filename, f"file_{index}")
        temp_path = os.path.join(temp_dir, f"{index:03d}_{filename}")

        with open(temp_path, "wb") as output:
            while True:
                chunk = await file.read(FILE_READ_CHUNK_SIZE)
                if not chunk:
                    break
                output.write(chunk)

        item = {
            "filename": filename,
            "path": temp_path,
            "type": file.content_type,
        }
        item["kind"] = _detect_kind(item)
        file_data_list.append(item)

    return file_data_list, temp_dir


def _load_stored_files(stored_files: str) -> list:
    if not stored_files:
        return []

    try:
        items = json.loads(stored_files)
    except Exception:
        raise HTTPException(status_code=400, detail="Неправильний формат stored_files")

    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="stored_files має бути списком")

    file_data_list = []
    missing = []

    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        storage = item.get("storage")
        stored_filename = item.get("stored_filename")
        filename = _safe_filename(item.get("filename"), f"stored_file_{index}")
        content_type = item.get("type") or item.get("content_type") or "application/octet-stream"

        try:
            path = stored_file_path(storage, stored_filename)
        except Exception:
            missing.append(filename)
            continue

        if not os.path.exists(path):
            missing.append(filename)
            continue

        data = {
            "filename": filename,
            "path": path,
            "type": content_type,
            "stored": True,
            "storage": storage,
            "stored_filename": stored_filename,
        }
        data["kind"] = _detect_kind(data)
        file_data_list.append(data)

    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"Файли не знайдено: {', '.join(missing)}"
        )

    return file_data_list


def _load_stickers(stickers: str) -> list:
    if not stickers:
        return []

    try:
        items = json.loads(stickers)
    except Exception:
        raise HTTPException(status_code=400, detail="Неправильний формат stickers")

    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="stickers має бути списком")

    sticker_items = []
    for item in items[:MAX_STICKERS_PER_SEND]:
        if isinstance(item, str):
            file_id = item.strip()
            if file_id:
                sticker_items.append(file_id)
        elif isinstance(item, dict):
            file_id = str(item.get("file_id") or "").strip()
            pack = str(item.get("pack_short_name") or "").strip()
            document_id = str(item.get("document_id") or item.get("id") or "").strip()
            if file_id or (pack and document_id):
                sticker_items.append({
                    "file_id": file_id,
                    "pack_short_name": pack,
                    "document_id": document_id,
                })

    return sticker_items


@router.post("/import-url")
async def import_url_file(payload: ImportUrlRequest):
    path = None
    parsed = urlparse(payload.url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Підтримуються тільки http/https посилання")

    timeout = httpx.Timeout(60.0, connect=10.0)
    headers = {"User-Agent": "SchoolManager/2.26"}

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=headers) as client:
            async with client.stream("GET", payload.url) as response:
                response.raise_for_status()
                content_type = (response.headers.get("content-type") or "application/octet-stream").split(";")[0].strip().lower()
                if content_type in {"text/html", "application/xhtml+xml"}:
                    raise HTTPException(
                        status_code=400,
                        detail="Посилання веде на веб-сторінку, а не на файл",
                    )
                length = int(response.headers.get("content-length") or 0)
                if length > MAX_REMOTE_IMPORT_BYTES:
                    raise HTTPException(status_code=413, detail="Файл занадто великий для імпорту")

                header_name = _content_disposition_filename(response.headers.get("content-disposition"))
                filename = payload.filename or header_name or filename_from_url(payload.url)
                filename = _filename_with_content_type_extension(_safe_filename(filename, "imported_file"), content_type)
                stored_filename = unique_stored_name(f"pending_{filename}")
                path = import_file_path(stored_filename)
                size = 0
                digest = hashlib.sha256()

                with open(path, "wb") as output:
                    async for chunk in response.aiter_bytes(chunk_size=FILE_READ_CHUNK_SIZE):
                        if not chunk:
                            continue
                        size += len(chunk)
                        if size > MAX_REMOTE_IMPORT_BYTES:
                            remove_file_quiet(path)
                            raise HTTPException(status_code=413, detail="Файл занадто великий для імпорту")
                        digest.update(chunk)
                        output.write(chunk)

                file_digest = digest.hexdigest()
                target_stored_filename = _content_addressed_import_name(filename, file_digest)
                target_path = import_file_path(target_stored_filename)
                if os.path.exists(target_path):
                    remove_file_quiet(path)
                    stored_filename = target_stored_filename
                elif matching_path := _find_matching_import_file(os.path.dirname(path), file_digest, size, path):
                    remove_file_quiet(path)
                    stored_filename = os.path.basename(matching_path)
                else:
                    os.replace(path, target_path)
                    stored_filename = target_stored_filename

    except HTTPException:
        raise
    except Exception as error:
        if path:
            remove_file_quiet(path)
        raise HTTPException(status_code=400, detail=f"Не вдалося імпортувати файл: {error}")

    return {
        "storage": "import",
        "stored_filename": stored_filename,
        "filename": filename,
        "type": content_type,
        "size": size,
    }


@router.post("/send")
async def send_message(
    group_ids: str = Form(...),
    message: str = Form(""),
    files: List[UploadFile] = File(default=[]),
    stored_files: str = Form("[]"),
    stickers: str = Form("[]"),
    schedule_date: Optional[str] = Form(None),
    db: Session = Depends(get_db)
):
    if not pyrogram_manager.is_connected:
        raise HTTPException(
            status_code=400,
            detail="Telegram не підключено. Авторизуйтесь у Налаштуваннях."
        )

    parsed_schedule_date = _parse_schedule_date(schedule_date)

    try:
        group_ids_list = json.loads(group_ids)
    except Exception:
        raise HTTPException(status_code=400, detail="Неправильний формат group_ids")

    groups_found = db.query(Group).filter(Group.id.in_(group_ids_list)).all()
    group_by_id = {group.id: group for group in groups_found}
    groups = [group_by_id[group_id] for group_id in group_ids_list if group_id in group_by_id]

    if not groups:
        raise HTTPException(status_code=404, detail="Групи не знайдено")

    file_data_list, temp_dir = await _save_uploads(files)
    file_data_list.extend(_load_stored_files(stored_files))
    sticker_file_ids = _load_stickers(stickers)
    if not message.strip() and not file_data_list and not sticker_file_ids:
        raise HTTPException(status_code=400, detail="Введіть текст, додайте файл або виберіть наліпку")

    total = len(groups)
    start_time = time.time()
    print(f"[Send] Start: {total} groups, {len(file_data_list)} files, {len(sticker_file_ids)} stickers, schedule={parsed_schedule_date}")

    conversion_temp_dir = None
    try:
        try:
            conversion_temp_dir = _prepare_gif_animations(file_data_list)
        except Exception as error:
            raise HTTPException(status_code=400, detail=f"Не вдалося підготувати GIF-анімацію: {_error_text(error)}")

        results = []

        if file_data_list:
            cache_ready = False
            next_index = 0

            for index, group in enumerate(groups):
                result = await _send_to_one_group(
                    None,
                    group,
                    message,
                    file_data_list,
                    sticker_file_ids,
                    index,
                    total,
                    prefer_cached=cache_ready,
                    schedule_date=parsed_schedule_date,
                )
                results.append(result)
                next_index = index + 1
                if result["success"]:
                    cache_ready = _all_files_have_cached_media(file_data_list)
                    if not cache_ready:
                        log_event(
                            "WARNING",
                            "Send",
                            "Telegram прийняв перше медіа, але не повернув file_id для всіх файлів; наступні групи будуть відправлені без кешу"
                        )
                    break

            if next_index < total and any(result["success"] for result in results):
                semaphore = asyncio.Semaphore(
                    CONCURRENT_LIMIT_CACHED_MEDIA if cache_ready else CONCURRENT_LIMIT_MEDIA
                )
                stagger_delay = CACHED_MEDIA_STAGGER_DELAY if cache_ready else STAGGER_DELAY
                tasks = [
                    _send_to_one_group(
                        semaphore,
                        group,
                        message,
                        file_data_list,
                        sticker_file_ids,
                        next_index + order,
                        total,
                        prefer_cached=cache_ready,
                        delay_order=order,
                        stagger_delay=stagger_delay,
                        schedule_date=parsed_schedule_date,
                    )
                    for order, group in enumerate(groups[next_index:])
                ]
                results.extend(await asyncio.gather(*tasks))
        else:
            semaphore = asyncio.Semaphore(CONCURRENT_LIMIT_TEXT)
            tasks = [
                _send_to_one_group(
                    semaphore,
                    group,
                    message,
                    None,
                    sticker_file_ids,
                    index,
                    total,
                    prefer_cached=True,
                    schedule_date=parsed_schedule_date,
                )
                for index, group in enumerate(groups)
            ]
            results = list(await asyncio.gather(*tasks))

        elapsed = round(time.time() - start_time, 2)
        success_count = sum(1 for result in results if result["success"])
        failed_count = total - success_count

        level = "INFO" if failed_count == 0 else "WARNING"
        if parsed_schedule_date:
            scheduled_label = parsed_schedule_date.strftime("%d.%m.%Y о %H:%M")
            log_event(
                level,
                "Send",
                f"Заплановано у відкладені Telegram ({scheduled_label}) у {success_count} з {total} груп; файлів: {len(file_data_list)}; наліпок: {len(sticker_file_ids)}; час: {elapsed} с"
            )
            response_message = f"Відкладене повідомлення на {scheduled_label} додано у {success_count} з {total} груп"
        else:
            log_event(
                level,
                "Send",
                f"Відправлено у {success_count} з {total} груп; файлів: {len(file_data_list)}; наліпок: {len(sticker_file_ids)}; час: {elapsed} с"
            )
            response_message = f"Повідомлення відправлено у {success_count} з {total} груп"

        return {
            "message": response_message,
            "results": results,
            "elapsed_seconds": elapsed,
            "scheduled_for": parsed_schedule_date.isoformat(timespec="minutes") if parsed_schedule_date else None,
        }

    finally:
        if conversion_temp_dir and os.path.exists(conversion_temp_dir):
            shutil.rmtree(conversion_temp_dir, ignore_errors=True)
        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)


# ==========================================
# ЄДИНИЙ СПИСОК ВІДКЛАДЕНИХ ПОВІДОМЛЕНЬ TELEGRAM
# ==========================================

class ScheduledMessageUpdateRequest(BaseModel):
    """Запит на перенесення часу або редагування тексту відкладеного повідомлення в Telegram."""
    schedule_date: str
    text: Optional[str] = None


def _chat_id_for_telegram(raw_chat_id):
    try:
        return int(raw_chat_id)
    except (TypeError, ValueError):
        return raw_chat_id


def _describe_raw_media(media) -> tuple[bool, Optional[str]]:
    """Визначає тип медіа для сирого повідомлення Pyrogram із GetScheduledHistory."""
    if not media:
        return False, None
    cls_name = type(media).__name__
    if cls_name == "MessageMediaEmpty":
        return False, None
    if cls_name == "MessageMediaPhoto":
        return True, "photo"
    if cls_name == "MessageMediaDocument":
        doc = getattr(media, "document", None)
        attrs = getattr(doc, "attributes", None) or []
        for attr in attrs:
            attr_name = type(attr).__name__
            if attr_name == "DocumentAttributeSticker":
                return True, "sticker"
            if attr_name == "DocumentAttributeVideo":
                return True, "video"
            if attr_name == "DocumentAttributeAudio":
                return True, "audio"
        return True, "document"
    if cls_name == "MessageMediaWebPage":
        return False, None
    return True, "media"


async def _fetch_group_scheduled_messages(client, group: Group) -> list[dict]:
    """Отримує список відкладених повідомлень для однієї групи Telegram."""
    chat_id = _chat_id_for_telegram(group.telegram_id)
    peer = await client.resolve_peer(chat_id)
    history = await client.invoke(raw.functions.messages.GetScheduledHistory(peer=peer, hash=0))
    raw_messages = getattr(history, "messages", None) or []
    items = []
    for msg in raw_messages:
        msg_id = getattr(msg, "id", None)
        msg_date_ts = getattr(msg, "date", None)
        if msg_id is None or not msg_date_ts:
            continue
        has_media, media_type = _describe_raw_media(getattr(msg, "media", None))
        dt = datetime.fromtimestamp(int(msg_date_ts))
        items.append({
            "message_id": int(msg_id),
            "group_id": group.id,
            "group_name": group.name,
            "telegram_id": str(group.telegram_id),
            "text": getattr(msg, "message", "") or "",
            "date": dt.isoformat(timespec="minutes"),
            "timestamp": int(msg_date_ts),
            "has_media": has_media,
            "media_type": media_type,
        })
    return items


@router.get("/scheduled")
async def list_telegram_scheduled_messages(
    group_id: Optional[int] = Query(None),
    category_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
):
    """Повертає єдиний список усіх відкладених повідомлень Telegram по групах."""
    if not pyrogram_manager.is_connected:
        return {
            "connected": False,
            "items": [],
            "checked_groups": 0,
            "errors_count": 0,
            "message": "Telegram не підключено. Авторизуйтесь у Налаштуваннях.",
        }

    query = db.query(Group)
    if group_id is not None:
        query = query.filter(Group.id == group_id)
    elif category_id is not None:
        if category_id == 0:
            query = query.filter(Group.category_id.is_(None))
        else:
            query = query.filter(Group.category_id == category_id)
    groups = query.order_by(Group.name.asc()).all()

    # Зв'язуємо відкладені повідомлення з авторозсилками, щоб користувач бачив їх походження
    auto_links = {}
    for am in db.query(AutoMessage).filter(AutoMessage.scheduled_message_id.isnot(None)).all():
        auto_links[(am.group_id, int(am.scheduled_message_id))] = am.id

    client = pyrogram_manager.client
    semaphore = asyncio.Semaphore(4)
    errors_count = 0
    flood_limited = False

    async def inspect_one(group: Group, index: int):
        nonlocal errors_count, flood_limited
        if flood_limited:
            return []
        async with semaphore:
            if flood_limited:
                return []
            if index > 0:
                await asyncio.sleep(0.04)
            try:
                return await _fetch_group_scheduled_messages(client, group)
            except FloodWait as error:
                flood_limited = True
                errors_count += 1
                log_event("WARNING", "Scheduled", f"Telegram FloodWait ({error.value} с) під час читання відкладених")
                return []
            except Exception:
                errors_count += 1
                return []

    batches = await asyncio.gather(*[inspect_one(group, idx) for idx, group in enumerate(groups)])
    items = []
    for batch in batches:
        for item in batch:
            item["auto_message_id"] = auto_links.get((item["group_id"], item["message_id"]))
            items.append(item)

    items.sort(key=lambda entry: (entry.get("timestamp", 0), entry.get("group_name", ""), entry.get("message_id", 0)))

    return {
        "connected": True,
        "items": items,
        "checked_groups": len(groups),
        "errors_count": errors_count,
        "partial": flood_limited,
    }


@router.put("/scheduled/{group_id}/{message_id}")
async def update_telegram_scheduled_message(
    group_id: int,
    message_id: int,
    payload: ScheduledMessageUpdateRequest,
    db: Session = Depends(get_db),
):
    """Переносить дату/час (та за потреби текст) відкладеного повідомлення прямо в Telegram."""
    if not pyrogram_manager.is_connected:
        raise HTTPException(status_code=400, detail="Telegram не підключено. Авторизуйтесь у Налаштуваннях.")

    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Групу не знайдено")

    parsed_schedule_date = _parse_schedule_date(payload.schedule_date)
    if not parsed_schedule_date:
        raise HTTPException(status_code=400, detail="Вкажіть нову дату та час відкладеного повідомлення")

    client = pyrogram_manager.client
    chat_id = _chat_id_for_telegram(group.telegram_id)
    try:
        peer = await client.resolve_peer(chat_id)
    except Exception:
        await pyrogram_manager.warm_dialogs_now(limit=1000, min_interval=10)
        try:
            peer = await client.resolve_peer(chat_id)
        except Exception as error:
            raise HTTPException(status_code=404, detail=f"Не вдалося знайти чат групи в Telegram: {_error_text(error)}") from error

    edit_kwargs = {
        "peer": peer,
        "id": int(message_id),
        "schedule_date": int(parsed_schedule_date.timestamp()),
    }
    if payload.text is not None:
        edit_kwargs["message"] = payload.text

    try:
        await client.invoke(raw.functions.messages.EditMessage(**edit_kwargs))
    except RPCError as error:
        if "MESSAGE_NOT_MODIFIED" not in str(error).upper():
            raise HTTPException(status_code=502, detail=_error_text(error)) from error
    except Exception as error:
        raise HTTPException(status_code=502, detail=_error_text(error)) from error

    # Якщо це повідомлення належало авторозсилці — синхронізуємо час і текст у локальній БД
    linked = db.query(AutoMessage).filter(
        AutoMessage.group_id == group.id,
        AutoMessage.scheduled_message_id == int(message_id),
    ).first()
    if linked:
        iso_target = parsed_schedule_date.isoformat(timespec="minutes")
        linked.scheduled_target_at = iso_target
        linked.last_scheduled_for = iso_target
        if payload.text is not None and payload.text.strip():
            linked.message = payload.text.strip()
        db.commit()

    log_event(
        "INFO",
        "Scheduled",
        f"Відкладене повідомлення #{message_id} у '{group.name}' перенесено на {parsed_schedule_date.strftime('%d.%m.%Y %H:%M')}",
    )
    return {
        "ok": True,
        "message": f"Перенесено на {parsed_schedule_date.strftime('%d.%m.%Y о %H:%M')}",
        "date": parsed_schedule_date.isoformat(timespec="minutes"),
        "timestamp": int(parsed_schedule_date.timestamp()),
    }


@router.delete("/scheduled/{group_id}/{message_id}")
async def delete_telegram_scheduled_message(
    group_id: int,
    message_id: int,
    db: Session = Depends(get_db),
):
    """Видаляє відкладене повідомлення з Telegram та очищує прив'язку в БД, якщо вона була."""
    if not pyrogram_manager.is_connected:
        raise HTTPException(status_code=400, detail="Telegram не підключено. Авторизуйтесь у Налаштуваннях.")

    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Групу не знайдено")

    client = pyrogram_manager.client
    chat_id = _chat_id_for_telegram(group.telegram_id)
    try:
        peer = await client.resolve_peer(chat_id)
    except Exception:
        await pyrogram_manager.warm_dialogs_now(limit=1000, min_interval=10)
        try:
            peer = await client.resolve_peer(chat_id)
        except Exception as error:
            raise HTTPException(status_code=404, detail=f"Не вдалося знайти чат групи в Telegram: {_error_text(error)}") from error

    try:
        await client.invoke(raw.functions.messages.DeleteScheduledMessages(peer=peer, id=[int(message_id)]))
    except Exception as error:
        raise HTTPException(status_code=502, detail=_error_text(error)) from error

    linked = db.query(AutoMessage).filter(
        AutoMessage.group_id == group.id,
        AutoMessage.scheduled_message_id == int(message_id),
    ).first()
    if linked:
        linked.scheduled_message_id = None
        linked.scheduled_target_at = None
        linked.last_scheduled_for = None
        db.commit()

    log_event("INFO", "Scheduled", f"Видалено відкладене повідомлення #{message_id} у '{group.name}'")
    return {"ok": True, "message": "Відкладене повідомлення видалено з Telegram"}
