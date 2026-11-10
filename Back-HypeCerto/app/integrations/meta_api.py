"""
integrations/meta_api.py
Integração com a Graph API da Meta Platforms.

Controle via variável USE_MOCK_META_API:
  True  → simula envio, atualiza banco, retorna resposta fake
  False → chamada real via httpx para Facebook/Instagram

Mídia:
  - Facebook: se a mídia for um caminho local (/uploads/...), o arquivo é
    enviado direto (multipart "source"). Se já for URL http(s), usa "url".
  - Instagram: só aceita URL pública (image_url). Caminhos locais são
    convertidos com settings.PUBLIC_BASE_URL.
"""
import httpx
import mimetypes
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from sqlalchemy.orm import Session
from app.config import settings
from app.models.models import Agendamento, ContaSocial, Postagem, Midia
from app.services.crypto import decrypt_token
import logging

logger = logging.getLogger(__name__)

META_BASE_URL = f"https://graph.facebook.com/{settings.META_API_VERSION}"

# Raiz do backend (Back-HypeCerto/). Ajuste se a pasta uploads/ estiver em outro lugar.
BASE_DIR = Path(__file__).resolve().parents[2]


# ─────────────────────────────────────────────────────────
#  HELPER: POST COM ERRO DETALHADO
# ─────────────────────────────────────────────────────────

class MetaAPIError(Exception):
    """Erro retornado pela Graph API, com code/subcode/mensagem da Meta."""
    pass


async def _post(client: httpx.AsyncClient, url: str, **kwargs) -> dict:
    """
    POST que, em caso de erro HTTP, loga e levanta o corpo real da resposta
    (onde a Meta explica o motivo) em vez de só '400 Bad Request'.
    """
    resp = await client.post(url, **kwargs)
    if resp.status_code >= 400:
        try:
            err = resp.json().get("error", {})
        except ValueError:
            err = {}
        logger.error("Meta API %s em %s: %s", resp.status_code, url, resp.text)
        raise MetaAPIError(
            f"Meta {resp.status_code} (code {err.get('code')}, "
            f"subcode {err.get('error_subcode')}): "
            f"{err.get('message') or resp.text}"
        )
    return resp.json()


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
      - Imagem com URL http(s) → /{page_id}/photos (url + caption)
      - Imagem local (/uploads/...) → /{page_id}/photos (upload multipart "source")
      - Sem imagem → /{page_id}/feed (message)
    """
    async with httpx.AsyncClient(timeout=60.0) as client:
        if imagem_url:
            # URL pública: a Meta baixa a imagem
            if imagem_url.startswith("http"):
                return await _post(
                    client,
                    f"{META_BASE_URL}/{page_id}/photos",
                    data={
                        "url": imagem_url,
                        "caption": mensagem or "",
                        "access_token": access_token,
                    },
                )

            # Caminho local: envia o arquivo direto
            local = BASE_DIR / imagem_url.lstrip("/")
            if not local.exists():
                raise ValueError(f"Arquivo de mídia não encontrado: {local}")
            mime = mimetypes.guess_type(local.name)[0] or "image/jpeg"
            with open(local, "rb") as f:
                return await _post(
                    client,
                    f"{META_BASE_URL}/{page_id}/photos",
                    data={
                        "caption": mensagem or "",
                        "access_token": access_token,
                    },
                    files={"source": (local.name, f, mime)},
                )

        if not mensagem:
            raise ValueError("Postagem sem texto e sem imagem: nada para publicar no Facebook")

        return await _post(
            client,
            f"{META_BASE_URL}/{page_id}/feed",
            data={
                "message": mensagem,
                "access_token": access_token,
            },
        )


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
    Publicação no Instagram via Graph API (2 etapas):
    1. Cria container de mídia
    2. Publica o container

    O Instagram NÃO aceita post só de texto: exige imagem (ou vídeo).
    A imagem precisa ter URL pública (https) acessível pela internet.
    """
    if not imagem_url:
        raise ValueError("Instagram exige uma imagem ou vídeo na postagem")

    # Caminho local → monta URL pública
    if not imagem_url.startswith("http"):
        base_publica = getattr(settings, "PUBLIC_BASE_URL", "") or ""
        if not base_publica:
            raise ValueError(
                "Defina PUBLIC_BASE_URL: o Instagram exige URL pública da imagem"
            )
        imagem_url = base_publica.rstrip("/") + "/" + imagem_url.lstrip("/")

    async with httpx.AsyncClient(timeout=60.0) as client:
        # Etapa 1: criar container
        container = await _post(
            client,
            f"{META_BASE_URL}/{ig_user_id}/media",
            data={
                "image_url": imagem_url,
                "caption": caption or "",
                "access_token": access_token,
            },
        )

        # Etapa 2: publicar container
        return await _post(
            client,
            f"{META_BASE_URL}/{ig_user_id}/media_publish",
            data={
                "creation_id": container["id"],
                "access_token": access_token,
            },
        )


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
        agendamento.tentativas += 1

        if settings.USE_MOCK_META_API:
            # ── MODO MOCK ──────────────────────────────────────
            logger.info(f"[MOCK] Publicando agendamento {agendamento_id} em {plataforma_nome}")
            resultado = _mock_response(plataforma_nome)

        else:
            # ── MODO REAL ──────────────────────────────────────
            logger.info(
                f"Publicando agendamento {agendamento_id} em {plataforma_nome} "
                f"(imagem_url={imagem_url})"
            )

            if "facebook" in plataforma_nome:
                if not conta.page_id or not conta.access_token:
                    raise ValueError("Conta Facebook sem page_id ou access_token configurados")
                resultado = await publicar_facebook(
                    page_id=conta.page_id,
                    access_token=decrypt_token(conta.access_token),
                    mensagem=postagem.conteudo,
                    imagem_url=imagem_url,
                )
            elif "instagram" in plataforma_nome:
                if not conta.ig_user_id or not conta.access_token:
                    raise ValueError("Conta Instagram sem ig_user_id ou access_token configurados")
                resultado = await publicar_instagram(
                    ig_user_id=conta.ig_user_id,
                    access_token=decrypt_token(conta.access_token),
                    caption=postagem.conteudo,
                    imagem_url=imagem_url,
                )
            else:
                # Plataformas não suportadas ainda (TikTok, LinkedIn...)
                resultado = _mock_response(plataforma_nome)
                resultado["aviso"] = f"Plataforma {plataforma_nome} ainda sem integração real, usando mock"

        # ── ATUALIZA BANCO ─────────────────────────────────────
        # Facebook /photos devolve "post_id"; /feed e Instagram devolvem "id"
        post_id_externo = resultado.get("post_id") or resultado.get("id")

        agendamento.status_envio = "publicado"
        agendamento.data_publicacao_real = datetime.now(timezone.utc)
        agendamento.post_id_externo = post_id_externo
        agendamento.response_api = resultado
        agendamento.erro_mensagem = None

        # Atualiza postagem
        postagem.status = "publicado"
        postagem.atualizado_em = datetime.now(timezone.utc)

        db.commit()

        return {
            "success": True,
            "message": f"Publicado com sucesso em {plataforma_nome}",
            "post_id_externo": post_id_externo,
            "mock": settings.USE_MOCK_META_API,
        }

    except Exception as exc:
        logger.error(f"Erro ao publicar agendamento {agendamento_id}: {exc}")
<<<<<<< HEAD
        agendamento.status_envio = "erro"
        agendamento.erro_mensagem = type(exc).__name__ + ": falha ao publicar (veja os logs do servidor)"
        db.commit()
=======
        db.rollback()  # garante sessão limpa antes de gravar o erro
        agendamento = db.query(Agendamento).filter(
            Agendamento.id == agendamento_id
        ).first()
        if agendamento:
            agendamento.status_envio = "erro"
            agendamento.erro_mensagem = str(exc)
            db.commit()
>>>>>>> 8867b08 (alteração no meta api)

        return {
            "success": False,
            "message": "Erro ao publicar. Tente novamente ou reconecte a conta.",
            "mock": settings.USE_MOCK_META_API,
        }