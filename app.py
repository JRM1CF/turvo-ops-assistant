"""
Turvo Ops Assistant - Streamlit web app.

Tabs:
  - Ops Assistant : chat with the two-tool agent (live Turvo + warehouse)
  - Offer Manager : board of currently Tendered loads with carrier offers
                    logged against each one, plus lane history search

Run locally:   streamlit run app.py
Deployed on:   Streamlit Community Cloud (credentials go in its Secrets panel)
"""

import os
import re
import html
import streamlit as st

# Copy Streamlit Cloud secrets into environment variables so the rest of the
# code (which reads os.environ) works the same locally (.env) and deployed.
try:
    for key, value in st.secrets.items():
        if key not in os.environ and not hasattr(value, "keys"):
            os.environ[key] = str(value)
except Exception:
    pass

import pandas as pd
import json
import pydeck as pdk
import streamlit.components.v1 as components
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from turvo_client import TurvoClient, TurvoAuthError
from agent_query import build_system_prompt, run_agent_turn
import offer_db
import warehouse_db
import sync_warehouse

from pathlib import Path

LOGO_PATH = Path(__file__).parent / "assets" / "logo.png"
st.set_page_config(page_title="Offer Manager",
                   page_icon=str(LOGO_PATH) if LOGO_PATH.exists() else "🚚",
                   layout="wide")


# Header: full 1st Choice Freight logo on top, OFFER MANAGER underneath in Orbitron.
LOGO_FULL_PATH = Path(__file__).parent / "assets" / "logo_full.png"            # black lettering
LOGO_FULL_DARK_PATH = Path(__file__).parent / "assets" / "logo_full_dark.png"  # white lettering
TITLE_HTML = """
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Orbitron:wght@600&display=swap">
<div style="font-family:'Orbitron', sans-serif; font-weight:600; font-size:1.9rem; line-height:1.2;
            letter-spacing:0.08em; text-transform:uppercase; padding:0.1rem 0 0.2rem;">Offer Manager</div>
"""


def dark_theme():
    try:
        return st.context.theme.type == "dark"
    except Exception:
        return False


def render_header(right_side=None):
    """Full logo with the company name, OFFER MANAGER under it, and
    right_side() (if given) drawn on the far right."""
    left, right_col = st.columns([8, 2], vertical_alignment="center")
    with left:
        logo = LOGO_FULL_DARK_PATH if dark_theme() else LOGO_FULL_PATH
        if logo.exists():
            st.image(str(logo), width=380)
        elif LOGO_PATH.exists():
            st.image(str(LOGO_PATH), width=64)
        st.markdown(TITLE_HTML, unsafe_allow_html=True)
    if right_side:
        with right_col:
            right_side()

DISPLAY_TZ = ZoneInfo("America/Chicago")  # timezone for dates shown in lane history


# ---------------------------------------------------------------------------
# Shared-password gate
# ---------------------------------------------------------------------------
def check_password():
    def password_entered():
        if st.session_state.get("password") == os.environ.get("APP_PASSWORD", ""):
            st.session_state["password_correct"] = True
            del st.session_state["password"]
        else:
            st.session_state["password_correct"] = False

    if not os.environ.get("APP_PASSWORD"):
        st.error("APP_PASSWORD is not configured. Set it in Secrets before deploying.")
        st.stop()

    if st.session_state.get("password_correct"):
        return True

    st.text_input("Team password", type="password", on_change=password_entered, key="password")
    if "password_correct" in st.session_state and not st.session_state["password_correct"]:
        st.error("Incorrect password.")
    return False


def microsoft_login_configured():
    try:
        return "auth" in st.secrets
    except Exception:
        return False


def require_sign_in():
    """Microsoft sign-in once the [auth] settings exist; until then, the shared
    team password. Returns the signed-in person's name (None on the password)."""
    if not microsoft_login_configured():
        if not check_password():
            st.stop()
        return None, None

    if not st.user.is_logged_in:
        render_header()
        st.write("Sign in with your company Microsoft account to continue.")
        if st.button("Sign in with Microsoft", type="primary"):
            st.login("microsoft")
        st.stop()

    email = (st.user.get("email") or st.user.get("preferred_username") or "").lower()
    allowed_domain = os.environ.get("ALLOWED_EMAIL_DOMAIN", "").strip().lower()
    if allowed_domain and not email.endswith("@" + allowed_domain):
        st.error(f"{email or 'This account'} isn't allowed to use this app.")
        st.button("Sign out", on_click=st.logout)
        st.stop()
    return (st.user.get("name") or email or "Unknown user"), (email or None)


CURRENT_USER, CURRENT_EMAIL = require_sign_in()


@st.cache_resource
def get_turvo_client():
    client = TurvoClient()
    client._ensure_token()
    return client


@st.cache_resource
def get_system_prompt():
    return build_system_prompt()


@st.cache_resource
def init_databases():
    warehouse_db.init_schema()
    offer_db.init_schema()
    return True


def money(value):
    return "" if value is None else f"${float(value):,.0f}"


def pickup_label(dt, has_time=True):
    if dt is None:
        return "No pickup appt"
    today = pd.Timestamp.now(tz=dt.tzinfo).date()
    days = (dt.date() - today).days
    clock = dt.strftime("%I:%M %p").lstrip("0") if has_time else "(no time set)"
    if days == 0:
        return f"Pickup today {clock}"
    if days == 1:
        return f"Pickup tomorrow {clock}"
    if days < 0:
        return f"Pickup was {dt.strftime('%b %d')} {clock}"
    return f"Pickup {dt.strftime('%a %b %d')} {clock}"


# ---------------------------------------------------------------------------
# Offer Manager: tendered-load board
# ---------------------------------------------------------------------------
STOP_COLORS = {"pickup": [46, 160, 67], "delivery": [218, 54, 51]}
OTHER_STOP_COLOR = [70, 120, 220]


def stop_time_label(stop):
    dt = stop["appointment"]
    if dt is None:
        return "No appointment"
    if not stop["has_time"]:
        return dt.strftime("%a %b %d") + " (no time set)"
    return dt.strftime("%a %b %d, %I:%M %p %Z")


def render_stop_map(load):
    points = [s for s in load["stops"] if s["lat"] is not None and s["lon"] is not None]
    if not points:
        st.caption("Turvo has no map coordinates for this load's stops.")
        return

    data = []
    for i, s in enumerate(points, 1):
        place = f"{s['city']}, {s['state']}" if s["city"] else ""
        data.append({
            "lon": s["lon"], "lat": s["lat"],
            "color": STOP_COLORS.get(s["type"].lower(), OTHER_STOP_COLOR),
            "title": f"Stop {i}: {s['type']}" + (f" - {s['name']}" if s["name"] else ""),
            "where": ", ".join(p for p in [s["address"], place] if p),
            "when": stop_time_label(s),
        })

    layers = []
    if len(data) > 1:
        layers.append(pdk.Layer(
            "PathLayer",
            data=[{"path": [[d["lon"], d["lat"]] for d in data]}],
            get_path="path", get_color=[120, 120, 120], width_min_pixels=3,
        ))
    layers.append(pdk.Layer(
        "ScatterplotLayer", data=data, get_position="[lon, lat]",
        get_fill_color="color", get_line_color=[255, 255, 255],
        get_radius=8000, radius_min_pixels=7, radius_max_pixels=14,
        stroked=True, line_width_min_pixels=2, pickable=True,
    ))

    coords = [[d["lon"], d["lat"]] for d in data]
    if len(set(map(tuple, coords))) > 1:
        view = pdk.data_utils.compute_view(coords, view_proportion=1)
        view.zoom = max(min(view.zoom - 0.6, 11), 2)
    else:
        view = pdk.ViewState(longitude=coords[0][0], latitude=coords[0][1], zoom=9)

    st.pydeck_chart(
        pdk.Deck(layers=layers, initial_view_state=view,
                 tooltip={"html": "<b>{title}</b><br/>{where}<br/>{when}"}),
        height=320,
    )
    st.caption("Green = pickup, red = delivery. Hover a pin for details. "
               "The line connects stops in order; it isn't the road route.")


def offer_status(o):
    if o.get("no_capacity"):
        return "No capacity"
    if o.get("is_live", True):
        return "Live"
    who = o.get("status_changed_by")
    when = offer_db.time_ago(o["status_changed_at"]) if o.get("status_changed_at") else ""
    return "Dead" + (f" · {who}, {when}" if who else "")


def render_offer_table(load_id, offers, best):
    """Offer table where only the Live checkbox can be clicked. Unticking it
    marks the offer dead; ticking it again brings it back."""
    df = pd.DataFrame([{
        "id": o["id"],
        "": "Best" if o is best else "",
        "Live": bool(o.get("is_live", True)) and not o.get("no_capacity"),
        "Status": offer_status(o),
        "Logged": offer_db.time_ago(o["created_at"]),
        "MC#": f"MC: {o['mc_number']}",
        "Callback #": o.get("callback_number") or "",
        "Truck at": o["truck_location"] or "",
        "We offered": "" if o.get("no_capacity") else money(o["our_offer"]),
        "They asked": "No capacity" if o.get("no_capacity") else money(o["their_ask"]),
        "Logged by": o["logged_by"] or "",
        "Notes": o["notes"] or "",
    } for o in offers]).set_index("id")

    def style_row(row):
        if row[""] == "Best":
            return ["background-color: rgba(46, 160, 67, 0.20)"] * len(row)
        if row["Status"] != "Live":
            return ["color: #8b8b8b"] * len(row)
        return [""] * len(row)

    version = st.session_state.get(f"offers_editor_version_{load_id}", 0)
    key = f"offers_editor_{load_id}_{version}"
    st.data_editor(
        df.style.apply(style_row, axis=1),
        key=key,
        hide_index=True,
        width="stretch",
        disabled=[c for c in df.columns if c != "Live"],
        column_config={"Live": st.column_config.CheckboxColumn(
            "Live", help="Untick when the carrier's offer is no longer available.")},
        on_change=save_live_changes,
        args=(load_id, key, list(df.index), [bool(o.get("no_capacity")) for o in offers]),
    )


def save_live_changes(load_id, key, offer_ids, no_capacity_flags):
    """Runs the moment a Live box is clicked, before the page redraws."""
    edits = (st.session_state.get(key) or {}).get("edited_rows", {})
    for row, change in edits.items():
        row = int(row)
        if "Live" in change and not no_capacity_flags[row]:
            offer_db.set_offer_live(offer_ids[row], bool(change["Live"]), CURRENT_USER or "Unknown user")
    # fresh editor next time so it shows the saved status
    st.session_state[f"offers_editor_version_{load_id}"] = \
        st.session_state.get(f"offers_editor_version_{load_id}", 0) + 1
    st.session_state["open_load"] = load_id
    st.session_state["refresh_board"] = True   # redraw the whole board so the row counts update


def save_offer(load):
    """Runs the moment 'Log offer' is clicked, before the page redraws, so the
    new offer shows up in a single redraw instead of two."""
    lid = load["id"]
    ss = st.session_state
    no_capacity = ss.get(f"nocap_{lid}", False)
    mc = offer_db.clean_mc(ss.get(f"mc_{lid}", ""))
    loc = offer_db.format_city_state(ss.get(f"loc_{lid}", ""))
    our, ask = ss.get(f"our_{lid}"), ss.get(f"ask_{lid}")
    problems = []
    if not mc:
        problems.append("Enter the carrier's MC number.")
    if not no_capacity:
        if not loc:
            problems.append("Enter the truck location as City, ST (for example Toledo, OH).")
        if our is None or ask is None:
            problems.append("Enter both rates, or tick No capacity.")
    ss["open_load"] = lid
    ss["refresh_board"] = True   # redraw the whole board so the row counts update
    if problems:
        ss[f"offer_problems_{lid}"] = problems
        return
    offer_db.insert_offer(
        shipment_id=lid, custom_id=load["custom_id"],
        origin=load["origin"], destination=load["destination"],
        mc_number=mc, truck_location=loc, our_offer=our, their_ask=ask,
        notes=(ss.get(f"notes_{lid}") or "").strip() or None,
        logged_by=CURRENT_USER, no_capacity=no_capacity,
        callback_number=ss.get(f"cb_{lid}"),
    )


def render_offer_form(load):
    lid = load["id"]
    with st.form(key=f"offer_form_{lid}", clear_on_submit=True, border=False):
        a, b = st.columns(2)
        a.text_input("MC#", placeholder="123456", key=f"mc_{lid}")
        b.text_input("Truck location", placeholder="City, ST", key=f"loc_{lid}")
        c, d = st.columns(2)
        c.number_input("We offered ($)", min_value=0.0, step=25.0, value=None, key=f"our_{lid}")
        d.number_input("They asked ($)", min_value=0.0, step=25.0, value=None, key=f"ask_{lid}")
        e, f = st.columns([1, 2])
        e.text_input("Callback #", placeholder="(555) 123-4567", key=f"cb_{lid}")
        f.text_input("Notes (optional)", key=f"notes_{lid}")
        st.checkbox(
            "No capacity", key=f"nocap_{lid}",
            help="The carrier was offered this load but had no truck for it. "
                 "Only the MC# is needed; location and rates are ignored.")
        st.form_submit_button("Log offer", type="primary", on_click=save_offer, args=(load,),
                              width="stretch")
    for p in st.session_state.pop(f"offer_problems_{lid}", []):
        st.error(p)


def render_board_controls():
    """Shared controls above all boards. Returns whether to include past loads."""
    top1, top2, top3 = st.columns([3, 1.4, 1])
    show_past = top1.toggle("Include loads whose pickup date has passed", value=False)
    if top2.button("Pull new loads now", type="primary", width="stretch"):
        try:
            with st.spinner("Checking Turvo for new and changed loads..."):
                result = sync_warehouse.refresh_recent(get_turvo_client())
            st.session_state["pull_message"] = (
                f"Checked {result['changed']} shipment(s) changed in Turvo since the last sync, "
                f"{result['tendered']} of them tendered.")
        except Exception as e:
            st.session_state["pull_message"] = f"ERROR: Couldn't pull from Turvo: {e}"
        st.rerun()
    if top3.button("Refresh", width="stretch"):
        st.rerun()

    message = st.session_state.pop("pull_message", None)
    if message:
        (st.error if message.startswith("ERROR: ") else st.success)(message.removeprefix("ERROR: "))

    freshness = warehouse_db.get_freshness_info()
    if freshness["is_stale"]:
        st.warning(f"{freshness['note']} The sync job may need checking, so this list could be out of date.")
    else:
        st.caption(freshness["note"])
    return show_past


def time_to_pickup(load):
    """('3h 20m', urgent?) - urgent means 2 hours or less, or already late."""
    deadline = load["pickup_deadline"]
    if deadline is None:
        return "—", False
    seconds = (deadline - datetime.now(timezone.utc)).total_seconds()
    late = seconds < 0
    minutes = int(abs(seconds) // 60)
    days, rem = divmod(minutes, 24 * 60)
    hours, mins = divmod(rem, 60)
    text = f"{days}d {hours}h" if days else (f"{hours}h {mins}m" if hours else f"{mins}m")
    return (f"{text} late" if late else text), seconds <= URGENT_SECONDS


def pickup_short(load):
    deadline = load["pickup_deadline"]
    if deadline is None:
        return "No time set"
    prefix = "FCFS" if (load["pickup_deadline_note"] or "").startswith("FCFS") else "Appt"
    clock = deadline.strftime("%I:%M %p").lstrip("0")
    return f"{prefix} {deadline.month}/{deadline.day} {clock} {deadline:%Z}"


BOARD_SORTS = {
    "Soonest pickup": None,                                   # loads arrive already in this order
    "Fewest live offers": lambda l, o: (offer_db.offer_counts(o)["live"],),
    "Most activity": lambda l, o: (-offer_db.offer_counts(o)["activities"],),
    "Customer A-Z": lambda l, o: ((l["customer"] or "~").lower(),),
}

# Column layout shared by the header and every row, so everything lines up.
BOARD_COLUMNS = [
    ("Shipment #", 1.05), ("Customer", 1.4), ("Pickup", 1.2), ("Delivery", 1.2),
    ("Pickup appt", 1.6), ("Time to PU", 0.8), ("Min", 0.6), ("Max", 0.6),
    ("Activity", 0.6), ("Live", 0.45), ("Best ask", 0.7), ("Comments", 0.65),
]

BOARD_CSS = """
<style>
/* the board: one closed table with an outer frame, a header band and a line between every row */
div[class*="st-key-lboard-"] {
  border: 1px solid rgba(128,128,128,0.35); border-radius: 0.5rem; overflow: hidden;
  gap: 0 !important;
}
div[class*="st-key-lrow-"], div[class*="st-key-lhead-"] {
  position: relative; margin: 0 !important; padding: 0 0.75rem !important;
  min-height: 2.6rem; display: flex; justify-content: center;
  border-top: 1px solid rgba(128,128,128,0.22);
}
div[class*="st-key-lhead-"] {
  border-top: none; min-height: 2.3rem;
  background: rgba(128,128,128,0.12); border-bottom: 1px solid rgba(128,128,128,0.35);
}
div[class*="st-key-lhead-"] + div[class*="st-key-lrow-"] { border-top: none; }
div[class*="st-key-lrow-"]:nth-of-type(odd) { background: rgba(128,128,128,0.04); }
div[class*="st-key-lrow-"]:hover { background: rgba(66,146,221,0.10); }
div[class*="st-key-lrow-open-"] { background: rgba(66,146,221,0.16) !important; }
/* cells: one line each, centred, no Streamlit spacing that would collapse the row */
div[class*="st-key-lrow-"] [data-testid="stHorizontalBlock"],
div[class*="st-key-lhead-"] [data-testid="stHorizontalBlock"] { gap: 0.6rem; align-items: center; }
div[class*="st-key-lrow-"] [data-testid="stElementContainer"],
div[class*="st-key-lhead-"] [data-testid="stElementContainer"],
div[class*="st-key-lrow-"] [data-testid="stMarkdown"],
div[class*="st-key-lhead-"] [data-testid="stMarkdown"],
div[class*="st-key-lrow-"] [data-testid="stMarkdownContainer"],
div[class*="st-key-lhead-"] [data-testid="stMarkdownContainer"] { margin: 0 !important; }
div[class*="st-key-lrow-"] p, div[class*="st-key-lhead-"] p {
  font-size: 0.86rem; line-height: 1.3; margin: 0 !important; padding: 0;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
div[class*="st-key-lhead-"] p { font-size: 0.72rem; font-weight: 600; opacity: 0.75; text-transform: uppercase; letter-spacing: 0.03em; }
/* each row's cells, laid out in the same columns as the header */
.lgrid { display: grid; gap: 0.6rem; align-items: center; font-size: 0.86rem; line-height: 1.3; }
.lgrid > div { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
div[class*="st-key-lhead-"] .lgrid { font-size: 0.72rem; font-weight: 600; opacity: 0.75;
  text-transform: uppercase; letter-spacing: 0.03em; }
.lmuted { opacity: 0.45; }
.lred { color: #e5484d; }
.lgreen { color: #30a46c; }
/* invisible button stretched over the whole row, so a click anywhere opens it */
div[class*="st-key-lrow-"] div[class*="st-key-rowbtn-"] {
  position: absolute !important; inset: 0 !important; width: 100% !important; height: 100% !important;
  z-index: 5; margin: 0 !important;
}
div[class*="st-key-lrow-"] div[class*="st-key-rowbtn-"] * {
  width: 100% !important; height: 100% !important; min-height: 0 !important;
}
div[class*="st-key-lrow-"] div[class*="st-key-rowbtn-"] button { opacity: 0; cursor: pointer; }
/* the hot pepper sits above the click layer so hovering it shows "Hot shipment" */
.hot-pepper { position: relative; z-index: 6; cursor: help; margin-left: 0.25rem; }
/* the opened load's details, attached under its row inside the table */
div[class*="st-key-ldetail-"] {
  border-top: 1px solid rgba(66,146,221,0.45); border-bottom: 2px solid rgba(66,146,221,0.45);
  background: rgba(66,146,221,0.05);
  padding: 1rem 1.1rem 0.6rem !important; margin: 0 !important;
}
</style>
"""


def md_text(text):
    """Plain text that's safe to show as Markdown ($ amounts would otherwise turn into math)."""
    return (text or "").replace("\\", "\\\\").replace("$", "\\$").replace("*", "\\*").replace("_", "\\_")


def short_place(place):
    """'Sturgis, MI, US' -> 'Sturgis, MI'."""
    if not place:
        return "—"
    place = re.sub(r"\s*,\s*", ", ", " ".join(place.split()))
    return place[:-4] if place.endswith(", US") else place


def row_toggle(board_name, load_id):
    open_rows = st.session_state.setdefault(f"open_rows_{board_name}", set())
    if load_id in open_rows:
        open_rows.discard(load_id)
    else:
        open_rows.add(load_id)


def render_board(loads, offers_by_load, comments_by_load, board_name):
    if not loads:
        st.info(f"No tendered {board_name} loads to show.")
        return

    c1, c2 = st.columns([3, 1], vertical_alignment="bottom")
    c1.caption(f"{len(loads)} tendered {board_name} load(s). Click a load to see its offers and log a new one.")
    sort_by = c2.selectbox("Sort by", list(BOARD_SORTS), key=f"sort_{board_name}",
                           label_visibility="collapsed")
    if BOARD_SORTS[sort_by]:
        loads = sorted(loads, key=lambda l: BOARD_SORTS[sort_by](l, offers_by_load.get(l["id"], [])))

    # Which rows this person has open (kept here, so rows stay open while anyone
    # logs offers or comments).
    open_rows = st.session_state.setdefault(f"open_rows_{board_name}", set())
    worked_on = st.session_state.pop("open_load", None)
    if worked_on is not None:
        open_rows.add(worked_on)
    if len(loads) == 1 and f"auto_opened_{loads[0]['id']}" not in st.session_state:
        open_rows.add(loads[0]["id"])            # a search that finds one load opens it
        st.session_state[f"auto_opened_{loads[0]['id']}"] = True

    st.markdown(BOARD_CSS, unsafe_allow_html=True)
    grid = "grid-template-columns:" + " ".join(f"{w}fr" for _, w in BOARD_COLUMNS)
    board = st.container(key=f"lboard-{board_name}")
    with board, st.container(key=f"lhead-{board_name}"):
        st.markdown(f'<div class="lgrid" style="{grid}">'
                    + "".join(f"<div>{html.escape(name)}</div>" for name, _ in BOARD_COLUMNS)
                    + "</div>", unsafe_allow_html=True)

    for load in loads:
        offers = offers_by_load.get(load["id"], [])
        comments = comments_by_load.get(load["id"], [])
        is_open = load["id"] in open_rows
        best = offer_db.pick_best(offers)
        n = offer_db.offer_counts(offers)
        ttp, urgent = time_to_pickup(load)

        row_key = f"lrow-{'open-' if is_open else ''}{board_name}-{load['id']}"
        with board, st.container(key=row_key):
            st.button(load["custom_id"], key=f"rowbtn-{board_name}-{load['id']}",
                      on_click=row_toggle, args=(board_name, load["id"]))
            # One block of HTML per row (instead of 12 separate pieces) keeps
            # the page quick to redraw with many loads on the board.
            e = lambda s: html.escape(s).replace("$", "&#36;")   # $ would otherwise start math
            pepper = ' <span class="hot-pepper" title="Hot shipment">🌶️</span>' if load.get("hot") else ""
            cells = [
                f'{"▾" if is_open else "▸"} <b>{e(load["custom_id"])}</b>{pepper}',
                e(load["customer"] or "—"),
                e(short_place(load["origin"])),
                e(short_place(load["destination"])),
                e(pickup_short(load)),
                f'<b class="lred">{e(ttp)}</b>' if urgent and ttp != "—" else e(ttp),
                e(money(load["min_pay"]) or "—"),
                e(money(load["max_pay"]) or "—"),
                str(n["activities"]) if n["activities"] else '<span class="lmuted">0</span>',
                f'<b class="lgreen">{n["live"]}</b>' if n["live"] else '<span class="lmuted">0</span>',
                f'<b>{e(money(best["their_ask"]))}</b>' if best else '<span class="lmuted">—</span>',
                str(len(comments)) if comments else '<span class="lmuted">0</span>',
            ]
            st.markdown(f'<div class="lgrid" style="{grid}">'
                        + "".join(f"<div>{c}</div>" for c in cells) + "</div>",
                        unsafe_allow_html=True)

        if is_open:
            with board, st.container(key=f"ldetail-{board_name}-{load['id']}"):
                render_load_detail(load, offers, comments)


URGENT_SECONDS = 2 * 60 * 60  # countdown turns red at 2 hours or less

# Runs in the browser, so it updates every minute without reloading the page.
COUNTDOWN_HTML = """
<div id="c" style="font-family: system-ui, -apple-system, 'Segoe UI', sans-serif;
     font-size: 26px; font-weight: 600; font-variant-numeric: tabular-nums;
     line-height: 34px; margin: 0;"></div>
<script>
const target = Date.parse("__TARGET__");
const urgentMs = __URGENT_MS__;
const el = document.getElementById("c");
const pad = n => String(n).padStart(2, "0");
function fmt(ms) {
  let m = Math.floor(ms / 60000);
  const d = Math.floor(m / 1440); m -= d * 1440;
  const h = Math.floor(m / 60);   m -= h * 60;
  if (d) return d + "d " + h + "h " + pad(m) + "m";
  if (h) return h + "h " + pad(m) + "m";
  return m + "m";
}
function tick() {
  const ms = target - Date.now();
  if (ms <= 0) {
    el.textContent = fmt(-ms) + " late";
    el.style.color = "#e5484d";
  } else {
    el.textContent = fmt(ms);
    el.style.color = ms <= urgentMs ? "#e5484d" : "#30a46c";
  }
}
tick();
setInterval(tick, 10000);
</script>
"""


def embed_html(html, height):
    """st.iframe on newer Streamlit (components.html is being retired),
    components.html on older versions like the one installed locally."""
    if hasattr(st, "iframe"):
        st.iframe(html, height=height)
    else:
        components.html(html, height=height)


def render_countdown(load):
    st.caption("Time to pick up")
    deadline = load["pickup_deadline"]
    if deadline is None:
        st.markdown(f":gray[{load['pickup_deadline_note']}]")
        return

    overdue_seconds = (datetime.now(timezone.utc) - deadline).total_seconds()
    if overdue_seconds > 24 * 60 * 60:
        # Long past: a static note instead of a ticking clock keeps big boards fast.
        st.markdown(f":red[**Passed {deadline.strftime('%b %d')}**]")
    else:
        html = (COUNTDOWN_HTML
                .replace("__TARGET__", deadline.astimezone(timezone.utc).isoformat())
                .replace("__URGENT_MS__", str(URGENT_SECONDS * 1000)))
        embed_html(html.strip(), height=38)
    st.caption(load["pickup_deadline_note"])


COPY_HTML = """
<button id="b" style="font: 14px system-ui, -apple-system, 'Segoe UI', sans-serif;
  padding: 6px 12px; border-radius: 8px; border: 1px solid #9ca3af; background: transparent;
  color: #6b7280; cursor: pointer; width: 100%;">Copy to share</button>
<script>
const text = __TEXT__;
const b = document.getElementById("b");
async function copyIt() {
  let ok = false;
  try { await navigator.clipboard.writeText(text); ok = true; }
  catch (e) {
    const t = document.createElement("textarea");
    t.value = text; document.body.appendChild(t); t.select();
    try { ok = document.execCommand("copy"); } catch (e2) {}
    t.remove();
  }
  b.textContent = ok ? "Copied!" : "Copy failed";
  b.style.color = ok ? "#30a46c" : "#e5484d";
  setTimeout(() => { b.textContent = "Copy to share"; b.style.color = "#6b7280"; }, 2000);
}
b.addEventListener("click", copyIt);
</script>
"""


def render_copy_button(text):
    # json.dumps safely quotes everything (including user-typed offer details);
    # escaping "</" stops anything from closing the script tag early.
    safe = json.dumps(text).replace("</", "<\\/")
    embed_html(COPY_HTML.replace("__TEXT__", safe).strip(), height=40)


def fetch_turvo_user_name(user_id):
    d = get_turvo_client().get(f"users/{user_id}")
    d = d.get("details", d)
    name = d.get("name") or " ".join(x for x in [d.get("firstName"), d.get("lastName")] if x).strip()
    return name or d.get("email")


def save_comment(load):
    """Runs the moment 'Post comment' is clicked, before the page redraws."""
    body = st.session_state.get(f"comment_body_{load['id']}", "")
    st.session_state["open_load"] = load["id"]
    st.session_state["refresh_board"] = True   # redraw the whole board so the row counts update
    if not body.strip():
        st.session_state[f"comment_problem_{load['id']}"] = True
        return
    offer_db.add_comment(load["id"], load["custom_id"], CURRENT_USER or "Unknown user",
                         CURRENT_EMAIL, body)


def render_comment_thread(load, comments):
    st.markdown("**Comments**")
    if not comments:
        st.caption("No comments yet. Use this to coordinate with customer ops and sales.")
    for c in comments:
        with st.container(border=True):
            st.caption(f"**{c['author']}** · {offer_db.time_ago(c['created_at'])}")
            st.text(c["body"])

    with st.form(key=f"comment_form_{load['id']}", clear_on_submit=True):
        st.text_area("Add a comment", key=f"comment_body_{load['id']}",
                     max_chars=offer_db.MAX_COMMENT_LENGTH, height=80,
                     placeholder="e.g. Best is $1,150, $50 over max. Can we get approval?")
        st.form_submit_button("Post comment", on_click=save_comment, args=(load,))
    if st.session_state.pop(f"comment_problem_{load['id']}", False):
        st.error("Type a comment first.")


def save_hot(load):
    """Checkbox callback: only works for the people in HOT_SHIPMENT_ADMINS
    (checked again in offer_db.set_hot, not just by hiding the box)."""
    try:
        offer_db.set_hot(load["id"], load["custom_id"], st.session_state[f"hot-{load['id']}"],
                         CURRENT_USER, CURRENT_EMAIL)
        st.session_state["open_load"] = load["id"]
        st.session_state["refresh_board"] = True   # redraw the whole board so the row counts update
    except Exception as e:
        st.session_state.pop(f"hot-{load['id']}", None)
        st.toast(f"Couldn't change hot status: {e}")


@st.fragment
def render_load_detail(load, offers, comments):
    """Drawn as its own piece of the page, so switching Offers / Lane History,
    moving a slider or showing the map only redraws this load, not the whole
    board. Saving anything (offer, comment, Live, hot) still redraws everything."""
    if st.session_state.pop("refresh_board", False):
        st.rerun(scope="app")
    best = offer_db.pick_best(offers)

    # --- load details, with the clock and copy button on the right
    info, clock = st.columns([3, 1])
    with info:
        miles = f" · {load['miles']:,.0f} mi" if load["miles"] else ""
        lane = (f"{load['origin']} → {load['destination']}"
                if load["origin"] and load["destination"] else "Lane not synced yet")
        st.markdown(f"**{lane}**{miles}")
        weight = f"{load['weight']:,.0f} {load['weight_unit']}" if load["weight"] else None
        shown = [x for x in [load["mode"], load["equipment"], weight, load["commodity"]] if x]
        st.markdown(" · ".join(shown) if shown
                    else ":gray[Mode, equipment, weight and commodity not set in Turvo]")
        if load["min_pay"] is not None or load["max_pay"] is not None:
            st.markdown(md_text(f"Pay range: {money(load['min_pay']) or '—'} – {money(load['max_pay']) or '—'}"))
        else:
            st.markdown(":gray[No min/max pay set in Turvo]")
        if load["team"]:
            st.caption("Reps: " + ", ".join(f"{p['name']} ({p['role']})" for p in load["team"]))
        # pick what to work on: offers on this load, or carriers we've used on the lane
        view = st.segmented_control("View", ["Offers", "Lane History"], default="Offers",
                                    key=f"view-{load['id']}", label_visibility="collapsed")
    with clock:
        if offer_db.can_mark_hot(CURRENT_EMAIL):
            st.checkbox("Mark hot 🌶️", value=bool(load.get("hot")),
                        key=f"hot-{load['id']}", on_change=save_hot, args=(load,))
        render_countdown(load)
        render_copy_button(offer_db.share_text(load, offers, best, load["pickup_deadline_note"]))

    st.divider()
    if view == "Lane History":
        render_carrier_history(load)
    else:
        render_offers_area(load, offers, best)

    st.divider()

    # --- comments and map
    talk, where = st.columns([1.5, 1], gap="large")
    with talk:
        render_comment_thread(load, comments)
    with where:
        if st.toggle("Show map", key=f"map_{load['id']}"):
            render_stop_map(load)


def render_offers_area(load, offers, best):
    # --- the two working areas: new offer | current offers
    entry, current = st.columns([1, 1.5], gap="large")
    with entry:
        st.markdown("**New offer**")
        render_offer_form(load)
    with current:
        st.markdown("**Current offers**")
        if offers:
            n = offer_db.offer_counts(offers)
            st.caption(f"{n['activities']} activities · {n['live']} live · {n['dead']} dead · "
                       f"{n['no_capacity']} no capacity"
                       + (f" · best live ask {md_text(money(best['their_ask']))}" if best else " · no live offers"))
            render_offer_table(load["id"], offers, best)
        else:
            st.caption("No offers logged on this load yet.")
        if not (load["origin"] and load["destination"]):
            st.caption("This load's lane hasn't synced yet, so its offers won't show up "
                       "in lane history until the next sync fills it in.")


def fetch_carrier_mc(carrier_id):
    """A carrier's MC number from Turvo (a read-only GET carriers/{id})."""
    d = get_turvo_client().get(f"carriers/{carrier_id}")
    d = d.get("details", d)
    mc = d.get("mcNumber")
    return str(mc).strip() if mc not in (None, "") else None


@st.cache_data(ttl=600, show_spinner=False)
def carrier_history_cached(load_id, origin, destination, mode, stops_key, origin_radius,
                           dest_radius, data_version, _stops=None):
    """Saved for 10 minutes, and redone whenever the warehouse syncs."""
    load = {"id": load_id, "origin": origin, "destination": destination, "mode": mode,
            "stops": _stops or []}
    history = offer_db.carrier_history(load, origin_radius, dest_radius)
    try:
        offer_db.fill_carrier_mcs(history, fetch_carrier_mc)
    except Exception:
        offer_db.fill_carrier_mcs(history, None)     # Turvo unreachable: show the MCs we have saved
    return history


def off_miles(value):
    if value is None:
        return "—"
    return "same area" if value < 5 else f"{value:,.0f} mi"


def render_carrier_history(load):
    if not (load["origin"] and load["destination"]):
        st.caption("This load's lane hasn't synced yet, so there's nothing to match on.")
        return
    lane = f"{short_place(load['origin'])} → {short_place(load['destination'])}"
    origin_pt, dest_pt = offer_db._lane_points(load["stops"])
    r1, r2 = st.columns(2, gap="large")
    origin_radius = r1.slider(f"Pickup within (miles of {short_place(load['origin'])})", 0,
                              offer_db.MAX_RADIUS_MILES, 0, step=5, key=f"orad-{load['id']}",
                              disabled=origin_pt is None,
                              help="0 = same pickup city only. Slide out to include nearby pickups.")
    dest_radius = r2.slider(f"Delivery within (miles of {short_place(load['destination'])})", 0,
                            offer_db.MAX_RADIUS_MILES, 0, step=5, key=f"drad-{load['id']}",
                            disabled=dest_pt is None,
                            help="0 = same delivery city only. Slide out to include nearby deliveries.")
    if origin_pt is None or dest_pt is None:
        st.caption("This load's stops have no map location in Turvo, so only same-city matches are shown.")
    stops_key = tuple((s["lat"], s["lon"], s["type"]) for s in load["stops"])
    try:
        with st.spinner("Finding carriers we've used on this lane..."):
            history = carrier_history_cached(load["id"], load["origin"], load["destination"],
                                             load["mode"], stops_key, origin_radius, dest_radius,
                                             warehouse_db.data_version(), _stops=load["stops"])
    except Exception as e:
        st.error(f"Couldn't load lane history: {e}")
        return
    widened = origin_radius or dest_radius
    if not history:
        where = (f"within {origin_radius} mi of the pickup and {dest_radius} mi of the delivery"
                 if widened else f"on {lane}")
        st.caption(md_text(f"No past booked loads {where} in our history yet."
                           + ("" if widened else " Try sliding the radius out.")))
        return

    paid = [h["carrier_pay"] for h in history if h["carrier_pay"] is not None]
    summary = (f"{len(history)} past load(s) within {origin_radius} mi of the pickup and "
               f"{dest_radius} mi of the delivery" if widened
               else f"{len(history)} past load(s) on {lane}")
    if paid:
        summary += (f" · last paid {money(paid[0])} · average {money(sum(paid) / len(paid))}"
                    f" · range {money(min(paid))}–{money(max(paid))}")
    st.caption(md_text(summary))

    table = pd.DataFrame([{
        "Pickup date": h["pickup_date"].astimezone(DISPLAY_TZ).strftime("%m/%d/%y") if h["pickup_date"] else "—",
        "Shipment #": h["custom_id"],
        "Lane": f"{short_place(h['origin'])} → {short_place(h['destination'])}",
        "Equipment": h["equipment"] or h["mode"] or "—",
        "Carrier": h["carrier"],
        "MC #": h.get("mc_number") or "—",
        "Carrier pay": money(h["carrier_pay"]) or "—",
        **({"PU miles off": off_miles(h["origin_off"]), "DEL miles off": off_miles(h["dest_off"])}
           if widened else {}),
    } for h in history])
    st.dataframe(table, hide_index=True, width="stretch",
                 height=min(38 + 35 * len(table), 420))


# ---------------------------------------------------------------------------
# Offer Manager: lane history
# ---------------------------------------------------------------------------
def render_lane_history():
    with st.form("lane_search"):
        c1, c2 = st.columns(2)
        origin = c1.text_input("Origin", placeholder="Detroit, MI")
        destination = c2.text_input("Destination", placeholder="Chicago, IL")
        searched = st.form_submit_button("Search lane")

    if not searched:
        return
    if not offer_db.format_city_state(origin) or not offer_db.format_city_state(destination):
        st.error("Enter both places as City, ST (for example Detroit, MI).")
        return

    rows = offer_db.search_lane(origin, destination)
    if not rows:
        st.info("No offers on record for this lane yet.")
        return

    quotes = [r for r in rows if not r.get("no_capacity")]
    asks = [float(r["their_ask"]) for r in quotes if r["their_ask"] is not None]
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Quotes on this lane", len(quotes))
    m2.metric("No capacity", len(rows) - len(quotes))
    m3.metric("Average ask", money(sum(asks) / len(asks)) if asks else "—")
    m4.metric("Lowest ask", money(min(asks)) if asks else "—")

    df = pd.DataFrame([{
        "Date": r["created_at"].astimezone(DISPLAY_TZ).strftime("%b %d, %Y"),
        "Load": r["custom_id"] or "",
        "MC#": f"MC: {r['mc_number']}",
        "We offered": "" if r.get("no_capacity") else money(r["our_offer"]),
        "They asked": "No capacity" if r.get("no_capacity") else money(r["their_ask"]),
    } for r in rows])
    st.dataframe(df, hide_index=True, width="stretch")


def render_filters(loads):
    """Customer and rep filters. Choices are saved in the page address, so a rep
    can bookmark the board already filtered to their own loads."""
    customers = sorted({l["customer"] for l in loads if l["customer"]})
    reps = sorted({p["name"] for l in loads for p in l["team"]})

    for key, param, options in [("filter_customers", "customer", customers),
                                ("filter_reps", "rep", reps)]:
        if key not in st.session_state:
            st.session_state[key] = st.query_params.get_all(param)
        # keep only choices that still exist on the board
        st.session_state[key] = [v for v in st.session_state[key] if v in options]

    if "filter_search" not in st.session_state:
        st.session_state["filter_search"] = st.query_params.get("q", "")

    c0, c1, c2 = st.columns([1.2, 1.5, 1.5])
    search = c0.text_input("Search shipment #", key="filter_search",
                           placeholder="e.g. 31462-85395 or 85395")
    chosen_customers = c1.multiselect("Customer", customers, key="filter_customers",
                                      placeholder="All customers")
    chosen_reps = c2.multiselect("Rep (account owner, sales rep, or anyone on the load)", reps,
                                 key="filter_reps", placeholder="All reps")

    st.query_params["customer"] = chosen_customers
    st.query_params["rep"] = chosen_reps
    if search.strip():
        st.query_params["q"] = search.strip()
    elif "q" in st.query_params:
        del st.query_params["q"]
    needle = "".join(search.split()).lower()

    def keep(load):
        if needle and needle not in (load["custom_id"] or "").lower():
            return False
        if chosen_customers and load["customer"] not in chosen_customers:
            return False
        if chosen_reps and not any(p["name"] in chosen_reps for p in load["team"]):
            return False
        return True

    filtered = [l for l in loads if keep(l)]
    if needle or chosen_customers or chosen_reps:
        st.caption(f"Showing {len(filtered)} of {len(loads)} tendered loads.")
    return filtered


ACTIVITY_CHECK_SECONDS = 20


@st.fragment(run_every=ACTIVITY_CHECK_SECONDS)
def activity_notifier():
    """Every 20 seconds, check (cheaply) whether anyone has logged an offer,
    posted a comment or synced a load since this page was drawn. If so, offer
    a one-click update rather than redrawing the board on its own, which
    could wipe out an offer or comment someone is in the middle of typing."""
    try:
        latest = offer_db.latest_activity()
    except Exception:
        return
    seen = st.session_state.get("seen_activity")
    if latest and seen and latest > seen:
        if st.button("New activity, show updates", type="primary", icon=":material/refresh:"):
            st.rerun()


@st.cache_data(ttl=300, show_spinner=False)
def board_loads(include_past, data_version):
    """Tendered loads with rep names filled in. Saved and reused until the
    warehouse changes (data_version moves after any sync or 'Pull new loads
    now'), so ordinary clicks don't re-download every load's Turvo detail."""
    loads = offer_db.get_tendered_loads(include_past=include_past)
    offer_db.fill_rep_names(loads, fetch_turvo_user_name)
    return loads


def render_offer_manager():
    try:
        init_databases()
    except Exception as e:
        st.error(f"Couldn't connect to the database: {e}")
        st.caption("Check that DATABASE_URL is set in Secrets (or .env when running locally).")
        return

    show_past = render_board_controls()
    loads = board_loads(show_past, warehouse_db.data_version())
    if not loads:
        st.info("No tendered loads to show. If the warehouse has never been filled, run "
                "`python sync_warehouse.py --full` first.")
    loads = render_filters(loads)
    offers_by_load = offer_db.get_offers_for_shipments([l["id"] for l in loads])
    comments_by_load = offer_db.get_comments_for_shipments([l["id"] for l in loads])
    hot_ids = offer_db.get_hot_shipment_ids([l["id"] for l in loads])
    for load in loads:
        load["hot"] = load["id"] in hot_ids

    st.session_state["seen_activity"] = offer_db.latest_activity()
    activity_notifier()

    by_board = {"truckload": [], "drayage": [], "other": []}
    for load in loads:
        by_board[load["board"]].append(load)

    # Tab names stay fixed (no counts in them) so the selected tab doesn't jump
    # back to Truckload when a load arrives or an offer is logged.
    if st.session_state.get("filter_search", "").strip():
        hits = [f"{name} ({len(by_board[key])})" for name, key in
                [("Truckload", "truckload"), ("Drayage", "drayage"), ("Other", "other")] if by_board[key]]
        if hits:
            st.info("Search matches on: " + ", ".join(hits))
        else:
            st.warning(f"No tendered loads match \"{st.session_state['filter_search'].strip()}\".")

    names = ["Truckload", "Drayage"] + (["Other"] if by_board["other"] else []) + ["Lane history"]
    tabs = dict(zip(names, st.tabs(names)))
    with tabs["Truckload"]:
        render_board(by_board["truckload"], offers_by_load, comments_by_load, "truckload")
    with tabs["Drayage"]:
        render_board(by_board["drayage"], offers_by_load, comments_by_load, "drayage")
    if "Other" in tabs:
        with tabs["Other"]:
            st.caption("Loads whose Turvo mode isn't truckload or drayage, such as LTL, rail, "
                       "or no mode set.")
            render_board(by_board["other"], offers_by_load, comments_by_load, "other-mode")
    with tabs["Lane history"]:
        render_lane_history()


# ---------------------------------------------------------------------------
# Ops Assistant chat
# ---------------------------------------------------------------------------
def render_ops_assistant():
    try:
        client = get_turvo_client()
    except Exception as e:      # Turvo down or unreachable: only this tab is affected
        st.error(f"Couldn't connect to Turvo right now, so the assistant is unavailable: {e}")
        return

    st.caption(f"Connected to: {client.base_url}")
    system_prompt = get_system_prompt()

    if "messages" not in st.session_state:
        st.session_state.messages = []

    for msg in st.session_state.messages:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])

    if question := st.chat_input("Ask about your Turvo shipments..."):
        st.session_state.messages.append({"role": "user", "content": question})
        with st.chat_message("user"):
            st.markdown(question)
        with st.chat_message("assistant"):
            with st.spinner("Working on it..."):
                try:
                    answer = run_agent_turn(client, question, system_prompt)
                except RuntimeError as e:
                    answer = f"Error: {e}"
            st.markdown(answer)
        st.session_state.messages.append({"role": "assistant", "content": answer})


# ---------------------------------------------------------------------------
def signed_in_box():
    if CURRENT_USER:
        st.caption(f"Signed in as **{CURRENT_USER}**")
        st.button("Sign out", on_click=st.logout)


render_header(signed_in_box)
offers_tab, ops_tab = st.tabs(["Offer Manager", "Ops Assistant"])
with offers_tab:
    render_offer_manager()
with ops_tab:
    render_ops_assistant()
