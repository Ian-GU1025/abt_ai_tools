"""Loopback review and evidence browser for one frozen study."""

import html
import json
import secrets
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs

import uvicorn
from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Route

from .manifest import read
from .report import report
from .runner import database


def esc(value):
    return html.escape(str(value), quote=True)


def page(title, content):
    return HTMLResponse(
        f"""<!doctype html><html lang="zh"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1"><title>{esc(title)} · ABT</title>
    <style>*{{box-sizing:border-box}}body{{margin:auto;padding:2rem;max-width:1280px;color:#172621;
    background:#f5f6f2;font:16px/1.55 Inter,system-ui,sans-serif}}header{{border-bottom:2px solid #264f44;
    padding:.5rem 0 1rem;display:flex;gap:2rem;align-items:center}}a{{color:#15594c}}
    h1{{font-size:2rem}}.grid{{display:grid;grid-template-columns:1fr 1fr;gap:1rem}}
    article,form,table{{background:white;padding:1rem;border:1px solid #d2d9d5;border-radius:6px}}
    table{{width:100%;border-collapse:collapse}}td,th{{text-align:left;padding:.65rem;border-bottom:1px solid #ddd}}
    pre{{max-height:65vh;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;
    font:14px/1.55 'IBM Plex Mono',monospace}}
    input,textarea,select,button{{font:inherit;padding:.45rem}}form{{display:grid;gap:.75rem;margin-top:1rem}}
    button{{background:#215c4e;color:white;border:0;cursor:pointer}}@media(max-width:700px){{.grid{{grid-template-columns:1fr}}}}
    </style><header><strong>ABT / 实验工作台</strong><a href="/">配对运行</a><a href="/report">统计报告</a></header>
    <main><h1>{esc(title)}</h1>{content}</main></html>""",
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"
            ),
        },
    )


def app(root):
    study = read(root / "snapshot.json")
    csrf = secrets.token_urlsafe(32)

    def pair_rows(db, task, n):
        return db.execute(
            "SELECT * FROM runs WHERE task=? AND replicate=? ORDER BY arm",
            (task, n),
        ).fetchall()

    async def home(request):
        with database(root) as db:
            rows = []
            for r in db.execute("SELECT * FROM reviews ORDER BY task,replicate"):
                task, n = r["task"], r["replicate"]
                states = sorted(s["status"] for s in pair_rows(db, task, n))
                rows.append(
                    f"<tr><td>{esc(task)}</td><td>{n}</td><td>{esc(' / '.join(states))}</td>"
                    f'<td><a href="/pair/{task}/{n}">{"查看证据" if r["submitted"] else "盲审"}</a></td></tr>'
                )
        return page(
            "配对运行",
            "<table><tr><th>任务</th><th>重复</th><th>运行状态</th><th>结果</th></tr>" + "".join(rows) + "</table>",
        )

    async def pair(request: Request):
        task, n = request.path_params["task"], request.path_params["n"]
        with database(root) as db:
            r = db.execute("SELECT * FROM reviews WHERE task=? AND replicate=?", (task, n)).fetchone()
            if not r:
                return PlainTextResponse("未知任务", 404)
            rows = pair_rows(db, task, n)
            if r["swapped"]:
                rows.reverse()
            if any(s["status"] != "finished" for s in rows):
                return page(task, "本组尚无两个可评审结果。运行错误请查看本地 runner.log。")
            if request.method == "POST":
                fields = {k: v[0] for k, v in parse_qs((await request.body()).decode()).items()}
                if fields.get("csrf") != csrf or fields.get("choice") not in {"A", "B", "tie"}:
                    return PlainTextResponse("无效提交", 400)
                if not all(fields.get(k, "").strip() for k in ("reviewer", "reason")):
                    return PlainTextResponse("请填写评审人和理由", 400)
                updated = db.execute(
                    "UPDATE reviews SET choice=?,reviewer=?,reason=?,submitted=? "
                    "WHERE task=? AND replicate=? AND submitted IS NULL",
                    (fields["choice"], fields["reviewer"], fields["reason"], datetime.now(UTC).isoformat(), task, n),
                )
                if updated.rowcount != 1:
                    return PlainTextResponse("此组已提交", 409)
                return RedirectResponse(request.url.path, status_code=303)
            cards = []
            for label, row in zip("AB", rows, strict=True):
                folder = (root / row["result"]).parent
                artifact = folder / "review.txt"
                body = artifact.read_text(encoding="utf8") if artifact.exists() else "未生成指定产物"
                details = ""
                if r["submitted"]:
                    metrics = read(folder / "result.json")
                    evidence = root / metrics["evidence"]
                    for name, path in [
                        ("自动评分与运行记录", evidence),
                        ("代码差异", folder / "changes.diff"),
                        ("运行日志", folder / "runner.log"),
                        ("工具轨迹", evidence.parent / "trajectory.json"),
                    ]:
                        if path.is_file():
                            with path.open("rb") as stream:
                                excerpt = stream.read(256_000).decode("utf8", "replace")
                            details += f"<details><summary>{esc(name)}</summary><pre>{esc(excerpt)}</pre></details>"
                    details += "<pre>" + esc(json.dumps(metrics, ensure_ascii=False, indent=2)) + "</pre>"
                identity = f" · {row['arm']}" if r["submitted"] else ""
                cards.append(f"<article><h2>{label}{identity}</h2><pre>{esc(body)}</pre>{details}</article>")
            if r["submitted"]:
                form = f"<p>{esc(r['reviewer'])} · {esc(r['choice'])} · {esc(r['reason'])}</p>"
            else:
                form = f'''<form method="post"><input type="hidden" name="csrf" value="{csrf}">
                  <label>结果 <select name="choice"><option>A</option><option>B</option>
                  <option value="tie">平局</option></select></label>
                  <label>评审人 <input name="reviewer" required></label>
                  <label>理由 <textarea name="reason" required></textarea></label>
                  <button>提交并揭盲</button></form>'''
            description = study["arms"]["baseline"]["tasks"][task]["description"]
            return page(
                f"{task} / 第 {n} 次",
                f"<p>{esc(description)}</p>" + '<div class="grid">' + "".join(cards) + "</div>" + form,
            )

    async def summary(request):
        data = report(root)
        content = []
        for group, metrics in data["groups"].items():
            rows = []
            for metric, m in metrics.items():
                if metric == "conclusion":
                    continue
                ci = m["ci95"]
                delta = m["delta"]
                a, b = (m["arms"][arm]["mean"] for arm in ("baseline", "treatment"))

                def number(value):
                    return "—" if value is None else f"{value:.4g}"

                rows.append(
                    f"<tr><td>{esc(metric)}</td><td>{number(a)}</td><td>{number(b)}</td><td>{number(delta)}</td>"
                    f"<td>{esc(ci or '—')}</td><td>{m['n_tasks']}</td><td>{m['paired_repeats']}</td></tr>"
                )
            content.append(
                f"<h2>{esc(group)} · {esc(metrics['conclusion'])}</h2>"
                "<table><tr><th>指标</th><th>Baseline</th><th>Treatment</th>"
                "<th>配对差值</th><th>95% 区间</th><th>任务数</th>"
                "<th>配对数</th></tr>" + "".join(rows) + "</table>"
            )
        content.append(f"<p>盲审票数 {esc(data['votes'])}</p>")
        content.append(
            "<details><summary>逐题配对分差</summary><pre>"
            + esc(json.dumps(data["groups"]["overall"]["score"]["by_task"], ensure_ascii=False, indent=2))
            + "</pre></details>"
        )
        content.append(
            "<details><summary>运行前配置差异</summary><pre>"
            + esc(json.dumps(study["diff"], ensure_ascii=False, indent=2))
            + "</pre></details>"
        )
        return page("统计报告", "".join(content))

    return Starlette(
        routes=[
            Route("/", home),
            Route("/pair/{task}/{n:int}", pair, methods=["GET", "POST"]),
            Route("/report", summary),
        ],
        middleware=[],
    )


def serve(root: Path, port):
    server = app(root)
    server.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
    uvicorn.run(server, host="127.0.0.1", port=port)
