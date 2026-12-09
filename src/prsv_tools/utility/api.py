import json
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import prsv_tools.utility.creds as prsvcreds

TOKEN_BASE_URL = "https://nypl.preservica.com/api/accesstoken/login"
PROCESS_MONITOR_URL = "https://nypl.preservica.com/api/processmonitor/monitors"
INGEST_MONITOR_STATUSES = ("Running", "Pending", "Recoverable", "Failed", "Succeeded")

_VERSION_CACHE = {}
_TOKEN_CACHE = {}
_TOKEN_LOCK = threading.Lock()
_THREAD_LOCAL = threading.local()


def requests_retry_session(
    retries: int = 3,
    backoff_factor: float = 0.3,
    status_forcelist: tuple = (500, 502, 504),
    session: requests.Session = None,
) -> requests.Session:
    """Creates a requests.Session configured with automatic retry logic."""
    session = session or requests.Session()
    retry = Retry(
        total=retries,
        read=retries,
        connect=retries,
        backoff_factor=backoff_factor,
        status_forcelist=status_forcelist,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def get_thread_session() -> requests.Session:
    """Returns a dedicated requests.Session with retries for the calling thread."""
    if not hasattr(_THREAD_LOCAL, "session"):
        _THREAD_LOCAL.session = requests_retry_session()
    return _THREAD_LOCAL.session


def get_token(credential_set: str) -> str:
    """
    return token string
    check for existing valid token in in-memory cache, then token file
    if the file does not exist or the token is out of date, create token
    """
    if credential_set in _TOKEN_CACHE:
        time_issued, token = _TOKEN_CACHE[credential_set]
        if time.time() - time_issued < 500:
            return token

    token_file = Path(f"{credential_set}.token.file")
    if token_file.is_file():
        parts = token_file.read_text().split("\n")
        if len(parts) >= 2:
            time_issued, sessiontoken = parts[0], parts[1]
            # tokens are valid for 500 seconds
            if time.time() - float(time_issued) < 500:
                _TOKEN_CACHE[credential_set] = (float(time_issued), sessiontoken)
                return sessiontoken

    return create_token(credential_set, token_file)


def create_token(credential_set: str, token_file: Path) -> str:
    """
    request token string based on credentials
    write time and token to a file and return token
    """

    creds = prsvcreds.Credentials()
    user, pw, tenant = creds.get_credentials(credential_set)

    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    payload = f"username={user}&password={pw}&tenant={tenant}"
    response = requests.post(TOKEN_BASE_URL, headers=headers, data=payload, timeout=30)
    data = response.json()

    if not data.get("success"):
        raise prsvcreds.PrsvCredentialException(
            f"Invalid credentials. Update the file at {str(prsvcreds.CREDS_INI)}"
        )

    now = time.time()
    token_file.write_text(f"{now}\n{data['token']}")
    _TOKEN_CACHE[credential_set] = (now, data["token"])

    return data["token"]


def find_apiversion(credential_set: str) -> str:
    if credential_set in _VERSION_CACHE:
        return _VERSION_CACHE[credential_set]

    schemas_url = "https://nypl.preservica.com/api/admin/schemas"
    token = get_token(credential_set)
    headers = {
        "Preservica-Access-Token": token,
        "Content-Type": "application/xml",
    }
    response = requests.get(schemas_url, headers=headers, timeout=30)
    root = ET.fromstring(response.text)

    version_search = re.search(r"v(\d+\.\d+)\}", root.tag)
    if version_search:
        version = version_search.group(1)
        _VERSION_CACHE[credential_set] = version
        return version
    return ""


def get_auth_token(credentials_name: str) -> tuple[str, str]:
    """Thread-safe retrieval of (token, api_version)."""
    with _TOKEN_LOCK:
        token = get_token(credentials_name)
        version = find_apiversion(credentials_name)
        return token, version


def refresh_auth_token(credentials_name: str, old_token: str) -> tuple[str, str]:
    """Thread-safe forced token refresh when a 401 Unauthorized is encountered."""
    with _TOKEN_LOCK:
        # Check if another thread already refreshed the token
        if credentials_name in _TOKEN_CACHE:
            _, cached_token = _TOKEN_CACHE[credentials_name]
            if cached_token and cached_token != old_token:
                return cached_token, find_apiversion(credentials_name)

        _TOKEN_CACHE.pop(credentials_name, None)
        token_file = Path(f"{credentials_name}.token.file")
        if token_file.exists():
            try:
                token_file.unlink()
            except OSError:
                pass

        token = get_token(credentials_name)
        version = find_apiversion(credentials_name)
        return token, version


def get_uuids_for_title(
    token: str,
    pkg_title: str,
    parent_uuid: str,
    session: requests.Session = None,
) -> list[str]:
    """Searches for Structural Object UUIDs matching a title within `parent_uuid`."""
    req = session or get_thread_session()
    query_params = {
        "q": "",
        "fields": [
            {"name": "xip.title", "values": [pkg_title]},
            {"name": "xip.document_type", "values": ["SO"]},
        ],
    }
    query = json.dumps(query_params)
    url = (
        f"https://nypl.preservica.com/api/content/search-within"
        f"?q={requests.utils.quote(query)}"
        f"&parenthierarchy={parent_uuid}"
        f"&start=0"
        f"&max=100"
        f"&metadata=''"
    )
    headers = {"Preservica-Access-Token": token}

    try:
        res = req.get(url, headers=headers, timeout=30)
        res.raise_for_status()
        data = res.json()
        if data.get("success") and data.get("value", {}).get("totalHits", 0) > 0:
            object_ids = data["value"].get("objectIds", [])
            return [u[-36:] for u in object_ids]
    except Exception as e:
        logging.error(f"Error searching for {pkg_title} UUIDs: {e}")

    return []


def fetch_ingest_date(
    token: str,
    version: str,
    uuid: str,
    session: requests.Session = None,
) -> str:
    """Fetches the Ingest event date from the Preservica Entity API for a Structural Object."""
    req = session or get_thread_session()
    url = f"https://nypl.preservica.com/api/entity/structural-objects/{uuid}/event-actions?start=0&max=100"
    headers = {"Preservica-Access-Token": token}
    namespaces = {"xip": f"http://preservica.com/XIP/v{version}"}

    for attempt in range(2):
        try:
            res = req.get(url, headers=headers, timeout=30)
            res.raise_for_status()
            root = ET.fromstring(res.text)

            for action in root.findall(".//xip:EventAction", namespaces):
                if action.get("commandType") == "command_create":
                    event = action.find("xip:Event", namespaces)
                    if event is not None and event.get("type") == "Ingest":
                        date_elem = event.find("xip:Date", namespaces)
                        if date_elem is not None and date_elem.text:
                            return date_elem.text
        except Exception as e:
            logging.debug(f"Attempt {attempt + 1}: Failed to get ingest date for {uuid}: {e}")

        if attempt == 0:
            time.sleep(1)

    return "Unknown Date"


def is_already_in_parent(
    entity_uuid: str,
    target_parent_uuid: str,
    credentials_name: str,
    session: requests.Session = None,
) -> bool:
    """Checks if an entity's direct parent in Preservica already matches `target_parent_uuid`."""
    req = session or get_thread_session()
    token, version = get_auth_token(credentials_name)
    url = f"https://nypl.preservica.com/api/entity/structural-objects/{entity_uuid}"
    headers = {"Preservica-Access-Token": token}

    try:
        res = req.get(url, headers=headers, timeout=20)
        if res.status_code == 401:
            token, version = refresh_auth_token(credentials_name, token)
            headers["Preservica-Access-Token"] = token
            res = req.get(url, headers=headers, timeout=20)

        if res.status_code == 200:
            root = ET.fromstring(res.text)
            namespaces = {"xip": f"http://preservica.com/XIP/v{version}"}
            parent_elem = root.find(".//xip:Parent", namespaces)
            if parent_elem is not None and parent_elem.text:
                return parent_elem.text.strip().lower() == target_parent_uuid.strip().lower()
    except Exception as e:
        logging.debug(f"Failed to check parent ref for {entity_uuid}: {e}")

    return False


def get_ingest_monitors(
    token: str,
    statuses: tuple = INGEST_MONITOR_STATUSES,
    page_size: int = 150,
    max_pages_historical: int = 10,
    session: requests.Session = None,
) -> list[dict]:
    """
    gets selected status process monitor entries from Preservica for parsing.
    """
    req = session or get_thread_session()
    headers = {
        "Preservica-Access-Token": token,
        "accept": "application/json;charset=UTF-8",
    }
    all_monitors = []

    for status in statuses:
        start = 0
        pages_fetched = 0
        is_historical = status in {"Succeeded", "Failed"}

        while True:
            params = {
                "status": status,
                "category": "Ingest",
                "start": start,
                "max": page_size,
            }
            response = req.get(
                PROCESS_MONITOR_URL, headers=headers, params=params, timeout=30
            )
            response.raise_for_status()
            data = response.json()

            if not data.get("success"):
                break

            value = data.get("value", {})
            monitors = value.get("monitors", [])
            if not monitors:
                break

            all_monitors.extend(monitors)
            pages_fetched += 1

            total_results = value.get("paging", {}).get("totalResults", 0)
            start += page_size

            if start >= total_results:
                break
            if is_historical and max_pages_historical and pages_fetched >= max_pages_historical:
                break

    return all_monitors

def find_package_ingest_monitor(pkg_id: str, monitors: list[dict]) -> dict | None:
    """
    Returns the single highest-priority monitor for `pkg_id` (active Running/Pending first,
    otherwise most recently started).
    """
    matches = find_package_ingest_monitors(pkg_id, monitors)
    if not matches:
        return None

    active = [m for m in matches if m.get("status") in ("Running", "Pending")]
    return active[0] if active else matches[0]

def find_package_ingest_monitors(pkg_id: str, monitors: list[dict]) -> list[dict]:
    """
    Returns all monitors whose name contains `pkg_id` delimited by _, /, or string bounds,
    sorted from most recent to oldest by `started`.
    """
    pattern = re.compile(rf"(?:^|[_/]){re.escape(pkg_id)}(?:$|[_/])")
    matches = [m for m in monitors if pattern.search(m.get("name", ""))]
    return sorted(matches, key=lambda m: m.get("started", ""), reverse=True)

def main():
    get_token()