#!/usr/bin/env python3
"""vk.py — ponto de entrada do vault-kit.

  python vk.py init                      cria a pasta de dados e um targets.toml de exemplo
  python vk.py targets                   lista os bancos declarados
  python vk.py vault ...                 repassa para vault.py   (ex.: vault --target x full-coverage)
  python vk.py refresh ...               repassa para refresh_descriptions.py
  python vk.py lint ...                  repassa para lint_standards.py
  python vk.py html ...                  repassa para build_html.py
  python vk.py weekly [--only a,b]       manutenção semanal (relink + refresh + audit + lint)
  python vk.py schedule install|uninstall|print
  python vk.py doctor                    confere o ambiente e os bancos, em português
  python vk.py add-target NOME --host H --dbname D --user U
  python vk.py set-password NOME         senha por caixa de diálogo, nunca pelo chat
  python vk.py check-connection NOME
  python vk.py install-rules             registra os vaults nas regras globais do Claude
"""
import os
import subprocess
import sys
from pathlib import Path

import vault_config

HERE = Path(__file__).resolve().parent
SCRIPTS = {"vault": "vault.py", "refresh": "refresh_descriptions.py", "lint": "lint_standards.py",
           "html": "build_html.py", "attention": "attention_points.py",
           "weekly": "weekly.py", "schedule": "schedule_task.py",
           "doctor": "onboarding.py", "add-target": "onboarding.py",
           "set-password": "onboarding.py", "check-connection": "onboarding.py",
           "install-rules": "onboarding.py"}


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print(__doc__); return
    cmd, rest = sys.argv[1], sys.argv[2:]
    if cmd == "init":
        h = vault_config.home()
        h.mkdir(parents=True, exist_ok=True)
        cfg = vault_config.config_path()
        if cfg.exists():
            print(f"já existe: {cfg}")
        else:
            cfg.write_text((HERE / "targets.example.toml").read_text(encoding="utf-8"), encoding="utf-8")
            print(f"criado: {cfg}\nedite com os bancos a que você tem acesso.")
    elif cmd == "targets":
        t = vault_config.build_targets()
        for n, v in t.items():
            print(f"{n:24} {v['label']}  ->  {v['vault_dir']}")
        if not t:
            print(f"nenhum target em {vault_config.config_path()} (rode: python vk.py init)")
    elif cmd in SCRIPTS:
        env = {**os.environ, "PYTHONUTF8": "1"}
        extra = [cmd] if SCRIPTS[cmd] == "onboarding.py" else []
        sys.exit(subprocess.call([sys.executable, str(HERE / SCRIPTS[cmd]), *extra, *rest], cwd=HERE, env=env))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
