"""PyInstaller entry. Keeps desktop.smm_runtime as a real package import."""
from desktop.smm_runtime.__main__ import main
import sys

if __name__ == "__main__":
    sys.exit(main())
