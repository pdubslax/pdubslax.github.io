#!/usr/bin/env python3
"""Daily audience check for Rach (letitbebreath): pdubslax.com/letitbebreath.

Reads TikTok, YouTube, Instagram and Patreon counts, merges them into today's row
(Pacific date), and writes the whole history encrypted with a shared password.
The site repo is public, so nothing is ever written or printed in the clear: the
page decrypts in the browser.

    python tools/letitbebreath.py <path/to/audience.enc.json>

Environment:
    LIB_PASSWORD        required; the page password
    LIB_OLD_PASSWORD    optional; set once when changing the password
    LIB_SEED            CSV history used only when the data file does not exist yet
    YOUTUBE_API_KEY     YouTube Data API v3 key (falls back to the public channel page)
    PATREON_TOKEN       Patreon Creator Access Token (Patreon is skipped without it)
    TIKTOK_HANDLE       default letitbebreath
    INSTAGRAM_HANDLE    default letitbe.breath
    YOUTUBE_CHANNEL_ID  default UCiJKf434GcEIBywokF990rA

Encrypted file format (read by letitbebreath/index.html):
    {"v":1,"kdf":"PBKDF2-SHA256","iter":N,"salt":b64,"iv":b64,"ct":b64}
AES-256-GCM over JSON {"updated","rows":[{date,tiktok,youtube,instagram,patreon,patreon_free,note}],"sources":{...}}.
The salt stays the same between runs so a browser can keep its derived key; it only changes with the password.
"""
import base64
import csv
import datetime as dt
import io
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

FIELDS = ["tiktok", "youtube", "instagram", "patreon", "patreon_free"]
ITER = 600_000
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
PT = ZoneInfo("America/Los_Angeles")


# ---------- crypto ----------

def b64(b):
    return base64.b64encode(b).decode()


def derive(password, salt, iterations=ITER):
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations)
    return kdf.derive(password.encode())


def decrypt(blob, password):
    key = derive(password, base64.b64decode(blob["salt"]), blob["iter"])
    pt = AESGCM(key).decrypt(base64.b64decode(blob["iv"]), base64.b64decode(blob["ct"]), None)
    return json.loads(pt)


def encrypt(data, password, salt):
    key = derive(password, salt)
    iv = os.urandom(12)
    ct = AESGCM(key).encrypt(iv, json.dumps(data, separators=(",", ":")).encode(), None)
    return {"v": 1, "kdf": "PBKDF2-SHA256", "iter": ITER, "salt": b64(salt), "iv": b64(iv), "ct": b64(ct)}


# ---------- fetch helpers ----------

def get(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def parse_count(s):
    """'1,685' -> 1685, '41.3K' -> 41300, '1.2M' -> 1200000."""
    s = s.strip().replace(",", "")
    mult = 1
    if s[-1:] in "KkMm":
        mult = 1000 if s[-1] in "Kk" else 1_000_000
        s = s[:-1]
    return int(round(float(s) * mult))


def youtube():
    cid = os.environ.get("YOUTUBE_CHANNEL_ID") or "UCiJKf434GcEIBywokF990rA"
    key = os.environ.get("YOUTUBE_API_KEY")
    if key:
        q = urllib.parse.urlencode({"part": "statistics", "id": cid, "key": key})
        stats = json.loads(get(f"https://www.googleapis.com/youtube/v3/channels?{q}"))["items"][0]["statistics"]
        if stats.get("hiddenSubscriberCount"):
            raise RuntimeError("subscriber count is hidden")
        return {"youtube": int(stats["subscriberCount"])}
    # No key: read the public channel page. YouTube serves a few layouts (and sometimes a consent page),
    # so try two URLs with a consent cookie and a loose pattern before giving up.
    for url in (f"https://www.youtube.com/channel/{cid}?hl=en&gl=US", f"https://www.youtube.com/channel/{cid}/about?hl=en&gl=US"):
        try:
            html = get(url, {"Cookie": "SOCS=CAI; CONSENT=YES+1"})
        except Exception:
            continue
        m = re.search(r'(\d[\d.,]*\s?[KM]?)\s+subscribers?\b', html)
        if m:
            return {"youtube": parse_count(m.group(1).replace(" ", ""))}
    raise RuntimeError("no subscriber count on the channel page (set YOUTUBE_API_KEY)")


def instagram():
    handle = os.environ.get("INSTAGRAM_HANDLE") or "letitbe.breath"
    html = get(f"https://www.instagram.com/{handle}/")
    m = re.search(r'content="([\d.,]+[KM]?) Followers', html)
    if not m:
        raise RuntimeError("follower count not in page (likely a login wall)")
    return {"instagram": parse_count(m.group(1))}


def tiktok():
    handle = (os.environ.get("TIKTOK_HANDLE") or "letitbebreath").lstrip("@")
    html = get(f"https://www.tiktok.com/@{handle}")
    m = re.search(r'"followerCount":(\d+)', html)
    if not m:
        sc = re.search(r'"statusCode":(\d+)', html)
        raise RuntimeError(f"no followerCount for @{handle}" + (f" (statusCode {sc.group(1)})" if sc else ""))
    return {"tiktok": int(m.group(1))}


def patreon():
    token = os.environ.get("PATREON_TOKEN")
    if not token:
        raise RuntimeError("PATREON_TOKEN not set")
    auth = {"Authorization": f"Bearer {token}"}
    camp = json.loads(get("https://www.patreon.com/api/oauth2/v2/campaigns?fields%5Bcampaign%5D=patron_count", auth))
    cid = camp["data"][0]["id"]
    paid = free = 0
    q = urllib.parse.urlencode({
        "fields[member]": "patron_status,currently_entitled_amount_cents,is_follower",
        "page[count]": "500",
    })
    url = f"https://www.patreon.com/api/oauth2/v2/campaigns/{cid}/members?{q}"
    while url:
        page = json.loads(get(url, auth))
        for m in page.get("data", []):
            a = m.get("attributes", {})
            status = a.get("patron_status")
            cents = a.get("currently_entitled_amount_cents") or 0
            if status == "active_patron" and cents > 0:
                paid += 1
            elif status in (None, "active_patron") and cents == 0:
                free += 1
        url = page.get("links", {}).get("next")
    return {"patreon": paid, "patreon_free": free}


SOURCES = [("youtube", youtube), ("patreon", patreon), ("instagram", instagram), ("tiktok", tiktok)]


# ---------- history ----------

def seed_rows(text):
    rows = []
    for r in csv.DictReader(io.StringIO(text)):
        row = {"date": r["date"].strip()}
        for k in FIELDS:
            v = (r.get(k) or "").strip()
            if v:
                row[k] = int(float(v))
        if (r.get("note") or "").strip():
            row["note"] = r["note"].strip()
        rows.append(row)
    return rows


def last_known(rows, field):
    for r in reversed(rows):
        if r.get(field) is not None:
            return r[field]
    return None


def plausible(field, value, prev):
    """Reject a misread: a jump of more than half (or a big absolute jump on small counts) in one day."""
    if prev is None or prev < 50:
        return True
    return abs(value - prev) <= max(0.5 * prev, 50)


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    path = sys.argv[1]
    password = os.environ.get("LIB_PASSWORD")
    if not password:
        sys.exit("LIB_PASSWORD is not set")

    salt = None
    if os.path.exists(path):
        blob = json.load(open(path))
        try:
            data = decrypt(blob, password)
            salt = base64.b64decode(blob["salt"])
        except Exception:
            old = os.environ.get("LIB_OLD_PASSWORD")
            if not old:
                sys.exit("cannot decrypt the data file with LIB_PASSWORD (changing the password? set LIB_OLD_PASSWORD once)")
            data = decrypt(blob, old)
            print("re-keyed with the new password")
    else:
        seed = os.environ.get("LIB_SEED")
        if not seed:
            sys.exit("no data file and no LIB_SEED")
        data = {"rows": seed_rows(seed), "sources": {}}
        print(f"seeded {len(data['rows'])} rows")
    salt = salt or os.urandom(16)

    rows = sorted(data["rows"], key=lambda r: r["date"])
    now = dt.datetime.now(dt.timezone.utc)
    today = now.astimezone(PT).date().isoformat()
    got = {}
    sources = data.setdefault("sources", {})
    for name, fn in SOURCES:
        try:
            vals = fn()
            for k, v in vals.items():
                prev = last_known([r for r in rows if r["date"] < today], k)
                if not plausible(k, v, prev):
                    raise RuntimeError(f"{k} reading rejected as implausible next to the last known value")
            got.update(vals)
            sources[name] = {**sources.get(name, {}), "ok": now.isoformat(timespec="seconds"), "error": None}
            print(f"{name}: ok")
        except Exception as e:  # one failed source never stops the others
            msg = f"{type(e).__name__}: {e}"[:200]
            sources[name] = {**sources.get(name, {}), "error": msg, "tried": now.isoformat(timespec="seconds")}
            print(f"{name}: failed ({msg})")

    if got:
        row = next((r for r in rows if r["date"] == today), None)
        if row is None:
            row = {"date": today}
            rows.append(row)
        row.update(got)
    data["rows"] = sorted(rows, key=lambda r: r["date"])
    data["updated"] = now.isoformat(timespec="seconds")

    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(encrypt(data, password, salt), f)
    os.replace(tmp, path)
    print(f"wrote {len(data['rows'])} rows; {len(got)} fields today")


if __name__ == "__main__":
    main()
