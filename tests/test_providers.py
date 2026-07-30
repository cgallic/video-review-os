import sys
import types

import pytest

from video_review_os import providers
from video_review_os.config import PerceptionConfig, PluginsConfig, VideoReviewConfig


@pytest.fixture(autouse=True)
def clean_registry():
    """Each test gets a registry it fully controls, then restores the builtins."""
    providers._reset_for_tests()
    yield
    providers._reset_for_tests()
    providers.ensure_builtins()


class Section:
    def __init__(self, provider):
        self.provider = provider


def test_resolve_returns_the_named_provider():
    providers.register("demo", "fallback", lambda cfg: "deterministic", fallback=True)
    providers.register("demo", "fancy", lambda cfg: "fancy result")
    assert providers.resolve("demo", Section("fancy")) == "fancy result"


def test_unknown_provider_name_degrades_to_the_fallback():
    providers.register("demo", "fallback", lambda cfg: "deterministic", fallback=True)
    assert providers.resolve("demo", Section("does-not-exist")) == "deterministic"
    assert providers.resolved_name("demo", Section("does-not-exist")) == "fallback"


def test_a_factory_that_raises_degrades_to_the_fallback():
    """A broken provider must not be able to abort a run — invariant #2."""

    def explode(_config):
        raise RuntimeError("no credentials")

    providers.register("demo", "fallback", lambda cfg: "deterministic", fallback=True)
    providers.register("demo", "broken", explode)
    assert providers.resolve("demo", Section("broken")) == "deterministic"
    assert any(error.get("name") == "broken" for error in providers.load_errors())


def test_resolve_without_any_registration_raises():
    with pytest.raises(LookupError):
        providers.resolve("nothing-registered", Section("whatever"))


def test_plugin_module_can_add_a_provider(monkeypatch):
    module = types.ModuleType("fake_vros_plugin")

    def register_providers():
        providers.register("perception", "studio-cam", lambda cfg: "studio", source="plugin-module")

    module.register_providers = register_providers
    monkeypatch.setitem(sys.modules, "fake_vros_plugin", module)

    providers.ensure_builtins()
    providers.load_plugins(("fake_vros_plugin",), use_entry_points=False)

    spec = providers.spec_for("perception", "studio-cam")
    assert spec is not None and spec.source == "plugin-module"
    assert providers.resolve("perception", PerceptionConfig(provider="studio-cam")) == "studio"


def test_a_broken_plugin_module_is_recorded_not_raised():
    providers.ensure_builtins()
    providers.load_plugins(("video_review_os.does_not_exist",), use_entry_points=False)
    assert any("does_not_exist" in str(error.get("source")) for error in providers.load_errors())
    # The pipeline still resolves normally around the broken plugin.
    assert providers.resolved_name("perception", PerceptionConfig()) == "fallback"


def test_bootstrap_registers_every_builtin_kind():
    providers.bootstrap(VideoReviewConfig())
    assert set(providers.kinds()) == {
        "transcription",
        "diarization",
        "copy",
        "tagging",
        "storyboard",
        "perception",
    }
    for kind in providers.kinds():
        assert providers.fallback_spec(kind) is not None, f"{kind} has no deterministic fallback"


def test_bootstrap_honours_config_plugin_modules(monkeypatch):
    module = types.ModuleType("configured_vros_plugin")
    module.register_providers = lambda: providers.register("tagging", "from-config", lambda cfg: "ok")
    monkeypatch.setitem(sys.modules, "configured_vros_plugin", module)

    config = VideoReviewConfig(plugins=PluginsConfig(modules=("configured_vros_plugin",), use_entry_points=False))
    providers.bootstrap(config)
    assert providers.spec_for("tagging", "from-config") is not None


def test_catalogue_reports_kinds_and_fallbacks():
    providers.bootstrap(VideoReviewConfig())
    catalogue = providers.catalogue()
    assert catalogue["entry_point_group"] == "video_review_os.providers"
    perception = catalogue["kinds"]["perception"]
    assert perception["fallback"] == "fallback"
    names = {spec["name"] for spec in perception["providers"]}
    # The vendor-neutral openai-compatible path is a first-class builtin.
    assert {"fallback", "generic-http", "openai-compatible"} <= names
