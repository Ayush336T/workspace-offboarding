import os

# Google Workspace domain
DOMAIN = os.environ.get("GOOGLE_DOMAIN", "yourdomain.com")

# Admin email (a super admin account the service account impersonates)
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "admin@yourdomain.com")

# Google Drive folder ID for backups
# Extracted from: https://drive.google.com/drive/folders/16eM5mxtkZCppNmB1gYz656tZhD4Z-i2F
BACKUP_FOLDER_ID = os.environ.get("BACKUP_FOLDER_ID", "16eM5mxtkZCppNmB1gYz656tZhD4Z-i2F")

# Number of days a user must be suspended before offboarding
SUSPENSION_THRESHOLD_DAYS = int(os.environ.get("SUSPENSION_THRESHOLD_DAYS", "45"))

# Whether to actually delete user accounts after backup (set to False for dry runs)
DELETE_AFTER_BACKUP = os.environ.get("DELETE_AFTER_BACKUP", "true").lower() == "true"

# Service account credentials JSON (passed as env var in GitHub Actions)
SERVICE_ACCOUNT_JSON = os.environ.get("SERVICE_ACCOUNT_JSON", "")

# Slack webhook for notifications
SLACK_WEBHOOK_URL = os.environ.get(
    "SLACK_WEBHOOK_URL",
    "https://hooks.slack.com/services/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",
)

# Test mode: set to a single email to only process that user
TEST_USER = os.environ.get("TEST_USER", "")

# Comma-separated list of emails to skip (e.g. users blocked by oversized Drives
# that need manual recovery — keeps them out of the daily queue).
SKIP_USERS = [
    e.strip().lower()
    for e in os.environ.get("SKIP_USERS", "").split(",")
    if e.strip()
]

# Account to transfer Drive ownership to before deletion. Used as the fallback
# when TRANSFER_TO_MANAGER is on but the departing user's manager can't be
# resolved to an active account.
TRANSFER_TO_EMAIL = os.environ.get("TRANSFER_TO_EMAIL", "svc-super@devrev.ai")

# When true, transfer Drive ownership to the departing user's manager (from the
# directory "relations" field) instead of TRANSFER_TO_EMAIL. Falls back to
# TRANSFER_TO_EMAIL if the manager is missing, ambiguous, suspended, or not
# resolvable to an email — a failed lookup must never block the transfer, or
# the data would be orphaned when the account is deleted.
TRANSFER_TO_MANAGER = os.environ.get("TRANSFER_TO_MANAGER", "false").lower() == "true"

# Max users to process per run (0 = no limit)
BATCH_SIZE = int(os.environ.get("BATCH_SIZE", "20"))

# Vault export timeout in minutes
EXPORT_TIMEOUT_MINUTES = int(os.environ.get("EXPORT_TIMEOUT_MINUTES", "120"))

# Maximum total run time in minutes (must finish before GitHub's 6-hour hard limit)
MAX_RUN_MINUTES = int(os.environ.get("MAX_RUN_MINUTES", "330"))
