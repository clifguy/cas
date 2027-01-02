"""The replay check: recorded version 3 calls, sent again to this checkout.

Each file under ``recordings/`` holds one call: the request, the status and the
body version 3 answered with, and the commit it came from. ``test_replay.py``
builds the invented vault on a fresh server running this checkout, sends the same
requests in the same order, and reports every difference.

To add a call:

1. Write ``recordings/<sequence>/NN_<name>.json`` with ``operation``, ``expect``
   and ``request``. Number it after the last call of the sequence: calls run in
   order on one vault, so inserting one changes what the later ones see. A new folder
   is a new sequence, which starts with a fresh vault.
2. Run ``python -m tests.replay.record <sequence>``. It runs version 3, fills in the
   answer, and plays the sequence several times to see that it comes again. It refuses
   an outcome other than the one ``expect`` states, and it never overwrites an answer.
3. If the call changes stored data, later calls of the sequence must read it back.
   Both the recorder and the check refuse a sequence that does not. See below.

A call that only reads may also go in the middle: give the later files the next
number and change the same numbers in ``differences.yaml``. No recorded answer
changes. The recorder refuses an added call that changes what a later one sees.

``expect`` is ``{"succeeded": true}``, with ``item_errors`` where single items of a
successful call fail, or ``{"refused": "<code>"}``. ``client.send`` says what a
``request`` may hold.

Names in a request
    - A source file: ``<place files>/<file name>``. The files are in
      ``invented_vault/files``, and more may be added.
    - A document: the step or call that stored it, and the rest of its id, for example
      ``<document opening3>_opening_hours``. ``invented_vault/steps.yaml`` has the steps.
      If one call stores several documents, they are ``<document <call> item 1>_...``,
      ``item 2`` and so on, in the order in which they were created.
    - A link: its two ends and its type, for example
      ``<edge opening2 supersedes opening1.id>``. A staged link has ``staged`` after
      them: ``<edge mention references request staged.id>``.
    - Anything else a call stored has a name of the same form, ``<row>.<column>``. It is
      in the recording of any answer that shows it.
    - A value that is never stored: the call that first showed it, for example
      ``<token new upload 1>``.

Reading back
    After the last change, calls must show every document, link and staged link of the
    vault in a list, and each document that changed by itself. Ask for a ``limit`` that
    fits them all, and for links with ``response_mode`` ``full``. A vault that a call
    creates needs the same. A list that has become empty proves nothing, so keep one
    row in it: before confirming the only staged link, for example, store a document
    that makes another.

Settings
    A sequence that needs another server than the usual one has a ``settings.yaml`` in
    its folder, which the recorder and the check both use. ``stack`` is merged into the
    stack configuration. ``caller_files_out_of_reach: true`` makes the server, once the
    vault is built, offer upload and download recipes instead of reading and writing
    files. Recipes need both::

        stack: {transfer: {public_base_url: 'https://sage.example.org'}}
        caller_files_out_of_reach: true

    The source files of the run are on this machine, so a ``download-url`` can only be
    recorded as refused, whatever the settings.

An answer that is not the same again
    The recorder refuses it. Change the request first: give every document stored a
    ``document_date`` of its own, or it gets today's date and lists have no fixed order,
    and ask a search for fewer results than it has with equal scores. Otherwise list the
    number or the list in ``placeholders.yaml``, for every call of that operation, and
    record again. A number of bytes may be found to vary because it counts the build
    number in the answer. What varies rarely can still be missed. If a replay reports it
    later, list it and run the recorder again, which changes nothing else in the files.

``placeholders.yaml`` also lists every kind of value that is replaced, and what the
check cannot prove. Tests of the check itself use the recordings in ``planted.py``, so
they hold whatever is recorded here.

A difference that an approved text requires is listed in ``differences.yaml``, whose
header gives the rules. Recordings are never made again to make a check pass.
"""
