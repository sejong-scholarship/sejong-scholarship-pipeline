"""세종대 장학 게시판(notice7.do)에서 정답셋 원문을 모은다.

요청은 `polite.PoliteFetcher`로만 보내며 모든 요청 사이 10초 이상 쉰다 (robots.txt
`Crawl-delay: 10`). 첨부파일(`/_attach/`, `mode=download`)은 요청하지 않는다.
받은 HTML은 `.cache/goldset/sejong_board/`(gitignore)에 두고, 이미 있으면 다시 받지 않는다.

단계:
    # 1. 목록 페이지 수집 (offset 0, 10, ..., 800)
    uv run python scripts/goldset/fetch_sejong_board.py list --max-offset 800
    # 2. 목록 → 글 색인 CSV (.cache/goldset/sejong_board/index.csv) + 분류 통계
    uv run python scripts/goldset/fetch_sejong_board.py index
    # 3. 선택 목록(scripts/goldset/sejong_selection.csv)의 상세 페이지 수집 → .txt + manifest
    uv run python scripts/goldset/fetch_sejong_board.py fetch
    # 평가 전용 세트(holdout): 다른 선택 목록·저장 폴더. 정답셋(eval/goldset)과 겹치는 글은 거부한다
    uv run python scripts/goldset/fetch_sejong_board.py fetch --selection scripts/goldset/sejong_holdout_selection.csv --out-dir eval/holdout
    # --dry-run: 요청할 건수만 출력 (요청 없음)
"""

import argparse
import csv
import pathlib
import re
import sys
from collections import Counter

from bs4 import BeautifulSoup, NavigableString, Tag

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from manifest import write_manifest_rows
from polite import PoliteFetcher

ROOT = pathlib.Path(__file__).resolve().parents[2]
CACHE = ROOT / ".cache/goldset/sejong_board"
SELECTION = pathlib.Path(__file__).resolve().parent / "sejong_selection.csv"
BASE = "https://www.sejong.ac.kr/kor/intro/notice7.do"
LIST_URL = BASE + "?mode=list&articleLimit=10&article.offset={offset}"
VIEW_URL = BASE + "?mode=view&articleNo={article_no}"

# 신청 공고가 아닌 글 (선발결과·지급안내·국가근로·근로장학 등)
NOT_APPLICATION = re.compile(
    r"결과|합격|선발자|발표|지급|입금|근로|명단|취소|설명회|만족도|설문|"
    r"수혜|환수|반환|대출|융자|상환|이자|등록절차|심사 기준|미시행")
APPLICATION = re.compile(r"신청|모집|추천|선발\s*(안내|공고)|공고|접수|Application", re.IGNORECASE)


def classify_title(title: str) -> str:
    """제목만 보고 `application` / `other`로 추정한다 (통계·후보 추리기용)."""
    if NOT_APPLICATION.search(title):
        return "other"
    return "application" if APPLICATION.search(title) else "other"


# ---------- 목록 ----------

def cmd_list(args, fetcher: PoliteFetcher) -> None:
    (CACHE / "list").mkdir(parents=True, exist_ok=True)
    for offset in range(args.min_offset, args.max_offset + 1, 10):
        path = CACHE / "list" / f"offset_{offset}.html"
        if path.exists():
            continue
        path.write_bytes(fetcher.get(LIST_URL.format(offset=offset)))
        print(f"list offset={offset}", flush=True)


def parse_list(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    rows = []
    for tr in soup.select("table tbody tr"):
        a = tr.select_one(".b-title-box a[href*='articleNo=']")
        if a is None:
            continue
        m = re.search(r"articleNo=(\d+)", a["href"])
        title = a.select_one(".b-title")
        rows.append({
            "article_no": m.group(1),
            "title": " ".join((title or a).get_text(" ").split()),
            "notice": "b-top-box" in (tr.get("class") or []),
            "writer": _text(tr.select_one(".b-m-con .b-writer")),
            "date": _text(tr.select_one(".b-m-con .b-date")).replace(".", "-"),
        })
    return rows


def _text(node) -> str:
    return " ".join(node.get_text(" ").split()) if node else ""


def cmd_index(args) -> None:
    seen: dict[str, dict] = {}
    pages = sorted((CACHE / "list").glob("offset_*.html"),
                   key=lambda p: int(p.stem.split("_")[1]))
    for page in pages:
        for row in parse_list(page.read_text(encoding="utf-8")):
            seen.setdefault(row["article_no"], row)
    rows = sorted(seen.values(), key=lambda r: r["date"], reverse=True)
    for r in rows:
        r["kind_guess"] = classify_title(r["title"])
    with (CACHE / "index.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["article_no", "date", "writer", "notice", "kind_guess",
                                          "title"])
        w.writeheader()
        w.writerows(rows)
    total = Counter(r["date"][:4] for r in rows)
    app = Counter(r["date"][:4] for r in rows if r["kind_guess"] == "application")
    print(f"목록 {len(pages)}페이지, 글 {len(rows)}건, 신청 공고 추정 "
          f"{sum(app.values())}건 ({sum(app.values()) / max(len(rows), 1):.0%})")
    for year in sorted(total):
        print(f"  {year}: {app[year]}/{total[year]}")


# ---------- 상세 ----------

BODY_STOP = re.compile(r"^(이전글|다음글|Prev|Next|목록)\b")
TITLE_LINE = re.compile(r"^(작성자|작성부서|등록일|작성일|조회수|조회)\s*[:：]?")
HANGUL = re.compile(r"[가-힣]")
LATIN = re.compile(r"[A-Za-z]")


def _cell_text(cell: Tag) -> str:
    return " ".join(cell.get_text(" ").split())


def _block_lines(node) -> list[str]:
    """블록 요소 단위로 줄을 나눈다. 표는 행마다 셀을 ` | `로 잇는다."""
    lines: list[str] = []
    buf: list[str] = []

    def flush():
        text = " ".join("".join(buf).split())
        if text:
            lines.append(text)
        buf.clear()

    def walk(n):
        if isinstance(n, NavigableString):
            if n.__class__.__name__ in ("Comment", "Script", "Stylesheet"):
                return
            buf.append(str(n))
            return
        if not isinstance(n, Tag) or n.name in ("script", "style", "noscript", "button"):
            return
        if n.name == "table":
            flush()
            for tr in n.find_all("tr"):
                cells = [_cell_text(c) for c in tr.find_all(["td", "th"], recursive=False)]
                cells = [c for c in cells if c]
                if cells:
                    lines.append(" | ".join(cells))
            return
        if n.name == "br":
            flush()
            return
        block = n.name in ("p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "ul",
                           "ol", "dl", "dt", "dd", "section", "article", "blockquote", "pre")
        if block:
            flush()
        for child in n.children:
            walk(child)
        if block:
            flush()

    walk(node)
    flush()
    return lines


def is_english_line(line: str) -> bool:
    """한글이 없고 영문 글자가 10자 이상인 줄."""
    return not HANGUL.search(line) and len(LATIN.findall(line)) >= 10


def drop_english_translation(lines: list[str]) -> list[str]:
    """한국어 본문 뒤에 붙는 영문 번역 단락을 뺀다.

    영문 줄에서 시작해 그 뒤(글자가 있는 줄 기준) 70% 이상이 한글 없는 줄이면 그 지점부터
    끝까지를 번역으로 본다. 한국어 본문 중간의 짧은 영문 줄(URL 등)은 남는다.
    """
    for i, line in enumerate(lines):
        if not is_english_line(line):
            continue
        rest = [x for x in lines[i:] if HANGUL.search(x) or LATIN.search(x)]
        if sum(not HANGUL.search(x) for x in rest) >= 0.7 * len(rest):
            return lines[:i]
    return lines


def extract_view(html: str) -> dict:
    """상세 페이지 HTML → 제목·작성부서·게시일·본문 줄."""
    soup = BeautifulSoup(html, "html.parser")
    wrap = soup.select_one(".b-view-common-wrap") or soup.select_one(".b-view-wrap")
    if wrap is None:
        raise ValueError("본문 컨테이너(b-view-common-wrap)를 찾지 못함")
    title = _text(wrap.select_one(".b-title-box .b-title") or wrap.select_one(".b-title"))
    info = wrap.select(".b-info li")
    writer = _text(info[0]) if info and "b-date" not in (info[0].get("class") or []) else ""
    date = _text(wrap.select_one(".b-info .b-date") or wrap.select_one(".b-date")).replace(".", "-")
    content = wrap.select_one(".b-content-box") or wrap.select_one(".b-con-box")
    if content is None:
        raise ValueError("본문 영역(b-content-box)을 찾지 못함")
    for junk in content.select(".b-file-box, .b-pager-box, .b-btn-wrap"):
        junk.decompose()
    lines = []
    for line in _block_lines(content):
        if BODY_STOP.match(line):
            break
        if not TITLE_LINE.match(line):
            lines.append(line)
    return {"title": title, "writer": writer, "date": date,
            "lines": drop_english_translation(lines)}


GOLDSET_DIR = ROOT / "eval/goldset"


def read_selection(path: pathlib.Path = SELECTION) -> list[dict]:
    with path.open(encoding="utf-8") as f:
        return [r for r in csv.DictReader(f) if r["article_no"].strip()]


def _resolve(path: pathlib.Path) -> pathlib.Path:
    return path if path.is_absolute() else ROOT / path


def check_holdout_overlap(selection: list[dict], out_dir: pathlib.Path,
                          goldset_dir: pathlib.Path | None = None) -> list[str]:
    """평가 전용 폴더로 받을 때 정답셋과 겹치는 글 번호 (겹치면 평가가 오염된다)."""
    goldset_dir = goldset_dir or GOLDSET_DIR
    if out_dir.resolve() == goldset_dir.resolve():
        return []
    existing = {p.stem for p in (goldset_dir / "sejong_board").glob("*.txt")}
    existing |= {r["article_no"].strip() for r in read_selection(SELECTION)}
    return sorted({s["article_no"] for s in selection} & existing)


def cmd_fetch(args, fetcher: PoliteFetcher) -> int:
    selection_path = _resolve(args.selection)
    base = _resolve(args.out_dir)
    selection = read_selection(selection_path)
    dup = check_holdout_overlap(selection, base)
    if dup:
        print(f"정답셋과 겹치는 글이 있다 (평가 전용 세트에 넣을 수 없음): {', '.join(dup)}", file=sys.stderr)
        return 2
    todo = [s["article_no"] for s in selection if not (CACHE / "view" / f"{s['article_no']}.html").exists()]
    print(f"선택 {len(selection)}건 · 새로 요청 {len(todo)}건 (요청 사이 10초 이상, 약 {len(todo) * 11 // 60 + 1}분)")
    if args.dry_run:
        return 0
    out = base / "sejong_board"
    (CACHE / "view").mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("*.txt"):  # 선택 목록에서 빠진 글의 원문을 남기지 않는다
        old.unlink()
    manifest_rows = []
    for sel in selection:
        no = sel["article_no"]
        cached = CACHE / "view" / f"{no}.html"
        url = VIEW_URL.format(article_no=no)
        if not cached.exists():
            cached.write_bytes(fetcher.get(url))
            print(f"view {no}", flush=True)
        view = extract_view(cached.read_text(encoding="utf-8"))
        text = "\n".join([view["title"], *view["lines"]]) + "\n"
        (out / f"{no}.txt").write_text(text, encoding="utf-8")
        manifest_rows.append({
            "source": "sejong_board", "source_id": no, "title": view["title"],
            "url_or_row": url, "posted": view["date"], "category_guess": sel["category_guess"],
            "reason": sel["reason"],
        })
    write_manifest_rows("sejong_board", manifest_rows, base / "manifest.csv")
    print(f"{len(manifest_rows)}건 저장 → {out}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("list")
    pl.add_argument("--min-offset", type=int, default=0)
    pl.add_argument("--max-offset", type=int, required=True)
    sub.add_parser("index")
    pf = sub.add_parser("fetch")
    pf.add_argument("--selection", type=pathlib.Path, default=SELECTION,
                    help="선택 목록 CSV (article_no,category_guess,reason)")
    pf.add_argument("--out-dir", type=pathlib.Path, default=pathlib.Path("eval/goldset"),
                    help="저장 폴더 (<폴더>/sejong_board/*.txt + <폴더>/manifest.csv). 평가 전용 세트는 eval/holdout")
    pf.add_argument("--dry-run", action="store_true", help="요청할 건수만 출력")
    args = p.parse_args(argv)
    fetcher = PoliteFetcher(CACHE / "requests.log")
    if args.cmd == "list":
        cmd_list(args, fetcher)
    elif args.cmd == "index":
        cmd_index(args)
    else:
        return cmd_fetch(args, fetcher)
    return 0


if __name__ == "__main__":
    sys.exit(main())
