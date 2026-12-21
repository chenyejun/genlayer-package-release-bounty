# PackageReleaseBounty

A bounty on a PyPI release shipping on time, attested on chain by
validator consensus.

A sponsor locks a reward in whole GEN on one exact PyPI release: a
package name, an exact version string, and a window
`[window_start, deadline]` in unix seconds. The beneficiary —
typically the maintainer or the team that promised the release —
is fixed at creation. After that, anyone can run the attestation:
the contract fetches the release record from two public indexes,
consensus agrees on what shipped and when, and the contract
settles deterministically. If the release's earliest non-yanked
file was uploaded inside the window, the beneficiary is paid. If
not, the bounty is eventually NO_PAYOUT and the funds stay locked
until they can be expired back to the sponsor.

## Sources are bound by the contract

The caller never supplies a data source. Both source URLs are
built by the contract itself from the stored package name and
version, so nobody can point the attestation at a different
package, a different version, or a page they control:

- PyPI (primary):
  `https://pypi.org/pypi/<package>/<version>/json`
- deps.dev (secondary):
  `https://api.deps.dev/v3/systems/pypi/packages/<package>/versions/<version>`

The package name is stored PEP 503-normalized (lowercase, runs of
`-_.` collapsed to `-`), so `Requests` and `zope.interface` are
stored — and fetched — as `requests` and `zope-interface`. The
version is the exact string as published. The two URLs used are
stored in the bounty's attestation record, so anyone can re-fetch
exactly what the payout was based on.

## Why consensus

Whether a release shipped, when its first file landed, and
whether that file was later yanked are facts published by both
indexes, but the two update at different speeds and one model call
can misread a timestamp. The sponsor wants the release to look
late or yanked, the beneficiary wants it to look on time, so
neither side's word can settle it. The leader and each validator
independently fetch the same two contract-built URLs and
transcribe only what is printed: the package name and version
from each source, every file's `upload_time_iso_8601` and `yanked`
flag in order, and deps.dev's `publishedAt`. The prompt identifies
each source's role and order and never mentions the window, the
deadline, or the reward.

Deterministic code does the rest: the transcribed identities must
match the bounty, the file list must be complete, timestamps are
parsed with integer calendar arithmetic, the earliest non-yanked
upload is derived, and deps.dev's `publishedAt` must sit within a
day of PyPI's earliest upload. The round only finalizes when both
sides agree exactly on whether the release was found, the earliest
eligible upload epoch, the deps.dev epoch, how many sources
loaded, and the payout outcome itself — consensus is bound to the
decision, not just to the readings behind it. The validator also
checks that the leader's epochs and outcome are exactly what its
own transcription derives.

Absence is handled carefully:

- Both sources answer 404: the release is not there yet. That is
  an observation, recorded without a model call.
- Exactly one answers 404: the indexes disagree, one has not
  caught up. The round fails closed as transient and the bounty
  stays OPEN for a retry. The secondary source alone can never
  trigger a payout — PyPI, the primary, must load before money
  moves.
- A release with more than 8 files fails closed rather than being
  judged on a truncated file list, because the earliest upload
  might be the one that was cut.
- Rate limits and 5xx answers are transient; other 4xx answers
  fail the round as external errors. A failed round never counts
  as an attempt and never changes state.

## State machine

Per bounty:

```
OPEN -> PAID (earliest non-yanked upload inside the window,
              attested any time while OPEN)
OPEN -> OPEN (not found / all yanked / upload outside the window,
              before deadline + 7 days: observation recorded,
              retry after the indexes settle)
OPEN -> NO_PAYOUT (still ineligible from deadline + 7 days)
OPEN -> CANCELLED (sponsor only, before the window starts and
                   before any attestation)
NO_PAYOUT -> EXPIRED (anyone, any time)
OPEN -> EXPIRED (anyone, from deadline + 30 days)
```

An on-time upload pays whenever the attestation runs while the
bounty is OPEN, even after the deadline — the upload timestamp is
the proof. The deadline + 30 day expiry is what closes that claim
window. Past windows are allowed at creation, which makes a known
historical release usable as a worked example (see
`DEPLOY_NOTES.md`).

The sponsor can cancel only before the window starts and only
while no attestation has recorded an observation, so the bounty
cannot be pulled once the release window is under way or evidence
exists. Each bounty is independent: two bounties on the same
package and version settle on their own windows and pay their own
beneficiaries.

## Money rules

Amounts are atto GEN (1 GEN = 10^18). `create_bounty` is payable
and the attached value must equal the reward exactly, so the
contract never holds unaccounted dust. The reward is given in
whole GEN (`reward_gen`) and converted to atto GEN inside the
contract. Each bounty keeps its original `reward_amount` forever
and a `locked` amount that starts at the reward and drops to 0
when the money moves.

- PAID: the locked reward goes to the beneficiary in one transfer.
- NO_PAYOUT: the locked reward stays in the bounty.
- `cancel_bounty`: the locked reward goes back to the sponsor.
- `expire_bounty`: the locked reward goes back to the sponsor.
- A PAID bounty cannot expire: its reward is already gone.

## Methods

Writes (4):

- `create_bounty(package_name, version, window_start, deadline,
  reward_gen, beneficiary)` — payable. The package name is stored
  PEP 503-normalized (2..64 characters of `a-z`, `0-9`, `-` after
  normalization); the version is 1..32 characters of letters,
  digits and `.!+_-`, starting with a digit. The window is unix
  seconds, both ends inclusive, at most two years; past windows
  are allowed. The attached value must equal the reward exactly.
- `attest_bounty(bounty_id)` — run consensus and settle or record
  an observation. No URL argument: the contract builds both source
  URLs from the stored bounty. Only while OPEN.
- `cancel_bounty(bounty_id)` — sponsor only, while OPEN, before
  the window starts, and before any attestation. Refunds the
  locked reward.
- `expire_bounty(bounty_id)` — anyone; NO_PAYOUT at any time, OPEN
  from deadline + 30 days. Refunds the locked reward.

Views (3):

- `get_bounty(bounty_id)` — one bounty with its attestation
  record: found, earliest upload and deps.dev epochs, last
  outcome, attempts, and the two source URLs.
- `list_bounties()` — all bounties, in creation order.
- `stats()` — `bounties`, `open`, `paid`, `no_payout`,
  `cancelled`, `expired`, `total_paid` (atto GEN).

## Tests

Direct-mode tests live in `tests/direct/`. They run the contract
in-process with mocked source responses and mocked model
transcriptions. The web mocks are registered for the exact URLs
the contract is expected to build, so the tests also pin down the
URL construction and the PEP 503 normalization:

```
<venv>/bin/python -m pytest tests/direct/test_package_release_bounty.py -q
```

Lint:

```
<venv>/bin/genvm-lint check contracts/PackageReleaseBounty.py
```

The `examples/` directory holds small realistic source fixtures
(requests 2.32.3: wheel uploaded 2024-05-29T15:37:47.027275Z,
sdist two seconds later, neither yanked; deps.dev `publishedAt`
2024-05-29T15:37:47Z) used by the direct tests. They are test
fixtures, not live sources — on StudioNet the contract fetches
the real PyPI and deps.dev URLs it builds itself. The worked
example is in `DEPLOY_NOTES.md`.
