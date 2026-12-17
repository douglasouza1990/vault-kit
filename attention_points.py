#!/usr/bin/env python3
"""
attention_points.py — Converte as objeções do recheck em "Pontos de atenção"
dentro das notas.

O recheck produziu 2 tipos de objeção misturados:
  MATERIAL  — comportamento real do código que engana quem lê a descrição
              (filtro omitido que muda o resultado, ramo que falha em silêncio,
              rótulo técnico errado). Vale alertar na nota.
  PEDANTE   — rigor formal sem consequência prática (a definition isolada não
              prova algo que o catálogo prova; nuance de redação). Fica só no
              relatório.

Este script classifica cada objeção com LLM (claude -p) e grava as materiais em
<vault>/attention.json, que o vault.py injeta na nota como
"## Pontos de atenção verificados".

Uso:
  python attention_points.py --target NAME [--dry-run] [--limit N]
"""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import vault  # noqa: E402
from refresh_descriptions import ask, get_client, UsageLimit  # noqa: E402

PROMPT = """Você classifica objeções feitas por um verificador de documentação de banco.

Para CADA objeção abaixo sobre o objeto PostgreSQL `{key}`, decida:

- "material": descreve comportamento real do código que quem lê a descrição não
  saberia e que muda decisão — filtro/condição omitido que altera o resultado,
  ramo que retorna vazio silenciosamente, efeito colateral não documentado,
  rótulo técnico incorreto que engana (ex.: chamar ILIKE de full-text), número
  concreto errado (contagem de colunas, de chaves).
- "pedante": rigor formal sem consequência prática — a definition isolada não
  provar algo verificável em outro lugar, preferência de redação, detalhe que
  não muda o entendimento de quem vai usar ou alterar o objeto.

Responda APENAS com JSON válido, sem cerca de markdown, no formato:
{{"veredictos": [{{"i": 0, "classe": "material", "resumo": "<a objeção em 1 frase direta, no imperativo informativo, para virar alerta na nota>"}}, ...]}}

O campo "resumo" só importa para as materiais; para pedantes pode ser "".

OBJEÇÕES:
{issues}"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", default=next(iter(vault.TARGETS), None), choices=list(vault.TARGETS))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int)
    args = ap.parse_args()

    client = get_client()
    vault.set_target(args.target)
    vault_dir = vault.VAULT_DIR
    state_f = vault_dir / "recheck_state.json"
    if not state_f.exists():
        sys.exit(f"não encontrei {state_f} — rode o recheck antes")

    done = json.loads(state_f.read_text(encoding="utf-8")).get("done", {})
    refuted = {k: d["issues"] for k, d in done.items() if not d.get("ok") and d.get("issues")}
    print(f"[{args.target}] objetos com objeção: {len(refuted)}")
    if args.dry_run:
        for k, iss in list(refuted.items())[:5]:
            print(f"  {k}: {len(iss)} objeção(ões)")
        return

    out_f = vault_dir / "attention.json"
    attention = json.loads(out_f.read_text(encoding="utf-8")) if out_f.exists() else {}
    todo = [k for k in sorted(refuted) if k not in attention]
    if args.limit:
        todo = todo[:args.limit]
    print(f"a classificar: {len(todo)}")

    mat_total = 0
    for i, k in enumerate(todo, 1):
        issues = refuted[k]
        numbered = "\n".join(f"[{n}] {t}" for n, t in enumerate(issues))
        try:
            raw = ask(client, PROMPT.format(key=k, issues=numbered), max_tokens=1500)
        except UsageLimit as e:
            print(f"\nABORTADO em {k}: {e}")
            break
        except Exception as e:  # noqa: BLE001
            print(f"  [{i}/{len(todo)}] {k} FALHOU: {str(e)[:90]}", flush=True)
            continue
        raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
        verdicts = None
        try:
            verdicts = json.loads(raw).get("veredictos", [])
        except json.JSONDecodeError:
            # o modelo às vezes embrulha o JSON em prosa — extrai o objeto externo
            m = re.search(r"\{.*\}", raw, re.S)
            if m:
                try:
                    verdicts = json.loads(m.group(0)).get("veredictos", [])
                except json.JSONDecodeError:
                    verdicts = None
        if verdicts is None:
            print(f"  [{i}/{len(todo)}] {k}: resposta não-JSON, pulando", flush=True)
            continue

        materiais = [v["resumo"].strip() for v in verdicts
                     if v.get("classe") == "material" and (v.get("resumo") or "").strip()]
        if materiais:
            attention[k] = materiais
            mat_total += len(materiais)
        else:
            attention[k] = []          # marca como classificado, sem alerta
        out_f.write_text(json.dumps(attention, indent=1, ensure_ascii=False), encoding="utf-8")
        print(f"  [{i}/{len(todo)}] {k}: {len(materiais)} material / {len(issues)} objeções", flush=True)

    com_alerta = sum(1 for v in attention.values() if v)
    print(f"\nClassificados: {len(attention)} | com ponto de atenção: {com_alerta} | alertas: {mat_total}")
    print(f"Gravado: {out_f} — rode vault.py relink para aplicar nas notas")


if __name__ == "__main__":
    main()
