"""라벨링 도구 CLI.

    uv run python -m sejong_pipeline.label serve                       # 라벨을 eval/goldset에 저장
    uv run python -m sejong_pipeline.label serve --out eval/goldset-pilot/이름 --labeler 이름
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
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--no-browser", action="store_true", help="브라우저를 자동으로 열지 않는다")
    args = p.parse_args(argv)

    if not args.goldset.is_dir():
        print(f"원문 폴더가 없다: {args.goldset}", file=sys.stderr)
        return 2
    app = LabelApp(args.goldset, args.out or args.goldset, args.labeler)
    if not app.notices:
        print(f"원문(.txt)이 없다: {args.goldset}", file=sys.stderr)
        return 2
    if app.shared_out:
        print("*** 공용 폴더에 저장 중 — 시범은 --out eval/goldset-pilot/<이름> ***")
    try:
        server = make_server(app, args.port)
    except OSError as e:
        print(f"포트 {args.port}를 열 수 없다: {e} (--port로 다른 번호)", file=sys.stderr)
        return 2
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"공고 {len(app.notices)}건 · 라벨 저장: {app.out} · {url}  (끝내려면 Ctrl+C)")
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
