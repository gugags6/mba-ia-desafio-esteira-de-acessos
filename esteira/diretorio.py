"""Cliente MCP do diretório da Nimbus, por streamable HTTP.

O diretório só é lido por aqui, nunca pelo arquivo. Cada chamada abre a
própria sessão e tenta de novo algumas vezes se a conexão falhar.
"""

import asyncio
import json
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from esteira.configuracao import URL_DIRETORIO

TENTATIVAS = 4
ESPERA_INICIAL_S = 0.5


class ErroDiretorio(Exception):
    """O diretório não respondeu ou devolveu erro na ferramenta."""


async def _chamar(ferramenta: str, argumentos: dict[str, Any]) -> dict[str, Any]:
    ultimo_erro: BaseException | None = None
    for tentativa in range(1, TENTATIVAS + 1):
        try:
            async with streamable_http_client(URL_DIRETORIO) as (leitura, escrita, _):
                async with ClientSession(leitura, escrita) as sessao:
                    await sessao.initialize()
                    resultado = await sessao.call_tool(ferramenta, argumentos)
        except Exception as erro:  # conexão recusada, queda no meio, grupo de erros do anyio
            ultimo_erro = erro
            if tentativa < TENTATIVAS:
                await asyncio.sleep(ESPERA_INICIAL_S * 2 ** (tentativa - 1))
            continue

        if resultado.isError:
            texto = " ".join(getattr(c, "text", "") for c in resultado.content)
            raise ErroDiretorio(f"{ferramenta} falhou: {texto}")
        if resultado.structuredContent is not None:
            return resultado.structuredContent
        return json.loads(resultado.content[0].text)

    raise ErroDiretorio(f"{ferramenta}: diretório sem resposta após {TENTATIVAS} tentativas") from ultimo_erro


async def listar_times() -> dict[str, Any]:
    """Times com id, nome e gestor."""
    return await _chamar("listar_times", {})


async def listar_cargos() -> dict[str, Any]:
    """Cargos (id e nome) e níveis válidos."""
    return await _chamar("listar_cargos", {})


async def consultar_time(nome_ou_id: str) -> dict[str, Any]:
    """Time pelo nome ou id, com "encontrado" e o gestor."""
    return await _chamar("consultar_time", {"nome_ou_id": nome_ou_id})


async def consultar_colaborador(nome_ou_email: str) -> dict[str, Any]:
    """Colaborador pelo nome completo ou e-mail, com "encontrado"."""
    return await _chamar("consultar_colaborador", {"nome_ou_email": nome_ou_email})
