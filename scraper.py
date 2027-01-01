"""ScrapingBee request helpers, rental URL builder, and listing parsers."""

from datetime import datetime
import json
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


def _extract_next_f_payload(html):
    """Decode concatenated Next.js App Router self.__next_f.push payload strings."""
    if not html or "self.__next_f.push" not in html:
        return ""
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"((?:\\.|[^"\\])*)"\]\)', html)
    decoded = []
    for chunk in chunks:
        try:
            decoded.append(json.loads(f'"{chunk}"'))
        except (json.JSONDecodeError, ValueError):
            continue
    return "".join(decoded)


def _parse_balanced_json(text, start_idx):
    """Parse a single balanced JSON object starting at text[start_idx]."""
    if start_idx < 0 or start_idx >= len(text) or text[start_idx] != "{":
        return None
    depth = 0
    in_str = False
    esc = False
    for idx in range(start_idx, len(text)):
        ch = text[idx]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start_idx : idx + 1])
                    except (json.JSONDecodeError, ValueError):
                        return None
    return None


def _parse_move_in_fees(move_in_fees):
    """Split StreetEasy pricing.moveInFees into numeric fee buckets."""
    app_fee = None
    sec_deposit = None
    other_fees = None
    if not isinstance(move_in_fees, list):
        return app_fee, sec_deposit, other_fees

    for fee in move_in_fees:
        if not isinstance(fee, dict):
            continue
        calc = fee.get("calculation") or {}
        amount = calc.get("feeQuantifier")
        if not isinstance(amount, (int, float)) or isinstance(amount, bool):
            continue

        fee_type = str(fee.get("type") or "").upper()
        fee_group = str(fee.get("group") or "").upper()
        if fee_type == "APPLICATION_FEE" or fee_group == "APPLICATION":
            app_fee = (app_fee or 0) + amount
        elif fee_type == "SECURITY_DEPOSIT" or fee_group == "SECURITY_DEPOSIT":
            sec_deposit = (sec_deposit or 0) + amount
        else:
            other_fees = (other_fees or 0) + amount

    return app_fee, sec_deposit, other_fees


def _extract_rsc_detail_listing(rsc_text):
    """Extract the primary listing JSON object from a detail page RSC payload."""
    if not rsc_text:
        return None
    for match in re.finditer(r'"listing"\s*:\s*\{', rsc_text):
        obj = _parse_balanced_json(rsc_text, match.end() - 1)
        if isinstance(obj, dict) and (
            "daysOnMarket" in obj or "onMarketAt" in obj or "pricing" in obj
        ):
            return obj
    return None


def _extract_rsc_search_listings(rsc_text):
    """Extract search result listing dicts from a search page RSC payload."""
    if not rsc_text:
        return []
    results = []
    seen_ids = set()
    for match in re.finditer(r'"availableAt"\s*:', rsc_text):
        pos = rsc_text.rfind("{", 0, match.start())
        while pos != -1:
            obj = _parse_balanced_json(rsc_text, pos)
            if isinstance(obj, dict) and "availableAt" in obj:
                if "urlPath" in obj and "price" in obj and "street" in obj:
                    lid = obj.get("id") or obj.get("urlPath")
                    if lid not in seen_ids:
                        seen_ids.add(lid)
                        results.append(obj)
                    break
                # Inner dict didn't have outer listing keys; keep walking outward.
            pos = rsc_text.rfind("{", 0, pos)
    return results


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
        json_match = re.search(r'\\?"(?:daysOnMarket|days_on_market)\\?"\s*:\s*(\d+)', html)
        if json_match:
            return int(json_match.group(1))

    return None


def _extract_listing_date_from_html(soup, text):
    """Extract the most recent listing date from DOM price history or text."""
    ph_table = soup.find(attrs={"data-testid": "priceHistoryTable"})
    if ph_table:
        for tr in ph_table.find_all("tr"):
            row_text = tr.get_text(" ", strip=True)
            if re.search(r"\blisted\b", row_text, re.I):
                date_match = re.search(r"\b(\d{1,2}/\d{1,2}/\d{4})\b", row_text)
                if date_match:
                    parsed = _parse_date(date_match.group(1))
                    if parsed:
                        return parsed

    for pattern in (
        r"Listed\s*:?\s*(\d{1,2}/\d{1,2}/\d{4})",
        r"(\d{1,2}/\d{1,2}/\d{4})\s+(?:\$[\d,]+\s+)?Listed\b",
    ):
        match = re.search(pattern, text, re.I)
        if match:
            parsed = _parse_date(match.group(1))
            if parsed:
                return parsed
    return None


def parse_rental_details(html):
    """Extract rental-specific fields from an individual listing page."""
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)
    details = {}

    rsc_text = _extract_next_f_payload(html)
    rsc_listing = _extract_rsc_detail_listing(rsc_text)
    if rsc_listing:
        dom_val = rsc_listing.get("daysOnMarket")
        if isinstance(dom_val, int) and not isinstance(dom_val, bool):
            details["days_on_market"] = dom_val

        on_market_at = rsc_listing.get("onMarketAt")
        if isinstance(on_market_at, str):
            parsed = _parse_date(on_market_at)
            if parsed:
                details["listing_date"] = parsed

        available_at = rsc_listing.get("availableAt")
        if isinstance(available_at, str) and available_at.strip():
            details["available_date"] = available_at.strip()

        prop_details = rsc_listing.get("propertyDetails") or {}
        living_area = prop_details.get("livingAreaSize")
        if isinstance(living_area, (int, float)) and not isinstance(living_area, bool):
            sqft_val = int(living_area)
            if 150 <= sqft_val <= 10000:
                details["sqft"] = sqft_val

        pricing = rsc_listing.get("pricing") or {}
        app_fee, sec_deposit, other_fees = _parse_move_in_fees(pricing.get("moveInFees"))
        if app_fee is not None:
            details["application_fee"] = app_fee
        if sec_deposit is not None:
            details["security_deposit"] = sec_deposit
        if other_fees is not None:
            details["move_in_fees_other"] = other_fees

    if "listing_date" not in details:
        parsed_date = _extract_listing_date_from_html(soup, text)
        if parsed_date:
            details["listing_date"] = parsed_date

    available_match = re.search(
        r"Available\s*(?:on|from)?\s*:?\s*(now|immediately|\d{1,2}/\d{1,2}/\d{4}|[A-Z][a-z]+\s+\d{1,2},\s+\d{4})",
        text,
        re.I,
    )
    if available_match:
        raw_avail = available_match.group(1).strip()
        if raw_avail.lower() in {"now", "immediately"}:
            details["available_date"] = f"Available {raw_avail.lower()}"
        elif "available_date" not in details:
            details["available_date"] = raw_avail

    if "days_on_market" not in details:
        days_on_market = _extract_days_on_market(soup, text, html=html)
        if days_on_market is not None:
            details["days_on_market"] = days_on_market

    if "sqft" not in details:
        sqft_match = re.search(r"(\d[\d,]*)\s*(?:sq\.?\s*ft|sqft|SF)\b", text, re.I)
        if sqft_match:
            sqft_val = _extract_int(sqft_match.group(1))
            if sqft_val and 150 <= sqft_val <= 10000:
                details["sqft"] = sqft_val

    details["no_fee"] = bool(re.search(r"\bno[\s-]?fee\b", text, re.I))
    return details


def _normalize_search_url(raw_url):
    """Normalize a listing URL path to a full StreetEasy URL without query params."""
    if not raw_url:
        return None
    full = f"https://streeteasy.com{raw_url}" if raw_url.startswith("/") else raw_url
    return full.split("?", 1)[0]


def _extract_dom_no_fee_urls(soup):
    """Collect normalized listing URLs whose search card text mentions 'no fee'."""
    no_fee_urls = set()
    cards = (
        soup.find_all(attrs={"data-testid": "listing-card"})
        or soup.find_all("div", class_=re.compile(r"listingCard", re.I))
        or soup.find_all("article", class_=re.compile(r"listing|card", re.I))
    )
    for card in cards:
        if not re.search(r"\bno[\s-]?fee\b", card.get_text(" ", strip=True), re.I):
            continue
        link = (
            card.find("a", href=re.compile(r"/(rental|building)/"))
            or card.find("a", href=True)
        )
        norm = _normalize_search_url(link.get("href") if link else None)
        if norm:
            no_fee_urls.add(norm)
    return no_fee_urls


def parse_rental_search_page(html):
    """Parse rental listing cards from a StreetEasy search results page."""
    soup = BeautifulSoup(html, "html.parser")
    no_fee_urls = _extract_dom_no_fee_urls(soup)
    rows = []

    rsc_text = _extract_next_f_payload(html)
    rsc_listings = _extract_rsc_search_listings(rsc_text)
    if rsc_listings:
        for obj in rsc_listings:
            raw_url = obj.get("urlPath")
            full_url = (
                f"https://streeteasy.com{raw_url}"
                if isinstance(raw_url, str) and raw_url.startswith("/")
                else raw_url
            )
            norm_url = _normalize_search_url(full_url)

            street = (obj.get("street") or "").strip()
            unit = (obj.get("displayUnit") or obj.get("unit") or "").strip()
            address = f"{street} {unit}".strip() or None

            full_baths = obj.get("fullBathroomCount")
            half_baths = obj.get("halfBathroomCount")
            baths = None
            if full_baths is not None or half_baths is not None:
                baths = float(full_baths or 0) + 0.5 * float(half_baths or 0)

            beds_raw = obj.get("bedroomCount")
            beds = float(beds_raw) if isinstance(beds_raw, (int, float)) and not isinstance(beds_raw, bool) else None

            living_area = obj.get("livingAreaSize")
            sqft = int(living_area) if isinstance(living_area, (int, float)) and living_area > 0 else None

            price_raw = obj.get("price")
            rent = int(price_raw) if isinstance(price_raw, (int, float)) and not isinstance(price_raw, bool) else None

            avail_raw = obj.get("availableAt")
            available_date = avail_raw.strip() if isinstance(avail_raw, str) and avail_raw.strip() else None

            rows.append(
                {
                    "address": address,
                    "neighborhood": obj.get("areaName") or None,
                    "rent": rent,
                    "beds": beds,
                    "baths": baths,
                    "sqft": sqft,
                    "no_fee": bool(norm_url and norm_url in no_fee_urls),
                    "available_date": available_date,
                    "listing_date": None,
                    "days_on_market": None,
                    "application_fee": None,
                    "security_deposit": None,
                    "move_in_fees_other": None,
                    "url": full_url,
                }
            )
        return rows

    cards = (
        soup.find_all(attrs={"data-testid": "listing-card"})
        or soup.find_all("div", class_=re.compile(r"listingCard", re.I))
        or soup.find_all("article", class_=re.compile(r"listing|card", re.I))
    )
    for card in cards:
        link = (
            card.find("a", href=re.compile(r"/(rental|building)/"))
            or card.find("a", href=True)
        )
        href = link.get("href") if link else None
        full_url = f"https://streeteasy.com{href}" if href and href.startswith("/") else href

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

        rows.append(
            {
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
                "application_fee": None,
                "security_deposit": None,
                "move_in_fees_other": None,
                "url": full_url,
            }
        )
    return rows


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

        page_rows = parse_rental_search_page(html)
        if not page_rows:
            break

        page_count = 0
        for row in page_rows:
            full_url = row.get("url")
            norm_url = _normalize_search_url(full_url)
            if norm_url and norm_url in seen_urls:
                continue
            if row.get("url") or row.get("address"):
                if norm_url:
                    seen_urls.add(norm_url)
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
                if item.get("days_on_market") == 0 and item.get("listing_date") is None:
                    item["listing_date"] = datetime.now().replace(
                        hour=0, minute=0, second=0, microsecond=0
                    )
                elif item.get("listing_date") and item.get("days_on_market") is None:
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
                f"{title_hint} Try enabling **Advanced → Render JS for details** if StreetEasy served a bot-check or client-rendered page."
            )

    return listings