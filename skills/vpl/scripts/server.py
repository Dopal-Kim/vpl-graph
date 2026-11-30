#!/usr/bin/env python3
"""vpl-graph 뷰어 서버. 127.0.0.1에서만 열리고, 표준 라이브러리만 쓴다.

GET  /            뷰어
GET  /api/state   그래프 + 현재 선택
POST /api/select  {"nodes": [...], "instruction": "..."} 를 selection.json 에 저장
DELETE /api/select 선택 지우기
POST /api/queue   {"nodes": [...], "text": "..."} 노드에 요청 넣기, {"remove": "R2"} 빼기 (queue.json)
                  "branch": true 면 그 P 직후 상태로 새 폴더·새 세션을 열어 처리 (P 하나만)
POST /api/run     {"state": "run"|"pause"|"stop"} 실행·멈춤·중단 버튼
POST /api/groups  {"groups": [{"id", "name", "stage", "nodes": [...]}]} 캔버스의 프로젝트 묶음 전체를 groups.json 에 저장
POST /api/links   {"add": {"from", "to", "label", "detail"}} | {"update": {"id", "label", "detail"}} | {"remove": "L2"}
                  작업자가 기능 연결선을 긋고·고치고·지운다 (links.json, Claude는 wrap --link)

미리보기 포트(빈 포트를 따로 연다, /api/state 의 preview_port)
GET  /file/<경로>  HTML 결과물과 그 폴더 안 파일. API가 없는 다른 출처라 미리보기 페이지가 실행·요청을 건드릴 수 없다
"""
import argparse
import json
import mimetypes
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

import vpl

VIEWER = Path(__file__).resolve().parent.parent / "viewer" / "index.html"
MAX_BODY = 20_000
MAX_QUEUE = 50
MAX_GROUPS, MAX_GROUPS_BODY = 200, 300_000
# 윈도우 레지스트리가 .js를 text/plain으로 알려 주는 경우가 있어 웹 파일은 직접 정한다
TYPES = {".html": "text/html", ".htm": "text/html", ".js": "text/javascript", ".mjs": "text/javascript",
         ".css": "text/css", ".json": "application/json", ".svg": "image/svg+xml"}


def read(path):
    try:
        return vpl.load(path)
    except (json.JSONDecodeError, OSError):
        return None


def valid_ids(g):
    return {x["id"] for kind in ("prompts", "outputs", "ideas", "debt") for x in g.get(kind, [])}


def grpath(root):
    return vpl.gpath(root).parent / "groups.json"


def clean_groups(raw, valid):
    """묶음 목록을 검사한다. 형식이 틀리면 None, 없는 노드는 빼고, 노드가 하나도 안 남은 묶음은 버린다"""
    if not isinstance(raw, list) or len(raw) > MAX_GROUPS:
        return None
    out = []
    for g in raw:
        if not isinstance(g, dict) or not isinstance(g.get("id"), str) or not isinstance(g.get("nodes"), list):
            return None
        text = lambda k: g[k].strip()[:80] if isinstance(g.get(k), str) else ""
        nodes = list(dict.fromkeys(x for x in g["nodes"] if isinstance(x, str) and x in valid))
        if nodes:
            out.append({"id": g["id"][:20], "name": text("name"), "stage": text("stage"), "nodes": nodes})
    return out


def previews(root, g):
    """미리보기할 HTML 결과물: 지금 파일이 있는 것만"""
    files = {o["file"] for o in (g or {}).get("outputs", []) if o["file"].lower().endswith((".html", ".htm"))}
    return sorted(f for f in files if (root / f).is_file())


def preview_file(root, rel):
    """rel이 미리보기 HTML의 폴더 안 파일이면 그 경로, 아니면 None (점으로 시작하는 폴더·파일은 내보내지 않는다)"""
    path = (root / unquote(rel)).resolve()
    if not path.is_relative_to(root) or any(p.startswith(".") for p in path.relative_to(root).parts) or not path.is_file():
        return None
    dirs = {(root / f).resolve().parent for f in previews(root, read(vpl.gpath(root)))}
    return path if any(path.is_relative_to(d) for d in dirs) else None


class Base(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)


def hosts(port):
    return {f"127.0.0.1:{port}", f"localhost:{port}"}


def make_file_handler(root, port, viewer_port):
    own, refs = hosts(port), hosts(port) | hosts(viewer_port)

    class FileHandler(Base):
        def do_GET(self):
            # Host: DNS 리바인딩 차단. Referer: 다른 사이트가 <script src>로 프로젝트 파일을 읽어 가지 못하게
            if self.headers.get("Host") not in own or urlsplit(self.headers.get("Referer") or "").netloc not in refs:
                return self.reply(403, {"error": "forbidden"})
            path = urlsplit(self.path).path
            f = path.startswith("/file/") and preview_file(root, path[len("/file/"):])
            if not f:
                return self.reply(404, {"error": "not found"})
            ctype = TYPES.get(f.suffix.lower()) or mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            self.reply(200, f.read_bytes(), ctype + ("; charset=utf-8" if ctype.startswith("text/") or ctype == "application/json" else ""))

    return FileHandler


def make_handler(root, port, preview_port=None):
    allowed_hosts = hosts(port)

    class Handler(Base):
        def trusted(self):
            # 다른 사이트가 이 서버로 지시를 몰래 넣지 못하게 (DNS 리바인딩·CSRF 차단)
            if self.headers.get("Host") not in allowed_hosts:
                return False
            origin = self.headers.get("Origin")
            return origin is None or origin.split("://", 1)[-1] in allowed_hosts

        def do_GET(self):
            if not self.trusted():
                return self.reply(403, {"error": "forbidden"})
            if self.path in ("/", "/index.html"):
                return self.reply(200, VIEWER.read_bytes(), "text/html; charset=utf-8")
            if self.path == "/api/state":
                g = read(vpl.gpath(root))
                return self.reply(200, {"project": root.name, "graph": g, "selection": read(vpl.spath(root)),
                                        "queue": read(vpl.qpath(root)), "groups": read(grpath(root)) or [],
                                        "links": read(vpl.lpath(root)) or [],
                                        "previews": previews(root, g) if preview_port else [],
                                        "preview_port": preview_port})
            self.reply(404, {"error": "not found"})

        def do_POST(self):
            if not self.trusted() or not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self.reply(403, {"error": "forbidden"})
            if self.path not in ("/api/select", "/api/queue", "/api/run", "/api/groups", "/api/links"):
                return self.reply(404, {"error": "not found"})
            n = int(self.headers.get("Content-Length") or 0)
            if n > (MAX_GROUPS_BODY if self.path == "/api/groups" else MAX_BODY):
                return self.reply(413, {"error": "too large"})
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self.reply(400, {"error": "JSON이 아닙니다"})
            if not isinstance(body, dict):
                return self.reply(400, {"error": "형식 오류"})
            if self.path == "/api/run":  # off(세션 모드 끔)는 Claude만 바꾼다
                if body.get("state") not in ("run", "pause", "stop"):
                    return self.reply(400, {"error": "state는 run·pause·stop 중 하나"})
                return self.reply(200, vpl.set_run_state(root, body["state"]))
            valid = valid_ids(read(vpl.gpath(root)) or {})
            if self.path == "/api/groups":
                groups = clean_groups(body.get("groups"), valid)
                if groups is None:
                    return self.reply(400, {"error": "묶음 형식 오류"})
                vpl.save(grpath(root), groups)
                return self.reply(200, {"groups": groups})
            if self.path == "/api/links":
                ops = {k: body[k] for k in ("add", "update") if isinstance(body.get(k), dict)}
                if isinstance(body.get("remove"), str):
                    ops["remove"] = body["remove"]
                if len(ops) != 1:
                    return self.reply(400, {"error": "add·update·remove 중 하나만 보내세요"})
                try:  # 작업자가 그은 선: by·prompt는 서버가 정한다
                    return self.reply(200, {"links": vpl.link_edit(root, read(vpl.gpath(root)) or {}, **ops)})
                except ValueError as e:
                    return self.reply(400, {"error": str(e)})
            nodes =[x for x in body.get("nodes", []) if isinstance(x, str) and x in valid]
            if self.path == "/api/queue":
                if isinstance(body.get("remove"), str):
                    vpl.queue_remove(root, body["remove"])
                    return self.reply(200, vpl.load_queue(root))
                text = body.get("text")
                if not nodes or not isinstance(text, str) or not text.strip():
                    return self.reply(400, {"error": "노드를 고르고 요청 내용을 적으세요"})
                if sum(i["status"] == "pending" for i in vpl.load_queue(root)["items"]) >= MAX_QUEUE:
                    return self.reply(400, {"error": f"대기 중인 요청이 {MAX_QUEUE}건입니다. 실행하거나 빼고 넣으세요"})
                branch = body.get("branch") is True
                if branch and not (len(nodes) == 1 and nodes[0].startswith("P")):
                    return self.reply(400, {"error": "가지는 프롬프트 노드(P) 하나에서만 칠 수 있습니다"})
                return self.reply(200, vpl.queue_add(root, nodes, text.strip()[:2000], branch))
            instruction = body.get("instruction", "")
            if not nodes or not isinstance(instruction, str):
                return self.reply(400, {"error": "노드를 하나 이상 고르세요"})
            sel = {"nodes": nodes, "instruction": instruction.strip()[:2000], "at": vpl.now()}
            vpl.save(vpl.spath(root), sel)
            self.reply(200, sel)

        def do_DELETE(self):
            if not self.trusted():
                return self.reply(403, {"error": "forbidden"})
            if self.path != "/api/select":
                return self.reply(404, {"error": "not found"})
            vpl.spath(root).unlink(missing_ok=True)
            self.reply(200, {"ok": True})

    return Handler


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--port", type=int, default=vpl.PORT)
    a = ap.parse_args()
    root = Path(a.root).resolve()
    server = ThreadingHTTPServer(("127.0.0.1", a.port), None)
    files = ThreadingHTTPServer(("127.0.0.1", 0), None)  # 미리보기 전용, 빈 포트
    files.RequestHandlerClass = make_file_handler(root, files.server_address[1], a.port)
    server.RequestHandlerClass = make_handler(root, a.port, files.server_address[1])
    threading.Thread(target=files.serve_forever, daemon=True).start()
    print(f"vpl-graph viewer: http://127.0.0.1:{a.port}  (project: {root}, preview port {files.server_address[1]})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
