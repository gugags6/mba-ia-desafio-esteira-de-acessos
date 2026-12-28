"""A mesma API da esteira, com um leitor falso no lugar do Gemini.

O modelo falso só imita a leitura: preenche Leitura com expressões
regulares sobre as falas do RH dentro de <conversa>, e a fala mais recente
sobrescreve o que ela corrige. Não decide nada: time, cargo, nível e
acessos continuam sendo conferidos pelo fluxo, como com o modelo real.

uv run uvicorn avaliacao.api_falsa:app --port 8000
"""

import json
import re
from collections.abc import AsyncGenerator
from typing import Any

from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.genai import types

from esteira.api import criar_api

MAIUSCULA = r"[A-ZÀ-Ý][a-zà-ÿ]+"
NOME = rf"{MAIUSCULA}(?:\s+(?:d[aeo]s?\s+)?{MAIUSCULA})+"

TIPOS = [
    (re.compile(r"\b(admiss[aã]o|contrata[çc][aã]o|entrada)\b", re.I), "admissao"),
    (re.compile(r"\b(desligamento|demiss[aã]o|sa[ií]da)\b", re.I), "desligamento"),
]
# Só a palavra-chave ignora maiúsculas; o nome precisa vir capitalizado.
PESSOA = re.compile(rf"\b(?i:admiss[aã]o|desligamento|entrada|contrata[çc][aã]o)\s+(?:d[aeo]\s+)?({NOME})")
TIME = re.compile(rf"\b(?i:time)\s+(?:d[aeo]\s+)?({MAIUSCULA})")
NIVEL = re.compile(r"\b(j[uú]nior|plen[ao]|s[eê]nior)\b", re.I)


def _catalogo(mensagem: str) -> list[tuple[str, str]]:
    bloco = re.search(r"<catalogo_de_cargos>(.*?)</catalogo_de_cargos>", mensagem, re.S)
    linhas = [linha.split(":", 1) for linha in (bloco.group(1) if bloco else "").strip().splitlines() if ":" in linha]
    return [(cargo_id.strip(), nome.strip()) for cargo_id, nome in linhas]


def _padrao_do_cargo(nome: str) -> re.Pattern[str]:
    """"Engenheiro de software" casa também "engenheira de software"."""
    primeira, *resto = nome.split()
    if primeira.endswith("o"):
        primeira = primeira[:-1] + "[oa]"
    return re.compile(r"\b" + r"\s+".join([primeira, *map(re.escape, resto)]) + r"\b", re.I)


def ler(mensagem: str) -> dict[str, Any]:
    conversa = re.search(r"<conversa>(.*?)</conversa>", mensagem, re.S)
    falas = [l[len("[RH]") :].strip() for l in (conversa.group(1) if conversa else "").splitlines() if l.startswith("[RH]")]
    cargos = [(cargo_id, _padrao_do_cargo(nome)) for cargo_id, nome in _catalogo(mensagem)]

    leitura: dict[str, Any] = dict.fromkeys(
        ("tipo", "pessoa", "time_citado", "cargo_citado", "cargo_id", "nivel_citado")
    )
    for fala in falas:  # em ordem: a mais recente prevalece
        for padrao, tipo in TIPOS:
            if padrao.search(fala):
                leitura["tipo"] = tipo
                break
        if achado := PESSOA.search(fala):
            leitura["pessoa"] = achado.group(1)
        if achado := TIME.search(fala):
            leitura["time_citado"] = achado.group(1)
        if achado := NIVEL.search(fala):
            leitura["nivel_citado"] = achado.group(1)
        for cargo_id, padrao in cargos:
            if achado := padrao.search(fala):
                leitura["cargo_citado"], leitura["cargo_id"] = achado.group(0), cargo_id
                break
    return leitura


class LeitorFalso(BaseLlm):
    model: str = "leitor-falso"

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        mensagem = "".join(p.text or "" for c in llm_request.contents for p in c.parts or [])
        texto = json.dumps(ler(mensagem), ensure_ascii=False)
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=texto)]))


app = criar_api(LeitorFalso())
