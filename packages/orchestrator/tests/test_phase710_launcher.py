import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "launch-gui.command"


def test_launcher_binds_loopback_only() -> None:
    assert "-p 127.0.0.1:55432:5432" in SCRIPT.read_text()
    assert "-p 55432:5432" not in SCRIPT.read_text()


def test_launcher_writes_no_fixed_credentials() -> None:
    assert "mip/mip" not in SCRIPT.read_text()
    assert "POSTGRES_PASSWORD=$(openssl rand -hex 32)" in SCRIPT.read_text()
    assert "MIP_WORKBENCH_TOKEN=$(openssl rand -hex 32)" in SCRIPT.read_text()


def test_demo_config_is_isolated_from_default_paths() -> None:
    source = SCRIPT.read_text()
    block = re.search(r"cat > .*workbench-demo\.yaml.*?\n(.*?)\nYAML", source, re.S)
    assert block is not None
    config = yaml.safe_load(block.group(1))
    assert config["workbench"]["artifact_root"] == "out-demo/"
    assert "mip_demo" in source
    assert "config.yaml" not in block.group(1)


def test_launcher_bootstraps_schema_with_scoped_migration_dsn() -> None:
    source = SCRIPT.read_text()
    assert 'MIP_PG_MIGRATE_DSN="$MIP_PG_DSN"' in source
    assert "export MIP_PG_MIGRATE_DSN" not in source
    assert "open_store" in source
