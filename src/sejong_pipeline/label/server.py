"""라벨링 도구 서버 (표준 라이브러리 http.server, 127.0.0.1 전용).

- 원문은 `--goldset/<출처>/<source_id>.txt` 목록(시작 시 확정)만 열 수 있다. 요청 경로의 출처·id는
  이 목록과 정확히 일치해야 하므로 경로 조작이 통하지 않는다.
- 원문 .txt는 쓰지 않는다. 라벨은 `--out/<출처>/<source_id>.json`에 임시 파일 → `os.replace`로 쓴다.
- 덮어쓰기 방지: GET 라벨 응답에 파일 해시(`label_hash`, 파일이 없으면 null)를 담고, PUT은
  `{"base_hash": <불러올 때의 해시>, "label": {...}}`를 받는다. 지금 파일 해시와 다르면 409.
- 전체 스키마 라벨(`label_version` 없음)·깨진 JSON 파일은 읽기 전용이다 (저장하면 다른 필드가 사라진다) — PUT은 403.
- 저장 시 라벨 스키마 + 학과 코드 + 근거 quote(원문 부분 문자열) + none 모순을 검사한다.
- LLM·외부 네트워크를 쓰지 않는다.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import pathlib
import re
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

from sejong_pipeline.schema import goldset_label
from sejong_pipeline.schema.departments import load_departments
from sejong_pipeline.schema.validate import (
    condition_errors,
    department_errors,
    quote_errors,
    validate,
)

STATIC = pathlib.Path(__file__).parent / "static"
MAX_BODY = 1_000_000
HOSTS = {"127.0.0.1", "localhost"}
NOT_STARTED = "not_started"


class Conflict(Exception):
    """불러온 뒤 다른 곳에서 파일이 바뀌었다."""


class ReadOnly(Exception):
    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def file_hash(path: pathlib.Path) -> str | None:
    """파일 내용의 sha256 (파일이 없으면 None)."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


class SaveError(Exception):
    def __init__(self, errors: list[dict]):
        super().__init__("저장 거부")
        self.errors = errors


def _err(text: str) -> dict:
    """`"$.conditions[0].min: 메시지"` → {path, message}."""
    path, sep, msg = text.partition(": ")
    return {"path": path, "message": msg} if sep else {"path": "$", "message": text}


def atomic_write_json(path: pathlib.Path, doc: dict) -> None:
    """같은 폴더 임시 파일에 쓰고 `os.replace`로 바꾼다 (실패해도 기존 파일은 그대로, 임시 파일은 지움)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        pathlib.Path(tmp).unlink(missing_ok=True)
        raise


class LabelApp:
    def __init__(self, goldset: pathlib.Path, out: pathlib.Path, labeler: str = ""):
        self.goldset = goldset.resolve()
        self.out = out.resolve()
        self.labeler = labeler
        self.shared_out = self.out == self.goldset  # 공용 정답셋 폴더에 직접 저장 중인가
        self._lock = threading.Lock()  # 해시 확인 + 쓰기를 한 덩어리로
        self.titles = self._manifest_titles()
        # (출처, source_id) → 원문 경로. 이 목록이 허용 목록(화이트리스트)이다.
        self.notices: dict[tuple[str, str], pathlib.Path] = {}
        for txt in sorted(self.goldset.glob("*/*.txt")):
            self.notices[(txt.parent.name, txt.stem)] = txt

    def _manifest_titles(self) -> dict[tuple[str, str], tuple[str, str]]:
        path = self.goldset / "manifest.csv"
        if not path.exists():
            return {}
        with path.open(encoding="utf-8", newline="") as f:
            return {(r["source"], r["source_id"]): (r["title"], r.get("posted", ""))
                    for r in csv.DictReader(f)}

    # --- 읽기 ---
    def label_path(self, key: tuple[str, str]) -> pathlib.Path:
        return self.out / key[0] / f"{key[1]}.json"

    def read_label(self, key: tuple[str, str]) -> dict | None:
        path = self.label_path(key)
        if not path.exists():
            return None
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return doc if isinstance(doc, dict) else None

    def status(self, doc: dict | None) -> tuple[str, list[str]]:
        if doc is None:
            return NOT_STARTED, []
        return goldset_label.label_status(doc), goldset_label.missing_fields(doc)

    def list_notices(self) -> list[dict]:
        rows = []
        for key, txt in self.notices.items():
            title, posted = self.titles.get(key, ("", ""))
            if not title:
                title = txt.read_text(encoding="utf-8").split("\n", 1)[0][:80]
            status, missing = self.status(self.read_label(key))
            rows.append({"source": key[0], "source_id": key[1], "title": title, "posted": posted,
                         "status": status, "missing": missing})
        return rows

    def readonly_kind(self, key: tuple[str, str]) -> str | None:
        """저장하면 기존 내용이 사라지는 파일: legacy(전체 스키마 라벨), unreadable(깨진 JSON)."""
        if not self.label_path(key).exists():
            return None
        doc = self.read_label(key)
        if doc is None:
            return "unreadable"
        return None if goldset_label.is_goldset_label(doc) else "legacy"

    def get_notice(self, key: tuple[str, str]) -> dict:
        doc = self.read_label(key)
        status, missing = self.status(doc)
        return {"source": key[0], "source_id": key[1], "text": self.notices[key].read_text(
            encoding="utf-8"), "label": doc, "status": status, "missing": missing,
            "label_hash": file_hash(self.label_path(key)), "readonly": self.readonly_kind(key)}

    def departments(self) -> list[dict]:
        return [{"code": d.code, "name": d.name, "college": d.college, "field": d.field,
                 "aliases": list(d.aliases)} for d in load_departments().values()]

    # --- 저장 ---
    def check_label(self, key: tuple[str, str], doc: object) -> list[dict]:
        if not isinstance(doc, dict):
            return [{"path": "$", "message": "라벨은 JSON 객체여야 한다"}]
        errors = self._explain(doc, validate("goldset-label", doc))
        src = doc.get("source")
        if isinstance(src, dict) and (src.get("type"), src.get("source_id")) != key:
            errors.append(f"$.source: 경로({key[0]}/{key[1]})와 다르다")
        if not errors:
            errors += department_errors(doc)
            errors += quote_errors(doc, self.notices[key])
            errors += goldset_label.semantic_errors(doc)
        return [_err(e) for e in errors]

    @staticmethod
    def _explain(doc: dict, errors: list[str]) -> list[str]:
        """`conditions[i]`의 "어느 스키마에도 맞지 않음"을 타입별 검증의 구체적 오류로 바꾼다."""
        out: list[str] = []
        for e in errors:
            path, _, msg = e.partition(": ")
            m = re.fullmatch(r"\$\.conditions\[(\d+)\]", path)
            if m and "any of the given schemas" in msg:
                detail = condition_errors(doc["conditions"][int(m.group(1))], path)
                out += detail or [e]
            else:
                out.append(e)
        return out

    def save_label(self, key: tuple[str, str], doc: object, base_hash: str | None) -> dict:
        if isinstance(doc, dict) and not doc.get("labeler") and self.labeler:
            doc = {**doc, "labeler": self.labeler}
        path = self.label_path(key)
        with self._lock:
            if file_hash(path) != base_hash:
                raise Conflict
            kind = self.readonly_kind(key)
            if kind:
                raise ReadOnly(kind)
            errors = self.check_label(key, doc)
            if errors:
                raise SaveError(errors)
            atomic_write_json(path, doc)  # type: ignore[arg-type]
            new_hash = file_hash(path)
        status, missing = self.status(doc)  # type: ignore[arg-type]
        return {"ok": True, "status": status, "missing": missing, "hash": new_hash}


def make_handler(app: LabelApp):
    class Handler(BaseHTTPRequestHandler):
        server_version = "label"

        def log_message(self, *args):  # 조용히
            pass

        # 응답
        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
            return host in HOSTS  # DNS rebinding 방지

        def _key(self, parts: list[str]) -> tuple[str, str] | None:
            if len(parts) != 2:
                return None
            key = (unquote(parts[0]), unquote(parts[1]))
            return key if key in app.notices else None

        def _route(self) -> tuple[str, list[str]]:
            path = urlsplit(self.path).path
            segs = [s for s in path.split("/") if s]
            return path, segs

        def do_GET(self):
            if not self._host_ok():
                return self._json(403, {"error": "허용되지 않은 Host"})
            path, segs = self._route()
            if path == "/":
                return self._static("index.html", "text/html; charset=utf-8")
            if path == "/app.js":
                return self._static("app.js", "text/javascript; charset=utf-8")
            if path == "/api/config":
                return self._json(200, {"labeler": app.labeler, "out": str(app.out),
                                        "total": len(app.notices),
                                        "shared_out": app.shared_out})
            if path == "/api/notices":
                return self._json(200, app.list_notices())
            if path == "/api/departments":
                return self._json(200, app.departments())
            if len(segs) == 4 and segs[:2] == ["api", "notice"]:
                key = self._key(segs[2:])
                if key:
                    return self._json(200, app.get_notice(key))
            self._json(404, {"error": "없음"})

        def _static(self, name: str, ctype: str) -> None:
            self._send(200, (STATIC / name).read_bytes(), ctype)

        def do_PUT(self):
            if not self._host_ok():
                return self._json(403, {"error": "허용되지 않은 Host"})
            _, segs = self._route()
            key = self._key(segs[2:]) if len(segs) == 4 and segs[:2] == ["api", "label"] else None
            if key is None:
                return self._json(404, {"error": "없음"})
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._json(415, {"error": "application/json만 받는다"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 < length <= MAX_BODY:
                return self._json(413, {"error": "본문 크기 오류"})
            try:
                doc = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return self._json(400, {"errors": [{"path": "$", "message": "JSON이 아니다"}]})
            if not isinstance(doc, dict) or "base_hash" not in doc or "label" not in doc \
                    or not (doc["base_hash"] is None or isinstance(doc["base_hash"], str)):
                return self._json(400, {"errors": [{"path": "$", "message": (
                    'PUT 본문은 {"base_hash": <불러올 때의 label_hash 또는 null>, "label": {...}} 형식이다')}]})
            try:
                self._json(200, app.save_label(key, doc["label"], doc["base_hash"]))
            except Conflict:
                self._json(409, {"error": "conflict", "message": (
                    "다른 곳에서 저장됨 — 다시 불러오기")})
            except ReadOnly as e:
                self._json(403, {"error": "readonly", "kind": e.kind, "errors": [{
                    "path": "$", "message": "읽기 전용 파일이라 저장하지 않는다 (다른 필드가 사라진다)"}]})
            except SaveError as e:
                self._json(422, {"errors": e.errors})
            except OSError as e:
                self._json(500, {"errors": [{"path": "$", "message": f"파일 저장 실패: {e}"}]})

    return Handler


def make_server(app: LabelApp, port: int = 8765) -> ThreadingHTTPServer:
    """127.0.0.1에만 바인딩한다 (`port=0`이면 빈 포트)."""
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
