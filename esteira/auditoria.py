"""Pedidos e trilha de auditoria em SQLite, mais o plugin do ADK que alimenta a trilha.

O plugin registra o que passa pelo Runner: o texto recebido, as pausas
(RequestInput) e as respostas humanas. O pedido estruturado e as chamadas
aos sistemas são registrados pelo próprio fluxo, porque a saída do agente
não chega ao plugin como saída de nó.
"""

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from google.adk.agents.invocation_context import InvocationContext
from google.adk.events.event import Event
from google.adk.plugins.base_plugin import BasePlugin
from google.genai import types

from esteira.configuracao import CAMINHO_BANCO

NOME_DA_PAUSA = "adk_request_input"

_ESQUEMA = """
CREATE TABLE IF NOT EXISTS pedidos (
    pedido_id TEXT PRIMARY KEY,
    criado_em TEXT NOT NULL,
    texto TEXT NOT NULL,
    situacao TEXT NOT NULL,
    pendencia TEXT
);
CREATE TABLE IF NOT EXISTS trilha (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    pedido_id TEXT NOT NULL,
    horario TEXT NOT NULL,
    etapa TEXT NOT NULL,
    detalhe TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS trilha_por_pedido ON trilha (pedido_id, seq);
"""


def _agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _conectar() -> sqlite3.Connection:
    conexao = sqlite3.connect(CAMINHO_BANCO)
    conexao.row_factory = sqlite3.Row
    conexao.executescript(_ESQUEMA)
    return conexao


def criar_pedido(pedido_id: str, texto: str) -> None:
    with _conectar() as conexao:
        conexao.execute(
            "INSERT INTO pedidos (pedido_id, criado_em, texto, situacao) VALUES (?, ?, ?, ?)",
            (pedido_id, _agora(), texto, "em_andamento"),
        )


def atualizar_pedido(pedido_id: str, situacao: str, pendencia: dict[str, Any] | None) -> None:
    """Grava a situação e a pendência atual, que precisa sobreviver a um reinício."""
    with _conectar() as conexao:
        conexao.execute(
            "UPDATE pedidos SET situacao = ?, pendencia = ? WHERE pedido_id = ?",
            (situacao, json.dumps(pendencia, ensure_ascii=False) if pendencia else None, pedido_id),
        )


def obter_pedido(pedido_id: str) -> dict[str, Any] | None:
    with _conectar() as conexao:
        linha = conexao.execute("SELECT * FROM pedidos WHERE pedido_id = ?", (pedido_id,)).fetchone()
    if linha is None:
        return None
    pedido = dict(linha)
    pedido["pendencia"] = json.loads(pedido["pendencia"]) if pedido["pendencia"] else None
    return pedido


def registrar(pedido_id: str, etapa: str, detalhe: Any) -> None:
    with _conectar() as conexao:
        conexao.execute(
            "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
            (pedido_id, _agora(), etapa, json.dumps(detalhe, ensure_ascii=False, default=str)),
        )


def listar_trilha(pedido_id: str) -> list[dict[str, Any]]:
    with _conectar() as conexao:
        linhas = conexao.execute(
            "SELECT horario, etapa, detalhe FROM trilha WHERE pedido_id = ? ORDER BY seq", (pedido_id,)
        ).fetchall()
    return [{"horario": h, "etapa": e, "detalhe": json.loads(d)} for h, e, d in linhas]


class PluginDeAuditoria(BasePlugin):
    def __init__(self) -> None:
        super().__init__(name="auditoria")

    async def on_user_message_callback(
        self, *, invocation_context: InvocationContext, user_message: types.Content
    ) -> types.Content | None:
        pedido_id = invocation_context.session.id
        for parte in user_message.parts or []:
            resposta = parte.function_response
            if resposta is not None and resposta.name == NOME_DA_PAUSA:
                registrar(pedido_id, "resposta_humana", {"pendencia_id": resposta.id, "resposta": resposta.response})
            elif parte.text:
                registrar(pedido_id, "texto_recebido", {"texto": parte.text})
        return None

    async def on_event_callback(self, *, invocation_context: InvocationContext, event: Event) -> Event | None:
        for chamada in event.get_function_calls():
            if chamada.name == NOME_DA_PAUSA:
                argumentos = dict(chamada.args or {})
                registrar(
                    invocation_context.session.id,
                    "pausa",
                    {"pendencia_id": chamada.id, "mensagem": argumentos.get("message"), "payload": argumentos.get("payload")},
                )
        return None
