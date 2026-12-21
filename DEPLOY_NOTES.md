# Deploy notes — Package Release Bounty

## Constructor

The constructor takes **no arguments**. Deploy with the constructor
fields empty. The first bounty created will be id 1.

Target network: **StudioNet** (chain id 61999), via
https://studio.genlayer.com/contracts. Use only Studio's built-in
test accounts, and claim from the faucet first so the funding
account holds enough testnet GEN for the bounties below (5 + 3 + 3
+ 2 GEN of rewards, plus gas; cancelled and expired rewards come
back). Never use a personal wallet for this checklist.

One thing to notice while running it: **you never pass a URL
anywhere.** `attest_bounty` takes only a bounty id. The contract
builds both source URLs itself from the stored package name and
version. That is the point of the design — nobody can steer the
attestation to a different package or version.

## Example release: requests 2.32.3

A real past release, so the attestation has a known answer.
Measured 2026-12-21:

- PyPI `requests` 2.32.3 files: wheel uploaded
  `2024-05-29T15:37:47.027275Z`, sdist
  `2024-05-29T15:37:49.536140Z`, neither yanked.
- deps.dev `publishedAt`: `2024-05-29T15:37:47Z`.

The earliest non-yanked upload epoch is **1716997067**
(2024-05-29 15:37:47 UTC), inside a window of 2024-05-01 to
2024-06-30. And `requests` 9.9.9 does not exist: both PyPI and
deps.dev answer 404 for it, which the checklist uses for the
not-found paths.

Amounts are whole GEN for `reward_gen`; the contract converts to
atto GEN (1 GEN = 10^18) and the attached value must equal the
reward exactly.

For reference, the contract will build these two URLs from the
stored bounty — you do not type them in:

- `https://pypi.org/pypi/requests/2.32.3/json`
- `https://api.deps.dev/v3/systems/pypi/packages/requests/versions/2.32.3`

## Checklist

Run the steps in order, from the sponsor account unless stated
otherwise. Use a second built-in account as beneficiary throughout,
so payouts are visible as balance changes. After each step, check
the state with the view noted.

### 1. `create_bounty` + `attest_bounty` — requests 2.32.3 pays 5 GEN

Create bounty 1 with:

- Package name: `requests`
- Version: `2.32.3`
- Window start: `1714521600` (2024-05-01 00:00:00 UTC)
- Deadline: `1719705600` (2024-06-30 00:00:00 UTC)
- Reward: **5 GEN** attached
- Beneficiary: the second built-in account

- Expected: returns bounty id `1`, `status` `OPEN`,
  `package_name` `requests`, `reward_amount`
  `5000000000000000000`, `locked` `5000000000000000000`.
- Verify with `get_bounty(1)`: `sponsor` is your account,
  `beneficiary` is the second account, `version` is `2.32.3`,
  `window_start` is `1714521600`, `deadline` is `1719705600`,
  `status` is `OPEN`, `attempts` is `0`, `has_observation` is
  `0`, `sources` is `[]`.
- Verify with `stats()`: `bounties` is `1`, `open` is `1`,
  `paid` is `0`, `total_paid` is `0`.

First the negative check: the window is long started, so the
sponsor cannot pull the bounty back. Call `cancel_bounty(1)` from
the sponsor account:

- Expected: reverts with
  `[EXPECTED] bounty cannot be cancelled once the window has started`.
- Verify `get_bounty(1)` is still `OPEN` with `locked`
  `5000000000000000000`.

Then call `attest_bounty(1)` from any account. No URL argument —
just the bounty id. This is the consensus call, so it takes longer
than the other writes.

- Expected: returns `status` `PAID`, `outcome` `PAID`, `found`
  `1`, `earliest_epoch` `1716997067`, `deps_epoch` `1716997067`,
  `sources_loaded` `2`, `attempts` `1`. (The attestation runs
  long after the deadline; the upload timestamp inside the window
  is what pays.)
- Verify with `get_bounty(1)`: `status` is `PAID`,
  `earliest_upload` is `1716997067`, `deps_published` is
  `1716997067`, `last_outcome` is `PAID`, `sources` lists the two
  contract-built URLs above, `attested_at` is recent, `locked` is
  `0`, `reward_amount` is still `5000000000000000000`.
- Verify with `stats()`: `paid` is `1`, `total_paid` is
  `5000000000000000000`.
- Verify the **beneficiary account balance** increased by 5 GEN.
  (Direct-mode tests cannot check this; Studio is where the
  transfer is real.)
- If the attestation comes back `UNDETERMINED` or keeps failing
  consensus: retry once — consensus rounds occasionally fail on
  the network, and a single retry is the expected path, not a
  code problem.
- Negative check, a second `attest_bounty(1)` reverts with
  `[EXPECTED] bounty is not open`.
- Negative check, `expire_bounty(1)` reverts with
  `[EXPECTED] bounty cannot expire in its current status`.

### 2. `attest_bounty` — a version that does not exist is observed

Create bounty 2 for a release that has not shipped, in a current
window:

- Package name: `requests`
- Version: `9.9.9`
- Window start: `1796083200` (2026-12-01 00:00:00 UTC)
- Deadline: `1799971200` (2027-01-15 00:00:00 UTC)
- Reward: **3 GEN** attached
- Beneficiary: the second built-in account

Call `attest_bounty(2)`. Both PyPI and deps.dev answer 404 for
requests 9.9.9, so this is a not-found observation, not a failure.

- Expected: returns `status` `OPEN`, `outcome` `OBSERVED`,
  `found` `0`, `earliest_epoch` `0`, `deps_epoch` `0`,
  `sources_loaded` `0`, `attempts` `1`.
- Verify with `get_bounty(2)`: still `OPEN`, `found` is `0`,
  `has_observation` is `1`, `locked` is `3000000000000000000`,
  `sources` lists the two 9.9.9 URLs the contract built.
- Negative check: call `cancel_bounty(2)` from the sponsor
  account. An observation already exists (and the window has
  started), so it reverts with
  `[EXPECTED] bounty cannot be cancelled after an attestation`.
  Verify `get_bounty(2)` is still `OPEN`.
- Leave bounty 2 open; it settles on its own after its deadline.

### 3. `attest_bounty` + `expire_bounty` — no-payout path refunds

Create bounty 3 for the same missing version, but with the past
window from step 1, so the 7-day grace is long over:

- Package name: `requests`
- Version: `9.9.9`
- Window start: `1714521600` (2024-05-01 00:00:00 UTC)
- Deadline: `1719705600` (2024-06-30 00:00:00 UTC)
- Reward: **3 GEN** attached
- Beneficiary: the second built-in account

Call `attest_bounty(3)`:

- Expected: returns `status` `NO_PAYOUT`, `outcome`
  `NO_PAYOUT`, `found` `0`, `attempts` `1`.
- Verify with `get_bounty(3)`: `status` is `NO_PAYOUT`, `locked`
  is still `3000000000000000000` — the funds stay locked.
- Verify with `stats()`: `no_payout` is `1`, `paid` is still
  `1`, `total_paid` is still `5000000000000000000`.
- Negative check, a second `attest_bounty(3)` reverts with
  `[EXPECTED] bounty is not open`.

Then call `expire_bounty(3)` from any account. A NO_PAYOUT bounty
expires at any time:

- Expected: returns `status` `EXPIRED`, `refunded`
  `3000000000000000000`.
- Verify with `get_bounty(3)`: `status` is `EXPIRED`, `locked`
  is `0`.
- Verify the **sponsor account balance** increased by 3 GEN.
- Verify with `stats()`: `expired` is `1`, `no_payout` is `0`.
- Negative check, `expire_bounty(3)` again reverts with
  `[EXPECTED] bounty cannot expire in its current status`.

### 4. `cancel_bounty` — before the window it refunds

Create bounty 4 with a future window:

- Package name: `requests`
- Version: `2.32.3`
- Window start: `1801440000` (2027-02-01 00:00:00 UTC)
- Deadline: `1803859200` (2027-03-01 00:00:00 UTC)
- Reward: **2 GEN** attached
- Beneficiary: the second built-in account

- First call `cancel_bounty(4)` from any account other than the
  sponsor: reverts with
  `[EXPECTED] only the sponsor can cancel a bounty`.
- Then call `cancel_bounty(4)` from the sponsor account: expect
  `status` `CANCELLED`, `refunded` `2000000000000000000`, sponsor
  balance up 2 GEN. Verify `get_bounty(4)`: `status` is
  `CANCELLED`, `locked` `0`.
- Negative check, `expire_bounty(4)` now reverts with
  `[EXPECTED] bounty cannot expire in its current status`.
- Negative check, `attest_bounty(999)` reverts with
  `[EXPECTED] bounty does not exist`.

### 5. `create_bounty` — rejection cases (optional, costs gas each)

- Value 4 GEN with reward 5 GEN: reverts with
  `[EXPECTED] locked value must equal the reward amount`.
- Reward 0 GEN: reverts with
  `[EXPECTED] reward must be greater than zero`.
- Package name `-requests` or `req uests`: reverts with
  `[EXPECTED] package name must normalize to 2..64 characters ...`.
- Version `v2.32.3`: reverts with
  `[EXPECTED] version must be 1..32 characters ...`.
- Window start equal to the deadline: reverts with
  `[EXPECTED] window start must be before the deadline`.
- Window longer than two years: reverts with
  `[EXPECTED] release window must be at most two years`.
- Zero beneficiary: reverts with
  `[EXPECTED] beneficiary must not be the zero address`.
- Name normalization check: creating with package name `Requests`
  stores `package_name` as `requests` (cancel it before its
  window starts if you create one, to get the reward back).

### 6. Views

- `list_bounties()`: four bounties, ids `[1, 2, 3, 4]`, in
  creation order, with statuses `PAID`, `OPEN`, `EXPIRED`,
  `CANCELLED`.
- `stats()`: `bounties` is `4`, `open` is `1`, `paid` is `1`,
  `no_payout` is `0`, `cancelled` is `1`, `expired` is `1`,
  `total_paid` is `5000000000000000000`.

## After deploy

- Record the deployed address and the explorer link
  (explorer-studio.genlayer.com) for the submission.
- Keep the sponsor account funded with a little extra GEN for the
  attestation calls (consensus rounds cost more gas than plain
  writes).
- If an attestation comes back `UNDETERMINED` or keeps failing
  consensus on Studio, retry once before concluding anything
  about the contract. The two bound sources are plain-GET JSON
  APIs; a transient failure from either one — including exactly
  one of them answering 404 while the other has the release —
  fails the round closed and the bounty stays OPEN, ready to
  retry.
