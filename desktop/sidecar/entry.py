"""PyInstaller entry point: the `bibliotheque-server` program started by the Tauri window."""

import multiprocessing
import sys

from biblio.desktop import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
