"""Fetch Korea (Newsis) + Japan (NHK) headlines plus SAP-related news, rank them with
Gemini, publish a digest page to GitHub Pages, and email the full digest.

Run twice a day via GitHub Actions (see .github/workflows/news-digest.yml).
Requires env vars: GEMINI_API_KEY, PAGE_BASE_URL, GMAIL_ADDRESS, GMAIL_APP_PASSWORD
Optional: DIGEST_RECIPIENT (defaults to GMAIL_ADDRESS)
"""
import html
import json
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
from google import genai
from google.genai import errors as genai_errors
from google.genai import types

KST = ZoneInfo("Asia/Seoul")

# category label -> feed url
KOREA_FEEDS = {
    "정치": "https://newsis.com/RSS/politics.xml",
    "경제": "https://newsis.com/RSS/economy.xml",
    "사회": "https://newsis.com/RSS/society.xml",
    "국제": "https://newsis.com/RSS/international.xml",
}
JAPAN_FEEDS = {
    "정치": "https://www.nhk.or.jp/rss/news/cat4.xml",
    "경제": "https://www.nhk.or.jp/rss/news/cat5.xml",
    "사회": "https://www.nhk.or.jp/rss/news/cat1.xml",
    "국제": "https://www.nhk.or.jp/rss/news/cat6.xml",
}
ITEMS_PER_CATEGORY = 6

# (source name, feed url, language, needs keyword filter). SAP's own newsroom is all
# on-topic; everything else is a general feed we only keep the "SAP" articles from.
SAP_FEEDS = [
    ("SAP 재팬 뉴스룸", "https://news.sap.com/japan/feed/", "ja", False),
    ("ITmedia エンタープライズ", "https://rss.itmedia.co.jp/rss/2.0/enterprise.xml", "ja", True),
    ("日経xTECH", "https://xtech.nikkei.com/rss/index.rdf", "ja", True),
    ("ScanNetSecurity", "https://scan.netsecurity.ne.jp/rss/index.rdf", "ja", True),
    ("Security NEXT", "https://www.security-next.com/feed", "ja", True),
    ("ITmedia NEWS セキュリティ", "https://rss.itmedia.co.jp/rss/2.0/news_security.xml", "ja", True),
    ("@IT", "https://rss.itmedia.co.jp/rss/2.0/ait.xml", "ja", True),
    ("JPCERT/CC", "https://www.jpcert.or.jp/rss/jpcert.rdf", "ja", True),
    ("IPA", "https://www.ipa.go.jp/security/alert-rss.rdf", "ja", True),
    ("ビジネス+IT", "https://www.sbbit.jp/rss/HotTopics.rss", "ja", True),
    ("데일리시큐", "https://www.dailysecu.com/rss/allArticle.xml", "ko", True),
    ("뉴시스 정치", "https://newsis.com/RSS/politics.xml", "ko", True),
    ("뉴시스 경제", "https://newsis.com/RSS/economy.xml", "ko", True),
    ("뉴시스 사회", "https://newsis.com/RSS/society.xml", "ko", True),
    ("뉴시스 국제", "https://newsis.com/RSS/international.xml", "ko", True),
]
# Latin-letter lookarounds (not \b) so "SAPジャパン" / "SAP코리아" match but "Sapporo" doesn't.
SAP_PATTERN = re.compile(r"(?<![A-Za-z])SAP(?![A-Za-z])")
SAP_MATCH_CHARS = 300  # only look at title + lede, so a passing mention deep in a long article doesn't count
SAP_MAX_ITEMS = 12
SAP_MAX_PER_SOURCE = 4
SAP_MAX_AGE_DAYS = 14
SAP_SEEN_KEEP_DAYS = 45
SAP_STATE_PATH = Path("state/sap_seen.json")

# Best quality first; unknown/retired ids just 404 and get skipped.
GEMINI_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]


def fetch_items(feed_url: str, limit: int) -> list[dict]:
    parsed = feedparser.parse(feed_url)
    items = []
    for entry in parsed.entries[:limit]:
        items.append(
            {
                "title": entry.get("title", "").strip(),
                "link": entry.get("link", "").strip(),
                "summary": entry.get("summary", entry.get("description", "")).strip(),
            }
        )
    return items


def collect_source(feeds: dict[str, str]) -> dict[str, list[dict]]:
    return {category: fetch_items(url, ITEMS_PER_CATEGORY) for category, url in feeds.items()}


def strip_tags(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text))).strip()


def load_seen() -> dict[str, str]:
    try:
        return json.loads(SAP_STATE_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_seen(seen: dict[str, str], new_links: list[str], today: str) -> None:
    seen = {**seen, **{link: today for link in new_links}}
    keep_from = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=SAP_SEEN_KEEP_DAYS)).strftime("%Y-%m-%d")
    seen = {link: day for link, day in seen.items() if day >= keep_from}
    SAP_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    SAP_STATE_PATH.write_text(json.dumps(seen, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")


def collect_sap(seen: dict[str, str]) -> list[dict]:
    """New (not yet emailed) SAP-related articles from every SAP feed, newest first."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=SAP_MAX_AGE_DAYS)
    found: dict[str, tuple[datetime | None, dict]] = {}
    for source, url, lang, needs_filter in SAP_FEEDS:
        try:
            parsed = feedparser.parse(url, agent="Mozilla/5.0")
        except Exception as exc:  # one dead feed must not sink the whole digest
            print(f"SAP feed failed ({source}): {exc}", file=sys.stderr)
            continue
        for entry in parsed.entries:
            link = entry.get("link", "").strip()
            title = entry.get("title", "").strip()
            if not link or link in seen or link in found:
                continue
            summary = strip_tags(entry.get("summary", entry.get("description", "")))
            if needs_filter and not SAP_PATTERN.search(f"{title} {summary[:SAP_MATCH_CHARS]}"):
                continue
            published = None
            if entry.get("published_parsed"):
                published = datetime(*entry.published_parsed[:6], tzinfo=timezone.utc)
                if published < cutoff:
                    continue
            found[link] = (published, {"source": source, "lang": lang, "title": title, "link": link, "summary": summary[:400]})
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    picked: list[dict] = []
    per_source: dict[str, int] = {}
    for _, item in sorted(found.values(), key=lambda pair: pair[0] or oldest, reverse=True):
        if len(picked) >= SAP_MAX_ITEMS:
            break
        # SAP's own newsroom posts a lot of PR; cap each outlet so it can't crowd out the rest.
        if per_source.get(item["source"], 0) >= SAP_MAX_PER_SOURCE:
            continue
        per_source[item["source"]] = per_source.get(item["source"], 0) + 1
        picked.append(item)
    return [{"id": i, **item} for i, item in enumerate(picked)]


def merge_sap(model_items: list[dict], sap_items: list[dict]) -> list[dict]:
    """Take link/source from our own data by id, never from the model's echo of them."""
    by_id = {item["id"]: item for item in sap_items}
    merged = []
    for item in model_items:
        original = by_id.get(item.get("id"))
        if original:
            merged.append({**item, "link": original["link"], "source": original["source"]})
    return merged


def build_prompt(korea: dict, japan: dict, sap_items: list[dict], time_slot: str, date_str: str) -> str:
    payload = {"korea_raw": korea, "japan_raw": japan}
    sap_rules = ""
    sap_schema = ""
    if sap_items:
        payload["sap_raw"] = [{k: v for k, v in item.items() if k != "link"} for item in sap_items]
        sap_rules = """
SAP 관련 기사는 sap_raw에 따로 들어있어. 각 항목은 id, source(매체), lang(ja/ko), title, summary야. 결과의 "sap" 배열에 넣어줘.
- lang이 "ja"면 한국어로 번역하고, "ko"면 번역하지 마.
- SAP(독일 소프트웨어 기업, ERP/S4HANA 등)가 기사의 핵심 주제인 것만 남겨. SAP가 스쳐 지나가듯 언급됐거나, SAP가 다른 뜻의 약어로 쓰인 기사는 제외해.
- 항목은 id, importance, headline, context만 써줘 (link는 쓰지 마, 내가 id로 붙일 거야).
- SAP 중요도 기준: CVSS 9.0 이상·실제 악용 확인·긴급 패치 같은 심각한 취약점, 대형 계약·인수·실적·사업 방향 전환은 red. 일반 보안 패치 안내, 신제품·기능 발표, 업계 동향, 도입 사례는 orange. 행사 보고나 홍보성 기사는 white.
"""
        sap_schema = ',\n  "sap": [{"id": 0, "importance": "orange", "headline": "...", "context": ""}]'
    return f"""너는 한국어 뉴스 다이제스트 편집자야. 아래 JSON은 한국(뉴시스)과 일본(NHK) 뉴스 원문(제목/링크/요약)이야.
일본 기사는 일본어 그대로 들어있으니 한국어로 번역해줘. 한국 기사는 이미 한국어니까 번역하지 마.

각 기사에 대해 다음을 해줘:
1. importance: "red"(반드시 알아야 할 주요 뉴스) / "orange"(알아두면 좋음) / "white"(일반 동향) 중 하나로 판단
2. headline: 한국어 헤드라인 (일본 기사는 번역, 한국 기사는 원문 유지, 너무 길면 자연스럽게 축약)
3. context: importance가 "red"인 기사만, 왜 중요한지/배경을 1문장으로 작성. red가 아니면 빈 문자열("")
4. link: 원문 링크 그대로

중요도 판단 기준: 사상자·인명피해·대형 재난, 정상회담·전쟁·외교 갈등, 급격한 금융시장 변동, 정책 대전환 등은 red. 정부기관 일상 발표, 통계, 스포츠, 소규모 이슈는 white에 가깝게. 애매하면 orange.

카테고리 순서와 기사 순서는 원본 순서를 유지해줘. 각 카테고리에서 중복되거나 너무 사소한 기사는 제외해도 좋지만 카테고리당 최소 2개는 남겨줘.
{sap_rules}
아래 형식의 JSON만 출력해줘. 다른 설명 텍스트는 절대 붙이지 마.

{{
  "date": "{date_str}",
  "time_slot": "{time_slot}",
  "korea": {{"정치": [{{"importance": "red", "headline": "...", "context": "...", "link": "..."}}], "경제": [...], "사회": [...], "국제": [...]}},
  "japan": {{"정치": [...], "경제": [...], "사회": [...], "국제": [...]}}{sap_schema}
}}

원본 데이터:
{json.dumps(payload, ensure_ascii=False)}
"""


def call_gemini(prompt: str) -> dict:
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    # A single free-tier model can stay at 503 "high demand" for many minutes, so
    # waiting on it alone isn't enough: walk down the model list (each has its own
    # capacity), and only if every model is busy sleep and sweep the list again.
    last_exc: Exception | None = None
    for round_no in range(3):
        if round_no:
            wait = 60 * round_no
            print(f"All Gemini models busy, sweeping again in {wait}s...", file=sys.stderr)
            time.sleep(wait)
        for model in GEMINI_MODELS:
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=types.GenerateContentConfig(response_mime_type="application/json"),
                )
                data = json.loads(response.text)
                print(f"Gemini model used: {model}", file=sys.stderr)
                return data
            except genai_errors.APIError as exc:
                # 5xx = overloaded, 429 = quota for this model, 404 = model id retired/unknown
                if exc.code in (404, 429) or (exc.code is not None and exc.code >= 500):
                    print(f"{model} unavailable ({exc.code}), trying next model", file=sys.stderr)
                    last_exc = exc
                    continue
                raise
            except json.JSONDecodeError as exc:
                print(f"{model} returned malformed JSON, trying next model", file=sys.stderr)
                last_exc = exc
    assert last_exc is not None
    raise last_exc


ICONS = {"red": "🔴", "orange": "🟠", "white": "⚪"}


def render_category(name: str, items: list[dict]) -> str:
    lines = [f"[{name}]"]
    for item in items:
        icon = ICONS.get(item.get("importance"), "⚪")
        source = f" ({item['source']})" if item.get("source") else ""
        lines.append(f"{icon} {item.get('headline', '').strip()}{source}")
        if item.get("importance") == "red" and item.get("context"):
            lines.append(f"→ {item['context'].strip()}")
        if item.get("link"):
            lines.append(item["link"])
        lines.append("")
    return "\n".join(lines).rstrip()


def render_digest(data: dict) -> str:
    header = f"📰 {data['time_slot']} 뉴스 요약 · {data['date']}"
    parts = [header, "", "🇰🇷 한국 (뉴시스)", ""]
    for cat in ["정치", "경제", "사회", "국제"]:
        items = data.get("korea", {}).get(cat, [])
        if items:
            parts.append(render_category(cat, items))
            parts.append("")
    parts.append("🇯🇵 일본 (NHK)")
    parts.append("")
    for cat in ["정치", "경제", "사회", "국제"]:
        items = data.get("japan", {}).get(cat, [])
        if items:
            parts.append(render_category(cat, items))
            parts.append("")
    if data.get("sap"):
        parts.append("🏢 SAP")
        parts.append("")
        parts.append(render_category("뉴스", data["sap"]))
    return "\n".join(parts).strip()


def count_importance(data: dict) -> dict:
    counts = {"red": 0, "orange": 0, "white": 0}
    groups = [items for source in (data.get("korea", {}), data.get("japan", {})) for items in source.values()]
    groups.append(data.get("sap", []))
    for items in groups:
        for item in items:
            counts[item.get("importance", "white")] = counts.get(item.get("importance", "white"), 0) + 1
    return counts


def render_html_category(name: str, items: list[dict]) -> str:
    rows = []
    for item in items:
        icon = ICONS.get(item.get("importance"), "⚪")
        headline = html.escape(item.get("headline", "").strip())
        link = html.escape(item.get("link", ""), quote=True)
        source_html = f' <span class="src">{html.escape(item["source"])}</span>' if item.get("source") else ""
        context_html = ""
        if item.get("importance") == "red" and item.get("context"):
            context_html = f'<div class="context">→ {html.escape(item["context"].strip())}</div>'
        rows.append(
            f'<li><div class="headline">{icon} '
            f'<a href="{link}" target="_blank" rel="noopener">{headline}</a>{source_html}</div>{context_html}</li>'
        )
    return f'<h3>{html.escape(name)}</h3><ul>{"".join(rows)}</ul>'


def render_html(data: dict, page_url: str) -> str:
    counts = count_importance(data)
    sections = []
    for label, source_key in (("🇰🇷 한국 (뉴시스)", "korea"), ("🇯🇵 일본 (NHK)", "japan")):
        cats_html = "".join(
            render_html_category(cat, data.get(source_key, {}).get(cat, []))
            for cat in ["정치", "경제", "사회", "국제"]
            if data.get(source_key, {}).get(cat)
        )
        sections.append(f'<section><h2>{label}</h2>{cats_html}</section>')
    if data.get("sap"):
        sections.append(f'<section><h2>🏢 SAP</h2>{render_html_category("뉴스", data["sap"])}</section>')

    page_url_html = html.escape(page_url, quote=True)
    return f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<title>{html.escape(data['time_slot'])} 뉴스 요약 · {html.escape(data['date'])}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body {{ font-family: -apple-system, "Malgun Gothic", sans-serif; max-width: 640px; margin: 0 auto; padding: 20px 16px 60px; line-height: 1.5; color: #1a1a1a; background: #fff; }}
h1 {{ font-size: 1.3rem; }}
h2 {{ font-size: 1.1rem; margin-top: 2rem; border-bottom: 2px solid #eee; padding-bottom: 6px; }}
h3 {{ font-size: 1rem; color: #444; margin-bottom: 4px; }}
ul {{ list-style: none; padding: 0; margin: 0 0 1.2rem; }}
li {{ padding: 8px 0; border-bottom: 1px solid #f0f0f0; }}
.headline a {{ color: #1a1a1a; text-decoration: none; }}
.headline a:hover {{ text-decoration: underline; }}
.context {{ color: #666; font-size: 0.9rem; margin-top: 2px; padding-left: 1.4rem; }}
.src {{ color: #999; font-size: 0.8rem; margin-left: 4px; }}
.summary {{ color: #666; font-size: 0.95rem; }}
.page-link {{ color: #888; font-size: 0.85rem; margin-top: 2.5rem; }}
</style></head>
<body>
<h1>📰 {html.escape(data['time_slot'])} 뉴스 요약 · {html.escape(data['date'])}</h1>
<p class="summary">🔴 주요 {counts['red']}건 · 🟠 중요 {counts['orange']}건 · ⚪ 일반 {counts['white']}건</p>
{"".join(sections)}
<p class="page-link"><a href="{page_url_html}">웹에서 보기</a></p>
</body></html>"""


def send_email(subject: str, html_body: str) -> None:
    sender = os.environ["GMAIL_ADDRESS"]
    # comma-separated so more recipients can be added later without a code change
    recipient_env = os.environ.get("DIGEST_RECIPIENT") or sender
    recipients = [r.strip() for r in recipient_env.split(",") if r.strip()]

    msg = MIMEText(html_body, "html", "utf-8")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)

    with smtplib.SMTP("smtp.gmail.com", 587) as server:
        server.starttls()
        server.login(sender, os.environ["GMAIL_APP_PASSWORD"])
        server.sendmail(sender, recipients, msg.as_string())


def main() -> None:
    now = datetime.now(KST)
    time_slot = "아침" if now.hour < 12 else "저녁"
    date_str = now.strftime("%Y.%m.%d(%a) %H:%M")

    korea = collect_source(KOREA_FEEDS)
    japan = collect_source(JAPAN_FEEDS)
    seen = load_seen()
    sap_items = collect_sap(seen)

    prompt = build_prompt(korea, japan, sap_items, time_slot, date_str)
    data = call_gemini(prompt)
    data["sap"] = merge_sap(data.get("sap", []), sap_items)

    print(render_digest(data))

    page_url = os.environ["PAGE_BASE_URL"].rstrip("/") + "/"
    html_page = render_html(data, page_url)
    os.makedirs("docs", exist_ok=True)
    with open("docs/index.html", "w", encoding="utf-8") as f:
        f.write(html_page)

    send_email(f"📰 {time_slot} 뉴스 요약 · {date_str}", html_page)
    # Only after the mail went out, so a failed run re-offers the same articles next time.
    # Articles the model dropped as off-topic are marked seen too, so they don't keep coming back.
    save_seen(seen, [item["link"] for item in sap_items], now.strftime("%Y-%m-%d"))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # surface failures clearly in Actions logs
        print(f"news-digest failed: {exc}", file=sys.stderr)
        raise
