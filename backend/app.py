"""Portable web service for the Star Rail story search application."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import json
import math
import os
import posixpath
import re
import secrets
import sqlite3
import sys
import threading
import time
import zipfile
from collections import OrderedDict, defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlencode, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .cloudflare_access import AccessDenied, AccessVerifier
from . import cg_search as cg
from .embeddings import EmbeddingError, embed
from .feedback import FeedbackFullError, FeedbackRateLimitError, MAX_ATTACHMENT_BYTES
from .public_ai import (
    build_mission_context,
    linked_search_result,
    build_public_openapi,
    prefers_markdown,
    render_context_markdown,
    render_llms_txt,
    render_mission_html,
    render_robots_txt,
    render_search_markdown,
    render_search_html,
)
from .runtime import Runtime, SnapshotChangedError, db_connect, read_info
from .settings import atomic_json

from . import __version__ as VERSION


class Login(BaseModel):
    code: str = Field(min_length=1, max_length=512)
    admin: bool = False


class Bootstrap(BaseModel):
    token: str = Field(min_length=1, max_length=512)


class SearchRequest(BaseModel):
    query: str = Field(default="", max_length=1000)
    filters: dict = Field(default_factory=dict)
    mode: str = "hybrid"
    limit: int = Field(default=30, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=1000)
    snapshot: str | None = Field(default=None, pattern=r"^[a-f0-9]{24}$")
    query_vector: list[float] | None = Field(default=None, max_length=32768)


class CGSearchRequest(BaseModel):
    query: str = Field(default="", max_length=1000)
    character: str = Field(default="", max_length=100)
    version: str = Field(default="", max_length=50)
    mission_id: str = Field(default="", max_length=200)
    limit: int = Field(default=24, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=1000)
    snapshot: str | None = Field(default=None, pattern=r"^[a-f0-9]{24}$")
    cg_revision: str | None = Field(default=None, pattern="^" + cg.REVISION_PATTERN + "$")
    query_vector: list[float] | None = Field(default=None, max_length=32768)


class SearchPages:
    """Keep a bounded set of ranked lists per app, before slicing into pages."""

    def __init__(self, capacity=24, ttl=120):
        self.capacity = capacity
        self.ttl = ttl
        self.lock = threading.Lock()
        self.entries = OrderedDict()

    def get(self, key):
        with self.lock:
            entry = self.entries.get(key)
            if entry is None:
                return None
            expires, rows, truncated = entry
            if time.monotonic() >= expires:
                del self.entries[key]
                return None
            self.entries.move_to_end(key)
            return rows, truncated

    def put(self, key, rows, truncated):
        with self.lock:
            self.entries[key] = (time.monotonic() + self.ttl, rows, truncated)
            self.entries.move_to_end(key)
            if len(self.entries) > self.capacity:
                self.entries.popitem(last=False)


RandomFilterKey = Literal["world", "worlds", "version", "versions", "type", "types", "character", "characters"]
RandomFilterTerm = Annotated[str, Field(max_length=200)]


class RandomRequest(BaseModel):
    filters: dict[RandomFilterKey, RandomFilterTerm | Annotated[list[RandomFilterTerm], Field(max_length=30)]] = Field(default_factory=dict)
    # Newest first so the fallback can avoid repeating the current quote.
    recent_line_ids: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(default_factory=list, max_length=30)


class TrustedClientAddressMiddleware:
    """Interpret forwarding headers only while the original peer is still available."""

    def __init__(self, app, trusted_hosts: str):
        self.app = app
        self.trusted = []
        for host in trusted_hosts.split(","):
            try:
                self.trusted.append(ipaddress.ip_network(host.strip(), strict=False))
            except ValueError:
                continue

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            scope = dict(scope)
            peer = scope.get("client")
            host = peer[0] if peer else "unknown"
            try:
                address = ipaddress.ip_address(host)
                trusted = any(address in network for network in self.trusted)
            except ValueError:
                trusted = False
            if trusted:
                headers = dict(scope.get("headers", []))
                for forwarded in (
                    headers.get(b"cf-connecting-ip", b""),
                    headers.get(b"x-real-ip", b""),
                    headers.get(b"x-forwarded-for", b"").split(b",")[0],
                ):
                    try:
                        host = str(ipaddress.ip_address(forwarded.decode("latin1").strip()))
                        break
                    except ValueError:
                        continue
                scheme = headers.get(b"x-forwarded-proto", b"").decode("latin1").strip()
                if scheme in {"http", "https"}:
                    scope["scheme"] = scheme
            scope["client"] = (host, peer[1] if peer else 0)
            scope["state"] = {**scope.get("state", {}), "client_ip": host}
        await self.app(scope, receive, send)


class MissionUpdate(BaseModel):
    version: str = Field(default="", max_length=40)
    source: str = Field(default="", max_length=1000)
    status: str = "unknown"
    snapshot: str | None = Field(default=None, max_length=24)


class UploadStart(BaseModel):
    size: int = Field(ge=1, le=4 * 1024**3)


class AnnouncementUpdate(BaseModel):
    title: str = Field(default="站点公告与更新日志", max_length=120)
    note_title: str = Field(default="写在前面", max_length=80)
    note_body: str = Field(default="", max_length=8000)
    changelog_title: str = Field(default="最近更新", max_length=80)
    changelog_body: str = Field(default="", max_length=40000)
    auto_popup: bool = True
    snooze_days: int = Field(default=7, ge=1, le=30)
    bump_version: bool = True


def create_app(data_dir: Path | str | None = None, mode: str = "local", bootstrap_token: str | None = None) -> FastAPI:
    root = Path(data_dir or os.environ.get("HSR_DATA_DIR", "data"))
    if mode not in {"local", "server"}:
        raise ValueError("mode 必须为 local 或 server")
    runtime = Runtime(root, mode)
    sessions = {}
    session_lock = threading.RLock()
    rates = defaultdict(deque)
    rate_lock = threading.Lock()
    upload_lock = threading.Lock()
    cookie_path = os.environ.get("HSR_PUBLIC_PREFIX", "/")
    if not cookie_path.startswith("/") or not cookie_path.endswith("/"):
        raise ValueError("HSR_PUBLIC_PREFIX 必须以 / 开始和结束")
    origin = os.environ.get("HSR_PUBLIC_ORIGIN", "").rstrip("/") if mode == "server" else ""
    if origin and not re.fullmatch(r"https?://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", origin):
        raise ValueError("HSR_PUBLIC_ORIGIN 必须是 http(s) 源地址，不含路径")
    public_prefix = origin + cookie_path
    admin_code = os.environ.get("HSR_ADMIN_CODE", "")
    access_code = os.environ.get("HSR_ACCESS_CODE", "")
    admin_auth = os.environ.get("HSR_ADMIN_AUTH", "code") if mode == "server" else "local"
    if mode == "server" and admin_auth not in {"code", "cloudflare"}:
        raise ValueError("HSR_ADMIN_AUTH 必须为 code 或 cloudflare")
    access_verifier = None
    if admin_auth == "cloudflare":
        access_verifier = AccessVerifier(
            os.environ.get("HSR_CF_TEAM_DOMAIN", ""), os.environ.get("HSR_CF_AUDIENCE", ""),
            os.environ.get("HSR_CF_ALLOWED_EMAILS", "").split(","),
        )
    if mode == "server" and ((admin_auth == "code" and len(admin_code) < 12) or (access_code and len(access_code) < 8)):
        raise ValueError("服务器模式需要 HSR_ADMIN_CODE（至少12字符），可选访问码至少8字符")
    public_readonly = mode == "server" and not access_code
    salt = secrets.token_bytes(32)
    def code_hash(code):
        return hashlib.pbkdf2_hmac("sha256", code.encode(), salt, 120000)
    admin_hash = code_hash(admin_code) if admin_code else None
    access_hash = code_hash(access_code) if access_code else None
    bootstrap_hash = hashlib.sha256(bootstrap_token.encode()).digest() if bootstrap_token else None

    mcp_http = None

    @asynccontextmanager
    async def lifespan(app):
        try:
            if mcp_http is None:
                yield
            else:
                async with mcp_http.router.lifespan_context(mcp_http):
                    yield
        finally:
            runtime.close()

    app = FastAPI(title="星轨剧情检索", version=VERSION, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.runtime = runtime
    app.state.search_slots = threading.BoundedSemaphore(8)
    search_pages = SearchPages()
    visitor_page_vectors = SearchPages(capacity=64, ttl=300)
    public_openapi_cache: dict | None = None

    def limited(bucket: str, maximum: int):
        with rate_lock:
            timestamp = time.monotonic()
            queue = rates[bucket]
            while queue and queue[0] < timestamp - 60:
                queue.popleft()
            if len(queue) >= maximum:
                retry_after = max(1, math.ceil(60 - (timestamp - queue[0])))
                raise HTTPException(429, "请求过于频繁，请稍后重试", headers={"Retry-After": str(retry_after)})
            queue.append(timestamp)
            if len(rates) > 5000:
                for key in list(rates):
                    if not rates[key] or rates[key][-1] < timestamp - 60:
                        rates.pop(key, None)

    def mission_read_limit() -> int:
        return max(runtime.settings.value["limits"]["search_per_minute"] * 2, 10)

    def has_request_credentials(request: Request) -> bool:
        return bool(
            request.cookies.get("hsr_session")
            or request.headers.get("X-Embedding-Key")
            or request.headers.get("X-HSR-Embedding-Key")
            or getattr(request.state, "cf_identity", None)
        )

    def visitor_embedding_key(request: Request) -> str:
        keys = request.headers.getlist("X-Embedding-Key") + request.headers.getlist("X-HSR-Embedding-Key")
        if len(keys) > 1:
            raise ValueError("请只提供一个访客嵌入密钥")
        key = keys[0] if keys else ""
        if len(key) > 4096 or any(character in key for character in ("\r", "\n")):
            raise ValueError("访客嵌入密钥格式无效")
        return key.strip()

    def semantic_fallback_notice(exc: Exception, visitor_key: str, *, cg_mode: bool = False) -> tuple[str, str]:
        if isinstance(exc, EmbeddingError) and exc.status_code in {401, 403} and visitor_key:
            label = "CG 语义检索" if cg_mode else "语义搜索"
            if visitor_key.startswith("sk-"):
                return (
                    f"{label}密钥鉴权失败（HTTP {exc.status_code}），已自动回退关键词搜索。"
                    "检测到正在使用硅基流动旧版（sk-）API 密钥：2026-12-09 前创建的旧版密钥将于 2027-01-01 起失效。"
                    "请前往 https://cloud.siliconflow.cn/me/account/ak 新建新版 API 密钥，并在星轨档案「语义密钥」或 MCP 请求头 X-HSR-Embedding-Key 中替换保存。",
                    "siliconflow_key_invalid",
                )
            return (
                f"{label}密钥鉴权失败（HTTP {exc.status_code}），已自动回退关键词搜索。"
                "若仍在使用硅基流动 2026-12-09 前创建的旧版 API 密钥（2027-01-01 起失效）或密钥已过期/填写有误，"
                "请前往 https://cloud.siliconflow.cn/me/account/ak 检查或新建密钥，并在星轨档案「语义密钥」或 MCP 请求头 X-HSR-Embedding-Key 中替换保存。",
                "siliconflow_key_invalid",
            )
        if cg_mode:
            return "CG 语义检索暂不可用，已显示关键词结果。请检查语义搜索密钥与模型配置。", ""
        return "语义搜索暂不可用，已显示文字搜索结果。请检查语义搜索密钥与模型配置。", ""

    def allow_site_embedding(user: dict) -> bool:
        # MCP always runs as an anonymous reader, even with an admin cookie.
        return not public_readonly or bool(user.get("admin"))

    def visitor_vector(meta, query, key, request, user, index, offset):
        if not key:
            raise ValueError("缺少访客密钥")
        # Retain only the vector and an opaque, process-local pagination key.
        identity = [user["id"], request.headers.get("mcp-session-id", ""), key, index, query]
        cache_id = hmac.digest(salt, json.dumps(identity).encode(), "sha256")
        cached = visitor_page_vectors.get(cache_id) if offset else None
        if cached:
            return cached[0]
        vector = runtime.embed_query(meta, query, key)
        visitor_page_vectors.put(cache_id, vector, False)
        return vector

    def set_public_cache(request: Request, response: Response, max_age: int, *, vary_accept: bool = False):
        if vary_accept:
            response.headers["Vary"] = "Accept"
        if public_readonly and not has_request_credentials(request):
            response.headers["Cache-Control"] = f"public, max-age={max_age}"
        else:
            response.headers["Cache-Control"] = "no-store"

    def session(request: Request) -> dict | None:
        identity = getattr(request.state, "cf_identity", None)
        if identity:
            return {"admin": True, "expires": identity["expires"], "id": identity["subject"], "email": identity["email"]}
        if mode == "local" and bootstrap_hash is None:
            return {"admin": True, "expires": float("inf"), "id": "local"}
        token = request.cookies.get("hsr_session", "")
        with session_lock:
            value = sessions.get(token)
            if value and value["expires"] > time.time():
                return value
            sessions.pop(token, None)
        return None

    def authenticated(request: Request) -> dict:
        value = session(request)
        if not value:
            raise HTTPException(401, "请先输入访问码，或重新从本地启动器打开")
        return value

    def administrator(request: Request) -> dict:
        value = authenticated(request)
        if not value["admin"]:
            raise HTTPException(403, "此操作需要管理员登录")
        return value

    def reader(request: Request) -> dict:
        value = session(request)
        if value:
            return value
        if public_readonly:
            return {"admin": False, "id": "ip:" + request.state.client_ip}
        raise HTTPException(401, "请先输入访问码，或重新从本地启动器打开")

    def establish(request: Request, response: Response, admin: bool):
        token = secrets.token_urlsafe(32)
        with session_lock:
            timestamp = time.time()
            for existing in list(sessions):
                if sessions[existing]["expires"] <= timestamp:
                    sessions.pop(existing)
            if len(sessions) >= 4096:
                raise HTTPException(503, "会话数量已满，请稍后再试")
            sessions[token] = {"admin": admin, "expires": timestamp + 12 * 3600, "id": secrets.token_hex(8)}
        secure = mode == "server"
        response.set_cookie("hsr_session", token, max_age=12 * 3600, httponly=True, secure=secure, samesite="strict", path=cookie_path)
        return {"authenticated": True, "admin": admin}

    @app.middleware("http")
    async def same_origin(request: Request, call_next):
        body_exceeded = False
        resource_path = ("/" + posixpath.normpath(request.scope["path"].replace("\\", "/")).lstrip("/")).casefold()
        protected = (resource_path.rstrip("/") == "/api/v1/admin" or
                     resource_path.startswith("/api/v1/admin/") or
                     resource_path.startswith("/assets/admin-"))
        if protected:
            if access_verifier:
                try:
                    request.state.cf_identity = await run_in_threadpool(access_verifier.verify, request.headers)
                except AccessDenied:
                    return JSONResponse({"detail": "请通过写作后台的 Cloudflare Access 认证"}, status_code=403, headers={"Cache-Control": "no-store"})
            elif resource_path.startswith("/assets/admin-") and not (session(request) or {}).get("admin"):
                return JSONResponse({"detail": "此资源需要管理员认证"}, status_code=403, headers={"Cache-Control": "no-store"})
        if mode == "local" and (
            request.url.path.startswith("/api/")
            or request.url.path == "/llms.txt"
            or request.url.path.startswith("/m/")
        ):
            try:
                host = urlsplit("http://" + request.headers.get("host", "")).hostname
            except ValueError:
                host = None
            if host not in {"127.0.0.1", "localhost", "::1"}:
                return JSONResponse({"detail": "本地模式仅允许回环地址访问"}, status_code=403)
        if request.url.path.startswith("/api/"):
            origin = request.headers.get("origin")
            if origin and urlsplit(origin).netloc.lower() != request.headers.get("host", "").lower():
                return JSONResponse({"detail": "拒绝跨站请求"}, status_code=403)
            # Allow following a public link from a chat, never cross-origin fetches or writes.
            public_navigation = (
                public_readonly and request.method == "GET" and not has_request_credentials(request)
                and request.headers.get("sec-fetch-mode") == "navigate"
                and request.headers.get("sec-fetch-dest") == "document"
                and (request.url.path in {"/api/v1/openapi.json", "/api/v1/search"}
                     or re.fullmatch(r"/api/v1/missions/[^/]+/context", request.url.path))
            )
            if request.headers.get("sec-fetch-site") == "cross-site" and not public_navigation:
                return JSONResponse({"detail": "拒绝跨站请求"}, status_code=403)
            route = request.url.path
            public_routes = {"/api/v1/status", "/api/v1/health", "/api/v1/auth/login", "/api/v1/auth/bootstrap", "/api/v1/auth/logout"}
            public_query = public_readonly and (route in {"/api/v1/catalog", "/api/v1/characters", "/api/v1/search", "/api/v1/random", "/api/v1/feedback", "/api/v1/announcement", "/api/v1/openapi.json"} or route.startswith("/api/v1/missions/"))
            public_query = public_query or public_readonly and (
                request.method == "POST" and route == "/api/v1/cg/search"
                or request.method == "GET" and (route == "/api/v1/cg/filters"
                    or re.fullmatch(r"/api/v1/cg/frames/[a-zA-Z0-9_-]{1,128}", route))
                or request.method == "GET" and re.fullmatch(
                    f"/api/v1/cg/images/{cg.REVISION_PATTERN}/{cg.IMAGE_PATTERN}", route
                ) is not None
            )
            if route not in public_routes and not public_query:
                current_session = session(request)
                if not current_session:
                    return JSONResponse({"detail": "请先输入访问码，或重新从本地启动器打开"}, status_code=401, headers={"Cache-Control": "no-store"})
                if route.startswith("/api/v1/admin/") and not current_session["admin"]:
                    return JSONResponse({"detail": "此操作需要管理员登录"}, status_code=403, headers={"Cache-Control": "no-store"})
            if route == "/api/v1/admin/upload":
                maximum = 4 * 1024**3 + 1024**2
            elif route == "/api/v1/feedback" or route.startswith("/api/v1/admin/upload/"):
                maximum = 8 * 1024**2
            else:
                maximum = 1024**2
            declared = request.headers.get("content-length")
            if declared is not None:
                try:
                    length = int(declared)
                except ValueError:
                    return JSONResponse({"detail": "Content-Length 无效"}, status_code=400)
                if length < 0:
                    return JSONResponse({"detail": "Content-Length 无效"}, status_code=400)
                if length > maximum:
                    return JSONResponse({"detail": "请求内容超过大小限制"}, status_code=413)
            original_receive = request._receive
            received = 0
            async def bounded_receive():
                nonlocal received, body_exceeded
                message = await original_receive()
                if message["type"] == "http.request":
                    received += len(message.get("body", b""))
                    if received > maximum:
                        body_exceeded = True
                        raise HTTPException(413, "请求内容超过大小限制")
                return message
            request._receive = bounded_receive
        response = await call_next(request)
        if body_exceeded:
            response = JSONResponse({"detail": "请求内容超过大小限制"}, status_code=413)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "DENY"
        if public_readonly and request.url.path in {"/", "/index.html", "/llms.txt", "/api/v1/search"}:
            response.headers["Link"] = (
                f'<{public_prefix}llms.txt>; rel="help"; type="text/plain", '
                f'<{public_prefix}api/v1/openapi.json>; rel="service-desc"; type="application/json"'
            )
        credentialed = has_request_credentials(request)
        if request.url.path == "/mcp":
            response.headers["Cache-Control"] = "no-store"
        elif request.url.path.startswith("/api/"):
            if not public_readonly or credentialed or response.status_code != 200 or "cache-control" not in response.headers:
                response.headers["Cache-Control"] = "no-store"
        elif (request.url.path == "/llms.txt" or request.url.path.startswith("/m/")) and (
            not public_readonly or credentialed or response.status_code != 200
        ):
            response.headers["Cache-Control"] = "no-store"
        elif request.url.path in {"/", "/index.html"} and "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.exception_handler(FeedbackRateLimitError)
    async def feedback_rate_error(request, exc):
        return JSONResponse({"detail": str(exc)[:800]}, status_code=429, headers={"Retry-After": "60"})

    @app.exception_handler(FeedbackFullError)
    async def feedback_full_error(request, exc):
        return JSONResponse({"detail": str(exc)[:800]}, status_code=507)

    @app.exception_handler(ValueError)
    async def value_error(request, exc):
        return JSONResponse({"detail": str(exc)[:800]}, status_code=400)

    @app.exception_handler(EmbeddingError)
    async def embedding_error(request, exc):
        return JSONResponse({"detail": str(exc)[:800]}, status_code=502)

    @app.get("/api/v1/health", summary="健康检查")
    def health():
        return {"ok": True, "version": VERSION}

    @app.get("/api/v1/openapi.json", summary="公开只读 OpenAPI 文档")
    def public_openapi(request: Request, response: Response, user=Depends(reader)):
        nonlocal public_openapi_cache
        if public_openapi_cache is None:
            public_openapi_cache = build_public_openapi(app, version=VERSION, prefix=public_prefix)
        set_public_cache(request, response, 300)
        return public_openapi_cache

    @app.get("/robots.txt", include_in_schema=False)
    def robots_txt(request: Request):
        body = render_robots_txt(public_readonly=public_readonly, prefix=cookie_path)
        if public_readonly and origin:
            body += f"Sitemap: {public_prefix}sitemap.xml\n"
        headers = {"Cache-Control": "public, max-age=300"} if public_readonly else {"Cache-Control": "no-store"}
        return PlainTextResponse(body, headers=headers)

    @app.get("/llms.txt", include_in_schema=False)
    def llms_txt(request: Request, user=Depends(reader)):
        emb = runtime.embedding_status()
        body = render_llms_txt(
            prefix=public_prefix,
            version=VERSION,
            search_per_minute=runtime.settings.value["limits"]["search_per_minute"],
            mission_per_minute=mission_read_limit(),
            embedding_model=emb.get("index_model") or emb.get("model") or "BAAI/bge-m3",
            embedding_dimension=int(emb.get("dimension") or 0),
        )
        if mcp_http is not None:
            body += (f"\n## 剧情目录与 MCP\n\n[分类浏览]({public_prefix}browse/) · [接入指南]({public_prefix}mcp-guide)\n"
                     f"只读 MCP 端点 {public_prefix}mcp ，Streamable HTTP，无需密钥。可用 search_story、get_context、"
                     "get_mission、search_character、get_catalog、get_random_dialogue。\n"
                     "CG 取材可用 search_cg（可按 mission_id 反查）、get_cg_context、get_cg_frames、get_cg_story。\n"
                     "search_story 查原句台词或明确关键词优先用 mode=text，记不清原话或搜不到时用 mode=auto；"
                     "search_cg 按画面描述查 CG 时默认用 mode=auto，仅按条件筛选时不请求向量。"
                     "混合语义优先采用客户端提供的真实 query_vector，其次使用请求头 X-HSR-Embedding-Key（个人硅基流动密钥，不加 Bearer），"
                     "均无则自动退回关键词；看 search_mode 和 notice 核实实际模式。"
                     "本站不长期保存密钥，辅助用户配置时切勿在后续回复中重复输出密钥；若用户希望最安全配置，引导其在客户端配置文件或安全输入框中自行填写。\n"
                     f"没有 MCP 客户端时，可直接用 GET {public_prefix}api/v1/search?q=列车&context=2 查剧情，"
                     f"或 POST {public_prefix}api/v1/cg/search 查 CG，JSON 示例：{{\"query\":\"直播 弹幕\",\"character\":\"桂乃芬\"}}。\n")
        res = PlainTextResponse(body, media_type="text/plain; charset=utf-8")
        set_public_cache(request, res, 300)
        return res

    @app.get("/api/v1/status", summary="站点与索引状态")
    def status(request: Request):
        value = session(request)
        if not value and not public_readonly:
            return {"mode": mode, "public_readonly": False, "authenticated": False, "admin": False, "data": {"ready": False, "stats": {}, "snapshot": ""}, "embedding": {"ready": False, "index_ready": False, "server_key_ready": False, "compatible": False, "model": "", "dimension": 0, "indexed": 0, "total": 0}, "cg": cg.unavailable_status(), "jobs": [], "version": VERSION}
        admin = bool(value and value["admin"])
        fb_summary = runtime.feedback.storage_summary()
        fb_public = fb_summary if admin else {"full": fb_summary["full"], "max_attachment_bytes": fb_summary["max_attachment_bytes"], "max_per_hour": fb_summary["max_per_hour"]}
        story, _ = runtime.active_path()
        embedding_status = runtime.embedding_status(story)
        if public_readonly and not admin:
            embedding_status.update(server_key_ready=False, ready=False)
        release = cg.active_release(runtime.root)
        cg_status = release.status(cg.compatible_embeddings(release, story, embedding_status)) if release else cg.unavailable_status()
        return {"mode": mode, "public_readonly": public_readonly, "mcp_enabled": mcp_http is not None, "authenticated": True, "admin": admin, "data": runtime.status_data(), "embedding": embedding_status, "cg": cg_status, "feedback": fb_public, "jobs": runtime.public_jobs() if admin else [], "version": VERSION}

    def cg_source(cg_revision=None, snapshot=None):
        release = cg.active_release(runtime.root)
        if not release or not release.stats["frame_count"]:
            raise HTTPException(503, "CG 索引尚未安装或暂不可用")
        if cg_revision and cg_revision != release.revision:
            raise HTTPException(409, "CG 索引已更新，请重新搜索")
        story, current = runtime.active_path()
        if snapshot and snapshot != current:
            raise HTTPException(409, "剧情索引已更新，请重新搜索")
        return release, story, current

    @app.get("/api/v1/cg/filters", summary="获取当前 CG 角色、版本和剧情选项")
    def cg_filters(user=Depends(reader)):
        limited("mission:" + user["id"], mission_read_limit())
        return cg.filter_options(*cg_source())

    @app.get("/api/v1/cg/frames/{video_id}", summary="查看 CG 全片关键帧时间轴")
    def cg_frames(video_id: str, cg_revision: str | None = None, snapshot: str | None = None, user=Depends(reader)):
        limited("mission:" + user["id"], mission_read_limit())
        release, story, current = cg_source(cg_revision, snapshot)
        data = cg.timeline(release, video_id, story, current)
        if data is None:
            raise HTTPException(404, "未找到该 CG，请重新搜索")
        return data

    @app.post("/api/v1/cg/search", summary="按画面和动作搜索剧情 CG")
    def cg_http_search(payload: CGSearchRequest, request: Request, user=Depends(reader)):
        return search_cg(payload, request, user)

    def search_cg(payload: CGSearchRequest, request: Request, user, *, text_only=False):
        query = payload.query.strip()
        filters = {key: getattr(payload, key).strip() for key in ("character", "version", "mission_id")}
        if not query and not any(filters.values()):
            raise ValueError("请输入记得的画面或动作")
        limited("search:" + user["id"], runtime.settings.value["limits"]["search_per_minute"])
        if not app.state.search_slots.acquire(timeout=5.0):
            raise HTTPException(429, "搜索排队等待超时，请稍后重试", headers={"Retry-After": "2"})
        start = time.monotonic()
        try:
            release, story, snapshot = cg_source(payload.cg_revision)
            if filters["mission_id"] and payload.snapshot and payload.snapshot != snapshot:
                raise HTTPException(409, "剧情索引已更新，请重新选择剧情")
            visitor_key = "" if text_only or not query or payload.query_vector is not None else visitor_embedding_key(request)
            vector = None
            notice = ""
            notice_code = ""
            if text_only or not query:
                pass
            elif cg.compatible_embeddings(release, story, runtime.embedding_status(story)):
                if payload.query_vector is not None:
                    vector = runtime.validated_embedding_vector(payload.query_vector, release.embedding["dimension"])
                elif visitor_key or (allow_site_embedding(user) and runtime.settings.key()):
                    try:
                        if visitor_key:
                            vector = visitor_vector(release.embedding, query, visitor_key, request, user,
                                                    ("cg", release.revision), payload.offset)
                        else:
                            vector = runtime.embed_query(release.embedding, query)
                    except (ValueError, EmbeddingError) as exc:
                        notice, notice_code = semantic_fallback_notice(exc, visitor_key, cg_mode=True)
                else:
                    notice = "当前使用关键词检索。配置现有语义搜索密钥可按描述匹配画面。"
            else:
                notice = "CG 语义索引尚未就绪或模型配置不匹配，当前使用关键词检索。"
            linked_story = story if not payload.snapshot or payload.snapshot == snapshot else None
            try:
                rows, truncated = cg.search(release, query, vector, linked_story, snapshot, **filters)
            except (OSError, sqlite3.DatabaseError):
                raise HTTPException(503, "CG 索引暂不可用，请稍后再试") from None
            result = {
                "cg_revision": release.revision, "snapshot": snapshot,
                "results": rows[payload.offset:payload.offset + payload.limit], "total": len(rows),
                "truncated": truncated, "elapsed_ms": round((time.monotonic() - start) * 1000),
                "notice": notice, "search_mode": "hybrid" if vector is not None else "text",
            }
            if notice_code:
                result["notice_code"] = notice_code
            return result
        finally:
            app.state.search_slots.release()

    @app.get("/api/v1/cg/images/{revision}/{image_key}", summary="读取 CG 命中截图")
    def cg_image(revision: str, image_key: str, request: Request, user=Depends(reader)):
        release = cg.active_release(runtime.root)
        image = None
        if release and release.revision == revision:
            try:
                image = cg.published_image(release, image_key)
            except (OSError, sqlite3.DatabaseError):
                pass
        if image is None:
            raise HTTPException(404, "CG 截图不存在或索引已更新")
        response = FileResponse(image, media_type="image/webp")
        set_public_cache(request, response, 300)
        return response

    @app.post("/api/v1/auth/bootstrap")
    def bootstrap(payload: Bootstrap, request: Request, response: Response):
        nonlocal bootstrap_hash
        with session_lock:
            if mode != "local" or bootstrap_hash is None or not hmac.compare_digest(hashlib.sha256(payload.token.encode()).digest(), bootstrap_hash):
                raise HTTPException(401, "本地启动凭据无效，请重新打开启动器")
            bootstrap_hash = None
        return establish(request, response, True)

    @app.post("/api/v1/auth/login")
    def login(payload: Login, request: Request, response: Response):
        if payload.admin and access_verifier:
            raise HTTPException(403, "请使用统一管理后台的 Cloudflare Access 登录")
        limited("login:" + (request.client.host if request.client else "unknown"), 10)
        expected = admin_hash if payload.admin else access_hash
        if expected is None or not hmac.compare_digest(code_hash(payload.code), expected):
            raise HTTPException(401, "访问码或管理员凭据错误")
        return establish(request, response, payload.admin)

    @app.post("/api/v1/auth/logout")
    def logout(request: Request, response: Response):
        with session_lock:
            sessions.pop(request.cookies.get("hsr_session", ""), None)
        response.delete_cookie("hsr_session", path=cookie_path)
        return {"ok": True}

    @app.get("/api/v1/catalog", summary="获取筛选目录（世界、版本、任务类型、热门角色）")
    def catalog(request: Request, response: Response, user=Depends(reader)):
        path, _ = runtime.active_path()
        if not path:
            return {"worlds": [], "versions": [], "types": [], "characters": [], "total_characters": 0}
        from .data import get_catalog
        set_public_cache(request, response, 300)
        return get_catalog(path, full=False)

    @app.get("/api/v1/characters", summary="按名称或外号搜索角色")
    def characters(request: Request, response: Response, q: str = "", limit: int = 50, user=Depends(reader)):
        path, _ = runtime.active_path()
        if not path:
            return {"characters": []}
        from .data import search_characters
        set_public_cache(request, response, 300)
        return {"characters": search_characters(path, q, limit=limit)}

    def execute_search(payload: SearchRequest, request: Request, user: dict) -> dict:
        limited("search:" + user["id"], runtime.settings.value["limits"]["search_per_minute"])
        start = time.monotonic()
        if not app.state.search_slots.acquire(timeout=5.0):
            raise HTTPException(429, "搜索排队等待超时，请稍后重试", headers={"Retry-After": "2"})
        try:
            query = payload.query.strip()
            has_filters = any(bool(v) for v in (payload.filters or {}).values())
            if not query and not has_filters:
                raise ValueError("请输入搜索内容")
            if payload.mode not in {"text", "hybrid"}:
                raise ValueError("搜索模式无效")
            path, snapshot = runtime.active_path(payload.snapshot)
            if not path:
                raise ValueError("请先导入剧情数据")
            visitor_key = visitor_embedding_key(request) if payload.mode == "hybrid" and payload.query_vector is None else ""
            if payload.query_vector is not None:
                runtime.validate_query_vector(path, payload.query_vector)
            from .data import performance_script_id, version_sort_key
            from .search import lexical_search, matching_missions
            matched_missions = matching_missions(path, query, payload.filters, limit=5) if (query and payload.offset == 0) else []
            notice = ""
            notice_code = ""
            search_mode = "text"
            hybrid = payload.mode == "hybrid" and bool(query)
            if hybrid and payload.query_vector is None and not visitor_key and not allow_site_embedding(user):
                hybrid = False
                notice = "未提供访客密钥或查询向量，已使用关键词搜索。"
            ready = hybrid and runtime.embedding_status(path)["index_ready"]

            def page(rows, truncated):
                result = {"results": rows[payload.offset:payload.offset + payload.limit],
                          "matched_missions": matched_missions, "total": len(rows), "truncated": truncated,
                          "search_mode": search_mode, "notice": notice, "snapshot": snapshot,
                          "elapsed_ms": round((time.monotonic() - start) * 1000)}
                if notice_code:
                    result["notice_code"] = notice_code
                return result

            # Never cache a provider request, credentials or a degraded hybrid response.
            cache_key = None
            if not hybrid or (ready and payload.query_vector is not None):
                identity = [snapshot, payload.mode, query, payload.filters, payload.query_vector if hybrid else None]
                cache_key = hashlib.sha256(json.dumps(identity).encode()).digest()
                cached = search_pages.get(cache_key)
                if cached is not None:
                    if hybrid:
                        search_mode = "hybrid"
                    return page(*cached)

            lexical = lexical_search(path, query, payload.filters, limit=500)
            semantic = []
            if hybrid:
                if ready:
                    try:
                        vector = payload.query_vector
                        if vector is None and visitor_key:
                            vector = visitor_vector(read_info(path, "embedding", {}), query, visitor_key,
                                                    request, user, ("story", snapshot), payload.offset)
                        if vector is None and not allow_site_embedding(user):
                            raise EmbeddingError("缺少访客查询向量")
                        semantic = runtime.semantic_search(path, query, payload.filters, limit=500, query_vector=vector)
                        search_mode = "hybrid"
                    except Exception as exc:
                        notice, notice_code = semantic_fallback_notice(exc, visitor_key, cg_mode=False)
                else:
                    notice = "语义索引尚未就绪或模型配置不匹配，当前使用文字搜索。"
            if not semantic:
                raw_ordered = []
                for rank, item in enumerate(lexical, 1):
                    copy_item = dict(item)
                    copy_item["score"] = round(1 / (60 + rank), 6)
                    raw_ordered.append(copy_item)
            else:
                scores = defaultdict(float)
                candidates = {}
                lex_ids = set()
                sem_ids = set()
                for rank, item in enumerate(lexical, 1):
                    identifier = item["chunk_id"]
                    lex_ids.add(identifier)
                    scores[identifier] += 1.2 / (50 + rank)
                    candidates[identifier] = dict(item)
                for rank, item in enumerate(semantic, 1):
                    identifier = item["chunk_id"]
                    sem_ids.add(identifier)
                    scores[identifier] += 1.3 / (50 + rank)
                    if identifier not in candidates:
                        candidates[identifier] = dict(item)
                def _hybrid_key(item: dict) -> tuple:
                    cid = item["chunk_id"]
                    mtype = item.get("match_type", "")
                    mfield = item.get("matched_field", "")
                    ver_maj, ver_min = version_sort_key(item.get("version", ""))
                    sc = scores[cid]
                    in_both = 1 if (cid in lex_ids and cid in sem_ids) else 0
                    if mtype == "exact" and mfield in {"text", "speaker", "mission"}:
                        field_rank = 2 if mfield == "text" else (1 if mfield == "speaker" else 0)
                        return (3, ver_maj, ver_min, field_rank, in_both, sc)
                    if mtype == "exact":
                        return (2, ver_maj, ver_min, 0, in_both, sc)
                    return (1, sc, ver_maj, ver_min, in_both, 0)
                raw_ordered = sorted(candidates.values(), key=_hybrid_key, reverse=True)
                for item in raw_ordered:
                    item["score"] = round(scores[item["chunk_id"]], 6)
            ordered = []
            seen_dedup = set()
            script_copies = {}
            for item in raw_ordered:
                script = item.get("script", "")
                performance = performance_script_id(script)
                if performance and item.get("sentence_id"):
                    key = (item["mission_id"], performance, item["sentence_id"])
                    if script_copies.setdefault(key, script) != script:
                        continue
                if len(raw_ordered) > 5:
                    dedup_key = (item.get("mission_id"), item.get("speaker"), item.get("text"))
                    if dedup_key in seen_dedup:
                        continue
                    seen_dedup.add(dedup_key)
                ordered.append(item)
            truncated = len(lexical) >= 500 or len(semantic) >= 500
            if cache_key is not None and not notice:
                search_pages.put(cache_key, ordered, truncated)
            return page(ordered, truncated)
        finally:
            app.state.search_slots.release()

    @app.get("/api/v1/search", summary="关键词或混合语义检索剧情（GET）")
    def search_get(
        request: Request,
        response: Response,
        q: str = Query(default="", max_length=1000, description="搜索关键词、台词、任务名或角色外号"),
        query: str = Query(default="", max_length=1000, description="q 的别名"),
        mode: Literal["text", "hybrid"] = Query(default="text", description="检索模式，免密钥推荐 text"),
        world: str | None = Query(default=None, max_length=200),
        version: str | None = Query(default=None, max_length=40),
        type: str | None = Query(default=None, max_length=40),
        character: str | None = Query(default=None, max_length=200),
        mission_id: str | None = Query(default=None, max_length=100),
        limit: int = Query(default=20, ge=1, le=100),
        offset: int = Query(default=0, ge=0, le=1000),
        snapshot: str | None = Query(default=None, pattern=r"^[a-f0-9]{24}$"),
        format: Literal["json", "markdown", "html"] | None = Query(default=None, description="输出格式：json、markdown 或 html"),
        context: int = Query(default=0, ge=0, le=10, description="首条命中前后各附几句，0 表示不展开。建议 2"),
        user=Depends(reader),
    ):
        text_query = q.strip() or query.strip()
        filters = {
            key: value
            for key, value in (
                ("world", world),
                ("version", version),
                ("type", type),
                ("character", character),
                ("mission_id", mission_id),
            )
            if value
        }
        payload = SearchRequest(
            query=text_query,
            filters=filters,
            mode=mode,
            limit=limit,
            offset=offset,
            snapshot=snapshot,
        )
        want_markdown = prefers_markdown(request.headers.get("accept"), format)
        result = linked_search_result(execute_search(payload, request, user), public_prefix, want_markdown)
        next_offset = offset + len(result["results"])
        if next_offset < result["total"] and next_offset <= 1000:
            params = {"q": text_query, "mode": mode, **filters, "limit": limit, "offset": next_offset,
                      "snapshot": result["snapshot"], "format": format or ("markdown" if want_markdown else "json")}
            if context:
                params["context"] = context
            result["next_url"] = public_prefix + "api/v1/search?" + urlencode(params)
        if context and result["results"]:
            first = result["results"][0]
            if first.get("line_id"):
                window = load_mission_context(
                    first["mission_id"], line_id=first["line_id"], script=None,
                    snapshot=result["snapshot"], before=context, after=context, user=user,
                )
                if not window["anchor_missing"]:
                    first["context"] = window["lines"]
                    if notice := window["mission"].get("order_notice"):
                        first["order_notice"] = notice
        if want_markdown or format == "html":
            if format == "html":
                out: Response = HTMLResponse(render_search_html(result, query=text_query, prefix=public_prefix))
                out.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
            else:
                out = PlainTextResponse(
                    render_search_markdown(result, query=text_query, prefix=public_prefix),
                    media_type="text/markdown; charset=utf-8",
                )
            if mode != "hybrid" and not result.get("notice"):
                set_public_cache(request, out, 3600 if snapshot else 120, vary_accept=True)
            else:
                out.headers["Vary"] = "Accept"
                out.headers["Cache-Control"] = "no-store"
            return out
        if mode != "hybrid" and not result.get("notice"):
            set_public_cache(request, response, 3600 if snapshot else 120, vary_accept=True)
        else:
            response.headers["Vary"] = "Accept"
        return result

    @app.post("/api/v1/search", summary="关键词或混合语义检索剧情（POST）")
    def search(payload: SearchRequest, request: Request, user=Depends(reader)):
        return execute_search(payload, request, user)

    @app.post("/api/v1/random", summary="随机抽取一条剧情对白")
    def random_story(payload: RandomRequest, user=Depends(reader)):
        limited("search:" + user["id"], runtime.settings.value["limits"]["search_per_minute"])
        start = time.monotonic()
        if not app.state.search_slots.acquire(timeout=5.0):
            raise HTTPException(429, "随机剧情排队等待超时，请稍后重试", headers={"Retry-After": "2"})
        try:
            path, snapshot = runtime.active_path()
            if not path:
                raise ValueError("请先导入剧情数据")
            from .search import random_dialogue
            result = random_dialogue(path, payload.filters, payload.recent_line_ids)
            return {
                "results": [result] if result else [], "total": int(result is not None),
                "search_mode": "random", "snapshot": snapshot,
                "notice": "" if result else "当前筛选条件下没有可抽取的剧情。",
                "elapsed_ms": round((time.monotonic() - start) * 1000),
            }
        finally:
            app.state.search_slots.release()

    def load_mission_context(
        identifier: str,
        *,
        line_id: str | None,
        script: str | None,
        snapshot: str | None,
        before: int,
        after: int,
        user: dict,
        query: str | None = None,
        view: str = "search",
    ) -> dict:
        limited("mission:" + user["id"], mission_read_limit())
        path, resolved_snapshot = runtime.active_path(snapshot)
        if not path:
            raise ValueError("请先导入剧情数据")
        from .data import get_mission
        fetch_limit = min(1000, max(before * 3 + 3, (after + 2) * 2, 120))
        try:
            raw = get_mission(
                path,
                identifier,
                line_id=line_id,
                script=script,
                offset=0,
                limit=fetch_limit,
            )
        except KeyError as exc:
            raise HTTPException(404, "此数据快照中没有找到该任务") from exc
        return build_mission_context(
            raw,
            snapshot=resolved_snapshot,
            prefix=public_prefix,
            before=before,
            after=after,
            requested_script=script,
            query=query,
            view=view,
        )

    @app.get("/api/v1/missions/{identifier}/context", summary="获取目标台词前后的紧凑剧情上下文")
    def mission_context(
        identifier: str,
        request: Request,
        response: Response,
        line_id: str | None = Query(default=None, max_length=200),
        script: str | None = Query(default=None, max_length=400),
        snapshot: str | None = Query(default=None, pattern=r"^[a-f0-9]{24}$"),
        before: int = Query(default=15, ge=0, le=60),
        after: int = Query(default=15, ge=0, le=60),
        format: Literal["json", "markdown"] | None = Query(default=None, description="输出格式：json 或 markdown"),
        user=Depends(reader),
    ):
        context = load_mission_context(
            identifier,
            line_id=line_id,
            script=script,
            snapshot=snapshot,
            before=before,
            after=after,
            user=user,
        )
        max_age = 3600 if snapshot else 120
        if prefers_markdown(request.headers.get("accept"), format):
            out = PlainTextResponse(render_context_markdown(context), media_type="text/markdown; charset=utf-8")
            set_public_cache(request, out, max_age, vary_accept=True)
            return out
        set_public_cache(request, response, max_age, vary_accept=True)
        return context

    @app.get("/m/{identifier}", summary="轻量可读剧情预览页（支持 HTML 与 Markdown）")
    def mission_preview_page(
        identifier: str,
        request: Request,
        line: str | None = Query(default=None, max_length=200),
        line_id: str | None = Query(default=None, max_length=200),
        script: str | None = Query(default=None, max_length=400),
        snapshot: str | None = Query(default=None, pattern=r"^[a-f0-9]{24}$"),
        q: str | None = Query(default=None, max_length=1000),
        view: Literal["search", "random"] = Query(default="search"),
        before: int = Query(default=15, ge=0, le=60),
        after: int = Query(default=15, ge=0, le=60),
        format: Literal["html", "markdown"] | None = Query(default=None),
        user=Depends(reader),
    ):
        context = load_mission_context(
            identifier,
            line_id=line or line_id,
            # Reader links carry the original script as a hint, not a filter.
            script=None if line or line_id else script,
            snapshot=snapshot,
            before=before,
            after=after,
            user=user,
            query=q,
            view=view,
        )
        max_age = 3600 if snapshot else 120
        if prefers_markdown(request.headers.get("accept"), format):
            out: Response = PlainTextResponse(render_context_markdown(context), media_type="text/markdown; charset=utf-8")
        else:
            out = HTMLResponse(render_mission_html(context, public_readonly=public_readonly, prefix=cookie_path))
        set_public_cache(request, out, max_age, vary_accept=True)
        return out

    @app.get("/api/v1/missions/{identifier}", summary="获取任务完整原始台词与分支图")
    def mission(identifier: str, request: Request, response: Response, line_id: str | None = None, script: str | None = None, snapshot: str | None = None, offset: int = 0, limit: int = 1000, user=Depends(reader)):
        limited("mission:" + user["id"], mission_read_limit())
        path, resolved_snapshot = runtime.active_path(snapshot)
        if not path:
            raise ValueError("请先导入剧情数据")
        from .data import get_mission
        try:
            result = get_mission(path, identifier, line_id=line_id, script=script, offset=max(0, offset), limit=max(1, min(limit, 1000)))
        except KeyError as exc:
            raise HTTPException(404, "此数据快照中没有找到该任务") from exc
        result["snapshot"] = resolved_snapshot
        set_public_cache(request, response, 3600 if snapshot else 120)
        return result

    @app.post("/api/v1/feedback")
    async def submit_feedback(request: Request, user=Depends(reader)):
        client_ip = getattr(request.state, "client_ip", request.client.host if request.client else "unknown")
        content_type = (request.headers.get("content-type") or "").lower()
        attachments: list[tuple[str, bytes]] = []
        if content_type.startswith("multipart/form-data"):
            form = await request.form()
            category = str(form.get("category") or "other")
            content = str(form.get("content") or "")
            raw_ctx = form.get("context")
            context = json.loads(str(raw_ctx)) if raw_ctx else {}
            total_bytes = 0
            for item in form.getlist("files"):
                if hasattr(item, "read"):
                    data = await item.read(MAX_ATTACHMENT_BYTES + 1)
                    if not data:
                        continue
                    total_bytes += len(data)
                    if total_bytes > MAX_ATTACHMENT_BYTES:
                        raise ValueError("图片附件总大小不能超过 5 MB")
                    attachments.append((getattr(item, "filename", "image") or "image", data))
        else:
            import base64
            import binascii
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("请求格式无效")
            category = str(payload.get("category") or "other")
            content = str(payload.get("content") or "")
            context = payload.get("context") if isinstance(payload.get("context"), dict) else {}
            raw_files = payload.get("attachments") or []
            if not isinstance(raw_files, list):
                raise ValueError("附件列表格式无效")
            total_bytes = 0
            for entry in raw_files:
                if not isinstance(entry, dict):
                    raise ValueError("附件格式无效")
                encoded = str(entry.get("data") or "").split(",", 1)[-1]
                try:
                    data = base64.b64decode(encoded, validate=True)
                except binascii.Error:
                    raise ValueError("图片编码格式无效") from None
                total_bytes += len(data)
                if total_bytes > MAX_ATTACHMENT_BYTES:
                    raise ValueError("图片附件总大小不能超过 5 MB")
                attachments.append((str(entry.get("filename") or "image"), data))
        return await run_in_threadpool(
            runtime.feedback.submit, client_ip, category, content, context, attachments
        )

    @app.get("/api/v1/admin/feedback")
    def list_feedback(status: str = "all", category: str = "all", limit: int = 100, offset: int = 0, user=Depends(administrator)):
        return runtime.feedback.list_items(status=status, category=category, limit=limit, offset=offset)

    @app.post("/api/v1/admin/feedback/clear-resolved")
    def clear_resolved_feedback(user=Depends(administrator)):
        return runtime.feedback.clear_resolved()

    @app.post("/api/v1/admin/feedback/{feedback_id}/status")
    def update_feedback_status(feedback_id: str, payload: dict, user=Depends(administrator)):
        return runtime.feedback.update_status(feedback_id, str(payload.get("status") or ""))

    @app.post("/api/v1/admin/feedback/{feedback_id}/delete")
    def delete_feedback_item(feedback_id: str, user=Depends(administrator)):
        return runtime.feedback.delete_item(feedback_id)

    @app.get("/api/v1/admin/feedback/{feedback_id}/attachments/{attachment_id}")
    def get_feedback_attachment(feedback_id: str, attachment_id: str, user=Depends(administrator)):
        path, mime_type, filename = runtime.feedback.get_attachment(feedback_id, attachment_id)
        return FileResponse(path, media_type=mime_type, filename=filename, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/api/v1/announcement", summary="获取站点公告与更新日志")
    def get_announcement(user=Depends(reader)):
        return runtime.announcement.get()

    @app.get("/api/v1/admin/announcement")
    def get_admin_announcement(user=Depends(administrator)):
        return runtime.announcement.get()

    @app.put("/api/v1/admin/announcement")
    def save_admin_announcement(payload: AnnouncementUpdate, user=Depends(administrator)):
        return runtime.announcement.save(payload.model_dump())

    @app.get("/api/v1/admin/settings")
    def settings(user=Depends(administrator)):
        return runtime.settings.public()

    @app.get("/api/v1/admin/overview")
    def admin_overview(user=Depends(administrator)):
        return {"version": VERSION, "data": runtime.status_data(), "embedding": runtime.embedding_status(),
                "feedback": runtime.feedback.storage_summary(),
                "jobs": runtime.public_jobs(), "candidates": runtime.public_candidates(),
                "updates": runtime.settings.public()["updates"]}

    @app.put("/api/v1/admin/settings")
    def save_settings(payload: dict, user=Depends(administrator)):
        runtime.upgrade_embedding_state()
        return runtime.settings.update(payload)

    @app.post("/api/v1/admin/embedding/test")
    def test_embedding(payload: dict, user=Depends(administrator)):
        text = str(payload.get("text") or "在星穹列车上与伙伴交谈")[:2000]
        start = time.monotonic()
        result = embed([text], runtime.settings.public(), runtime.settings.key(), query=True, consume=runtime.consume_api)
        return {"ok": True, "dimension": len(result[0]), "elapsed_ms": round((time.monotonic() - start) * 1000), "model": runtime.settings.value["embedding"]["model"]}

    @app.post("/api/v1/admin/jobs")
    def new_job(payload: dict, user=Depends(administrator)):
        if access_verifier and payload.get("kind") in {"import_directory", "import_upload", "download_source", "install_package", "build_index"}:
            raise ValueError("请先生成并审核候选数据，再选择发布")
        payload = {**payload, "actor": user.get("email", user["id"])}
        return runtime.add_job(payload)

    @app.get("/api/v1/admin/jobs")
    def jobs(user=Depends(administrator)):
        return {"jobs": runtime.public_jobs()}

    @app.post("/api/v1/admin/jobs/{identifier}/{action}")
    def control(identifier: str, action: str, user=Depends(administrator)):
        if access_verifier and action == "resume":
            with runtime.jobs_lock:
                previous = next((job for job in runtime.jobs if job["id"] == identifier), None)
            if previous and previous["kind"] in {"import_directory", "import_upload", "download_source", "install_package", "build_index"}:
                raise ValueError("旧的直接安装任务请重新生成候选后审核发布")
        return runtime.control_job(identifier, action)

    @app.post("/api/v1/admin/upload/start")
    def start_upload(payload: UploadStart, user=Depends(administrator)):
        identifier = secrets.token_hex(16)
        atomic_json(runtime.root / "uploads" / (identifier + ".json"), {"size": payload.size})
        return {"upload_id": identifier, "offset": 0, "size": payload.size, "complete": False}

    def upload_state(identifier: str) -> dict:
        if not re.fullmatch(r"[a-f0-9]{32}", identifier):
            raise ValueError("上传标识无效")
        metadata = runtime.root / "uploads" / (identifier + ".json")
        if not metadata.is_file():
            raise ValueError("上传任务不存在")
        size = json.loads(metadata.read_text(encoding="utf-8"))["size"]
        complete = runtime.root / "uploads" / (identifier + ".zip")
        partial = runtime.root / "uploads" / (identifier + ".part")
        offset = partial.stat().st_size if partial.exists() else 0
        if offset == size and not complete.exists():
            if not zipfile.is_zipfile(partial):
                raise ValueError("此上传未能生成有效的 ZIP，请重新开始上传")
            os.replace(partial, complete)
        if complete.exists():
            offset = complete.stat().st_size
        return {"upload_id": identifier, "offset": offset, "size": size, "complete": complete.is_file()}

    @app.get("/api/v1/admin/upload/{identifier}")
    def get_upload(identifier: str, user=Depends(administrator)):
        with upload_lock:
            return upload_state(identifier)

    @app.put("/api/v1/admin/upload/{identifier}")
    async def upload_chunk(identifier: str, request: Request, offset: int = 0, user=Depends(administrator)):
        block = await request.body()
        if not block or len(block) > 8 * 1024**2:
            raise ValueError("上传分块应为 1 字节到 8 MiB")
        with upload_lock:
            state = upload_state(identifier)
            if state["complete"]:
                return state
            if offset != state["offset"]:
                raise HTTPException(409, "上传位置已变化，请获取进度后继续")
            if offset + len(block) > state["size"]:
                raise ValueError("分块超过声明的文件大小")
            partial = runtime.root / "uploads" / (identifier + ".part")
            try:
                with partial.open("ab", buffering=0) as output:
                    if output.write(block) != len(block):
                        raise OSError("incomplete upload write")
                if offset + len(block) == state["size"] and not zipfile.is_zipfile(partial):
                    raise ValueError("文件未通过 ZIP 校验，可重试最后一个分块")
            except (OSError, ValueError) as exc:
                if partial.exists():
                    os.truncate(partial, offset)
                if isinstance(exc, OSError):
                    raise HTTPException(503, "无法写入上传分块，请检查服务端存储后重试") from exc
                raise
            return upload_state(identifier)

    @app.post("/api/v1/admin/upload")
    async def upload(file: UploadFile, user=Depends(administrator)):
        identifier = secrets.token_hex(16)
        destination = runtime.root / "uploads" / (identifier + ".zip")
        size = 0
        with destination.open("xb") as output:
            while block := await file.read(1024 * 1024):
                size += len(block)
                if size > 4 * 1024**3:
                    raise HTTPException(413, "上传大小超过 4 GiB")
                output.write(block)
        if not zipfile.is_zipfile(destination):
            raise ValueError("请选择 ZIP 数据文件")
        return {"upload_id": identifier, "size": size}

    @app.get("/api/v1/admin/package")
    def export(user=Depends(administrator)):
        path = runtime.export_package()
        return FileResponse(path, filename=path.name, media_type="application/zip")

    @app.put("/api/v1/admin/missions/{identifier}")
    def update_mission(identifier: str, payload: MissionUpdate, user=Depends(administrator)):
        try:
            snapshot = runtime.update_mission(
                identifier, payload.version.strip(), payload.source.strip(), payload.status, expected_snapshot=payload.snapshot,
            )
        except SnapshotChangedError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True, "snapshot": snapshot}

    @app.get("/api/v1/admin/diagnostics")
    def diagnostics(user=Depends(administrator)):
        import platform
        import sqlite3
        return {"version": VERSION, "platform": platform.platform(), "python": platform.python_version(), "sqlite": sqlite3.sqlite_version, "data": runtime.status_data(), "embedding": runtime.embedding_status(), "api_usage": runtime.usage, "jobs": runtime.public_jobs()}

    if public_readonly:
        from .public_index import register_index
        register_index(
            app, runtime, public_prefix, reader, set_public_cache, limited, mission_read_limit,
            include_mcp_guide=bool(origin),
        )
        if origin:
            from .public_mcp import register_mcp
            mcp_http = register_mcp(app, runtime, public_prefix, set_public_cache, limited, mission_read_limit,
                                    execute_search, load_mission_context, mission, random_story,
                                    SearchRequest, RandomRequest, cg_search_fn=search_cg,
                                    cg_search_model=CGSearchRequest, cg_frames_fn=cg_frames)

    bundle_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    static = bundle_root / "frontend" / "dist"
    if static.is_dir():
        app.mount("/", StaticFiles(directory=static, html=True), name="web")
    else:
        @app.get("/")
        def development_page():
            return JSONResponse({"message": "网页尚未构建，请在 frontend 目录运行 npm run build", "version": VERSION})
    app.add_middleware(TrustedClientAddressMiddleware, trusted_hosts=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1,::1"))
    return app


def main():
    parser = argparse.ArgumentParser(description="Star Rail Story Search")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", default=os.environ.get("HSR_DATA_DIR", "data"))
    parser.add_argument("--mode", choices=("local", "server"), default=os.environ.get("HSR_MODE", "local"))
    args = parser.parse_args()
    if args.mode == "local" and args.host not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("本地模式仅支持回环监听地址")
    app = create_app(Path(args.data_dir), mode=args.mode, bootstrap_token=None)
    if args.mode == "local":
        import webbrowser
        threading.Timer(1, lambda: webbrowser.open(f"http://127.0.0.1:{args.port}/")).start()
    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port, proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
