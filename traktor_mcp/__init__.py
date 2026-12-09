"""Control Traktor Pro from an AI assistant over MCP.

Modules:

* :mod:`traktor_mcp.nml` - read and edit ``collection.nml`` (cues, grids, playlists...).
* :mod:`traktor_mcp.tsi` - read and edit ``Traktor Settings.tsi``; controller mapping codec.
* :mod:`traktor_mcp.catalog` - Traktor commands and the generated "Claude Control" MIDI mapping.
* :mod:`traktor_mcp.midi` / :mod:`traktor_mcp.live` - live control over virtual MIDI ports.
* :mod:`traktor_mcp.server` - the MCP server (``python -m traktor_mcp``).
"""

__version__ = "0.1.0"
