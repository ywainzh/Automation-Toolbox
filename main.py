"""ProxyScrape 兼容入口。业务实现位于 apps.proxyscrape.main。"""
import apps.proxyscrape.main as _impl
from apps.proxyscrape.main import *  # noqa: F401,F403
from apps.proxyscrape.main import main as _run

# Backward-compatible access for callers that imported legacy helpers directly.
_load_config = _impl._load_config
_write_output = _impl._write_output
_parse_mmdd = _impl._parse_mmdd
_prune_old_output_dirs = _impl._prune_old_output_dirs
time = _impl.time

if __name__ == "__main__":
    raise SystemExit(_run())
