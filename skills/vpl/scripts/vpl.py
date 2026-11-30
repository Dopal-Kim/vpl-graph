#!/usr/bin/env python3
"""vpl-graph: 프롬프트 → 결과물 그래프. Claude Code 훅과 CLI. 표준 라이브러리만 쓴다.

VPL의 함수 노드 자리에 프롬프트가 들어간다.
  P<n> 프롬프트 노드   사용자가 입력한 요청 (훅이 자동 기록)
  O<n> 결과물 노드     그 프롬프트로 만들어지거나 바뀐 파일 (훅이 자동 기록)
  I<n> 후보 노드       만들지 않고 건너뛴 것 (Ponytail: 이름만 남긴 기능)
  D<n> 부채 노드       코드 속 `shortcut:` 주석 (ponytail-debt)
화살표: 고른 노드 → P(입력), P → O / I(출력), O → D, 앞선 P → 이어받은 P(parent).
세션 노트(note): 목표·다음 할 일. 뷰어가 진행·확인할 것과 합쳐 노트 노드로 보여준다.

파일: <프로젝트>/.vpl/graph.json, 뷰어에서 고른 노드는 .vpl/selection.json
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

TAGS = ("build", "bug", "risk", "scale", "test", "speed", "lean", "docs")  # ponytail-audit 분류 + build/docs
PRIORITIES = ("must", "should", "nice")  # ponytail-audit 우선순위
# 작업 종류는 사용자가 원한 것(의도)으로 나눈다. Claude의 사고 단계(탐색→계획→구현→검증)로 나누지 않는다.
KINDS = ("learn", "make", "fix", "check", "write")  # 알아보기·만들기·고치기·확인하기·정리하기
PORT = 4517
SELF = Path(__file__).resolve()
MARKER = re.compile(r"(?:#|//|/\*|--|<!--|;)\s?(?:shortcut|ponytail):\s*(.*)")
SKIP_DIRS = {".git", ".vpl", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".next", "target"}


# ---------- 저장소 ----------

def find_root(start=None):
    env = os.environ.get("CLAUDE_PROJECT_DIR")
    if env:
        return Path(env).resolve()
    here = Path(start or os.getcwd()).resolve()
    for d in (here, *here.parents):
        if (d / ".vpl").is_dir():
            return d
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=here,
                             capture_output=True, text=True, timeout=5)
        if out.returncode == 0:
            return Path(out.stdout.strip()).resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    return here


def gpath(root):
    return root / ".vpl" / "graph.json"


def spath(root):
    return root / ".vpl" / "selection.json"


def qpath(root):
    """노드마다 넣어 둔 요청과 실행 버튼 상태 (뷰어의 실행·멈춤·중단)."""
    return root / ".vpl" / "queue.json"


def lpath(root):
    """기능 연결선: 결과물·작업끼리 기능으로 이어진 관계. Claude는 wrap --link, 작업자는 뷰어에서 긋고·고치고·지운다."""
    return root / ".vpl" / "links.json"


def link_edit(root, g, add=None, update=None, remove=None, by="user", prompt=None):
    """기능 연결선 하나를 더하거나(add: from·to·label·detail) 고치거나(update: id·label·detail) 지운다(remove: id).
    잘못된 입력은 ValueError. 바뀐 전체 목록을 돌려준다."""
    ls = load(lpath(root), [])
    text = lambda v, n: v.strip()[:n] if isinstance(v, str) else ""
    if add is not None:
        a, b, label = add.get("from"), add.get("to"), text(add.get("label"), 40)
        ids = {x["id"] for kind in ("prompts", "outputs", "ideas", "debt") for x in g.get(kind, [])}
        if not (isinstance(a, str) and isinstance(b, str) and a in ids and b in ids and a != b):
            raise ValueError("서로 다른 두 노드를 이어야 합니다")
        if not label:
            raise ValueError("어떤 기능으로 이어졌는지 한 줄로 적으세요")
        if any({x["from"], x["to"]} == {a, b} for x in ls):
            raise ValueError(f"{a}와 {b}는 이미 이어져 있습니다")
        ls.append({"id": next_id(ls, "L"), "from": a, "to": b, "label": label, "detail": text(add.get("detail"), 1000),
                   "by": by, "at": now(), **({"prompt": prompt} if prompt else {})})
    elif update is not None:
        x = next((x for x in ls if x["id"] == update.get("id")), None)
        if x is None:
            raise ValueError("없는 연결선입니다")
        if not text(update.get("label"), 40):
            raise ValueError("어떤 기능으로 이어졌는지 한 줄로 적으세요")
        x.update(label=text(update.get("label"), 40), detail=text(update.get("detail"), 1000), at=now())
    elif remove is not None:
        if not any(x["id"] == remove for x in ls):
            raise ValueError("없는 연결선입니다")
        ls = [x for x in ls if x["id"] != remove]
    save(lpath(root), ls)
    return ls


QSTATES = ("idle", "run", "pause", "stop", "off")  # off = 세션 모드를 끔
RULES = ("수정 규칙 (Karpathy + Ponytail):\n"
         "1. 고른 노드와 그 결과물 파일만 고친다. 바뀐 모든 줄이 고른 노드로 설명돼야 한다. "
         "다른 결과물까지 고쳐야 하면 먼저 이유를 말하고 묻는다.\n"
         "2. 지시가 모호하면 가정을 밝힌다. 해석이 여럿이면 몰래 고르지 말고 묻는다.\n"
         "3. 지시를 완전히 해내는 가장 작은 변경을 한다.")


def load_queue(root):
    return load(qpath(root)) or {"state": "idle", "items": []}


def queue_add(root, nodes, text, branch=False):
    q = load_queue(root)
    item = {"id": next_id(q["items"], "R"), "nodes": nodes, "text": text, "status": "pending", "at": now()}
    if branch:  # 이 노드 직후 상태로 새 폴더·새 세션을 열어 거기서 처리한다 (cmd_branch)
        item["branch"] = True
    q["items"].append(item)
    save(qpath(root), q)
    return item


def queue_remove(root, rid):
    q = load_queue(root)
    q["items"] = [i for i in q["items"] if not (i["id"] == rid and i["status"] == "pending")]
    save(qpath(root), q)


def set_run_state(root, state):
    q = load_queue(root)
    if state == "stop" and not any(i["status"] == "working" for i in q["items"]):
        for i in q["items"]:  # 작업 중이 아니면 기다릴 것 없이 바로 취소한다
            if i["status"] == "pending":
                i["status"] = "cancelled"
        state = "idle"
    q["state"] = state
    save(qpath(root), q)
    return q


def load(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def save(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)  # 뷰어가 반쯤 쓴 파일을 읽지 않게 통째로 교체


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def need_graph(root):
    g = load(gpath(root))
    if g is None:
        sys.exit(f"그래프가 없습니다. 먼저 `vpl.py init`을 실행하세요. ({root})")
    return g


def touch(root, g):
    # shortcut: 두 세션의 훅이 같은 순간 읽고 쓰면 한쪽 기록이 빠질 수 있음, 실제로 빠지면 잠금 파일을 둔다
    g["updated"] = now()
    save(gpath(root), g)


def next_id(items, prefix):
    return f"{prefix}{max((int(x['id'][1:]) for x in items), default=0) + 1}"


def get(g, node_id):
    kind = {"P": "prompts", "O": "outputs", "I": "ideas", "D": "debt"}.get(node_id[:1])
    return next((x for x in g.get(kind, []) if x["id"] == node_id), None) if kind else None


def num(node_id):
    return int(node_id[1:])


def owner(g, node_id):
    """노드가 속한 프롬프트. P는 자기 자신, D는 그 파일을 마지막으로 바꾼 프롬프트."""
    x = get(g, node_id)
    if x is None:
        return None
    if node_id[0] == "P":
        return node_id
    if node_id[0] == "D":
        return next((o["prompt"] for o in reversed(g["outputs"]) if o["file"] == x["file"]), None)
    return x["prompt"]


def file_parent(g, p):
    """p가 바꾼 파일을 그 앞에서 마지막으로 바꾼 프롬프트. 고른 노드 없이 이어서 한 작업을 잇는다."""
    files = {o["file"] for o in g["outputs"] if o["prompt"] == p["id"]}
    prev = [o["prompt"] for o in g["outputs"] if o["file"] in files and num(o["prompt"]) < num(p["id"])]
    return max(prev, key=num, default=None)


def current(g, sid=None):
    """이 세션의 진행 중 프롬프트. 다른 세션 기록과 섞지 않는다 (session_id 없는 예전 기록은 None끼리).
    실행 버튼으로 만든 요청(queue)은 아직 맡은 세션이 없으면 처음 손댄 세션이 맡는다."""
    p = next((x for x in reversed(g["prompts"]) if x["status"] == "running"
              and (x.get("session") == sid or (sid and x.get("queue") and not x.get("session")))), None)
    if p and sid and not p.get("session"):
        p["session"] = sid
    return p


def short(text, n=60):
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def describe(g, node_id):
    x = get(g, node_id)
    if x is None:
        return f"{node_id} (그래프에서 지워짐)"
    if node_id[0] == "P":
        kind = f"[{x['kind']}] " if x.get("kind") else ""
        return f"{x['id']} {kind}프롬프트 \"{x.get('title') or short(x['text'])}\" → {x.get('summary') or '요약 없음'}"
    if node_id[0] == "O":
        tag = f"[{x['tag']}] " if x.get("tag") else ""
        return f"{x['id']} 결과물 {tag}{x['file']} ({x['prompt']}에서): {x.get('change') or '설명 없음'}"
    if node_id[0] == "I":
        return f"{x['id']} 건너뛴 후보 [{x['priority']}] {x['text']} ({x['prompt']}에서)"
    return f"{x['id']} shortcut 부채 {x['file']}:{x['line']} {x['text']}" + (" (트리거 없음)" if x["no_trigger"] else "")


def finalize(g, p, force):
    """프롬프트를 마무리한다. 결과물이 있는데 요약이 없으면 Claude에게 돌려줄 안내문을 반환한다."""
    if p.get("summary") or p.get("title"):
        p["status"] = "done"
        return None
    if not any(o["prompt"] == p["id"] for o in g["outputs"]):
        # 질문·대화처럼 결과물도 기록도 없는 프롬프트는 남기지 않는다 (알아보기는 wrap하면 남는다)
        g["prompts"].remove(p)
        g["ideas"] = [i for i in g["ideas"] if i["prompt"] != p["id"]]
        return None
    if force:
        p["status"] = "done"
        return None
    return (f"[vpl-graph] {p['id']}의 결과 기록이 없습니다. 사용자에게 다시 설명하지 말고 아래 명령만 실행한 뒤 끝내세요.\n"
            f"\"{sys.executable}\" \"{SELF}\" wrap {p['id']} --kind 종류 --title \"짧은 제목\" "
            "--point \"핵심 결과\" (최대 3개) --summary \"한 줄 결과\" "
            "--out \"파일|분류|무엇이 바뀌었나\" (결과물마다) --next \"다음에 할 일\" "
            "[--decision \"정한 것\"] [--question \"열린 질문\"] [--assume \"가정\"] [--unchecked \"확인 못 한 것\"] "
            "[--risk \"위험\"] [--idea \"nice:건너뛴 기능\"] [--verify \"확인한 방법과 결과\"] [--goal \"세션 목표\"]\n"
            f"종류(사용자가 원한 것): {'|'.join(KINDS)}  분류: {'|'.join(TAGS)}")


# ---------- 명령 ----------

def cmd_init(a, root):
    g = load(gpath(root)) or {"title": root.name, "prompts": [], "outputs": [], "ideas": [], "debt": []}
    if a.title:
        g["title"] = a.title
    touch(root, g)
    lj = root / ".claude" / "launch.json"
    try:
        launch = load(lj, {"version": "0.0.1", "configurations": []})
    except json.JSONDecodeError:
        sys.exit(f"{lj} 를 JSON으로 읽을 수 없습니다(주석이 있으면 지워 주세요). 그래프는 만들었습니다.")
    cfg = {"name": "vpl-graph", "runtimeExecutable": sys.executable,
           "runtimeArgs": [str(SELF.parent / "server.py"), "--root", str(root), "--port", str(a.port)],
           "port": a.port}
    launch["configurations"] = [c for c in launch.get("configurations", []) if c.get("name") != "vpl-graph"] + [cfg]
    save(lj, launch)
    print(f"그래프: {gpath(root)}\n미리보기 설정: {lj} (이름 vpl-graph, 포트 {a.port})")


def cmd_wrap(a, root):
    g = need_graph(root)
    p = get(g, a.id) if a.id.startswith("P") else None
    if p is None:
        sys.exit(f"{a.id} 프롬프트가 없습니다.")
    if a.drop:
        g["prompts"].remove(p)
        g["outputs"] = [o for o in g["outputs"] if o["prompt"] != p["id"]]
        g["ideas"] = [i for i in g["ideas"] if i["prompt"] != p["id"]]
        touch(root, g)
        return print(f"{p['id']} 삭제")
    if a.parent:
        if not (a.parent[:1] == "P" and a.parent[1:].isdigit() and get(g, a.parent) and num(a.parent) < num(p["id"])):
            sys.exit(f"--from {a.parent}: {p['id']}보다 앞선 프롬프트가 아닙니다.")
        p["parent"] = a.parent
    for key in ("summary", "kind", "title"):
        if getattr(a, key):
            p[key] = getattr(a, key)
    if a.point:
        p["points"] = a.point
    for key in ("assume", "unchecked", "risk", "decision", "question"):
        if getattr(a, key):
            p[key] = getattr(a, key)
    if a.verify:
        p["verify"] = a.verify
    for spec in a.out or []:
        parts = [x.strip() for x in spec.split("|", 2)]
        if len(parts) != 3 or parts[1].partition(":")[0] not in TAGS:
            sys.exit(f"--out 형식 오류: {spec!r} → \"파일|분류|설명\", 분류는 {'|'.join(TAGS)}")
        file, tag, change = parts
        o = next((o for o in g["outputs"] if o["prompt"] == p["id"] and o["file"] == file), None)
        if o is None:  # Bash로 만든 파일처럼 훅이 못 잡은 결과물
            o = {"id": next_id(g["outputs"], "O"), "prompt": p["id"], "file": file, "at": now()}
            g["outputs"].append(o)
        o["tag"], o["change"] = tag, change
    for spec in a.idea or []:
        pri, sep, text = spec.partition(":")
        if not sep or pri not in PRIORITIES:
            pri, text = "nice", spec
        g["ideas"].append({"id": next_id(g["ideas"], "I"), "prompt": p["id"], "priority": pri, "text": text.strip()})
    links = []
    for spec in a.link or []:  # "O3>O7|한 줄|자세히" — 노드 id 대신 결과물 파일 경로도 된다(그 파일의 최근 결과물)
        ends, _, rest = spec.partition("|")
        label, _, detail = rest.partition("|")
        ab = [x.strip() for x in ends.split(">")]
        if len(ab) != 2 or not label.strip():
            sys.exit(f"--link 형식 오류: {spec!r} → \"O3>O7|어떤 기능으로 이어졌나|자세한 내용\"")
        ids = [x if get(g, x) else next((o["id"] for o in reversed(g["outputs"]) if o["file"] == x), None) for x in ab]
        if None in ids:
            sys.exit(f"--link {spec!r}: 없는 노드·파일 {ab[ids.index(None)]!r}")
        links.append({"from": ids[0], "to": ids[1], "label": label, "detail": detail})
    if not p.get("parent") and (fp := file_parent(g, p)):
        p["parent"] = fp
    if a.goal or a.next:
        note = g.setdefault("note", {})
        note.update({k: v for k, v in (("goal", a.goal), ("next", a.next)) if v}, at=now())
    p["status"] = "done" if p.get("summary") or p.get("title") else p["status"]
    touch(root, g)
    print(describe(g, p["id"]))
    for x in links:
        try:
            link_edit(root, g, add=x, by="claude", prompt=p["id"])
            print(f"기능 연결선 {x['from']} ↔ {x['to']}: {x['label'].strip()}")
        except ValueError as e:
            print(f"기능 연결선 건너뜀: {e}")
    if not snapshot(root, p["id"]):
        print(f"(파일 스냅숏을 남기지 못했다: git이 필요하다. {p['id']}에서는 가지를 칠 수 없다)")


def marker_hits(root):
    try:
        out = subprocess.run(
            ["git", "grep", "-nIE", "--untracked", "--exclude-standard", r"(#|//|/[*]|--|<!--|;) ?(shortcut|ponytail):"],
            cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        if out.returncode in (0, 1):  # 1 = 찾은 게 없음
            for line in out.stdout.splitlines():
                f, ln, text = line.split(":", 2)
                yield f, int(ln), text
            return
    except (OSError, subprocess.SubprocessError):
        pass
    for dp, dns, fns in os.walk(root):  # git 저장소가 아닐 때
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        for fn in fns:
            p = Path(dp) / fn
            try:
                if p.stat().st_size > 1_000_000:
                    continue
                with open(p, encoding="utf-8") as fh:
                    for i, text in enumerate(fh, 1):
                        if "shortcut:" in text or "ponytail:" in text:
                            yield p.relative_to(root).as_posix(), i, text
            except (OSError, UnicodeDecodeError):
                continue


def cmd_debt(a, root):
    g = need_graph(root)
    debt = []
    for f, ln, text in marker_hits(root):
        m = MARKER.search(text)
        if not m:
            continue
        body = m.group(1).strip().removesuffix("-->").removesuffix("*/").strip()
        ceiling, _, upgrade = body.partition(",")
        debt.append({"id": f"D{len(debt) + 1}", "file": f, "line": ln, "text": body,
                     "ceiling": ceiling.strip(), "upgrade": upgrade.strip(), "no_trigger": not upgrade.strip()})
    g["debt"] = debt
    touch(root, g)
    print(f"{len(debt)} markers, {sum(d['no_trigger'] for d in debt)} with no trigger.")


def cmd_show(a, root):
    g = need_graph(root)
    print(f"# {g['title']}")
    note = g.get("note") or {}
    for key, label in (("goal", "목표"), ("next", "다음")):
        if note.get(key):
            print(f"{label}: {note[key]}")
    for p in g["prompts"]:
        line = describe(g, p["id"])
        if p.get("parent"):
            line += f"  ← {p['parent']}에서 이어짐"
        if p.get("targets"):
            line += f"  ⇐ {', '.join(p['targets'])}"
        print(line)
        for pt in p.get("points", []):
            print(f"    · {pt}")
        for o in g["outputs"]:
            if o["prompt"] == p["id"]:
                print("   ", describe(g, o["id"]))
        for key, label in (("decision", "결정"), ("question", "열린 질문"), ("assume", "가정"),
                           ("unchecked", "미확인"), ("risk", "위험")):
            for item in p.get(key, []):
                print(f"    {label}: {item}")
        for i in g["ideas"]:
            if i["prompt"] == p["id"]:
                print("   ", describe(g, i["id"]))
    for d in g["debt"]:
        print(describe(g, d["id"]))
    sel = load(spath(root))
    if sel:
        print(f"선택({'전달됨' if sel.get('sent_at') else '대기'}): {', '.join(sel['nodes'])}")


# ---------- 실행 버튼: 노드마다 넣어 둔 요청을 차례로 처리 ----------

def cmd_prefix(root):
    return f"\"{sys.executable}\" \"{SELF}\" --root \"{root}\""


def cmd_run_wait(a, root):
    """뷰어의 실행 버튼을 기다린다. 백그라운드로 띄워 두면 버튼을 누를 때 끝나면서 Claude를 다시 부른다."""
    if load_queue(root)["state"] == "off":
        set_run_state(root, "idle")
    cmd = cmd_prefix(root)
    while True:
        q = load_queue(root)
        if q["state"] == "off" or not gpath(root).exists():
            return print("[vpl-graph] 세션 모드가 꺼졌다. 아무것도 하지 않는다.")
        pending = [i for i in q["items"] if i["status"] == "pending"]
        if q["state"] == "run" and pending:
            return print(f"[vpl-graph] 사용자가 뷰어에서 실행을 눌렀다. 노드에 넣어 둔 요청 {len(pending)}건을 차례로 처리한다.\n"
                         f"1) {cmd} run-next 로 다음 요청을 받는다.\n"
                         "2) 받은 요청을 처리하고 안내대로 wrap한다.\n"
                         f"3) 다시 run-next. '끝'·'멈춤'·'중단'이 나오면 멈추고 {cmd} run-wait 를 백그라운드로 다시 띄운다.")
        time.sleep(a.interval)


def cmd_run_next(a, root):
    """요청 하나를 꺼내 P 노드로 만든다. 멈춤·중단은 요청과 요청 사이에서 적용된다."""
    g, q, cmd = need_graph(root), load_queue(root), cmd_prefix(root)
    for it in q["items"]:
        if it["status"] != "working":
            continue
        p = get(g, it.get("prompt") or "P0")
        if p and p["status"] == "running" and not (p.get("title") or p.get("summary")):
            return print(f"[vpl-graph] {p['id']} 기록이 없다. 먼저 {cmd} wrap {p['id']} --kind 종류 --title \"제목\" "
                         "--point \"핵심\" 을 실행하고 다시 run-next.")
        it["status"] = "done"
    pending = [i for i in q["items"] if i["status"] == "pending"]
    if q["state"] == "stop" or not pending:  # 남은 게 없으면 멈춤이어도 끝
        stopped = q["state"] == "stop"
        for i in pending:
            i["status"] = "cancelled"
        q["state"] = "idle"
        save(qpath(root), q)
        return print(f"[vpl-graph] {'중단: 남은 요청 ' + str(len(pending)) + '건을 취소했다' if stopped else '끝: 요청을 모두 처리했다'}. "
                     f"사용자에게 결과를 짧게 알리고 {cmd} run-wait 를 백그라운드로 다시 띄운다.")
    if q["state"] != "run":
        save(qpath(root), q)
        return print(f"[vpl-graph] 멈춤: 남은 요청 {len(pending)}건. {cmd} run-wait 를 백그라운드로 다시 띄우고 기다린다.")
    it = pending[0]
    targets = [n for n in it["nodes"] if get(g, n)]
    p = {"id": next_id(g["prompts"], "P"), "text": it["text"], "at": now(), "status": "running",
         "targets": targets, "queue": it["id"]}
    parent = next((o for o in (owner(g, n) for n in targets) if o), None)
    if parent:
        p["parent"] = parent
    g["prompts"].append(p)
    touch(root, g)
    it["status"], it["prompt"] = "working", p["id"]
    save(qpath(root), q)
    if it.get("branch") and targets:
        return print(f"[vpl-graph] 요청 {it['id']} → {p['id']}: {targets[0]} 직후 상태에서 가지를 친다. 이 세션에서는 그 작업을 하지 않는다.\n"
                     f"1) {cmd} branch {targets[0]} --request {it['id']}\n"
                     "2) 출력된 폴더에서 맥락 없는 새 세션을 열고 출력된 첫 프롬프트를 그대로 보낸다. "
                     "지금 바로 열 수 없으면 사용자가 열 수 있게 제안한다.\n"
                     f"3) {cmd} wrap {p['id']} --kind make --title \"가지 만듦\" --point \"폴더 경로\" 후 다시 run-next.")
    print(f"[vpl-graph] 요청 {it['id']} → {p['id']} (남은 {len(pending) - 1}건)\n대상:\n"
          + ("\n".join(f"- {describe(g, n)}" for n in targets) or "- (대상 노드가 지워짐)")
          + f"\n지시: {it['text']}\n{RULES}\n"
          f"끝나면 {cmd} wrap {p['id']} --kind 종류 --title \"제목\" --point \"핵심\" (결과물·확인할 것 포함) 후 다시 run-next.")


def cmd_run(a, root):
    q = set_run_state(root, a.state)
    print(f"실행 상태: {q['state']}, 남은 요청 {sum(i['status'] == 'pending' for i in q['items'])}건")


# ---------- 가지치기: P<n> 직후 상태에서 다른 길로 (#3-α) ----------
# wrap할 때마다 프로젝트 파일을 .vpl/snap.git 에 태그 P<n>으로 남기고, branch가 그 시점 파일을 새 폴더로 꺼낸다.
# 새 폴더에는 P1~P<n> 기록만 담은 그래프와 새 세션에 넘길 안내문(brief)을 둔다. 그 뒤 작업은 넘기지 않는다.

SNAP_MAX = 20_000_000  # 이보다 큰 파일(.rvt 같은 모델)은 스냅숏에서 뺀다
GREEK, LATIN = "αβγδεζηθ", "abcdefgh"
BRIEF_HEAD, BRIEF_ASK = "[vpl-graph 가지 ", "\n새 요청:\n"


def snap_git(root, *args):
    cmd = ["git", "-c", "core.autocrlf=false", "-c", "user.name=vpl-graph", "-c", "user.email=vpl@localhost",
           "--git-dir", str(root / ".vpl" / "snap.git"), "--work-tree", str(root), *args]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    except OSError as e:  # git이 없다
        return subprocess.CompletedProcess(cmd, 127, "", str(e))


def snapshot(root, pid):
    """지금 프로젝트 파일을 태그 pid로 남긴다. 성공하면 True."""
    gd = root / ".vpl" / "snap.git"
    if not gd.exists() and snap_git(root, "init", "-q").returncode:
        return False
    # shortcut: 하위 폴더가 따로 git 저장소면 내용 대신 링크만 남는다, 그런 프로젝트가 생기면 그 폴더를 직접 복사한다
    big = ["/.vpl/", ".git/", "node_modules/", ".venv/", "venv/", "__pycache__/"]
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        for fn in fns:
            try:
                if (Path(dp) / fn).stat().st_size > SNAP_MAX:
                    big.append("/" + (Path(dp) / fn).relative_to(root).as_posix())
            except OSError:
                pass
    (gd / "info").mkdir(exist_ok=True)
    (gd / "info" / "exclude").write_text("\n".join(big) + "\n", encoding="utf-8")
    return all(snap_git(root, *c).returncode == 0
               for c in (["add", "-A"], ["commit", "-q", "--allow-empty", "-m", pid], ["tag", "-f", pid]))


def brief_text(g, label, src, dest, upto, ask):
    lines = [f"{BRIEF_HEAD}{label}] 이 폴더({dest.name})는 '{src.name}'에서 {upto} 직후의 파일을 복사한 것이다.",
             f"{upto} 뒤에 원래 폴더에서 한 작업은 없는 것으로 친다. 아래 기록과 이 폴더의 파일만 판단 근거로 삼는다.",
             "", "지금까지 한 작업:"]
    for x in g["prompts"]:
        lines.append(f"- {x['id']} [{x.get('kind') or '요청'}] {x.get('title') or short(x['text'])}")
        lines.append(f"  요청: {short(x['text'], 300)}")
        if x.get("summary"):
            lines.append(f"  결과: {x['summary']}")
        for key, lab in (("points", "핵심"), ("decision", "결정"), ("assume", "가정"), ("question", "열린 질문"),
                         ("unchecked", "미확인"), ("risk", "위험")):
            lines += [f"  {lab}: {t}" for t in x.get(key, [])]
        files = [o["file"] for o in g["outputs"] if o["prompt"] == x["id"]]
        if files:
            lines.append(f"  결과물: {', '.join(files)}")
    return "\n".join(lines) + BRIEF_ASK + (ask or "(아직 없음: 사용자에게 이 가지에서 무엇을 할지 묻는다)")


def cmd_branch(a, root):
    """P<n> 직후 파일을 새 폴더로 꺼내고, P1~P<n> 기록만 담은 그래프와 새 세션용 안내문을 만든다."""
    g = need_graph(root)
    p = get(g, a.id) if a.id[:1] == "P" else None
    if p is None:
        sys.exit(f"{a.id} 프롬프트가 없습니다.")
    n, text = num(p["id"]), a.text
    if a.request:
        text = next((i["text"] for i in load_queue(root)["items"] if i["id"] == a.request), None)
        if text is None:
            sys.exit(f"요청 {a.request} 가 없습니다.")
    if snap_git(root, "rev-parse", "-q", "--verify", f"refs/tags/{p['id']}").returncode:
        if any(num(o["prompt"]) > n for o in g["outputs"]):
            sys.exit(f"{p['id']} 시점의 파일 스냅숏이 없습니다. 스냅숏은 wrap할 때 남으므로 가지치기 기능이 생긴 뒤 wrap한 작업에서만 가지를 칠 수 있습니다.")
        if not snapshot(root, p["id"]):  # 그 뒤로 파일을 바꾼 작업이 없으면 지금 파일이 곧 그 시점이다
            sys.exit("파일 스냅숏을 만들지 못했습니다 (git이 필요합니다).")
    used = {b["id"] for b in g.get("branches", [])}
    i = next((i for i in range(len(GREEK)) if f"{p['id']}-{GREEK[i]}" not in used), None)
    if i is None:
        sys.exit(f"{p['id']}에서 친 가지가 너무 많습니다.")
    label = f"{p['id']}-{GREEK[i]}"
    dest = Path(a.dest).resolve() if a.dest else root.parent / f"{root.name}-{p['id']}{LATIN[i]}"
    if dest.exists():
        sys.exit(f"{dest} 가 이미 있습니다. --dest 로 다른 폴더를 주세요.")
    with tempfile.TemporaryDirectory() as tmp:
        z = Path(tmp) / "snap.zip"
        r = snap_git(root, "archive", "--format=zip", "-o", str(z), p["id"])
        if r.returncode:
            sys.exit(f"파일을 꺼내지 못했습니다: {r.stderr.strip()}")
        dest.mkdir(parents=True)
        with zipfile.ZipFile(z) as zf:
            zf.extractall(dest)
    keep = {x["id"] for x in g["prompts"] if num(x["id"]) <= n}
    bg = {"title": f"{g['title']} · {label}", "origin": {"project": str(root), "from": p["id"], "label": label, "at": now()},
          "prompts": [{**x, "status": "done"} for x in g["prompts"] if x["id"] in keep],
          "outputs": [o for o in g["outputs"] if o["prompt"] in keep],
          "ideas": [x for x in g["ideas"] if x["prompt"] in keep], "debt": []}
    save(gpath(dest), bg)
    lj = dest / ".claude" / "launch.json"
    if lj.exists():  # 원래 폴더를 가리키는 미리보기 설정을 새 폴더로 (그대로 두면 원래 폴더 파일을 보여준다)
        esc = lambda p: json.dumps(str(p), ensure_ascii=False)[1:-1]  # 파일에는 한글이 그대로 저장돼 있다
        # 경로가 끝나는 곳(\\, /, ")에서만 바꾼다: '클로드 ai-다른폴더' 같은 옆 폴더 경로는 건드리지 않는다
        lj.write_text(re.sub(re.escape(esc(root)) + r'(?=\\\\|/|")', lambda m: esc(dest), lj.read_text(encoding="utf-8")),
                      encoding="utf-8")
    cmd_init(argparse.Namespace(title=None, port=PORT), dest)
    brief = brief_text(bg, label, root, dest, p["id"], text)
    (dest / ".vpl" / "brief.md").write_text(brief, encoding="utf-8")
    g.setdefault("branches", []).append({"id": label, "from": p["id"], "path": str(dest), "text": text or "", "at": now()})
    touch(root, g)
    first = (f"{BRIEF_HEAD}{label}] 이 폴더는 '{root.name}'의 {p['id']} 직후 파일을 복사한 것이다. "
             f"먼저 .vpl/brief.md(P1~{p['id']} 기록)를 끝까지 읽고, 그 기록과 이 폴더의 파일만 판단 근거로 삼는다. "
             f"{p['id']} 뒤의 작업은 없는 것으로 친다." + BRIEF_ASK + (text or "(아직 없음: 사용자에게 이 가지에서 무엇을 할지 묻는다)"))
    print(f"가지 {label}: {dest}\n안내문: {dest / '.vpl' / 'brief.md'}\n"
          "다음: 이 폴더에서 맥락 없는 새 세션을 열고 아래 첫 프롬프트를 그대로 보낸다. 지금 세션에서는 그 작업을 하지 않는다.\n"
          f"---첫 프롬프트---\n{first}")


# ---------- 훅 ----------

def hook_prompt(root):
    """UserPromptSubmit: 프롬프트를 P 노드로 기록하고, 뷰어에서 고른 노드를 입력으로 붙인다."""
    g = load(gpath(root))
    if g is None:  # 이 프로젝트에서는 그래프를 안 쓴다
        return
    data = json.load(sys.stdin)
    sid, text = data.get("session_id"), (data.get("prompt") or "").strip()
    # 다른 세션의 메시지·백그라운드 작업 알림도 프롬프트로 들어온다. 사람이 친 게 아니니 고른 노드를 가져가지 않는다
    auto = text.startswith(("<cross-session-message", "<task-notification"))
    if auto:
        who = re.search(r'from-name="([^"]*)"', text)
        body = re.search(r"<summary>(.*?)</summary>", text, re.S)  # 작업 알림은 id·경로 대신 한 줄 요약만
        text = f"({who.group(1) if who else '작업 알림'}에서 온 메시지) " + short(re.sub(r"<[^>]+>", " ", body.group(1) if body else text), 300)
    if text.startswith(BRIEF_HEAD):  # 가지 폴더의 첫 프롬프트(안내문): 노드에는 새 요청만 남긴다
        text = text.split(BRIEF_ASK, 1)[-1].strip()
    for p in [p for p in g["prompts"] if p["status"] == "running"
              and (p.get("session") == sid or (p.get("session") is None and not p.get("queue")))]:
        finalize(g, p, force=True)  # 이 세션에서 중단된 이전 프롬프트. 다른 세션의 진행 중 요청은 건드리지 않는다
    sel = load(spath(root))
    targets, instruction = [], ""
    if sel and not sel.get("sent_at") and not auto:
        targets = [n for n in sel["nodes"] if get(g, n)]
        instruction = sel.get("instruction", "")
        sel["sent_at"] = now()
        save(spath(root), sel)
        if text.startswith("/"):  # /vpl-graph:edit 같은 명령어 자체는 기록하지 않는다
            text = text.split(None, 1)[1] if " " in text else ""
    p = {"id": next_id(g["prompts"], "P"), "text": "\n".join(x for x in (instruction, text) if x) or "(지시 없음)",
         "at": now(), "status": "running", "targets": targets}
    if sid:
        p["session"] = sid
    parent = next((o for o in (owner(g, n) for n in targets) if o), None)
    origin = g.get("origin")
    if not parent and origin and not any(num(x["id"]) > num(origin["from"]) for x in g["prompts"]):
        parent = origin["from"]  # 가지의 첫 요청은 갈라진 노드에서 이어진다
    if parent:  # 고른 노드가 속한 작업에서 이어진다
        p["parent"] = parent
    g["prompts"].append(p)
    touch(root, g)

    ctx =(f"[vpl-graph] 이 요청은 작업 그래프에 {p['id']}로 기록된다. 끝나면 Stop 훅이 결과 기록을 요청한다. "
           "파일을 바꾸지 않는 알아보기(조사·비교) 요청도 남길 결론이 있으면 끝내기 전에 "
           f"\"{sys.executable}\" \"{SELF}\" wrap {p['id']} --kind learn --title \"제목\" --point \"알게 된 것\" "
           "--next \"다음 할 일\" 로 기록한다(안 하면 그래프에서 빠진다).")
    if targets:
        ctx += (
            "\n사용자가 그래프에서 아래 노드를 골라 이번 프롬프트의 대상으로 지정했다.\n"
            + "\n".join(f"- {describe(g, n)}" for n in targets)
            + (f"\n뷰어에 적은 지시: {instruction}" if instruction else "")
            + "\n" + RULES
        )
    # ensure_ascii: Windows 콘솔 인코딩과 상관없이 JSON이 깨지지 않게
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": ctx}}))


def hook_edit(root):
    """PostToolUse: 고친 파일을 진행 중인 프롬프트의 결과물 노드로 기록한다."""
    g = load(gpath(root))
    if g is None:
        return
    data = json.load(sys.stdin)
    p = current(g, data.get("session_id"))
    if p is None:
        return
    ti = data.get("tool_input") or {}
    fp = ti.get("file_path") or ti.get("notebook_path")
    if not fp:
        return
    path = Path(fp)
    if not path.is_absolute():
        path = Path(data.get("cwd") or root) / path
    try:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return  # 프로젝트 밖 파일
    if rel.startswith((".vpl/", ".claude/")):
        return
    if not any(o["prompt"] == p["id"] and o["file"] == rel for o in g["outputs"]):
        g["outputs"].append({"id": next_id(g["outputs"], "O"), "prompt": p["id"], "file": rel,
                             "tag": "", "change": "", "at": now()})
        touch(root, g)


def hook_stop(root):
    """Stop: 결과물이 있는데 기록이 없으면 한 번만 Claude를 붙잡아 wrap을 실행하게 한다."""
    g = load(gpath(root))
    if g is None:
        return
    data = json.load(sys.stdin)
    p = current(g, data.get("session_id"))
    if p is None:
        return
    reason = finalize(g, p, force=bool(data.get("stop_hook_active")))  # 두 번째부터는 무한 반복 방지
    touch(root, g)
    if reason:
        print(json.dumps({"decision": "block", "reason": reason}))


# ---------- 진입점 ----------

def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="vpl.py", description="vpl-graph 프롬프트 → 결과물 그래프")
    ap.add_argument("--root", help="프로젝트 폴더 (기본: 자동 탐색)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="그래프와 미리보기 설정(.claude/launch.json) 만들기")
    p.add_argument("--title")
    p.add_argument("--port", type=int, default=PORT)

    p = sub.add_parser("wrap", help="프롬프트 결과 기록")
    p.add_argument("id", help="P 노드 id (예: P3)")
    p.add_argument("--summary", "-s", help="한 줄 결과")
    p.add_argument("--out", "-o", action="append", help="\"파일|분류|무엇이 바뀌었나\"")
    p.add_argument("--assume", action="append", help="세운 가정 (Karpathy)")
    p.add_argument("--unchecked", action="append", help="확인 못 한 것 (Ponytail)")
    p.add_argument("--risk", action="append", help="사용자가 알아야 할 위험 (Ponytail)")
    p.add_argument("--idea", action="append", help="\"nice:건너뛴 기능\" (must|should|nice)")
    p.add_argument("--verify", help="확인한 방법과 결과 (Karpathy)")
    p.add_argument("--drop", action="store_true", help="결과물이 아닌 프롬프트를 그래프에서 지운다")
    p.add_argument("--kind", "-k", choices=KINDS, help="사용자가 원한 것: 알아보기·만들기·고치기·확인하기·정리하기")
    p.add_argument("--title", "-t", help="노드 제목 (20자 안팎, 사용자의 말로)")
    p.add_argument("--point", action="append", help="노드에 보일 핵심 결과 한 줄 (최대 3개)")
    p.add_argument("--from", dest="parent", help="이 작업이 이어받은 앞선 P 노드 (예: P1)")
    p.add_argument("--link", action="append", help="기능 연결선 \"O3>O7|어떤 기능으로 이어졌나|자세한 내용\" (연결이 분명할 때만)")
    p.add_argument("--decision", action="append", help="이번에 정한 것 (html-plan: 확정된 결정)")
    p.add_argument("--question", action="append", help="사용자가 정해야 할 열린 질문")
    p.add_argument("--goal", help="세션 목표 한 문장 (바뀔 때만)")
    p.add_argument("--next", help="다음에 할 일 한 가지 (노트 노드)")

    sub.add_parser("debt", help="shortcut:/ponytail: 주석을 부채 노드로 동기화")
    sub.add_parser("show", help="그래프를 글로 출력")
    p = sub.add_parser("run-wait", help="뷰어의 실행 버튼을 기다린다 (백그라운드로 띄운다)")
    p.add_argument("--interval", type=float, default=1.0)
    sub.add_parser("run-next", help="넣어 둔 요청 하나를 꺼내 P 노드로 만든다")
    p = sub.add_parser("run", help="실행 상태 바꾸기 (off = 세션 모드 끔)")
    p.add_argument("--state", required=True, choices=QSTATES)
    p = sub.add_parser("branch", help="P<n> 직후 상태를 새 폴더로 꺼내 가지를 친다 (#3-α)")
    p.add_argument("id", help="갈라질 P 노드 (예: P3)")
    p.add_argument("--text", help="가지에서 할 새 요청")
    p.add_argument("--request", help="뷰어에 넣어 둔 요청 id (예: R3)에서 새 요청을 가져온다")
    p.add_argument("--dest", help="새 폴더 (기본: <프로젝트>-P3a 처럼 옆에)")
    for name in ("hook-prompt", "hook-edit", "hook-stop"):
        sub.add_parser(name)

    a = ap.parse_args()
    root = Path(a.root).resolve() if a.root else find_root()
    if a.cmd.startswith("hook-"):
        try:
            {"hook-prompt": hook_prompt, "hook-edit": hook_edit, "hook-stop": hook_stop}[a.cmd](root)
        except Exception as e:  # 훅 오류가 Claude 작업을 막지 않게
            print(f"vpl-graph hook: {e}", file=sys.stderr)
        return
    globals()["cmd_" + a.cmd.replace("-", "_")](a, root)


if __name__ == "__main__":
    main()
