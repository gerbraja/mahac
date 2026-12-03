import subprocess
import sys

def deploy_service():
    import os
    from dotenv import load_dotenv

    # Load local .env
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    load_dotenv(env_path)

    email_sender = os.getenv("EMAIL_SENDER", "soporte@tuempresainternacional.online")
    smtp_server = os.getenv("SMTP_SERVER", "smtp.mailgun.org")
    smtp_port = os.getenv("SMTP_PORT", "587")

    # Secrets (DB_PASS, GEMINI_API_KEY, SECRET_KEY, CRON_SECRET, WOMPI_*, etc.)
    # live in GCP Secret Manager; --update-env-vars updates non-secret config only.

    cmd = [
        r"C:\Users\mahac\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd",
        "run", "deploy", "mlm-backend",
        "--source", ".",
        "--region", "us-central1",
        "--project", "tei-mlm-prod",
        "--allow-unauthenticated",
        "--port", "8000",
        "--update-env-vars",
        f"CLOUD_SQL_CONNECTION_NAME=tei-mlm-prod:us-central1:mlm-db-us," +
        f"DB_USER=postgres," +
        f"DB_NAME=tiendavirtual," +
        f"PYTHONPATH=/app," +
        f"SMTP_SERVER={smtp_server}," +
        f"SMTP_PORT={smtp_port}," +
        f"EMAIL_SENDER={email_sender}",
        "--add-cloudsql-instances=tei-mlm-prod:us-central1:mlm-db-us"
    ]
    
    print("Executing deployment command safely...")
    # Stream output to see progress
    process = subprocess.Popen(
        cmd, 
        stdout=subprocess.PIPE, 
        stderr=subprocess.STDOUT, 
        text=True, 
        cwd=r"c:\Users\mahac\multinivel\tiendavirtual\miweb\CentroComercialTEI\backend"
    )
    
    for line in process.stdout:
        print(line, end='')
    
    process.wait()
    
    if process.returncode == 0:
        print("\nDeployment successful.")
    else:
        print("\nDeployment failed.")

if __name__ == "__main__":
    deploy_service()
