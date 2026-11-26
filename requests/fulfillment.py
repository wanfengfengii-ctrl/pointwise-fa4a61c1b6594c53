from dataclasses import dataclass
from typing import TYPE_CHECKING

from channel.history import TakeHistory
from requests.ledger import Claim, Settlement, save_settlement

if TYPE_CHECKING:
    from requests.substitution import Substitution


@dataclass(frozen=True)
class Coverage:
    take_id: int
    actual_ids: tuple[int, ...]


def _coverage_for(histories, version_id, first, last, boundary):
    required = last - first + 1
    for history in histories:
        if history.take.version_id != version_id:
            continue
        selected = tuple(play for play in history.plays if first <= play.number <= last)
        if len(selected) != required or selected[0].actual_id <= boundary:
            continue
        start_position = selected[0].position
        if all(play.number == first + offset and play.position == start_position + offset
               for offset, play in enumerate(selected)):
            yield Coverage(history.take.take_id, tuple(play.actual_id for play in selected))


def find_qualifying_coverage(claim: Claim, histories: tuple[TakeHistory, ...]):
    boundary = claim.admitted_after
    if boundary is None:
        return None
    window = claim.window
    for coverage in _coverage_for(histories, window.version_id, window.first, window.last, boundary):
        return coverage
    return None


def find_substitution_coverage(substitution: 'Substitution', histories: tuple[TakeHistory, ...]):
    window = substitution.replacement
    for coverage in _coverage_for(histories, window.version_id, window.first, window.last,
                                  substitution.after_actual_id):
        return coverage
    return None


def settle_claim(ledger, claim, histories, substitution: 'Substitution' = None):
    if claim.settlement is not None or claim.admitted_after is None:
        return claim
    original = find_qualifying_coverage(claim, histories)
    replacement = (find_substitution_coverage(substitution, histories)
                   if substitution is not None else None)
    if original is None and replacement is None:
        return claim
    # Actual play commit order decides the winner independently of HTTP delivery.
    if replacement is None or (original is not None
                               and original.actual_ids[-1] <= replacement.actual_ids[-1]):
        settlement = Settlement(claim.request_id, original.take_id, original.actual_ids)
    else:
        settlement = Settlement(claim.request_id, replacement.take_id, replacement.actual_ids,
                                substitution.request_id, substitution.replacement.version_id)
    return save_settlement(ledger, settlement)
