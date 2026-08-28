"""Start the local web console."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import uvicorn

from tools.config_utils import DEFAULT_CONFIG_PATH, load_yaml
from web.config import get_server_config, load_config

if __name__ == "__main__":
    host, port, _ = get_server_config(load_config())
    uvicorn.run("web.app:app", host=host, port=port, reload=False)
