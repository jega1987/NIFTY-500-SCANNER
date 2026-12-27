import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["CAPITAL_PER_TRADE"] = "50000"
