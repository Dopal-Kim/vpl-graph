"""훅 흐름 자체 점검: python3 tests/test_vpl.py"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

VPL = Path(__file__).resolve().parent.parent / "skills" / "vpl" / "scripts" / "vpl.py"


def run(root, *args, stdin=None):
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(root)}
    out = subprocess.run([sys.executable, str(VPL), *args], input=json.dumps(stdin) if stdin else None,
                         capture_output=True, text=True, encoding="utf-8", env=env)
    assert out.returncode == 0, out.stderr
    return out.stdout


def graph(root):
    return json.loads((root / ".vpl" / "graph.json").read_text(encoding="utf-8"))


with tempfile.TemporaryDirectory() as d:
    root = Path(d)
    # 그래프가 없으면 훅은 아무것도 하지 않는다
    assert run(root, "hook-prompt", stdin={"prompt": "hi"}) == ""
    run(root, "init")
    assert json.loads((root / ".claude" / "launch.json").read_text(encoding="utf-8"))["configurations"][0]["name"] == "vpl-graph"

    # 결과물 없는 프롬프트는 Stop에서 빠진다
    run(root, "hook-prompt", stdin={"prompt": "설명해줘"})
    assert run(root, "hook-stop", stdin={"stop_hook_active": False}) == ""
    assert graph(root)["prompts"] == []

    # 결과물이 있으면 기록 전까지 한 번 붙잡고, 두 번째는 놓아준다
    run(root, "hook-prompt", stdin={"prompt": "a.py 만들어"})
    run(root, "hook-edit", stdin={"tool_input": {"file_path": str(root / "a.py")}})
    run(root, "hook-edit", stdin={"tool_input": {"file_path": str(root / "a.py")}})  # 중복 기록 없음
    run(root, "hook-edit", stdin={"tool_input": {"file_path": "/elsewhere/x.py"}})  # 프로젝트 밖 무시
    assert json.loads(run(root, "hook-stop", stdin={"stop_hook_active": False}))["decision"] == "block"
    run(root, "wrap", "P1", "-s", "a 생성", "-o", "a.py|build|새 파일", "--idea", "should:b 기능", "--unchecked", "윈도우")
    g = graph(root)
    assert [o["file"] for o in g["outputs"]] == ["a.py"] and g["prompts"][0]["status"] == "done"
    assert g["ideas"][0]["priority"] == "should"

    # 뷰어 선택이 다음 프롬프트의 입력으로 한 번만 붙는다
    (root / ".vpl" / "selection.json").write_text(json.dumps({"nodes": ["O1", "I1"], "instruction": "고쳐"}))
    ctx = json.loads(run(root, "hook-prompt", stdin={"prompt": "/vpl-graph:edit"}))
    assert "O1" in ctx["hookSpecificOutput"]["additionalContext"]
    p2 = graph(root)["prompts"][-1]
    assert p2["targets"] == ["O1", "I1"] and p2["text"] == "고쳐"
    assert p2["parent"] == "P1"  # 고른 노드가 속한 작업에서 이어진다
    ctx = json.loads(run(root, "hook-prompt", stdin={"prompt": "다음"}))
    assert "대상으로 지정" not in ctx["hookSpecificOutput"]["additionalContext"]

    # 알아보기: 파일이 없어도 wrap하면 남고, 노트에 목표·다음이 쌓인다
    run(root, "hook-prompt", stdin={"prompt": "조사해줘"})
    pid = graph(root)["prompts"][-1]["id"]
    run(root, "wrap", pid, "-k", "learn", "-t", "조사", "--point", "알게 된 것", "--goal", "목표", "--next", "다음 일")
    assert run(root, "hook-stop", stdin={"stop_hook_active": False}) == ""
    g = graph(root)
    assert g["prompts"][-1]["kind"] == "learn" and g["note"]["goal"] == "목표" and g["note"]["next"] == "다음 일"

    # 같은 파일을 다시 바꾸면 그 파일을 만든 작업에서 이어지고, 없는 --from 은 거절한다
    run(root, "hook-prompt", stdin={"prompt": "a.py 고쳐"})
    run(root, "hook-edit", stdin={"tool_input": {"file_path": str(root / "a.py")}})
    pid = graph(root)["prompts"][-1]["id"]
    run(root, "wrap", pid, "-k", "fix", "-t", "a 수정")
    assert graph(root)["prompts"][-1]["parent"] == "P1"
    bad = subprocess.run([sys.executable, str(VPL), "wrap", pid, "--from", "P99"], capture_output=True, text=True,
                         encoding="utf-8", env={**os.environ, "CLAUDE_PROJECT_DIR": str(root)})
    assert bad.returncode != 0

    # 한 폴더에서 두 세션이 함께 써도 서로의 진행 중 요청과 결과물이 섞이지 않는다
    run(root, "hook-prompt", stdin={"prompt": "A 작업", "session_id": "A"})
    run(root, "hook-prompt", stdin={"prompt": "B 작업", "session_id": "B"})  # A의 요청을 마무리하지 않는다
    run(root, "hook-edit", stdin={"tool_input": {"file_path": str(root / "a2.py")}, "session_id": "A"})
    pa, pb = graph(root)["prompts"][-2:]
    assert (pa["text"], pa["status"], pb["text"]) == ("A 작업", "running", "B 작업")
    assert [o["prompt"] for o in graph(root)["outputs"] if o["file"] == "a2.py"] == [pa["id"]]
    assert run(root, "hook-stop", stdin={"stop_hook_active": False, "session_id": "B"}) == ""  # B는 결과물 없음 → 빠짐
    assert json.loads(run(root, "hook-stop", stdin={"stop_hook_active": False, "session_id": "A"}))["decision"] == "block"
    assert [p["text"] for p in graph(root)["prompts"]][-1] == "A 작업"

    # 실행 버튼: 넣어 둔 요청을 run-next 가 하나씩 P 노드로 만들고, 기록 없이 다음으로 가지 않는다
    q = {"state": "run", "items": [{"id": "R1", "nodes": ["O1"], "text": "a 이름 바꿔", "status": "pending"},
                                   {"id": "R2", "nodes": ["O1"], "text": "b도", "status": "pending"}]}
    (root / ".vpl" / "queue.json").write_text(json.dumps(q), encoding="utf-8")
    assert "실행을 눌렀다" in run(root, "run-wait")
    assert "a 이름 바꿔" in run(root, "run-next")
    pq = graph(root)["prompts"][-1]
    assert (pq["queue"], pq["targets"], pq["parent"]) == ("R1", ["O1"], "P1")
    run(root, "hook-edit", stdin={"tool_input": {"file_path": str(root / "a.py")}, "session_id": "C"})
    assert graph(root)["prompts"][-1]["session"] == "C"  # 처음 손댄 세션이 맡는다
    assert "기록이 없다" in run(root, "run-next")
    run(root, "wrap", pq["id"], "-k", "fix", "-t", "a 이름")
    run(root, "run", "--state", "pause")
    assert "멈춤" in run(root, "run-next")
    run(root, "run", "--state", "stop")  # 처리 중인 요청이 없으면 바로 취소
    qq = json.loads((root / ".vpl" / "queue.json").read_text(encoding="utf-8"))
    assert [i["status"] for i in qq["items"]] == ["done", "cancelled"] and qq["state"] == "idle"

    # 다른 세션 메시지·작업 알림은 사람이 친 프롬프트가 아니라서 고른 노드를 가져가지 않는다
    (root / ".vpl" / "selection.json").write_text(json.dumps({"nodes": ["O1"], "instruction": ""}), encoding="utf-8")
    run(root, "hook-prompt", stdin={"prompt": '<cross-session-message from-name="VPL 세션">zip 만들어 줘</cross-session-message>',
                                    "session_id": "D"})
    pd = graph(root)["prompts"][-1]
    assert pd["targets"] == [] and pd["text"].startswith("(VPL 세션에서 온 메시지) zip 만들어 줘")
    assert "sent_at" not in json.loads((root / ".vpl" / "selection.json").read_text(encoding="utf-8"))
    run(root, "hook-prompt", stdin={"prompt": "<task-notification><task-id>b1</task-id><output-file>C:\\x.output</output-file>"
                                    "<summary>Background command \"watch\" completed</summary></task-notification>", "session_id": "D"})
    assert graph(root)["prompts"][-1]["text"] == '(작업 알림에서 온 메시지) Background command "watch" completed'

    # HTML 결과물 미리보기: API 없는 따로 된 포트에서, 그 HTML 폴더 안 파일만, 이 뷰어·미리보기에서 연 요청만
    (root / "site").mkdir()
    (root / "site" / "index.html").write_text("<script src='app.js'></script>", encoding="utf-8")
    (root / "site" / "app.js").write_text("1", encoding="utf-8")
    run(root, "hook-prompt", stdin={"prompt": "페이지 만들어", "session_id": "E"})
    run(root, "hook-edit", stdin={"tool_input": {"file_path": str(root / "site" / "index.html")}, "session_id": "E"})
    sys.path.insert(0, str(VPL.parent))
    import threading
    import urllib.error
    import urllib.request
    import server
    api, files = (server.ThreadingHTTPServer(("127.0.0.1", 0), None) for _ in range(2))
    ap, fp = api.server_address[1], files.server_address[1]
    api.RequestHandlerClass = server.make_handler(root.resolve(), ap, fp)
    files.RequestHandlerClass = server.make_file_handler(root.resolve(), fp, ap)
    for s in (api, files):
        threading.Thread(target=s.serve_forever, daemon=True).start()

    def call(port, path, ref=f"http://127.0.0.1:{ap}/", **kw):
        headers = {"Referer": ref} if ref else {}
        if kw.get("origin"):
            headers.update({"Origin": kw["origin"], "Content-Type": "application/json"})
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers, data=kw.get("data"))
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, b""

    st = json.loads(call(ap, "/api/state")[2])
    assert st["previews"] == ["site/index.html"] and st["preview_port"] == fp
    code, headers, _ = call(fp, "/file/site/app.js")
    assert code == 200 and headers["Content-Type"].startswith("text/javascript")
    assert call(fp, "/file/site/app.js", ref=f"http://127.0.0.1:{fp}/file/site/index.html")[0] == 200  # 페이지가 부르는 파일
    assert call(fp, "/file/site/app.js", ref=None)[0] == 403 and call(fp, "/file/site/app.js", ref="http://evil.example/")[0] == 403
    assert call(fp, "/file/.vpl/graph.json")[0] == 404 and call(fp, "/file/site/../a.py")[0] == 404 and call(fp, "/file/a.py")[0] == 404
    assert call(fp, "/api/state")[0] == 404  # 미리보기 포트에는 API가 없다
    assert call(ap, "/api/run", origin=f"http://127.0.0.1:{fp}", data=b'{"state":"run"}')[0] == 403  # 미리보기 페이지 → 실행 거절
    # 프로젝트 묶음: 없는 노드·중복은 빠지고, 노드가 안 남은 묶음은 버린다. 형식 오류·다른 출처는 거절
    body = {"groups": [{"id": "F1", "name": " 동바리 ", "stage": "1단계", "nodes": ["P1", "O1", "X9", "P1"]}, {"id": "F2", "nodes": ["X9"]}]}
    code, _, out = call(ap, "/api/groups", origin=f"http://127.0.0.1:{ap}", data=json.dumps(body).encode())
    want = [{"id": "F1", "name": "동바리", "stage": "1단계", "nodes": ["P1", "O1"]}]
    assert code == 200 and json.loads(out)["groups"] == want and json.loads(call(ap, "/api/state")[2])["groups"] == want
    assert call(ap, "/api/groups", origin=f"http://127.0.0.1:{ap}", data=b'{"groups":"x"}')[0] == 400
    assert call(ap, "/api/groups", origin=f"http://127.0.0.1:{fp}", data=b'{"groups":[]}')[0] == 403
    # 기능 연결선: 작업자가 긋고·고치고·지운다. 같은 두 노드·자기 자신·빈 설명·없는 노드는 거절
    link = lambda b: call(ap, "/api/links", origin=f"http://127.0.0.1:{ap}", data=json.dumps(b).encode())
    code, _, out = link({"add": {"from": "O1", "to": "P1", "label": "페이지를 만든 요청", "by": "claude"}})
    assert code == 200 and json.loads(out)["links"][0]["id"] == "L1" and json.loads(out)["links"][0]["by"] == "user"
    assert link({"add": {"from": "P1", "to": "O1", "label": "중복"}})[0] == 400 and link({"add": {"from": "P1", "to": "P1", "label": "x"}})[0] == 400
    assert link({"add": {"from": "P1", "to": "X9", "label": "x"}})[0] == 400 and link({"add": {"from": "O1", "to": {}, "label": "x"}})[0] == 400
    code, _, out = link({"update": {"id": "L1", "label": "고친 설명", "detail": "자세히"}})
    assert code == 200 and json.loads(out)["links"][0]["label"] == "고친 설명" and link({"update": {"id": "L1", "label": " "}})[0] == 400
    assert link({"remove": "L1"})[0] == 200 and json.loads(call(ap, "/api/state")[2])["links"] == []
    assert link({"remove": "L1"})[0] == 400 and link({})[0] == 400
    for s in (api, files):
        s.shutdown()
    # Claude가 wrap --link로 긋는 선: 파일 경로도 노드로 받는다
    run(root, "wrap", "P1", "--link", "site/index.html>P1|페이지를 만든 요청|자세히")
    ls = json.loads((root / ".vpl" / "links.json").read_text(encoding="utf-8"))
    oid = [o["id"] for o in graph(root)["outputs"] if o["file"] == "site/index.html"][-1]
    assert [(x["from"], x["to"], x["label"], x["by"], x["prompt"]) for x in ls] == [(oid, "P1", "페이지를 만든 요청", "claude", "P1")]

    # shortcut 주석 → 부채 노드, 트리거 없는 것 표시
    (root / "a.py").write_text("x = 1  # shortcut: 메모리 캐시\ny = 2  # shortcut: 단일 프로세스, 다중 서버면 Redis\n", encoding="utf-8")
    run(root, "debt")
    assert [d["no_trigger"] for d in graph(root)["debt"]] == [True, False]

# 가지치기: P3까지 한 뒤 P2에서 가지를 치면 P2 직후 파일·P1~P2 기록만 새 폴더로 간다 (git 필요)
if shutil.which("git"):
    with tempfile.TemporaryDirectory() as d:
        root = Path(d) / "프로젝트"
        root.mkdir()
        run(root, "init")
        lj = root / ".claude" / "launch.json"
        launch = json.loads(lj.read_text(encoding="utf-8"))
        launch["configurations"].append({"name": "site", "runtimeArgs": ["--directory", str(root / "site"), str(root) + "-옆폴더"]})
        lj.write_text(json.dumps(launch, ensure_ascii=False), encoding="utf-8")
        for i, (name, body) in enumerate([("a.txt", "1"), ("b.txt", "2"), ("a.txt", "3")], 1):
            run(root, "hook-prompt", stdin={"prompt": f"작업 {i}", "session_id": "S"})
            (root / name).write_text(body, encoding="utf-8")
            run(root, "hook-edit", stdin={"tool_input": {"file_path": str(root / name)}, "session_id": "S"})
            run(root, "wrap", f"P{i}", "-k", "make", "-t", f"작업 {i}")
        out = run(root, "branch", "P2", "--text", "다른 길로")
        dest = Path(d) / "프로젝트-P2a"
        assert "P2-α" in out and (dest / "a.txt").read_text(encoding="utf-8") == "1" and (dest / "b.txt").exists()
        site = json.loads((dest / ".claude" / "launch.json").read_text(encoding="utf-8"))["configurations"]
        args = [c for c in site if c["name"] == "site"][0]["runtimeArgs"]
        assert args[1:] == [str(dest / "site"), str(root) + "-옆폴더"]  # 원래 폴더 경로만 새 폴더로, 옆 폴더는 그대로
        bg = graph(dest)
        assert [p["id"] for p in bg["prompts"]] == ["P1", "P2"] and bg["origin"]["from"] == "P2"
        brief = (dest / ".vpl" / "brief.md").read_text(encoding="utf-8")
        assert "작업 2" in brief and "작업 3" not in brief and brief.endswith("다른 길로")
        assert graph(root)["branches"][0]["id"] == "P2-α"
        first = out.split("---첫 프롬프트---\n", 1)[1].strip()
        assert "brief.md" in first and first.endswith("다른 길로")
        run(dest, "hook-prompt", stdin={"prompt": first, "session_id": "T"})  # 새 세션의 첫 프롬프트
        p = graph(dest)["prompts"][-1]
        assert (p["id"], p["text"], p["parent"]) == ("P3", "다른 길로", "P2")
        assert "P2-β" in run(root, "branch", "P2", "--dest", str(Path(d) / "other"))  # 같은 노드에서 두 번째 가지

print("ok")
