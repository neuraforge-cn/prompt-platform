"""提示词管理平台的网页入口。"""

from __future__ import annotations

import json
import logging
from collections import Counter
from contextlib import asynccontextmanager
from datetime import timedelta
from urllib.parse import quote

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import db, evaluation, identity, library, llm, mcp, ranking, recommend, recommend_log
from app.classify import reclassify_collected_prompts
from app.collection import (
    start_network_probe,
    add_source,
    list_runs,
    list_sources,
    sources_with_standby,
    run_collection,
    set_source_enabled,
)
from app import scheduler
from app.scheduler import catch_up_if_needed, start_scheduler, stop_scheduler
from app.seed import seed_if_empty
from app.timeutil import SHANGHAI, format_shanghai, parse_iso, shanghai_now

logging.basicConfig(level=logging.INFO)

ROOT_TEMPLATES = Jinja2Templates(directory=str(__import__("pathlib").Path(__file__).resolve().parent / "templates"))
ROOT_TEMPLATES.env.filters["shanghai"] = format_shanghai
ROOT_TEMPLATES.env.globals["llm_ready"] = llm.llm_configured


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    seed_if_empty()
    try:
        result = reclassify_collected_prompts()
        if result.get("ran"):
            logging.info("已按标题重新归类采集的提示词：检查 %s 条，调整 %s 条", result["checked"], result["changed"])
    except Exception:
        logging.exception("重新归类提示词失败，保留原有领域")
    start_scheduler()
    catch_up_if_needed()
    if not scheduler.scheduler_disabled():
        start_network_probe()
    yield
    stop_scheduler()


app = FastAPI(title="提示词平台", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(__import__("pathlib").Path(__file__).resolve().parent / "static")), name="static")


@app.middleware("http")
async def require_signed_in_viewer(request: Request, call_next):
    path = request.url.path
    if path == "/health" or path == "/mcp" or path.startswith("/mcp/") or path.startswith("/static/"):
        return await call_next(request)
    viewer = identity.verify_viewer(request.headers)
    if viewer is None:
        return Response("需要登录后才能使用", status_code=401, media_type="text/plain; charset=utf-8")
    request.state.viewer = viewer
    return await call_next(request)


def render(request: Request, name: str, **context) -> HTMLResponse:
    context.setdefault("msg", request.query_params.get("msg", ""))
    context.setdefault("err", request.query_params.get("err", ""))
    return ROOT_TEMPLATES.TemplateResponse(request, name, context)


def redirect(path: str, msg: str = "", err: str = "") -> RedirectResponse:
    if msg:
        path += ("&" if "?" in path else "?") + "msg=" + quote(msg)
    elif err:
        path += ("&" if "?" in path else "?") + "err=" + quote(err)
    return RedirectResponse(path, status_code=303)


def parse_optional_id(value: str | int | None) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return int(text)


def ranked_library(domain_id: int | None = None, q: str = "", tag: str = "", source: str = "") -> list[dict]:
    prompts = library.search_prompts(q=q, domain_id=domain_id, tag=tag, source=source)
    latest = evaluation.latest_scores_for_current_versions()
    ranked = ranking.rank_prompts(prompts, latest)
    return ranked


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    domains = library.list_domains()
    prompts = library.search_prompts()
    latest = evaluation.latest_scores_for_current_versions()
    ranked = ranking.rank_prompts(prompts, latest)[:10]
    runs = list_runs(3)
    today = shanghai_now().date()
    counts = Counter(parse_iso(p["created_at"]).astimezone(SHANGHAI).date() for p in prompts)
    trend = {day.strftime("%m/%d"): counts[day]
             for day in (today - timedelta(days=i) for i in range(6, -1, -1))}
    recent = db.query("""
        SELECT e.prompt_id, e.version, e.overall, p.title
        FROM evaluations e JOIN prompts p ON p.id = e.prompt_id
        ORDER BY e.id DESC LIMIT 4
    """)
    stats = {
        "prompts": len(prompts),
        "domains": len(domains),
        "evaluated": sum(1 for value in latest.values() if value is not None),
        "sources": len([s for s in sources_with_standby() if int(s["enabled"]) == 1 and not s["standby"]]),
    }
    top_domains = sorted(domains, key=lambda d: d["prompt_count"], reverse=True)[:5]
    return render(request, "home.html", stats=stats, ranked=ranked, runs=runs,
                  domains=top_domains, trend=trend, recent=recent)


@app.get("/prompts", response_class=HTMLResponse)
def prompt_list(request: Request, q: str = "", domain_id: str = "", tag: str = "",
                source: str = "", page: int = 1, state: str = "", view: str = "list"):
    selected_domain = parse_optional_id(domain_id)
    prompts = library.search_prompts(q=q, domain_id=selected_domain, tag=tag, source=source)
    latest = evaluation.latest_scores_for_current_versions()
    state = state if state in ("done", "pending") else ""
    if state:
        prompts = [p for p in prompts if (latest.get(int(p["id"])) is not None) == (state == "done")]
    ranked = ranking.rank_prompts(prompts, latest)
    page = max(1, page)
    size = 20
    total = len(ranked)
    pages = max(1, (total + size - 1) // size)
    page = min(page, pages)
    items = ranked[(page - 1) * size : page * size]
    return render(
        request,
        "prompts.html",
        items=items,
        state=state,
        view="cards" if view == "cards" else "list",
        latest=latest,
        domains=library.list_domains(),
        sources=library.list_sources_in_library(),
        q=q,
        domain_id=selected_domain or "",
        tag=tag,
        source=source,
        page=page,
        pages=pages,
        total=total,
    )


def _recommend_page(
    request: Request,
    scene: str = "",
    domain_id: str = "",
    err: str = "",
    save_record: bool = False,
):
    selected_domain = parse_optional_id(domain_id)
    result = {"items": [], "method": "", "guessed_domain": "", "tokens": []}
    record = None
    if scene.strip() and not err:
        try:
            result = recommend.recommend_for_scene(scene, selected_domain)
            if save_record:
                record_id = recommend_log.save_run(scene, selected_domain, result, "web")
                record = recommend_log.get_run_detail(record_id)
        except ValueError as exc:
            err = str(exc)
    recent = recommend_log.list_runs()[:5]
    return render(
        request,
        "recommend.html",
        scene=scene,
        domain_id=selected_domain or "",
        domains=library.list_domains(),
        items=result["items"],
        method=result["method"],
        guessed_domain=result["guessed_domain"],
        tokens=result["tokens"],
        searched=bool(scene.strip()),
        record=record,
        recent=recent,
        err=err or request.query_params.get("err", ""),
    )


@app.get("/recommend", response_class=HTMLResponse)
def recommend_page(request: Request, scene: str = "", domain_id: str = ""):
    return _recommend_page(request, scene, domain_id)


@app.post("/recommend", response_class=HTMLResponse)
def recommend_submit(request: Request, scene: str = Form(""), domain_id: str = Form("")):
    err = "" if scene.strip() else "请填写场景内容"
    return _recommend_page(request, scene, domain_id, err=err, save_record=not err)


@app.get("/recommend/records", response_class=HTMLResponse)
def recommend_records(request: Request, q: str = "", status: str = "", source: str = "", page: int = 1):
    rows = recommend_log.list_runs(status=status, source=source, q=q)
    page = max(1, page)
    size = 20
    total = len(rows)
    pages = max(1, (total + size - 1) // size)
    page = min(page, pages)
    items = rows[(page - 1) * size : page * size]
    return render(
        request,
        "recommend_records.html",
        items=items,
        q=q,
        status=status if status in recommend_log.STATUS_LABELS else "",
        source=source if source in recommend_log.SOURCE_LABELS else "",
        page=page,
        pages=pages,
        total=total,
        counts=recommend_log.count_runs(),
        filtered=bool(q or status or source),
    )


@app.get("/recommend/records/{run_id}", response_class=HTMLResponse)
def recommend_record_detail(request: Request, run_id: int):
    record = recommend_log.get_run_detail(run_id)
    if record is None:
        return redirect("/recommend/records", err="推荐记录不存在")
    return render(request, "recommend_record.html", record=record)


@app.post("/recommend/records/{run_id}/feedback")
def recommend_record_feedback(
    run_id: int,
    agent_name: str = Form(""),
    prompt_id: str = Form(""),
    integrated_result: str = Form(""),
):
    chosen = parse_optional_id(prompt_id)
    try:
        recommend_log.submit_feedback(run_id, integrated_result, agent_name=agent_name, prompt_id=chosen)
    except ValueError as exc:
        return redirect(f"/recommend/records/{run_id}", err=str(exc))
    return redirect(f"/recommend/records/{run_id}", msg="已保存对应 agent 的最终整合结果")


@app.get("/prompts/new", response_class=HTMLResponse)
def prompt_new(request: Request):
    return render(request, "prompt_form.html", prompt=None, domains=library.list_domains())


@app.post("/prompts/new")
def prompt_create(
    title: str = Form(...),
    content: str = Form(...),
    tags: str = Form(""),
    domain_id: int = Form(...),
    source: str = Form("手工录入"),
    source_url: str = Form(""),
    license_note: str = Form("用户自行维护"),
):
    try:
        prompt_id = library.create_prompt(
            title,
            content,
            source=source,
            source_url=source_url,
            license_note=license_note,
            tags=tags,
            domain_id=domain_id,
        )
    except ValueError as exc:
        return redirect("/prompts/new", err=str(exc))
    return redirect(f"/prompts/{prompt_id}", msg="提示词已保存")


@app.get("/prompts/{prompt_id}", response_class=HTMLResponse)
def prompt_detail(request: Request, prompt_id: int):
    prompt = library.get_prompt(prompt_id)
    if not prompt:
        return redirect("/prompts", err="提示词不存在")
    latest_map = evaluation.latest_scores_for_current_versions()
    scored = ranking.score_prompt(prompt, latest_map.get(prompt_id))
    domain_ranked = ranked_library(int(prompt["domain_id"]) if prompt["domain_id"] else None)
    domain_rank = next((item["rank"] for item in domain_ranked if int(item["id"]) == prompt_id), None)
    overall_ranked = ranked_library()
    overall_rank = next((item["rank"] for item in overall_ranked if int(item["id"]) == prompt_id), None)
    versions = library.list_versions(prompt_id)
    history = evaluation.evaluation_history(prompt_id)
    cases = library.test_cases_for_prompt(prompt_id, prompt.get("domain_id"))
    for case in cases:
        case["scope"] = "prompt" if case.get("prompt_id") and int(case["prompt_id"]) == prompt_id else "domain"
    version_scores = []
    for version in versions:
        latest = evaluation.latest_evaluation(prompt_id, int(version["version"]))
        version_scores.append({"version": version, "evaluation": latest})
    return render(
        request,
        "prompt_detail.html",
        prompt=prompt,
        scored=scored,
        domain_rank=domain_rank,
        overall_rank=overall_rank,
        versions=versions,
        history=history,
        cases=cases,
        version_scores=version_scores,
        domains=library.list_domains(),
        weights=ranking.WEIGHTS,
        labels=evaluation.DIMENSION_LABELS,
    )


@app.get("/prompts/{prompt_id}/edit", response_class=HTMLResponse)
def prompt_edit(request: Request, prompt_id: int):
    prompt = library.get_prompt(prompt_id)
    if not prompt:
        return redirect("/prompts", err="提示词不存在")
    return render(request, "prompt_form.html", prompt=prompt, domains=library.list_domains())


@app.post("/prompts/{prompt_id}/edit")
def prompt_update(
    prompt_id: int,
    title: str = Form(...),
    content: str = Form(...),
    tags: str = Form(""),
    domain_id: int = Form(...),
    source: str = Form(""),
    source_url: str = Form(""),
    license_note: str = Form(""),
):
    try:
        library.update_prompt(prompt_id, title, content, tags, domain_id, source, source_url, license_note)
    except ValueError as exc:
        return redirect(f"/prompts/{prompt_id}/edit", err=str(exc))
    return redirect(f"/prompts/{prompt_id}", msg="已保存，正文或标题变化时会生成新版本")


@app.post("/prompts/{prompt_id}/delete")
def prompt_delete(prompt_id: int):
    try:
        library.delete_prompt(prompt_id)
    except ValueError as exc:
        return redirect("/prompts", err=str(exc))
    return redirect("/prompts", msg="提示词已删除")


@app.post("/prompts/{prompt_id}/domain")
def prompt_assign(prompt_id: int, domain_id: int = Form(...)):
    try:
        library.assign_domain(prompt_id, domain_id)
    except ValueError as exc:
        return redirect(f"/prompts/{prompt_id}", err=str(exc))
    return redirect(f"/prompts/{prompt_id}", msg="已调整所属领域")


@app.post("/prompts/{prompt_id}/use")
def prompt_use(prompt_id: int):
    library.record_usage(prompt_id)
    return redirect(f"/prompts/{prompt_id}", msg="已记录一次使用")


@app.post("/prompts/{prompt_id}/rate")
def prompt_rate(prompt_id: int, stars: int = Form(...)):
    try:
        library.add_rating(prompt_id, stars)
    except ValueError as exc:
        return redirect(f"/prompts/{prompt_id}", err=str(exc))
    return redirect(f"/prompts/{prompt_id}", msg="评分已记录")


@app.post("/prompts/{prompt_id}/evaluate")
def prompt_evaluate(prompt_id: int, test_case_id: str = Form(""), mode: str = Form("auto")):
    prompt = library.get_prompt(prompt_id)
    if not prompt:
        return redirect("/prompts", err="提示词不存在")
    case = None
    case_id = int(test_case_id) if test_case_id.strip() else None
    if case_id:
        case = library.get_test_case(case_id)
    try:
        if mode == "llm" or (mode == "auto" and llm.llm_configured()):
            result = llm.evaluate_with_llm(prompt["title"], prompt["content"], case)
        else:
            result = evaluation.rule_evaluate(prompt["title"], prompt["content"], prompt.get("domain_name") or "", case)
    except Exception as exc:
        result = evaluation.rule_evaluate(prompt["title"], prompt["content"], prompt.get("domain_name") or "", case)
        result["rationale"] = f"大模型评测失败，已改用规则评测。原因：{exc}。 " + result["rationale"]
    evaluation.save_evaluation(prompt_id, int(prompt["current_version"]), result, case_id)
    return redirect(f"/prompts/{prompt_id}", msg="评测已完成")


@app.post("/prompts/{prompt_id}/evaluate/manual")
def prompt_evaluate_manual(
    prompt_id: int,
    relevance: float = Form(...),
    accuracy: float = Form(...),
    completeness: float = Form(...),
    clarity: float = Form(...),
    format_compliance: float = Form(...),
    rationale: str = Form(""),
    test_case_id: str = Form(""),
):
    prompt = library.get_prompt(prompt_id)
    if not prompt:
        return redirect("/prompts", err="提示词不存在")
    result = evaluation.normalize_manual(
        {
            "relevance": relevance,
            "accuracy": accuracy,
            "completeness": completeness,
            "clarity": clarity,
            "format_compliance": format_compliance,
        },
        rationale,
    )
    case_id = int(test_case_id) if test_case_id.strip() else None
    evaluation.save_evaluation(prompt_id, int(prompt["current_version"]), result, case_id)
    return redirect(f"/prompts/{prompt_id}", msg="人工评分已保存")


@app.post("/prompts/{prompt_id}/cases")
def prompt_add_case(
    prompt_id: int,
    name: str = Form(...),
    input_text: str = Form(""),
    expected_notes: str = Form(""),
):
    try:
        library.add_test_case(name, input_text, expected_notes, prompt_id=prompt_id)
    except ValueError as exc:
        return redirect(f"/prompts/{prompt_id}", err=str(exc))
    return redirect(f"/prompts/{prompt_id}", msg="测试用例已添加")


@app.post("/prompts/{prompt_id}/versions")
def prompt_new_version(prompt_id: int, title: str = Form(...), content: str = Form(...), note: str = Form("手工新版本")):
    try:
        library.create_version(prompt_id, title, content, note)
    except ValueError as exc:
        return redirect(f"/prompts/{prompt_id}", err=str(exc))
    return redirect(f"/prompts/{prompt_id}", msg="已创建新版本")


@app.post("/prompts/{prompt_id}/improve")
def prompt_improve(prompt_id: int):
    prompt = library.get_prompt(prompt_id)
    if not prompt:
        return redirect("/prompts", err="提示词不存在")
    note = "规则建议生成的新版本"
    try:
        if llm.llm_configured():
            content = llm.improve_with_llm(prompt["title"], prompt["content"], prompt.get("domain_name") or "")
            note = "大模型改写生成的新版本"
        else:
            content = evaluation.fallback_improvement(prompt["title"], prompt["content"], prompt.get("domain_name") or "")
    except Exception as exc:
        content = evaluation.fallback_improvement(prompt["title"], prompt["content"], prompt.get("domain_name") or "")
        note = f"大模型改写失败，已改用规则建议。原因：{exc}"
    library.create_version(prompt_id, prompt["title"], content, note)
    return redirect(f"/prompts/{prompt_id}", msg="已生成改进版本，可在版本对比中查看")


@app.post("/prompts/{prompt_id}/rollback")
def prompt_rollback(prompt_id: int, version: int = Form(...)):
    try:
        new_version = library.rollback_prompt(prompt_id, version)
    except ValueError as exc:
        return redirect(f"/prompts/{prompt_id}", err=str(exc))
    return redirect(f"/prompts/{prompt_id}", msg=f"已回滚，并保存为版本 {new_version}")


@app.get("/domains", response_class=HTMLResponse)
def domains_page(request: Request):
    return render(request, "domains.html", domains=library.list_domains())


@app.post("/domains")
def domains_create(name: str = Form(...), description: str = Form("")):
    try:
        library.create_domain(name, description)
    except ValueError as exc:
        return redirect("/domains", err=str(exc))
    return redirect("/domains", msg="领域已添加")


@app.post("/domains/{domain_id}/rename")
def domains_rename(domain_id: int, name: str = Form(...), description: str = Form("")):
    try:
        library.rename_domain(domain_id, name, description)
    except ValueError as exc:
        return redirect("/domains", err=str(exc))
    return redirect("/domains", msg="领域已更新")


@app.post("/domains/{domain_id}/merge")
def domains_merge(domain_id: int, target_id: int = Form(...)):
    try:
        library.merge_domains(domain_id, target_id)
    except ValueError as exc:
        return redirect("/domains", err=str(exc))
    return redirect("/domains", msg="领域已合并")


@app.post("/domains/{domain_id}/delete")
def domains_delete(domain_id: int):
    try:
        library.delete_domain(domain_id)
    except ValueError as exc:
        return redirect("/domains", err=str(exc))
    return redirect("/domains", msg="领域已删除，原提示词已移到未分类")


@app.get("/domains/{domain_id}", response_class=HTMLResponse)
def domain_detail(request: Request, domain_id: int, page: int = 1):
    domain = library.get_domain(domain_id)
    if not domain:
        return redirect("/domains", err="领域不存在")
    ranked = ranked_library(domain_id)
    page = max(1, page)
    size = 20
    pages = max(1, (len(ranked) + size - 1) // size)
    page = min(page, pages)
    cases = db.query("SELECT * FROM test_cases WHERE domain_id = ? ORDER BY id DESC", (domain_id,))
    return render(
        request,
        "domain_detail.html",
        domain=domain,
        items=ranked[(page - 1) * size : page * size],
        page=page,
        pages=pages,
        total=len(ranked),
        cases=cases,
    )


@app.post("/domains/{domain_id}/cases")
def domain_add_case(domain_id: int, name: str = Form(...), input_text: str = Form(""), expected_notes: str = Form("")):
    try:
        library.add_test_case(name, input_text, expected_notes, domain_id=domain_id)
    except ValueError as exc:
        return redirect(f"/domains/{domain_id}", err=str(exc))
    return redirect(f"/domains/{domain_id}", msg="领域测试用例已添加")


@app.get("/rankings", response_class=HTMLResponse)
def rankings_page(request: Request, domain_id: str = ""):
    selected_domain = parse_optional_id(domain_id)
    ranked = ranked_library(selected_domain)[:50]
    latest = evaluation.latest_scores_for_current_versions()
    for item in ranked:
        item["evaluated"] = latest.get(int(item["id"])) is not None
    return render(
        request,
        "rankings.html",
        items=ranked,
        domains=library.list_domains(),
        domain_id=selected_domain or "",
        weights=ranking.WEIGHTS,
        formula=ranking.__doc__,
    )


@app.get("/collect", response_class=HTMLResponse)
def collect_page(request: Request):
    sources = sources_with_standby()
    return render(
        request,
        "collect.html",
        sources=sources,
        runs=list_runs(20),
        active_sources=len([s for s in sources if int(s["enabled"]) == 1 and not s["standby"]]),
    )


@app.post("/collect/run")
def collect_run():
    result = run_collection("manual")
    if result.get("status") == "busy":
        return redirect("/collect", err="已有采集任务在运行")
    return redirect("/collect", msg=f"采集完成：新增 {result['added']}，更新 {result['updated']}，跳过 {result['skipped']}，失败来源 {result['failed_sources']}")


@app.post("/sources/{source_id}/toggle")
def source_toggle(source_id: int, enabled: int = Form(...)):
    set_source_enabled(source_id, bool(enabled))
    return redirect("/collect", msg="来源状态已更新")


@app.post("/sources")
def source_create(
    name: str = Form(...),
    url: str = Form(...),
    source_type: str = Form(...),
    license_note: str = Form(""),
    quality: float = Form(0.7),
):
    try:
        add_source(name, url, source_type, license_note, quality)
    except ValueError as exc:
        return redirect("/collect", err=str(exc))
    return redirect("/collect", msg="来源已添加")


@app.get("/evaluate", response_class=HTMLResponse)
def evaluate_page(request: Request, q: str = "", domain_id: str = "", page: int = 1):
    selected_domain = parse_optional_id(domain_id)
    prompts = library.search_prompts(q=q, domain_id=selected_domain)
    page = max(1, page)
    size = 20
    total = len(prompts)
    pages = max(1, (total + size - 1) // size)
    page = min(page, pages)
    recent = db.query(
        """
        SELECT e.*, p.title
        FROM evaluations e
        JOIN prompts p ON p.id = e.prompt_id
        ORDER BY e.id DESC LIMIT 20
        """
    )
    cfg = llm.llm_config()
    filtered = bool(q or selected_domain)
    latest = evaluation.latest_scores_for_current_versions()
    library_prompts = library.search_prompts()
    evaluated = sum(1 for item in library_prompts if latest.get(int(item["id"])) is not None)
    page_items = prompts[(page - 1) * size : page * size]
    for item in page_items:
        item["evaluated"] = latest.get(int(item["id"])) is not None
        item["eval_score"] = latest.get(int(item["id"]))
    return render(
        request,
        "evaluate.html",
        prompts=page_items,
        recent=recent,
        llm_configured=cfg["configured"],
        llm_model=cfg["model"],
        llm_base=cfg["base_url"],
        labels=evaluation.DIMENSION_LABELS,
        domains=library.list_domains(),
        q=q,
        domain_id=selected_domain or "",
        page=page,
        pages=pages,
        total=total,
        filtered=filtered,
        library_total=len(library_prompts) if filtered else total,
        evaluated=evaluated,
        pending=len(library_prompts) - evaluated,
        coverage=(round(100 * evaluated / len(library_prompts), 1) if library_prompts else 0),
    )


@app.post("/mcp")
async def mcp_endpoint(request: Request):
    raw = (await request.body()).decode("utf-8")
    status, body = mcp.handle_body(raw)
    if body is None:
        return Response(status_code=status)
    accept = request.headers.get("accept", "")
    if "text/event-stream" in accept and "application/json" not in accept:
        data = json.dumps(body, ensure_ascii=False)
        return Response(
            f"event: message\ndata: {data}\n\n",
            status_code=status,
            media_type="text/event-stream",
        )
    return JSONResponse(body, status_code=status)


@app.get("/health")
def health():
    return {"status": "ok"}
