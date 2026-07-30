"""Provider plugin registry — the one place a capability is bound to an implementation.

Every AI-ish stage in this pipeline (transcription, diarization, copy, tagging,
storyboard, perception) is a *kind* with one or more named *providers*. Nothing in
the codebase names a vendor: a provider is selected by the string in `config.toml`,
and that string is looked up here.

Three ways to add a provider without forking this repo:

1. **Config module** — ``[plugins] modules = ["my_studio.tagger"]``. The module is
   imported at startup; anything it registers becomes selectable.
2. **Installed package** — expose a ``video_review_os.providers`` entry point whose
   value is a zero-argument callable. It is invoked once and registers what it likes.
3. **In-process** — ``providers.register(...)`` from your own embedding code.

Contract every provider must honour (invariant #2 in docs/AGENT_PLAN.md):

* It never raises out of its public method. Any failure degrades to the kind's
  deterministic fallback and is reported in the artifact, never as an exception.
* Its output is sanitized to the known schema before it reaches an artifact.

Discovery is best-effort by design: a broken plugin is recorded in
``load_errors()`` and skipped, it never takes the pipeline down with it.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from typing import Any, Callable

#: Setuptools/PEP 621 entry-point group third-party provider packages advertise.
ENTRY_POINT_GROUP = "video_review_os.providers"

ProviderFactory = Callable[[Any], Any]


@dataclass(frozen=True)
class ProviderSpec:
    """One selectable implementation of one capability."""

    kind: str
    name: str
    factory: ProviderFactory
    summary: str = ""
    source: str = "builtin"  # builtin | plugin-module | entry-point | runtime
    requires: tuple[str, ...] = field(default=())

    def describe(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "name": self.name,
            "summary": self.summary,
            "source": self.source,
            "requires": list(self.requires),
        }


_REGISTRY: dict[str, dict[str, ProviderSpec]] = {}
_FALLBACKS: dict[str, str] = {}
_LOAD_ERRORS: list[dict[str, str]] = []
_LOADED_PLUGIN_SOURCES: set[str] = set()
_BUILTINS_LOADED = False

#: Stage modules that ship providers. Imported lazily so this module stays a leaf.
_BUILTIN_MODULES = (
    "transcribe",
    "diarization",
    "copy",
    "tagging",
    "storyboard",
    "perception",
)


def ensure_builtins() -> None:
    """Register the providers that ship with this package. Cheap and idempotent."""
    global _BUILTINS_LOADED
    if _BUILTINS_LOADED:
        return
    _BUILTINS_LOADED = True  # set first: a partial failure must not retry-loop.
    for module_name in _BUILTIN_MODULES:
        try:
            module = importlib.import_module(f".{module_name}", package=__package__)
        except Exception as error:  # noqa: BLE001
            _LOAD_ERRORS.append({"source": module_name, "error": f"{type(error).__name__}: {error}"})
            continue
        setup = getattr(module, "register_builtin_providers", None)
        if callable(setup):
            setup()


def bootstrap(config: Any = None) -> None:
    """Builtins first, then third-party plugins. Call once before resolving anything.

    Plugins load after builtins so a plugin can deliberately replace a builtin name;
    they cannot be shadowed by one.
    """
    ensure_builtins()
    modules: tuple[str, ...] = ()
    use_entry_points = True
    plugins_config = getattr(config, "plugins", None)
    if plugins_config is not None:
        modules = tuple(getattr(plugins_config, "modules", ()) or ())
        use_entry_points = bool(getattr(plugins_config, "use_entry_points", True))
    load_plugins(modules, use_entry_points=use_entry_points)


def register(
    kind: str,
    name: str,
    factory: ProviderFactory,
    *,
    summary: str = "",
    source: str = "runtime",
    requires: tuple[str, ...] = (),
    fallback: bool = False,
    replace: bool = True,
) -> ProviderSpec:
    """Bind ``name`` to ``factory`` for ``kind``.

    ``fallback=True`` marks this provider as the deterministic last resort the kind
    degrades to. ``replace=False`` lets a plugin claim a name only if it is free, so
    a plugin can add to a kind without silently shadowing a builtin.
    """
    kind_key = _norm(kind)
    name_key = _norm(name)
    bucket = _REGISTRY.setdefault(kind_key, {})
    if name_key in bucket and not replace:
        return bucket[name_key]
    spec = ProviderSpec(
        kind=kind_key,
        name=name_key,
        factory=factory,
        summary=summary,
        source=source,
        requires=tuple(requires),
    )
    bucket[name_key] = spec
    if fallback:
        _FALLBACKS[kind_key] = name_key
    return spec


def register_alias(kind: str, alias: str, target: str) -> None:
    """Point ``alias`` at an already-registered provider (kept for renames)."""
    spec = spec_for(kind, target)
    if spec is not None:
        register(kind, alias, spec.factory, summary=spec.summary, source=spec.source, requires=spec.requires)


def spec_for(kind: str, name: str) -> ProviderSpec | None:
    return _REGISTRY.get(_norm(kind), {}).get(_norm(name))


def fallback_spec(kind: str) -> ProviderSpec | None:
    fallback_name = _FALLBACKS.get(_norm(kind))
    if fallback_name is None:
        return None
    return spec_for(kind, fallback_name)


def resolve(kind: str, section: Any, *, name: str | None = None) -> Any:
    """Build the provider selected by ``section.provider`` (or an explicit ``name``).

    Unknown names, blank names, and constructors that blow up all land on the kind's
    registered fallback — selecting a provider is never a way to crash the pipeline.
    """
    requested = name if name is not None else getattr(section, "provider", "")
    spec = spec_for(kind, requested)
    if spec is None:
        spec = fallback_spec(kind)
    if spec is None:
        raise LookupError(f"No provider registered for kind {kind!r} (requested {requested!r})")
    try:
        return spec.factory(section)
    except Exception as error:  # noqa: BLE001 - a broken factory degrades like a broken call.
        _LOAD_ERRORS.append({"kind": _norm(kind), "name": spec.name, "error": f"{type(error).__name__}: {error}"})
        fallback = fallback_spec(kind)
        if fallback is None or fallback.name == spec.name:
            raise
        return fallback.factory(section)


def resolved_name(kind: str, section: Any, *, name: str | None = None) -> str:
    """The provider name that ``resolve`` would actually use — for artifact recording."""
    requested = name if name is not None else getattr(section, "provider", "")
    spec = spec_for(kind, requested) or fallback_spec(kind)
    return spec.name if spec else _norm(requested)


def kinds() -> list[str]:
    return sorted(_REGISTRY)


def specs(kind: str | None = None) -> list[ProviderSpec]:
    if kind is not None:
        return sorted(_REGISTRY.get(_norm(kind), {}).values(), key=lambda spec: spec.name)
    out: list[ProviderSpec] = []
    for bucket in _REGISTRY.values():
        out.extend(bucket.values())
    return sorted(out, key=lambda spec: (spec.kind, spec.name))


def catalogue() -> dict[str, Any]:
    """Machine-readable view of everything selectable — backs the ``providers`` command."""
    return {
        "kinds": {
            kind: {
                "fallback": _FALLBACKS.get(kind),
                "providers": [spec.describe() for spec in specs(kind)],
            }
            for kind in kinds()
        },
        "entry_point_group": ENTRY_POINT_GROUP,
        "load_errors": load_errors(),
    }


def load_errors() -> list[dict[str, str]]:
    return list(_LOAD_ERRORS)


def load_plugins(modules: tuple[str, ...] = (), *, use_entry_points: bool = True) -> list[str]:
    """Import plugin modules and installed entry points. Returns what loaded cleanly.

    Idempotent: a source already loaded in this process is skipped, so calling this
    once per command (or once per test) is safe.
    """
    loaded: list[str] = []
    for module_name in modules:
        target = str(module_name).strip()
        if not target or target in _LOADED_PLUGIN_SOURCES:
            continue
        try:
            module = importlib.import_module(target)
        except Exception as error:  # noqa: BLE001 - a bad plugin path must not abort a render.
            _LOAD_ERRORS.append({"source": target, "error": f"{type(error).__name__}: {error}"})
            continue
        _LOADED_PLUGIN_SOURCES.add(target)
        setup = getattr(module, "register_providers", None)
        if callable(setup):
            try:
                setup()
            except Exception as error:  # noqa: BLE001
                _LOAD_ERRORS.append({"source": target, "error": f"{type(error).__name__}: {error}"})
                continue
        loaded.append(target)

    if use_entry_points:
        loaded.extend(_load_entry_points())
    return loaded


def _load_entry_points() -> list[str]:
    try:
        from importlib.metadata import entry_points
    except Exception:  # noqa: BLE001 - ancient/odd runtimes just get no entry-point plugins.
        return []
    try:
        found = entry_points(group=ENTRY_POINT_GROUP)
    except Exception as error:  # noqa: BLE001
        _LOAD_ERRORS.append({"source": ENTRY_POINT_GROUP, "error": f"{type(error).__name__}: {error}"})
        return []

    loaded: list[str] = []
    for entry in found:
        key = f"{ENTRY_POINT_GROUP}:{entry.name}"
        if key in _LOADED_PLUGIN_SOURCES:
            continue
        try:
            setup = entry.load()
            if callable(setup):
                setup()
        except Exception as error:  # noqa: BLE001
            _LOAD_ERRORS.append({"source": key, "error": f"{type(error).__name__}: {error}"})
            continue
        _LOADED_PLUGIN_SOURCES.add(key)
        loaded.append(key)
    return loaded


def _norm(value: Any) -> str:
    return str(value or "").strip().lower()


def _reset_for_tests() -> None:
    """Drop every registration. Only for tests that exercise discovery."""
    global _BUILTINS_LOADED
    _REGISTRY.clear()
    _FALLBACKS.clear()
    _LOAD_ERRORS.clear()
    _LOADED_PLUGIN_SOURCES.clear()
    _BUILTINS_LOADED = False
