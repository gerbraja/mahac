import logging
import uuid
from typing import Dict, List

from sqlalchemy import or_
from sqlalchemy.orm import Session

from backend.database.models.compliance_record import ComplianceRecord
from backend.database.models.media_file import MediaFile
from backend.services.storage_service import (
    blob_exists_with_size,
    delete_blob,
    get_kyc_bucket,
    get_media_bucket,
    is_gcs_kyc_enabled,
    is_gcs_media_enabled,
    mime_to_extension,
    upload_bytes,
)

logger = logging.getLogger(__name__)

KYC_MIGRATION_SLOTS = (
    ("rut", "rut_file_bytes", "rut_gcs_path", "rut_mime_type"),
    ("cedula", "cedula_file_bytes", "cedula_gcs_path", "cedula_mime_type"),
    ("bank", "bank_file_bytes", "bank_gcs_path", "bank_mime_type"),
    ("photo", "profile_photo_file_bytes", "profile_photo_gcs_path", "profile_photo_mime_type"),
)


def _kyc_pending_filter():
    return or_(
        ComplianceRecord.rut_file_bytes.isnot(None),
        ComplianceRecord.cedula_file_bytes.isnot(None),
        ComplianceRecord.bank_file_bytes.isnot(None),
        ComplianceRecord.profile_photo_file_bytes.isnot(None),
    )


def migrate_blobs_to_gcs(
    db: Session,
    *,
    migrate_media: bool = True,
    migrate_kyc: bool = True,
    batch_size: int = 25,
    dry_run: bool = True,
) -> Dict:
    """
    Safely migrate legacy BYTEA binary columns from PostgreSQL to GCS.
    DB columns are nulled out ONLY after verifying the uploaded GCS blob size matches.
    """
    safe_batch = max(1, min(int(batch_size), 200))

    media_stats: Dict = {
        "enabled": bool(migrate_media),
        "scanned": 0,
        "migrated": 0,
        "bytes_freed": 0,
        "remaining_in_db": 0,
        "errors": [],
    }
    kyc_stats: Dict = {
        "enabled": bool(migrate_kyc),
        "records_scanned": 0,
        "documents_migrated": 0,
        "bytes_freed": 0,
        "remaining_records_in_db": 0,
        "errors": [],
    }

    if migrate_media:
        media_ids = [
            row[0]
            for row in (
                db.query(MediaFile.id)
                .filter(MediaFile.file_bytes.isnot(None))
                .order_by(MediaFile.id.asc())
                .limit(safe_batch)
                .all()
            )
        ]

        if not dry_run and media_ids and not is_gcs_media_enabled():
            raise ValueError("GCS para media no está habilitado")

        for media_id in media_ids:
            media = db.query(MediaFile).filter(MediaFile.id == media_id).first()
            if not media:
                continue
            raw = media.file_bytes
            if raw is None:
                db.expunge(media)
                continue

            raw_bytes = bytes(raw)
            byte_len = len(raw_bytes)
            media_stats["scanned"] += 1

            if dry_run:
                media_stats["bytes_freed"] += byte_len
                db.expunge(media)
                continue

            bucket = media.gcs_bucket or get_media_bucket()
            ext = mime_to_extension(media.mime_type or "")
            is_new_object = not bool(media.gcs_object_name)
            object_name = media.gcs_object_name or f"media/migrated_{media.id}_{uuid.uuid4().hex[:12]}{ext}"

            try:
                upload_bytes(
                    bucket_name=bucket,
                    object_name=object_name,
                    content=raw_bytes,
                    content_type=media.mime_type or "application/octet-stream",
                    cache_control="public, max-age=31536000, immutable",
                )
                if not blob_exists_with_size(bucket, object_name, byte_len):
                    raise RuntimeError(
                        f"Verificación de tamaño en GCS falló para media_id={media.id}"
                    )

                media.gcs_bucket = bucket
                media.gcs_object_name = object_name
                media.size_bytes = byte_len
                media.file_bytes = None
                db.commit()
                db.expunge(media)

                media_stats["migrated"] += 1
                media_stats["bytes_freed"] += byte_len
            except Exception as exc:
                db.rollback()
                if is_new_object:
                    delete_blob(bucket, object_name)
                logger.error("Media blob migration failed for id=%s: %s", media_id, exc)
                media_stats["errors"].append(f"media:{media_id}: {exc}")

        media_stats["remaining_in_db"] = (
            db.query(MediaFile.id).filter(MediaFile.file_bytes.isnot(None)).count()
        )

    if migrate_kyc:
        record_ids: List[int] = [
            row[0]
            for row in (
                db.query(ComplianceRecord.id)
                .filter(_kyc_pending_filter())
                .order_by(ComplianceRecord.id.asc())
                .limit(safe_batch)
                .all()
            )
        ]

        kyc_bucket = None
        if not dry_run and record_ids:
            if not is_gcs_kyc_enabled():
                raise ValueError("GCS privado para KYC no está habilitado")
            kyc_bucket = get_kyc_bucket()

        for record_id in record_ids:
            record = db.query(ComplianceRecord).filter(ComplianceRecord.id == record_id).first()
            if not record:
                continue

            kyc_stats["records_scanned"] += 1

            for doc_type, bytes_attr, path_attr, mime_attr in KYC_MIGRATION_SLOTS:
                raw = getattr(record, bytes_attr)
                if raw is None:
                    continue

                raw_bytes = bytes(raw)
                byte_len = len(raw_bytes)

                if dry_run:
                    kyc_stats["bytes_freed"] += byte_len
                    continue

                mime_type = getattr(record, mime_attr) or "application/octet-stream"
                ext = mime_to_extension(mime_type)
                existing_path = getattr(record, path_attr)
                is_new_object = not bool(existing_path)
                object_name = (
                    existing_path
                    or f"kyc/{record.user_id}/{record.id}/{doc_type}_{uuid.uuid4().hex[:12]}{ext}"
                )

                try:
                    upload_bytes(
                        bucket_name=kyc_bucket,
                        object_name=object_name,
                        content=raw_bytes,
                        content_type=mime_type,
                        cache_control="private, no-store",
                    )
                    if not blob_exists_with_size(kyc_bucket, object_name, byte_len):
                        raise RuntimeError(
                            f"Verificación de tamaño en GCS falló para compliance_record={record.id} ({doc_type})"
                        )

                    setattr(record, path_attr, object_name)
                    setattr(record, bytes_attr, None)
                    db.commit()

                    kyc_stats["documents_migrated"] += 1
                    kyc_stats["bytes_freed"] += byte_len
                except Exception as exc:
                    db.rollback()
                    if is_new_object:
                        delete_blob(kyc_bucket, object_name)
                    logger.error(
                        "KYC blob migration failed for record=%s doc=%s: %s",
                        record_id,
                        doc_type,
                        exc,
                    )
                    kyc_stats["errors"].append(f"kyc:{record_id}:{doc_type}: {exc}")

            db.expunge(record)

        kyc_stats["remaining_records_in_db"] = (
            db.query(ComplianceRecord.id).filter(_kyc_pending_filter()).count()
        )

    return {
        "dry_run": dry_run,
        "batch_size": safe_batch,
        "media": media_stats,
        "kyc": kyc_stats,
        "vacuum_note": (
            "Tras confirmar remaining == 0 en producción, ejecutar en PostgreSQL: "
            "VACUUM (VERBOSE) media_files, compliance_records; "
            "(o VACUUM FULL en ventana de mantenimiento para devolver disco al SO)."
        ),
    }
