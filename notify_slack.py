"""
Slack 알림 발송 스크립트

crawler.py(오전 9시 실행)가 찾아둔 신규 소식을 data/pending_slack_notification.json에
남겨두면, 이 스크립트(오전 11시 실행)가 그걸 읽어서 Slack으로 보내고 파일을 비운다.
대시보드 갱신과 Slack 발송 시간을 분리하기 위한 용도.

사용법:
    python notify_slack.py
"""
import json

import crawler

PENDING_PATH = crawler.PENDING_SLACK_PATH


def run():
    if not PENDING_PATH.exists():
        print("보낼 소식 없음 (pending 파일 없음)")
        return

    pending = json.loads(PENDING_PATH.read_text(encoding="utf-8"))
    if not pending:
        print("보낼 소식 없음")
        return

    targets, skipped, later = crawler.select_slack_targets(pending)
    if not targets:
        print("보낼 소식 없음 (제외 대상/이미 보낸 것/다음 주 발송분만 있음)")
        return
    clipping = crawler.select_clipping(pending)
    if not crawler.notify_slack(targets, skipped, clipping):
        return  # 실패하면 대기열을 그대로 둬서 다시 보낼 수 있게 한다

    # 보낸 것은 발송 기록에 남기고, 대기열에는 다음 주 발송분(발송 주차 이후 날짜)만 남긴다.
    sent = crawler.load_sent_urls() | {n["url"] for n in targets} | ({clipping["url"]} if clipping else set())
    crawler.SLACK_SENT_PATH.write_text(json.dumps(sorted(sent), ensure_ascii=False, indent=2), encoding="utf-8")
    PENDING_PATH.write_text(json.dumps(later, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    run()
