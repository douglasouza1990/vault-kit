"""weekly.py — manutenção semanal dos vaults (substitui os cron_*.sh; roda igual em Mac e Windows).

Fase 1 (relink): documenta objetos referenciados e ainda sem nota (até 4 rodadas),
  relink, index e HTML. Marca nas notas as descrições defasadas (def_md5).
Fase 2 (audit): backup do descriptions.json, refresh das descrições defasadas,
  audit de uma amostra rotativa, lint, relink, index e HTML; mantém 8 backups.

Uso: python weekly.py [--only a,b] [--skip-refresh] [--sample 40]
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import subprocess
import sys
from pathlib import Path

import vault_config

HERE = Path(__file__).resolve().parent
ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
LOG = None


def log(msg: str) -> None:
    line = msg.rstrip()
    print(line, flush=True)
    if LOG:
        LOG.write(line + "\n")
        LOG.flush()


def run(script: str, *args: str, tail: int = 0) -> str:
    proc = subprocess.run([sys.executable, str(HERE / script), *args], cwd=HERE, env=ENV,
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        log(f"  ! {script} {' '.join(args)} saiu com código {proc.returncode}: {out.strip()[-300:]}")
    if tail:
        for line in out.strip().splitlines()[-tail:]:
            log("  " + line)
    return out


def pending(target: str) -> list[str]:
    out = run("vault.py", "--target", target, "pending")
    names = []
    for line in out.splitlines():
        if "⏳" in line:
            parts = line.split()
            if len(parts) >= 2:
                names.append(parts[1])
    return names


def refresh_phase(target: str) -> None:
    log(f"--- relink: {target}")
    for rnd in range(1, 5):
        pend = pending(target)
        if not pend:
            break
        log(f"  pendentes (rodada {rnd}): {len(pend)}")
        for obj in pend:
            run("vault.py", "--target", target, obj)
        run("vault.py", "--target", target, "relink")
    run("vault.py", "--target", target, "relink", tail=1)
    run("vault.py", "--target", target, "index", tail=1)
    run("build_html.py", "--target", target, tail=1)


def audit_phase(target: str, sample: int, skip_refresh: bool) -> None:
    log(f"--- audit: {target}")
    vdir = vault_config.build_targets()[target]["vault_dir"]
    desc = vdir / "descriptions.json"
    if desc.exists():
        (vdir / f"descriptions.bkp-{dt.date.today():%Y%m%d}.json").write_bytes(desc.read_bytes())
    if not skip_refresh:
        seed = f"{dt.date.today():%G%V}"  # ano ISO + semana: amostra rotativa
        log("  [1/3] refresh — objetos alterados no banco")
        run("refresh_descriptions.py", "refresh", "--target", target, tail=4)
        log(f"  [2/3] audit — amostra de {sample}")
        run("refresh_descriptions.py", "audit", "--target", target, "--sample", str(sample),
            "--seed", seed, tail=4)
    log("  [3/3] lint de padrões")
    run("lint_standards.py", "--target", target, "--write-tags")
    since = (dt.date.today() - dt.timedelta(days=7)).isoformat()
    run("lint_standards.py", "--target", target, "--new-since", since, tail=3)
    run("vault.py", "--target", target, "relink", tail=1)
    run("vault.py", "--target", target, "index", tail=1)
    run("build_html.py", "--target", target, tail=1)
    for old in sorted(vdir.glob("descriptions.bkp-*.json"), reverse=True)[8:]:
        old.unlink()


def main() -> None:
    global LOG
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="targets separados por vírgula (default: todos)")
    ap.add_argument("--skip-refresh", action="store_true", help="não chama o Claude (sem custo de cota)")
    ap.add_argument("--sample", type=int, default=40)
    args = ap.parse_args()

    targets = list(vault_config.build_targets())
    if args.only:
        wanted = [t.strip() for t in args.only.split(",") if t.strip()]
        unknown = [t for t in wanted if t not in targets]
        if unknown:
            sys.exit(f"targets desconhecidos: {unknown} (declarados: {targets})")
        targets = wanted
    if not targets:
        sys.exit(f"nenhum target em {vault_config.config_path()} — rode: python vk.py init")

    LOG = open(vault_config.logs_dir() / "weekly.log", "a", encoding="utf-8")
    log(f"=== {dt.datetime.now():%Y-%m-%d %H:%M:%S} início ({', '.join(targets)})")
    for t in targets:
        try:
            refresh_phase(t)
            audit_phase(t, args.sample, args.skip_refresh)
        except Exception as exc:  # um banco fora do ar não derruba os outros
            log(f"  ! {t}: {exc}")
    log(f"=== {dt.datetime.now():%Y-%m-%d %H:%M:%S} fim")


if __name__ == "__main__":
    main()
