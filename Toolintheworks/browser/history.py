"""Module to build the working tool upon, this is only a test and will shortly be discarded.

Creates visit records in a profile's browser storage that represent a
configurable timeline of hypothetical page interactions. The records are
real browser state (localStorage entries, history entries via the
browser's own recording) — not fabricated evidence inserted into a
third party's system.

Target-configurable: generates state for any origin chosen, contacts the
server. The operator configures the timeline; the tool produces the
matching browser state.
"""

