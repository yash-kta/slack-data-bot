"""
Slack data analyst bot. Requires setup_agent.py to have been run first.

Start:
    python3 bot.py
"""

import io
import logging
import os
import re
import threading
import time

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

import requests
from anthropic import Anthropic
from dotenv import load_dotenv
from markdown_to_mrkdwn import SlackMarkdownConverter
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

_HERE = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(_HERE, ".env")
load_dotenv(os.path.join(_HERE, "..", ".env"))   # parent: ANTHROPIC_API_KEY
load_dotenv(ENV_FILE, override=True)             # local: Slack tokens + agent IDs

for key in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"):
    if not os.environ.get(key):
        raise RuntimeError(f"{key} not set — add it as an environment variable.")

for key in ("ANALYST_ENV_ID", "ANALYST_AGENT_ID", "ANALYST_AGENT_VERSION"):
    if not os.environ.get(key):
        raise RuntimeError(f"{key} not set — run setup_agent.py first.")

client = Anthropic()
app = App(token=os.environ["SLACK_BOT_TOKEN"])

ANALYST_AGENT = {
    "id": os.environ["ANALYST_AGENT_ID"],
    "version": int(os.environ["ANALYST_AGENT_VERSION"]),
}
ANALYST_ENV_ID = os.environ["ANALYST_ENV_ID"]

# thread_ts → session_id. In-memory only; not persisted across restarts.
thread_sessions: dict[str, str] = {}

mrkdwn = SlackMarkdownConverter()
MAX_RELAY_SECONDS = 480  # 8-minute hard cap per analysis


# ── Format handling ───────────────────────────────────────────────────────────

FORMAT_PROMPTS = {
    "html": (
        "Output: a self-contained report.html to /mnt/session/outputs/ "
        "with inline CSS, 3+ Plotly charts loaded from CDN, and an actionable recommendations section."
    ),
    "pptx": (
        "Output: slides.pptx to /mnt/session/outputs/ using python-pptx and matplotlib. "
        "First run: `pip install python-pptx matplotlib -q`. "
        "Use matplotlib to save each chart as a PNG, then embed with slide.shapes.add_picture(). "
        "Structure: title slide → one slide per key finding (chart + 3 bullets) → recommendations slide."
    ),
    "xlsx": (
        "Output: analysis.xlsx to /mnt/session/outputs/ using openpyxl. "
        "First run: `pip install openpyxl -q`. "
        "Sheets: Summary (headline KPIs), Data (cleaned source), Findings (one row per insight with evidence column), "
        "Recommendations. Bold all headers; apply number formatting to revenue/quantity columns."
    ),
}

FORMAT_KEYWORDS = {
    "pptx": ("ppt", "powerpoint", "presentation", "slides", "deck"),
    "xlsx": ("excel", "spreadsheet", "xlsx", "xls", "sheet"),
}


def detect_output_format(text: str) -> str | None:
    t = text.lower()
    for fmt, keywords in FORMAT_KEYWORDS.items():
        if any(k in t for k in keywords):
            return fmt
    return None


def _status_message(question: str, fmt: str | None, has_file: bool) -> str:
    if fmt == "pptx":
        return "Got it. Building your presentation..."
    if fmt == "xlsx":
        return "Got it. Preparing your Excel workbook..."
    if has_file:
        return "📊 Analysing your data..."
    return "On it..."


# ── Retry helper ──────────────────────────────────────────────────────────────

def with_retry(fn, max_attempts: int = 3, base_delay: float = 2.0):
    last_exc = None
    for attempt in range(max_attempts):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if attempt < max_attempts - 1:
                time.sleep(base_delay * (2 ** attempt))
    raise last_exc


# ── Accuracy verification ─────────────────────────────────────────────────────

def _csv_preview(content: bytes) -> str:
    try:
        lines = content[:100_000].decode("utf-8", errors="ignore").splitlines()
        return "\n".join(lines[:500])
    except Exception:
        return ""


def verify_analysis(summary: str, csv_preview: str) -> str:
    try:
        resp = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=1200,
            system=(
                "You are a data quality reviewer. You have the FULL dataset. "
                "Verify every number in the analysis against it. "
                "Flag real discrepancies only — not hypothetical ones. "
                "If a number checks out, say so. If you cannot verify a specific claim "
                "because it requires a calculation you cannot perform, say that explicitly "
                "rather than flagging it as fabricated."
            ),
            messages=[{
                "role": "user",
                "content": (
                    f"Full dataset:\n{csv_preview}\n\n"
                    f"Analysis to verify:\n{summary[:4000]}\n\n"
                    f"For each key metric (totals, growth rates, averages, outliers): "
                    f"state whether it checks out, is wrong, or cannot be verified from the data above. "
                    f"End with: Confidence: HIGH / MEDIUM / LOW and one sentence on why."
                ),
            }],
        )
        return resp.content[0].text
    except Exception as exc:
        return f"Verification unavailable: {exc}"


# ── Mention handler ───────────────────────────────────────────────────────────

@app.event("app_mention")
def on_mention(event, say, ack):
    ack()
    logging.info(f"app_mention: ts={event.get('ts')}")
    channel = event["channel"]
    thread_ts = event.get("thread_ts") or event["ts"]
    question = re.sub(r"<@[^>]+>", "", event["text"]).strip()

    if not question:
        say(text="Please include a question or attach a CSV file.", thread_ts=thread_ts)
        return

    slack_file = (event.get("files") or [None])[0]
    fmt = detect_output_format(question)
    if fmt is None and slack_file:
        fmt = "html"  # default output format when a file is attached

    progress_resp = say(text=_status_message(question, fmt, slack_file is not None), thread_ts=thread_ts)
    progress_ts = progress_resp.get("ts")

    threading.Thread(
        target=start_analysis,
        args=(channel, thread_ts, question, slack_file, fmt, progress_ts),
    ).start()


def start_analysis(
    channel: str,
    thread_ts: str,
    question: str,
    slack_file: dict | None,
    fmt: str | None,
    progress_ts: str | None,
) -> None:
    csv_preview = ""
    session_id = None
    try:
        resources = []
        if slack_file:
            resp = requests.get(
                slack_file["url_private"],
                headers={"Authorization": f"Bearer {app.client.token}"},
                timeout=30,
            )
            resp.raise_for_status()
            csv_content = resp.content
            csv_preview = _csv_preview(csv_content)
            mime = slack_file.get("mimetype", "text/csv")

            uploaded = with_retry(
                lambda: client.beta.files.upload(
                    file=(slack_file["name"], io.BytesIO(csv_content), mime)
                )
            )
            mount = "/mnt/session/uploads/data.csv"
            resources.append({"type": "file", "file_id": uploaded.id, "mount_path": mount})
            question += f"\n\nThe data is mounted at {mount}."

        full_question = f"{question}\n\n{FORMAT_PROMPTS[fmt]}" if fmt else question

        session = with_retry(
            lambda: client.beta.sessions.create(
                environment_id=ANALYST_ENV_ID,
                agent={"type": "agent", **ANALYST_AGENT},
                resources=resources,
                title="".join(c for c in question if c.isprintable())[:80],
                metadata={"slack_channel": channel, "slack_thread_ts": thread_ts},
            )
        )
        session_id = session.id
        thread_sessions[thread_ts] = session_id

        with_retry(
            lambda: client.beta.sessions.events.send(
                session_id,
                events=[{"type": "user.message", "content": [{"type": "text", "text": full_question}]}],
            )
        )

        summary = relay_stream(session_id, channel, thread_ts, progress_ts)

        # Post-analysis accuracy check (only when a CSV was provided).
        if summary and csv_preview:
            verification = verify_analysis(summary, csv_preview)
            if len(verification) > 3800:
                verification = verification[:3800] + "\n_(truncated)_"
            app.client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                text=f"*Accuracy check:* {verification}",
            )

    except Exception as exc:
        logging.exception("start_analysis failed")
        app.client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=f"Analysis failed: {type(exc).__name__}: {exc}",
        )
    finally:
        if session_id:
            try:
                client.beta.sessions.archive(session_id)
            except Exception:
                pass


# ── Stream relay (live updates) ───────────────────────────────────────────────

def relay_stream(
    session_id: str,
    channel: str,
    thread_ts: str,
    progress_ts: str | None = None,
) -> str:
    all_text: list[str] = []   # accumulates all agent text for accuracy check
    deadline = time.time() + MAX_RELAY_SECONDS

    for ev in client.beta.sessions.events.stream(session_id):
        if time.time() > deadline:
            app.client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                text="⚠️ Analysis timed out after 5 minutes. Try a more specific question or a smaller dataset.",
            )
            return "\n\n".join(all_text)

        t = ev.type

        if t == "agent.message":
            # Post each agent message immediately as it arrives — this is the streaming.
            for b in ev.content:
                if b.type == "text" and b.text.strip():
                    all_text.append(b.text)
                    slack_text = mrkdwn.convert(b.text)
                    if len(slack_text) > 3900:
                        slack_text = slack_text[:3900] + "\n_(truncated)_"
                    try:
                        app.client.chat_postMessage(
                            channel=channel, thread_ts=thread_ts, text=slack_text
                        )
                    except Exception as exc:
                        logging.warning(f"Failed to post agent message: {exc}")

        elif t == "session.status_idle":
            break

        elif t == "session.error":
            err = getattr(ev, "error", None)
            msg = getattr(err, "message", str(err)) if err else "Unknown session error"
            app.client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                text=f"Analysis error: {msg}",
            )
            return "\n\n".join(all_text)

        elif t == "session.status_terminated":
            app.client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                text=f"Session terminated unexpectedly. Trace: https://platform.claude.com/sessions/{session_id}",
            )
            return "\n\n".join(all_text)

    # Mark the progress message done.
    if progress_ts:
        try:
            app.client.chat_update(channel=channel, ts=progress_ts, text="✅ Analysis complete.")
        except Exception:
            pass

    if not all_text:
        app.client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text="Analysis ran but produced no text output. Check the session trace: "
                 f"https://platform.claude.com/sessions/{session_id}",
        )

    # Upload generated files (report.html, slides.pptx, analysis.xlsx, charts…).
    try:
        outputs = client.beta.files.list(scope_id=session_id, betas=["managed-agents-2026-04-01"])
        for f in outputs.data:
            if not f.downloadable:
                continue
            content = client.beta.files.download(f.id).read()
            app.client.files_upload_v2(
                channel=channel, thread_ts=thread_ts, filename=f.filename, content=content
            )
    except Exception as exc:
        logging.warning(f"File upload failed: {exc}")

    return "\n\n".join(all_text)


# ── Thread reply handler ──────────────────────────────────────────────────────

@app.event("message")
def on_thread_reply(event, ack):
    ack()
    thread_ts = event.get("thread_ts")
    if event.get("subtype"):
        return
    if not thread_ts or event.get("bot_id") or thread_ts not in thread_sessions:
        return
    # Skip re-mentions — on_mention handles those.
    text = event.get("text", "").strip()
    if not text or re.search(r"<@[^>]+>", text):
        return
    threading.Thread(
        target=continue_session,
        args=(thread_sessions[thread_ts], event["channel"], thread_ts, text),
    ).start()


def continue_session(session_id: str, channel: str, thread_ts: str, text: str) -> None:
    try:
        resp = app.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text="On it...")
        progress_ts = resp.get("ts")
        with_retry(
            lambda: client.beta.sessions.events.send(
                session_id,
                events=[{"type": "user.message", "content": [{"type": "text", "text": text}]}],
            )
        )
        relay_stream(session_id, channel, thread_ts, progress_ts)
    except Exception as exc:
        app.client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=f"Analysis failed: {type(exc).__name__}: {exc}",
        )


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("Starting bot...")
    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start()
