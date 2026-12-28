"""Runtime settings stored in the database. Secrets are encrypted with a key derived from SECRET_KEY."""
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.orm import Session

from .env import env
from .models import Setting

DEFAULT_PROMPT = """You file documents into a private archive on a NAS. The folder list you receive is the truth: use exact existing names, including capitalisation and spaces.

This is an example. Replace it in Settings with a description of your own folders, for instance:
- Invoices: purchases and sales, one subfolder per year (YYYY).
- Contracts: signed agreements, insurance and subscriptions.
- Personal: identity papers, tax, health and family documents.
- Projects: one subfolder per project.
- Archive: old material you want to keep.

Rules:
1. Always prefer an existing folder. Go as deep as the existing structure allows.
2. Never create a new top level folder. A new folder may only be one level below an existing folder. A missing year or month folder (YYYY, YYYY-MM) is allowed as a new folder.
3. File name: "YYYY-MM-DD Short description.ext" using the date printed on the document (invoice date, signing date, statement date). Use "YYYY-MM" when only the month is known and never invent a day.
4. If you are not confident, choose "_Inbox" and say why. That is better than a wrong guess.
5. Photos and music are not documents: answer "_Inbox" and say it looks like a photo.
6. Sensitive papers (identity, passport, tax, bank logins) only go into the personal folders, never into business or project folders.
"""

DEFAULTS = {
    "smb_host": "",
    "smb_port": "445",
    "smb_share": "",
    "smb_root": "",
    "smb_user": "",
    "smb_password": "",
    "smb_public_base": "",  # e.g. smb://nas.local/documents (used for the Finder link)
    "scan_interval_min": "360",
    "max_file_mb": "200",
    "exclude_folders": "_Duplicates",  # one folder name or relative path per line
    "dup_ignore_folders": "",  # folders (names or paths, one per line) left out of duplicate detection
    "dup_keep_days": "30",  # moved duplicates are deleted after this many days, 0 = never
    "ocr_langs": "nld+fra+eng",
    "ocr_max_pages": "30",
    "ai_provider": "mistral",  # mistral | anthropic | openai | ollama
    "ai_model": "mistral-small-latest",
    "mistral_key": "",
    "anthropic_key": "",
    "openai_key": "",
    "ollama_url": "http://host.docker.internal:11434",
    "filing_prompt": DEFAULT_PROMPT,
    "tree_depth": "4",
    "google_client_id": "",
    "google_client_secret": "",
    "google_refresh_token": "",
    "gsync_interval_min": "60",  # minutes between Drive syncs, 0 = manual only
}

SECRET_KEYS = {"smb_password", "anthropic_key", "openai_key", "mistral_key", "google_client_secret", "google_refresh_token"}


def _fernet() -> Fernet:
    key = base64.urlsafe_b64encode(hashlib.sha256(env.secret_key.encode()).digest())
    return Fernet(key)


def _enc(v: str) -> str:
    return "enc:" + _fernet().encrypt(v.encode()).decode() if v else ""


def _dec(v: str) -> str:
    if not v.startswith("enc:"):
        return v
    try:
        return _fernet().decrypt(v[4:].encode()).decode()
    except InvalidToken:
        return ""


def load(s: Session) -> dict:
    cfg = dict(DEFAULTS)
    for row in s.query(Setting).all():
        if row.key in cfg:
            cfg[row.key] = _dec(row.value) if row.key in SECRET_KEYS else row.value
    return cfg


def save(s: Session, updates: dict) -> None:
    for k, v in updates.items():
        if k not in DEFAULTS:
            continue
        stored = _enc(v) if k in SECRET_KEYS else v
        row = s.get(Setting, k)
        if row:
            row.value = stored
        else:
            s.add(Setting(key=k, value=stored))
    s.commit()


def get_int(cfg: dict, key: str) -> int:
    try:
        return int(cfg[key])
    except (TypeError, ValueError):
        return int(DEFAULTS[key])
