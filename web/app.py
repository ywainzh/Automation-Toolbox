"""FastAPI application for the unified automation control console."""
from __future__ import annotations

import asyncio
import contextlib
import io
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

try:
    import yaml
except ImportError:
    raise ImportError("PyYAML is required for the web console")

from tools import config_utils
from web import config as web_config
from web import db, service_checks, task_manager

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = Jinja2Templates(directory=str(ROOT / "web" / "templates"))
STATIC_DIR = ROOT / "web" / "static"

manager: task_manager.TaskManager | None = None
cfg_state: dict[str, Any] = {}
TEMPLATES.env.globals["get_config_value"] = web_config.get_path
TEMPLATES.env.globals["format_config_value"] = web_config.format_config_value


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    global manager, cfg_state
    db.init_db()
    cfg_state = web_config.load_config()
    _, _, python = web_config.get_server_config(cfg_state)
    manager = task_manager.TaskManager(python=python, max_global_running=web_config.get_max_global_running(cfg_state))
    consumer = asyncio.create_task(manager.start_consumer())
    yield
    consumer.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await consumer


app = FastAPI(title="Automation Control", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

FAVICON_FILE = STATIC_DIR / "favicon.ico"


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(FAVICON_FILE)


def _cfg() -> dict[str, Any]:
    return cfg_state or web_config.load_config()


def _templates(request: Request, name: str, **ctx: Any):
    ctx.setdefault("nav_apps", web_config.discover_apps())
    return TEMPLATES.TemplateResponse(request, name, ctx)


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    all_jobs = db.list_jobs(limit=100)
    return _templates(
        request,
        "index.html",
        apps=web_config.discover_apps(),
        jobs=all_jobs[:10],
    )


@app.get("/tasks/{app_id}", response_class=HTMLResponse)
async def task_page(request: Request, app_id: str):
    app_info = web_config.get_app(app_id)
    if not app_info:
        raise HTTPException(status_code=404, detail="任务不存在")
    app_info = web_config.resolve_app_preferences(app_info, _cfg())
    return _templates(
        request,
        "task.html",
        app=app_info,
        jobs=db.list_jobs(app_id=app_id, limit=3),
        has_artifacts=web_config.job_has_artifacts,
    )


@app.get("/tasks/{app_id}/history", response_class=HTMLResponse)
async def task_history_page(request: Request, app_id: str):
    app_info = web_config.get_app(app_id)
    if not app_info:
        raise HTTPException(status_code=404, detail="任务不存在")
    return _templates(
        request,
        "history.html",
        app=app_info,
        jobs=db.list_jobs(app_id=app_id, limit=500),
        has_artifacts=web_config.job_has_artifacts,
        has_any_artifacts=any(
            web_config.job_has_artifacts(job["id"])
            for job in db.list_jobs(app_id=app_id, limit=10000)
        ),
    )


@app.get("/jobs/{job_id}", response_class=HTMLResponse)
async def job_page(request: Request, job_id: str):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务记录不存在")
    return _templates(request, "job.html", job=job, app=web_config.get_app(job["app_id"]))


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    cfg = _cfg()
    return _templates(request, "settings.html", cfg=cfg, sections=web_config.setting_sections(), error=None, saved=False)


@app.get("/api/apps")
async def api_apps():
    return web_config.discover_apps()


@app.post("/api/settings/test/{service}")
async def api_test_service(service: str, request: Request):
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="检测参数必须是对象")
    try:
        return await service_checks.check_service(service, payload)
    except service_checks.CheckInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/settings/models/{service}")
async def api_list_service_models(service: str, request: Request):
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="取模型参数必须是对象")
    try:
        return await service_checks.list_service_models(service, payload)
    except service_checks.CheckInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/tasks/{app_id}/preferences")
async def api_save_task_preference(app_id: str, request: Request):
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="偏好参数必须是对象")
    field = str(payload.get("field") or "").strip()
    try:
        updated = web_config.update_task_preference(app_id, field, payload.get("value"), _cfg())
        web_config.write_config(updated)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    global cfg_state
    cfg_state = updated
    return {"ok": True, "field": field, "value": payload.get("value")}


@app.get("/api/jobs")
async def api_jobs(app_id: str | None = None):
    return db.list_jobs(app_id=app_id, limit=100)


@app.get("/api/jobs/{job_id}")
async def api_job(job_id: str):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务记录不存在")
    return job


@app.get("/api/jobs/{job_id}/logs")
async def api_job_logs(job_id: str, offset: int = 0):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务记录不存在")
    path = Path(job["log_path"])
    lines: list[str] = []
    if path.exists():
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    next_offset = len(lines)
    content = "\n".join(lines[offset:next_offset])
    return {
        "offset": next_offset,
        "content": content,
        "eof": job["status"] not in {"waiting", "running"},
        "status": job["status"],
    }


@app.post("/api/tasks/{app_id}/run")
async def api_run_task(app_id: str, request: Request):
    global manager
    app_info = web_config.get_app(app_id)
    if not app_info:
        raise HTTPException(status_code=404, detail="任务不存在")
    if manager is None:
        raise HTTPException(status_code=503, detail="任务调度器尚未启动")
    payload = await request.json()
    fields = payload.get("fields", payload)
    if not isinstance(fields, dict):
        raise HTTPException(status_code=400, detail="fields 必须是对象")
    cfg = _cfg()
    try:
        cmd = web_config.build_command(app_id, fields, cfg)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    jid = web_config.job_id()
    log_path = web_config.log_path_for(jid)
    cmd.extend(["--output-dir", str(web_config.artifact_path_for(jid))])
    db.create_job(jid, app_id, " ".join(__import__("shlex").quote(x) if " " in x else x for x in cmd), str(log_path))
    manager.enqueue(jid, cmd, log_path)
    return {"job_id": jid, "status": "waiting"}


def _artifact_files(job_id: str) -> list[Path]:
    root = web_config.artifact_path_for(job_id)
    if not root.is_dir():
        return []
    return sorted(path for path in root.rglob("*") if path.is_file())


def _zip_response(entries: list[tuple[Path, str]], filename: str) -> StreamingResponse:
    if not entries:
        raise HTTPException(status_code=404, detail="没有可下载的账号产物")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path, archive_name in entries:
            archive.write(path, archive_name)
    buffer.seek(0)
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return StreamingResponse(buffer, media_type="application/zip", headers=headers)


@app.get("/api/jobs/{job_id}/artifacts/download")
async def download_job_artifacts(job_id: str):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务记录不存在")
    root = web_config.artifact_path_for(job_id)
    entries = [(path, path.relative_to(root).as_posix()) for path in _artifact_files(job_id)]
    return _zip_response(entries, f"{job['app_id']}-{job_id}-artifacts.zip")


@app.get("/api/tasks/{app_id}/artifacts/download")
async def download_app_artifacts(app_id: str):
    if not web_config.get_app(app_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    entries: list[tuple[Path, str]] = []
    for job in db.list_jobs(app_id=app_id, limit=10000):
        root = web_config.artifact_path_for(job["id"])
        entries.extend(
            (path, f"{job['id']}/{path.relative_to(root).as_posix()}")
            for path in _artifact_files(job["id"])
        )
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return _zip_response(entries, f"{app_id}-all-artifacts-{stamp}.zip")


@app.post("/api/jobs/{job_id}/cancel")
async def api_cancel_job(job_id: str):
    if manager is None:
        raise HTTPException(status_code=503, detail="任务调度器尚未启动")
    if await manager.cancel(job_id):
        return {"ok": True}
    raise HTTPException(status_code=400, detail="任务不在可取消状态")


@app.post("/settings/save")
async def settings_save(request: Request):
    form = await request.form()
    old_data = _cfg()
    try:
        merged = web_config.config_from_form(form, old_data)
    except Exception as exc:
        return _templates(request, "settings.html", cfg=old_data, sections=web_config.setting_sections(), error=f"保存失败：{exc}", saved=False)
    web_config.write_config(merged)
    global cfg_state
    cfg_state = merged
    # 并发数改了要当场生效：调度器只在启动时读过一次，不同步的话得重启 Web 才认。
    if manager is not None:
        manager.max_global_running = web_config.get_max_global_running(merged)
    return _templates(request, "settings.html", cfg=merged, sections=web_config.setting_sections(), error=None, saved=True)
