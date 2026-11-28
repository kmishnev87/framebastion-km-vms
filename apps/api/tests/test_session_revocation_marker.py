import time

import pytest

from app.core import session_revocation as sessions


def test_a_marker_is_local_to_one_session_and_idempotent():
    expires = int(time.time()) + 3600
    alice = sessions.access_session_ref("fixture-one", {"exp": expires, "jti": "fixture-jti-one"})
    second_login = sessions.access_session_ref("fixture-two", {"exp": expires, "jti": "fixture-jti-two"})
    sessions.require_live_session(*alice)
    sessions.revoke_session(*alice)
    sessions.revoke_session(*alice)
    with pytest.raises(ValueError, match="access_session_revoked"):
        sessions.require_live_session(*alice)
    sessions.require_live_session(*second_login)


def test_exchange_of_legacy_credential_can_keep_one_server_marker():
    expires = int(time.time()) + 3600
    reference = sessions.access_session_ref("fixture-legacy", {"exp": expires})
    assert sessions.access_session_ref("fixture-exchanged", {"exp": expires, "sid": reference[0]}) == reference
