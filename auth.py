import logging
import os
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from config import SCOPES, TOKEN_FILE, CREDENTIALS_FILE

logger = logging.getLogger(__name__)


def get_credentials() -> Credentials:
    creds = _load_saved_token()

    if creds and not creds.valid and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError as e:
            # Typical cause: an OAuth app in "Testing" mode issues refresh tokens
            # that Google revokes after 7 days. Signing in again fixes it.
            logger.warning(f"Saved Google sign-in could not be refreshed ({e}); signing in again")
            creds = None

    if not creds or not creds.valid:
        flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, SCOPES)
        creds = flow.run_local_server(port=0)

    with open(TOKEN_FILE, "w") as f:
        f.write(creds.to_json())

    return creds


def _load_saved_token() -> Credentials | None:
    if not os.path.exists(TOKEN_FILE):
        return None
    try:
        return Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    except (ValueError, KeyError) as e:
        logger.warning(f"Ignoring unreadable {TOKEN_FILE} ({e}); signing in again")
        return None
