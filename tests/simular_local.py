#!/usr/bin/env python3
"""Simulação offline (sem internet e sem chaves reais). Valida: trava de novidades, retry,
G1/G2, teor do DJEN, triagem do Gemini, e-mail ao advogado (+ bloqueio do Resend),
reprocessamento e preservação de histórico.  Uso:  python tests/simular_local.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import monitor as m  # noqa: E402

m.time.sleep = lambda s: None  # sem esperas nos testes
PREVIA = Path(__file__).resolve().parent / "previa"
tmp = Path(tempfile.mkdtemp())
m.ARQ_ESTADO = tmp / "estado.json"
m.ARQ_HTML = PREVIA / "index.html"
os.environ["PROCESSOS_LISTA"] = "4002621-87.2026.8.26.0260, 4000992-31.2026.8.26.0405"
os.environ["RESEND_API_KEY"] = "re_teste"
os.environ["GEMINI_API_KEY"] = "g_teste"
os.environ.pop("FORCAR_REPROCESSAMENTO", None)
os.environ.pop("PUBLICAR_TEXTO", None)

ADV, USER = "marcelobadv@gmail.com", "smurillodias@gmail.com"
rastro = {"gemini": 0, "emails": []}
gemini_resposta = {"valor": None}
resend_bloqueia = {"valor": False}


def fake_gemini(prompt):
    rastro["gemini"] += 1
    return gemini_resposta["valor"]


def fake_resend(para, assunto, corpo_html, corpo_txt, reply_to=None):
    rastro["emails"].append({"para": para, "assunto": assunto, "txt": corpo_txt, "reply_to": reply_to})
    if para == ADV and resend_bloqueia["valor"]:
        return False, "HTTP 403: You can only send testing emails to your own email address"
    return True, "ok"


m.chamar_gemini, m.resend_enviar = fake_gemini, fake_resend


def zerar():
    rastro["gemini"] = 0
    rastro["emails"].clear()


def mov(i, grau, data, nome):
    return {"id": f"dj-{i}", "fonte": "DataJud", "grau": grau, "data": data, "titulo": nome, "detalhe": "", "link": ""}


base = [mov(1, "G1", "2026-03-05T00:00:00", "Distribuição"), mov(2, "G2", "2026-06-17T10:00:00", "Remessa ao 2º grau")]
djen = [{"id": "dn-1", "fonte": "DJEN", "grau": "", "data": "2026-05-13T00:00:00",
         "titulo": "Intimação — UPJ Osasco", "detalhe": "Vistos.\nManifeste-se o autor no prazo de 15 dias.", "link": "https://x.test/1"}]
extra_dj = []
dados = {"classe": "Procedimento Comum", "orgao": "Câmara", "graus": ["G1", "G2"], "orgaos": {"G1": "UPJ Osasco", "G2": "35ª Câmara"}}


def ok_datajud(d):
    return {"dados": dados, "itens": list(base), "encontrado": True}


def ok_djen(d):
    return [dict(i) for i in djen] + [dict(i) for i in extra_dj]


ORIG_DATAJUD = m.consultar_datajud
m.consultar_datajud, m.consultar_djen = ok_datajud, ok_djen

# ---- 1ª execução: modo teste (advogado NÃO recebe), Gemini sugere notificar
gemini_resposta["valor"] = json.dumps({"resumo_cliente": "- Prazo de 15 dias aberto.", "notificar_advogado": True,
                                       "mensagem_advogado": "Dr. Marcelo, há prazo de 15 dias. Painel: https://smmds.github.io/monitor-tjsp/"})
assert m.main() == 0
assert not any(e["para"] == ADV for e in rastro["emails"]), "1ª carga não pode acionar o advogado"
assert [e["para"] for e in rastro["emails"]] == [USER]
assert "Rascunho" in rastro["emails"][0]["txt"]
print("OK: 1ª execução -> só e-mail ao cliente, com rascunho do advogado")

# ---- 2ª execução sem novidades: trava
zerar()
assert m.main() == 0
assert rastro["gemini"] == 0 and rastro["emails"] == [], rastro
print("OK: sem novidades -> nenhuma IA, nenhum e-mail")

# ---- novidade real + Gemini diz notificar=true -> advogado + cliente
zerar()
extra_dj.append({"id": "dn-2", "fonte": "DJEN", "grau": "", "data": "2026-12-09T00:00:00",
                 "titulo": "Intimação — 35ª Câmara", "detalhe": "Edital de credores. Prazo de 15 dias.", "link": ""})
assert m.main() == 0
paras = [e["para"] for e in rastro["emails"]]
assert paras == [ADV, ADV, USER], paras  # 1 e-mail ao advogado por processo
assert rastro["emails"][0]["reply_to"] == USER
assert "TEOR DAS PUBLICAÇÕES" in rastro["emails"][0]["txt"] and "Edital de credores" in rastro["emails"][0]["txt"]
assert "Edital de credores" in rastro["emails"][-1]["txt"]  # e-mail do cliente também leva o teor
print("OK: novidade relevante -> e-mail ao advogado (reply_to = cliente) + resumo ao cliente")

# ---- Gemini diz notificar=false -> só cliente
zerar()
extra_dj.append({"id": "dn-3", "fonte": "DJEN", "grau": "", "data": "2026-12-10T00:00:00",
                 "titulo": "Lista de distribuição — Gab. 05", "detalhe": "Distribuído internamente.", "link": ""})
gemini_resposta["valor"] = json.dumps({"resumo_cliente": "Apenas distribuição interna.", "notificar_advogado": False,
                                       "mensagem_advogado": ""})
assert m.main() == 0
assert [e["para"] for e in rastro["emails"]] == [USER]
print("OK: movimento burocrático -> advogado não é acionado")

# ---- Resend bloqueia o advogado -> rascunho vai para o cliente
zerar()
resend_bloqueia["valor"] = True
extra_dj.append({"id": "dn-4", "fonte": "DJEN", "grau": "", "data": "2026-12-11T00:00:00",
                 "titulo": "Intimação — 35ª Câmara", "detalhe": "Acórdão publicado. Julgamento do recurso.", "link": ""})
gemini_resposta["valor"] = json.dumps({"resumo_cliente": "Recurso julgado.", "notificar_advogado": True,
                                       "mensagem_advogado": "Dr. Marcelo, o recurso foi julgado. Pode analisar?"})
assert m.main() == 0
assert [e["para"] for e in rastro["emails"]] == [ADV, ADV, USER]
assert "NÃO consegui enviar" in rastro["emails"][-1]["txt"] and "o recurso foi julgado" in rastro["emails"][-1]["txt"]
resend_bloqueia["valor"] = False
print("OK: Resend bloqueou o advogado -> rascunho segue no e-mail do cliente")

# ---- Gemini inválido -> regras (palavras críticas notificam)
zerar()
gemini_resposta["valor"] = "isto não é json"
extra_dj.append({"id": "dn-5", "fonte": "DJEN", "grau": "", "data": "2026-12-12T00:00:00",
                 "titulo": "Intimação — 35ª Câmara", "detalhe": "Prazo para contrarrazões.", "link": ""})
assert m.main() == 0
assert [e["para"] for e in rastro["emails"]] == [ADV, ADV, USER]
print("OK: Gemini inválido -> regras com palavras críticas acionam o advogado")

# ---- reprocessamento forçado sem novidade real: teste, advogado não é acionado
zerar()
os.environ["FORCAR_REPROCESSAMENTO"] = "true"
gemini_resposta["valor"] = json.dumps({"resumo_cliente": "Reprocessado.", "notificar_advogado": True,
                                       "mensagem_advogado": "Dr. Marcelo, teste."})
assert m.main() == 0
assert rastro["gemini"] == 2 and [e["para"] for e in rastro["emails"]] == [USER], rastro
assert rastro["emails"][0]["assunto"].startswith("[TESTE]")
os.environ.pop("FORCAR_REPROCESSAMENTO")
print("OK: reprocessamento forçado -> Gemini roda, advogado NÃO recebe, assunto [TESTE]")

# ---- falha parcial (DJEN 403): preserva histórico e mostra aviso
zerar()
estado_antes = json.loads(m.ARQ_ESTADO.read_text(encoding="utf-8"))
n_antes = {k: len(v["itens"]) for k, v in estado_antes["processos"].items()}


def djen_cai(d):
    raise RuntimeError("403 Forbidden")


m.consultar_djen = djen_cai
assert m.main() == 0
estado_dep = json.loads(m.ARQ_ESTADO.read_text(encoding="utf-8"))
assert {k: len(v["itens"]) for k, v in estado_dep["processos"].items()} == n_antes
assert any("preservados" in e for v in estado_dep["processos"].values() for e in v["erros"])
assert rastro["gemini"] == 0 and rastro["emails"] == []
print("OK: DJEN fora do ar -> histórico preservado, aviso no painel, sem e-mail")

# ---- Privacidade: por padrão o teor NÃO vai ao estado.json nem ao painel
m.consultar_djen = ok_djen
assert m.main() == 0
estado_txt = m.ARQ_ESTADO.read_text(encoding="utf-8")
html_txt = m.ARQ_HTML.read_text(encoding="utf-8")
assert "Manifeste-se o autor" not in estado_txt and "Manifeste-se o autor" not in html_txt
assert "Ler teor da publicação" not in html_txt and "[G2]" in html_txt and "[G1]" in html_txt
assert all(not i.get("detalhe") and not i.get("link") for v in json.loads(estado_txt)["processos"].values() for i in v["itens"])
print("OK: padrão = sem teor no repositório/painel (só título, data, órgão, [G1]/[G2])")

# ---- PUBLICAR_TEXTO=1: teor aparece dentro de <details>
os.environ["PUBLICAR_TEXTO"] = "1"
assert m.main() == 0
html_txt = m.ARQ_HTML.read_text(encoding="utf-8")
assert "Ler teor da publicação" in html_txt and "Manifeste-se o autor" in html_txt
os.environ.pop("PUBLICAR_TEXTO")
print("OK: PUBLICAR_TEXTO=1 mostra o teor em <details>")
assert m.main() == 0 and "Manifeste-se o autor" not in m.ARQ_HTML.read_text(encoding="utf-8")
print("OK: voltando ao padrão, o teor sai do painel e do estado")

# ---- retry: 504, 504, 200
import requests  # noqa: E402


class R:
    def __init__(self, s):
        self.status_code = s
        self.text = ""


chamadas = []


def req(metodo, url, **kw):
    chamadas.append(kw.get("timeout"))
    return R(504 if len(chamadas) < 3 else 200)


m.requests.request = req
assert m.requisitar("GET", "https://exemplo.test").status_code == 200 and chamadas == [60, 60, 60]
chamadas.clear()
m.requests.request = lambda *a, **k: (chamadas.append(1), R(504))[1]
try:
    m.requisitar("GET", "https://exemplo.test")
    raise SystemExit("deveria falhar")
except requests.HTTPError:
    assert len(chamadas) == 3
print("OK: retry 3x com timeout=60 (504 recuperável; falha após 3)")

# ---- DataJud: junta G1 e G2
class J:
    status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        mv = lambda c, d, n: {"codigo": c, "dataHora": d, "nome": n}  # noqa: E731
        return {"hits": {"hits": [
            {"_source": {"grau": "G1", "orgaoJulgador": {"nome": "UPJ"}, "dataHoraUltimaAtualizacao": "2026-06-01T00:00:00Z",
                         "classe": {"nome": "Proc"}, "movimentos": [mv(1, "2026-03-01T10:00:00.000Z", "Distribuição")]}},
            {"_source": {"grau": "G2", "orgaoJulgador": {"nome": "Câmara"}, "dataHoraUltimaAtualizacao": "2026-12-01T00:00:00Z",
                         "classe": {"nome": "Apelação"}, "movimentos": [mv(2, "2026-12-01T09:00:00.000Z", "Conclusos")]}}]}}


m.requisitar = lambda *a, **k: J()
r = ORIG_DATAJUD("40009923120268260405")
assert sorted(i["grau"] for i in r["itens"]) == ["G1", "G2"] and r["dados"]["orgaos"] == {"G1": "UPJ", "G2": "Câmara"}
print("OK: DataJud une movimentos de G1 e G2")
print("Prévia gerada em", m.ARQ_HTML)
