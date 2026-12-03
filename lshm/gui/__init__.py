"""LSHM desktop app: `lshm-gui` (or `python3 -m lshm.gui`)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="lshm-gui", description="LSHM - Linux System Health Monitor (desktop app)")
    p.add_argument("--db", help="history database path (default: ~/.local/share/lshm/history.db)")
    p.add_argument("--config", help="config file (default: ~/.config/lshm/config.toml)")
    p.add_argument("--no-record", action="store_true", help="don't write history while open")
    p.add_argument("--install-desktop", action="store_true", help="add LSHM to the app launcher and exit")
    p.add_argument("--uninstall-desktop", action="store_true", help="remove LSHM from the app launcher and exit")
    args = p.parse_args(argv)

    if args.install_desktop or args.uninstall_desktop:
        from lshm.gui.desktop import install_desktop, uninstall_desktop

        files = install_desktop() if args.install_desktop else uninstall_desktop()
        for f in files:
            print(("Wrote " if args.install_desktop else "Removed ") + str(f))
        if args.install_desktop:
            print("LSHM should now appear in your app launcher (log out and in if it doesn't).")
        return 0

    try:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw  # noqa: F401
    except (ImportError, ValueError) as exc:
        print(f"The desktop app needs GTK 4 and libadwaita ({exc}).\n"
              "Install them with:  sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1\n"
              "and create your venv with --system-site-packages so it can see them.", file=sys.stderr)
        return 1
    if (Adw.get_major_version(), Adw.get_minor_version()) < (1, 5):
        print(f"The desktop app needs libadwaita 1.5 or newer (found {Adw.get_major_version()}."
              f"{Adw.get_minor_version()}): Debian 13 or Ubuntu 24.04. Use `lshm` (terminal UI) instead.",
              file=sys.stderr)
        return 1

    from lshm.config import load_config
    from lshm.gui.app import LshmApplication
    from lshm.store import Store
    from lshm.util import default_db_path

    cfg = load_config(Path(args.config) if args.config else None)
    store = Store(Path(args.db) if args.db else default_db_path())
    try:
        return LshmApplication(cfg, store, record=not args.no_record).run(sys.argv[:1])
    finally:
        store.close()
