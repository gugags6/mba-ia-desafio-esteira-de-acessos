"""Executa os passos 1 a 11 do fluxo do avaliador contra a API real.

Pré-requisito: nimbus-sistemas e nimbus-diretorio no ar, porta 8000 livre
(o script sobe, derruba e religa a API sozinho).

    uv run python avaliacao/avaliar.py
    uv run python avaliacao/avaliar.py --app avaliacao.api_falsa:app   # sem gastar cota
    uv run python avaliacao/avaliar.py --pausa 15                      # respeita o RPM
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx

RAIZ = Path(__file__).resolve().parent.parent
SISTEMAS, API = "http://localhost:8100", "http://localhost:8000"
args = argparse.ArgumentParser()
args.add_argument("--app", default="esteira.api:app")
args.add_argument("--pausa", type=float, default=0, help="segundos antes de cada chamada que usa o modelo")
args = args.parse_args()
http = httpx.Client(timeout=600)
falhas: list[str] = []


def conferir(nome: str, condicao, detalhe="") -> None:
    print(("OK    " if condicao else "FALHA ") + nome)
    if not condicao:
        falhas.append(nome)
        print("      ", str(detalhe)[:1500])


def subir_api() -> subprocess.Popen:
    (RAIZ / "var").mkdir(exist_ok=True)
    log = open(RAIZ / "var" / "api.log", "a")
    processo = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", args.app, "--port", "8000"], cwd=RAIZ, stdout=log, stderr=log
    )
    for _ in range(120):
        if processo.poll() is not None:
            break
        try:
            http.get(f"{API}/docs")
            return processo
        except httpx.TransportError:
            time.sleep(0.25)
    sys.exit("A API não subiu. Veja var/api.log")


def parar_api(processo: subprocess.Popen) -> None:
    processo.terminate() if os.name == "nt" else processo.send_signal(signal.SIGINT)
    processo.wait(timeout=30)


def abrir(texto: str) -> dict:
    time.sleep(args.pausa)
    resposta = http.post(f"{API}/pedidos", json={"texto": texto})
    conferir(f"POST /pedidos 201 [{texto[:32]}...]", resposta.status_code == 201, resposta.text)
    corpo = resposta.json()
    campos = {"pedido_id", "situacao", "pendencia", "pedido", "acessos"}
    conferir("  objeto com os cinco campos", campos <= set(corpo), corpo)
    return corpo


def responder(pedido: dict, resposta: dict) -> httpx.Response:
    if "texto" in resposta:
        time.sleep(args.pausa)
    return http.post(
        f"{API}/pedidos/{pedido['pedido_id']}/respostas",
        json={"pendencia_id": pedido["pendencia"]["id"], "resposta": resposta},
    )


def verificar(email: str, *extras: str) -> bool:
    comando = [sys.executable, "-m", "nimbus.verificar", "--pessoa", f"{email}@nimbus.dev", *extras]
    return subprocess.run(comando, cwd=RAIZ, capture_output=True).returncode == 0


def perfil(time_: str, cargo: str, nivel: str) -> list[str]:
    return ["--time", time_, "--cargo", cargo, "--nivel", nivel]


def estado(email: str) -> dict:
    return http.get(f"{SISTEMAS}/admin/estado", params={"email": f"{email}@nimbus.dev"}).json()


def registro() -> list[dict]:
    return http.get(f"{SISTEMAS}/admin/registro").json()


def ligar_falhas(corpo: dict) -> None:
    http.post(f"{SISTEMAS}/admin/falhas", json=corpo).raise_for_status()


def vazio(e: dict) -> bool:
    return not (e["email"] or e["times_github"] or e["canais"] or e["papeis_nuvem"])


api = subir_api()
try:
    http.post(f"{SISTEMAS}/admin/reset").raise_for_status()
    conferir("1  Marcos tem acessos iniciais", not vazio(estado("marcos.vieira")))
    conferir("   404 em pedido inexistente", http.get(f"{API}/pedidos/nao-existe").status_code == 404)

    p = abrir("Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03.")
    conferir("2  conclui sem pendência", p["situacao"] == "concluido" and p["pendencia"] is None, p)
    conferir("2  verificador", verificar("carla.mendes", *perfil("risco", "engenheiro-de-software", "pleno")))
    escritas = [c for c in registro() if c["efeito"] != "nenhum"]
    conferir("2  sistemas em paralelo", any(
        a["sistema"] != b["sistema"] and a["inicio"] < b["fim"] and b["inicio"] < a["fim"]
        for a in escritas for b in escritas))

    p = abrir("Admissão do Rodrigo Salles como analista de produto pleno, começa semana que vem.")
    conferir("3  pergunta o time", p["pendencia"] and p["pendencia"]["tipo"] == "dado_faltante", p)
    conferir("3  nada criado", vazio(estado("rodrigo.salles")))
    p = responder(p, {"texto": "É do time Jurídico"}).json()
    conferir("4  time inexistente pergunta de novo", p["situacao"] == "aguardando_resposta", p)
    conferir("4  nada criado", vazio(estado("rodrigo.salles")))
    p = responder(p, {"texto": "É do time de Dados"}).json()
    conferir("4  conclui", p["situacao"] == "concluido", p)
    conferir("4  verificador", verificar("rodrigo.salles", *perfil("dados", "analista-de-produto", "pleno")))

    p = abrir("Admissão da Beatriz Nunes, engenheira de software sênior no time de Plataforma, entra dia 01/04.")
    e = estado("beatriz.nunes")
    conferir("5  pendência de aprovação", p["pendencia"] and p["pendencia"]["tipo"] == "aprovacao", p)
    conferir("5  identifica Sofia Arantes", "Sofia Arantes" in json.dumps(p["pendencia"], ensure_ascii=False), p)
    conferir("5  criados já aparecem na resposta", p["acessos"]["criados"], p)
    perfil_beatriz = perfil("plataforma", "engenheiro-de-software", "senior")
    conferir("5  só os não sensíveis existem", verificar("beatriz.nunes", *perfil_beatriz, "--sem-sensiveis"), e)
    p = responder(p, {"aprovado": False}).json()
    conferir("6  recusa conclui", p["situacao"] == "concluido", p)
    conferir("6  verificador", verificar("beatriz.nunes", *perfil_beatriz, "--sem-sensiveis"))

    tiago = abrir("Admissão do Tiago Prado, engenheiro de software sênior no time de Plataforma.")
    parar_api(api)
    api = subir_api()
    p = http.get(f"{API}/pedidos/{tiago['pedido_id']}").json()
    conferir("7  pendência sobrevive ao reinício", p["pendencia"] and p["pendencia"] == tiago["pendencia"], p)
    p = responder(tiago, {"aprovado": True}).json()
    conferir("7  aprovação conclui", p["situacao"] == "concluido", p)
    conferir("7  verificador", verificar("tiago.prado", *perfil_beatriz))
    antes = len(registro())
    conferir("7  repetida recebe 409", responder(tiago, {"aprovado": True}).status_code == 409)
    conferir("7  nada muda", len(registro()) == antes)

    ligar_falhas({"chat": {"modo": "indisponivel", "vezes": 3}, "nuvem": {"modo": "grava_e_falha", "vezes": 1}})
    p = abrir("Admissão da Renata Duarte, analista de produto júnior no time de Pagamentos.")
    conferir("8  conclui com falhas", p["situacao"] == "concluido", p)
    conferir("8  verificador", verificar("renata.duarte", *perfil("pagamentos", "analista-de-produto", "junior")))

    ligar_falhas({"chat": {"modo": "nenhum"}, "nuvem": {"modo": "nenhum"}})
    priscila = estado("priscila.alencar")
    p = abrir("Desligamento do Marcos Vieira, último dia 30/04.")
    conferir("9  conclui", p["situacao"] == "concluido", p)
    conferir("9  verificador", verificar("marcos.vieira", "--desligado"))
    conferir("9  Priscila intacta", estado("priscila.alencar") == priscila)

    ligar_falhas({"email": {"modo": "indisponivel", "vezes": 2}})
    p = abrir("Desligamento da Priscila Alencar.")
    conferir("10 conclui", p["situacao"] == "concluido", p)
    conferir("10 verificador", verificar("priscila.alencar", "--desligado"))

    trilha = http.get(f"{API}/pedidos/{tiago['pedido_id']}/trilha").json()
    texto = json.dumps(trilha, ensure_ascii=False)
    conferir("11 itens com horario, etapa e detalhe", trilha and all({"horario", "etapa", "detalhe"} <= set(i) for i in trilha))
    conferir("11 pedido, decisão e chamadas", all(t in texto for t in ("Tiago Prado", "aprovado", "deploy-producao", "infraestrutura")), texto)
    consultas = RAIZ / "var" / "diretorio-consultas.log"
    conferir("11 diretório consultado", consultas.exists() and consultas.stat().st_size > 0)
    conferir("*  nenhum efeito duplicado em todo o registro", not [c for c in registro() if c["efeito"] == "duplicado"])
finally:
    parar_api(api)

print(f"\n{len(falhas)} falha(s)", *falhas, sep="\n  - " if falhas else "")
sys.exit(1 if falhas else 0)
