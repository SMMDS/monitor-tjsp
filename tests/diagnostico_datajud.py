#!/usr/bin/env python3
"""Diagnóstico do DataJud: mostra TODOS os registros (G1, G2...) que a API devolve para um processo.
Uso:  python tests\\diagnostico_datajud.py 4000992-31.2026.8.26.0405
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import monitor as m  # noqa: E402

if len(sys.argv) < 2:
    sys.exit("Informe o número do processo.")
digitos = re.sub(r"\D", "", sys.argv[1])
import os  # noqa: E402

# Usa DATAJUD_API_KEY (se definida) ou o 2º argumento; senão, a chave pública embutida no monitor.
chave = (sys.argv[2] if len(sys.argv) > 2 else os.getenv("DATAJUD_API_KEY") or m.DATAJUD_CHAVE_PUBLICA)
chave = chave.replace("APIKey", "").strip()
print("Chave usada (início):", chave[:8] + "…")

for rotulo, consulta in (
    ("match numeroProcesso", {"match": {"numeroProcesso": digitos}}),
    ("term numeroProcesso", {"term": {"numeroProcesso.keyword": digitos}}),
):
    print(f"\n=== Consulta: {rotulo} ===")
    try:
        r = m.requisitar("POST", m.DATAJUD_URL, tentativas=2,
                         headers={"Authorization": f"APIKey {chave}", "Content-Type": "application/json"},
                         json={"size": 20, "query": consulta})
        print("HTTP", r.status_code)
        corpo = r.json()
    except Exception as e:  # noqa: BLE001
        print("FALHOU:", type(e).__name__, str(e)[:200])
        continue
    hits = corpo.get("hits", {}).get("hits", [])
    print("total:", corpo.get("hits", {}).get("total"), "| registros devolvidos:", len(hits))
    for n, h in enumerate(hits, 1):
        s = h.get("_source", {})
        movs = s.get("movimentos") or []
        print(f"\n[{n}] grau={s.get('grau')!r} tribunal={s.get('tribunal')!r} sistema={(s.get('sistema') or {}).get('nome')!r}")
        print(f"    classe={(s.get('classe') or {}).get('nome')!r} órgão={(s.get('orgaoJulgador') or {}).get('nome')!r}")
        print(f"    ajuizamento={s.get('dataAjuizamento')!r} última atualização={s.get('dataHoraUltimaAtualizacao')!r}")
        print(f"    movimentos: {len(movs)}")
        for mv in sorted(movs, key=lambda x: str(x.get("dataHora")), reverse=True)[:3]:
            print(f"      - {mv.get('dataHora')} · {mv.get('nome')}")
    if not hits:
        print("(nenhum registro: o DataJud não tem este processo nesta consulta)")
