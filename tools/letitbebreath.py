#!/usr/bin/env python3
"""Daily audience check for Rach (letitbebreath): pdubslax.com/breath.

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
    INSTAGRAM_HANDLE    default letitbe.breath (public page, usually blocked; used only without a token)
    LIB_IMPORT          optional one-off CSV "date,<field>,..." merged over stored values (remove after use)
    INSTAGRAM_TOKEN     Instagram API token (Instagram Login); renewed weekly into ig_token.enc.json
    LIB_TOKEN_KEY       base64 32-byte key that encrypts ig_token.enc.json
    YOUTUBE_CHANNEL_ID  default UCiJKf434GcEIBywokF990rA

Encrypted file format (read by breath/index.html):
    {"v":1,"kdf":"PBKDF2-SHA256","iter":N,"salt":b64,"iv":b64,"ct":b64}
AES-256-GCM over JSON {"updated","rows":[{date,tiktok,youtube,instagram,patreon,patreon_free,note}],"sources":{...}}.
The salt stays the same between runs so a browser can keep its derived key; it only changes with the password.
"""
import base64
import hashlib
import csv
import datetime as dt
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

FIELDS = ["tiktok", "youtube", "instagram", "patreon", "patreon_free", "patreon_monthly", "youtube_views"]  # patreon_monthly: cents/month; youtube_views: lifetime channel views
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

PROFILE = {}  # name -> {"handle", "url", "avatar_src"}; filled by the readers, avatars downloaded in main()


def get_bytes(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), r.headers.get("Content-Type", "image/jpeg").split(";")[0]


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
    """Subscribers and lifetime channel views."""
    cid = os.environ.get("YOUTUBE_CHANNEL_ID") or "UCiJKf434GcEIBywokF990rA"
    key = os.environ.get("YOUTUBE_API_KEY")
    if key:
        q = urllib.parse.urlencode({"part": "statistics,snippet", "id": cid, "key": key})
        item = json.loads(get(f"https://www.googleapis.com/youtube/v3/channels?{q}"))["items"][0]
        stats, snip = item["statistics"], item.get("snippet", {})
        handle = snip.get("customUrl") or snip.get("title")
        PROFILE["youtube"] = {"handle": handle, "url": f"https://www.youtube.com/{handle}" if (handle or "").startswith("@") else f"https://www.youtube.com/channel/{cid}",
                              "avatar_src": (snip.get("thumbnails", {}).get("default") or {}).get("url")}
        if stats.get("hiddenSubscriberCount"):
            raise RuntimeError("subscriber count is hidden")
        return {"youtube": int(stats["subscriberCount"]), "youtube_views": int(stats["viewCount"])}
    # No key: read the public channel pages. YouTube serves a few layouts (and sometimes a consent page),
    # so try two URLs with a consent cookie. Lifetime views are only on the About page ("viewCountText").
    out = {}
    for url in (f"https://www.youtube.com/channel/{cid}/about?hl=en&gl=US", f"https://www.youtube.com/channel/{cid}?hl=en&gl=US"):
        try:
            html = get(url, {"Cookie": "SOCS=CAI; CONSENT=YES+1"})
        except Exception:
            continue
        if "youtube" not in out:
            m = re.search(r'(\d[\d.,]*\s?[KM]?)\s+subscribers?\b', html)
            if m:
                out["youtube"] = parse_count(m.group(1).replace(" ", ""))
        if "youtube_views" not in out:
            m = re.search(r'"viewCountText":"([\d,]+) views?"', html)
            if m:
                out["youtube_views"] = int(m.group(1).replace(",", ""))
        if "youtube" not in PROFILE:
            h = re.search(r'youtube\.com/(@[\w.\-]+)', html)
            img = re.search(r'<meta property="og:image" content="([^"]+)"', html)
            if h or img:
                PROFILE["youtube"] = {"handle": h.group(1) if h else None,
                                      "url": f"https://www.youtube.com/{h.group(1)}" if h else f"https://www.youtube.com/channel/{cid}",
                                      # og:image is large; yt3 images take a size suffix
                                      "avatar_src": re.sub(r"=s\d+", "=s96", img.group(1)) if img else None}
        if len(out) == 2:
            break
    if "youtube" not in out:
        raise RuntimeError("no subscriber count on the channel page (set YOUTUBE_API_KEY)")
    if "youtube_views" not in out:
        print("youtube: total views not found on the About page (a YOUTUBE_API_KEY would give them)")
    return out


# Instagram API with Instagram Login. Tokens last 60 days; the job renews weekly and keeps the current token
# AES-GCM encrypted (key = LIB_TOKEN_KEY secret) in ig_token.enc.json next to the data file, because a workflow
# cannot rewrite its own secrets. A new INSTAGRAM_TOKEN secret (different hash) replaces the stored one.
TOKEN_PATH = None


def load_ig_token():
    seed = os.environ.get("INSTAGRAM_TOKEN")
    key = os.environ.get("LIB_TOKEN_KEY")
    seed_hash = hashlib.sha256(seed.encode()).hexdigest() if seed else None
    if key and TOKEN_PATH and os.path.exists(TOKEN_PATH):
        try:
            b = json.load(open(TOKEN_PATH))
            st = json.loads(AESGCM(base64.b64decode(key)).decrypt(base64.b64decode(b["iv"]), base64.b64decode(b["ct"]), None))
            if not seed_hash or st.get("seed") == seed_hash:
                return st
        except Exception as e:
            print(f"instagram token store unreadable ({type(e).__name__}); using INSTAGRAM_TOKEN")
    return {"token": seed, "seed": seed_hash, "refreshed": None} if seed else None


def save_ig_token(st):
    key = os.environ.get("LIB_TOKEN_KEY")
    if not (key and TOKEN_PATH):
        return
    iv = os.urandom(12)
    ct = AESGCM(base64.b64decode(key)).encrypt(iv, json.dumps(st).encode(), None)
    with open(TOKEN_PATH, "w") as f:
        json.dump({"iv": b64(iv), "ct": b64(ct)}, f)


FB = "https://graph.facebook.com/v21.0"


def meta_err(e):
    """Meta's error message from an HTTPError body (never includes the token)."""
    try:
        err = json.loads(e.read().decode())["error"]
        return f"{e.code} {err.get('type', '')} {err.get('code', '')}: {err.get('message', '')}"[:240]
    except Exception:
        return f"{type(e).__name__} {getattr(e, 'code', '')}"


def ig_user_id(token, handle):
    """Find the Instagram account id a Facebook-style (EAA...) system-user token can read. The id isn't secret."""
    if os.environ.get("INSTAGRAM_USER_ID"):
        return os.environ["INSTAGRAM_USER_ID"]
    q = lambda path, fields: json.loads(get(f"{FB}/{path}?" + urllib.parse.urlencode({"fields": fields, "access_token": token, "limit": 100})))
    found = []
    # The token's own grant lists the Instagram account ids it may read (granular_scopes target_ids).
    try:
        dbg = json.loads(get(f"{FB}/debug_token?" + urllib.parse.urlencode({"input_token": token, "access_token": token})))["data"]
        ids = {i for g in dbg.get("granular_scopes", []) if g.get("scope", "").startswith("instagram") for i in g.get("target_ids", [])}
        for i in ids:
            try:
                found.append(q(i, "id,username"))
            except Exception as e:
                print(f"instagram: id {i} not readable ({type(e).__name__})")
        if not ids:
            print(f"instagram: token grant lists no Instagram ids (scopes: {[g.get('scope') for g in dbg.get('granular_scopes', [])]})")
    except Exception as e:
        print(f"instagram: debug_token failed ({meta_err(e)})")
    for path, fields in (("me", "id,name"), ("me/accounts", "id,name,instagram_business_account"), ("me/businesses", "id,name")):
        try:
            r = q(path, fields)
            print(f"instagram: {path} -> {json.dumps(r.get('data', r))[:300]}")
        except Exception as e:
            print(f"instagram: {path} failed ({meta_err(e)})")
    try:
        for p in q("me/accounts", "instagram_business_account{id,username}").get("data", []):
            if p.get("instagram_business_account"):
                found.append(p["instagram_business_account"])
    except Exception:
        pass
    try:
        for b in q("me/businesses", "id").get("data", []):
            for edge in ("owned_instagram_accounts", "instagram_accounts", "instagram_business_accounts"):
                try:
                    found += q(f"{b['id']}/{edge}", "id,username").get("data", [])
                except Exception:
                    pass
    except Exception:
        pass
    for a in found:
        if a.get("username", "").lower() == handle.lower():
            return a["id"]
    if len(found) == 1:
        return found[0]["id"]
    raise RuntimeError(f"no Instagram account id found for this token ({len(found)} candidates); set INSTAGRAM_USER_ID")


def ig_backfill(token, ig_id, total_now, today):
    """Rebuild the last ~30 days of Instagram totals from daily insights (needs instagram_manage_insights).
    Prefers follows minus unfollows per day; falls back to new followers per day (no unfollows, so it runs slightly high).
    Returns {date: total at the end of that Pacific day}."""
    day0 = dt.date.fromisoformat(today)
    days = [day0 - dt.timedelta(days=k) for k in range(1, 31)]  # yesterday back 30 days

    def midnight(d):
        return int(dt.datetime(d.year, d.month, d.day, tzinfo=PT).timestamp())

    def ins(params):
        return json.loads(get(f"{FB}/{ig_id}/insights?" + urllib.parse.urlencode({**params, "access_token": token})))["data"]

    net, how = {}, "follows minus unfollows"
    try:
        for d in days:
            data = ins({"metric": "follows_and_unfollows", "period": "day", "metric_type": "total_value",
                        "breakdown": "follow_type", "since": midnight(d), "until": midnight(d + dt.timedelta(days=1))})
            res = {r["dimension_values"][0]: r["value"] for b in data[0]["total_value"].get("breakdowns", []) for r in b.get("results", [])}
            net[d] = res.get("FOLLOWER", 0) - res.get("NON_FOLLOWER", 0)
    except Exception as e:
        print(f"instagram backfill: follows_and_unfollows unavailable ({meta_err(e) if isinstance(e, urllib.error.HTTPError) else type(e).__name__}); trying follower_count")
        net, how = {}, "new followers only"
        data = ins({"metric": "follower_count", "period": "day", "since": midnight(days[-1]), "until": midnight(day0)})
        for v in data[0]["values"]:
            end = dt.datetime.fromisoformat(v["end_time"].replace("+0000", "+00:00")).astimezone(PT)
            net[(end - dt.timedelta(minutes=1)).date()] = v["value"]
    totals, running = {}, total_now
    for d in sorted(net, reverse=True):  # end of yesterday ~ now (today's changes are not in insights yet)
        totals[d.isoformat()] = running
        running -= net[d]
    print(f"instagram backfill: {len(totals)} days from {how}")
    return totals


def ig_rebuild(token, ig_id, anchor_day, anchor_value, anchor_at, oldest, today):
    """Second, careful Instagram backfill, run once insights have caught up (they can lag up to 48 hours).
    Starts from the last live reading on anchor_day (taken at anchor_at) and walks back one day at a time:
    end of day d-1 = end of day d minus that day's follows minus unfollows. For the anchor day itself only the
    share of the day before the reading counts. Returns ({date: total}, how far back it got)."""
    def midnight(d):
        return int(dt.datetime(d.year, d.month, d.day, tzinfo=PT).timestamp())

    def net(d):
        q = {"metric": "follows_and_unfollows", "period": "day", "metric_type": "total_value", "breakdown": "follow_type",
             "since": midnight(d), "until": midnight(d + dt.timedelta(days=1)), "access_token": token}
        data = json.loads(get(f"{FB}/{ig_id}/insights?" + urllib.parse.urlencode(q)))["data"]
        res = {r["dimension_values"][0]: r["value"] for b in data[0]["total_value"].get("breakdowns", []) for r in b.get("results", [])}
        return res.get("FOLLOWER", 0) - res.get("NON_FOLLOWER", 0)

    a = dt.date.fromisoformat(anchor_day)
    start = midnight(a)
    if anchor_day == today:
        frac = 1  # the day isn't over: insights only hold its follows so far
    else:
        frac = min(max((dt.datetime.fromisoformat(anchor_at).timestamp() - start) / 86400, 0), 1) if anchor_at else 2 / 3
    running = anchor_value - round(net(a) * frac)
    totals, d = {}, a - dt.timedelta(days=1)
    stop = dt.date.fromisoformat(oldest)
    while d >= stop:
        totals[d.isoformat()] = running
        try:
            running -= net(d)
        except Exception:
            break  # insights don't reach further back; the caller shifts older days by the same amount
        d -= dt.timedelta(days=1)
    return totals


def ig_compare(token, ig_id, total_now, today):
    """Diagnostic for the last week, as a share of today's followers: follows minus unfollows, follows alone,
    and the separate follower_count metric (new followers per day). Percentages only."""
    def midnight(d):
        return int(dt.datetime(d.year, d.month, d.day, tzinfo=PT).timestamp())
    end = dt.date.fromisoformat(today)
    days = [end - dt.timedelta(days=k) for k in range(7, -1, -1)]
    fc = {}
    try:
        q = {"metric": "follower_count", "period": "day", "since": midnight(days[0]), "until": midnight(end), "access_token": token}
        for v in json.loads(get(f"{FB}/{ig_id}/insights?" + urllib.parse.urlencode(q)))["data"][0]["values"]:
            e = dt.datetime.fromisoformat(v["end_time"].replace("+0000", "+00:00")).astimezone(PT)
            fc[(e - dt.timedelta(minutes=1)).date()] = v["value"]
    except Exception as e:
        print(f"instagram compare: follower_count unavailable ({meta_err(e) if isinstance(e, urllib.error.HTTPError) else type(e).__name__})")
    pct = lambda n: f"{100 * n / total_now:+.1f}%" if n is not None else "-"
    for d in days:
        q = {"metric": "follows_and_unfollows", "period": "day", "metric_type": "total_value", "breakdown": "follow_type",
             "since": midnight(d), "until": midnight(d + dt.timedelta(days=1)), "access_token": token}
        try:
            data = json.loads(get(f"{FB}/{ig_id}/insights?" + urllib.parse.urlencode(q)))["data"]
            res = {r["dimension_values"][0]: r["value"] for b in data[0]["total_value"].get("breakdowns", []) for r in b.get("results", [])}
            f, u = res.get("FOLLOWER", 0), res.get("NON_FOLLOWER", 0)
        except Exception:
            f = u = None
        print(f"instagram compare {d.isoformat()[5:]}: follows-unfollows {pct(None if f is None else f - u)}, "
              f"follows {pct(f)}, follower_count {pct(fc.get(d))}")


def ig_profile(r, handle):
    u = r.get("username") or handle
    PROFILE["instagram"] = {"handle": "@" + u, "url": f"https://www.instagram.com/{u}/", "avatar_src": r.get("profile_picture_url")}


def instagram():
    st = load_ig_token()
    handle = os.environ.get("INSTAGRAM_HANDLE") or "letitbe.breath"
    if st and st["token"].startswith("EAA"):
        # Unified login system-user token: never expires, read through the Facebook Graph API.
        if not st.get("ig_id"):
            st = {**st, "ig_id": ig_user_id(st["token"], handle)}
            print(f"instagram: account id {st['ig_id']}")
            save_ig_token(st)
        q = urllib.parse.urlencode({"fields": "followers_count,username,profile_picture_url", "access_token": st["token"]})
        try:
            r = json.loads(get(f"{FB}/{st['ig_id']}?{q}"))
            ig_profile(r, handle)
            return {"instagram": int(r["followers_count"])}
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Instagram API HTTP {e.code} (token revoked or missing instagram_basic?)") from None
    if st:
        now = dt.datetime.now(dt.timezone.utc)
        last = dt.datetime.fromisoformat(st["refreshed"]) if st.get("refreshed") else None
        if last is None or now - last > dt.timedelta(days=7):
            try:
                q = urllib.parse.urlencode({"grant_type": "ig_refresh_token", "access_token": st["token"]})
                r = json.loads(get(f"https://graph.instagram.com/refresh_access_token?{q}"))
                st = {**st, "token": r["access_token"], "refreshed": now.isoformat(timespec="seconds")}
                print("instagram: token renewed")
            except Exception as e:  # a token under 24 hours old cannot be renewed yet; try again next run
                print(f"instagram: token not renewed ({type(e).__name__})")
                if last is None:
                    st = {**st, "refreshed": None}
        save_ig_token(st)
        q = urllib.parse.urlencode({"fields": "followers_count,username,profile_picture_url", "access_token": st["token"]})
        try:
            r = json.loads(get(f"https://graph.instagram.com/me?{q}"))
            ig_profile(r, handle)
            return {"instagram": int(r["followers_count"])}
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Instagram API HTTP {e.code} (token expired or revoked? set a new INSTAGRAM_TOKEN)") from None
    html = get(f"https://www.instagram.com/{handle}/")
    m = re.search(r'content="([\d.,]+[KM]?) Followers', html)
    if not m:
        raise RuntimeError("follower count not in page (likely a login wall)")
    return {"instagram": parse_count(m.group(1))}


def tiktok():
    handle = (os.environ.get("TIKTOK_HANDLE") or "letitbebreath").lstrip("@")
    html = get(f"https://www.tiktok.com/@{handle}")
    # The page data has "stats" (numbers) and often "statsV2" (strings); take the most precise reading.
    found = {}
    for key in ("statsV2", "stats"):
        m = re.search(r'"' + key + r'":\{[^{}]*?"followerCount":"?(\d+)"?', html)
        if m:
            found[key] = int(m.group(1))
    if not found:
        m = re.search(r'"followerCount":"?(\d+)"?', html)
        if m:
            found["other"] = int(m.group(1))
    if not found:
        sc = re.search(r'"statusCode":(\d+)', html)
        raise RuntimeError(f"no followerCount for @{handle}" + (f" (statusCode {sc.group(1)})" if sc else ""))
    av = re.search(r'"avatar(?:Thumb|Medium)":"([^"]+)"', html)
    PROFILE["tiktok"] = {"handle": "@" + handle, "url": f"https://www.tiktok.com/@{handle}",
                         "avatar_src": json.loads('"' + av.group(1) + '"') if av else None}
    key = next((k for k, v in found.items() if v % 100), next(iter(found)))
    v = found[key]
    # Log where the count came from and whether it looks rounded, never the count itself (public logs).
    print(f"tiktok: read from {key} ({'looks rounded to 100' if v % 100 == 0 else 'exact'}); sources {sorted(found)}")
    return {"tiktok": v}


def patreon():
    token = os.environ.get("PATREON_TOKEN")
    if not token:
        raise RuntimeError("PATREON_TOKEN not set")
    auth = {"Authorization": f"Bearer {token}"}
    q = urllib.parse.urlencode({"include": "creator", "fields[campaign]": "patron_count,url,vanity", "fields[user]": "thumb_url,image_url"})
    camp = json.loads(get(f"https://www.patreon.com/api/oauth2/v2/campaigns?{q}", auth))
    cid = camp["data"][0]["id"]
    ca = camp["data"][0].get("attributes", {})
    user = next((i.get("attributes", {}) for i in camp.get("included", []) if i.get("type") == "user"), {})
    if not (user.get("thumb_url") or user.get("image_url")):
        try:  # the creator token's own identity is Rach
            q2 = urllib.parse.urlencode({"fields[user]": "thumb_url,image_url"})
            user = json.loads(get(f"https://www.patreon.com/api/oauth2/v2/identity?{q2}", auth))["data"].get("attributes", {})
        except Exception:
            pass
    link = ca.get("url") or (f"https://www.patreon.com/{ca['vanity']}" if ca.get("vanity") else None)
    PROFILE["patreon"] = {"handle": (link or "").replace("https://www.", "").replace("https://", "") or None, "url": link,
                          "avatar_src": user.get("thumb_url") or user.get("image_url")}
    paid = free = cents_total = 0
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
                cents_total += cents
            elif status in (None, "active_patron") and cents == 0:
                free += 1
        url = page.get("links", {}).get("next")
    return {"patreon": paid, "patreon_free": free, "patreon_monthly": cents_total}


def patreon_history(today):
    """Rebuild daily Patreon history from each member's join date and pledge events.
    Returns ({date: {"patreon", "patreon_monthly", "patreon_free"}}, notes) for every day from the first event to today.
    Paid and $/month follow pledge start / upgrade / downgrade / delete (and paid charges).
    Free counts only people who are still members (Patreon forgets free members who left), so older free counts run low."""
    auth = {"Authorization": f"Bearer {os.environ['PATREON_TOKEN']}"}
    cid = json.loads(get("https://www.patreon.com/api/oauth2/v2/campaigns", auth))["data"][0]["id"]
    q = urllib.parse.urlencode({
        "include": "pledge_history",
        "fields[member]": "patron_status,currently_entitled_amount_cents,pledge_relationship_start",
        "fields[pledge-event]": "date,type,amount_cents,currency_code,payment_status",
        "page[count]": "500",
    })
    url = f"https://www.patreon.com/api/oauth2/v2/campaigns/{cid}/members?{q}"
    members, events = [], {}
    while url:
        page = json.loads(get(url, auth))
        for i in page.get("included", []):
            if i.get("type") == "pledge-event":
                events[i["id"]] = i.get("attributes", {})
        members += page.get("data", [])
        url = page.get("links", {}).get("next")

    def pt_day(iso):
        return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(PT).date()

    end = dt.date.fromisoformat(today)
    delta = {}  # day -> [paid, cents, free] changes taking effect that day
    types, currencies, mismatch, first_paid = set(), set(), set(), {}
    first = end
    for m in members:
        a = m.get("attributes", {})
        now_cents = a.get("currently_entitled_amount_cents") or 0
        status = a.get("patron_status")
        free_now = status in (None, "active_patron") and now_cents == 0
        evs = [events[r["id"]] for r in (m.get("relationships", {}).get("pledge_history", {}).get("data") or []) if r["id"] in events]
        evs = sorted((e for e in evs if e.get("date")), key=lambda e: e["date"])
        for e in evs:
            types.add(e.get("type"))
            if e.get("currency_code"):
                currencies.add(e["currency_code"])
        # member's own currency -> campaign currency, from their current pledge when there is one
        last_amt = next((e.get("amount_cents") for e in reversed(evs) if (e.get("amount_cents") or 0) > 0), 0)
        factor = now_cents / last_amt if now_cents and last_amt else 1
        joined = pt_day(a["pledge_relationship_start"]) if a.get("pledge_relationship_start") else None
        steps = []  # (day, state, cents) with state in free / paid / gone
        if joined:
            steps.append((joined, "free", 0))
        paid_seen = False
        for e in evs:
            t, amt = e.get("type"), e.get("amount_cents") or 0
            d = pt_day(e["date"])
            if t == "pledge_delete":
                steps.append((d, "gone", 0))
            elif t in ("pledge_start", "pledge_upgrade", "pledge_downgrade") and amt > 0:
                steps.append((d, "paid", round(amt * factor)))
                paid_seen = True
            elif t == "subscription" and amt > 0 and (e.get("payment_status") or "Paid") == "Paid":
                steps.append((d, "paid", round(amt * factor)))
                paid_seen = True
        paying_now = status == "active_patron" and now_cents > 0
        if paying_now and not paid_seen:  # no pledge events kept for them: paying since they joined
            if not joined:
                continue
            steps.append((joined, "paid", now_cents))
        if not steps or (not paid_seen and not paying_now and not free_now):
            continue  # a former free member: they were here once, but not when
        steps.sort(key=lambda x: x[0])
        if not paying_now and steps[-1][1] == "paid":  # stopped paying with no cancel event: gone a month after the last charge
            steps.append((steps[-1][0] + dt.timedelta(days=31), "gone", 0))
        # after a cancel, someone who is free today went back to free
        if free_now:
            steps = [(d, "free" if st == "gone" else st, c) for d, st, c in steps]
        if paying_now and (steps[-1][1] != "paid" or steps[-1][2] != now_cents):
            why = ("ends in a cancel" if steps[-1][1] == "gone" else "ends free") if steps[-1][1] != "paid" else "amount differs from today's pledge"
            mismatch.add(why)
            steps.append((steps[-1][0], "paid", now_cents))  # anchor on today's real pledge
        for d, st, c in steps:
            if st == "paid":
                first_paid.setdefault(d.strftime("%Y-%m"), 0)
        prev = ("gone", 0)
        for d, st, c in steps:
            d = min(d, end)
            first = min(first, d)
            dd = delta.setdefault(d, [0, 0, 0])
            dd[0] += (st == "paid") - (prev[0] == "paid")
            dd[1] += (c if st == "paid" else 0) - (prev[1] if prev[0] == "paid" else 0)
            dd[2] += (st == "free") - (prev[0] == "free")
            prev = (st, c)
    out, run, d = {}, [0, 0, 0], first
    while d <= end:
        for k, v in enumerate(delta.get(d, [0, 0, 0])):
            run[k] += v
        out[d.isoformat()] = {"patreon": run[0], "patreon_monthly": run[1], "patreon_free": run[2]}
        d += dt.timedelta(days=1)
    notes = {"types": sorted(t for t in types if t), "currencies": sorted(currencies), "events": bool(events),
             "mismatch": sorted(mismatch), "paid_months": sorted(first_paid)}
    return out, notes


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
    if field not in ("tiktok", "youtube", "instagram") or prev is None or prev < 50:  # Patreon comes from its API
        return True
    return abs(value - prev) <= max(0.5 * prev, 50)


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    path = sys.argv[1]
    global TOKEN_PATH
    TOKEN_PATH = os.path.join(os.path.dirname(os.path.abspath(path)), "ig_token.enc.json")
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
    # One-off history import (e.g. a TikTok Studio export): LIB_IMPORT is a CSV "date,<field>,...".
    # Its values replace what's stored for those dates. Remove the secret once a run has merged it.
    imp = os.environ.get("LIB_IMPORT")
    if imp:
        n = 0
        for r in csv.DictReader(io.StringIO(imp)):
            vals = {k: int(float(v)) for k, v in r.items() if k in FIELDS and (v or "").strip()}
            if not vals:
                continue
            row = next((x for x in rows if x["date"] == r["date"]), None)
            if row is None:
                row = {"date": r["date"]}
                rows.append(row)
            row.update(vals)
            n += 1
        rows.sort(key=lambda r: r["date"])
        print(f"imported {n} rows ({', '.join(f for f in imp.splitlines()[0].split(',') if f in FIELDS)})")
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

    profiles = data.setdefault("profiles", {})
    for name, pinfo in PROFILE.items():
        cur = profiles.setdefault(name, {})
        cur.update({k: v for k, v in pinfo.items() if k in ("handle", "url") and v})
        if not pinfo.get("avatar_src"):
            print(f"{name}: no profile picture address")
            continue
        try:
            img, ctype = get_bytes(pinfo["avatar_src"])
            if not ctype.startswith("image/"):
                print(f"{name}: profile picture came back as {ctype}")
            elif len(img) > 300_000:
                print(f"{name}: profile picture too big ({len(img) // 1000} KB)")
            else:
                cur["avatar"] = f"data:{ctype};base64,{b64(img)}"
        except Exception as e:
            print(f"{name}: avatar not downloaded ({type(e).__name__})")
    print("profiles: " + ", ".join(f"{n}{'+avatar' if p.get('avatar') else ''}" for n, p in profiles.items()))
    if imp and got:  # how today's live reading joins the imported history (a percentage, never the numbers)
        for f in imp.splitlines()[0].split(",")[1:]:
            prev = last_known([r for r in rows if r["date"] < today], f)
            if f in got and prev:
                print(f"import check: {f} today is {100 * (got[f] - prev) / prev:+.1f}% vs the last imported day")
    if got:
        row = next((r for r in rows if r["date"] == today), None)
        if row is None:
            row = {"date": today}
            rows.append(row)
        row.update(got)
        if "instagram" in got:
            row["instagram_at"] = now.isoformat(timespec="seconds")  # when the day's reading was taken, for ig_rebuild
    # One-time Instagram backfill once the token has insights access; retried each run until it works.
    st = load_ig_token() if "instagram" in got else None
    if st and st.get("ig_id") and st["token"].startswith("EAA") and not data.get("ig_backfilled"):
        try:
            for d, v in ig_backfill(st["token"], st["ig_id"], got["instagram"], today).items():
                row = next((r for r in rows if r["date"] == d), None)
                if row is None:
                    row = {"date": d}
                    rows.append(row)
                row.setdefault("instagram", v)
            data["ig_backfilled"] = now.isoformat(timespec="seconds")
        except Exception as e:
            print(f"instagram backfill: not yet ({meta_err(e) if isinstance(e, urllib.error.HTTPError) else type(e).__name__})")
    # The first backfill above started from "now" as if it were the end of yesterday, and insights can lag by
    # up to 48 hours, so it ran high. Once, three days after the first live reading, rebuild it carefully.
    forced = (os.environ.get("IG_REBUILD") or "").strip() == "now"  # manual run; the automatic one still follows
    if (os.environ.get("IG_REBUILD") or "").strip() == "compare" and st and st.get("ig_id") and "instagram" in got:
        ig_compare(st["token"], st["ig_id"], got["instagram"], today)
    if st and st.get("ig_id") and data.get("ig_backfilled") and (forced or not data.get("ig_rebuilt")):
        first_live = dt.datetime.fromisoformat(data["ig_backfilled"]).astimezone(PT).date()
        arow = next((r for r in rows if r["date"] == first_live.isoformat()), None)
        if arow and arow.get("instagram") and (forced or dt.date.fromisoformat(today) >= first_live + dt.timedelta(days=3)):
            try:
                before = {r["date"]: r["instagram"] for r in rows if r["date"] < first_live.isoformat() and r.get("instagram") is not None}
                new = ig_rebuild(st["token"], st["ig_id"], first_live.isoformat(), arow["instagram"], arow.get("instagram_at"), min(before), today)
                if not new:
                    raise RuntimeError("no days rebuilt")
                shift = new[min(new)] - before.get(min(new), new[min(new)])  # for days older than insights reach
                moved = []
                for r in rows:
                    if r["date"] in before:
                        v = new.get(r["date"], before[r["date"]] + shift)
                        moved.append(100 * (v - before[r["date"]]) / before[r["date"]])
                        r["instagram"] = v
                if not forced:
                    data["ig_rebuilt"] = now.isoformat(timespec="seconds")
                recent = [f"{r['date'][5:]} {100 * (r['instagram'] - before[r['date']]) / before[r['date']]:+.1f}%" for r in rows if r["date"] in before][-4:]
                print(f"instagram rebuild{' (manual)' if forced else ''}: last days moved {', '.join(recent)}")
                print(f"instagram rebuild: {len(new)} days from insights, {len(before) - len(new)} older days shifted; "
                      f"history moved {sum(moved) / len(moved):+.1f}% on average (from {min(moved):+.1f}% to {max(moved):+.1f}%)")
            except Exception as e:
                print(f"instagram rebuild: not yet ({meta_err(e) if isinstance(e, urllib.error.HTTPError) else type(e).__name__})")
    # Patreon history rebuild, on request: PATREON_REBUILD=check logs how it compares (percentages only);
    # write:<fields> overwrites those fields on every day before today. Workflow input on a manual run.
    mode = (os.environ.get("PATREON_REBUILD") or "").strip()
    if mode and "patreon" in got:
        try:
            hist, notes = patreon_history(today)
            days = sorted(hist)
            print(f"patreon rebuild: {len(days)} days from {days[0] if days else '-'}; event types {', '.join(notes['types']) or 'none'}; currencies {', '.join(notes['currencies']) or 'none'}")
            for f in ("patreon", "patreon_monthly", "patreon_free"):
                live = got.get(f)
                mine = hist.get(today, {}).get(f)
                vs_live = f"{100 * (mine - live) / live:+.0f}%" if live else "n/a"
                diffs = [100 * (hist[r["date"]][f] - r[f]) / r[f] for r in rows
                         if r["date"] < today and r.get(f) and r["date"] in hist]
                vs_old = f"{sum(diffs) / len(diffs):+.0f}% on average, worst {max(diffs, key=abs):+.0f}% (over {len(diffs)} earlier points)" if diffs else "no earlier points to compare"
                print(f"patreon rebuild: {f}: today {vs_live} vs live; {vs_old}")
                pts = [f"{r['date']} {100 * (hist[r['date']][f] - r[f]) / r[f]:+.0f}%" for r in rows
                       if r["date"] < today and r.get(f) and r["date"] in hist]
                if pts:
                    print(f"patreon rebuild: {f} at earlier points: {'; '.join(pts)}")
                    def month_end(d):
                        nxt = (dt.date.fromisoformat(d[:8] + "01") + dt.timedelta(days=32)).replace(day=1)
                        return min(nxt - dt.timedelta(days=1), dt.date.fromisoformat(today) - dt.timedelta(days=1)).isoformat()
                    pts = [f"{r['date'][:7]} {100 * (hist[month_end(r['date'])][f] - r[f]) / r[f]:+.0f}%" for r in rows
                           if r["date"] < today and r.get(f) and r["date"] in hist and month_end(r["date"]) in hist]
                    print(f"patreon rebuild: {f} vs the same points at month end: {'; '.join(pts)}")
            print(f"patreon rebuild: current patrons fixed up: {', '.join(notes['mismatch']) or 'none needed'}; months with paid activity: {', '.join(notes['paid_months'])}")
            if mode.startswith("write:"):
                fields = [f for f in mode[6:].split(",") if f in ("patreon", "patreon_monthly", "patreon_free")]
                n = 0
                for d, vals in hist.items():
                    if d >= today:
                        continue
                    row = next((r for r in rows if r["date"] == d), None)
                    if row is None:
                        row = {"date": d}
                        rows.append(row)
                    for f in fields:
                        row[f] = vals[f]
                    n += 1
                data["patreon_rebuilt"] = {"at": now.isoformat(timespec="seconds"), "fields": fields}
                print(f"patreon rebuild: wrote {', '.join(fields)} for {n} days")
        except Exception as e:
            print(f"patreon rebuild: failed ({type(e).__name__}: {str(e)[:120]})")
    # The page's Refresh button starts this job with a GitHub key that can only run Actions on this repo.
    # It travels inside the encrypted file, so only someone who can unlock the page can use it.
    if os.environ.get("LIB_DISPATCH_TOKEN"):
        data["dispatch"] = os.environ["LIB_DISPATCH_TOKEN"].strip()
        try:  # can the key see this workflow? (a read; it doesn't start anything)
            get("https://api.github.com/repos/pdubslax/pdubslax.github.io/actions/workflows/letitbebreath.yml",
                {"Authorization": f"Bearer {data['dispatch']}", "Accept": "application/vnd.github+json"})
            print("refresh button: key included and GitHub accepts it")
        except Exception as e:
            print(f"refresh button: key included, but GitHub refused it ({type(e).__name__}: {str(e)[:60]})")
    else:
        data.pop("dispatch", None)
    data["rows"] = sorted(rows, key=lambda r: r["date"])
    data["updated"] = now.isoformat(timespec="seconds")

    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(encrypt(data, password, salt), f)
    os.replace(tmp, path)
    print(f"wrote {len(data['rows'])} rows; {len(got)} fields today")


if __name__ == "__main__":
    main()
