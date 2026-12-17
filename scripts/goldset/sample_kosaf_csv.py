"""한국장학재단 학자금지원정보(대학생) CSV에서 정답셋 원문을 시드 고정 무작위로 뽑는다.

출처: 공공데이터포털 데이터셋 15028252 (https://www.data.go.kr/data/15028252/fileData.do),
이용허락범위 제한 없음, 로그인 없이 다운로드. 원본 CSV는 `.cache/goldset/kosaf_csv/`
(gitignore)에만 두고 커밋하지 않는다. 받은 파일은 데이터로만 읽는다.

    # 1. 원본 CSV 다운로드 (요청 2회, 10초 이상 간격) → SHA256 출력
    uv run python scripts/goldset/sample_kosaf_csv.py download
    # 2. 4년제 대학생 대상 장학금 행에서 25건 → eval/goldset/kosaf_csv/<번호>.txt + manifest
    uv run python scripts/goldset/sample_kosaf_csv.py sample --csv .cache/goldset/kosaf_csv/<파일>.csv
    # 3. 25건 더 (이미 뽑힌 행은 빼고 같은 시드로, 기존 .txt·manifest 행은 그대로) → 총 50건
    uv run python scripts/goldset/sample_kosaf_csv.py sample --csv <파일>.csv --extend
"""

import argparse
import csv
import hashlib
import io
import json
import pathlib
import random
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from manifest import read_manifest_rows, write_manifest_rows
from polite import PoliteFetcher

ROOT = pathlib.Path(__file__).resolve().parents[2]
CACHE = ROOT / ".cache/goldset/kosaf_csv"
OUT = ROOT / "eval/goldset/kosaf_csv"
DATASET_PK = "15028252"
DATASET_DETAIL_PK = "uddi:5f7d9941-264f-4e3b-be06-94e9e863a54e"
INFO_URL = "https://www.data.go.kr/tcs/dss/selectFileDataDownload.do"
FILE_URL = "https://www.data.go.kr/cmm/cmm/fileDownload.do?atchFileId={id}&fileDetailSn={sn}"
SEED = 20261217
SAMPLE_SIZE = 25

UNDERGRAD_GRADES = ("대학신입생", "대학2학기", "대학3학기", "대학4학기", "대학5학기", "대학6학기",
                    "대학7학기", "대학8학기이상")


def decode_csv(raw: bytes) -> list[dict]:
    """공공데이터포털 CSV는 CP949. 혹시 UTF-8(BOM)이면 그것으로 읽는다."""
    for enc in ("utf-8-sig", "cp949"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError("CSV 인코딩을 알 수 없음")
    rows = list(csv.DictReader(io.StringIO(text)))
    for r in rows:
        for k in r:
            r[k] = (r[k] or "").strip()
    return rows


def is_four_year_undergrad(row: dict) -> bool:
    """4년제 대학 학부생이 지원할 수 있는 행 (대학구분에 4년제, 학년구분에 학부 학기)."""
    return "4년제" in row["대학구분"] and any(g in row["학년구분"] for g in UNDERGRAD_GRADES)


def eligible_rows(rows: list[dict]) -> list[dict]:
    """4년제 대학생 대상 + 상품구분 '장학금'(학자금 대출 제외)."""
    return [r for r in rows if is_four_year_undergrad(r) and r["상품구분"] == "장학금"]


def sample_rows(rows: list[dict], k: int = SAMPLE_SIZE, seed: int = SEED) -> list[dict]:
    ordered = sorted(eligible_rows(rows), key=lambda r: int(r["번호"]))
    return sorted(random.Random(seed).sample(ordered, k), key=lambda r: int(r["번호"]))


def sample_more(rows: list[dict], existing_ids: set[str], k: int = SAMPLE_SIZE,
                seed: int = SEED) -> list[dict]:
    """이미 뽑힌 행(`existing_ids`, 번호)을 뺀 나머지에서 같은 시드로 k건 더 뽑는다."""
    ordered = sorted((r for r in eligible_rows(rows) if r["번호"] not in existing_ids),
                     key=lambda r: int(r["번호"]))
    return sorted(random.Random(seed).sample(ordered, k), key=lambda r: int(r["번호"]))


def row_to_text(row: dict) -> str:
    """행 → `컬럼명: 값` 줄. 값 안의 줄바꿈은 공백으로 바꿔 한 줄을 유지한다."""
    return "".join(f"{k}: {' '.join(v.split())}\n" for k, v in row.items())


def category_guess(row: dict) -> str:
    """추천필요여부에 학교(총장·학교장·대학) 추천이 적혀 있으면 추천형, 아니면 교외 직접 신청."""
    rec = row["추천필요여부 상세내용"]
    if any(w in rec for w in ("총장", "학교장", "대학", "학장")) and "불필요" not in rec:
        return "external_recommended"
    return "external_direct"


def cmd_download(args) -> None:
    fetcher = PoliteFetcher(CACHE / "requests.log")
    info = json.loads(fetcher.get(INFO_URL, form={
        "publicDataDetailPk": DATASET_DETAIL_PK, "publicDataPk": DATASET_PK, "atchFileId": "",
        "fileDetailSn": "1", "publicDataTyCode": "PR0051"}))
    if not info.get("status"):
        raise SystemExit(f"다운로드 정보 조회 실패: {info.get('error')}")
    name = info["dataSetFileDetailInfo"]["dataNm"]
    url = FILE_URL.format(id=info["atchFileId"], sn=info["fileDetailSn"])
    raw = fetcher.get(url)
    path = CACHE / f"{name}.csv"
    path.write_bytes(raw)
    print(f"저장: {path}\nURL: {url}\nSHA256: {hashlib.sha256(raw).hexdigest()}")


def cmd_sample(args) -> None:
    raw = pathlib.Path(args.csv).read_bytes()
    rows = decode_csv(raw)
    four_year = [r for r in rows if is_four_year_undergrad(r)]
    eligible = eligible_rows(rows)
    OUT.mkdir(parents=True, exist_ok=True)
    manifest_rows = []
    if args.extend:  # 기존 원문·manifest 행을 지우지 않고 새 행만 더한다
        existing = {p.stem for p in OUT.glob("*.txt")}
        picked = sample_more(rows, existing, args.k, args.seed)
        manifest_rows = read_manifest_rows("kosaf_csv")
    else:
        picked = sample_rows(rows, args.k, args.seed)
        for old in OUT.glob("*.txt"):
            old.unlink()
    for r in picked:
        no = r["번호"]
        (OUT / f"{no}.txt").write_text(row_to_text(r), encoding="utf-8")
        manifest_rows.append({
            "source": "kosaf_csv", "source_id": no, "title": f"{r['운영기관명']} {r['상품명']}",
            "url_or_row": f"번호={no}", "posted": r["모집시작일"],
            "category_guess": category_guess(r),
            "reason": f"4년제 대학생 대상 장학금 행에서 시드 {args.seed} 무작위",
        })
    write_manifest_rows("kosaf_csv", manifest_rows)
    print(f"SHA256 {hashlib.sha256(raw).hexdigest()}")
    print(f"전체 {len(rows)}행, 4년제 대학생 대상 {len(four_year)}행, 그중 장학금 {len(eligible)}행,"
          f" 표본 {len(picked)}건")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("download")
    ps = sub.add_parser("sample")
    ps.add_argument("--csv", required=True)
    ps.add_argument("--k", type=int, default=SAMPLE_SIZE)
    ps.add_argument("--seed", type=int, default=SEED)
    ps.add_argument("--extend", action="store_true",
                    help="이미 뽑은 행을 빼고 같은 시드로 k건 더 (기존 파일 유지)")
    args = p.parse_args(argv)
    cmd_download(args) if args.cmd == "download" else cmd_sample(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
