import argparse
import json
import os
from pathlib import Path

DEFAULT_RULES_PATH = (
    Path(__file__).resolve().parent.parent / "firebase" / "database.rules.json"
)
DEFAULT_RTDB_URL = "https://tei-transport-493e7-default-rtdb.firebaseio.com"


def load_rules(rules_path: Path = DEFAULT_RULES_PATH) -> dict:
    with rules_path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    validate_rules_structure(data)
    return data


def validate_rules_structure(data: dict) -> None:
    if not isinstance(data, dict) or "rules" not in data:
        raise ValueError("Invalid Firebase RTDB rules file: missing top-level 'rules' object.")
    root = data["rules"]
    if root.get(".read") is not False or root.get(".write") is not False:
        raise ValueError("Top-level RTDB rules must enforce '.read': false and '.write': false.")
    trip_node = root["trips"]["active"]["$trip_id"]
    if trip_node.get(".write") is not False:
        raise ValueError("'$trip_id' must deny direct client '.write'.")
    if trip_node["offers"]["$driver_id"].get(".write") is not False:
        raise ValueError("'offers.$driver_id' must deny direct client '.write'.")
    if root["drivers"]["recent_settlements"]["$driver_id"].get(".write") is not False:
        raise ValueError("'drivers.recent_settlements.$driver_id' must deny direct client '.write'.")


def load_firebase_credentials():
    from firebase_admin import credentials

    raw_json = (os.getenv("FIREBASE_CREDENTIALS_JSON") or "").strip()
    if raw_json:
        return credentials.Certificate(json.loads(raw_json))

    base_dir = Path(__file__).resolve().parent
    cert_path = base_dir / "database" / "firebase-key.json"
    if cert_path.exists():
        return credentials.Certificate(str(cert_path))

    raise FileNotFoundError(
        "No Firebase credentials found. Set FIREBASE_CREDENTIALS_JSON or provide backend/database/firebase-key.json."
    )


def publish_rules(rules: dict, database_url: str) -> None:
    import firebase_admin
    import requests

    cred = load_firebase_credentials()
    if not firebase_admin._apps:
        firebase_admin.initialize_app(cred, options={"databaseURL": database_url})

    token = cred.get_access_token().access_token
    target = f"{database_url.rstrip('/')}/.settings/rules.json"
    response = requests.put(
        target,
        headers={"Authorization": f"Bearer {token}"},
        json=rules,
        timeout=20,
    )
    print("Update response:", response.status_code, response.text)
    response.raise_for_status()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Validate or publish restrictive Firebase RTDB rules."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate firebase/database.rules.json locally without calling Firebase.",
    )
    parser.add_argument(
        "--rules-file",
        type=Path,
        default=DEFAULT_RULES_PATH,
        help="Path to database.rules.json",
    )
    args = parser.parse_args()

    rules = load_rules(args.rules_file)
    if args.dry_run:
        print(f"DRY RUN OK: validated RTDB rules from {args.rules_file}")
        return 0

    database_url = (os.getenv("FIREBASE_DATABASE_URL") or DEFAULT_RTDB_URL).strip()
    publish_rules(rules, database_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
