# Novus Lead Engine

Paste lead websites → get a **professional website audit** (25+ measured
checks), verified contact info, and an **expert-grade sales kit** per lead:
cold email, call script, discovery questions and objection handlers — all
selling ONLY the agents described in `offer.md`.

## One-time setup

```
pip install -r requirements.txt
copy .env.example .env      (then paste your Groq key into .env)
```

Get a free Groq API key at https://console.groq.com/keys

**Edit `offer.md`** — every pitch is grounded strictly in this file. The AI is
forbidden from inventing services, so keep it current.

## Run — Web UI (recommended)

```
python app.py
```

Open **http://127.0.0.1:5000** → paste URLs or upload a CSV → watch progress →
click any lead for its audit scorecard + copy-ready pitch.

The whole UI is one file: `index.html`. The whole database is one sheet:
`leads_enriched.csv` — close it in Excel before running (Excel locks it).

## Deploy to Render

The repo is Render-ready (`render.yaml` + `gunicorn`).

1. Push this folder to a GitHub repo (`.env` is git-ignored, so your key stays private).
2. In Render: **New +** → **Blueprint** → select the repo → **Apply**.
3. When prompted, paste your **`GROQ_API_KEY`** (from https://console.groq.com/keys).
4. Wait for the build; open the `onrender.com` URL Render gives you.

That's it — same UI, same workflow, now on the web.

**Data note:** the free plan's disk is ephemeral, so `leads_enriched.csv` resets
on each deploy/restart. To keep leads permanently, upgrade to a paid instance,
then uncomment the `disk:` block and the `DATA_DIR=/data` env var in `render.yaml`.

## Run — CLI

```
python lead_agent.py leads.csv
```

CSV needs a column named `website`, `url`, or `link`. Extra columns are kept.

## What the audit measures (nothing is guessed)

| Category | Checks |
|---|---|
| Technical | HTTPS, response time, mobile viewport, robots.txt, XML sitemap, canonical, favicon |
| On-Page SEO | Title tag length, meta description, H1 count, headings, image alt coverage %, schema.org JSON-LD, Open Graph, content depth |
| Content | Blog exists, newest post date (freshness), internal linking |
| Conversion | Contact form, booking link, visible phone, email capture, socials |

Each failing check is mapped to the agent (SAGE / SCRIBE / NOVA) that fixes
it — that mapping is what the pitch is built from.

## Output

| Output | What it is |
|---|---|
| `leads_enriched.csv` | **The database.** Contacts + audit score/grade + top issues + pain points + recommended agents + cold email + call script — plus a `full_data` column holding the complete structured record that feeds `index.html` |

Legacy `pitches/*.json` files are auto-migrated into the CSV on first app
start; the `pitches/` folder is no longer written to and can be deleted.

## Notes

- **Resumable** — re-running skips leads already processed. Deleting
  `leads_enriched.csv` fully re-runs, but that deletes the whole database.
- Failures don't stop the batch; unreachable sites get `status = site error`.
- Groq rate limits are retried with backoff. ~4–8 seconds per lead.
