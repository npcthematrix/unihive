"""策略注册表: 扫描过滤 / YAML 覆盖 / 日志路径回退。"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from unihive.core.strategy_registry import (
    infer_log_file,
    inspect_script,
    load_registry,
    register_strategy,
    StrategyAlreadyRegistered,
    StrategyRegistrationError,
)

SCRIPT = '''"""{doc}"""


def main() -> None:
    pass
'''

NO_MAIN = '''"""没有入口的辅助模块。"""

VALUE = 1
'''


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _q(path: Path) -> str:
    """YAML 双引号路径 (Windows 反斜杠在单引号里不会被转义, 必须用 as_posix)。"""
    return '"' + path.as_posix() + '"'


def _registry_yaml(tmp_path: Path, body: str) -> Path:
    return _write(tmp_path / "strategies.yaml", body)


def test_inspect_uses_docstring_first_line(tmp_path):
    script = _write(tmp_path / "alpha.py", SCRIPT.format(doc="Alpha: 日内做T。"))
    assert inspect_script(script) == ("Alpha: 日内做T", "Alpha: 日内做T")


@pytest.mark.parametrize("tail", [
    "", "strategies: {}\n", "strategies:\n", "strategies: null\n",
    "strategies:\n  # existing strategy\n  beta:\n    name: Beta\n    script: missing.py\n",
    "strategies: {}\nextra: keep\n...\n",
])
def test_register_discovered_strategy_preserves_configuration(tmp_path, tail):
    scan = tmp_path / "user"
    script = _write(scan / "alpha.py", SCRIPT.format(doc="Alpha"))
    cfg = _registry_yaml(tmp_path, f"# important comment\nscan_dirs: [{_q(scan)}]\n{tail}")
    original = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    result = register_strategy("alpha", name="正式策略", config_path=cfg)
    saved = cfg.read_text(encoding="utf-8")
    data = yaml.safe_load(saved)
    assert "# important comment" in saved
    if "# existing strategy" in tail:
        assert "# existing strategy" in saved
    assert data["scan_dirs"] == original["scan_dirs"]
    assert data["strategies"]["alpha"]["script"] == script.as_posix()
    assert data["strategies"]["alpha"]["dangerous"] is True
    assert load_registry(cfg).get("alpha").registered is True


def test_registration_rejects_duplicate_without_overwriting(tmp_path):
    scan = tmp_path / "user"
    _write(scan / "alpha.py", SCRIPT.format(doc="Alpha"))
    cfg = _registry_yaml(tmp_path, f"scan_dirs: [{_q(scan)}]\n")
    register_strategy("alpha", config_path=cfg)
    before = cfg.read_bytes()
    with pytest.raises(StrategyAlreadyRegistered):
        register_strategy("alpha", name="Other", config_path=cfg)
    assert cfg.read_bytes() == before


@pytest.mark.parametrize("options", [{"name": " "}, {"name": "x" * 201}])
def test_registration_validation_leaves_file_unchanged(tmp_path, options):
    cfg = _registry_yaml(tmp_path, "scan_dirs: []\n")
    before = cfg.read_bytes()
    with pytest.raises(StrategyRegistrationError):
        register_strategy("alpha", config_path=cfg, **options)
    assert cfg.read_bytes() == before


def test_registration_unknown_id_cannot_add_arbitrary_script(tmp_path):
    cfg = _registry_yaml(tmp_path, "scan_dirs: []\n")
    before = cfg.read_bytes()
    with pytest.raises(KeyError):
        register_strategy("../../arbitrary", config_path=cfg)
    assert cfg.read_bytes() == before


def test_registration_atomic_write_failure_preserves_original(tmp_path, monkeypatch):
    scan = tmp_path / "user"
    _write(scan / "alpha.py", SCRIPT.format(doc="Alpha"))
    cfg = _registry_yaml(tmp_path, f"scan_dirs: [{_q(scan)}]\n")
    before = cfg.read_bytes()
    def fail(*args):
        raise OSError("write denied")
    monkeypatch.setattr("unihive.core.strategy_registry.os.replace", fail)
    with pytest.raises(OSError):
        register_strategy("alpha", config_path=cfg)
    assert cfg.read_bytes() == before
    assert not list(tmp_path.glob(".*.tmp"))


def test_concurrent_registration_preserves_both_entries(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    scan = tmp_path / "user"
    for name in ("alpha", "beta"):
        _write(scan / f"{name}.py", SCRIPT.format(doc=name))
    cfg = _registry_yaml(tmp_path, f"scan_dirs: [{_q(scan)}]\nstrategies: {{}}\n")
    monkeypatch.setenv("UNIHIVE_STRATEGIES_YAML", str(cfg))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(register_strategy, ("alpha", "beta")))
    assert all(result["registered"] for result in results)
    assert set(yaml.safe_load(cfg.read_text(encoding="utf-8"))["strategies"]) == {"alpha", "beta"}


@pytest.mark.parametrize("body", ["strategies: []\n", "[not: valid\n"])
def test_registration_rejects_broken_config_without_overwriting(tmp_path, body):
    cfg = _registry_yaml(tmp_path, body)
    before = cfg.read_bytes()
    with pytest.raises(StrategyRegistrationError):
        register_strategy("alpha", config_path=cfg)
    assert cfg.read_bytes() == before


def test_inspect_requires_top_level_main(tmp_path):
    script = _write(tmp_path / "helper.py", NO_MAIN)
    assert inspect_script(script) is None


def test_inspect_falls_back_to_stem(tmp_path):
    script = _write(tmp_path / "gamma.py", "def main():\n    pass\n")
    assert inspect_script(script) == ("gamma", "")


def test_scan_excludes_sdk_test_and_backup_copies(tmp_path):
    scan = tmp_path / "user"
    _write(scan / "alpha.py", SCRIPT.format(doc="A"))
    _write(scan / "tqcenter.py", SCRIPT.format(doc="sdk"))
    _write(scan / "tqserver.py", SCRIPT.format(doc="sdk"))
    _write(scan / "tqs_test.py", SCRIPT.format(doc="test"))
    _write(scan / "_private.py", SCRIPT.format(doc="private"))
    _write(scan / "TDXTKING - 副本.py", SCRIPT.format(doc="copy"))
    _write(scan / "no_main.py", NO_MAIN)

    cfg = _registry_yaml(
        tmp_path,
        f"scan_dirs:\n  - {_q(scan)}\nlog_dir: {_q(tmp_path / 'logs')}\n",
    )
    registry = load_registry(cfg)
    assert list(registry.specs) == ["alpha"]
    assert registry.errors == []


def test_missing_scan_dir_is_reported_not_fatal(tmp_path):
    cfg = _registry_yaml(
        tmp_path, f"scan_dirs:\n  - {_q(tmp_path / 'nope')}\n"
    )
    registry = load_registry(cfg)
    assert registry.specs == {}
    assert any("scan dir not found" in err for err in registry.errors)


def test_yaml_override_merges_onto_discovered_script(tmp_path):
    scan = tmp_path / "user"
    _write(scan / "alpha.py", SCRIPT.format(doc="Alpha"))
    cfg = _registry_yaml(
        tmp_path,
        "\n".join([
            f"scan_dirs:\n  - {_q(scan)}",
            f"log_dir: {_q(tmp_path / 'logs')}",
            "strategies:",
            "  alpha:",
            "    name: 覆盖后的名字",
            "    dangerous: false",
            "    args: [--fast, 2]",
            "    env:",
            "      ALPHA_MODE: turbo",
            "    log_file: logs/alpha.log",
        ]),
    )
    spec = load_registry(cfg).specs["alpha"]
    assert spec.name == "覆盖后的名字"
    assert spec.dangerous is False
    assert spec.args == ("--fast", "2")
    assert spec.env == {"ALPHA_MODE": "turbo"}
    assert spec.registered is True
    assert spec.log_file is not None and spec.log_file.name == "alpha.log"


def test_env_path_values_are_anchored_but_plain_values_are_not(tmp_path):
    scan = tmp_path / "user"
    _write(scan / "alpha.py", SCRIPT.format(doc="Alpha"))
    cfg = _registry_yaml(
        tmp_path,
        "\n".join([
            f"scan_dirs:\n  - {_q(scan)}",
            "strategies:",
            "  alpha:",
            "    env:",
            "      ALPHA_LOG_FILE: logs/alpha.log",
            "      ALPHA_MODE: turbo",
        ]),
    )
    env = load_registry(cfg).specs["alpha"].env
    assert env["ALPHA_MODE"] == "turbo"
    assert Path(env["ALPHA_LOG_FILE"]).is_absolute()
    assert env["ALPHA_LOG_FILE"].replace("\\", "/").endswith("logs/alpha.log")


def test_enabled_false_hides_the_strategy(tmp_path):
    scan = tmp_path / "user"
    _write(scan / "alpha.py", SCRIPT.format(doc="Alpha"))
    cfg = _registry_yaml(
        tmp_path,
        "\n".join([
            f"scan_dirs:\n  - {_q(scan)}",
            "strategies:",
            "  alpha:",
            "    enabled: false",
        ]),
    )
    assert load_registry(cfg).specs == {}


def test_yaml_entry_without_script_or_discovery_is_rejected(tmp_path):
    cfg = _registry_yaml(tmp_path, "strategies:\n  ghost:\n    name: 不存在\n")
    registry = load_registry(cfg)
    assert "ghost" not in registry.specs
    assert any("'script' is required" in err for err in registry.errors)


def test_yaml_entry_with_missing_file_is_rejected(tmp_path):
    cfg = _registry_yaml(
        tmp_path,
        f"strategies:\n  ghost:\n    script: {_q(tmp_path / 'ghost.py')}\n",
    )
    registry = load_registry(cfg)
    assert "ghost" not in registry.specs
    assert any("script not found" in err for err in registry.errors)


def test_duplicate_id_across_scan_dirs_is_reported(tmp_path):
    first = tmp_path / "a"
    second = tmp_path / "b"
    _write(first / "same.py", SCRIPT.format(doc="A"))
    _write(second / "same.py", SCRIPT.format(doc="B"))
    cfg = _registry_yaml(
        tmp_path,
        f"scan_dirs:\n  - {_q(first)}\n  - {_q(second)}\n",
    )
    registry = load_registry(cfg)
    assert list(registry.specs) == ["same"]
    assert any("duplicate strategy id" in err for err in registry.errors)


def test_missing_registry_file_yields_empty_with_error(tmp_path):
    registry = load_registry(tmp_path / "absent.yaml")
    assert registry.specs == {}
    assert any("registry not found" in err for err in registry.errors)


def test_broken_yaml_does_not_raise(tmp_path):
    cfg = _write(tmp_path / "strategies.yaml", "scan_dirs: [unclosed\n")
    registry = load_registry(cfg)
    assert registry.specs == {}
    assert registry.errors


def test_log_path_falls_back_to_literal_then_default(tmp_path):
    literal = _write(
        tmp_path / "with_literal.py",
        'LOG = "TKING.runtime.log"\n\n\ndef main():\n    pass\n',
    )
    plain = _write(tmp_path / "plain.py", "def main():\n    pass\n")
    log_dir = tmp_path / "logs"
    assert infer_log_file(literal, "with_literal", log_dir) == (
        tmp_path / "TKING.runtime.log"
    ).resolve()
    assert infer_log_file(plain, "plain", log_dir) == (
        log_dir / "plain.runtime.log"
    ).resolve()


def test_explicit_log_file_wins_over_literal(tmp_path):
    scan = tmp_path / "user"
    _write(scan / "alpha.py", 'LOG = "own.log"\n\n\ndef main():\n    pass\n')
    cfg = _registry_yaml(
        tmp_path,
        "\n".join([
            f"scan_dirs:\n  - {_q(scan)}",
            f"log_dir: {_q(tmp_path / 'logs')}",
            "strategies:",
            "  alpha:",
            "    log_file: logs/explicit.log",
        ]),
    )
    spec = load_registry(cfg).specs["alpha"]
    assert spec.log_file is not None and spec.log_file.name == "explicit.log"


def test_log_collisions_detected(tmp_path):
    scan = tmp_path / "user"
    _write(scan / "alpha.py", SCRIPT.format(doc="A"))
    _write(scan / "beta.py", SCRIPT.format(doc="B"))
    cfg = _registry_yaml(
        tmp_path,
        "\n".join([
            f"scan_dirs:\n  - {_q(scan)}",
            "strategies:",
            "  alpha:",
            "    log_file: logs/shared.log",
            "  beta:",
            "    log_file: logs/shared.log",
        ]),
    )
    collisions = load_registry(cfg).log_collisions()
    assert list(collisions.values()) == [["alpha", "beta"]]


def test_bad_stop_timeout_falls_back(tmp_path):
    cfg = _registry_yaml(tmp_path, "stop_timeout_sec: not-a-number\n")
    registry = load_registry(cfg)
    assert registry.stop_timeout_sec == 20.0
    assert any("stop_timeout_sec" in err for err in registry.errors)


def test_config_editor_defaults_to_script_directory(tmp_path):
    scan = tmp_path / "user"
    _write(scan / "alpha.py", SCRIPT.format(doc="Alpha"))
    editor = _write(scan / "config-editor.html", "<html></html>")
    cfg = _registry_yaml(tmp_path, f"scan_dirs:\n  - {_q(scan)}\n")
    spec = load_registry(cfg).specs["alpha"]
    assert spec.config_editor == editor.resolve()


def test_config_editor_override_is_relative_to_script_directory(tmp_path):
    scan = tmp_path / "user"
    _write(scan / "tstar.py", SCRIPT.format(doc="TSTAR"))
    editor = _write(scan / "engine" / "config-editor.html", "<html></html>")
    cfg = _registry_yaml(
        tmp_path,
        "\n".join([
            f"scan_dirs:\n  - {_q(scan)}",
            "strategies:",
            "  tstar:",
            "    config_editor: engine/config-editor.html",
        ]),
    )
    spec = load_registry(cfg).specs["tstar"]
    assert spec.config_editor == editor.resolve()


def test_config_editor_override_missing_is_reported_not_replaced(tmp_path):
    scan = tmp_path / "user"
    _write(scan / "alpha.py", SCRIPT.format(doc="Alpha"))
    _write(scan / "config-editor.html", "<html></html>")
    cfg = _registry_yaml(
        tmp_path,
        "\n".join([
            f"scan_dirs:\n  - {_q(scan)}",
            "strategies:",
            "  alpha:",
            "    config_editor: engine/typo.html",
        ]),
    )
    registry = load_registry(cfg)
    assert registry.specs["alpha"].config_editor is None
    assert any("config_editor not found" in err for err in registry.errors)


def test_config_editor_absent_is_none(tmp_path):
    scan = tmp_path / "user"
    _write(scan / "alpha.py", SCRIPT.format(doc="Alpha"))
    cfg = _registry_yaml(tmp_path, f"scan_dirs:\n  - {_q(scan)}\n")
    assert load_registry(cfg).specs["alpha"].config_editor is None
