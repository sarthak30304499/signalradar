# YC Live Buying-Signal Radar

Zero-cost B2B buying-signal radar for Y Combinator startups. Scans public **Hacker News** (Algolia API), **Reddit** (public Search RSS), and **GitHub Issues** (Search API), scores buying intent with the unlimited **Zero-API Local Intent Engine** (`app/local_scorer.py`)—with optional Gemini pre-filter refinement—drafts helpful replies, generates a 4-line YC Founder cold DM, and runs headlessly on **GitHub Actions** every morning at 8:00 AM EST.

## Quick Start (Zero API Keys Required)

1. **Create virtual environment & install dependencies:**
   ```bash
   python -m venv venv
   # Windows PowerShell:
   .\venv\Scripts\Activate.ps1
   # macOS/Linux:
   source venv/bin/activate

   pip install -r requirements.txt
   ```

2. **Optional environment variables (`.env`):**
   Works out of the box with no keys via the Zero-API Local Intent Engine. Optionally configure `.env` (`cp .env.example .env`):
   - `GEMINI_API_KEY`: Optional LLM refinement (runs after local pre-filtering `score >= 5`).
   - `GITHUB_TOKEN`: Increases GitHub Issues search rate limits.
   - `SLACK_WEBHOOK_URL`: Default Slack Incoming Webhook URL.
   - `REDDIT_USER_AGENT`: Custom User-Agent string for Reddit public RSS requests.

3. **Run the Web Dashboard:**
   ```bash
   uvicorn app.main:app --reload
   ```
   Open `http://127.0.0.1:8000` in your browser.

## Headless CLI & 24/7 GitHub Actions

1. Save a target configuration from the dashboard into `targets/<slug>.json`.
2. Test locally:
   ```bash
   python cli.py --config targets/<slug>.json --dry-run
   ```
3. Push this repository to GitHub and optionally configure repository secrets:
   - `SLACK_WEBHOOK_URL` (optional if saved per target, recommended as secret)
   - `GEMINI_API_KEY` (optional; Zero-API Local Engine runs automatically if omitted)
   - `GITHUB_TOKEN` is automatically provided by GitHub Actions.

The workflow in `.github/workflows/daily_radar.yml` runs daily at **8:00 AM EST (`0 13 * * *`)** and supports manual triggers via `workflow_dispatch`, committing updated `data/seen_*.json` deduplication state back to the repository.
