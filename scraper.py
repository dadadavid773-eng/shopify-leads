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
from concurrent.futures import ThreadPoolExecutor

TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()
SEEN_FILE = "seen_domains.txt"

# Comma-separated Google Alert RSS feed URLs (optional)
GOOGLE_ALERT_RSS_URLS = [
    u.strip()
    for u in os.environ.get("GOOGLE_ALERT_RSS_URLS", "").split(",")
    if u.strip()
]

# Maximum domain registration age in days (set to 0 to disable age filtering)
MAX_DOMAIN_AGE_DAYS = int(os.environ.get("MAX_DOMAIN_AGE_DAYS", "40"))
MAX_LEADS_PER_RUN = int(os.environ.get("MAX_LEADS_PER_RUN", "500"))
MAX_CANDIDATES_PER_RUN = int(os.environ.get("MAX_CANDIDATES_PER_RUN", "2500"))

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
HIGH_TRUST_TLDS = (".com", ".co.uk", ".ca", ".au", ".store", ".shop")
TARGET_CURRENCIES = ("$", "USD", "CAD", "GBP", "£", "EUR", "€", "AUD", "NZD")

BRAND_WORDS_A = [
    "sol", "aura", "kith", "haven", "ember", "nest", "bloom", "peak",
    "wave", "pure", "terra", "nova", "luxe", "glow", "velvet", "cove",
    "crest", "dune", "moss", "sage", "fable", "mercer", "atelier", "studio",
]

BRAND_WORDS_B = [
    "lab", "co", "club", "goods", "supply", "works", "craft", "house",
    "collective", "market", "roast", "brew", "care", "skin", "wear", "home",
]

SEED_TLDS = (".com", ".store", ".shop", ".co.uk", ".ca", ".au")


def load_seen():
    if not os.path.exists(SEEN_FILE):
        return set()
    with open(SEEN_FILE, "r", encoding="utf-8") as f:
        return set(line.strip().lower() for line in f if line.strip())


def save_seen(seen):
    recent = sorted(seen)[-30000:]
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
    if not root.endswith(TARGET_TLDS):
        return None

    sld = parts[-2]
    if 3 <= len(sld) <= 28 and "--" not in sld and not sld.isdigit():
        return root
    return None


def fetch_text_with_retry(url, timeout=30, retries=1):
    headers = {"User-Agent": "Mozilla/5.0"}
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="ignore")
        except Exception as e:
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
            else:
                print(f"Query warning for {url}: {e}")
    return None


def fetch_json_with_retry(url, timeout=30, retries=1):
    raw = fetch_text_with_retry(url, timeout=timeout, retries=retries)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception as e:
        print(f"JSON parse warning for {url}: {e}")
        return None


def fetch_from_crtsh():
    queries = [
        "https://crt.sh/?q=%.myshopify.com&output=json",
        "https://crt.sh/?q=%.store&output=json",
        "https://crt.sh/?q=%.shop&output=json",
    ]
    found = set()
    for url in queries:
        data = fetch_json_with_retry(url, timeout=35, retries=1)
        if not isinstance(data, list):
            continue
        for entry in data[:4000]:
            for raw_name in str(entry.get("name_value", "")).splitlines():
                dom = to_root_domain(raw_name)
                if dom:
                    found.add(dom)
    return found


def fetch_from_certspotter():
    found = set()
    for domain_root in ("store", "shop"):
        url = (
            f"https://api.certspotter.com/v1/issuances"
            f"?domain={urllib.parse.quote(domain_root)}&include_subdomains=true&expand=dns_names"
        )
        data = fetch_json_with_retry(url, timeout=25, retries=1)
        if isinstance(data, list):
            for entry in data[:3000]:
                for raw_name in entry.get("dns_names") or []:
                    dom = to_root_domain(str(raw_name))
                    if dom:
                        found.add(dom)
    return found


def fetch_from_ctlogs_fallback():
    found = set()
    for q in ("*.store", "*.shop", "*.com"):
        url = f"https://ctlogs.dev/search?q={urllib.parse.quote(q)}&output=json"
        data = fetch_json_with_retry(url, timeout=25, retries=1)
        if isinstance(data, list):
            for entry in data[:3000]:
                for key in ("name_value", "domain", "common_name"):
                    val = entry.get(key)
                    if isinstance(val, str):
                        for line in val.splitlines():
                            dom = to_root_domain(line)
                            if dom:
                                found.add(dom)
    return found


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
            if tag in ("link", "title", "description", "summary", "content") and elem.text:
                text = elem.text
                if tag == "link" and text.startswith("http"):
                    parsed_host = urllib.parse.urlparse(text).hostname or ""
                    dom = to_root_domain(parsed_host)
                    if dom:
                        found.add(dom)
                for match in domain_regex.findall(text):
                    dom = to_root_domain(match)
                    if dom:
                        found.add(dom)
    return found


def generate_brand_candidates():
    seeds = set()
    for a in BRAND_WORDS_A:
        for b in BRAND_WORDS_B:
            if a == b:
                continue
            combo = f"{a}{b}"
            if len(combo) > 24:
                continue
            for tld in SEED_TLDS:
                seeds.add(f"{combo}{tld}")
    return seeds


def fetch_candidate_domains():
    candidates = fetch_from_crtsh()
    candidates |= fetch_from_google_alert_rss()
    if len(candidates) < 200:
        print("Expanding candidates via certspotter.com...")
        candidates |= fetch_from_certspotter()
    if len(candidates) < 200:
        print("Expanding candidates via ctlogs.dev...")
        candidates |= fetch_from_ctlogs_fallback()
    if len(candidates) < 350:
        print("Adding curated brand-style domain candidates...")
        candidates |= generate_brand_candidates()
    return list(candidates)


def parse_rdap_registration_date(data):
    if not isinstance(data, dict):
        return None
    for event in data.get("events") or []:
        if not isinstance(event, dict):
            continue
        action = str(event.get("eventAction", "")).lower()
        date_str = str(event.get("eventDate", "")).strip()
        if action in ("registration", "creation") and date_str:
            clean = date_str.replace("Z", "+00:00")
            try:
                parsed = dt.datetime.fromisoformat(clean)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=dt.timezone.utc)
                return parsed.astimezone(dt.timezone.utc)
            except ValueError:
                try:
                    return dt.datetime.strptime(date_str[:10], "%Y-%m-%d").replace(
                        tzinfo=dt.timezone.utc
                    )
                except ValueError:
                    continue
    return None


def get_domain_age_days(domain):
    endpoints = [f"https://rdap.org/domain/{urllib.parse.quote(domain)}"]
    if domain.endswith(".com") or domain.endswith(".net"):
        endpoints.insert(
            0, f"https://rdap.verisign.com/com/v1/domain/{urllib.parse.quote(domain)}"
        )

    for url in endpoints:
        data = fetch_json_with_retry(url, timeout=8, retries=0)
        reg_dt = parse_rdap_registration_date(data)
        if reg_dt:
            now = dt.datetime.now(dt.timezone.utc)
            return max(0, (now - reg_dt).days)
    return None


def resolves_dns(domain):
    try:
        socket.gethostbyname(domain)
        return True
    except Exception:
        return False


def compute_lead_score(domain, lower_html, has_currency, age_days):
    score = 50
    if domain.endswith(HIGH_TRUST_TLDS):
        score += 10
    if "cdn.shopify.com" in lower_html and "shopify-section" in lower_html:
        score += 15
    if any(k in lower_html for k in ("add to cart", "checkout", "shop now")):
        score += 10
    if has_currency:
        score += 5
    if isinstance(age_days, int):
        score += 10
    return min(score, 100)


def inspect_store(domain):
    root_domain = to_root_domain(domain)
    if not root_domain or not resolves_dns(root_domain):
        return None

    age_days = None
    if MAX_DOMAIN_AGE_DAYS > 0:
        age_days = get_domain_age_days(root_domain)
        if age_days is not None and age_days > MAX_DOMAIN_AGE_DAYS:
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

            html = resp.read(200000).decode("utf-8", errors="ignore")
            lower_html = html.lower()

            shopify_signals = (
                "cdn.shopify.com",
                "shopify-section",
                "shopify.theme",
                "myshopify.com",
            )
            if not any(sig in lower_html for sig in shopify_signals):
                return None

            if any(p in lower_html for p in ("coming soon", "under construction", "domain for sale")):
                return None

            is_english = bool(re.search(r'<html[^>]+lang=["\']en', lower_html)) or any(
                w in lower_html
                for w in ("add to cart", "free shipping", "contact us", "shop now", "checkout", "cart")
            )
            if not is_english:
                return None

            matched_currency = next((c for c in TARGET_CURRENCIES if c in html), None)
            has_currency = matched_currency is not None
            currency_label = matched_currency if matched_currency else "USD/$"

            title_match = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
            title = re.sub(r"\s+", " ", title_match.group(1)).strip() if title_match else root_domain

            score = compute_lead_score(root_domain, lower_html, has_currency, age_days)

            return {
                "domain": f"https://{root_domain}",
                "title": title[:80],
                "currency_signal": currency_label,
                "domain_age_days": age_days if age_days is not None else "unknown",
                "lead_score": score,
                "found_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            }
    except Exception:
        return None


def send_telegram_csv(rows):
    if not rows:
        print("No new verified stores found in this batch.")
        return

    rows_sorted = sorted(rows, key=lambda r: r["lead_score"], reverse=True)

    buf = io.StringIO()
    writer = csv.DictWriter(
        buf,
        fieldnames=[
            "domain",
            "title",
            "currency_signal",
            "domain_age_days",
            "lead_score",
            "found_at_utc",
        ],
    )
    writer.writeheader()
    writer.writerows(rows_sorted)
    csv_bytes = buf.getvalue().encode("utf-8")

    boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="chat_id"\r\n\r\n{CHAT_ID}\r\n'
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="caption"\r\n\r\n'
        f"Top Verified English Shopify Leads ({len(rows_sorted)} stores, max {MAX_DOMAIN_AGE_DAYS}d age)\r\n"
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
    normalized_candidates = []
    seen_batch = set()
    for c in raw_candidates:
        root = to_root_domain(c)
        if root and root not in seen and root not in seen_batch:
            seen_batch.add(root)
            normalized_candidates.append(root)
            if len(normalized_candidates) >= MAX_CANDIDATES_PER_RUN:
                break

    print(
        f"Checking {len(normalized_candidates)} unseen root domains "
        f"(max age: {MAX_DOMAIN_AGE_DAYS} days, cap: {MAX_LEADS_PER_RUN})..."
    )

    verified = []
    with ThreadPoolExecutor(max_workers=20) as pool:
        for result in pool.map(inspect_store, normalized_candidates):
            if result:
                verified.append(result)
                if len(verified) >= MAX_LEADS_PER_RUN:
                    break

    for d in normalized_candidates:
        seen.add(d)
    save_seen(seen)

    send_telegram_csv(verified)


if __name__ == "__main__":
    main()
