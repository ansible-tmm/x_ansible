#!/usr/bin/python
"""
Ansible module to publish a post to Threads (Meta) via the Threads API.

Authentication: OAuth 2.0 long-lived access token
Endpoint:      https://graph.threads.net/v1.0/{user_id}/threads (create container)
               https://graph.threads.net/v1.0/{user_id}/threads_publish (publish)

The Threads API requires a two-step publish process:
1. Create a media container with the post content
2. Publish the container
"""

from __future__ import absolute_import, division, print_function
__metaclass__ = type

DOCUMENTATION = r"""
---
module: threads_post
short_description: Post a message to Threads (Meta)
version_added: "1.0.0"
description:
  - Publishes a text post to Threads using the Threads API.
  - Uses the two-step container publish flow (create + publish).
  - Supports text posts and text + link posts.
  - Posting is inherently non-idempotent; every successful run creates a new post.
options:
  text:
    description: The text content of the post (max 500 chars).
    required: true
    type: str
  url:
    description: >-
      An optional URL to attach as a link attachment.
      If provided, the post becomes a link-type post with a preview card.
    required: false
    type: str
  access_token:
    description: >-
      Threads API long-lived access token.
      Falls back to THREADS_ACCESS_TOKEN env var, then threads/vars/token.json.
    required: false
    type: str
  user_id:
    description: >-
      Threads user ID.
      Falls back to THREADS_USER_ID env var, then threads/vars/token.json.
    required: false
    type: str
author:
  - Sean (@IPvSean)
"""

EXAMPLES = r"""
- name: Post text to Threads
  threads_post:
    text: "Hello from Ansible automation!"

- name: Post with a link
  threads_post:
    text: "Check out this new Ansible collection for network automation"
    url: "https://github.com/example/collection"

- name: Post with explicit credentials
  threads_post:
    text: "{{ post_text }}"
    access_token: "{{ threads_token }}"
    user_id: "{{ threads_user_id }}"
"""

RETURN = r"""
container_id:
  description: The media container ID created in step 1.
  type: str
  returned: success
post_id:
  description: The ID of the published post.
  type: str
  returned: success
permalink:
  description: The permalink URL of the published post (if available).
  type: str
  returned: success
token_refreshed:
  description: Whether the long-lived access token was refreshed before posting.
  type: bool
  returned: always
token_refresh_info:
  description: Details about an attempted token refresh (success message or non-fatal error).
  type: str
  returned: when a refresh was attempted
"""

import json
import os
import time
import traceback
from datetime import datetime
from pathlib import Path

from ansible.module_utils.basic import AnsibleModule

try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False

API_BASE = "https://graph.threads.net/v1.0"
REFRESH_URL = "https://graph.threads.net/refresh_access_token"
MAX_TEXT_LENGTH = 500
# Refresh when the saved token is older than this (well before the 60-day expiry).
REFRESH_AFTER_SECONDS = 7 * 86400
# Meta requires long-lived tokens to be at least 24h old before refresh.
MIN_REFRESH_AGE_SECONDS = 24 * 3600
# Ansible copies modules to a temp dir, so __file__-relative paths break.
# Prefer ~/.x_ansible (same pattern as LinkedIn), then cwd-based repo path.
HOME_TOKEN_FILE = Path.home() / ".x_ansible" / "threads.json"
REPO_TOKEN_FILE = Path.cwd() / "threads" / "vars" / "token.json"
LEGACY_TOKEN_FILE = Path(__file__).resolve().parent.parent / "vars" / "token.json"


def _token_paths():
    return (HOME_TOKEN_FILE, REPO_TOKEN_FILE, LEGACY_TOKEN_FILE)


def find_token_file():
    """Return the first existing token file path, or None."""
    for path in _token_paths():
        if path.exists():
            return path
    return None


def load_token_data():
    """Load saved token JSON and its path. Returns (data_dict_or_None, path_or_None)."""
    path = find_token_file()
    if not path:
        return None, None
    try:
        return json.loads(path.read_text()), path
    except (json.JSONDecodeError, OSError):
        return None, path


def load_token_file():
    """Load saved token data from ~/.x_ansible/threads.json or threads/vars/token.json."""
    data, _path = load_token_data()
    if not data:
        return None, None
    return data.get("access_token"), data.get("user_id")


def resolve_credentials(module_token, module_user_id):
    """Resolve access token and user ID from params, saved file, or env.

    Saved file (~/.x_ansible/threads.json) wins over env so a stale
    THREADS_ACCESS_TOKEN in ~/.cursor/local.env cannot override a refreshed token.
    """
    if module_token and module_user_id:
        return module_token, module_user_id

    file_token, file_user_id = load_token_file()
    token = module_token or file_token or os.environ.get("THREADS_ACCESS_TOKEN")
    user_id = module_user_id or file_user_id or os.environ.get("THREADS_USER_ID")
    return token, user_id


def _token_age_seconds(data, path):
    """Age of the token based on refreshed_at / obtained_at, else file mtime."""
    for key in ("refreshed_at", "obtained_at"):
        raw = (data or {}).get(key)
        if not raw:
            continue
        try:
            # Accept ISO-8601 with optional trailing Z
            stamp = str(raw).replace("Z", "+00:00")
            dt = datetime.fromisoformat(stamp)
            return max(0.0, time.time() - dt.timestamp())
        except (ValueError, TypeError, OSError):
            continue
    if path and path.exists():
        return max(0.0, time.time() - path.stat().st_mtime)
    return 0.0


def save_token_data(data):
    """Write token JSON to the preferred locations (home + repo copy when present)."""
    payload = dict(data)
    payload["refreshed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    text = json.dumps(payload, indent=2) + "\n"

    HOME_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    HOME_TOKEN_FILE.write_text(text)
    try:
        HOME_TOKEN_FILE.chmod(0o600)
    except OSError:
        pass

    # Keep repo copy in sync if that directory exists
    repo_dir = REPO_TOKEN_FILE.parent
    if repo_dir.exists() or Path.cwd().joinpath("threads").is_dir():
        repo_dir.mkdir(parents=True, exist_ok=True)
        REPO_TOKEN_FILE.write_text(text)
        try:
            REPO_TOKEN_FILE.chmod(0o600)
        except OSError:
            pass


def refresh_long_lived_token(access_token):
    """Refresh an unexpired long-lived Threads token. Returns (token, expires_in, error)."""
    try:
        resp = requests.get(
            REFRESH_URL,
            params={
                "grant_type": "th_refresh_token",
                "access_token": access_token,
            },
            timeout=15,
        )
    except requests.RequestException as exc:
        return None, None, f"Token refresh request failed: {exc}"

    try:
        body = resp.json()
    except (ValueError, json.JSONDecodeError):
        body = {"raw": resp.text}

    if resp.status_code == 200 and body.get("access_token"):
        return body["access_token"], body.get("expires_in"), None

    error = body.get("error", {})
    if isinstance(error, dict):
        msg = error.get("message") or error.get("error_user_msg") or str(error)
    else:
        msg = str(body)
    return None, None, f"Token refresh failed (HTTP {resp.status_code}): {msg}"


def maybe_refresh_token(access_token, user_id):
    """Refresh the saved token if it is older than REFRESH_AFTER_SECONDS.

    Returns (access_token, refreshed: bool, info_or_error: str|None).
    Refresh failures are non-fatal — caller keeps using the existing token.
    """
    data, path = load_token_data()
    if not data or not path:
        return access_token, False, None

    # Only auto-refresh tokens that came from the saved file (same token value).
    if data.get("access_token") and data.get("access_token") != access_token:
        return access_token, False, None

    age = _token_age_seconds(data, path)
    if age < REFRESH_AFTER_SECONDS:
        return access_token, False, None
    if age < MIN_REFRESH_AGE_SECONDS:
        return access_token, False, None

    new_token, expires_in, err = refresh_long_lived_token(access_token)
    if err:
        return access_token, False, err

    updated = dict(data)
    updated["access_token"] = new_token
    updated["user_id"] = updated.get("user_id") or user_id
    if expires_in:
        updated["expires_in_days"] = int(expires_in) // 86400
    try:
        save_token_data(updated)
    except OSError as exc:
        # Still use the new token this run even if we couldn't persist it.
        return new_token, True, f"Refreshed token but failed to save: {exc}"

    return new_token, True, f"Token refreshed (was {age / 86400:.1f} days old)"


def create_container(user_id, access_token, text, url=None):
    """Step 1: Create a media container."""
    endpoint = f"{API_BASE}/{user_id}/threads"
    params = {
        "media_type": "TEXT",
        "text": text,
        "access_token": access_token,
    }

    if url:
        params["link_attachment"] = url

    resp = requests.post(endpoint, params=params, timeout=15)

    try:
        body = resp.json()
    except (ValueError, json.JSONDecodeError):
        body = {"raw": resp.text}

    if resp.status_code == 200 and "id" in body:
        return body["id"], None
    else:
        error = body.get("error", {})
        msg = error.get("message", resp.text) if isinstance(error, dict) else str(body)
        return None, f"Container creation failed (HTTP {resp.status_code}): {msg}"


def publish_container(user_id, access_token, container_id):
    """Step 2: Publish the media container."""
    endpoint = f"{API_BASE}/{user_id}/threads_publish"
    params = {
        "creation_id": container_id,
        "access_token": access_token,
    }

    resp = requests.post(endpoint, params=params, timeout=15)

    try:
        body = resp.json()
    except (ValueError, json.JSONDecodeError):
        body = {"raw": resp.text}

    if resp.status_code == 200 and "id" in body:
        return body["id"], None
    else:
        error = body.get("error", {})
        msg = error.get("message", resp.text) if isinstance(error, dict) else str(body)
        return None, f"Publish failed (HTTP {resp.status_code}): {msg}"


def get_permalink(post_id, access_token):
    """Fetch the permalink for a published post."""
    endpoint = f"{API_BASE}/{post_id}"
    params = {
        "fields": "permalink",
        "access_token": access_token,
    }

    try:
        resp = requests.get(endpoint, params=params, timeout=10)
        if resp.status_code == 200:
            return resp.json().get("permalink", "")
    except Exception:
        pass
    return ""


def run_module():
    module_args = dict(
        text=dict(type="str", required=True),
        url=dict(type="str", required=False, default=None),
        access_token=dict(type="str", required=False, default=None, no_log=True),
        user_id=dict(type="str", required=False, default=None),
    )

    module = AnsibleModule(
        argument_spec=module_args,
        supports_check_mode=True,
    )

    if not HAS_REQUESTS:
        module.fail_json(msg="The 'requests' Python package is required.")

    text = module.params["text"].strip()
    if not text:
        module.fail_json(msg="'text' must not be empty.")
    if len(text) > MAX_TEXT_LENGTH:
        module.fail_json(
            msg=f"Text is {len(text)} characters; Threads maximum is {MAX_TEXT_LENGTH}."
        )

    url = module.params["url"]
    access_token, user_id = resolve_credentials(
        module.params["access_token"],
        module.params["user_id"],
    )

    if not access_token:
        module.fail_json(
            msg="No access token found. Provide 'access_token' parameter, "
                "set THREADS_ACCESS_TOKEN env var, or save token to "
                "~/.x_ansible/threads.json (Meta portal: User token generator)"
        )
    if not user_id:
        module.fail_json(
            msg="No user ID found. Provide 'user_id' parameter, "
                "set THREADS_USER_ID env var, or save token to "
                "~/.x_ansible/threads.json (Meta portal: User token generator)"
        )

    result = dict(
        changed=False,
        container_id="",
        post_id="",
        permalink="",
        token_refreshed=False,
    )

    if module.check_mode:
        result["changed"] = True
        module.exit_json(**result)

    try:
        # Auto-refresh long-lived token when the saved file is >7 days old.
        access_token, refreshed, refresh_info = maybe_refresh_token(access_token, user_id)
        result["token_refreshed"] = refreshed
        if refresh_info:
            result["token_refresh_info"] = refresh_info

        # Step 1: Create container
        container_id, err = create_container(user_id, access_token, text, url=url)
        if err:
            if "expired" in err.lower() or "Session has expired" in err:
                err = (
                    f"{err} — regenerate via Meta Developer Portal "
                    "(Use cases → Threads API → User token generator) and save to "
                    "~/.x_ansible/threads.json. Auto-refresh only works before expiry."
                )
            module.fail_json(msg=err, **result)
        result["container_id"] = container_id

        # Brief pause for container processing
        time.sleep(2)

        # Step 2: Publish
        post_id, err = publish_container(user_id, access_token, container_id)
        if err:
            module.fail_json(msg=err, **result)

        result["changed"] = True
        result["post_id"] = post_id

        # Try to get permalink (may need a moment to propagate)
        time.sleep(2)
        permalink = get_permalink(post_id, access_token)
        if not permalink:
            time.sleep(3)
            permalink = get_permalink(post_id, access_token)
        result["permalink"] = permalink or ""

        module.exit_json(**result)

    except requests.exceptions.Timeout:
        module.fail_json(msg="Request timed out. Check network connectivity.", **result)
    except requests.exceptions.ConnectionError:
        module.fail_json(msg="Connection failed. Check network/DNS.", **result)
    except Exception:
        module.fail_json(msg=f"Unhandled exception: {traceback.format_exc()}", **result)


def main():
    run_module()


if __name__ == "__main__":
    main()
