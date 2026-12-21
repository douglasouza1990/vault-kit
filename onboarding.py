"""onboarding.py — comandos para quem não é técnico e usa o vault-kit pelo Claude Code.

  python vk.py doctor                          confere tudo e diz em português o que falta
  python vk.py add-target NOME --host H --dbname D --user U [--port 5432] [--sslmode require]
  python vk.py set-password NOME               pede a senha numa janela e guarda em arquivo local (nunca no chat)
  python vk.py check-connection NOME           testa só a conexão de um banco
  python vk.py install-rules                   registra os vaults nas regras globais do Claude (com bloco marcado)

A senha nunca passa pelo Claude: set-password abre uma caixa de diálogo (ou pede no terminal) e grava
um arquivo só do usuário na pasta de dados do vault-kit.
"""
from __future__ import annotations

import argparse
import getpass
import os
import re
import shutil
import sys
from pathlib import Path

import vault_config

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")


def _q(value: str) -> str:
    """String TOML entre aspas, escapando barra e aspas."""
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ensure_config() -> Path:
    cfg = vault_config.config_path()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    if not cfg.exists():
        cfg.write_text("[settings]\n", encoding="utf-8")
    return cfg


def cmd_add_target(args) -> int:
    if not NAME_RE.match(args.name):
        print("Nome inválido: use só letras minúsculas, números e hífen (ex.: meu-banco).")
        return 1
    for label, val in (("host", args.host), ("dbname", args.dbname), ("user", args.user)):
        if not val or any(c in val for c in "\n\r\0"):
            print(f"Valor inválido em {label}.")
            return 1
    cfg = _ensure_config()
    if args.name in vault_config.load()["targets"]:
        print(f"O banco '{args.name}' já existe em {cfg}. Escolha outro nome.")
        return 1
    block = (f"\n[targets.{args.name}]\n"
             f"host = {_q(args.host)}\nport = {int(args.port)}\ndbname = {_q(args.dbname)}\n"
             f"user = {_q(args.user)}\nsslmode = {_q(args.sslmode)}\nread_only = true\n")
    with cfg.open("a", encoding="utf-8") as fh:
        fh.write(block)
    print(f"Banco '{args.name}' adicionado. Próximo passo: guardar a senha (set-password {args.name}).")
    return 0


def _ask_password_gui(title: str) -> str | None:
    try:
        import tkinter
        from tkinter import simpledialog
        root = tkinter.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        pw = simpledialog.askstring("vault-kit", title, show="*", parent=root)
        root.destroy()
        return pw
    except Exception:  # noqa: BLE001 — sem tkinter ou sem tela
        return None


def cmd_set_password(args) -> int:
    targets = vault_config.load()["targets"]
    if args.name not in targets:
        print(f"Banco '{args.name}' não existe. Bancos cadastrados: {', '.join(targets) or 'nenhum'}.")
        return 1
    prompt = f"Senha do banco '{args.name}' (usuário {targets[args.name].get('user', '?')}):"
    if sys.stdin.isatty():
        pw = getpass.getpass(prompt + " ")
    else:
        pw = _ask_password_gui(prompt)
        if pw is None:
            print("Não consegui abrir a caixa de senha. Rode no terminal do computador:\n"
                  f"  python vk.py set-password {args.name}")
            return 1
    pw = (pw or "").strip()
    if not pw:
        print("Senha vazia, nada foi gravado.")
        return 1
    secrets = vault_config.home() / "secrets"
    secrets.mkdir(parents=True, exist_ok=True)
    pf = secrets / f"{args.name}.pw"
    fd = os.open(str(pf), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(pw + "\n")
    try:
        os.chmod(pf, 0o600)
    except OSError:
        pass
    cfg = vault_config.config_path()
    text = cfg.read_text(encoding="utf-8")
    header = f"[targets.{args.name}]"
    lines = text.splitlines()
    out, i, done = [], 0, False
    while i < len(lines):
        out.append(lines[i])
        if lines[i].strip() == header:
            j = i + 1
            while j < len(lines) and not lines[j].lstrip().startswith("["):
                if not re.match(r"\s*password_(file|env)\s*=", lines[j]):
                    out.append(lines[j])
                j += 1
            out.append(f"password_file = {_q(str(pf))}")
            i, done = j, True
            continue
        i += 1
    if not done:
        print("Não achei o bloco do banco no targets.toml.")
        return 1
    cfg.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"Senha guardada em {pf} (só você lê). Próximo passo: check-connection {args.name}.")
    return 0


def _try_connect(name: str, t: dict) -> str:
    """Devolve '' se conectou; senão a mensagem em português."""
    try:
        import psycopg2
    except ImportError:
        return "falta instalar o psycopg2 (pip install psycopg2-binary)"
    try:
        conn = t["conn"]()
        c = psycopg2.connect(connect_timeout=15, **conn)
        cur = c.cursor()
        cur.execute("SELECT 1")
        c.close()
        return ""
    except SystemExit as e:
        return str(e)
    except Exception as e:  # noqa: BLE001
        msg = str(e).strip().splitlines()[0] if str(e).strip() else repr(e)
        low = msg.lower()
        if "password" in low and ("authentication" in low or "no password" in low):
            return "senha errada ou ausente (rode set-password)"
        if "timeout" in low or "could not translate" in low or "could not connect" in low:
            return "não alcançou o servidor (VPN ligada? host e porta certos?)"
        if "ssl" in low:
            return "o servidor recusou SSL; peça ao responsável o sslmode correto"
        return msg[:160]


def cmd_check_connection(args) -> int:
    targets = vault_config.build_targets()
    if args.name not in targets:
        print(f"Banco '{args.name}' não existe. Bancos cadastrados: {', '.join(targets) or 'nenhum'}.")
        return 1
    err = _try_connect(args.name, targets[args.name])
    print(f"{args.name}: OK, conectou (somente leitura)." if not err else f"{args.name}: FALHOU — {err}")
    return 0 if not err else 1


def cmd_doctor(_args) -> int:
    ok_all = True

    def line(ok: bool, text: str) -> None:
        nonlocal ok_all
        ok_all = ok_all and ok
        print(("[OK]    " if ok else "[FALTA] ") + text)

    v = sys.version_info
    line(v >= (3, 11), f"Python {v.major}.{v.minor} (precisa 3.11 ou mais novo)")
    try:
        import psycopg2  # noqa: F401
        line(True, "psycopg2 instalado")
    except ImportError:
        line(False, "psycopg2 não instalado -> pip install psycopg2-binary")
    cb = vault_config.claude_bin()
    line(bool(cb), "Claude Code encontrado" if cb else
         "Claude Code não está no PATH (só afeta descrever/auditar; leitura do banco funciona)")
    cfg = vault_config.config_path()
    line(cfg.exists(), f"arquivo de bancos: {cfg}" if cfg.exists() else "ainda não há bancos cadastrados -> add-target")
    if cfg.exists():
        try:
            targets = vault_config.build_targets()
        except SystemExit as e:
            line(False, str(e))
            targets = {}
        if cfg.exists() and not targets:
            line(False, "nenhum banco cadastrado -> add-target")
        for name, t in targets.items():
            err = _try_connect(name, t)
            line(not err, f"banco '{name}': conectou" if not err else f"banco '{name}': {err}")
            if not err:
                notes = sum(1 for _ in Path(t["vault_dir"]).glob("*/*.md")) if Path(t["vault_dir"]).exists() else 0
                print(f"         notas já geradas: {notes}" + ("  -> falta rodar full-coverage" if notes == 0 else ""))
    print("\nTudo certo." if ok_all else "\nResolva os itens [FALTA] acima.")
    return 0 if ok_all else 1

MARK_BEGIN = "<!-- vault-kit:begin -->"
MARK_END = "<!-- vault-kit:end -->"


def cmd_install_rules(args) -> int:
    """Grava (ou atualiza) um bloco em ~/.claude/CLAUDE.md para que QUALQUER sessão do Claude Code
    saiba onde estão os vaults e leia a nota antes de responder sobre o banco."""
    targets = vault_config.build_targets()
    if not targets:
        print("Nenhum banco cadastrado ainda (rode add-target primeiro).")
        return 1
    claude_dir = Path(args.claude_dir).expanduser() if args.claude_dir else Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    f = claude_dir / "CLAUDE.md"
    here = Path(__file__).resolve().parent
    rows = "\n".join(f"- `{n}` -> notas em `{t['vault_dir']}`" for n, t in targets.items())
    block = f"""{MARK_BEGIN}
## Documentação dos bancos (vault-kit)
Antes de analisar, consultar ou criar objeto em um dos bancos abaixo, leia a nota do objeto
(`procedures/`, `tables/`, `views/`) na pasta do vault. Não afirme estrutura de tabela ou procedure sem ler a nota
ou consultar o banco. Se a nota avisar que a definition mudou, confie no SQL. Objeto sem nota:
`python {here / "vk.py"} vault --target <nome> <objeto>`.
Toda resposta sobre esses bancos termina com `Fonte: <nota lida ou query feita>`.
{rows}
Manutenção e regras completas: `{here / "CLAUDE.md"}`.
{MARK_END}
"""
    text = f.read_text(encoding="utf-8") if f.exists() else ""
    if MARK_BEGIN in text and MARK_END in text:
        a, b = text.index(MARK_BEGIN), text.index(MARK_END) + len(MARK_END)
        new = text[:a] + block.rstrip("\n") + text[b:]
    else:
        new = text.rstrip("\n") + ("\n\n" if text.strip() else "") + block
    f.write_text(new, encoding="utf-8")
    print(f"Regras gravadas em {f}. Qualquer sessão nova do Claude Code já sabe onde estão seus vaults.")
    return 0


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="vk.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor")
    a = sub.add_parser("add-target")
    a.add_argument("name")
    a.add_argument("--host", required=True)
    a.add_argument("--dbname", required=True)
    a.add_argument("--user", required=True)
    a.add_argument("--port", type=int, default=5432)
    a.add_argument("--sslmode", default="require",
                   choices=["disable", "allow", "prefer", "require", "verify-ca", "verify-full"])
    s = sub.add_parser("set-password")
    s.add_argument("name")
    c = sub.add_parser("check-connection")
    c.add_argument("name")
    r = sub.add_parser("install-rules")
    r.add_argument("--claude-dir", default=None, help="pasta de config do Claude (padrão ~/.claude)")
    args = p.parse_args(argv)
    return {"install-rules": cmd_install_rules, "doctor": cmd_doctor, "add-target": cmd_add_target,
            "set-password": cmd_set_password, "check-connection": cmd_check_connection}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
