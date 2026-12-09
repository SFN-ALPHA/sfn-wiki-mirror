"""Text handling for the mirror: the sanitizer, the passage chunker and the keyword encoder.

Three modules: `sanitize` (normalization, injection-marker neutralizing and the heading-aware
chunker), `sparse` (the hashed BM25 keyword encoder) and `indexed_text` (the string a passage is
indexed under). `parse` sanitizes every article; `passages`, `index` and `search` cut and encode
it.

**This package is frozen.** It cut and encoded every passage of the live index (41.6M passages
at the October 2026 build, about 41.8M at the December 2026 build): a snippet is made by
re-cutting the stored article and taking chunk `n`, and a query is encoded with the same encoder
as the documents. Any change to what these modules output therefore has to come with a hand bump
of `passages.CHUNKER_VERSION` (and so `deploy/FORMAT`) or of `index.INDEX_FORMAT`; that holds the
nightly update and forces a rebuild of many hours (docs/DESIGN.md section 12.7).
`tests/wiki_mirror/text/test_vendored_equivalence.py` pins the outputs against a recorded fixture
and is the only test file these modules have, on purpose.

The code was vendored from the implementation that built the index. Branches that matter only
for other kinds of input (page and figure markers, the leading-indent mode, the trusted-source
mode, the minimum-length parameter) are kept unchanged so the cut stays byte-identical. Wikipedia
articles are the only input this repository ingests.
"""
