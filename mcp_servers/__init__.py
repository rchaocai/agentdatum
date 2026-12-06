"""Demo MCP servers shared across chapters.

These are standalone processes at the repository root, not chapter code:
a client chapter imports nothing from here at runtime, it only spawns
`python -m mcp_servers.<name>` or connects to a URL. Keeping them out of
`chNN_*` packages makes the chapter diff show only the client side, and
lets later chapters reuse the same servers.
"""
