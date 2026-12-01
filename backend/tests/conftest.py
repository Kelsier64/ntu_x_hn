import os
import tempfile
from pathlib import Path

# Tests never reach AWS and never touch the demo database. load_dotenv does not override
# variables that are already set, so these win over the developer's .env.
os.environ["AI_MODE"] = "offline"
os.environ["SQLITE_PATH"] = str(Path(tempfile.mkdtemp(prefix="ntu-hn-test-")) / "test.sqlite3")
