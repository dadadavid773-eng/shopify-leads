import csv
import io
import json
import os
import re
import socket
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()
SEEN_FILE = "seen_domains.txt"

TARGET_TLDS = (
    ".com",
    ".ca",
    ".co.uk",
    ".uk",
    ".ie",
    ".nl",
    ".de",
    ".fr",
    ".eu",
    ".au",
    ".nz",
    ".store",
    ".shop",
)
TARGET_CURRENCIES = ("$", "USD", "CAD", "GBP", "£", "EUR", "€", "AUD", "NZD")

SEED_KEYWORDS = [
    "skincare", "glow", "atelier", "studio", "boutique", "cozy", "vibe", "craft",
    "wellness", "haven", "sol", "ember", "havenly", "nest", "thread", "bloom",
    "peak", "wave", "pure", "urban", "terra", "nova", "luxe", "kith",
]


def load_seen():
    if not os.path.exists(SEEN_FILE):
        return set()
    with open(SEEN_FILE, "r", encoding="utf-8") as f:
        return set(line.strip().lower() for line in f if line.strip())


def save_seen(seen):
    recent = sorted(seen)[-25000:]
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(recent) + "\n")


def normalize_domain(raw_name):
    domain = raw_name.strip().lower().lstrip("*.")
    if (
        domain
        and not domain.endswith(".myshopify.com")
        and not domain.startswith("www.")
        and domain.count(".") in (1, 2)
        and domain.endswith(TARGET_TLDS)
        and re.match(r"^[a-z0-9.-]+$", domain)
    ):
        return domain
    return None


def fetch_json_with_retry(url, timeout=50, retries=2):
    headers = {"User-Agent": "Mozilla/5.0"}
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception as e:
            if attempt < retries:
                time.sleep(3 * (attempt + 1))
            else:
                print(f"Query warning for {url}: {e}")
    return None


def fetch_from_crtsh():
    queries = [
        "https://crt.sh/?q=%.myshopify.com&output=json",
        "https://crt.sh/?q=%.store&output=json",
        "https://crt.sh/?q=%.shop&output=json",
    ]
    found = set()
    for url in queries:
        data = fetch_json_with_retry(url, timeout=50, retries=2)
        if not isinstance(data, list):
            continue
        for entry in data[:3500]:
            for raw_name in str(entry.get("name_value", "")).splitlines():
                dom = normalize_domain(raw_name)
                if dom:
                    found.add(dom)
    return found


def fetch_from_ctlogs_fallback():
    found = set()
    for q in ("*.store", "*.shop"):
        url = f"https://ctlogs.dev/search?q={urllib.parse.quote(q)}&output=json"
        data = fetch_json_with_retry(url, timeout=30, retries=1)
        if isinstance(data, list):
            for entry in data[:2500]:
                for key in ("name_value", "domain", "common_name"):
                    val = entry.get(key)
                    if isinstance(val, str):
                        for line in val.splitlines():
                            dom = normalize_domain(line)
                            if dom:
                                found.add(dom)
    return found


def generate_seed_candidates():
    seeds = set()
    for kw in SEED_KEYWORDS:
        for tld in (".com", ".store", ".shop", ".co.uk", ".ca"):
            seeds.add(f"{kw}{tld}")
            seeds.add(f"get{kw}{tld}")
            seeds.add(f"shop{kw}{tld}")
    return seeds


def fetch_candidate_domains():
    candidates = fetch_from_crtsh()
    if len(candidates) < 50:
        print("crt.sh returned few/no candidates; trying ctlogs.dev fallback...")
        candidates |= fetch_from_ctlogs_fallback()
    if len(candidates) < 25:
        print("CT endpoints limited; adding seed/keyword domain candidates...")
        candidates |= generate_seed_candidates()
    return list(candidates)


def resolves_dns(domain):
    try:
        socket.gethostbyname(domain)
        return True
    except Exception:
        return False


def inspect_store(domain):
    if not resolves_dns(domain):
        return None
    try:
        req = urllib.request.Request(
            f"https://{domain}",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            final_url = resp.geturl().lower()
            if "/password" in final_url or resp.status != 200:
                return None
            html = resp.read(150000).decode("utf-8", errors="ignore")
            lower_html = html.lower()

            shopify_signals = (
                "cdn.shopify.com",
                "shopify-section",
                "shopify.theme",
                "myshopify.com",
                "shopify",
            )
            if not any(sig in lower_html for sig in shopify_signals):
                return None

            is_english = bool(re.search(r'<html[^>]+lang=["\']en', lower_html)) or any(
                w in lower_html for w in ("add to cart", "free shipping", "contact us", "shop now")
            )
            if not is_english:
                return None

            currency_found = next((c for c in TARGET_CURRENCIES if c in html), "USD/$")
            title_match = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
            title = re.sub(r"\s+", " ", title_match.group(1)).strip() if title_match else domain

            return {
                "domain": f"https://{domain}",
                "title": title[:80],
                "currency_signal": currency_found,
            }
    except Exception:
        return None


def send_telegram_csv(rows):
    if not rows:
        print("No new verified stores found in this batch.")
        return

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=["domain", "title", "currency_signal"])
    writer.writeheader()
    writer.writerows(rows)
    csv_bytes = buf.getvalue().encode("utf-8")

    boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="chat_id"\r\n\r\n{CHAT_ID}\r\n'
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="caption"\r\n\r\n'
        f"New Verified English Shopify Stores ({len(rows)} leads)\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="document"; filename="shopify_leads.csv"\r\n'
        f"Content-Type: text/csv\r\n\r\n"
    ).encode("utf-8") + csv_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TOKEN}/sendDocument",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        print("Telegram response:", resp.read().decode("utf-8"))


def main():
    seen = load_seen()
    candidates = [d for d in fetch_candidate_domains() if d not in seen]
    print(f"Checking {len(candidates)} unseen candidate domains...")

    verified = []
    with ThreadPoolExecutor(max_workers=30) as pool:
        for result in pool.map(inspect_store, candidates[:2500]):
            if result:
                verified.append(result)
                if len(verified) >= 500:
                    break

    for d in candidates[:2500]:
        seen.add(d)
    save_seen(seen)

    send_telegram_csv(verified)


if __name__ == "__main__":
    main()
