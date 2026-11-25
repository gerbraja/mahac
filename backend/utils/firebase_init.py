import json
import logging
import os

import firebase_admin
from firebase_admin import credentials

logger = logging.getLogger(__name__)

FIREBASE_DATABASE_URL = os.getenv(
    "FIREBASE_DATABASE_URL",
    "https://tei-transport-493e7-default-rtdb.firebaseio.com",
)


def init_firebase_app() -> bool:
    """
    Initialize Firebase Admin SDK once from FIREBASE_CREDENTIALS_JSON (Secret Manager)
    or local database/firebase-key.json fallback for local development.
    """
    if firebase_admin._apps:
        return True

    try:
        cred_json = (os.getenv("FIREBASE_CREDENTIALS_JSON") or "").strip()
        if cred_json:
            cred = credentials.Certificate(json.loads(cred_json))
        else:
            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            cert_path = os.path.join(base_dir, "database", "firebase-key.json")
            cred = credentials.Certificate(cert_path)

        firebase_admin.initialize_app(cred, options={"databaseURL": FIREBASE_DATABASE_URL})
        logger.info("Firebase Admin initialized successfully.")
        return True
    except Exception as exc:
        logger.error("Error initializing Firebase Admin: %s", type(exc).__name__)
        return False
