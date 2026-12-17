#!/usr/bin/env python3
"""
vault.py — Knowledge Vault de bancos PostgreSQL
Documenta procedures, tabelas e views de bancos PostgreSQL em Markdown
(estilo Obsidian), no mesmo formato de um vault de documentação de banco.

Targets (--target NAME): os bancos que você declarou em targets.toml (ver README).
Cada target grava no seu próprio vault, em <vaults_dir>/<NAME>/.

Uso:
  python vault.py [--target NAME] <nome_objeto>       # documenta objeto
  python vault.py [--target NAME] index               # atualiza Index.md
  python vault.py [--target NAME] graph               # grafo de dependências
  python vault.py [--target NAME] pending             # links não documentados
  python vault.py [--target NAME] search <termo>      # busca por nome parcial
  python vault.py [--target NAME] who-uses <tabela>   # procs que referenciam
  python vault.py [--target NAME] full-coverage       # documenta todo o banco
  python vault.py [--target NAME] relink              # regenera backlinks
  python vault.py [--target NAME] rebuild             # recalcula pendentes

Diferenças vs o vault original:
  - Sem conceito de pipeline (generate_merged_procedures_config não existe
    nesses bancos) — sem tag `pipeline`.
  - Multi-schema: objetos de public usam o nome puro no arquivo/wikilink;
    demais schemas usam `schema.nome.md`. Schemas de backup
    (effectiveness_bkp_*), partições (relispartition + schema partitions)
    e pg_temp_* são excluídos.
"""

import hashlib
import os
import sys
import re
import json
from datetime import datetime
from pathlib import Path

import psycopg2
import psycopg2.extras

# ---------------------------------------------------------------------------
# Targets / paths / conexão
# ---------------------------------------------------------------------------
import vault_config

VAULTS_BASE = vault_config.vaults_dir()
TARGETS = vault_config.build_targets()

TARGET = next(iter(TARGETS), None)
VAULT_DIR = TARGETS[TARGET]["vault_dir"] if TARGET else VAULTS_BASE
STATE_FILE = VAULT_DIR / ".vault_state.json"


def set_target(name: str):
    global TARGET, VAULT_DIR, STATE_FILE
    if name not in TARGETS:
        sys.exit(f"Target desconhecido: {name} (declarados em {vault_config.config_path()}: {', '.join(TARGETS) or 'nenhum'})")
    TARGET = name
    VAULT_DIR = TARGETS[name]["vault_dir"]
    STATE_FILE = VAULT_DIR / ".vault_state.json"


EXCLUDED_SCHEMA_SQL = """
    nspname NOT IN ('pg_catalog', 'information_schema', 'partitions')
    AND nspname NOT LIKE 'effectiveness_bkp%%'
    AND nspname NOT LIKE 'pg_toast%%'
    AND nspname NOT LIKE 'pg_temp%%'
"""


def get_connection():
    return psycopg2.connect(connect_timeout=20, **TARGETS[TARGET]["conn"]())


def schema_included(schema: str) -> bool:
    return (
        schema not in ("pg_catalog", "information_schema", "partitions")
        and not schema.startswith("effectiveness_bkp")
        and not schema.startswith("pg_toast")
        and not schema.startswith("pg_temp")
    )


_ILLEGAL_CHARS = set('<>:"/\\|?*')
_RESERVED_NAMES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def is_safe_note_key(key: str) -> bool:
    """A chave vira nome de arquivo. Recusa o que escaparia da pasta do vault ou
    não existe no Windows: separadores, '..', NUL/controle, caracteres proibidos,
    nomes reservados, ponto ou espaço no fim."""
    if not key or key.startswith(".") or key.endswith((" ", ".")):
        return False
    if any(c in _ILLEGAL_CHARS or ord(c) < 32 for c in key):
        return False
    return key.split(".")[0].lower() not in _RESERVED_NAMES


def object_key(name: str, schema: str) -> str:
    """Chave no state e nome do arquivo .md (sem extensão)."""
    return name if schema == "public" else f"{schema}.{name}"


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"objects": {}, "pending": []}


def load_errata() -> dict:
    """errata.json: {object_key: [{"date": "YYYY-MM-DD", "error": "<erro cometido
    ao usar a nota>", "clarification": "<o que a leitura correta deveria ter
    sido>"}]} — registro de erros cometidos por leitores/agentes com base na
    nota. Renderizado em toda regeneração para que o próximo leitor não repita.
    Ao registrar um erro aqui, TAMBÉM corrigir o texto em descriptions.json."""
    f = VAULT_DIR / "errata.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    return {}


def load_attention() -> dict:
    """attention.json: {object_key: [alerta, ...]} — objeções materiais do
    recheck (comportamento do código que a descrição não deixava claro),
    classificadas por attention_points.py e injetadas na nota."""
    f = VAULT_DIR / "attention.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    return {}


def _attention_section(key: str) -> list[str]:
    pts = load_attention().get(key) or []
    if not pts:
        return []
    return (["## Pontos de atenção verificados", "",
             "_Achados de verificação contra o SQL — comportamento que a descrição sozinha não deixa claro._", ""]
            + [f"- {p}" for p in pts] + [""])


def load_lint_flags() -> dict:
    """lint_flags.json: {object_key: [regra, ...]} — violações de padrão
    detectadas por lint_standards.py, injetadas como aviso na nota."""
    f = VAULT_DIR / "lint_flags.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    return {}


LINT_HELP = {
    "no-pk": "tabela sem PRIMARY KEY",
    "no-header": "sem cabeçalho/COMMENT descrevendo o objeto",
    "non-english": "identificador com palavra em português",
    "bad-case": "identificador fora de snake_case",
    "sp-name-mismatch": "nome sp_X não corresponde à tabela que popula",
    "no-clientid-idx": "tem clientid e nenhum índice liderado por ela",
    "fk-orphan": "coluna *_id sem FOREIGN KEY",
}


def _lint_section(key: str) -> list[str]:
    flags = load_lint_flags().get(key) or []
    if not flags:
        return []
    lines = ["> ⚠️ **Violações de padrão** (lint): "
             + "; ".join(f"`{f}` — {LINT_HELP.get(f, f)}" for f in flags), ""]
    return lines


def load_descriptions() -> dict:
    """descriptions.json: {object_key: texto} ou {object_key: {"text": ...,
    "def_md5": ...}} — descrições fiéis ao código, geradas externamente e
    injetadas na seção Descrição a cada regeneração. def_md5 é o hash da
    definition no momento em que a descrição foi escrita; se divergir da
    definition atual, a nota recebe um aviso de possível defasagem."""
    f = VAULT_DIR / "descriptions.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict):
    VAULT_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# Extração de referências das definições SQL
# ---------------------------------------------------------------------------

EXCLUDE_NAMES = {
    "select", "from", "where", "join", "left", "right", "inner", "outer",
    "on", "and", "or", "not", "in", "is", "null", "true", "false",
    "table", "view", "index", "function", "procedure", "trigger",
    "begin", "end", "declare", "loop", "if", "then", "else", "elsif",
    "return", "returns", "language", "plpgsql", "strict", "volatile",
    "stable", "immutable", "security", "definer", "invoker", "set",
    "insert", "update", "delete", "into", "values", "as", "by", "with",
    "having", "group", "order", "limit", "offset", "union", "all",
    "distinct", "case", "when", "coalesce", "nullif", "cast", "using",
    "public", "temp", "temporary", "new", "old", "row", "found",
    "raise", "notice", "exception", "perform", "execute", "format",
    "rec", "r", "v", "i", "p", "cur", "result", "val", "cnt",
    "pg_temp", "information_schema",
}

SQL_PATTERN = re.compile(
    r"""(?:FROM|JOIN|INTO|UPDATE|CALL|EXECUTE)\s+
        (?:(\w+)\.)?(\w+)""",
    re.IGNORECASE | re.VERBOSE,
)

CTE_PATTERN = re.compile(r"\b(\w+)\s+AS\s*\(", re.IGNORECASE)
TEMP_TABLE_PATTERN = re.compile(
    r"(?:CREATE\s+(?:TEMP|TEMPORARY)\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?|DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?)(\w+)",
    re.IGNORECASE,
)


def extract_candidates(definition: str) -> set[tuple[str | None, str]]:
    """Retorna pares (schema_ou_None, nome) mencionados na definição."""
    candidates = set()
    for schema, name in SQL_PATTERN.findall(definition):
        if name.lower() in EXCLUDE_NAMES or name.startswith("pg_") or len(name) <= 3:
            continue
        schema = schema or None
        if schema and (schema.lower() in EXCLUDE_NAMES or not schema_included(schema)):
            schema = None if schema.lower() == "public" else schema
            if schema and not schema_included(schema):
                continue
        candidates.add((schema, name))
    return candidates


def extract_internal_names(definition: str) -> set[str]:
    """Nomes definidos internamente (CTEs, tabelas temp) — não são objetos reais."""
    names = set(CTE_PATTERN.findall(definition))
    names.update(TEMP_TABLE_PATTERN.findall(definition))
    return {n.lower() for n in names}


def resolve_references(conn, candidates: set[tuple[str | None, str]]) -> list[str]:
    """Filtra candidatos que existem no banco; retorna object_keys ordenados.

    Nome sem schema resolve preferindo public (comportamento do search_path).
    """
    if not candidates:
        return []
    names = sorted({n for _, n in candidates})
    cur = conn.cursor()
    cur.execute(f"""
        SELECT DISTINCT name, schema FROM (
            SELECT p.proname AS name, n.nspname AS schema
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE p.proname = ANY(%s) AND {EXCLUDED_SCHEMA_SQL}
            UNION ALL
            SELECT c.relname AS name, n.nspname AS schema
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relname = ANY(%s)
              AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
              AND NOT c.relispartition
              AND {EXCLUDED_SCHEMA_SQL}
        ) sub
    """, (names, names))
    existing: dict[str, set[str]] = {}
    for name, schema in cur.fetchall():
        existing.setdefault(name, set()).add(schema)

    refs: set[str] = set()
    for schema, name in candidates:
        schemas = existing.get(name)
        if not schemas:
            continue
        if schema and schema in schemas:
            refs.add(object_key(name, schema))
        elif "public" in schemas:
            refs.add(name)
        elif len(schemas) == 1:
            refs.add(object_key(name, next(iter(schemas))))
    return sorted(refs)


def find_object(conn, name: str) -> dict | None:
    """Aceita `nome` (resolve preferindo public) ou `schema.nome`."""
    schema = None
    if "." in name:
        schema, name = name.split(".", 1)

    cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
    schema_filter = "AND n.nspname = %s" if schema else ""
    schema_params = (schema,) if schema else ()

    # Procedure / function
    cur.execute(f"""
        SELECT
            p.proname                           AS name,
            n.nspname                           AS schema,
            CASE p.prokind
                WHEN 'f' THEN 'function'
                WHEN 'p' THEN 'procedure'
                WHEN 'a' THEN 'aggregate'
                ELSE 'routine'
            END                                 AS kind,
            pg_catalog.pg_get_functiondef(p.oid)           AS definition,
            pg_catalog.obj_description(p.oid, 'pg_proc')   AS comment
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE p.proname = %s AND {EXCLUDED_SCHEMA_SQL} {schema_filter}
        ORDER BY (n.nspname = 'public') DESC
        LIMIT 1
    """, (name, *schema_params))
    row = cur.fetchone()
    if row:
        return {
            "type": "procedure",
            "name": row["name"],
            "schema": row["schema"],
            "kind": row["kind"],
            "definition": row["definition"],
            "comment": row["comment"],
        }

    # Table (inclui partitioned parents, exclui partições filhas)
    cur.execute(f"""
        SELECT c.relname, n.nspname
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relname = %s
          AND c.relkind IN ('r', 'p', 'f')
          AND NOT c.relispartition
          AND {EXCLUDED_SCHEMA_SQL} {schema_filter}
        ORDER BY (n.nspname = 'public') DESC
        LIMIT 1
    """, (name, *schema_params))
    row = cur.fetchone()
    if row:
        return {"type": "table", "name": row[0], "schema": row[1]}

    # View / materialized view
    cur.execute(f"""
        SELECT c.relname, n.nspname, pg_catalog.pg_get_viewdef(c.oid, true), c.relkind
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relname = %s
          AND c.relkind IN ('v', 'm')
          AND {EXCLUDED_SCHEMA_SQL} {schema_filter}
        ORDER BY (n.nspname = 'public') DESC
        LIMIT 1
    """, (name, *schema_params))
    row = cur.fetchone()
    if row:
        return {
            "type": "view",
            "name": row[0],
            "schema": row[1],
            "definition": row[2],
            "materialized": row[3] == "m",
        }

    return None


def get_table_details(conn, name: str, schema: str) -> dict:
    cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)

    cur.execute("""
        SELECT
            c.column_name,
            c.data_type,
            c.character_maximum_length,
            c.numeric_precision,
            c.is_nullable,
            c.column_default,
            pg_catalog.col_description(
                (pg_catalog.quote_ident(c.table_schema::text) || '.' || pg_catalog.quote_ident(c.table_name::text))::pg_catalog.regclass::oid,
                c.ordinal_position
            ) AS comment
        FROM information_schema.columns c
        WHERE c.table_name = %s AND c.table_schema = %s
        ORDER BY c.ordinal_position
    """, (name, schema))
    columns = cur.fetchall()

    cur.execute("""
        SELECT kcu.column_name
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
            ON kcu.constraint_name = tc.constraint_name
           AND kcu.table_schema = tc.table_schema
        WHERE tc.table_name = %s
          AND tc.table_schema = %s
          AND tc.constraint_type = 'PRIMARY KEY'
    """, (name, schema))
    pks = {r[0] for r in cur.fetchall()}

    cur.execute("""
        SELECT indexname, indexdef
        FROM pg_indexes
        WHERE tablename = %s AND schemaname = %s
        ORDER BY indexname
    """, (name, schema))
    indexes = cur.fetchall()

    cur.execute("""
        SELECT COALESCE(SUM(child.reltuples), c.reltuples)::bigint
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_inherits i ON i.inhparent = c.oid
        LEFT JOIN pg_class child ON child.oid = i.inhrelid
        WHERE c.relname = %s AND n.nspname = %s
        GROUP BY c.reltuples
    """, (name, schema))
    row = cur.fetchone()
    row_count = max(row[0], 0) if row else 0

    cur.execute("""
        SELECT c.relkind = 'p'
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relname = %s AND n.nspname = %s
    """, (name, schema))
    row = cur.fetchone()
    partitioned = bool(row and row[0])

    return {
        "columns": columns,
        "primary_keys": pks,
        "indexes": indexes,
        "row_count": row_count,
        "partitioned": partitioned,
    }


def search_objects(conn, term: str) -> list[dict]:
    cur = conn.cursor()
    like = f"%{term}%"
    results = []

    cur.execute(f"""
        SELECT p.proname, n.nspname,
               CASE p.prokind WHEN 'p' THEN 'procedure' ELSE 'function' END
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE p.proname ILIKE %s AND {EXCLUDED_SCHEMA_SQL}
        ORDER BY p.proname LIMIT 20
    """, (like,))
    results += [{"type": r[2], "name": r[0], "schema": r[1]} for r in cur.fetchall()]

    cur.execute(f"""
        SELECT c.relname, n.nspname,
               CASE c.relkind WHEN 'v' THEN 'view' WHEN 'm' THEN 'matview' ELSE 'table' END
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relname ILIKE %s
          AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
          AND NOT c.relispartition
          AND {EXCLUDED_SCHEMA_SQL}
        ORDER BY c.relname LIMIT 40
    """, (like,))
    results += [{"type": r[2], "name": r[0], "schema": r[1]} for r in cur.fetchall()]

    return results


def find_all_procedures_referencing(conn, table_name: str) -> list[str]:
    """Procedures/functions cuja definição menciona este nome."""
    cur = conn.cursor()
    cur.execute(f"""
        SELECT p.proname, n.nspname
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE {EXCLUDED_SCHEMA_SQL}
          AND p.prokind IN ('f', 'p')
          AND pg_catalog.pg_get_functiondef(p.oid) ILIKE %s
        ORDER BY p.proname
    """, (f"%{table_name}%",))
    return [object_key(r[0], r[1]) for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# Geração de Markdown
# ---------------------------------------------------------------------------

def _ref_line(ref: str, documented: set) -> str:
    mark = "✓" if ref in documented else "⏳ pendente"
    return f"- [[{ref}]] {mark}"


def get_referenced_by(key: str, state: dict) -> list[str]:
    return sorted(
        k for k, v in state["objects"].items()
        if key in v.get("references", [])
    )


# ---------------------------------------------------------------------------
# Tags de adjacência — 100% mecânicas, derivadas apenas das referências
# extraídas das definitions. Legenda no Index.md.
# ---------------------------------------------------------------------------

def compute_adjacency_tag(key: str, obj_type: str, refs: list[str], state: dict) -> str:
    objects = state["objects"]
    if obj_type == "procedure":
        has_table = any(objects.get(r, {}).get("type") == "table" for r in refs)
        return "sp-table" if has_table else "sp-no-table"

    referrers = [k for k, v in objects.items() if key in v.get("references", [])]
    ref_types = {objects[k]["type"] for k in referrers}

    if obj_type == "table":
        by_sp = "procedure" in ref_types
        by_view = "view" in ref_types
        if by_sp and by_view:
            return "table-active"
        if by_sp:
            return "table-no-consumer"
        if by_view:
            return "table-no-sp"
        return "table-isolated"

    # view
    has_table = any(objects.get(r, {}).get("type") == "table" for r in refs)
    used = bool(referrers)
    if has_table and used:
        return "view-active"
    if has_table:
        return "view-no-consumer"
    if used:
        return "view-no-table"
    return "view-isolated"


def _description_section(key: str, obj: dict) -> list[str]:
    lint_lines = _lint_section(key)
    entry = load_descriptions().get(key)
    stale = False
    if isinstance(entry, dict):
        desc = entry.get("text")
        expected = entry.get("def_md5")
        definition = obj.get("definition")
        if desc and expected and definition:
            actual = hashlib.md5(definition.encode("utf-8")).hexdigest()
            stale = actual != expected
    else:
        desc = entry
    desc = desc or obj.get("comment")
    if not desc:
        return ["## Descrição", ""] + lint_lines + ["_Sem comentário no banco._", ""]
    lines = ["## Descrição", ""] + lint_lines
    if stale:
        lines += ["> ⚠️ **A definition mudou no banco depois que esta descrição foi escrita** — confiar no SQL abaixo, não neste texto.", ""]
    lines += [desc.rstrip(), ""]

    errata = load_errata().get(key) or []
    if errata:
        lines += ["### ⚠️ Erros já cometidos ao usar esta nota", ""]
        for e in errata:
            lines.append(f"- **{e.get('date', '?')}** — Erro: {e.get('error', '?')}  ")
            lines.append(f"  Leitura correta: {e.get('clarification', '?')}")
        lines.append("")
    return lines


def generate_procedure_md(obj: dict, refs: list[str], state: dict) -> tuple[str, list[str]]:
    key = object_key(obj["name"], obj["schema"])
    documented = set(state["objects"].keys())
    pending_new = [r for r in refs if r not in documented]
    adj = compute_adjacency_tag(key, "procedure", refs, state)

    lines = [
        "---",
        f"tags: [procedure, {adj}]",
        "---",
        "",
        f"# {obj['name']}",
        "",
        f"**Tipo:** {obj.get('kind', 'routine').capitalize()}  ",
        f"**Schema:** `{obj['schema']}`  ",
        f"**Documentado em:** {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
    ]

    lines += _description_section(key, obj)
    lines += _attention_section(key)

    lines += ["## Referências identificadas", ""]
    if refs:
        lines += [_ref_line(r, documented) for r in refs]
    else:
        lines.append("_Nenhuma referência detectada automaticamente._")

    lines += [
        "",
        "## Definição",
        "",
        "```sql",
        obj.get("definition") or "_Definição não disponível._",
        "```",
        "",
    ]

    return "\n".join(lines), pending_new


def generate_table_md(obj: dict, details: dict, state: dict) -> tuple[str, list[str]]:
    key = object_key(obj["name"], obj["schema"])
    table_kind = "Tabela particionada" if details.get("partitioned") else "Tabela"
    adj = compute_adjacency_tag(key, "table", [], state)
    lines = [
        "---",
        f"tags: [tabela, {adj}]",
        "---",
        "",
        f"# {obj['name']}",
        "",
        f"**Tipo:** {table_kind}  ",
        f"**Schema:** `{obj['schema']}`  ",
        f"**Linhas (estimativa):** {details['row_count']:,}  ",
        f"**Documentado em:** {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
    ]

    # Tabelas também carregam descrição + errata: sem isto, um erro registrado em
    # errata.json para uma tabela nunca chega ao leitor da nota.
    if load_descriptions().get(key) or load_errata().get(key):
        lines += _description_section(key, obj)
    else:
        # sem seção Descrição, o aviso de lint precisa entrar direto no corpo
        lines += _lint_section(key)
    lines += _attention_section(key)

    lines += [
        "## Colunas",
        "",
        "| Coluna | Tipo | Nulo | PK | Default | Comentário |",
        "|--------|------|------|----|---------|------------|",
    ]

    for col in details["columns"]:
        col_name = col["column_name"]
        dtype = col["data_type"]
        maxlen = col["character_maximum_length"]
        precision = col["numeric_precision"]
        nullable = "Sim" if col["is_nullable"] == "YES" else "Não"
        default = col["column_default"] or ""
        comment = col["comment"] or ""
        pk = "✓" if col_name in details["primary_keys"] else ""

        if maxlen:
            type_str = f"{dtype}({maxlen})"
        elif precision and dtype.startswith("numeric"):
            type_str = f"{dtype}({precision})"
        else:
            type_str = dtype

        lines.append(
            f"| `{col_name}` | {type_str} | {nullable} | {pk} | {default} | {comment} |"
        )

    if details["indexes"]:
        lines += ["", "## Indexes", ""]
        for idx_name, idx_def in details["indexes"]:
            lines.append(f"- **{idx_name}**  ")
            lines.append(f"  `{idx_def}`")

    referenced_by = get_referenced_by(key, state)
    if referenced_by:
        lines += ["", "## Referenciado por", ""]
        for ref in referenced_by:
            lines.append(f"- [[{ref}]]")

    lines.append("")
    return "\n".join(lines), []


def generate_view_md(obj: dict, refs: list[str], state: dict) -> tuple[str, list[str]]:
    key = object_key(obj["name"], obj["schema"])
    documented = set(state["objects"].keys())
    pending_new = [r for r in refs if r not in documented]
    view_kind = "Materialized View" if obj.get("materialized") else "View"
    adj = compute_adjacency_tag(key, "view", refs, state)

    lines = [
        "---",
        f"tags: [view, {adj}]",
        "---",
        "",
        f"# {obj['name']}",
        "",
        f"**Tipo:** {view_kind}  ",
        f"**Schema:** `{obj['schema']}`  ",
        f"**Documentado em:** {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
    ]

    lines += _description_section(key, obj)
    lines += _attention_section(key)

    lines += [
        "## Referências identificadas",
        "",
    ]

    if refs:
        lines += [_ref_line(r, documented) for r in refs]
    else:
        lines.append("_Nenhuma referência detectada automaticamente._")

    referenced_by = get_referenced_by(key, state)
    if referenced_by:
        lines += ["", "## Referenciado por", ""]
        for ref in referenced_by:
            lines.append(f"- [[{ref}]]")

    lines += [
        "",
        "## Definição",
        "",
        "```sql",
        obj.get("definition") or "_Definição não disponível._",
        "```",
        "",
    ]

    return "\n".join(lines), pending_new


# ---------------------------------------------------------------------------
# Persistência de um objeto documentado
# ---------------------------------------------------------------------------

DEST_SUBDIR = {"procedure": "procedures", "table": "tables", "view": "views"}


def document_one(conn, name: str, state: dict, verbose: bool = True) -> str | None:
    """Documenta um objeto; retorna o object_key ou None."""
    obj = find_object(conn, name)
    if not obj:
        if verbose:
            print(f"  Objeto '{name}' não encontrado.")
        return None

    key = object_key(obj["name"], obj["schema"])
    if not is_safe_note_key(key):
        print(f"  Objeto '{key}' ignorado: o nome não pode virar arquivo seguro (caractere proibido ou nome reservado).")
        return None
    documented = set(state["objects"].keys())

    if obj["type"] == "procedure":
        definition = obj.get("definition", "")
        candidates = extract_candidates(definition)
        internal = extract_internal_names(definition)
        candidates = {(s, n) for s, n in candidates if n.lower() not in internal}
        refs = resolve_references(conn, candidates)
        refs = [r for r in refs if r != key]
        content, pending_new = generate_procedure_md(obj, refs, state)
    elif obj["type"] == "table":
        details = get_table_details(conn, obj["name"], obj["schema"])
        content, pending_new = generate_table_md(obj, details, state)
        refs = []
    else:
        definition = obj.get("definition", "")
        candidates = extract_candidates(definition)
        internal = extract_internal_names(definition)
        candidates = {(s, n) for s, n in candidates if n.lower() not in internal}
        refs = resolve_references(conn, candidates)
        refs = [r for r in refs if r != key]
        content, pending_new = generate_view_md(obj, refs, state)

    dest_dir = VAULT_DIR / DEST_SUBDIR[obj["type"]]
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{key}.md"
    if dest_dir.resolve() not in dest.resolve().parents:
        raise ValueError(f"caminho fora do vault recusado: {dest}")
    dest.write_text(content, encoding="utf-8")

    state["objects"][key] = {
        "type": obj["type"],
        "schema": obj["schema"],
        "documented_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "references": refs,
    }
    for p in pending_new:
        if p not in state["pending"] and p not in documented:
            state["pending"].append(p)
    if key in state["pending"]:
        state["pending"].remove(key)
    save_state(state)

    if verbose:
        print(f"  Salvo: {DEST_SUBDIR[obj['type']]}/{key}.md  ({obj['type']} | {obj['schema']})")
        if pending_new:
            print("  Links pendentes detectados:")
            for p in pending_new:
                print(f"    [[{p}]]")
    return key


# ---------------------------------------------------------------------------
# Comandos
# ---------------------------------------------------------------------------

def cmd_document(name: str):
    print(f"Buscando '{name}' no banco...")
    conn = get_connection()
    try:
        state = load_state()
        key = document_one(conn, name, state)
        if not key:
            print(f"  Dica: use  python vault.py search {name}  para buscar por nome parcial.")
    finally:
        conn.close()


def cmd_full_coverage():
    """Documenta todos os objetos do banco (procedures → tabelas → views)."""
    conn = get_connection()
    try:
        cur = conn.cursor()

        cur.execute(f"""
            SELECT p.proname, n.nspname
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE {EXCLUDED_SCHEMA_SQL} AND p.prokind IN ('f', 'p')
              AND NOT EXISTS (
                  SELECT 1 FROM pg_depend d
                  WHERE d.objid = p.oid AND d.deptype = 'e'
              )
            ORDER BY p.proname
        """)
        procs = [(r[0], r[1]) for r in cur.fetchall()]

        cur.execute(f"""
            SELECT c.relname, n.nspname
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p', 'f')
              AND NOT c.relispartition
              AND {EXCLUDED_SCHEMA_SQL}
            ORDER BY c.relname
        """)
        tables = [(r[0], r[1]) for r in cur.fetchall()]

        cur.execute(f"""
            SELECT c.relname, n.nspname
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('v', 'm') AND {EXCLUDED_SCHEMA_SQL}
            ORDER BY c.relname
        """)
        views = [(r[0], r[1]) for r in cur.fetchall()]

        state = load_state()
        for label, group in [("procedures/functions", procs), ("tabelas", tables), ("views", views)]:
            todo = [(n, s) for n, s in group if object_key(n, s) not in state["objects"]]
            print(f"\nDocumentando {len(todo)} {label} ({len(group)} no banco)...")
            ok = 0
            for i, (name, schema) in enumerate(todo, 1):
                try:
                    if document_one(conn, object_key(name, schema), state, verbose=False):
                        ok += 1
                except Exception as e:
                    conn.rollback()
                    print(f"  [erro] {schema}.{name}: {e}")
                if i % 25 == 0 or i == len(todo):
                    print(f"  [{i}/{len(todo)}]")
            print(f"  {ok} documentados")

        state = load_state()
        print(f"\n{'=' * 50}")
        print(f"Total documentado: {len(state['objects'])}")
        print(f"Pendentes: {len(state['pending'])}")
    finally:
        conn.close()


def cmd_relink():
    """Regenera todos os MDs com backlinks (Referenciado por) atualizados."""
    conn = get_connection()
    try:
        state = load_state()
        count = 0
        for key in sorted(state["objects"].keys()):
            try:
                if document_one(conn, key, state, verbose=False):
                    count += 1
            except Exception as e:
                conn.rollback()
                print(f"  [erro] {key}: {e}")
        print(f"Relink concluído: {count} arquivos atualizados.")
    finally:
        conn.close()


def cmd_index():
    state = load_state()
    objects = state["objects"]
    pending = state["pending"]

    groups = [
        ("procedure", "Procedures & Functions", "procedures"),
        ("table", "Tabelas", "tables"),
        ("view", "Views", "views"),
    ]

    title = TARGETS[TARGET].get("title", TARGET)
    lines = [
        f"# 🐆 {title} — Knowledge Vault",
        "",
        f"_Banco: {TARGETS[TARGET]['label']}_  ",
        f"_Atualizado em: {datetime.now().strftime('%Y-%m-%d %H:%M')}_  ",
        f"_Objetos documentados: {len(objects)} | Pendentes: {len(pending)}_",
        "",
    ]

    for obj_type, label, subdir in groups:
        group = {k: v for k, v in objects.items() if v["type"] == obj_type}
        if not group:
            continue
        lines += [f"## {label}", ""]
        for key, meta in sorted(group.items()):
            name = key.split(".", 1)[-1]
            lines.append(f"- [[{subdir}/{key}]] — `{meta['schema']}.{name}` _{meta['documented_at']}_")
        lines.append("")

    if pending:
        lines += ["## Links Pendentes", ""]
        for p in sorted(pending):
            lines.append(f"- `{p}` ⏳")
        lines.append("")

    lines += [
        "## Legenda de tags (mecânicas, derivadas das referências nas definitions)",
        "",
        "| Tag | Significado literal |",
        "|-----|---------------------|",
        "| `sp-table` | procedure/function cuja definition referencia ao menos uma tabela documentada |",
        "| `sp-no-table` | procedure/function sem referência a tabela na definition |",
        "| `table-active` | tabela referenciada por ao menos uma procedure E uma view |",
        "| `table-no-consumer` | tabela referenciada por procedure, mas por nenhuma view |",
        "| `table-no-sp` | tabela referenciada por view, mas por nenhuma procedure |",
        "| `table-isolated` | tabela não referenciada por nenhuma procedure ou view documentada |",
        "| `view-active` | view que referencia tabela E é referenciada por outro objeto |",
        "| `view-no-consumer` | view que referencia tabela, mas não é referenciada por ninguém |",
        "| `view-no-table` | view sem referência a tabela, mas referenciada por alguém |",
        "| `view-isolated` | view sem referência a tabela e não referenciada |",
        "",
        "Nota: as tags cobrem apenas referências detectáveis via SQL estático das",
        "definitions no banco — SQL dinâmico (EXECUTE format(...)) e acessos feitos",
        "pela aplicação (ORM/queries no código) não contam.",
        "",
    ]

    VAULT_DIR.mkdir(parents=True, exist_ok=True)
    (VAULT_DIR / "Index.md").write_text("\n".join(lines), encoding="utf-8")
    print("Index atualizado: Index.md")
    print(f"  {len(objects)} documentados | {len(pending)} pendentes")


def cmd_graph():
    state = load_state()
    objects = state["objects"]
    pending = state["pending"]

    if not objects:
        print("Vault vazio. Documente algum objeto primeiro.")
        return

    print("=" * 60)
    print("  Jaguar Plus Vault — Grafo de Dependências")
    print("=" * 60)

    reverse: dict[str, list[str]] = {}
    for name, meta in objects.items():
        for ref in meta.get("references", []):
            reverse.setdefault(ref, []).append(name)

    for tipo, label in [("procedure", "PROCEDURES"), ("table", "TABELAS"), ("view", "VIEWS")]:
        group = [(k, v) for k, v in objects.items() if v["type"] == tipo]
        if not group:
            continue
        print(f"\n  [{label}]")
        for name, meta in sorted(group):
            refs = meta.get("references", [])
            used_by = reverse.get(name, [])
            print(f"\n  {name}")
            for r in refs:
                mark = "✓" if r in objects else "⏳"
                print(f"    → {r} {mark}")
            for u in used_by:
                print(f"    ← {u} (usa este)")

    if pending:
        print(f"\n  [PENDENTES — não documentados ainda]")
        for p in sorted(pending):
            used_by = reverse.get(p, [])
            ref_by = ", ".join(used_by) if used_by else "?"
            print(f"  ⏳ {p}  ← referenciado por: {ref_by}")

    print("\n" + "=" * 60)
    print(f"  Total: {len(objects)} documentados | {len(pending)} pendentes")
    print("=" * 60)


def cmd_pending():
    state = load_state()
    pending = state["pending"]
    objects = state["objects"]

    if not pending:
        print("Nenhum link pendente. Vault completo.")
        return

    reverse: dict[str, list[str]] = {}
    for name, meta in objects.items():
        for ref in meta.get("references", []):
            if ref in pending:
                reverse.setdefault(ref, []).append(name)

    print(f"Links pendentes ({len(pending)}):")
    for p in sorted(pending):
        used_by = reverse.get(p, [])
        ref_str = f"  ← {', '.join(used_by)}" if used_by else ""
        print(f"  ⏳ {p}{ref_str}")


def cmd_rebuild():
    state = load_state()
    documented = set(state["objects"].keys())
    all_refs: set[str] = set()
    for meta in state["objects"].values():
        all_refs.update(meta.get("references", []))
    state["pending"] = sorted(all_refs - documented)
    save_state(state)
    print(f"Pending recalculado: {len(state['pending'])} itens.")


def cmd_search(term: str):
    print(f"Buscando '{term}' no banco...")
    conn = get_connection()
    try:
        results = search_objects(conn, term)
        if not results:
            print("  Nenhum resultado.")
            return
        state = load_state()
        documented = set(state["objects"].keys())
        print(f"\n  {len(results)} resultado(s):")
        for r in results:
            key = object_key(r["name"], r["schema"])
            mark = "✓" if key in documented else ""
            print(f"  [{r['type']:9}] {r['schema']}.{r['name']} {mark}")
    finally:
        conn.close()


def cmd_who_uses(table_name: str):
    print(f"Buscando procedures que referenciam '{table_name}'...")
    conn = get_connection()
    try:
        procs = find_all_procedures_referencing(conn, table_name)
        if not procs:
            print("  Nenhuma procedure encontrada.")
            return
        state = load_state()
        documented = set(state["objects"].keys())
        print(f"\n  {len(procs)} procedure(s) referenciam '{table_name}':")
        for p in procs:
            mark = "✓" if p in documented else "⏳ não documentada"
            print(f"  {p}  {mark}")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    args = sys.argv[1:]
    if "--target" in args:
        i = args.index("--target")
        if i + 1 >= len(args):
            sys.exit("Uso: --target <nome declarado em targets.toml>")
        set_target(args[i + 1])
        del args[i:i + 2]
    if not args:
        print(__doc__)
        sys.exit(0)

    cmd = args[0].lower()

    if cmd == "index":
        cmd_index()
    elif cmd == "graph":
        cmd_graph()
    elif cmd == "pending":
        cmd_pending()
    elif cmd == "rebuild":
        cmd_rebuild()
    elif cmd == "relink":
        cmd_relink()
    elif cmd == "full-coverage":
        cmd_full_coverage()
    elif cmd == "who-uses":
        if len(args) < 2:
            print("Uso: python vault.py who-uses <tabela>")
            sys.exit(1)
        cmd_who_uses(args[1])
    elif cmd == "search":
        if len(args) < 2:
            print("Uso: python vault.py search <termo>")
            sys.exit(1)
        cmd_search(args[1])
    else:
        cmd_document(args[0])


if __name__ == "__main__":
    main()
