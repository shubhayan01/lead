"""
Lead Automation Agent
=====================
Reads a CSV of lead websites, runs a professional SEO/marketing audit on each
site, extracts contact info, and uses Groq AI to generate a grounded,
expert-level sales pitch (cold email + call script + objection handling)
that sells ONLY the services described in offer.md.

Usage:
    python lead_agent.py leads.csv

Output:
    leads_enriched.csv  - THE database. Original data + contacts + audit +
                          pitch columns + a full_data JSON column that holds
                          the complete structured record (used by index.html)

Resumable: re-running skips leads already in the output file.
"""

import csv
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------- config ---

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")
REQUEST_TIMEOUT = 20
DELAY_BETWEEN_LEADS = 2  # seconds, be polite to target sites
MAX_SITE_TEXT = 4500     # chars of site text sent to the AI

BASE_DIR = Path(__file__).parent
PITCHES_DIR = BASE_DIR / "pitches"   # legacy output — only read for migration
DEFAULT_DB = BASE_DIR / "leads_enriched.csv"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    )
}

OUTPUT_COLUMNS = [
    "status", "final_url", "business_name", "emails", "phones",
    "contact_page", "has_contact_form", "socials",
    "audit_score", "audit_grade", "top_issues",
    "business_summary", "pain_points", "recommended_agents", "pitch_angle",
    "cold_email_subject", "cold_email_body", "call_script",
    "processed_at", "full_data",
]

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
PHONE_RE = re.compile(r"[+(]?\d[\d\s().-]{7,}\d")
BAD_EMAIL_PARTS = ("example.", "sentry", "wixpress", "@2x", ".png", ".jpg",
                   ".webp", ".gif", "yourdomain", "email.com", "domain.com")
SOCIAL_HOSTS = ("linkedin.com", "facebook.com", "instagram.com",
                "twitter.com", "x.com", "youtube.com")
BOOKING_HOSTS = ("calendly.com", "cal.com", "hubspot.com/meetings",
                 "savvycal.com", "tidycal.com", "book", "appointment")
BLOG_HINTS = ("blog", "news", "insights", "articles", "resources")


def load_env():
    """Load KEY=VALUE pairs from a .env file next to this script."""
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, val = line.partition("=")
                os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def load_offer():
    offer_file = BASE_DIR / "offer.md"
    if not offer_file.exists():
        sys.exit("ERROR: offer.md not found. Describe your services in offer.md first.")
    text = offer_file.read_text(encoding="utf-8").strip()
    if "REPLACE THIS" in text:
        print("WARNING: offer.md still contains placeholder text. "
              "Edit it with your real agent descriptions for better pitches.\n")
    return text


# ------------------------------------------------------------- scraping ---

def normalize_url(raw):
    raw = raw.strip()
    if not raw:
        return None
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    return raw


def fetch(url):
    resp = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    return resp


def visible_text(soup):
    for tag in soup(["script", "style", "noscript", "svg", "iframe"]):
        tag.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" ")).strip()


def find_contact_page(soup, base_url):
    for a in soup.find_all("a", href=True):
        href = a["href"].lower()
        label = a.get_text(" ").lower()
        if "contact" in href or "contact" in label or "get in touch" in label:
            return urljoin(base_url, a["href"])
    return None


def extract_contacts(soup, page_text, base_url):
    emails = set()
    for m in EMAIL_RE.findall(page_text):
        low = m.lower()
        if not any(bad in low for bad in BAD_EMAIL_PARTS):
            emails.add(low)
    for a in soup.find_all("a", href=True):
        if a["href"].lower().startswith("mailto:"):
            addr = a["href"][7:].split("?")[0].strip().lower()
            if addr and not any(bad in addr for bad in BAD_EMAIL_PARTS):
                emails.add(addr)

    phones = set()
    for a in soup.find_all("a", href=True):
        if a["href"].lower().startswith("tel:"):
            phones.add(a["href"][4:].strip())
    for match in PHONE_RE.finditer(page_text):
        m = match.group(0).strip()
        digits = re.sub(r"\D", "", m)
        if not (8 <= len(digits) <= 15):
            continue
        # only trust regex matches that look/read like phone numbers,
        # otherwise dates and ID numbers slip through
        context = page_text[max(0, match.start() - 40):match.start()].lower()
        looks_like_phone = m.startswith(("+", "(")) or any(
            w in context for w in ("phone", "tel", "call", "mobile", "whatsapp", "fax"))
        if looks_like_phone:
            phones.add(m)
            if len(phones) >= 3:
                break

    socials = set()
    for a in soup.find_all("a", href=True):
        host = urlparse(urljoin(base_url, a["href"])).netloc.lower()
        if any(s in host for s in SOCIAL_HOSTS):
            socials.add(urljoin(base_url, a["href"]).split("?")[0])

    has_form = bool(soup.find("form") and soup.find("textarea"))
    return emails, phones, socials, has_form


def scan_website(url):
    """Return a dict of everything we learned about the site."""
    result = {"final_url": "", "site_text": "", "title": "",
              "emails": set(), "phones": set(), "socials": set(),
              "contact_page": "", "has_contact_form": False,
              "resp": None, "soup": None, "load_time": 0.0, "page_kb": 0}

    t0 = time.time()
    resp = fetch(url)
    result["load_time"] = round(time.time() - t0, 2)
    result["page_kb"] = round(len(resp.content) / 1024)
    result["final_url"] = resp.url
    result["resp"] = resp
    soup = BeautifulSoup(resp.text, "html.parser")
    # keep an unmodified copy for the audit before visible_text() strips tags
    audit_soup = BeautifulSoup(resp.text, "html.parser")
    result["soup"] = audit_soup
    result["title"] = soup.title.get_text(strip=True) if soup.title else ""
    text = visible_text(soup)
    result["site_text"] = text[:MAX_SITE_TEXT]
    result["word_count"] = len(text.split())

    emails, phones, socials, has_form = extract_contacts(soup, text, resp.url)
    result["emails"] |= emails
    result["phones"] |= phones
    result["socials"] |= socials
    result["has_contact_form"] = has_form

    contact_url = find_contact_page(soup, resp.url)
    if contact_url and urlparse(contact_url).netloc == urlparse(resp.url).netloc:
        result["contact_page"] = contact_url
        try:
            c_resp = fetch(contact_url)
            c_soup = BeautifulSoup(c_resp.text, "html.parser")
            c_text = visible_text(c_soup)
            emails, phones, socials, has_form = extract_contacts(c_soup, c_text, contact_url)
            result["emails"] |= emails
            result["phones"] |= phones
            result["socials"] |= socials
            result["has_contact_form"] = result["has_contact_form"] or has_form
        except requests.RequestException:
            pass  # contact page failed, homepage data is enough

    return result


# ------------------------------------------------------------ pro audit ---
#
# Every check is objectively measured from the site itself — nothing is
# guessed by the AI. Each failing check names the agent (from offer.md)
# that fixes it, which is what grounds the pitch.

def _quietly_fetch(url):
    try:
        resp = requests.get(url, headers=HEADERS, timeout=10)
        if resp.status_code < 400:
            return resp
    except requests.RequestException:
        pass
    return None


def _find_blog_url(soup, base_url):
    for a in soup.find_all("a", href=True):
        href = a["href"].lower()
        path = urlparse(urljoin(base_url, a["href"])).path.lower().strip("/")
        first = path.split("/")[0] if path else ""
        if first in BLOG_HINTS or any(h == href.strip("/").split("/")[-1] for h in BLOG_HINTS):
            full = urljoin(base_url, a["href"])
            if urlparse(full).netloc == urlparse(base_url).netloc:
                return full
    return None


DATE_PATTERNS = [
    re.compile(r"\b(20[12]\d)-(\d{2})-(\d{2})"),                            # 2026-07-01
    re.compile(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2}),?\s+(20[12]\d)", re.I),  # July 1, 2026
    re.compile(r"\b(\d{1,2})\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(20[12]\d)", re.I),    # 1 July 2026
]
MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}


def _latest_date_on_page(html):
    """Best-effort: newest (year, month) mentioned in date-looking strings."""
    latest = None
    for m in re.finditer(r'datetime="(20[12]\d)-(\d{2})', html):
        cand = (int(m.group(1)), int(m.group(2)))
        latest = max(latest, cand) if latest else cand
    text = re.sub(r"<[^>]+>", " ", html)
    for m in DATE_PATTERNS[0].finditer(text):
        cand = (int(m.group(1)), int(m.group(2)))
        latest = max(latest, cand) if latest else cand
    for pat in DATE_PATTERNS[1:]:
        for m in pat.finditer(text):
            month_word = re.match(r"[A-Za-z]+", m.group(0).strip())
            year = int(m.group(2))
            month = MONTHS.get(month_word.group(0)[:3].lower(), 1) if month_word else 1
            # pattern "1 July 2026" has day first; month word is inside the match
            word = re.search(r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)", m.group(0), re.I)
            if word:
                month = MONTHS[word.group(0)[:3].lower()]
            cand = (year, month)
            latest = max(latest, cand) if latest else cand
    return latest


def run_pro_audit(scan):
    """Run measurable SEO/content/conversion checks. Returns dict with
    checks list, per-category scores, overall 0-100 score and grade."""
    soup = scan["soup"]
    resp = scan["resp"]
    url = scan["final_url"]
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    html = resp.text
    checks = []

    def add(cid, category, label, status, detail, agent=None, weight=2):
        checks.append({"id": cid, "category": category, "label": label,
                       "status": status, "detail": detail,
                       "fix_agent": agent, "weight": weight})

    # ---------------- technical ----------------
    add("https", "Technical", "HTTPS enabled",
        "pass" if parsed.scheme == "https" else "fail",
        "Site served over HTTPS" if parsed.scheme == "https"
        else "Site is NOT on HTTPS — ranking and trust penalty", None, 3)

    lt = scan["load_time"]
    add("speed", "Technical", "Server response time",
        "pass" if lt < 1.5 else ("warn" if lt < 3.5 else "fail"),
        f"Homepage responded in {lt}s ({scan['page_kb']} KB HTML)", None, 2)

    viewport = soup.find("meta", attrs={"name": "viewport"})
    add("viewport", "Technical", "Mobile viewport meta",
        "pass" if viewport else "fail",
        "Viewport meta present — mobile friendly baseline" if viewport
        else "No viewport meta tag — page may render broken on mobile", None, 2)

    robots = _quietly_fetch(origin + "/robots.txt")
    robots_ok = robots is not None and "<html" not in robots.text[:200].lower()
    add("robots", "Technical", "robots.txt",
        "pass" if robots_ok else "fail",
        "robots.txt found" if robots_ok else "No robots.txt — crawler guidance missing", None, 1)

    sitemap_ok = False
    if robots_ok and "sitemap" in robots.text.lower():
        sitemap_ok = True
    else:
        sm = _quietly_fetch(origin + "/sitemap.xml")
        sitemap_ok = sm is not None and ("<urlset" in sm.text[:500] or "<sitemapindex" in sm.text[:500])
    add("sitemap", "Technical", "XML sitemap",
        "pass" if sitemap_ok else "fail",
        "Sitemap found" if sitemap_ok
        else "No XML sitemap found — Google may miss or delay indexing pages", "SCRIBE", 2)

    canonical = soup.find("link", rel=lambda v: v and "canonical" in v)
    add("canonical", "Technical", "Canonical tag",
        "pass" if canonical else "warn",
        "Canonical URL declared" if canonical
        else "No canonical tag — duplicate-content risk", "SCRIBE", 1)

    favicon = soup.find("link", rel=lambda v: v and "icon" in " ".join(v).lower() if isinstance(v, list) else v and "icon" in v.lower())
    add("favicon", "Technical", "Favicon",
        "pass" if favicon else "warn",
        "Favicon set" if favicon else "No favicon — looks unfinished in tabs & SERPs", None, 1)

    # ---------------- on-page SEO ----------------
    title = scan["title"]
    if not title:
        t_status, t_detail = "fail", "MISSING title tag — the #1 on-page ranking element"
    elif 30 <= len(title) <= 60:
        t_status, t_detail = "pass", f'Title OK ({len(title)} chars): "{title[:70]}"'
    else:
        t_status = "warn"
        t_detail = (f'Title is {len(title)} chars (ideal 30-60) — '
                    f'{"gets truncated in Google" if len(title) > 60 else "too short to target keywords"}: "{title[:70]}"')
    add("title", "On-Page SEO", "Title tag", t_status, t_detail, "SCRIBE", 3)

    md = soup.find("meta", attrs={"name": "description"})
    md_content = (md.get("content") or "").strip() if md else ""
    if not md_content:
        m_status, m_detail = "fail", "MISSING meta description — Google writes its own snippet, killing click-through rate"
    elif 70 <= len(md_content) <= 160:
        m_status, m_detail = "pass", f"Meta description OK ({len(md_content)} chars)"
    else:
        m_status = "warn"
        m_detail = f"Meta description is {len(md_content)} chars (ideal 70-160)"
    add("meta_desc", "On-Page SEO", "Meta description", m_status, m_detail, "SCRIBE", 3)

    h1s = soup.find_all("h1")
    if len(h1s) == 1:
        h_status, h_detail = "pass", f'One H1: "{h1s[0].get_text(strip=True)[:70]}"'
    elif not h1s:
        h_status, h_detail = "fail", "No H1 heading — page has no declared topic for Google"
    else:
        h_status, h_detail = "warn", f"{len(h1s)} H1 tags — dilutes topical focus (should be exactly 1)"
    add("h1", "On-Page SEO", "H1 heading", h_status, h_detail, "SCRIBE", 3)

    h2s = soup.find_all("h2")
    add("headings", "On-Page SEO", "Heading structure",
        "pass" if h2s else "warn",
        f"{len(h2s)} H2 subheadings found" if h2s
        else "No H2 subheadings — content lacks scannable structure", "SCRIBE", 1)

    imgs = soup.find_all("img")
    if imgs:
        with_alt = sum(1 for i in imgs if (i.get("alt") or "").strip())
        pct = round(100 * with_alt / len(imgs))
        a_status = "pass" if pct >= 80 else ("warn" if pct >= 50 else "fail")
        a_detail = f"{with_alt}/{len(imgs)} images have alt text ({pct}%)"
    else:
        a_status, a_detail = "pass", "No images on homepage"
    add("alt", "On-Page SEO", "Image alt text", a_status, a_detail, "SCRIBE", 2)

    ld_types = []
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or "")
            items = data if isinstance(data, list) else [data]
            for it in items:
                if isinstance(it, dict):
                    t = it.get("@type")
                    ld_types += t if isinstance(t, list) else [t]
        except (json.JSONDecodeError, TypeError):
            continue
    ld_types = [t for t in ld_types if t]
    add("schema", "On-Page SEO", "Structured data (schema.org)",
        "pass" if ld_types else "fail",
        f"JSON-LD found: {', '.join(map(str, ld_types[:5]))}" if ld_types
        else "No structured data — invisible to rich results & weaker for AI search (ChatGPT/Perplexity citations)",
        "SCRIBE", 3)

    og_title = soup.find("meta", property="og:title")
    og_image = soup.find("meta", property="og:image")
    og_ok = bool(og_title and og_image)
    add("og", "On-Page SEO", "Open Graph tags",
        "pass" if og_ok else ("warn" if og_title or og_image else "fail"),
        "og:title + og:image present" if og_ok
        else "Incomplete/missing OG tags — links look broken when shared on LinkedIn/social",
        "SCRIBE", 1)

    wc = scan.get("word_count", 0)
    add("word_count", "On-Page SEO", "Homepage content depth",
        "pass" if wc >= 500 else ("warn" if wc >= 250 else "fail"),
        f"{wc} words of visible text" + ("" if wc >= 500 else " — thin content, hard to rank"),
        "SCRIBE", 2)

    # ---------------- content engine ----------------
    blog_url = _find_blog_url(soup, url)
    add("blog", "Content", "Blog / resources section",
        "pass" if blog_url else "fail",
        f"Blog found: {blog_url}" if blog_url
        else "No blog/resources section — zero organic content engine, competitors capture that search traffic",
        "SAGE", 3)

    if blog_url:
        blog_resp = _quietly_fetch(blog_url)
        latest = _latest_date_on_page(blog_resp.text) if blog_resp else None
        if latest:
            now = datetime.now()
            months_old = (now.year - latest[0]) * 12 + (now.month - latest[1])
            f_status = "pass" if months_old <= 2 else ("warn" if months_old <= 6 else "fail")
            f_detail = f"Newest post dated {latest[0]}-{latest[1]:02d} (~{months_old} month(s) old)"
            if months_old > 2:
                f_detail += " — stale content signals an abandoned site to Google"
        else:
            f_status, f_detail = "warn", "Could not find post dates — publishing cadence unclear"
        add("blog_fresh", "Content", "Content freshness", f_status, f_detail, "SCRIBE", 3)

    internal = 0
    for a in soup.find_all("a", href=True):
        netloc = urlparse(urljoin(url, a["href"])).netloc
        if netloc == parsed.netloc:
            internal += 1
    add("internal_links", "Content", "Internal linking",
        "pass" if internal >= 10 else ("warn" if internal >= 4 else "fail"),
        f"{internal} internal links on homepage" + ("" if internal >= 10 else " — weak site architecture for crawling & authority flow"),
        "SAGE", 2)

    # ---------------- conversion ----------------
    add("form", "Conversion", "Contact form",
        "pass" if scan["has_contact_form"] else "fail",
        "Contact form present" if scan["has_contact_form"]
        else "No contact form found — visitors have no low-friction way to convert",
        "NOVA", 2)

    booking = any(any(b in (a.get("href") or "").lower() for b in BOOKING_HOSTS)
                  for a in soup.find_all("a", href=True))
    add("booking", "Conversion", "Meeting booking link",
        "pass" if booking else "warn",
        "Direct booking link found (Calendly-style)" if booking
        else "No direct meeting-booking link — extra friction for hot leads",
        "NOVA", 1)

    add("phone", "Conversion", "Phone number visible",
        "pass" if scan["phones"] else "warn",
        "Phone number visible" if scan["phones"] else "No phone number found on site",
        "NOVA", 1)

    email_capture = bool(soup.find("input", attrs={"type": "email"}))
    add("email_capture", "Conversion", "Email capture / newsletter",
        "pass" if email_capture else "warn",
        "Email capture field present" if email_capture
        else "No email capture — traffic leaves without entering any follow-up funnel",
        "NOVA", 1)

    add("socials", "Conversion", "Social profiles linked",
        "pass" if scan["socials"] else "warn",
        f"{len(scan['socials'])} social profile(s) linked" if scan["socials"]
        else "No social profiles linked", None, 1)

    # ---------------- scoring ----------------
    val = {"pass": 1.0, "warn": 0.5, "fail": 0.0}
    total_w = sum(c["weight"] for c in checks)
    earned = sum(c["weight"] * val[c["status"]] for c in checks)
    score = round(100 * earned / total_w) if total_w else 0
    grade = ("A" if score >= 90 else "B" if score >= 75 else
             "C" if score >= 60 else "D" if score >= 45 else "F")

    categories = {}
    for c in checks:
        cat = categories.setdefault(c["category"], {"earned": 0.0, "total": 0.0})
        cat["earned"] += c["weight"] * val[c["status"]]
        cat["total"] += c["weight"]
    cat_scores = {k: round(100 * v["earned"] / v["total"]) for k, v in categories.items()}

    issues = [c for c in checks if c["status"] in ("fail", "warn")]
    issues.sort(key=lambda c: (c["status"] != "fail", -c["weight"]))

    return {"checks": checks, "score": score, "grade": grade,
            "category_scores": cat_scores, "issues": issues}


# ------------------------------------------------------------- AI pitch ---

PROMPT_TEMPLATE = """You are an elite B2B outreach strategist and top-1% SDR. \
You write outreach that gets replies because it is specific, grounded in real \
audit data, and never sounds like a template.

MY SERVICES (this is the ONLY thing I sell — never invent services, features, \
pricing, or guarantees that are not written here):
{offer}

THE LEAD ({url}), page title: "{title}"

VERIFIED AUDIT RESULTS (measured directly from their website — these are FACTS, \
overall score {score}/100, grade {grade}):
{audit_findings}

SITE CONTENT (what their website says):
{site_text}

STRICT RULES:
1. Ground everything: every claim about the lead MUST come from the audit \
findings or site content above. Never invent problems they don't have.
2. Sell ONLY the agents in MY SERVICES, by their exact names. Map each pain \
point to the ONE agent that fixes it (the audit already suggests fix_agent).
3. Reference at least 2 concrete audit findings with their real details/numbers.
4. Banned phrases: "I hope this finds you well", "quick question", "just \
following up", "revolutionize", "game-changer", "cutting-edge", "streamline \
your workflow", "in today's fast-paced world", "unlock", "take X to the next level".
5. Cold email: under 140 words, subject under 6 words (lowercase, curiosity or \
specific-finding style), first line proves I actually looked at their site, one \
CTA only. Write like a busy expert peer, not a marketer.
6. Call script: 60-90 seconds spoken, natural, permission-based opener, one \
specific audit finding, one agent as the fix, soft 15-minute-demo ask. No \
placeholder brackets anywhere.
7. Tone everywhere: confident, consultative, peer-to-peer. Diagnose like a \
doctor, don't beg like a vendor.

Respond with ONLY a JSON object with these exact keys:
{{
  "business_name": "their company name",
  "business_summary": "2-3 sentences: what they do, who they serve, their scale",
  "pain_points": ["3-5 pains, each citing a specific audit finding and its business cost"],
  "recommended_agents": [{{"agent": "SAGE|SCRIBE|NOVA", "reason": "1 sentence tying THIS agent to a specific audit finding"}}],
  "pitch_angle": "2-3 sentences: the single strongest hook, referencing the most damaging audit finding",
  "cold_email_subject": "subject line",
  "cold_email_body": "the email body, ending with a soft CTA and a signature placeholder-free sign-off",
  "call_script": "the 60-90 second cold-call script",
  "discovery_questions": ["3 questions to ask on the call that expose the cost of the audited problems"],
  "objection_handlers": [{{"objection": "likely objection", "response": "confident 2-sentence response grounded in the audit or my services"}}]
}}"""


def format_audit_for_prompt(audit):
    lines = []
    for c in audit["checks"]:
        mark = {"pass": "OK", "warn": "WARN", "fail": "FAIL"}[c["status"]]
        agent = f" [fix_agent: {c['fix_agent']}]" if c["fix_agent"] and c["status"] != "pass" else ""
        lines.append(f"- [{mark}] {c['category']} / {c['label']}: {c['detail']}{agent}")
    for cat, sc in audit["category_scores"].items():
        lines.append(f"* Category score — {cat}: {sc}/100")
    return "\n".join(lines)


def groq_analyze(api_key, offer, scan, audit):
    prompt = PROMPT_TEMPLATE.format(
        offer=offer,
        url=scan["final_url"],
        title=scan["title"],
        score=audit["score"],
        grade=audit["grade"],
        audit_findings=format_audit_for_prompt(audit),
        site_text=scan["site_text"],
    )
    payload = {
        "model": GROQ_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.6,
        "response_format": {"type": "json_object"},
    }
    for attempt in range(4):
        resp = requests.post(
            GROQ_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
            timeout=60,
        )
        if resp.status_code == 429:
            wait = 15 * (attempt + 1)
            print(f"    Groq rate limit, waiting {wait}s...")
            time.sleep(wait)
            continue
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            match = re.search(r"\{.*\}", content, re.DOTALL)
            if match:
                return json.loads(match.group(0))
            raise
    raise RuntimeError("Groq API kept rate-limiting after 4 attempts")


# ------------------------------------------------------------------ CSV ---

def detect_url_column(fieldnames, first_row):
    for name in fieldnames:
        if name and name.strip().lower() in ("website", "url", "link", "site",
                                             "website url", "web", "domain"):
            return name
    for name in fieldnames:  # fall back: first column whose value looks like a URL
        val = (first_row.get(name) or "").strip().lower()
        if val.startswith("http") or ("." in val and " " not in val and "@" not in val):
            return name
    sys.exit("ERROR: could not find a website/URL column in the CSV. "
             "Name the column 'website' or 'url'.")


def slugify(url):
    return re.sub(r"[^a-z0-9]+", "-", urlparse(url).netloc.lower()).strip("-") or "lead"


# ------------------------------------------------------- CSV database ---
#
# leads_enriched.csv IS the database. Human-readable columns for Excel,
# plus a full_data column holding the complete JSON record per lead.

def db_load(db_path=None):
    """Return (fieldnames, rows) from the CSV database."""
    db_path = Path(db_path) if db_path else DEFAULT_DB
    if not db_path.exists():
        return [], []
    with open(db_path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows = [r for r in reader if any((v or "").strip() for v in r.values())]
        return list(reader.fieldnames or []), rows


def db_save(fieldnames, rows, db_path=None):
    db_path = Path(db_path) if db_path else DEFAULT_DB
    with open(db_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def migrate_pitches_to_db(db_path=None):
    """One-time: fold legacy pitches/*.json files into the CSV database so
    the sheet is the single source of truth. Safe to call every startup."""
    fieldnames, rows = db_load(db_path)
    legacy = {}
    if PITCHES_DIR.exists():
        for f in PITCHES_DIR.glob("*.json"):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                legacy[data["slug"]] = data
            except (json.JSONDecodeError, OSError, KeyError):
                continue

    changed = False
    if not fieldnames:
        fieldnames = ["website"]
    for col in OUTPUT_COLUMNS:
        if col not in fieldnames:
            fieldnames.append(col)
            changed = True

    seen_slugs = set()
    for row in rows:
        if (row.get("full_data") or "").strip():
            try:
                seen_slugs.add(json.loads(row["full_data"])["slug"])
            except (json.JSONDecodeError, KeyError):
                pass
            continue
        url = (row.get("final_url") or row.get("website") or row.get("url") or "").strip()
        slug = slugify(normalize_url(url)) if url else ""
        if slug in legacy:
            row["full_data"] = json.dumps(legacy[slug], ensure_ascii=False)
            row["processed_at"] = legacy[slug].get("processed_at", "")
            seen_slugs.add(slug)
            changed = True

    for slug, data in legacy.items():
        if slug not in seen_slugs:
            rows.append({
                "website": data.get("url", ""),
                "status": "ok",
                "final_url": data.get("url", ""),
                "processed_at": data.get("processed_at", ""),
                "full_data": json.dumps(data, ensure_ascii=False),
            })
            changed = True

    if changed:
        db_save(fieldnames, rows, db_path)
    return len(legacy)


# ------------------------------------------------------------- pipeline ---

def process_lead(url, offer, api_key):
    """Scan + audit + pitch a single lead. Returns (out_fields, lead_json)."""
    scan = scan_website(url)
    audit = run_pro_audit(scan)
    ai = groq_analyze(api_key, offer, scan, audit)

    top_issues = " | ".join(
        f"{c['label']}: {c['detail']}" for c in audit["issues"][:5])

    fields = {
        "status": "ok",
        "final_url": scan["final_url"],
        "business_name": ai.get("business_name", ""),
        "emails": "; ".join(sorted(scan["emails"])),
        "phones": "; ".join(sorted(scan["phones"])),
        "contact_page": scan["contact_page"],
        "has_contact_form": "yes" if scan["has_contact_form"] else "no",
        "socials": "; ".join(sorted(scan["socials"])),
        "audit_score": audit["score"],
        "audit_grade": audit["grade"],
        "top_issues": top_issues,
        "business_summary": ai.get("business_summary", ""),
        "pain_points": " | ".join(ai.get("pain_points", [])),
        "recommended_agents": " | ".join(
            f"{a.get('agent', '')}: {a.get('reason', '')}"
            for a in ai.get("recommended_agents", [])),
        "pitch_angle": ai.get("pitch_angle", ""),
        "cold_email_subject": ai.get("cold_email_subject", ""),
        "cold_email_body": ai.get("cold_email_body", ""),
        "call_script": ai.get("call_script", ""),
    }

    lead_json = {
        "slug": slugify(scan["final_url"]),
        "url": scan["final_url"],
        "processed_at": datetime.now().isoformat(timespec="seconds"),
        "contacts": {
            "emails": sorted(scan["emails"]),
            "phones": sorted(scan["phones"]),
            "socials": sorted(scan["socials"]),
            "contact_page": scan["contact_page"],
            "has_contact_form": scan["has_contact_form"],
        },
        "audit": {
            "score": audit["score"],
            "grade": audit["grade"],
            "category_scores": audit["category_scores"],
            "checks": [{k: c[k] for k in
                        ("id", "category", "label", "status", "detail", "fix_agent")}
                       for c in audit["checks"]],
        },
        "ai": ai,
    }
    fields["processed_at"] = lead_json["processed_at"]
    fields["full_data"] = json.dumps(lead_json, ensure_ascii=False)
    return fields, lead_json


def run_pipeline(input_path, progress_cb=None):
    """Process every lead in the CSV. progress_cb(i, total, url, status) is
    called after each lead — used by the web UI."""
    load_env()
    api_key = os.environ.get("GROQ_API_KEY")
    if not api_key:
        raise RuntimeError("GROQ_API_KEY not set. Put it in the .env file.")

    input_path = Path(input_path)
    offer = load_offer()
    output_path = input_path.with_name(input_path.stem + "_enriched.csv")

    with open(input_path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows = [r for r in reader if any((v or "").strip() for v in r.values())]
        fieldnames = reader.fieldnames or []
    if not rows:
        raise RuntimeError("No data rows in the CSV.")

    url_col = detect_url_column(fieldnames, rows[0])

    # unify the database header (old files may predate new columns),
    # rewrite once, then append rows as they finish
    db_fields, db_rows = db_load(output_path)
    out_fields = list(dict.fromkeys(fieldnames + db_fields + OUTPUT_COLUMNS))
    db_save(out_fields, db_rows, output_path)
    done = {(r.get(url_col) or "").strip().lower() for r in db_rows}

    print(f"Leads: {len(rows)}  |  URL column: '{url_col}'  |  Model: {GROQ_MODEL}")
    print(f"Database: {output_path}\n")

    with open(output_path, "a", newline="", encoding="utf-8-sig") as out_f:
        writer = csv.DictWriter(out_f, fieldnames=out_fields, extrasaction="ignore")

        for i, row in enumerate(rows, 1):
            raw_url = (row.get(url_col) or "").strip()
            if not raw_url:
                continue
            if raw_url.lower() in done:
                print(f"[{i}/{len(rows)}] SKIP (already done): {raw_url}")
                if progress_cb:
                    progress_cb(i, len(rows), raw_url, "skipped")
                continue

            url = normalize_url(raw_url)
            print(f"[{i}/{len(rows)}] {url}")
            out_row = dict(row)
            status = "ok"

            try:
                fields, lead_json = process_lead(url, offer, api_key)
                out_row.update(fields)
                print(f"    audit {fields['audit_score']}/100 ({fields['audit_grade']})"
                      f"  |  {len(lead_json['contacts']['emails'])} email(s)"
                      f"  |  saved to database")
            except requests.RequestException as e:
                status = f"site error: {e.__class__.__name__}"
                out_row["status"] = status
                out_row["processed_at"] = datetime.now().isoformat(timespec="seconds")
                print(f"    FAILED to reach site: {e}")
            except Exception as e:
                status = f"error: {e.__class__.__name__}: {e}"
                out_row["status"] = status
                out_row["processed_at"] = datetime.now().isoformat(timespec="seconds")
                print(f"    ERROR: {e}")

            writer.writerow(out_row)
            out_f.flush()
            done.add(raw_url.lower())
            if progress_cb:
                progress_cb(i, len(rows), url, status)
            time.sleep(DELAY_BETWEEN_LEADS)

    print(f"\nDone. Database: {output_path}")
    return output_path


# ----------------------------------------------------------------- main ---

def main():
    if len(sys.argv) < 2:
        sys.exit("Usage: python lead_agent.py <leads.csv>")
    input_path = Path(sys.argv[1])
    if not input_path.exists():
        sys.exit(f"ERROR: file not found: {input_path}")
    try:
        run_pipeline(input_path)
    except RuntimeError as e:
        sys.exit(f"ERROR: {e}")


if __name__ == "__main__":
    main()
