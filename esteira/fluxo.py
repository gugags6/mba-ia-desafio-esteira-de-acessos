"""Workflow da esteira: leitura, conferência, provisionamento, aprovação e revogação.

START → preparar_leitura → leitor → conferir_pedido
  "perguntar"    → perguntar_rh (pausa) → anotar_resposta → preparar_leitura
  "admissao"     → abrir_admissao → criar_<sistema> ×4 e pedir_aprovacao (pausa) → criar_sensiveis
                   → juntar_admissao → concluir_admissao
  "desligamento" → abrir_desligamento → revogar_<sistema> ×4 → juntar_desligamento → concluir_desligamento

Só o leitor usa o modelo. Tudo o mais é código: o diretório por MCP decide
time, gestor e e-mail de quem sai, e esteira/politica.py decide os acessos.
"""

import asyncio
import re
from typing import Any

from google.adk.agents.context import Context
from google.adk.apps import App
from google.adk.events.event import Event
from google.adk.events.request_input import RequestInput
from google.adk.models import BaseLlm
from google.adk.workflow import JoinNode, Workflow, node
from google.genai import types

from esteira import auditoria, diretorio
from esteira.leitor import criar_leitor
from esteira.politica import CONTA_EMAIL, calcular_acessos, montar_email, normalizar, recursos_da_politica
from esteira.sistemas import Cliente

SISTEMAS = ("email", "github", "chat", "nuvem")
CAMPOS_DO_PEDIDO = ("tipo", "pessoa", "time", "cargo", "nivel")
FALTANDO_POR_TIPO = {"admissao": ("pessoa", "time", "cargo", "nivel"), "desligamento": ("pessoa",)}

# Como o RH escreve o nível, já normalizado, e o nível do catálogo que isso indica.
SINONIMOS_DE_NIVEL = {
    "junior": "junior",
    "jr": "junior",
    "pleno": "pleno",
    "plena": "pleno",
    "pl": "pleno",
    "senior": "senior",
    "sr": "senior",
}

AUTOR_RH = "RH"
AUTOR_ESTEIRA = "Esteira"


def _registrador(ctx: Context):
    pedido_id = ctx.session.id
    return lambda etapa, detalhe: auditoria.registrar(pedido_id, etapa, detalhe)


def _texto(entrada: Any) -> str:
    if isinstance(entrada, types.Content):
        return "".join(p.text for p in entrada.parts or [] if p.text)
    return str(entrada or "")


# Leitura


async def preparar_leitura(ctx: Context, node_input: Any) -> str:
    if "dialogo" not in ctx.state:
        ctx.state["dialogo"] = [{"autor": AUTOR_RH, "texto": _texto(node_input)}]
    catalogo = await diretorio.listar_cargos()
    ctx.state["catalogo"] = catalogo

    cargos = "\n".join(f"{c['id']}: {c['nome']}" for c in catalogo["cargos"])
    falas = "\n".join(f"[{f['autor']}] {f['texto']}" for f in ctx.state["dialogo"])
    return f"<catalogo_de_cargos>\n{cargos}\n</catalogo_de_cargos>\n<conversa>\n{falas}\n</conversa>"


async def conferir_pedido(ctx: Context, node_input: Any) -> Event:
    leitura: dict[str, Any] = node_input if isinstance(node_input, dict) else {}
    texto_do_rh = normalizar(" ".join(f["texto"] for f in ctx.state["dialogo"] if f["autor"] == AUTOR_RH))

    def citado(campo: str) -> str | None:
        """O trecho só vale se está no que o RH escreveu; senão é como se faltasse."""
        valor = leitura.get(campo)
        if isinstance(valor, str) and valor.strip() and normalizar(valor) in texto_do_rh:
            return valor.strip()
        return None

    pedido = {campo: None for campo in CAMPOS_DO_PEDIDO} | (ctx.state.get("pedido") or {})
    problemas: dict[str, str] = {}

    if leitura.get("tipo") in FALTANDO_POR_TIPO:
        pedido["tipo"] = leitura["tipo"]

    pessoa = citado("pessoa")
    if pessoa and len(pessoa.split()) >= 2:
        pedido["pessoa"] = " ".join(pessoa.split())
    elif pessoa and not pedido["pessoa"]:
        problemas["pessoa"] = f'O nome "{pessoa}" está incompleto. Qual é o nome completo da pessoa?'

    if pedido["tipo"] == "admissao":
        await _conferir_admissao(ctx, leitura, citado, pedido, problemas)
    elif pedido["tipo"] == "desligamento" and pedido["pessoa"] and "pessoa" not in problemas:
        colaborador = await diretorio.consultar_colaborador(pedido["pessoa"])
        if colaborador.get("encontrado"):
            pedido["pessoa"] = colaborador["nome"]
            ctx.state["email"] = colaborador["email"]
        else:
            problemas["pessoa"] = (
                f'Não encontrei "{pedido["pessoa"]}" no diretório. Qual é o nome completo de quem está saindo?'
            )
            pedido["pessoa"] = None

    pergunta = await _montar_pergunta(ctx, pedido, problemas)
    ctx.state["pedido"] = pedido
    rota = "perguntar" if pergunta else pedido["tipo"]

    if rota == "admissao":
        ctx.state["email"] = montar_email(pedido["pessoa"])
        acessos = calcular_acessos(pedido["time"], pedido["nivel"])
        ctx.state["comuns"] = acessos["comuns"]
        ctx.state["sensiveis"] = acessos["sensiveis"]
    ctx.state["pergunta"] = pergunta

    auditoria.registrar(
        ctx.session.id,
        "pedido_estruturado",
        {
            "leitura": leitura,
            "pedido": pedido,
            "rota": rota,
            "pergunta": pergunta,
            "email": ctx.state.get("email") if rota != "perguntar" else None,
            "gestor": ctx.state.get("gestor") if rota == "admissao" else None,
            "acessos": {"comuns": ctx.state.get("comuns"), "sensiveis": ctx.state.get("sensiveis")}
            if rota == "admissao"
            else None,
        },
    )
    return Event(output=pergunta or pedido, route=rota)


async def _conferir_admissao(
    ctx: Context, leitura: dict[str, Any], citado, pedido: dict[str, Any], problemas: dict[str, str]
) -> None:
    time_citado = citado("time_citado")
    if time_citado:
        time = await diretorio.consultar_time(time_citado)
        if time.get("encontrado"):
            pedido["time"] = time["id"]
            ctx.state["gestor"] = time["gestor"]
        elif not pedido["time"]:
            problemas["time"] = f'Não encontrei o time "{time_citado}".'

    catalogo = ctx.state["catalogo"]
    cargo_citado = citado("cargo_citado")
    if cargo_citado:
        nomes = {c["id"]: c["nome"] for c in catalogo["cargos"]}
        cargo_id = leitura.get("cargo_id")
        if cargo_id in nomes and _mesmo_cargo(cargo_citado, nomes[cargo_id]):
            pedido["cargo"] = cargo_id
        elif not pedido["cargo"] and any(_mesmo_cargo(cargo_citado, nome) for nome in nomes.values()):
            # O trecho é um cargo do catálogo; só o id escolhido pelo modelo não bate com ele.
            problemas["cargo"] = f'Não consegui confirmar o cargo "{cargo_citado}". Qual é o cargo?'
        elif not pedido["cargo"]:
            problemas["cargo"] = f'O cargo "{cargo_citado}" não está no catálogo.'

    nivel_citado = citado("nivel_citado")
    if nivel_citado:
        nivel = SINONIMOS_DE_NIVEL.get(normalizar(nivel_citado))
        if nivel in catalogo["niveis"]:
            pedido["nivel"] = nivel
        elif not pedido["nivel"]:
            problemas["nivel"] = f'O nível "{nivel_citado}" não existe.'


def _mesmo_cargo(citado: str, nome_no_catalogo: str) -> bool:
    """O trecho do RH é o nome do catálogo, palavra por palavra.

    Só a flexão de gênero no fim da palavra é aceita ("engenheira" e
    "engenheiro"), para o id escolhido pelo modelo não valer por outro cargo.
    """

    def radicais(texto: str) -> list[str]:
        return [re.sub(r"[oa]$", "", palavra) for palavra in re.findall(r"[a-z0-9]+", normalizar(texto))]

    return radicais(citado) == radicais(nome_no_catalogo)


async def _montar_pergunta(ctx: Context, pedido: dict[str, Any], problemas: dict[str, str]) -> str | None:
    """Uma pergunta só, com tudo o que falta, citando o valor rejeitado e as opções."""
    if not pedido["tipo"]:
        return "O pedido é uma admissão ou um desligamento? Informe também o nome completo da pessoa."

    linhas = []
    for campo in FALTANDO_POR_TIPO[pedido["tipo"]]:
        if pedido[campo] and campo not in problemas:
            continue
        if campo == "pessoa":
            linhas.append(problemas.get("pessoa", "Qual é o nome completo da pessoa?"))
        elif campo == "time":
            times = (await diretorio.listar_times())["times"]
            opcoes = ", ".join(t["nome"] for t in times)
            linhas.append(f"{problemas.get('time', 'Em qual time a pessoa vai entrar?')} Times válidos: {opcoes}.")
        elif campo == "cargo":
            opcoes = ", ".join(c["nome"] for c in ctx.state["catalogo"]["cargos"])
            linhas.append(f"{problemas.get('cargo', 'Qual é o cargo?')} Cargos válidos: {opcoes}.")
        elif campo == "nivel":
            opcoes = ", ".join(ctx.state["catalogo"]["niveis"])
            linhas.append(f"{problemas.get('nivel', 'Qual é o nível?')} Níveis válidos: {opcoes}.")
    return "\n".join(linhas) or None


def perguntar_rh(ctx: Context, node_input: Any) -> RequestInput:
    return RequestInput(message=str(node_input), payload={"tipo": "dado_faltante"})


def anotar_resposta(ctx: Context, node_input: Any) -> str:
    resposta = node_input.get("texto") if isinstance(node_input, dict) else node_input
    resposta = _texto(resposta)
    ctx.state["dialogo"] = [
        *ctx.state["dialogo"],
        {"autor": AUTOR_ESTEIRA, "texto": ctx.state["pergunta"]},
        {"autor": AUTOR_RH, "texto": resposta},
    ]
    return resposta


# Admissão


def abrir_admissao(ctx: Context, node_input: Any) -> dict[str, Any]:
    return ctx.state["pedido"]


def no_criar(sistema: str):
    async def executar(ctx: Context, node_input: Any) -> list[dict[str, str]]:
        async with Cliente(ctx.session.id, _registrador(ctx)) as cliente:
            feitos = [
                await cliente.criar(sistema, recurso, ctx.state["email"]) for recurso in ctx.state["comuns"][sistema]
            ]
        ctx.state[f"criados_{sistema}"] = feitos
        return feitos

    return node(executar, name=f"criar_{sistema}")


def pedir_aprovacao(ctx: Context, node_input: Any) -> RequestInput | dict[str, Any]:
    pendentes = {sistema: recursos for sistema, recursos in ctx.state["sensiveis"].items() if recursos}
    if not pendentes:
        return {"aprovado": False}  # sem pausa: a junção precisa deste ramo
    gestor = ctx.state["gestor"]
    return RequestInput(
        message=f"{gestor['nome']}, você aprova os acessos sensíveis de {ctx.state['pedido']['pessoa']}?",
        payload={"tipo": "aprovacao", "gestor": gestor, "acessos": pendentes},
    )


async def criar_sensiveis(ctx: Context, node_input: Any) -> list[dict[str, str]]:
    aprovado = isinstance(node_input, dict) and node_input.get("aprovado") is True
    if not aprovado:
        ctx.state["criados_sensiveis"] = []
        return []

    async def do_sistema(cliente: Cliente, sistema: str) -> list[dict[str, str]]:
        return [await cliente.criar(sistema, recurso, ctx.state["email"]) for recurso in ctx.state["sensiveis"][sistema]]

    async with Cliente(ctx.session.id, _registrador(ctx)) as cliente:
        por_sistema = await asyncio.gather(*(do_sistema(cliente, s) for s in SISTEMAS))
    feitos = [item for lista in por_sistema for item in lista]
    ctx.state["criados_sensiveis"] = feitos
    return feitos


def concluir_admissao(ctx: Context, node_input: Any) -> dict[str, Any]:
    ctx.state["concluido"] = True
    auditoria.registrar(ctx.session.id, "concluido", {"tipo": "admissao", "email": ctx.state["email"]})
    return {"email": ctx.state["email"]}


# Desligamento


def abrir_desligamento(ctx: Context, node_input: Any) -> dict[str, Any]:
    return ctx.state["pedido"]


def no_revogar(sistema: str):
    async def executar(ctx: Context, node_input: Any) -> list[dict[str, str]]:
        if sistema == "email":
            recursos = [CONTA_EMAIL]
        elif sistema == "nuvem":
            recursos = ["*"]  # a nuvem remove toda atribuição do e-mail
        else:
            recursos = recursos_da_politica()[sistema]
        async with Cliente(ctx.session.id, _registrador(ctx)) as cliente:
            sairam = [item for r in recursos for item in await cliente.revogar(sistema, r, ctx.state["email"])]
        ctx.state[f"revogados_{sistema}"] = sairam
        return sairam

    return node(executar, name=f"revogar_{sistema}")


def concluir_desligamento(ctx: Context, node_input: Any) -> dict[str, Any]:
    ctx.state["concluido"] = True
    auditoria.registrar(ctx.session.id, "concluido", {"tipo": "desligamento", "email": ctx.state["email"]})
    return {"email": ctx.state["email"]}


# Montagem


def criar_app(modelo: str | BaseLlm) -> App:
    leitor = criar_leitor(modelo)
    criar = tuple(no_criar(s) for s in SISTEMAS)
    revogar = tuple(no_revogar(s) for s in SISTEMAS)
    preparar, conferir = node(preparar_leitura), node(conferir_pedido)
    perguntar = node(perguntar_rh, rerun_on_resume=False)
    anotar = node(anotar_resposta)
    admitir, desligar = node(abrir_admissao), node(abrir_desligamento)
    aprovar = node(pedir_aprovacao, rerun_on_resume=False)
    sensiveis = node(criar_sensiveis)

    workflow = Workflow(
        name="esteira",
        edges=[
            ("START", preparar, leitor, conferir),
            (conferir, {"perguntar": perguntar, "admissao": admitir, "desligamento": desligar}),
            (perguntar, anotar, preparar),
            (admitir, (*criar, aprovar)),
            (aprovar, sensiveis),
            ((*criar, sensiveis), JoinNode(name="juntar_admissao"), node(concluir_admissao)),
            (desligar, revogar, JoinNode(name="juntar_desligamento"), node(concluir_desligamento)),
        ],
    )
    return App(name="esteira", root_agent=workflow, plugins=[auditoria.PluginDeAuditoria()])
