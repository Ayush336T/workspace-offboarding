"""Throwaway: check manager resolution for a single user. No side effects.

Usage:
    TEST_USER=someone@devrev.ai python test_resolve_manager.py

Requires the same auth env as main.py (SERVICE_ACCOUNT_JSON or a local
service_account.json, plus GOOGLE_DOMAIN and ADMIN_EMAIL).
"""
import os
import sys

from main import get_credentials, resolve_manager_email
from googleapiclient.discovery import build
import config

user = os.environ.get("TEST_USER") or (sys.argv[1] if len(sys.argv) > 1 else "")
if not user:
    sys.exit("Set TEST_USER=<email> or pass the email as an argument")

creds = get_credentials()
admin = build("admin", "directory_v1", credentials=creds)

print(f"Resolving manager for: {user}")
print(f"TRANSFER_TO_MANAGER = {config.TRANSFER_TO_MANAGER}")
manager = resolve_manager_email(admin, user)
if manager:
    print(f"\n==> RESOLVED to manager: {manager}")
else:
    print(f"\n==> UNRESOLVED — would fall back to: {config.TRANSFER_TO_EMAIL}")
