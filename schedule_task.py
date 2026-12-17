"""schedule_task.py — agenda `weekly.py` toda segunda 07:00 (hora local).

macOS    LaunchAgent em ~/Library/LaunchAgents
Windows  Agendador de Tarefas (schtasks)
Linux    só imprime a linha de crontab (não altera o crontab)

Uso: python schedule_task.py install | uninstall | print
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAME = "vault-kit-weekly"
LABEL = "com.vault-kit.weekly"
PY = sys.executable
CMD = [PY, str(HERE / "weekly.py")]


def mac_plist() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def mac_path() -> str:
    """PATH fixo e mínimo (não herda o do terminal atual); inclui a pasta do `claude`."""
    extra = []
    claude = shutil.which("claude")
    if claude:
        extra.append(str(Path(claude).parent))
    return ":".join(extra + ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"])


def mac_xml() -> str:
    args = "".join(f"<string>{a}</string>" for a in CMD)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{LABEL}</string>
<key>ProgramArguments</key><array>{args}</array>
<key>EnvironmentVariables</key><dict><key>PYTHONUTF8</key><string>1</string>
<key>PATH</key><string>{mac_path()}</string></dict>
<key>StartCalendarInterval</key><dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>7</integer><key>Minute</key><integer>0</integer></dict>
<key>WorkingDirectory</key><string>{HERE}</string>
</dict></plist>
"""


def win_cmd() -> list[str]:
    tr = " ".join(f'"{a}"' for a in CMD)
    return ["schtasks", "/Create", "/SC", "WEEKLY", "/D", "MON", "/ST", "07:00", "/TN", NAME, "/TR", tr, "/F"]


def main() -> None:
    action = sys.argv[1] if len(sys.argv) > 1 else "print"
    if action not in ("install", "uninstall", "print"):
        sys.exit(__doc__)
    if sys.platform == "darwin":
        if action == "print":
            print(mac_xml()); return
        p = mac_plist()
        domain = f"gui/{os.getuid()}"
        if action == "install":
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(mac_xml(), encoding="utf-8")
            subprocess.run(["launchctl", "bootout", domain, str(p)], capture_output=True)
            subprocess.run(["launchctl", "bootstrap", domain, str(p)], check=True)
            print(f"instalado: {p}")
        else:
            subprocess.run(["launchctl", "bootout", domain, str(p)], capture_output=True)
            p.unlink(missing_ok=True)
            print("removido")
    elif sys.platform == "win32":
        if action == "print":
            print(" ".join(win_cmd())); return
        if action == "install":
            subprocess.run(win_cmd(), check=True)
            print(f"tarefa criada: {NAME}")
        else:
            subprocess.run(["schtasks", "/Delete", "/TN", NAME, "/F"], check=True)
    else:
        print(f'0 7 * * 1 PYTHONUTF8=1 {" ".join(CMD)}   # adicione ao crontab -e')


if __name__ == "__main__":
    main()
