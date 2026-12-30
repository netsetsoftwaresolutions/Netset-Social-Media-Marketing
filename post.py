"""Publish due posts from posts.csv to a Facebook Page and Instagram.

  python post.py claim     mark Pending rows that can be handled now as Processing
  python post.py publish   publish the Processing rows claimed by this run

Future Facebook posts are handed to Facebook's own scheduler straight away
(status Scheduled). Instagram has no scheduler in its API, so those rows stay
Pending until a timed run finds them due.

Claiming is committed before publishing, so a crash can never post twice.
Uses only the Python standard library.
"""
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

CSV_FILE = "posts.csv"
CLAIMED_FILE = os.path.join(os.getenv("RUNNER_TEMP", "."), "claimed.json")
TIMEZONE = ZoneInfo(os.getenv("POST_TIMEZONE", "Asia/Kolkata"))
API = os.getenv("GRAPH_URL", "https://graph.facebook.com/v27.0")
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "15"))
# Facebook accepts 10 minutes to 30 days ahead; stay safely inside that.
FB_MIN, FB_MAX = timedelta(minutes=20), timedelta(days=29)
COLUMNS = ["id", "platform", "caption", "image", "publish_at",
           "status", "post_id", "error"]


def load():
    with open(CSV_FILE, encoding="utf-8-sig", newline="") as f:
        rows = [{c: (r.get(c) or "").strip() for c in COLUMNS}
                for r in csv.DictReader(f)]
    ids = [r["id"] for r in rows]
    if "" in ids or len(ids) != len(set(ids)):
        sys.exit("Every row in posts.csv needs its own unique id.")
    return rows


def save(rows):
    with open(CSV_FILE, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def call(method, path, **params):
    params["access_token"] = os.environ["META_PAGE_TOKEN"]
    data = urllib.parse.urlencode(params)
    url = f"{API}/{path}"
    if method == "GET":
        req = urllib.request.Request(f"{url}?{data}")
    else:
        req = urllib.request.Request(url, data=data.encode(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            return json.load(res)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            message = json.loads(body)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            message = body[:200]
        raise RuntimeError(f"Meta error {e.code}: {message}") from None


def describe_token():
    """Print what the saved token really is, without revealing it."""
    try:
        info = call("GET", "debug_token",
                    input_token=os.environ["META_PAGE_TOKEN"])["data"]
    except (RuntimeError, KeyError) as e:
        print("TOKEN CHECK: Meta would not describe this token:", e)
        return
    end = info.get("expires_at")
    print("TOKEN CHECK: type:", info.get("type"),
          "| app:", info.get("application"),
          "| valid:", info.get("is_valid"),
          "| expires:", datetime.fromtimestamp(end, TIMEZONE) if end else "never")
    scopes = info.get("scopes", [])
    needed = ["pages_show_list", "pages_read_engagement", "pages_manage_posts",
              "instagram_basic", "instagram_content_publish"]
    for name in needed:
        print("TOKEN CHECK:", name, "OK" if name in scopes else "MISSING")


def use_page_token():
    """Swap a system user token for the Page's own token, which Facebook
    requires for scheduled posts. A Page token also works and is kept."""
    page_id = os.environ["FB_PAGE_ID"].strip()
    token = None
    try:  # works for user and system user tokens
        pages = call("GET", "me/accounts", fields="id,name,access_token",
                     limit=100)["data"]
        # Only the count: this log is public
        print("TOKEN CHECK: Pages this token can use:", len(pages))
        match = [p for p in pages if p["id"] == page_id]
        if match:
            token = match[0].get("access_token")
        elif pages:
            print("TOKEN CHECK: FB_PAGE_ID does not match any of these Pages")
    except (RuntimeError, KeyError):
        pass  # normal when the secret is already a Page token
    if not token:
        try:
            token = call("GET", page_id, fields="access_token").get("access_token")
        except RuntimeError as e:
            print("Could not look up the Page token:", e)
    if token:
        print(f"::add-mask::{token}")  # keep it hidden in GitHub's logs
        os.environ["META_PAGE_TOKEN"] = token
    else:
        describe_token()


def due_time(row):
    due = datetime.strptime(row["publish_at"], "%Y-%m-%d %H:%M")
    return due.replace(tzinfo=TIMEZONE)


def image_url(image):
    """Accept a full https link or a path inside this public repository."""
    if not image or image.startswith("https://"):
        return image
    if not os.path.isfile(image):
        raise RuntimeError(f"Image not found in repository: {image}")
    repo, branch = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_REF_NAME"]
    path = urllib.parse.quote(image)
    return f"https://raw.githubusercontent.com/{repo}/{branch}/{path}"


def post_facebook(row):
    page = os.environ["FB_PAGE_ID"]
    url = image_url(row["image"])
    timing = {}
    if row["status"] == "Scheduled":
        timing = {"published": "false",
                  "scheduled_publish_time": int(due_time(row).timestamp())}
    if url:
        res = call("POST", f"{page}/photos", url=url,
                   caption=row["caption"], **timing)
    else:
        res = call("POST", f"{page}/feed", message=row["caption"], **timing)
    return res.get("post_id") or res["id"]


def post_instagram(row):
    account = os.environ["IG_USER_ID"]
    url = image_url(row["image"])
    if not url:
        raise RuntimeError("Instagram posts need an image")
    if url.lower().split("?")[0].endswith((".png", ".webp", ".gif")):
        raise RuntimeError("Instagram accepts JPEG images only")
    container = call("POST", f"{account}/media",
                     image_url=url, caption=row["caption"])["id"]
    for _ in range(20):
        status = call("GET", container, fields="status_code")["status_code"]
        if status == "FINISHED":
            return call("POST", f"{account}/media_publish",
                        creation_id=container)["id"]
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram could not process image: {status}")
        time.sleep(POLL_SECONDS)
    raise RuntimeError("Instagram took too long to process the image")


PLATFORMS = {"facebook": post_facebook, "instagram": post_instagram}


def claim():
    rows, claimed, changed = load(), [], False
    now = datetime.now(TIMEZONE)
    for row in rows:
        if row["status"].lower() != "pending":
            continue
        try:
            wait = due_time(row) - now
        except ValueError:
            row.update(status="Failed", error="publish_at must be YYYY-MM-DD HH:MM")
            changed = True
            continue
        can_schedule = (row["platform"].lower() == "facebook"
                        and FB_MIN <= wait <= FB_MAX)
        if wait <= timedelta(0) or can_schedule:
            row.update(status="Processing", error="")
            claimed.append(row["id"])
            changed = True
    if changed:
        save(rows)
    with open(CLAIMED_FILE, "w") as f:
        json.dump(claimed, f)
    print(f"{len(claimed)} post(s) to handle now")
    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"changed={str(changed).lower()}\ndue={len(claimed)}\n")


def publish():
    with open(CLAIMED_FILE) as f:
        claimed = set(json.load(f))
    rows, failed = load(), False
    if claimed:
        use_page_token()
    for row in rows:
        if row["id"] not in claimed:
            continue
        try:
            handler = PLATFORMS.get(row["platform"].lower())
            if not handler:
                raise RuntimeError("platform must be facebook or instagram")
            wait = due_time(row) - datetime.now(TIMEZONE)
            if wait > timedelta(minutes=11):
                row["status"] = "Scheduled"
            elif wait > timedelta(0):  # too close to schedule; a timed run posts it
                row["status"] = "Pending"
                save(rows)
                continue
            else:
                row["status"] = "Posted"
            row["post_id"] = handler(row)
            row["error"] = ""
        except Exception as e:
            failed = True
            row.update(status="Failed", error=str(e) or type(e).__name__)
        save(rows)
        print(row["id"], row["platform"], row["status"], row["error"])
    if failed:
        sys.exit(1)  # turns the run red so GitHub can notify you


if __name__ == "__main__":
    commands = {"claim": claim, "publish": publish}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit(__doc__)
    commands[sys.argv[1]]()