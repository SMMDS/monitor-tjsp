# Monitor de processos do TJSP

Consulta o DataJud (CNJ) e o DJEN (Comunica PJe) 3x por semana via GitHub Actions, publica um
painel no GitHub Pages (`/docs`) e avisa por e-mail (Resend) só quando há novidade.

- Sem novidades: não chama IA e não envia e-mail (só atualiza a data da verificação).
- Com novidades: resumo pelo Gemini (se `GEMINI_API_KEY` existir) ou por regras em Python.
- Sem `RESEND_API_KEY`: só registra aviso no log; o painel é atualizado normalmente.

## Secrets (Settings > Secrets and variables > Actions)

| Secret | Obrigatório | O que é |
|---|---|---|
| `PROCESSOS_LISTA` | sim | Números CNJ separados por vírgula |
| `RESEND_API_KEY` | não | Chave do Resend (e-mail) |
| `GEMINI_API_KEY` | não | Chave do Google AI Studio (resumo por IA) |
| `DATAJUD_API_KEY` | não | Só se o CNJ trocar a chave pública |

## Testar offline

    pip install -r requirements.txt
    python tests/simular_local.py      # prévia em tests/previa/index.html

## Limites a conhecer

- DataJud traz metadados e nomes de movimentos, não o texto das decisões.
- O DJEN cobre comunicações do PJe; processos do TJSP que tramitam no e-SAJ podem não aparecer ali.
- O painel do GitHub Pages em repositório gratuito é público (tem `noindex`, mas quem tiver o link vê).
