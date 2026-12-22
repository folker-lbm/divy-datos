"""T139: la misma prueba que prueba_t139.py con un grupo de regiones que usa el oleaje global (caribe y sudamerica)."""
import os
import sys
from pathlib import Path

os.environ['T139_GRUPOS'] = 'caribe sudamerica'
sys.path.insert(0, str(Path(__file__).resolve().parent))
import prueba_t139  # noqa: E402

prueba_t139.main()
