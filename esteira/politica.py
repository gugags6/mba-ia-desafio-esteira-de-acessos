"""Política de acessos aplicada em código, a partir de dados/politica.json.

O modelo nunca decide acesso: ele só lê o texto. Daqui sai o que cada
pessoa recebe, o que é sensível e o que o desligamento precisa varrer.
"""

import json
import re
import unicodedata
from typing import Any

from esteira.configuracao import CAMINHO_POLITICA, DOMINIO_EMAIL

# Chave de cada bloco da política e o sistema que ela alimenta.
CHAVES_POR_SISTEMA = {
    "email": "email",
    "github": "times_github",
    "chat": "canais",
    "nuvem": "papeis_nuvem",
}

# O e-mail não tem nome de recurso na política: é a conta da pessoa.
CONTA_EMAIL = "conta"

Acessos = dict[str, list[str]]


def carregar_politica() -> dict[str, Any]:
    with CAMINHO_POLITICA.open(encoding="utf-8") as arquivo:
        return json.load(arquivo)


def normalizar(texto: str) -> str:
    """Sem acento, em minúsculas e com os espaços colapsados."""
    decomposto = unicodedata.normalize("NFKD", texto)
    sem_acento = "".join(c for c in decomposto if not unicodedata.combining(c))
    return " ".join(sem_acento.lower().split())


def montar_email(nome: str) -> str:
    """Primeiro nome e último sobrenome, separados por ponto."""
    partes = [re.sub(r"[^a-z0-9]", "", parte) for parte in normalizar(nome).split()]
    partes = [parte for parte in partes if parte]
    if len(partes) < 2:
        raise ValueError(f"Nome precisa de nome e sobrenome para montar o e-mail: {nome!r}")
    return f"{partes[0]}.{partes[-1]}@{DOMINIO_EMAIL}"


def _recursos(bloco: dict[str, Any], sistema: str) -> list[str]:
    valor = bloco.get(CHAVES_POR_SISTEMA[sistema])
    if sistema == "email":
        return [CONTA_EMAIL] if valor else []
    return list(valor or [])


def _bloco(politica: dict[str, Any], secao: str, chave: str, rotulo: str) -> dict[str, Any]:
    opcoes = politica.get(secao, {})
    if chave not in opcoes:
        raise ValueError(f"{rotulo} desconhecido: {chave!r}. Valores válidos: {', '.join(sorted(opcoes))}")
    return opcoes[chave]


def calcular_acessos(time: str, nivel: str) -> dict[str, Acessos]:
    """Soma "todos", o time e o nível, sem repetir, e separa os sensíveis."""
    politica = carregar_politica()
    camadas = (
        politica.get("todos", {}),
        _bloco(politica, "por_time", normalizar(time), "Time"),
        _bloco(politica, "por_nivel", normalizar(nivel), "Nível"),
    )
    sensiveis_da_politica = politica.get("sensiveis", {})

    comuns: Acessos = {}
    sensiveis: Acessos = {}
    for sistema in CHAVES_POR_SISTEMA:
        todos = list(dict.fromkeys(r for camada in camadas for r in _recursos(camada, sistema)))
        marcados = set(_recursos(sensiveis_da_politica, sistema))
        comuns[sistema] = [r for r in todos if r not in marcados]
        sensiveis[sistema] = [r for r in todos if r in marcados]
    return {"comuns": comuns, "sensiveis": sensiveis}


def recursos_da_politica() -> dict[str, list[str]]:
    """Todos os times do GitHub e canais citados em qualquer bloco da política."""
    politica = carregar_politica()
    blocos = [
        politica.get("todos", {}),
        *politica.get("por_time", {}).values(),
        *politica.get("por_nivel", {}).values(),
        politica.get("sensiveis", {}),
    ]
    return {
        sistema: list(dict.fromkeys(r for bloco in blocos for r in _recursos(bloco, sistema)))
        for sistema in ("github", "chat")
    }
