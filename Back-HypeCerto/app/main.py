"""
main.py
Ponto de entrada da aplicação FastAPI — HypeCerto Backend.
"""
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from contextlib import asynccontextmanager
import logging
import os

from app.config import settings
from app.routers import auth, posts, agendamentos, meta, ia, channels, resultados, projetos
from app.services.scheduler import start_scheduler, stop_scheduler


# ─────────────────────────── Logging ───────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


# ─────────────────────────── CORS (config) ─────────────────────
# Em dev: aceita qualquer porta de localhost / 127.0.0.1 e também IPs de rede
# local (192.168.x.x, 10.x.x.x, 172.16-31.x.x), úteis ao abrir o front pelo
# celular ou por outro PC na mesma rede.
# Em produção: só o que estiver em ALLOWED_ORIGINS.
DEV_ORIGIN_REGEX = (
    r"^https?://("
    r"localhost|127\.0\.0\.1"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    r"|[\w-]+\.brs\.devtunnels\.ms"
    r"|[\w-]+\.devtunnels\.ms"
    r"|[\w-]+\.ngrok-free\.app"
    r"|[\w-]+\.trycloudflare\.com"
    r"|[\w-]+\.app\.github\.dev"
    r")(:\d+)?$"
)

# Origens precisam ser exatas: esquema + host + porta, SEM barra no final.
# Remove espaços e barras finais para evitar o erro clássico "http://localhost:5173/".
_origins = [o.strip().rstrip("/") for o in settings.allowed_origins_list if o and o.strip()]

PROD_ALLOWED_HEADERS = ["Authorization", "Content-Type", "Accept", "X-Requested-With"]


# ─────────────────────────── Lifespan ──────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Gerencia ciclo de vida da aplicação"""
    logger.info("🚀 HypeCerto Backend iniciando...")
    # Log de diagnóstico: mostra exatamente o que o CORS vai aceitar.
    logger.info(
        "CORS | ambiente=%s | produção=%s | origens=%s | regex_dev=%s",
        settings.ENVIRONMENT,
        settings.is_production,
        _origins,
        "desativado" if settings.is_production else "ativo",
    )
    start_scheduler()
    yield
    logger.info("🛑 HypeCerto Backend encerrando...")
    stop_scheduler()


# ─────────────────────────── App (CRIADO APENAS UMA VEZ) ───────
app = FastAPI(
    title="HypeCerto API",
    description="Backend completo para gerenciamento e publicação automática em redes sociais.",
    version="1.0.0",
    lifespan=lifespan,
    # Documentação interativa só fora de produção
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None if settings.is_production else "/redoc",
    openapi_url=None if settings.is_production else "/openapi.json",
)


# ─────────────────────────── CORS ──────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_origin_regex=None if settings.is_production else DEV_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=PROD_ALLOWED_HEADERS if settings.is_production else ["*"],
    expose_headers=["Content-Disposition"],
    max_age=600,  # o navegador guarda o preflight por 10 min
)


# ─────────────────────────── Erros de validação (422) ──────────
@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    """Loga qual campo falhou na validação, sem registrar os valores enviados."""
    # remove "input" para não logar dados sensíveis (ex.: senha no /auth/login)
    erros = [{k: v for k, v in e.items() if k not in ("input", "ctx")} for e in exc.errors()]
    logger.warning("422 em %s %s: %s", request.method, request.url.path, erros)
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(erros)})


# ─────────────────────────── Cabeçalhos de segurança ───────────
@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    is_upload = path.startswith("/uploads")

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")

    if not is_upload:
        response.headers.setdefault("Cache-Control", "no-store")

    if is_upload:
        # arquivos enviados nunca são executados como página
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; img-src 'self'; media-src 'self'; sandbox"
        )
    elif path not in ("/docs", "/redoc"):
        response.headers.setdefault(
            "Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"
        )

    if settings.is_production:
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    return response


# ─────────────────────────── Routers ───────────────────────────
app.include_router(auth.router)
app.include_router(posts.router)
app.include_router(agendamentos.router)
app.include_router(meta.router)
app.include_router(ia.router)
app.include_router(channels.router)
app.include_router(resultados.router)
app.include_router(projetos.router)


# ─────────────────────────── Arquivos estáticos (uploads) ──────
os.makedirs("uploads", exist_ok=True)
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")


# ─────────────────────────── Health Check ──────────────────────
@app.get("/", tags=["Sistema"], summary="Health check")
def root():
    return {
        "status": "online",
        "app": "HypeCerto API",
        "version": "1.0.0",
    }


@app.get("/health", tags=["Sistema"], summary="Status detalhado")
def health():
    from app.services.scheduler import scheduler

    if settings.is_production:
        return {"status": "healthy"}
    return {
        "status": "healthy",
        "scheduler_running": scheduler.running,
        "ambiente": settings.ENVIRONMENT,
        "mock_meta_api": settings.USE_MOCK_META_API,
        "ia_configurada": bool(settings.OPENAI_API_KEY),
        "cors_origens": _origins,
    }
