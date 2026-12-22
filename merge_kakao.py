"""
카카오모먼트 공지사항 - 수동 붙여넣기 병합 스크립트

카카오모먼트는 로그인이 있어야만 공지 API가 응답하기 때문에 완전 자동화 대신
이 방식을 씁니다: 브라우저 Network 탭에서 Response를 복사해서 파일로 저장 -> 이 스크립트가 병합.
계정 정보나 쿠키는 어디에도 저장하지 않습니다.

사용법:
    1. 카카오비즈니스 라운지 공지사항 페이지에서 F12 -> Network -> Fetch/XHR
    2. list?serviceType=KAKAOMOMENT... 요청 찾아서 Response 탭 내용 전체 복사
    3. manual_input/kakao_raw.json 파일을 열어서 그 내용을 붙여넣고 저장
    4. python merge_kakao.py 실행
    5. git add . && git commit -m "카카오 공지 갱신" && git push
"""
import json

from crawler import _slack_allowed as _crawler_slack_allowed
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
MANUAL_INPUT_PATH = BASE_DIR / "manual_input" / "kakao_raw.json"
NOTICES_PATH = DATA_DIR / "notices.json"
PENDING_SLACK_PATH = DATA_DIR / "pending_slack_notification.json"
# 처음 가져오는 오래된 공지까지 한꺼번에 슬랙으로 쏟아지지 않도록, 이 기간 안의 신규 공지만 슬랙 대기열에 넣는다.
SLACK_RECENT_DAYS = 14

PLATFORM_NAME = "카카오모먼트"
# 개별 공지 상세 URL 패턴이 아직 확인되지 않아서, 일단 목록 페이지로 연결합니다.
# (상세 페이지 URL 패턴을 알게 되면 아래를 "https://lounge-board.kakao.com/bulletin/view/{id}" 식으로 바꿀 수 있어요)
LIST_URL = "https://lounge-board.kakao.com/bulletin/list?serviceType=KAKAOMOMENT"
# 공지별 상세 주소 (로그인한 브라우저에서 열림). 공지마다 URL이 달라야 Slack 중복 발송 방지가 제대로 동작한다.
DETAIL_URL = "https://lounge-board.kakao.com/bulletin/{id}?serviceType=KAKAOMOMENT"


def crawler_allowed(n):
    return _crawler_slack_allowed({**n, "platform": PLATFORM_NAME})


def load_json(path: Path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def save_json(path: Path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_kakao_notices(raw: dict):
    items = raw.get("data", raw).get("list", [])  # data 래퍼가 있든 없든 처리
    notices = []
    for item in items:
        display_at = item.get("displayStartAt") or item.get("createdAt") or ""
        date = display_at[:10] if display_at else ""
        notices.append({
            "id": item["id"],
            "title": item["title"].strip(),
            "category": item.get("category", {}).get("name", ""),
            "date": date,
            "is_pinned": bool(item.get("pin", False)),
            "is_new": bool(item.get("isNewBadge", False)),
            "url": DETAIL_URL.format(id=item["id"]),
        })
    return notices


def run():
    if not MANUAL_INPUT_PATH.exists():
        print(f"[안내] {MANUAL_INPUT_PATH} 파일이 없어요. 먼저 그 파일에 붙여넣기 해주세요.")
        return

    raw_text = MANUAL_INPUT_PATH.read_text(encoding="utf-8")
    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError as e:
        print(f"[에러] JSON 파싱 실패: {e}")
        print("붙여넣은 내용이 올바른 JSON인지 확인해주세요 (중괄호 짝이 맞는지 등).")
        return

    kakao_notices = parse_kakao_notices(raw)
    for n in kakao_notices:
        n["platform"] = PLATFORM_NAME

    # 이번에 처음 보이는(이전 notices.json에 없던) 최근 공지는 슬랙 발송 대기열(pending)에 추가
    existing = load_json(NOTICES_PATH, {"notices": []})
    known_ids = {n["id"] for n in existing.get("notices", []) if n.get("platform") == PLATFORM_NAME}
    cutoff = (datetime.now(KST) - timedelta(days=SLACK_RECENT_DAYS)).strftime("%Y-%m-%d")
    # 슬랙에는 제목이 [플랫폼]/[상품]으로 시작하는 것만 보낸다 (crawler.KAKAO_SLACK_TAGS와 동일 기준)
    newly_added = [n for n in kakao_notices
                   if n["id"] not in known_ids and n["date"] >= cutoff
                   and crawler_allowed(n)]
    if newly_added:
        pending = load_json(PENDING_SLACK_PATH, [])
        pending_ids = {(x.get("platform"), x.get("id")) for x in pending}
        pending += [n for n in newly_added if (n["platform"], n["id"]) not in pending_ids]
        save_json(PENDING_SLACK_PATH, pending)

    # 기존 notices.json에서 다른 플랫폼 데이터는 유지하고, 카카오모먼트는 이번에 붙여넣은 것으로 갱신하되
    # 붙여넣은 목록(보통 첫 페이지 10~20건)에 없는 예전 카카오 공지는 지우지 않고 그대로 남긴다.
    # (예전엔 통째로 교체해서, 첫 페이지만 붙여넣으면 과거 공지가 대시보드에서 사라졌음)
    other_platform_notices = [n for n in existing.get("notices", []) if n.get("platform") != PLATFORM_NAME]
    pasted_ids = {n["id"] for n in kakao_notices}
    kept_old_kakao = [n for n in existing.get("notices", [])
                      if n.get("platform") == PLATFORM_NAME and n.get("id") not in pasted_ids]
    all_notices = other_platform_notices + kakao_notices + kept_old_kakao
    all_notices.sort(key=lambda n: n["date"], reverse=True)

    output = {
        "generated_at": datetime.now(KST).isoformat(timespec="seconds"),
        "new_count": sum(1 for n in all_notices if n.get("is_new")),
        "notices": all_notices,
    }
    save_json(NOTICES_PATH, output)

    new_count = sum(1 for n in kakao_notices if n["is_new"])
    print(f"[{PLATFORM_NAME}] {len(kakao_notices)}건 병합 완료, NEW 배지 {new_count}건")
    print(f"-> {NOTICES_PATH} 갱신됨")
    if newly_added:
        print(f"-> 슬랙 발송 대기열에 신규 {len(newly_added)}건 추가")


if __name__ == "__main__":
    run()