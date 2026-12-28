"""Variáveis de ambiente e caminhos da esteira.

Importar este módulo não exige chave: a ausência de GOOGLE_API_KEY só
aparece quando o modelo for de fato chamado.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent

load_dotenv(RAIZ / ".env")

MODELO_LEITOR = os.environ.get("MODELO_LEITOR", "gemini-3.8-flash")

URL_SISTEMAS = "http://localhost:8100"
URL_DIRETORIO = "http://localhost:8765/mcp"

DOMINIO_EMAIL = "nimbus.dev"

CAMINHO_POLITICA = RAIZ / "dados" / "politica.json"

VAR = RAIZ / "var"
VAR.mkdir(exist_ok=True)
CAMINHO_BANCO = VAR / "esteira.db"
CAMINHO_SESSOES = VAR / "sessoes.db"
CAMINHO_LOG_API = VAR / "api.log"
