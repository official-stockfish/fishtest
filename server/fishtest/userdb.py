import hashlib
import math
import re
import secrets
import string
import threading
import time
import zlib
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from pymongo import ASCENDING
from valgebra import ValidationError

import fishtest.github_api as gh
from fishtest.constants import API_TOKEN_SCOPES
from fishtest.http.cookie_session import session_matches_password
from fishtest.http.settings import FAILED_LOGIN_BURST, FAILED_LOGIN_REFILL_S
from fishtest.lru_cache import lru_cache
from fishtest.schemas import api_token_schema, user_schema
from fishtest.schemas import tests_repo as tests_repo_schema

DEFAULT_MACHINE_LIMIT = 16


class FailedLogins:
    """Count the failed password checks of each account from each address.

    A bucket per account and client address holds `burst` failures and gets one
    back every `refill_s` seconds. Keying on the address too means no one can
    lock an account's workers out from elsewhere. The counts live in the process,
    so each server instance keeps its own, and only the newest `max_pairs`
    pairs are kept.
    """

    def __init__(
        self,
        burst,
        refill_s,
        *,
        max_pairs=100_000,
        clock=time.monotonic,
    ):
        self._burst = float(burst)
        self._refill_s = refill_s
        self._max_pairs = max_pairs
        self._clock = clock
        self._lock = threading.Lock()
        # (username, address) -> (failures left, time of the last count)
        self._pairs = {}

    def _left(self, pair, now):
        left, last = self._pairs.get(pair, (self._burst, now))
        return min(self._burst, left + (now - last) / self._refill_s)

    def retry_after(self, username, address):
        """Return 0, or the seconds until the pair may try a password again."""
        with self._lock:
            left = self._left((username, address), self._clock())
        return 0.0 if left >= 1 else (1 - left) * self._refill_s

    def record(self, username, address):
        """Count a failure, and report whether it was the last one left."""
        with self._lock:
            now = self._clock()
            pair = (username, address)
            left = self._left(pair, now) - 1
            # Reinserted, so the oldest pair comes first and goes first.
            self._pairs.pop(pair, None)
            self._pairs[pair] = (left, now)
            while len(self._pairs) > self._max_pairs:
                del self._pairs[next(iter(self._pairs))]
        if left < 1:
            print(f"Login throttled: '{username}' from {address}", flush=True)
        return left < 1

    @staticmethod
    def message(retry_after):
        """Name the wait a refused attempt must make, in minutes."""
        return (
            "Too many failed logins from this address. Try again in "
            f"{math.ceil(retry_after / 60)} minutes."
        )

    def clear(self):
        """Forget every count."""
        with self._lock:
            self._pairs.clear()


failed_logins = FailedLogins(FAILED_LOGIN_BURST, FAILED_LOGIN_REFILL_S)

# 43 base62 characters, 256 random bits, then their CRC-32 in 6 base62
# characters. The checksum tells a token from a typo or from junk without a
# database read, and lets a secret scanner match tokens offline.
API_TOKEN_SHAPE = re.compile(r"fst_[0-9A-Za-z]{49}")
_BASE62 = string.digits + string.ascii_uppercase + string.ascii_lowercase
# A token's last use is stored to the hour, so its requests cost no write each.
_API_TOKEN_LAST_USED_STEP = timedelta(hours=1)
_API_TOKEN_RANDOM_LENGTH = 43
_API_TOKEN_CHECKSUM_LENGTH = 6


def _api_token_checksum(random_part):
    number = zlib.crc32(random_part.encode())
    digits = []
    for _ in range(_API_TOKEN_CHECKSUM_LENGTH):
        number, digit = divmod(number, len(_BASE62))
        digits.append(_BASE62[digit])
    return "".join(reversed(digits))


def _new_api_token():
    random_part = "".join(
        secrets.choice(_BASE62) for _ in range(_API_TOKEN_RANDOM_LENGTH)
    )
    return f"fst_{random_part}{_api_token_checksum(random_part)}"


def is_api_token(token):
    """Report whether a string has the shape and the checksum of an API token."""
    if not API_TOKEN_SHAPE.fullmatch(token):
        return False
    random_part = token[4 : 4 + _API_TOKEN_RANDOM_LENGTH]
    return token[-_API_TOKEN_CHECKSUM_LENGTH:] == _api_token_checksum(random_part)


def validate_user(user):
    try:
        user_schema.validate(user)
    except ValidationError as e:
        message = f"The user object does not validate: {str(e)}"
        print(message, flush=True)
        raise ValidationError(message) from None


def _hash_api_token(token):
    # A token is 256 random bits, so it cannot be guessed offline from its hash
    # and a fast hash can serve as the lookup key.
    return hashlib.sha256(token.encode()).hexdigest()


def _is_active(user):
    return not (user is None or user.get("blocked") or user.get("pending"))


def _api_token_scopes(user):
    approver = user is not None and "group:approvers" in user.get("groups", [])
    return tuple(scope for scope in API_TOKEN_SCOPES if approver or scope != "admin")


class ApiTokenGrant(NamedTuple):
    """The user an API token acts for, and what it allows."""

    username: str
    scope: str


class UserDb:
    def __init__(self, db):
        self.db = db
        self.users = self.db["users"]
        self.user_cache = self.db["user_cache"]
        self.api_tokens = self.db["api_tokens"]
        self.top_month = self.db["top_month"]

    def clear_cache(self):
        self.get_pending.cache_clear()
        self.get_blocked.cache_clear()
        self.find_by_username.cache_clear()
        self.get_usernames.cache_clear()

    @lru_cache(
        expiration=120, refresh=False, filter=lambda f, args, kw, val: val is not None
    )
    def find_by_username(self, name):
        return self.users.find_one({"username": name})

    def find_by_email(self, email):
        return self.users.find_one({"email": email})

    def authenticate(self, username, password, address=None):
        """Check a password, or return an error for the user and its code.

        With the client's `address`, an account that failed `FAILED_LOGIN_BURST`
        times from it is refused before the password is compared, so a guess
        past the burst teaches nothing.
        """

        def fail(*, user_message: str, code: str, log_message: str | None = None):
            print(log_message or user_message, flush=True)
            return {"error": user_message, "error_code": code}

        user = self.get_user(username)
        if user is None:
            # Avoid username enumeration: user-facing message is identical to wrong-password.
            return fail(
                user_message="Invalid username or password.",
                code="invalid_credentials",
                log_message=f"Login failed (unknown user): '{username}'",
            )

        if address is not None:
            retry_after = failed_logins.retry_after(username, address)
            if retry_after:
                return {
                    "error": failed_logins.message(retry_after),
                    "error_code": "throttled",
                    "retry_after": math.ceil(retry_after),
                }

        if user.get("password") != password:
            if address is not None:
                failed_logins.record(username, address)
            return fail(
                user_message="Invalid username or password.",
                code="invalid_credentials",
                log_message=f"Login failed (wrong password): '{username}'",
            )

        if user.get("blocked"):
            return fail(
                user_message="Your account is blocked.",
                code="blocked",
                log_message=f"Login rejected (account blocked): '{username}'",
            )

        if user.get("pending"):
            return fail(
                user_message="Your account is pending approval.",
                code="pending",
                log_message=f"Login rejected (pending approval): '{username}'",
            )

        return {"username": username, "authenticated": True}

    def create_api_token(self, username, scope, lifetime_days):
        """Replace the user's token of `scope` and return the new one.

        Only the hash is stored, so this is the only time the token exists. A blocked
        or pending user, or a scope the user may not hold, gets None and no token.
        """
        if not self.is_active_user(username) or scope not in self.api_token_scopes(
            username,
        ):
            return None
        token = _new_api_token()
        now = datetime.now(UTC)
        record = {
            "token_hash": _hash_api_token(token),
            "username": username,
            "scope": scope,
            "created_at": now,
            "expires_at": now + timedelta(days=lifetime_days),
        }
        api_token_schema.validate(record)
        self.api_tokens.replace_one(
            {"username": username, "scope": scope},
            record,
            upsert=True,
        )
        print(f"API token created for user: {username}, scope: {scope}", flush=True)
        return token

    def revoke_api_token(self, username, *, scope=None, revoked_by=None):
        """Remove the user's token of `scope`, or every token of the user.

        Report whether there was one. `revoked_by` names an approver who ends
        another user's tokens.
        """
        query = {"username": username}
        if scope is not None:
            query["scope"] = scope
        # delete_many: without the unique index, concurrent creates can leave two.
        deleted = self.api_tokens.delete_many(query).deleted_count
        if deleted:
            of = f", scope: {scope}" if scope is not None else ""
            by = f", by: {revoked_by}" if revoked_by else ""
            print(f"API token revoked for user: {username}{of}{by}", flush=True)
        return bool(deleted)

    def revoke_presented_api_token(self, token):
        """Delete the token a holder presents, and report whether it existed.

        Whoever finds a leaked token ends it this way, without its owner's login.
        """
        if not is_api_token(token):
            return False
        record = self.api_tokens.find_one_and_delete(
            {"token_hash": _hash_api_token(token)},
        )
        if record is None:
            return False
        print(
            "API token revoked by a holder for user: "
            f"{record['username']}, scope: {record['scope']}",
            flush=True,
        )
        return True

    def get_api_tokens(self, username):
        """Return the user's tokens, each record under its scope."""
        return {
            record["scope"]: record
            for record in self.api_tokens.find({"username": username})
        }

    def _login_state(self, username):
        # The database and not the per-process user cache, so a block or a password
        # change reaches every instance at once. Anonymous requests never get here.
        return self.users.find_one(
            {"username": username},
            {"blocked": 1, "pending": 1, "password": 1, "groups": 1},
        )

    def is_active_user(self, username):
        """Report whether a user exists and is neither blocked nor pending."""
        return _is_active(self._login_state(username))

    def api_token_scopes(self, username):
        """Return the scopes the user may hold a token of: `admin` for an approver."""
        return _api_token_scopes(self._login_state(username))

    def is_current_session(self, session_data, username):
        """Report whether a session belongs to an active user and current password.

        A session without a stamp fails this, so it cannot outlive a password change
        that happened before its next use.
        """
        user = self._login_state(username)
        if user is None or user.get("blocked") or user.get("pending"):
            return False
        return session_matches_password(
            session_data, username, user.get("password", "")
        )

    def api_token_grant(self, token):
        """Return the active user a token acts for and its scope, or None.

        None for a token that is malformed, unknown or expired, whose user is
        blocked or pending, or whose scope the user may no longer hold.
        """
        if not is_api_token(token):
            return None
        record = self.api_tokens.find_one({"token_hash": _hash_api_token(token)})
        now = datetime.now(UTC)
        # The TTL index deletes an expired token within a minute or so.
        if record is None or now >= record["expires_at"]:
            return None
        username = record["username"]
        user = self._login_state(username)
        if not _is_active(user):
            # A block written outside the app leaves the token, and an unblock
            # would bring it back, so it ends here.
            self.revoke_api_token(username)
            return None
        if record["scope"] not in _api_token_scopes(user):
            # An approver's `admin` token ends when the user leaves the group.
            self.revoke_api_token(username, scope=record["scope"])
            return None
        last_used = record.get("last_used_at")
        if last_used is None or now - last_used >= _API_TOKEN_LAST_USED_STEP:
            self.api_tokens.update_one(
                {"_id": record["_id"]},
                {"$set": {"last_used_at": now}},
            )
        return ApiTokenGrant(username, record["scope"])

    def get_users(self):
        return self.users.find(sort=[("_id", ASCENDING)])

    @lru_cache(maxsize=1, expiration=30, refresh=False)
    def get_usernames(self):
        usernames = self.users.distinct("username")
        return sorted(
            [
                username
                for username in usernames
                if isinstance(username, str) and username
            ],
            key=str.lower,
        )

    @lru_cache(expiration=1, refresh=False)
    def get_pending(self):
        return list(self.users.find({"pending": True}, sort=[("_id", ASCENDING)]))

    @lru_cache(expiration=1, refresh=False)
    def get_blocked(self):
        return list(self.users.find({"blocked": True}, sort=[("_id", ASCENDING)]))

    def get_user(self, username):
        return self.find_by_username(username)

    def get_user_groups(self, username):
        user = self.get_user(username)
        if user is not None:
            groups = user["groups"]
            return groups

    def add_user_group(self, username, group):
        user = self.get_user(username)
        user["groups"].append(group)
        validate_user(user)
        self.users.replace_one({"_id": user["_id"]}, user)
        self.clear_cache()

    def create_user(self, username, password, email, tests_repo):
        try:
            if self.find_by_username(username) or self.find_by_email(email):
                return False
            # insert the new user in the db
            user = {
                "username": username,
                "password": password,
                "registration_time": datetime.now(UTC),
                "pending": True,
                "blocked": False,
                "email": email,
                "groups": [],
                "tests_repo": gh.canonicalize_repo_url(tests_repo),
                "machine_limit": DEFAULT_MACHINE_LIMIT,
            }
            validate_user(user)
            self.users.insert_one(user)
            self.clear_cache()

            return True
        except Exception:
            return None

    def save_user(self, user):
        if "tests_repo" in user:
            user["tests_repo"] = gh.canonicalize_repo_url(user["tests_repo"])
        validate_user(user)
        self.users.replace_one({"_id": user["_id"]}, user)
        self.clear_cache()

    def save_tests_repo(self, username, tests_repo):
        """Store the tests repository of a user and nothing else.

        The caller can hold a copy of the user cached before another instance changed
        the password, which save_user would write back.
        """
        tests_repo = gh.canonicalize_repo_url(tests_repo)
        tests_repo_schema.validate(tests_repo)
        self.users.update_one(
            {"username": username},
            {"$set": {"tests_repo": tests_repo}},
        )
        self.clear_cache()

    def remove_user(self, user, rejector):
        result = self.users.delete_one({"_id": user["_id"]})
        if result.deleted_count > 0:
            # User successfully deleted
            self.clear_cache()
            # The username can be registered again.
            self.revoke_api_token(user["username"])
            # logs rejected users to the server
            print(
                f"user: {user['username']} with email: {user['email']} was rejected by: {rejector}",
                flush=True,
            )
            return True
        else:
            # User not found
            return False

    def get_machine_limit(self, username):
        user = self.get_user(username)
        if user and "machine_limit" in user:
            return user["machine_limit"]
        return DEFAULT_MACHINE_LIMIT
