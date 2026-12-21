# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }

"""PackageReleaseBounty — a bounty on a PyPI release shipping on time.

A sponsor locks a reward in whole GEN on one exact PyPI release: a
package name, an exact version string, and a window
[window_start, deadline] in unix seconds. The beneficiary is fixed
at creation — typically the maintainer or the team that promised the
release. The bounty pays when the release's earliest non-yanked
file was uploaded inside the window. Anyone may run the
attestation; the caller decides nothing and supplies no evidence.

The caller never supplies a data source. Both source URLs are built
by the contract itself from the stored package name and version, so
nobody can point the attestation at a different package, a
different version, or a page they control:

- PyPI (primary): https://pypi.org/pypi/<package>/<version>/json
- deps.dev (secondary):
  https://api.deps.dev/v3/systems/pypi/packages/<package>/versions/<version>

Why consensus: whether a release shipped, when its first file
landed, and whether that file was later yanked are facts published
by both services, but the two indexes update at different speeds
and one model call can misread a timestamp. The sponsor wants the
release to look late or yanked, the beneficiary wants it to look
on time, so neither side's word can settle it. The leader and each
validator independently fetch the same two contract-built URLs and
transcribe only what is printed: the package name and version from
each source, every file's upload_time_iso_8601 and yanked flag in
order, and deps.dev's publishedAt. Deterministic code then checks
the identities against the bounty, parses the timestamps, finds
the earliest non-yanked upload, cross-checks the two sources
against each other, and derives the payout outcome. The round only
finalizes when both sides agree exactly on whether the release was
found, the earliest eligible upload epoch, the deps.dev epoch, how
many sources loaded, and the outcome itself — consensus is bound
to the payout decision, not just to the readings behind it.

Absence is handled carefully. If both sources answer 404, the
release is simply not there yet: that is an observation, not a
failure. If exactly one answers 404, the indexes disagree — one
has not caught up — so the round fails closed as transient and
the bounty stays OPEN for a retry. In particular the secondary
source alone can never trigger a payout: PyPI, the primary, must
load before any money moves. A release with more than 8 files
also fails closed rather than being judged on a truncated file
list, because the earliest upload might be the one that was cut.

Settlement is deterministic. An earliest non-yanked upload inside
the window pays the locked reward to the beneficiary immediately,
whenever the attestation runs while the bounty is OPEN — the
upload timestamp proves the release shipped on time even if nobody
attests until after the deadline. Anything else (not found, every
file yanked, earliest upload outside the window) is only an
observation until 7 days past the deadline, while the indexes
settle; the bounty stays OPEN and can be attested again. From
deadline + 7 days such a result settles the bounty as NO_PAYOUT
with the funds still locked. Past windows are allowed at creation,
which is what makes a known historical release usable as a worked
example.

The sponsor can cancel only before the window starts and only
while no attestation has recorded an observation, so the bounty
cannot be pulled once the release window is under way or evidence
exists. Funds are never locked forever: a NO_PAYOUT bounty can be
expired at any time, and an OPEN bounty from deadline + 30 days,
returning the locked reward to the sponsor. That 30-day mark also
closes the claim window for a release that shipped on time but
nobody attested.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timezone

from genlayer import *


# Error prefixes. Failures are raised as gl.vm.UserError with one of
# these so the leader and the validators can tell deterministic
# failures apart from transient ones: [EXPECTED] and [EXTERNAL] must
# match exactly, [TRANSIENT] only has to be transient on both sides,
# and [LLM_ERROR] never agrees, so a bad model answer rotates the
# leader instead of locking bad state in.
ERR_EXPECTED = "[EXPECTED]"
ERR_EXTERNAL = "[EXTERNAL]"
ERR_TRANSIENT = "[TRANSIENT]"
ERR_LLM = "[LLM_ERROR]"

ONE_GEN = u256(10**18)

# Largest whole-GEN reward that still fits in u256 atto GEN.
MAX_REWARD_GEN = (2**256 - 1) // 10**18

# Package names are stored PEP 503-normalized: lowercase, with every
# run of "-", "_" or "." collapsed to a single "-". After that the
# name is 2..64 characters of a-z, 0-9 and "-", starting and ending
# with a letter or digit — the shape PyPI itself accepts, and safe
# to drop into a URL path without escaping.
MIN_PACKAGE_LEN = 2
MAX_PACKAGE_LEN = 64
# Versions are exact strings as published: 1..32 characters of
# letters, digits and ".!+_-", starting with a digit. That covers
# PEP 440 releases including epochs ("1!2.0"), pre/post/dev builds
# and local versions, and is likewise URL-safe as-is.
MIN_VERSION_LEN = 1
MAX_VERSION_LEN = 32
VERSION_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.!+_-"
# The release window may span at most two years.
MAX_WINDOW_SECONDS = u256(63072000)

# A release with more files than this is not judged at all: the
# evidence must be complete, because the earliest upload decides
# the payout and a truncated list could hide it.
MAX_FILES = 8
# deps.dev's publishedAt and PyPI's earliest upload (yanked files
# included — deps.dev records when the version first appeared) must
# land within a day of each other, or the sources are describing
# different events and the round retries instead of settling.
MAX_SOURCE_SKEW_SECONDS = 86400

# An ineligible result settles as NO_PAYOUT only once this long has
# passed since the deadline: 7 days, while the two indexes settle.
FINALIZE_WAIT_SECONDS = u256(604800)
# From deadline + 30 days an OPEN bounty can be expired and the
# locked reward returned to the sponsor. A NO_PAYOUT bounty can be
# expired at any time.
EXPIRE_WAIT_SECONDS = u256(2592000)

# Both bound sources must load before a release can pay: the
# secondary alone never settles anything.
SOURCES_REQUIRED = 2

# Bounded extraction (see _extract_pypi / _extract_deps): the judge
# cuts slices around the fields that matter instead of reading the
# page head, and caps the excerpt length, so the prompt stays
# bounded whatever else the response carries.
PYPI_SLICE_LEAD_CHARS = 120
PYPI_SLICE_TAIL_CHARS = 520
DEPS_WHOLE_BODY_MAX_CHARS = 3000
MAX_EXCERPT_CHARS = 6000

BOUNTY_OPEN = "OPEN"
BOUNTY_PAID = "PAID"
BOUNTY_NO_PAYOUT = "NO_PAYOUT"
BOUNTY_CANCELLED = "CANCELLED"
BOUNTY_EXPIRED = "EXPIRED"

OUTCOME_PAID = "PAID"
OUTCOME_NO_PAYOUT = "NO_PAYOUT"
OUTCOME_OBSERVED = "OBSERVED"


@allow_storage
@dataclass
class Bounty:
    """One release bounty: who funds it, who is paid, what is locked."""

    bounty_id: u256
    sponsor: Address
    beneficiary: Address
    # PEP 503-normalized package name, exactly as used in the URLs.
    package_name: str
    # Exact version string, as published.
    version: str
    # Release window in unix seconds, both ends inclusive.
    window_start: u256
    deadline: u256
    # Original reward in atto GEN; never changes after creation.
    reward_amount: u256
    # GEN still locked in this bounty: the reward while OPEN or
    # NO_PAYOUT, 0 once it has been paid out, refunded, or expired.
    locked: u256
    status: str
    # Latest attestation record, empty / 0 until the first attempt.
    # found is 1 when the last round saw the release on both
    # sources, 0 when both answered 404. earliest_upload is the
    # earliest non-yanked upload epoch (0 when not found, or when
    # every file is yanked); deps_published is deps.dev's
    # publishedAt epoch (0 when not found).
    found: u256
    earliest_upload: u256
    deps_published: u256
    last_outcome: str
    # 1 once at least one attestation attempt has recorded a result.
    has_observation: u256
    attempts: u256
    last_attempt_at: u256
    # The two contract-built source URLs, joined with "\n".
    sources: str
    created_at: u256
    # Settlement time (PAID or NO_PAYOUT); 0 while still OPEN.
    attested_at: u256
    attested_by: Address


def _fail(prefix: str, detail: str) -> None:
    raise gl.vm.UserError(prefix + " " + detail)


def _now_seconds() -> u256:
    """Current transaction time as unix seconds.

    The GenVM wires the standard library clock to the transaction
    datetime, so every validator observes the same value.
    """
    return u256(int(datetime.now(timezone.utc).timestamp()))


def _as_u256(value, label: str) -> u256:
    """Coerce one numeric argument to u256.

    Studio's write form serializes numbers as JSON strings, and the
    pinned py-genlayer's u256() is a pass-through (typing.NewType),
    so it does not convert them: u256("2000000000000000000") is
    still the string, and the first arithmetic on it crashes with
    TypeError: unsupported operand type(s) for +: 'int' and 'str'.
    int() normalizes both forms (a no-op on values that are already
    ints). A string that is not a whole number raises a clean
    [EXPECTED] revert here instead of letting a bare ValueError
    escape the contract.
    """
    try:
        return u256(int(value))
    except (TypeError, ValueError):
        raise gl.vm.UserError("[EXPECTED] " + label + " must be a whole number")


def _as_address(value, label: str) -> Address:
    """Coerce one address argument to a real Address object.

    Same class of problem as _as_u256: Studio's write form does not
    send an Address-typed argument through the native calldata
    address encoding, so the hex string typed into the form arrives
    in the method as a plain int, not an Address. The zero-address
    check does not catch that (an int never equals an Address), and
    the first storage write of the value then crashes in
    AddrDesc.set with AttributeError: 'int' object has no attribute
    'as_bytes'.

    An int is read as the standard big-endian hex-to-int value (the
    same number Python's int("0x...", 16) and JS BigInt produce),
    so int.to_bytes(20, "big") restores the address bytes. Note the
    SDK's Address.as_int is little-endian and is NOT used here: it
    is an internal quirk, while every wire convention (hex strings,
    the ABI codec, EVM uint160) is big-endian.

    A value that is not an address at all (wrong length, negative
    int, int past 2**160, garbage string) fails here as a clean
    [EXPECTED] revert instead of a bare exception escaping the
    contract. bool is rejected explicitly: it is an int subclass,
    and True/False must never silently become addresses 1 and 0.
    """
    if isinstance(value, Address):
        return value
    if isinstance(value, bool):
        raise gl.vm.UserError("[EXPECTED] " + label + " is not a valid address")
    if isinstance(value, int):
        if value < 0 or value >= (1 << (Address.SIZE * 8)):
            raise gl.vm.UserError("[EXPECTED] " + label + " is not a valid address")
        return Address(value.to_bytes(Address.SIZE, "big"))
    try:
        return Address(value)
    except Exception:
        raise gl.vm.UserError("[EXPECTED] " + label + " is not a valid address")


def _error_text(exc) -> str:
    """Read the message out of a UserError / Result, across the
    runner versions that name the payload `.data` or `.message`."""
    for attr in ("data", "message"):
        value = getattr(exc, attr, None)
        if value is not None:
            return str(value)
    return str(exc)


def _leader_error_is_agreeable(leaders_res, judge) -> bool:
    """Decide whether to agree with a leader that failed.
    Deterministic failures (a bad argument, a 4xx) must match
    exactly. A transient failure only has to be transient on both
    sides. An LLM failure always disagrees, so consensus rotates
    rather than locking bad state."""
    leader_msg = _error_text(leaders_res)
    try:
        judge()
    except gl.vm.UserError as exc:
        validator_msg = _error_text(exc)
        if validator_msg.startswith(ERR_EXPECTED) or validator_msg.startswith(ERR_EXTERNAL):
            return validator_msg == leader_msg
        if validator_msg.startswith(ERR_TRANSIENT) and leader_msg.startswith(ERR_TRANSIENT):
            return True
        return False
    except Exception:
        return False
    # The leader failed where this validator succeeded: disagree.
    return False


# --------------------------------------------------------------------------
# Package / version identity. The stored forms are the only ones that
# ever reach a URL, and transcribed names are compared in the same
# normalized form, so "Requests", "requests" and "REQUESTS" are one
# package while a different package never matches.
# --------------------------------------------------------------------------
def _normalize_package_name(raw) -> str:
    """PEP 503-normalize a package name, or "" if it is not a string.

    Lowercase, and every run of "-", "_" or "." becomes one "-":
    "zope.interface" and "Zope_Interface" both become
    "zope-interface". Validity is checked separately, on the
    normalized form.
    """
    if not isinstance(raw, str):
        return ""
    out = []
    for ch in raw.strip().lower():
        if ch in "-_.":
            # A run of separators collapses to one "-", including a
            # run at either end — ".requests" normalizes to
            # "-requests", which the validity check then rejects.
            if len(out) == 0 or out[len(out) - 1] != "-":
                out.append("-")
            continue
        out.append(ch)
    return "".join(out)


def _is_valid_package_name(normalized: str) -> bool:
    if len(normalized) < MIN_PACKAGE_LEN or len(normalized) > MAX_PACKAGE_LEN:
        return False
    for ch in normalized:
        if not (("a" <= ch <= "z") or ("0" <= ch <= "9") or ch == "-"):
            return False
    first = normalized[0]
    last = normalized[len(normalized) - 1]
    return (("a" <= first <= "z") or ("0" <= first <= "9")) and (
        ("a" <= last <= "z") or ("0" <= last <= "9")
    )


def _is_valid_version(version) -> bool:
    if not isinstance(version, str):
        return False
    if len(version) < MIN_VERSION_LEN or len(version) > MAX_VERSION_LEN:
        return False
    if not ("0" <= version[0] <= "9"):
        return False
    for ch in version:
        if ch not in VERSION_CHARS:
            return False
    return True


# --------------------------------------------------------------------------
# Contract-built source URLs. The caller passes no URL anywhere: both
# URLs are pure functions of the stored package name and version, so
# leader and validator fetch byte-identical addresses and nobody can
# steer the attestation to a different release.
# --------------------------------------------------------------------------
def _source_urls(package_name: str, version: str) -> list:
    """The two bound source URLs for one bounty, in fixed order:
    PyPI (primary) first, deps.dev (secondary) second."""
    pypi = "https://pypi.org/pypi/" + package_name + "/" + version + "/json"
    deps = (
        "https://api.deps.dev/v3/systems/pypi/packages/"
        + package_name
        + "/versions/"
        + version
    )
    return [pypi, deps]


# --------------------------------------------------------------------------
# Timestamp parsing. The model copies ISO 8601 strings exactly as
# printed ("2024-05-29T15:37:47.027275Z"); all calendar arithmetic
# happens here, in deterministic integer code.
# --------------------------------------------------------------------------
def _days_from_civil(year: int, month: int, day: int) -> int:
    """(year, month, day) -> days since 1970-01-01, proleptic
    Gregorian. Howard Hinnant's days-from-civil algorithm in plain
    integer arithmetic."""
    y = year
    if month <= 2:
        y = y - 1
    if y >= 0:
        era = y // 400
    else:
        era = (y - 399) // 400
    yoe = y - era * 400
    if month > 2:
        mp = month - 3
    else:
        mp = month + 9
    doy = (153 * mp + 2) // 5 + day - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


def _is_leap_year(year: int) -> bool:
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def _parse_iso8601_z(raw):
    """Parse one transcribed UTC timestamp into unix seconds.

    Accepts exactly "YYYY-MM-DDTHH:MM:SS" with an optional
    fractional part, ending in "Z" — the shape both sources print.
    The fraction is dropped (floor to the whole second). Anything
    else — offsets, missing separators, out-of-range fields, a day
    that does not exist in its month — returns None; the caller
    decides whether that is a bad transcription.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    # Shortest accepted form: 2024-05-29T15:37:47Z (20 chars).
    if len(text) < 20:
        return None
    if text[4] != "-" or text[7] != "-" or text[10] != "T":
        return None
    if text[13] != ":" or text[16] != ":":
        return None
    if text[len(text) - 1] != "Z":
        return None
    if len(text) > 20:
        # Only ".<digits>" may sit between the seconds and the Z.
        if text[19] != ".":
            return None
        for ch in text[20 : len(text) - 1]:
            if ch < "0" or ch > "9":
                return None
        if len(text) == 21:
            return None
    fields = []
    for start, width in ((0, 4), (5, 2), (8, 2), (11, 2), (14, 2), (17, 2)):
        piece = text[start : start + width]
        for ch in piece:
            if ch < "0" or ch > "9":
                return None
        fields.append(int(piece))
    year, month, day, hour, minute, second = fields
    if year < 1970 or year > 9999:
        return None
    if month < 1 or month > 12:
        return None
    month_days = [31, 29 if _is_leap_year(year) else 28, 31, 30, 31, 30,
                  31, 31, 30, 31, 30, 31]
    if day < 1 or day > month_days[month - 1]:
        return None
    if hour > 23 or minute > 59 or second > 59:
        return None
    days = _days_from_civil(year, month, day)
    return days * 86400 + hour * 3600 + minute * 60 + second


def _derive_outcome(found: bool, earliest_epoch: int, window_start: int,
                    deadline: int, now: int) -> str:
    """The payout decision, from agreed facts only.

    PAID when the earliest non-yanked upload (earliest_epoch > 0)
    landed inside [window_start, deadline] — whenever the
    attestation runs while the bounty is OPEN, because the upload
    timestamp is the proof. NO_PAYOUT when the release is not
    eligible and the 7-day grace past the deadline has run out.
    OBSERVED otherwise: record it, stay OPEN, retry later.
    """
    if found and earliest_epoch > 0 and window_start <= earliest_epoch <= deadline:
        return OUTCOME_PAID
    if now > deadline + int(FINALIZE_WAIT_SECONDS):
        return OUTCOME_NO_PAYOUT
    return OUTCOME_OBSERVED


def _count_occurrences(text: str, anchor: str) -> int:
    count = 0
    start = 0
    while True:
        pos = text.find(anchor, start)
        if pos == -1:
            return count
        count = count + 1
        start = pos + len(anchor)


def _count_file_yanked_flags(text: str) -> int:
    """Count yanked flags inside the PyPI document's urls array only.

    The info block carries its own release-level "yanked" field next
    to the version, so counting every "yanked": in the document
    overcounts by one against the file list. Only the flags between
    the "urls": array and the following "vulnerabilities": block are
    per-file flags. Returns -1 when there is no urls array.
    """
    start = text.find('"urls":')
    if start == -1:
        return -1
    end = text.find('"vulnerabilities":', start)
    segment = text[start:] if end == -1 else text[start:end]
    return _count_occurrences(segment, '"yanked":')


def _slice_around(text: str, pos: int, lead: int, tail: int) -> str:
    begin = pos - lead
    if begin < 0:
        begin = 0
    return text[begin : pos + tail]


def _extract_pypi(text: str) -> str:
    """Cut bounded slices out of the PyPI release document.

    A release document carries digests, download counts and long
    file URLs around the few fields that matter. The excerpt keeps
    the first "name": and first "version": occurrences (the info
    block's identity) plus one slice around every
    upload_time_iso_8601, wide enough to include that file's
    yanked flag, which PyPI prints after the upload time. The
    extraction is a pure function of the page text, so leader and
    validator cut the identical excerpt. "" means the document is
    not the one the contract asked for, and the caller fails closed
    instead of letting the model guess.
    """
    name_pos = text.find('"name":')
    version_pos = text.find('"version":')
    if name_pos == -1 or version_pos == -1:
        return ""
    slices = [
        _slice_around(text, name_pos, 20, 160),
        _slice_around(text, version_pos, 20, 160),
    ]
    start = 0
    while True:
        pos = text.find("upload_time_iso_8601", start)
        if pos == -1:
            break
        slices.append(_slice_around(text, pos, PYPI_SLICE_LEAD_CHARS, PYPI_SLICE_TAIL_CHARS))
        start = pos + len("upload_time_iso_8601")
    if len(slices) == 2:
        return ""
    return "\n---\n".join(slices)[:MAX_EXCERPT_CHARS]


def _extract_deps(text: str) -> str:
    """Excerpt of the deps.dev version document.

    The document is small, so the whole body is the excerpt when it
    fits; a larger body is cut to slices around versionKey (the
    identity) and publishedAt. "" when neither anchor is present.
    """
    if text.find("publishedAt") == -1 or text.find("versionKey") == -1:
        return ""
    if len(text) <= DEPS_WHOLE_BODY_MAX_CHARS:
        return text
    slices = [
        _slice_around(text, text.find("versionKey"), 20, 400),
        _slice_around(text, text.find("publishedAt"), 60, 200),
    ]
    return "\n---\n".join(slices)[:MAX_EXCERPT_CHARS]


def _validate_transcription(answer, package_name: str, version: str,
                            expected_files: int) -> tuple:
    """Check the model's transcription against the bounty; return
    (pypi_name, pypi_version, upload_times, yanked, deps_name,
    deps_version, deps_published_at, earliest_epoch, deps_epoch).

    The model only copies what is printed. Everything else is
    derived here: the transcribed identities must match the stored
    package (PEP 503-normalized) and exact version on both sources,
    the file lists must be complete (one entry per file the PyPI
    document actually lists, at most MAX_FILES), every timestamp
    must parse, and deps.dev's publishedAt must sit within a day of
    PyPI's earliest upload. A shape or identity problem is an
    [LLM_ERROR] — a model that cannot copy the release it was shown
    is not one whose reading can settle a payout. Sources that
    disagree on when the release appeared are [TRANSIENT]: the
    indexes may still be catching up with each other.
    """
    if not isinstance(answer, dict):
        _fail(ERR_LLM, "model answer was not a JSON object")
    pypi_name = answer.get("pypi_name")
    pypi_version = answer.get("pypi_version")
    upload_times = answer.get("upload_times")
    yanked = answer.get("yanked")
    deps_name = answer.get("deps_name")
    deps_version = answer.get("deps_version")
    deps_published_at = answer.get("deps_published_at")
    for value in (pypi_name, pypi_version, deps_name, deps_version, deps_published_at):
        if not isinstance(value, str) or len(value.strip()) == 0:
            _fail(ERR_LLM, "model answer must carry names, versions and publishedAt as strings")
    if not isinstance(upload_times, list) or not isinstance(yanked, list):
        _fail(ERR_LLM, "model answer must carry upload_times and yanked as lists")
    if len(upload_times) != len(yanked):
        _fail(ERR_LLM, "upload_times and yanked must have the same length")
    if len(upload_times) < 1 or len(upload_times) > MAX_FILES:
        _fail(ERR_LLM, "file list length is outside 1.." + str(MAX_FILES))
    if len(upload_times) != expected_files:
        _fail(ERR_LLM, "transcribed file list does not cover every file in the PyPI document")
    for item in upload_times:
        if not isinstance(item, str):
            _fail(ERR_LLM, "upload_times must be timestamp strings")
    for item in yanked:
        if not isinstance(item, bool):
            _fail(ERR_LLM, "yanked must be booleans")
    if _normalize_package_name(pypi_name) != package_name:
        _fail(ERR_LLM, "PyPI document is for a different package")
    if _normalize_package_name(deps_name) != package_name:
        _fail(ERR_LLM, "deps.dev document is for a different package")
    if pypi_version.strip() != version:
        _fail(ERR_LLM, "PyPI document is for a different version")
    if deps_version.strip() != version:
        _fail(ERR_LLM, "deps.dev document is for a different version")
    epochs = []
    for item in upload_times:
        epoch = _parse_iso8601_z(item)
        if epoch is None:
            _fail(ERR_LLM, "an upload_time_iso_8601 value is not a UTC timestamp")
        epochs.append(epoch)
    deps_epoch = _parse_iso8601_z(deps_published_at)
    if deps_epoch is None:
        _fail(ERR_LLM, "publishedAt is not a UTC timestamp")
    earliest_overall = epochs[0]
    for epoch in epochs:
        if epoch < earliest_overall:
            earliest_overall = epoch
    skew = deps_epoch - earliest_overall
    if skew < 0:
        skew = -skew
    if skew > MAX_SOURCE_SKEW_SECONDS:
        _fail(ERR_TRANSIENT, "PyPI and deps.dev disagree on when the release appeared")
    earliest_epoch = 0
    for index in range(len(epochs)):
        if not yanked[index]:
            if earliest_epoch == 0 or epochs[index] < earliest_epoch:
                earliest_epoch = epochs[index]
    return (
        pypi_name.strip(),
        pypi_version.strip(),
        upload_times,
        yanked,
        deps_name.strip(),
        deps_version.strip(),
        deps_published_at.strip(),
        earliest_epoch,
        deps_epoch,
    )


def _verify_bounty_result(result: dict, package_name: str, version: str,
                          window_start: int, deadline: int, now: int) -> bool:
    """Verify a complete bounty result before anyone trusts it.

    The result a consensus round stores must stand on its own: the
    sources are exactly the two contract-built URLs; a found result
    loaded both sources and its transcription checks out end to end
    (identities match the bounty, file lists complete and in range,
    timestamps parse, earliest non-yanked upload and deps.dev epoch
    are exactly what the transcription derives, the sources agree
    within a day); a not-found result loaded neither source and
    claims no timestamps. Either way the outcome must be exactly
    what the agreed facts derive for this window at this time. A
    leader whose outcome its own evidence does not support is not
    agreed with — the stored record must check out, not rest on the
    leader's word.
    """
    if not isinstance(result, dict):
        return False
    if result.get("sources") != _source_urls(package_name, version):
        return False
    loaded = result.get("sources_loaded")
    found = result.get("found")
    earliest_epoch = result.get("earliest_epoch")
    deps_epoch = result.get("deps_epoch")
    outcome = result.get("outcome")
    for value in (loaded, found, earliest_epoch, deps_epoch):
        if not isinstance(value, int) or isinstance(value, bool):
            return False
    if outcome not in (OUTCOME_PAID, OUTCOME_NO_PAYOUT, OUTCOME_OBSERVED):
        return False
    if found == 0:
        if loaded != 0 or earliest_epoch != 0 or deps_epoch != 0:
            return False
        return outcome == _derive_outcome(False, 0, window_start, deadline, now)
    if found != 1:
        return False
    if loaded != SOURCES_REQUIRED:
        return False
    upload_times = result.get("upload_times")
    if not isinstance(upload_times, list):
        return False
    try:
        checked = _validate_transcription(
            {
                "pypi_name": result.get("pypi_name"),
                "pypi_version": result.get("pypi_version"),
                "upload_times": upload_times,
                "yanked": result.get("yanked"),
                "deps_name": result.get("deps_name"),
                "deps_version": result.get("deps_version"),
                "deps_published_at": result.get("deps_published_at"),
            },
            package_name,
            version,
            len(upload_times),
        )
    except Exception:
        return False
    if checked[7] != earliest_epoch or checked[8] != deps_epoch:
        return False
    return outcome == _derive_outcome(True, earliest_epoch, window_start, deadline, now)


def _build_bounty_prompt(excerpts: list) -> str:
    """Build the exact prompt both consensus sides run.

    The prompt is a pure function of the fetched excerpts, so leader
    and validator judge the same question. It identifies each
    source's role and order — first excerpt the primary PyPI
    release document, second the secondary deps.dev version
    document — and asks for transcription only. It never mentions
    the window, the deadline, or the reward, and never asks whether
    the release was on time, because the contract derives the
    payout outcome itself.
    """
    prompt = (
        "You are transcribing a software release record from two "
        "source excerpts. The first excerpt is the primary source: "
        "the PyPI release document for one package version. The "
        "second excerpt is the secondary source: the deps.dev "
        "version document for the same release. Answer with JSON "
        "only, using exactly these keys:\n"
        '- "pypi_name": the package name printed in the PyPI '
        "excerpt (the info name)\n"
        '- "pypi_version": the version printed in the PyPI excerpt\n'
        '- "upload_times": a list with the upload_time_iso_8601 '
        "value of every file in the PyPI excerpt, in the order the "
        "files appear\n"
        '- "yanked": a list with the yanked value (true or false) '
        "of every file in the PyPI excerpt, in the same order as "
        "upload_times\n"
        '- "deps_name": the package name printed in the deps.dev '
        "excerpt (inside versionKey)\n"
        '- "deps_version": the version printed in the deps.dev '
        "excerpt (inside versionKey)\n"
        '- "deps_published_at": the publishedAt value printed in '
        "the deps.dev excerpt\n\n"
        "Rules:\n"
        "- Copy every value exactly as printed. Timestamps stay "
        "character for character, including fractional seconds and "
        "the trailing Z, as JSON strings.\n"
        "- Include every file, even yanked ones, and keep the two "
        "lists the same length and in file order. The yanked list "
        "is per file, from the slices that carry an "
        "upload_time_iso_8601; ignore the release-level yanked "
        "field printed next to the version in the info block.\n"
        "- Do not convert timezones, do not calculate, and do not "
        "judge whether the release was early, late, or eligible "
        "for anything.\n"
        "- Read the values from the excerpts themselves. Do not use "
        "outside knowledge and do not guess a value for another "
        "package or version."
    )
    prompt += "\n\nSources, in order (primary PyPI first, secondary deps.dev second):\n"
    prompt += json.dumps(excerpts)
    return prompt


# --------------------------------------------------------------------------
# Consensus worker (module level: it takes plain values, touches no
# storage, and is shared by leader and validators, so both sides run
# the same code).
# --------------------------------------------------------------------------
def _fetch_source(url: str, name: str) -> tuple:
    """Fetch one bound source; return (status, text).

    A network failure, a 429, or a 5xx is [TRANSIENT] — the index
    may answer on a retry. Any other non-2xx besides 404 is
    [EXTERNAL]: the request itself is wrong for this source, and
    retrying the same URL will not change it. 404 is returned to
    the caller, because what it means depends on the other source.
    """
    try:
        resp = gl.nondet.web.get(url)
    except Exception:
        _fail(ERR_TRANSIENT, name + " is temporarily unavailable")
    status = resp.status
    if status == 429 or status >= 500:
        _fail(ERR_TRANSIENT, name + " is temporarily unavailable")
    if status == 404:
        return (404, "")
    # Any 2xx counts as loaded: a feed that returns 202 with a full
    # body is readable evidence.
    if 200 <= status < 300:
        raw = resp.body
        if raw is None:
            text = ""
        elif isinstance(raw, bytes):
            text = raw.decode("utf-8", "ignore")
        else:
            text = str(raw)
        if len(text) == 0:
            _fail(ERR_TRANSIENT, name + " returned an empty response")
        return (status, text)
    _fail(ERR_EXTERNAL, name + " request failed with status " + str(status))
    return (status, "")


def _judge(package_name: str, version: str, window_start: int,
           deadline: int, now: int) -> dict:
    """Fetch the two bound sources and return the judgement: whether
    the release was found, the earliest non-yanked upload epoch,
    deps.dev's epoch, and the payout outcome derived from them by
    deterministic code. Raises a prefixed gl.vm.UserError on
    failure, and never returns a payout based on one source."""
    urls = _source_urls(package_name, version)
    pypi_status, pypi_text = _fetch_source(urls[0], "PyPI")
    deps_status, deps_text = _fetch_source(urls[1], "deps.dev")
    if pypi_status == 404 and deps_status == 404:
        # Both indexes agree the release is not there. That is an
        # observation, not a failure: no model call is needed to
        # transcribe two absences.
        return {
            "sources": urls,
            "sources_loaded": u256(0),
            "found": u256(0),
            "pypi_name": "",
            "pypi_version": "",
            "upload_times": [],
            "yanked": [],
            "deps_name": "",
            "deps_version": "",
            "deps_published_at": "",
            "earliest_epoch": u256(0),
            "deps_epoch": u256(0),
            "outcome": _derive_outcome(False, 0, window_start, deadline, now),
        }
    if pypi_status == 404 or deps_status == 404:
        # Exactly one index has the release. The other has not
        # caught up yet, so the round fails closed and retries
        # later. The secondary alone never pays, and a primary-only
        # reading is not cross-checked either.
        _fail(ERR_TRANSIENT, "PyPI and deps.dev disagree on whether the release exists")
    file_count = _count_occurrences(pypi_text, "upload_time_iso_8601")
    if file_count > MAX_FILES:
        # The complete file list decides the earliest upload.
        # Judging a truncated list could pay (or refuse) on partial
        # evidence, so a release this wide fails closed instead.
        _fail(ERR_EXTERNAL, "release has more than " + str(MAX_FILES) + " files")
    if file_count == 0:
        _fail(ERR_EXTERNAL, "PyPI response lists no files for the release")
    if _count_file_yanked_flags(pypi_text) != file_count:
        _fail(ERR_EXTERNAL, "PyPI response does not carry a yanked flag per file")
    pypi_excerpt = _extract_pypi(pypi_text)
    if pypi_excerpt == "":
        _fail(ERR_EXTERNAL, "PyPI response has no release identity or files")
    deps_excerpt = _extract_deps(deps_text)
    if deps_excerpt == "":
        _fail(ERR_EXTERNAL, "deps.dev response has no versionKey or publishedAt")
    excerpts = [
        {"source": urls[0], "role": "primary PyPI release document", "text": pypi_excerpt},
        {"source": urls[1], "role": "secondary deps.dev version document", "text": deps_excerpt},
    ]
    prompt = _build_bounty_prompt(excerpts)
    try:
        answer = gl.nondet.exec_prompt(prompt, response_format="json")
    except Exception:
        raise gl.vm.UserError("[LLM_ERROR] release model call failed")
    checked = _validate_transcription(answer, package_name, version, file_count)
    earliest_epoch = checked[7]
    deps_epoch = checked[8]
    return {
        "sources": urls,
        "sources_loaded": u256(SOURCES_REQUIRED),
        "found": u256(1),
        "pypi_name": checked[0],
        "pypi_version": checked[1],
        "upload_times": checked[2],
        "yanked": checked[3],
        "deps_name": checked[4],
        "deps_version": checked[5],
        "deps_published_at": checked[6],
        "earliest_epoch": u256(earliest_epoch),
        "deps_epoch": u256(deps_epoch),
        "outcome": _derive_outcome(True, earliest_epoch, window_start, deadline, now),
    }


def _bounty_to_dict(bounty: Bounty) -> dict:
    return {
        "bounty_id": bounty.bounty_id,
        "sponsor": bounty.sponsor.as_hex,
        "beneficiary": bounty.beneficiary.as_hex,
        "package_name": bounty.package_name,
        "version": bounty.version,
        "window_start": bounty.window_start,
        "deadline": bounty.deadline,
        "reward_amount": bounty.reward_amount,
        "locked": bounty.locked,
        "status": bounty.status,
        "found": bounty.found,
        "earliest_upload": bounty.earliest_upload,
        "deps_published": bounty.deps_published,
        "last_outcome": bounty.last_outcome,
        "has_observation": bounty.has_observation,
        "attempts": bounty.attempts,
        "last_attempt_at": bounty.last_attempt_at,
        "sources": bounty.sources.split("\n") if bounty.sources != "" else [],
        "created_at": bounty.created_at,
        "attested_at": bounty.attested_at,
        "attested_by": bounty.attested_by.as_hex,
    }


class PackageReleaseBounty(gl.Contract):
    """Registry of PyPI release bounties and their consensus
    attestations.

    A bounty pays at most once. While the indexes are still
    settling, an ineligible attestation only records an observation
    and the bounty stays OPEN for a retry; from deadline + 7 days
    it settles as NO_PAYOUT. Each bounty is independent: two
    bounties on the same package and version settle on their own
    windows and pay their own beneficiaries. The attestation record
    is stored in the bounty itself and stays readable as history.
    """

    bounty_counter: u256
    bounty_ids: DynArray[u256]
    bounties: TreeMap[u256, Bounty]

    def __init__(self):
        self.bounty_counter = u256(0)

    def _require_bounty(self, bounty_id: u256) -> Bounty:
        if bounty_id not in self.bounties:
            raise gl.vm.UserError("[EXPECTED] bounty does not exist")
        return self.bounties[bounty_id]

    # -- consensus ------------------------------------------------------
    # One round with gl.vm.run_nondet_unsafe. The leader and each
    # validator re-run _judge against the same two contract-built
    # URLs and must agree exactly on whether the release was found,
    # the earliest non-yanked upload epoch, deps.dev's epoch, how
    # many sources loaded, and the payout outcome derived from
    # them. The epochs and the outcome are derived by deterministic
    # code from the transcribed record on both sides, never copied
    # from model output, and no byte-equality check is used on any
    # LLM output anywhere in this contract. The validator also
    # verifies the leader's complete result before agreeing: the
    # bound sources, identities that match the bounty, timestamps
    # that parse to exactly the claimed epochs, and an outcome the
    # evidence actually derives. The same check runs once more in
    # attest_bounty before the result is stored, so the stored
    # record is verified as a whole.
    def _attest_with_consensus(self, package_name, version, window_start,
                               deadline, now) -> dict:
        def leader_fn() -> dict:
            return _judge(package_name, version, window_start, deadline, now)

        def validator_fn(leaders_res) -> bool:
            if not isinstance(leaders_res, gl.vm.Return):
                return _leader_error_is_agreeable(
                    leaders_res,
                    lambda: _judge(package_name, version, window_start, deadline, now),
                )
            try:
                mine = _judge(package_name, version, window_start, deadline, now)
            except Exception:
                return False
            leader = leaders_res.calldata
            if not isinstance(leader, dict):
                return False
            # The stored result must stand on its own: the bound
            # sources, a transcription that checks out end to end,
            # and an outcome the evidence derives.
            if not _verify_bounty_result(leader, package_name, version,
                                         window_start, deadline, now):
                return False
            # Agreement is exact on the five fields that decide the
            # money: found, earliest eligible upload, deps.dev
            # epoch, sources loaded, and the outcome itself. The
            # transcribed strings may differ in harmless ways (name
            # casing, fractional seconds) as long as they derive
            # the same epochs and the same decision.
            if mine["found"] != leader.get("found"):
                return False
            if mine["earliest_epoch"] != leader.get("earliest_epoch"):
                return False
            if mine["deps_epoch"] != leader.get("deps_epoch"):
                return False
            if mine["sources_loaded"] != leader.get("sources_loaded"):
                return False
            if mine["outcome"] != leader.get("outcome"):
                return False
            return True

        return gl.vm.run_nondet_unsafe(leader_fn, validator_fn)

    # -- public writes --------------------------------------------------
    @gl.public.write.payable
    def create_bounty(
        self,
        package_name: str,
        version: str,
        window_start: u256,
        deadline: u256,
        reward_gen: u256,
        beneficiary: Address,
    ) -> dict:
        """Create a bounty on one exact PyPI release and lock its
        reward in the contract.

        The caller is the sponsor. The package name is stored
        PEP 503-normalized ("Requests" and "zope.interface" become
        "requests" and "zope-interface"); the version is the exact
        string as published. The window is unix seconds, both ends
        inclusive: the bounty pays when the release's earliest
        non-yanked file was uploaded inside it. Past windows are
        allowed, so a known historical release can be attested
        straight away. The reward is in whole GEN and the attached
        value must equal it exactly, so the contract never holds
        unaccounted dust. The beneficiary is fixed here and cannot
        be changed later. Returns the new bounty id."""
        # Coerce numeric arguments up front, before any arithmetic,
        # comparison, or storage (see _as_u256): Studio's write
        # form can deliver them as strings.
        window_start = _as_u256(window_start, "window start")
        deadline = _as_u256(deadline, "deadline")
        reward_gen = _as_u256(reward_gen, "reward")
        # The beneficiary arrives from Studio's form as a plain int,
        # not an Address (see _as_address); normalize before the
        # zero check, or the check silently passes and the Bounty
        # record write crashes.
        beneficiary = _as_address(beneficiary, "beneficiary")
        if beneficiary == Address(bytes(20)):
            raise gl.vm.UserError("[EXPECTED] beneficiary must not be the zero address")
        normalized = _normalize_package_name(package_name)
        if not _is_valid_package_name(normalized):
            raise gl.vm.UserError(
                "[EXPECTED] package name must normalize to 2..64 characters "
                "of a-z, 0-9 and -, starting and ending with a letter or digit"
            )
        if not _is_valid_version(version):
            raise gl.vm.UserError(
                "[EXPECTED] version must be 1..32 characters of letters, "
                "digits and .!+_-, starting with a digit"
            )
        if window_start >= deadline:
            raise gl.vm.UserError("[EXPECTED] window start must be before the deadline")
        if deadline - window_start > MAX_WINDOW_SECONDS:
            raise gl.vm.UserError("[EXPECTED] release window must be at most two years")
        if reward_gen == u256(0):
            raise gl.vm.UserError("[EXPECTED] reward must be greater than zero")
        if reward_gen > MAX_REWARD_GEN:
            raise gl.vm.UserError("[EXPECTED] reward is too large")
        reward_amount = reward_gen * ONE_GEN
        if reward_amount != gl.message.value:
            raise gl.vm.UserError("[EXPECTED] locked value must equal the reward amount")
        self.bounty_counter = self.bounty_counter + u256(1)
        bounty_id = self.bounty_counter
        self.bounties[bounty_id] = Bounty(
            bounty_id=bounty_id,
            sponsor=gl.message.sender_address,
            beneficiary=beneficiary,
            package_name=normalized,
            version=version,
            window_start=window_start,
            deadline=deadline,
            reward_amount=reward_amount,
            locked=reward_amount,
            status=BOUNTY_OPEN,
            found=u256(0),
            earliest_upload=u256(0),
            deps_published=u256(0),
            last_outcome="",
            has_observation=u256(0),
            attempts=u256(0),
            last_attempt_at=u256(0),
            sources="",
            created_at=_now_seconds(),
            attested_at=u256(0),
            attested_by=Address(bytes(20)),
        )
        self.bounty_ids.append(bounty_id)
        return {
            "bounty_id": bounty_id,
            "status": BOUNTY_OPEN,
            "package_name": normalized,
            "version": version,
            "reward_amount": reward_amount,
            "locked": reward_amount,
        }

    @gl.public.write
    def attest_bounty(self, bounty_id: u256) -> dict:
        """Run validator consensus on one bounty and settle or
        record it.

        Anyone may call this: the caller decides nothing, consensus
        does, and the caller supplies no URL — both source URLs are
        built by the contract from the stored package name and
        version (PyPI primary, deps.dev secondary). The bounty must
        be OPEN. The leader and each validator fetch both sources
        and transcribe the release record; the round only finalizes
        when both sides agree exactly on found, the earliest
        non-yanked upload epoch, deps.dev's epoch, how many sources
        loaded, and the payout outcome. Both sources answering 404
        is a not-found observation. Exactly one answering 404, a
        source disagreement, or a release with more than 8 files
        fails the round closed and the bounty stays OPEN, with the
        attempt count unchanged — attempts count successful
        consensus rounds only.

        Settlement is deterministic: an earliest non-yanked upload
        inside the window pays the locked reward to the beneficiary
        at once, whenever the attestation runs while OPEN. Anything
        else records an observation and leaves the bounty OPEN
        while the indexes settle (until deadline + 7 days), so it
        can be retried; from deadline + 7 days it settles the
        bounty as NO_PAYOUT with the funds still locked.
        """
        bounty_id = _as_u256(bounty_id, "bounty id")
        bounty = self._require_bounty(bounty_id)
        if bounty.status != BOUNTY_OPEN:
            raise gl.vm.UserError("[EXPECTED] bounty is not open")
        now = _now_seconds()
        # Storage cannot be read inside a nondet block: copy first,
        # then hand the consensus round plain in-memory values.
        bounty_mem = gl.storage.copy_to_memory(bounty)
        package_name = bounty_mem.package_name
        version = bounty_mem.version
        window_start = int(bounty_mem.window_start)
        deadline = int(bounty_mem.deadline)
        result = self._attest_with_consensus(
            package_name, version, window_start, deadline, int(now)
        )
        # The record that gets stored must verify as a whole, even
        # though consensus already checked it: the bound sources, a
        # transcription that checks out end to end, and an outcome
        # the evidence derives.
        if not _verify_bounty_result(result, package_name, version,
                                     window_start, deadline, int(now)):
            _fail(ERR_EXPECTED, "consensus result failed attestation verification")
        outcome = result["outcome"]
        bounty.found = u256(int(result["found"]))
        bounty.earliest_upload = u256(int(result["earliest_epoch"]))
        bounty.deps_published = u256(int(result["deps_epoch"]))
        bounty.last_outcome = outcome
        bounty.has_observation = u256(1)
        bounty.attempts = bounty.attempts + u256(1)
        bounty.last_attempt_at = now
        bounty.sources = "\n".join(result["sources"])
        bounty.attested_by = gl.message.sender_address
        if outcome == OUTCOME_PAID:
            bounty.status = BOUNTY_PAID
            bounty.locked = u256(0)
            bounty.attested_at = now
        elif outcome == OUTCOME_NO_PAYOUT:
            bounty.status = BOUNTY_NO_PAYOUT
            bounty.attested_at = now
        # OBSERVED leaves the bounty OPEN for a later retry.
        self.bounties[bounty_id] = bounty
        if outcome == OUTCOME_PAID:
            gl.get_contract_at(bounty_mem.beneficiary).emit_transfer(value=bounty_mem.reward_amount)
        return {
            "bounty_id": bounty_id,
            "status": bounty.status,
            "outcome": outcome,
            "found": u256(int(result["found"])),
            "earliest_epoch": u256(int(result["earliest_epoch"])),
            "deps_epoch": u256(int(result["deps_epoch"])),
            "sources_loaded": u256(int(result["sources_loaded"])),
            "attempts": bounty.attempts,
        }

    @gl.public.write
    def cancel_bounty(self, bounty_id: u256) -> dict:
        """Cancel an open bounty before its window and refund the
        locked reward.

        Only the sponsor may call this, only while the bounty is
        OPEN, only before the window starts, and only while no
        attestation has recorded an observation. Once the release
        window is under way — or evidence about the release already
        exists — the sponsor cannot pull the bounty back. The
        locked reward goes back to the sponsor in one transfer.
        """
        bounty_id = _as_u256(bounty_id, "bounty id")
        bounty = self._require_bounty(bounty_id)
        if gl.message.sender_address != bounty.sponsor:
            raise gl.vm.UserError("[EXPECTED] only the sponsor can cancel a bounty")
        if bounty.status != BOUNTY_OPEN:
            raise gl.vm.UserError("[EXPECTED] bounty is not open")
        if bounty.attempts != u256(0):
            raise gl.vm.UserError(
                "[EXPECTED] bounty cannot be cancelled after an attestation"
            )
        if _now_seconds() >= bounty.window_start:
            raise gl.vm.UserError(
                "[EXPECTED] bounty cannot be cancelled once the window has started"
            )
        refund = bounty.locked
        bounty.locked = u256(0)
        bounty.status = BOUNTY_CANCELLED
        self.bounties[bounty_id] = bounty
        if refund > u256(0):
            gl.get_contract_at(bounty.sponsor).emit_transfer(value=refund)
        return {"bounty_id": bounty_id, "status": BOUNTY_CANCELLED, "refunded": refund}

    @gl.public.write
    def expire_bounty(self, bounty_id: u256) -> dict:
        """Expire a NO_PAYOUT or long-open bounty and refund the
        locked reward.

        Anyone may call this. A NO_PAYOUT bounty can expire at any
        time — its outcome is settled, only the refund remains. An
        OPEN bounty can expire from deadline + 30 days, which also
        closes the claim window for a release nobody attested. The
        locked reward goes back to the sponsor in one transfer. A
        PAID bounty cannot expire: its reward is already gone.
        """
        bounty_id = _as_u256(bounty_id, "bounty id")
        bounty = self._require_bounty(bounty_id)
        if bounty.status == BOUNTY_OPEN:
            if _now_seconds() < bounty.deadline + EXPIRE_WAIT_SECONDS:
                raise gl.vm.UserError("[EXPECTED] bounty cannot expire yet")
        elif bounty.status != BOUNTY_NO_PAYOUT:
            raise gl.vm.UserError("[EXPECTED] bounty cannot expire in its current status")
        refund = bounty.locked
        bounty.locked = u256(0)
        bounty.status = BOUNTY_EXPIRED
        self.bounties[bounty_id] = bounty
        if refund > u256(0):
            gl.get_contract_at(bounty.sponsor).emit_transfer(value=refund)
        return {"bounty_id": bounty_id, "status": BOUNTY_EXPIRED, "refunded": refund}

    # -- public views ---------------------------------------------------
    @gl.public.view
    def get_bounty(self, bounty_id: u256) -> dict:
        bounty_id = _as_u256(bounty_id, "bounty id")
        return _bounty_to_dict(self._require_bounty(bounty_id))

    @gl.public.view
    def list_bounties(self) -> dict:
        return {"bounties": [_bounty_to_dict(self.bounties[bid]) for bid in self.bounty_ids]}

    @gl.public.view
    def stats(self) -> dict:
        open_count = u256(0)
        paid = u256(0)
        no_payout = u256(0)
        cancelled = u256(0)
        expired = u256(0)
        total_paid = u256(0)
        for bid in self.bounty_ids:
            bounty = self.bounties[bid]
            if bounty.status == BOUNTY_OPEN:
                open_count = open_count + u256(1)
            if bounty.status == BOUNTY_PAID:
                paid = paid + u256(1)
                total_paid = total_paid + bounty.reward_amount
            if bounty.status == BOUNTY_NO_PAYOUT:
                no_payout = no_payout + u256(1)
            if bounty.status == BOUNTY_CANCELLED:
                cancelled = cancelled + u256(1)
            if bounty.status == BOUNTY_EXPIRED:
                expired = expired + u256(1)
        return {
            "bounties": u256(len(self.bounty_ids)),
            "open": open_count,
            "paid": paid,
            "no_payout": no_payout,
            "cancelled": cancelled,
            "expired": expired,
            "total_paid": total_paid,
        }
