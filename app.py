"""StreetEasy NYC Rentals Scraper — dataframe-first Streamlit 1.69.0 app."""

import hashlib
import pandas as pd
import streamlit as st
from constants import (
    AREA_IDS,
    DEFAULT_AMENITIES,
    DEFAULT_PRESET_IDS,
    NEIGHBORHOODS,
    RENTAL_AMENITIES,
    STYLE_PATH,
)
from scraper import build_rental_search_url, scrape_rentals

st.set_page_config(page_title="StreetEasy NYC Rentals", layout="wide")

if STYLE_PATH.exists():
    st.html(f"<style>{STYLE_PATH.read_text(encoding='utf-8')}</style>")

st.title("🏙️ StreetEasy NYC Rentals Scraper")
st.caption("Rental search & triage table powered by ScrapingBee")

st.session_state.setdefault("api_calls", 0)
st.session_state.setdefault("api_credits", 0)
st.session_state.setdefault("rentals_df", pd.DataFrame())
st.session_state.setdefault("triage_df", pd.DataFrame())

if st.session_state.api_calls > 0:
    m1, m2, m3, m4 = st.columns([2, 1, 1, 1])
    m2.metric("API Calls", st.session_state.api_calls)
    m3.metric("Credits Used", st.session_state.api_credits)
    if m4.button("Reset Counters", size="small"):
        st.session_state.api_calls = 0
        st.session_state.api_credits = 0
        st.rerun()

with st.sidebar:
    st.header("Rental Filters")
    api_key = st.secrets.get("scraperbee", "")
    if not api_key:
        st.error("Missing `scraperbee` key in Streamlit Cloud Secrets.")

    st.divider()

    use_preset = st.checkbox("Use Preset Neighborhoods", value=False)
    if use_preset:
        id_to_name = {v: k for k, v in AREA_IDS.items()}
        selected_neighborhoods = [id_to_name[i] for i in DEFAULT_PRESET_IDS if i in id_to_name]
        st.caption(f"Preset: {', '.join(selected_neighborhoods)}")
    else:
        selected_neighborhoods = st.multiselect(
            "Neighborhoods (empty = all)",
            NEIGHBORHOODS,
        )

    c_min, c_max = st.columns(2)
    min_rent = c_min.number_input("Min Rent ($)", min_value=0, value=0, step=100)
    max_rent = c_max.number_input("Max Rent ($)", min_value=0, value=2850, step=100)

    b_min, b_max = st.columns(2)
    min_beds = b_min.selectbox("Min Beds", [None, 0, 1, 2, 3, 4], format_func=lambda v: "Any" if v is None else ("Studio" if v == 0 else str(v)))
    max_beds = b_max.selectbox("Max Beds", [None, 0, 1, 2, 3, 4], format_func=lambda v: "Any" if v is None else ("Studio" if v == 0 else str(v)))

    min_sqft = st.number_input("Min Sq Ft (0 = any)", min_value=0, value=0, step=50)

    selected_amenities = st.multiselect(
        "Amenities",
        options=list(RENTAL_AMENITIES.keys()),
        default=DEFAULT_AMENITIES,
        format_func=lambda k: RENTAL_AMENITIES[k],
    )

    sort_by = st.selectbox(
        "Sort By",
        ["listed_desc", "price_asc", "price_desc"],
        format_func=lambda s: {
            "listed_desc": "Newest Listed",
            "price_asc": "Rent: Low to High",
            "price_desc": "Rent: High to Low",
        }[s],
    )
    max_pages = st.number_input("Max Pages", min_value=1, max_value=20, value=3, step=1)
    scrape_details = st.checkbox("Fetch detail pages", value=False)
    render_js_details = False
    if scrape_details:
        with st.expander("Advanced"):
            render_js_details = st.checkbox(
                "Render JS for details (5 credits/listing)",
                value=False,
                help="Fallback only if StreetEasy serves a bot-check or client-rendered page without JS.",
            )

    search_clicked = st.button("🔍 Search Rentals", type="primary", size="medium", use_container_width=True)

search_url = build_rental_search_url(
    max_rent=max_rent,
    min_rent=min_rent,
    neighborhoods=selected_neighborhoods,
    amenities=selected_amenities,
    min_beds=min_beds,
    max_beds=max_beds,
    min_sqft=min_sqft,
    sort_by=sort_by,
)

if search_clicked:
    if not api_key:
        st.error("Please enter your ScrapingBee API key in the sidebar.")
    else:
        key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]
        start_calls = st.session_state.api_calls
        start_credits = st.session_state.api_credits

        def record_credits(used):
            st.session_state.api_calls += 1
            st.session_state.api_credits += used

        with st.spinner("Scraping StreetEasy rentals...", show_time=True):
            rows = scrape_rentals(
                url=search_url,
                api_key=api_key,
                key_hash=key_hash,
                max_pages=int(max_pages),
                scrape_details=scrape_details,
                render_js_details=render_js_details,
                on_credits=record_credits,
            )

        df = pd.DataFrame(rows)
        if not df.empty:
            df["rent_per_sqft"] = (df["rent"] / df["sqft"]).where(df["sqft"] > 0).round(2)
            df["active_amenities"] = ", ".join(RENTAL_AMENITIES[a] for a in selected_amenities) if selected_amenities else ""
            st.session_state.rentals_df = df

            triage = df[["url", "address", "neighborhood", "rent", "beds", "baths", "no_fee"]].copy()
            triage["status"] = "New"
            triage["notes"] = ""
            st.session_state.triage_df = triage

        st.success(f"Found {len(rows)} rental listings.")
        u1, u2 = st.columns(2)
        u1.metric("Calls This Search", st.session_state.api_calls - start_calls)
        u2.metric("Credits This Search", st.session_state.api_credits - start_credits)

df = st.session_state.rentals_df
if not df.empty:
    f1, f2, f3 = st.columns([2, 1, 1])
    only_no_fee = f1.checkbox("No-fee only (client filter)")
    min_table_rent = f2.number_input("Table Max Rent", min_value=0, value=int(max_rent or 0), step=100)
    query_text = f3.text_input("Filter address/area", placeholder="e.g. Gramercy")

    filtered = df.copy()
    if only_no_fee and "no_fee" in filtered.columns:
        filtered = filtered[filtered["no_fee"] == True]
    if min_table_rent > 0 and "rent" in filtered.columns:
        filtered = filtered[filtered["rent"].fillna(0) <= min_table_rent]
    if query_text.strip():
        q = query_text.strip().lower()
        mask = (
            filtered["address"].fillna("").str.lower().str.contains(q)
            | filtered["neighborhood"].fillna("").str.lower().str.contains(q)
        )
        filtered = filtered[mask]

    tab_grid, tab_triage = st.tabs(["📋 Listings Dataframe", "✍️ Shortlist & Notes"])

    with tab_grid:
        event = st.dataframe(
            filtered,
            use_container_width=True,
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            column_config={
                "url": st.column_config.LinkColumn("Listing"),
                "address": "Address",
                "neighborhood": "Neighborhood",
                "rent": st.column_config.NumberColumn("Rent / mo", format="$%d"),
                "beds": st.column_config.NumberColumn("Beds", format="%.1f"),
                "baths": st.column_config.NumberColumn("Baths", format="%.1f"),
                "sqft": st.column_config.NumberColumn("Sq Ft", format="%d"),
                "rent_per_sqft": st.column_config.NumberColumn("$/Sq Ft", format="$%.2f"),
                "no_fee": st.column_config.CheckboxColumn("No Fee"),
                "available_date": "Available",
                "listing_date": st.column_config.DateColumn("Listed"),
                "days_on_market": st.column_config.NumberColumn("DOM", format="%d d"),
                "application_fee": st.column_config.NumberColumn("App Fee", format="$%d"),
                "security_deposit": st.column_config.NumberColumn("Security Deposit", format="$%d"),
                "move_in_fees_other": st.column_config.NumberColumn("Other Move-in Fees", format="$%d"),
                "active_amenities": "Query Amenities",
            },
        )
        selected_rows = event.selection.rows if event and event.selection else []
        if selected_rows:
            row = filtered.iloc[selected_rows[0]]
            st.info(
                f"**{row.get('address') or 'Listing'}** — "
                f"${row['rent']:,.0f}/mo • {row.get('neighborhood') or 'N/A'} • "
                f"{row.get('url') or 'No URL'}"
                if pd.notna(row.get("rent"))
                else f"**{row.get('address') or 'Listing'}** — {row.get('url') or 'No URL'}"
            )

        st.download_button(
            "📥 Download Filtered CSV",
            data=filtered.to_csv(index=False),
            file_name="streeteasy_rentals.csv",
            mime="text/csv",
            size="small",
        )

    with tab_triage:
        edited = st.data_editor(
            st.session_state.triage_df,
            use_container_width=True,
            hide_index=True,
            num_rows="fixed",
            disabled=["url", "address", "neighborhood", "rent", "beds", "baths", "no_fee"],
            column_config={
                "url": st.column_config.LinkColumn("Listing"),
                "rent": st.column_config.NumberColumn("Rent / mo", format="$%d"),
                "status": st.column_config.SelectboxColumn(
                    "Status",
                    options=["New", "Tour", "Applied", "Maybe", "Skip"],
                ),
                "notes": st.column_config.TextColumn("Notes", width="large"),
            },
        )
        st.session_state.triage_df = edited
        st.download_button(
            "📥 Download Shortlist CSV",
            data=edited.to_csv(index=False),
            file_name="streeteasy_rentals_shortlist.csv",
            mime="text/csv",
            size="small",
        )
else:
    st.info("Configure your rental filters in the sidebar and click **Search Rentals**.")

st.markdown(f"**Generated URL:** [Open on StreetEasy]({search_url})")
