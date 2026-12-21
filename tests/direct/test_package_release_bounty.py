"""Direct-mode tests for PackageReleaseBounty.

Runs the contract in-process with mocked web and LLM responses
(gltest.direct). Two direct-mode limits shape what is asserted here:

- Value movement is NOT simulated: emit_transfer is a no-op in
  direct mode, so payment is asserted through on-chain state
  (bounty PAID, locked, stats total_paid) rather than balances.
  The Studio checklist in DEPLOY_NOTES.md covers verifying the
  real transfer after deploy.
- Only the leader of a consensus round runs; the validator is
  captured, not executed. Agreement and disagreement are tested
  explicitly with vm.run_validator() after (re)registering the
  mocks, which is how the validator's view of the sources is
  simulated. A tampered leader_result checks that the validator
  rejects a result whose outcome its own evidence does not derive.

The web mocks are registered for the exact URLs the contract is
expected to build from the stored package name and version, so
every attestation test also proves the URL construction: if the
contract built a different address, no mock would match.

Every test body runs inside `with vm.activate():`. The context
manager's exit evicts the SDK modules, which resets the runner's
one-contract-per-process registration — without it, the second
deploy_contract in the same pytest process fails with
"only one contract is allowed".
"""

import json
import re
from pathlib import Path

from gltest.direct import VMContext, create_address, deploy_contract

from tests.direct.conftest import to_hex

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "contracts" / "PackageReleaseBounty.py"
EXAMPLES = Path(__file__).resolve().parents[2] / "examples"

ONE_GEN = 10**18

# requests 2.32.3, measured 2026-12-21: wheel uploaded
# 2024-05-29T15:37:47.027275Z, sdist 15:37:49.536140Z, neither
# yanked; deps.dev publishedAt 2024-05-29T15:37:47Z. The earliest
# non-yanked upload epoch is 1716997067.
PACKAGE = "requests"
VERSION = "2.32.3"
WINDOW_START = 1714521600  # 2024-05-01T00:00:00Z
DEADLINE = 1719705600  # 2024-06-30T00:00:00Z
EARLIEST = 1716997067  # 2024-05-29T15:37:47Z
URL_PYPI = "https://pypi.org/pypi/requests/2.32.3/json"
URL_DEPS = "https://api.deps.dev/v3/systems/pypi/packages/requests/versions/2.32.3"
URL_PYPI_MISSING = "https://pypi.org/pypi/requests/9.9.9/json"
URL_DEPS_MISSING = "https://api.deps.dev/v3/systems/pypi/packages/requests/versions/9.9.9"

# Default warp: inside the window, after the real upload.
WARP = "2024-06-15T00:00:00Z"
FUTURE_WINDOW = 1801440000  # 2027-02-01T00:00:00Z
FUTURE_DEADLINE = 1803859200  # 2027-03-01T00:00:00Z


def _fixture(name):
    return (EXAMPLES / name).read_text()


def _pypi_body(files, name=PACKAGE, version=VERSION):
    """A small PyPI release document. files is a list of
    (upload_time_iso_8601, yanked) pairs."""
    urls = []
    for index, (upload_time, yanked) in enumerate(files):
        urls.append(
            {
                "filename": "requests-2.32.3-file%d.whl" % index,
                "upload_time_iso_8601": upload_time,
                "yanked": yanked,
                "yanked_reason": "bad build" if yanked else None,
            }
        )
    # The real document's info block carries its own release-level
    # yanked field next to the version; keep it here so the file-flag
    # counting is exercised against the real shape.
    info = {"name": name, "version": version, "yanked": False, "yanked_reason": None}
    return json.dumps({"info": info, "urls": urls, "vulnerabilities": []})


def _deps_body(published_at="2024-05-29T15:37:47Z", name=PACKAGE, version=VERSION):
    return json.dumps(
        {
            "versionKey": {"system": "PYPI", "name": name, "version": version},
            "publishedAt": published_at,
            "isDefault": False,
        }
    )


def _answer(
    upload_times=("2024-05-29T15:37:47.027275Z", "2024-05-29T15:37:49.536140Z"),
    yanked=(False, False),
    pypi_name=PACKAGE,
    pypi_version=VERSION,
    deps_name=PACKAGE,
    deps_version=VERSION,
    deps_published_at="2024-05-29T15:37:47Z",
):
    """One mocked model answer: the release record, transcribed."""
    return {
        "pypi_name": pypi_name,
        "pypi_version": pypi_version,
        "upload_times": list(upload_times),
        "yanked": list(yanked),
        "deps_name": deps_name,
        "deps_version": deps_version,
        "deps_published_at": deps_published_at,
    }


def _setup():
    """Fresh VM warped to a fixed time."""
    vm = VMContext()
    vm.warp(WARP)
    return vm


def _deploy(vm):
    """Deploy the contract and mint test addresses.

    Addresses must be created AFTER deploy: create_address imports
    Address from the genlayer SDK, which only becomes importable
    once deploy_contract has put the SDK on sys.path. Created
    earlier, it silently falls back to raw bytes, which the
    contract's Address storage rejects.
    """
    contract = deploy_contract(CONTRACT_PATH, vm)
    sponsor = create_address("sponsor")
    beneficiary = create_address("beneficiary")
    stranger = create_address("stranger")
    return contract, sponsor, beneficiary, stranger


def _create_bounty(
    contract,
    vm,
    sponsor,
    beneficiary,
    package_name=PACKAGE,
    version=VERSION,
    window_start=WINDOW_START,
    deadline=DEADLINE,
    reward_gen=5,
    value=None,
):
    vm.sender = sponsor
    vm.value = reward_gen * ONE_GEN if value is None else value
    bounty_id = contract.create_bounty(
        package_name, version, window_start, deadline, reward_gen, beneficiary
    )["bounty_id"]
    vm.value = 0
    return bounty_id


def _mock_attest(vm, answer, bodies=None, statuses=None):
    """Register source bodies and one LLM transcription for a round.

    bodies maps URL -> body string (default: the requests fixtures).
    statuses optionally maps URL -> HTTP status (default 200).
    """
    vm.clear_mocks()
    if bodies is None:
        bodies = {
            URL_PYPI: _fixture("pypi-requests-2.32.3.json"),
            URL_DEPS: _fixture("deps-dev-requests-2.32.3.json"),
        }
    statuses = statuses or {}
    for url, body in bodies.items():
        vm.mock_web(re.escape(url), {"status": statuses.get(url, 200), "body": body})
    vm.mock_llm("transcribing a software release record", json.dumps(answer))


def _mock_not_found(vm, version="9.9.9"):
    """Both sources 404 for a version that does not exist."""
    url_pypi = "https://pypi.org/pypi/requests/%s/json" % version
    url_deps = (
        "https://api.deps.dev/v3/systems/pypi/packages/requests/versions/%s" % version
    )
    _mock_attest(
        vm,
        _answer(),
        bodies={url_pypi: "", url_deps: ""},
        statuses={url_pypi: 404, url_deps: 404},
    )


# -- create_bounty -------------------------------------------------------


def test_create_bounty_stores_bounty():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        bounty_id = _create_bounty(contract, vm, sponsor, beneficiary)

        assert bounty_id == 1
        bounty = contract.get_bounty(1)
        assert bounty["sponsor"] == to_hex(sponsor)
        assert bounty["beneficiary"] == to_hex(beneficiary)
        assert bounty["package_name"] == "requests"
        assert bounty["version"] == "2.32.3"
        assert bounty["window_start"] == WINDOW_START
        assert bounty["deadline"] == DEADLINE
        assert bounty["reward_amount"] == 5 * ONE_GEN
        assert bounty["locked"] == 5 * ONE_GEN
        assert bounty["status"] == "OPEN"
        assert bounty["found"] == 0
        assert bounty["earliest_upload"] == 0
        assert bounty["deps_published"] == 0
        assert bounty["last_outcome"] == ""
        assert bounty["has_observation"] == 0
        assert bounty["attempts"] == 0
        assert bounty["last_attempt_at"] == 0
        assert bounty["sources"] == []
        assert bounty["created_at"] > 0
        assert bounty["attested_at"] == 0


def test_create_bounty_normalizes_package_name():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        _create_bounty(contract, vm, sponsor, beneficiary, package_name="Requests")
        _create_bounty(contract, vm, sponsor, beneficiary, package_name="zope.interface")
        _create_bounty(contract, vm, sponsor, beneficiary, package_name="Zope__Interface")
        _create_bounty(contract, vm, sponsor, beneficiary, package_name="my-pkg.name_x")

        assert contract.get_bounty(1)["package_name"] == "requests"
        assert contract.get_bounty(2)["package_name"] == "zope-interface"
        assert contract.get_bounty(3)["package_name"] == "zope-interface"
        assert contract.get_bounty(4)["package_name"] == "my-pkg-name-x"


def test_create_bounty_accepts_studio_form_shapes():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        # Studio's write form sends numbers as JSON strings and the
        # beneficiary as a plain int.
        vm.sender = sponsor
        vm.value = 5 * ONE_GEN
        bounty_id = contract.create_bounty(
            "requests",
            "2.32.3",
            str(WINDOW_START),
            str(DEADLINE),
            "5",
            int(to_hex(beneficiary), 16),
        )["bounty_id"]
        vm.value = 0

        assert bounty_id == 1
        bounty = contract.get_bounty(1)
        assert bounty["window_start"] == WINDOW_START
        assert bounty["deadline"] == DEADLINE
        assert bounty["beneficiary"] == to_hex(beneficiary)


def test_create_bounty_rejects_bad_package_names():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        bad_names = ["", "a", "-requests", "requests-", ".requests", "req uests",
                     "req/uests", "x" * 65, "réquests"]
        for bad in bad_names:
            vm.sender = sponsor
            vm.value = 5 * ONE_GEN
            with vm.expect_revert("[EXPECTED] package name must normalize"):
                contract.create_bounty(bad, VERSION, WINDOW_START, DEADLINE, 5, beneficiary)
            vm.value = 0
        assert contract.stats()["bounties"] == 0


def test_create_bounty_rejects_bad_versions():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        bad_versions = ["", "v2.32.3", ".2.3", "2.32.3 ", "2.32/3", "1" * 33, "2..3?"]
        for bad in bad_versions:
            vm.sender = sponsor
            vm.value = 5 * ONE_GEN
            with vm.expect_revert("[EXPECTED] version must be 1..32 characters"):
                contract.create_bounty(PACKAGE, bad, WINDOW_START, DEADLINE, 5, beneficiary)
            vm.value = 0
        assert contract.stats()["bounties"] == 0

        # Epoch, pre-release and local versions are fine.
        for good in ("1!2.0", "2.0rc1", "2.0+local.1", "2.0.dev3"):
            _create_bounty(contract, vm, sponsor, beneficiary, version=good)
        assert contract.stats()["bounties"] == 4


def test_create_bounty_rejects_bad_window():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        vm.sender = sponsor
        vm.value = 5 * ONE_GEN
        with vm.expect_revert("[EXPECTED] window start must be before the deadline"):
            contract.create_bounty(PACKAGE, VERSION, DEADLINE, DEADLINE, 5, beneficiary)
        with vm.expect_revert("[EXPECTED] window start must be before the deadline"):
            contract.create_bounty(PACKAGE, VERSION, DEADLINE, WINDOW_START, 5, beneficiary)
        with vm.expect_revert("[EXPECTED] release window must be at most two years"):
            contract.create_bounty(
                PACKAGE, VERSION, WINDOW_START, WINDOW_START + 63072001, 5, beneficiary
            )
        vm.value = 0
        assert contract.stats()["bounties"] == 0

        # Exactly two years is allowed, and so is a past window.
        _create_bounty(
            contract, vm, sponsor, beneficiary,
            window_start=WINDOW_START, deadline=WINDOW_START + 63072000,
        )
        assert contract.stats()["bounties"] == 1


def test_create_bounty_rejects_value_mismatch_and_zero_reward():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        vm.sender = sponsor
        vm.value = 4 * ONE_GEN
        with vm.expect_revert("[EXPECTED] locked value must equal the reward amount"):
            contract.create_bounty(PACKAGE, VERSION, WINDOW_START, DEADLINE, 5, beneficiary)
        vm.value = 0
        with vm.expect_revert("[EXPECTED] reward must be greater than zero"):
            contract.create_bounty(PACKAGE, VERSION, WINDOW_START, DEADLINE, 0, beneficiary)
        vm.value = 0
        assert contract.stats()["bounties"] == 0


def test_create_bounty_rejects_zero_beneficiary():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        vm.sender = sponsor
        vm.value = 5 * ONE_GEN
        with vm.expect_revert("[EXPECTED] beneficiary must not be the zero address"):
            contract.create_bounty(PACKAGE, VERSION, WINDOW_START, DEADLINE, 5, 0)
        vm.value = 0


# -- attest_bounty: settlement --------------------------------------------


def test_attestation_paid_path_requests():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        _mock_attest(vm, _answer())

        # Anyone may call; the caller decides nothing.
        vm.sender = stranger
        result = contract.attest_bounty(1)

        assert result["bounty_id"] == 1
        assert result["status"] == "PAID"
        assert result["outcome"] == "PAID"
        assert result["found"] == 1
        assert result["earliest_epoch"] == EARLIEST
        assert result["deps_epoch"] == EARLIEST
        assert result["sources_loaded"] == 2
        assert result["attempts"] == 1

        bounty = contract.get_bounty(1)
        assert bounty["status"] == "PAID"
        assert bounty["found"] == 1
        assert bounty["earliest_upload"] == EARLIEST
        assert bounty["deps_published"] == EARLIEST
        assert bounty["last_outcome"] == "PAID"
        assert bounty["has_observation"] == 1
        assert bounty["attempts"] == 1
        assert bounty["last_attempt_at"] > 0
        assert bounty["sources"] == [URL_PYPI, URL_DEPS]
        assert bounty["attested_at"] > 0
        assert bounty["attested_by"] == to_hex(stranger)
        # The locked reward moved to the beneficiary; the original
        # reward amount stays on the record.
        assert bounty["locked"] == 0
        assert bounty["reward_amount"] == 5 * ONE_GEN
        stats = contract.stats()
        assert stats["paid"] == 1
        assert stats["total_paid"] == 5 * ONE_GEN


def test_attestation_pays_after_deadline_while_open():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        # Long past the deadline and the 7-day grace, but the upload
        # timestamp proves the release shipped inside the window.
        vm.warp("2024-07-20T00:00:00Z")
        _mock_attest(vm, _answer())

        result = contract.attest_bounty(1)

        assert result["status"] == "PAID"
        assert result["outcome"] == "PAID"
        assert contract.get_bounty(1)["locked"] == 0


def test_attestation_window_boundaries_pay():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        # Earliest upload exactly at window_start.
        _create_bounty(contract, vm, sponsor, beneficiary)
        _mock_attest(
            vm,
            _answer(
                upload_times=("2024-05-01T00:00:00Z",),
                yanked=(False,),
                deps_published_at="2024-05-01T00:00:00Z",
            ),
            bodies={
                URL_PYPI: _pypi_body([("2024-05-01T00:00:00Z", False)]),
                URL_DEPS: _deps_body("2024-05-01T00:00:00Z"),
            },
        )
        result = contract.attest_bounty(1)
        assert result["outcome"] == "PAID"
        assert result["earliest_epoch"] == WINDOW_START

        # Earliest upload exactly at the deadline.
        _create_bounty(contract, vm, sponsor, beneficiary)
        _mock_attest(
            vm,
            _answer(
                upload_times=("2024-06-30T00:00:00Z",),
                yanked=(False,),
                deps_published_at="2024-06-30T00:00:00Z",
            ),
            bodies={
                URL_PYPI: _pypi_body([("2024-06-30T00:00:00Z", False)]),
                URL_DEPS: _deps_body("2024-06-30T00:00:00Z"),
            },
        )
        result = contract.attest_bounty(2)
        assert result["outcome"] == "PAID"
        assert result["earliest_epoch"] == DEADLINE


def test_not_found_observed_then_found_pays():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        # A future window for a version that does not exist yet.
        _create_bounty(
            contract, vm, sponsor, beneficiary, version="9.9.9",
            window_start=1796083200, deadline=1799971200, reward_gen=3,
        )
        vm.warp("2026-12-10T00:00:00Z")
        _mock_not_found(vm)

        result = contract.attest_bounty(1)

        assert result["status"] == "OPEN"
        assert result["outcome"] == "OBSERVED"
        assert result["found"] == 0
        assert result["earliest_epoch"] == 0
        assert result["deps_epoch"] == 0
        assert result["sources_loaded"] == 0
        assert result["attempts"] == 1
        bounty = contract.get_bounty(1)
        assert bounty["status"] == "OPEN"
        assert bounty["found"] == 0
        assert bounty["has_observation"] == 1
        assert bounty["locked"] == 3 * ONE_GEN
        assert bounty["sources"] == [URL_PYPI_MISSING, URL_DEPS_MISSING]

        # The release ships inside the window; the retry pays.
        _mock_attest(
            vm,
            _answer(
                upload_times=("2026-12-20T10:00:00Z",),
                yanked=(False,),
                pypi_version="9.9.9",
                deps_version="9.9.9",
                deps_published_at="2026-12-20T10:00:00Z",
            ),
            bodies={
                URL_PYPI_MISSING: _pypi_body(
                    [("2026-12-20T10:00:00Z", False)], version="9.9.9"
                ),
                URL_DEPS_MISSING: _deps_body("2026-12-20T10:00:00Z", version="9.9.9"),
            },
        )
        vm.warp("2026-12-21T00:00:00Z")
        result = contract.attest_bounty(1)

        assert result["status"] == "PAID"
        assert result["outcome"] == "PAID"
        assert result["found"] == 1
        assert result["attempts"] == 2
        assert contract.get_bounty(1)["locked"] == 0


def test_not_found_no_payout_after_grace_then_expire_refunds():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(
            contract, vm, sponsor, beneficiary, version="9.9.9", reward_gen=3
        )
        # Deadline + 7 days has passed (deadline 2024-06-30).
        vm.warp("2024-07-08T00:00:00Z")
        _mock_not_found(vm)

        result = contract.attest_bounty(1)

        assert result["status"] == "NO_PAYOUT"
        assert result["outcome"] == "NO_PAYOUT"
        assert result["found"] == 0
        bounty = contract.get_bounty(1)
        assert bounty["status"] == "NO_PAYOUT"
        assert bounty["attested_at"] > 0
        # The funds stay locked until expiry.
        assert bounty["locked"] == 3 * ONE_GEN
        stats = contract.stats()
        assert stats["no_payout"] == 1
        assert stats["total_paid"] == 0

        # A NO_PAYOUT bounty expires at any time, well before
        # deadline + 30 days.
        vm.sender = stranger
        result = contract.expire_bounty(1)
        assert result["status"] == "EXPIRED"
        assert result["refunded"] == 3 * ONE_GEN
        assert contract.get_bounty(1)["locked"] == 0


def test_upload_before_window_observed_then_no_payout():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        # Window opens after the real upload: the release shipped
        # before the window, so it never qualifies.
        _create_bounty(
            contract, vm, sponsor, beneficiary,
            window_start=1717200000, deadline=1719705600,
        )
        _mock_attest(vm, _answer())

        result = contract.attest_bounty(1)

        assert result["status"] == "OPEN"
        assert result["outcome"] == "OBSERVED"
        assert result["found"] == 1
        assert result["earliest_epoch"] == EARLIEST
        assert contract.get_bounty(1)["locked"] == 5 * ONE_GEN

        vm.warp("2024-07-08T00:00:00Z")
        _mock_attest(vm, _answer())
        result = contract.attest_bounty(1)

        assert result["status"] == "NO_PAYOUT"
        assert result["outcome"] == "NO_PAYOUT"
        assert result["attempts"] == 2
        assert contract.get_bounty(1)["locked"] == 5 * ONE_GEN


def test_upload_after_deadline_observed_then_no_payout():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        bodies = {
            URL_PYPI: _pypi_body([("2024-07-05T12:00:00Z", False)]),
            URL_DEPS: _deps_body("2024-07-05T12:00:00Z"),
        }
        answer = _answer(
            upload_times=("2024-07-05T12:00:00Z",),
            yanked=(False,),
            deps_published_at="2024-07-05T12:00:00Z",
        )
        # Shipped after the deadline but inside the grace: observed.
        vm.warp("2024-07-06T00:00:00Z")
        _mock_attest(vm, answer, bodies=bodies)
        result = contract.attest_bounty(1)
        assert result["status"] == "OPEN"
        assert result["outcome"] == "OBSERVED"

        vm.warp("2024-07-08T00:00:00Z")
        _mock_attest(vm, answer, bodies=bodies)
        result = contract.attest_bounty(1)
        assert result["status"] == "NO_PAYOUT"
        assert result["outcome"] == "NO_PAYOUT"


def test_all_files_yanked_never_pays():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        bodies = {
            URL_PYPI: _pypi_body(
                [
                    ("2024-05-29T15:37:47.027275Z", True),
                    ("2024-05-29T15:37:49.536140Z", True),
                ]
            ),
            URL_DEPS: _fixture("deps-dev-requests-2.32.3.json"),
        }
        _mock_attest(vm, _answer(yanked=(True, True)), bodies=bodies)

        result = contract.attest_bounty(1)

        # Found, but no eligible file: earliest epoch is 0.
        assert result["status"] == "OPEN"
        assert result["outcome"] == "OBSERVED"
        assert result["found"] == 1
        assert result["earliest_epoch"] == 0
        assert result["deps_epoch"] == EARLIEST

        vm.warp("2024-07-08T00:00:00Z")
        _mock_attest(vm, _answer(yanked=(True, True)), bodies=bodies)
        result = contract.attest_bounty(1)
        assert result["status"] == "NO_PAYOUT"
        assert contract.stats()["total_paid"] == 0


def test_earliest_non_yanked_file_decides():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        # The wheel was yanked; the sdist two seconds later is the
        # earliest eligible upload and still inside the window.
        bodies = {
            URL_PYPI: _pypi_body(
                [
                    ("2024-05-29T15:37:47.027275Z", True),
                    ("2024-05-29T15:37:49.536140Z", False),
                ]
            ),
            URL_DEPS: _fixture("deps-dev-requests-2.32.3.json"),
        }
        _mock_attest(vm, _answer(yanked=(True, False)), bodies=bodies)

        result = contract.attest_bounty(1)

        assert result["outcome"] == "PAID"
        assert result["earliest_epoch"] == EARLIEST + 2
        assert result["deps_epoch"] == EARLIEST


# -- attest_bounty: fail-closed paths --------------------------------------


def test_one_source_404_fails_closed():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)

        # PyPI has it, deps.dev has not caught up.
        _mock_attest(
            vm,
            _answer(),
            bodies={URL_PYPI: _fixture("pypi-requests-2.32.3.json"), URL_DEPS: ""},
            statuses={URL_DEPS: 404},
        )
        with vm.expect_revert("[TRANSIENT]"):
            contract.attest_bounty(1)

        # deps.dev has it, PyPI does not: the secondary alone never
        # pays.
        _mock_attest(
            vm,
            _answer(),
            bodies={URL_PYPI: "", URL_DEPS: _fixture("deps-dev-requests-2.32.3.json")},
            statuses={URL_PYPI: 404},
        )
        with vm.expect_revert("[TRANSIENT]"):
            contract.attest_bounty(1)

        bounty = contract.get_bounty(1)
        assert bounty["status"] == "OPEN"
        assert bounty["attempts"] == 0
        assert bounty["has_observation"] == 0
        assert bounty["locked"] == 5 * ONE_GEN


def test_source_failures_fail_closed():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)

        # Rate limited.
        _mock_attest(
            vm,
            _answer(),
            bodies={URL_PYPI: "", URL_DEPS: _fixture("deps-dev-requests-2.32.3.json")},
            statuses={URL_PYPI: 429},
        )
        with vm.expect_revert("[TRANSIENT]"):
            contract.attest_bounty(1)

        # Server error on the secondary.
        _mock_attest(
            vm,
            _answer(),
            bodies={URL_PYPI: _fixture("pypi-requests-2.32.3.json"), URL_DEPS: ""},
            statuses={URL_DEPS: 503},
        )
        with vm.expect_revert("[TRANSIENT]"):
            contract.attest_bounty(1)

        # A plain 4xx is not retryable.
        _mock_attest(
            vm,
            _answer(),
            bodies={URL_PYPI: "", URL_DEPS: _fixture("deps-dev-requests-2.32.3.json")},
            statuses={URL_PYPI: 403},
        )
        with vm.expect_revert("[EXTERNAL]"):
            contract.attest_bounty(1)

        # A response without the release fields is not evidence.
        _mock_attest(
            vm,
            _answer(),
            bodies={URL_PYPI: "{}", URL_DEPS: _fixture("deps-dev-requests-2.32.3.json")},
        )
        with vm.expect_revert("[EXTERNAL]"):
            contract.attest_bounty(1)

        assert contract.get_bounty(1)["status"] == "OPEN"
        assert contract.get_bounty(1)["attempts"] == 0


def test_more_than_eight_files_fails_closed():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        files = [("2024-05-29T15:37:47Z", False)] * 9
        _mock_attest(
            vm,
            _answer(upload_times=["2024-05-29T15:37:47Z"] * 9, yanked=[False] * 9),
            bodies={URL_PYPI: _pypi_body(files), URL_DEPS: _deps_body()},
        )

        with vm.expect_revert("[EXTERNAL] release has more than 8 files"):
            contract.attest_bounty(1)

        assert contract.get_bounty(1)["status"] == "OPEN"
        assert contract.get_bounty(1)["attempts"] == 0


def test_deps_time_disagreement_is_transient():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        # deps.dev claims the release appeared two days after PyPI's
        # earliest upload: the sources describe different events.
        _mock_attest(
            vm,
            _answer(deps_published_at="2024-05-31T15:37:47Z"),
            bodies={
                URL_PYPI: _fixture("pypi-requests-2.32.3.json"),
                URL_DEPS: _deps_body("2024-05-31T15:37:47Z"),
            },
        )

        with vm.expect_revert("[TRANSIENT]"):
            contract.attest_bounty(1)

        assert contract.get_bounty(1)["status"] == "OPEN"
        assert contract.get_bounty(1)["attempts"] == 0


def test_bad_model_answers_are_llm_errors():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)

        bad_answers = [
            "not an object",
            {"pypi_name": "requests"},  # keys missing
            _answer(pypi_name="urllib3"),  # wrong package
            _answer(deps_name="urllib3"),
            _answer(pypi_version="2.32.4"),  # wrong version
            _answer(deps_version="2.32.4"),
            _answer(yanked=(False,)),  # lists differ in length
            _answer(upload_times=("2024-05-29T15:37:47.027275Z",), yanked=(False,)),
            _answer(yanked=(0, False)),  # yanked must be booleans
            _answer(upload_times=("29 May 2024", "2024-05-29T15:37:49Z")),
            _answer(upload_times=("2024-02-30T15:37:47Z", "2024-05-29T15:37:49Z")),
            _answer(deps_published_at="2024-05-29 15:37:47"),
        ]
        for bad in bad_answers:
            _mock_attest(vm, bad)
            with vm.expect_revert("[LLM_ERROR]"):
                contract.attest_bounty(1)

        assert contract.get_bounty(1)["status"] == "OPEN"
        assert contract.get_bounty(1)["attempts"] == 0


def test_attest_unknown_and_settled_bounty_reverts():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)

        with vm.expect_revert("[EXPECTED] bounty does not exist"):
            contract.attest_bounty(999)

        _mock_attest(vm, _answer())
        contract.attest_bounty(1)
        assert contract.get_bounty(1)["status"] == "PAID"

        _mock_attest(vm, _answer())
        with vm.expect_revert("[EXPECTED] bounty is not open"):
            contract.attest_bounty(1)


# -- consensus agreement -------------------------------------------------


def test_validator_agrees_with_leader():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        _mock_attest(vm, _answer())
        contract.attest_bounty(1)

        # Replays the captured validator with the same mocks.
        assert vm.run_validator() is True


def test_validator_disagrees_on_outcome_facts():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        _mock_attest(vm, _answer())
        contract.attest_bounty(1)

        # The validator sees both files yanked instead.
        bodies = {
            URL_PYPI: _pypi_body(
                [
                    ("2024-05-29T15:37:47.027275Z", True),
                    ("2024-05-29T15:37:49.536140Z", True),
                ]
            ),
            URL_DEPS: _fixture("deps-dev-requests-2.32.3.json"),
        }
        _mock_attest(vm, _answer(yanked=(True, True)), bodies=bodies)

        assert vm.run_validator() is False


def test_validator_rejects_result_inconsistent_with_evidence():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        _mock_attest(vm, _answer())
        contract.attest_bounty(1)

        base = {
            "sources": [URL_PYPI, URL_DEPS],
            "sources_loaded": 2,
            "found": 1,
            "pypi_name": "requests",
            "pypi_version": "2.32.3",
            "upload_times": [
                "2024-05-29T15:37:47.027275Z",
                "2024-05-29T15:37:49.536140Z",
            ],
            "yanked": [False, False],
            "deps_name": "requests",
            "deps_version": "2.32.3",
            "deps_published_at": "2024-05-29T15:37:47Z",
            "earliest_epoch": EARLIEST,
            "deps_epoch": EARLIEST,
            "outcome": "PAID",
        }
        assert vm.run_validator(leader_result=dict(base)) is True

        # An outcome the evidence does not derive.
        tampered = dict(base, outcome="NO_PAYOUT")
        assert vm.run_validator(leader_result=tampered) is False

        # An earliest epoch the timestamps do not support.
        tampered = dict(base, earliest_epoch=EARLIEST - 86400)
        assert vm.run_validator(leader_result=tampered) is False

        # A different package dressed up as this release.
        tampered = dict(base, pypi_name="urllib3")
        assert vm.run_validator(leader_result=tampered) is False

        # Sources other than the two contract-built URLs.
        tampered = dict(base, sources=[URL_PYPI, "https://example.org/release.json"])
        assert vm.run_validator(leader_result=tampered) is False

        # Not found, but claiming a payout.
        tampered = dict(
            base, found=0, sources_loaded=0, earliest_epoch=0,
            deps_epoch=0, outcome="PAID",
        )
        assert vm.run_validator(leader_result=tampered) is False


# -- cancel_bounty ---------------------------------------------------------


def test_cancel_bounty_before_window():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(
            contract, vm, sponsor, beneficiary,
            window_start=FUTURE_WINDOW, deadline=FUTURE_DEADLINE,
        )

        vm.sender = sponsor
        result = contract.cancel_bounty(1)

        assert result["status"] == "CANCELLED"
        assert result["refunded"] == 5 * ONE_GEN
        bounty = contract.get_bounty(1)
        assert bounty["status"] == "CANCELLED"
        assert bounty["locked"] == 0
        assert bounty["reward_amount"] == 5 * ONE_GEN


def test_cancel_bounty_after_window_starts_reverts():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)

        # Warp is inside the window: the release may already be out.
        vm.sender = sponsor
        with vm.expect_revert(
            "[EXPECTED] bounty cannot be cancelled once the window has started"
        ):
            contract.cancel_bounty(1)

        # Exactly at window_start is already too late.
        vm.warp("2024-05-01T00:00:00Z")
        with vm.expect_revert(
            "[EXPECTED] bounty cannot be cancelled once the window has started"
        ):
            contract.cancel_bounty(1)
        assert contract.get_bounty(1)["status"] == "OPEN"
        assert contract.get_bounty(1)["locked"] == 5 * ONE_GEN


def test_cancel_bounty_after_observation_reverts():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        # Window still in the future, but an attestation has already
        # recorded that the version does not exist yet.
        _create_bounty(
            contract, vm, sponsor, beneficiary, version="9.9.9",
            window_start=FUTURE_WINDOW, deadline=FUTURE_DEADLINE,
        )
        _mock_not_found(vm)
        result = contract.attest_bounty(1)
        assert result["outcome"] == "OBSERVED"
        assert result["attempts"] == 1

        vm.sender = sponsor
        with vm.expect_revert("[EXPECTED] bounty cannot be cancelled after an attestation"):
            contract.cancel_bounty(1)
        assert contract.get_bounty(1)["status"] == "OPEN"


def test_cancel_bounty_only_by_sponsor():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(
            contract, vm, sponsor, beneficiary,
            window_start=FUTURE_WINDOW, deadline=FUTURE_DEADLINE,
        )

        vm.sender = stranger
        with vm.expect_revert("[EXPECTED] only the sponsor can cancel a bounty"):
            contract.cancel_bounty(1)
        vm.sender = beneficiary
        with vm.expect_revert("[EXPECTED] only the sponsor can cancel a bounty"):
            contract.cancel_bounty(1)
        assert contract.get_bounty(1)["status"] == "OPEN"


def test_cancel_bounty_twice_and_unknown_reverts():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(
            contract, vm, sponsor, beneficiary,
            window_start=FUTURE_WINDOW, deadline=FUTURE_DEADLINE,
        )

        vm.sender = sponsor
        contract.cancel_bounty(1)
        with vm.expect_revert("[EXPECTED] bounty is not open"):
            contract.cancel_bounty(1)
        with vm.expect_revert("[EXPECTED] bounty does not exist"):
            contract.cancel_bounty(999)


# -- expire_bounty ---------------------------------------------------------


def test_expire_open_bounty_after_30_days():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        # Deadline 2024-06-30 + 30 days exactly.
        vm.warp("2024-07-30T00:00:00Z")

        vm.sender = stranger
        result = contract.expire_bounty(1)

        assert result["status"] == "EXPIRED"
        assert result["refunded"] == 5 * ONE_GEN
        bounty = contract.get_bounty(1)
        assert bounty["status"] == "EXPIRED"
        assert bounty["locked"] == 0


def test_expire_open_bounty_too_early_reverts():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        # Deadline + 29 days: one day short. The claim window is
        # still open even though the grace has run out.
        vm.warp("2024-07-29T00:00:00Z")

        vm.sender = stranger
        with vm.expect_revert("[EXPECTED] bounty cannot expire yet"):
            contract.expire_bounty(1)
        assert contract.get_bounty(1)["status"] == "OPEN"
        assert contract.get_bounty(1)["locked"] == 5 * ONE_GEN


def test_expire_paid_or_cancelled_bounty_reverts():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        _create_bounty(
            contract, vm, sponsor, beneficiary,
            window_start=FUTURE_WINDOW, deadline=FUTURE_DEADLINE,
        )
        _mock_attest(vm, _answer())
        contract.attest_bounty(1)
        assert contract.get_bounty(1)["status"] == "PAID"

        vm.sender = sponsor
        contract.cancel_bounty(2)
        assert contract.get_bounty(2)["status"] == "CANCELLED"

        vm.warp("2027-04-01T00:00:00Z")
        vm.sender = stranger
        with vm.expect_revert("[EXPECTED] bounty cannot expire in its current status"):
            contract.expire_bounty(1)
        with vm.expect_revert("[EXPECTED] bounty cannot expire in its current status"):
            contract.expire_bounty(2)
        with vm.expect_revert("[EXPECTED] bounty does not exist"):
            contract.expire_bounty(999)


# -- independence and views ------------------------------------------------


def test_two_bounties_same_release_both_pay():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        other_beneficiary = create_address("other-beneficiary")
        _create_bounty(contract, vm, sponsor, beneficiary, reward_gen=5)
        _create_bounty(contract, vm, stranger, other_beneficiary, reward_gen=3)

        _mock_attest(vm, _answer())
        result = contract.attest_bounty(1)
        assert result["outcome"] == "PAID"

        # The first payout does not touch the second bounty on the
        # same package and version.
        assert contract.get_bounty(2)["status"] == "OPEN"
        assert contract.get_bounty(2)["locked"] == 3 * ONE_GEN

        _mock_attest(vm, _answer())
        result = contract.attest_bounty(2)
        assert result["outcome"] == "PAID"
        assert contract.get_bounty(2)["locked"] == 0

        stats = contract.stats()
        assert stats["paid"] == 2
        assert stats["total_paid"] == 8 * ONE_GEN


def test_views_and_stats():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)
        _create_bounty(contract, vm, sponsor, beneficiary)
        _create_bounty(contract, vm, sponsor, beneficiary, version="9.9.9", reward_gen=3)
        _create_bounty(
            contract, vm, sponsor, beneficiary,
            window_start=FUTURE_WINDOW, deadline=FUTURE_DEADLINE,
        )
        _create_bounty(
            contract, vm, sponsor, beneficiary,
            window_start=FUTURE_WINDOW, deadline=FUTURE_DEADLINE,
        )

        _mock_attest(vm, _answer())
        contract.attest_bounty(1)
        vm.warp("2024-07-08T00:00:00Z")
        _mock_not_found(vm)
        contract.attest_bounty(2)
        vm.sender = sponsor
        contract.cancel_bounty(3)

        bounties = contract.list_bounties()["bounties"]
        assert len(bounties) == 4
        assert [b["bounty_id"] for b in bounties] == [1, 2, 3, 4]
        assert bounties[0]["status"] == "PAID"
        assert bounties[1]["status"] == "NO_PAYOUT"
        assert bounties[2]["status"] == "CANCELLED"
        assert bounties[3]["status"] == "OPEN"
        assert bounties[1]["reward_amount"] == 3 * ONE_GEN
        assert bounties[1]["locked"] == 3 * ONE_GEN

        stats = contract.stats()
        assert stats["bounties"] == 4
        assert stats["open"] == 1
        assert stats["paid"] == 1
        assert stats["no_payout"] == 1
        assert stats["cancelled"] == 1
        assert stats["expired"] == 0
        assert stats["total_paid"] == 5 * ONE_GEN

        with vm.expect_revert("[EXPECTED] bounty does not exist"):
            contract.get_bounty(999)


def test_stats_empty_contract():
    vm = _setup()
    with vm.activate():
        contract, sponsor, beneficiary, stranger = _deploy(vm)

        stats = contract.stats()
        assert stats == {
            "bounties": 0,
            "open": 0,
            "paid": 0,
            "no_payout": 0,
            "cancelled": 0,
            "expired": 0,
            "total_paid": 0,
        }
        assert contract.list_bounties() == {"bounties": []}
