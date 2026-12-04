"""
integrations/meta_api.py
Integração com a Graph API da Meta Platforms.

Controle via variável USE_MOCK_META_API:
  True  → simula envio, atualiza banco, retorna resposta fake
  False → chamada real via httpx para Facebook/Instagram

Variável opcional no .env / settings:
  PUBLIC_BASE_URL → URL pública do seu backend (ex.: https://abc123.ngrok-free.app).
  Necessária para o Instagram (a Meta precisa baixar a imagem por uma URL pública).
  No Facebook, se não existir, a imagem local é enviada por upload direto (multipart).
"""
import asyncio
import httpx
import io
import uuid
import mimetypes
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse
from sqlalchemy.orm import Session
from app.config import settings
from app.models.models import Agendamento, ContaSocial, Postagem, Midia
from app.services.crypto import decrypt_token
from PIL import Image, ImageOps, UnidentifiedImageError

logger = logging.getLogger(__name__)

META_BASE_URL = f"https://graph.facebook.com/{settings.META_API_VERSION}"

UPLOADS_DIR = Path("uploads").resolve()
HOSTS_LOCAIS = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
EXT_VIDEO = {".mp4", ".mov", ".avi", ".mkv", ".webm"}


# ─────────────────────────────────────────────────────────
#  ERROS DA META
# ─────────────────────────────────────────────────────────

class MetaAPIError(Exception):
    """Erro devolvido pela Graph API, com o motivo real extraído do corpo da resposta."""

    def __init__(self, status: int, code=None, subcode=None, message: str = "", fbtrace_id=None):
        self.status = status
        self.code = code
        self.subcode = subcode
        self.meta_message = message
        self.fbtrace_id = fbtrace_id
        super().__init__(f"Meta API {status} (code={code}, subcode={subcode}): {message}")

    @property
    def dica(self) -> str:
        if self.code == 190:
            return "Token inválido ou expirado. Reconecte a conta (use o Page Access Token)."
        if self.code in (10, 200, 283):
            return "Permissão ausente (pages_manage_posts / pages_read_engagement) ou usuário sem função na página."
        if self.code == 100:
            return "Parâmetro inválido: confira page_id, URL da mídia e os campos enviados."
        if self.code == 324:
            return (
                "A Meta não conseguiu usar a imagem. Confirme que é um JPG/PNG válido e, "
                "se for enviada por URL, que a URL seja pública (https)."
            )
        if self.code in (4, 17, 32, 368):
            return "Limite de requisições ou bloqueio temporário da Meta. Tente novamente mais tarde."
        return "Veja o código do erro na documentação da Graph API."


def _checar(resp: httpx.Response) -> dict:
    """Devolve o JSON em caso de sucesso; senão loga o corpo e levanta MetaAPIError."""
    if resp.is_success:
        return resp.json()
    try:
        err = resp.json().get("error", {})
    except ValueError:
        err = {}
    exc = MetaAPIError(
        status=resp.status_code,
        code=err.get("code"),
        subcode=err.get("error_subcode"),
        message=err.get("message") or resp.text[:300],
        fbtrace_id=err.get("fbtrace_id"),
    )
    # O corpo de erro da Meta não contém o token; é seguro logar.
    logger.error("%s | fbtrace_id=%s | corpo=%s", exc, exc.fbtrace_id, resp.text[:1000])
    raise exc


# ─────────────────────────────────────────────────────────
#  RESOLUÇÃO DE MÍDIA
# ─────────────────────────────────────────────────────────

def _eh_video(url: str) -> bool:
    return Path(urlparse(url).path).suffix.lower() in EXT_VIDEO


def _resolver_midia(url: str) -> tuple:
    """
    Decide como a mídia chega à Meta:
      ("url", "https://...")  → URL pública, a Meta baixa sozinha
      ("arquivo", Path)       → arquivo local em /uploads, enviado por upload
    """
    parsed = urlparse(url)
    caminho = parsed.path.lstrip("/")
    eh_local = (not parsed.scheme) or (parsed.hostname in HOSTS_LOCAIS)

    if not eh_local:
        return ("url", url)

    base_publica = (getattr(settings, "PUBLIC_BASE_URL", None) or "").rstrip("/")
    if base_publica:
        return ("url", f"{base_publica}/{caminho}")

    if not caminho.startswith("uploads/"):
        raise ValueError(f"Mídia local fora de /uploads não pode ser enviada: {url}")

    arquivo = Path(caminho).resolve()
    # protege contra path traversal e arquivo inexistente
    if UPLOADS_DIR not in arquivo.parents or not arquivo.is_file():
        raise ValueError(f"Arquivo de mídia não encontrado: {caminho}")
    return ("arquivo", arquivo)


def _preparar_imagem(arquivo: Path) -> tuple:
    """
    Normaliza a imagem para JPEG antes de enviar à Meta.
    Evita erro 324 por formato não aceito (webp/avif/heic), extensão ausente,
    mime incorreto, transparência ou imagem grande demais.
    Retorna (bytes, nome_do_arquivo, mime).
    """
    try:
        with Image.open(arquivo) as original:
            formato = original.format
            img = ImageOps.exif_transpose(original)  # respeita a rotação do celular

            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                # achata a transparência sobre fundo branco
                rgba = img.convert("RGBA")
                img = Image.new("RGB", rgba.size, (255, 255, 255))
                img.paste(rgba, mask=rgba.split()[-1])
            elif img.mode != "RGB":
                img = img.convert("RGB")

            img.thumbnail((2048, 2048))  # a Meta não precisa de mais que isso
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=92, optimize=True)
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError(f"O arquivo de mídia não é uma imagem válida: {arquivo.name}") from exc

    dados = buf.getvalue()
    logger.info(
        "[Meta] imagem preparada | origem=%s formato=%s | enviado=%s bytes (JPEG)",
        arquivo.name, formato, len(dados),
    )
    return dados, f"{arquivo.stem}.jpg", "image/jpeg"


# ─────────────────────────────────────────────────────────
#  PUBLICAÇÃO FACEBOOK
# ─────────────────────────────────────────────────────────

async def publicar_facebook(
    page_id: str,
    access_token: str,
    mensagem: str,
    imagem_url: Optional[str] = None,
) -> dict:
    """
    Publica em uma Facebook Page via Graph API.
      - sem mídia  → POST /{page_id}/feed
      - imagem     → POST /{page_id}/photos  (url ou upload, + caption)
      - vídeo      → POST /{page_id}/videos  (file_url ou upload, + description)
    O access_token precisa ser um Page Access Token.
    """
    dados: dict = {"access_token": access_token}

    async with httpx.AsyncClient(timeout=60.0) as client:
        # ── Só texto ───────────────────────────────────────
        if not imagem_url:
            if not mensagem:
                raise ValueError("Postagem sem texto e sem mídia")
            dados["message"] = mensagem
            resp = await client.post(f"{META_BASE_URL}/{page_id}/feed", data=dados)
            return _checar(resp)

        # ── Com mídia ──────────────────────────────────────
        video = _eh_video(imagem_url)
        edge = "videos" if video else "photos"
        endpoint = f"{META_BASE_URL}/{page_id}/{edge}"
        if mensagem:
            dados["description" if video else "caption"] = mensagem

        modo, valor = _resolver_midia(imagem_url)
        logger.info("[Meta] mídia Facebook | modo=%s | destino=%s | vídeo=%s", modo, valor, video)

        if modo == "url":
            dados["file_url" if video else "url"] = valor
            resp = await client.post(endpoint, data=dados)
        elif video:
            mime = mimetypes.guess_type(valor.name)[0] or "video/mp4"
            resp = await client.post(
                endpoint,
                data=dados,
                files={"source": (valor.name, valor.read_bytes(), mime)},
            )
        else:
            conteudo, nome, mime = await asyncio.to_thread(_preparar_imagem, valor)
            resp = await client.post(
                endpoint,
                data=dados,
                files={"source": (nome, conteudo, mime)},
            )
        return _checar(resp)


# ─────────────────────────────────────────────────────────
#  PUBLICAÇÃO INSTAGRAM
# ─────────────────────────────────────────────────────────

async def publicar_instagram(
    ig_user_id: str,
    access_token: str,
    caption: str,
    imagem_url: Optional[str] = None,
) -> dict:
    """
    Publicação de imagem no Instagram via Graph API (2 etapas):
    1. Cria container de mídia
    2. Publica o container
    O Instagram exige imagem e URL pública (https).
    """
    if not imagem_url:
        raise ValueError("O Instagram exige uma imagem: publicações só de texto não são suportadas")
    if _eh_video(imagem_url):
        raise ValueError("Publicação de vídeo/Reels no Instagram ainda não é suportada")

    modo, valor = _resolver_midia(imagem_url)
    if modo != "url":
        raise ValueError(
            "O Instagram só aceita imagem por URL pública. "
            "Defina PUBLIC_BASE_URL (ex.: URL do ngrok) ou hospede a mídia em um endereço público."
        )

    async with httpx.AsyncClient(timeout=60.0) as client:
        # Etapa 1: criar container
        media_payload = {
            "image_url": valor,
            "access_token": access_token,
        }
        if caption:
            media_payload["caption"] = caption

        media_resp = await client.post(f"{META_BASE_URL}/{ig_user_id}/media", data=media_payload)
        creation_id = _checar(media_resp)["id"]

        # Etapa 2: publicar container
        pub_resp = await client.post(
            f"{META_BASE_URL}/{ig_user_id}/media_publish",
            data={"creation_id": creation_id, "access_token": access_token},
        )
        return _checar(pub_resp)


# ─────────────────────────────────────────────────────────
#  MOCK
# ─────────────────────────────────────────────────────────

def _mock_response(plataforma: str) -> dict:
    """Simula resposta de sucesso da Meta API."""
    fake_id = f"mock_{plataforma}_{uuid.uuid4().hex[:10]}"
    return {
        "id": fake_id,
        "mock": True,
        "plataforma": plataforma,
        "publicado_em": datetime.now(timezone.utc).isoformat(),
        "status": "success",
    }


# ─────────────────────────────────────────────────────────
#  ORQUESTRADOR PRINCIPAL
# ─────────────────────────────────────────────────────────

async def executar_publicacao(agendamento_id: int, db: Session) -> dict:
    """
    Orquestra a publicação de um agendamento:
    1. Busca agendamento + postagem + conta social
    2. Decide mock vs real conforme settings.USE_MOCK_META_API
    3. Chama a API correta (Facebook ou Instagram)
    4. Atualiza status_envio, data_publicacao_real, post_id_externo no banco
    """
    agendamento: Agendamento = db.query(Agendamento).filter(
        Agendamento.id == agendamento_id
    ).first()

    if not agendamento:
        raise ValueError(f"Agendamento {agendamento_id} não encontrado")

    if agendamento.status_envio == "publicado":
        return {"success": True, "message": "Já publicado anteriormente", "mock": False}

    postagem: Postagem = agendamento.postagem
    conta: ContaSocial = agendamento.conta_social

    # Pega primeira mídia da postagem (se houver)
    midia: Optional[Midia] = postagem.midias[0] if postagem.midias else None
    imagem_url = midia.url if midia else None

    resultado = {}
    plataforma_nome = conta.plataforma.nome.lower() if conta.plataforma else "desconhecido"

    try:
        # Registra a tentativa já, para não perdê-la caso ocorra rollback no erro
        agendamento.tentativas = (agendamento.tentativas or 0) + 1
        db.commit()

        if settings.USE_MOCK_META_API:
            # ── MODO MOCK ──────────────────────────────────────
            logger.info(f"[MOCK] Publicando agendamento {agendamento_id} em {plataforma_nome}")
            resultado = _mock_response(plataforma_nome)

        else:
            # ── MODO REAL ──────────────────────────────────────
            if "facebook" in plataforma_nome:
                if not conta.page_id or not conta.access_token:
                    raise ValueError("Conta Facebook sem page_id ou access_token configurados")
                resultado = await publicar_facebook(
                    page_id=conta.page_id,
                    access_token=decrypt_token(conta.access_token),
                    mensagem=postagem.conteudo or "",
                    imagem_url=imagem_url,
                )
            elif "instagram" in plataforma_nome:
                if not conta.ig_user_id or not conta.access_token:
                    raise ValueError("Conta Instagram sem ig_user_id ou access_token configurados")
                resultado = await publicar_instagram(
                    ig_user_id=conta.ig_user_id,
                    access_token=decrypt_token(conta.access_token),
                    caption=postagem.conteudo or "",
                    imagem_url=imagem_url,
                )
            else:
                # Plataformas não suportadas ainda (TikTok, LinkedIn...)
                resultado = _mock_response(plataforma_nome)
                resultado["aviso"] = f"Plataforma {plataforma_nome} ainda sem integração real, usando mock"

        # Fotos no Facebook devolvem "post_id" (o "id" é o da foto)
        post_id = resultado.get("post_id") or resultado.get("id")

        # ── ATUALIZA BANCO ─────────────────────────────────────
        agendamento.status_envio = "publicado"
        agendamento.data_publicacao_real = datetime.now(timezone.utc)
        agendamento.post_id_externo = post_id
        agendamento.response_api = resultado
        agendamento.erro_mensagem = None

        postagem.status = "publicado"
        postagem.atualizado_em = datetime.now(timezone.utc)

        db.commit()

        return {
            "success": True,
            "message": f"Publicado com sucesso em {plataforma_nome}",
            "post_id_externo": post_id,
            "mock": settings.USE_MOCK_META_API,
        }

    except Exception as exc:
        logger.exception(f"Erro ao publicar agendamento {agendamento_id}: {exc}")
        db.rollback()

        if isinstance(exc, MetaAPIError):
            detalhe = f"Meta {exc.status} (código {exc.code}): {exc.meta_message}"
            dica = exc.dica
        elif isinstance(exc, ValueError):
            detalhe = str(exc)
            dica = None
        else:
            detalhe = f"{type(exc).__name__}: falha ao publicar (veja os logs do servidor)"
            dica = None

        agendamento.status_envio = "erro"
        agendamento.erro_mensagem = detalhe[:500]
        db.commit()

        return {
            "success": False,
            "message": "Erro ao publicar. Tente novamente ou reconecte a conta.",
            "erro": detalhe,
            "dica": dica,
            "mock": settings.USE_MOCK_META_API,
        }
