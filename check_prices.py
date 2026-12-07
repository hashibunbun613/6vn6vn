"""1月の東京/大阪 → ソウル往復航空券をチェックし、破格ならメールで通知する。

価格データ: Travelpayouts (Aviasales) Data API
  - 無料。実際のユーザー検索から集めた最安値のキャッシュなので、
    リアルタイムの在庫・価格とはズレることがある。
通知: SMTP (Gmail のアプリパスワード想定)

環境変数:
  TRAVELPAYOUTS_TOKEN  必須
  SMTP_USER / SMTP_PASSWORD / MAIL_TO  通知に必須
  SMTP_HOST (既定 smtp.gmail.com) / SMTP_PORT (既定 465)
  DRY_RUN=1  メールを送らず内容を表示するだけ
  MOCK_RESPONSE=path.json  APIの代わりにファイルを読む(テスト用)
"""

import json
import os
import smtplib
import statistics
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from email.mime.text import MIMEText
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
HISTORY_PATH = ROOT / "data" / "history.json"
API_URL = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
ORIGIN_NAMES = {"TYO": "東京", "OSA": "大阪"}
AIRPORT_NAMES = {
    "NRT": "成田", "HND": "羽田", "KIX": "関西", "ITM": "伊丹", "UKB": "神戸",
    "ICN": "仁川", "GMP": "金浦",
}
HISTORY_KEEP = 400  # 出発地ごとに保持する観測数(6時間おきで約100日分)


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def fetch_offers(cfg, origin, token):
    mock = os.environ.get("MOCK_RESPONSE")
    if mock:
        body = json.loads(Path(mock).read_text(encoding="utf-8"))
        return [o for o in body.get("data", []) if o.get("origin") == origin]

    params = {
        "origin": origin,
        "destination": cfg["destination"],
        "departure_at": cfg["departure_month"],
        "one_way": "false",
        "direct": str(cfg.get("direct_only", False)).lower(),
        "currency": "jpy",
        "sorting": "price",
        "limit": cfg.get("results_per_origin", 30),
        "market": "jp",
        "token": token,
    }
    if cfg.get("return_month"):
        params["return_at"] = cfg["return_month"]
    url = f"{API_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if not body.get("success", False):
        raise RuntimeError(f"API error for {origin}: {body}")
    return body.get("data", [])


def offer_key(o):
    return "|".join(str(o.get(k)) for k in (
        "origin_airport", "destination_airport", "departure_at",
        "return_at", "airline", "price"))


def fmt_dt(s):
    try:
        d = datetime.fromisoformat(s)
        return f"{d:%m/%d}({'月火水木金土日'[d.weekday()]}) {d:%H:%M}"
    except (TypeError, ValueError):
        return str(s)


def describe(o):
    o_ap = o.get("origin_airport", "")
    d_ap = o.get("destination_airport", "")
    stops = o.get("transfers", 0)
    stop_txt = "直行" if stops == 0 else f"乗継{stops}回"
    link = o.get("link")
    url = f"https://www.aviasales.com{link}" if link else "(リンクなし)"
    return (
        f"¥{o['price']:,}  {AIRPORT_NAMES.get(o_ap, o_ap)}({o_ap}) → "
        f"{AIRPORT_NAMES.get(d_ap, d_ap)}({d_ap})  {o.get('airline', '')}\n"
        f"  行き {fmt_dt(o.get('departure_at'))} / 帰り {fmt_dt(o.get('return_at'))}"
        f"  {stop_txt}\n  {url}"
    )


def send_mail(subject, text):
    if os.environ.get("DRY_RUN") == "1":
        print(f"--- DRY_RUN: メール未送信 ---\n件名: {subject}\n\n{text}")
        return
    user = os.environ["SMTP_USER"]
    msg = MIMEText(text, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = os.environ["MAIL_TO"]
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    with smtplib.SMTP_SSL(host, port, timeout=30) as s:
        s.login(user, os.environ["SMTP_PASSWORD"])
        s.send_message(msg)
    print(f"メール送信: {subject}")


def main():
    cfg = load_json(CONFIG_PATH, None)
    year, month = map(int, cfg["departure_month"].split("-"))
    if date.today() > date(year, month, 28):
        print("対象月の出発期間がほぼ終わったので何もしません。")
        return 0

    token = os.environ.get("TRAVELPAYOUTS_TOKEN", "")
    if not token and not os.environ.get("MOCK_RESPONSE"):
        print("TRAVELPAYOUTS_TOKEN が設定されていません。", file=sys.stderr)
        return 1

    history = load_json(HISTORY_PATH, {"observations": {}, "notified": []})
    notified = set(history.get("notified", []))
    now = datetime.now(timezone.utc).isoformat(timespec="minutes")
    max_price = cfg.get("max_price_jpy")
    ratio = cfg.get("drop_ratio")
    min_hist = cfg.get("min_history_for_ratio", 8)

    sections = []
    best_hit = None
    for origin in cfg["origins"]:
        offers = sorted(fetch_offers(cfg, origin, token), key=lambda o: o["price"])
        obs = history["observations"].setdefault(origin, [])
        past = [p["min_price"] for p in obs]
        median = statistics.median(past) if len(past) >= min_hist else None

        name = ORIGIN_NAMES.get(origin, origin)
        if not offers:
            print(f"{name}: 結果なし")
            continue
        cheapest = offers[0]["price"]
        med_txt = f"¥{median:,.0f}" if median else f"記録中({len(past)}/{min_hist})"
        print(f"{name}: 最安 ¥{cheapest:,}  相場(中央値) {med_txt}")
        obs.append({"at": now, "min_price": cheapest})
        del obs[:-HISTORY_KEEP]

        hits = []
        for o in offers:
            reasons = []
            if max_price and o["price"] <= max_price:
                reasons.append(f"上限¥{max_price:,}以下")
            if median and ratio and o["price"] <= median * ratio:
                reasons.append(f"相場より{(1 - o['price'] / median) * 100:.0f}%安い")
            if reasons and offer_key(o) not in notified:
                hits.append((o, reasons))
        if hits:
            lines = [f"■ {name}発 (相場 {med_txt})"]
            best_hit = min(best_hit or hits[0][0]["price"], hits[0][0]["price"])
            for o, reasons in hits[:5]:
                lines.append(f"[{' / '.join(reasons)}]\n{describe(o)}")
                notified.add(offer_key(o))
            sections.append("\n\n".join(lines))

    if sections:
        subject = (f"✈ ソウル行き 往復¥{best_hit:,}〜 の破格チケット発見"
                   f" ({cfg['departure_month']})")
        body = (
            "\n\n".join(sections)
            + "\n\n※ 価格は検索キャッシュ由来のため、予約サイトで最新価格を確認してください。"
        )
        send_mail(subject, body)
    else:
        print("条件に合う新しい破格チケットはありませんでした。")

    history["notified"] = sorted(notified)[-2000:]
    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    HISTORY_PATH.write_text(
        json.dumps(history, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
