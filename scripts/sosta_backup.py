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
    parsed_db_url = urlsplit(DB_URL)
    host = parsed_db_url.hostname or ""
    if host.startswith("db.") and host.endswith(".supabase.co"):
        project_ref = host[3:].split(".supabase.co")[0]
    elif host.endswith(".pooler.supabase.com"):
        # Session pooler usernames are postgres.<project-ref>; parsed username
        # excludes the password, including passwords containing special chars.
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

