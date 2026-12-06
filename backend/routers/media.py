import logging
import uuid

from fastapi import APIRouter, UploadFile, File, HTTPException, Depends, Response, Request
from sqlalchemy.orm import Session

from backend.database.connection import get_db
from backend.database.models.media_file import MediaFile
from backend.services.storage_service import (
    StorageServiceError,
    delete_blob,
    download_bytes,
    get_media_bucket,
    is_gcs_media_enabled,
    mime_to_extension,
    upload_bytes,
)
from backend.utils.auth import get_current_user
from backend.utils.rate_limit import limiter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/media", tags=["media"])

ALLOWED_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif", "application/pdf"}
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB

def is_valid_file_signature(content: bytes, content_type: str) -> bool:
    """ Valida la firma binaria real (magic bytes) del archivo para evitar suplantación de tipo. """
    if len(content) < 4:
        return False
    # JPEG (FF D8 FF)
    if content_type == "image/jpeg" and content[:3] == b"\xff\xd8\xff":
        return True
    # PNG (89 50 4E 47)
    if content_type == "image/png" and content[:4] == b"\x89PNG":
        return True
    # GIF (GIF87a / GIF89a)
    if content_type == "image/gif" and content[:4] in (b"GIF8", b"GIF7"):
        return True
    # WEBP (RIFF....WEBP)
    if content_type == "image/webp" and len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return True
    # PDF (%PDF)
    if content_type == "application/pdf" and content[:4] == b"%PDF":
        return True
    return False

@router.post("/upload")
@limiter.limit("15/minute")
async def upload_media_file(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    if not file.content_type or file.content_type not in ALLOWED_TYPES:
        raise HTTPException(
            status_code=400, 
            detail=f"Formato de archivo no permitido ({file.content_type}). Usa JPG, PNG, WEBP, GIF o PDF."
        )

    content = await file.read()
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=400, 
            detail="El archivo no debe superar los 10 MB."
        )

    # Validar firma binaria real (Magic Bytes) para impedir archivos ejecutables o scripts disfrazados
    if not is_valid_file_signature(content, file.content_type):
        raise HTTPException(
            status_code=400,
            detail="El contenido del archivo no coincide con un formato de imagen o PDF legítimo."
        )

    content_size = len(content)
    if is_gcs_media_enabled():
        bucket = get_media_bucket()
        object_name = f"media/{uuid.uuid4().hex}{mime_to_extension(file.content_type)}"
        try:
            upload_bytes(
                bucket_name=bucket,
                object_name=object_name,
                content=content,
                content_type=file.content_type,
                cache_control="public, max-age=31536000, immutable",
            )
        except StorageServiceError:
            raise HTTPException(
                status_code=503,
                detail="Error temporal al almacenar archivo multimedia.",
            )

        media = MediaFile(
            filename=file.filename or "uploaded_image",
            mime_type=file.content_type or "image/jpeg",
            file_bytes=None,
            gcs_bucket=bucket,
            gcs_object_name=object_name,
            size_bytes=content_size,
        )
        try:
            db.add(media)
            db.commit()
            db.refresh(media)
        except Exception:
            db.rollback()
            delete_blob(bucket, object_name)
            raise HTTPException(
                status_code=500,
                detail="Error al registrar el archivo multimedia en base de datos.",
            )
        storage_backend = "gcs"
    else:
        media = MediaFile(
            filename=file.filename or "uploaded_image",
            mime_type=file.content_type or "image/jpeg",
            file_bytes=content,
            size_bytes=content_size,
        )
        db.add(media)
        db.commit()
        db.refresh(media)
        storage_backend = "db"

    media_url = f"/api/media/{media.id}"
    return {
        "url": media_url,
        "id": media.id,
        "filename": media.filename,
        "storage": storage_backend,
        "size_bytes": content_size,
    }


@router.get("/{media_id}")
def get_media_file(media_id: int, request: Request, db: Session = Depends(get_db)):
    etag = f'"media-{media_id}"'
    if request.headers.get("if-none-match") == etag:
        return Response(
            status_code=304,
            headers={
                "ETag": etag,
                "Cache-Control": "public, max-age=31536000, immutable",
            },
        )

    media = db.query(MediaFile).filter(MediaFile.id == media_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="Archivo no encontrado.")

    gcs_object_name = media.gcs_object_name
    gcs_bucket = media.gcs_bucket
    mime_type = media.mime_type
    file_bytes = None

    if gcs_object_name:
        try:
            file_bytes = download_bytes(gcs_bucket or get_media_bucket(), gcs_object_name)
        except StorageServiceError:
            db.expunge(media)
            raise HTTPException(
                status_code=503,
                detail="Error temporal al leer archivo multimedia.",
            )
        if file_bytes is None:
            raw = media.file_bytes
            file_bytes = bytes(raw) if raw is not None else None
    else:
        raw = media.file_bytes
        file_bytes = bytes(raw) if raw is not None else None

    # Expunge large binary object from SQLAlchemy identity map without closing shared session
    db.expunge(media)

    if file_bytes is None:
        raise HTTPException(status_code=404, detail="Contenido del archivo no encontrado.")

    return Response(
        content=file_bytes,
        media_type=mime_type,
        headers={
            "ETag": etag,
            "Cache-Control": "public, max-age=31536000, immutable",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "X-Content-Type-Options": "nosniff",
        },
    )

