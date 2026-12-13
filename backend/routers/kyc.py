
from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, Form, Request, Response, Query
from fastapi.responses import FileResponse
from sqlalchemy import func
from sqlalchemy.orm import Session, contains_eager
from typing import Optional
from pydantic import BaseModel
from ..database.connection import get_db
from ..database.models.user import User
from ..database.models.compliance_record import ComplianceRecord
from ..utils.auth import get_current_user, verify_country_admin_scope
from ..utils.pagination import (
    apply_pagination_headers,
    build_paginated_payload,
    resolve_pagination,
)
from ..utils.rate_limit import limiter
from ..services.cloud_tasks_service import (
    enqueue_kyc_ai_task,
    is_cloud_tasks_enabled,
    is_kyc_async_ai_enabled,
)
from ..services.kyc_ai_service import validate_documents_with_gemini
from ..services.storage_service import (
    StorageServiceError,
    delete_blob,
    download_bytes,
    get_kyc_bucket,
    is_gcs_kyc_enabled,
    mime_to_extension,
    upload_bytes,
)
import hmac
import hashlib
import logging
import json
import os
import time
import uuid

router = APIRouter(
    prefix="/api/kyc",
    tags=["KYC"],
    responses={404: {"description": "Not found"}},
)

logger = logging.getLogger(__name__)

# Directory to save uploaded files (ephemeral inside the Cloud Run instance)
UPLOAD_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "uploads"))
os.makedirs(UPLOAD_DIR, exist_ok=True)

MAX_KYC_FILE_SIZE = 10 * 1024 * 1024  # 10 MB

KYC_DOC_SLOTS = {
    "rut": ("rut_gcs_path", "rut_file_bytes", "rut_filename", "rut.pdf"),
    "cedula": ("cedula_gcs_path", "cedula_file_bytes", "cedula_filename", "cedula.jpg"),
    "bank": ("bank_gcs_path", "bank_file_bytes", "bank_filename", "bank_certificate.pdf"),
    "photo": ("profile_photo_gcs_path", "profile_photo_file_bytes", "profile_photo_filename", "profile_photo.jpg"),
}


def _detect_safe_kyc_mime(content: bytes) -> Optional[str]:
    """Validate real magic bytes of KYC uploads to prevent XSS/HTML/executable smuggling."""
    if not content or len(content) < 4:
        return None
    if content[:4] == b"%PDF":
        return "application/pdf"
    if content[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if content[:4] == b"\x89PNG":
        return "image/png"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None


async def _read_and_validate_kyc_upload(upload: UploadFile, label: str) -> tuple[bytes, str]:
    content = await upload.read(MAX_KYC_FILE_SIZE + 1)
    if len(content) == 0:
        raise HTTPException(status_code=400, detail=f"El archivo '{label}' está vacío.")
    if len(content) > MAX_KYC_FILE_SIZE:
        raise HTTPException(status_code=400, detail=f"El archivo '{label}' supera el límite máximo permitido de 10 MB.")
    safe_mime = _detect_safe_kyc_mime(content)
    if not safe_mime:
        raise HTTPException(
            status_code=400,
            detail=f"Formato no permitido para '{label}'. Solo se aceptan archivos PDF, JPG, PNG o WEBP válidos."
        )
    return content, safe_mime


def _build_signed_kyc_url(base_url: str, record_id: int, doc_type: str, ttl_seconds: int = 3600) -> str:
    exp = int(time.time()) + ttl_seconds
    sig = _sign_kyc_doc(record_id, doc_type, exp)
    return f"{base_url}/api/kyc/document/{record_id}/{doc_type}?exp={exp}&sig={sig}"

def try_decrypt_pdf(content: bytes, password: str) -> bytes:
    """
    Attempts to decrypt a password-protected PDF using the provided password.
    Returns the decrypted PDF bytes if successful, otherwise returns the original bytes.
    """
    if not content.startswith(b"%PDF"):
        return content
        
    try:
        import pypdf
        import io
        
        pdf_file = io.BytesIO(content)
        reader = pypdf.PdfReader(pdf_file)
        
        if reader.is_encrypted:
            logger.info("PDF document is encrypted. Attempting decryption...")
            clean_pwd = "".join(filter(str.isdigit, str(password)))
            status = reader.decrypt(clean_pwd)
            if status != 0:
                writer = pypdf.PdfWriter()
                for page in reader.pages:
                    writer.add_page(page)
                
                out_buf = io.BytesIO()
                writer.write(out_buf)
                decrypted_bytes = out_buf.getvalue()
                logger.info("PDF document successfully decrypted.")
                return decrypted_bytes
            else:
                logger.warning("PDF document decryption failed (password mismatch).")
    except Exception as e:
        logger.error(f"Error attempting to decrypt PDF: {str(e)}")
        
    return content


def evaluate_kyc_ai_result(
    validation_result: dict,
    input_data: dict,
) -> tuple[str, Optional[str], dict]:
    """Apply strict cross-checks against AI-extracted KYC fields."""
    details = (validation_result or {}).get("details", {}) or {}
    ai_status = "passed"
    mismatch_reason = None

    if (validation_result or {}).get("valid"):
        # Strict Bank Account Number Check (digits only)
        extracted_acc = "".join(filter(str.isdigit, details.get("bank_account_number") or ""))
        input_acc = "".join(filter(str.isdigit, input_data.get("input_bank_account_number") or ""))

        if not extracted_acc or extracted_acc != input_acc:
            ai_status = "mismatched"
            mismatch_reason = (
                f"El número de cuenta extraído del certificado bancario "
                f"({details.get('bank_account_number') or 'No encontrado'}) "
                f"no coincide con el número ingresado ({input_data.get('input_bank_account_number')})."
            )

        # Strict Document ID/NIT Check (digits only)
        if ai_status == "passed":
            extracted_nit = "".join(filter(str.isdigit, details.get("rut_nit") or ""))
            extracted_cedula_id = "".join(filter(str.isdigit, details.get("extracted_id_cedula") or ""))
            input_doc = "".join(filter(str.isdigit, input_data.get("input_document_id_rut") or ""))

            if len(extracted_nit) == len(input_doc) + 1 and extracted_nit[:-1] == input_doc:
                extracted_nit = extracted_nit[:-1]
            if len(extracted_cedula_id) == len(input_doc) + 1 and extracted_cedula_id[:-1] == input_doc:
                extracted_cedula_id = extracted_cedula_id[:-1]

            if (extracted_nit and extracted_nit != input_doc) or (
                extracted_cedula_id and extracted_cedula_id != input_doc
            ):
                mismatch_val = (
                    details.get("rut_nit")
                    if extracted_nit != input_doc
                    else details.get("extracted_id_cedula")
                )
                ai_status = "mismatched"
                mismatch_reason = (
                    f"El número de documento extraído de los archivos "
                    f"({mismatch_val or 'No encontrado'}) no coincide con el número ingresado "
                    f"({input_data.get('input_document_id_rut')})."
                )

        # Strict City Check (case-insensitive, normalized)
        if ai_status == "passed":
            extracted_city = (details.get("rut_city") or "").lower().strip()
            input_city = (input_data.get("input_city") or "").lower().strip()

            import unicodedata

            def strip_accents(s: str) -> str:
                return "".join(
                    c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn"
                )

            clean_ext_city = strip_accents(extracted_city)
            clean_inp_city = strip_accents(input_city)

            if clean_ext_city and clean_inp_city not in clean_ext_city and clean_ext_city not in clean_inp_city:
                ai_status = "mismatched"
                mismatch_reason = (
                    f"La ciudad extraída de tu RUT ({details.get('rut_city')}) "
                    f"no coincide con la ciudad seleccionada ({input_data.get('input_city')})."
                )
    else:
        ai_status = "mismatched"
        mismatch_reason = (
            (validation_result or {}).get("reason")
            or "La IA no pudo procesar los documentos correctamente."
        )

    return ai_status, mismatch_reason, details


def load_kyc_document_bytes(record: ComplianceRecord, doc_type: str) -> Optional[tuple[bytes, str]]:
    """Load KYC document bytes from private GCS or legacy BYTEA column and detect MIME."""
    if doc_type not in KYC_DOC_SLOTS:
        return None
    gcs_attr, bytes_attr, _filename_attr, _default_name = KYC_DOC_SLOTS[doc_type]
    gcs_path = getattr(record, gcs_attr, None)
    file_bytes = None
    if gcs_path:
        kyc_bucket = get_kyc_bucket()
        file_bytes = download_bytes(kyc_bucket, gcs_path)
    if file_bytes is None:
        file_bytes = getattr(record, bytes_attr, None)
    if not file_bytes:
        return None
    safe_mime = _detect_safe_kyc_mime(bytes(file_bytes)) or "application/octet-stream"
    return bytes(file_bytes), safe_mime


def run_kyc_ai_for_record(db: Session, record: ComplianceRecord, user: User) -> dict:
    """Download stored KYC documents for a ComplianceRecord and run Gemini + strict validation."""
    rut_loaded = load_kyc_document_bytes(record, "rut")
    cedula_loaded = load_kyc_document_bytes(record, "cedula")
    bank_loaded = load_kyc_document_bytes(record, "bank")
    if not rut_loaded or not cedula_loaded or not bank_loaded:
        raise ValueError("Missing stored KYC documents for AI validation")

    user_data = {
        "name": user.name,
        "document_id": user.document_id,
        "input_full_name_cedula": record.input_full_name_cedula,
        "input_document_id_rut": record.input_document_id_rut,
        "input_address": record.input_address,
        "input_department": record.input_department,
        "input_city": record.input_city,
        "input_bank_name": record.input_bank_name,
        "input_bank_account_type": record.input_bank_account_type,
        "input_bank_account_number": record.input_bank_account_number,
    }
    validation_result = validate_documents_with_gemini(
        rut_loaded, cedula_loaded, bank_loaded, user_data
    )
    reason_raw = str((validation_result or {}).get("reason") or "")
    if not (validation_result or {}).get("valid") and reason_raw.startswith(
        "System error during validation:"
    ):
        raise RuntimeError(reason_raw)

    ai_status, mismatch_reason, details = evaluate_kyc_ai_result(
        validation_result,
        {
            "input_bank_account_number": record.input_bank_account_number,
            "input_document_id_rut": record.input_document_id_rut,
            "input_city": record.input_city,
        },
    )
    record.bank_name = details.get("bank_name")
    record.bank_account_number = details.get("bank_account_number")
    record.bank_account_type = details.get("bank_account_type")
    record.rut_nit = details.get("rut_nit")
    record.rut_city = details.get("rut_city")
    record.tax_regime = details.get("rut_regime")
    record.extracted_metadata = json.dumps(details)
    record.ai_validation_status = ai_status
    record.rejection_reason = mismatch_reason
    db.commit()
    db.refresh(record)
    return {
        "record_id": record.id,
        "ai_validation_status": ai_status,
        "reason": mismatch_reason,
    }


# --- USER ENDPOINTS ---

@router.post("/validate")
@limiter.limit("5/minute")
async def validate_kyc_documents(
    request: Request,
    rut: UploadFile = File(...),
    cedula: UploadFile = File(...),
    bank_certificate: UploadFile = File(...),
    profile_photo: UploadFile = File(...),
    compliance_data: str = Form(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Upload 4 documents and full SAGRILAFT compliance form for AI Validation.
    """
    logger.info(f"Starting KYC compliance process for user {current_user.email}")

    try:
        data = json.loads(compliance_data)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid compliance_data JSON format")

    rut_content, rut_safe_mime = await _read_and_validate_kyc_upload(rut, "RUT")
    cedula_content, cedula_safe_mime = await _read_and_validate_kyc_upload(cedula, "Cédula")
    bank_content, bank_safe_mime = await _read_and_validate_kyc_upload(bank_certificate, "Certificado Bancario")
    profile_photo_content, photo_safe_mime = await _read_and_validate_kyc_upload(profile_photo, "Foto de Perfil")
    
    logger.info(f"KYC Uploads for {current_user.email}:")
    logger.info(f"  RUT: filename={rut.filename}, mime={rut_safe_mime}, size={len(rut_content)} bytes")
    logger.info(f"  Cedula: filename={cedula.filename}, mime={cedula_safe_mime}, size={len(cedula_content)} bytes")
    logger.info(f"  Bank: filename={bank_certificate.filename}, mime={bank_safe_mime}, size={len(bank_content)} bytes")
    
    input_document_id_rut = data.get("input_document_id_rut")
    if not input_document_id_rut:
        raise HTTPException(status_code=400, detail="El número de documento del RUT es obligatorio.")

    # Try to decrypt documents if they are encrypted PDFs (e.g. protected with user's document ID)
    clean_pwd = "".join(filter(str.isdigit, str(input_document_id_rut)))
    rut_content = try_decrypt_pdf(rut_content, clean_pwd)
    cedula_content = try_decrypt_pdf(cedula_content, clean_pwd)
    bank_content = try_decrypt_pdf(bank_content, clean_pwd)

    # Validate that the entered document matches the one on the user's active virtual office profile
    clean_input_doc = "".join(filter(str.isdigit, str(input_document_id_rut)))
    clean_user_doc = "".join(filter(str.isdigit, str(current_user.document_id or "")))

    if not clean_user_doc:
        raise HTTPException(
            status_code=400,
            detail="Debes tener un Documento de Identidad configurado en tu perfil antes de realizar el KYC."
        )

    # Strip verification digit (DV) if one of them has it and the other doesn't
    if len(clean_input_doc) == len(clean_user_doc) + 1 and clean_input_doc[:-1] == clean_user_doc:
        clean_input_doc = clean_input_doc[:-1]
    elif len(clean_user_doc) == len(clean_input_doc) + 1 and clean_user_doc[:-1] == clean_input_doc:
        clean_user_doc = clean_user_doc[:-1]

    if clean_input_doc != clean_user_doc:
        raise HTTPException(
            status_code=400,
            detail=f"El documento ingresado ({input_document_id_rut}) no coincide con el documento registrado en tu perfil de oficina virtual ({current_user.document_id})."
        )

    user_data = {
        "name": current_user.name,
        "document_id": current_user.document_id,
        "input_full_name_cedula": data.get("input_full_name_cedula"),
        "input_document_id_rut": data.get("input_document_id_rut"),
        "input_address": data.get("input_address"),
        "input_department": data.get("input_department"),
        "input_city": data.get("input_city"),
        "input_bank_name": data.get("input_bank_name"),
        "input_bank_account_type": data.get("input_bank_account_type"),
        "input_bank_account_number": data.get("input_bank_account_number")
    }

    async_kyc_ai = is_kyc_async_ai_enabled()
    if async_kyc_ai:
        details = {}
        ai_status = "processing"
        mismatch_reason = None
    else:
        # 1. Synchronous AI Validation (default when KYC_ASYNC_AI_ENABLED is off)
        validation_result = validate_documents_with_gemini(
            (rut_content, rut_safe_mime),
            (cedula_content, cedula_safe_mime),
            (bank_content, bank_safe_mime),
            user_data,
        )
        ai_status, mismatch_reason, details = evaluate_kyc_ai_result(validation_result, data)

    # 3. Create or update ComplianceRecord
    record = db.query(ComplianceRecord).filter(ComplianceRecord.user_id == current_user.id).first()
    if not record:
        record = ComplianceRecord(user_id=current_user.id, country=data.get("country", "Colombia"))
        db.add(record)
        db.flush()
    
    # Populate SAGRILAFT & Legal fields
    record.country = data.get("country", "Colombia")
    record.is_facturador_electronico = data.get("is_facturador_electronico", False)
    record.is_declarante_renta = data.get("is_declarante_renta", False)
    record.is_pep = data.get("is_pep", False)
    record.pep_position = data.get("pep_position")
    record.pep_dates = data.get("pep_dates")
    record.has_foreign_accounts = data.get("has_foreign_accounts", False)
    record.has_signature_power_foreign = data.get("has_signature_power_foreign", False)
    record.is_pep_associate = data.get("is_pep_associate", False)
    record.pep_associate_details = data.get("pep_associate_details")
    record.has_conflict_interest = data.get("has_conflict_interest", False)
    record.conflict_details = data.get("conflict_details")
    record.uses_crypto = data.get("uses_crypto", False)
    record.accepted_data_policy = data.get("accepted_data_policy", False)
    record.accepted_commercial_contract = data.get("accepted_commercial_contract", False)
    record.accepted_sagrilaft = data.get("accepted_sagrilaft", False)
    
    # Save User Inputted fields
    record.input_full_name_cedula = data.get("input_full_name_cedula")
    record.input_document_id_rut = data.get("input_document_id_rut")
    record.input_address = data.get("input_address")
    record.input_department = data.get("input_department")
    record.input_city = data.get("input_city")
    record.input_bank_name = data.get("input_bank_name")
    record.input_bank_ach_code = data.get("input_bank_ach_code")
    record.input_bank_account_type = data.get("input_bank_account_type")
    record.input_bank_account_number = data.get("input_bank_account_number")
    
    old_gcs_paths = [
        p
        for p in (
            record.rut_gcs_path,
            record.cedula_gcs_path,
            record.bank_gcs_path,
            record.profile_photo_gcs_path,
        )
        if p
    ]

    try:
        use_gcs = is_gcs_kyc_enabled()
    except ValueError as cfg_err:
        logger.critical("Insecure KYC GCS configuration: %s", cfg_err)
        db.rollback()
        raise HTTPException(status_code=500, detail="Configuración insegura de almacenamiento KYC.")

    newly_uploaded_paths = []
    kyc_bucket = None

    if use_gcs:
        try:
            kyc_bucket = get_kyc_bucket()
        except ValueError as cfg_err:
            logger.critical("Insecure KYC GCS configuration: %s", cfg_err)
            db.rollback()
            raise HTTPException(status_code=500, detail="Configuración insegura de almacenamiento KYC.")

        uploads_spec = (
            ("rut", "rut_gcs_path", "rut_file_bytes", rut_content, rut_safe_mime),
            ("cedula", "cedula_gcs_path", "cedula_file_bytes", cedula_content, cedula_safe_mime),
            ("bank", "bank_gcs_path", "bank_file_bytes", bank_content, bank_safe_mime),
            ("photo", "profile_photo_gcs_path", "profile_photo_file_bytes", profile_photo_content, photo_safe_mime),
        )
        try:
            for doc_key, gcs_attr, bytes_attr, content_bytes, mime_t in uploads_spec:
                object_name = f"kyc/{current_user.id}/{record.id}/{doc_key}_{uuid.uuid4().hex}{mime_to_extension(mime_t)}"
                upload_bytes(
                    bucket_name=kyc_bucket,
                    object_name=object_name,
                    content=content_bytes,
                    content_type=mime_t,
                    cache_control="private, no-store",
                )
                newly_uploaded_paths.append((gcs_attr, bytes_attr, object_name))
        except StorageServiceError:
            for _, _, uploaded_path in newly_uploaded_paths:
                delete_blob(kyc_bucket, uploaded_path)
            db.rollback()
            raise HTTPException(
                status_code=503,
                detail="Error temporal al almacenar documentos KYC de forma segura.",
            )

        for gcs_attr, bytes_attr, object_name in newly_uploaded_paths:
            setattr(record, gcs_attr, object_name)
            setattr(record, bytes_attr, None)
    else:
        # Local development / tests without GCS enabled keep bytes in DB
        record.rut_file_bytes = rut_content
        record.cedula_file_bytes = cedula_content
        record.bank_file_bytes = bank_content
        record.profile_photo_file_bytes = profile_photo_content
        record.rut_gcs_path = None
        record.cedula_gcs_path = None
        record.bank_gcs_path = None
        record.profile_photo_gcs_path = None
    
    record.rut_filename = rut.filename
    record.cedula_filename = cedula.filename
    record.bank_filename = bank_certificate.filename
    record.profile_photo_filename = profile_photo.filename
    
    record.rut_mime_type = rut_safe_mime
    record.cedula_mime_type = cedula_safe_mime
    record.bank_mime_type = bank_safe_mime
    record.profile_photo_mime_type = photo_safe_mime
        
    # Generate URLs pointing to our new FastAPI serving endpoint (forced to HTTPS since SSL terminates at the Cloud Run load balancer)
    base_url = str(request.base_url).rstrip("/")
    if base_url.startswith("http://") and "localhost" not in base_url and "127.0.0.1" not in base_url:
        base_url = "https://" + base_url[7:]
        
    record.rut_url = _build_signed_kyc_url(base_url, record.id, 'rut')
    record.cedula_url = _build_signed_kyc_url(base_url, record.id, 'cedula')
    record.bank_certificate_url = _build_signed_kyc_url(base_url, record.id, 'bank')
    record.profile_photo_url = _build_signed_kyc_url(base_url, record.id, 'photo')
    
    # Save AI Extracted & Verified Details
    record.bank_name = details.get("bank_name")
    record.bank_account_number = details.get("bank_account_number")
    record.bank_account_type = details.get("bank_account_type")
    record.rut_nit = details.get("rut_nit")
    record.rut_city = details.get("rut_city")
    record.tax_regime = details.get("rut_regime")
    record.extracted_metadata = json.dumps(details)
    
    # Update Statuses
    record.status = "pending"  # Always pending for admin approval
    record.ai_validation_status = ai_status
    record.rejection_reason = mismatch_reason
    
    # Keep user verified state as False during pending review
    current_user.is_kyc_verified = False
    
    uploaded_path_list = [path for _, _, path in newly_uploaded_paths]
    try:
        db.commit()
        db.refresh(record)
    except Exception:
        db.rollback()
        if use_gcs and kyc_bucket:
            for uploaded_path in uploaded_path_list:
                delete_blob(kyc_bucket, uploaded_path)
        raise

    if use_gcs and kyc_bucket and old_gcs_paths:
        new_path_set = set(uploaded_path_list)
        for old_path in old_gcs_paths:
            if old_path not in new_path_set:
                delete_blob(kyc_bucket, old_path)

    if async_kyc_ai:
        enqueue_res = enqueue_kyc_ai_task(db, record.id, force_requeue=True)
        if enqueue_res.get("fallback_required"):
            try:
                sync_res = run_kyc_ai_for_record(db, record, current_user)
                ai_status = sync_res["ai_validation_status"]
                mismatch_reason = sync_res["reason"]
                details = json.loads(record.extracted_metadata or "{}")
            except Exception as exc:
                logger.warning("Async KYC fallback execution failed for record %s: %s", record.id, exc)

    return {
        "status": "pending",
        "message": "Documentos recibidos. Tu verificación de KYC está pendiente de revisión por la administración.",
        "ai_validation_status": ai_status,
        "reason": mismatch_reason,
        "details": details
    }


def _sign_kyc_doc(record_id: int, doc_type: str, exp: int) -> str:
    from ..utils.auth import SECRET_KEY
    msg = f"kyc_doc:{record_id}:{doc_type}:{exp}".encode("utf-8")
    return hmac.new(SECRET_KEY.encode("utf-8"), msg, hashlib.sha256).hexdigest()


@router.get("/document/{record_id}/{doc_type}")
def get_kyc_document(
    record_id: int,
    doc_type: str,
    sig: Optional[str] = None,
    exp: Optional[int] = None,
    current_user: Optional[User] = Depends(
        __import__("backend.utils.auth", fromlist=["get_current_user_optional"]).get_current_user_optional
    ),
    db: Session = Depends(get_db)
):
    record = db.query(ComplianceRecord).filter(ComplianceRecord.id == record_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Record not found")

    has_valid_sig = False
    if sig and exp and exp >= int(time.time()):
        expected_sig = _sign_kyc_doc(record_id, doc_type, exp)
        has_valid_sig = hmac.compare_digest(sig, expected_sig)
    has_valid_user = bool(current_user and (getattr(current_user, "is_admin", False) or current_user.id == record.user_id))

    if not has_valid_sig and not has_valid_user:
        raise HTTPException(status_code=403, detail="Acceso denegado a documento confidencial KYC")
        
    if doc_type not in KYC_DOC_SLOTS:
        raise HTTPException(status_code=400, detail="Invalid document type")

    gcs_attr, bytes_attr, filename_attr, default_name = KYC_DOC_SLOTS[doc_type]
    filename = getattr(record, filename_attr) or default_name
    gcs_path = getattr(record, gcs_attr)
    file_bytes = None

    if gcs_path:
        try:
            kyc_bucket = get_kyc_bucket()
            file_bytes = download_bytes(kyc_bucket, gcs_path)
        except ValueError as cfg_err:
            logger.critical("Insecure KYC GCS bucket config on read: %s", cfg_err)
            raise HTTPException(status_code=500, detail="Configuración insegura de almacenamiento KYC.")
        except StorageServiceError:
            raise HTTPException(status_code=503, detail="Error temporal al recuperar documento KYC.")
        if file_bytes is None:
            file_bytes = getattr(record, bytes_attr)
    else:
        file_bytes = getattr(record, bytes_attr)

    if not file_bytes:
        raise HTTPException(status_code=404, detail=f"Document of type '{doc_type}' is empty or not found")

    safe_mime = _detect_safe_kyc_mime(bytes(file_bytes)) or "application/octet-stream"
    safe_name = os.path.basename(filename).replace('"', "").replace("\r", "").replace("\n", "") or "document"

    headers = {
        "Content-Disposition": f'inline; filename="{safe_name}"',
        "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; sandbox",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
    }
    return Response(content=file_bytes, media_type=safe_mime, headers=headers)


@router.get("/status")
def get_kyc_status(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    record = db.query(ComplianceRecord).filter(ComplianceRecord.user_id == current_user.id).first()
    return {
        "is_kyc_verified": current_user.is_kyc_verified,
        "document_id": current_user.document_id,
        "compliance_record": {
            "country": record.country if record else None,
            "status": record.status if record else None,
            "ai_validation_status": record.ai_validation_status if record else None,
            "rejection_reason": record.rejection_reason if record else None,
            "created_at": record.created_at if record else None
        } if record else None
    }


# --- ADMIN ENDPOINTS ---

@router.get("/admin/records")
def get_all_compliance_records(
    request: Request,
    response: Response,
    country: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    limit: Optional[int] = Query(default=None, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    paginated: bool = Query(default=False),
    current_user: User = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    """
    Admin Only: List compliance records with server-side filtering, search, and pagination.
    """
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Not authorized")

    eff_limit, eff_offset = resolve_pagination(limit, offset, paginated)

    if getattr(current_user, "admin_role", "") == "country_admin":
        admin_countries = [c.strip() for c in (current_user.admin_country or "").split(",") if c.strip()]
        if not admin_countries:
            apply_pagination_headers(
                response,
                total=0,
                limit=eff_limit,
                offset=eff_offset,
                count_returned=0,
            )
            if paginated:
                return build_paginated_payload(
                    [],
                    total=0,
                    limit=eff_limit,
                    offset=eff_offset,
                    extra={"status_counts": {"all": 0, "pending": 0, "approved": 0, "rejected": 0}},
                )
            return []
        if not country or country not in admin_countries:
            country = admin_countries[0]

    base_query = db.query(ComplianceRecord).join(User, ComplianceRecord.user_id == User.id)

    if country and country != "Todos":
        base_query = base_query.filter(User.country == country)

    if search and search.strip():
        pattern = f"%{search.strip()}%"
        base_query = base_query.filter(
            (User.name.ilike(pattern))
            | (User.email.ilike(pattern))
            | (User.document_id.ilike(pattern))
            | (ComplianceRecord.rut_nit.ilike(pattern))
            | (ComplianceRecord.input_full_name_cedula.ilike(pattern))
            | (ComplianceRecord.input_document_id_rut.ilike(pattern))
        )

    status_counts = None
    if paginated:
        status_expr = func.coalesce(ComplianceRecord.status, "pending")
        sc_rows = (
            base_query.with_entities(status_expr, func.count(ComplianceRecord.id))
            .group_by(status_expr)
            .all()
        )
        status_counts = {"pending": 0, "approved": 0, "rejected": 0}
        for st, cnt in sc_rows:
            key = st or "pending"
            status_counts[key] = status_counts.get(key, 0) + int(cnt)
        status_counts["all"] = sum(status_counts.values())

    filtered_query = base_query
    if status and status != "all":
        if status == "pending":
            filtered_query = filtered_query.filter(
                (ComplianceRecord.status == "pending") | (ComplianceRecord.status.is_(None))
            )
        else:
            filtered_query = filtered_query.filter(ComplianceRecord.status == status)

    total = filtered_query.with_entities(func.count(ComplianceRecord.id)).scalar() or 0
    data_query = (
        filtered_query.options(contains_eager(ComplianceRecord.user))
        .order_by(ComplianceRecord.created_at.desc(), ComplianceRecord.id.desc())
    )
    if eff_offset > 0:
        data_query = data_query.offset(eff_offset)
    if eff_limit is not None:
        data_query = data_query.limit(eff_limit)

    records = data_query.all()
    
    base_url = str(request.base_url).rstrip("/")
    if base_url.startswith("http://") and "localhost" not in base_url and "127.0.0.1" not in base_url:
        base_url = "https://" + base_url[7:]
    
    result = []
    for r in records:
        result.append({
            "id": r.id,
            "user_id": r.user_id,
            "user_name": r.user.name,
            "user_email": r.user.email,
            "user_document": r.user.document_id,
            "country": r.country,
            "is_pep": r.is_pep,
            "created_at": r.created_at,
            
            # Control Statuses
            "status": r.status or "pending",
            "ai_validation_status": r.ai_validation_status or "passed",
            "rejection_reason": r.rejection_reason,
            
            # Document URLs (HMAC-signed with expiration)
            "rut_url": _build_signed_kyc_url(base_url, r.id, 'rut'),
            "cedula_url": _build_signed_kyc_url(base_url, r.id, 'cedula'),
            "bank_certificate_url": _build_signed_kyc_url(base_url, r.id, 'bank'),
            "profile_photo_url": _build_signed_kyc_url(base_url, r.id, 'photo'), 
            
            # User Inputted Details (for verification cross-check)
            "input_full_name_cedula": r.input_full_name_cedula,
            "input_document_id_rut": r.input_document_id_rut,
            "input_address": r.input_address,
            "input_department": r.input_department,
            "input_city": r.input_city,
            "input_bank_name": r.input_bank_name,
            "input_bank_ach_code": r.input_bank_ach_code,
            "input_bank_account_type": r.input_bank_account_type,
            "input_bank_account_number": r.input_bank_account_number,
            
            # AI Extracted & Verified Details
            "bank_name": r.bank_name,
            "bank_ach_code": r.bank_ach_code,
            "bank_account_number": r.bank_account_number,
            "bank_account_type": r.bank_account_type,
            "rut_nit": r.rut_nit,
            "rut_city": r.rut_city,
            "tax_regime": r.tax_regime,
            
            # Tax configurations
            "apply_retefuente": r.apply_retefuente if r.apply_retefuente is not None else True,
            "retefuente_rate": r.retefuente_rate if r.retefuente_rate is not None else 6.0,
            "apply_reteica": r.apply_reteica if r.apply_reteica is not None else True,
            "reteica_rate": r.reteica_rate if r.reteica_rate is not None else 0.0,
            
            # Detailed Info for Review
            "details": {
                "is_facturador": r.is_facturador_electronico,
                "is_declarante": r.is_declarante_renta,
                "uses_crypto": r.uses_crypto,
                "pep_details": r.pep_position if r.is_pep else "N/A"
            }
        })

    apply_pagination_headers(
        response,
        total=total,
        limit=eff_limit,
        offset=eff_offset,
        count_returned=len(result),
    )
    if paginated:
        return build_paginated_payload(
            result,
            total=total,
            limit=eff_limit,
            offset=eff_offset,
            extra={"status_counts": status_counts},
        )
    return result


class ApproveKYCRequest(BaseModel):
    full_name_cedula: str
    document_id_rut: str
    address: str
    department: str
    city: str
    bank_name: str
    bank_ach_code: Optional[str] = None
    bank_account_type: str
    bank_account_number: str
    
    apply_retefuente: bool
    retefuente_rate: float
    apply_reteica: bool
    reteica_rate: float
    tax_regime: Optional[str] = None
    municipio_id: Optional[str] = None


@router.post("/admin/approve/{record_id}")
def approve_kyc(
    record_id: int, 
    payload: ApproveKYCRequest,
    current_user: User = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Not authorized")
        
    record = db.query(ComplianceRecord).filter(ComplianceRecord.id == record_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Record not found")
        
    user = record.user
    if not user:
        raise HTTPException(status_code=404, detail="Associated user not found")

    if record.user_id == current_user.id and getattr(current_user, "admin_role", "") != "superadmin":
        raise HTTPException(status_code=403, detail="No puedes aprobar o rechazar tu propio KYC.")
    verify_country_admin_scope(current_user, user.country)
        
    # 1. Update the record with the final approved values (which may have been corrected by admin)
    record.input_full_name_cedula = payload.full_name_cedula
    record.input_document_id_rut = payload.document_id_rut
    record.input_address = payload.address
    record.input_department = payload.department
    record.input_city = payload.city
    record.input_bank_name = payload.bank_name
    record.input_bank_ach_code = payload.bank_ach_code
    record.input_bank_account_type = payload.bank_account_type
    record.input_bank_account_number = payload.bank_account_number
    
    # 2. Save Tax settings
    record.apply_retefuente = payload.apply_retefuente
    record.retefuente_rate = payload.retefuente_rate
    record.apply_reteica = payload.apply_reteica
    record.reteica_rate = payload.reteica_rate
    if payload.tax_regime:
        record.tax_regime = payload.tax_regime
        
    record.status = "approved"
    record.rejection_reason = None
    
    # 3. Propagate to User profile
    user.is_kyc_verified = True
    user.document_id = payload.document_id_rut
    user.bank_ach_code = payload.bank_ach_code
    user.address = payload.address
    user.city = payload.city
    user.province = payload.department
    if payload.tax_regime:
        user.tax_regime = payload.tax_regime
    if payload.municipio_id:
        user.municipio_id = payload.municipio_id
        
    db.commit()
    return {"status": "success", "message": "KYC aprobado exitosamente y tasas de impuestos configuradas."}


class RejectKYCRequest(BaseModel):
    reason: str


@router.post("/admin/reject/{record_id}")
def reject_kyc(
    record_id: int, 
    payload: RejectKYCRequest,
    current_user: User = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Not authorized")
        
    record = db.query(ComplianceRecord).filter(ComplianceRecord.id == record_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Record not found")
        
    user = record.user
    if not user:
        raise HTTPException(status_code=404, detail="Associated user not found")

    if record.user_id == current_user.id and getattr(current_user, "admin_role", "") != "superadmin":
        raise HTTPException(status_code=403, detail="No puedes aprobar o rechazar tu propio KYC.")
    verify_country_admin_scope(current_user, user.country)
        
    record.status = "rejected"
    record.rejection_reason = payload.reason
    
    user.is_kyc_verified = False
    
    db.commit()
    return {"status": "success", "message": "KYC rechazado exitosamente."}


@router.post("/admin/records/{record_id}/revalidate-ai")
def admin_revalidate_kyc_ai(
    record_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Trigger or enqueue Gemini AI cross-validation for an existing ComplianceRecord."""
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Not authorized")

    record = db.query(ComplianceRecord).filter(ComplianceRecord.id == record_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Record not found")

    user = record.user
    if not user:
        raise HTTPException(status_code=404, detail="Associated user not found")

    verify_country_admin_scope(current_user, user.country)

    if is_cloud_tasks_enabled():
        record.ai_validation_status = "processing"
        db.commit()
        res = enqueue_kyc_ai_task(db, record.id, force_requeue=True)
        if not res.get("fallback_required"):
            return {"status": "queued", "record_id": record.id, **res}

    try:
        res = run_kyc_ai_for_record(db, record, user)
        return {"status": "completed", **res}
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    except Exception as err:
        raise HTTPException(status_code=503, detail=f"Error revalidando KYC con IA: {err}")



