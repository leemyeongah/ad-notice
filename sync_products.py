"""
매체 상품소개서 - 구글 시트 자동 동기화 스크립트

구글 시트의 "매체 업데이트" 탭을 "파일 > 공유 > 웹에 게시 > CSV"로 게시해두면,
이 스크립트가 그 CSV를 그대로 읽어서 data/products.json을 시트 내용과 똑같이 맞춘다
(추가한 항목은 새로 생기고, 시트에서 지운 항목은 여기서도 사라짐 - 매주 전체 재구성).

CSV 게시 링크는 코드에 직접 적지 않고 환경변수 PRODUCTS_SHEET_URL로만 받는다.
(이 저장소는 퍼블릭이라, 링크를 코드에 넣으면 그 자체로 공개되기 때문 -
 GitHub Actions에서는 secrets.PRODUCTS_SHEET_URL로 주입한다)

[xlsx 보조 읽기]
- 같은 게시 링크를 output=xlsx로 바꿔 한 번 더 받아서(openpyxl 필요) CSV에서 빠지는
  (1) 파일명에 걸린 하이퍼링크 → 미리보기 링크, (2) 노란색 음영(신규/업데이트 표시) 을 읽는다.
- "이번 주 업데이트" 표시는 노란색 행만 대상으로 한다: 노란 행이 새로 생겼거나, 새로 노랗게 칠해졌거나,
  노란 상태에서 내용이 바뀐 경우에만 last_changed_at을 오늘로. (노란색이 아닌 행은 내용이 바뀌어도 표시 안 함)
- xlsx를 못 읽으면(라이브러리 없음/게시 범위 문제 등) 예전처럼 CSV만으로 동작한다.

주의:
- CSV는 서식이 빠지기 때문에, 셀에 파일명만 링크로 걸려있는 경우엔 실제 URL을 못 가져온다.
  "자료" 칸에 파일명 대신 실제 URL을 텍스트로 적어두면 그 링크는 그대로 살아남는다.
- 환경변수가 없으면 아무것도 하지 않고 조용히 끝난다 (기존 워크플로우를 깨지 않기 위함).

사용법:
    PRODUCTS_SHEET_URL="https://.../pub?output=csv" python sync_products.py
"""
import csv
import io
import json
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

KST = ZoneInfo("Asia/Seoul")
BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
PRODUCTS_PATH = DATA_DIR / "products.json"
MANUAL_INPUT_PATH = BASE_DIR / "manual_input" / "products_raw.json"

SHEET_URL = os.environ.get("PRODUCTS_SHEET_URL", "")

HEADER_ALIASES = {
    "매체": "platform",
    "매체 구분": "category",
    "내용": "description",
    "상품소개서 및 관련 자료": "material",
    "이름": "poc_name",
    "이메일": "poc_email",
    "전화번호": "poc_phone",
    "NEST": "nest",
    "업데이트 기준": "updated",
    "비고": "note",
    "기준 수수료율": "fee_rate",
    "참고사항(백피/마크업)": "fee_basis",
}


def fetch_rows(csv_text: str):
    """헤더 행을 찾아서 그 아래부터 데이터로 보고, 열 이름 기준으로 딕셔너리 리스트를 만든다.
    시트에 병합/설명용 상단 줄이 섞여 있어도 "매체" 헤더가 있는 줄을 자동으로 찾는다."""
    reader = list(csv.reader(io.StringIO(csv_text)))
    header_idx = next((i for i, row in enumerate(reader) if "매체" in row and "상품소개서 및 관련 자료" in row), None)
    if header_idx is None:
        return []

    header = reader[header_idx]
    col_keys = [HEADER_ALIASES.get(h.strip(), None) for h in header]

    rows = []
    for raw_row in reader[header_idx + 1:]:
        row = {}
        for key, value in zip(col_keys, raw_row):
            if key:
                row[key] = value.strip() if value else ""
        if row.get("platform"):
            rows.append(row)
    return rows


YELLOW_RGB = {"FFFFFF00", "00FFFF00", "FFFF00"}


def _xlsx_url(csv_url: str) -> str:
    if "output=csv" in csv_url:
        return csv_url.replace("output=csv", "output=xlsx")
    if "format=csv" in csv_url:
        return csv_url.replace("format=csv", "format=xlsx")
    return ""


def fetch_xlsx_meta(csv_url: str):
    """xlsx 게시본에서 행별 {링크, 노란색 여부}를 읽는다. 키: (매체명, 자료 칸 텍스트). 실패하면 None."""
    url = _xlsx_url(csv_url)
    if not url:
        return None
    try:
        import openpyxl  # 선택 의존성
        resp = requests.get(url, timeout=30)
        resp.raise_for_status()
        wb = openpyxl.load_workbook(io.BytesIO(resp.content), data_only=True)
    except Exception as e:  # noqa: BLE001 - 보조 기능이라 어떤 실패든 CSV만으로 계속 진행
        print(f"[안내] xlsx 보조 읽기 건너뜀: {type(e).__name__}: {e}")
        return None

    def is_yellow(cell):
        fill = cell.fill
        if not fill or fill.fill_type != "solid":
            return False
        rgb = getattr(fill.fgColor, "rgb", None)
        return isinstance(rgb, str) and rgb.upper() in YELLOW_RGB

    for ws in ([wb["매체 업데이트"]] if "매체 업데이트" in wb.sheetnames else wb.worksheets):
        header_row, cols = None, {}
        for row in ws.iter_rows(min_row=1, max_row=15):
            texts = {str(c.value).strip(): c.column for c in row if c.value is not None}
            if "매체" in texts and "상품소개서 및 관련 자료" in texts:
                header_row, cols = row[0].row, texts
                break
        if not header_row:
            continue
        meta = {}
        c_name, c_mat = cols["매체"], cols["상품소개서 및 관련 자료"]
        for row in ws.iter_rows(min_row=header_row + 1):
            name_cell = row[c_name - 1] if len(row) >= c_name else None
            if name_cell is None or not name_cell.value:
                continue
            mat_cell = row[c_mat - 1] if len(row) >= c_mat else None
            link = ""
            if mat_cell is not None and mat_cell.hyperlink is not None:
                link = mat_cell.hyperlink.target or ""
            meta[(str(name_cell.value).strip(), str(mat_cell.value or "").strip() if mat_cell else "")] = {
                "link": link, "highlighted": is_yellow(name_cell),
            }
        print(f"[안내] xlsx 보조 읽기: {len(meta)}행, 링크 {sum(1 for m in meta.values() if m['link'])}건, "
              f"노란색 {sum(1 for m in meta.values() if m['highlighted'])}건")
        return meta
    print("[안내] xlsx에서 '매체 업데이트' 헤더를 찾지 못해 건너뜀")
    return None


def build_products(rows):
    products = []
    for row in rows:
        name = row.get("platform", "")
        material = row.get("material", "")
        note = row.get("note", "")
        nest = row.get("nest", "")

        features = []
        if material and not material.startswith("http"):
            features.append(f"자료: {material}")
        if row.get("poc_name"):
            features.append(f"담당: {row['poc_name']}")
        if row.get("poc_email"):
            features.append(f"이메일: {row['poc_email']}")
        if row.get("poc_phone") and row["poc_phone"] != "-":
            features.append(f"전화: {row['poc_phone']}")
        if nest and nest not in ("-", "Naver게시판"):
            features.append(f"사내 자료명: {nest}")
        if row.get("updated"):
            features.append(f"최근 업데이트 기준: {row['updated']}")
        if note and note != "-" and not note.startswith("http"):
            features.append(f"비고: {note}")

        fee_rate = row.get("fee_rate", "")
        if fee_rate and fee_rate not in ("-",):
            try:
                pct = round(float(fee_rate) * 100)
                line = f"수수료율: {pct}%"
            except ValueError:
                line = f"수수료율: {fee_rate}"
            basis = row.get("fee_basis", "")
            if basis and basis != "-":
                line += f" ({basis})"
            if row.get("category"):
                line += f" · 영역: {row['category']}"
            features.append(line)

        link = material if material.startswith("http") else (note if note.startswith("http") else "")

        products.append({
            "platform": name,
            "category": row.get("category", ""),
            "summary": row.get("description", ""),
            "description": row.get("description", ""),
            "features": features,
            "link": link,
            "_material": material,  # 중복 판별용, 저장 직전에 제거
            "_meta_key": (name, material),
        })

    # 같은 "자료" 파일을 가리키는 항목이 여러 개면(빈 스텁 + 상세 버전 등) 정보가 더 많은 쪽만 남긴다.
    by_material = {}
    no_material = []
    for p in products:
        key = p["_material"]
        if not key:
            no_material.append(p)
            continue
        prev = by_material.get(key)
        if prev is None or len(p["category"]) + len(p["summary"]) > len(prev["category"]) + len(prev["summary"]):
            by_material[key] = p
    deduped = list(by_material.values()) + no_material
    for p in deduped:
        del p["_material"]
    return deduped


def apply_xlsx_meta(products, meta):
    for p in products:
        key = p.pop("_meta_key", None)
        m = meta.get(key) if meta else None
        if meta is not None:
            p["_highlighted"] = bool(m and m["highlighted"])
        if m and m["link"] and not p["link"]:
            p["link"] = m["link"]


def run():
    if not SHEET_URL:
        print("[안내] PRODUCTS_SHEET_URL이 설정되지 않아 상품소개서 동기화를 건너뜁니다.")
        return

    try:
        resp = requests.get(SHEET_URL, timeout=20)
        resp.raise_for_status()
    except requests.RequestException as e:
        print(f"[에러] 상품소개서 시트 요청 실패: {e}")
        return

    rows = fetch_rows(resp.content.decode("utf-8-sig", errors="replace"))
    if not rows:
        print("[에러] 시트에서 헤더('매체', '상품소개서 및 관련 자료')를 찾지 못했습니다.")
        return

    products = build_products(rows)
    meta = fetch_xlsx_meta(SHEET_URL)
    apply_xlsx_meta(products, meta)

    prev = {}
    if PRODUCTS_PATH.exists():
        try:
            prev = json.loads(PRODUCTS_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    prev_entries = prev.get("products", [])
    prev_by_name = {p["platform"]: p for p in prev_entries}

    # CSV로 게시하면 셀에 파일명으로 걸려있는 구글 드라이브 하이퍼링크는 못 가져온다
    # (CSV엔 서식이 안 남음). 그래서 텍스트로 된 URL이 없으면, 이전에 수동으로 복구해둔
    # PDF 미리보기 링크를 그대로 이어받아 매주 자동 동기화 때 미리보기가 다시 깨지지 않게 한다.
    carried_over = 0
    for p in products:
        prev_link = prev_by_name.get(p["platform"], {}).get("link", "")
        # 시트에 폴더 링크만 걸려 있으면 미리보기가 안 되므로, 이전에 찾아둔 파일(PDF) 링크가 있으면 그걸 유지한다.
        downgraded_to_folder = "/folders/" in p["link"] and "/file/d/" in prev_link
        if prev_link and (not p["link"] or downgraded_to_folder):
            p["link"] = prev_link
            carried_over += 1
    if carried_over:
        print(f"[안내] CSV에 없는 미리보기 링크 {carried_over}건은 이전 데이터에서 이어받음")

    # "이번 주 업데이트된 상품소개서"를 대시보드 상단에 보여주기 위해, 실제로 내용이 바뀐 항목만
    # last_changed_at을 오늘로 갱신한다 (그냥 스크립트가 훑고 지나간 것만으로는 안 바꿈 -
    # 예전엔 매주 전부 다 "오늘 업데이트"로 찍혀서 의미가 없었음).
    # 이 기능 도입 전 데이터(_signature가 하나도 없음)와 비교할 때는 기준선이 아예 없으므로,
    # 그 첫 실행에서만 전체를 "변경 없음"으로 두고 기준선만 새로 잡는다. 그 이후로는 신규 매체가
    # 생기거나 내용이 바뀔 때마다 정상적으로 잡힌다.
    is_bootstrap_run = bool(prev_by_name) and not any("_signature" in p for p in prev_by_name.values())
    today = datetime.now(KST).strftime("%Y-%m-%d")
    changed_count = 0
    for p in products:
        signature = json.dumps(
            {"category": p["category"], "summary": p["summary"], "features": p["features"], "link": p["link"]},
            ensure_ascii=False, sort_keys=True,
        )
        # 시트에 같은 매체명이 두 줄 이상 있으면(예: 마미톡, 챌린저스) 이름만으로 짝을 지으면
        # 엉뚱한 줄과 비교돼서 매주 "변경됨"으로 잘못 잡힌다. 같은 이름 중 내용이 똑같은 이전 항목이
        # 있으면 그걸 우선 짝으로 쓴다.
        prev_entry = next(
            (e for e in prev_entries if e["platform"] == p["platform"] and e.get("_signature") == signature),
            prev_by_name.get(p["platform"]),
        )
        changed = prev_entry is None or prev_entry.get("_signature") != signature
        if "_highlighted" in p:
            # 노란색 기준: 노란 행이 신규/새로 칠해짐/노란 상태로 내용 변경일 때만 표시
            newly_yellow = p["_highlighted"] and not (prev_entry or {}).get("_highlighted", False)
            changed = p["_highlighted"] and (changed or newly_yellow)
        if is_bootstrap_run:
            p["last_changed_at"] = ""
        elif changed:
            p["last_changed_at"] = today
            changed_count += 1
        else:
            p["last_changed_at"] = (prev_entry or {}).get("last_changed_at", "")
        p["_signature"] = signature
        p["updated_at"] = today
    print(f"[안내] 이번 동기화에서 실제로 내용이 바뀐 매체: {changed_count}건")
    products.sort(key=lambda p: p["platform"])

    MANUAL_INPUT_PATH.parent.mkdir(exist_ok=True)
    INTERNAL_ONLY_FIELDS = {"updated_at", "last_changed_at", "_signature", "_highlighted"}
    MANUAL_INPUT_PATH.write_text(
        json.dumps(
            [{k: v for k, v in p.items() if k not in INTERNAL_ONLY_FIELDS} for p in products],
            ensure_ascii=False, indent=2,
        ),
        encoding="utf-8",
    )

    output = {
        "generated_at": datetime.now(KST).isoformat(timespec="seconds"),
        "products": products,
    }
    DATA_DIR.mkdir(exist_ok=True)
    PRODUCTS_PATH.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"상품소개서 {len(products)}건 동기화 완료 -> {PRODUCTS_PATH}")


if __name__ == "__main__":
    run()
