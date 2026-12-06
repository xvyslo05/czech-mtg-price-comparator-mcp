from importlib import metadata as _metadata

try:
    __version__ = _metadata.version("cz-mtg-compare-mcp")
except _metadata.PackageNotFoundError:  # running from a bare source tree
    __version__ = "0+unknown"
