import os
import json
import shutil
import zipfile
import subprocess
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import quote

import requests
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

DB_URL = os.environ.get("SUPABASE_DB_URL", "").strip()
SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
SERVICE_ACCOUNT_JSON = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
FOLDER_ID = os.environ.get("GOOGLE_DRIVE_FOLDER_ID", "").strip()
BUCKET = "coop-member-documents"
BASE = Path("sosta-backup-work")

required = {
    "SUPABASE_DB_URL": DB_URL,
    "SUPABASE_SERVICE_ROLE_KEY": SERVICE_KEY,
    "GOOGLE_SERVICE_ACCOUNT_JSON": SERVICE_ACCOUNT_JSON,
    "GOOGLE_DRIVE_FOLDER_ID": FOLDER_ID,
}
for name, value in required.items():
    if not value:
        raise SystemExit(f"Missing required GitHub Actions secret or setting: {name}")

# Determine the Supabase project reference from the database hostname or pooler username.
try:
    after_at = DB_URL.split("@", 1)[1]
    host = after_at.split("/", 1)[0].split(":")[0]
    if host.startswith("db.") and host.endswith(".supabase.co"):
        project_ref = host[3:].split(".supabase.co")[0]
    elif ".pooler.supabase.com" in host:
        user_part = DB_URL.split("://", 1)[1].split("@", 1)[0]
        project_ref = user_part.split(".", 1)[1]
    else:
        raise ValueError("Unrecognized Supabase database host")
    if not project_ref:
        raise ValueError("Empty Supabase project reference")
    project_url = f"https://{project_ref}.supabase.co"
except Exception as exc:
    raise SystemExit(
        "Could not determine Supabase project URL. Check the SUPABASE_DB_URL secret "
        "in Supabase Database connection settings."
    ) from exc

if BASE.exists():
    shutil.rmtree(BASE)
(BASE / "storage" / BUCKET).mkdir(parents=True, exist_ok=True)

# Export database schema and data.
dump_path = BASE / "database.dump"
pg_env = os.environ.copy()
pg_env["PGSSLMODE"] = "require"
subprocess.run(
    [
        "pg_dump", DB_URL, "--no-owner", "--no-acl",
        "--format=custom", "--file", str(dump_path)
    ],
    check=True,
    env=pg_env,
)

# Download every object from the member document Storage bucket.
headers = {
    "apikey": SERVICE_KEY,
    "Authorization": f"Bearer {SERVICE_KEY}",
    "Content-Type": "application/json",
}
session = requests.Session()
session.headers.update(headers)

def list_folder(prefix=""):
    endpoint = f"{project_url}/storage/v1/object/list/{BUCKET}"
    offset = 0
    while True:
        response = session.post(
            endpoint,
            json={
                "prefix": prefix,
                "limit": 100,
                "offset": offset,
                "sortBy": {"column": "name", "order": "asc"},
            },
            timeout=60,
        )
        response.raise_for_status()
        rows = response.json()
        if not rows:
            break
        for item in rows:
            name = item.get("name")
            if not name:
                continue
            object_path = f"{prefix}/{name}" if prefix else name
            if item.get("id") is None and item.get("metadata") is None:
                yield from list_folder(object_path)
            else:
                yield object_path
        if len(rows) < 100:
            break
        offset += len(rows)

for object_path in list_folder():
    encoded_path = quote(object_path, safe="/")
    download_url = (
        f"{project_url}/storage/v1/object/authenticated/{BUCKET}/{encoded_path}"
    )
    response = session.get(download_url, timeout=120)
    response.raise_for_status()
    destination = BASE / "storage" / BUCKET / object_path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(response.content)

manifest = {
    "created_at_bangladesh": datetime.now(ZoneInfo("Asia/Dhaka")).isoformat(),
    "database_dump": "database.dump",
    "storage_bucket": BUCKET,
    "storage_note": "All objects listed from this bucket at backup time.",
    "limitations": (
        "This archive contains the PostgreSQL dump and the listed Storage bucket. "
        "It is not a full Supabase platform export and does not back up Auth users "
        "or project settings."
    ),
}
(BASE / "BACKUP-MANIFEST.json").write_text(
    json.dumps(manifest, ensure_ascii=False, indent=2),
    encoding="utf-8",
)

stamp = datetime.now(ZoneInfo("Asia/Dhaka")).strftime("%Y-%m-%d_%H-%M-%S")
archive = Path(f"SOSTA_BACKUP_{stamp}_BDT.zip")
with zipfile.ZipFile(
    archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
) as zip_file:
    for file_path in BASE.rglob("*"):
        if file_path.is_file():
            zip_file.write(file_path, file_path.relative_to(BASE))

# Upload using the service account shared into the destination Drive folder.
try:
    service_info = json.loads(SERVICE_ACCOUNT_JSON)
except json.JSONDecodeError as exc:
    raise SystemExit("GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON.") from exc

credentials = service_account.Credentials.from_service_account_info(
    service_info,
    scopes=["https://www.googleapis.com/auth/drive"],
)
drive = build("drive", "v3", credentials=credentials, cache_discovery=False)
metadata = {
    "name": archive.name,
    "parents": [FOLDER_ID],
    "mimeType": "application/zip",
}
media = MediaFileUpload(str(archive), mimetype="application/zip", resumable=True)
created = drive.files().create(
    body=metadata,
    media_body=media,
    fields="id,name,webViewLink",
    supportsAllDrives=True,
).execute()
print(
    f"Backup uploaded successfully: {created.get('name')} "
    f"(Drive file id: {created.get('id')})"
)
