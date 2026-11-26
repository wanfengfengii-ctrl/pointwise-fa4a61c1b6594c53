from dataclasses import dataclass

from catalog.lookup import read_release
from catalog.release import ReleasedSource
from channel.history import TakeHistory, read_session_takes, read_version_takes
from handover.provenance import OriginReference, resolve_origins
from program.session import read_session
from requests.fulfillment import (
    find_qualifying_coverage,
    find_substitution_coverage,
    settle_claim,
)
from requests.pending import claim_document, recover_version_admissions
from requests.substitution import read_substitution_for_claim


@dataclass(frozen=True)
class HandoverFacts:
    session_id: str
    release: ReleasedSource
    takes: tuple[TakeHistory, ...]
    claims: tuple[dict, ...]
    origins: tuple[OriginReference, ...]


def reconcile_session(library, field, ledger, session_id):
    session = read_session(library, session_id)
    version_id = session.version_id
    released = read_release(library, version_id)
    own_takes = read_session_takes(field, session_id)
    version_takes = read_version_takes(field, version_id)
    claims = tuple(recover_version_admissions(ledger, field, version_id))

    # Substitution windows belong to other fixed releases and need their own
    # field histories, while the handover release remains the original one.
    substitutions = {}
    histories_by_version = {version_id: version_takes}
    for claim in claims:
        substitution = read_substitution_for_claim(ledger, claim.request_id)
        substitutions[claim.request_id] = substitution
        if substitution is not None:
            replacement_version = substitution.replacement.version_id
            histories_by_version.setdefault(
                replacement_version, read_version_takes(field, replacement_version))

    all_histories = tuple(
        history for histories in histories_by_version.values() for history in histories)

    settled_claims = tuple(
        settle_claim(ledger, claim, all_histories, substitutions[claim.request_id])
        for claim in claims)

    takes_by_id = {history.take.take_id: history for history in all_histories}
    evidence = {play.actual_id: play for history in own_takes for play in history.plays}
    for claim in settled_claims:
        settlement = claim.settlement
        if settlement is None:
            continue
        history = takes_by_id.get(settlement.take_id)
        if history is None:
            raise RuntimeError('Settlement take is missing from its release history')
        substitution = substitutions[claim.request_id]
        if substitution is not None and settlement.substitution_id is not None:
            coverage = find_substitution_coverage(substitution, (history,))
        else:
            coverage = find_qualifying_coverage(claim, (history,))
        if coverage is None or coverage.actual_ids != settlement.actual_ids \
                or coverage.take_id != settlement.take_id:
            raise RuntimeError('Settlement does not match actual play evidence')
        ids = set(settlement.actual_ids)
        evidence.update((play.actual_id, play) for play in history.plays if play.actual_id in ids)

    plays_by_version = {}
    for play in (evidence[key] for key in sorted(evidence)):
        version = takes_by_id[play.take_id].take.version_id
        plays_by_version.setdefault(version, []).append(play)
    origins = resolve_origins(library, plays_by_version)
    return HandoverFacts(session_id, released, own_takes,
                         tuple(claim_document(claim) for claim in settled_claims), origins)
