"""Host-owned explicit plugin registry; no runtime code discovery or model installation."""
from harness_core.contracts import PluginSpec


class PluginRegistry:
    def __init__(self):
        self._plugins = {}

    def register(self, plugin: PluginSpec):
        if not isinstance(plugin, PluginSpec):
            raise ValueError("validated plugin required")
        key = plugin.plugin_id, plugin.version
        if key in self._plugins:
            raise ValueError("duplicate plugin version")
        self._plugins[key] = plugin

    def resolve(self, plugin_id, version):
        try:
            return self._plugins[(plugin_id, version)]
        except KeyError:
            raise PermissionError("required plugin version is unavailable") from None

    def inventory(self):
        return sorted((p.plugin_id, p.version, p.manifest_hash) for p in self._plugins.values())
