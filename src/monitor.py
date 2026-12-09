#!/usr/bin/env python3
"""Monitor de processos do TJSP (DataJud + DJEN) com painel no GitHub Pages.

Fluxo:
  1. Lê a lista de processos de PROCESSOS_LISTA (separados por vírgula).
  2. Consulta DataJud (movimentações G1 + G2) e DJEN/Comunica PJe (publicações com teor).
     Cada requisição tem 3 tentativas (10 s entre elas, timeout 60 s). Se uma fonte falhar,
     o histórico já coletado daquela fonte é preservado.
  3. Compara com data/estado.json. SEM novidades -> não chama IA e não envia e-mail.
  4. COM novidades -> Gemini devolve JSON (resumo_cliente, notificar_advogado,
     mensagem_advogado); sem Gemini, regras em Python. E-mail ao cliente sempre; ao advogado
     só quando a triagem indicar (ou, sem IA, quando houver palavras críticas).
  5. Sempre regrava data/estado.json e docs/index.html.

Variáveis de ambiente: PROCESSOS_LISTA, RESEND_API_KEY, GEMINI_API_KEY (opcionais as duas
últimas), DATAJUD_API_KEY, GEMINI_MODEL, EMAIL_DESTINO, EMAIL_ADVOGADO, NOME_ADVOGADO,
NOME_CLIENTE, CONTEXTO_CLIENTE, PUBLICAR_TEXTO (padrão 0; 1 = grava/publica o teor no painel),
FORCAR_REPROCESSAMENTO (1 = reprocessa os últimos registros em modo teste).
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

RAIZ = Path(__file__).resolve().parent.parent
ARQ_ESTADO = RAIZ / "data" / "estado.json"
ARQ_HTML = RAIZ / "docs" / "index.html"
try:
    TZ = ZoneInfo("America/Sao_Paulo")
except Exception:  # Windows sem tzdata: Brasília é UTC-3 fixo (sem horário de verão)
    TZ = timezone(timedelta(hours=-3))

DATAJUD_URL = "https://api-publica.datajud.cnj.jus.br/api_publica_tjsp/_search"
# Chave pública divulgada pelo CNJ (a mesma para todos). O CNJ pode trocá-la a qualquer
# momento; se isso acontecer, defina DATAJUD_API_KEY com a chave nova.
DATAJUD_CHAVE_PUBLICA = "cDZHYzlZa0JadVREZDJCendQbXY6SkJlTzNjLV9TRENyQk1RdnFKZGRQdw=="
DJEN_URL = "https://comunicaapi.pje.jus.br/api/v1/comunicacao"
RESEND_URL = "https://api.resend.com/emails"

TIMEOUT = 60
TENTATIVAS = 3
ESPERA_RETRY = 10
MAX_ITENS_POR_PROCESSO = 500
MAX_TEXTO_ITEM = 30000
MAX_ITENS_IA = 15
MAX_CHARS_IA = 40000
REPROCESSAR_ULTIMOS = 10

EMAIL_DESTINO_PADRAO = "smurillodias@gmail.com"
EMAIL_ADVOGADO_PADRAO = "marcelobadv@gmail.com"
NOME_ADVOGADO_PADRAO = "Dr. Marcelo"
NOME_CLIENTE_PADRAO = "Sandro Murillo Moreira Dias"
PAGES_URL_PADRAO = "https://smmds.github.io/monitor-tjsp/"
EMAIL_REMETENTE = "Monitor TJSP <onboarding@resend.dev>"

ALERTAS = [
    ("Edital (credores / art. 52 §1º ou art. 7º §2º da Lei 11.101)", r"edital"),
    ("Habilitação / divergência / impugnação de crédito", r"habilita|diverg[eê]ncia|impugna"),
    ("Prazo de 15 dias", r"\b(15|quinze)\s*(\(quinze\)\s*)?dias"),
    ("Recurso / julgamento", r"recurso|ac[óo]rd[ãa]o|agravo|apela[çc][ãa]o|embargos|julgamento|em pauta"),
    ("Plano de recuperação / assembleia de credores", r"plano de recupera|assembl[eé]ia"),
    ("Falência / convolação", r"fal[êe]ncia|convola"),
]
# Palavras que, SEM IA, disparam o aviso ao advogado.
CRITICAS = r"edital|intima[çc][ãa]o|prazo|fal[êe]ncia|julgamento"


def log(msg: str) -> None:
    print(f"[{datetime.now(TZ):%H:%M:%S}] {msg}", flush=True)


def env_bool(nome: str, padrao: bool = False) -> bool:
    v = os.getenv(nome)
    if v is None or not v.strip():
        return padrao
    return v.strip().lower() in ("1", "true", "sim", "yes", "on")


def publicar_texto() -> bool:
    """Por padrão o teor das publicações NÃO vai para o repositório/painel (que são públicos).
    Ele segue só nos e-mails. Defina PUBLICAR_TEXTO=1 para gravá-lo e exibi-lo no painel."""
    return env_bool("PUBLICAR_TEXTO", False)


# --------------------------------------------------------------------------- utilidades
def agora() -> datetime:
    return datetime.now(TZ)


def so_digitos(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def formatar_cnj(d: str) -> str:
    """0000000-00.0000.0.00.0000"""
    return f"{d[:7]}-{d[7:9]}.{d[9:13]}.{d[13]}.{d[14:16]}.{d[16:]}"


def norm_data(v) -> str:
    """Normaliza datas de formatos variados para 'AAAA-MM-DDTHH:MM:SS' (ordenável)."""
    if not v:
        return ""
    v = str(v).strip()
    if re.fullmatch(r"\d{14}", v):
        return f"{v[:4]}-{v[4:6]}-{v[6:8]}T{v[8:10]}:{v[10:12]}:{v[12:14]}"
    m = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", v)
    if m:
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}T00:00:00"
    m = re.match(r"(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}:\d{2}))?", v)
    if m:
        return f"{m.group(1)}T{m.group(2) or '00:00:00'}"
    return v


def fmt_data(iso: str) -> str:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2}):\d{2}", iso or "")
    if not m:
        return iso or "s/d"
    base = f"{m.group(3)}/{m.group(2)}/{m.group(1)}"
    return base if m.group(4) == "00:00" else f"{base} {m.group(4)}"


def limpar_html(txt: str) -> str:
    """Converte o HTML do teor em texto, preservando quebras de linha."""
    txt = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", txt or "")
    txt = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|h[1-6]|li|table)>", "\n", txt)
    txt = html.unescape(re.sub(r"<[^>]+>", " ", txt))
    linhas = [re.sub(r"[ \t\xa0]+", " ", ln).strip() for ln in txt.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(linhas)).strip()


def sha(*partes) -> str:
    return hashlib.sha1("|".join(str(p) for p in partes).encode("utf-8")).hexdigest()[:16]


def requisitar(metodo: str, url: str, tentativas: int = TENTATIVAS, timeout: int = TIMEOUT,
               espera: int = ESPERA_RETRY, **kw) -> requests.Response:
    """Requisição com retry (timeout, erro de rede, 5xx incluindo 504, e 429)."""
    host = re.sub(r"^https?://([^/]+).*", r"\1", url)
    ultimo: Exception | None = None
    for t in range(1, tentativas + 1):
        status = None
        try:
            r = requests.request(metodo, url, timeout=timeout, **kw)
            status = r.status_code
            if status >= 500 or status == 429:
                raise requests.HTTPError(f"HTTP {status}", response=r)
            return r
        except requests.RequestException as e:
            ultimo = e
            resp = getattr(e, "response", None)
            status = getattr(resp, "status_code", status)
            log(f"  tentativa {t}/{tentativas} em {host} falhou ({type(e).__name__}"
                f"{f' HTTP {status}' if status else ''})")
            if t < tentativas:
                time.sleep(max(espera, 30) if status == 429 else espera)
    assert ultimo is not None
    raise ultimo


# --------------------------------------------------------------------------- fontes
def consultar_datajud(digitos: str) -> dict:
    """Movimentações de TODOS os registros (G1, G2...) do processo no DataJud."""
    chave = (os.getenv("DATAJUD_API_KEY") or DATAJUD_CHAVE_PUBLICA).replace("APIKey", "").strip()
    r = requisitar(
        "POST",
        DATAJUD_URL,
        headers={"Authorization": f"APIKey {chave}", "Content-Type": "application/json"},
        json={"size": 10, "query": {"match": {"numeroProcesso": digitos}}},
    )
    r.raise_for_status()
    hits = r.json().get("hits", {}).get("hits", [])

    itens, orgaos, dados, melhor = [], {}, {}, ""
    for h in hits:
        s = h.get("_source", {})
        grau = s.get("grau") or ""
        orgao = (s.get("orgaoJulgador") or {}).get("nome", "")
        if grau:
            orgaos[grau] = orgao
        for m in s.get("movimentos") or []:
            compl = "; ".join(
                f"{c.get('nome', '')}: {c.get('descricao') or c.get('valor') or ''}".strip(": ")
                for c in (m.get("complementosTabelados") or [])
            )
            data = norm_data(m.get("dataHora"))
            nome = m.get("nome") or f"Movimento {m.get('codigo', '')}"
            itens.append({
                "id": "dj-" + sha(grau, m.get("codigo"), data, nome, compl),
                "fonte": "DataJud",
                "grau": grau,
                "data": data,
                "titulo": nome,
                "detalhe": compl[:1000],
                "link": "",
            })
        atualiz = norm_data(s.get("dataHoraUltimaAtualizacao"))
        if atualiz >= melhor:
            melhor = atualiz
            dados = {
                "classe": (s.get("classe") or {}).get("nome", ""),
                "orgao": orgao,
                "ajuizamento": norm_data(s.get("dataAjuizamento")),
                "atualizacao_datajud": atualiz,
                "assuntos": [a.get("nome", "") for a in (s.get("assuntos") or []) if isinstance(a, dict)][:5],
            }
    if dados:
        dados["graus"] = sorted(orgaos)
        dados["orgaos"] = orgaos
    return {"dados": dados, "itens": itens, "encontrado": bool(hits)}


def consultar_djen(digitos: str) -> list[dict]:
    """Publicações/intimações/editais do DJEN (Comunica PJe) com o teor completo (campo texto)."""
    itens: list[dict] = []
    pagina, total = 1, None
    while pagina <= 5:
        params = {"numeroProcesso": digitos, "siglaTribunal": "TJSP", "pagina": pagina, "itensPorPagina": 100}
        r = requisitar("GET", DJEN_URL, params=params, headers={"Accept": "application/json"})
        if r.status_code in (400, 422):  # API recusou itensPorPagina -> tenta sem
            params.pop("itensPorPagina")
            r = requisitar("GET", DJEN_URL, params=params, headers={"Accept": "application/json"})
        r.raise_for_status()
        corpo = r.json()
        pagina_itens = corpo.get("items") or []
        total = corpo.get("count", len(pagina_itens)) if total is None else total
        for it in pagina_itens:
            data = norm_data(it.get("data_disponibilizacao") or it.get("datadisponibilizacao"))
            tipo = it.get("tipoComunicacao") or it.get("tipoDocumento") or "Comunicação"
            orgao = it.get("nomeOrgao") or ""
            texto = limpar_html(it.get("texto") or "")[:MAX_TEXTO_ITEM]
            itens.append({
                "id": "dn-" + str(it.get("id") or sha(data, tipo, orgao, texto[:200])),
                "fonte": "DJEN",
                "grau": "",
                "data": data,
                "titulo": f"{tipo} — {orgao}".strip(" —"),
                "detalhe": texto,
                "link": it.get("link") or "",
            })
        if not pagina_itens or len(itens) >= (total or 0):
            break
        pagina += 1
    return itens


# --------------------------------------------------------------------------- análise
def url_pagina() -> str:
    repo = os.getenv("GITHUB_REPOSITORY", "")
    if "/" in repo:
        dono, nome = repo.split("/", 1)
        return f"https://{dono.lower()}.github.io/{nome}/"
    return os.getenv("PAGES_URL") or PAGES_URL_PADRAO


def resumo_regras(numero: str, dados: dict, novos: list[dict], primeira: bool) -> str:
    novos = sorted(novos, key=lambda i: i["data"], reverse=True)
    linhas = []
    if primeira:
        linhas.append(f"Carga inicial do histórico ({len(novos)} registro(s) encontrados).")
    else:
        linhas.append(f"{len(novos)} novo(s) registro(s) desde a última verificação.")
    achou = False
    for rotulo, padrao in ALERTAS:
        hits = [i for i in novos if re.search(padrao, f"{i['titulo']} {i['detalhe']}", re.I)]
        if hits:
            achou = True
            ult = hits[0]
            linhas.append(f"- ATENÇÃO — {rotulo}: {len(hits)} registro(s); mais recente em {fmt_data(ult['data'])} ({ult['titulo']}).")
    if not achou:
        linhas.append("- Nenhuma menção a edital, habilitação/divergência, prazo de 15 dias ou recurso nesta atualização.")
    linhas.append("Últimos registros:")
    for i in novos[:5]:
        linhas.append(f"- {fmt_data(i['data'])} · {i['fonte']} · {i['titulo']}")
    linhas.append("(Resumo gerado por regras automáticas, sem IA.)")
    return "\n".join(linhas)


def palavras_criticas(itens: list[dict]) -> list[str]:
    canon = {"edital": "edital", "intim": "intimação", "prazo": "prazo", "fal": "falência", "julg": "julgamento"}
    achadas: set[str] = set()
    for i in itens:
        for m in re.finditer(CRITICAS, f"{i['titulo']} {i['detalhe']}", re.I):
            w = m.group(0).lower()
            achadas.add(next(v for k, v in canon.items() if w.startswith(k)))
    return sorted(achadas)


def mensagem_advogado_regras(numero: str, dados: dict, itens: list[dict], palavras: list[str]) -> str:
    nome_adv = os.getenv("NOME_ADVOGADO") or NOME_ADVOGADO_PADRAO
    cliente = os.getenv("NOME_CLIENTE") or NOME_CLIENTE_PADRAO
    topo = sorted(itens, key=lambda i: i["data"], reverse=True)[:5]
    local = ", ".join(x for x in (dados.get("classe"), dados.get("orgao")) if x)
    linhas = [
        f"Prezado {nome_adv}, tudo bem?",
        "",
        f"O monitor automático de {cliente} detectou {len(itens)} novo(s) registro(s) no processo "
        f"{formatar_cnj(numero)}{f' ({local})' if local else ''}, com menção a: {', '.join(palavras) or 'movimentação'}.",
        "",
        "Últimos registros:",
        *[f"- {fmt_data(i['data'])} · {i['fonte']} · {i['titulo']}" for i in topo],
        "",
        "Poderia verificar se há prazo em curso ou alguma providência necessária (por exemplo, prazo de 15 dias, "
        "habilitação/divergência de crédito ou resposta a despacho)?",
        "",
        ("Painel com o histórico e o teor das publicações: " + url_pagina()) if publicar_texto()
        else "O teor integral das publicações segue logo abaixo desta mensagem.",
        "",
        "Atenciosamente,",
        f"Monitor de processos de {cliente} (mensagem automática)",
    ]
    return "\n".join(linhas)


def extrair_json(txt: str | None) -> dict | None:
    if not txt:
        return None
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt.strip(), flags=re.I)
    try:
        obj = json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", t, re.S)
        if not m:
            return None
        try:
            obj = json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
    return obj if isinstance(obj, dict) else None


def chamar_gemini(prompt: str) -> str | None:
    """Chama o Gemini pedindo JSON. Devolve o texto bruto ou None (sem chave/erro)."""
    chave = os.getenv("GEMINI_API_KEY")
    if not chave:
        return None
    modelo = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    for tentativa in (1, 2):
        try:
            from google import genai  # importado só se houver chave
            from google.genai import types

            cliente = genai.Client(api_key=chave)
            cfg = types.GenerateContentConfig(response_mime_type="application/json", temperature=0.2)
            resp = cliente.models.generate_content(model=modelo, contents=prompt, config=cfg)
            return (resp.text or "").strip() or None
        except Exception as e:  # noqa: BLE001
            log(f"AVISO: Gemini falhou (tentativa {tentativa}/2): {type(e).__name__}: {str(e)[:200]}")
            if tentativa == 1:
                time.sleep(ESPERA_RETRY)
    return None


def montar_prompt(numero: str, dados: dict, itens: list[dict], primeira: bool) -> str:
    nome_adv = os.getenv("NOME_ADVOGADO") or NOME_ADVOGADO_PADRAO
    cliente = os.getenv("NOME_CLIENTE") or NOME_CLIENTE_PADRAO
    contexto = os.getenv("CONTEXTO_CLIENTE", "").strip()
    blocos, usados = [], 0
    for i in sorted(itens, key=lambda x: x["data"], reverse=True)[:MAX_ITENS_IA]:
        grau = f" [{i['grau']}]" if i.get("grau") else ""
        b = f"[{fmt_data(i['data'])}] ({i['fonte']}{grau}) {i['titulo']}\n{i['detalhe'][:5000]}"
        if usados + len(b) > MAX_CHARS_IA and blocos:
            break
        blocos.append(b)
        usados += len(b)
    return (
        "Você é um assistente jurídico de apoio que analisa andamentos de processos do TJSP.\n"
        f"Processo: {formatar_cnj(numero)} — {dados.get('classe', '')} — {dados.get('orgao', '')}.\n"
        f"Cliente: {cliente}. Advogado: {nome_adv}. {contexto}\n"
        f"{'Esta é a carga inicial do histórico.' if primeira else 'São as novidades desde a última verificação.'}\n\n"
        "Responda SOMENTE com um objeto JSON (sem markdown) com exatamente estas chaves:\n"
        '- "resumo_cliente": string. Português simples para um leigo, até 180 palavras, com tópicos começando por "- ". '
        "Destaque, se existirem: edital de credores, habilitação/divergência de crédito, prazos (diga qual e até quando, "
        "se o texto permitir), julgamento de recurso. Não invente nada que não esteja nos textos; se algo for incerto, diga.\n"
        '- "notificar_advogado": booleano. true SOMENTE se a novidade exigir ciência ou ação jurídica do advogado '
        "(abertura de prazo, edital incluindo edital de credores na recuperação judicial, intimação com ordem ou prazo, "
        "julgamento de recurso, decisão relevante, petição da parte contrária). false para movimentos meramente "
        'burocráticos (ex.: certidão de remessa, distribuição interna, juntada de mero expediente).\n'
        f'- "mensagem_advogado": string. Se notificar_advogado=true, um e-mail objetivo e cordial endereçado ao {nome_adv}, '
        f"em nome do cliente {cliente}, explicando o evento detectado (data, tipo, órgão), formulando a pergunta técnica "
        "que ele precisa analisar (ex.: prazo de 15 dias, necessidade de habilitação/reserva de crédito, análise do "
        + (f"despacho), citando o link do painel {url_pagina()} e assinando como mensagem automática do monitor. "
           if publicar_texto() else
           "despacho), informando que o teor integral das publicações segue logo abaixo da mensagem (NÃO cite links) "
           "e assinando como mensagem automática do monitor. ")
        + "Se false, use string vazia.\n"
        "Não use formatação markdown dentro das strings.\n\n"
        "REGISTROS:\n" + "\n\n".join(blocos)
    )


def analisar_novidades(numero: str, dados: dict, itens: list[dict], primeira: bool) -> dict:
    """Resumo para o cliente + decisão/mensagem para o advogado (Gemini com fallback em regras)."""
    palavras = palavras_criticas(itens)
    obj = extrair_json(chamar_gemini(montar_prompt(numero, dados, itens, primeira)))
    resumo = str((obj or {}).get("resumo_cliente") or "").strip()
    if obj and resumo:
        notificar = obj.get("notificar_advogado")
        if isinstance(notificar, str):
            notificar = notificar.strip().lower() in ("true", "sim", "1")
        notificar = bool(notificar)
        msg = str(obj.get("mensagem_advogado") or "").strip()
        origem = "gemini"
        resumo += "\n(Resumo gerado por IA — Gemini.)"
    else:
        if obj is not None or os.getenv("GEMINI_API_KEY"):
            log("AVISO: resposta do Gemini ausente/inválida — usando regras.")
        resumo = resumo_regras(numero, dados, itens, primeira)
        notificar, msg, origem = bool(palavras), "", "regras"
    if notificar and not msg:
        msg = mensagem_advogado_regras(numero, dados, itens, palavras)
    if notificar and publicar_texto() and url_pagina() not in msg:
        msg += f"\n\nPainel: {url_pagina()}"
    return {"resumo_cliente": resumo, "notificar_advogado": notificar,
            "mensagem_advogado": msg if notificar else "", "origem": origem}


# --------------------------------------------------------------------------- HTML
def esc(s) -> str:
    return html.escape(str(s or ""), quote=True)


def linkificar(escapado: str) -> str:
    def sub(m):
        u, resto = m.group(1), ""
        while u and u[-1] in ".,;:)":
            resto, u = u[-1] + resto, u[:-1]
        return f'<a href="{u}">{u}</a>{resto}'
    return re.sub(r"(https?://[^\s<]+)", sub, escapado)


def texto_para_html(txt: str) -> str:
    out, em_lista = [], False
    for linha in (txt or "").splitlines():
        linha = linha.strip()
        if not linha:
            continue
        if linha.startswith("- "):
            if not em_lista:
                out.append("<ul>")
                em_lista = True
            out.append(f"<li>{linkificar(esc(linha[2:]))}</li>")
        else:
            if em_lista:
                out.append("</ul>")
                em_lista = False
            out.append(f"<p>{linkificar(esc(linha))}</p>")
    if em_lista:
        out.append("</ul>")
    return "\n".join(out)


def item_html(i: dict) -> str:
    link = ""
    if str(i.get("link", "")).startswith(("http://", "https://")):
        link = f' <a href="{esc(i["link"])}" target="_blank" rel="noopener">abrir ↗</a>'
    grau = f' <span class="tag g">[{esc(i["grau"])}]</span>' if i.get("grau") else ""
    corpo, d = "", i.get("detalhe") or ""
    if d:
        if i["fonte"] == "DJEN":
            corpo = f'<details><summary>Ler teor da publicação</summary><div class="teor">{esc(d)}</div></details>'
        else:
            corpo = f"<p>{esc(d[:600])}</p>"
    return (
        f'<li class="{"pub" if i["fonte"] == "DJEN" else "mov"}">'
        f'<time>{esc(fmt_data(i["data"]))}</time>'
        f'<div><strong>{esc(i["titulo"])}</strong> <span class="tag">{esc(i["fonte"])}</span>{grau}{link}{corpo}</div></li>'
    )


BADGES = {
    "novidade": ("Novidade", "b-novo"),
    "sem_novidade": ("Sem novidades", "b-ok"),
    "erro": ("Falha na consulta", "b-erro"),
    "vazio": ("Sem dados encontrados", "b-vazio"),
}

CSS = """
:root{--bg:#f5f6f8;--card:#fff;--tx:#1b2430;--mu:#5d6b7c;--bd:#e2e6ec;--ac:#1f5eff;--ok:#18794e;--no:#b45309;--er:#b42318}
@media(prefers-color-scheme:dark){:root{--bg:#0f141b;--card:#171e28;--tx:#e8edf3;--mu:#98a6b8;--bd:#273140;--ac:#6b96ff;--ok:#4cc38a;--no:#f5a524;--er:#ff6b5e}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:16px/1.55 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:1000px;margin:0 auto;padding:24px 16px 56px}
h1{font-size:1.6rem;margin:0 0 4px}h2{font-size:1.15rem;margin:36px 0 12px}
.sub{color:var(--mu);margin:0 0 24px}.grid{display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(min(100%,420px),1fr))}
.card{background:var(--card);border:1px solid var(--bd);border-radius:14px;padding:18px 20px}
.card h3{margin:0 0 2px;font-size:1.05rem}.num{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:.92rem}
.mu{color:var(--mu);font-size:.9rem}.badge{display:inline-block;padding:2px 10px;border-radius:99px;font-size:.78rem;font-weight:600;border:1px solid currentColor}
.b-novo{color:var(--no)}.b-ok{color:var(--ok)}.b-erro{color:var(--er)}.b-vazio{color:var(--mu)}
.resumo{margin-top:12px;padding:10px 14px;border-left:3px solid var(--ac);background:color-mix(in srgb,var(--ac) 7%,transparent);border-radius:6px;font-size:.95rem}
.resumo p,.resumo ul{margin:4px 0}.resumo ul{padding-left:20px}
ol.tl{list-style:none;margin:0;padding:0}ol.tl li{display:grid;grid-template-columns:118px 1fr;gap:12px;padding:10px 0;border-top:1px solid var(--bd)}
ol.tl li:first-child{border-top:0}time{color:var(--mu);font-size:.85rem}.tl p{margin:4px 0 0;font-size:.9rem;color:var(--mu);overflow-wrap:anywhere}
.tag{font-size:.72rem;color:var(--mu);border:1px solid var(--bd);border-radius:6px;padding:1px 6px;margin-left:4px}
.tag.g{color:var(--ac);border-color:var(--ac);font-weight:600}
.teor{white-space:pre-wrap;overflow-wrap:anywhere;margin-top:8px;padding:10px 12px;border:1px solid var(--bd);border-radius:8px;font-size:.88rem;color:var(--tx);background:color-mix(in srgb,var(--mu) 6%,transparent)}
li.pub strong{color:var(--ac)}a{color:var(--ac)}summary{cursor:pointer;color:var(--mu);font-size:.9rem}
footer{margin-top:40px;color:var(--mu);font-size:.82rem}
@media(max-width:560px){ol.tl li{grid-template-columns:1fr;gap:2px}}
"""


def renderizar_html(estado: dict) -> str:
    verif = estado.get("ultima_verificacao")
    quando = fmt_data(norm_data(verif)) + " (horário de Brasília)" if verif else "aguardando a primeira execução"
    cards, historicos = [], []
    for num, p in estado.get("processos", {}).items():
        d = p.get("dados", {})
        rotulo, cls = BADGES.get(p.get("status", "vazio"), BADGES["vazio"])
        itens = sorted(p.get("itens", []), key=lambda i: i["data"], reverse=True)
        ult_mov = (p.get("ultima_movimentacao") or {}).get("data")
        ult_pub = (p.get("ultima_publicacao") or {}).get("data")
        erros = "".join(f'<p class="mu">⚠ {esc(e)}</p>' for e in p.get("erros", []))
        ok_em = p.get("fontes_ok_em", {})
        consulta_ok = " · ".join(f"{esc(f)}: {esc(fmt_data(t))}" for f, t in ok_em.items())
        consulta_ok = f'<br>Última consulta bem-sucedida — {consulta_ok}' if consulta_ok else ""
        resumo = texto_para_html(p.get("resumo", "")) or '<p class="mu">Ainda sem resumo.</p>'
        resumo_dt = f' <span class="mu">({esc(fmt_data(p["resumo_data"]))})</span>' if p.get("resumo_data") else ""
        orgaos = d.get("orgaos") or {}
        if orgaos:
            local = " · ".join(f"[{esc(g)}] {esc(o)}" for g, o in sorted(orgaos.items()))
        else:
            local = esc(d.get("orgao", ""))
        cards.append(f"""
<article class="card">
  <h3>{esc(d.get('classe') or 'Processo')} <span class="badge {cls}">{rotulo}</span></h3>
  <div class="num">{esc(formatar_cnj(num))}</div>
  <div class="mu">{local}</div>
  <p class="mu">Última movimentação: {esc(fmt_data(ult_mov)) if ult_mov else '—'} · Última publicação: {esc(fmt_data(ult_pub)) if ult_pub else '—'}<br>
  Última novidade detectada: {esc(fmt_data(p['ultima_novidade'])) if p.get('ultima_novidade') else '—'}{consulta_ok}</p>
  {erros}
  <div class="resumo"><strong>Resumo{resumo_dt}</strong>{resumo}</div>
</article>""")
        visiveis, resto = itens[:20], itens[20:]
        lista = "".join(item_html(i) for i in visiveis) or '<li><div class="mu">Nenhum registro encontrado ainda.</div></li>'
        mais = ""
        if resto:
            mais = f'<details><summary>Ver mais {len(resto)} registro(s) antigos</summary><ol class="tl">{"".join(item_html(i) for i in resto)}</ol></details>'
        historicos.append(f"""
<section class="card" style="margin-top:16px">
  <h3>Histórico — <span class="num">{esc(formatar_cnj(num))}</span> <span class="mu">({len(itens)} registros)</span></h3>
  <ol class="tl">{lista}</ol>{mais}
</section>""")
    vazio = '<p class="mu">Nenhum processo monitorado ainda.</p>' if not cards else ""
    return f"""<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>Monitor de processos — TJSP</title>
<style>{CSS}</style></head><body><main>
<h1>Monitor de processos — TJSP</h1>
<p class="sub">Última verificação: <strong>{esc(quando)}</strong></p>
{vazio}<div class="grid">{''.join(cards)}</div>
<h2>Histórico cronológico</h2>
{''.join(historicos)}
<footer>Fontes: DataJud (CNJ) e DJEN/Comunica PJe. Dados informativos e sujeitos a atraso; não substituem a consulta oficial no TJSP nem a orientação do advogado.</footer>
</main></body></html>
"""


# --------------------------------------------------------------------------- e-mail
def resend_enviar(para: str, assunto: str, corpo_html: str, corpo_txt: str,
                  reply_to: str | None = None) -> tuple[bool, str]:
    chave = os.getenv("RESEND_API_KEY")
    if not chave:
        return False, "RESEND_API_KEY não configurada"
    payload = {"from": EMAIL_REMETENTE, "to": [para], "subject": assunto, "html": corpo_html, "text": corpo_txt}
    if reply_to:
        payload["reply_to"] = reply_to
    try:
        r = requisitar("POST", RESEND_URL, tentativas=2, timeout=30, espera=5,
                       headers={"Authorization": f"Bearer {chave}", "Content-Type": "application/json"},
                       json=payload)
    except requests.RequestException as e:
        return False, f"{type(e).__name__}: {str(e)[:200]}"
    if r.status_code >= 300:
        return False, f"HTTP {r.status_code}: {r.text[:300]}"
    return True, "ok"


def teor_publicacoes(itens: list[dict], max_itens: int = 5, max_chars: int = 8000) -> str:
    """Teor das publicações do DJEN (só em memória/e-mail; não vai para o painel por padrão)."""
    sel = [i for i in sorted(itens, key=lambda x: x["data"], reverse=True)
           if i.get("fonte") == "DJEN" and i.get("detalhe")][:max_itens]
    return "\n\n———\n\n".join(f"[{fmt_data(i['data'])}] {i['titulo']}\n{i['detalhe'][:max_chars]}" for i in sel)


def html_teor(teor: str) -> str:
    if not teor:
        return ""
    return ("<h4 style='margin:18px 0 6px'>Teor das publicações (DJEN)</h4>"
            "<div style='white-space:pre-wrap;border:1px solid #ddd;border-radius:8px;padding:10px 12px;"
            f"background:#fafafa;font-size:13px;overflow-wrap:anywhere'>{esc(teor)}</div>")


def enviar_emails(relatorios: list[dict]) -> None:
    if not os.getenv("RESEND_API_KEY"):
        log("AVISO: RESEND_API_KEY não configurada — e-mails NÃO enviados (o painel foi atualizado normalmente).")
        return
    link = url_pagina()
    destino = os.getenv("EMAIL_DESTINO") or EMAIL_DESTINO_PADRAO
    adv = os.getenv("EMAIL_ADVOGADO") or EMAIL_ADVOGADO_PADRAO
    nome_adv = os.getenv("NOME_ADVOGADO") or NOME_ADVOGADO_PADRAO

    blocos_html, blocos_txt = [], []
    for r in relatorios:
        cnj = formatar_cnj(r["numero"])
        teor = teor_publicacoes(r.get("itens", []))
        status, rascunho = "Sem necessidade de acionar o advogado.", ""
        if r["notificar_advogado"]:
            msg = r["mensagem_advogado"]
            if r["modo_teste"]:
                status = f"Rascunho do e-mail ao {nome_adv} (modo teste/primeira carga: NÃO foi enviado a ele)."
                rascunho = msg
            else:
                ok, det = resend_enviar(
                    adv, f"Monitor TJSP — processo {cnj}: ciência/análise necessária",
                    f"<div style='font:15px/1.5 system-ui,Arial,sans-serif;max-width:640px'>"
                    f"{texto_para_html(msg)}{html_teor(teor)}</div>",
                    msg + (f"\n\nTEOR DAS PUBLICAÇÕES (DJEN)\n\n{teor}" if teor else ""), reply_to=destino)
                if ok:
                    status = f"E-mail enviado ao {nome_adv} ({adv}); respostas chegam em {destino}."
                    log(f"E-mail ao advogado enviado ({cnj}).")
                else:
                    log(f"AVISO: envio ao advogado bloqueado/falhou ({cnj}): {det}")
                    status = (f"NÃO consegui enviar ao {nome_adv} ({det[:160]}). "
                              "No plano de testes do Resend só é possível enviar para o próprio e-mail da conta. "
                              "Rascunho abaixo para você encaminhar:")
                    rascunho = msg
        blocos_html.append(
            f"<h3 style='margin:20px 0 2px'>{esc(r['rotulo'])}</h3>"
            f"<div style='font-family:monospace;color:#555'>{esc(cnj)}</div>"
            f"<div style='margin-top:6px'>{texto_para_html(r['resumo_cliente'])}</div>"
            f"<p style='color:#555;font-size:13px'><strong>Advogado:</strong> {esc(status)}</p>"
            + (f"<div style='white-space:pre-wrap;border:1px solid #ddd;border-radius:8px;padding:10px 12px;"
               f"background:#fafafa;font-size:14px'>{linkificar(esc(rascunho))}</div>" if rascunho else "")
            + html_teor(teor))
        blocos_txt.append(f"{r['rotulo']}\n{cnj}\n{r['resumo_cliente']}\nAdvogado: {status}"
                          + (f"\n---\n{rascunho}\n---" if rascunho else "")
                          + (f"\n\nTEOR DAS PUBLICAÇÕES (DJEN)\n\n{teor}" if teor else ""))

    if all(r["primeira"] for r in relatorios):
        assunto = "Monitor TJSP ativo — primeira verificação"
    elif all(r["modo_teste"] for r in relatorios):
        assunto = "[TESTE] Reprocessamento do Monitor TJSP"
    else:
        assunto = f"Novidade em {len(relatorios)} processo(s) do TJSP"
    corpo_html = (
        "<div style='font:15px/1.5 system-ui,Arial,sans-serif;max-width:640px'>" + "".join(blocos_html)
        + (f"<p style='margin-top:22px'><a href='{esc(link)}' style='background:#1f5eff;color:#fff;padding:10px 16px;"
           f"border-radius:8px;text-decoration:none'>Abrir painel completo</a></p>" if link else "")
        + "</div>")
    corpo_txt = "\n\n".join(blocos_txt) + (f"\n\nPainel completo: {link}" if link else "")
    ok, det = resend_enviar(destino, assunto, corpo_html, corpo_txt)
    log(f"E-mail enviado para {destino}." if ok else f"AVISO: falha ao enviar o resumo ao cliente: {det}")


# --------------------------------------------------------------------------- estado / main
def carregar_estado() -> dict:
    if ARQ_ESTADO.exists():
        try:
            return json.loads(ARQ_ESTADO.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log("AVISO: estado.json corrompido; começando do zero.")
    return {"ultima_verificacao": None, "processos": {}}


def ler_lista() -> list[str]:
    brutos = [x.strip() for x in os.getenv("PROCESSOS_LISTA", "").split(",") if x.strip()]
    vistos: list[str] = []
    for b in brutos:
        d = so_digitos(b)
        if len(d) != 20:
            log(f"AVISO: '{b}' não tem 20 dígitos (padrão CNJ) — ignorado.")
        elif d not in vistos:
            vistos.append(d)
    return vistos


def ponteiro(itens: list[dict], fonte: str) -> dict | None:
    sel = sorted((i for i in itens if i["fonte"] == fonte), key=lambda i: i["data"], reverse=True)
    return {"id": sel[0]["id"], "data": sel[0]["data"]} if sel else None


def main() -> int:
    estado = carregar_estado()
    lista = ler_lista()
    if not lista:
        log("ERRO: defina o Secret/variável PROCESSOS_LISTA (números separados por vírgula).")
        return 1

    forcar = env_bool("FORCAR_REPROCESSAMENTO")
    if forcar:
        log(f"Reprocessamento forçado: se não houver novidade real, os {REPROCESSAR_ULTIMOS} registros "
            "mais recentes serão reanalisados em modo teste (advogado NÃO é acionado).")
    agora_iso = agora().strftime("%Y-%m-%dT%H:%M:%S")
    anteriores = estado.get("processos", {})
    novos_estado: dict = {}
    relatorios: list[dict] = []
    total_falhas = 0

    for idx, num in enumerate(lista):
        if idx:
            time.sleep(5)  # evita 429 (limite de requisições) do DataJud
        antigo = anteriores.get(num, {})
        primeira = not antigo.get("inicializado")
        coletados: list[dict] = []
        dados = antigo.get("dados", {})
        fontes_ok_em = dict(antigo.get("fontes_ok_em", {}))
        erros: list[str] = []
        fontes_ok = 0
        encontrado_dj = False

        try:
            dj = consultar_datajud(num)
            coletados += dj["itens"]
            dados = dj["dados"] or dados
            encontrado_dj = dj["encontrado"]
            fontes_ok += 1
            fontes_ok_em["DataJud"] = agora_iso
        except Exception as e:  # noqa: BLE001
            dica = ""
            if "401" in str(e):
                dica = (" Chave recusada: confira a chave atual em datajud-wiki.cnj.jus.br/api-publica/acesso "
                        "e defina DATAJUD_API_KEY.")
            erros.append(f"DataJud falhou — dados anteriores preservados ({type(e).__name__}: {str(e)[:120]}).{dica}")
            log(f"AVISO: {formatar_cnj(num)}: {erros[-1]}")
        try:
            coletados += consultar_djen(num)
            fontes_ok += 1
            fontes_ok_em["DJEN"] = agora_iso
        except Exception as e:  # noqa: BLE001
            erros.append(f"DJEN falhou — dados anteriores preservados ({type(e).__name__}: {str(e)[:120]})")
            log(f"AVISO: {formatar_cnj(num)}: {erros[-1]}")

        if fontes_ok == 0:  # nada consultado: preserva tudo o que já existia
            total_falhas += 1
            log(f"{formatar_cnj(num)}: falha em todas as fontes -> {erros}")
            manter = dict(antigo) if antigo else {"itens": [], "dados": {}}
            manter.update(status="erro", erros=erros)
            novos_estado[num] = manter
            continue

        conhecidos = {i["id"] for i in antigo.get("itens", [])}
        reais = [i for i in coletados if i["id"] not in conhecidos]
        if reais:
            analisar, modo_teste = reais, primeira
        elif forcar and coletados:
            analisar = sorted(coletados, key=lambda i: i["data"], reverse=True)[:REPROCESSAR_ULTIMOS]
            modo_teste = True
        else:
            analisar, modo_teste = [], False

        # Mescla: nunca apaga histórico; completa o teor de registros já conhecidos.
        todos = {i["id"]: dict(i) for i in antigo.get("itens", [])}
        for i in coletados:
            if i["id"] not in todos:
                todos[i["id"]] = dict(i)
            else:
                if not todos[i["id"]].get("detalhe") and i.get("detalhe"):
                    todos[i["id"]]["detalhe"] = i["detalhe"]
                if not todos[i["id"]].get("link") and i.get("link"):
                    todos[i["id"]]["link"] = i["link"]
        itens = sorted(todos.values(), key=lambda i: i["data"], reverse=True)[:MAX_ITENS_POR_PROCESSO]
        if not publicar_texto():  # PUBLICAR_TEXTO=0: não grava teor nem links no repositório
            itens = [{**i, "detalhe": "", "link": ""} for i in itens]

        entrada = {
            "inicializado": True,
            "dados": dados,
            "itens": itens,
            "ultima_movimentacao": ponteiro(itens, "DataJud"),
            "ultima_publicacao": ponteiro(itens, "DJEN"),
            "erros": erros,
            "fontes_ok_em": fontes_ok_em,
            "resumo": antigo.get("resumo", ""),
            "resumo_data": antigo.get("resumo_data"),
            "ultima_novidade": antigo.get("ultima_novidade"),
            "status": "sem_novidade" if (itens or encontrado_dj) else "vazio",
        }
        if reais:
            entrada["ultima_novidade"] = agora_iso
            entrada["status"] = "novidade"

        if analisar:
            # --- só aqui é permitido gastar IA e enviar e-mail ---
            analise = analisar_novidades(num, dados, analisar, primeira)
            publico = analise["resumo_cliente"] if (publicar_texto() and analise["origem"] == "gemini") \
                else resumo_regras(num, dados, analisar, primeira)
            entrada.update(resumo=publico, resumo_data=agora_iso)
            rotulo = (dados.get("classe") or "Processo") + (f" — {dados.get('orgao')}" if dados.get("orgao") else "")
            relatorios.append({"numero": num, "rotulo": rotulo, "primeira": primeira, "modo_teste": modo_teste,
                               "itens": analisar, **analise})
            log(f"{formatar_cnj(num)}: {len(analisar)} registro(s) analisado(s) "
                f"({len(reais)} novo(s){', primeira execução' if primeira else ''}); origem={analise['origem']}; "
                f"notificar_advogado={analise['notificar_advogado']}{' [modo teste]' if modo_teste else ''}.")
        elif primeira:
            resumo = "Carga inicial concluída, mas nenhum registro foi encontrado nas fontes consultadas ainda."
            entrada.update(resumo=resumo, resumo_data=agora_iso, status="vazio")
            relatorios.append({"numero": num, "rotulo": "Processo", "primeira": True, "modo_teste": True,
                               "itens": [], "resumo_cliente": resumo, "notificar_advogado": False,
                               "mensagem_advogado": "", "origem": "regras"})
            log(f"{formatar_cnj(num)}: primeira execução sem registros.")
        else:
            log(f"{formatar_cnj(num)}: sem novidades.")
        novos_estado[num] = entrada

    estado["processos"] = novos_estado
    estado["ultima_verificacao"] = agora_iso
    ARQ_ESTADO.parent.mkdir(parents=True, exist_ok=True)
    ARQ_ESTADO.write_text(json.dumps(estado, ensure_ascii=False, indent=1), encoding="utf-8")
    ARQ_HTML.parent.mkdir(parents=True, exist_ok=True)
    ARQ_HTML.write_text(renderizar_html(estado), encoding="utf-8")
    log("estado.json e docs/index.html atualizados.")

    if relatorios:
        enviar_emails(relatorios)
    else:
        log("Sem novidades em nenhum processo: nenhuma IA chamada e nenhum e-mail enviado.")

    return 1 if total_falhas == len(lista) else 0


if __name__ == "__main__":
    sys.exit(main())
