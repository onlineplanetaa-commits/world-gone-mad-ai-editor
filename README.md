# World Gone Mad AI Editor

A research and editorial assistant for the public Telegram channel **World Gone Mad**.

## What it does

- Searches Google News RSS, Bing News RSS, Rambler's latest-news RSS, and category-specific specialist publisher queries.
- Includes dedicated paranormal, UFO, archaeology, science, strange-events and disaster topic searches.
- Searches YouTube videos by category and publication date when a YouTube Data API key is configured.
- Filters out ua-stena.info and common gaming/entertainment noise from research results.
- Lets the editor open the original report and review publication details.
- Provides a checklist for checking dates, sources, evidence and uncertainty.
- Can generate an English Telegram draft using an optional OpenAI API key.
- Keeps source links separate from the post text.

## What it does not do

- Does not connect to Telegram or request a Telegram login.
- Does not publish, comment, message, subscribe, react or invite users.
- Does not connect to Reddit.
- Does not link to ua-stena.info.
- Does not guarantee that feed results are accurate. The editor must verify each story.

## Deploy the lightweight web version on Render

The Render version uses Flask and simple HTML pages rather than the Streamlit interface.

1. Sign in at https://render.com/ with GitHub.
2. Choose **New** → **Blueprint**.
3. Connect the repository `onlineplanetaa-commits/world-gone-mad-ai-editor`.
4. Keep branch `main`; Render reads `render.yaml` automatically.
5. Review the single web service and click **Deploy Blueprint**.

If creating a Web Service manually instead, use:
- Runtime: Python
- Build command: `pip install -r requirements-render.txt`
- Start command: `gunicorn web_app:app`
- Health check path: `/health`
- Instance type: Free

Free Render services sleep after 15 minutes without traffic and may take about a minute to wake. Free services have other usage limits; see https://render.com/docs/free.

## Original Streamlit version

The original Streamlit app remains in `app.py`. It can still be run locally with:

```bash
pip install -r requirements.txt
streamlit run app.py
```

## Enable YouTube video search

YouTube search attempts to read public YouTube search results without a key. This fallback can be limited or blocked by YouTube, and upload-date precision may vary. For more reliable search and exact publication-date filtering, enable YouTube Data API v3 in Google Cloud and add `YOUTUBE_API_KEY` in the Render service Environment settings. Never commit the key to GitHub. If both methods are unavailable, the editor provides a direct YouTube topic-search link.

## Enable AI draft generation

AI drafting requires an OpenAI API key and may incur API charges. It is optional.

For the Render version, add an environment variable named `OPENAI_API_KEY` in the service's Environment settings. Never commit API keys to GitHub. Without a key, RSS research and the editorial checklist still work.

## Editorial rule

Treat RSS results as story leads, not established facts. Open the original report, verify dates and claims, and seek independent confirmation before publishing. Clearly label uncertainty and never invent details.

## Daily research shortlist

GitHub Actions builds a shortlist automatically every day at 06:15 UTC (08:15 in Ukraine during winter time; 09:15 during summer time). It also runs when `daily_research.py` or its workflow changes, and can be started manually.

To start it manually:

1. Open the repository's **Actions** tab.
2. Select **Daily research shortlist**.
3. Choose **Run workflow**, then confirm.
4. Open the `daily-shortlist/` folder on the `main` branch after the run finishes.

Each run saves a dated Markdown file containing up to 15 candidate stories from the previous 24 hours. The workflow uses public Google News and Bing News RSS, specialist publisher searches, and Rambler RSS. It does not need an OpenAI API key. It does not publish anything to Telegram. The shortlist is a research queue, not fact-checking; verify original reports and independent sources before using a story.

If no workflow runs appear, check the repository's **Settings → Actions → General** and make sure Actions are enabled and allowed to run.
