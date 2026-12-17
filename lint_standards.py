#!/usr/bin/env python3
"""
lint_standards.py — Verifica os padrões de banco (CLAUDE.md global) contra o
catálogo real. Determinístico: sem LLM, roda em segundos.

Regras verificadas:
  no-pk            tabela sem PRIMARY KEY
  no-header        procedure/function/view sem COMMENT no catálogo
  non-english      identificador com palavra em português
  bad-case         identificador fora de snake_case (camelCase, espaço, maiúscula)
  sp-name-mismatch procedure sp_X que não escreve em tabela de nome relacionado a X
  no-clientid-idx  tabela com coluna clientid e sem índice que a lidere
  fk-orphan        coluna *_id que referencia tabela existente sem FOREIGN KEY

Uso:
  python lint_standards.py --target NAME                  # relatório
  python lint_standards.py --target NAME --object <nome>  # um objeto só
  python lint_standards.py --target NAME --new-since AAAA-MM-DD
                                                               # só o que nasceu depois
  python lint_standards.py --target NAME --write-tags     # grava as tags
                                                               # nas notas (lint_flags.json)

Saída: <vault>/lint_report.md e, com --write-tags, <vault>/lint_flags.json —
este último é lido pelo vault.py, que injeta as violações na nota do objeto.
"""

import argparse
import json
import re
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import vault  # noqa: E402

# Palavras em português que aparecem em identificadores mal nomeados.
# Lista curta e conservadora: falso positivo aqui gera ruído no relatório.
PT_WORDS = {
    "tabela", "tela", "consulta", "relatorio", "relatório", "usuario", "usuário",
    "produto", "loja", "estoque", "venda", "vendas", "cliente", "clientes",
    "pedido", "compra", "entrega", "situacao", "situação", "quantidade",
    "valor", "preco", "preço", "descricao", "descrição", "codigo", "código",
    "nome", "endereco", "endereço", "cidade", "pais", "país",
    "inicio", "início", "resumo", "detalhe", "historico", "histórico",
    "ressuprimento", "sazonalidade", "faixa", "média",
    # NÃO incluir: data, grade, media, estado, fim, local — são palavras
    # inglesas válidas ou ambíguas; geram falso positivo em nomes corretos.
}
SNAKE_RE = re.compile(r"^[a-z_][a-z0-9_]*$")

RULE_HELP = {
    "no-pk": "toda tabela deve ter PRIMARY KEY explícito",
    "no-header": "todo objeto com código deve ter cabeçalho/COMMENT descrevendo o que faz",
    "non-english": "identificadores devem ser em inglês",
    "bad-case": "identificadores em snake_case minúsculo",
    "sp-name-mismatch": "sp_X deve popular tabela com nome correspondente a X",
    "no-clientid-idx": "tabela multi-cliente deve ter índice liderado por clientid",
    "fk-orphan": "coluna *_id apontando para tabela existente deve ter FOREIGN KEY",
}


def has_pt_word(name: str) -> str | None:
    for part in re.split(r"[_\s]+", name.lower()):
        if part in PT_WORDS:
            return part
    return None


def lint(target: str, only: str | None, new_since: str | None) -> dict:
    vault.set_target(target)
    conn = vault.get_connection()
    cur = conn.cursor()
    findings: dict[str, list[tuple[str, str]]] = {}

    def add(obj: str, rule: str, detail: str):
        findings.setdefault(obj, []).append((rule, detail))

    # --- tabelas ---------------------------------------------------------
    cur.execute(f"""
        SELECT c.relname, n.nspname, c.oid,
               EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conrelid = c.oid AND k.contype = 'p') AS has_pk
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r','p') AND NOT c.relispartition AND {vault.EXCLUDED_SCHEMA_SQL}
        ORDER BY c.relname
    """)
    tables = cur.fetchall()
    for name, schema, oid, has_pk in tables:
        key = vault.object_key(name, schema)
        if only and key != only:
            continue
        if not has_pk:
            add(key, "no-pk", "tabela sem PRIMARY KEY")
        if not SNAKE_RE.match(name):
            add(key, "bad-case", f"nome fora de snake_case: {name}")
        pt = has_pt_word(name)
        if pt:
            add(key, "non-english", f"palavra em português no nome: '{pt}'")

        cur.execute("""
            SELECT a.attname FROM pg_attribute a
            WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
        """, (oid,))
        cols = [c[0] for c in cur.fetchall()]
        for col in cols:
            if not SNAKE_RE.match(col):
                add(key, "bad-case", f"coluna fora de snake_case: {col}")
            pt = has_pt_word(col)
            if pt:
                add(key, "non-english", f"coluna com palavra em português: {col} ('{pt}')")

        if "clientid" in cols:
            cur.execute("""
                SELECT 1 FROM pg_index i
                WHERE i.indrelid = %s
                  AND (SELECT attname FROM pg_attribute
                       WHERE attrelid = i.indrelid AND attnum = i.indkey[0]) = 'clientid'
                LIMIT 1
            """, (oid,))
            if not cur.fetchone():
                add(key, "no-clientid-idx", "tem coluna clientid mas nenhum índice liderado por ela")

        cur.execute("""
            SELECT a.attname FROM pg_attribute a
            WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
              AND a.attname LIKE '%%\\_id'
              AND NOT EXISTS (
                  SELECT 1 FROM pg_constraint k
                  WHERE k.conrelid = a.attrelid AND k.contype = 'f' AND a.attnum = ANY(k.conkey))
        """, (oid,))
        for (col,) in cur.fetchall():
            ref = col[:-3] + "s"
            cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{ref}",))
            if cur.fetchone()[0]:
                add(key, "fk-orphan", f"{col} parece referenciar {ref} e não tem FOREIGN KEY")

    # --- objetos com código ---------------------------------------------
    cur.execute(f"""
        SELECT p.proname, n.nspname, obj_description(p.oid, 'pg_proc'),
               pg_get_functiondef(p.oid)
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE {vault.EXCLUDED_SCHEMA_SQL} AND p.prokind IN ('f','p')
          AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
        ORDER BY p.proname
    """)
    for name, schema, comment, definition in cur.fetchall():
        key = vault.object_key(name, schema)
        if only and key != only:
            continue
        header_in_code = bool(re.search(r"^\s*(--|/\*)", definition or "", re.M))
        if not comment and not header_in_code:
            add(key, "no-header", "sem COMMENT no catálogo e sem comentário de cabeçalho no corpo")
        if not SNAKE_RE.match(name):
            add(key, "bad-case", f"nome fora de snake_case: {name}")
        pt = has_pt_word(name)
        if pt:
            add(key, "non-english", f"palavra em português no nome: '{pt}'")

        if name.startswith("sp_"):
            stem = name[3:]
            written = set(re.findall(
                r"(?is)\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|TRUNCATE(?:\s+TABLE)?)\s+(?:public\.)?(\w+)",
                definition or ""))
            written = {w.lower() for w in written if not w.lower().startswith(("tmp", "temp", "_", "base"))}
            if written and not any(stem in w or w in stem for w in written):
                add(key, "sp-name-mismatch",
                    f"sp_{stem} escreve em {sorted(written)[:4]} — nenhum nome corresponde")

    conn.close()

    if new_since:
        cutoff = datetime.strptime(new_since, "%Y-%m-%d").date()
        state = vault.load_state()["objects"]
        keep = {}
        for k, v in findings.items():
            doc = state.get(k, {}).get("documented_at", "")
            try:
                if datetime.strptime(doc[:10], "%Y-%m-%d").date() >= cutoff:
                    keep[k] = v
            except ValueError:
                continue
        findings = keep

    return findings


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--target", default=next(iter(vault.TARGETS), None), choices=list(vault.TARGETS))
    ap.add_argument("--object", help="verifica um objeto só")
    ap.add_argument("--new-since", metavar="AAAA-MM-DD",
                    help="só objetos documentados a partir desta data (uso: 'nasceu torto esta semana')")
    ap.add_argument("--write-tags", action="store_true",
                    help="grava lint_flags.json para o vault.py injetar nas notas")
    args = ap.parse_args()

    findings = lint(args.target, args.object, args.new_since)
    vault.set_target(args.target)
    vault_dir = vault.VAULT_DIR

    by_rule: dict[str, int] = {}
    for items in findings.values():
        for rule, _ in items:
            by_rule[rule] = by_rule.get(rule, 0) + 1

    print(f"[{args.target}] objetos com violação: {len(findings)}")
    for rule, n in sorted(by_rule.items(), key=lambda x: -x[1]):
        print(f"  {rule:18} {n:>5}  — {RULE_HELP[rule]}")

    lines = [
        f"# Lint de padrões — {vault.TARGETS[args.target]['label']}", "",
        f"_Gerado em {date.today().isoformat()}_" + (f" · só objetos desde {args.new_since}" if args.new_since else ""), "",
        f"**{len(findings)} objetos com ao menos uma violação.**", "",
        "| Regra | Ocorrências | O que exige |", "|---|---:|---|",
    ]
    for rule, n in sorted(by_rule.items(), key=lambda x: -x[1]):
        lines.append(f"| `{rule}` | {n} | {RULE_HELP[rule]} |")
    lines += ["", "## Detalhe por objeto", ""]
    for obj in sorted(findings):
        lines.append(f"### {obj}")
        for rule, detail in findings[obj]:
            lines.append(f"- `{rule}` — {detail}")
        lines.append("")
    (vault_dir / "lint_report.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"\nRelatório: {vault_dir / 'lint_report.md'}")

    if args.write_tags:
        flags = {obj: sorted({r for r, _ in items}) for obj, items in findings.items()}
        (vault_dir / "lint_flags.json").write_text(json.dumps(flags, indent=1, ensure_ascii=False), encoding="utf-8")
        print(f"Tags gravadas: {vault_dir / 'lint_flags.json'} — rode vault.py relink para aplicar nas notas")


if __name__ == "__main__":
    main()
