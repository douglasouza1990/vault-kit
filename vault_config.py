"""vault_config.py — configuração por usuário do vault-kit (Mac, Windows e Linux).

Cada pessoa declara só os bancos a que tem acesso em `targets.toml`, dentro da
pasta de dados do vault-kit. Nada de host, usuário ou senha vive no código.

Pasta de dados (ordem): $VAULT_KIT_HOME; senão
  macOS    ~/Library/Application Support/vault-kit
  Windows  %APPDATA%\\vault-kit
  Linux    $XDG_CONFIG_HOME/vault-kit ou ~/.config/vault-kit
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    sys.exit("vault-kit precisa de Python 3.11 ou mais novo (módulo tomllib).")


def home() -> Path:
    env = os.environ.get("VAULT_KIT_HOME")
    if env:
        return Path(env).expanduser()
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "vault-kit"


def config_path() -> Path:
    return home() / "targets.toml"


def load() -> dict:
    p = config_path()
    if not p.exists():
        return {"settings": {}, "targets": {}}
    with p.open("rb") as fh:
        data = tomllib.load(fh)
    data.setdefault("settings", {})
    data.setdefault("targets", {})
    return data


def vaults_dir() -> Path:
    custom = load()["settings"].get("vaults_dir")
    return Path(custom).expanduser() if custom else home() / "vaults"


def logs_dir() -> Path:
    d = home() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def claude_bin() -> str | None:
    import shutil
    custom = load()["settings"].get("claude_bin")
    return custom or shutil.which("claude")


def _password(name: str, t: dict) -> str | None:
    """Ordem: variável de ambiente nomeada em password_env; arquivo em
    password_file; senão None (o libpq usa ~/.pgpass ou pgpass.conf)."""
    env = t.get("password_env")
    if env and os.environ.get(env):
        return os.environ[env]
    pf = t.get("password_file")
    if pf:
        path = Path(pf).expanduser()
        if not path.exists():
            sys.exit(f"[{name}] password_file não encontrado: {path}")
        return path.read_text(encoding="utf-8").strip()
    if env:
        sys.exit(f"[{name}] defina a variável de ambiente {env} (senha do banco)")
    return None


def build_targets() -> dict:
    """Converte targets.toml no dicionário usado pelos scripts."""
    cfg = load()
    base = vaults_dir()
    out = {}
    for name, t in cfg["targets"].items():
        missing = [k for k in ("host", "user") if not t.get(k)]
        if missing:
            sys.exit(f"[{name}] faltam chaves em targets.toml: {missing}")
        vdir = Path(t["vault_dir"]).expanduser() if t.get("vault_dir") else base / name

        def conn(t=t, name=name):
            kw = dict(host=t["host"], port=int(t.get("port", 5432)),
                      dbname=t.get("dbname", "postgres"), user=t["user"],
                      sslmode=t.get("sslmode") or ("prefer" if t["host"] in ("localhost", "127.0.0.1", "::1") else "require"))
            pw = _password(name, t)
            if pw:
                kw["password"] = pw
            if t.get("read_only", True):
                kw["options"] = "-c default_transaction_read_only=on"
            return kw

        label = t.get("label") or f"{name} ({t['host']}:{t.get('port', 5432)}/{t.get('dbname', 'postgres')})"
        out[name] = {"vault_dir": vdir, "label": label, "conn": conn,
                     "title": t.get("title") or name}
    return out
