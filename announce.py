"""Post to Discord when new YouTube, TikTok or Twitch content shows up."""
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

YOUTUBE_HANDLE = "Only_Memez"
TIKTOK_USER = "masonmason6767"
TWITCH_USER = "masonmason6767"

STATE_FILE = "state.json"
MAX_AGE = 3 * 24 * 3600  # never announce uploads older than 3 days
USER_AGENT = "Mozilla/5.0 (compatible; UploadAnnouncer/1.0)"


def http(url, data=None, headers=None):
    req = urllib.request.Request(
        url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            return res.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        host = urllib.parse.urlsplit(url).hostname  # never print the full URL
        detail = err.read().decode("utf-8", "replace")[:150]
        raise RuntimeError(f"HTTP {err.code} from {host}: {detail}") from None


def secret(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"the {name} secret is empty or missing (check its spelling)")
    return value


def to_epoch(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def item(id_, title, url, when, message):
    return {"id": str(id_), "title": title, "url": url, "when": when, "message": message}


# ---------- YouTube ----------
def youtube_channel_id(state):
    cid = os.getenv("YOUTUBE_CHANNEL_ID") or state.get("youtube_channel_id")
    if cid:
        return cid
    page = http(f"https://www.youtube.com/@{YOUTUBE_HANDLE}", headers={"Cookie": "SOCS=CAI"})
    match = re.search(r'(?:"externalId":"|feeds/videos\.xml\?channel_id=)(UC[\w-]{22})', page)
    if not match:
        raise RuntimeError("could not find the channel ID; set YOUTUBE_CHANNEL_ID")
    state["youtube_channel_id"] = match.group(1)
    return match.group(1)


def check_youtube(state):
    cid = youtube_channel_id(state)
    root = ET.fromstring(http(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"))
    ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
    found = []
    for e in root.findall("a:entry", ns):
        vid = e.findtext("yt:videoId", namespaces=ns)
        found.append(item(
            vid,
            e.findtext("a:title", namespaces=ns),
            f"https://www.youtube.com/watch?v={vid}",
            to_epoch(e.findtext("a:published", namespaces=ns)),
            "📺 New YouTube upload!",
        ))
    return found


# ---------- TikTok ----------
def check_tiktok(state):
    run = subprocess.run(
        ["yt-dlp", "--flat-playlist", "--playlist-end", "10", "-J",
         f"https://www.tiktok.com/@{TIKTOK_USER}"],
        capture_output=True, text=True, timeout=180,
    )
    if run.returncode != 0:
        lines = run.stderr.strip().splitlines()
        raise RuntimeError(lines[-1] if lines else "yt-dlp failed")
    entries = json.loads(run.stdout).get("entries") or []
    if not entries:
        raise RuntimeError("TikTok returned no videos (it may be blocking the request)")
    return [
        item(
            e["id"],
            e.get("title") or "New video",
            f"https://www.tiktok.com/@{TIKTOK_USER}/video/{e['id']}",
            e.get("timestamp"),
            "🎵 New TikTok!",
        )
        for e in entries
    ]


# ---------- Twitch ----------
def twitch_get(path, params):
    client_id = secret("TWITCH_CLIENT_ID")
    body = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": secret("TWITCH_CLIENT_SECRET"),
        "grant_type": "client_credentials",
    }).encode()
    token = json.loads(http("https://id.twitch.tv/oauth2/token", data=body))["access_token"]
    url = f"https://api.twitch.tv/helix/{path}?{urllib.parse.urlencode(params)}"
    headers = {"Client-Id": client_id, "Authorization": f"Bearer {token}"}
    return json.loads(http(url, headers=headers))["data"]


def check_twitch_live(state):
    return [
        item(
            s["id"],
            s.get("title") or "Live now",
            f"https://www.twitch.tv/{TWITCH_USER}",
            to_epoch(s["started_at"]),
            "🔴 I'm LIVE on Twitch!",
        )
        for s in twitch_get("streams", {"user_login": TWITCH_USER})
    ]


def check_twitch_videos(state):
    users = twitch_get("users", {"login": TWITCH_USER})
    if not users:
        raise RuntimeError("Twitch user not found")
    found = []
    for kind in ("upload", "highlight"):
        for v in twitch_get("videos", {"user_id": users[0]["id"], "type": kind, "first": 5}):
            found.append(item(v["id"], v["title"], v["url"], to_epoch(v["published_at"]),
                              "🎬 New Twitch video!"))
    return found


# name, check function, stay quiet on the very first check
SOURCES = [
    ("youtube", check_youtube, True),
    ("tiktok", check_tiktok, True),
    ("twitch_live", check_twitch_live, False),
    ("twitch_videos", check_twitch_videos, True),
]


# ---------- Discord ----------
def post(content):
    ping = os.getenv("PING", "").strip()
    payload = {
        "content": f"{ping} {content}".strip(),
        "allowed_mentions": {"parse": ["everyone", "roles"] if ping else []},
    }
    url = secret("DISCORD_WEBHOOK_URL")
    if not url.startswith("https://"):
        raise RuntimeError("DISCORD_WEBHOOK_URL should start with https://")
    http(url, data=json.dumps(payload).encode(),
         headers={"Content-Type": "application/json"})


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def main(test=False):
    state = load_state()
    # Changes monthly, so the repo stays active and GitHub keeps the schedule on.
    state["month"] = datetime.now(timezone.utc).strftime("%Y-%m")
    report = []

    for name, check, quiet_first in SOURCES:
        if name.startswith("twitch") and not os.getenv("TWITCH_CLIENT_ID"):
            report.append(f"⚪ {name}: not set up")
            continue
        try:
            found = check(state)
        except Exception as err:  # one broken platform must not stop the others
            print(f"::warning::{name} failed: {err}")
            report.append(f"❌ {name}: {str(err)[:200]}")
            continue
        report.append(f"✅ {name}: working ({len(found)} found)")

        first_time = name not in state
        seen = state.setdefault(name, [])
        for it in sorted(found, key=lambda i: i["when"] or 0):
            if it["id"] in seen:
                continue
            old = it["when"] is not None and time.time() - it["when"] > MAX_AGE
            if name == "twitch_live":
                old = False
            if not (old or (first_time and quiet_first)):
                post(f"{it['message']}\n**{it['title']}**\n{it['url']}")
                time.sleep(1)
            seen.append(it["id"])
            save_state(state)  # save right away so nothing gets posted twice
        state[name] = seen[-100:]

    save_state(state)
    print("\n".join(report))
    if test:
        post("🧪 Announcer test\n" + "\n".join(report))


if __name__ == "__main__":
    main(test="--test" in sys.argv or os.getenv("TEST") == "true")
