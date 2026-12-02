import csv
import datetime as dt
import io
import json
import os
import re
import socket
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor

TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()
SEEN_FILE = "seen_domains.txt"

# Comma-separated Google Alert RSS/Atom feed URLs (optional)
GOOGLE_ALERT_RSS_URLS = [
    u.strip()
    for u in os.environ.get("GOOGLE_ALERT_RSS_URLS", "").split(",")
    if u.strip()
]

# Comma-separated daily/recent NRD list URLs (.txt, .csv, or .zip)
NRD_FEED_URLS = [
    u.strip()
    for u in os.environ.get("NRD_FEED_URLS", "").split(",")
    if u.strip()
]

# Optional comma-separated keywords to pre-filter NRD lists (empty = all target TLDs)
NRD_KEYWORDS = [
    k.strip().lower()
    for k in os.environ.get(
        "NRD_KEYWORDS",
        "shop,store,wear,skin,glow,home,pet,fit,brew,coffee,tea,beauty,craft,studio,co",
    ).split(",")
    if k.strip()
]

MAX_LEADS_PER_RUN = int(os.environ.get("MAX_LEADS_PER_RUN", "100"))
MAX_CANDIDATES_PER_RUN = int(os.environ.get("MAX_CANDIDATES_PER_RUN", "1500"))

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
MULTI_PART_TLDS = (".co.uk",)
TARGET_CURRENCIES = ("$", "USD", "CAD", "GBP", "£", "EUR", "€", "AUD", "NZD")


def load_seen():
    if not os.path.exists(SEEN_FILE):
        return set()
    with open(SEEN_FILE, "r", encoding="utf-8") as f:
        return set(line.strip().lower() for line in f if line.strip())


def save_seen(seen):
    recent = sorted(seen)[-25000:]
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(recent) + "\n")


def to_root_domain(raw_name):
    host = raw_name.strip().lower().lstrip("*.")
    host = host.split("/")[0].split(":")[0].strip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host or host.endswith(".myshopify.com") or not re.match(r"^[a-z0-9.-]+$", host):
        return None

    parts = [p for p in host.split(".") if p]
    if len(parts) < 2:
        return None

    for mp_tld in MULTI_PART_TLDS:
        mp_parts = mp_tld.lstrip(".").split(".")
        if len(parts) >= len(mp_parts) + 1 and parts[-len(mp_parts):] == mp_parts:
            root = f"{parts[-len(mp_parts) - 1]}.{mp_tld.lstrip('.')}"
            return root if root.endswith(TARGET_TLDS) else None

    root = f"{parts[-2]}.{parts[-1]}"
    return root if root.endswith(TARGET_TLDS) else None


def fetch_bytes_with_retry(url, timeout=35, retries=2):
    headers = {"User-Agent": "Mozilla/5.0"}
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as e:
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
            else:
                print(f"Query warning for {url}: {e}")
    return None


def fetch_text_with_retry(url, timeout=35, retries=2):
    raw = fetch_bytes_with_retry(url, timeout=timeout, retries=retries)
    return raw.decode("utf-8", errors="ignore") if raw else None


def unwrap_alert_url(raw_url):
    parsed = urllib.parse.urlparse(raw_url.strip())
    if parsed.netloc.endswith("google.com") and parsed.path == "/url":
        qs = urllib.parse.parse_qs(parsed.query)
        target = (qs.get("url") or qs.get("q") or [""])[0]
        if target:
            return urllib.parse.unquote(target)
    return raw_url


def fetch_from_google_alert_rss():
    found = set()
    if not GOOGLE_ALERT_RSS_URLS:
        return found

    domain_regex = re.compile(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)+\b", re.IGNORECASE)
    for feed_url in GOOGLE_ALERT_RSS_URLS:
        xml_text = fetch_text_with_retry(feed_url, timeout=25, retries=1)
        if not xml_text:
            continue
        try:
            root_el = ET.fromstring(xml_text)
        except ET.ParseError:
            continue

        for elem in root_el.iter():
            tag = elem.tag.split("}")[-1].lower()
            if tag in ("link", "title", "description", "summary", "content"):
                href = elem.attrib.get("href", "")
                if href.startswith("http"):
                    unwrapped = unwrap_alert_url(urllib.parse.unquote(href))
                    parsed_host = urllib.parse.urlparse(unwrapped).hostname or ""
                    dom = to_root_domain(parsed_host)
                    if dom:
                        found.add(dom)

                if elem.text:
                    text = urllib.parse.unquote(elem.text)
                    if tag == "link" and text.startswith("http"):
                        unwrapped = unwrap_alert_url(text)
                        parsed_host = urllib.parse.urlparse(unwrapped).hostname or ""
                        dom = to_root_domain(parsed_host)
                        if dom:
                            found.add(dom)
                    for match in domain_regex.findall(text):
                        dom = to_root_domain(match)
                        if dom:
                            found.add(dom)
    return found


def _extract_domains_from_text(text):
    found = set()
    for line in text.splitlines():
        token = line.strip().split(",")[0].split(";")[0].strip().strip('"').strip("'")
        if not token or token.lower() in ("domain", "domain_name", "domains"):
            continue
        dom = to_root_domain(token)
        if not dom:
            continue
        if NRD_KEYWORDS and not any(kw in dom for kw in NRD_KEYWORDS):
            continue
        found.add(dom)
    return found


def fetch_from_nrd_feeds():
    found = set()
    if not NRD_FEED_URLS:
        return found

    for feed_url in NRD_FEED_URLS:
        raw_bytes = fetch_bytes_with_retry(feed_url, timeout=45, retries=1)
        if not raw_bytes:
            continue

        if feed_url.lower().endswith(".zip") or raw_bytes[:2] == b"PK":
            try:
                with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                    for name in zf.namelist():
                        if name.lower().endswith((".txt", ".csv")):
                            content = zf.read(name).decode("utf-8", errors="ignore")
                            found |= _extract_domains_from_text(content)
            except Exception as e:
                print(f"ZIP read warning for {feed_url}: {e}")
        else:
            found |= _extract_domains_from_text(raw_bytes.decode("utf-8", errors="ignore"))
    return found


def fetch_candidate_domains():
    candidates = set()
    candidates |= fetch_from_google_alert_rss()
    candidates |= fetch_from_nrd_feeds()
    return list(candidates)


def resolves_dns(domain):
    try:
        socket.gethostbyname(domain)
        return True
    except Exception:
        return False


def inspect_store(domain):
    root_domain = to_root_domain(domain)
    if not root_domain or not resolves_dns(root_domain):
        return None

    try:
        req = urllib.request.Request(
            f"https://{root_domain}",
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
            title = re.sub(r"\s+", " ", title_match.group(1)).strip() if title_match else root_domain

            return {
                "domain": f"https://{root_domain}",
                "title": title[:80],
                "currency_signal": currency_found,
                "found_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            }
    except Exception:
        return None


def send_telegram_csv(rows):
    if not rows:
        print("No new verified stores found in this batch.")
        return

    buf = io.StringIO()
    writer = csv.DictWriter(
        buf,
        fieldnames=["domain", "title", "currency_signal", "found_at_utc"],
    )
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
    raw_candidates = fetch_candidate_domains()
    candidates = []
    seen_batch = set()
    for c in raw_candidates:
        root = to_root_domain(c)
        if root and root not in seen and root not in seen_batch:
            seen_batch.add(root)
            candidates.append(root)
            if len(candidates) >= MAX_CANDIDATES_PER_RUN:
                break

    print(f"Checking {len(candidates)} unseen candidate domains...")

    verified = []
    with ThreadPoolExecutor(max_workers=25) as pool:
        for result in pool.map(inspect_store, candidates):
            if result:
                verified.append(result)
                if len(verified) >= MAX_LEADS_PER_RUN:
                    break

    for d in candidates:
        seen.add(d)
    save_seen(seen)

    send_telegram_csv(verified)


if __name__ == "__main__":
    main()
