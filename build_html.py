#!/usr/bin/env python3
"""
build_html.py — Gera um HTML navegável (arquivo único) a partir das notas .md
de um vault de db-docs. Sem dependências externas, sem CDN: abre no browser
com duplo clique e funciona offline.

Uso:
  python build_html.py [--target NAME] [--out <arquivo.html>]

Default: --target NAME, saída em <vault>/browse.html
Busca instantânea por nome/descrição, navegação por wikilink, filtro por tipo/tag.
"""

import argparse
import html
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import vault_config

VAULTS_BASE = vault_config.vaults_dir()
TARGETS = {n: (t["vault_dir"], t["label"]) for n, t in vault_config.build_targets().items()}
KINDS = [("procedures", "procedure"), ("tables", "table"), ("views", "view")]


def parse_note(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    tags = []
    m = re.match(r"^---\s*\ntags:\s*\[([^\]]*)\]\s*\n---\s*\n", text)
    if m:
        tags = [t.strip() for t in m.group(1).split(",") if t.strip()]
        text = text[m.end():]
    desc = ""
    d = re.search(r"^## Descrição\s*\n+(.+?)(?=\n## |\Z)", text, re.S | re.M)
    if d:
        desc = d.group(1).strip()
    # preview limpo: sem marcação de wikilink, código ou aviso de defasagem
    preview = re.sub(r"^>.*$", "", desc, flags=re.M)
    preview = re.sub(r"\[\[([^\]|#]+)\]\]", r"\1", preview).replace("`", "")
    preview = re.sub(r"\s+", " ", preview).strip()
    links = sorted(set(re.findall(r"\[\[([^\]|#]+)\]\]", text)))
    return {
        "name": path.stem,
        "tags": tags,
        "desc": desc,
        "links": links,
        "preview": preview,
        "body": text.strip(),
        "stale": "definition mudou no banco" in text,
        "errata": "Erros já cometidos" in text,
    }


def safe_json(data) -> str:
    """JSON para dentro de <script>: escapa < > & e separadores de linha Unicode,
    para que nenhum dado do banco feche a tag <script> ou injete HTML."""
    return (json.dumps(data, ensure_ascii=False)
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def md_to_html(body: str, known: set) -> str:
    """Conversão mínima: blocos SQL, tabelas markdown, headings, listas, wikilinks."""
    out, i = [], 0
    lines = body.split("\n")
    while i < len(lines):
        line = lines[i]
        if line.startswith("```"):
            j = i + 1
            code = []
            while j < len(lines) and not lines[j].startswith("```"):
                code.append(lines[j]); j += 1
            out.append("<pre><code>" + html.escape("\n".join(code)) + "</code></pre>")
            i = j + 1
            continue
        if line.startswith("|"):
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                rows.append(lines[i]); i += 1
            cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows]
            cells = [c for c in cells if not all(re.fullmatch(r":?-{2,}:?", x or "") for x in c)]
            if cells:
                head = "".join(f"<th>{inline(c, known)}</th>" for c in cells[0])
                body_rows = "".join(
                    "<tr>" + "".join(f"<td>{inline(c, known)}</td>" for c in row) + "</tr>"
                    for row in cells[1:]
                )
                out.append(f"<div class=tw><table><thead><tr>{head}</tr></thead><tbody>{body_rows}</tbody></table></div>")
            continue
        if line.startswith("# "):  # H1 = nome do objeto, já exibido no cabeçalho
            i += 1
            continue
        if line.startswith("#"):
            lvl = len(line) - len(line.lstrip("#"))
            out.append(f"<h{min(lvl+1,6)}>{inline(line.lstrip('# '), known)}</h{min(lvl+1,6)}>")
        elif line.startswith("> "):
            out.append(f"<blockquote>{inline(line[2:], known)}</blockquote>")
        elif line.startswith("- "):
            items = []
            while i < len(lines) and lines[i].startswith("- "):
                items.append(f"<li>{inline(lines[i][2:], known)}</li>"); i += 1
            out.append("<ul>" + "".join(items) + "</ul>")
            continue
        elif line.strip():
            out.append(f"<p>{inline(line, known)}</p>")
        i += 1
    return "\n".join(out)


def inline(s: str, known: set) -> str:
    s = html.escape(s)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    # itálico só com _ delimitado por espaço/início/fim — nomes SQL (vw_global_x)
    # têm underscore interno e não podem virar <em>
    s = re.sub(r"(?<![\w])_([^_\n]+)_(?![\w])", r"<em>\1</em>", s)

    def link(m):
        name = m.group(1)
        if name in known:
            return f'<a href="#" data-go="{html.escape(name)}">{html.escape(name)}</a>'
        return html.escape(name)

    return re.sub(r"\[\[([^\]|#]+)\]\]", link, s)


TEMPLATE = """<!doctype html>
<html lang=pt-BR><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--bg:#fff;--fg:#1a1a1a;--muted:#666;--line:#e3e3e3;--accent:#0b6b5f;--code:#f6f8fa;--warn:#b45309}
@media(prefers-color-scheme:dark){:root{--bg:#16181c;--fg:#e6e6e6;--muted:#9aa0a6;--line:#2c2f36;--accent:#4fd1c5;--code:#1e2127;--warn:#fbbf24}}
*{box-sizing:border-box}
body{margin:0;font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:var(--bg);color:var(--fg);display:flex;height:100vh;overflow:hidden}
#side{width:340px;min-width:260px;border-right:1px solid var(--line);display:flex;flex-direction:column}
#head{padding:12px;border-bottom:1px solid var(--line)}
#head h1{margin:0 0 2px;font-size:14px}
#head .sub{font-size:11px;color:var(--muted)}
#q{width:100%;margin-top:8px;padding:7px 9px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);font-size:13px}
#filters{display:flex;gap:4px;flex-wrap:wrap;margin-top:8px}
#filters button{font:11px/1 inherit;padding:5px 8px;border:1px solid var(--line);border-radius:99px;background:transparent;color:var(--muted);cursor:pointer}
#filters button.on{background:var(--accent);border-color:var(--accent);color:#fff}
#list{overflow-y:auto;flex:1}
#list .it{padding:7px 12px;border-bottom:1px solid var(--line);cursor:pointer;font-size:13px}
#list .it:hover{background:var(--code)}
#list .it.sel{background:var(--code);border-left:3px solid var(--accent);padding-left:9px}
#list .it .k{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.4px}
#list .it .d{font-size:11px;color:var(--muted);margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#main{flex:1;overflow-y:auto;padding:24px 32px}
#main h2{margin-top:0}
#main table{border-collapse:collapse;font-size:13px;width:100%}
#main th,#main td{border:1px solid var(--line);padding:5px 8px;text-align:left}
#main th{background:var(--code)}
.tw{overflow-x:auto;margin:10px 0}
pre{background:var(--code);padding:12px;border-radius:6px;overflow-x:auto;font-size:12px}
code{background:var(--code);padding:1px 4px;border-radius:3px;font-size:12.5px}
pre code{background:none;padding:0}
blockquote{border-left:3px solid var(--warn);margin:10px 0;padding:6px 12px;color:var(--warn);background:var(--code)}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.badge{display:inline-block;font-size:10px;padding:2px 7px;border-radius:99px;border:1px solid var(--line);color:var(--muted);margin-right:4px}
.empty{color:var(--muted);padding:40px;text-align:center}
</style></head><body>
<div id=side>
  <div id=head><h1>__TITLE__</h1><div class=sub>__SUB__</div>
    <input id=q placeholder="Buscar nome ou descrição…" autofocus>
    <div id=filters>
      <button data-f=all class=on>Todos</button>
      <button data-f=procedure>Procedures</button>
      <button data-f=table>Tabelas</button>
      <button data-f=view>Views</button>
      <button data-f=errata>Com errata</button>
      <button data-f=stale>Defasadas</button>
    </div>
  </div>
  <div id=list></div>
</div>
<div id=main><div class=empty>Selecione um objeto à esquerda</div></div>
<script>
const DATA = __DATA__;
let filter = 'all', sel = null;
const listEl = document.getElementById('list'), mainEl = document.getElementById('main'), qEl = document.getElementById('q');
const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function matches(o, q){
  if (filter === 'errata' && !o.errata) return false;
  if (filter === 'stale' && !o.stale) return false;
  if (['procedure','table','view'].includes(filter) && o.kind !== filter) return false;
  if (!q) return true;
  q = q.toLowerCase();
  return o.name.toLowerCase().includes(q) || (o.preview||'').toLowerCase().includes(q);
}
function render(){
  const q = qEl.value.trim();
  const items = DATA.filter(o => matches(o, q));
  listEl.innerHTML = items.length ? items.map(o =>
    `<div class="it${o.name===sel?' sel':''}" data-n="${esc(o.name)}">
       <div class=k>${esc(o.kind)}${o.stale?' · ⚠︎ defasada':''}${o.errata?' · errata':''}</div>
       <div>${esc(o.name)}</div>
       ${o.preview?`<div class=d>${esc(o.preview.slice(0,90))}</div>`:''}
     </div>`).join('') : '<div class=empty>Nada encontrado</div>';
  document.title = items.length + ' objetos — ' + document.title.split('—').pop().trim();
}
function show(name){
  const o = DATA.find(x => x.name === name);
  if (!o) return;
  sel = name;
  mainEl.innerHTML = `<h2>${esc(o.name)}</h2><div>${o.tags.map(t=>`<span class=badge>${esc(t)}</span>`).join('')}</div>` + o.html;
  mainEl.scrollTop = 0;
  render();
  history.replaceState(null,'','#'+encodeURIComponent(name));
}
listEl.addEventListener('click', e => { const it = e.target.closest('.it'); if (it) show(it.dataset.n); });
mainEl.addEventListener('click', e => { const a = e.target.closest('[data-go]'); if (a) { e.preventDefault(); show(a.dataset.go); } });
qEl.addEventListener('input', render);
document.querySelectorAll('#filters button').forEach(b => b.addEventListener('click', () => {
  document.querySelectorAll('#filters button').forEach(x => x.classList.remove('on'));
  b.classList.add('on'); filter = b.dataset.f; render();
}));
document.addEventListener('keydown', e => { if (e.key === '/' && document.activeElement !== qEl) { e.preventDefault(); qEl.focus(); } });
render();
if (location.hash) show(decodeURIComponent(location.hash.slice(1)));
</script></body></html>
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", default=next(iter(TARGETS), None), choices=list(TARGETS))
    ap.add_argument("--out")
    args = ap.parse_args()

    vault_name, label = TARGETS[args.target]
    vault = VAULTS_BASE / vault_name
    if not vault.exists():
        sys.exit(f"Vault não encontrado: {vault}")

    notes = []
    for subdir, kind in KINDS:
        for f in sorted((vault / subdir).glob("*.md")):
            n = parse_note(f)
            n["kind"] = kind
            notes.append(n)

    known = {n["name"] for n in notes}
    data = [{
        "name": n["name"], "kind": n["kind"], "tags": n["tags"],
        "desc": n["desc"], "preview": n["preview"], "stale": n["stale"], "errata": n["errata"],
        "html": md_to_html(n["body"], known),
    } for n in notes]

    counts = {k: sum(1 for n in notes if n["kind"] == k) for _, k in KINDS}
    sub = (f"{len(notes)} objetos — {counts['procedure']} procedures, "
           f"{counts['table']} tabelas, {counts['view']} views · "
           f"gerado {datetime.now().strftime('%Y-%m-%d %H:%M')}")

    out = Path(args.out) if args.out else vault / "browse.html"
    page = (TEMPLATE
            .replace("__TITLE__", html.escape(label))
            .replace("__SUB__", html.escape(sub))
            .replace("__DATA__", safe_json(data)))
    out.write_text(page, encoding="utf-8")
    print(f"{out}  ({len(notes)} objetos, {out.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
