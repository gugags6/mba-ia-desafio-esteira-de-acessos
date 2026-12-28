"""API de pedidos da esteira, no contrato de docs/ENUNCIADO.md.

Cada pedido é uma sessão do ADK com session_id igual ao pedido_id. Uma
chamada só devolve quando o workflow termina ou pausa: o run_async é
consumido até o fim, porque os ramos irmãos de uma pausa continuam
criando acessos.
"""

import asyncio
import logging
import uuid
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from google.adk.models import BaseLlm
from google.adk.runners import Runner
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types
from pydantic import BaseModel, Field

from esteira import auditoria
from esteira.configuracao import CAMINHO_SESSOES, MODELO_LEITOR
from esteira.fluxo import CAMPOS_DO_PEDIDO, SISTEMAS, criar_app

logger = logging.getLogger("esteira.api")

USUARIO = "rh"
NOME_DA_PAUSA = auditoria.NOME_DA_PAUSA


class NovoPedido(BaseModel):
    texto: str = Field(min_length=1)


class Resposta(BaseModel):
    pendencia_id: str
    resposta: dict[str, Any]


def _pendencia(chamada: types.FunctionCall) -> dict[str, Any]:
    argumentos = dict(chamada.args or {})
    payload = dict(argumentos.get("payload") or {})
    pendencia = {"id": chamada.id, "tipo": payload.get("tipo"), "mensagem": argumentos.get("message")}
    if pendencia["tipo"] == "aprovacao":
        gestor = payload.get("gestor") or {}
        pendencia["gestor"] = {"nome": gestor.get("nome"), "email": gestor.get("email")}
        pendencia["acessos"] = payload.get("acessos")
    return pendencia


def _resposta_valida(tipo: str, resposta: dict[str, Any]) -> dict[str, Any] | None:
    """A resposta no formato que o fluxo espera, ou None se o formato está errado."""
    if tipo == "aprovacao":
        aprovado = resposta.get("aprovado")
        return {"aprovado": aprovado} if isinstance(aprovado, bool) else None
    if tipo == "dado_faltante":
        texto = resposta.get("texto")
        return {"texto": texto.strip()} if isinstance(texto, str) and texto.strip() else None
    return None


def criar_api(modelo: str | BaseLlm) -> FastAPI:
    app_adk = criar_app(modelo)
    sessoes = SqliteSessionService(str(CAMINHO_SESSOES))
    runner = Runner(app=app_adk, session_service=sessoes)
    trava_de_respostas = asyncio.Lock()
    api = FastAPI(title="Esteira de acessos da Nimbus")

    async def estado_da_sessao(pedido_id: str) -> dict[str, Any]:
        sessao = await sessoes.get_session(app_name=app_adk.name, user_id=USUARIO, session_id=pedido_id)
        return dict(sessao.state) if sessao else {}

    async def montar(pedido_id: str) -> dict[str, Any]:
        registro = auditoria.obter_pedido(pedido_id)
        estado = await estado_da_sessao(pedido_id)
        pedido = {campo: None for campo in CAMPOS_DO_PEDIDO} | (estado.get("pedido") or {})
        criados = [item for s in SISTEMAS for item in estado.get(f"criados_{s}", [])]
        criados += estado.get("criados_sensiveis", [])
        revogados = [item for s in SISTEMAS for item in estado.get(f"revogados_{s}", [])]
        return {
            "pedido_id": pedido_id,
            "situacao": registro["situacao"],
            "pendencia": registro["pendencia"],
            "pedido": pedido,
            "acessos": {"criados": criados, "revogados": revogados},
        }

    async def executar(pedido_id: str, mensagem: types.Content) -> None:
        pendencia: dict[str, Any] | None = None
        falhou = False
        try:
            async for evento in runner.run_async(user_id=USUARIO, session_id=pedido_id, new_message=mensagem):
                if evento.error_code:
                    # Falha de um nó. Pode ser uma tentativa que o RetryConfig ainda
                    # repete: a falha definitiva chega como exceção do run_async.
                    auditoria.registrar(
                        pedido_id, "falha_de_no", {"codigo": evento.error_code, "mensagem": evento.error_message}
                    )
                for chamada in evento.get_function_calls():  # sem break: os ramos irmãos ainda rodam
                    if chamada.name == NOME_DA_PAUSA:
                        pendencia = _pendencia(chamada)
        except Exception as erro:
            logger.exception("pedido %s falhou", pedido_id)
            auditoria.registrar(pedido_id, "erro", {"codigo": type(erro).__name__, "mensagem": str(erro)})
            falhou = True

        estado = await estado_da_sessao(pedido_id)
        if estado.get("concluido"):
            situacao, pendencia = "concluido", None
        elif falhou or pendencia is None:
            situacao, pendencia = "falhou", None
            if not falhou:
                auditoria.registrar(pedido_id, "erro", {"mensagem": "o fluxo parou sem pendência e sem concluir"})
            logger.error("pedido %s terminou como falhou", pedido_id)
        else:
            situacao = "aguardando_resposta"
        auditoria.atualizar_pedido(pedido_id, situacao, pendencia)

    @api.post("/pedidos", status_code=201)
    async def abrir_pedido(corpo: NovoPedido) -> dict[str, Any]:
        pedido_id = str(uuid.uuid4())
        await sessoes.create_session(app_name=app_adk.name, user_id=USUARIO, session_id=pedido_id)
        auditoria.criar_pedido(pedido_id, corpo.texto)
        await executar(pedido_id, types.UserContent(corpo.texto))
        return await montar(pedido_id)

    @api.post("/pedidos/{pedido_id}/respostas")
    async def responder(pedido_id: str, corpo: Resposta) -> Any:
        async with trava_de_respostas:
            registro = auditoria.obter_pedido(pedido_id)
            if registro is None:
                raise HTTPException(404, "pedido não encontrado")
            pendencia = registro["pendencia"]
            if pendencia is None or pendencia["id"] != corpo.pendencia_id:
                return JSONResponse(status_code=409, content={"erro": "não existe pendência com esse id nesse pedido"})
            resposta = _resposta_valida(pendencia["tipo"], corpo.resposta)
            if resposta is None:
                esperado = '{"aprovado": true|false}' if pendencia["tipo"] == "aprovacao" else '{"texto": "..."}'
                return JSONResponse(status_code=422, content={"erro": f"resposta inválida, esperado {esperado}"})

            # A trava segura respostas paralelas; executar() regrava a pendência ao final,
            # e a mesma resposta enviada de novo cai no 409.
            parte = types.Part(
                function_response=types.FunctionResponse(id=pendencia["id"], name=NOME_DA_PAUSA, response=resposta)
            )
            await executar(pedido_id, types.Content(role="user", parts=[parte]))
            return await montar(pedido_id)

    @api.get("/pedidos/{pedido_id}")
    async def consultar_pedido(pedido_id: str) -> dict[str, Any]:
        if auditoria.obter_pedido(pedido_id) is None:
            raise HTTPException(404, "pedido não encontrado")
        return await montar(pedido_id)

    @api.get("/pedidos/{pedido_id}/trilha")
    async def consultar_trilha(pedido_id: str) -> list[dict[str, Any]]:
        if auditoria.obter_pedido(pedido_id) is None:
            raise HTTPException(404, "pedido não encontrado")
        return auditoria.listar_trilha(pedido_id)

    return api


app = criar_api(MODELO_LEITOR)
