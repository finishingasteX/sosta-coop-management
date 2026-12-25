import os, sys, json, shutil, zipfile, subprocess
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import quote
import requests
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

DB_URL = os.environ.get("SUPABASE_DB_URL", "").strip()
SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
CLIENT_ID = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
REFRESH_TOKEN = os.environ.get("GOOGLE_OAUTH_REFRESH_TOKEN", "").strip()
FOLDER_ID = os.environ.get("GOOGLE_DRIVE_FOLDER_ID", "").strip()
BUCKET = "coop-member-documents"
BASE = Path("sosta-backup-work")

required = {
    "SUPABASE_DB_URL": DB_URL,
    "SUPABASE_SERVICE_ROLE_KEY": SERVICE_KEY,
    "GOOGLE_OAUTH_CLIENT_ID": CLIENT_ID,
    "GOOGLE_OAUTH_CLIENT_SECRET": CLIENT_SECRET,
    "GOOGLE_OAUTH_REFRESH_TOKEN": REFRESH_TOKEN,
    "GOOGLE_DRIVE_FOLDER_ID": FOLDER_ID,
}
for name, value in required.items():
    if not value:
        raise SystemExit(f"Missing required GitHub Actions secret or setting: {name}")

# Derive the Supabase project URL from either the direct DB host or pooler username.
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
except Exception as e:
    raise SystemExit("Could not determine Supabase project URL. Check the SUPABASE_DB_URL secret format in Supabase Database connection settings.") from e

if BASE.exists():
    shutil.rmtree(BASE)
(BASE / "storage" / BUCKET).mkdir(parents=True, exist_ok=True)

# PostgreSQL custom-format dump includes database schema and data.
dump_path = BASE / "database.dump"
env = os.environ.copy()
env["PGSSLMODE"] = "require"
subprocess.run(
    ["pg_dump", DB_URL, "--no-owner", "--no-acl", "--format=custom", "--file", str(dump_path)],
    check=True, env=env
)

# Download every object from the member document bucket.
headers = {"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}", "Content-Type": "application/json"}
session = requests.Session()
session.headers.update(headers)

def list_folder(prefix=""):
    url = f"{project_url}/storage/v1/object/list/{BUCKET}"
    offset = 0
    while True:
        response = session.post(url, json={
            "prefix": prefix, "limit": 100, "offset": offset,
            "sortBy": {"column": "name", "order": "asc"}
        }, timeout=60)
        response.raise_for_status()
        rows = response.json()
        if not rows:
            break
        for item in rows:
            name = item.get("name")
            if not name:
                continue
            path = f"{prefix}/{name}" if prefix else name
            if item.get("id") is None and item.get("metadata") is None:
                yield from list_folder(path)
            else:
                yield path
        if len(rows) < 100:
            break
        offset += len(rows)

for object_path in list_folder():
    encoded_path = quote(object_path, safe="/")
    url = f"{project_url}/storage/v1/object/authenticated/{BUCKET}/{encoded_path}"
    response = session.get(url, timeout=120)
    response.raise_for_status()
    destination = BASE / "storage" / BUCKET / object_path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(response.content)

manifest = {
    "created_at_bangladesh": datetime.now(ZoneInfo("Asia/Dhaka")).isoformat(),
    "database_dump": "database.dump",
    "storage_bucket": BUCKET,
    "storage_note": "All objects listed from this bucket at backup time."
}
(BASE / "BACKUP-MANIFEST.json").write_text(
    json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
)

stamp = datetime.now(ZoneInfo("Asia/Dhaka")).strftime("%Y-%m-%d_%H-%M-%S")
archive = Path(f"SOSTA_BACKUP_{stamp}_BDT.zip")
with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
    for file in BASE.rglob("*"):
        if file.is_file():
            zf.write(file, file.relative_to(BASE))

# OAuth refresh token allows upload to the user's personal Google Drive.
credentials = Credentials(
    token=None,
    refresh_token=REFRESH_TOKEN,
    token_uri="https://oauth2.googleapis.com/token",
    client_id=CLIENT_ID,
    client_secret=CLIENT_SECRET,
    scopes=["https://www.googleapis.com/auth/drive.file"],
)
drive = build("drive", "v3", credentials=credentials, cache_discovery=False)
metadata = {"name": archive.name, "parents": [FOLDER_ID], "mimeType": "application/zip"}
media = MediaFileUpload(str(archive), mimetype="application/zip", resumable=True)
created = drive.files().create(body=metadata, media_body=media, fields="id,name,webViewLink").execute()
print(f"Backup uploaded successfully: {created.get('name')} (Drive file id: {created.get('id')})")
