# Slack Data Analyst Bot

AI-powered data analysis directly in Slack. Mention `@Databot` with a question or attach a CSV — get metrics, trends, charts, and a verified report back in the thread.

## How it works

```
User (@Databot + CSV)
        │
        ▼
  Slack Platform (Socket Mode WebSocket)
        │
        ▼
  Bot Process — Railway 24/7 (bot.py)
  ├── Downloads CSV from Slack → uploads to Anthropic Files API
  ├── Detects output format (pptx / xlsx / html / none)
  ├── Creates Managed Session with Analyst Agent
  ├── Sends question to session
  └── Streams agent responses → Slack thread
        │
        ├──▶ Anthropic Managed Session
        │    └── Claude Sonnet 4.6 + Python sandbox
        │        ├── pandas, plotly, matplotlib
        │        ├── python-pptx, openpyxl
        │        └── Generates HTML / PPTX / XLSX
        │
        └──▶ Accuracy Verification (separate Claude call)
             └── Full CSV + summary → Confidence: HIGH/MEDIUM/LOW
                        │
                        ▼
              Slack Thread Response
              ├── Analysis narrative (streamed live)
              ├── Output file attachment
              └── Accuracy check result
```

## Usage

| Ask | What you get |
|---|---|
| `@Databot what is our best month?` | Direct answer, no file needed |
| `@Databot analyse this data` + CSV | HTML report with charts + accuracy check |
| `@Databot create a presentation` + CSV | PowerPoint deck uploaded to thread |
| `@Databot build an Excel report` + CSV | Excel workbook with summary + findings sheets |

## Setup

### 1. Create the managed agent

```bash
python3 setup_agent.py
```

This creates the analyst environment and agent on the Anthropic platform and saves their IDs to `.env`.

### 2. Configure environment variables

```
ANTHROPIC_API_KEY=
SLACK_BOT_TOKEN=
SLACK_APP_TOKEN=
ANALYST_ENV_ID=       # written by setup_agent.py
ANALYST_AGENT_ID=     # written by setup_agent.py
ANALYST_AGENT_VERSION=
```

### 3. Run locally

```bash
python3 bot.py
```

### 4. Deploy to Railway

Connect this repo to Railway, add the 6 env vars in the Variables tab. Every `git push` to `main` auto-deploys.

## Tech stack

| Component | Role |
|---|---|
| Slack Bolt (Python) | Socket Mode — listens for mentions, posts messages, uploads files |
| Anthropic SDK | Managed Sessions API — cloud agent with Python runtime |
| Claude Sonnet 4.6 | Analyst agent (code execution) + verifier (accuracy check) |
| Anthropic Files API | CSV upload, output file download |
| Railway | Always-on hosting, auto-restart, GitHub auto-deploy |
