import os
import json
import shutil
import zipfile
import subprocess
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import quote, urlsplit

import requests
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

DB_URL = os.environ.get("SUPABASE_DB_URL", "").strip()
SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
OAUTH_CLIENT_ID = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
OAUTH_CLIENT_SECRET = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
OAUTH_REFRESH_TOKEN = os.environ.get("GOOGLE_OAUTH_REFRESH_TOKEN", "").strip()
FOLDER_ID = os.environ.get("GOOGLE_DRIVE_FOLDER_ID", "").strip()
BUCKET = "coop-member-documents"
BASE = Path("sosta-backup-work")

required = {
    "SUPABASE_DB_URL": DB_URL,
    "SUPABASE_SERVICE_ROLE_KEY": SERVICE_KEY,
    "GOOGLE_OAUTH_CLIENT_ID": OAUTH_CLIENT_ID,
    "GOOGLE_OAUTH_CLIENT_SECRET": OAUTH_CLIENT_SECRET,
    "GOOGLE_OAUTH_REFRESH_TOKEN": OAUTH_REFRESH_TOKEN,
    "GOOGLE_DRIVE_FOLDER_ID": FOLDER_ID,
}
for name, value in required.items():
    if not value:
        raise SystemExit(f"Missing required GitHub Actions secret or setting: {name}")

# Parse the connection URL safely; username excludes password and its special characters.
try:
    parsed_db_url = urlsplit(DB_URL)
    host = parsed_db_url.hostname or ""
    if host.startswith("db.") and host.endswith(".supabase.co"):
        project_ref = host[3:].split(".supabase.co", 1)[0]
    elif host.endswith(".pooler.supabase.com"):
        username = parsed_db_url.username or ""
        if not username.startswith("postgres."):
            raise ValueError("Unexpected Supabase pooler username")
        project_ref = username.split(".", 1)[1]
    else:
        raise ValueError("Unrecognized Supabase database host")
    if not project_ref or ":" in project_ref or "@" in project_ref:
        raise ValueError("Invalid Supabase project reference")
    project_url = f"https://{project_ref}.supabase.co"
except Exception as exc:
    raise SystemExit(
        "Could not determine Supabase project URL. Check the SUPABASE_DB_URL secret "
        "in Supabase Database connection settings."
    ) from exc

if BASE.exists():
    shutil.rmtree(BASE)
(BASE / "storage" / BUCKET).mkdir(parents=True, exist_ok=True)

# Export the complete PostgreSQL database.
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
if not dump_path.exists() or dump_path.stat().st_size == 0:
    raise SystemExit("Database dump was not created or is empty.")
print(f"Database dump created: {dump_path.stat().st_size} bytes")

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

storage_count = 0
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
    storage_count += 1
print(f"Storage objects downloaded: {storage_count}")

manifest = {
    "created_at_bangladesh": datetime.now(ZoneInfo("Asia/Dhaka")).isoformat(),
    "database_dump": "database.dump",
    "storage_bucket": BUCKET,
    "storage_object_count": storage_count,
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
if not archive.exists() or archive.stat().st_size == 0:
    raise SystemExit("Backup archive was not created or is empty.")
print(f"Backup archive created: {archive.name} ({archive.stat().st_size} bytes)")

# Upload using the user's own Google Drive OAuth account (personal Gmail quota).
credentials = Credentials(
    token=None,
    refresh_token=OAUTH_REFRESH_TOKEN,
    token_uri="https://oauth2.googleapis.com/token",
    client_id=OAUTH_CLIENT_ID,
    client_secret=OAUTH_CLIENT_SECRET,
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
).execute()
if not created.get("id"):
    raise SystemExit("Google Drive did not return a file ID; upload is unconfirmed.")
print(
    f"Backup uploaded successfully: {created.get('name')} "
    f"(Drive file id: {created.get('id')})"
)
