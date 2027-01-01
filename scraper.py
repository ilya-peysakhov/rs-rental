"""ScrapingBee request helpers, rental URL builder, and listing parsers."""

from datetime import datetime, timedelta
import re
import time
from bs4 import BeautifulSoup
import requests
import streamlit as st
from constants import AREA_IDS


def get_area_ids(neighborhoods=None):
    """Convert neighborhood names to StreetEasy area IDs."""
    if neighborhoods:
        return [AREA_IDS[name] for name in neighborhoods if name in AREA_IDS]
    return list(AREA_IDS.values())


@st.cache_data(ttl="24hr")
def build_rental_search_url(
    max_rent=2850,
    min_rent=None,
    neighborhoods=None,
    amenities=None,
    min_beds=None,
    max_beds=None,
    min_sqft=None,
    sort_by="listed_desc",
):
    """Build a StreetEasy rental search URL using pipe-delimited filter tokens."""
    base_url = "https://streeteasy.com/for-rent/nyc"
    filters = []

    if min_rent and max_rent:
        filters.append(f"price:{int(min_rent)}-{int(max_rent)}")
    elif max_rent and max_rent > 0:
        filters.append(f"price:-{int(max_rent)}")
    elif min_rent and min_rent > 0:
        filters.append(f"price:{int(min_rent)}-")

    area_ids = get_area_ids(neighborhoods)
    if area_ids:
        filters.append(f"area:{','.join(map(str, area_ids))}")

    if amenities:
        clean_amenities = [a for a in amenities if a]
        if clean_amenities:
            filters.append(f"amenities:{','.join(clean_amenities)}")

    if min_beds is not None or max_beds is not None:
        lo = "" if min_beds is None else str(int(min_beds))
        hi = "" if max_beds is None else str(int(max_beds))
        filters.append(f"beds:{lo}-{hi}")

    if min_sqft and min_sqft > 0:
        filters.append(f"sqft>={int(min_sqft)}")

    url = f"{base_url}/{'|'.join(filters)}" if filters else base_url
    return f"{url}?sort_by={sort_by}"


def _sanitize_error(exc):
    """Strip ScrapingBee API keys from exception text before displaying in UI."""
    if isinstance(exc, requests.exceptions.HTTPError) and exc.response is not None:
        return f"HTTP {exc.response.status_code} ({exc.response.reason or 'error'})"
    return re.sub(r"(api_key=)[^&\s]+", r"\1[REDACTED]", str(exc))


def scrape_with_scrapingbee(url, api_key, render_js=False, max_retries=2):
    """Fetch a page through ScrapingBee and return (response, credits_used)."""
    credits = 5 if render_js else 1
    for attempt in range(max_retries + 1):
        try:
            response = requests.get(
                "https://app.scrapingbee.com/api/v1/",
                params={
                    "api_key": api_key,
                    "url": url,
                    "render_js": "true" if render_js else "false",
                    "premium_proxy": "false",
                    "country_code": "us",
                },
                timeout=90,
            )
            if response.status_code in {429, 500, 502, 503, 504} and attempt < max_retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            response.raise_for_status()
            return response, credits
        except requests.exceptions.HTTPError:
            raise
        except requests.exceptions.RequestException:
            if attempt < max_retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise


def _extract_int(text):
    if not text:
        return None
    match = re.search(r"\d[\d,]*", text.replace("/mo", "").replace("/month", ""))
    return int(match.group().replace(",", "")) if match else None


def _parse_date(date_str):
    if not date_str:
        return None
    for fmt in ("%m/%d/%Y", "%m-%d-%Y", "%Y-%m-%d", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(date_str.strip(), fmt)
        except ValueError:
            continue
    return None


@st.cache_data(ttl="24hr", show_spinner=False)
def _fetch_html_cached(url, api_key_hash, api_key, render_js=False):
    """Cache HTML by URL + hashed key so Streamlit rerun counters stay accurate."""
    _ = api_key_hash
    response, credits = scrape_with_scrapingbee(url, api_key, render_js=render_js)
    return response.text, credits


def _parse_days_text(raw_text):
    """Parse a days-on-market snippet like '20 days', '1 day', or 'Today'."""
    if not raw_text:
        return None
    normalized = raw_text.strip()
    if re.fullmatch(r"today|<\s*1\s*days?|less\s+than\s+(?:a|1)\s*day", normalized, re.I):
        return 0
    match = re.fullmatch(r"(\d[\d,]*)\s*days?", normalized, re.I)
    if match:
        return int(match.group(1).replace(",", ""))
    return None


def _extract_days_on_market(soup, text, html=""):
    """Extract days on market from StreetEasy detail page HTML."""
    spec_pattern = re.compile(r"RentalListingSpec_bodyWrapper", re.I)
    spec_elems = soup.find_all(class_=spec_pattern)

    fallback_val = None
    for elem in spec_elems:
        val = _parse_days_text(elem.get_text(" ", strip=True))
        if val is None:
            continue

        prev = elem.find_previous_sibling()
        prev_text = prev.get_text(" ", strip=True) if prev else ""
        parent = elem.parent
        parent_text = (
            parent.get_text(" ", strip=True)
            if parent and len(parent.find_all(class_=spec_pattern)) == 1
            else ""
        )
        if re.search(r"on\s+market", f"{prev_text} {parent_text}", re.I):
            return val
        if fallback_val is None:
            fallback_val = val

    if fallback_val is not None:
        return fallback_val

    for pattern in (
        r"days?\s+on\s+market\s*:?\s*(\d[\d,]*)(?:\s*days?)?",
        r"(\d[\d,]*)\s*days?\s+on\s+market",
    ):
        match = re.search(pattern, text, re.I)
        if match:
            return int(match.group(1).replace(",", ""))

    if re.search(r"days?\s+on\s+market\s*:?\s*(?:today|<\s*1\s*day)", text, re.I):
        return 0

    if html:
        json_match = re.search(r'"(?:daysOnMarket|days_on_market)"\s*:\s*(\d+)', html)
        if json_match:
            return int(json_match.group(1))

    return None


def parse_rental_details(html):
    """Extract rental-specific fields from an individual listing page."""
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)
    details = {}

    listed_match = re.search(r"Listed\s*:?\s*(\d{1,2}/\d{1,2}/\d{4})", text, re.I)
    if listed_match:
        parsed = _parse_date(listed_match.group(1))
        if parsed:
            details["listing_date"] = parsed

    available_match = re.search(
        r"Available\s*(?:on|from)?\s*:?\s*(now|immediately|\d{1,2}/\d{1,2}/\d{4}|[A-Z][a-z]+\s+\d{1,2},\s+\d{4})",
        text,
        re.I,
    )
    if available_match:
        raw_avail = available_match.group(1).strip()
        details["available_date"] = (
            f"Available {raw_avail.lower()}" if raw_avail.lower() in {"now", "immediately"} else raw_avail
        )

    days_on_market = _extract_days_on_market(soup, text, html=html)
    if days_on_market is not None:
        details["days_on_market"] = days_on_market

    sqft_match = re.search(r"(\d[\d,]*)\s*(?:sq\.?\s*ft|sqft|SF)\b", text, re.I)
    if sqft_match:
        sqft_val = _extract_int(sqft_match.group(1))
        if sqft_val and 150 <= sqft_val <= 10000:
            details["sqft"] = sqft_val

    details["no_fee"] = bool(re.search(r"\bno[\s-]?fee\b", text, re.I))
    return details


def scrape_rentals(
    url,
    api_key,
    key_hash,
    max_pages=5,
    scrape_details=False,
    render_js_details=False,
    on_credits=None,
):
    """Scrape rental search pages (and optional detail pages) via ScrapingBee."""
    listings = []
    seen_urls = set()

    for page_num in range(1, max_pages + 1):
        sep = "&" if "?" in url else "?"
        page_url = f"{url}{sep}page={page_num}"

        try:
            html, credits = _fetch_html_cached(page_url, key_hash, api_key, render_js=False)
            if on_credits:
                on_credits(credits)
        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "unknown"
            st.error(f"ScrapingBee HTTP error ({status}) on page {page_num}.")
            break
        except Exception as exc:
            st.error(f"Error fetching page {page_num}: {_sanitize_error(exc)}")
            break

        soup = BeautifulSoup(html, "html.parser")
        cards = (
            soup.find_all("div", class_=re.compile(r"listingCard", re.I))
            or soup.find_all("article", class_=re.compile(r"listing|card", re.I))
        )
        if not cards:
            break

        page_count = 0
        for card in cards:
            link = (
                card.find("a", href=re.compile(r"/(rental|building)/"))
                or card.find("a", href=True)
            )
            href = link.get("href") if link else None
            full_url = (
                f"https://streeteasy.com{href}" if href and href.startswith("/") else href
            )
            if full_url and full_url in seen_urls:
                continue

            card_text = card.get_text("|", strip=True)
            address_elem = card.find(["a", "h3", "h4", "h5", "address"], class_=re.compile(r"address|title", re.I))
            neighborhood_elem = card.find("p", class_=re.compile(r"title|neighborhood", re.I))
            price_elem = card.find(["span", "div"], class_=re.compile(r"price", re.I))

            beds_match = re.search(r"(studio|\d+(?:\.\d+)?)\s*(?:bed|br)\b", card_text, re.I)
            baths_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:bath|ba)\b", card_text, re.I)
            sqft_match = re.search(r"(\d[\d,]*)\s*(?:sq\.?\s*ft|sqft|SF)\b", card_text, re.I)

            beds_val = 0.0 if (beds_match and beds_match.group(1).lower() == "studio") else (
                float(beds_match.group(1)) if beds_match else None
            )
            baths_val = float(baths_match.group(1)) if baths_match else None

            neighborhood = None
            if neighborhood_elem:
                n_match = re.search(r"\bin\s+(.+)$", neighborhood_elem.get_text(" ", strip=True), re.I)
                neighborhood = n_match.group(1).strip() if n_match else neighborhood_elem.get_text(" ", strip=True)

            row = {
                "address": address_elem.get_text(strip=True) if address_elem else None,
                "neighborhood": neighborhood,
                "rent": _extract_int(price_elem.get_text(" ", strip=True)) if price_elem else _extract_int(card_text),
                "beds": beds_val,
                "baths": baths_val,
                "sqft": _extract_int(sqft_match.group(1)) if sqft_match else None,
                "no_fee": bool(re.search(r"\bno[\s-]?fee\b", card_text, re.I)),
                "available_date": None,
                "listing_date": None,
                "days_on_market": None,
                "url": full_url,
            }
            if row["url"] or row["address"]:
                if full_url:
                    seen_urls.add(full_url)
                listings.append(row)
                page_count += 1

        if page_count == 0 or page_num < max_pages:
            time.sleep(1)

    if scrape_details and listings:
        progress = st.progress(0, text=f"Fetching rental details for {len(listings)} listings...")
        detail_errors = 0
        first_error = None
        dom_found = 0
        sample_title = None
        for idx, item in enumerate(listings):
            if not item.get("url"):
                continue
            try:
                html, credits = _fetch_html_cached(
                    item["url"],
                    key_hash,
                    api_key,
                    render_js=render_js_details,
                )
                if on_credits:
                    on_credits(credits)
                if sample_title is None and html:
                    title_match = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
                    if title_match:
                        sample_title = re.sub(r"\s+", " ", title_match.group(1)).strip()[:120]
                details = parse_rental_details(html)
                for key, val in details.items():
                    if val is not None and (key != "no_fee" or val):
                        item[key] = val
                if item.get("listing_date") and item.get("days_on_market") is None:
                    item["days_on_market"] = max(0, (datetime.now() - item["listing_date"]).days)
                if item.get("days_on_market") is not None:
                    dom_found += 1
            except Exception as exc:
                detail_errors += 1
                if first_error is None:
                    first_error = f"{_sanitize_error(exc)} on {item['url']}"
            progress.progress((idx + 1) / len(listings), text=f"Fetching details: {idx + 1}/{len(listings)}")
            time.sleep(1)
        progress.empty()

        if detail_errors:
            st.warning(
                f"Failed to fetch detail pages for {detail_errors}/{len(listings)} listings. "
                f"First error: {first_error}"
            )
        elif dom_found == 0:
            title_hint = f" Sample page title: `{sample_title}`." if sample_title else ""
            st.warning(
                "Fetched detail pages, but found no Days on Market values."
                f"{title_hint} Try enabling **Render JS for details** if the page loads specs client-side."
            )

    return listings