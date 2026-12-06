"""agentdatum: a data agent service behind an explicit trust boundary.

The runtime in this package is the production form of the book's final
chapter: one agent loop, semantic compilation with two execution lanes,
output contracts, governance gates and profile assembly. What this
package adds is the service form — identity verification, per-session
locks, idempotent retries, approval over HTTP, typed SSE frames and four
read-only mechanism views.

The browser console is a separate project in `web-console/`. It talks to
this service over HTTP and is never hosted by it; the only shared
artifact is the wire protocol documented in `server.py`.
"""
