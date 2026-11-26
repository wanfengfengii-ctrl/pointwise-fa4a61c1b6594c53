from dataclasses import asdict, dataclass
import json

from catalog.lookup import read_release
from channel.history import read_claim_boundary, read_version_takes
from channel.output import actual_frontier
from museum_support import (
    BusinessError,
    EvidenceUnavailable,
    identity,
    token,
    transaction,
)
from program.windows import resolve_window
from requests.admission import confirm_admission
from requests.fulfillment import find_qualifying_coverage
from requests.ledger import read_claim
from requests.range_check import ClaimWindow


@dataclass(frozen=True)
class Substitution:
    request_id: str
    claim_id: str
    original: ClaimWindow
    replacement: ClaimWindow
    recording_id: str
    source: str
    total_frames: int
    frames: tuple[tuple[int, int], ...]
    after_actual_id: int


def init_substitutions(db):
    db.execute('''
        CREATE TABLE IF NOT EXISTS substitutions (
            request_id TEXT PRIMARY KEY,
            claim_id TEXT NOT NULL UNIQUE,
            original_version_id INTEGER NOT NULL,
            original_first TEXT NOT NULL,
            original_last TEXT NOT NULL,
            replacement_version_id INTEGER NOT NULL,
            replacement_first TEXT NOT NULL,
            replacement_last TEXT NOT NULL,
            recording_id TEXT NOT NULL,
            source TEXT NOT NULL,
            total_frames TEXT NOT NULL,
            frames TEXT NOT NULL,
            after_actual_id INTEGER NOT NULL CHECK (after_actual_id >= 0)
        )
    ''')


def _decode(row):
    (request_id, claim_id, original_version_id, original_first, original_last,
     replacement_version_id, replacement_first, replacement_last, recording_id,
     source, total_frames, frames, after_actual_id) = row
    return Substitution(
        request_id, claim_id,
        ClaimWindow(original_version_id, int(original_first), int(original_last)),
        ClaimWindow(replacement_version_id, int(replacement_first), int(replacement_last)),
        recording_id, source, int(total_frames),
        tuple((int(start), int(stop)) for start, stop in json.loads(frames)),
        after_actual_id,
    )


_SELECT = '''
    SELECT request_id, claim_id, original_version_id, original_first, original_last,
           replacement_version_id, replacement_first, replacement_last, recording_id,
           source, total_frames, frames, after_actual_id
    FROM substitutions
'''


def read_substitution(db, approval_id):
    row = db.execute(_SELECT + ' WHERE request_id = ?', (approval_id,)).fetchone()
    return None if row is None else _decode(row)


def read_substitution_for_claim(db, claim_id):
    row = db.execute(_SELECT + ' WHERE claim_id = ?', (claim_id,)).fetchone()
    return None if row is None else _decode(row)


def save_substitution(db, substitution):
    db.execute('''
        INSERT INTO substitutions (
            request_id, claim_id, original_version_id, original_first, original_last,
            replacement_version_id, replacement_first, replacement_last, recording_id,
            source, total_frames, frames, after_actual_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        substitution.request_id, substitution.claim_id,
        substitution.original.version_id, str(substitution.original.first),
        str(substitution.original.last), substitution.replacement.version_id,
        str(substitution.replacement.first), str(substitution.replacement.last),
        substitution.recording_id, substitution.source, str(substitution.total_frames),
        json.dumps([list(interval) for interval in substitution.frames]),
        substitution.after_actual_id,
    ))
    return read_substitution(db, substitution.request_id)


def merged_frames(segments):
    """Union of half-open frame ranges; touching ranges merge into one item."""
    merged = []
    for segment in sorted(segments, key=lambda item: item.start_frame):
        if merged and segment.start_frame <= merged[-1][1]:
            if segment.stop_frame > merged[-1][1]:
                merged[-1] = (merged[-1][0], segment.stop_frame)
        else:
            merged.append((segment.start_frame, segment.stop_frame))
    return tuple(merged)


def substitution_document(substitution):
    return {
        'request_id': substitution.request_id,
        'original': asdict(substitution.original),
        'replacement': asdict(substitution.replacement),
        'source': {
            'recording_id': substitution.recording_id,
            'source': substitution.source,
            'total_frames': substitution.total_frames,
            'frames': [list(interval) for interval in substitution.frames],
        },
        'after_actual_id': substitution.after_actual_id,
    }


def _matches(existing, claim_id, version_id, first, last):
    return (existing.claim_id == claim_id
            and existing.replacement.version_id == version_id
            and existing.replacement.first == first
            and existing.replacement.last == last)


def approve(open_library, open_field, open_ledger, claim_id, approval_id,
            version_id, first, last, *, guard=None):
    claim_id = token(claim_id)
    approval_id = token(approval_id)
    version_id = identity(version_id)

    with open_ledger() as ledger:
        claim = read_claim(ledger, claim_id)
        existing = read_substitution(ledger, approval_id)
    if existing is not None:
        # A committed approval is always re-delivered with its original parameters.
        if not _matches(existing, claim_id, version_id, first, last):
            raise BusinessError(409, 'request_conflict')
        return existing

    # Recover the official admission fact when its reply was lost. The approval
    # never creates an admission point on its own.
    if claim.admitted_after is None:
        with open_field() as field:
            boundary = read_claim_boundary(field, claim_id)
        if boundary is None:
            raise BusinessError(409, 'claim_not_admitted')
        with open_ledger() as ledger, transaction(ledger, write=True):
            claim = confirm_admission(ledger, read_claim(ledger, claim_id), boundary)

    if claim.settlement is not None:
        raise BusinessError(409, 'claim_settled')

    # The original version actually completing the window before approval is
    # fulfillment even when nobody has queried the claim yet.
    with open_field() as field:
        histories = read_version_takes(field, claim.window.version_id)
    if find_qualifying_coverage(claim, histories) is not None:
        raise BusinessError(409, 'original_performed')

    with open_library() as library:
        original_release = read_release(library, claim.window.version_id)
        replacement_release = read_release(library, version_id)
    if replacement_release.version_id == original_release.version_id:
        raise BusinessError(400, 'same_version')
    if (replacement_release.recording_id != original_release.recording_id
            or replacement_release.source != original_release.source
            or replacement_release.total_frames != original_release.total_frames):
        raise BusinessError(400, 'source_mismatch')

    with open_library() as library:
        original_window = resolve_window(library, claim.window.version_id,
                                         claim.window.first, claim.window.last)
        replacement_window = resolve_window(library, version_id, first, last)
    original_frames = merged_frames(original_window.segments)
    replacement_frames = merged_frames(replacement_window.segments)
    if original_frames != replacement_frames:
        raise BusinessError(400, 'coverage_mismatch')

    with open_ledger() as ledger, transaction(ledger, write=True):
        current = read_claim(ledger, claim_id)
        if current.settlement is not None:
            raise BusinessError(409, 'claim_settled')
        if read_substitution_for_claim(ledger, claim_id) is not None:
            raise BusinessError(409, 'substitution_exists')
        if guard is not None and guard():
            raise EvidenceUnavailable('Substitution submission failed before commit')
        with open_field() as field:
            after_actual_id = actual_frontier(field)
        substitution = Substitution(
            approval_id, claim_id,
            ClaimWindow(claim.window.version_id, claim.window.first, claim.window.last),
            ClaimWindow(version_id, replacement_window.first, replacement_window.last),
            original_release.recording_id, original_release.source,
            original_release.total_frames, original_frames, after_actual_id,
        )
        return save_substitution(ledger, substitution)
