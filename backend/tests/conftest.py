import sys
from pathlib import Path

# Permet `import app` quel que soit le dossier depuis lequel pytest est lancé.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
