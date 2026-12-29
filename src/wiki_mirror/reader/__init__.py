"""The reader: server-rendered pages for a person on the LAN to search and read the mirror.

How it fits: the API process serves these pages under `/reader/` on its own port (`api.py`
includes the routers). `reader.auth` signs a browser in and out, `reader.pages` holds the pages,
and both answer through `reader.templating.render` and read posted forms with
`reader.forms.read_form`. The pages call the same search and read path as REST and MCP
(`serving.ServedSnapshot`, `search.WikiSearch`); nothing here writes to the store or the index,
and nothing here opens an outbound connection.

Design pointer: docs/ROADMAP.md "The reader".

Non-obvious constraints: every string from Wikipedia is untrusted, so pages are built from
autoescaped templates only, never by joining strings, and every page carries a
Content-Security-Policy that forbids scripts and inline styles (`templating.SECURITY_HEADERS`).
Query text and titles are never logged, as for the API.
"""
