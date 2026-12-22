"""
매체 공지사항 크롤러

사용법:
    pip install requests
    python crawler.py

- SOURCES 리스트에 있는 URL들을 순서대로 가져와서 파싱
- "새 글" 여부는 네이버가 자체적으로 계산해서 내려주는 isNew 값을 그대로 사용
  (우리 쪽에서 "처음 봤는지"로 판단하지 않음 -> 크롤러를 며칠 만에 돌려도 오래된 글이
   갑자기 무더기로 NEW 처리되는 문제가 없음)
- data/notices.json      : 대시보드(dashboard.html)가 읽어가는 최종 데이터

주의: 이 스크립트는 로컬/서버 등 실제 인터넷이 되는 환경에서 실행해야 합니다.
"""
import html
import json
import os
import re
import time
from pathlib import Path
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import requests

KST = ZoneInfo("Asia/Seoul")
DATA_DIR = Path(__file__).parent / "data"
DATA_DIR.mkdir(exist_ok=True)
NOTICES_PATH = DATA_DIR / "notices.json"
# 크롤링(오전 9시)에서 찾은 신규 소식을 잠시 담아뒀다가, 오전 11시에 notify_slack.py가 읽어서 보낸다.
PENDING_SLACK_PATH = DATA_DIR / "pending_slack_notification.json"

# Slack 알림 (선택). GitHub Actions secret SLACK_WEBHOOK_URL이 설정돼 있을 때만 전송됨.
SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "")
DASHBOARD_URL = "https://leemyeongah.github.io/ad-notice/dashboard.html"

# 대시보드(dashboard.html)의 IMPORTANT_KEYWORDS와 동일한 기준 - 캠페인에 영향 줄 수 있는 소식 강조용
IMPORTANT_KEYWORDS = ['정책', '종료', '필수', '변경', '중단', '차단', '마감']

# 대시보드(dashboard.html)의 노출 구분(LAUNCH_KEYWORDS)과 동일한 기준
CLIPPING_PLATFORM = "나스미디어 뉴스클리핑"
LAUNCH_KEYWORDS = ['출시', '오픈', 'BETA', '베타', '신규 상품', '신규 광고', '신규 서비스', '선보', '런칭']


def is_important_title(title):
    return any(k in (title or "") for k in IMPORTANT_KEYWORDS)


def is_launch_title(title):
    return any(k in (title or "") for k in LAUNCH_KEYWORDS)


def _week_label(now):
    """크롤러는 매주 화요일에 도는데, 그 직전에 끝난 한 주(월~일)를 이번 크롤링의 기간으로 본다.
    개별 소식 날짜가 들쭉날쭉해도 헷갈리지 않도록 "실행 시점" 기준으로만 계산한다.
    예: 9/8(화) 실행 -> '9월 1주차 (8/31~9/6)'"""
    today = now.date()
    this_monday = today - timedelta(days=today.weekday())
    last_monday = this_monday - timedelta(days=7)
    last_sunday = last_monday + timedelta(days=6)
    week_of_month = (last_sunday.day - 1) // 7 + 1
    date_range = f"{last_monday.month}/{last_monday.day}~{last_sunday.month}/{last_sunday.day}"
    return f"{last_sunday.month}월 {week_of_month}주차 ({date_range})"


# Slack에는 "딱 중요한 것만" 보낸다. 제목 키워드로 중요도 점수를 매겨 높은 순으로 SLACK_MAX_ITEMS건만 보내고,
# 나머지는 "외 N건은 대시보드에서"로 묶는다. (점수는 대략적인 기준이라 대기열을 직접 손봐도 됨)
SLACK_MAX_ITEMS = 4
PRIORITY_RULES = [
    # (점수, 키워드들) - 캠페인 세팅을 바꿔야 하거나 집행에 바로 영향 주는 공지가 가장 높음
    (5, ["종료", "중단", "폐지", "필수", "조치", "전환 안내", "차단"]),
    (4, ["신규 광고", "신규 노출", "광고 영역", "광고 유형", "지면", "노출 확대", "출시", "오픈", "런칭", "신규 상품"]),
    (3, ["변경", "개편", "정책", "심사", "가이드", "타겟팅", "소재"]),
    (2, ["기능", "추가", "확대", "개선", "BETA", "베타"]),
]
PRIORITY_PENALTIES = [
    # 이미 해결됐거나 운영 영향이 적은 공지는 뒤로
    (-4, ["복구완료", "복구 완료", "장애 해소"]),
    (-3, ["프로모션", "이벤트", "세미나", "계산서", "약관", "점검 안내", "아이디"]),
]


def priority_score(n):
    title = n.get("title") or ""
    score = max([pts for pts, kws in PRIORITY_RULES if any(k in title for k in kws)], default=1)
    score += sum(pts for pts, kws in PRIORITY_PENALTIES if any(k in title for k in kws))
    return score


SLACK_SENT_PATH = DATA_DIR / "slack_sent.json"


def load_sent_urls():
    """이미 Slack으로 보낸 소식 URL 기록. 대시보드 데이터에서 잠깐 빠졌다가 다시 잡혀도 두 번 보내지 않게 한다."""
    try:
        return set(json.loads(SLACK_SENT_PATH.read_text(encoding="utf-8")))
    except (FileNotFoundError, json.JSONDecodeError):
        return set()


def _week_range(now):
    today = now.date()
    last_monday = today - timedelta(days=today.weekday() + 7)
    return last_monday.isoformat(), (last_monday + timedelta(days=6)).isoformat()


def select_slack_targets(pending, now=None):
    """대기열에서 이번에 보낼 것만 고른다. 반환: (보낼 것, 대시보드로 미룬 개수, 다음 주로 넘길 것)
    - 제외 매체/제목 패턴 제거, 이미 보낸 URL 제거
    - 발송 주차(직전 월~일)보다 뒤 날짜 글은 다음 주 발송분으로 남겨둔다
    - 중요도 높은 순으로 SLACK_MAX_ITEMS건"""
    now = now or datetime.now(KST)
    _, week_end = _week_range(now)
    sent = load_sent_urls()
    candidates, later = [], []
    for n in pending:
        if not _slack_allowed(n) or n.get("url") in sent:
            continue
        (later if (n.get("date") or "") > week_end else candidates).append(n)
    candidates.sort(key=lambda n: (priority_score(n), n.get("date") or ""), reverse=True)
    return candidates[:SLACK_MAX_ITEMS], max(0, len(candidates) - SLACK_MAX_ITEMS), later


CLIPPING_SLACK_HEADLINES = 0  # Slack에 업계 소식(뉴스클리핑) 넣지 않음 (2026-12-22 요청). 다시 켜려면 숫자만 바꾸면 됨


def select_clipping(pending, now=None):
    """나스미디어 뉴스클리핑은 개별 소식 대신 '📰 업계 소식' 한 단락으로 헤드라인 몇 줄만 붙인다.
    발송 주차(월~일) 시작일 이후에 올라온 가장 최근 클리핑 1건 (보통 월요일에 지난주분이 올라옴)."""
    if CLIPPING_SLACK_HEADLINES <= 0:
        return None
    now = now or datetime.now(KST)
    week_start, _ = _week_range(now)
    sent = load_sent_urls()
    clips = [n for n in pending if n.get("platform") == CLIPPING_PLATFORM
             and (n.get("date") or "") >= week_start and n.get("url") not in sent and n.get("highlights")]
    return max(clips, key=lambda n: n["date"]) if clips else None


def _clipping_section(clip):
    lines = []
    for h in clip.get("highlights", []):
        headline = (h.get("headline") or "").strip()
        if not headline or headline.startswith("…"):
            continue
        lines.append(f"• [{h['platform']}] {headline}")
        if len(lines) >= CLIPPING_SLACK_HEADLINES:
            break
    if not lines:
        return ""
    return f"📰 업계 소식 (<{clip['url']}|나스미디어 뉴스클리핑>)\n" + "\n".join(lines)


def _slack_item_line(n):
    mark = "⚠️ " if is_important_title(n["title"]) else ""
    return f"• {mark}<{n['url']}|[{n['platform']}]> {n['title']}"


# Slack은 대시보드의 "주요 매체 소식"만 보내는 채널이라, 아래 플랫폼은 아예 제외한다.
# - 나스미디어 뉴스클리핑: 대시보드에서만 보면 되는 업계소식
# - 틱톡 for Business: 실제 운영 공지가 아니라 일반 마케팅/콘텐츠 팁 블로그 글이라 "소식"으로서 가치가 낮음
SLACK_EXCLUDED_PLATFORMS = {CLIPPING_PLATFORM, "틱톡 for Business"}


# 카카오모먼트는 공지 종류가 많아서(계산서/세미나/약관 등) 슬랙에는 제목이 [플랫폼]·[상품]으로 시작하는 것만 보낸다.
KAKAO_SLACK_TAGS = ("[플랫폼]", "[상품]")


def _slack_allowed(n):
    if n.get("platform") in SLACK_EXCLUDED_PLATFORMS:
        return False
    if any(p.search(n.get("title") or "") for p in SLACK_EXCLUDED_TITLE_PATTERNS):
        return False
    if n.get("platform") == "카카오모먼트":
        title = (n.get("title") or "").lstrip()
        # [시스템] 공지 중 기능 종료/중단처럼 집행에 직접 영향 주는 것은 예외로 포함
        if title.startswith("[시스템]") and any(k in title for k in ("종료", "중단", "폐지")):
            return True
        return title.startswith(KAKAO_SLACK_TAGS)
    return True


def notify_slack(newly_added, skipped_count=0, clipping=None):
    """고른 소식(select_slack_targets 결과)을 Slack으로 보낸다. 성공하면 True."""
    if not SLACK_WEBHOOK_URL or not newly_added:
        return False

    targets = [n for n in newly_added if _slack_allowed(n)]
    if not targets:
        return False

    targets.sort(key=lambda n: n["date"], reverse=True)
    launch = [n for n in targets if is_launch_title(n["title"])]
    updates = [n for n in targets if not is_launch_title(n["title"])]

    period = _week_label(datetime.now(KST))
    sections = []
    if launch:
        sections.append("🆕 신상품\n" + "\n".join(_slack_item_line(n) for n in launch))
    if updates:
        sections.append("🚩 업데이트\n" + "\n".join(_slack_item_line(n) for n in updates))
    if clipping:
        clip_text = _clipping_section(clipping)
        if clip_text:
            sections.append(clip_text)

    text = (
        f"*📌 매체 신규 소식 {period} {len(targets)}건*\n\n"
        + "\n\n".join(sections)
        + (f"\n\n그 외 {skipped_count}건은 대시보드에서 확인하세요." if skipped_count else "")
        + f"\n\n👉 <{DASHBOARD_URL}|대시보드 바로가기>"
    )
    payload = {"text": text, "unfurl_links": False, "unfurl_media": False}
    try:
        res = requests.post(SLACK_WEBHOOK_URL, json=payload, timeout=10)
        res.raise_for_status()
        print(f"[Slack] 알림 전송 완료 ({len(targets)}건)")
        return True
    except requests.RequestException as e:
        print(f"[에러] Slack 알림 전송 실패: {e}")
        return False

# 며칠 이내 발행된 글까지 NEW로 볼지 (RSS 소스처럼 자체 NEW 표시가 없는 경우에 사용)
NEW_WINDOW_DAYS = 5

# 매체별 소스. type: "gfa_json" (네이버 GFA처럼 페이지에 JSON이 박혀있는 경우) /
# "rss" (표준 RSS 피드) / "nasmedia" (나스미디어 블로그 post-item 목록)
# 메타(Facebook)는 자동 요청을 막아서(400 에러) 여기 넣지 않음 -> merge_meta.py로 반자동 처리
SOURCES = [
    # 네이버 광고 공지: 전체 목록 1~3페이지(카테고리 없는 '전체' 공지는 여기서만 보임) + 카테고리 탭별 1페이지를 받아 id로 합친다.
    # 카테고리 탭은 네이버가 수시로 개편해서(2026-12: 공통/보장형 폐지, 프로모션 신설) 전체 목록 페이지의
    # 탭 링크에서 categoryId를 매번 자동으로 찾는다. 아래 숫자는 탭을 못 찾았을 때의 기본값.
    {"platform": "네이버 광고", "type": "gfa_json", "excerpt_top_n": 10, "discover_categories": True,
     "urls": [f"https://ads.naver.com/notice?page={n}" for n in (1, 2, 3)]
             + [f"https://ads.naver.com/notice?categoryId={cid}&page=1" for cid in (147, 148, 271, 274)]},
    {"platform": "나스미디어 뉴스클리핑", "type": "nasmedia", "category_label": "뉴스클리핑", "highlight_top_n": 20,
     "url": "https://blog.nasmedia.co.kr/category/%EB%94%94%EC%A7%80%ED%84%B8%20%EB%AF%B8%EB%94%94%EC%96%B4%20%EC%9D%B4%EC%8A%88/%EB%89%B4%EC%8A%A4%ED%81%B4%EB%A6%AC%ED%95%91"},
    {"platform": "나스미디어 광고상품업데이트", "type": "nasmedia", "category_label": "광고 상품 업데이트",
     "url": "https://blog.nasmedia.co.kr/category/%EB%94%94%EC%A7%80%ED%84%B8%20%EB%AF%B8%EB%94%94%EC%96%B4%20%EC%9D%B4%EC%8A%88/%EA%B4%91%EA%B3%A0%20%EC%83%81%ED%92%88%20%EC%97%85%EB%8D%B0%EC%9D%B4%ED%8A%B8"},
    # 토스애즈는 페이지에 직접 API가 안 박혀있고 자바스크립트로 불러오지만, 그 API 자체는 인증 없이 열려있어서 바로 호출
    # (workspace_id=35, category_id=223 = "시스템 공지" 카테고리. 231은 FAQ라서 제외)
    {"platform": "토스애즈", "type": "toss_faq",
     "url": "https://faq-editor-api.toss.im/api/v1/workspaces/35/faq/?with_deleted=false&page_size=20&order_by=-is_pinned,-created_time&page=1&category_id=223"},
    # 틱톡 for Business 한국어 블로그의 "공지사항" 카테고리. 서버에서 완성된 HTML로 내려와서
    # 로그인/JS 실행 없이 바로 파싱 가능. 첫 페이지에 나오는 최근 12건 정도만 가져옴
    # (그 이상 과거 글은 "더 보기"가 로그인 세션이 있어야 동작하는 것으로 보임)
    {"platform": "틱톡 for Business", "type": "tiktok",
     "url": "https://ads.tiktok.com/business/ko/blog/category/Announcements"},
    # 구글 애즈 고객센터 "새로운 기능 및 공지 사항" 페이지. 서버에서 완성된 HTML로 내려와서 바로 파싱
    {"platform": "구글 애즈", "type": "google_ads", "top_n": 20,
     "url": "https://support.google.com/google-ads/announcements/9048695?hl=ko"},
    # {"platform": "NOSP", "type": "gfa_json", "url": "..."},  # URL 확인되면 추가
]

# 예전 이름으로 저장된 데이터는 크롤링 때 새 이름 데이터로 갈아끼운다 (네이버 GFA -> 네이버 광고, 2026-12)
LEGACY_PLATFORM_NAMES = {"네이버 GFA": "네이버 광고"}

# Slack 노이즈: 매주 반복되는 단순 키워드그룹 추가 공지 등은 대시보드에만 두고 Slack에서는 뺀다.
SLACK_EXCLUDED_TITLE_PATTERNS = [
    re.compile(r"신제품검색.*키워드그룹"),
    # 네이버 쇼핑 계열 광고(쇼핑검색광고/ADVoost 쇼핑/쇼핑 고객 확장 캠페인)는 운영 대상이 아니라 Slack에서 제외 (2026-12-22 요청)
    re.compile(r"쇼핑검색광고|ADVoost 쇼핑|쇼핑 고객 확장"),
]

# 새로 처음 잡힌 소식이라도 오래된 글(카테고리/매체를 새로 추가했을 때 과거 글이 한꺼번에 잡히는 경우 등)은
# Slack 대기열에 넣지 않는다. 화요일 실행 기준 직전 주 월요일(8일 전)까지 + 여유분.
SLACK_RECENT_DAYS = 10

NASMEDIA_POST_ITEM = re.compile(
    r'<div class="post-item">\s*<a href="(?P<href>/entry/[^"]+)".*?'
    r'<span class="title">(?P<title>[^<]+)</span>.*?'
    r'<span class="excerpt">(?P<excerpt>.*?)</span>.*?'
    r'<span class="date">(?P<date>[^<]+)</span>',
    re.DOTALL
)
NASMEDIA_NEW_WINDOW_DAYS = 7

TIKTOK_CARD_PATTERN = re.compile(
    r'<div class="tt4bRevampedStyleSpace articleCard">\s*'
    r'<a href="(?P<href>/business/ko/blog/[^"]+)"[^>]*class="main">.*?'
    r'<span class="publishedDate[^"]*">(?P<date>[^<]+)</span>\s*'
    r'<div class="cardTitle[^"]*">(?P<title>[^<]+)</div>\s*'
    r'<p[^>]*class="cardDescription[^"]*">(?P<excerpt>[^<]*)</p>',
    re.DOTALL
)
TIKTOK_DATE_PATTERN = re.compile(r'(\d{1,2})월\s*(\d{1,2}),\s*(\d{4})')

# 광고상품업데이트 등에서 본문 안에 언급된 매체를 자동 태깅하기 위한 키워드 목록
# (등장 빈도가 흔한 매체 위주, 길이가 긴 이름을 먼저 매칭해서 부분 중복 방지)
KNOWN_PLATFORMS = [
    "인스타그램", "유튜브", "챗GPT", "오픈AI", "네이버지도", "네이버페이", "네이버",
    "카카오톡", "카카오페이", "카카오", "당근", "메타", "구글", "토스", "틱톡",
    "쿠팡", "배민", "링크드인", "스레드", "X", "OTT",
]


def _clean_html_text(raw: str) -> str:
    """excerpt/title 안의 HTML 엔티티를 풀고 남은 태그를 제거."""
    text = re.sub(r'<[^>]+>', '', raw)
    replacements = {
        '&middot;': '·', '&hellip;': '…', '&lsquo;': '‘', '&rsquo;': '’',
        '&ldquo;': '“', '&rdquo;': '”', '&amp;': '&', '&nbsp;': ' ',
        '&quot;': '"', '&#39;': "'", '&lt;': '<', '&gt;': '>',
    }
    for k, v in replacements.items():
        text = text.replace(k, v)
    return text.strip()


def _clean_html_preserve_bold(raw: str) -> str:
    """_clean_html_text와 같은 정리를 하되, <b>/<strong>로 감싼 부분(원문에서 실제로
    굵게 강조된 헤드라인)만 <mark>...</mark>로 남겨서 나중에 대시보드에서 하이라이트로 보여준다."""
    text = re.sub(r'<(?:b|strong)(?:\s[^>]*)?>', '\x01', raw, flags=re.IGNORECASE)
    text = re.sub(r'</(?:b|strong)>', '\x02', text, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', '', text)
    replacements = {
        '&middot;': '·', '&hellip;': '…', '&lsquo;': '‘', '&rsquo;': '’',
        '&ldquo;': '“', '&rdquo;': '”', '&amp;': '&', '&nbsp;': ' ',
        '&quot;': '"', '&#39;': "'", '&lt;': '<', '&gt;': '>',
    }
    for k, v in replacements.items():
        text = text.replace(k, v)
    text = text.replace('\x01', '<mark>').replace('\x02', '</mark>')
    return re.sub(r'\s+', ' ', text).strip()


def fetch_clipping_detail(entry_url: str, max_len: int = 550):
    """뉴스클리핑 개별 글 페이지에서 (1) <b> 처리된 헤드라인을 살린 요약(excerpt)과
    (2) 헤드라인마다 언급된 매체를 찾아 매체별 핵심 한 줄(highlights)을 같이 뽑는다.
    카테고리 목록 페이지의 excerpt는 서식이 다 빠진 평문이라 여기서 따로 만든다.
    실패해도 조용히 ("", [])를 돌려주고, 호출부에서는 원래 평문 excerpt를 그대로 쓴다."""
    try:
        raw_html = fetch(entry_url)
    except requests.RequestException:
        return "", []

    marker_idx = raw_html.find('id="article-view"')
    if marker_idx == -1:
        return "", []
    tag_start = raw_html.rfind('<', 0, marker_idx)
    if tag_start == -1:
        return "", []
    chunk = raw_html[tag_start:tag_start + 30000]
    chunk = chunk[:chunk.rfind('>') + 1]

    text = _clean_html_preserve_bold(chunk)
    text = re.sub(r'\s*#디지털미디어\s*', ' ', text)
    text = re.sub(r'(?:#\S+\s*){2,}(?=📢)', '', text)
    text = re.sub(r'\s{2,}', ' ', text).strip()

    highlights = []
    seen_platforms = set()
    for m in re.finditer(r'<mark>(.*?)</mark>', text):
        headline = m.group(1).strip()
        if not headline:
            continue
        platforms = _detect_platforms(headline)
        if not platforms or platforms[0] in seen_platforms:
            continue
        seen_platforms.add(platforms[0])
        highlights.append({"platform": platforms[0], "headline": headline})

    excerpt = text
    if len(excerpt) > max_len:
        excerpt = excerpt[:max_len]
        if excerpt.count('<mark>') > excerpt.count('</mark>'):
            excerpt += '</mark>'
        excerpt += '…'

    return excerpt, highlights


def _detect_platforms(text: str):
    found = []
    for name in KNOWN_PLATFORMS:
        if name in text and name not in found:
            found.append(name)
    return found

NOTICE_PATTERN = re.compile(
    r'\\?"category\\?":\{.*?\\?"categoryName\\?":\\?"(?P<category>[^"\\]*)\\?".*?\}'
    r'.*?\\?"hasAttachment\\?":(?:true|false),\\?"id\\?":(?P<id>\d+)'
    r'.*?\\?"isNew\\?":(?P<is_new>true|false)'
    r'.*?\\?"isPinned\\?":(?P<is_pinned>true|false)'
    r'.*?\\?"title\\?":\\?"(?P<title>.*?)\\?",\\?"viewUrl\\?":\\?"(?P<url>[^"\\]*)\\?"'
    r'.*?\\?"date\\?":\\?"(?P<date>\d{4}-\d{2}-\d{2})\\?"\}',
    re.DOTALL
)


def _unescape(s: str) -> str:
    return (s.replace('\\"', '"')
             .replace('\\u0026', '&')
             .replace('\\u003c', '<')
             .replace('\\u003e', '>')
             .replace('\\/', '/')
             .replace('\\\\', '\\'))


def extract_gfa_notices(raw_html: str, excerpt_top_n: int = 0):
    """excerpt_top_n > 0이면 최신 글부터 그만큼 상세 페이지를 추가로 열어서 본문 요약을 채운다."""
    notices = []
    seen_in_page = set()
    for m in NOTICE_PATTERN.finditer(raw_html):
        notice_id = int(m.group("id"))
        if notice_id in seen_in_page:
            continue
        seen_in_page.add(notice_id)
        notices.append({
            "id": notice_id,
            "title": _unescape(m.group("title")),
            "category": _unescape(m.group("category")),
            "date": m.group("date"),
            "is_pinned": m.group("is_pinned") == "true",
            "is_new": m.group("is_new") == "true",
            "url": "https://ads.naver.com" + _unescape(m.group("url")),
        })

    for notice in notices[:excerpt_top_n]:
        excerpt = fetch_gfa_notice_excerpt(notice["id"])
        if excerpt:
            notice["excerpt"] = excerpt
    return notices


def fetch_gfa_notice_excerpt(notice_id: int, max_len: int = 300) -> str:
    """GFA 공지 상세 페이지(/notice/{id})는 그냥 받으면 본문(htmlData)이 RSC 스트리밍
    조각으로 빠져서 비어있다. Next.js 클라이언트 전환이 쓰는 것과 같은 RSC 전용 요청
    (헤더 RSC:1)으로 다시 요청하면, 본문이 포함된 플라이트 페이로드가 그대로 내려온다.
    실패해도 조용히 빈 문자열을 돌려주고, 호출부는 원래대로 excerpt 없이 진행한다."""
    url = f"https://ads.naver.com/notice/{notice_id}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                      " (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "RSC": "1",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        resp.raise_for_status()
    except requests.RequestException:
        return ""
    raw = resp.content.decode("utf-8", errors="replace")

    ref_match = re.search(r'"htmlData":"\$([0-9a-zA-Z]+)"', raw)
    if not ref_match:
        return ""
    ref_id = ref_match.group(1)

    chunk_match = re.search(r'(?:^|\n)' + re.escape(ref_id) + r':T([0-9a-f]+),', raw)
    if not chunk_match:
        return ""
    length = int(chunk_match.group(1), 16)
    html_chunk = raw[chunk_match.end():chunk_match.end() + length]

    html_chunk = re.sub(r'<script[^>]*>.*?</script>', '', html_chunk, flags=re.DOTALL)
    text = re.sub(r'<[^>]+>', '', html_chunk)
    text = html.unescape(text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text[:max_len]


def extract_rss_notices(raw_xml: str):
    """표준 RSS 2.0 피드 파싱 (예: 메타 for Business). isNew 개념이 없어서
    최근 NEW_WINDOW_DAYS일 이내 발행된 글만 NEW로 표시한다."""
    root = ElementTree.fromstring(raw_xml)
    now_kst = datetime.now(KST)
    notices = []

    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        category = (item.findtext("category") or "").strip()
        pub_date_raw = item.findtext("pubDate")

        if pub_date_raw:
            pub_dt = parsedate_to_datetime(pub_date_raw).astimezone(KST)
            date_str = pub_dt.strftime("%Y-%m-%d")
            is_new = (now_kst - pub_dt) <= timedelta(days=NEW_WINDOW_DAYS)
        else:
            date_str = ""
            is_new = False

        # link를 안정적인 id로 사용 (RSS에는 별도 숫자 id가 없음)
        notice_id = link or title

        notices.append({
            "id": notice_id,
            "title": title,
            "category": category,
            "date": date_str,
            "is_pinned": False,
            "is_new": is_new,
            "url": link,
        })
    return notices


def extract_nasmedia_notices(raw_html: str, category_label: str = "", highlight_top_n: int = 0):
    """나스미디어 블로그 카테고리 목록 페이지 파싱 (뉴스클리핑/광고 상품 업데이트 등 공통).
    URL 슬러그 형식이 카테고리마다 달라서(YYYYMMDD-... 나 YYYYMM... 등) 슬러그 날짜는 안 쓰고,
    화면에 보이는 게시일(meta date)만 date/NEW 판정 기준으로 사용.

    highlight_top_n > 0이면 최신 글부터 그만큼 개별 글 페이지를 추가로 열어서
    실제 굵게 강조된 헤드라인이 살아있는 excerpt로 바꿔치기한다(대시보드에 최근 몇 건만 보여주므로
    전체 목록을 다 열어볼 필요는 없음)."""
    notices = []
    now_kst = datetime.now(KST)

    for m in NASMEDIA_POST_ITEM.finditer(raw_html):
        raw_date = m.group("date").strip().rstrip('.')
        date_iso = ""
        is_new = False
        try:
            y, mo, d = [int(p.strip()) for p in raw_date.split('.')]
            meta_dt = datetime(y, mo, d, tzinfo=KST)
            date_iso = meta_dt.strftime("%Y-%m-%d")
            is_new = (now_kst - meta_dt) <= timedelta(days=NASMEDIA_NEW_WINDOW_DAYS)
        except (ValueError, IndexError):
            pass

        title_clean = _clean_html_text(m.group("title"))
        excerpt_clean = _clean_html_text(m.group("excerpt"))
        platforms = _detect_platforms(title_clean + " " + excerpt_clean)

        # 나스미디어 글머리에 흔히 붙는 해시태그 무더기(예: "#디지털미디어", "#네이버 #메타 #당근📢") 제거
        excerpt_clean = excerpt_clean.replace('#디지털미디어', '')
        excerpt_clean = re.sub(r'(?:#\S+\s*){2,}(?=📢)', '', excerpt_clean)
        excerpt_clean = re.sub(r'\s{2,}', ' ', excerpt_clean).strip()

        notices.append({
            "id": m.group("href"),
            "title": title_clean,
            "excerpt": excerpt_clean,
            "platforms": platforms,
            "category": category_label,
            "date": date_iso,
            "is_pinned": False,
            "is_new": is_new,
            "url": "https://blog.nasmedia.co.kr" + m.group("href"),
        })

    for notice in notices[:highlight_top_n]:
        excerpt, highlights = fetch_clipping_detail(notice["url"])
        if excerpt:
            notice["excerpt"] = excerpt
        if highlights:
            notice["highlights"] = highlights

    return notices


def extract_tiktok_notices(raw_html: str):
    """틱톡 for Business 한국어 블로그 "공지사항" 카테고리 페이지 파싱.
    isNew 개념이 없어서 최근 NEW_WINDOW_DAYS일 이내 발행된 글만 NEW로 표시한다."""
    notices = []
    now_kst = datetime.now(KST)

    for m in TIKTOK_CARD_PATTERN.finditer(raw_html):
        raw_date = m.group("date").strip()
        date_iso = ""
        is_new = False
        date_match = TIKTOK_DATE_PATTERN.match(raw_date)
        if date_match:
            mo, d, y = (int(g) for g in date_match.groups())
            try:
                pub_dt = datetime(y, mo, d, tzinfo=KST)
                date_iso = pub_dt.strftime("%Y-%m-%d")
                is_new = (now_kst - pub_dt) <= timedelta(days=NEW_WINDOW_DAYS)
            except ValueError:
                pass

        notices.append({
            "id": m.group("href"),
            "title": m.group("title").strip(),
            "excerpt": _clean_html_text(m.group("excerpt")),
            "category": "공지사항",
            "date": date_iso,
            "is_pinned": False,
            "is_new": is_new,
            "url": "https://ads.tiktok.com" + m.group("href"),
        })
    return notices


def extract_toss_faq_notices(raw_json: str):
    """토스애즈 공지사항 API(workspaces/{id}/faq/) 파싱. isNew 개념이 없어서
    최근 NEW_WINDOW_DAYS일 이내 발행된 글만 NEW로 표시한다."""
    data = json.loads(raw_json)
    now_kst = datetime.now(KST)
    notices = []

    for item in data.get("success", {}).get("results", []):
        created_raw = item.get("created_time") or ""
        try:
            pub_dt = datetime.fromisoformat(created_raw).replace(tzinfo=KST)
            date_str = pub_dt.strftime("%Y-%m-%d")
            is_new = (now_kst - pub_dt) <= timedelta(days=NEW_WINDOW_DAYS)
        except ValueError:
            date_str = ""
            is_new = False

        notice_id = item.get("id")
        excerpt = _clean_html_text(item.get("description") or "")[:300]
        notices.append({
            "id": notice_id,
            "title": (item.get("title") or "").strip(),
            "excerpt": excerpt,
            "category": "공지",
            "date": date_str,
            "is_pinned": bool(item.get("is_pinned", False)),
            "is_new": is_new,
            "url": f"https://tossads.toss.im/notice/{notice_id}",
        })
    return notices


GOOGLE_ADS_POST = re.compile(
    r'<h2 class="announcement__post-title" id="title-(?P<id>\d+)">(?P<title>.*?)</h2>\s*</div>\s*'
    r'<h3 class="announcement__post-sub-head"[^>]*>(?P<date>.*?)</h3>.*?'
    r'<div class="announcement__post-body-content">(?P<body>.*?)</div>',
    re.DOTALL
)
KOREAN_DATE_PATTERN = re.compile(r'(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일')


def extract_google_ads_notices(raw_html: str, top_n: int = 20):
    """구글 애즈 고객센터 '새로운 기능 및 공지 사항' 파싱. 최신 글이 위에 오고, 전체 히스토리(수백 건)가
    한 페이지에 다 있어서 최근 top_n건만 쓴다. isNew 개념이 없어서 NEW_WINDOW_DAYS 기준."""
    notices = []
    now_kst = datetime.now(KST)
    for m in GOOGLE_ADS_POST.finditer(raw_html):
        date_iso, is_new = "", False
        dm = KOREAN_DATE_PATTERN.search(m.group("date"))
        if dm:
            try:
                pub_dt = datetime(*(int(g) for g in dm.groups()), tzinfo=KST)
                date_iso = pub_dt.strftime("%Y-%m-%d")
                is_new = (now_kst - pub_dt) <= timedelta(days=NEW_WINDOW_DAYS)
            except ValueError:
                pass
        post_id = m.group("id")
        notices.append({
            "id": int(post_id),
            "title": html.unescape(_clean_html_text(m.group("title"))),
            "excerpt": html.unescape(_clean_html_text(m.group("body")))[:300],
            "category": "새로운 기능 및 공지",
            "date": date_iso,
            "is_pinned": False,
            "is_new": is_new,
            "url": f"https://support.google.com/google-ads/answer/{post_id}?hl=ko",
        })
        if len(notices) >= top_n:
            break
    return notices


def fetch(url: str, retries: int = 3) -> str:
    """접속 시간 초과/일시 오류(예: 나스미디어 블로그가 GitHub Actions에서 가끔 타임아웃)에 대비해
    대기 시간을 늘려가며 최대 retries번 시도한다. 4xx는 재시도해도 소용없어서 바로 실패 처리."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                      " (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    }
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, headers=headers, timeout=(10 * attempt, 30))
            resp.raise_for_status()
            return resp.text
        except requests.HTTPError as e:
            if e.response is not None and 400 <= e.response.status_code < 500:
                raise
            last_error = e
        except requests.RequestException as e:
            last_error = e
        if attempt < retries:
            print(f"[재시도] {url[:80]} ({attempt}/{retries}) - {type(last_error).__name__}")
            time.sleep(3 * attempt)
    raise last_error


def run():
    crawled_platforms = set()
    fresh_notices = []

    for source in SOURCES:
        platform = source["platform"]
        source_type = source["type"]

        if source_type == "gfa_json" and source.get("urls"):
            # 카테고리별 목록을 각각 받아서 id 기준으로 합친다. 본문 요약은 합친 뒤 최신순으로 excerpt_top_n건만.
            merged, failed = {}, 0
            urls = list(source["urls"])
            pending_urls = list(urls)
            while pending_urls:
                url = pending_urls.pop(0)
                try:
                    raw_page = fetch(url)
                except requests.RequestException as e:
                    failed += 1
                    print(f"[에러] {platform} 요청 실패 ({url}): {e}")
                    continue
                if source.get("discover_categories") and url == urls[0]:
                    base = url.split("?")[0]
                    found = re.findall(r'categoryId=(\d+)&(?:amp;)?page=1"', raw_page)
                    known = {u for u in urls}
                    for cid in dict.fromkeys(found):
                        cat_url = f"{base}?categoryId={cid}&page=1"
                        if cat_url not in known:
                            print(f"[{platform}] 새 카테고리 탭 발견: categoryId={cid}")
                            urls.append(cat_url)
                            pending_urls.append(cat_url)
                    if found:
                        stale = [u for u in urls if "categoryId=" in u
                                 and u.split("categoryId=")[1].split("&")[0] not in found]
                        for u in stale:
                            if u in pending_urls:
                                pending_urls.remove(u)
                page_notices = extract_gfa_notices(raw_page, 0)
                if not page_notices:
                    print(f"[경고] {platform} 0건 ({url}) - 페이지 구조나 카테고리가 바뀌었을 수 있음")
                for n in page_notices:
                    merged.setdefault(n["id"], n)
            if not merged:
                continue
            if failed:
                print(f"[경고] {platform} 일부 카테고리 실패 - 성공한 카테고리만 반영")
            notices = sorted(merged.values(), key=lambda n: n["date"], reverse=True)
            for n in [n for n in notices if not n["is_pinned"]][:source.get("excerpt_top_n", 0)]:
                excerpt = fetch_gfa_notice_excerpt(n["id"])
                if excerpt:
                    n["excerpt"] = excerpt
            for n in notices:
                n["platform"] = platform
            fresh_notices.extend(notices)
            crawled_platforms.add(platform)
            print(f"[{platform}] {len(notices)}건 수집, 신규(NEW 배지) {sum(1 for n in notices if n['is_new'])}건")
            continue

        try:
            raw = fetch(source["url"])
        except requests.RequestException as e:
            # 요청 실패한 매체는 crawled_platforms에 안 넣어서 기존 데이터를 그대로 유지한다.
            print(f"[에러] {platform} 요청 실패: {e}")
            continue

        try:
            if source_type == "google_ads":
                notices = extract_google_ads_notices(raw, source.get("top_n", 20))
            elif source_type == "rss":
                notices = extract_rss_notices(raw)
            elif source_type == "nasmedia":
                notices = extract_nasmedia_notices(raw, source.get("category_label", ""), source.get("highlight_top_n", 0))
            elif source_type == "toss_faq":
                notices = extract_toss_faq_notices(raw)
            elif source_type == "tiktok":
                notices = extract_tiktok_notices(raw)
            else:
                notices = extract_gfa_notices(raw, source.get("excerpt_top_n", 0))
        except ElementTree.ParseError as e:
            print(f"[에러] {platform} 파싱 실패 (RSS XML이 아닌 것 같아요): {e}")
            continue
        except (json.JSONDecodeError, KeyError) as e:
            print(f"[에러] {platform} 파싱 실패 (예상한 JSON 형식이 아닌 것 같아요): {e}")
            continue

        for n in notices:
            n["platform"] = platform
        fresh_notices.extend(notices)
        crawled_platforms.add(platform)
        print(f"[{platform}] {len(notices)}건 수집, 신규(NEW 배지) {sum(1 for n in notices if n['is_new'])}건")

    # notices.json에 다른 방식(예: merge_kakao.py)으로 들어간 다른 플랫폼 데이터는 그대로 유지
    existing = {}
    if NOTICES_PATH.exists():
        existing = json.loads(NOTICES_PATH.read_text(encoding="utf-8"))
    # 지난 소식은 지우지 않고 계속 쌓는다 (대시보드에서 8월부터 월별로 다 볼 수 있어야 함).
    # 매체 목록 페이지는 최근 글 몇 개만 보여줘서, 예전엔 크롤링할 때마다 오래된 글이 밀려나 사라졌다.
    # 이번에 새로 받은 글(같은 URL)은 최신 내용으로 덮어쓰고, 목록에서 밀려난 예전 글은 그대로 둔다.
    fresh_urls = {n.get("url") for n in fresh_notices}
    kept = []
    for n in existing.get("notices", []):
        if n.get("url") in fresh_urls:
            continue
        if n.get("platform") in LEGACY_PLATFORM_NAMES:
            n["platform"] = LEGACY_PLATFORM_NAMES[n["platform"]]
        if n.get("platform") in crawled_platforms:
            n["is_new"] = False  # 목록에서 빠진 글은 더 이상 NEW가 아님
        kept.append(n)
    existing_urls = {n.get("url") for n in existing.get("notices", [])}

    all_notices = kept + fresh_notices
    all_notices.sort(key=lambda n: n["date"], reverse=True)

    output = {
        "generated_at": datetime.now(KST).isoformat(timespec="seconds"),
        "new_count": sum(1 for n in all_notices if n["is_new"]),
        "notices": all_notices,
    }
    NOTICES_PATH.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n총 {len(all_notices)}건 저장 완료 -> {NOTICES_PATH}")

    # "새로 발견된" 소식 = 지난 크롤링 시점엔 없다가 이번에 처음 잡힌 것 (URL 기준)
    # Slack 발송은 대시보드 갱신(오전 9시)과 분리해서 오전 11시에 notify_slack.py가 따로 보내므로,
    # 여기서는 바로 보내지 않고 다음 발송 때 쓸 수 있게 파일에 남겨둔다.
    newly_added = [n for n in fresh_notices if n.get("url") not in existing_urls]
    print(f"이번 크롤링에서 새로 추가된 소식: {len(newly_added)}건")

    # 아직 Slack으로 안 보낸 대기 소식(notify_slack.py가 보내고 나면 비워짐)은 지우지 않고 이어붙인다.
    # 너무 오래된 글은 대기열에 넣지 않는다.
    cutoff = (datetime.now(KST) - timedelta(days=SLACK_RECENT_DAYS)).strftime("%Y-%m-%d")
    pending = []
    if PENDING_SLACK_PATH.exists():
        try:
            pending = json.loads(PENDING_SLACK_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pending = []
    pending_urls = {n.get("url") for n in pending}
    sent_urls = load_sent_urls()
    pending += [n for n in newly_added if n.get("url") not in pending_urls and n.get("url") not in sent_urls]
    pending = [n for n in pending if (n.get("date") or "") >= cutoff]
    print(f"Slack 대기 소식: {len(pending)}건")
    PENDING_SLACK_PATH.write_text(json.dumps(pending, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    run()
