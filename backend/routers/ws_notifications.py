from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from backend.utils.websocket_manager import manager
from backend.utils.auth import get_current_user, require_admin

router = APIRouter()


@router.websocket("/ws/notificaciones")
async def websocket_notifications(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            # Keep connection open and optionally read messages
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)
    except Exception:
        manager.disconnect(websocket)


@router.post("/api/notificacion")
async def enviar_notificacion(payload: dict, current_user=Depends(get_current_user)):
    """Endpoint to trigger a notification broadcast (Admin only)."""
    require_admin(current_user)
    await manager.broadcast(payload)
    return {"mensaje": "Notificación enviada"}
