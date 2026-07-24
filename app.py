"""
Turvo Ops Assistant — Streamlit web app.

A browser-based chat interface for the team (no PowerShell, no local Python
install, no local credentials). Reuses the exact same agent logic already
built and tested in agent_query.py / turvo_tools.py / turvo_client.py.

Run locally for testing:
    streamlit run app.py

Deploy on Streamlit Community Cloud: push this whole folder to a GitHub
repo, then deploy pointing at this file. Configure credentials via that
platform's Secrets panel — do NOT hardcode credentials in this file or
commit a .env anywhere public.
"""

import os
import json
import streamlit as st
import requests

# If deployed with secrets configured through a platform's secrets manager,
# copy them into os.environ so the existing turvo_client.py / agent_query.py
# code (which reads os.environ) works unchanged whether running locally via
# .env or deployed via platform secrets.
try:
    for key, value in st.secrets.items():
        if key not in os.environ:
            os.environ[key] = str(value)
except Exception:
    pass  # no st.secrets configured (e.g. pure local .env run) — that's fine

from turvo_client import TurvoClient, TurvoAuthError
from turvo_tools import TURVO_TOOL_SCHEMA, call_turvo_resource
from agent_query import build_system_prompt

MODEL = "claude-sonnet-4-6"
ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"
MAX_TOOL_ROUNDS = 15

st.set_page_config(page_title="Turvo Ops Assistant", page_icon="🚚", layout="wide")


# ---------------------------------------------------------------------
# Simple shared-password gate. Not per-user auth — just keeps the shared
# link from being usable by someone who stumbles on the URL. Set
# APP_PASSWORD in your secrets/.env.
# ---------------------------------------------------------------------
def check_password():
    def password_entered():
        if st.session_state.get("password") == os.environ.get("APP_PASSWORD", ""):
            st.session_state["password_correct"] = True
            del st.session_state["password"]
        else:
            st.session_state["password_correct"] = False

    if not os.environ.get("APP_PASSWORD"):
        st.error("APP_PASSWORD is not configured. Set it in secrets before deploying.")
        st.stop()

    if st.session_state.get("password_correct"):
        return True

    st.text_input("Team password", type="password", on_change=password_entered, key="password")
    if "password_correct" in st.session_state and not st.session_state["password_correct"]:
        st.error("Incorrect password.")
    return False


if not check_password():
    st.stop()


# ---------------------------------------------------------------------
@st.cache_resource
def get_turvo_client():
    client = TurvoClient()
    client._ensure_token()
    return client


@st.cache_resource
def get_system_prompt():
    return build_system_prompt()


def call_claude(messages, system_prompt):
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY is not configured.")

    resp = requests.post(
        ANTHROPIC_API_URL,
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": MODEL,
            "max_tokens": 4096,
            "system": system_prompt,
            "tools": [TURVO_TOOL_SCHEMA],
            "messages": messages,
        },
        timeout=60,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Claude API error ({resp.status_code}): {resp.text[:800]}")
    return resp.json()


def run_agent_turn(client, question, system_prompt, status):
    messages = [{"role": "user", "content": question}]

    for _ in range(MAX_TOOL_ROUNDS):
        data = call_claude(messages, system_prompt)
        content_blocks = data.get("content", [])
        tool_use_blocks = [b for b in content_blocks if b.get("type") == "tool_use"]
        text_blocks = [b["text"] for b in content_blocks if b.get("type") == "text"]

        if not tool_use_blocks:
            return "\n".join(text_blocks) if text_blocks else "(no text response)"

        messages.append({"role": "assistant", "content": content_blocks})

        tool_result_blocks = []
        for tool_use in tool_use_blocks:
            resource = tool_use.get("input", {}).get("resource")
            record_id = tool_use.get("input", {}).get("id")
            filters = tool_use.get("input", {}).get("filters")

            label = f"🔍 Looking up **{resource}**" + (f" (id={record_id})" if record_id else "")
            status.write(label)

            result = call_turvo_resource(client, resource=resource, id=record_id, filters=filters)
            tool_result_blocks.append({
                "type": "tool_result",
                "tool_use_id": tool_use["id"],
                "content": json.dumps(result)[:12000],
            })

        messages.append({"role": "user", "content": tool_result_blocks})

    return (
        "I made several Turvo lookups but couldn't fully resolve this. "
        "Try asking a more specific or narrower question."
    )


# ---------------------------------------------------------------------
st.title("🚚 Turvo Ops Assistant")
st.caption("Ask about shipments, customers, carriers, orders, invoices, and more.")

try:
    client = get_turvo_client()
except TurvoAuthError as e:
    st.error(f"Could not connect to Turvo: {e}")
    st.stop()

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
        status = st.status("Working on it...", expanded=True)
        try:
            answer = run_agent_turn(client, question, system_prompt, status)
            status.update(label="Done", state="complete")
        except RuntimeError as e:
            answer = f"Error: {e}"
            status.update(label="Error", state="error")
        st.markdown(answer)

    st.session_state.messages.append({"role": "assistant", "content": answer})