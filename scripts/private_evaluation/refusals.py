"""The fixed sentences a private command may show outside its own directory."""

from __future__ import annotations

from enum import Enum


class Reason(Enum):
    """Constant text only. A refusal never carries a value from the run."""

    ROOT_PATH = "a private directory must be an existing absolute path without links"
    ROOT_ACCESS = "a private directory must belong to you with mode 0700"
    ANCESTOR_ACCESS = "another account can replace a parent of a private directory"
    ROOT_CHANGED = "a private directory changed while it was being opened"
    ROOTS_OVERLAP = "the private directories must be separate and not nested"
    CHECKOUT = "a private directory must be outside every Git repository"
    OUTPUT_BUSY = "another command is using this output directory"
    INPUT_MISSING = "a required private file is missing"
    INPUT_FILE = "a private file must be an ordinary file of yours with mode 0600"
    INPUT_CHANGED = "a private input changed during the command"
    JSON = "a private file is not unambiguous JSON"
    SETTINGS_FIELDS = "settings have missing or unexpected fields"
    SETTINGS_VALUE = "a setting has an invalid value"
    VAULT_NAME = "the vault name is invalid or reserved"
    SOURCE_CONNECTION = "the source needs one explicit host, port, user, database and sslmode"
    QUERIES = "queries need unique nonempty string ids"
    APPROVAL_EXISTS = "an approval already exists; move it away to approve again"
    APPROVAL_FIELDS = "the approval has missing or unexpected fields"
    APPROVAL_REVIEWER = "the approval names no reviewer"
    APPROVAL_TIME = "the approval time is not a timestamp"
    APPROVAL_TIMEZONE = "the approval time is not in UTC"
    APPROVAL_FUTURE = "the approval time is in the future"
    APPROVAL_STALE = "the approval does not match the current settings and queries"
    UNKNOWN_EXPERIMENT = "the experiment is not registered"
    NOTHING_TO_SCORE = "a query group has nothing that can be scored"
    FROZEN_DIFFERS = "the frozen choice does not match this run"
    EXPERIMENT_INPUT = "the experiment does not accept these settings or queries"
    SOURCE_ADMINISTERS = "the source login has administrative rights"
    SOURCE_CAN_CREATE = "the source login can create objects in the source database"
    SOURCE_CAN_WRITE = "the source login can change data in the source database"
    SNAPSHOT_LOST = "the run left its read-only source snapshot"
    UNKNOWN_VAULT = "the source has no such vault"
    UNKNOWN_STATE = "the vault does not declare a requested lifecycle state"
    UNKNOWN_DOCUMENT = "a requested document is absent or outside the lifecycle states"
    EMPTY_POPULATION = "the selection contains no documents"
    SOURCE_LOCALE = "the disposable database cannot reproduce the source locale"
    SOURCE_SCHEMA = "the source search tables do not match the current schema"
    INDEX_DIFFERS = "a treatment's index does not match its units"
    COPY_DIFFERS = "the disposable copy differs from the selected source rows"
    SOCKET_PATH = "the output path is too long for a local server socket"
    WRONG_SERVER = "the disposable server could not be identified"
    SERVER_MEMORY = "the server's shared memory is in use or could not be checked"
    QUERY_UNKNOWN = "evidence names a query that was not approved"
    QUERY_REPEATED = "a query was recorded twice"
    QUERY_UNACCOUNTED = "an approved query has no recorded outcome"
    EVIDENCE_FORMAT = "evidence cannot be stored as JSON without loss"
    EVIDENCE_CHANGED = "stored evidence does not match its record"
    INCOMPLETE = "the run did not complete"
    ALREADY_FINISHED = "the run has already finished"
    UNKNOWN_RUN = "there is no such run"
    HOSTED_RUNNER = "private evaluation does not run on a hosted CI runner"


class Refused(Exception):
    """A deliberate refusal, safe to show because its text is fixed."""

    def __init__(self, reason: Reason) -> None:
        super().__init__(reason.value)
        self.reason = reason
