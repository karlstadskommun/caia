"""Runs inside a CAIA container and says whether it works. Standard library only.

    python /app/kontroll.py --halsa    exit 0 if the app answers (HEALTHCHECK)
    python /app/kontroll.py            one line of JSON for `caia_server.py status`

The second form also asks OpenRouter what the instance's key has used and what
its limit is. That is a free GET; no model is called. The key is read from the
container's environment and never printed.
"""
from __future__ import annotations

import http.client
import json
import os
import sys
import urllib.error
import urllib.request


def _answer(method: str, path: str, body: str | None = None) -> int | None:
    """The app's status code, or None if nothing answered."""
    conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=8)
    try:
        conn.request(method, path, body=body,
                     headers={"Content-Type": "application/json"} if body else {})
        return conn.getresponse().status
    except (OSError, http.client.HTTPException):
        return None
    finally:
        conn.close()


# The global address also for an install that runs in the EU region: this asks
# for the key's own numbers and carries nothing from an analysis.
KEY_URL = "https://openrouter.ai/api/v1/key"


def key_status(key: str) -> dict:
    if not key:
        return {"lage": "saknas"}
    req = urllib.request.Request(KEY_URL, headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 (fixed https host)
            data = json.loads(resp.read())["data"]
        return {"lage": "ok", "anvant": data.get("usage"), "manad": data.get("usage_monthly"),
                "tak": data.get("limit"), "kvar": data.get("limit_remaining")}
    except urllib.error.HTTPError as e:
        return {"lage": "nekad" if e.code in (401, 403) else "okänt", "kod": e.code}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException):
        return {"lage": "okänt"}


def main(argv: list[str]) -> int:
    start = _answer("GET", "/")
    if argv == ["--halsa"]:
        return 0 if start in (200, 302) else 1
    print(json.dumps({
        "sida": start,
        # 401 is the right answer: an analysis needs a login.
        "utan_inloggning": _answer("POST", "/api/kalkyl", "{}"),
        "inloggning": ("supabase" if os.environ.get("SUPABASE_URL")
                       else "lösenord" if os.environ.get("CAIA_PASSWORD") else "ingen"),
        "nyckel": key_status(os.environ.get("OPENROUTER_API_KEY", "").strip()),
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
