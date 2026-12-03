# Observed provider replays

These fixtures come from independently captured provider responses, rather than
responses constructed to match an adapter. Raw captures stay in private evidence
outside this repository and build snapshots.

The Tapas chapter structures were observed on 10 November 2026. They preserve
the tag nesting and text-node boundaries that caused two real acquisition
failures: legacy font elements and a table. Episode identifiers, chapter prose,
and identifying attribute values are replaced. Numbered text tokens let tests
check that every text node survives parsing and EPUB publication. No original
chapter text or images are included. The companion JSON records the observed
tag counts and sanitized fixture checksums.

These structural slices qualify novel markup handling. They do not establish
login, discovery, provider-wide completeness, or every reader response shape.
Synthetic malformed-input tests remain separate from the observed fixtures.

The metadata captures are from November 2026. Tapas retains a four-row JSON
episode-list envelope with sparse episode order and its declared total.
The companion metadata records the expected counts and the sanitized checksum.
The replay passes the captured response through the Tapas transport and reader.
