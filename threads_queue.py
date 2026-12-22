"""Googleドライブの「AI連携/Threads投稿/」に置かれた承認済みの投稿ファイルを、予定時刻にThreadsへ出す。

- 置いてあるファイルの中身はそのまま出す（文面の判断はしない）
- 投稿の前後でファイルに status・post_id などを書き戻す（同じ投稿を2回出さないため）
- 1日1回、投稿済みファイルに insights と付いた返信を書き足し、価格履歴の要約をドライブに置く
- 失敗や、予約が残り少ない時は Discord に知らせる

ファイル形式は docs/threads_queue.md を参照。
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

JST = timezone(timedelta(hours=9))
NOW = datetime.now(JST)
TODAY = NOW.strftime("%Y-%m-%d")

QUEUE_FOLDER_ID = os.getenv("QUEUE_FOLDER_ID", "")  # AI連携/Threads投稿/
STATUS_FILE_ID = os.getenv("STATUS_FILE_ID", "")  # AI連携/Threads投稿/_status.json
PRICE_FILE_ID = os.getenv("PRICE_FILE_ID", "")  # AI連携/価格履歴/最新.json
QUEUE_START = os.getenv("THREADS_QUEUE_START", "")  # この日から予約の残量を見張る（YYYY-MM-DD）
GOOGLE_SA_JSON = os.getenv("GOOGLE_SA_JSON", "")
THREADS_ACCESS_TOKEN = os.getenv("THREADS_ACCESS_TOKEN", "")
THREADS_USER_ID = os.getenv("THREADS_USER_ID", "")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
GITHUB_REPOSITORY = os.getenv("GITHUB_REPOSITORY", "anzmanzyu/auto-deal-bot")
SITE_URL = os.getenv("SITE_URL", "https://deals.namiki-log.com/")
PRODUCTS_PATH = "data/products.json"

MEDIA_BRANCH = "threads-media"  # 画像を公開URLに置くためのブランチ（Threadsは公開URLの画像しか受け取らない）
MAX_ATTEMPTS = 3
GIVE_UP_AFTER = timedelta(hours=3)  # 予定からこれ以上過ぎたら出さない（古い内容を遅れて出さないため）
INSIGHT_DAYS = 7  # 投稿後この日数だけ、毎日 insights を書き足す
DAILY_HOUR = 9  # 1日1回の作業（insights・価格履歴・予約残量）をする時刻（日本時間、この時刻以降の最初の回）
LOW_QUEUE = timedelta(days=2)  # 予約がこれより先まで無ければ知らせる
MAX_TEXT = 500
TYPES = ("質問", "集計", "判定", "業界話", "セール", "返信", "削除", "テスト")
GRAPH = "https://graph.threads.net/v1.0"
DRIVE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3"


# ---------- 共通 ----------

def notify(message):
    print(f"通知: {message}")
    if not DISCORD_WEBHOOK_URL:
        return
    try:
        requests.post(DISCORD_WEBHOOK_URL, json={"content": f"🧵 **【Threads投稿】**\n{message}"}, timeout=10)
    except Exception as e:
        print(f"Discord通知エラー: {type(e).__name__}")


def now_iso():
    return datetime.now(JST).isoformat(timespec="seconds")


def parse_time(value):
    """"2026-12-22T20:00:00+09:00" の形。時差が無ければ日本時間とみなす"""
    t = datetime.fromisoformat(str(value).strip())
    return t if t.tzinfo else t.replace(tzinfo=JST)


def threads_len(text):
    """Threadsの文字数。絵文字などBMP外の文字はUTF-8のバイト数で数えられるので4、それ以外は1として数える"""
    return sum(len(ch.encode("utf-8")) if ord(ch) > 0xFFFF else 1 for ch in text)


# ---------- Googleドライブ ----------

class Drive:
    def __init__(self, sa_json):
        from google.oauth2 import service_account
        from google.auth.transport.requests import AuthorizedSession
        creds = service_account.Credentials.from_service_account_info(
            json.loads(sa_json), scopes=["https://www.googleapis.com/auth/drive"])
        self.s = AuthorizedSession(creds)

    def list(self, folder_id):
        files, token = [], None
        while True:
            params = {"q": f"'{folder_id}' in parents and trashed = false", "pageSize": 1000,
                      "fields": "nextPageToken, files(id, name, mimeType, modifiedTime)",
                      "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"}
            if token:
                params["pageToken"] = token
            res = self.s.get(f"{DRIVE}/files", params=params, timeout=30)
            res.raise_for_status()
            body = res.json()
            files += body.get("files", [])
            token = body.get("nextPageToken")
            if not token:
                return files

    def read(self, file_id):
        res = self.s.get(f"{DRIVE}/files/{file_id}", params={"alt": "media", "supportsAllDrives": "true"}, timeout=60)
        res.raise_for_status()
        return res.content

    def write_json(self, file_id, data):
        """既存ファイルの中身を書き換える（サービスアカウントは新しいファイルを作れないので、作るのは人かClaude側）"""
        body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        res = self.s.patch(f"{DRIVE_UPLOAD}/files/{file_id}", params={"uploadType": "media", "supportsAllDrives": "true"},
                           data=body, headers={"Content-Type": "application/json; charset=UTF-8"}, timeout=60)
        res.raise_for_status()


# ---------- Threads ----------

def threads_error(e):
    try:
        err = e.response.json().get("error", {})
        msg = str(err.get("error_user_msg") or err.get("message", ""))[:160]
        return f"HTTP {e.response.status_code} code={err.get('code')} {msg}"
    except Exception:
        return type(e).__name__


def threads_base():
    user_id = THREADS_USER_ID
    if not user_id:
        res = requests.get(f"{GRAPH}/me", params={"fields": "id", "access_token": THREADS_ACCESS_TOKEN}, timeout=15)
        res.raise_for_status()
        user_id = res.json()["id"]
    return f"{GRAPH}/{user_id}"


def threads_get(path, params=None):
    res = requests.get(f"{GRAPH}/{path}", params={**(params or {}), "access_token": THREADS_ACCESS_TOKEN}, timeout=20)
    res.raise_for_status()
    return res.json()


def threads_publish(base, fields):
    """コンテナを作り、準備ができてから公開する。公開した投稿のIDを返す"""
    res = requests.post(f"{base}/threads", data={**fields, "access_token": THREADS_ACCESS_TOKEN}, timeout=60)
    res.raise_for_status()
    creation_id = res.json()["id"]
    for _ in range(12):  # 画像は処理に30秒ほどかかることがある
        time.sleep(5 if fields.get("media_type") == "TEXT" else 10)
        try:
            status = threads_get(creation_id, {"fields": "status,error_message"})
        except requests.HTTPError:
            break  # 状態が読めない時はそのまま公開を試す
        if status.get("status") == "FINISHED":
            break
        if status.get("status") in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"コンテナの準備に失敗しました（{status.get('error_message', status.get('status'))}）")
    res = requests.post(f"{base}/threads_publish", data={"creation_id": creation_id, "access_token": THREADS_ACCESS_TOKEN},
                        timeout=60)
    res.raise_for_status()
    return res.json()["id"]


# ---------- 画像 ----------

def publish_image(drive, folder_files, rel_path):
    """ドライブの画像（Threads投稿/ からの相対パス）を threads-media ブランチに置き、公開URLを返す"""
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
    if not parts:
        raise ValueError("image の指定が空です")
    children = folder_files
    for name in parts[:-1]:
        folder = next((f for f in children if f["name"] == name and f["mimeType"].endswith(".folder")), None)
        if not folder:
            raise ValueError(f"画像のフォルダ「{name}」が見つかりません")
        children = drive.list(folder["id"])
    item = next((f for f in children if f["name"] == parts[-1]), None)
    if not item:
        raise ValueError(f"画像「{rel_path}」が見つかりません")
    ext = parts[-1].rsplit(".", 1)[-1].lower()
    if ext not in ("jpg", "jpeg", "png"):
        raise ValueError("画像はJPEGかPNGにしてください")
    data = drive.read(item["id"])
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("画像が8MBを超えています")
    import base64
    path = f"media/{item['id']}.{ext}"
    api = f"https://api.github.com/repos/{GITHUB_REPOSITORY}/contents/{path}"
    headers = {"Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"}
    res = requests.get(api, params={"ref": MEDIA_BRANCH}, headers=headers, timeout=30)
    if res.status_code == 404:
        res = requests.put(api, headers=headers, timeout=60, json={
            "message": f"Threads用の画像 {parts[-1]}", "branch": MEDIA_BRANCH,
            "content": base64.b64encode(data).decode()})
    res.raise_for_status()
    url = f"https://raw.githubusercontent.com/{GITHUB_REPOSITORY}/{MEDIA_BRANCH}/{path}"
    for _ in range(6):  # 置いた直後は読めないことがあるので、読めるまで少し待つ
        if requests.head(url, timeout=15).status_code == 200:
            break
        time.sleep(5)
    return url


# ---------- 投稿キュー ----------

class Queue:
    def __init__(self, drive):
        self.drive = drive
        self.folder_files = drive.list(QUEUE_FOLDER_ID)
        self.items = {}  # ファイル名 → {"id", "data"}
        self.bad = []
        for f in self.folder_files:
            name = f["name"]
            if not name.endswith(".json") or name.startswith("_") or f["mimeType"].startswith("application/vnd.google-apps"):
                continue
            try:
                data = json.loads(drive.read(f["id"]).decode("utf-8-sig"))
                if not isinstance(data, dict):
                    raise ValueError("中身がJSONのオブジェクトではありません")
            except Exception as e:
                self.bad.append((f, f"{type(e).__name__}: {str(e)[:120]}"))
                continue
            self.items[name] = {"id": f["id"], "data": data}

    def save(self, name):
        item = self.items[name]
        self.drive.write_json(item["id"], item["data"])

    def post_id_of(self, name):
        """返信先・引用先のファイルの状態。(投稿ID, 状態) を返す"""
        item = self.items.get(name)
        if not item:
            return "", "見つからない"
        return str(item["data"].get("post_id") or ""), item["data"].get("status", "")


def fail(queue, name, reason):
    data = queue.items[name]["data"]
    data.update(status="失敗", error=reason)
    queue.save(name)
    notify(f"「{name}」を出せませんでした（{reason}）。ファイルの status を「失敗」にしました。")


def validate(data):
    """出す前の確認。問題があれば理由を返す"""
    if data.get("type") not in TYPES:
        return f"type が {'/'.join(TYPES)} のどれでもありません"
    if data["type"] == "削除":
        return "" if data.get("target_file") else "target_file がありません"
    text = str(data.get("text") or "").strip()
    if not text:
        return "text が空です"
    if threads_len(text) > MAX_TEXT:
        return f"text が{MAX_TEXT}文字を超えています（絵文字は4文字として数えて{threads_len(text)}文字）"
    if data.get("reply_to_id") or data.get("reply_to_file"):
        if data.get("quote_file") or data.get("quote_id"):
            return "返信と引用は同時に指定できません"
    return ""


def resolve_ref(queue, data, id_key, file_key):
    """返信先・引用先の投稿IDを決める。('ID', '') / ('', '待つ') / ('', '失敗の理由')"""
    if data.get(id_key):
        return str(data[id_key]), ""
    if not data.get(file_key):
        return "", ""
    post_id, status = queue.post_id_of(data[file_key])
    if status == "投稿済み" and post_id:
        return post_id, ""
    if status in ("投稿待ち", "投稿中"):
        return "", "待つ"
    return "", f"{'返信' if 'reply' in id_key else '引用'}先「{data[file_key]}」が投稿されていません（{status}）"


def publish_item(queue, base, name):
    data = queue.items[name]["data"]
    fields = {"text": str(data["text"]).strip()}
    reply_id, wait = resolve_ref(queue, data, "reply_to_id", "reply_to_file")
    if wait:
        return wait
    quote_id, wait = resolve_ref(queue, data, "quote_id", "quote_file")
    if wait:
        return wait
    if reply_id:
        if data.get("type") == "返信" and reply_id in set(STATE.get("answered", [])):
            return f"返信先 {reply_id} にはもう返信しています（二重返信を防ぐため止めました）"
        fields["reply_to_id"] = reply_id
    if quote_id:
        fields["quote_post_id"] = quote_id
    if data.get("topic"):
        fields["topic_tag"] = str(data["topic"])
    if data.get("image"):
        fields.update(media_type="IMAGE", image_url=publish_image(queue.drive, queue.folder_files, str(data["image"])))
    else:
        fields["media_type"] = "TEXT"

    # 二重投稿を防ぐため、出す直前に「投稿中」と書いておく
    data.update(status="投稿中", attempts=int(data.get("attempts") or 0) + 1, error="")
    queue.save(name)
    last_error = ""
    for retry in range(2):  # その場で1回だけやり直す
        try:
            post_id = threads_publish(base, fields)
            data.update(status="投稿済み", post_id=post_id, posted_at=now_iso(), error="")
            queue.save(name)
            if data.get("type") == "返信" and reply_id:
                STATE["answered"] = (STATE.get("answered", []) + [reply_id])[-500:]
            print(f"投稿しました: {name} → {post_id}")
            return ""
        except requests.HTTPError as e:
            last_error = threads_error(e)
        except Exception as e:
            last_error = f"{type(e).__name__}: {str(e)[:160]}"
        print(f"投稿エラー: {name}（{last_error}）")
        if retry == 0:
            time.sleep(30)
    data.update(status="投稿待ち", error=last_error)
    queue.save(name)
    if data["attempts"] >= MAX_ATTEMPTS:
        fail(queue, name, f"{MAX_ATTEMPTS}回失敗しました: {last_error}")
    return "失敗"


def recover_in_progress(queue, name):
    """前の回が「投稿中」のまま止まった投稿。同じ本文がThreadsにあれば投稿済みとして取り戻し、無ければ二重投稿を避けて失敗にする"""
    data = queue.items[name]["data"]
    text = str(data.get("text") or "").strip()
    try:
        posts = threads_get("me/threads", {"fields": "id,text,timestamp", "limit": 25}).get("data", [])
        replies = threads_get("me/replies", {"fields": "id,text,timestamp", "limit": 25}).get("data", []) if data.get(
            "reply_to_id") or data.get("reply_to_file") else []
    except requests.HTTPError as e:
        print(f"投稿中の確認エラー: {threads_error(e)}")
        return
    hit = next((p for p in posts + replies if (p.get("text") or "").strip() == text), None)
    if hit:
        data.update(status="投稿済み", post_id=hit["id"], posted_at=hit.get("timestamp", now_iso()), error="")
        queue.save(name)
        print(f"投稿中のまま止まっていた「{name}」を投稿済みに戻しました（{hit['id']}）")
    else:
        fail(queue, name, "前の回が投稿の途中で止まり、投稿されたか確認できませんでした。二重投稿を避けるため止めています")


def delete_item(queue, name):
    data = queue.items[name]["data"]
    target = data.get("target_file", "")
    post_id, status = queue.post_id_of(target)
    if status != "投稿済み" or not post_id:
        return fail(queue, name, f"削除する「{target}」が投稿済みではありません（{status}）")
    try:
        res = requests.delete(f"{GRAPH}/{post_id}", params={"access_token": THREADS_ACCESS_TOKEN}, timeout=30)
        res.raise_for_status()
    except requests.HTTPError as e:
        return fail(queue, name, f"削除できませんでした（{threads_error(e)}）。アプリから消してください")
    queue.items[target]["data"].update(status="削除済み", deleted_at=now_iso())
    queue.save(target)
    data.update(status="完了", posted_at=now_iso(), error="")
    queue.save(name)
    notify(f"「{target}」の投稿を削除しました。")


def run_queue(queue):
    for f, reason in queue.bad:
        key = f"bad:{f['id']}:{f.get('modifiedTime', '')}"
        if key not in STATE.setdefault("notified", []):
            STATE["notified"].append(key)
            notify(f"「{f['name']}」を読めませんでした（{reason}）。JSONの形を確認してください。")

    base = None
    # 同じ時刻なら、返信・引用（1コメなど）は元の投稿のあとに回す。同じ回で元の投稿IDを使って出せる
    order = sorted(queue.items, key=lambda n: (
        str(queue.items[n]["data"].get("scheduled_at", "")),
        any(queue.items[n]["data"].get(k) for k in ("reply_to_file", "quote_file"))))
    for name in order:
        data = queue.items[name]["data"]
        status = data.get("status", "")
        if status == "投稿中":
            recover_in_progress(queue, name)
            continue
        if status != "投稿待ち":
            continue
        try:
            at = parse_time(data.get("scheduled_at", ""))
        except ValueError:
            fail(queue, name, "scheduled_at の日時が読めません（例: 2026-12-22T20:00:00+09:00）")
            continue
        if at > datetime.now(JST):
            continue
        if datetime.now(JST) - at > GIVE_UP_AFTER:
            fail(queue, name, f"予定時刻 {at:%m/%d %H:%M} から3時間以上過ぎました")
            continue
        problem = validate(data)
        if problem:
            fail(queue, name, problem)
            continue
        if data["type"] == "削除":
            delete_item(queue, name)
            continue
        try:
            base = base or threads_base()
            result = publish_item(queue, base, name)
        except ValueError as e:  # 画像が無いなど、やり直しても直らない問題
            fail(queue, name, str(e))
            continue
        except Exception as e:  # 画像の準備やThreadsへの接続の失敗。次の回にやり直す
            reason = threads_error(e) if isinstance(e, requests.HTTPError) else f"{type(e).__name__}: {str(e)[:160]}"
            data.update(attempts=int(data.get("attempts") or 0) + 1, error=reason)
            queue.save(name)
            if data["attempts"] >= MAX_ATTEMPTS:
                fail(queue, name, f"{MAX_ATTEMPTS}回失敗しました: {reason}")
            continue
        if result and result not in ("待つ", "失敗"):
            fail(queue, name, result)
        elif result == "":
            time.sleep(5)


# ---------- 返信の検知（毎回） ----------

def is_question(text):
    """質問らしい返信か（？で判定する簡易なもの）"""
    return "?" in text or "？" in text


def detect_replies(queue):
    """投稿後7日以内の投稿（返信・1コメ以外）に付いた返信を毎回読み、replies_text を更新する。
    自分の返信は除き、自分が返信済みのものには answered: true を付ける。新しい返信があればまとめてDiscordに知らせる"""
    try:
        me = threads_get("me", {"fields": "username"}).get("username", "")
    except requests.HTTPError as e:
        print(f"返信の検知: 自分のユーザー名が取れません（{threads_error(e)}）")
        return
    answered = set(STATE.get("answered", []))
    new_total, new_questions = 0, 0
    for name, item in queue.items.items():
        data = item["data"]
        if data.get("status") != "投稿済み" or not data.get("post_id") or data.get("type") in ("削除", "返信", "テスト"):
            continue
        if data.get("reply_to_id") or data.get("reply_to_file"):
            continue  # 1コメなどの返信は、元の投稿の会話にまとめて入る
        try:
            posted = parse_time(data.get("posted_at", ""))
        except ValueError:
            continue
        if datetime.now(JST) - posted > timedelta(days=INSIGHT_DAYS, hours=12):
            continue
        try:
            conv = threads_get(f"{data['post_id']}/conversation",
                               {"fields": "id,text,username,timestamp,replied_to", "limit": 100}).get("data", [])
        except requests.HTTPError as e:
            print(f"返信の取得エラー {name}: {threads_error(e)}")
            continue
        mine_to = {str((c.get("replied_to") or {}).get("id", "")) for c in conv if c.get("username") == me}
        old_ids = {r.get("id") for r in data.get("replies_text", [])}
        rows = []
        for c in conv:
            if c.get("username") == me:
                continue
            rid = str(c.get("id", ""))
            text = c.get("text") or ""
            rows.append({"id": rid, "username": c.get("username", ""), "text": text, "timestamp": c.get("timestamp", ""),
                         "replied_to": str((c.get("replied_to") or {}).get("id", "")),
                         "question": is_question(text), "answered": rid in mine_to or rid in answered})
            if rid not in old_ids:
                new_total += 1
                new_questions += is_question(text)
        if rows != data.get("replies_text"):
            data["replies_text"] = rows
            data["replies_updated_at"] = now_iso()
            queue.save(name)
    if new_total:
        notify(f"新しい返信が{new_total}件（うち質問らしいもの{new_questions}件）。投稿ファイルの replies_text に入れました。")


# ---------- 1日1回の作業 ----------

def update_insights(queue):
    for name, item in queue.items.items():
        data = item["data"]
        if data.get("status") != "投稿済み" or not data.get("post_id") or data.get("type") in ("削除",):
            continue
        try:
            posted = parse_time(data.get("posted_at", ""))
        except ValueError:
            continue
        if datetime.now(JST) - posted > timedelta(days=INSIGHT_DAYS, hours=12):
            continue
        if str(data.get("insights", {}).get("updated_at", ""))[:10] == TODAY:
            continue
        pid = data["post_id"]
        try:
            m = {d["name"]: d["values"][0]["value"] for d in threads_get(
                f"{pid}/insights", {"metric": "views,likes,replies,reposts,quotes,shares"}).get("data", [])}
        except requests.HTTPError as e:
            print(f"insights エラー {name}: {threads_error(e)}")
            continue
        data["insights"] = {"updated_at": now_iso(), **{k: m.get(k, 0) for k in
                                                       ("views", "likes", "replies", "reposts", "quotes", "shares")}}
        queue.save(name)
        print(f"insights を書き足しました: {name}")


def price_summary():
    with open(PRODUCTS_PATH, encoding="utf-8") as f:
        products = json.load(f)
    rows = []
    for pid, p in products.items():
        prices = [(r.get("t", ""), r.get("price")) for r in p.get("records", []) if r.get("price")]
        if not prices:
            continue
        cur = prices[-1][1]
        prev = [x for _, x in prices[:-1]]
        rows.append({
            "id": pid,
            "product_name": p.get("product_name") or p.get("item_name", ""),
            "category": p.get("category", ""),
            "staple": bool(p.get("staple")),  # 定番枠（型番で選んだ、毎日価格を記録する商品）
            "price": cur,
            "point": (p.get("records") or [{}])[-1].get("point"),
            "min_price": min(x for _, x in prices),
            "max_price": max(x for _, x in prices),
            # 記録上の最安・最高を付けた日（同じ値が何度もあれば最初と最後の日）
            "min_price_first_date": next(t for t, x in prices if x == min(y for _, y in prices))[:10],
            "min_price_last_date": next(t for t, x in reversed(prices) if x == min(y for _, y in prices))[:10],
            "max_price_last_date": next(t for t, x in reversed(prices) if x == max(y for _, y in prices))[:10],
            "record_low": bool(prev) and cur <= min(prev) and cur < max(prev),  # サイトの「当サイト記録で最安」と同じ判定
            "drop_from_previous": max(prev[-1] - cur, 0) if prev else 0,
            "records_since": prices[0][0],
            "record_count": len(prices),
            "last_record": prices[-1][0],
            "review_average": p.get("review_average"),
            "review_count": p.get("review_count"),
            "url": f"{SITE_URL}item/{pid}.html",
        })
    rows.sort(key=lambda r: r["last_record"], reverse=True)
    return {"updated_at": now_iso(),
            "note": "dealsの価格記録の要約。最安・最高は記録を始めた日（records_since）からの値で、過去すべての最安ではありません。"
                    "record_low はサイトの「当サイト記録で最安」と同じ判定です。"
                    "staple が true の商品は定番枠（型番で選んで毎日価格を記録している商品）です。",
            "products": rows}


def check_low_queue(queue):
    if not QUEUE_START or TODAY < QUEUE_START:
        return
    times = []
    for item in queue.items.values():
        d = item["data"]
        if d.get("status") == "投稿待ち" and d.get("type") != "削除":
            try:
                times.append(parse_time(d.get("scheduled_at", "")))
            except ValueError:
                pass
    last = max(times) if times else None
    if not last or last - datetime.now(JST) < LOW_QUEUE:
        when = f"{last:%m/%d %H:%M}の分まで" if last else "1本も"
        notify(f"予約が残り少なくなっています（{when}しかありません）。スペースで次の分の承認をお願いします。")


def daily(drive, queue):
    if STATE.get("daily_date") == TODAY or NOW.hour < DAILY_HOUR:
        return
    print("1日1回の作業をします")
    if THREADS_ACCESS_TOKEN:
        update_insights(queue)
    if PRICE_FILE_ID and os.path.exists(PRODUCTS_PATH):
        try:
            drive.write_json(PRICE_FILE_ID, price_summary())
            print("価格履歴の要約を書きました")
        except Exception as e:
            print(f"価格履歴の要約エラー: {type(e).__name__}: {str(e)[:160]}")
    check_low_queue(queue)
    STATE["daily_date"] = TODAY


STATE = {}


def main():
    global STATE
    missing = [k for k, v in (("GOOGLE_SA_JSON", GOOGLE_SA_JSON), ("QUEUE_FOLDER_ID", QUEUE_FOLDER_ID),
                              ("STATUS_FILE_ID", STATUS_FILE_ID)) if not v]
    if missing:
        print(f"{', '.join(missing)} が未設定のためスキップします。")
        return
    drive = Drive(GOOGLE_SA_JSON)
    try:
        STATE = json.loads(drive.read(STATUS_FILE_ID).decode("utf-8-sig"))
    except Exception as e:
        print(f"_status.json が読めません（{type(e).__name__}）。新しく書き直します。")
        STATE = {}
    queue = Queue(drive)
    print(f"投稿ファイル {len(queue.items)}件（読めないファイル {len(queue.bad)}件）")
    if THREADS_ACCESS_TOKEN:
        run_queue(queue)
        try:
            detect_replies(queue)
        except Exception as e:
            print(f"返信の検知エラー: {type(e).__name__}: {str(e)[:160]}")
    else:
        print("THREADS_ACCESS_TOKEN が未設定のため投稿はしません。")
    daily(drive, queue)
    STATE["note"] = "Threads投稿ジョブの状態。ジョブが自動で書き換えます。手で編集しないでください。"
    STATE["last_checked"] = now_iso()
    STATE["notified"] = STATE.get("notified", [])[-50:]
    drive.write_json(STATUS_FILE_ID, STATE)
    print("完了しました")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        notify(f"投稿ジョブが止まりました（{type(e).__name__}: {str(e)[:160]}）。")
        raise
