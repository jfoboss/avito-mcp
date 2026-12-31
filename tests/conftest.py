"""Keep imported server globals away from the developer's real Avito state."""

import atexit
import os
import shutil
import tempfile
from pathlib import Path

_TEST_HOME = Path(tempfile.mkdtemp(prefix="avito-mcp-tests-"))
atexit.register(shutil.rmtree, _TEST_HOME, ignore_errors=True)

os.environ["AVITO_MCP_HOME"] = str(_TEST_HOME)
os.environ["AVITO_MCP_DATABASE"] = str(_TEST_HOME / "server-import.db")
os.environ["AVITO_MCP_UPLOAD_ROOTS"] = str(_TEST_HOME / "uploads")
os.environ["AVITO_MCP_DOWNLOAD_ROOT"] = str(_TEST_HOME / "downloads")
os.environ.pop("AVITO_CLIENT_ID", None)
os.environ.pop("AVITO_CLIENT_SECRET", None)
