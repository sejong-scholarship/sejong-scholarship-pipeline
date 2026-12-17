"""라벨링 도구 CLI.

    uv run python -m sejong_pipeline.label serve                       # 본 라벨링: 라벨을 eval/goldset에 저장
    uv run python -m sejong_pipeline.label serve --mode pilot          # 시범: 화면에서 이름을 정하고 eval/goldset-pilot/<이름>에 저장
    uv run python -m sejong_pipeline.label serve --out eval/goldset-pilot/이름 --labeler 이름   # 옛 방식(그대로 동작)
"""

from __future__ import annotations

import argparse
import pathlib
import sys
import webbrowser

from sejong_pipeline.label.server import LabelApp, make_server


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m sejong_pipeline.label")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="라벨링 웹 도구를 127.0.0.1에 띄운다")
    s.add_argument("--goldset", type=pathlib.Path, default=pathlib.Path("eval/goldset"),
                   help="원문(.txt) 폴더 (기본 eval/goldset). 원문은 읽기만 한다")
    s.add_argument("--out", type=pathlib.Path,
                   help="라벨 저장 폴더 (기본: --goldset과 같음). 시범: eval/goldset-pilot/<이름>")
    s.add_argument("--labeler", default="", help="라벨러 이름 (화면에서도 바꿀 수 있다)")
    s.add_argument("--mode", choices=("final", "pilot"), default="final",
                   help="final: 공용 goldset에 저장(기본) · pilot: 화면에서 고른 이름의 "
                        "eval/goldset-pilot/<이름>에 저장하고 시범 10건만 보여 준다")
    s.add_argument("--pilot-ids", default="",
                   help="시범 대상 직접 지정: 출처/id,출처/id,... (기본: manifest 위에서부터 출처별 5건)")
    s.add_argument("--allowed-host", action="append", default=[], metavar="HOST",
                   help="허용할 Host 이름 추가 (반복 가능). 기본은 127.0.0.1·localhost만")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--no-browser", action="store_true", help="브라우저를 자동으로 열지 않는다")
    args = p.parse_args(argv)

    if not args.goldset.is_dir():
        print(f"원문 폴더가 없다: {args.goldset}", file=sys.stderr)
        return 2
    pilot_ids = None
    if args.pilot_ids.strip():
        pilot_ids = []
        for part in args.pilot_ids.split(","):
            src, sep, sid = part.strip().partition("/")
            if not sep or not src or not sid:
                print(f"--pilot-ids 형식 오류: {part!r} (출처/id)", file=sys.stderr)
                return 2
            pilot_ids.append((src, sid))
    try:
        app = LabelApp(args.goldset, args.out, args.labeler, mode=args.mode, pilot_ids=pilot_ids,
                       allowed_hosts=args.allowed_host)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    if not app.notices:
        print(f"원문(.txt)이 없다: {args.goldset}", file=sys.stderr)
        return 2
    if app.shared_out:
        print("*** 공용 폴더에 저장 중 — 시범은 --mode pilot ***")
    try:
        server = make_server(app, args.port)
    except OSError as e:
        print(f"포트 {args.port}를 열 수 없다: {e} (--port로 다른 번호)", file=sys.stderr)
        return 2
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    where = app.out if app.mode == "final" or app.out_fixed else f"{app.pilot_root}/<이름>"
    print(f"[{args.mode}] 공고 {len(app.notices)}건 · 라벨 저장: {where} · {url}  (끝내려면 Ctrl+C)")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("종료")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
