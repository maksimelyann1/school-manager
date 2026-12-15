# API для управління групами
import asyncio
import os
import time
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from typing import List
from pyrogram.errors import FloodWait, RPCError
from pyrogram.enums import ChatType

from app_paths import ensure_runtime_data_dir
from database import get_db
from models import Category, Group, BotSettings
from schemas import GroupBulkCategoryUpdate, GroupCreate, GroupResponse
from pyrogram_client import pyrogram_manager

router = APIRouter(prefix="/groups", tags=["Групи"])

AVATAR_CACHE_TTL_SECONDS = 7 * 24 * 3600
AVATAR_MISSING_TTL_SECONDS = 30 * 60
_avatar_download_semaphore = asyncio.Semaphore(2)
_avatar_missing_until: dict[int, float] = {}


def _avatar_cache_dir() -> str:
    path = os.path.join(ensure_runtime_data_dir(), "group_avatars")
    os.makedirs(path, exist_ok=True)
    return path


def _avatar_cache_path(group_id: int) -> str:
    return os.path.join(_avatar_cache_dir(), f"{int(group_id)}.jpg")


def _parse_telegram_chat_id(raw_id: str):
    value = str(raw_id or "").strip()
    if value and (value.isdigit() or (value.startswith("-") and value[1:].isdigit())):
        return int(value)
    return value


def _remove_cached_avatar(group_id: int):
    _avatar_missing_until.pop(group_id, None)
    try:
        path = _avatar_cache_path(group_id)
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


async def sync_telegram_groups(db: Session) -> dict:
    """Синхронізувати групи з Telegram через Pyrogram."""
    if not pyrogram_manager.is_connected:
        raise HTTPException(status_code=400, detail="Telegram не підключено. Авторизуйтесь в Налаштуваннях.")

    client = pyrogram_manager.client
    added_count = 0
    updated_count = 0

    try:
        # Отримуємо всі діалоги (групи, канали, чати)
        async for dialog in client.get_dialogs():
            chat = dialog.chat

            # Беремо тільки групи, супергрупи та канали
            if chat.type not in [ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL]:
                continue

            chat_id = str(chat.id)
            title = (chat.title or "Без назви").strip()

            # Перевіряємо чи є вже така група в базі за telegram_id
            existing = db.query(Group).filter(Group.telegram_id == chat_id).first()
            if not existing:
                new_group = Group(name=title, telegram_id=chat_id)
                db.add(new_group)
                added_count += 1
                print(f"[Sync] ➕ Додано: {title} ({chat_id})")
            elif existing.name != title:
                old_name = existing.name
                existing.name = title
                updated_count += 1
                print(f"[Sync] ✏️ Оновлено назву: '{old_name}' -> '{title}' ({chat_id})")

        if added_count > 0 or updated_count > 0:
            db.commit()

        _avatar_missing_until.clear()
        print(f"[Sync] Синхронізація завершена: додано {added_count}, оновлено {updated_count}")
        return {"message": "Синхронізація успішна", "added_count": added_count, "updated_count": updated_count}

    except FloodWait as e:
        raise HTTPException(status_code=429, detail=f"Telegram просить зачекати {e.value}с")
    except RPCError as e:
        raise HTTPException(status_code=500, detail=f"Помилка Telegram: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Помилка синхронізації: {str(e)}")


@router.post("/sync")
async def sync_groups(db: Session = Depends(get_db)):
    """Синхронізувати групи з Telegram через Pyrogram (знаходить всі групи/канали)"""
    return await sync_telegram_groups(db)


@router.get("/")
def get_all_groups(db: Session = Depends(get_db)):
    """Отримати всі групи з назвою категорії"""
    groups = db.query(Group).all()
    result = []
    for g in groups:
        group_dict = {
            "id": g.id,
            "name": g.name,
            "telegram_id": g.telegram_id,
            "lesson_time": g.lesson_time,
            "lesson_day": g.lesson_day,
            "category_id": g.category_id,
            "category_name": g.category.name if g.category else None
        }
        result.append(group_dict)
    return result


@router.patch("/bulk-category")
def update_groups_category(payload: GroupBulkCategoryUpdate, db: Session = Depends(get_db)):
    """Масово перенести групи/канали в категорію або прибрати категорію."""
    group_ids = list(dict.fromkeys(payload.group_ids or []))
    if not group_ids:
        raise HTTPException(status_code=400, detail="Виберіть хоча б одну групу")

    if payload.category_id is not None:
        category = db.query(Category).filter(Category.id == payload.category_id).first()
        if not category:
            raise HTTPException(status_code=404, detail="Категорію не знайдено")

    groups = db.query(Group).filter(Group.id.in_(group_ids)).all()
    found_ids = {group.id for group in groups}
    missing_ids = [group_id for group_id in group_ids if group_id not in found_ids]
    if missing_ids:
        raise HTTPException(status_code=404, detail=f"Групи не знайдено: {missing_ids}")

    for group in groups:
        group.category_id = payload.category_id

    db.commit()
    return {
        "message": "Категорію груп оновлено",
        "updated_count": len(groups),
        "category_id": payload.category_id,
    }


@router.get("/{group_id}/avatar")
async def get_group_avatar(
    group_id: int,
    refresh: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    """Повертає круглу аватарку групи з локального кешу або завантажує її з Telegram."""
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Групу не знайдено")

    cache_path = _avatar_cache_path(group.id)
    now_ts = time.time()
    if not refresh and os.path.isfile(cache_path):
        try:
            age = now_ts - os.path.getmtime(cache_path)
            if age < AVATAR_CACHE_TTL_SECONDS and os.path.getsize(cache_path) > 0:
                return FileResponse(
                    cache_path,
                    media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=86400"},
                )
        except OSError:
            pass

    if not refresh and _avatar_missing_until.get(group.id, 0) > now_ts:
        raise HTTPException(status_code=404, detail="Аватарка групи відсутня")

    if not pyrogram_manager.is_connected or not pyrogram_manager.client:
        if os.path.isfile(cache_path) and os.path.getsize(cache_path) > 0:
            return FileResponse(
                cache_path,
                media_type="image/jpeg",
                headers={"Cache-Control": "public, max-age=3600"},
            )
        raise HTTPException(status_code=404, detail="Telegram не підключено")

    client = pyrogram_manager.client
    chat_ref = _parse_telegram_chat_id(group.telegram_id)
    tmp_path = f"{cache_path}.{os.getpid()}.{int(now_ts * 1000)}.tmp"

    async with _avatar_download_semaphore:
        # Повторно перевіряємо кеш, якщо інший паралельний запит уже завантажив файл
        if not refresh and os.path.isfile(cache_path):
            try:
                if (time.time() - os.path.getmtime(cache_path)) < AVATAR_CACHE_TTL_SECONDS and os.path.getsize(cache_path) > 0:
                    return FileResponse(
                        cache_path,
                        media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"},
                    )
            except OSError:
                pass

        try:
            try:
                chat = await client.get_chat(chat_ref)
            except Exception:
                await pyrogram_manager.warm_dialogs_now(limit=500, min_interval=30)
                chat = await client.get_chat(chat_ref)

            photo = getattr(chat, "photo", None)
            file_id = getattr(photo, "small_file_id", None) or getattr(photo, "big_file_id", None)
            if not file_id:
                _avatar_missing_until[group.id] = time.time() + AVATAR_MISSING_TTL_SECONDS
                raise HTTPException(status_code=404, detail="У групи немає аватарки")

            downloaded = await client.download_media(file_id, file_name=tmp_path)
            if not downloaded or not os.path.isfile(downloaded) or os.path.getsize(downloaded) == 0:
                _avatar_missing_until[group.id] = time.time() + AVATAR_MISSING_TTL_SECONDS
                raise HTTPException(status_code=404, detail="Не вдалося завантажити аватарку")

            os.replace(downloaded, cache_path)
            _avatar_missing_until.pop(group.id, None)
            return FileResponse(
                cache_path,
                media_type="image/jpeg",
                headers={"Cache-Control": "public, max-age=86400"},
            )
        except HTTPException:
            raise
        except FloodWait as err:
            _avatar_missing_until[group.id] = time.time() + max(60, int(getattr(err, "value", 60)))
            if os.path.isfile(cache_path) and os.path.getsize(cache_path) > 0:
                return FileResponse(cache_path, media_type="image/jpeg")
            raise HTTPException(status_code=404, detail="Тимчасове обмеження Telegram")
        except Exception:
            _avatar_missing_until[group.id] = time.time() + AVATAR_MISSING_TTL_SECONDS
            if os.path.isfile(cache_path) and os.path.getsize(cache_path) > 0:
                return FileResponse(cache_path, media_type="image/jpeg")
            raise HTTPException(status_code=404, detail="Аватарка недоступна")
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass


@router.get("/{group_id}", response_model=GroupResponse)
def get_group(group_id: int, db: Session = Depends(get_db)):
    """Отримати групу за ID"""
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Групу не знайдено")
    return group


@router.post("/", response_model=GroupResponse)
def create_group(group: GroupCreate, db: Session = Depends(get_db)):
    """Створити нову групу"""
    db_group = Group(**group.model_dump())
    db.add(db_group)
    db.commit()
    db.refresh(db_group)
    return db_group


@router.put("/{group_id}", response_model=GroupResponse)
def update_group(group_id: int, group: GroupCreate, db: Session = Depends(get_db)):
    """Оновити групу"""
    db_group = db.query(Group).filter(Group.id == group_id).first()
    if not db_group:
        raise HTTPException(status_code=404, detail="Групу не знайдено")
    
    for key, value in group.model_dump().items():
        setattr(db_group, key, value)
    
    db.commit()
    db.refresh(db_group)
    return db_group


@router.delete("/{group_id}")
def delete_group(group_id: int, db: Session = Depends(get_db)):
    """Видалити групу"""
    db_group = db.query(Group).filter(Group.id == group_id).first()
    if not db_group:
        raise HTTPException(status_code=404, detail="Групу не знайдено")
    
    db.delete(db_group)
    db.commit()
    _remove_cached_avatar(group_id)
    return {"message": "Групу видалено"}
