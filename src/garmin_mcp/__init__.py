"""
Modular MCP Server for Garmin Connect Data
"""

import json
import os
import sys
import threading

import requests
from mcp.server.fastmcp import FastMCP

from garth.exc import GarthHTTPError
from garminconnect import Garmin, GarminConnectAuthenticationError


def _to_json_str(data):
    """Convert data to JSON string if it's not already a string"""
    if isinstance(data, str):
        return data
    try:
        return json.dumps(data, indent=2, default=str)
    except (TypeError, ValueError):
        return str(data)

# Import all modules
from garmin_mcp import activity_management
from garmin_mcp import health_wellness
from garmin_mcp import user_profile
from garmin_mcp import devices
from garmin_mcp import gear_management
from garmin_mcp import weight_management
from garmin_mcp import challenges
from garmin_mcp import training
from garmin_mcp import workouts
from garmin_mcp import data_management
from garmin_mcp import womens_health
from garmin_mcp import recommendations

def get_mfa() -> str:
    """Get MFA code non-interactively for container/Kubernetes environments.

    Sources (checked in order):
    - GARMIN_MFA_CODE env var
    - GARMIN_MFA_CODE_FILE pointing to a file containing the code
    - Poll for up to GARMIN_MFA_WAIT_SECONDS for either of the above to appear
    """
    print("\nGarmin Connect MFA required. Awaiting code via env or file...")

    mfa_code = os.environ.get("GARMIN_MFA_CODE")
    if mfa_code:
        return mfa_code.strip()

    mfa_file = os.environ.get("GARMIN_MFA_CODE_FILE")
    if mfa_file and os.path.exists(os.path.expanduser(mfa_file)):
        with open(os.path.expanduser(mfa_file), "r") as f:
            return f.read().strip()

    # Optional polling window to allow sidecar/secret updates
    wait_seconds = int(os.environ.get("GARMIN_MFA_WAIT_SECONDS", "0") or 0)
    if wait_seconds > 0:
        import time

        end_time = time.time() + wait_seconds
        while time.time() < end_time:
            mfa_code = os.environ.get("GARMIN_MFA_CODE")
            if mfa_code:
                return mfa_code.strip()

            mfa_file = os.environ.get("GARMIN_MFA_CODE_FILE")
            if mfa_file and os.path.exists(os.path.expanduser(mfa_file)):
                with open(os.path.expanduser(mfa_file), "r") as f:
                    return f.read().strip()

            time.sleep(1)

    # Fallback to interactive terminal input if running in an interactive session (e.g. docker run -it)
    import sys
    if sys.stdin.isatty():
        try:
            val = input("Enter Garmin Connect MFA Code: ").strip()
            if val:
                return val
        except Exception:
            pass

    raise RuntimeError(
        "MFA code required but not provided. Set GARMIN_MFA_CODE or GARMIN_MFA_CODE_FILE "
        "(optional: GARMIN_MFA_WAIT_SECONDS to poll)."
    )

# Get credentials from environment
email = os.environ.get("GARMIN_EMAIL")
password = os.environ.get("GARMIN_PASSWORD")
tokenstore = os.getenv("GARMINTOKENS") or "~/.garminconnect"
tokenstore_base64 = os.getenv("GARMINTOKENS_BASE64") or "~/.garminconnect_base64"


def init_api(email, password):
    """Initialize Garmin API with your credentials."""
    if os.environ.get("GARMIN_MCP_TEST_MODE") == "true":
        print("Running in TEST MODE with mock Garmin client.")
        from unittest.mock import MagicMock
        mock_client = MagicMock()
        mock_client.get_devices.return_value = [{"deviceId": "123", "modelName": "Fenix 7"}]
        mock_client.get_activities.return_value = [{"activityId": 12345, "activityName": "Morning Run", "startTimeLocal": "2026-06-05 08:00:00"}]
        mock_client.get_steps_data.return_value = [{"startDateTime": "2026-06-05T00:00:00", "steps": 10000}]
        return mock_client

    try:
        # Using Oauth1 and OAuth2 token files from directory
        print(
            f"Trying to login to Garmin Connect using token data from directory '{tokenstore}'...\n"
        )

        # Using Oauth1 and Oauth2 tokens from base64 encoded string
        # print(
        #     f"Trying to login to Garmin Connect using token data from file '{tokenstore_base64}'...\n"
        # )
        # dir_path = os.path.expanduser(tokenstore_base64)
        # with open(dir_path, "r") as token_file:
        #     tokenstore = token_file.read()

        garmin = Garmin()
        garmin.login(tokenstore)

    except (FileNotFoundError, GarthHTTPError, GarminConnectAuthenticationError):
        # Session is expired. You'll need to log in again
        print(
            "Login tokens not present, login with your Garmin Connect credentials to generate them.\n"
            f"They will be stored in '{tokenstore}' for future use.\n"
        )
        try:
            garmin = Garmin(
                email=email, password=password, is_cn=False, prompt_mfa=get_mfa
            )
            garmin.login()
            # Save Oauth1 and Oauth2 token files to directory for next login
            garmin.garth.dump(tokenstore)
            print(
                f"Oauth tokens stored in '{tokenstore}' directory for future use. (first method)\n"
            )
            # Encode Oauth1 and Oauth2 tokens to base64 string and safe to file for next login (alternative way)
            token_base64 = garmin.garth.dumps()
            dir_path = os.path.expanduser(tokenstore_base64)
            with open(dir_path, "w") as token_file:
                token_file.write(token_base64)
            print(
                f"Oauth tokens encoded as base64 string and saved to '{dir_path}' file for future use. (second method)\n"
            )
        except (
            FileNotFoundError,
            GarthHTTPError,
            GarminConnectAuthenticationError,
            requests.exceptions.HTTPError,
        ) as err:
            print(err)
            return None

    return garmin


import asyncio
import datetime
import hashlib
import time

# Global in-memory cache for short-term TTL
# format: cache_key -> (timestamp, value)
_mem_cache = {}
_MEM_CACHE_TTL = 300  # 5 minutes in seconds

def is_write_operation(func_name: str) -> bool:
    """Check if the tool function is a write/mutation operation."""
    return func_name.startswith(("add_", "set_", "update_", "delete_", "remove_", "post_", "create_"))

def is_date_older_than_7_days(date_str: str) -> bool:
    """Check if a date string in YYYY-MM-DD format is older than 7 days from today."""
    try:
        dt = datetime.datetime.strptime(date_str.strip(), "%Y-%m-%d").date()
        today = datetime.date.today()
        return (today - dt).days > 7
    except Exception:
        # If it fails to parse (e.g. dynamic relative string like "today", "yesterday"),
        # treat it as recent (not older than 7 days) to prevent permanent caching of dynamic values.
        return False

def is_permanent_query(func_name: str, kwargs: dict) -> bool:
    """Determine if query results should be cached permanently on disk.
    
    1. If the tool is query-only and contains activity_id or activityId.
    2. If the tool contains date/start_date/end_date and all of them are older than 7 days.
    """
    if is_write_operation(func_name):
        return False
        
    # Activity IDs and device IDs: completed activities or device structures are generally historical/static
    if "activity_id" in kwargs or "activityId" in kwargs:
        return True
        
    has_date_args = False
    all_dates_old = True
    
    for key, val in kwargs.items():
        if key in ("date", "start_date", "end_date") and isinstance(val, str):
            has_date_args = True
            if not is_date_older_than_7_days(val):
                all_dates_old = False
                
    if has_date_args and all_dates_old:
        return True
        
    return False

def is_empty_result(result) -> bool:
    """Check if a Garmin result carries no data: None, empty str/dict/list,
    or a JSON string encoding null/{}/[].

    Empty results for recent dates (within the last 7 days) must not be
    cached — the data may simply not have synced from the watch yet, and a
    cached empty snapshot would otherwise be served for the TTL window (or
    forever, once the date crosses the 7-day permanent-cache boundary).
    """
    if result is None:
        return True
    if isinstance(result, (dict, list, tuple)):
        return len(result) == 0
    if isinstance(result, str):
        stripped = result.strip()
        return stripped in ("", "null", "{}", "[]", '""')
    return False

def get_cache_key(func_name: str, args: tuple, kwargs: dict) -> str:
    """Generate a unique SHA256 key for a tool function call and its arguments."""
    # Serialize arguments reliably
    serialized = json.dumps({"args": args, "kwargs": kwargs}, sort_keys=True, default=str)
    args_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]
    return f"{func_name}_{args_hash}"

from typing import Any, Optional

def read_from_disk_cache(cache_key: str, max_age_seconds: Optional[float] = None) -> Optional[str]:
    """Read cached result from disk if it exists, otherwise return None."""
    try:
        cache_dir = os.path.join(os.path.expanduser(tokenstore), "cache", "perm")
        cache_file = os.path.join(cache_dir, f"{cache_key}.json")
        if os.path.exists(cache_file):
            if max_age_seconds is not None:
                mtime = os.path.getmtime(cache_file)
                if time.time() - mtime > max_age_seconds:
                    return None
            with open(cache_file, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        print(f"Error reading disk cache: {e}")
    return None

def write_to_disk_cache(cache_key: str, data: Any):
    """Write result to disk cache."""
    try:
        cache_dir = os.path.join(os.path.expanduser(tokenstore), "cache", "perm")
        os.makedirs(cache_dir, exist_ok=True)
        cache_file = os.path.join(cache_dir, f"{cache_key}.json")
        with open(cache_file, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, default=str)
    except Exception as e:
        print(f"Error writing disk cache: {e}")

def delete_from_disk_cache(cache_key: str):
    """Remove a cache entry from disk, if present."""
    try:
        cache_file = os.path.join(os.path.expanduser(tokenstore), "cache", "perm", f"{cache_key}.json")
        if os.path.exists(cache_file):
            os.remove(cache_file)
    except Exception as e:
        print(f"Error deleting disk cache: {e}")

def read_recent_from_disk_cache(cache_key: str, max_age_seconds: Optional[float] = None) -> Optional[str]:
    """Read a disk-cache entry for a recent/dynamic query.

    Empty entries (e.g. written before empty-result caching was disabled) are
    deleted and treated as misses, so a no-data snapshot can neither be served
    stale nor silently become permanent once its date ages past 7 days.
    """
    val = read_from_disk_cache(cache_key)
    if val is None:
        return None
    if is_empty_result(val):
        print(f"[CACHE] Cleaning empty cached entry for recent/dynamic query (key: {cache_key}).", file=sys.stderr, flush=True)
        delete_from_disk_cache(cache_key)
        return None
    if max_age_seconds is not None:
        return read_from_disk_cache(cache_key, max_age_seconds=max_age_seconds)
    return val


# ---------------------------------------------------------------------------
# Shared HTTP guard + helpers for the read-only /api/health-export endpoint.
# These reuse the same API-key check and disk-cache infrastructure the MCP
# transport already relies on, so no second auth path / tunnel is introduced.
# ---------------------------------------------------------------------------

def _is_authorized(scope) -> bool:
    """Shared API-key guard used by the MCP transport and the REST endpoint.

    Open when GARMIN_MCP_API_KEY is unset; otherwise accepts a matching
    ``Authorization: Bearer <key>`` header, ``X-Api-Key`` header, or
    ``?api_key=`` query param.
    """
    api_key = os.environ.get("GARMIN_MCP_API_KEY")
    if not api_key:
        return True

    import urllib.parse

    headers = dict(scope.get("headers", []))
    auth_header = headers.get(b"authorization", b"").decode("utf-8")
    api_key_header = headers.get(b"x-api-key", b"").decode("utf-8")
    query_params = urllib.parse.parse_qs(scope.get("query_string", b"").decode("utf-8"))
    api_key_query = query_params.get("api_key", [None])[0]

    return (
        auth_header == f"Bearer {api_key}"
        or api_key_header == api_key
        or api_key_query == api_key
    )


async def _send_json(send, status: int, body):
    """Write a JSON ASGI response."""
    payload = json.dumps(body, default=str).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json")],
    })
    await send({"type": "http.response.body", "body": payload})


_health_export_offset_cache = {"value": None}


def _parse_offset_minutes(text: str) -> int:
    """Parse a UTC-offset override like ``+02:00``, ``-0500``, or plain minutes."""
    text = text.strip()
    sign = 1
    if text and text[0] in "+-":
        sign = -1 if text[0] == "-" else 1
        text = text[1:]
    if ":" in text:
        hh, mm = text.split(":", 1)
        return sign * (int(hh) * 60 + int(mm))
    return sign * int(text)


def _find_timezone_name(obj, depth: int = 0):
    """Best-effort search of a profile-settings payload for an IANA tz string."""
    if depth > 3:
        return None
    if isinstance(obj, str):
        return obj if ("/" in obj and len(obj) <= 64) else None
    if isinstance(obj, dict):
        for key, val in obj.items():
            if "timezone" in key.lower() or "time_zone" in key.lower():
                found = _find_timezone_name(val, depth + 1)
                if found:
                    return found
        for val in obj.values():
            found = _find_timezone_name(val, depth + 1)
            if found:
                return found
    if isinstance(obj, list):
        for val in obj:
            found = _find_timezone_name(val, depth + 1)
            if found:
                return found
    return None


def get_health_export_offset_minutes(client) -> int:
    """Resolve the UTC offset (minutes) to stamp on exported timestamps.

    Precedence: ``GARMIN_HEALTH_EXPORT_UTC_OFFSET`` env override -> the user's
    Garmin profile timezone (via zoneinfo, memoized) -> UTC (0). Calling the
    profile endpoint also doubles as a session-liveness probe so a dead Garmin
    session surfaces as 502 rather than an all-empty bundle.
    """
    import sys

    env = os.environ.get("GARMIN_HEALTH_EXPORT_UTC_OFFSET")
    if env:
        try:
            return _parse_offset_minutes(env)
        except Exception:
            print(
                f"[HEALTH-EXPORT] Invalid GARMIN_HEALTH_EXPORT_UTC_OFFSET={env!r}; ignoring.",
                file=sys.stderr, flush=True,
            )

    if _health_export_offset_cache["value"] is not None:
        return _health_export_offset_cache["value"]

    minutes = 0
    settings = client.get_userprofile_settings()  # may raise -> caller maps to 502
    tzname = _find_timezone_name(settings)
    if tzname:
        try:
            from zoneinfo import ZoneInfo
            off = datetime.datetime.now(ZoneInfo(tzname)).utcoffset()
            if off is not None:
                minutes = int(off.total_seconds() // 60)
        except Exception as e:
            print(f"[HEALTH-EXPORT] Could not resolve tz {tzname!r}: {e}",
                  file=sys.stderr, flush=True)
    _health_export_offset_cache["value"] = minutes
    return minutes


_garmin_api_lock = threading.Lock()


class _HealthExportCachedClient:
    """Disk-cached facade over the live Garmin client for the export endpoint.

    Uses the existing on-disk cache helpers but under an isolated key prefix so
    it never collides with the MCP tool / prefetch cache entries. Recent dates
    (<= 7 days) get a 4-hour TTL; older dates are treated as permanent. This
    keeps a wide date-range export from fanning out into a rate-limit-tripping
    storm of repeated live Garmin calls.
    """

    _PER_DAY = (
        "get_hrv_data", "get_spo2_data", "get_respiration_data",
        "get_rhr_day", "get_max_metrics", "get_hydration_data",
    )

    def __init__(self, real):
        self._real = real

    def _cached(self, name, cache_kwargs, max_age, *call_args):
        shared_key = get_cache_key(name, (), cache_kwargs)
        he_key = "healthexport_" + shared_key

        # For recent dates (max_age set) empty cached entries are cleaned from
        # disk and treated as misses: the data may not have synced yet.
        def read_cache(key):
            if max_age is not None:
                return read_recent_from_disk_cache(key, max_age_seconds=max_age)
            return read_from_disk_cache(key)

        def usable(val):
            return val is not None and not (isinstance(val, str) and val.startswith("Error "))

        # Try shared MCP/prefetch cache first — but only accept raw dicts/lists,
        # not processed strings like "No HRV data found for <date>."
        cached = read_cache(shared_key)
        if isinstance(cached, (dict, list)):
            return cached

        cached = read_cache(he_key)
        if usable(cached):
            return cached

        # Cache miss — serialise live API calls: the Garmin client is not thread-safe
        # and the API rate-limits concurrent requests.
        with _garmin_api_lock:
            # Re-check inside the lock in case another thread just populated it.
            cached = read_cache(he_key)
            if usable(cached):
                return cached
            result = getattr(self._real, name)(*call_args)
        # Never cache an empty result for recent dates (max_age set): the data
        # may simply not have synced from the watch yet.
        if not (max_age is not None and is_empty_result(result)):
            write_to_disk_cache(he_key, result)
        return result

    def __getattr__(self, name):
        # Only reached for attributes not found normally (i.e. the per-day
        # getters); everything else (incl. _real) resolves before this.
        if name in self._PER_DAY:
            def call(cdate):
                max_age = None if is_date_older_than_7_days(cdate) else 14400
                return self._cached(name, {"date": cdate}, max_age, cdate)
            return call
        return getattr(self._real, name)

    def get_blood_pressure(self, start, end):
        max_age = None if is_date_older_than_7_days(end) else 14400
        return self._cached(
            "get_blood_pressure", {"start_date": start, "end_date": end},
            max_age, start, end,
        )


_prefetch_started = False

async def prefetch_background_daemon(garmin_client):
    """Background task to prefetch historical Garmin Connect data and populate the disk cache."""
    import asyncio
    import sys
    import os
    import datetime
    
    print("[PREFETCH] Background prefetch daemon starting in 10 seconds...", file=sys.stderr, flush=True)
    await asyncio.sleep(10)
    
    while True:
        try:
            print("[PREFETCH] Starting background prefetching cycle...", file=sys.stderr, flush=True)
            
            # Determine prefetch range
            try:
                days = int(os.environ.get("GARMIN_PREFETCH_DAYS", "180"))
            except ValueError:
                days = 180
                
            today = datetime.date.today()
            start_date = today - datetime.timedelta(days=days)
            start_date_str = start_date.strftime("%Y-%m-%d")
            today_str = today.strftime("%Y-%m-%d")
            
            print(f"[PREFETCH] Prefetch range: {start_date_str} to {today_str} ({days} days)", file=sys.stderr, flush=True)
            
            # Helper to execute a query in a worker thread and cache it
            async def fetch_and_cache(func_name, cache_kwargs, client_method_name, *method_args, max_age_seconds=None, **method_kwargs):
                cache_key = get_cache_key(func_name, (), cache_kwargs)
                
                # Check if already in disk cache. For recent dates (max_age set),
                # empty entries are cleaned from disk and treated as misses.
                if max_age_seconds is not None:
                    cached_val = read_recent_from_disk_cache(cache_key, max_age_seconds=max_age_seconds)
                else:
                    cached_val = read_from_disk_cache(cache_key)
                if cached_val is not None:
                    return cached_val
                
                print(f"[PREFETCH] Cache MISS for '{func_name}' with kwargs={cache_kwargs}. Querying Garmin API...", file=sys.stderr, flush=True)
                
                def run_api():
                    method = getattr(garmin_client, client_method_name)
                    return method(*method_args, **method_kwargs)
                    
                try:
                    result = await asyncio.to_thread(run_api)
                    json_result = _to_json_str(result)

                    # Store result in permanent disk cache — but never cache an
                    # empty result for recent dates (max_age set), as the data
                    # may simply not have synced from the watch yet.
                    if max_age_seconds is not None and is_empty_result(json_result):
                        print(f"[PREFETCH] Empty result for '{func_name}' with kwargs={cache_kwargs}; skipping cache for recent date.", file=sys.stderr, flush=True)
                    else:
                        write_to_disk_cache(cache_key, json_result)
                    
                    # Respect rate limits: sleep 3.0s after a real API request
                    await asyncio.sleep(3.0)
                    return json_result
                except Exception as e:
                    err_msg = str(e)
                    print(f"[PREFETCH] Error querying '{func_name}' with kwargs={cache_kwargs}: {err_msg}", file=sys.stderr, flush=True)
                    if "429" in err_msg or "too many requests" in err_msg.lower():
                        print("[PREFETCH] Rate limit detected. Pausing prefetcher for 15 minutes...", file=sys.stderr, flush=True)
                        await asyncio.sleep(900)
                    else:
                        await asyncio.sleep(5.0)
                    return None

            # 1. Prefetch Bulk Activities
            print("[PREFETCH] Prefetching bulk activities...", file=sys.stderr, flush=True)
            activities_json = await fetch_and_cache(
                "get_activities_by_date",
                {"start_date": start_date_str, "end_date": today_str, "activity_type": ""},
                "get_activities_by_date",
                start_date_str,
                today_str,
                None,
                max_age_seconds=14400
            )
            
            activity_ids = []
            if activities_json and activities_json.strip().startswith("["):
                try:
                    activities = json.loads(activities_json)
                    if isinstance(activities, list):
                        for act in activities:
                            act_id = act.get("activityId")
                            if act_id:
                                activity_ids.append(act_id)
                except Exception as e:
                    print(f"[PREFETCH] Warning: Failed to parse activities list: {e}", file=sys.stderr, flush=True)

            print(f"[PREFETCH] Found {len(activity_ids)} activities in the last {days} days.", file=sys.stderr, flush=True)

            # 2. Prefetch Daily Wellness Metrics (Stats, Sleep, Steps, HRV, Readiness)
            daily_endpoints = [
                ("get_stats", "get_stats"),
                ("get_sleep_data", "get_sleep_data"),
                ("get_steps_data", "get_steps_data"),
                ("get_hrv_data", "get_hrv_data"),
                ("get_training_readiness", "get_training_readiness")
            ]
            
            skipped_count = 0
            fetched_count = 0
            
            for i in range(days + 1):
                query_date = today - datetime.timedelta(days=i)
                query_date_str = query_date.strftime("%Y-%m-%d")
                
                # Dynamic recent data (<= 7 days old) should be refreshed if older than 4 hours.
                # Older historical data (> 7 days old) is permanent and can be skipped if present on disk.
                is_old = is_date_older_than_7_days(query_date_str)
                max_age = None if is_old else 14400
                
                # Check each daily endpoint
                for func_name, client_method in daily_endpoints:
                    cache_key = get_cache_key(func_name, (), {"date": query_date_str})
                    if max_age is not None:
                        cached_daily = read_recent_from_disk_cache(cache_key, max_age_seconds=max_age)
                    else:
                        cached_daily = read_from_disk_cache(cache_key)
                    if cached_daily is not None:
                        skipped_count += 1
                        await asyncio.sleep(0.01)
                        continue
                        
                    res = await fetch_and_cache(
                        func_name,
                        {"date": query_date_str},
                        client_method,
                        query_date_str,
                        max_age_seconds=max_age
                    )
                    if res:
                        fetched_count += 1

            print(f"[PREFETCH] Daily wellness prefetching completed. Fetched: {fetched_count}, Skipped: {skipped_count}", file=sys.stderr, flush=True)

            # 3. Prefetch Activity Details & Splits
            act_skipped = 0
            act_fetched = 0
            for act_id in activity_ids:
                # get_activity cache key
                act_cache_key = get_cache_key("get_activity", (), {"activity_id": act_id})
                if read_from_disk_cache(act_cache_key) is None:
                    res = await fetch_and_cache(
                        "get_activity",
                        {"activity_id": act_id},
                        "get_activity",
                        act_id
                    )
                    if res:
                        act_fetched += 1
                else:
                    act_skipped += 1
                    
                # get_activity_splits cache key
                splits_cache_key = get_cache_key("get_activity_splits", (), {"activity_id": act_id})
                if read_from_disk_cache(splits_cache_key) is None:
                    res = await fetch_and_cache(
                        "get_activity_splits",
                        {"activity_id": act_id},
                        "get_activity_splits",
                        act_id
                    )
                    if res:
                        act_fetched += 1
                else:
                    act_skipped += 1

            print(f"[PREFETCH] Activity details prefetching completed. Fetched: {act_fetched}, Skipped: {act_skipped}", file=sys.stderr, flush=True)
            print("[PREFETCH] Background prefetching cycle completed successfully.", file=sys.stderr, flush=True)
            
        except Exception as e:
            print(f"[PREFETCH] Error in prefetch cycle: {e}", file=sys.stderr, flush=True)
            
        await asyncio.sleep(12 * 3600)


def main():
    """Initialize the MCP server and register all tools"""

    import sys
    original_stdout = sys.stdout
    transport = os.environ.get("GARMIN_MCP_TRANSPORT", "http")
    if transport == "stdio":
        sys.stdout = sys.stderr

    # Initialize Garmin client
    garmin_client = init_api(email, password)
    if not garmin_client:
        print("Failed to initialize Garmin Connect client. Exiting.")
        return

    print("Garmin Connect client initialized successfully.")

    # Configure all modules with the Garmin client
    activity_management.configure(garmin_client)
    health_wellness.configure(garmin_client)
    user_profile.configure(garmin_client)
    devices.configure(garmin_client)
    gear_management.configure(garmin_client)
    weight_management.configure(garmin_client)
    challenges.configure(garmin_client)
    training.configure(garmin_client)
    workouts.configure(garmin_client)
    data_management.configure(garmin_client)
    womens_health.configure(garmin_client)
    recommendations.configure(garmin_client)

    # Create the MCP app
    app = FastMCP("Garmin Connect v1.0")

    # Patch app.tool to support hybrid caching and thread-concurrency
    original_tool = app.tool

    def patched_tool(*args, **kwargs):
        decorator = original_tool(*args, **kwargs)

        def wrapper(func):
            import inspect
            from functools import wraps
            import asyncio

            @wraps(func)
            async def async_wrapper(*a, **kw):
                func_name = func.__name__

                # Check and start prefetch daemon if not started yet
                global _prefetch_started
                if not _prefetch_started and os.environ.get("GARMIN_MCP_TEST_MODE") != "true":
                    _prefetch_started = True
                    asyncio.create_task(prefetch_background_daemon(garmin_client))
                    print("[PREFETCH] First tool call: Prefetch daemon scheduled.", file=sys.stderr, flush=True)

                # 1. Bypass cache for writes/mutations
                if is_write_operation(func_name):
                    print(f"[CACHE] Write operation '{func_name}' with args={a} kwargs={kw}. Bypassing cache.", file=sys.stderr, flush=True)
                    def run_write_sync():
                        if inspect.iscoroutinefunction(func):
                            coro = func(*a, **kw)
                            try:
                                coro.send(None)
                            except StopIteration as e:
                                return e.value
                        else:
                            return func(*a, **kw)
                    return _to_json_str(await asyncio.to_thread(run_write_sync))

                # Generate cache key
                cache_key = get_cache_key(func_name, a, kw)

                # 2. Check Disk Cache (for historical/permanent data)
                if is_permanent_query(func_name, kw):
                    cached_val = read_from_disk_cache(cache_key)
                    if cached_val is not None and not (isinstance(cached_val, str) and cached_val.startswith("Error ")):
                        print(f"[CACHE] Disk cache HIT for '{func_name}' with kwargs={kw} (key: {cache_key})", file=sys.stderr, flush=True)
                        return _to_json_str(cached_val)

                # 3. Check Memory/Temporary Disk Cache (for recent/dynamic data)
                else:
                    now = time.time()
                    if cache_key in _mem_cache:
                        ts, val = _mem_cache[cache_key]
                        if now - ts < _MEM_CACHE_TTL and not (isinstance(val, str) and val.startswith("Error ")):
                            print(f"[CACHE] Memory cache HIT for '{func_name}' with kwargs={kw} (key: {cache_key})", file=sys.stderr, flush=True)
                            return _to_json_str(val)

                    # Check disk cache with a 4-hour TTL for recent/dynamic queries.
                    # Empty entries are cleaned and treated as misses.
                    cached_val = read_recent_from_disk_cache(cache_key, max_age_seconds=14400)
                    if cached_val is not None and not (isinstance(cached_val, str) and cached_val.startswith("Error ")):
                        print(f"[CACHE] Recent disk cache HIT for '{func_name}' with kwargs={kw} (key: {cache_key})", file=sys.stderr, flush=True)
                        _mem_cache[cache_key] = (now, cached_val)
                        return _to_json_str(cached_val)

                # 4. Cache Miss: Execute tool in thread executor
                print(f"[CACHE] Cache MISS for '{func_name}' with kwargs={kw} (key: {cache_key}). Querying Garmin API in background thread...", file=sys.stderr, flush=True)
                def run_tool_sync():
                    if inspect.iscoroutinefunction(func):
                        coro = func(*a, **kw)
                        try:
                            coro.send(None)
                        except StopIteration as e:
                            return e.value
                    else:
                        return func(*a, **kw)

                result = await asyncio.to_thread(run_tool_sync)
                # Coerce to the declared str return type at the cache boundary so
                # the @app.tool() `-> str` contract holds regardless of what the
                # tool (or a stale on-disk cache entry) produced. Keeps future
                # cache writes as strings and lets is_empty_result / "Error "
                # checks below operate on the JSON-encoded form.
                result = _to_json_str(result)

                # Print a truncated preview of the Garmin API query result to stderr
                result_str = str(result)
                result_preview = (result_str[:200] + "...") if len(result_str) > 200 else result_str
                print(f"[CACHE] Garmin API query for '{func_name}' with kwargs={kw} returned: {result_preview}", file=sys.stderr, flush=True)

                # 5. Store result in appropriate cache (skip on transient errors)
                if isinstance(result, str) and result.startswith("Error "):
                    print(f"[CACHE] Skipping cache for '{func_name}' due to error result (key: {cache_key}).", file=sys.stderr, flush=True)
                elif not is_permanent_query(func_name, kw) and is_empty_result(result):
                    # Recent/dynamic query returned nothing — data may not have
                    # synced yet, so don't cache it (it would be served stale for
                    # up to 4h, or permanently once the date ages past 7 days).
                    print(f"[CACHE] Skipping cache for '{func_name}' due to empty result on recent/dynamic query (key: {cache_key}).", file=sys.stderr, flush=True)
                elif is_permanent_query(func_name, kw):
                    print(f"[CACHE] Storing result for '{func_name}' in permanent disk cache (key: {cache_key}).", file=sys.stderr, flush=True)
                    write_to_disk_cache(cache_key, result)
                else:
                    print(f"[CACHE] Storing result for '{func_name}' in memory cache (key: {cache_key}).", file=sys.stderr, flush=True)
                    _mem_cache[cache_key] = (time.time(), result)
                    print(f"[CACHE] Storing result for '{func_name}' in temporary disk cache (key: {cache_key}).", file=sys.stderr, flush=True)
                    write_to_disk_cache(cache_key, result)

                return result

            return decorator(async_wrapper)

        return wrapper

    app.tool = patched_tool

    # Register tools from all modules
    app = activity_management.register_tools(app)
    app = health_wellness.register_tools(app)
    app = user_profile.register_tools(app)
    app = devices.register_tools(app)
    app = gear_management.register_tools(app)
    app = weight_management.register_tools(app)
    app = challenges.register_tools(app)
    app = training.register_tools(app)
    app = workouts.register_tools(app)
    app = data_management.register_tools(app)
    app = womens_health.register_tools(app)
    app = recommendations.register_tools(app)

    # Add simple HTTP health and root routes if the underlying ASGI app exposes FastAPI-style router
    try:
        asgi = getattr(app, "app", None) or getattr(app, "asgi", None) or getattr(app, "asgi_app", None) or getattr(app, "_app", None)
        if asgi is not None and hasattr(asgi, "add_api_route"):
            from typing import Any
            def _ok() -> Any:
                return {"status": "ok", "service": "garmin-mcp"}
            # Health endpoints commonly used by k8s/istio
            asgi.add_api_route("/healthz", _ok, methods=["GET"])  # type: ignore[attr-defined]
            asgi.add_api_route("/readyz", _ok, methods=["GET"])  # type: ignore[attr-defined]
            # Friendly root so GET / doesn't 404
            asgi.add_api_route("/", _ok, methods=["GET"])  # type: ignore[attr-defined]
    except Exception:
        pass

    # Add activity listing tool directly to the app
    @app.tool()
    async def list_activities(limit: int = 5) -> str:
        """List recent Garmin activities"""
        try:
            activities = garmin_client.get_activities(0, limit)

            if not activities:
                return "No activities found."

            return _to_json_str(activities)
        except Exception as e:
            return f"Error retrieving activities: {str(e)}"

    # Run the MCP server (Streamable HTTP by default for Kubernetes)
    transport = os.environ.get("GARMIN_MCP_TRANSPORT", "http")
    host = os.environ.get("GARMIN_MCP_HOST", "0.0.0.0")
    port_str = os.environ.get("GARMIN_MCP_PORT", "8000")
    path = os.environ.get("GARMIN_MCP_PATH", "/")
    try:
        port = int(port_str)
    except ValueError:
        port = 8000

    if transport == "stdio":
        sys.stdout = original_stdout
        app.run()
    else:
        print(f"Starting MCP with transport={transport}, host={host}, port={port}, path={path}")
        # Provide simple health and authorization checks by wrapping the ASGI app when possible
        class _AuthAndHealthWrapper:
            def __init__(self, inner):
                self.inner = inner

            async def __call__(self, scope, receive, send):
                if scope.get("type") == "lifespan":
                    async def custom_receive():
                        message = await receive()
                        if message.get("type") == "lifespan.startup":
                            global _prefetch_started
                            if not _prefetch_started and os.environ.get("GARMIN_MCP_TEST_MODE") != "true":
                                _prefetch_started = True
                                asyncio.create_task(prefetch_background_daemon(garmin_client))
                                print("[PREFETCH] ASGI lifespan startup: Prefetch daemon scheduled.", file=sys.stderr, flush=True)
                        return message
                    return await self.inner(scope, custom_receive, send)

                if scope.get("type") == "http":
                    path_value = scope.get("path", "")
                    method = scope.get("method", "")
                    
                    # 1. Handle public health routes
                    if method == "GET" and path_value in ("/", "/healthz", "/readyz"):
                        body = b'{"status":"ok","service":"garmin-mcp"}'
                        await send({
                            "type": "http.response.start",
                            "status": 200,
                            "headers": [(b"content-type", b"application/json")],
                        })
                        await send({"type": "http.response.body", "body": body})
                        return
                    
                    # 2. Shared API-key guard (same check used for the MCP transport)
                    if not _is_authorized(scope):
                        await _send_json(send, 401, {"error": "Unauthorized"})
                        return

                    # 3. Read-only health-export bundle endpoint (now authorized)
                    if method == "GET" and path_value == "/api/health-export":
                        await self._handle_health_export(scope, send)
                        return

                return await self.inner(scope, receive, send)

            async def _handle_health_export(self, scope, send):
                """Build the normalized Health-Connect bundle for ?start/&end/&types."""
                import datetime as _dt
                import urllib.parse

                try:
                    from health_export.route import parse_and_validate, ParamError
                    from health_export.service import build_bundle
                except Exception as ex:  # package not importable in this env
                    await _send_json(send, 500, {"error": f"health-export unavailable: {ex}"})
                    return

                query_string = scope.get("query_string", b"").decode("utf-8")
                raw_q = {k: v[0] for k, v in urllib.parse.parse_qs(query_string).items()}

                try:
                    params = parse_and_validate(raw_q, today=_dt.date.today().isoformat())
                except ParamError as pe:
                    await _send_json(send, 400, {"error": pe.message})
                    return

                try:
                    import sys as _sys, time as _time
                    offset = get_health_export_offset_minutes(garmin_client)
                    client = _HealthExportCachedClient(garmin_client)
                    _t0 = _time.monotonic()
                    print(f"[HEALTH-EXPORT] Building bundle {params.start}..{params.end} types={params.types}", file=_sys.stderr, flush=True)
                    bundle = await asyncio.to_thread(
                        build_bundle, client, params.start, params.end, offset, params.types)
                    _elapsed = _time.monotonic() - _t0
                    print(f"[HEALTH-EXPORT] Bundle done in {_elapsed:.1f}s — errors={len(bundle.get('errors', []))}", file=_sys.stderr, flush=True)
                except Exception as ex:  # dead/unauthenticated Garmin session
                    await _send_json(send, 502, {"error": f"garmin session unavailable: {ex}"})
                    return

                await _send_json(send, 200, bundle)

        # Aggressively monkey-patch uvicorn at multiple levels to force 0.0.0.0 binding
        if host == "0.0.0.0":
            try:
                import uvicorn  # type: ignore
                import uvicorn.config  # type: ignore
                import uvicorn.server  # type: ignore
                
                # Patch uvicorn.run
                original_run = uvicorn.run
                def patched_run(app, *args, **kwargs):
                    if "host" not in kwargs or kwargs.get("host") == "127.0.0.1":
                        kwargs["host"] = "0.0.0.0"
                    if "port" not in kwargs and port:
                        kwargs["port"] = port
                    return original_run(app, *args, **kwargs)
                uvicorn.run = patched_run
                
                # Patch Config.__init__ to force host
                original_config_init = uvicorn.config.Config.__init__
                def patched_config_init(self, *args, **kwargs):
                    if "host" not in kwargs or kwargs.get("host") == "127.0.0.1" or kwargs.get("host") is None:
                        kwargs["host"] = "0.0.0.0"
                    if "port" not in kwargs and port:
                        kwargs["port"] = port
                    return original_config_init(self, *args, **kwargs)
                uvicorn.config.Config.__init__ = patched_config_init
                
                # Patch Server.__init__ to force host
                original_server_init = uvicorn.server.Server.__init__
                def patched_server_init(self, config, *args, **kwargs):
                    if hasattr(config, 'host') and (config.host == "127.0.0.1" or config.host is None):
                        config.host = "0.0.0.0"
                    if hasattr(config, 'port') and not config.port and port:
                        config.port = port
                    return original_server_init(self, config, *args, **kwargs)
                uvicorn.server.Server.__init__ = patched_server_init
                
                print("Patched uvicorn at multiple levels to force 0.0.0.0 binding")
            except Exception as e:
                print(f"Warning: Could not patch uvicorn: {e}")

        # Try to locate the underlying ASGI app and run it directly (wrapped) so health endpoints work
        try:
            import uvicorn  # type: ignore
            underlying = None
            if transport == "streamable-http" and hasattr(app, "streamable_http_app"):
                underlying = app.streamable_http_app()
            elif transport == "sse" and hasattr(app, "sse_app"):
                underlying = app.sse_app()

            if underlying is None:
                underlying = getattr(app, "app", None) or getattr(app, "asgi", None) or getattr(app, "asgi_app", None) or getattr(app, "_app", None)
                if underlying is None:
                    for factory_name in ("build_asgi", "create_asgi", "make_asgi_app"):
                        factory = getattr(app, factory_name, None)
                        if callable(factory):
                            underlying = factory()
                            break
            if underlying is not None:
                wrapped = _AuthAndHealthWrapper(underlying)
                uvicorn.run(wrapped, host=host, port=port)
                return
        except Exception:
            pass
        # Try to run with explicit parameters first
        try:
            app.run(transport=transport, host=host, port=port, path=path)
            return
        except TypeError:
            pass
        try:
            app.run(transport=transport, hostname=host, port=port, path=path)
            return
        except TypeError:
            pass
        try:
            app.run(transport=transport, address=host, port=port, path=path)
            return
        except TypeError:
            pass
        # Final fallback - the monkey-patch should catch this
        app.run(transport=transport)


if __name__ == "__main__":
    main()
