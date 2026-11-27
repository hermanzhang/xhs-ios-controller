from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from markdown_it import MarkdownIt

from backend.api.routes import create_api_router
from backend.automation.publisher import PublishManager
from backend.automation.worker import WorkerRegistry
from backend.config import BASE_DIR, FRONTEND_DIST_DIR
from backend.core.device_manager import DeviceManager
from backend.database import init_db

device_manager = DeviceManager()
worker_registry = WorkerRegistry(device_manager)
publish_manager = PublishManager(device_manager, worker_registry)


@asynccontextmanager
async def lifespan(_: FastAPI):
    await init_db()
    await device_manager.start()
    await publish_manager.start()
    try:
        yield
    finally:
        await publish_manager.stop()
        await worker_registry.stop_all()
        await device_manager.stop()


def create_app() -> FastAPI:
    app = FastAPI(title="XHS iOS 群控无人值守中控台", version="1.0.0", lifespan=lifespan)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(create_api_router(device_manager, worker_registry, publish_manager))

    assets_dir = FRONTEND_DIST_DIR / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/api-docs.md", include_in_schema=False)
    async def api_docs_markdown():
        doc_path = BASE_DIR / "API_DOCS.md"
        if not doc_path.exists():
            return PlainTextResponse("API_DOCS.md not found", status_code=404)
        return PlainTextResponse(doc_path.read_text(encoding="utf-8"), media_type="text/markdown; charset=utf-8")

    @app.get("/api-docs", include_in_schema=False)
    async def api_docs_html():
        doc_path = BASE_DIR / "API_DOCS.md"
        md_text = doc_path.read_text(encoding="utf-8") if doc_path.exists() else "# API 文档未找到"
        rendered = MarkdownIt("commonmark").enable("table").render(md_text)
        html = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="color-scheme" content="light dark" />
  <title>小红书 iOS 群控 — 中文 API 接口文档</title>
  <style>
    :root {{
      color-scheme: light dark;
      --bg: #f6f7fb; --card: #ffffff; --border: #dfe3ec; --text: #161922; --muted: #5c6478; --accent: #ff2442;
      --code-bg: #141720; --code-text: #e5e7eb;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #0f1117; --card: #181b24; --border: #2e3345; --text: #f0f2f8; --muted: #9ba3b8; --accent: #ff4d67;
      }}
    }}
    body {{
      margin: 0; font-family: -apple-system, BlinkMacSystemFont, 'PingFang SC', sans-serif;
      background: var(--bg); color: var(--text); line-height: 1.65;
    }}
    header {{
      position: sticky; top: 0; background: var(--card); border-bottom: 1px solid var(--border);
      padding: 0.75rem 1.5rem; display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 0.75rem;
    }}
    .nav-links {{ display: flex; flex-wrap: wrap; gap: 0.5rem; }}
    .nav-links a {{
      text-decoration: none; color: var(--text); border: 1px solid var(--border);
      padding: 0.35rem 0.75rem; border-radius: 8px; font-size: 0.85rem; font-weight: 500;
    }}
    .nav-links a.primary {{ background: var(--accent); border-color: var(--accent); color: #fff; }}
    main {{
      max-inline-size: 980px; margin: 1.5rem auto; background: var(--card);
      border: 1px solid var(--border); border-radius: 14px; padding: 1.5rem 2rem;
    }}
    h1, h2, h3 {{ margin-top: 1.4em; }}
    h1 {{ margin-top: 0; font-size: 1.45rem; }}
    pre {{
      background: var(--code-bg); color: var(--code-text); padding: 0.9rem 1rem;
      border-radius: 10px; overflow-x: auto; font-size: 0.84rem;
    }}
    code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.88em; }}
    p code, li code, td code {{
      background: rgba(127,127,127,0.14); padding: 0.12rem 0.35rem; border-radius: 5px;
    }}
    table {{
      width: 100%; border-collapse: collapse; margin: 1rem 0; font-size: 0.88rem; display: block; overflow-x: auto;
    }}
    th, td {{ border: 1px solid var(--border); padding: 0.55rem 0.7rem; text-align: left; vertical-align: top; }}
    th {{ background: rgba(127,127,127,0.08); }}
    blockquote {{ margin: 0.8rem 0; padding: 0.6rem 0.9rem; border-left: 3px solid var(--accent); background: rgba(255,36,66,0.06); }}
  </style>
</head>
<body>
  <header>
    <strong>小红书 iOS 群控 — API 接口文档</strong>
    <div class="nav-links">
      <a class="primary" href="/">返回中控台</a>
      <a href="/docs" target="_blank" rel="noreferrer">Swagger 在线调试 (/docs)</a>
      <a href="/redoc" target="_blank" rel="noreferrer">ReDoc 文档 (/redoc)</a>
      <a href="/api-docs.md" target="_blank" rel="noreferrer">Markdown 原文</a>
    </div>
  </header>
  <main>{rendered}</main>
</body>
</html>"""
        return HTMLResponse(html)

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str):
        index_file = FRONTEND_DIST_DIR / "index.html"
        if index_file.exists():
            return FileResponse(index_file)
        return HTMLResponse(
            "<h1>前端尚未构建</h1><p>请先在 frontend 目录执行 <code>npm run build</code>。</p>",
            status_code=200,
        )

    return app


app = create_app()
