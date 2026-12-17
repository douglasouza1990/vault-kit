#!/usr/bin/env python3
"""
refresh_descriptions.py — Mantém as descrições dos vaults em dia via LLM,
com o mesmo protocolo usado na criação: escritor lê a definition completa e
redige; verificador adversarial tenta refutar; só o texto aprovado (ou a versão
corrigida pelo verificador) é gravado.

Comandos:
  refresh   Reescreve descrições DEFASADAS (def_md5 divergente) e preenche as
            AUSENTES (objeto com código e sem descrição). Grava em
            descriptions.json com o hash novo.
  diff      Compara dois targets e narra, para cada objeto com mesmo nome e
            definition diferente, o que mudou de um para o outro.
            Saída: <vault_b>/diff_<a>_vs_<b>.md
  audit     Re-verifica adversarialmente uma amostra aleatória de descrições já
            existentes; grava divergências encontradas em audit_report.md e
            registra na errata as que forem refutadas.

Uso:
  python refresh_descriptions.py refresh --target NAME [--limit N] [--dry-run]
  python refresh_descriptions.py diff --from repo --to NAME
  python refresh_descriptions.py audit --target NAME --sample 20

Backend LLM: CLI `claude -p` (headless), que usa a assinatura Claude Code já
existente — sem cobrança por token de API. Nenhuma API key é necessária.
Regra inegociável: descrições 100% fiéis ao código, zero inferência de negócio.
"""

import argparse
import hashlib
import html
import json
import random
import re
import os
import subprocess
import vault_config
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import vault  # noqa: E402

CLAUDE_BIN = vault_config.claude_bin()
LLM_TIMEOUT = 600  # segundos por chamada (definitions de 250k chars são lentas)
# Trabalho em lote usa Sonnet: cota bem maior que Fable/Opus na assinatura e
# suficiente para leitura de SQL. Sobrescreva com --model se precisar.
LLM_MODEL = "sonnet"


class UsageLimit(RuntimeError):
    """Cota do modelo esgotada — abortar em vez de marcar tudo como falha."""

FIDELITY_RULES = """REGRAS INEGOCIÁVEIS (violar invalida o trabalho):
1. Só fatos verificáveis no código: parâmetros (nome/tipo), tabelas lidas (FROM/JOIN),
   tabelas escritas (INSERT/UPDATE/DELETE/TRUNCATE), filtros WHERE relevantes,
   agregações/janelas/CTEs principais, retorno, loops/condicionais estruturais,
   procedures chamadas (CALL/PERFORM).
2. PROIBIDO inferir propósito de negócio. Proibidas as palavras "provavelmente",
   "parece", "serve para", "usado para", "com o objetivo de" — exceto citando
   comentário literal do código ("comentário no código diz: ...").
3. SQL dinâmico (EXECUTE format/string montada): dizer explicitamente "usa SQL
   dinâmico; as tabelas acessadas não são totalmente determináveis estaticamente"
   e citar os fragmentos literais visíveis.
4. Wikilink [[nome]] SOMENTE para tabelas/views/procedures reais do banco. NUNCA
   para CTEs, aliases, tabelas temporárias ou funções built-in (esses vão em `crase`).
5. O que não for determinável pelo código: escrever "não determinável pelo código".
6. Ler a definition ATÉ O FIM antes de escrever. Prosa em português, 2 a 8 frases
   (até 12 para definitions acima de 100k chars)."""


def get_client():
    """Sem cliente de API: o backend é o CLI `claude -p`. Só valida disponibilidade."""
    if not CLAUDE_BIN or not Path(CLAUDE_BIN).exists():
        sys.exit("CLI claude não encontrado (instale o Claude Code ou defina settings.claude_bin em targets.toml)")
    return None


def ask(_client, prompt: str, max_tokens: int = 2000) -> str:
    """Chama `claude -p` em modo headless. O prompt vai por stdin para não
    estourar limite de argumento com definitions grandes. stderr é descartado
    (o CLI emite avisos de permissão irrelevantes aqui)."""
    # Modo enxuto (2026-09-17): sem settings do usuário, sem skills, sem MCP, sem ferramentas e com
    # system prompt mínimo. O prompt já traz a definition inteira — nada aqui precisa de ferramenta.
    # Medido: contexto da chamada 61.205 → 506 tokens, mesma autenticação da assinatura.
    # VAULT_LLM_LEAN=0 volta ao modo padrão.
    cmd = [CLAUDE_BIN, "-p", "--model", LLM_MODEL]
    if os.environ.get("VAULT_LLM_LEAN", "1") != "0":
        cmd += ["--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands",
                "--tools", "", "--no-session-persistence",
                "--system-prompt", "Você documenta objetos SQL de forma fiel ao código. Responda exatamente no formato pedido, sem texto extra."]
    proc = subprocess.run(
        cmd,
        input=prompt, capture_output=True, text=True, timeout=LLM_TIMEOUT,
    )
    # Cota esgotada só conta com saída de erro (código != 0): texto de uma resposta
    # bem-sucedida pode citar "rate limit" (ex.: descrição de uma função) sem ser cota.
    if proc.returncode != 0:
        blob = (proc.stdout or "") + (proc.stderr or "")
        if re.search(r"reached your .* limit|usage limit|rate.?limit", blob, re.I):
            raise UsageLimit(
                "cota do modelo esgotada — o trabalho já feito está salvo; "
                "retome depois com --resume (ou troque --model)"
            )
    if proc.returncode != 0:
        raise RuntimeError(f"claude -p falhou (rc={proc.returncode}): {proc.stderr.strip()[-200:]}")
    out = proc.stdout.strip()
    if not out:
        raise RuntimeError("claude -p retornou vazio")
    return out


# ---------------------------------------------------------------------------
# Coleta de definitions do banco
# ---------------------------------------------------------------------------

def fetch_definitions(target: str) -> dict:
    """{object_key: {"type": ..., "definition": ...}} para objetos COM código."""
    vault.set_target(target)
    state = vault.load_state()
    conn = vault.get_connection()
    cur = conn.cursor()
    defs = {}
    cur.execute(f"""
        SELECT p.proname, n.nspname, pg_get_functiondef(p.oid)
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE {vault.EXCLUDED_SCHEMA_SQL} AND p.prokind IN ('f','p')
          AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
    """)
    for name, schema, d in cur.fetchall():
        k = vault.object_key(name, schema)
        if k in state["objects"]:
            defs[k] = {"type": "procedure", "definition": d}
    cur.execute(f"""
        SELECT c.relname, n.nspname, pg_get_viewdef(c.oid, true)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('v','m') AND {vault.EXCLUDED_SCHEMA_SQL}
    """)
    for name, schema, d in cur.fetchall():
        k = vault.object_key(name, schema)
        if k in state["objects"]:
            defs[k] = {"type": "view", "definition": d}
    conn.close()
    return defs


def clean_text(text: str, valid: set) -> str:
    """Desfaz entidades HTML e degrada wikilinks que não são objetos reais."""
    text = html.unescape(text)

    def fix(m):
        name = m.group(1)
        if name in valid:
            return f"[[{name}]]"
        bare = name.split(".", 1)[-1].rstrip("()")
        if bare in valid:
            return f"[[{bare}]]"
        return f"`{name}`"

    return re.sub(r"\[\[([^\]|#]+)\]\]", fix, text)


# ---------------------------------------------------------------------------
# refresh — reescreve defasadas + preenche ausentes
# ---------------------------------------------------------------------------

def write_description(client, key: str, definition: str, previous: str | None) -> str:
    ctx = ""
    if previous:
        ctx = ("\nA descrição ANTERIOR (escrita para uma versão passada deste código) era:\n"
               f'"""{previous}"""\n'
               "Use-a apenas como referência de estilo — o código MUDOU, então valide "
               "cada afirmação contra o SQL abaixo e corrija o que não se sustenta mais.\n")
    return ask(client, f"""Escreva a descrição técnica do objeto PostgreSQL `{key}`.

{FIDELITY_RULES}
{ctx}
Responda APENAS com o texto da descrição, sem preâmbulo, sem aspas ao redor.

SQL:
```
{definition}
```""", max_tokens=2000)


def verify_description(client, key: str, definition: str, desc: str) -> dict:
    raw = ask(client, f"""Você é um verificador adversarial. Tente REFUTAR a descrição
do objeto PostgreSQL `{key}` confrontando-a com o SQL.

Procure: afirmações que o código não sustenta (tabela não lida/escrita, parâmetro
errado, filtro inexistente, contagem errada), omissões que distorcem o entendimento,
inferência de propósito de negócio sem comentário literal no código, e wikilinks
apontando para CTEs/aliases/temp tables/built-ins em vez de objetos reais.
NÃO reprove por estilo, concisão ou detalhe menor que não distorce.

Responda APENAS com JSON válido, sem cerca de markdown:
{{"ok": true}} ou {{"ok": false, "issues": ["..."], "corrected": "<descrição corrigida completa>"}}

DESCRIÇÃO:
\"\"\"{desc}\"\"\"

SQL:
```
{definition}
```""", max_tokens=2500)
    raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
    try:
        verdict = json.loads(raw)
    except json.JSONDecodeError:
        # tenta extrair o objeto {...} mais externo; se também falhar, NÃO aprova
        a, b = raw.find("{"), raw.rfind("}")
        try:
            verdict = json.loads(raw[a:b + 1]) if 0 <= a < b else None
        except json.JSONDecodeError:
            verdict = None
    if not isinstance(verdict, dict) or "ok" not in verdict:
        raise ValueError("verificador devolveu saída não interpretável — descrição não gravada")
    return verdict


def cmd_refresh(args):
    client = get_client()
    vault.set_target(args.target)
    vault_dir = vault.VAULT_DIR
    dfile = vault_dir / "descriptions.json"
    descs = json.loads(dfile.read_text(encoding="utf-8")) if dfile.exists() else {}
    defs = fetch_definitions(args.target)
    valid = set(vault.load_state()["objects"])

    stale, missing = [], []
    for k, v in defs.items():
        h = hashlib.md5(v["definition"].encode("utf-8")).hexdigest()
        entry = descs.get(k)
        if not entry or not (entry.get("text") if isinstance(entry, dict) else entry):
            missing.append((k, h))
        elif isinstance(entry, dict) and entry.get("def_md5") and entry["def_md5"] != h:
            stale.append((k, h))

    todo = [(k, h, "defasada") for k, h in stale] + [(k, h, "ausente") for k, h in missing]
    print(f"[{args.target}] defasadas: {len(stale)} | ausentes: {len(missing)}")
    if not todo:
        print("Nada a fazer — todas as descrições estão em dia.")
        return
    if args.limit:
        todo = todo[:args.limit]
        print(f"Limitado a {len(todo)} objeto(s) nesta execução.")
    if args.dry_run:
        for k, _, why in todo:
            print(f"  [{why}] {k}")
        return

    ok_count, fixed_count, fail = 0, 0, []
    for i, (k, h, why) in enumerate(todo, 1):
        definition = defs[k]["definition"]
        prev = descs.get(k, {}).get("text") if isinstance(descs.get(k), dict) else descs.get(k)
        try:
            text = write_description(client, k, definition, prev if why == "defasada" else None)
            verdict = verify_description(client, k, definition, text)
            if not verdict.get("ok") and (verdict.get("corrected") or "").strip():
                text = verdict["corrected"]
                fixed_count += 1
            descs[k] = {"text": clean_text(text, valid), "def_md5": h}
            dfile.write_text(json.dumps(descs, indent=1, ensure_ascii=False), encoding="utf-8")
            ok_count += 1
            print(f"  [{i}/{len(todo)}] {k} ({why})" + (" — corrigida na verificação" if not verdict.get("ok") else ""))
        except UsageLimit as e:
            print(f"\nABORTADO em {k}: {e}")
            break
        except Exception as e:  # noqa: BLE001
            fail.append((k, str(e)[:120]))
            print(f"  [{i}/{len(todo)}] {k} FALHOU: {e}")

    print(f"\nAtualizadas: {ok_count} ({fixed_count} corrigidas pelo verificador) | falhas: {len(fail)}")
    if ok_count:
        print(f"Rode agora: python vault.py --target {args.target} relink && "
              f"python vault.py --target {args.target} index && "
              f"python build_html.py --target {args.target}")


# ---------------------------------------------------------------------------
# diff — narra divergências entre dois targets
# ---------------------------------------------------------------------------

def cmd_diff(args):
    client = get_client()
    a, b = args.from_target, args.to_target
    defs_a, defs_b = fetch_definitions(a), fetch_definitions(b)
    label_a, label_b = vault.TARGETS[a]["label"], vault.TARGETS[b]["label"]

    only_a = sorted(set(defs_a) - set(defs_b))
    only_b = sorted(set(defs_b) - set(defs_a))
    common = sorted(set(defs_a) & set(defs_b))
    diverging = [k for k in common
                 if hashlib.md5(defs_a[k]["definition"].encode()).hexdigest()
                 != hashlib.md5(defs_b[k]["definition"].encode()).hexdigest()]

    print(f"comuns: {len(common)} | divergentes: {len(diverging)} | só em {a}: {len(only_a)} | só em {b}: {len(only_b)}")

    lines = [
        f"# Diff — {label_a} × {label_b}", "",
        f"_Gerado em {date.today().isoformat()} · comparação por md5 da definition_", "",
        f"- Objetos com código em ambos: **{len(common)}** — destes, **{len(diverging)}** com definition diferente",
        f"- Só em {a}: **{len(only_a)}**", f"- Só em {b}: **{len(only_b)}**", "",
    ]

    if diverging:
        lines += ["## Divergentes — o que mudou", ""]
        for i, k in enumerate(sorted(diverging), 1):
            print(f"  [{i}/{len(diverging)}] narrando {k}")
            try:
                narr = ask(client, f"""Duas versões da mesma procedure/view PostgreSQL `{k}`.
Descreva APENAS as diferenças concretas de VERSÃO A para VERSÃO B, em 2 a 6 frases
em português: tabelas que passaram a ser lidas/escritas, parâmetros adicionados ou
removidos, filtros/condições alterados, blocos novos ou removidos.

{FIDELITY_RULES}

Se não houver diferença material (só formatação, espaçamento ou ordem irrelevante),
responda exatamente: SEM DIFERENÇA MATERIAL.
Responda apenas com o texto, sem preâmbulo.

VERSÃO A ({label_a}):
```
{defs_a[k]["definition"]}
```

VERSÃO B ({label_b}):
```
{defs_b[k]["definition"]}
```""", max_tokens=1200)
            except Exception as e:  # noqa: BLE001
                narr = f"_falha ao narrar: {e}_"
            lines += [f"### {k}", "", narr, ""]

    if only_a:
        lines += [f"## Só existem em {a}", ""] + [f"- `{k}`" for k in only_a] + [""]
    if only_b:
        lines += [f"## Só existem em {b}", ""] + [f"- `{k}`" for k in only_b] + [""]

    vault.set_target(b)
    out = vault.VAULT_DIR / f"diff_{a}_vs_{b}.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"\nGravado: {out}")


# ---------------------------------------------------------------------------
# audit — re-verificação amostral
# ---------------------------------------------------------------------------

def cmd_audit(args):
    """Auditoria com checkpoint incremental: cada objeto é gravado assim que
    julgado (progresso em audit_state.json), então o job pode ser morto e
    retomado com --resume sem perder o que já foi feito."""
    client = get_client()
    vault.set_target(args.target)
    vault_dir = vault.VAULT_DIR
    dfile = vault_dir / "descriptions.json"
    efile = vault_dir / "errata.json"
    sfile = vault_dir / "audit_state.json"
    descs = json.loads(dfile.read_text(encoding="utf-8"))
    defs = fetch_definitions(args.target)

    pool = sorted(k for k in descs if k in defs)
    if args.recheck:
        # 2ª passada: re-verifica APENAS o que foi corrigido na passada anterior.
        # Refutação aqui não corrige de novo — vai para revisão humana, para não
        # entrar em ciclo de reescrita sem convergência.
        prev = json.loads(sfile.read_text(encoding="utf-8")) if sfile.exists() else {"done": {}}
        sample = sorted(k for k, d in prev.get("done", {}).items()
                        if not d.get("ok") and k in defs)
        sfile = vault_dir / "recheck_state.json"
        print(f"[{args.target}] RECHECK: {len(sample)} descrições corrigidas na auditoria anterior", flush=True)
    else:
        random.seed(args.seed)
        sample = random.sample(pool, min(args.sample, len(pool)))

    state = json.loads(sfile.read_text(encoding="utf-8")) if (args.resume and sfile.exists()) else {"done": {}, "seed": args.seed}
    done = state.get("done", {})
    pending = [k for k in sample if k not in done]
    print(f"[{args.target}] amostra {len(sample)} de {len(pool)} (seed {args.seed}) | "
          f"já auditados: {len(done)} | a fazer: {len(pending)}", flush=True)

    valid = set(vault.load_state()["objects"])
    errata = json.loads(efile.read_text(encoding="utf-8")) if efile.exists() else {}

    for i, k in enumerate(pending, 1):
        text = descs[k]["text"] if isinstance(descs[k], dict) else descs[k]
        try:
            v = verify_description(client, k, defs[k]["definition"], text)
        except UsageLimit as e:
            print(f"\nABORTADO em {k}: {e}", flush=True)
            break
        except Exception as e:  # noqa: BLE001
            print(f"  [{i}/{len(pending)}] {k} FALHOU: {str(e)[:100]}", flush=True)
            continue

        ok = bool(v.get("ok"))
        issues = v.get("issues", []) if not ok else []
        print(f"  [{i}/{len(pending)}] {k}: {'ok' if ok else 'REFUTADA'}", flush=True)

        if not ok and args.recheck:
            print(f"      ↳ ainda refutada — marcada para revisão humana", flush=True)
        elif not ok and not args.no_errata:
            new_entry = {
                "date": date.today().isoformat(),
                "error": "Auditoria refutou a descrição: " + "; ".join(issues)[:400],
                "clarification": "Descrição corrigida nesta data a partir do SQL; em caso de dúvida, conferir a Definição abaixo.",
            }
            corrected = None
            if (v.get("corrected") or "").strip():
                h = hashlib.md5(defs[k]["definition"].encode("utf-8")).hexdigest()
                corrected = {"text": clean_text(v["corrected"], valid), "def_md5": h}

            # Grava a cada objeto (matar o job não perde trabalho), mas RELENDO o
            # arquivo antes de escrever: o audit roda por horas e uma edição
            # manual/concorrente em errata.json ou descriptions.json seria perdida
            # se gravássemos o dicionário carregado no início (lost update).
            errata = json.loads(efile.read_text(encoding="utf-8")) if efile.exists() else {}
            errata.setdefault(k, []).append(new_entry)
            efile.write_text(json.dumps(errata, indent=1, ensure_ascii=False), encoding="utf-8")

            if corrected is not None:
                descs = json.loads(dfile.read_text(encoding="utf-8")) if dfile.exists() else {}
                descs[k] = corrected
                dfile.write_text(json.dumps(descs, indent=1, ensure_ascii=False), encoding="utf-8")

        done[k] = {"ok": ok, "issues": issues}
        state["done"] = done
        sfile.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")

    refuted = {k: d for k, d in done.items() if not d["ok"] and k in sample}
    lines = [
        f"# Auditoria — {vault.TARGETS[args.target]['label']}", "",
        f"_Gerado em {date.today().isoformat()} · amostra de {len(sample)} de {len(pool)} · seed {args.seed}_", "",
        f"**Resultado: {len(sample) - len(refuted)} sustentadas, {len(refuted)} refutadas e corrigidas.**", "",
    ]
    for k, d in sorted(refuted.items()):
        lines += [f"## {k}", ""] + [f"- {iss}" for iss in d["issues"]] + [""]
    report_name = "recheck_report.md" if args.recheck else "audit_report.md"
    (vault_dir / report_name).write_text("\n".join(lines), encoding="utf-8")

    print(f"\nSustentadas: {len(sample) - len(refuted)} | refutadas e corrigidas: {len(refuted)}")
    print(f"Relatório: {vault_dir / report_name}")
    if refuted:
        print(f"Rode: python vault.py --target {args.target} relink && "
              f"python build_html.py --target {args.target}")


def main():
    global LLM_MODEL
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("refresh", help="reescreve defasadas e preenche ausentes")
    r.add_argument("--target", default=next(iter(vault.TARGETS), None), choices=list(vault.TARGETS))
    r.add_argument("--limit", type=int, help="processa no máximo N objetos")
    r.add_argument("--dry-run", action="store_true", help="só lista o que faria")
    r.set_defaults(func=cmd_refresh)

    d = sub.add_parser("diff", help="narra divergências entre dois targets")
    d.add_argument("--from", dest="from_target", required=True, choices=list(vault.TARGETS))
    d.add_argument("--to", dest="to_target", required=True, choices=list(vault.TARGETS))
    d.set_defaults(func=cmd_diff)

    a = sub.add_parser("audit", help="re-verifica amostra aleatória")
    a.add_argument("--target", default=next(iter(vault.TARGETS), None), choices=list(vault.TARGETS))
    a.add_argument("--sample", type=int, default=20)
    a.add_argument("--seed", type=int, default=0)
    a.add_argument("--no-errata", action="store_true", help="não grava errata nem corrige")
    a.add_argument("--recheck", action="store_true",
                   help="2ª passada: re-verifica só o que foi corrigido; refutadas vão para revisão humana, sem reescrever")
    a.add_argument("--resume", action="store_true", help="retoma de audit_state.json, pulando o que já foi auditado")
    a.set_defaults(func=cmd_audit)

    for sp in (r, d, a):
        sp.add_argument("--model", default=LLM_MODEL,
                        help=f"modelo do claude -p (default: {LLM_MODEL})")
    args = ap.parse_args()
    LLM_MODEL = args.model
    args.func(args)


if __name__ == "__main__":
    main()
