"""Cliente assíncrono dos quatro sistemas da Nimbus, sem efeito duplicado.

Cada acesso tem o próprio laço de repetição. Resposta 5xx, 408, 429 ou erro
de transporte quer dizer "não sei se aconteceu": a tentativa se repete de um
jeito que não duplica. Outro 4xx é defeito nosso e falha na hora.

- E-mail: POST; 201 ou 409 é sucesso.
- GitHub: PUT, que já é repetível.
- Chat: GET dos membros antes de cada POST; só cria se a pessoa não estiver no
  canal, e o POST leva a Idempotency-Key fixa {pedido_id}:{canal}:{email}.
- Nuvem: GET ?email= antes de cada POST; só cria se o papel não estiver lá.

A revogação consulta, remove se existir e consulta de novo, e só termina
quando a consulta confirma a ausência: não tem limite de tentativas, porque
desistir deixaria acesso ativo de quem saiu. A criação para em MAX_TENTATIVAS.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from esteira.configuracao import URL_SISTEMAS

MAX_TENTATIVAS = 30
ESPERA_INICIAL_S = 0.3
ESPERA_MAXIMA_S = 5.0
TIMEOUT_HTTP_S = 30.0

Registrar = Callable[[str, dict[str, Any]], None]


class ErroSistema(Exception):
    """Defeito nosso (4xx inesperado) ou tentativas esgotadas."""


class _Incerto(Exception):
    """Não sei se a chamada teve efeito: vale tentar de novo."""


def _espera(tentativa: int) -> float:
    # O expoente para em 10 (0,3 s × 1024 já passa do teto): sem isso, a revogação,
    # que não tem limite de tentativas, estouraria o float.
    return min(ESPERA_INICIAL_S * 2 ** min(tentativa - 1, 10), ESPERA_MAXIMA_S)


def _corpo(resposta: httpx.Response) -> Any:
    if not resposta.content:
        return None
    try:
        return resposta.json()
    except ValueError:
        return resposta.text


class Cliente:
    def __init__(
        self,
        pedido_id: str,
        registrar: Registrar,
        *,
        timeout: float = TIMEOUT_HTTP_S,
        url: str = URL_SISTEMAS,
    ) -> None:
        self.pedido_id = pedido_id
        self.registrar = registrar
        self._http = httpx.AsyncClient(base_url=url, timeout=timeout)

    async def __aenter__(self) -> "Cliente":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._http.aclose()

    # Uma chamada HTTP, registrada, com o status classificado

    async def _chamar(
        self,
        sistema: str,
        metodo: str,
        caminho: str,
        tentativa: int,
        aceitos: set[int],
        **opcoes: Any,
    ) -> httpx.Response:
        detalhe: dict[str, Any] = {
            "sistema": sistema,
            "metodo": metodo,
            "caminho": caminho,
            "tentativa": tentativa,
        }
        try:
            resposta = await self._http.request(metodo, caminho, **opcoes)
        except httpx.TransportError as erro:
            self.registrar("chamada_sistema", {**detalhe, "status": None, "erro": f"{type(erro).__name__}: {erro}"})
            raise _Incerto from erro

        self.registrar("chamada_sistema", {**detalhe, "status": resposta.status_code, "resposta": _corpo(resposta)})
        status = resposta.status_code
        if status in aceitos:
            return resposta
        if status >= 500 or status in (408, 429):
            raise _Incerto
        raise ErroSistema(f"{metodo} {caminho} respondeu {status}: {_corpo(resposta)}")

    async def _repetir(
        self, descricao: str, passo: Callable[[int], Awaitable[Any]], *, sem_limite: bool = False
    ) -> Any:
        """Repete enquanto o resultado é incerto; sem_limite insiste até confirmar."""
        tentativa = 0
        while True:
            tentativa += 1
            try:
                return await passo(tentativa)
            except _Incerto:
                if not sem_limite and tentativa >= MAX_TENTATIVAS:
                    raise ErroSistema(f"{descricao}: {MAX_TENTATIVAS} tentativas sem confirmação") from None
                await asyncio.sleep(_espera(tentativa))

    # Consultas: o que a pessoa tem hoje, filtrado pelo e-mail exato

    async def _tem_email(self, email: str, tentativa: int) -> bool:
        resposta = await self._chamar("email", "GET", "/email/contas", tentativa, {200})
        return email in resposta.json()["contas"]

    async def _tem_github(self, time: str, email: str, tentativa: int) -> bool:
        resposta = await self._chamar("github", "GET", f"/github/times/{time}/membros", tentativa, {200})
        return email in resposta.json()["membros"]

    async def _tem_chat(self, canal: str, email: str, tentativa: int) -> bool:
        resposta = await self._chamar("chat", "GET", f"/chat/canais/{canal}/membros", tentativa, {200})
        return any(r["email"] == email for r in resposta.json()["registros"])

    async def _papeis_nuvem(self, email: str, tentativa: int) -> list[dict[str, Any]]:
        resposta = await self._chamar(
            "nuvem", "GET", "/nuvem/papeis", tentativa, {200}, params={"email": email}
        )
        return [a for a in resposta.json()["atribuicoes"] if a["email"] == email]

    # Criação

    async def criar(self, sistema: str, recurso: str, email: str) -> dict[str, str]:
        async def passo(tentativa: int) -> None:
            if sistema == "email":
                await self._chamar("email", "POST", "/email/contas", tentativa, {201, 409}, json={"email": email})
            elif sistema == "github":
                await self._chamar("github", "PUT", f"/github/times/{recurso}/membros/{email}", tentativa, {200})
            elif sistema == "chat":
                # O GET vem antes de cada POST: a pessoa pode já estar no canal por outro pedido.
                if await self._tem_chat(recurso, email, tentativa):
                    return
                chave = f"{self.pedido_id}:{recurso}:{email}"
                await self._chamar(
                    "chat",
                    "POST",
                    f"/chat/canais/{recurso}/membros",
                    tentativa,
                    {200, 201},
                    json={"email": email},
                    headers={"Idempotency-Key": chave},
                )
            elif sistema == "nuvem":
                # O GET vem antes de cada POST: um 504 anterior pode ter gravado.
                if any(a["papel"] == recurso for a in await self._papeis_nuvem(email, tentativa)):
                    return
                await self._chamar(
                    "nuvem", "POST", "/nuvem/papeis", tentativa, {201}, json={"email": email, "papel": recurso}
                )
            else:
                raise ErroSistema(f"Sistema desconhecido: {sistema!r}")

        await self._repetir(f"criar {sistema} {recurso} para {email}", passo)
        return {"sistema": sistema, "recurso": recurso}

    # Revogação

    async def revogar(self, sistema: str, recurso: str, email: str) -> list[dict[str, str]]:
        """Remove o acesso e devolve o que de fato saiu.

        No e-mail o recurso é a conta da pessoa. Na nuvem, sai toda atribuição
        do e-mail, qualquer que seja o papel, e o recurso não filtra nada.
        """
        if sistema == "nuvem":
            return await self._revogar_nuvem(email)

        if sistema == "email":
            consultar = lambda t: self._tem_email(email, t)
            caminho = f"/email/contas/{email}"
        elif sistema == "github":
            consultar = lambda t: self._tem_github(recurso, email, t)
            caminho = f"/github/times/{recurso}/membros/{email}"
        elif sistema == "chat":
            consultar = lambda t: self._tem_chat(recurso, email, t)
            caminho = f"/chat/canais/{recurso}/membros/{email}"
        else:
            raise ErroSistema(f"Sistema desconhecido: {sistema!r}")

        estava = False

        async def passo(tentativa: int) -> None:
            nonlocal estava
            if not await consultar(tentativa):
                return
            estava = True
            await self._chamar(sistema, "DELETE", caminho, tentativa, {204, 404})
            if await consultar(tentativa):
                raise _Incerto

        await self._repetir(f"revogar {sistema} {recurso} de {email}", passo, sem_limite=True)
        return [{"sistema": sistema, "recurso": recurso}] if estava else []

    async def _revogar_nuvem(self, email: str) -> list[dict[str, str]]:
        sairam: dict[str, dict[str, str]] = {}

        async def passo(tentativa: int) -> None:
            atribuicoes = await self._papeis_nuvem(email, tentativa)
            if not atribuicoes:
                return
            for atribuicao in atribuicoes:
                sairam[atribuicao["id"]] = {"sistema": "nuvem", "recurso": atribuicao["papel"], "id": atribuicao["id"]}
                await self._chamar("nuvem", "DELETE", f"/nuvem/papeis/{atribuicao['id']}", tentativa, {204, 404})
            if await self._papeis_nuvem(email, tentativa):
                raise _Incerto

        await self._repetir(f"revogar nuvem de {email}", passo, sem_limite=True)
        return list(sairam.values())
