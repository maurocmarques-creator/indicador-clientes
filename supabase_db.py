#!/usr/bin/env python3
"""
supabase_db.py -- Acesso ao Supabase (projeto indicador-clientes) pelo
lado do pipeline (servidor), via REST (PostgREST), usando a service
role key -- que ignora RLS, ao contrario da publishable key usada no
navegador. NUNCA commitar essa chave: ela vem da variavel de ambiente
SUPABASE_SERVICE_ROLE_KEY (defina antes de rodar o pipeline).
"""

import os

import requests

SUPABASE_URL = "https://fydoatntynvcwudxkhqv.supabase.co"
REST_URL = f"{SUPABASE_URL}/rest/v1"

_LOTE = 500  # linhas por requisicao, pra nao estourar o limite do PostgREST


def _service_key():
    chave = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not chave:
        raise RuntimeError("Defina a variavel de ambiente SUPABASE_SERVICE_ROLE_KEY antes de rodar o pipeline.")
    return chave


def _headers(extra=None):
    chave = _service_key()
    headers = {
        "apikey": chave,
        "Authorization": f"Bearer {chave}",
        "Content-Type": "application/json",
    }
    if extra:
        headers.update(extra)
    return headers


def _lotes(lista, tamanho=_LOTE):
    for i in range(0, len(lista), tamanho):
        yield lista[i:i + tamanho]


_PAGINA = 1000  # o PostgREST corta cada resposta em 1000 linhas
_MAX_PAGINAS_HIST = 200  # acima disso o historico esta inchado de repetidos (ver ultima_ocorrencia_por_minuta)


def _paginas(tabela, params):
    """Le a tabela de 1000 em 1000. Sem isso o banco devolve so as primeiras
    1000 linhas e o pipeline acha que o resto nao existe (e grava de novo)."""
    inicio = 0
    while True:
        resp = requests.get(
            f"{REST_URL}/{tabela}",
            headers=_headers(),
            params={**params, "limit": _PAGINA, "offset": inicio},
            timeout=60,
        )
        resp.raise_for_status()
        linhas = resp.json()
        yield linhas
        if len(linhas) < _PAGINA:
            return
        inicio += _PAGINA


def listar_clientes_todos():
    """Todos os clientes cadastrados, ativos ou nao -- usado pelo
    pipeline pra montar o mapa nomes_portal->cliente completo (inclui
    os ainda pendentes de revisao) antes de decidir quais nomes vindos
    do Brudam sao realmente novos.

    Cadastros repetidos (mesmos nomes de portal) sao ignorados: vale o
    ativo e, entre iguais, o mais antigo."""
    vistos, unicos = set(), []
    for pagina in _paginas("clientes", {"select": "id,nome,nomes_portal,ativo", "order": "ativo.desc,created_at.asc,id.asc"}):
        for c in pagina:
            chaves = {str(n).strip().lower() for n in (c.get("nomes_portal") or []) if str(n).strip()}
            if chaves and chaves <= vistos:
                continue
            vistos |= chaves
            unicos.append(c)
    return unicos


def criar_cliente_pendente(nome_portal):
    """Cadastra um cliente novo, INATIVO, com um unico nome_portal --
    descoberto automaticamente numa extracao sem filtro de cliente
    (ver pipeline_atualizar.py). Fica pendente de revisao em
    admin.html: o Mauro ativa, ajusta o nome de exibicao, define os
    paineis liberados e vincula um login, quando quiser dar acesso a
    esse cliente de verdade."""
    headers = _headers({"Prefer": "return=representation"})
    payload = {"nome": nome_portal, "nomes_portal": [nome_portal], "ativo": False, "paineis_permitidos": []}
    resp = requests.post(f"{REST_URL}/clientes", headers=headers, json=payload, timeout=30)
    resp.raise_for_status()
    return resp.json()[0]


def upsert_fretes(linhas):
    """Insere/atualiza linhas de public.fretes (upsert por cliente_id+minuta).
    'linhas' e uma lista de dicts com exatamente as colunas da tabela."""
    if not linhas:
        return
    headers = _headers({"Prefer": "resolution=merge-duplicates,return=minimal"})
    for lote in _lotes(linhas):
        resp = requests.post(
            f"{REST_URL}/fretes",
            headers=headers,
            params={"on_conflict": "cliente_id,minuta"},
            json=lote,
            timeout=60,
        )
        resp.raise_for_status()


def ultima_ocorrencia_por_minuta(cliente_id):
    """{minuta: descricao} com a ultima ocorrencia ja registrada no
    historico pra cada minuta deste cliente -- usado pra decidir se uma
    ocorrencia nova precisa ser inserida (so insere quando a descricao
    mudou em relacao a ultima conhecida).

    Devolve None quando o historico do cliente passa de _MAX_PAGINAS_HIST
    paginas: esta cheio de repetidos e precisa de limpeza no banco antes de
    receber eventos novos."""
    params = {
        "select": "minuta,descricao",
        "cliente_id": f"eq.{cliente_id}",
        "order": "minuta.asc,detectado_em.asc,id.asc",
    }
    ultimas = {}
    for numero, pagina in enumerate(_paginas("ocorrencias_historico", params), start=1):
        if numero > _MAX_PAGINAS_HIST:
            return None
        for linha in pagina:
            ultimas[linha["minuta"]] = linha["descricao"]  # ordenado por data, a ultima sobrescreve
    return ultimas


def inserir_ocorrencias(linhas):
    """Insere novos eventos em public.ocorrencias_historico (sempre
    insert, nunca upsert -- e um historico append-only)."""
    if not linhas:
        return
    headers = _headers({"Prefer": "return=minimal"})
    for lote in _lotes(linhas):
        resp = requests.post(
            f"{REST_URL}/ocorrencias_historico",
            headers=headers,
            json=lote,
            timeout=60,
        )
        resp.raise_for_status()
