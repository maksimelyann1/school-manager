"""REST API вбудованого ШІ-агента School Manager (/api/ai-agent)."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from database import get_db
from models import AiAgentChat, AiAgentMessage, AiAgentPendingAction, ParentReportSettings
from services.ai_agent import (
    AVAILABLE_AGENT_MODELS,
    DEFAULT_MODEL,
    _now_iso,
    execute_pending_action,
    run_agent_turn,
    serialize_message,
    serialize_pending_action,
)

router = APIRouter(prefix="/ai-agent", tags=["ШІ-агент"])


class CreateChatRequest(BaseModel):
    title: str | None = None


class SendAgentMessageRequest(BaseModel):
    message: str
    model: str | None = None


class ConfirmActionRequest(BaseModel):
    message: str | None = None
    schedule_date: str | None = None


class UpdateAgentModelRequest(BaseModel):
    model: str


def _serialize_chat_summary(chat: AiAgentChat, db: Session) -> dict:
    pending_count = (
        db.query(AiAgentPendingAction)
        .filter(
            AiAgentPendingAction.chat_id == chat.id,
            AiAgentPendingAction.status == "pending",
        )
        .count()
    )
    return {
        "id": chat.id,
        "title": chat.title,
        "created_at": chat.created_at,
        "updated_at": chat.updated_at,
        "pending_count": pending_count,
    }


@router.get("/status")
def get_agent_status(db: Session = Depends(get_db)):
    """Повертає готовність Google AI API ключа, активну модель і список доступних моделей."""
    settings = db.query(ParentReportSettings).first()
    api_key = ((settings.google_ai_api_key if settings else "") or "").strip()
    current_model = ((settings.google_ai_model if settings else "") or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    models = list(AVAILABLE_AGENT_MODELS)
    if all(item["value"] != current_model for item in models):
        models.insert(0, {"value": current_model, "label": current_model})
    return {
        "configured": bool(api_key),
        "model": current_model,
        "models": models,
    }


@router.put("/model")
def update_agent_model(payload: UpdateAgentModelRequest, db: Session = Depends(get_db)):
    """Перемикає активну модель Google AI прямо з панелі ШІ-агента."""
    model = str(payload.model or "").strip()
    if not model:
        raise HTTPException(400, "Вкажіть назву моделі")
    from routers.parents_report import _get_or_create_settings
    settings = _get_or_create_settings(db)
    settings.google_ai_model = model
    settings.updated_at = _now_iso()
    db.commit()
    return {"ok": True, "model": model}


@router.get("/chats")
def list_agent_chats(db: Session = Depends(get_db)):
    """Повертає список збережених діалогів із ШІ-агентом (від найсвіжіших)."""
    chats = db.query(AiAgentChat).order_by(AiAgentChat.updated_at.desc(), AiAgentChat.id.desc()).limit(40).all()
    return {"chats": [_serialize_chat_summary(chat, db) for chat in chats]}


@router.post("/chats")
def create_agent_chat(payload: CreateChatRequest | None = None, db: Session = Depends(get_db)):
    """Створює новий діалог із ШІ-агентом."""
    now_iso = _now_iso()
    title = (payload.title.strip() if payload and payload.title else "") or "Новий чат"
    chat = AiAgentChat(title=title, created_at=now_iso, updated_at=now_iso)
    db.add(chat)
    db.commit()
    db.refresh(chat)
    return {
        "chat": _serialize_chat_summary(chat, db),
        "messages": [],
        "pending_actions": [],
    }


@router.get("/chats/{chat_id}")
def get_agent_chat(chat_id: int, db: Session = Depends(get_db)):
    """Повертає історію повідомлень та картки підтвердження обраного діалогу."""
    chat = db.get(AiAgentChat, chat_id)
    if not chat:
        raise HTTPException(404, "Чат не знайдено")
    messages = (
        db.query(AiAgentMessage)
        .filter(AiAgentMessage.chat_id == chat.id)
        .order_by(AiAgentMessage.id.asc())
        .all()
    )
    actions = (
        db.query(AiAgentPendingAction)
        .filter(AiAgentPendingAction.chat_id == chat.id)
        .order_by(AiAgentPendingAction.id.asc())
        .all()
    )
    return {
        "chat": _serialize_chat_summary(chat, db),
        "messages": [serialize_message(m) for m in messages],
        "pending_actions": [serialize_pending_action(a) for a in actions],
    }


@router.delete("/chats/{chat_id}")
def delete_agent_chat(chat_id: int, db: Session = Depends(get_db)):
    """Видаляє діалог разом з історією та картками дій."""
    chat = db.get(AiAgentChat, chat_id)
    if not chat:
        raise HTTPException(404, "Чат не знайдено")
    db.delete(chat)
    db.commit()
    return {"ok": True}


@router.post("/chats/{chat_id}/messages")
async def send_agent_message(
    chat_id: int,
    payload: SendAgentMessageRequest,
    db: Session = Depends(get_db),
):
    """Надсилає повідомлення ШІ-агенту, виконує потрібні інструменти й повертає відповідь."""
    chat = db.get(AiAgentChat, chat_id)
    if not chat:
        raise HTTPException(404, "Чат не знайдено")
    return await run_agent_turn(db, chat, payload.message, model_override=payload.model)


@router.post("/actions/{action_id}/confirm")
async def confirm_agent_action(
    action_id: int,
    payload: ConfirmActionRequest | None = None,
    db: Session = Depends(get_db),
):
    """Підтверджує та виконує небезпечну/зовнішню дію, запропоновану ШІ-агентом."""
    action = db.get(AiAgentPendingAction, action_id)
    if not action:
        raise HTTPException(404, "Дію не знайдено")
    resolved = await execute_pending_action(
        action,
        db,
        override_message=payload.message if payload else None,
        override_schedule_date=payload.schedule_date if payload else None,
    )
    return {
        "ok": True,
        "action": serialize_pending_action(resolved),
    }


@router.post("/actions/{action_id}/cancel")
def cancel_agent_action(action_id: int, db: Session = Depends(get_db)):
    """Скасовує запропоновану ШІ-агентом дію без виконання."""
    action = db.get(AiAgentPendingAction, action_id)
    if not action:
        raise HTTPException(404, "Дію не знайдено")
    if action.status != "pending":
        raise HTTPException(409, f"Цю дію вже оброблено ({action.status})")
    action.status = "cancelled"
    action.result_text = "Скасовано користувачем"
    action.resolved_at = _now_iso()
    db.commit()
    db.refresh(action)
    return {
        "ok": True,
        "action": serialize_pending_action(action),
    }
