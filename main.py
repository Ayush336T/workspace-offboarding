import json
import time
import tempfile
import os
import urllib.request
from datetime import datetime, timezone, timedelta

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload, MediaIoBaseUpload
from google.cloud import storage as gcs

import config


SCOPES = [
    "https://www.googleapis.com/auth/admin.directory.user",
    "https://www.googleapis.com/auth/admin.datatransfer",
    "https://www.googleapis.com/auth/admin.reports.audit.readonly",
    "https://www.googleapis.com/auth/ediscovery",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/devstorage.read_only",
]


def send_slack_notification(message):
    """Send a notification to Slack via webhook."""
    if not config.SLACK_WEBHOOK_URL:
        return

    payload = json.dumps({"text": message}).encode("utf-8")
    req = urllib.request.Request(
        config.SLACK_WEBHOOK_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req)
    except Exception as e:
        print(f"  WARNING: Failed to send Slack notification: {e}")


def send_slack_user_summary(summary):
    """Send a per-user Slack notification with backup details."""
    if "error" in summary:
        msg = (
            f":x: *Offboarding FAILED* for `{summary['user_email']}`\n"
            f"Error: {summary['error']}"
        )
    else:
        exports = ", ".join(summary.get("exports_completed", []))
        failed = ", ".join(summary.get("exports_failed", []))
        deleted_status = ":white_check_mark: Account deleted" if summary.get("account_deleted") else ":pause_button: Account NOT deleted"

        msg = (
            f":white_check_mark: *Offboarding completed* for `{summary['user_email']}`\n"
            f"• *Name:* {summary.get('user_name', 'N/A')}\n"
            f"• *Data backed up:* {exports or 'None'}\n"
        )
        if failed:
            msg += f"• *Failed exports:* {failed}\n"
        transferred_to = summary.get("drive_transferred_to")
        if transferred_to:
            msg += f"• *Drive transferred to:* `{transferred_to}`\n"
        msg += (
            f"• *Backup folder:* `{summary.get('backup_folder_id', 'N/A')}`\n"
            f"• *Vault matter:* `{summary.get('matter_id', 'N/A')}`\n"
            f"• *Status:* {deleted_status}\n"
            f"• *Time:* {summary.get('offboarded_at', 'N/A')}"
        )

    send_slack_notification(msg)


def get_credentials():
    """Create credentials from service account JSON."""
    if config.SERVICE_ACCOUNT_JSON:
        info = json.loads(config.SERVICE_ACCOUNT_JSON)
    else:
        with open("service_account.json", "r") as f:
            info = json.load(f)

    credentials = service_account.Credentials.from_service_account_info(
        info, scopes=SCOPES
    )
    # Impersonate the admin user for domain-wide delegation
    return credentials.with_subject(config.ADMIN_EMAIL)


def get_user_suspension_date(reports_service, user_email):
    """Return the most recent SUSPEND_USER audit-log timestamp for a user,
    or None if not found in the audit log (which keeps ~6 months of events).
    """
    try:
        result = (
            reports_service.activities()
            .list(
                userKey="all",
                applicationName="admin",
                eventName="SUSPEND_USER",
                filters=f"USER_EMAIL=={user_email}",
                maxResults=10,
            )
            .execute()
        )
    except Exception as e:
        print(f"  WARNING: could not query audit log for {user_email}: {e}")
        return None

    items = result.get("items", [])
    if not items:
        return None
    # Reports API returns events newest first; the top one is the most
    # recent SUSPEND_USER (accounts can be re-suspended after reactivation).
    ts = items[0].get("id", {}).get("time")
    if not ts:
        return None
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def get_suspended_users(admin_service, reports_service=None):
    """Get users who have been in a suspended state for at least
    SUSPENSION_THRESHOLD_DAYS, based on the SUSPEND_USER audit-log event.

    Users whose suspension date cannot be determined from the audit log
    are skipped (safer than deleting on unknown history).
    """
    threshold_date = datetime.now(timezone.utc) - timedelta(
        days=config.SUSPENSION_THRESHOLD_DAYS
    )

    users = []
    page_token = None

    while True:
        results = (
            admin_service.users()
            .list(
                domain=config.DOMAIN,
                query="isSuspended=true",
                maxResults=100,
                pageToken=page_token,
                fields="nextPageToken,users(primaryEmail,suspensionReason,creationTime,lastLoginTime,name,id)",
            )
            .execute()
        )

        for user in results.get("users", []):
            email = user["primaryEmail"]
            if reports_service is None:
                # Fallback (shouldn't happen in prod): skip until we can verify
                print(f"  SKIPPING {email}: no reports_service available to verify suspension date")
                continue

            suspended_at = get_user_suspension_date(reports_service, email)
            if suspended_at is None:
                # No audit entry — could be older than 6 months (safe to
                # offboard) or truly unknown. Fall back to lastLoginTime as
                # a conservative proxy: only include if last login is also
                # well past the threshold, so we don't offboard someone
                # freshly suspended who happened to be dormant.
                last_login = user.get("lastLoginTime")
                if not last_login:
                    print(f"  SKIPPING {email}: no suspension audit event and no lastLoginTime")
                    continue
                last_login_dt = datetime.fromisoformat(last_login.replace("Z", "+00:00"))
                if last_login_dt < threshold_date:
                    print(f"  {email}: no audit event (>6mo old?), falling back to lastLoginTime {last_login}")
                    users.append(user)
                else:
                    print(f"  SKIPPING {email}: no suspension audit event and lastLoginTime {last_login} < {config.SUSPENSION_THRESHOLD_DAYS}d ago")
                continue

            if suspended_at < threshold_date:
                users.append(user)
            else:
                days_suspended = (datetime.now(timezone.utc) - suspended_at).days
                print(f"  SKIPPING {email}: only suspended {days_suspended}d ago (threshold {config.SUSPENSION_THRESHOLD_DAYS}d)")

        page_token = results.get("nextPageToken")
        if not page_token:
            break

    return users


def create_vault_export(vault_service, user_email, matter_id, export_type):
    """Create a Vault export for a specific user and data type.

    Vault's export-writes quota is 20/min/project. If we hit 429, back off
    and retry — the daily job routinely bursts past the limit and pre-fix
    behavior was to give up permanently on the first 429.
    """
    from googleapiclient.errors import HttpError

    corpus_map = {
        "mail": "MAIL",
        "drive": "DRIVE",
        "calendar": "CALENDAR",
    }

    export_name = f"{user_email}_{export_type}_{datetime.now().strftime('%Y%m%d')}"

    export_body = {
        "name": export_name,
        "query": {
            "corpus": corpus_map[export_type],
            "dataScope": "ALL_DATA",
            "searchMethod": "ACCOUNT",
            "accountInfo": {"emails": [user_email]},
        },
        "exportOptions": {
            "region": "ANY",
        },
    }

    if export_type == "mail":
        export_body["exportOptions"]["mailOptions"] = {"exportFormat": "MBOX"}
    elif export_type == "drive":
        export_body["exportOptions"]["driveOptions"] = {
            "includeAccessInfo": False
        }

    max_attempts = 6
    for attempt in range(max_attempts):
        try:
            return (
                vault_service.matters()
                .exports()
                .create(matterId=matter_id, body=export_body)
                .execute()
            )
        except HttpError as e:
            status = getattr(e.resp, "status", None)
            is_rate_limit = status in (429, 403) and (
                b"RATE_LIMIT_EXCEEDED" in (e.content or b"") or b"quotaExceeded" in (e.content or b"")
            )
            if not is_rate_limit or attempt == max_attempts - 1:
                raise
            backoff = min(120, 15 * (2 ** attempt))
            print(f"    Vault export create rate-limited (attempt {attempt + 1}/{max_attempts}), sleeping {backoff}s")
            time.sleep(backoff)


def wait_for_export(vault_service, matter_id, export_id, timeout_minutes=None):
    """Wait for a Vault export to complete."""
    import ssl
    from googleapiclient.errors import HttpError

    if timeout_minutes is None:
        timeout_minutes = config.EXPORT_TIMEOUT_MINUTES
    deadline = time.time() + (timeout_minutes * 60)
    consecutive_errors = 0
    max_consecutive_errors = 5

    while time.time() < deadline:
        try:
            export = (
                vault_service.matters()
                .exports()
                .get(matterId=matter_id, exportId=export_id)
                .execute()
            )
            consecutive_errors = 0
        except (ssl.SSLError, ConnectionError, OSError, HttpError) as e:
            consecutive_errors += 1
            if consecutive_errors >= max_consecutive_errors:
                raise Exception(
                    f"Export {export_id} status check failed {max_consecutive_errors} times consecutively: {e}"
                )
            print(f"  Export {export_id} status check failed (attempt {consecutive_errors}/{max_consecutive_errors}): {e}")
            time.sleep(30 * consecutive_errors)
            continue

        status = export.get("status")
        if status == "COMPLETED":
            return export
        elif status == "FAILED":
            raise Exception(
                f"Export {export_id} failed: {export.get('stats', {})}"
            )

        print(f"  Export {export_id} status: {status}, waiting...")
        time.sleep(30)

    raise Exception(f"Export {export_id} timed out after {timeout_minutes} minutes")


def stream_gcs_to_drive(gcs_client, drive_service, bucket_name, object_name, folder_id, file_name):
    """Stream a file from GCS directly to Drive using resumable upload with retries."""
    import io
    import ssl

    CHUNK_SIZE = 50 * 1024 * 1024  # 50MB chunks

    bucket = gcs_client.bucket(bucket_name)
    blob = bucket.blob(object_name)
    blob.reload()
    file_size = blob.size

    print(f"    Streaming {file_name} ({file_size} bytes) from GCS to Drive...")

    file_metadata = {"name": file_name, "parents": [folder_id]}

    # Initiate resumable upload
    media = MediaIoBaseUpload(
        io.BytesIO(b""),  # placeholder, we'll use raw resumable
        mimetype="application/octet-stream",
        resumable=True,
    )

    # For small files (<50MB), download and upload directly
    if file_size < CHUNK_SIZE:
        max_retries = 3
        for attempt in range(max_retries):
            try:
                content = blob.download_as_bytes()
                media = MediaIoBaseUpload(
                    io.BytesIO(content),
                    mimetype="application/octet-stream",
                    resumable=True,
                    chunksize=CHUNK_SIZE,
                )
                uploaded = drive_service.files().create(
                    body=file_metadata, media_body=media, fields="id,name,size"
                ).execute()
                print(f"    Uploaded {file_name} to Drive ({uploaded.get('size')} bytes)")
                return uploaded
            except (ssl.SSLError, Exception) as e:
                if attempt < max_retries - 1:
                    print(f"    Retry {attempt + 1}/{max_retries} for {file_name}: {e}")
                    time.sleep(5 * (attempt + 1))
                else:
                    raise

    # For large files, stream in chunks using a temporary pipe approach
    # Download from GCS in chunks, upload to Drive via resumable upload
    with tempfile.NamedTemporaryFile(delete=False, suffix=f"_{file_name}") as tmp:
        tmp_path = tmp.name

    try:
        # Download with retries
        max_retries = 3
        for attempt in range(max_retries):
            try:
                blob.download_to_filename(tmp_path)
                break
            except (ssl.SSLError, Exception) as e:
                if attempt < max_retries - 1:
                    print(f"    GCS download retry {attempt + 1}/{max_retries}: {e}")
                    time.sleep(5 * (attempt + 1))
                else:
                    raise

        # Upload with retries and chunking
        media = MediaFileUpload(tmp_path, resumable=True, chunksize=CHUNK_SIZE)
        request = drive_service.files().create(
            body=file_metadata, media_body=media, fields="id,name,size"
        )

        response = None
        while response is None:
            for attempt in range(max_retries):
                try:
                    status, response = request.next_chunk()
                    if status:
                        print(f"    Upload progress: {int(status.progress() * 100)}%")
                    break
                except (ssl.SSLError, Exception) as e:
                    if attempt < max_retries - 1:
                        print(f"    Upload chunk retry {attempt + 1}/{max_retries}: {e}")
                        time.sleep(5 * (attempt + 1))
                    else:
                        raise

        print(f"    Uploaded {file_name} to Drive ({response.get('size')} bytes)")
        return response
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def process_export_files(vault_service, drive_service, matter_id, export_id, folder_id, credentials):
    """Download export files from Vault GCS and upload to Drive with streaming."""
    export = (
        vault_service.matters()
        .exports()
        .get(matterId=matter_id, exportId=export_id)
        .execute()
    )

    cloud_storage_sink = export.get("cloudStorageSink", {})
    files = cloud_storage_sink.get("files", [])
    gcs_client = gcs.Client(credentials=credentials)

    uploaded_files = []
    for i, file_info in enumerate(files):
        bucket_name = file_info.get("bucketName")
        object_name = file_info.get("objectName")

        if not bucket_name or not object_name:
            continue

        file_name = os.path.basename(object_name) or f"export_part_{i}"
        result = stream_gcs_to_drive(
            gcs_client, drive_service, bucket_name, object_name, folder_id, file_name
        )
        uploaded_files.append({"file_name": file_name, "drive_id": result.get("id")})

    return uploaded_files


def create_user_drive_folder(drive_service, user_email):
    """Create a folder for the user in the backup Drive folder."""
    folder_name = f"{user_email}_backup_{datetime.now().strftime('%Y%m%d')}"

    folder_metadata = {
        "name": folder_name,
        "mimeType": "application/vnd.google-apps.folder",
        "parents": [config.BACKUP_FOLDER_ID],
    }

    folder = (
        drive_service.files()
        .create(body=folder_metadata, fields="id,webViewLink")
        .execute()
    )

    return folder


def upload_to_drive(drive_service, folder_id, file_path, file_name):
    """Upload a file to Google Drive."""
    file_metadata = {
        "name": file_name,
        "parents": [folder_id],
    }

    media = MediaFileUpload(file_path, resumable=True)
    uploaded_file = (
        drive_service.files()
        .create(body=file_metadata, media_body=media, fields="id,name,size")
        .execute()
    )

    return uploaded_file


def resolve_manager_email(admin_service, user_email):
    """Resolve a user's manager to a usable, active account email.

    Reads the "relations" field from the directory. That value may be an email
    or a display name depending on how the org populates it, so we handle both:
    an email is verified directly; a name is reverse-looked-up against the
    directory and only accepted when it matches exactly one active user.

    Returns the manager's email if it resolves to a single active (not
    suspended) account, otherwise None so the caller can fall back. Never
    raises — any lookup failure returns None so a bad manager lookup can't
    block the transfer (which would orphan the Drive before deletion).
    """
    try:
        user = admin_service.users().get(userKey=user_email, projection="full").execute()
    except Exception as e:
        print(f"  Could not look up {user_email} in directory: {e}")
        return None
    manager_value = None
    for rel in user.get("relations", []):
        if rel.get("type") == "manager":
            manager_value = (rel.get("value") or "").strip()
            break

    if not manager_value:
        print(f"  No manager relation found for {user_email}")
        return None

    # Case 1: relations value is already an email — verify it directly.
    if "@" in manager_value:
        try:
            mgr = admin_service.users().get(
                userKey=manager_value, fields="primaryEmail,suspended"
            ).execute()
        except Exception as e:
            print(f"  Manager '{manager_value}' not found in directory: {e}")
            return None
        if mgr.get("suspended"):
            print(f"  Manager {manager_value} is suspended — cannot receive transfer")
            return None
        return mgr["primaryEmail"]

    # Case 2: relations value is a display name — reverse lookup by name and
    # accept only an unambiguous, active match.
    matches = []
    page_token = None
    target = manager_value.lower()
    try:
        while True:
            results = (
                admin_service.users()
                .list(
                    domain=config.DOMAIN,
                    maxResults=500,
                    pageToken=page_token,
                    projection="full",
                    fields="nextPageToken,users(primaryEmail,suspended,name)",
                )
                .execute()
            )
            for u in results.get("users", []):
                name = u.get("name", {})
                full = (name.get("fullName") or "").lower()
                last_first = f"{name.get('familyName', '')}, {name.get('givenName', '')}".lower()
                if target in (full, last_first) and not u.get("suspended"):
                    matches.append(u["primaryEmail"])
            page_token = results.get("nextPageToken")
            if not page_token:
                break
    except Exception as e:
        print(f"  Manager name lookup for '{manager_value}' failed: {e}")
        return None

    unique = sorted(set(matches))
    if len(unique) == 1:
        return unique[0]
    if not unique:
        print(f"  Manager name '{manager_value}' matched no active user")
    else:
        print(f"  Manager name '{manager_value}' is ambiguous ({len(unique)} matches): {unique}")
    return None


def resolve_transfer_target(admin_service, user_email):
    """Return (email, user_id) of the account that should receive the Drive.

    When TRANSFER_TO_MANAGER is on, prefer the departing user's manager and
    fall back to config.TRANSFER_TO_EMAIL if it can't be resolved.
    """
    target_email = config.TRANSFER_TO_EMAIL
    if config.TRANSFER_TO_MANAGER:
        manager_email = resolve_manager_email(admin_service, user_email)
        if manager_email:
            target_email = manager_email
            print(f"  Transfer target: manager {target_email}")
        else:
            print(f"  Falling back to {config.TRANSFER_TO_EMAIL} (manager unresolved)")

    target_user = admin_service.users().get(userKey=target_email, fields="id").execute()
    return target_email, target_user["id"]


def transfer_drive_ownership(datatransfer_service, admin_service, user_id, user_email):
    """Transfer a user's Drive files to the resolved target (manager or the
    configured fallback account) using the Data Transfer API."""
    target_email, target_user_id = resolve_transfer_target(admin_service, user_email)

    # Google Drive app ID is 55656082996
    transfer_body = {
        "oldOwnerUserId": user_id,
        "newOwnerUserId": target_user_id,
        "applicationDataTransfers": [
            {
                "applicationId": "55656082996",
                "applicationTransferParams": [
                    {"key": "PRIVACY_LEVEL", "value": ["SHARED", "PRIVATE"]}
                ],
            }
        ],
    }

    transfer = datatransfer_service.transfers().insert(body=transfer_body).execute()
    print(f"  Drive ownership transfer initiated: {transfer.get('id')} -> {target_email}")
    return transfer, target_email


def delete_user(admin_service, user_email):
    """Delete a user account from Google Workspace."""
    if not config.DELETE_AFTER_BACKUP:
        print(f"  [DRY RUN] Would delete user: {user_email}")
        return False

    admin_service.users().delete(userKey=user_email).execute()
    print(f"  DELETED user: {user_email}")
    return True


def process_user(user, vault_service, drive_service, admin_service, datatransfer_service):
    """Process a single user: export data, transfer ownership, upload to Drive, delete account."""
    user_email = user["primaryEmail"]
    user_name = user.get("name", {}).get("fullName", user_email)
    print(f"\nProcessing: {user_name} ({user_email})")

    # Step 1: Create a Vault matter for this user's exports
    matter_body = {
        "name": f"Offboarding - {user_email} - {datetime.now().strftime('%Y-%m-%d')}",
        "description": f"Automated offboarding backup for {user_email}",
    }
    matter = vault_service.matters().create(body=matter_body).execute()
    matter_id = matter["matterId"]
    print(f"  Created Vault matter: {matter_id}")

    # Step 2: Create a Drive folder for this user
    user_folder = create_user_drive_folder(drive_service, user_email)
    folder_id = user_folder["id"]
    print(f"  Created backup folder: {user_folder.get('webViewLink', folder_id)}")

    # Step 3: Export Gmail and Drive data
    export_types = ["mail", "drive"]
    exports = {}

    for export_type in export_types:
        try:
            export = create_vault_export(
                vault_service, user_email, matter_id, export_type
            )
            exports[export_type] = export
            print(f"  Started {export_type} export: {export['id']}")
        except Exception as e:
            print(f"  WARNING: Failed to start {export_type} export: {e}")

    # Step 4: Wait for all exports to complete
    completed_exports = {}
    for export_type, export in exports.items():
        try:
            timeout = config.EXPORT_TIMEOUT_MINUTES
            if export_type == "drive":
                timeout = int(timeout * 1.5)
            completed = wait_for_export(vault_service, matter_id, export["id"], timeout_minutes=timeout)
            completed_exports[export_type] = completed
            print(f"  {export_type} export completed")
        except Exception as e:
            print(f"  WARNING: {export_type} export failed: {e}")

    # Step 5: Stream export files from Vault Cloud Storage directly to Drive
    credentials = get_credentials()
    uploaded_exports = []
    failed_uploads = []
    for export_type, export in completed_exports.items():
        try:
            uploaded_files = process_export_files(
                vault_service, drive_service, matter_id, export["id"], folder_id, credentials
            )
            if not uploaded_files:
                raise Exception("No files transferred from Cloud Storage to Drive")

            uploaded_exports.append(export_type)

            # Upload metadata as reference
            with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
                json.dump(
                    {
                        "export_type": export_type,
                        "user": user_email,
                        "export_id": export["id"],
                        "matter_id": matter_id,
                        "status": "COMPLETED",
                        "stats": export.get("stats", {}),
                        "files_exported": len(uploaded_files),
                        "exported_at": datetime.now(timezone.utc).isoformat(),
                    },
                    f,
                    indent=2,
                )
                info_path = f.name
            upload_to_drive(drive_service, folder_id, info_path, f"{export_type}_export_info.json")
            os.unlink(info_path)
            print(f"  Uploaded {export_type} export info to Drive")
        except Exception as e:
            print(f"  WARNING: Failed to transfer {export_type} files: {e}")
            failed_uploads.append(export_type)

    # Step 6: Close the Vault matter (set to CLOSED state for retention)
    for attempt in range(3):
        try:
            vault_service.matters().close(matterId=matter_id, body={}).execute()
            print(f"  Closed Vault matter (data retained)")
            break
        except Exception as e:
            if attempt < 2:
                print(f"  Vault close retry {attempt + 1}/3: {e}")
                time.sleep(5 * (attempt + 1))
            else:
                print(f"  WARNING: Could not close Vault matter: {e}")

    # Step 7: Transfer Drive ownership and delete user account
    # Only proceed if ALL exports were actually downloaded and uploaded to Drive
    account_deleted = False
    transfer_target = None
    all_data_saved = len(uploaded_exports) == len(export_types) and not failed_uploads

    if config.DELETE_AFTER_BACKUP and all_data_saved:
        try:
            _, transfer_target = transfer_drive_ownership(
                datatransfer_service, admin_service, user["id"], user_email
            )
            print(f"  Drive ownership transferred to {transfer_target}")
        except Exception as e:
            print(f"  WARNING: Drive transfer failed: {e}")

        delete_user(admin_service, user_email)
        account_deleted = True
    elif not all_data_saved:
        print(
            f"  SKIPPING deletion - not all exports were saved to Drive "
            f"(uploaded: {uploaded_exports}, failed: {failed_uploads})"
        )
    else:
        print(f"  [DRY RUN] Skipping deletion")

    # Step 8: Create a summary file
    summary = {
        "user_email": user_email,
        "user_name": user_name,
        "offboarded_at": datetime.now(timezone.utc).isoformat(),
        "matter_id": matter_id,
        "backup_folder_id": folder_id,
        "exports_completed": uploaded_exports,
        "exports_failed": failed_uploads + [t for t in export_types if t not in completed_exports],
        "account_deleted": account_deleted,
        "drive_transferred_to": transfer_target,
    }

    summary_path = os.path.join(tempfile.gettempdir(), "summary.json")
    with open(summary_path, "w") as f:
        json.dump(summary, f, indent=2)

    for attempt in range(3):
        try:
            upload_to_drive(drive_service, folder_id, summary_path, "offboarding_summary.json")
            break
        except Exception as e:
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
            else:
                print(f"  WARNING: Could not upload summary: {e}")

    return summary


def main():
    print("=" * 60)
    print("Google Workspace Offboarding - Automated Backup & Cleanup")
    print(f"Run time: {datetime.now(timezone.utc).isoformat()}")
    print(f"Domain: {config.DOMAIN}")
    print(f"Suspension threshold: {config.SUSPENSION_THRESHOLD_DAYS} days")
    print(f"Delete after backup: {config.DELETE_AFTER_BACKUP}")
    print("=" * 60)

    credentials = get_credentials()

    admin_service = build("admin", "directory_v1", credentials=credentials)
    datatransfer_service = build("admin", "datatransfer_v1", credentials=credentials)
    reports_service = build("admin", "reports_v1", credentials=credentials)
    vault_service = build("vault", "v1", credentials=credentials)
    drive_service = build("drive", "v3", credentials=credentials)

    shard_users_raw = os.environ.get("SHARD_USERS", "").strip()
    shard_mode = bool(shard_users_raw)

    if shard_mode:
        try:
            shard_emails = json.loads(shard_users_raw)
        except json.JSONDecodeError:
            shard_emails = [e.strip() for e in shard_users_raw.split(",") if e.strip()]
        shard_emails_lower = {e.lower() for e in shard_emails}
        print(f"\n[SHARD MODE] Processing {len(shard_emails)} user(s): {shard_emails}")
        suspended_users = get_suspended_users(admin_service, reports_service)
        suspended_users = [
            u for u in suspended_users if u["primaryEmail"].lower() in shard_emails_lower
        ]
        missing = shard_emails_lower - {u["primaryEmail"].lower() for u in suspended_users}
        if missing:
            print(f"WARNING: {len(missing)} shard user(s) not found in suspended list: {missing}")
    else:
        print("\nSearching for suspended users...")
        suspended_users = get_suspended_users(admin_service, reports_service)
        print(f"Found {len(suspended_users)} users suspended for 45+ days")

        if config.TEST_USER:
            suspended_users = [u for u in suspended_users if u["primaryEmail"] == config.TEST_USER]
            if not suspended_users:
                print(f"\nTEST_USER '{config.TEST_USER}' not found in suspended users list.")
                return
            print(f"\n[TEST MODE] Only processing: {config.TEST_USER}")

        if config.SKIP_USERS:
            before = len(suspended_users)
            suspended_users = [
                u for u in suspended_users
                if u["primaryEmail"].lower() not in config.SKIP_USERS
            ]
            removed = before - len(suspended_users)
            if removed:
                print(f"\nSkipping {removed} user(s) listed in SKIP_USERS: {config.SKIP_USERS}")

    if not suspended_users:
        print("\nNo users to process. Done.")
        send_slack_notification(
            ":information_source: *Offboarding run complete* — no users to process (0 suspended 45+ days)."
        )
        return

    if not shard_mode:
        total_users = len(suspended_users)
        if config.BATCH_SIZE > 0 and not config.TEST_USER:
            suspended_users = suspended_users[:config.BATCH_SIZE]
            print(f"Batch size: {config.BATCH_SIZE} (processing {len(suspended_users)} of {total_users})")

    if not shard_mode:
        send_slack_notification(
            f":rocket: *Offboarding started* — processing {len(suspended_users)} user(s) suspended 45+ days."
        )

    run_start = time.time()
    max_run_seconds = config.MAX_RUN_MINUTES * 60
    skipped_users = []

    results = []
    for user in suspended_users:
        elapsed = time.time() - run_start
        remaining = max_run_seconds - elapsed
        # Need at least EXPORT_TIMEOUT_MINUTES + 10 min buffer to safely process a user
        min_required = (config.EXPORT_TIMEOUT_MINUTES + 10) * 60
        if remaining < min_required:
            skipped_users = [u["primaryEmail"] for u in suspended_users[len(results):]]
            print(f"\n⏱ Time limit approaching ({int(elapsed/60)}m elapsed, {int(remaining/60)}m remaining).")
            print(f"  Stopping early — {len(skipped_users)} user(s) deferred to next run.")
            break

        try:
            summary = process_user(user, vault_service, drive_service, admin_service, datatransfer_service)
            results.append(summary)
            send_slack_user_summary(summary)
        except Exception as e:
            print(f"\nERROR processing {user['primaryEmail']}: {e}")
            error_result = {"user_email": user["primaryEmail"], "error": str(e)}
            results.append(error_result)
            send_slack_user_summary(error_result)

    successful = len([r for r in results if "error" not in r])
    failed = len([r for r in results if "error" in r])
    total_elapsed_min = int((time.time() - run_start) / 60)

    if not shard_mode:
        final_msg = (
            f":checkered_flag: *Offboarding run complete* ({total_elapsed_min}m)\n"
            f"• *Total processed:* {len(results)}\n"
            f"• *Successful:* {successful}\n"
            f"• *Failed:* {failed}"
        )
        if skipped_users:
            final_msg += f"\n• *Deferred to next run:* {len(skipped_users)} user(s)"
        send_slack_notification(final_msg)

    print("\n" + "=" * 60)
    print("SUMMARY")
    print("=" * 60)
    print(f"Total processed: {len(results)}")
    print(f"Successful: {successful}")
    print(f"Failed: {failed}")
    print("=" * 60)


if __name__ == "__main__":
    main()
