import logging
import os
from typing import Optional

from google.cloud import storage

try:
    from google.api_core.exceptions import NotFound as _GCSNotFound
except Exception:  # pragma: no cover - fallback when google-api-core isn't loaded directly
    _GCSNotFound = None

logger = logging.getLogger(__name__)

# Backward-compatible constant for legacy invoice callers
GCS_BUCKET_NAME = os.getenv("GCS_INVOICES_BUCKET", "tei-backup-facturas")

DEFAULT_MEDIA_BUCKET = "tuempresainternacional-assets"
DEFAULT_KYC_BUCKET = "tei-mlm-prod-kyc-private"
PUBLIC_BUCKET_BLOCKLIST = frozenset(
    {
        "tuempresainternacional-assets",
        "tuempresainternacional-frontend",
    }
)

MIME_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "application/pdf": ".pdf",
}


class StorageServiceError(RuntimeError):
    """Raised when an operation against Google Cloud Storage fails."""


_storage_client = None


def get_storage_client():
    """Return a lazily initialized GCS client (or injected test double)."""
    global _storage_client
    if _storage_client is None:
        _storage_client = storage.Client()
    return _storage_client


def set_storage_client(client) -> None:
    """Inject a custom GCS client (used in automated tests)."""
    global _storage_client
    _storage_client = client


def reset_storage_client() -> None:
    """Reset the cached GCS client so tests do not leak state."""
    global _storage_client
    _storage_client = None


def _parse_bool_env(name: str) -> Optional[bool]:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return None
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return None


def get_media_bucket() -> str:
    return os.getenv("GCS_MEDIA_BUCKET", DEFAULT_MEDIA_BUCKET).strip()


def get_kyc_bucket() -> str:
    bucket = os.getenv("GCS_KYC_BUCKET", DEFAULT_KYC_BUCKET).strip()
    media_bucket = get_media_bucket()
    if not bucket or bucket == media_bucket or bucket in PUBLIC_BUCKET_BLOCKLIST:
        raise ValueError(
            "GCS_KYC_BUCKET debe ser un bucket privado distinto del bucket público de media/frontend"
        )
    return bucket


def get_invoices_bucket() -> str:
    return os.getenv("GCS_INVOICES_BUCKET", GCS_BUCKET_NAME).strip()


def is_gcs_media_enabled() -> bool:
    explicit = _parse_bool_env("GCS_STORAGE_ENABLED")
    if explicit is False:
        return False
    if explicit is True:
        return bool(get_media_bucket())
    if os.getenv("TESTING") == "true":
        return False
    return bool(os.getenv("GCS_MEDIA_BUCKET", "").strip())


def is_gcs_kyc_enabled() -> bool:
    explicit = _parse_bool_env("GCS_STORAGE_ENABLED")
    if explicit is False:
        return False
    if explicit is True:
        get_kyc_bucket()
        return True
    if os.getenv("TESTING") == "true":
        return False
    if os.getenv("GCS_KYC_BUCKET", "").strip():
        get_kyc_bucket()
        return True
    return False


def mime_to_extension(mime_type: str) -> str:
    if not mime_type:
        return ".bin"
    return MIME_EXTENSIONS.get(mime_type.strip().lower(), ".bin")


def _is_not_found_error(exc: Exception) -> bool:
    if _GCSNotFound is not None and isinstance(exc, _GCSNotFound):
        return True
    if isinstance(exc, FileNotFoundError):
        return True
    return getattr(exc, "code", None) == 404


def upload_bytes(
    bucket_name: str,
    object_name: str,
    content: bytes,
    content_type: str = "application/octet-stream",
    cache_control: Optional[str] = None,
) -> dict:
    """Upload raw bytes to a specific GCS bucket without altering public ACLs."""
    try:
        client = get_storage_client()
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(object_name)
        if cache_control:
            blob.cache_control = cache_control
        blob.upload_from_string(content, content_type=content_type)
        return {
            "bucket": bucket_name,
            "object_name": object_name,
            "size_bytes": len(content),
            "gcs_uri": f"gs://{bucket_name}/{object_name}",
        }
    except Exception as exc:
        logger.error("Error uploading object %s/%s to GCS: %s", bucket_name, object_name, exc)
        raise StorageServiceError(f"Error subiendo archivo a GCS ({object_name})") from exc


def download_bytes(bucket_name: str, object_name: str) -> Optional[bytes]:
    """Download object bytes from GCS. Returns None if the blob does not exist."""
    try:
        client = get_storage_client()
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(object_name)
        return blob.download_as_bytes()
    except Exception as exc:
        if _is_not_found_error(exc):
            return None
        logger.error("Error downloading object %s/%s from GCS: %s", bucket_name, object_name, exc)
        raise StorageServiceError(f"Error leyendo archivo desde GCS ({object_name})") from exc


def blob_exists_with_size(bucket_name: str, object_name: str, expected_size: int) -> bool:
    """Verify the blob exists in GCS and matches the exact byte size expected."""
    try:
        client = get_storage_client()
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(object_name)
        blob.reload()
        return getattr(blob, "size", None) == expected_size
    except Exception as exc:
        if _is_not_found_error(exc):
            return False
        logger.error(
            "Error verifying GCS object %s/%s: %s", bucket_name, object_name, exc
        )
        raise StorageServiceError(f"Error verificando archivo en GCS ({object_name})") from exc


def delete_blob(bucket_name: str, object_name: str) -> bool:
    """Best-effort delete of an object in GCS."""
    if not bucket_name or not object_name:
        return False
    try:
        client = get_storage_client()
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(object_name)
        blob.delete()
        return True
    except Exception as exc:
        if _is_not_found_error(exc):
            return False
        logger.warning("Could not delete GCS object %s/%s: %s", bucket_name, object_name, exc)
        return False


def upload_to_gcs(
    file_content: bytes,
    destination_blob_name: str,
    content_type: str = "application/pdf",
) -> Optional[str]:
    """
    Sube un archivo al bucket de respaldo de facturas/guías y devuelve la URL.
    Preserva compatibilidad con los servicios de facturación y logística.
    """
    bucket_name = get_invoices_bucket()
    try:
        upload_bytes(
            bucket_name=bucket_name,
            object_name=destination_blob_name,
            content=file_content,
            content_type=content_type,
        )
        url = f"https://storage.googleapis.com/{bucket_name}/{destination_blob_name}"
        logger.info("Archivo subido a GCS: %s", url)
        return url
    except Exception as e:
        logger.error("Error subiendo a GCS: %s", e)
        return None


def generate_invoice_filename(order_id: int, invoice_id: str) -> str:
    return f"facturas/Factura_Orden_{order_id}_{invoice_id}.pdf"


def generate_shipping_label_filename(order_id: int, tracking_number: str) -> str:
    return f"guias/Guia_Orden_{order_id}_{tracking_number}.pdf"
