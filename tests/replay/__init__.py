"""The replay check: recorded version 3 calls, sent again to this checkout.

Each file under ``recordings/`` holds one call: the request, the status and the
body version 3 answered with, and the commit it came from. ``test_replay.py``
builds the invented vault on a fresh server running this checkout, sends the same
requests in the same order, and reports every difference.

To add a call:

1. Write ``recordings/<sequence>/NN_<name>.json`` with ``operation``, ``expect``
   and ``request``. Number it after the last call of the sequence: calls run in
   order on one vault, so inserting one changes what the later ones see.
2. Run ``python -m tests.replay.record <sequence>``. It runs version 3 and fills in
   the answer. It refuses an outcome other than the one ``expect`` states, and it
   never overwrites an answer.
3. If the call changes stored data, later calls of the sequence must read it back:
   every document, link and staged link in a list, and each document that changed by
   itself. Both the recorder and the check refuse a sequence that does not.

A call that only reads may also go in the middle: give the later files the next
number and change the same numbers in ``differences.yaml``. No recorded answer
changes. The recorder refuses an added call that changes what a later one sees.

A value first seen in an answer is named after that call, for example
``<token new upload 1>``, and a later request may use that name.

``expect`` is ``{"succeeded": true}``, with ``item_errors`` where single items of a
successful call fail, or ``{"refused": "<code>"}``.

A request names a stored document by the step or call that stored it, for example
``<document opening3>_opening_hours``, and a source file as
``<place files>/<file name>``. ``placeholders.yaml`` lists every kind of value that
is replaced, and what the check cannot prove.

A difference that an approved text requires is listed in ``differences.yaml``, whose
header gives the rules. Recordings are never made again to make a check pass.
"""
